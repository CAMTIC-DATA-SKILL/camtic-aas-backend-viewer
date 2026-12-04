"""브리지(camtic-opcua-mqtt-bridge)가 읽는 발행 계획.

브리지는 engineering.csv 도 AasPath 규칙도 모른다. 이 모듈이 카탈로그와 각 패키지의
``engineering.csv`` 를 ``nodeId → MQTT 토픽`` 목록으로 풀어 내려준다. 토픽·path 변환은
``mqtt_messages.load_publish_plan`` 한 곳에만 있다.

``hash`` 는 ``generatedAt`` 을 뺀 ``topicPrefix + server + points`` 의 sha256 이고,
브리지(``bridge/transform/plan.py``)가 같은 방식으로 다시 계산해 맞지 않으면 파일을 거부한다.
형식을 바꾸면 ``SCHEMA_VERSION`` 을 올리고 두 쪽 테스트의 해시 값을 함께 고친다.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import settings

from .mqtt_messages import load_publish_plan
from .opcua_catalog import CatalogServer, load_catalog

SCHEMA_VERSION = 1


def compute_hash(topic_prefix: str, server: dict[str, Any], points: list[dict[str, Any]]) -> str:
    body = json.dumps(
        {"topicPrefix": topic_prefix, "server": server, "points": points},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def build_publish_plan(
    packages_dir: Path,
    opcua_dirname: str,
    prefix: str,
    server: CatalogServer,
) -> dict[str, Any]:
    """카탈로그 서버 하나에 대한 발행 계획. 구독 대상은 서버의 ``aasIds`` 에 속한 패키지의 Variable 이다."""
    server_dict = server.to_dict()
    server_dict["aasIds"] = list(server.aas_ids)
    points = [
        {"packageId": point.package_id, "nodeId": point.node_id, "topic": point.topic, "path": point.path}
        for point in load_publish_plan(
            packages_dir, opcua_dirname, server.node_id_namespace, prefix, aas_ids=server.aas_ids
        )
    ]
    return {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "topicPrefix": prefix,
        "server": server_dict,
        "points": points,
        "hash": compute_hash(prefix, server_dict, points),
    }


def current_publish_plan() -> dict[str, Any]:
    """지금 디스크의 카탈로그와 산출물로 만든 계획. 호출할 때마다 새로 계산하므로 항상 최신이다."""
    server = load_catalog().default_server()
    if server is None:
        raise LookupError("OPC-UA 카탈로그에 기본 서버가 없습니다.")
    return build_publish_plan(
        settings.storage.packages_dir,
        settings.storage.package_opcua_dir,
        settings.mqtt.topic_prefix,
        server,
    )


def write_publish_plan(path: Path, plan: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
