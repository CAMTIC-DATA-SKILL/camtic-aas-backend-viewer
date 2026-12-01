import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.network_monitor import NetworkMonitorFeed, ProbeStats, build_mqtt_tree, build_network_tree
from config import MqttConfig, NetworkMonitorConfig, resolve_storage, settings
from core.health import MonitorTracker, parse_probe_topic, probe_topic, probe_wildcard, is_system_topic
from publisher.outbound import TopicOutbound
from publisher.publish_stats import MqttPublishMonitor

NOW = datetime(2026, 11, 30, 7, 0, 0, tzinfo=timezone.utc)
MQTT = MqttConfig(host="10.0.0.5", port=1883, topic_prefix="aas")
CFG = NetworkMonitorConfig()


class Clock:
    def __init__(self) -> None:
        self.wall = 1_800_000_000.0
        self.mono = 500.0

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


def _monitor(clock: Clock, window_s: float = 60.0) -> MqttPublishMonitor:
    return MqttPublishMonitor(window_s=window_s, clock=lambda: clock.wall, monotonic=lambda: clock.mono)


# ------------------------------------------------------------------ MqttPublishMonitor


def test_ack_splits_queue_wait_and_puback_and_adds_them_up():
    clock = Clock()
    monitor = _monitor(clock)
    for _ in range(10):
        clock.advance(1)
        monitor.note_ack(queue_wait_ms=30.0, publish_ms=12.0, source_us=None)
    publish = monitor.snapshot()["publish"]
    assert publish["acks"] == 10
    assert publish["queueWaitMs"]["p50"] == 30.0
    assert publish["publishMs"]["p99"] == 12.0
    assert publish["totalMs"]["p50"] == 42.0
    assert publish["sourceToAckMs"] is None
    assert publish["msgPerSec"] == round(10 / 9, 2)


def test_source_to_ack_uses_the_wall_clock_against_the_source_timestamp():
    clock = Clock()
    monitor = _monitor(clock)
    source_us = round((clock.wall - 0.250) * 1_000_000)  # 값이 찍힌 지 250 ms 뒤에 브로커가 받음
    monitor.note_ack(queue_wait_ms=5, publish_ms=5, source_us=source_us)
    assert monitor.snapshot()["publish"]["sourceToAckMs"]["p50"] == pytest.approx(250.0, abs=0.01)


def test_offers_report_the_coalesced_ratio_and_flushes_report_batch_size():
    clock = Clock()
    monitor = _monitor(clock)
    for coalesced in (False, False, True, False):
        monitor.note_offer(coalesced)
    monitor.note_flush(17, 40.0)
    monitor.note_flush(3, 8.0)
    body = monitor.snapshot()
    assert body["offers"] == {"count": 4, "coalesced": 1, "coalescedRatio": 0.25}
    assert body["flush"]["count"] == 2
    assert body["flush"]["topics"]["max"] == 17.0
    assert body["flush"]["durationMs"]["p99"] == 40.0


def test_probe_round_trip_is_measured_on_the_monotonic_clock():
    clock = Clock()
    monitor = _monitor(clock)
    payload = json.loads(monitor.next_probe())
    assert payload["seq"] == 1 and payload["sentUs"] > 0
    clock.advance(0.0042)
    assert monitor.note_probe_received(1) == pytest.approx(4.2, abs=0.01)
    assert monitor.note_probe_received(1) is None  # 같은 프로브가 두 번 오지 않음
    probe = monitor.snapshot()["probe"]
    assert probe["sent"] == 1 and probe["received"] == 1 and probe["lost"] == 0
    assert probe["rttMs"]["p50"] == pytest.approx(4.2, abs=0.01)


def test_a_probe_that_never_returns_is_counted_lost():
    clock = Clock()
    monitor = _monitor(clock)
    monitor.next_probe()
    clock.advance(6)
    assert monitor.snapshot()["probe"]["lost"] == 1
    monitor.next_probe()  # 오래된 프로브는 정리되며 유실로 확정
    assert monitor.snapshot()["probe"]["lost"] == 1
    assert monitor.probes_sent == 2


def test_samples_older_than_the_window_drop_out_and_snapshot_is_json():
    clock = Clock()
    monitor = _monitor(clock, window_s=10)
    monitor.note_ack(queue_wait_ms=1, publish_ms=1, source_us=None)
    monitor.note_offer(True)
    clock.advance(11)
    body = json.loads(json.dumps(monitor.snapshot({"coalesced": 3})))
    assert body["publish"]["acks"] == 0 and body["publish"]["totalMs"] is None
    assert body["offers"]["count"] == 0 and body["offers"]["coalescedRatio"] is None
    assert body["totals"]["acks"] == 1  # 누적값은 유지
    assert body["outbound"] == {"coalesced": 3}


# ------------------------------------------------------------------ TopicOutbound 계측


class FakeClient:
    """aiomqtt.Client 흉내. publish 마다 지연을 주고, 프로브 토픽은 구독자에게 되돌려 준다."""

    def __init__(self, publish_delay: float = 0.0, fail_on: str | None = None) -> None:
        self.publish_delay = publish_delay
        self.fail_on = fail_on
        self.published: list[tuple[str, str]] = []
        self.subscribed: list[str] = []
        self._inbox: asyncio.Queue = asyncio.Queue()

    async def subscribe(self, topic: str, qos: int = 0) -> None:
        self.subscribed.append(topic)

    async def publish(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> None:
        if self.fail_on == topic:
            raise RuntimeError("broker gone")
        await asyncio.sleep(self.publish_delay)
        self.published.append((topic, payload))
        if topic in self.subscribed:
            self._inbox.put_nowait(type("Msg", (), {"topic": topic, "payload": payload.encode()})())

    @property
    def messages(self):
        async def iterate():
            while True:
                yield await self._inbox.get()

        return iterate()


def test_flush_measures_queue_wait_puback_and_batch_for_real_values():
    async def run() -> None:
        stats = MqttPublishMonitor()
        outbound = TopicOutbound(None, 5.0, stats)
        now_us = round(time.time() * 1_000_000)
        outbound.offer("aas/a", "{}", "1", source_us=now_us - 200_000)
        outbound.offer("aas/b", "{}", "1", source_us=now_us - 200_000)
        await asyncio.sleep(0.06)  # 대기열에서 기다림
        client = FakeClient(publish_delay=0.02)
        await outbound._flush(client)
        body = stats.snapshot(outbound.stats())
        assert [t for t, _p in client.published] == ["aas/a", "aas/b"]
        assert body["publish"]["acks"] == 2
        assert body["publish"]["queueWaitMs"]["p50"] >= 55
        assert body["publish"]["publishMs"]["p50"] >= 18
        assert body["publish"]["sourceToAckMs"]["p50"] >= 270  # 200 + 60 + 20
        assert body["flush"]["topics"]["max"] == 2.0
        assert body["flush"]["durationMs"]["max"] >= 38  # 두 건을 순서대로 기다림
        assert outbound.stats()["pendingTopics"] == 0

    asyncio.run(run())


def test_a_value_that_overwrites_a_waiting_one_measures_from_the_new_offer():
    async def run() -> None:
        stats = MqttPublishMonitor()
        outbound = TopicOutbound(None, 5.0, stats)
        outbound.offer("aas/a", "{}", "old")
        await asyncio.sleep(0.15)
        assert outbound.offer("aas/a", "{}", "new") is True
        await outbound._flush(FakeClient())
        body = stats.snapshot()
        assert body["offers"] == {"count": 2, "coalesced": 1, "coalescedRatio": 0.5}
        assert body["publish"]["queueWaitMs"]["max"] < 100  # 150 ms 전의 옛 값이 아니라 새 값 기준

    asyncio.run(run())


def test_a_failed_publish_is_counted_and_keeps_the_value_pending():
    async def run() -> None:
        stats = MqttPublishMonitor()
        outbound = TopicOutbound(None, 5.0, stats)
        outbound.offer("aas/a", "{}", "1")
        with pytest.raises(RuntimeError):
            await outbound._flush(FakeClient(fail_on="aas/a"))
        assert stats.snapshot()["totals"]["publishErrors"] == 1
        assert outbound.stats()["pendingTopics"] == 1
        assert stats.snapshot()["publish"]["acks"] == 0

    asyncio.run(run())


def test_probe_loop_and_reader_report_the_broker_round_trip():
    async def run() -> None:
        stats = MqttPublishMonitor()
        outbound = TopicOutbound(None, 5.0, stats, probe_interval_s=0.2)
        client = FakeClient(publish_delay=0.01)
        stop = asyncio.Event()
        tasks = [
            asyncio.create_task(outbound._probe_reader(client, MQTT)),
            asyncio.create_task(outbound._probe_loop(client, MQTT, stop)),
        ]
        await asyncio.sleep(0.7)
        stop.set()
        tasks[0].cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert client.subscribed == [probe_topic("aas", "publisher")]
        probe = stats.snapshot()["probe"]
        assert probe["received"] >= 3
        assert 8 <= probe["rttMs"]["p50"] < 100
        assert probe["lost"] == 0

    asyncio.run(run())


def test_initial_values_are_kept_out_of_the_source_to_ack_statistics():
    from app.mqtt_messages import PublishPoint, index_by_node
    from app.opc_ua.client import DataChange
    from publisher.cadence import OpcUaCadenceMonitor
    from publisher.service import queue_change

    async def run() -> None:
        cadence = OpcUaCadenceMonitor(nominal_ms=100)
        stats = MqttPublishMonitor()
        outbound = TopicOutbound(cadence, 5.0, stats)
        index = index_by_node([PublishPoint(package_id="pkg", node_id="n1", topic="aas/pkg/a", path="a")])
        now = datetime.now(timezone.utc)
        # 구독 직후 3시간 전 값 → 통계에서 제외
        queue_change(outbound, index, DataChange("n1", 1.0, "Good", True, now - timedelta(hours=3), None), cadence)
        await outbound._flush(FakeClient())
        assert stats.snapshot()["publish"]["acks"] == 1
        assert stats.snapshot()["publish"]["sourceToAckMs"] is None
        # 다음 알림부터는 포함
        queue_change(outbound, index, DataChange("n1", 2.0, "Good", True, now - timedelta(seconds=0.2), None), cadence)
        await outbound._flush(FakeClient())
        source_to_ack = stats.snapshot()["publish"]["sourceToAckMs"]
        assert source_to_ack is not None and 150 < source_to_ack["max"] < 2000

    asyncio.run(run())


def test_offer_without_monitor_or_source_still_works():
    outbound = TopicOutbound()
    assert outbound.offer("aas/a", "{}", "1") is False
    asyncio.run(outbound._flush(FakeClient()))
    assert outbound.stats()["publishedMessages"] == 1


# ------------------------------------------------------------------ viewer: 프로브 수신


def _probe_payload(seq: int, sent_ago_ms: float, clock: Clock, pid: int = 7) -> str:
    return json.dumps({"seq": seq, "sentUs": round((clock.wall - sent_ago_ms / 1000) * 1_000_000), "pid": pid})


def test_probe_stats_measure_publish_to_viewer_delay_and_count_gaps():
    clock = Clock()
    stats = ProbeStats(clock=lambda: clock.wall, monotonic=lambda: clock.mono)
    assert stats.record(_probe_payload(1, 8, clock))
    clock.advance(1)
    assert stats.record(_probe_payload(2, 12, clock))
    clock.advance(3)
    assert stats.record(_probe_payload(5, 10, clock))  # 3, 4 유실
    body = stats.snapshot()
    assert body["received"] == 3 and body["lost"] == 2
    assert body["delayMs"]["p50"] == pytest.approx(10.0, abs=0.01)
    assert body["silentSeconds"] == 0.0


def test_probe_stats_reset_on_publisher_restart_and_reject_garbage():
    clock = Clock()
    stats = ProbeStats(clock=lambda: clock.wall, monotonic=lambda: clock.mono)
    stats.record(_probe_payload(40, 5, clock, pid=1))
    stats.record(_probe_payload(1, 5, clock, pid=2))  # 재시작: 번호가 작아져도 유실 아님
    assert stats.lost == 0
    assert stats.record(b"not json") is False
    assert stats.record(json.dumps({"seq": 1})) is False
    assert stats.received == 2


def test_probe_topics_are_system_topics_and_the_feed_routes_them():
    topic = probe_topic("aas", "publisher")
    assert topic == "aas/_sys/probe/publisher" and probe_wildcard("aas") == "aas/_sys/probe/+"
    assert is_system_topic(topic, "aas") and parse_probe_topic(topic, "aas") == "publisher"
    assert parse_probe_topic("aas/_sys/monitor/publisher", "aas") is None
    clock = Clock()
    feed = NetworkMonitorFeed(MQTT, MonitorTracker(), probes=ProbeStats(clock=lambda: clock.wall))
    feed.handle_message(topic, _probe_payload(1, 5, clock))
    assert feed.probes.received == 1


# ------------------------------------------------------------------ MQTT 발행 트리


def _iso(seconds_ago: float) -> str:
    return (NOW - timedelta(seconds=seconds_ago)).isoformat().replace("+00:00", "Z")


def _device_window(device="HH7", *, package="Hyundai_HH7_AAS_Template_v0.3", messages=270, scans=175, **extra) -> dict:
    window = {
        "id": f"{package}/{device}",
        "package": package,
        "device": device,
        "wildcard": f"aas/{package}/{device}/#",
        "messages": messages,
        "topics": 4,
        "continuousTopics": 2,
        "scans": scans,
        "scanHz": 5.8,
        "changedTickRatio": 0.58,
        "intervalHistogram": {"1": 96, "2": 47, "3": 23, "4": 4, "5+": 4, "offGrid": 0},
        "offGridRatio": 0.0,
        "periodMs": 100.02,
        "driftPpm": 200.0,
        "driftMsPerMin": 12.0,
        "scanIntervalMs": {"p50": 100.0, "p90": 200.0, "p99": 400.0, "max": 700.0},
        "topicIntervalMs": {"p50": 100.0, "p90": 300.0, "p99": 600.0, "max": 900.0},
        "maxGapMs": 700.0,
        "topTopics": [{"topic": "RobotKinematicState/JointSpeed/J6", "count": 92, "intervalMs": {"p50": 100.0, "p90": 200.0, "max": 400.0}}],
    }
    window.update(extra)
    return window


def _publish_snapshot(*, total_p99=20.0, ratio=0.0, rtt_p99=3.0, lost=0, acks=300, errors=0, devices=None) -> dict:
    return {
        "schema": 1,
        "windowSeconds": 60,
        "nominalMs": 100,
        "devices": [_device_window()] if devices is None else devices,
        "updatedAt": _iso(1),
        "publish": {
            "acks": acks,
            "msgPerSec": 5.0,
            "queueWaitMs": {"p50": 4.0, "p95": 10.0, "p99": 12.0, "max": 15.0},
            "publishMs": {"p50": 3.0, "p95": 6.0, "p99": 8.0, "max": 9.0},
            "totalMs": {"p50": 7.0, "p95": 16.0, "p99": total_p99, "max": 30.0},
            "sourceToAckMs": {"p50": 120.0, "p95": 200.0, "p99": 260.0, "max": 300.0},
        },
        "flush": {"count": 20, "topics": {"p50": 3.0, "p99": 17.0, "max": 17.0}, "durationMs": {"p50": 9.0, "p99": 50.0, "max": 60.0}},
        "offers": {"count": 400, "coalesced": int(400 * ratio), "coalescedRatio": ratio},
        "probe": {"rttMs": {"p50": 1.0, "p95": 2.0, "p99": rtt_p99, "max": 4.0}, "samples": 60, "sent": 60, "received": 60 - lost, "lost": lost},
        "totals": {"acks": 5000, "publishErrors": errors},
        "outbound": {"publishedMessages": 5000, "pendingTopics": 0, "coalesced": 0},
    }


def _probe_view(p99=4.0, lost=0, silent=1.0) -> dict:
    return {"samples": 55, "received": 55, "lost": lost, "delayMs": {"p50": 2.0, "p95": 3.0, "p99": p99, "max": p99}, "silentSeconds": silent}


def _mqtt_tree(snapshot, *, age=2.0, probe=None, feed=True):
    publish = None if snapshot is None else {"payload": snapshot, "receivedAt": _iso(age)}
    return build_mqtt_tree(
        publish=publish,
        probe=probe if probe is not None else _probe_view(),
        monitor_feed_connected=feed,
        monitor_feed_error=None if feed else "ConnectionRefusedError",
        mqtt_cfg=MQTT,
        monitor_cfg=CFG,
        now=NOW,
    )


def _node(tree: dict, node_id: str) -> dict:
    return next(child for child in tree["tree"]["children"] if child["id"] == node_id)


def test_mqtt_tree_follows_publish_path_and_is_ok_when_everything_is_fast():
    tree = _mqtt_tree(_publish_snapshot())
    assert [c["id"] for c in tree["tree"]["children"]] == ["mqtt-devices", "mqtt-publisher", "mqtt-broker", "mqtt-viewer"]
    assert tree["tree"]["status"] == "ok"
    assert "합계 p99 20.0 ms" in _node(tree, "mqtt-publisher")["summary"]
    assert tree["monitor"]["topic"] == "aas/_sys/monitor/mqtt-publish"


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"total_p99": 49.9}, "ok"),
        ({"total_p99": 50.0}, "warn"),
        ({"total_p99": 100.0}, "error"),
        # 덮어쓴 값은 참고 수치다. 비율이 높아도 상태를 올리지 않는다.
        ({"ratio": 0.0}, "ok"),
        ({"ratio": 0.3}, "ok"),
    ],
)
def test_publisher_status_follows_latency_and_ignores_the_overwrite_ratio(kwargs, expected):
    assert _node(_mqtt_tree(_publish_snapshot(**kwargs)), "mqtt-publisher")["status"] == expected


def test_publish_errors_are_explained_and_overwrites_are_only_carried_as_data():
    node = _node(_mqtt_tree(_publish_snapshot(ratio=0.0486, errors=2)), "mqtt-publisher")
    assert any("발행 실패 2회" in note for note in node["notes"])
    assert not any("덮어" in note for note in node["notes"])
    assert "덮어" not in node["summary"]
    assert node["offers"]["coalescedRatio"] == 0.0486


def test_broker_status_uses_probe_round_trip_and_loss():
    assert _node(_mqtt_tree(_publish_snapshot(rtt_p99=3.0)), "mqtt-broker")["status"] == "ok"
    assert _node(_mqtt_tree(_publish_snapshot(rtt_p99=60.0)), "mqtt-broker")["status"] == "warn"
    assert _node(_mqtt_tree(_publish_snapshot(rtt_p99=120.0)), "mqtt-broker")["status"] == "error"
    lossy = _node(_mqtt_tree(_publish_snapshot(lost=2)), "mqtt-broker")
    assert lossy["status"] == "warn" and "유실 2" in lossy["summary"]


def test_viewer_node_reports_probe_delay_and_connection():
    assert _node(_mqtt_tree(_publish_snapshot()), "mqtt-viewer")["status"] == "ok"
    slow = _node(_mqtt_tree(_publish_snapshot(), probe=_probe_view(p99=150.0)), "mqtt-viewer")
    assert slow["status"] == "error"
    quiet = _node(_mqtt_tree(_publish_snapshot(), probe=_probe_view(silent=40.0)), "mqtt-viewer")
    assert quiet["status"] == "unknown"
    down = _node(_mqtt_tree(_publish_snapshot(), feed=False), "mqtt-viewer")
    assert down["status"] == "error" and "ConnectionRefusedError" in down["summary"]


def test_missing_stale_and_empty_snapshots_are_unknown_not_ok():
    none = _mqtt_tree(None, probe={"samples": 0, "received": 0, "lost": 0, "delayMs": None, "silentSeconds": None})
    assert "재시작" in _node(none, "mqtt-publisher")["summary"]
    assert none["tree"]["status"] == "unknown"
    stale = _mqtt_tree(_publish_snapshot(), age=90.0)
    assert stale["monitor"]["stale"] is True
    assert _node(stale, "mqtt-publisher")["status"] == "unknown"
    assert _node(stale, "mqtt-broker")["status"] == "unknown"
    idle = _mqtt_tree(_publish_snapshot(acks=0))
    assert _node(idle, "mqtt-publisher")["status"] == "unknown"


def test_opcua_scope_stops_at_the_publisher_callback():
    tree = build_network_tree(
        cadence=None,
        publisher_health={"status": "online", "receivedAt": _iso(1)},
        monitor_feed_connected=True,
        monitor_feed_error=None,
        live_source="mqtt",
        mqtt_cfg=MQTT,
        monitor_cfg=CFG,
        now=NOW,
        scope="opcua",
    )
    assert [c["id"] for c in tree["tree"]["children"]] == ["edge", "publisher"]
    assert tree["tree"]["label"] == "OPC-UA 통신"


# ------------------------------------------------------------------ API


def _client(tmp_path: Path) -> TestClient:
    custom = replace(
        settings,
        storage=resolve_storage(tmp_path / "data"),
        manufacturing=replace(settings.manufacturing, enabled=False, auto_connect_opcua=False),
        mqtt=replace(settings.mqtt, enabled=False),
    )
    return TestClient(create_app(custom))


def test_api_returns_the_mqtt_publish_tree_and_scoped_opcua_tree(tmp_path: Path):
    client = _client(tmp_path)
    client.app.state.monitor_tracker.update("mqtt-publish", json.dumps(_publish_snapshot()))
    body = client.get("/api/network/mqtt-publish").json()
    assert [c["id"] for c in body["tree"]["children"]] == ["mqtt-devices", "mqtt-publisher", "mqtt-broker", "mqtt-viewer"]
    assert body["monitor"]["stale"] is False
    assert body["thresholds"]["latencyWarnMs"] == 50.0

    scoped = client.get("/api/network/tree", params={"scope": "opcua"}).json()
    assert [c["id"] for c in scoped["tree"]["children"]] == ["edge", "publisher"]
    assert client.get("/api/network/tree", params={"scope": "bogus"}).status_code == 422


def test_api_without_a_publish_snapshot_is_unknown_not_an_error(tmp_path: Path):
    response = _client(tmp_path).get("/api/network/mqtt-publish")
    assert response.status_code == 200
    assert response.json()["tree"]["status"] in {"unknown", "error"}


# ------------------------------------------------------------------ 장비별 발행 주기


def _topic(device: str, leaf: str) -> str:
    return f"aas/Pkg_v1/{device}/{leaf}"


def _publish(monitor: MqttPublishMonitor, clock: Clock, topic: str, tick: int, base_us: int = 1_700_000_000_000_000) -> None:
    monitor.note_ack(queue_wait_ms=1, publish_ms=1, source_us=base_us + tick * 100_000, topic=topic)


def _device_monitor(clock: Clock) -> MqttPublishMonitor:
    return MqttPublishMonitor(
        window_s=60.0, nominal_ms=100, topic_prefix="aas", clock=lambda: clock.wall, monotonic=lambda: clock.mono
    )


def test_device_wildcard_groups_topics_per_device():
    from publisher.publish_stats import device_key

    assert device_key("aas/Pkg_v1/HH7/RobotKinematicState/JointSpeed/J1", "aas") == (
        "Pkg_v1/HH7",
        "RobotKinematicState/JointSpeed/J1",
    )
    assert device_key("aas/PLC (1)/PLC_AAS/AMR/InputAMR/Grip", "aas")[0] == "PLC (1)/PLC_AAS"
    assert device_key("other/Pkg/HH7/x/y", "aas")[0] == "other/Pkg"  # 접두사가 다르면 그대로 나눈다


def test_device_period_comes_from_published_source_timestamps_only():
    clock = Clock()
    monitor = _device_monitor(clock)
    # HH7: 매 틱 변하는 토픽 / 3틱마다 변하는 토픽. Doosan: 따로 센다.
    for tick in range(0, 200):
        clock.advance(0.1)
        _publish(monitor, clock, _topic("HH7", "Joint/J1"), tick)
        if tick % 3 == 0:
            _publish(monitor, clock, _topic("HH7", "Joint/J2"), tick)
        if tick % 10 == 0:
            _publish(monitor, clock, _topic("Doosan", "Joint/J1"), tick)
    devices = {d["device"]: d for d in monitor.snapshot()["devices"]}
    assert set(devices) == {"HH7", "Doosan"}

    hh7 = devices["HH7"]
    assert hh7["wildcard"] == "aas/Pkg_v1/HH7/#"
    assert hh7["messages"] == 200 + 67 and hh7["topics"] == 2
    assert hh7["periodMs"] == pytest.approx(100.0, abs=0.01)
    assert hh7["driftPpm"] == pytest.approx(0.0, abs=1.0)
    assert hh7["scans"] == 200 and hh7["intervalHistogram"]["1"] == 199
    assert hh7["continuousTopics"] == 1  # J1 만 매 틱 변함
    assert hh7["topTopics"][0] == {
        "topic": "Joint/J1",
        "count": 200,
        "intervalMs": {"p50": 100.0, "p90": 100.0, "max": 100.0},
    }

    doosan = devices["Doosan"]
    # 10틱마다 발행돼도 틱 격자에는 맞으므로 샘플링 주기는 100 ms 로 나온다. 토픽 갱신 간격은 1000 ms.
    assert doosan["periodMs"] == pytest.approx(100.0, abs=0.01)
    assert doosan["topicIntervalMs"]["p50"] == pytest.approx(1000.0)
    assert doosan["continuousTopics"] == 0
    assert doosan["changedTickRatio"] == pytest.approx(0.1, abs=0.01)


def test_device_drift_shows_when_the_collector_runs_slow():
    clock = Clock()
    monitor = _device_monitor(clock)
    for i in range(100):
        clock.advance(0.1)
        monitor.note_ack(
            queue_wait_ms=1, publish_ms=1, source_us=1_700_000_000_000_000 + i * 100_160, topic=_topic("HH7", "J1")
        )
    hh7 = monitor.snapshot()["devices"][0]
    assert hh7["periodMs"] == pytest.approx(100.16, abs=0.001)
    assert hh7["driftPpm"] == pytest.approx(1600.0, abs=1.0)


def test_initial_values_and_repeats_do_not_enter_the_device_stats():
    clock = Clock()
    monitor = _device_monitor(clock)
    monitor.note_ack(queue_wait_ms=1, publish_ms=1, source_us=None, topic=_topic("HH7", "J1"))  # 초기값
    assert monitor.snapshot()["devices"] == []
    _publish(monitor, clock, _topic("HH7", "J1"), 0)
    _publish(monitor, clock, _topic("HH7", "J1"), 0)  # 같은 시각 재발행(QoS 1 재전송 등)
    _publish(monitor, clock, _topic("HH7", "J1"), 1)
    hh7 = monitor.snapshot()["devices"][0]
    assert hh7["messages"] == 2 and hh7["scans"] == 2


def test_a_device_with_no_recent_publish_stays_listed_as_idle():
    clock = Clock()
    monitor = _device_monitor(clock)
    _publish(monitor, clock, _topic("PLC", "Grip"), 0)
    clock.advance(120)
    idle = monitor.snapshot()["devices"][0]
    assert idle["device"] == "PLC" and idle["messages"] == 0 and idle["periodMs"] is None
    json.dumps(monitor.snapshot())


def test_outbound_flush_feeds_device_stats_with_the_published_topic():
    async def scenario():
        clock = Clock()
        stats = MqttPublishMonitor(window_s=60.0, nominal_ms=100, topic_prefix="aas")
        outbound = TopicOutbound(publish_monitor=stats)
        topic = "aas/Pkg_v1/HH7/Joint/J1"

        class FakeClient:
            async def publish(self, **_kwargs):
                return None

        for tick in range(3):
            outbound.offer(topic, f"p{tick}", f"s{tick}", 1_700_000_000_000_000 + tick * 100_000)
            await outbound._flush(FakeClient())
        return stats.snapshot()["devices"][0]

    device = asyncio.run(scenario())
    assert device["device"] == "HH7" and device["scans"] == 3 and device["periodMs"] == pytest.approx(100.0)


def test_device_verdict_judges_grid_alignment_not_gaps():
    from app.network_monitor import device_verdict

    assert device_verdict(_device_window(), 100)[0] == "ok"  # 2~5틱 간격이 많아도 정상
    assert device_verdict(_device_window(messages=0), 100)[0] == "unknown"
    assert device_verdict(_device_window(scans=1), 100)[0] == "unknown"
    assert device_verdict(_device_window(offGridRatio=0.049), 100)[0] == "ok"
    warn = device_verdict(_device_window(offGridRatio=0.05), 100)
    assert warn[0] == "warn" and any("격자 밖" in note for note in warn[2])
    assert device_verdict(_device_window(offGridRatio=0.25), 100)[0] == "error"
    assert device_verdict(_device_window(periodMs=None), 100)[0] == "warn"
    drift = device_verdict(_device_window(driftPpm=1630.0), 100)
    assert drift[0] == "ok" and any("+1630 ppm" in note for note in drift[2])


def test_mqtt_tree_lists_devices_and_idle_devices_do_not_turn_it_unknown():
    idle = _device_window("PLC_AAS", package="PLC_AAS_Template_v0.4", messages=0, scans=0, periodMs=None, offGridRatio=None)
    tree = _mqtt_tree(_publish_snapshot(devices=[_device_window(), idle]))
    group = _node(tree, "mqtt-devices")
    assert [c["label"] for c in group["children"]] == ["HH7", "PLC_AAS"]
    hh7, plc = group["children"]
    assert hh7["status"] == "ok" and "샘플링 100.02 ms" in hh7["summary"]
    assert hh7["wildcard"] == "aas/Hyundai_HH7_AAS_Template_v0.3/HH7/#"
    assert plc["status"] == "unknown"
    assert group["status"] == "ok" and tree["tree"]["status"] == "ok"
    assert "발행 중 1개" in group["summary"]


def test_mqtt_tree_devices_follow_the_worst_device_and_missing_data():
    bad = _device_window("Doosan_M1509", package="Doosan_v3", offGridRatio=0.3)
    tree = _mqtt_tree(_publish_snapshot(devices=[_device_window(), bad]))
    assert _node(tree, "mqtt-devices")["status"] == "error" and tree["tree"]["status"] == "error"

    assert _node(_mqtt_tree(_publish_snapshot(devices=[])), "mqtt-devices")["status"] == "unknown"
    stale = _node(_mqtt_tree(_publish_snapshot(), age=90.0), "mqtt-devices")
    assert stale["status"] == "unknown" and all(c["status"] == "unknown" for c in stale["children"])
