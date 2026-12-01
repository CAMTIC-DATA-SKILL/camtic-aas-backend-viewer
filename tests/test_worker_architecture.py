from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.main import create_app
from app.manufacturing.ingest import NodeCache
from app.manufacturing.recorder import OpcUaRecorder
from app.mqtt_feed import MqttFeed
from app.mqtt_messages import encode_payload
from app.opc_ua.session import OpcUaSession
from config import ManufacturingConfig, MqttConfig, TsdbWorkerConfig, resolve_storage, set_mqtt_enabled, settings
from core.health import WorkerHealthTracker, encode_health_payload, health_topic, is_system_topic, parse_health_topic
from core.ui_state import read_ui_mqtt_override
from workers.tsdb.service import TsdbWorkerService, _WorkerRuntime

WHEN = datetime(2026, 11, 26, 6, 0, 0, tzinfo=timezone.utc)
ENDPOINT = "opc.tcp://127.0.0.1:4840/edge/"
NODE = "ns=1;s=Hyundai_HH7_AAS_Template_v0.3/HH7/RobotKinematicState/JointPosition/J1"
TOPIC = "aas/Hyundai_HH7_AAS_Template_v0.3/HH7/RobotKinematicState/JointPosition/J1"


def test_system_health_topics_update_tracker_without_polluting_mqtt_feed():
    async def run() -> None:
        session = OpcUaSession()
        tracker = WorkerHealthTracker()
        feed = MqttFeed(
            MqttConfig(enabled=True, host="127.0.0.1", port=1883, topic_prefix="aas"),
            session,
            worker_health=tracker,
        )
        hb_topic = health_topic("aas", "mcap-recorder")
        assert is_system_topic(hb_topic, "aas") is True
        assert parse_health_topic(hb_topic, "aas") == "mcap-recorder"
        assert is_system_topic(TOPIC, "aas") is False

        await feed.handle_message(
            encode_health_payload("mcap-recorder", status="online", written=128, currentFile="CAMTIC_20261126.mcap"),
            hb_topic,
        )
        # 일반 데이터 카운터나 캐시에는 전혀 영향을 주지 않아야 한다.
        assert feed.received == 0
        assert feed.rejected == 0
        assert session.latest_values() == []

        snap = tracker.snapshot()
        assert snap["mcap-recorder"]["status"] == "online"
        assert snap["mcap-recorder"]["written"] == 128
        assert snap["tsdb-worker"]["status"] == "unknown"

    asyncio.run(run())


def test_tsdb_worker_service_routes_mqtt_payload_into_recorder(tmp_path: Path):
    @asynccontextmanager
    async def fake_sessions():
        yield SimpleNamespace()

    mfg_cfg = ManufacturingConfig(
        enabled=True,
        db_host="127.0.0.1",
        db_port=25432,
        db_name="seongjang_testbed",
        db_user="svc",
        db_password="pw",
        record_opcua=True,
    )
    mqtt_cfg = MqttConfig(enabled=True, topic_prefix="aas")
    rt = _WorkerRuntime(cfg=mfg_cfg, engine=SimpleNamespace(), sessions=fake_sessions, nodes=NodeCache())
    recorder = OpcUaRecorder(rt, lambda: ENDPOINT)
    recorder._index = {NODE: "ROBOT_FIELD_01"}
    recorder.indexed_endpoint = ENDPOINT
    rt.recorder = recorder

    svc = TsdbWorkerService(
        mfg_cfg,
        mqtt_cfg,
        TsdbWorkerConfig(),
        resolve_storage(tmp_path),
        runtime=rt,
    )

    # 시스템 토픽은 무시
    assert svc.handle_mqtt_message(health_topic("aas", "publisher"), '{"status":"online"}', received_at=WHEN) is False
    assert recorder.received == 0

    # 일반 데이터 토픽은 OpcUaRecorder 버퍼에 적재
    payload = encode_payload(
        package_id="Hyundai_HH7_AAS_Template_v0.3",
        path="RobotKinematicState/JointPosition/J1",
        node_id=NODE,
        value=12.34,
        status="Good",
        source_timestamp=WHEN,
        status_code=0,
    )
    assert svc.handle_mqtt_message(TOPIC, payload, received_at=WHEN) is True
    assert svc.mqtt_received == 1
    assert len(recorder._buffer) == 1
    assert recorder._buffer[0].value == 12.34
    assert svc.status_metrics()["opcua_recorder"]["received"] == 1
    assert "per_node" not in svc.status_metrics()["opcua_recorder"]


def test_set_mqtt_enabled_writes_ui_state_without_touching_dotenv(tmp_path: Path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("MQTT_ENABLED=false\n", encoding="utf-8")
    state_dir = tmp_path / "config"
    original = settings.mqtt.enabled
    try:
        set_mqtt_enabled(True, state_dir=state_dir)
        assert read_ui_mqtt_override(state_dir) is True
        assert dotenv.read_text(encoding="utf-8") == "MQTT_ENABLED=false\n"
    finally:
        object.__setattr__(settings, "mqtt", replace(settings.mqtt, enabled=original))


def test_web_app_exposes_worker_and_mcap_recorder_endpoints(tmp_path: Path):
    custom = replace(
        settings,
        storage=resolve_storage(tmp_path / "data"),
        manufacturing=replace(settings.manufacturing, enabled=False, auto_connect_opcua=False),
        mqtt=replace(settings.mqtt, enabled=False),
    )
    app = create_app(custom)
    app.state.worker_health.update(
        "mcap-recorder",
        encode_health_payload("mcap-recorder", status="online", written=55),
    )
    client = TestClient(app)

    workers_res = client.get("/api/mqtt/workers")
    assert workers_res.status_code == 200
    assert workers_res.json()["workers"]["mcap-recorder"]["written"] == 55

    rec_res = client.get("/api/mcap/recorder")
    assert rec_res.status_code == 200
    assert rec_res.json()["heartbeat"]["status"] == "online"
