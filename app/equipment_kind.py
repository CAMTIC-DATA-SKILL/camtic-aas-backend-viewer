"""장비 종류(ROBOT / AMR / PLC / ...) 판별과 종류별 라이브 노드 선택 규칙.

DB 적재(manufacturing.package_sync)와 화면 실시간 경로(opcua_api)가 같은 규칙을 쓰도록 한 곳에 둔다.
이 모듈은 DB·네트워크에 의존하지 않는다.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional, Sequence

from .opcua_mapping import split_engineering_path

ROBOT = "ROBOT"
AMR = "AMR"
PLC = "PLC"
SENSOR = "SENSOR"
MACHINE = "MACHINE"

# 로봇 기본 라이브 서브모델. 종류를 모르거나 로봇/기타 장비는 이 집합을 쓴다(기존 동작 유지).
ROBOT_LIVE_SUBMODELS = frozenset({"RobotKinematicState", "RobotOperationalState"})
AMR_LIVE_SUBMODELS = frozenset({"OperationalData"})
PLC_LIVE_SUBMODELS = frozenset({"CommonState", "Conveyor", "AMR"})

# 축(관절/직교) 개념이 없어서 로봇용 Joint/Cartesian 매핑을 하면 안 되는 종류.
NON_AXIS_KINDS = frozenset({AMR, PLC})


def classify_equipment(
    asset_type: Optional[str],
    package_id: str,
    shell_id: str,
    display: str,
    submodels: Iterable[str],
) -> str:
    blob = " ".join((asset_type or "", package_id, shell_id, display)).lower()
    submodel_set = set(submodels)
    if "plc" in blob:
        return PLC
    if any(token in blob for token in ("amr", "agv", "scout")):
        return AMR
    if "sensor" in blob and "robot" not in blob:
        return SENSOR
    if "robot" in blob or "RobotKinematicState" in submodel_set:
        return ROBOT
    if "OperationalData" in submodel_set:
        return AMR
    return MACHINE


def classify_from_records(records: Sequence[dict[str, Any]], package_id: str) -> str:
    """engineering.csv 레코드(Variable·Submodel·AAS 행 모두 포함)로 장비 종류를 구한다."""
    submodels: set[str] = set()
    asset_type = ""
    shell_id = ""
    display = ""
    for record in records:
        model_type = record.get("modelType")
        if model_type == "AssetAdministrationShell" and not shell_id:
            shell_id = str(record.get("aasId") or "")
            display = str(record.get("displayName") or "").strip()
            continue
        submodel, path = split_engineering_path(str(record.get("aasPath") or ""), package_id)
        if model_type == "Submodel" and submodel and not path:
            submodels.add(submodel)
        if (
            record.get("nodeClass") == "Variable"
            and submodel == "Identification"
            and path == "AssetType"
            and not asset_type
        ):
            asset_type = str(record.get("templateValue") or "").strip()
    return classify_equipment(asset_type or None, package_id, shell_id, display, submodels)


def live_submodels_for(kind: str) -> frozenset[str]:
    if kind == AMR:
        return AMR_LIVE_SUBMODELS
    if kind == PLC:
        return PLC_LIVE_SUBMODELS
    return ROBOT_LIVE_SUBMODELS
