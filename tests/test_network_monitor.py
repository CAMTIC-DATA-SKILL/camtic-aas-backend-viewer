import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.network_monitor import NetworkMonitorFeed, build_network_tree, package_verdict
from config import MqttConfig, NetworkMonitorConfig, resolve_storage, settings
from core.health import MonitorTracker, WorkerHealthTracker, encode_health_payload

PKG = "Hyundai_HH7_AAS_Template_v0.3"
NOW = datetime(2026, 11, 30, 6, 0, 0, tzinfo=timezone.utc)
MQTT = MqttConfig(host="10.0.0.5", port=1883, topic_prefix="aas")
CFG = NetworkMonitorConfig()


def _iso(seconds_ago: float) -> str:
    return (NOW - timedelta(seconds=seconds_ago)).isoformat().replace("+00:00", "Z")


def _window(arrival: float | None, **extra) -> dict:
    base = {
        "scans": 100,
        "scanHz": 4.59,
        "expectedHz": 10.0,
        "arrivalRatio": arrival,
        "driftPpm": 0.0,
        "driftMsPerMin": 0.0,
        "intervalHistogram": {"1": 90, "2": 5, "3": 0, "4": 0, "5+": 0, "offGrid": 0},
    }
    base.update(extra)
    return base


def _snapshot(*, arrival=0.46, connected=True, silent=0.2, callbacks=500, coalesced=0, **window_extra) -> dict:
    return {
        "schema": 1,
        "nominalMs": 100,
        "windowSeconds": 60,
        "updatedAt": _iso(1),
        "session": {"connected": connected, "endpoint": "opc.tcp://edge:4840", "variables": 20, "missing": 3},
        "sinceLastCallbackS": silent,
        "totals": {"callbacks": callbacks, "initial": 17, "deduped": 10, "offered": 470, "coalesced": coalesced},
        "outbound": {"publishedMessages": 1000, "pendingTopics": 0, "coalesced": coalesced},
        "packages": {
            PKG: {
                "plannedNodes": 17,
                "totals": {"callbacks": callbacks, "initial": 17, "deduped": 10, "offered": 470, "coalesced": coalesced},
                "window": _window(arrival, **window_extra),
            }
        },
    }


def _tree(snapshot, *, age=2.0, health="online", feed=True, health_age=1.0):
    cadence = None if snapshot is None else {"payload": snapshot, "receivedAt": _iso(age)}
    publisher = (
        None
        if health is None
        else {"worker": "publisher", "status": health, "receivedAt": _iso(health_age)}
    )
    return build_network_tree(
        cadence=cadence,
        publisher_health=publisher,
        monitor_feed_connected=feed,
        monitor_feed_error=None if feed else "ConnectionRefusedError",
        live_source="mqtt",
        mqtt_cfg=MQTT,
        monitor_cfg=CFG,
        now=NOW,
    )


def _by_id(tree: dict, node_id: str) -> dict:
    stack = [tree["tree"]]
    while stack:
        node = stack.pop()
        if node["id"] == node_id:
            return node
        stack.extend(node.get("children", []))
    raise KeyError(node_id)


def test_tree_follows_the_data_path_with_packages_under_the_edge():
    tree = _tree(_snapshot())
    root = tree["tree"]
    assert [child["id"] for child in root["children"]] == ["edge", "publisher", "broker", "viewer"]
    edge = _by_id(tree, "edge")
    assert [child["label"] for child in edge["children"]] == [PKG]
    assert edge["endpoint"] == "opc.tcp://edge:4840"
    assert "17/20개 구독" in edge["summary"]  # 20개 중 3개는 엣지에 없음


def test_arrival_ratio_decides_the_package_status():
    assert package_verdict(_window(0.99))[0] == "ok"
    assert package_verdict(_window(0.95))[0] == "ok"
    assert package_verdict(_window(0.85))[0] == "warn"
    assert package_verdict(_window(0.46))[0] == "error"
    assert package_verdict(_window(None))[0] == "unknown"
    assert package_verdict(None)[0] == "unknown"


def test_verdict_notes_drift_and_off_grid_gaps():
    window = _window(
        0.9,
        driftPpm=967.0,
        driftMsPerMin=58.0,
        intervalHistogram={"1": 50, "2": 0, "3": 0, "4": 0, "5+": 0, "offGrid": 10},
    )
    _status, summary, notes = package_verdict(window)
    assert "90.0%" in summary
    assert any("ppm" in note for note in notes)
    assert any("정수 배" in note for note in notes)


def test_a_stale_snapshot_is_unknown_not_a_confident_status():
    tree = _tree(_snapshot(arrival=0.46), age=60.0)
    assert tree["monitor"]["stale"] is True
    assert _by_id(tree, "edge")["status"] == "unknown"
    assert _by_id(tree, f"package:{PKG}")["status"] == "unknown"


def test_no_snapshot_says_the_publisher_has_to_be_restarted():
    tree = _tree(None, health="online")
    edge = _by_id(tree, "edge")
    assert edge["status"] == "unknown"
    assert "재시작" in edge["summary"]
    assert tree["monitor"]["receivedAt"] is None


def test_edge_connection_and_silence_are_reported():
    assert _by_id(_tree(_snapshot(connected=False, arrival=0.99)), "edge")["status"] == "error"
    quiet = _by_id(_tree(_snapshot(silent=12.0, arrival=0.99)), "edge")
    assert quiet["status"] == "warn" and "12.0초" in quiet["summary"]


def test_a_package_without_any_callback_is_unknown():
    tree = _tree(_snapshot(callbacks=0, arrival=None))
    assert _by_id(tree, f"package:{PKG}")["status"] == "unknown"


def test_publisher_status_comes_from_health_and_coalescing_is_only_reported():
    assert _by_id(_tree(_snapshot()), "publisher")["status"] == "ok"
    # 덮어쓴 값은 MQTT 발행 구간의 신호라 상태 판정은 MQTT 발행 측정 화면이 한다.
    coalesced = _by_id(_tree(_snapshot(coalesced=7)), "publisher")
    assert coalesced["status"] == "ok" and "덮어쓴 값 7건" in coalesced["summary"]
    assert _by_id(_tree(_snapshot(), health="offline"), "publisher")["status"] == "error"
    assert _by_id(_tree(_snapshot(), health_age=60.0), "publisher")["status"] == "error"
    assert _by_id(_tree(_snapshot(), health=None), "publisher")["status"] == "unknown"
    counters = _by_id(_tree(_snapshot(coalesced=7)), "publisher")["counters"]
    assert counters["coalesced"] == 7 and counters["callbacks"] == 500


def test_broker_node_reflects_the_viewer_subscription():
    assert _by_id(_tree(_snapshot()), "broker")["status"] == "ok"
    down = _by_id(_tree(_snapshot(), feed=False), "broker")
    assert down["status"] == "error" and "ConnectionRefusedError" in down["summary"]


def test_a_degraded_package_degrades_the_edge_and_the_path():
    poor = _tree(_snapshot(arrival=0.46))
    assert _by_id(poor, "edge")["status"] == "error"
    assert "주기 이상 패키지 1개" in _by_id(poor, "edge")["summary"]
    assert poor["tree"]["status"] == "error"
    assert _tree(_snapshot(arrival=0.85))["tree"]["status"] == "warn"
    # 알림이 없는 패키지(엣지에 노드가 없음)는 경로를 나쁘게 만들지 않는다.
    assert _tree(_snapshot(callbacks=0, arrival=None))["tree"]["status"] == "ok"


def test_root_status_is_the_worst_hop():
    assert _tree(_snapshot(arrival=0.99))["tree"]["status"] == "ok"
    assert _tree(_snapshot(connected=False))["tree"]["status"] == "error"
    assert _tree(None)["tree"]["status"] == "unknown"


def test_feed_routes_monitor_and_health_topics_to_their_trackers():
    monitors = MonitorTracker()
    health = WorkerHealthTracker()
    feed = NetworkMonitorFeed(MQTT, monitors, health)
    feed.handle_message("aas/_sys/monitor/opcua-cadence", json.dumps({"schema": 1}))
    feed.handle_message("aas/_sys/health/publisher", encode_health_payload("publisher", status="online"))
    feed.handle_message("aas/Pkg/Robot/J1", json.dumps({"value": 1}))  # 데이터 토픽은 무시
    assert monitors.get("opcua-cadence")["payload"] == {"schema": 1}
    assert health.get("publisher")["status"] == "online"
    assert health.get("Pkg") is None


def test_feed_stop_without_start_is_safe():
    feed = NetworkMonitorFeed(MQTT, MonitorTracker())
    asyncio.run(feed.stop())
    assert feed.connected is False


def _client(tmp_path: Path) -> TestClient:
    custom = replace(
        settings,
        storage=resolve_storage(tmp_path / "data"),
        manufacturing=replace(settings.manufacturing, enabled=False, auto_connect_opcua=False),
        mqtt=replace(settings.mqtt, enabled=False),
    )
    app = create_app(custom)
    return TestClient(app)


def test_network_api_returns_the_tree_and_the_raw_snapshot(tmp_path: Path):
    client = _client(tmp_path)
    tracker = client.app.state.monitor_tracker
    tracker.update("opcua-cadence", json.dumps(_snapshot()))

    tree = client.get("/api/network/tree").json()
    assert tree["tree"]["children"][0]["id"] == "edge"
    assert tree["monitor"]["stale"] is False
    assert tree["tree"]["children"][0]["children"][0]["label"] == PKG

    raw = client.get("/api/network/opcua-cadence").json()
    assert raw["available"] is True and raw["stale"] is False
    assert raw["snapshot"]["packages"][PKG]["window"]["arrivalRatio"] == 0.46


def test_network_api_without_a_snapshot_is_unavailable_not_an_error(tmp_path: Path):
    client = _client(tmp_path)
    raw = client.get("/api/network/opcua-cadence")
    assert raw.status_code == 200
    assert raw.json() == {"available": False, "receivedAt": None, "ageSeconds": None, "stale": True, "snapshot": None}
    assert client.get("/api/network/tree").json()["tree"]["status"] in {"unknown", "error"}
