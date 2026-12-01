"""웹 서버 전용 실시간 경로(MQTT vs OPC-UA) 상태 저장소.

기존에는 웹 UI 토글이 공용 ``.env`` 의 ``MQTT_ENABLED`` 를 직접 수정했으나,
멀티 데몬 구조에서는 다른 워커에 영향을 주지 않도록 ``data/config/ui_live_route.json`` 에만 저장한다.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

UI_ROUTE_FILE = "ui_live_route.json"


def ui_route_path(site_config_dir: Path) -> Path:
    return site_config_dir / UI_ROUTE_FILE


def read_ui_mqtt_override(site_config_dir: Path) -> Optional[bool]:
    path = ui_route_path(site_config_dir)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(raw, dict) and isinstance(raw.get("mqttEnabled"), bool):
        return raw["mqttEnabled"]
    return None


def write_ui_mqtt_override(site_config_dir: Path, enabled: bool) -> Path:
    site_config_dir.mkdir(parents=True, exist_ok=True)
    target = ui_route_path(site_config_dir)
    tmp = target.with_suffix(".json.tmp")
    body = {
        "mqttEnabled": bool(enabled),
        "updatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target
