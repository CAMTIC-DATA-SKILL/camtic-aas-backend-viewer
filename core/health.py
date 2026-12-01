"""워커 상태 하트비트 및 MQTT 시스템 토픽 규약.

각 백그라운드 데몬(publisher, tsdb-worker, mcap-recorder)은 브로커의
``<topic_prefix>/_sys/health/<worker>`` 토픽에 주기적으로 상태 JSON(retain=True)을 올리고,
비정상 종료 시 브로커 LWT(Last Will)가 ``status="offline"`` 을 덮어쓴다.
데이터 구독기들은 ``is_system_topic`` 으로 ``_sys`` 하위 토픽을 데이터 스트림에서 제외한다.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

import aiomqtt

SYS_SEGMENT = "_sys"
HEALTH_SEGMENT = "health"
MONITOR_SEGMENT = "monitor"
OPCUA_CADENCE_MONITOR = "opcua-cadence"
MQTT_PUBLISH_MONITOR = "mqtt-publish"
PROBE_SEGMENT = "probe"
PUBLISHER_PROBE = "publisher"
KNOWN_WORKERS = ("publisher", "tsdb-worker", "mcap-recorder")


def _clean_prefix(prefix: str) -> str:
    return (prefix or "").strip().strip("/")


def health_topic(prefix: str, worker: str) -> str:
    root = _clean_prefix(prefix)
    name = worker.strip().strip("/")
    if not name:
        raise ValueError("worker 이름이 비어 있습니다.")
    return f"{root}/{SYS_SEGMENT}/{HEALTH_SEGMENT}/{name}" if root else f"{SYS_SEGMENT}/{HEALTH_SEGMENT}/{name}"


def health_wildcard(prefix: str) -> str:
    root = _clean_prefix(prefix)
    return f"{root}/{SYS_SEGMENT}/{HEALTH_SEGMENT}/+" if root else f"{SYS_SEGMENT}/{HEALTH_SEGMENT}/+"


def monitor_topic(prefix: str, name: str) -> str:
    """계측 스냅샷 토픽. ``_sys`` 하위라 데이터 구독기(TSDB, MCAP, viewer 로그)는 읽지 않는다."""
    root = _clean_prefix(prefix)
    leaf = name.strip().strip("/")
    if not leaf:
        raise ValueError("monitor 이름이 비어 있습니다.")
    base = f"{SYS_SEGMENT}/{MONITOR_SEGMENT}/{leaf}"
    return f"{root}/{base}" if root else base


def monitor_wildcard(prefix: str) -> str:
    root = _clean_prefix(prefix)
    base = f"{SYS_SEGMENT}/{MONITOR_SEGMENT}/+"
    return f"{root}/{base}" if root else base


def parse_monitor_topic(topic: str, prefix: str) -> Optional[str]:
    raw = (topic or "").strip().strip("/")
    if not raw:
        return None
    parts = raw.split("/")
    root = _clean_prefix(prefix)
    if root:
        root_parts = root.split("/")
        if parts[: len(root_parts)] != root_parts:
            return None
        rest = parts[len(root_parts) :]
    else:
        rest = parts
    if len(rest) == 3 and rest[0] == SYS_SEGMENT and rest[1] == MONITOR_SEGMENT and rest[2]:
        return rest[2]
    return None


def probe_topic(prefix: str, name: str) -> str:
    """발행 구간 왕복 측정용 프로브 토픽. retain 하지 않고 ``_sys`` 하위라 데이터 구독기는 읽지 않는다."""
    root = _clean_prefix(prefix)
    leaf = name.strip().strip("/")
    if not leaf:
        raise ValueError("probe 이름이 비어 있습니다.")
    base = f"{SYS_SEGMENT}/{PROBE_SEGMENT}/{leaf}"
    return f"{root}/{base}" if root else base


def probe_wildcard(prefix: str) -> str:
    root = _clean_prefix(prefix)
    base = f"{SYS_SEGMENT}/{PROBE_SEGMENT}/+"
    return f"{root}/{base}" if root else base


def parse_probe_topic(topic: str, prefix: str) -> Optional[str]:
    raw = (topic or "").strip().strip("/")
    if not raw:
        return None
    parts = raw.split("/")
    root = _clean_prefix(prefix)
    if root:
        root_parts = root.split("/")
        if parts[: len(root_parts)] != root_parts:
            return None
        rest = parts[len(root_parts) :]
    else:
        rest = parts
    if len(rest) == 3 and rest[0] == SYS_SEGMENT and rest[1] == PROBE_SEGMENT and rest[2]:
        return rest[2]
    return None


def is_system_topic(topic: str, prefix: str = "") -> bool:
    raw = (topic or "").strip().strip("/")
    if not raw:
        return False
    parts = raw.split("/")
    root = _clean_prefix(prefix)
    if root:
        root_parts = root.split("/")
        if parts[: len(root_parts)] == root_parts:
            rest = parts[len(root_parts) :]
            return bool(rest) and rest[0] == SYS_SEGMENT
    return parts[0] == SYS_SEGMENT or SYS_SEGMENT in parts[:2]


def parse_health_topic(topic: str, prefix: str) -> Optional[str]:
    raw = (topic or "").strip().strip("/")
    if not raw:
        return None
    parts = raw.split("/")
    root = _clean_prefix(prefix)
    if root:
        root_parts = root.split("/")
        if parts[: len(root_parts)] != root_parts:
            return None
        rest = parts[len(root_parts) :]
    else:
        rest = parts
    if len(rest) == 3 and rest[0] == SYS_SEGMENT and rest[1] == HEALTH_SEGMENT and rest[2]:
        return rest[2]
    return None


def encode_health_payload(worker: str, *, status: str = "online", **metrics: Any) -> str:
    body: dict[str, Any] = {
        "worker": worker,
        "status": status,
        "pid": os.getpid(),
        "updatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    body.update(metrics)
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), default=str)


def build_will(prefix: str, worker: str) -> aiomqtt.Will:
    payload = json.dumps(
        {
            "worker": worker,
            "status": "offline",
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return aiomqtt.Will(
        topic=health_topic(prefix, worker),
        payload=payload,
        qos=1,
        retain=True,
    )


class MonitorTracker:
    """웹 서버가 브로커에서 수신한 계측 스냅샷(이름별 최신 1건)을 보관한다."""

    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}

    def update(self, name: str, payload: bytes | str) -> bool:
        text = payload if isinstance(payload, str) else bytes(payload).decode("utf-8", "replace")
        if not text.strip():
            # retain 삭제 메시지
            self._items.pop(name, None)
            return False
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return False
        if not isinstance(raw, dict):
            return False
        self._items[name] = {
            "payload": raw,
            "receivedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        return True

    def get(self, name: str) -> Optional[dict[str, Any]]:
        """``{"payload": ..., "receivedAt": ...}`` 또는 None."""
        item = self._items.get(name)
        return dict(item) if item is not None else None


class WorkerHealthTracker:
    """웹 서버가 브로커에서 수신한 워커별 최신 하트비트를 보관한다."""

    def __init__(self) -> None:
        self._workers: dict[str, dict[str, Any]] = {}

    def update(self, worker: str, payload: bytes | str) -> bool:
        text = payload if isinstance(payload, str) else bytes(payload).decode("utf-8", "replace")
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return False
        if not isinstance(raw, dict):
            return False
        entry = dict(raw)
        entry["worker"] = worker
        entry["receivedAt"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self._workers[worker] = entry
        return True

    def get(self, worker: str) -> Optional[dict[str, Any]]:
        item = self._workers.get(worker)
        return dict(item) if item is not None else None

    def snapshot(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for name in KNOWN_WORKERS:
            if name in self._workers:
                result[name] = dict(self._workers[name])
            else:
                result[name] = {"worker": name, "status": "unknown"}
        for name, value in sorted(self._workers.items()):
            if name not in result:
                result[name] = dict(value)
        return result
