"""장비 종류 판별과 종류별 라이브 노드/프레임 규칙."""

from pathlib import Path

from app.equipment_kind import (
    AMR,
    PLC,
    ROBOT,
    classify_from_records,
    live_submodels_for,
)
from app.live_frame import frame_from_mapping
from app.opcua_api import _engineering_live_nodes
from app.opcua_export import load_engineering_nodes

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "data" / "packages"


def _records(package_dir: str):
    return load_engineering_nodes(PACKAGES / package_dir / "opcua", variables_only=False)


def test_real_packages_are_classified_like_the_database_sync():
    assert classify_from_records(_records("Reeman_AMR_AAS_Template_v0.2"), "Reeman_AMR_AAS_Template_v0.2") == AMR
    assert classify_from_records(_records("PLC_AAS_Template_v0.4 (1)"), "PLC_AAS_Template_v0.4 (1)") == PLC
    assert classify_from_records(_records("Hyundai_HH7_AAS_Template_v0.3"), "Hyundai_HH7_AAS_Template_v0.3") == ROBOT


def test_live_submodels_per_kind():
    assert live_submodels_for(AMR) == {"OperationalData"}
    assert live_submodels_for(PLC) == {"CommonState", "Conveyor", "AMR"}
    assert live_submodels_for(ROBOT) == {"RobotKinematicState", "RobotOperationalState"}
    # 알 수 없는 종류는 기존(로봇) 집합을 그대로 쓴다.
    assert live_submodels_for("MACHINE") == live_submodels_for(ROBOT)


def test_engineering_live_nodes_defaults_to_robot_submodels():
    package_id = "Reeman_AMR_AAS_Template_v0.2"
    nodes = [
        {"nodeId": "ns=1;s=a", "aasPath": f"/{package_id}/Reeman_AMR/OperationalData/CurrentSpeed"},
        {"nodeId": "ns=1;s=b", "aasPath": f"/{package_id}/Reeman_AMR/RobotKinematicState/JointPosition/J1"},
    ]
    assert [n["nodeId"] for n in _engineering_live_nodes(nodes, package_id)] == ["ns=1;s=b"]
    selected = _engineering_live_nodes(nodes, package_id, live_submodels_for(AMR))
    assert [n["nodeId"] for n in selected] == ["ns=1;s=a"]


def test_amr_frame_does_not_map_coordinates_into_robot_cartesian_axes():
    values = [
        {
            "submodelIdShort": "OperationalData",
            "path": "Coordinates.X",
            "value": 3.5,
            "usable": True,
            "isGood": True,
        },
        {
            "submodelIdShort": "OperationalData",
            "path": "Coordinates.Y",
            "value": -1.25,
            "usable": True,
            "isGood": True,
        },
    ]
    frame = frame_from_mapping(values, connected=True, package_id="pkg", equipment_kind=AMR)
    assert frame["equipmentType"] == AMR
    assert frame["cartesian"] is None
    assert frame["joint"] is None
    assert [item["id"] for item in frame["series"]] == [
        "OperationalData/Coordinates.X",
        "OperationalData/Coordinates.Y",
    ]


def test_robot_frame_keeps_joint_and_cartesian_mapping():
    values = [
        {
            "submodelIdShort": "RobotKinematicState",
            "path": "JointPosition.J1",
            "value": 12.5,
            "usable": True,
            "isGood": True,
        },
        {
            "submodelIdShort": "RobotKinematicState",
            "path": "TCPPosition.X",
            "value": 410.0,
            "usable": True,
            "isGood": True,
        },
    ]
    frame = frame_from_mapping(values, connected=True, package_id="pkg", equipment_kind=ROBOT)
    assert frame["joint"]["J1"]["Position"] == 12.5
    assert frame["cartesian"]["X"] == 410.0


def test_boolean_values_are_flagged_as_discrete_series():
    values = [
        {
            "submodelIdShort": "CommonState",
            "path": "CellState.IndustrialRobotRunning",
            "value": True,
            "usable": True,
            "isGood": True,
        },
        {
            "submodelIdShort": "Conveyor",
            "path": "Line01.ConveyorSpeed",
            "value": 120,
            "usable": True,
            "isGood": True,
        },
    ]
    frame = frame_from_mapping(values, connected=True, package_id="pkg", equipment_kind=PLC)
    by_id = {item["id"]: item for item in frame["series"]}
    assert by_id["CommonState/CellState.IndustrialRobotRunning"]["discrete"] is True
    assert by_id["CommonState/CellState.IndustrialRobotRunning"]["value"] == 1.0
    assert by_id["Conveyor/Line01.ConveyorSpeed"]["discrete"] is False
    assert by_id["Conveyor/Line01.ConveyorSpeed"]["group"] == "Conveyor · Line01"
