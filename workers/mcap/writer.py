"""시간 회전(.mcap.tmp → .mcap) 및 스냅샷 채널(/_meta/snapshot)을 지원하는 MCAP Writer."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, IO, Optional

from mcap.writer import CompressionType, Writer

from app.mqtt_messages import format_timestamp
from .buffer import RecordedSample, datetime_to_ns, ns_to_datetime

SNAPSHOT_TOPIC = "/_meta/snapshot"
CHUNK_SIZE_BYTES = 4 * 1024 * 1024

_BASE_PROPS = {
    "quality": {"type": "integer", "description": "OPC-UA StatusCode. 0 is Good."},
    "status": {"type": "string"},
    "statusCode": {"type": "integer"},
    "sourceTimestamp": {"type": ["string", "null"]},
    "packageId": {"type": "string"},
    "path": {"type": "string"},
    "nodeId": {"type": "string"},
}

NUMERIC_SCHEMA = {
    "title": "camtic.NumericSample",
    "type": "object",
    "properties": {"value": {"type": ["number", "null"]}, **_BASE_PROPS},
}
BOOLEAN_SCHEMA = {
    "title": "camtic.BooleanSample",
    "type": "object",
    "properties": {"value": {"type": ["boolean", "null"]}, **_BASE_PROPS},
}
TEXT_SCHEMA = {
    "title": "camtic.TextSample",
    "type": "object",
    "properties": {"value": {"type": ["string", "null"]}, **_BASE_PROPS},
}
JSON_SCHEMA = {
    "title": "camtic.JsonSample",
    "type": "object",
    "properties": {
        "value": {"type": ["number", "boolean", "string", "array", "object", "null"]},
        **_BASE_PROPS,
    },
}
SNAPSHOT_SCHEMA = {
    "title": "camtic.StateSnapshot",
    "type": "object",
    "properties": {
        "snapshotTime": {"type": "string"},
        "topicCount": {"type": "integer"},
        "values": {"type": "object"},
    },
}

SCHEMAS: dict[str, tuple[str, dict[str, Any]]] = {
    "number": ("camtic.NumericSample", NUMERIC_SCHEMA),
    "boolean": ("camtic.BooleanSample", BOOLEAN_SCHEMA),
    "text": ("camtic.TextSample", TEXT_SCHEMA),
    "json": ("camtic.JsonSample", JSON_SCHEMA),
    "snapshot": ("camtic.StateSnapshot", SNAPSHOT_SCHEMA),
}


def _value_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "text"
    return "json"


def _data_type_label(kind: str) -> str:
    if kind == "boolean":
        return "Boolean"
    if kind == "number":
        return "Double"
    if kind == "text":
        return "String"
    return "Json"


@dataclass
class _OpenSegment:
    final_path: Path
    tmp_path: Path
    handle: IO[bytes]
    writer: Writer
    started_at: datetime
    started_mono: float
    schema_ids: dict[str, int]
    channels: dict[str, int] = field(default_factory=dict)
    snapshot_channel_id: Optional[int] = None
    messages_written: int = 0
    snapshots_written: int = 0
    last_snapshot_mono: Optional[float] = None


class RotatingMcapWriter:
    """1시간 단위로 .mcap 파일을 회전하고 .tmp 에서 원자적으로 닫는다."""

    def __init__(
        self,
        archive_dir: Path,
        *,
        file_prefix: str = "CAMTIC",
        rotate_s: float = 3600.0,
        snapshot_interval_s: float = 300.0,
        reorder_window_s: float = 2.0,
    ) -> None:
        self.archive_dir = archive_dir.resolve()
        self.file_prefix = file_prefix
        self.rotate_s = max(1.0, float(rotate_s))
        self.snapshot_interval_s = max(1.0, float(snapshot_interval_s))
        self.reorder_window_s = max(0.0, float(reorder_window_s))

        self._segment: Optional[_OpenSegment] = None
        self._last_closed_counters: dict[str, int] = {}
        self.written = 0
        self.snapshots = 0
        self.completed_files: list[Path] = []
        self.last_snapshot_at: Optional[datetime] = None

    @property
    def current_file(self) -> Optional[str]:
        if self._segment is None:
            return None
        return self._segment.final_path.name

    def _next_paths(self, started_at: datetime) -> tuple[Path, Path]:
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        utc = started_at.astimezone(timezone.utc)
        stem = f"{self.file_prefix}_{utc:%Y%m%d_%H%M%S}"
        candidate = self.archive_dir / f"{stem}.mcap"
        suffix = 1
        while candidate.exists() or candidate.with_name(candidate.name + ".tmp").exists():
            candidate = self.archive_dir / f"{stem}_{suffix:02d}.mcap"
            suffix += 1
        tmp = candidate.with_name(candidate.name + ".tmp")
        return candidate, tmp

    def _open_segment(
        self,
        now_utc: datetime,
        now_mono: float,
        counters: dict[str, int],
    ) -> _OpenSegment:
        final_path, tmp_path = self._next_paths(now_utc)
        handle = tmp_path.open("wb")
        try:
            writer = Writer(handle, chunk_size=CHUNK_SIZE_BYTES, compression=CompressionType.ZSTD)
            writer.start(profile="", library="camtic-mcap-recorder")
            schema_ids = {
                kind: writer.register_schema(name, "jsonschema", json.dumps(schema).encode("utf-8"))
                for kind, (name, schema) in SCHEMAS.items()
            }
        except BaseException:
            handle.close()
            tmp_path.unlink(missing_ok=True)
            raise

        seg = _OpenSegment(
            final_path=final_path,
            tmp_path=tmp_path,
            handle=handle,
            writer=writer,
            started_at=now_utc.astimezone(timezone.utc),
            started_mono=now_mono,
            schema_ids=schema_ids,
        )
        self._segment = seg
        return seg

    def _ensure_channel(self, seg: _OpenSegment, sample: RecordedSample) -> int:
        cid = seg.channels.get(sample.topic)
        if cid is not None:
            return cid
        kind = _value_kind(sample.value)
        node_name = sample.path.rsplit("/", 1)[-1] if sample.path else sample.topic.rsplit("/", 1)[-1]
        cid = seg.writer.register_channel(
            topic=sample.topic,
            message_encoding="json",
            schema_id=seg.schema_ids[kind],
            metadata={
                "equipment_id": sample.package_id,
                "equipment_name": sample.package_id,
                "node_id": sample.node_id,
                "node_name": node_name,
                "path": sample.path,
                "data_type": _data_type_label(kind),
                "unit": "",
            },
        )
        seg.channels[sample.topic] = cid
        return cid

    def write_samples(
        self,
        samples: list[RecordedSample],
        *,
        snapshot_values: dict[str, dict[str, Any]],
        now_utc: datetime,
        now_mono: float,
        counters: dict[str, int],
    ) -> Optional[Path]:
        """샘플 배치를 기록하고 필요 시 회전 및 주기 스냅샷을 수행한다. 닫힌 파일이 있으면 반환."""
        closed: Optional[Path] = None
        if self._segment is not None and (now_mono - self._segment.started_mono) >= self.rotate_s:
            closed = self.close_segment(now_utc=now_utc, counters=counters)

        if not samples and not snapshot_values:
            return closed

        if self._segment is None:
            seg = self._open_segment(now_utc, now_mono, counters)
            # 새 파일 시작 시 보유 중인 최신 상태가 있으면 초기 스냅샷을 먼저 기록한다.
            if snapshot_values:
                self._write_snapshot(seg, snapshot_values, now_utc=now_utc, now_mono=now_mono)
        else:
            seg = self._segment

        for sample in samples:
            cid = self._ensure_channel(seg, sample)
            body = {
                "value": sample.value,
                "quality": sample.status_code,
                "status": sample.status,
                "statusCode": sample.status_code,
                "sourceTimestamp": format_timestamp(sample.source_ts),
                "packageId": sample.package_id,
                "path": sample.path,
                "nodeId": sample.node_id,
            }
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            seg.writer.add_message(
                channel_id=cid,
                log_time=sample.source_ts_ns,
                publish_time=sample.received_at_ns,
                data=data,
            )
            seg.messages_written += 1
            self.written += 1

        if snapshot_values and (
            seg.last_snapshot_mono is None or (now_mono - seg.last_snapshot_mono) >= self.snapshot_interval_s
        ):
            self._write_snapshot(seg, snapshot_values, now_utc=now_utc, now_mono=now_mono)

        return closed

    def _write_snapshot(
        self,
        seg: _OpenSegment,
        values: dict[str, dict[str, Any]],
        *,
        now_utc: datetime,
        now_mono: float,
    ) -> None:
        if not values:
            return
        if seg.snapshot_channel_id is None:
            seg.snapshot_channel_id = seg.writer.register_channel(
                topic=SNAPSHOT_TOPIC,
                message_encoding="json",
                schema_id=seg.schema_ids["snapshot"],
                metadata={
                    "node_name": "state_snapshot",
                    "data_type": "Json",
                },
            )
        publish_ns = datetime_to_ns(now_utc)
        window_ns = int(self.reorder_window_s * 1_000_000_000)
        log_ns = max(0, publish_ns - window_ns)
        snap_dt = ns_to_datetime(log_ns)
        payload = {
            "snapshotTime": format_timestamp(snap_dt),
            "topicCount": len(values),
            "values": values,
        }
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        seg.writer.add_message(
            channel_id=seg.snapshot_channel_id,
            log_time=log_ns,
            publish_time=publish_ns,
            data=data,
        )
        seg.snapshots_written += 1
        seg.last_snapshot_mono = now_mono
        self.snapshots += 1
        self.last_snapshot_at = snap_dt

    def close_segment(
        self,
        *,
        now_utc: datetime,
        counters: dict[str, int],
    ) -> Optional[Path]:
        seg = self._segment
        self._segment = None
        if seg is None:
            return None

        total_records = seg.messages_written + seg.snapshots_written
        try:
            if total_records == 0:
                seg.handle.close()
                seg.tmp_path.unlink(missing_ok=True)
                return None

            ended_at = now_utc.astimezone(timezone.utc)
            prev = self._last_closed_counters
            seg.writer.add_metadata(
                "mcap_recorder",
                {
                    "started_at": format_timestamp(seg.started_at) or "",
                    "ended_at": format_timestamp(ended_at) or "",
                    "reorder_window_s": str(self.reorder_window_s),
                    "snapshot_interval_s": str(self.snapshot_interval_s),
                    "rotate_s": str(self.rotate_s),
                    "deadband": "0",
                    "topics": str(len(seg.channels)),
                    "messages_written": str(seg.messages_written),
                    "snapshots_written": str(seg.snapshots_written),
                    "dropped_no_source_ts": str(
                        max(0, counters.get("dropped_no_source_ts", 0) - prev.get("dropped_no_source_ts", 0))
                    ),
                    "duplicates": str(max(0, counters.get("duplicates", 0) - prev.get("duplicates", 0))),
                    "late_written": str(max(0, counters.get("late_written", 0) - prev.get("late_written", 0))),
                    "forced_flush": str(max(0, counters.get("forced_flush", 0) - prev.get("forced_flush", 0))),
                },
            )
            seg.writer.finish()
            seg.handle.flush()
            seg.handle.close()
            os.replace(seg.tmp_path, seg.final_path)
            self._last_closed_counters = dict(counters)
            self.completed_files.append(seg.final_path)
            return seg.final_path
        except BaseException:
            try:
                seg.handle.close()
            except Exception:
                pass
            seg.tmp_path.unlink(missing_ok=True)
            raise
