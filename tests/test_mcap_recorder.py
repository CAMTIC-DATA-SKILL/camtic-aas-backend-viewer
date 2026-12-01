from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mcap.reader import make_reader

from app.mcap_api import _read_messages, _read_series, _read_summary
from app.mqtt_messages import encode_payload
from config import McapRecorderConfig, MqttConfig
from workers.mcap.buffer import ReorderBuffer, datetime_to_ns
from workers.mcap.service import McapRecorderService
from workers.mcap.writer import SNAPSHOT_TOPIC, RotatingMcapWriter

PKG = "Hyundai_HH7_AAS_Template_v0.3"
TOPIC_J1 = f"aas/{PKG}/HH7/RobotKinematicState/JointPosition/J1"
TOPIC_J2 = f"aas/{PKG}/HH7/RobotKinematicState/JointPosition/J2"
NODE_J1 = f"ns=1;s={PKG}/HH7/RobotKinematicState/JointPosition/J1"
NODE_J2 = f"ns=1;s={PKG}/HH7/RobotKinematicState/JointPosition/J2"
T0 = datetime(2026, 11, 26, 5, 0, 0, tzinfo=timezone.utc)


def _msg(
    *,
    value: object,
    source_ts: datetime | None,
    node_id: str = NODE_J1,
    path: str = "RobotKinematicState/JointPosition/J1",
    status: str = "Good",
    status_code: int = 0,
) -> bytes:
    return encode_payload(
        package_id=PKG,
        path=path,
        node_id=node_id,
        value=value,
        status=status,
        source_timestamp=source_ts,
        status_code=status_code,
    ).encode("utf-8")


def test_drops_messages_without_source_timestamp_and_counts_them():
    buf = ReorderBuffer(window_s=2.0)
    buf.offer_payload(
        TOPIC_J1,
        _msg(value=10.5, source_ts=None),
        received_at=T0,
        received_mono=100.0,
    )
    assert len(buf) == 0
    assert buf.dropped_no_source_ts == 1
    assert buf.dropped_by_topic == {TOPIC_J1: 1}
    assert buf.drain_all() == []


def test_reorders_out_of_order_arrivals_and_preserves_late_messages():
    buf = ReorderBuffer(window_s=2.0)
    # 역순 도착: source_ts 기준 +3s, +1s, +2s 가 mono 10.0~10.2 에 도착
    buf.offer_payload(TOPIC_J1, _msg(value=30.0, source_ts=T0 + timedelta(seconds=3)), received_at=T0 + timedelta(seconds=4), received_mono=10.0)
    buf.offer_payload(TOPIC_J2, _msg(value=10.0, source_ts=T0 + timedelta(seconds=1), node_id=NODE_J2, path="JointPosition/J2"), received_at=T0 + timedelta(seconds=4), received_mono=10.1)
    buf.offer_payload(TOPIC_J1, _msg(value=20.0, source_ts=T0 + timedelta(seconds=2)), received_at=T0 + timedelta(seconds=4), received_mono=10.2)

    # 아직 2초가 안 지났으므로 방출 없음
    assert buf.drain_ready(11.5) == []

    # 2초 경과 후 sourceTimestamp 오름차순(10.0 -> 20.0 -> 30.0)으로 정렬 방출
    ready = buf.drain_ready(12.5)
    assert [item.value for item in ready] == [10.0, 20.0, 30.0]
    assert buf.late_written == 0

    # 이미 +3s 까지 방출된 TOPIC_J1 에 +1.5s 지각 메시지 도착 -> 폐기하지 않고 기록하되 최신값(30.0)은 덮어쓰지 않음
    buf.offer_payload(
        TOPIC_J1,
        _msg(value=15.0, source_ts=T0 + timedelta(milliseconds=1500)),
        received_at=T0 + timedelta(seconds=6),
        received_mono=13.0,
    )
    late = buf.drain_ready(15.5)
    assert len(late) == 1
    assert late[0].value == 15.0 and late[0].is_late is True
    assert buf.late_written == 1
    assert buf.snapshot_values()[TOPIC_J1]["value"] == 30.0


def test_dedup_and_persistent_state_ignore_duplicate_retained_on_restart(tmp_path: Path):
    state_file = tmp_path / ".mcap_last_state.json"
    buf = ReorderBuffer(window_s=2.0)
    payload = _msg(value=42.0, source_ts=T0)
    buf.offer_payload(TOPIC_J1, payload, received_at=T0 + timedelta(milliseconds=100), received_mono=1.0)
    buf.offer_payload(TOPIC_J1, payload, received_at=T0 + timedelta(milliseconds=200), received_mono=1.1)
    assert buf.duplicates == 1
    assert len(buf.drain_all()) == 1
    buf.save_state(state_file)

    # 프로세스 재시작 시뮬레이션: 저장된 상태 복원 후 브로커 retain 재수신
    restarted = ReorderBuffer(window_s=2.0)
    assert restarted.load_state(state_file) == 1
    restarted.offer_payload(TOPIC_J1, payload, received_at=T0 + timedelta(seconds=10), received_mono=20.0)
    assert restarted.duplicates == 1
    assert len(restarted) == 0

    # 꺼져 있던 동안 바뀐 새로운 retain 값은 정상 수용
    newer = _msg(value=43.5, source_ts=T0 + timedelta(seconds=5))
    restarted.offer_payload(TOPIC_J1, newer, received_at=T0 + timedelta(seconds=10), received_mono=20.1)
    assert len(restarted.drain_all()) == 1


def test_rotating_writer_and_viewer_api_compatibility(tmp_path: Path):
    async def run() -> None:
        mqtt_cfg = MqttConfig(enabled=True, topic_prefix="aas")
        rec_cfg = McapRecorderConfig(
            enabled=True,
            archive_dir=tmp_path,
            reorder_window_s=2.0,
            snapshot_interval_s=10.0,
            rotate_s=60.0,
            file_prefix="TEST",
        )
        svc = McapRecorderService(mqtt_cfg, rec_cfg)

        # sourceTimestamp 없는 메시지 1건(폐기 대상) + 정상 메시지 2건
        await svc.handle_mqtt_message(TOPIC_J1, _msg(value=99.0, source_ts=None), received_at=T0, received_mono=0.5)
        await svc.handle_mqtt_message(
            TOPIC_J1,
            _msg(value=-81.5, source_ts=T0 + timedelta(seconds=1)),
            received_at=T0 + timedelta(seconds=2),
            received_mono=1.0,
        )
        await svc.handle_mqtt_message(
            TOPIC_J1,
            _msg(value=-80.0, source_ts=T0 + timedelta(seconds=2), status="Uncertain", status_code=0x40000000),
            received_at=T0 + timedelta(seconds=3),
            received_mono=2.0,
        )
        # 시스템 헬스 토픽은 레코더가 무시해야 함
        await svc.handle_mqtt_message("aas/_sys/health/publisher", b'{"status":"online"}', received_at=T0, received_mono=2.1)

        await svc.flush_tick(now_utc=T0 + timedelta(seconds=5), now_mono=5.0)
        closed = await svc.shutdown()

        assert closed is not None and closed.is_file()
        assert list(tmp_path.glob("*.tmp")) == []
        assert svc.buffer.dropped_no_source_ts == 1
        assert svc.writer.written == 2
        assert svc.writer.snapshots >= 1

        # 1) MCAP 원시 구조 검증: log_time=sourceTimestamp, publish_time=received_at, 메타데이터 기록 확인
        with closed.open("rb") as fh:
            reader = make_reader(fh)
            metas = {m.name: dict(m.metadata) for m in reader.iter_metadata()}
            assert metas["mcap_recorder"]["dropped_no_source_ts"] == "1"
            assert metas["mcap_recorder"]["deadband"] == "0"
            data_msgs = [
                (ch.topic, msg.log_time, msg.publish_time, json.loads(msg.data))
                for _sc, ch, msg in reader.iter_messages(topics=[TOPIC_J1])
            ]
            snap_msgs = [
                json.loads(msg.data)
                for _sc, ch, msg in reader.iter_messages(topics=[SNAPSHOT_TOPIC])
            ]

        assert len(data_msgs) == 2
        assert data_msgs[0][1] == datetime_to_ns(T0 + timedelta(seconds=1))
        assert data_msgs[0][2] == datetime_to_ns(T0 + timedelta(seconds=2))
        assert data_msgs[0][3]["value"] == -81.5 and data_msgs[0][3]["quality"] == 0
        assert data_msgs[1][3]["value"] == -80.0 and data_msgs[1][3]["quality"] == 0x40000000
        assert len(snap_msgs) >= 1
        assert snap_msgs[-1]["values"][TOPIC_J1]["value"] == -80.0

        # 2) 기존 웹 뷰어(app/mcap_api.py) 파서와의 100% 호환성 검증
        summary = _read_summary(closed)
        topics = {ch.topic: ch for ch in summary.channels}
        assert TOPIC_J1 in topics and SNAPSHOT_TOPIC in topics
        series = _read_series(closed, [TOPIC_J1], summary.start_ns, summary.end_ns, 100, topics)
        assert series[0].count_raw == 2
        assert len(series[0].samples) >= 1
        rows, truncated = _read_messages(closed, [TOPIC_J1], summary.start_ns, summary.end_ns, 10)
        assert not truncated and len(rows) == 2

    asyncio.run(run())


def test_writer_rotates_segment_after_rotate_interval(tmp_path: Path):
    buf = ReorderBuffer(window_s=0.0)
    writer = RotatingMcapWriter(tmp_path, file_prefix="ROT", rotate_s=10.0, snapshot_interval_s=30.0, reorder_window_s=0.0)

    buf.offer_payload(TOPIC_J1, _msg(value=1.0, source_ts=T0), received_at=T0, received_mono=0.0)
    first_batch = buf.drain_ready(0.0)
    assert writer.write_samples(first_batch, snapshot_values=buf.snapshot_values(), now_utc=T0, now_mono=0.0, counters={}) is None

    t_next = T0 + timedelta(seconds=15)
    buf.offer_payload(TOPIC_J1, _msg(value=2.0, source_ts=t_next), received_at=t_next, received_mono=15.0)
    second_batch = buf.drain_ready(15.0)
    rotated = writer.write_samples(second_batch, snapshot_values=buf.snapshot_values(), now_utc=t_next, now_mono=15.0, counters={})
    last = writer.close_segment(now_utc=t_next + timedelta(seconds=1), counters={})

    assert rotated is not None and rotated.is_file()
    assert last is not None and last.is_file()
    assert rotated != last
    assert len(writer.completed_files) == 2
