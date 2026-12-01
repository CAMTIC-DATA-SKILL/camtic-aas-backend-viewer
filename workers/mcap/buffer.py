"""MCAP 녹화용 검증, 중복 제거, 2초 재정렬 버퍼 및 최신 상태 영속화.

정책 요약 (docs/MCAP.md):
- sourceTimestamp 가 없는 메시지는 즉시 폐기하고 개수만 센다.
- (topic, sourceTimestamp_ns, signature) 키로 QoS 1 재전송 및 retain 중복을 제거한다.
- 수신 시각 기준 reorder_window_s 이상 지난 메시지를 sourceTimestamp 오름차순으로 방출한다.
- 지각 메시지(이미 방출된 시각보다 과거)도 폐기하지 않고 방출하며 late_written 만 올린다.
"""

from __future__ import annotations

import heapq
import json
import os
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.mqtt_messages import decode_payload, format_timestamp, json_safe, parse_timestamp, value_signature

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_LAG_WINDOW = 2_000


def datetime_to_ns(value: datetime) -> int:
    utc = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    delta = utc - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def ns_to_datetime(ns: int) -> datetime:
    seconds, rem = divmod(int(ns), 1_000_000_000)
    return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(microsecond=rem // 1_000)


@dataclass(frozen=True)
class RecordedSample:
    topic: str
    package_id: str
    path: str
    node_id: str
    value: Any
    status: str
    status_code: int
    source_ts: datetime
    source_ts_ns: int
    received_at_ns: int
    received_mono: float
    signature: str
    is_late: bool = False


class ReorderBuffer:
    def __init__(
        self,
        *,
        window_s: float = 2.0,
        buffer_max: int = 100_000,
        dedup_per_topic: int = 16,
    ) -> None:
        self.window_s = max(0.0, float(window_s))
        self.buffer_max = max(1, int(buffer_max))
        self.dedup_per_topic = max(1, int(dedup_per_topic))

        # (source_ts_ns, seq, sample) — sourceTimestamp 오름차순 최소 힙
        self._heap: list[tuple[int, int, RecordedSample]] = []
        self._seq = 0
        self._seen_keys: dict[str, deque[tuple[int, str]]] = {}
        self._last_emitted_ns: dict[str, int] = {}
        self._latest_by_topic: dict[str, tuple[int, dict[str, Any]]] = {}
        self._lags_ms: deque[float] = deque(maxlen=_LAG_WINDOW)

        self.received = 0
        self.rejected_payload = 0
        self.dropped_no_source_ts = 0
        self.dropped_by_topic: dict[str, int] = {}
        self.duplicates = 0
        self.forced_flush = 0
        self.late_written = 0
        self.emitted = 0

    def __len__(self) -> int:
        return len(self._heap)

    def offer_payload(
        self,
        topic: str,
        payload: bytes | str,
        *,
        received_at: datetime,
        received_mono: float,
    ) -> list[RecordedSample]:
        """메시지 하나를 검증·적재한다. 버퍼 상한 초과로 밀려난 샘플 목록을 반환한다."""
        self.received += 1
        clean_topic = (topic or "").strip()
        if not clean_topic:
            self.rejected_payload += 1
            return []

        update = decode_payload(payload)
        if update is None:
            self.rejected_payload += 1
            return []

        if update.source_timestamp is None:
            self.dropped_no_source_ts += 1
            self.dropped_by_topic[clean_topic] = self.dropped_by_topic.get(clean_topic, 0) + 1
            return []

        source_ts = (
            update.source_timestamp.replace(tzinfo=timezone.utc)
            if update.source_timestamp.tzinfo is None
            else update.source_timestamp.astimezone(timezone.utc)
        )
        source_ns = datetime_to_ns(source_ts)
        received_ns = datetime_to_ns(received_at)
        safe_val = json_safe(update.value)
        sig = value_signature(safe_val, update.status)

        seen = self._seen_keys.get(clean_topic)
        key = (source_ns, sig)
        if seen is not None and key in seen:
            self.duplicates += 1
            return []
        if seen is None:
            seen = deque(maxlen=self.dedup_per_topic)
            self._seen_keys[clean_topic] = seen
        seen.append(key)

        self._lags_ms.append((received_ns - source_ns) / 1_000_000.0)

        forced: list[RecordedSample] = []
        while len(self._heap) >= self.buffer_max:
            _ts_ns, _seq, oldest = heapq.heappop(self._heap)
            self.forced_flush += 1
            forced.append(self._finalize_emit(oldest))

        self._seq += 1
        sample = RecordedSample(
            topic=clean_topic,
            package_id=update.package_id,
            path=update.path,
            node_id=update.node_id,
            value=safe_val,
            status=update.status,
            status_code=update.status_code,
            source_ts=source_ts,
            source_ts_ns=source_ns,
            received_at_ns=received_ns,
            received_mono=float(received_mono),
            signature=sig,
        )
        heapq.heappush(self._heap, (source_ns, self._seq, sample))
        return forced

    def drain_ready(self, now_mono: float) -> list[RecordedSample]:
        """수신 후 window_s 이상 경과한 항목을 sourceTimestamp 오름차순으로 꺼낸다."""
        if not self._heap:
            return []
        cutoff = float(now_mono) - self.window_s
        ready: list[tuple[int, int, RecordedSample]] = []
        keep: list[tuple[int, int, RecordedSample]] = []
        for entry in self._heap:
            if entry[2].received_mono <= cutoff:
                ready.append(entry)
            else:
                keep.append(entry)
        if not ready:
            return []
        heapq.heapify(keep)
        self._heap = keep
        ready.sort(key=lambda item: (item[0], item[1]))
        return [self._finalize_emit(item[2]) for item in ready]

    def drain_all(self) -> list[RecordedSample]:
        """종료 시 버퍼에 남은 모든 항목을 sourceTimestamp 오름차순으로 꺼낸다."""
        if not self._heap:
            return []
        items = sorted(self._heap, key=lambda item: (item[0], item[1]))
        self._heap = []
        return [self._finalize_emit(item[2]) for item in items]

    def _finalize_emit(self, sample: RecordedSample) -> RecordedSample:
        prev_ns = self._last_emitted_ns.get(sample.topic)
        is_late = prev_ns is not None and sample.source_ts_ns < prev_ns
        if is_late:
            self.late_written += 1
            sample = RecordedSample(
                topic=sample.topic,
                package_id=sample.package_id,
                path=sample.path,
                node_id=sample.node_id,
                value=sample.value,
                status=sample.status,
                status_code=sample.status_code,
                source_ts=sample.source_ts,
                source_ts_ns=sample.source_ts_ns,
                received_at_ns=sample.received_at_ns,
                received_mono=sample.received_mono,
                signature=sample.signature,
                is_late=True,
            )
        if prev_ns is None or sample.source_ts_ns > prev_ns:
            self._last_emitted_ns[sample.topic] = sample.source_ts_ns

        existing = self._latest_by_topic.get(sample.topic)
        if existing is None or sample.source_ts_ns >= existing[0]:
            self._latest_by_topic[sample.topic] = (
                sample.source_ts_ns,
                {
                    "value": sample.value,
                    "quality": sample.status_code,
                    "status": sample.status,
                    "statusCode": sample.status_code,
                    "sourceTimestamp": format_timestamp(sample.source_ts),
                    "packageId": sample.package_id,
                    "path": sample.path,
                    "nodeId": sample.node_id,
                },
            )
        self.emitted += 1
        return sample

    def snapshot_values(self) -> dict[str, dict[str, Any]]:
        return {topic: dict(entry) for topic, (_ns, entry) in sorted(self._latest_by_topic.items())}

    def topic_count(self) -> int:
        return len(self._latest_by_topic)

    def lag_percentiles(self) -> tuple[Optional[float], Optional[float]]:
        if not self._lags_ms:
            return None, None
        ordered = sorted(self._lags_ms)
        n = len(ordered)
        p50 = ordered[min(n - 1, int(round(0.50 * (n - 1))))]
        p99 = ordered[min(n - 1, int(round(0.99 * (n - 1))))]
        return round(p50, 2), round(p99, 2)

    def save_state(self, path: Path) -> None:
        """재시작 후 retain 중복 기록을 막기 위해 토픽별 마지막 키·상태를 원자적으로 저장한다."""
        path.parent.mkdir(parents=True, exist_ok=True)
        topics_out: dict[str, Any] = {}
        for topic, (source_ns, entry) in sorted(self._latest_by_topic.items()):
            sig = value_signature(entry.get("value"), str(entry.get("status") or "Good"))
            topics_out[topic] = {
                "sourceTsNs": source_ns,
                "signature": sig,
                "entry": entry,
            }
        tmp = path.with_suffix(path.suffix + ".tmp")
        body = {
            "savedAt": format_timestamp(datetime.now(timezone.utc)),
            "topics": topics_out,
        }
        tmp.write_text(json.dumps(body, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def load_state(self, path: Path) -> int:
        """저장된 마지막 상태를 읽어 중복 키와 최신값 테이블을 복원한다."""
        if not path.is_file():
            return 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0
        topics = raw.get("topics") if isinstance(raw, dict) else None
        if not isinstance(topics, dict):
            return 0
        restored = 0
        for topic, item in topics.items():
            if not isinstance(topic, str) or not topic or not isinstance(item, dict):
                continue
            source_ns = item.get("sourceTsNs")
            sig = item.get("signature")
            entry = item.get("entry")
            if not isinstance(source_ns, int) or not isinstance(sig, str) or not isinstance(entry, dict):
                continue
            # entry 의 sourceTimestamp 도 유효한지 확인한다.
            try:
                if entry.get("sourceTimestamp") is not None:
                    parse_timestamp(entry.get("sourceTimestamp"))
            except ValueError:
                continue
            seen = self._seen_keys.setdefault(topic, deque(maxlen=self.dedup_per_topic))
            key = (source_ns, sig)
            if key not in seen:
                seen.append(key)
            self._last_emitted_ns[topic] = max(self._last_emitted_ns.get(topic, source_ns), source_ns)
            self._latest_by_topic[topic] = (source_ns, dict(entry))
            restored += 1
        return restored
