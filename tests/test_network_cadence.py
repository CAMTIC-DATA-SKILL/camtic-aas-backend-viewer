import json
from datetime import datetime, timedelta, timezone

from app.mqtt_messages import PublishPoint, index_by_node
from app.opc_ua.client import DataChange
from core.health import (
    MonitorTracker,
    is_system_topic,
    monitor_topic,
    monitor_wildcard,
    parse_monitor_topic,
)
from publisher.cadence import OpcUaCadenceMonitor
from publisher.outbound import TopicOutbound
from publisher.service import queue_change

PKG = "Hyundai_HH7_AAS_Template_v0.3"
T0 = datetime(2026, 11, 30, 5, 0, 0, tzinfo=timezone.utc)
NODES = ("n1", "n2", "n3")


class Clock:
    def __init__(self) -> None:
        self.wall = T0.timestamp()
        self.mono = 1000.0

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


def _change(node: str, source: datetime | None, *, server: datetime | None = None, value: float = 0.0) -> DataChange:
    return DataChange(
        node_id=node,
        value=value,
        status="Good",
        is_good=True,
        source_timestamp=source,
        server_timestamp=server,
        status_code=0,
    )


def _feed(offsets_ms, *, nodes=NODES, period_ms=100.0, delay_ms=50.0, server_lag_ms=None, window_s=600.0):
    """수집기가 offsets_ms(틱 번호) 시점에 찍은 스캔을 그 시각 + delay_ms 에 도착시킨다."""
    clock = Clock()
    monitor = OpcUaCadenceMonitor(nominal_ms=100, window_s=window_s, clock=lambda: clock.wall, monotonic=lambda: clock.mono)
    # 구독 직후 초기 알림 (오래된 SourceTimestamp)
    for node in nodes:
        monitor.record(PKG, _change(node, T0 - timedelta(hours=5)))
    for tick in offsets_ms:
        source = T0 + timedelta(milliseconds=tick * period_ms)
        server = source + timedelta(milliseconds=server_lag_ms) if server_lag_ms is not None else None
        arrival = T0.timestamp() + tick * period_ms / 1000 + delay_ms / 1000
        clock.wall = arrival
        clock.mono = 1000.0 + (arrival - T0.timestamp())
        for node in nodes:
            monitor.record(PKG, _change(node, source, server=server))
    return monitor


def _window(monitor: OpcUaCadenceMonitor) -> dict:
    return monitor.snapshot()["packages"][PKG]["window"]


def test_every_tick_arrives_is_a_full_arrival_ratio():
    window = _window(_feed(range(1, 51)))
    assert window["scans"] == 50
    assert window["arrivalRatio"] == 1.0
    assert window["missingTicks"] == 0
    assert window["intervalHistogram"] == {"1": 49, "2": 0, "3": 0, "4": 0, "5+": 0, "offGrid": 0}
    assert window["scanHz"] == 10.0
    assert abs(window["driftPpm"]) < 1


def test_missing_ticks_are_counted_from_the_gap_multiples():
    # 틱 1,2,4,5,8 도착 → 간격 1,2,1,3 틱
    window = _window(_feed([1, 2, 4, 5, 8]))
    assert window["intervalHistogram"]["1"] == 2
    assert window["intervalHistogram"]["2"] == 1
    assert window["intervalHistogram"]["3"] == 1
    assert window["missingTicks"] == 3
    assert window["arrivalRatio"] == round(4 / 7, 4)
    assert window["maxGapMs"] == 300.0


def test_a_slow_collector_clock_shows_up_as_phase_drift():
    window = _window(_feed(range(1, 101), period_ms=100.1))
    assert window["intervalHistogram"]["1"] == 99
    assert 990 <= window["driftPpm"] <= 1010
    assert 59 <= window["driftMsPerMin"] <= 61
    assert window["periodMs"] == 100.1


def test_gaps_that_are_not_a_multiple_of_the_nominal_are_off_grid():
    clock = Clock()
    monitor = OpcUaCadenceMonitor(nominal_ms=100, clock=lambda: clock.wall, monotonic=lambda: clock.mono)
    monitor.record(PKG, _change("n1", T0 - timedelta(hours=1)))
    for offset_ms in (0, 100, 250, 350):
        clock.advance(0.1)
        monitor.record(PKG, _change("n1", T0 + timedelta(milliseconds=offset_ms)))
    window = _window(monitor)
    assert window["intervalHistogram"]["offGrid"] == 1
    assert window["intervalHistogram"]["1"] == 2


def test_the_first_notification_after_subscribe_is_not_counted_as_cadence():
    monitor = _feed([1, 2, 3])
    package = monitor.snapshot()["packages"][PKG]
    assert package["totals"]["initial"] == 3
    assert package["totals"]["callbacks"] == 12
    # 5시간 전 초기값이 지연 통계를 오염시키지 않는다.
    assert package["window"]["delayMs"]["max"] == 50.0
    assert package["window"]["scans"] == 3


def test_delay_is_split_into_server_lag_and_network_lag():
    window = _window(_feed(range(1, 21), delay_ms=50.0, server_lag_ms=20.0))
    assert window["delayMs"]["p50"] == 50.0
    assert window["serverLagMs"]["p50"] == 20.0
    assert window["networkLagMs"]["p50"] == 30.0
    assert window["jitterMs"]["p99"] == 0.0


def test_a_lost_session_makes_the_next_notification_an_initial_value_again():
    clock = Clock()
    monitor = OpcUaCadenceMonitor(nominal_ms=100, clock=lambda: clock.wall, monotonic=lambda: clock.mono)
    monitor.record(PKG, _change("n1", T0))
    monitor.record(PKG, _change("n1", T0 + timedelta(milliseconds=100)))
    monitor.session_lost()
    monitor.record(PKG, _change("n1", T0 + timedelta(seconds=30)))
    package = monitor.snapshot()["packages"][PKG]
    assert package["totals"]["initial"] == 2
    assert package["window"]["scans"] == 1  # 끊김 앞뒤가 30초짜리 간격으로 이어지지 않는다.
    assert monitor.snapshot()["session"]["connected"] is False


def test_samples_older_than_the_window_drop_out():
    clock = Clock()
    monitor = OpcUaCadenceMonitor(nominal_ms=100, window_s=10, clock=lambda: clock.wall, monotonic=lambda: clock.mono)
    monitor.record(PKG, _change("n1", T0 - timedelta(hours=1)))
    monitor.record(PKG, _change("n1", T0))
    assert _window(monitor)["scans"] == 1
    clock.advance(11)
    assert _window(monitor)["scans"] == 0
    assert monitor.snapshot()["sinceLastCallbackS"] == 11.0


def test_missing_source_timestamp_and_non_advancing_values_are_counted_apart():
    monitor = OpcUaCadenceMonitor(nominal_ms=100)
    monitor.record(PKG, _change("n1", T0))
    monitor.record(PKG, _change("n1", T0))  # 같은 시각이 다시 옴
    monitor.record(PKG, _change("n1", None))
    totals = monitor.snapshot()["packages"][PKG]["totals"]
    assert totals["nonAdvancing"] == 1
    assert totals["noSourceTimestamp"] == 1
    assert monitor.snapshot()["packages"][PKG]["window"]["scans"] == 0


def test_snapshot_is_json_serializable_and_empty_windows_are_none():
    monitor = OpcUaCadenceMonitor(nominal_ms=100)
    monitor.bind_plan({PKG: 17})
    body = json.loads(json.dumps(monitor.snapshot({"coalesced": 0})))
    window = body["packages"][PKG]["window"]
    assert body["packages"][PKG]["plannedNodes"] == 17
    assert window["arrivalRatio"] is None and window["delayMs"] is None
    assert body["sinceLastCallbackS"] is None


def _index(topic: str = "aas/pkg/a"):
    return index_by_node(
        [PublishPoint(topic=topic, package_id=PKG, path="a", node_id="n1")]
    )


def test_queue_change_counts_dedupe_and_coalescing_before_mqtt():
    clock = Clock()
    monitor = OpcUaCadenceMonitor(nominal_ms=100, clock=lambda: clock.wall, monotonic=lambda: clock.mono)
    outbound = TopicOutbound(monitor)
    index = _index()

    queue_change(outbound, index, _change("n1", T0, value=1.0), monitor)  # 초기 알림, 대기열에 올림
    queue_change(outbound, index, _change("n1", T0 + timedelta(milliseconds=100), value=1.0), monitor)  # 같은 값 → 중복 제거
    queue_change(outbound, index, _change("n1", T0 + timedelta(milliseconds=200), value=2.0), monitor)  # 대기 중 값을 덮어씀

    totals = monitor.snapshot(outbound.stats())["packages"][PKG]["totals"]
    assert totals["callbacks"] == 3
    assert totals["deduped"] == 1
    assert totals["offered"] == 2
    assert totals["coalesced"] == 1
    assert outbound.stats()["coalesced"] == 1


def test_queue_change_without_a_monitor_behaves_as_before():
    outbound = TopicOutbound()
    queue_change(outbound, _index(), _change("n1", T0, value=1.0))
    assert outbound.stats()["pendingTopics"] == 1


def test_monitor_topics_live_under_sys_and_are_not_data_topics():
    topic = monitor_topic("aas", "opcua-cadence")
    assert topic == "aas/_sys/monitor/opcua-cadence"
    assert monitor_wildcard("aas") == "aas/_sys/monitor/+"
    assert is_system_topic(topic, "aas")
    assert parse_monitor_topic(topic, "aas") == "opcua-cadence"
    assert parse_monitor_topic("aas/_sys/health/publisher", "aas") is None
    assert parse_monitor_topic("other/_sys/monitor/x", "aas") is None


def test_monitor_tracker_keeps_the_latest_snapshot_and_drops_on_empty_retain():
    tracker = MonitorTracker()
    assert tracker.get("opcua-cadence") is None
    assert tracker.update("opcua-cadence", b'{"schema":1}')
    item = tracker.get("opcua-cadence")
    assert item["payload"] == {"schema": 1} and item["receivedAt"].endswith("Z")
    assert not tracker.update("opcua-cadence", b"not json")
    assert tracker.get("opcua-cadence") is not None
    assert not tracker.update("opcua-cadence", b"")
    assert tracker.get("opcua-cadence") is None
