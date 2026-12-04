from core.health import (
    MonitorTracker,
    is_system_topic,
    monitor_topic,
    monitor_wildcard,
    parse_monitor_topic,
)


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
