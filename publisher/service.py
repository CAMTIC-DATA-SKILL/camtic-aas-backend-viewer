"""카탈로그와 engineering.csv 를 읽어 Variable 을 구독하고 MQTT로 발행한다."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from config import OpcUaConfig, settings
from utils.log_setup import LogSetup

from app.mqtt_messages import PublishPoint, encode_payload, index_by_node, load_publish_plan, value_signature
from app.opc_ua.client import DataChange, OpcUaClient
from app.opc_ua.values import serialize_value
from app.opcua_catalog import CatalogServer, load_catalog

from .cadence import OpcUaCadenceMonitor, to_us
from .outbound import TopicOutbound
from .publish_stats import MqttPublishMonitor

logger = LogSetup.get_logger(__name__)

_SUBSCRIBE_CHUNK = 200
# 구독 한 개에 담는 항목 수의 상한. 넘으면 구독을 하나 더 연다 (서버의 항목 수 한도를 피하려는 안전장치).
_MAX_ITEMS_PER_SUBSCRIPTION = 2000
_CATALOG_WAIT_S = 10.0
_PLAN_WAIT_S = 30.0
_MISSING_RETRY_MIN_S = 15.0


def publisher_opcua_config() -> tuple[CatalogServer, OpcUaConfig]:
    server = load_catalog().default_server()
    if server is None:
        raise LookupError("OPC-UA 카탈로그에 기본 서버가 없습니다.")
    reverse = settings.opcua.reverse_connect if server.reverse_connect is None else server.reverse_connect
    cfg = replace(
        settings.opcua,
        endpoint=server.endpoint,
        security_policy=server.security_policy,
        security_mode=server.security_mode,
        client_name="camtic_aas_publisher",
        application_uri="urn:camtic:aas:opcua:publisher",
        server_id=server.id,
        connect_max_retries=1,
        reverse_connect=reverse,
        reverse_listen_host=server.reverse_listen_host or settings.opcua.reverse_listen_host,
        reverse_listen_port=server.reverse_listen_port or settings.opcua.reverse_listen_port,
    )
    return server, cfg


def queue_change(
    outbound: TopicOutbound,
    index: dict[str, list[PublishPoint]],
    change: DataChange,
    monitor: OpcUaCadenceMonitor | None = None,
) -> None:
    points = index.get(change.node_id)
    if not points:
        return
    package_id = points[0].package_id
    # 구독 직후의 초기 값은 오래된 SourceTimestamp 를 가질 수 있어 발행 지연 통계에서 뺀다.
    fresh = True
    if monitor is not None:
        # 값 중복 제거 앞에서 센다. 엣지가 실제로 올린 알림 수를 보려는 것이다.
        fresh = monitor.record(package_id, change)
    value = serialize_value(change.value)
    signature = value_signature(value, change.status)
    for point in points:
        if not outbound.needs(point.topic, signature):
            if monitor is not None:
                monitor.note_deduped(point.package_id)
            continue
        payload = encode_payload(
            package_id=point.package_id,
            path=point.path,
            node_id=point.node_id,
            value=value,
            status=change.status,
            source_timestamp=change.source_timestamp,
            status_code=change.status_code,
        )
        replaced = outbound.offer(
            point.topic, payload, signature, to_us(change.source_timestamp) if fresh else None
        )
        if monitor is not None:
            monitor.note_offered(point.package_id, coalesced=replaced)


async def run_publisher(stop: asyncio.Event) -> None:
    if settings.mqtt.client_id == settings.mqtt.publisher_client_id:
        logger.warning("MQTT 클라이언트 ID 가 구독 측과 같습니다. 브로커가 한쪽 연결을 끊습니다.")
    monitor_cfg = settings.network_monitor
    monitor = OpcUaCadenceMonitor(
        nominal_ms=monitor_cfg.nominal_interval_ms,
        window_s=monitor_cfg.window_s,
    )
    publish_monitor = MqttPublishMonitor(
        window_s=monitor_cfg.window_s,
        nominal_ms=monitor_cfg.nominal_interval_ms,
        topic_prefix=settings.mqtt.topic_prefix,
    )
    outbound = TopicOutbound(
        monitor,
        monitor_cfg.publish_interval_s,
        publish_monitor,
        monitor_cfg.probe_interval_s,
    )
    mqtt_task = asyncio.create_task(outbound.run(settings.mqtt, stop), name="mqtt-publisher")
    try:
        while not stop.is_set():
            try:
                await _serve_opcua(outbound, stop, monitor)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("발행 프로세스 OPC-UA 실패: %s", exc)
                await _sleep(stop, _CATALOG_WAIT_S)
    finally:
        stop.set()
        mqtt_task.cancel()
        try:
            await mqtt_task
        except asyncio.CancelledError:
            pass


async def _serve_opcua(
    outbound: TopicOutbound,
    stop: asyncio.Event,
    monitor: OpcUaCadenceMonitor | None = None,
) -> None:
    if stop.is_set():
        return
    try:
        server, cfg = publisher_opcua_config()
    except Exception as exc:
        logger.warning("OPC-UA 카탈로그를 읽지 못했습니다: %s", exc)
        await _sleep(stop, _CATALOG_WAIT_S)
        return
    plan = load_publish_plan(
        settings.storage.packages_dir,
        settings.storage.package_opcua_dir,
        server.node_id_namespace,
        settings.mqtt.topic_prefix,
        aas_ids=server.aas_ids,
    )
    if not plan:
        logger.warning("발행할 Variable 이 없습니다. engineering.csv 를 기다립니다.")
        await _sleep(stop, _PLAN_WAIT_S)
        return

    outbound.reset_sent()
    index = index_by_node(plan)
    node_ids = list(dict.fromkeys(point.node_id for point in plan))
    if monitor is not None:
        per_package: dict[str, set[str]] = {}
        for point in plan:
            per_package.setdefault(point.package_id, set()).add(point.node_id)
        monitor.bind_plan({package_id: len(nodes) for package_id, nodes in per_package.items()})
    client = OpcUaClient(cfg)

    async def on_change(change: DataChange) -> None:
        queue_change(outbound, index, change, monitor)

    try:
        await client.connect()
        loop = asyncio.get_running_loop()

        def on_connection_lost(_exc: object) -> None:
            loop.call_soon_threadsafe(outbound.reset_sent)
            if monitor is not None:
                loop.call_soon_threadsafe(monitor.session_lost)

        client.set_connection_lost_hook(on_connection_lost)
        # asyncua 는 세션당 Publish 요청을 하나씩만 보내므로 구독이 많으면 알림이 뭉쳐서 늦게 온다.
        # 요청 크기만 200개 단위로 나누고, 항목은 한 구독에 모은다.
        pool = SubscriptionPool(client, on_change)
        missing: list[str] = []
        for start in range(0, len(node_ids), _SUBSCRIBE_CHUNK):
            missing.extend(await pool.add(node_ids[start : start + _SUBSCRIBE_CHUNK]))
        if monitor is not None:
            monitor.session_open(
                server_id=server.id,
                endpoint=server.endpoint,
                variables=len(plan),
                missing=len(missing),
            )
        logger.info(
            "MQTT 발행 시작: server=%s endpoint=%s variables=%d missing=%d",
            server.id,
            server.endpoint,
            len(plan),
            len(missing),
        )
        retry = asyncio.create_task(
            _retry_missing(client, pool, missing, stop, monitor, cfg.missing_retry_max_s),
            name="opcua-missing-retry",
        )
        try:
            await _wait_until_session_ends(client, stop)
        finally:
            retry.cancel()
            await asyncio.gather(retry, return_exceptions=True)
    finally:
        if monitor is not None:
            monitor.session_closed()
        await client.disconnect()


class SubscriptionPool:
    """세션의 구독을 한 개로 모은다. 항목이 ``max_items`` 를 넘으면 그때만 하나 더 연다."""

    def __init__(
        self, client: OpcUaClient, on_change, max_items: int = _MAX_ITEMS_PER_SUBSCRIPTION
    ) -> None:
        self._client = client
        self._on_change = on_change
        self._max_items = max_items
        self._current = None
        self._count = 0
        self.opened = 0

    async def add(self, node_ids: list[str], *, quiet: bool = False) -> list[str]:
        """노드를 구독에 더하고 실패한 노드 ID 를 돌려준다. 새 구독은 필요할 때만 연다."""
        if self._current is None or self._count >= self._max_items:
            self._current = await self._client.open_subscription(self._on_change)
            self._count = 0
            self.opened += 1
        _subscription, failed = await self._client.subscribe(
            node_ids, self._on_change, quiet=quiet, into=self._current
        )
        self._count += len(node_ids) - len(failed)
        return failed


def next_missing_retry_delay(current: float, gained: int, max_s: float) -> float:
    """못 찾은 노드를 다시 구독해 보는 간격. 새로 구독되면 처음 간격으로, 아니면 두 배씩 상한까지."""
    start = min(_MISSING_RETRY_MIN_S, max_s)
    if gained:
        return start
    return min(max(current, start) * 2, max_s)


async def _retry_missing(
    client: OpcUaClient,
    pool: SubscriptionPool,
    missing: list[str],
    stop: asyncio.Event,
    monitor: OpcUaCadenceMonitor | None = None,
    max_delay_s: float = 60.0,
) -> None:
    """구독 시점에 없던 노드가 나중에 생기면 다시 구독한다. 기존 구독에 항목만 더하므로 구독이 늘지 않는다."""
    pending = list(dict.fromkeys(missing))
    delay = min(_MISSING_RETRY_MIN_S, max_delay_s)
    while pending and not stop.is_set():
        await _sleep(stop, delay)
        if stop.is_set() or not client.is_transport_connected:
            continue
        still: list[str] = []
        for start in range(0, len(pending), _SUBSCRIBE_CHUNK):
            still.extend(await pool.add(pending[start : start + _SUBSCRIBE_CHUNK], quiet=True))
        gained = len(pending) - len(still)
        if gained and monitor is not None:
            monitor.update_missing(len(still))
        if gained:
            logger.info("나중에 생긴 노드 구독: %d개, 아직 없음 %d개", gained, len(still))
        delay = next_missing_retry_delay(delay, gained, max_delay_s)
        pending = still


async def _wait_until_session_ends(client: OpcUaClient, stop: asyncio.Event) -> None:
    """auto_reconnect 가 복구하지 못하면 세션을 닫고 바깥 루프가 다시 접속한다."""
    loop = asyncio.get_running_loop()
    down_since: float | None = None
    while not stop.is_set():
        if client.is_transport_connected:
            down_since = None
        else:
            now = loop.time()
            down_since = now if down_since is None else down_since
            if now - down_since >= 60:
                logger.warning("OPC-UA 연결이 60초 동안 복구되지 않아 세션을 다시 엽니다.")
                return
        await _sleep(stop, 2)


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass
