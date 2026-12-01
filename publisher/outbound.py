"""값이 바뀐 토픽만 브로커에 올린다. 토픽마다 마지막 값은 retain 으로 남긴다."""

from __future__ import annotations

import asyncio
import json
import time

import aiomqtt

from config import MqttConfig
from core.health import (
    MQTT_PUBLISH_MONITOR,
    OPCUA_CADENCE_MONITOR,
    PUBLISHER_PROBE,
    build_will,
    encode_health_payload,
    health_topic,
    monitor_topic,
    probe_topic,
)
from core.mqtt_v5 import PROTOCOL
from utils.log_setup import LogSetup

from .cadence import OpcUaCadenceMonitor
from .publish_stats import MqttPublishMonitor

logger = LogSetup.get_logger(__name__)

WORKER_NAME = "publisher"
_RETRY_S = 2.0
_HEARTBEAT_S = 5.0


class TopicOutbound:
    def __init__(
        self,
        monitor: OpcUaCadenceMonitor | None = None,
        monitor_interval_s: float = 5.0,
        publish_monitor: MqttPublishMonitor | None = None,
        probe_interval_s: float = 1.0,
    ) -> None:
        self._pending: dict[str, tuple[str, str]] = {}
        # 대기 중인 값의 (대기열에 올린 시각, SourceTimestamp us). _pending 과 같은 토픽 키를 쓴다.
        self._meta: dict[str, tuple[float, int | None]] = {}
        self._sent: dict[str, str] = {}
        self._wake = asyncio.Event()
        self.published_count = 0
        # 아직 못 내보낸 값을 더 새 값이 덮어쓴 횟수. 많으면 MQTT 쪽이 병목이다.
        self.coalesced_count = 0
        self._monitor = monitor
        self._monitor_interval_s = max(1.0, monitor_interval_s)
        self._publish_monitor_stats = publish_monitor
        self._probe_interval_s = max(0.2, probe_interval_s)

    def reset_sent(self) -> None:
        """OPC-UA 세션을 다시 연 뒤 현재 값을 한 번은 올리게 한다."""
        self._sent.clear()

    def needs(self, topic: str, signature: str) -> bool:
        pending = self._pending.get(topic)
        if pending is not None and pending[0] == signature:
            return False
        if pending is None and self._sent.get(topic) == signature:
            return False
        return True

    def offer(self, topic: str, payload: str, signature: str, source_us: int | None = None) -> bool:
        """발행 대기열에 올린다. 같은 토픽의 대기 값을 덮어썼으면 True.

        ``source_us`` 는 그 값의 SourceTimestamp(마이크로초)로, 발행 구간 계측에만 쓴다.
        """
        if not self.needs(topic, signature):
            return False
        replaced = topic in self._pending
        if replaced:
            self.coalesced_count += 1
        self._pending[topic] = (signature, payload)
        self._meta[topic] = (time.monotonic(), source_us)
        if self._publish_monitor_stats is not None:
            self._publish_monitor_stats.note_offer(replaced)
        self._wake.set()
        return replaced

    def stats(self) -> dict[str, int]:
        return {
            "publishedTopics": len(self._sent),
            "pendingTopics": len(self._pending),
            "publishedMessages": self.published_count,
            "coalesced": self.coalesced_count,
        }

    def acknowledge(self, topic: str, signature: str) -> None:
        current = self._pending.get(topic)
        if current is not None and current[0] == signature:
            del self._pending[topic]
            self._meta.pop(topic, None)
            self._sent[topic] = signature
            self.published_count += 1

    async def _publish_health(self, client: aiomqtt.Client, cfg: MqttConfig, status: str) -> None:
        payload = encode_health_payload(
            WORKER_NAME,
            status=status,
            publishedTopics=len(self._sent),
            pendingTopics=len(self._pending),
            publishedMessages=self.published_count,
        )
        await client.publish(
            topic=health_topic(cfg.topic_prefix, WORKER_NAME),
            payload=payload,
            qos=1,
            retain=True,
        )

    async def _publish_monitor(self, client: aiomqtt.Client, cfg: MqttConfig) -> None:
        if self._monitor is not None:
            body = encode_health_payload(
                OPCUA_CADENCE_MONITOR,
                status="online",
                **self._monitor.snapshot(self.stats()),
            )
            await client.publish(
                topic=monitor_topic(cfg.topic_prefix, OPCUA_CADENCE_MONITOR),
                payload=body,
                qos=1,
                retain=True,
            )
        if self._publish_monitor_stats is not None:
            body = encode_health_payload(
                MQTT_PUBLISH_MONITOR,
                status="online",
                **self._publish_monitor_stats.snapshot(self.stats()),
            )
            await client.publish(
                topic=monitor_topic(cfg.topic_prefix, MQTT_PUBLISH_MONITOR),
                payload=body,
                qos=1,
                retain=True,
            )

    async def _probe_loop(self, client: aiomqtt.Client, cfg: MqttConfig, stop: asyncio.Event) -> None:
        """브로커 왕복 측정. 프로브는 retain 하지 않고, 자기 구독으로 되돌아온 시간을 잰다."""
        stats = self._publish_monitor_stats
        topic = probe_topic(cfg.topic_prefix, PUBLISHER_PROBE)
        await client.subscribe(topic, qos=1)
        while not stop.is_set():
            try:
                await client.publish(topic=topic, payload=stats.next_probe(), qos=1, retain=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("브로커 왕복 프로브 발행 실패: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._probe_interval_s)
                return
            except asyncio.TimeoutError:
                pass

    async def _probe_reader(self, client: aiomqtt.Client, cfg: MqttConfig) -> None:
        stats = self._publish_monitor_stats
        topic = probe_topic(cfg.topic_prefix, PUBLISHER_PROBE)
        async for message in client.messages:
            if str(message.topic) != topic:
                continue
            try:
                body = json.loads(bytes(message.payload).decode("utf-8", "replace"))
                stats.note_probe_received(int(body["seq"]))
            except (ValueError, KeyError, TypeError):
                continue

    async def run(self, cfg: MqttConfig, stop: asyncio.Event) -> None:
        while not stop.is_set():
            hb_task: asyncio.Task[None] | None = None
            monitor_task: asyncio.Task[None] | None = None
            probe_tasks: list[asyncio.Task[None]] = []
            try:
                async with _client(cfg) as client:
                    logger.info("MQTT 발행 연결: %s:%s", cfg.host, cfg.port)
                    await self._publish_health(client, cfg, "online")

                    async def heartbeat_loop() -> None:
                        while not stop.is_set():
                            try:
                                await asyncio.wait_for(stop.wait(), timeout=_HEARTBEAT_S)
                                return
                            except asyncio.TimeoutError:
                                await self._publish_health(client, cfg, "online")

                    hb_task = asyncio.create_task(heartbeat_loop(), name="publisher-heartbeat")

                    async def monitor_loop() -> None:
                        while not stop.is_set():
                            try:
                                await self._publish_monitor(client, cfg)
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                logger.warning("OPC-UA 주기 계측 발행 실패: %s", exc)
                            try:
                                await asyncio.wait_for(stop.wait(), timeout=self._monitor_interval_s)
                                return
                            except asyncio.TimeoutError:
                                pass

                    if self._monitor is not None or self._publish_monitor_stats is not None:
                        monitor_task = asyncio.create_task(monitor_loop(), name="publisher-cadence-monitor")
                    if self._publish_monitor_stats is not None:
                        probe_tasks = [
                            asyncio.create_task(self._probe_reader(client, cfg), name="publisher-probe-reader"),
                            asyncio.create_task(self._probe_loop(client, cfg, stop), name="publisher-probe"),
                        ]
                        for probe in probe_tasks:
                            probe.add_done_callback(_log_probe_failure)
                    while not stop.is_set():
                        if not self._pending:
                            self._wake.clear()
                            if self._pending:
                                continue
                            wait_stop = asyncio.create_task(stop.wait())
                            wait_wake = asyncio.create_task(self._wake.wait())
                            _done, pending = await asyncio.wait(
                                {wait_stop, wait_wake},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            for task in pending:
                                task.cancel()
                            if stop.is_set():
                                try:
                                    await self._publish_health(client, cfg, "offline")
                                except Exception:
                                    pass
                                return
                            continue
                        await self._flush(client)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("MQTT 발행 연결 실패: %s", exc)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=_RETRY_S)
                except asyncio.TimeoutError:
                    pass
            finally:
                for task in (hb_task, monitor_task, *probe_tasks):
                    if task is not None:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

    async def _flush(self, client: aiomqtt.Client) -> None:
        stats = self._publish_monitor_stats
        started = time.monotonic()
        sent = 0
        for topic, (signature, payload) in list(self._pending.items()):
            offered_at, source_us = self._meta.get(topic, (None, None))
            before = time.monotonic()
            try:
                await client.publish(topic=topic, payload=payload, qos=1, retain=True)
            except Exception:
                if stats is not None:
                    stats.note_publish_error()
                raise
            after = time.monotonic()
            self.acknowledge(topic, signature)
            sent += 1
            if stats is not None and offered_at is not None:
                stats.note_ack(
                    queue_wait_ms=(before - offered_at) * 1000,
                    publish_ms=(after - before) * 1000,
                    source_us=source_us,
                    topic=topic,
                )
        if stats is not None and sent:
            stats.note_flush(sent, (time.monotonic() - started) * 1000)


def _log_probe_failure(task: "asyncio.Task[None]") -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("브로커 왕복 측정 작업이 멈췄습니다 (%s): %s", task.get_name(), exc)


def _client(cfg: MqttConfig) -> aiomqtt.Client:
    return aiomqtt.Client(
        cfg.host,
        port=cfg.port,
        username=cfg.username,
        password=cfg.password,
        identifier=cfg.publisher_client_id,
        protocol=PROTOCOL,
        will=build_will(cfg.topic_prefix, WORKER_NAME),
        keepalive=cfg.keepalive,
        timeout=10,
    )
