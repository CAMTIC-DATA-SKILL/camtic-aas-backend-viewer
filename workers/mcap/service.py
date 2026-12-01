"""MQTT 스트림 구독 → 재정렬 버퍼 → MCAP 회전 기록 및 하트비트 발행 서비스."""

from __future__ import annotations

import asyncio
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import aiomqtt

from config import McapRecorderConfig, MqttConfig, settings
from core.health import build_will, encode_health_payload, health_topic, is_system_topic
from core.mqtt_v5 import PROTOCOL, persistent_session_properties
from utils.log_setup import LogSetup

from .buffer import ReorderBuffer
from .writer import RotatingMcapWriter

logger = LogSetup.get_logger(__name__)

WORKER_NAME = "mcap-recorder"
STATE_FILENAME = ".mcap_last_state.json"
_RETRY_S = 2.0


def _disk_free_bytes(directory: Path) -> Optional[int]:
    target = directory if directory.exists() else directory.parent
    try:
        return shutil.disk_usage(target).free
    except OSError:
        return None


class McapRecorderService:
    def __init__(
        self,
        mqtt_cfg: MqttConfig,
        rec_cfg: McapRecorderConfig,
    ) -> None:
        self.mqtt_cfg = mqtt_cfg
        self.rec_cfg = rec_cfg
        self.state_path = rec_cfg.archive_dir / STATE_FILENAME
        self.buffer = ReorderBuffer(
            window_s=rec_cfg.reorder_window_s,
            buffer_max=rec_cfg.buffer_max,
            dedup_per_topic=rec_cfg.dedup_per_topic,
        )
        self.writer = RotatingMcapWriter(
            rec_cfg.archive_dir,
            file_prefix=rec_cfg.file_prefix,
            rotate_s=rec_cfg.rotate_s,
            snapshot_interval_s=rec_cfg.snapshot_interval_s,
            reorder_window_s=rec_cfg.reorder_window_s,
        )
        self.connected = False
        self.last_error: Optional[str] = None
        self._lock = asyncio.Lock()

    def counters(self) -> dict[str, int]:
        return {
            "received": self.buffer.received,
            "rejected_payload": self.buffer.rejected_payload,
            "dropped_no_source_ts": self.buffer.dropped_no_source_ts,
            "duplicates": self.buffer.duplicates,
            "late_written": self.buffer.late_written,
            "forced_flush": self.buffer.forced_flush,
            "written": self.writer.written,
            "snapshots": self.writer.snapshots,
        }

    def status_metrics(self, status: str = "online") -> dict[str, Any]:
        p50, p99 = self.buffer.lag_percentiles()
        return {
            "enabled": self.rec_cfg.enabled,
            "connected": self.connected,
            "archiveDir": str(self.rec_cfg.archive_dir),
            "currentFile": self.writer.current_file,
            "completedFiles": len(self.writer.completed_files),
            "topics": self.buffer.topic_count(),
            "bufferLen": len(self.buffer),
            "lagP50Ms": p50,
            "lagP99Ms": p99,
            "lastSnapshotAt": (
                self.writer.last_snapshot_at.isoformat().replace("+00:00", "Z")
                if self.writer.last_snapshot_at
                else None
            ),
            "diskFreeBytes": _disk_free_bytes(self.rec_cfg.archive_dir),
            "lastError": self.last_error,
            **self.counters(),
        }

    async def handle_mqtt_message(
        self,
        topic: str,
        payload: bytes | str,
        *,
        received_at: Optional[datetime] = None,
        received_mono: Optional[float] = None,
    ) -> None:
        if is_system_topic(topic, self.mqtt_cfg.topic_prefix):
            return
        now_utc = received_at or datetime.now(timezone.utc)
        now_mono = time.monotonic() if received_mono is None else received_mono
        async with self._lock:
            forced = self.buffer.offer_payload(
                topic,
                payload,
                received_at=now_utc,
                received_mono=now_mono,
            )
            if forced:
                await asyncio.to_thread(
                    self.writer.write_samples,
                    forced,
                    snapshot_values=self.buffer.snapshot_values(),
                    now_utc=now_utc,
                    now_mono=now_mono,
                    counters=self.counters(),
                )

    async def flush_tick(
        self,
        *,
        now_utc: Optional[datetime] = None,
        now_mono: Optional[float] = None,
    ) -> Optional[Path]:
        utc = now_utc or datetime.now(timezone.utc)
        mono = time.monotonic() if now_mono is None else now_mono
        async with self._lock:
            prev_snapshots = self.writer.snapshots
            ready = self.buffer.drain_ready(mono)
            closed = await asyncio.to_thread(
                self.writer.write_samples,
                ready,
                snapshot_values=self.buffer.snapshot_values(),
                now_utc=utc,
                now_mono=mono,
                counters=self.counters(),
            )
            if self.writer.snapshots > prev_snapshots or closed is not None:
                await asyncio.to_thread(self.buffer.save_state, self.state_path)
            if closed is not None:
                logger.info("MCAP 파일 회전 완료: %s", closed)
            return closed

    async def shutdown(self) -> Optional[Path]:
        now_utc = datetime.now(timezone.utc)
        now_mono = time.monotonic()
        async with self._lock:
            remaining = self.buffer.drain_all()
            if remaining:
                await asyncio.to_thread(
                    self.writer.write_samples,
                    remaining,
                    snapshot_values=self.buffer.snapshot_values(),
                    now_utc=now_utc,
                    now_mono=now_mono,
                    counters=self.counters(),
                )
            closed = await asyncio.to_thread(
                self.writer.close_segment,
                now_utc=now_utc,
                counters=self.counters(),
            )
            if self.buffer.topic_count() > 0:
                await asyncio.to_thread(self.buffer.save_state, self.state_path)
            if closed is not None:
                logger.info("MCAP 종료 마감 완료: %s (written=%d)", closed, self.writer.written)
            return closed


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
    service: McapRecorderService,
) -> None:
    payload = encode_health_payload(
        WORKER_NAME,
        status=status,
        **service.status_metrics(status=status),
    )
    await client.publish(
        topic=health_topic(prefix, WORKER_NAME),
        payload=payload,
        qos=1,
        retain=True,
    )


async def run_mcap_recorder(stop: asyncio.Event) -> None:
    mqtt_cfg = settings.mqtt
    rec_cfg = settings.mcap_recorder
    service = McapRecorderService(mqtt_cfg, rec_cfg)

    if not rec_cfg.enabled:
        logger.info("MCAP_RECORD_ENABLED=false 상태입니다. 레코더가 대기 모드로 머뭅니다.")
        while not stop.is_set():
            try:
                async with _mqtt_client(mqtt_cfg, rec_cfg.client_id) as client:
                    await _publish_health(client, mqtt_cfg.topic_prefix, "disabled", service)
                    await stop.wait()
            except asyncio.CancelledError:
                raise
            except Exception:
                await _sleep(stop, 10.0)
        return

    rec_cfg.archive_dir.mkdir(parents=True, exist_ok=True)
    restored = service.buffer.load_state(service.state_path)
    logger.info(
        "MCAP 레코더 시작: archive=%s topics=%s window=%ss rotate=%ss restored=%d",
        rec_cfg.archive_dir,
        ",".join(rec_cfg.topics),
        rec_cfg.reorder_window_s,
        rec_cfg.rotate_s,
        restored,
    )

    async def flush_loop() -> None:
        while not stop.is_set():
            await _sleep(stop, rec_cfg.flush_interval_s)
            if stop.is_set():
                return
            try:
                await service.flush_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                service.last_error = type(exc).__name__
                logger.exception("MCAP 플러시 실패")

    flush_task = asyncio.create_task(flush_loop(), name="mcap-flush-loop")
    try:
        while not stop.is_set():
            hb_task: Optional[asyncio.Task[None]] = None
            try:
                async with _mqtt_client(mqtt_cfg, rec_cfg.client_id) as client:
                    for pattern in rec_cfg.topics:
                        await client.subscribe(topic=pattern, qos=1)
                    service.connected = True
                    service.last_error = None
                    await _publish_health(client, mqtt_cfg.topic_prefix, "online", service)
                    logger.info(
                        "MCAP 레코더 MQTT 구독 연결: %s:%s client_id=%s",
                        mqtt_cfg.host,
                        mqtt_cfg.port,
                        rec_cfg.client_id,
                    )

                    async def heartbeat_loop() -> None:
                        while not stop.is_set():
                            await _sleep(stop, rec_cfg.heartbeat_interval_s)
                            if stop.is_set():
                                return
                            await _publish_health(client, mqtt_cfg.topic_prefix, "online", service)

                    hb_task = asyncio.create_task(heartbeat_loop(), name="mcap-heartbeat")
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
                        await service.handle_mqtt_message(str(message.topic), body)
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
                logger.warning("MCAP 레코더 MQTT 연결 끊김: %s", exc)
            finally:
                service.connected = False
                if hb_task is not None:
                    hb_task.cancel()
                    await asyncio.gather(hb_task, return_exceptions=True)
            if not stop.is_set():
                await _sleep(stop, _RETRY_S)
    finally:
        stop.set()
        flush_task.cancel()
        await asyncio.gather(flush_task, return_exceptions=True)
        await service.shutdown()
