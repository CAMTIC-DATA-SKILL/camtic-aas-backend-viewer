"""publisher 의 MQTT 발행 구간(대기열 → 브로커)을 잰다.

``publisher.cadence`` 가 "엣지가 올린 알림이 콜백까지 오는 구간"을 센다면, 이 모듈은 그 뒤 구간이다.

    콜백 → [대기열 대기] → publish() → [브로커 PUBACK] → 브로커 → 구독자

잰 값
    queueWaitMs     발행 대기열에 올린 뒤 publish() 를 부르기까지 (같은 토픽의 더 새 값이 덮어쓰면 새 값 기준)
    publishMs       publish() 를 부른 뒤 브로커의 PUBACK 을 받기까지 (QoS 1)
    totalMs         위 둘의 합. 콜백 직후부터 브로커가 받을 때까지
    sourceToAckMs   SourceTimestamp 부터 브로커가 받을 때까지. 엣지 시계와 이 호스트 시계 차이가 들어간다.
    flush           한 번에 비운 토픽 수와 걸린 시간 (발행은 토픽마다 PUBACK 을 기다리며 순서대로 나간다)
    probe           publisher 가 ``_sys/probe/publisher`` 에 보낸 메시지를 자기 구독으로 되돌려 받는 왕복 시간.
                    단조 시계로 재므로 다른 호스트의 시계와 무관하다.

    devices         장비별(``<패키지>/<장비>/#`` 와일드카드) 발행 주기. 브로커에 실제로 올라간 메시지의 SourceTimestamp
                    간격만 쓰므로 어느 호스트의 시계와도 무관하다. 값이 안 바뀐 틱은 발행되지 않으니 간격이 벌어진
                    것이 곧 유실은 아니다 (틱 유실은 OPC-UA 통신 측정의 콜백 카운터로 본다).

모든 통계는 최근 ``window_s`` 초 구간이고, 결과는 JSON 호환 dict 로 ``snapshot()`` 에 나온다.
"""

from __future__ import annotations

import json
import os
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from core.stats import grid_stats, percentile_stats

SCHEMA_VERSION = 1
# 이 시간 안에 돌아오지 않은 프로브는 유실로 센다.
PROBE_LOST_AFTER_S = 5.0
_PROBE_KEEP = 256
# 장비 요약에 싣는 토픽 수, 연속 변화 토픽으로 보는 최소 표본·간격 기준
TOP_TOPICS = 5
CONTINUOUS_MIN_INTERVALS = 5
CONTINUOUS_MAX_TICKS = 1.5


def device_key(topic: str, prefix: str) -> tuple[str, str]:
    """토픽을 (장비 키, 장비 안의 상대 토픽)으로 나눈다.

    ``<prefix>/<패키지>/<장비>/<섹션>/...`` 에서 장비 키는 ``<패키지>/<장비>`` 다.
    """
    rel = topic[len(prefix) + 1 :] if prefix and topic.startswith(prefix + "/") else topic
    parts = rel.split("/")
    if len(parts) >= 3:
        return "/".join(parts[:2]), "/".join(parts[2:])
    return parts[0], "/".join(parts[1:])


@dataclass(frozen=True)
class _Published:
    mono: float
    source_us: int
    topic: str
    interval_ms: float | None  # 같은 토픽의 직전 발행과의 SourceTimestamp 간격


class MqttPublishMonitor:
    def __init__(
        self,
        *,
        window_s: float = 60.0,
        nominal_ms: int = 100,
        topic_prefix: str = "",
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window_s = float(window_s)
        self.nominal_ms = max(1, int(nominal_ms))
        self.topic_prefix = topic_prefix
        self._devices: dict[str, deque[_Published]] = {}
        self._last_source: dict[str, int] = {}
        self._clock = clock
        self._mono = monotonic
        # (mono, queue_wait_ms, publish_ms, source_to_ack_ms | None)
        self._acks: deque[tuple[float, float, float, float | None]] = deque()
        # (mono, topics, duration_ms)
        self._flushes: deque[tuple[float, int, float]] = deque()
        # (mono, coalesced)
        self._offers: deque[tuple[float, bool]] = deque()
        # (mono, rtt_ms)
        self._probe_rtts: deque[tuple[float, float]] = deque()
        self._probe_sent: dict[int, float] = {}
        self._probe_seq = 0
        self.acks_total = 0
        self.publish_errors = 0
        self.probes_sent = 0
        self.probes_received = 0
        self.probes_lost = 0

    # ------------------------------------------------------------------ 기록

    def note_offer(self, coalesced: bool) -> None:
        self._offers.append((self._mono(), bool(coalesced)))

    def note_ack(
        self, *, queue_wait_ms: float, publish_ms: float, source_us: int | None, topic: str | None = None
    ) -> None:
        now = self._mono()
        if topic is not None and source_us is not None:
            self._note_published(topic, source_us, now)
        source_to_ack = None
        if source_us is not None:
            source_to_ack = self._clock() * 1000 - source_us / 1000
        self._acks.append((now, queue_wait_ms, publish_ms, source_to_ack))
        self.acks_total += 1
        self._prune(now)

    def _note_published(self, topic: str, source_us: int, now: float) -> None:
        key, _rel = device_key(topic, self.topic_prefix)
        previous = self._last_source.get(topic)
        if previous is not None and source_us <= previous:
            return
        self._last_source[topic] = source_us
        interval = None if previous is None else (source_us - previous) / 1000
        self._devices.setdefault(key, deque()).append(_Published(now, source_us, topic, interval))

    def note_flush(self, topics: int, duration_ms: float) -> None:
        self._flushes.append((self._mono(), topics, duration_ms))

    def note_publish_error(self) -> None:
        self.publish_errors += 1

    def next_probe(self) -> str:
        """보낼 프로브 페이로드. 보낸 시각(단조)을 기억해 둔다."""
        self._probe_seq += 1
        seq = self._probe_seq
        now = self._mono()
        self._probe_sent[seq] = now
        self.probes_sent += 1
        for old in [s for s, t in self._probe_sent.items() if now - t > PROBE_LOST_AFTER_S]:
            del self._probe_sent[old]
            self.probes_lost += 1
        while len(self._probe_sent) > _PROBE_KEEP:
            del self._probe_sent[min(self._probe_sent)]
            self.probes_lost += 1
        return json.dumps(
            {"seq": seq, "sentUs": round(self._clock() * 1_000_000), "pid": os.getpid()},
            separators=(",", ":"),
        )

    def note_probe_received(self, seq: int) -> float | None:
        sent = self._probe_sent.pop(seq, None)
        if sent is None:
            return None
        now = self._mono()
        rtt = (now - sent) * 1000
        self._probe_rtts.append((now, rtt))
        self.probes_received += 1
        self._prune(now)
        return rtt

    # ------------------------------------------------------------------ 스냅샷

    def snapshot(self, outbound: dict[str, Any] | None = None) -> dict[str, Any]:
        now = self._mono()
        self._prune(now)
        acks = list(self._acks)
        queue_wait = [a[1] for a in acks]
        publish = [a[2] for a in acks]
        total = [a[1] + a[2] for a in acks]
        source_to_ack = [a[3] for a in acks if a[3] is not None]
        span = min(self.window_s, now - acks[0][0]) if acks else 0.0
        flushes = list(self._flushes)
        offers = list(self._offers)
        coalesced = sum(1 for _t, flag in offers if flag)
        pending_lost = sum(1 for t in self._probe_sent.values() if now - t > PROBE_LOST_AFTER_S)
        return {
            "schema": SCHEMA_VERSION,
            "windowSeconds": self.window_s,
            "nominalMs": self.nominal_ms,
            "devices": self._device_snapshots(now),
            "publish": {
                "acks": len(acks),
                "msgPerSec": round(len(acks) / span, 2) if span >= 1 else None,
                "queueWaitMs": percentile_stats(queue_wait, keys=(50, 95, 99)),
                "publishMs": percentile_stats(publish, keys=(50, 95, 99)),
                "totalMs": percentile_stats(total, keys=(50, 95, 99)),
                "sourceToAckMs": percentile_stats(source_to_ack, keys=(50, 95, 99)),
            },
            "flush": {
                "count": len(flushes),
                "topics": percentile_stats([float(f[1]) for f in flushes], keys=(50, 99)),
                "durationMs": percentile_stats([f[2] for f in flushes], keys=(50, 99)),
            },
            "offers": {
                "count": len(offers),
                "coalesced": coalesced,
                "coalescedRatio": round(coalesced / len(offers), 4) if offers else None,
            },
            "probe": {
                "rttMs": percentile_stats([r[1] for r in self._probe_rtts], keys=(50, 95, 99)),
                "samples": len(self._probe_rtts),
                "sent": self.probes_sent,
                "received": self.probes_received,
                "lost": self.probes_lost + pending_lost,
            },
            "totals": {"acks": self.acks_total, "publishErrors": self.publish_errors},
            "outbound": dict(outbound or {}),
        }

    # ------------------------------------------------------------------ 내부

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        for queue in (self._acks, self._flushes, self._offers, self._probe_rtts):
            while queue and queue[0][0] < cutoff:
                queue.popleft()

    def _device_snapshots(self, now: float) -> list[dict[str, Any]]:
        cutoff = now - self.window_s
        out = []
        for key in sorted(self._devices):
            queue = self._devices[key]
            while queue and queue[0].mono < cutoff:
                queue.popleft()
            out.append(self._device_window(key, list(queue)))
        return out

    def _device_window(self, key: str, samples: list[_Published]) -> dict[str, Any]:
        package, _, device = key.partition("/")

        scans = sorted({s.source_us for s in samples})
        grid = grid_stats(scans, self.nominal_ms)
        intervals = grid["intervalsMs"]
        span_s = (scans[-1] - scans[0]) / 1_000_000 if len(scans) > 1 else 0.0
        period_ms = grid["onGridMs"] / grid["onGridTicks"] if grid["onGridTicks"] else None
        histogram = grid["histogram"]
        off_grid = histogram["offGrid"] / len(intervals) if intervals else None

        by_topic: dict[str, list[_Published]] = {}
        for sample in samples:
            by_topic.setdefault(sample.topic, []).append(sample)
        topic_rows = []
        continuous = 0
        for topic, items in by_topic.items():
            gaps = [i.interval_ms for i in items if i.interval_ms is not None]
            stats = percentile_stats(gaps, keys=(50, 90)) if gaps else None
            if (
                len(gaps) >= CONTINUOUS_MIN_INTERVALS
                and stats is not None
                and stats["p50"] <= CONTINUOUS_MAX_TICKS * self.nominal_ms
            ):
                continuous += 1
            topic_rows.append(
                {
                    "topic": device_key(topic, self.topic_prefix)[1],
                    "count": len(items),
                    "intervalMs": stats,
                }
            )
        topic_rows.sort(key=lambda row: (-row["count"], row["topic"]))
        all_gaps = [s.interval_ms for s in samples if s.interval_ms is not None]
        prefix = f"{self.topic_prefix}/" if self.topic_prefix else ""
        return {
            "id": key,
            "package": package,
            "device": device,
            "wildcard": f"{prefix}{key}/#",
            "messages": len(samples),
            "topics": len(by_topic),
            "continuousTopics": continuous,
            "scans": len(scans),
            "scanHz": round(len(intervals) / span_s, 3) if span_s > 0 else None,
            "changedTickRatio": (
                round(len(intervals) / grid["totalTicks"], 4) if grid["totalTicks"] else None
            ),
            "intervalHistogram": histogram,
            "offGridRatio": round(off_grid, 4) if off_grid is not None else None,
            "periodMs": round(period_ms, 3) if period_ms is not None else None,
            "driftPpm": (
                round((period_ms / self.nominal_ms - 1) * 1_000_000, 1) if period_ms is not None else None
            ),
            "driftMsPerMin": (
                round((period_ms / self.nominal_ms - 1) * 60_000, 2) if period_ms is not None else None
            ),
            "scanIntervalMs": percentile_stats(intervals, keys=(50, 90, 99)),
            "topicIntervalMs": percentile_stats(all_gaps, keys=(50, 90, 99)),
            "maxGapMs": round(max(intervals), 1) if intervals else None,
            "topTopics": topic_rows[:TOP_TOPICS],
        }
