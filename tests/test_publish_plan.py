"""브리지가 읽는 발행 계획: 토픽 변환과 hash 계약."""

import json
from pathlib import Path

from app.opcua_catalog import CatalogServer
from app.publish_plan import SCHEMA_VERSION, build_publish_plan, compute_hash, write_publish_plan

# 브리지 tests/test_transform_plan.py 의 CONTRACT_HASH 와 같은 값이어야 한다.
CONTRACT_SERVER = {"id": "edge", "endpoint": "opc.tcp://10.0.0.1:4840", "nodeIdNamespace": 2, "aasIds": ["urn:aas:1"]}
CONTRACT_POINTS = [
    {"packageId": "Pkg", "nodeId": "ns=2;s=Pkg/Sh/Sub/A", "topic": "aas/Pkg/Sh/Sub/A", "path": "Sub/A"}
]
CONTRACT_HASH = "6a99373fe0fb8b3125333bbdc2e47312c4b6d61a7d205f41626f2be22930c826"


def test_hash_contract_with_bridge():
    assert compute_hash("aas", CONTRACT_SERVER, CONTRACT_POINTS) == CONTRACT_HASH


def _package(root: Path) -> None:
    opcua = root / "HH7_Pkg" / "opcua"
    opcua.mkdir(parents=True)
    (opcua / "engineering.csv").write_text(
        "NodeId,BrowseName,DisplayName,NodeClass,DataType,ParentNodeId,AasPath,AasId,ModelType,SemanticId,ValueType,Value\n"
        "ns=1;s=HH7_Pkg/HH7/Kinematic/J1,J1,J1,Variable,Double,,HH7_Pkg/HH7/Kinematic/J1,urn:aas:hh7,Property,,xs:double,0\n"
        "ns=1;s=HH7_Pkg/HH7/Kinematic,Kinematic,Kinematic,Object,,,HH7_Pkg/HH7/Kinematic,urn:aas:hh7,Submodel,,,\n",
        encoding="utf-8",
    )


def test_build_plan_converts_topic_path_and_namespace(tmp_path):
    _package(tmp_path)
    server = CatalogServer(
        id="edge",
        name="Edge",
        endpoint="opc.tcp://edge:4840",
        aas_ids=("urn:aas:hh7",),
        node_id_namespace=2,
        reverse_connect=True,
        reverse_listen_port=4841,
    )
    plan = build_publish_plan(tmp_path, "opcua", "aas", server)

    assert plan["schemaVersion"] == SCHEMA_VERSION
    assert plan["topicPrefix"] == "aas"
    assert plan["points"] == [
        {
            "packageId": "HH7_Pkg",
            "nodeId": "ns=2;s=HH7_Pkg/HH7/Kinematic/J1",
            "topic": "aas/HH7_Pkg/HH7/Kinematic/J1",
            "path": "Kinematic/J1",
        }
    ]
    assert plan["server"]["reverseConnect"] is True
    assert plan["server"]["aasIds"] == ["urn:aas:hh7"]
    assert plan["hash"] == compute_hash("aas", plan["server"], plan["points"])


def test_plan_hash_ignores_generated_at_and_survives_file_roundtrip(tmp_path):
    _package(tmp_path)
    server = CatalogServer(id="edge", name="Edge", endpoint="opc.tcp://edge:4840", node_id_namespace=2)
    first = build_publish_plan(tmp_path, "opcua", "aas", server)
    second = build_publish_plan(tmp_path, "opcua", "aas", server)
    assert first["hash"] == second["hash"]

    out = tmp_path / "out" / "publish-plan.json"
    write_publish_plan(out, first)
    loaded = json.loads(out.read_text(encoding="utf-8"))
    assert compute_hash(loaded["topicPrefix"], loaded["server"], loaded["points"]) == loaded["hash"]
