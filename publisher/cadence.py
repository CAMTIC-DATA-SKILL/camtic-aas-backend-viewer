"""OPC-UA 데이터 변경 알림이 도착하는 주기를 센다.

publisher 의 구독 콜백(``queue_change``)에서 변경 알림을 값 중복 제거와 MQTT 발행 앞에서 센다.
그래서 "엣지 OPC-UA 서버가 실제로 올려 준 것"과 "publisher 가 걸러내거나 덮어써서 MQTT 에 못 낸 것"을 나눠 볼 수 있다.

용어
    콜백        asyncua 구독이 준 값 변경 알림 1건 (노드 단위)
    스캔        같은 SourceTimestamp 를 공유하는 콜백 묶음 (수집기가 한 번 갱신한 시점)
    틱          수집 주기 SSOT(``nominal_ms``) 간격의 격자 눈금

스캔 간격이 SSOT 의 정수 배(1배=정상, 2배 이상=틱 결손)인지로 도착률과 위상 드리프트를 구한다.
첫 알림은 구독 직후 서버가 보내는 현재 값이라 오래된 SourceTimestamp 를 가질 수 있으므로 통계에서 뺀다.

계측값은 ``snapshot()`` 으로 JSON 호환 dict 가 되고, ``publisher.outbound`` 가 주기적으로 MQTT
``<prefix>/_sys/monitor/opcua-cadence`` 에 올린다. 시계 정보(delay)는 publisher 호스트와 현장 수집기의
시계가 동기돼 있어야 의미가 있다.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.opc_ua.client import DataChange
from core.stats import grid_stats, percentile_stats

SCHEMA_VERSION = 1


def to_us(value: datetime | None) -> int | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return round(value.timestamp() * 1_000_000)


@dataclass(frozen=True)
class _Sample:
    node_id: str
    mono: float
    source_us: int
    node_interval_ms: float | None
    recv_us: int
    server_us: int | None


@dataclass
class _PackageStats:
    planned_nodes: int = 0
    callbacks: int = 0
    initial: int = 0
    deduped: int = 0
    offered: int = 0
    coalesced: int = 0
    no_source_timestamp: int = 0
    non_advancing: int = 0
    samples: deque[_Sample] = field(default_factory=deque)


class OpcUaCadenceMonitor:
    def __init__(
        self,
        *,
        nominal_ms: int = 100,
        window_s: float = 60.0,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.nominal_ms = max(1, int(nominal_ms))
        self.window_s = float(window_s)
        self._clock = clock
        self._mono = monotonic
        self._packages: dict[str, _PackageStats] = {}
        # 세션이 열린 뒤 노드별로 마지막에 본 SourceTimestamp(us). 없으면 첫 알림이다.
        self._last_source_us: dict[str, int] = {}
        self._last_callback_mono: float | None = None
        self._session: dict[str, Any] = {
            "serverId": None,
            "endpoint": None,
            "connected": False,
            "startedAt": None,
            "reconnects": 0,
            "lastLostAt": None,
            "variables": 0,
            "missing": 0,
        }

    # ------------------------------------------------------------------ 세션

    def bind_plan(self, package_nodes: dict[str, int]) -> None:
        """패키지별 구독 대상 노드 수를 기록한다."""
        for package_id, count in package_nodes.items():
            self._package(package_id).planned_nodes = count

    def session_open(self, *, server_id: str, endpoint: str, variables: int, missing: int) -> None:
        # 기준값(_last_source_us)은 여기서 비우지 않는다. 구독 직후의 초기 알림이 이 호출보다 먼저 온다.
        # 세션이 끊기거나 닫힐 때 비우므로 새 세션은 항상 빈 기준에서 시작한다.
        reconnect = self._session["startedAt"] is not None
        self._session.update(
            serverId=server_id,
            endpoint=endpoint,
            connected=True,
            startedAt=_iso(self._clock()),
            variables=variables,
            missing=missing,
            reconnects=self._session["reconnects"] + (1 if reconnect else 0),
        )

    def update_missing(self, missing: int) -> None:
        self._session["missing"] = missing

    def session_lost(self) -> None:
        """연결이 끊기면 복구 후 첫 알림은 다시 '현재 값'이므로 노드별 기준을 비운다."""
        self._last_source_us.clear()
        self._session["connected"] = False
        self._session["lastLostAt"] = _iso(self._clock())

    def session_closed(self) -> None:
        self.session_lost()

    # ------------------------------------------------------------------ 계측

    def record(self, package_id: str, change: DataChange) -> bool:
        """구독 콜백 1건. 값 중복 제거보다 앞에서 부른다.

        주기 통계에 반영한 알림이면 True. 구독 직후의 초기 값, 타임스탬프가 없는 값, 시간이 늘지 않은 값은
        False 다. 호출한 쪽은 False 인 값의 SourceTimestamp 를 다른 지연 통계에도 쓰지 않아야 한다.
        """
        stats = self._package(package_id)
        now_mono = self._mono()
        self._last_callback_mono = now_mono
        stats.callbacks += 1

        source_us = to_us(change.source_timestamp)
        if source_us is None:
            stats.no_source_timestamp += 1
            return False
        previous = self._last_source_us.get(change.node_id)
        if previous is None:
            stats.initial += 1
            self._last_source_us[change.node_id] = source_us
            return False
        if source_us <= previous:
            stats.non_advancing += 1
            return False
        self._last_source_us[change.node_id] = source_us

        stats.samples.append(
            _Sample(
                node_id=change.node_id,
                mono=now_mono,
                source_us=source_us,
                node_interval_ms=(source_us - previous) / 1000,
                recv_us=round(self._clock() * 1_000_000),
                server_us=to_us(change.server_timestamp),
            )
        )
        self._prune(stats, now_mono)
        return True

    def note_deduped(self, package_id: str) -> None:
        self._package(package_id).deduped += 1

    def note_offered(self, package_id: str, *, coalesced: bool) -> None:
        stats = self._package(package_id)
        stats.offered += 1
        if coalesced:
            stats.coalesced += 1

    # ------------------------------------------------------------------ 스냅샷

    def snapshot(self, outbound: dict[str, Any] | None = None) -> dict[str, Any]:
        now_mono = self._mono()
        packages: dict[str, Any] = {}
        totals = {
            "callbacks": 0,
            "initial": 0,
            "deduped": 0,
            "offered": 0,
            "coalesced": 0,
            "noSourceTimestamp": 0,
            "nonAdvancing": 0,
        }
        for package_id, stats in sorted(self._packages.items()):
            self._prune(stats, now_mono)
            package_totals = {
                "callbacks": stats.callbacks,
                "initial": stats.initial,
                "deduped": stats.deduped,
                "offered": stats.offered,
                "coalesced": stats.coalesced,
                "noSourceTimestamp": stats.no_source_timestamp,
                "nonAdvancing": stats.non_advancing,
            }
            for key, value in package_totals.items():
                totals[key] += value
            packages[package_id] = {
                "plannedNodes": stats.planned_nodes,
                "totals": package_totals,
                "window": self._window(stats),
            }
        silent = None if self._last_callback_mono is None else round(now_mono - self._last_callback_mono, 2)
        return {
            "schema": SCHEMA_VERSION,
            "nominalMs": self.nominal_ms,
            "windowSeconds": self.window_s,
            "session": dict(self._session),
            "sinceLastCallbackS": silent,
            "totals": totals,
            "outbound": dict(outbound or {}),
            "packages": packages,
        }

    # ------------------------------------------------------------------ 내부

    def _package(self, package_id: str) -> _PackageStats:
        stats = self._packages.get(package_id)
        if stats is None:
            stats = self._packages[package_id] = _PackageStats()
        return stats

    def _prune(self, stats: _PackageStats, now_mono: float) -> None:
        cutoff = now_mono - self.window_s
        samples = stats.samples
        while samples and samples[0].mono < cutoff:
            samples.popleft()

    def _window(self, stats: _PackageStats) -> dict[str, Any]:
        samples = list(stats.samples)

        # 스캔 = 같은 SourceTimestamp. 처음 받은 콜백의 도착 시각을 그 스캔의 도착 시각으로 본다.
        first_seen: dict[int, _Sample] = {}
        for sample in samples:
            first_seen.setdefault(sample.source_us, sample)
        scans = sorted(first_seen)

        grid = grid_stats(scans, self.nominal_ms)
        histogram = grid["histogram"]
        intervals_ms = grid["intervalsMs"]
        total_ticks = grid["totalTicks"]
        on_grid_ms = grid["onGridMs"]
        on_grid_ticks = grid["onGridTicks"]

        delays: list[float] = []
        server_lags: list[float] = []
        network_lags: list[float] = []
        for source_us in scans:
            sample = first_seen[source_us]
            delays.append((sample.recv_us - source_us) / 1000)
            if sample.server_us is not None:
                server_lags.append((sample.server_us - source_us) / 1000)
                network_lags.append((sample.recv_us - sample.server_us) / 1000)
        jitter = [abs(b - a) for a, b in zip(delays, delays[1:])]

        span_s = (scans[-1] - scans[0]) / 1_000_000 if len(scans) > 1 else 0.0
        arrival = len(intervals_ms) / total_ticks if total_ticks else None
        period_ms = on_grid_ms / on_grid_ticks if on_grid_ticks else None
        node_intervals = [s.node_interval_ms for s in samples if s.node_interval_ms is not None]
        return {
            "samples": len(samples),
            "scans": len(scans),
            "scanHz": round(len(intervals_ms) / span_s, 3) if span_s > 0 else None,
            "expectedHz": round(1000 / self.nominal_ms, 3),
            "arrivalRatio": round(arrival, 4) if arrival is not None else None,
            "missingTicks": total_ticks - len(intervals_ms),
            "intervalHistogram": histogram,
            "scanIntervalMs": percentile_stats(intervals_ms, keys=(50, 90, 99)),
            "periodMs": round(period_ms, 3) if period_ms is not None else None,
            "driftPpm": (
                round((period_ms / self.nominal_ms - 1) * 1_000_000, 1) if period_ms is not None else None
            ),
            "driftMsPerMin": (
                round((period_ms / self.nominal_ms - 1) * 60_000, 2) if period_ms is not None else None
            ),
            "maxGapMs": round(max(intervals_ms), 1) if intervals_ms else None,
            "delayMs": percentile_stats(delays, keys=(50, 95, 99)),
            "jitterMs": percentile_stats(jitter, keys=(50, 90, 99)),
            "serverLagMs": percentile_stats(server_lags, keys=(50, 95, 99)),
            "networkLagMs": percentile_stats(network_lags, keys=(50, 95, 99)),
            "nodeIntervalMs": percentile_stats(node_intervals, keys=(50, 90, 99)),
            "activeNodes": len({s.node_id for s in samples}),
        }


def _iso(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).isoformat().replace("+00:00", "Z")
