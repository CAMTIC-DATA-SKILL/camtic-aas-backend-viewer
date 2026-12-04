import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.network_monitor import NetworkMonitorFeed, ProbeStats, build_mqtt_tree, build_network_tree
from config import MqttConfig, NetworkMonitorConfig, resolve_storage, settings
from core.health import MonitorTracker, parse_probe_topic, probe_topic, probe_wildcard, is_system_topic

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
