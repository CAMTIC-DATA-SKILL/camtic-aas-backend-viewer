"""MQTT 구독 → TimescaleDB 적재(OpcUaRecorder), 알람 판정(AlarmEngine), 패키지 동기화(PackageSync) 워커."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import aiomqtt

from app.manufacturing.alarms import AlarmEngine
from app.manufacturing.db import create_engine, create_sessionmaker
from app.manufacturing.ingest import INGEST_STATS, NodeCache
from app.manufacturing.package_sync import PackageSync, SyncContext
from app.manufacturing.recorder import OpcUaRecorder
from app.mqtt_messages import FieldUpdate, decode_payload
from app.opc_ua.client import DataChange
from app.opcua_catalog import load_catalog
from config import ManufacturingConfig, MqttConfig, StorageLayout, TsdbWorkerConfig, settings
from core.health import build_will, encode_health_payload, health_topic, is_system_topic
from core.mqtt_v5 import PROTOCOL, persistent_session_properties
from utils.log_setup import LogSetup

logger = LogSetup.get_logger(__name__)

WORKER_NAME = "tsdb-worker"
_RETRY_S = 2.0


def _catalog_endpoint() -> Optional[str]:
    try:
        server = load_catalog().default_server()
    except Exception:
        logger.warning("기록용 OPC-UA 카탈로그를 읽지 못했습니다.", exc_info=True)
        return None
    return server.endpoint if server is not None else None


def _sync_context() -> Optional[SyncContext]:
    try:
        server = load_catalog().default_server()
    except Exception:
        logger.warning("패키지 동기화용 OPC-UA 카탈로그를 읽지 못했습니다.", exc_info=True)
        return None
    if server is None or not server.endpoint:
        return None
    return SyncContext(
        endpoint=server.endpoint,
        namespace=server.node_id_namespace,
        aas_ids=frozenset(server.aas_ids),
    )


def _to_change(update: FieldUpdate) -> DataChange:
    return DataChange(
        node_id=update.node_id,
        value=update.value,
        status=update.status,
        is_good=update.status.startswith("Good"),
        source_timestamp=update.source_timestamp,
        server_timestamp=None,
        status_code=update.status_code,
    )


@dataclass
class _WorkerRuntime:
    cfg: ManufacturingConfig
    engine: Any
    sessions: Any
    nodes: NodeCache
    recorder: Optional[OpcUaRecorder] = None
    alarms: Optional[AlarmEngine] = None
    package_sync: Optional[PackageSync] = None


class TsdbWorkerService:
    """MQTT 데이터를 받아 TimescaleDB 에 적재하고 알람·메타 동기화를 수행한다."""

    def __init__(
        self,
        mfg_cfg: ManufacturingConfig,
        mqtt_cfg: MqttConfig,
        worker_cfg: TsdbWorkerConfig,
        storage: StorageLayout,
        *,
        runtime: Optional[_WorkerRuntime] = None,
    ) -> None:
        self.mfg_cfg = mfg_cfg
        self.mqtt_cfg = mqtt_cfg
        self.worker_cfg = worker_cfg
        self.storage = storage
        self.runtime = runtime
        self.connected = False
        self.mqtt_received = 0
        self.mqtt_rejected = 0
        self.last_error: Optional[str] = None

    def init_runtime(self) -> _WorkerRuntime:
        if self.runtime is not None:
            return self.runtime
        engine = create_engine(self.mfg_cfg)
        rt = _WorkerRuntime(
            cfg=self.mfg_cfg,
            engine=engine,
            sessions=create_sessionmaker(engine),
            nodes=NodeCache(),
        )
        if self.mfg_cfg.record_opcua:
            rt.recorder = OpcUaRecorder(rt, _catalog_endpoint)
        if self.mfg_cfg.alarms_enabled:
            rt.alarms = AlarmEngine(rt)
        if self.mfg_cfg.sync_packages:
            rt.package_sync = PackageSync(
                rt,
                self.storage.packages_dir,
                self.storage.package_opcua_dir,
                _sync_context,
            )
        self.runtime = rt
        return rt

    def start_background_tasks(self) -> None:
        rt = self.init_runtime()
        if rt.recorder is not None:
            rt.recorder.start()
        if rt.alarms is not None:
            rt.alarms.start()
        if rt.package_sync is not None:
            rt.package_sync.start()

    async def stop_background_tasks(self) -> None:
        rt = self.runtime
        if rt is None:
            return
        try:
            if rt.package_sync is not None:
                await rt.package_sync.stop()
            if rt.alarms is not None:
                await rt.alarms.stop()
            if rt.recorder is not None:
                await rt.recorder.stop()
        finally:
            if hasattr(rt.engine, "dispose"):
                await rt.engine.dispose()

    def handle_mqtt_message(
        self,
        topic: str,
        payload: bytes | str,
        *,
        received_at: Optional[datetime] = None,
    ) -> bool:
        if is_system_topic(topic, self.mqtt_cfg.topic_prefix):
            return False
        update = decode_payload(payload)
        if update is None:
            self.mqtt_rejected += 1
            return False
        self.mqtt_received += 1
        rt = self.runtime
        if rt is not None and rt.recorder is not None:
            now_utc = received_at or datetime.now(timezone.utc)
            rt.recorder.on_change(_to_change(update), now_utc)
        return True

    def status_metrics(self) -> dict[str, Any]:
        rt = self.runtime
        recorder_status: dict[str, Any] = {"enabled": False}
        if rt is not None and rt.recorder is not None:
            full = rt.recorder.status()
            recorder_status = {k: v for k, v in full.items() if k != "per_node"}
        return {
            "enabled": self.mfg_cfg.enabled,
            "connected": self.connected,
            "mqttReceived": self.mqtt_received,
            "mqttRejected": self.mqtt_rejected,
            "lastError": self.last_error,
            "ingest_performance": INGEST_STATS.snapshot(),
            "opcua_recorder": recorder_status,
            "alarm_engine": rt.alarms.status() if (rt and rt.alarms) else {"enabled": False},
            "package_sync": rt.package_sync.status() if (rt and rt.package_sync) else {"enabled": False},
        }


def _mqtt_client(mqtt_cfg: MqttConfig, client_id: str) -> aiomqtt.Client:
    return aiomqtt.Client(
        mqtt_cfg.host,
        port=mqtt_cfg.port,
        username=mqtt_cfg.username,
        password=mqtt_cfg.password,
        identifier=client_id,
        protocol=PROTOCOL,
        clean_start=False,
        properties=persistent_session_properties(),
        will=build_will(mqtt_cfg.topic_prefix, WORKER_NAME),
        keepalive=mqtt_cfg.keepalive,
        timeout=10,
    )


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def _publish_health(
    client: aiomqtt.Client,
    prefix: str,
    status: str,
    service: TsdbWorkerService,
) -> None:
    payload = encode_health_payload(
        WORKER_NAME,
        status=status,
        **service.status_metrics(),
    )
    await client.publish(
        topic=health_topic(prefix, WORKER_NAME),
        payload=payload,
        qos=1,
        retain=True,
    )


async def run_tsdb_worker(stop: asyncio.Event) -> None:
    mfg_cfg = settings.manufacturing
    mqtt_cfg = settings.mqtt
    worker_cfg = settings.tsdb_worker
    service = TsdbWorkerService(mfg_cfg, mqtt_cfg, worker_cfg, settings.storage)

    if not mfg_cfg.enabled:
        logger.info("MFG_ENABLED=false 상태입니다. TSDB 워커가 대기 모드로 머뭅니다.")
        while not stop.is_set():
            try:
                async with _mqtt_client(mqtt_cfg, worker_cfg.client_id) as client:
                    await _publish_health(client, mqtt_cfg.topic_prefix, "disabled", service)
                    await stop.wait()
            except asyncio.CancelledError:
                raise
            except Exception:
                await _sleep(stop, 10.0)
        return

    service.start_background_tasks()
    topic_pattern = f"{mqtt_cfg.topic_prefix}/#"
    logger.info(
        "TSDB 워커 시작: db=%s:%s/%s record=%s alarms=%s sync=%s topic=%s",
        mfg_cfg.db_host,
        mfg_cfg.db_port,
        mfg_cfg.db_name,
        mfg_cfg.record_opcua,
        mfg_cfg.alarms_enabled,
        mfg_cfg.sync_packages,
        topic_pattern,
    )

    try:
        while not stop.is_set():
            hb_task: Optional[asyncio.Task[None]] = None
            try:
                async with _mqtt_client(mqtt_cfg, worker_cfg.client_id) as client:
                    await client.subscribe(topic=topic_pattern, qos=1)
                    service.connected = True
                    service.last_error = None
                    await _publish_health(client, mqtt_cfg.topic_prefix, "online", service)

                    async def heartbeat_loop() -> None:
                        while not stop.is_set():
                            await _sleep(stop, worker_cfg.heartbeat_interval_s)
                            if stop.is_set():
                                return
                            await _publish_health(client, mqtt_cfg.topic_prefix, "online", service)

                    hb_task = asyncio.create_task(heartbeat_loop(), name="tsdb-heartbeat")
                    msg_iter = client.messages.__aiter__()
                    while not stop.is_set():
                        wait_stop = asyncio.create_task(stop.wait())
                        wait_msg = asyncio.create_task(msg_iter.__anext__())
                        done, pending = await asyncio.wait(
                            {wait_stop, wait_msg},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for task in pending:
                            task.cancel()
                            try:
                                await task
                            except (asyncio.CancelledError, StopAsyncIteration):
                                pass
                        if wait_stop in done or stop.is_set():
                            break
                        try:
                            message = wait_msg.result()
                        except StopAsyncIteration:
                            break
                        raw = message.payload
                        body = raw if isinstance(raw, str) else bytes(raw)
                        service.handle_mqtt_message(str(message.topic), body)
                    if stop.is_set():
                        service.connected = False
                        try:
                            await _publish_health(client, mqtt_cfg.topic_prefix, "offline", service)
                        except Exception:
                            pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                service.last_error = type(exc).__name__
                logger.warning("TSDB 워커 MQTT 연결 끊김: %s", exc)
            finally:
                service.connected = False
                if hb_task is not None:
                    hb_task.cancel()
                    await asyncio.gather(hb_task, return_exceptions=True)
            if not stop.is_set():
                await _sleep(stop, _RETRY_S)
    finally:
        stop.set()
        await service.stop_background_tasks()
