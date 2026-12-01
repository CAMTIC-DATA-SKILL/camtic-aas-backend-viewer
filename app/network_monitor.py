"""네트워크 > OPC-UA 통신 측정 / MQTT 발행 측정.

publisher 가 센 값은 브로커 토픽으로 올라온다.
    ``<prefix>/_sys/monitor/opcua-cadence``  OPC-UA 콜백 도착 주기 (``publisher.cadence``)
    ``<prefix>/_sys/monitor/mqtt-publish``   대기열 → 브로커 PUBACK, 브로커 왕복 (``publisher.publish_stats``)
    ``<prefix>/_sys/probe/publisher``        publisher 가 1초마다 보내는 프로브. viewer 가 받는 데 걸린 시간을 여기서 잰다.
이 모듈은 그 토픽을 라이브 경로(OPC-UA 직접/MQTT)와 상관없이 구독해 두고, 화면과 API 가 쓸 트리로 풀어 준다.
viewer 와 publisher 는 서로 다른 프로세스이므로 둘 사이의 연결은 브로커 토픽뿐이다.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

import aiomqtt
from fastapi import APIRouter, Query, Request

from config import MqttConfig, NetworkMonitorConfig, settings
from core.health import (
    MQTT_PUBLISH_MONITOR,
    OPCUA_CADENCE_MONITOR,
    MonitorTracker,
    WorkerHealthTracker,
    health_wildcard,
    monitor_topic,
    monitor_wildcard,
    parse_health_topic,
    parse_monitor_topic,
    parse_probe_topic,
    probe_wildcard,
)
from core.mqtt_v5 import PROTOCOL
from core.stats import percentile_stats
from utils.log_setup import LogSetup

logger = LogSetup.get_logger(__name__)

router = APIRouter(prefix="/api/network", tags=["network"])

_RETRY_S = 2.0
_MAX_RETRY_S = 15.0

# 도착률(스캔 간격 수 / 기대 틱 수) 판정 기준. 100% 가 SSOT 주기를 전부 받은 상태다.
ARRIVAL_OK = 0.95
ARRIVAL_WARN = 0.80
DRIFT_NOTE_PPM = 500.0
OFF_GRID_NOTE_RATIO = 0.05
SILENT_WARN_S = 5.0

# MQTT 발행 구간 판정 기준 (잠정). 수집 주기 100 ms 안에 끝나야 다음 값이 덮어쓰지 않는다.
MQTT_WARN_MS = 50.0
MQTT_ERROR_MS = 100.0
# 장비별 발행 주기: 발행된 스캔 간격 중 격자 밖 비율. 값이 안 바뀐 틱은 발행되지 않아 간격 벌어짐은 판정하지 않는다.
DEVICE_OFF_GRID_WARN = 0.05
DEVICE_OFF_GRID_ERROR = 0.25


class ProbeStats:
    """publisher 프로브를 viewer 가 받는 데 걸린 시간(publisher 가 보낸 시각 → viewer 가 받은 시각).

    두 호스트의 시계가 같아야 의미가 있다(같은 호스트면 그대로 유효).
    프로브 번호가 건너뛰면 그 사이는 유실로 센다.
    """

    def __init__(self, window_s: float = 60.0, clock=time.time, monotonic=time.monotonic) -> None:
        self.window_s = float(window_s)
        self._clock = clock
        self._mono = monotonic
        self._samples: deque[tuple[float, float]] = deque()
        self.received = 0
        self.lost = 0
        self._pid: int | None = None
        self._last_seq: int | None = None
        self._last_mono: float | None = None

    def record(self, payload: bytes | str) -> bool:
        text = payload if isinstance(payload, str) else bytes(payload).decode("utf-8", "replace")
        try:
            body = json.loads(text)
            seq = int(body["seq"])
            sent_us = int(body["sentUs"])
            pid = int(body.get("pid", 0))
        except (ValueError, KeyError, TypeError):
            return False
        now = self._mono()
        if pid != self._pid:
            self._pid, self._last_seq = pid, None  # publisher 가 다시 시작됨
        if self._last_seq is not None and seq > self._last_seq + 1:
            self.lost += seq - self._last_seq - 1
        if self._last_seq is None or seq > self._last_seq:
            self._last_seq = seq
        self._samples.append((now, self._clock() * 1000 - sent_us / 1000))
        self._last_mono = now
        self.received += 1
        self._prune(now)
        return True

    def snapshot(self) -> dict[str, Any]:
        now = self._mono()
        self._prune(now)
        return {
            "samples": len(self._samples),
            "received": self.received,
            "lost": self.lost,
            "delayMs": percentile_stats([d for _t, d in self._samples], keys=(50, 95, 99)),
            "silentSeconds": round(now - self._last_mono, 1) if self._last_mono is not None else None,
        }

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()


class NetworkMonitorFeed:
    """``_sys/monitor/+`` 와 ``_sys/health/+`` 만 구독한다. 데이터 토픽은 읽지 않는다."""

    def __init__(
        self,
        cfg: MqttConfig,
        monitors: MonitorTracker,
        worker_health: WorkerHealthTracker | None = None,
        probes: ProbeStats | None = None,
    ) -> None:
        self.cfg = cfg
        self.monitors = monitors
        self.probes = probes if probes is not None else ProbeStats()
        self.worker_health = worker_health
        self.connected = False
        self.last_error: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    def handle_message(self, topic: str, payload: bytes | str) -> None:
        name = parse_monitor_topic(topic, self.cfg.topic_prefix)
        if name is not None:
            self.monitors.update(name, payload)
            return
        if parse_probe_topic(topic, self.cfg.topic_prefix) is not None:
            self.probes.record(payload)
            return
        worker = parse_health_topic(topic, self.cfg.topic_prefix)
        if worker is not None and self.worker_health is not None:
            self.worker_health.update(worker, payload)

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="network-monitor-feed")

    async def stop(self) -> None:
        self._stop.set()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.connected = False

    async def _run(self) -> None:
        delay = _RETRY_S
        while not self._stop.is_set():
            try:
                async with _client(self.cfg) as client:
                    await client.subscribe(monitor_wildcard(self.cfg.topic_prefix), qos=1)
                    await client.subscribe(health_wildcard(self.cfg.topic_prefix), qos=1)
                    await client.subscribe(probe_wildcard(self.cfg.topic_prefix), qos=1)
                    self.connected = True
                    self.last_error = None
                    delay = _RETRY_S
                    logger.info("네트워크 모니터 구독: %s:%s", self.cfg.host, self.cfg.port)
                    async for message in client.messages:
                        if self._stop.is_set():
                            break
                        payload = message.payload
                        self.handle_message(
                            str(message.topic),
                            payload if isinstance(payload, str) else bytes(payload),
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                name = type(exc).__name__
                if name != self.last_error:
                    logger.warning("네트워크 모니터 MQTT 연결 실패: %s", exc)
                self.last_error = name
            finally:
                self.connected = False
            if self._stop.is_set():
                break
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(_MAX_RETRY_S, delay * 2)


def _client(cfg: MqttConfig) -> aiomqtt.Client:
    return aiomqtt.Client(
        cfg.host,
        port=cfg.port,
        username=cfg.username,
        password=cfg.password,
        identifier=f"{cfg.client_id}-network",
        protocol=PROTOCOL,
        keepalive=cfg.keepalive,
        timeout=10,
    )


# ---------------------------------------------------------------------- 트리 구성


def _parse_time(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _age_s(raw: Any, now: datetime) -> float | None:
    parsed = _parse_time(raw)
    return None if parsed is None else max(0.0, (now - parsed).total_seconds())


def package_verdict(window: dict[str, Any] | None) -> tuple[str, str, list[str]]:
    """패키지 한 개의 상태, 요약 문구, 참고 사항."""
    if not window or window.get("arrivalRatio") is None:
        return "unknown", "측정 중 (스캔 2개 이상 필요)", []
    arrival = float(window["arrivalRatio"])
    if arrival >= ARRIVAL_OK:
        status = "ok"
    elif arrival >= ARRIVAL_WARN:
        status = "warn"
    else:
        status = "error"
    hz = window.get("scanHz")
    expected = window.get("expectedHz")
    summary = f"도착률 {arrival * 100:.1f}%"
    if hz is not None and expected is not None:
        summary += f" · {hz:.2f} / {expected:.1f} Hz"
    notes: list[str] = []
    drift = window.get("driftPpm")
    if drift is not None and abs(drift) >= DRIFT_NOTE_PPM:
        notes.append(
            f"수집기 틱 주기가 SSOT와 {drift:+.0f} ppm 어긋남 (분당 {window.get('driftMsPerMin', 0):+.1f} ms 위상 이동)"
        )
    histogram = window.get("intervalHistogram") or {}
    intervals = sum(int(value) for value in histogram.values())
    if intervals and int(histogram.get("offGrid", 0)) / intervals >= OFF_GRID_NOTE_RATIO:
        notes.append("간격 중 5% 이상이 SSOT 주기의 정수 배가 아님")
    return status, summary, notes


def build_network_tree(
    *,
    cadence: dict[str, Any] | None,
    publisher_health: dict[str, Any] | None,
    monitor_feed_connected: bool,
    monitor_feed_error: str | None,
    live_source: str,
    mqtt_cfg: MqttConfig,
    monitor_cfg: NetworkMonitorConfig,
    now: datetime | None = None,
    scope: str = "all",
) -> dict[str, Any]:
    """엣지 → publisher → 브로커 → viewer 순서의 트리와 계측 상태를 만든다. 네트워크 접근은 없다.

    ``scope="opcua"`` 는 OPC-UA 통신 측정 화면용으로 엣지와 publisher 콜백까지만 담는다.
    """
    now = now or datetime.now(timezone.utc)
    body = (cadence or {}).get("payload") or {}
    cadence_age = _age_s((cadence or {}).get("receivedAt"), now)
    stale = cadence is None or cadence_age is None or cadence_age > monitor_cfg.stale_after_s
    session = body.get("session") or {}
    totals = body.get("totals") or {}
    outbound = body.get("outbound") or {}
    silent = body.get("sinceLastCallbackS")

    # --- 엣지 OPC-UA
    if cadence is None:
        edge_status, edge_summary = "unknown", "publisher 계측 토픽을 아직 받지 못했습니다 (publisher 를 새 코드로 재시작해야 합니다)"
    elif stale:
        edge_status = "unknown"
        edge_summary = f"계측이 {cadence_age:.0f}초째 갱신되지 않습니다 (publisher 중지 또는 브로커 단절)"
    elif not session.get("connected"):
        edge_status, edge_summary = "error", "publisher 가 엣지 OPC-UA 에 연결돼 있지 않습니다"
    elif silent is not None and silent > SILENT_WARN_S:
        edge_status, edge_summary = "warn", f"연결됨, 마지막 알림 후 {silent:.1f}초 무수신"
    else:
        edge_status = "ok"
        edge_summary = (
            f"연결됨 · 노드 {int(session.get('variables') or 0) - int(session.get('missing') or 0)}"
            f"/{session.get('variables') or 0}개 구독"
        )

    package_nodes: list[dict[str, Any]] = []
    for package_id, item in sorted((body.get("packages") or {}).items()):
        window = item.get("window") or {}
        package_totals = item.get("totals") or {}
        status, summary, notes = package_verdict(window)
        if stale:
            status = "unknown"
        if int(package_totals.get("callbacks") or 0) == 0:
            status, summary, notes = "unknown", "수신된 알림 없음 (엣지에 노드가 없거나 변화가 없음)", []
        package_nodes.append(
            {
                "id": f"package:{package_id}",
                "kind": "package",
                "label": package_id,
                "status": status,
                "summary": summary,
                "notes": notes,
                "plannedNodes": item.get("plannedNodes"),
                "totals": package_totals,
                "window": window,
            }
        )

    # 세션이 정상이어도 주기가 어긋난 패키지가 있으면 엣지 구간의 상태에 반영한다.
    # unknown(알림 없음/계측 오래됨)은 노드가 아직 없는 패키지일 수 있어 올리지 않는다.
    degraded = [node for node in package_nodes if node["status"] in ("warn", "error")]
    if degraded:
        edge_status = _worst([edge_status, *(node["status"] for node in degraded)])
        edge_summary += f" · 주기 이상 패키지 {len(degraded)}개"

    # --- publisher
    health_age = _age_s((publisher_health or {}).get("receivedAt"), now)
    health_status = (publisher_health or {}).get("status")
    if publisher_health is None or health_status == "unknown":
        pub_status, pub_summary = "unknown", "하트비트를 받지 못했습니다"
    elif health_status != "online":
        pub_status, pub_summary = "error", f"상태: {health_status}"
    elif health_age is not None and health_age > monitor_cfg.stale_after_s:
        pub_status, pub_summary = "error", f"하트비트가 {health_age:.0f}초째 없습니다"
    else:
        # 덮어쓴 값(coalesced)은 MQTT 발행 구간의 신호라서 상태는 MQTT 발행 측정 화면에서 판정한다.
        coalesced = int(outbound.get("coalesced") or 0)
        pub_status = "ok"
        pub_summary = f"온라인 · 발행 {int(outbound.get('publishedMessages') or 0):,}건 · 대기 {int(outbound.get('pendingTopics') or 0)}토픽"
        if coalesced:
            pub_summary += f" · 덮어쓴 값 {coalesced:,}건"

    publisher = {
        "id": "publisher",
        "kind": "publisher",
        "label": "Publisher",
        "status": pub_status,
        "summary": pub_summary,
        "counters": {
            "callbacks": totals.get("callbacks"),
            "initial": totals.get("initial"),
            "deduped": totals.get("deduped"),
            "offered": totals.get("offered"),
            "coalesced": totals.get("coalesced"),
            "published": outbound.get("publishedMessages"),
            "pendingTopics": outbound.get("pendingTopics"),
        },
        "children": [],
    }

    broker = {
        "id": "broker",
        "kind": "mqtt-broker",
        "label": f"MQTT 브로커 {mqtt_cfg.host}:{mqtt_cfg.port}",
        "status": "ok" if monitor_feed_connected else "error",
        "summary": (
            f"viewer 구독 연결됨 · {mqtt_cfg.topic_prefix}"
            if monitor_feed_connected
            else f"viewer 가 브로커에 연결하지 못했습니다{f' ({monitor_feed_error})' if monitor_feed_error else ''}"
        ),
        "children": [],
    }

    viewer = {
        "id": "viewer",
        "kind": "viewer",
        "label": "AAS viewer",
        "status": "ok",
        "summary": f"실시간 경로: {'MQTT 브로커' if live_source == 'mqtt' else 'OPC-UA 직접'}",
        "children": [],
    }

    edge = {
        "id": "edge",
        "kind": "opcua-edge",
        "label": "엣지 OPC-UA 서버",
        "status": edge_status,
        "summary": edge_summary,
        "endpoint": session.get("endpoint"),
        "session": session,
        "children": package_nodes,
    }

    if scope == "opcua":
        root = {
            "id": "path",
            "kind": "path",
            "label": "OPC-UA 통신",
            "status": _worst([edge_status, pub_status]),
            "summary": "엣지 OPC-UA 서버 → publisher 구독 콜백",
            "children": [edge, publisher],
        }
    else:
        root = {
            "id": "path",
            "kind": "path",
            "label": "데이터 경로",
            "status": _worst([edge_status, pub_status, broker["status"]]),
            "summary": "엣지 OPC-UA → publisher → MQTT 브로커 → viewer",
            "children": [edge, publisher, broker, viewer],
        }
    return {
        "generatedAt": now.isoformat().replace("+00:00", "Z"),
        "monitor": {
            "topic": monitor_topic(mqtt_cfg.topic_prefix, OPCUA_CADENCE_MONITOR),
            "feedConnected": monitor_feed_connected,
            "feedError": monitor_feed_error,
            "receivedAt": (cadence or {}).get("receivedAt"),
            "publishedAt": (body or {}).get("updatedAt"),
            "ageSeconds": round(cadence_age, 1) if cadence_age is not None else None,
            "stale": stale,
            "staleAfterSeconds": monitor_cfg.stale_after_s,
        },
        "nominalMs": body.get("nominalMs") or monitor_cfg.nominal_interval_ms,
        "windowSeconds": body.get("windowSeconds") or monitor_cfg.window_s,
        "thresholds": {"arrivalOk": ARRIVAL_OK, "arrivalWarn": ARRIVAL_WARN},
        "tree": root,
    }


def _latency_status(value: float | None, warn: float = MQTT_WARN_MS, error: float = MQTT_ERROR_MS) -> str:
    if value is None:
        return "unknown"
    if value >= error:
        return "error"
    if value >= warn:
        return "warn"
    return "ok"


def device_verdict(window: dict[str, Any], nominal_ms: int) -> tuple[str, str, list[str]]:
    """장비 한 개의 발행 주기 판정. (상태, 요약, 비고)

    SourceTimestamp 간격만 쓰므로 시계와 무관하다. 값이 안 바뀐 틱은 발행되지 않으니 2틱 이상 벌어진
    간격은 무변화인지 유실인지 알 수 없어 판정하지 않고 최대 공백으로만 보여 준다.
    """
    if not window.get("messages"):
        return "unknown", "구간 내 발행 없음 (값이 안 바뀌었거나 수집 중단)", []
    scans = int(window.get("scans") or 0)
    topics = int(window.get("topics") or 0)
    if scans < 2:
        return "unknown", f"발행 표본 부족 (스캔 {scans}개 · 토픽 {topics}개)", []

    period = window.get("periodMs")
    off_grid = window.get("offGridRatio")
    notes: list[str] = []
    status = "ok"
    if period is None:
        status = "warn"
        notes.append("격자(SSOT 틱)에 맞는 발행 간격이 없어 주기를 구하지 못했습니다")
    elif off_grid is not None and off_grid >= DEVICE_OFF_GRID_ERROR:
        status = "error"
    elif off_grid is not None and off_grid >= DEVICE_OFF_GRID_WARN:
        status = "warn"
    if off_grid is not None and off_grid >= DEVICE_OFF_GRID_WARN:
        notes.append(f"발행 간격의 {off_grid * 100:.1f}% 가 {nominal_ms} ms 격자 밖입니다 (수집 시각이 흔들림)")
    drift = window.get("driftPpm")
    if drift is not None and abs(drift) >= DRIFT_NOTE_PPM:
        notes.append(f"수집 주기가 SSOT 대비 {drift:+.0f} ppm 어긋나 있습니다 (위상이 시간에 따라 밀림)")

    topic_gap = (window.get("topicIntervalMs") or {}).get("p50")
    summary = (
        f"샘플링 {period:.2f} ms" if period is not None else "샘플링 -"
    ) + (
        f" · 토픽 갱신 간격 p50 {topic_gap:.0f} ms" if topic_gap is not None else ""
    ) + f" · 연속 변화 {int(window.get('continuousTopics') or 0)}/{topics}개 토픽"
    return status, summary, notes


def _p(stats: dict[str, Any] | None, key: str) -> float | None:
    return None if not stats else stats.get(key)


def _ms(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f} ms"


def build_mqtt_tree(
    *,
    publish: dict[str, Any] | None,
    probe: dict[str, Any],
    monitor_feed_connected: bool,
    monitor_feed_error: str | None,
    mqtt_cfg: MqttConfig,
    monitor_cfg: NetworkMonitorConfig,
    now: datetime | None = None,
) -> dict[str, Any]:
    """publisher 대기열 → 브로커 PUBACK → viewer 구독 순서의 MQTT 발행 구간 트리. 네트워크 접근은 없다."""
    now = now or datetime.now(timezone.utc)
    body = (publish or {}).get("payload") or {}
    age = _age_s((publish or {}).get("receivedAt"), now)
    stale = publish is None or age is None or age > monitor_cfg.stale_after_s
    window = body.get("publish") or {}
    offers = body.get("offers") or {}
    flush = body.get("flush") or {}
    broker_probe = body.get("probe") or {}
    totals = body.get("totals") or {}

    # --- publisher: 대기열 + PUBACK
    total_ms = window.get("totalMs")
    nominal_ms = int(body.get("nominalMs") or monitor_cfg.nominal_interval_ms)
    if publish is None:
        pub_status, pub_summary = "unknown", "publisher 발행 계측 토픽을 아직 받지 못했습니다 (publisher 를 새 코드로 재시작해야 합니다)"
    elif stale:
        pub_status = "unknown"
        pub_summary = f"계측이 {age:.0f}초째 갱신되지 않습니다 (publisher 중지 또는 브로커 단절)"
    elif not window.get("acks"):
        pub_status, pub_summary = "unknown", "구간 내 발행 없음 (값 변화가 없음)"
    else:
        # 덮어쓴 값(coalescedRatio)은 참고 수치로만 보여 주고 상태 판정에는 쓰지 않는다.
        pub_status = _latency_status(_p(total_ms, "p99"))
        if pub_status == "unknown":
            pub_status = "ok"
        pub_summary = (
            f"대기 p50 {_ms(_p(window.get('queueWaitMs'), 'p50'))}"
            f" · PUBACK p50 {_ms(_p(window.get('publishMs'), 'p50'))}"
            f" · 합계 p99 {_ms(_p(total_ms, 'p99'))}"
        )
    notes: list[str] = []
    if publish is not None and not stale:
        if int(totals.get("publishErrors") or 0):
            notes.append(f"발행 실패 {totals['publishErrors']}회")
    publisher = {
        "id": "mqtt-publisher",
        "kind": "mqtt-publisher",
        "label": "Publisher → 브로커 발행",
        "status": pub_status,
        "summary": pub_summary,
        "notes": notes,
        "publish": window,
        "flush": flush,
        "offers": offers,
        "outbound": body.get("outbound") or {},
        "totals": totals,
        "children": [],
    }

    # --- 브로커: publisher 자체 프로브 왕복
    rtt = broker_probe.get("rttMs")
    lost = int(broker_probe.get("lost") or 0)
    if publish is None or stale:
        broker_status, broker_summary = "unknown", "계측 없음"
    elif not rtt:
        broker_status, broker_summary = "unknown", "프로브 응답을 받지 못했습니다"
    else:
        broker_status = _latency_status(_p(rtt, "p99"))
        if lost and broker_status == "ok":
            broker_status = "warn"
        broker_summary = f"왕복 p50 {_ms(_p(rtt, 'p50'))} · p99 {_ms(_p(rtt, 'p99'))} · 유실 {lost}"
    broker = {
        "id": "mqtt-broker",
        "kind": "mqtt-broker",
        "label": f"MQTT 브로커 {mqtt_cfg.host}:{mqtt_cfg.port}",
        "status": broker_status,
        "summary": broker_summary,
        "probe": broker_probe,
        "children": [],
    }

    # --- viewer: 프로브를 받는 데 걸린 시간
    delay = probe.get("delayMs")
    if not monitor_feed_connected:
        viewer_status = "error"
        viewer_summary = f"viewer 가 브로커에 연결하지 못했습니다{f' ({monitor_feed_error})' if monitor_feed_error else ''}"
    elif not delay:
        viewer_status, viewer_summary = "unknown", "프로브를 아직 받지 못했습니다 (publisher 재시작 필요)"
    else:
        silent = probe.get("silentSeconds")
        if silent is not None and silent > monitor_cfg.stale_after_s:
            viewer_status, viewer_summary = "unknown", f"프로브가 {silent:.0f}초째 오지 않습니다"
        else:
            viewer_status = _latency_status(_p(delay, "p99"))
            viewer_summary = (
                f"발행 → viewer p50 {_ms(_p(delay, 'p50'))} · p99 {_ms(_p(delay, 'p99'))} · 유실 {int(probe.get('lost') or 0)}"
            )
    viewer = {
        "id": "mqtt-viewer",
        "kind": "mqtt-viewer",
        "label": "AAS viewer 구독",
        "status": viewer_status,
        "summary": viewer_summary,
        "probe": probe,
        "children": [],
    }

    # --- 장비별 발행 주기: 브로커에 실제로 올라간 SourceTimestamp 간격
    device_nodes = []
    for window_body in body.get("devices") or []:
        status, summary, device_notes = device_verdict(window_body, nominal_ms)
        if publish is None or stale:
            status, summary, device_notes = "unknown", "계측 없음", []
        device_nodes.append(
            {
                "id": f"mqtt-device:{window_body.get('id')}",
                "kind": "mqtt-device",
                "label": window_body.get("device") or window_body.get("id"),
                "status": status,
                "summary": summary,
                "notes": device_notes,
                "wildcard": window_body.get("wildcard"),
                "package": window_body.get("package"),
                "window": window_body,
                "nominalMs": nominal_ms,
                "children": [],
            }
        )
    known = [node["status"] for node in device_nodes if node["status"] != "unknown"]
    if publish is None or stale:
        devices_status, devices_summary = "unknown", "계측 없음"
    elif not device_nodes:
        devices_status, devices_summary = "unknown", "발행된 장비가 아직 없습니다"
    else:
        devices_status = _worst(known) if known else "unknown"
        devices_summary = f"{len(device_nodes)}개 장비 · 발행 중 {len(known)}개 · SSOT {nominal_ms} ms"
    devices = {
        "id": "mqtt-devices",
        "kind": "mqtt-devices",
        "label": "장비별 발행 주기",
        "status": devices_status,
        "summary": devices_summary,
        "children": device_nodes,
    }

    root = {
        "id": "mqtt-path",
        "kind": "path",
        "label": "MQTT 발행 경로",
        "status": _worst([devices_status, pub_status, broker_status, viewer_status]),
        "summary": "장비별 발행 주기 · publisher 대기열 → 브로커 PUBACK → viewer 구독",
        "children": [devices, publisher, broker, viewer],
    }
    return {
        "generatedAt": now.isoformat().replace("+00:00", "Z"),
        "monitor": {
            "topic": monitor_topic(mqtt_cfg.topic_prefix, MQTT_PUBLISH_MONITOR),
            "feedConnected": monitor_feed_connected,
            "feedError": monitor_feed_error,
            "receivedAt": (publish or {}).get("receivedAt"),
            "publishedAt": body.get("updatedAt"),
            "ageSeconds": round(age, 1) if age is not None else None,
            "stale": stale,
            "staleAfterSeconds": monitor_cfg.stale_after_s,
        },
        "windowSeconds": body.get("windowSeconds") or monitor_cfg.window_s,
        "nominalMs": nominal_ms,
        "thresholds": {
            "latencyWarnMs": MQTT_WARN_MS,
            "latencyErrorMs": MQTT_ERROR_MS,
            "deviceOffGridWarn": DEVICE_OFF_GRID_WARN,
            "deviceOffGridError": DEVICE_OFF_GRID_ERROR,
            "nominalMs": nominal_ms,
        },
        "tree": root,
    }


def _worst(statuses: list[str]) -> str:
    for level in ("error", "warn", "unknown"):
        if level in statuses:
            return level
    return "ok"


# ---------------------------------------------------------------------- API


def _tracker(request: Request) -> MonitorTracker:
    tracker = getattr(request.app.state, "monitor_tracker", None)
    return tracker if isinstance(tracker, MonitorTracker) else MonitorTracker()


def _health(request: Request) -> WorkerHealthTracker | None:
    tracker = getattr(request.app.state, "worker_health", None)
    return tracker if isinstance(tracker, WorkerHealthTracker) else None


def network_tree_view(request: Request, scope: str = "all") -> dict[str, Any]:
    feed = getattr(request.app.state, "network_feed", None)
    health = _health(request)
    app_settings = getattr(request.app.state, "settings", settings)
    return build_network_tree(
        cadence=_tracker(request).get(OPCUA_CADENCE_MONITOR),
        publisher_health=health.get("publisher") if health is not None else None,
        monitor_feed_connected=bool(getattr(feed, "connected", False)),
        monitor_feed_error=getattr(feed, "last_error", None),
        live_source="mqtt" if app_settings.mqtt.enabled else "opcua",
        mqtt_cfg=app_settings.mqtt,
        monitor_cfg=app_settings.network_monitor,
        scope=scope,
    )


def mqtt_publish_view(request: Request) -> dict[str, Any]:
    feed = getattr(request.app.state, "network_feed", None)
    app_settings = getattr(request.app.state, "settings", settings)
    probes = getattr(feed, "probes", None)
    return build_mqtt_tree(
        publish=_tracker(request).get(MQTT_PUBLISH_MONITOR),
        probe=probes.snapshot() if isinstance(probes, ProbeStats) else ProbeStats().snapshot(),
        monitor_feed_connected=bool(getattr(feed, "connected", False)),
        monitor_feed_error=getattr(feed, "last_error", None),
        mqtt_cfg=app_settings.mqtt,
        monitor_cfg=app_settings.network_monitor,
    )


@router.get("/tree")
async def network_tree(request: Request, scope: str = Query("all", pattern="^(all|opcua)$")) -> dict[str, Any]:
    """엣지 OPC-UA → publisher → 브로커 → viewer 트리와 구간별 상태. ``scope=opcua`` 는 publisher 콜백까지만."""
    return network_tree_view(request, scope)


@router.get("/mqtt-publish")
async def mqtt_publish(request: Request) -> dict[str, Any]:
    """MQTT 발행 구간(대기열 → 브로커 PUBACK → viewer 구독) 트리와 구간별 상태."""
    return mqtt_publish_view(request)


@router.get("/opcua-cadence")
async def opcua_cadence(request: Request) -> dict[str, Any]:
    """publisher 가 마지막으로 올린 OPC-UA 수신 주기 계측 원본."""
    item = _tracker(request).get(OPCUA_CADENCE_MONITOR)
    app_settings = getattr(request.app.state, "settings", settings)
    age = _age_s((item or {}).get("receivedAt"), datetime.now(timezone.utc))
    return {
        "available": item is not None,
        "receivedAt": (item or {}).get("receivedAt"),
        "ageSeconds": round(age, 1) if age is not None else None,
        "stale": item is None or age is None or age > app_settings.network_monitor.stale_after_s,
        "snapshot": (item or {}).get("payload"),
    }
