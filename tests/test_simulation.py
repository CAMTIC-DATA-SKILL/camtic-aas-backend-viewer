from pathlib import Path

import pytest

from app.documentation import Attachment, apply_attachments
from app.repository import AasxRepository, load_package
from app.simulation import build_simulation_payload, camera_stream_for_package, has_robot_kinematics
from app.step_mesh import convert_step_to_glb, glb_part_names
from config import resolve_storage
from scripts.create_sample_aasx import build_camtic_sample, write_aasx

HH7_STEP = (
    Path(__file__).resolve().parents[1]
    / "data/packages/HH7_AAS_Template_v0.2/cad/hh7_v3.step"
)
SIM_STEP = Path("/home/user/workspace/camtic-digital-simulator/assets/hh7_v3.step")


def _repo(tmp_path: Path) -> tuple[AasxRepository, str]:
    layout = resolve_storage(tmp_path)
    dest = layout.aasx_path("camtic_sample")
    dest.parent.mkdir(parents=True, exist_ok=True)
    write_aasx(dest, *build_camtic_sample())
    repo = AasxRepository(layout)
    repo.reload()
    return repo, "camtic_sample"


def test_camera_stream_is_only_attached_to_hh7_v03():
    packages = Path(__file__).resolve().parents[1] / "data/packages"
    found = False
    for aasx in sorted(packages.glob("*/package.aasx")):
        package = load_package(aasx, aasx.parent.name)
        stream = camera_stream_for_package(package)
        if aasx.parent.name == "Hyundai_HH7_AAS_Template_v0.3":
            assert stream == "/api/camera/d455/stream.mjpg"
            found = True
        else:
            assert stream is None, aasx.parent.name
    assert found


def test_sample_package_has_no_simulation_mesh(tmp_path: Path):
    repo, package_id = _repo(tmp_path)
    package = repo.get(package_id)
    payload = build_simulation_payload(package, repo)
    assert payload["hasMesh"] is False
    assert payload["meshUrl"] is None
    assert payload["cameraStream"] is None
    assert payload["hasKinematics"] is False
    assert payload["joints"] == []


def _hh7_step() -> Path:
    source = HH7_STEP if HH7_STEP.is_file() else SIM_STEP
    if not source.is_file():
        pytest.skip("HH7 STEP 파일이 없습니다.")
    return source


def test_payload_uses_named_step_parts(tmp_path: Path):
    source = _hh7_step()
    repo, package_id = _repo(tmp_path)
    content = source.read_bytes()
    repo.update_and_rewrite(
        package_id,
        lambda pkg: apply_attachments(
            pkg,
            [Attachment("step", "hh7_v3.step", content)],
            store_twin=lambda kind, filename, body: repo.write_digital_twin_file(pkg.id, kind, filename, body),
        ),
    )
    package = repo.get(package_id)
    payload = build_simulation_payload(package, repo, root_path="")
    assert payload["hasMesh"] is True
    assert payload["cadFile"] == "hh7_v3.step"
    assert payload["articulated"] is True
    assert payload["kinematicsSource"] == "suggested"
    assert payload["meshUrl"] == f"/api/packages/{package_id}/simulation/mesh"
    assert payload["parts"][:7] == ["base_link", "link1", "link2", "link3", "link4", "link5", "link6"]
    assert len(payload["joints"]) == 6
    assert (repo.layout.cad_dir(package_id) / "hh7_v3.glb").is_file()


def test_convert_preserves_link_names(tmp_path: Path):
    source = _hh7_step()
    dest = tmp_path / "robot.glb"
    info = convert_step_to_glb(source, dest)
    assert info["parts"][:7] == ["base_link", "link1", "link2", "link3", "link4", "link5", "link6"]
    assert glb_part_names(dest)[:7] == ["base_link", "link1", "link2", "link3", "link4", "link5", "link6"]
    import json
    import struct

    data = dest.read_bytes()
    chunk_len, chunk_type = struct.unpack_from("<II", data, 12)
    meta = json.loads(data[20 : 20 + chunk_len])
    node_names = [(node or {}).get("name") for node in meta.get("nodes") or []]
    mesh_names = [(mesh or {}).get("name") for mesh in meta.get("meshes") or []]
    assert "base_link:1" not in node_names
    assert set(mesh_names) >= {"base_link", "link1", "link6"}


def test_has_robot_kinematics_false_for_sample(tmp_path: Path):
    repo, package_id = _repo(tmp_path)
    assert has_robot_kinematics(repo.get(package_id)) is False


SIM_URDF = Path("/home/user/workspace/camtic-digital-simulator/assets/hh7_v3.urdf")


def test_suggested_payload_serves_synthesized_urdf(tmp_path: Path):
    from xml.etree import ElementTree as ET

    from app.simulation import resolve_kinematics

    repo, package_id = _repo(tmp_path)
    parts = ["base_link", "link1", "link2", "link3", "link4", "link5", "link6"]
    kin = resolve_kinematics(repo.get(package_id), parts)
    assert kin["source"] == "suggested"
    assert kin["articulated"] is True
    root = ET.fromstring(kin["urdfText"])
    assert [j.get("name") for j in root.findall("joint")] == ["J1", "J2", "J3", "J4", "J5", "J6"]
    assert {link.get("name") for link in root.findall("link")} == set(parts)
    # 부분 이름만 있으면 추정하지 않는다
    assert resolve_kinematics(repo.get(package_id), ["M1509-prt0"])["urdfText"] is None


def test_attached_urdf_is_used_and_served(tmp_path: Path):
    source = _hh7_step()
    if not SIM_URDF.is_file():
        pytest.skip("HH7 URDF 파일이 없습니다.")
    repo, package_id = _repo(tmp_path)
    repo.update_and_rewrite(
        package_id,
        lambda pkg: apply_attachments(
            pkg,
            [
                Attachment("step", "hh7_v3.step", source.read_bytes()),
                Attachment("file", "hh7_v3.urdf", SIM_URDF.read_bytes()),
            ],
            store_twin=lambda kind, filename, body: repo.write_digital_twin_file(pkg.id, kind, filename, body),
        ),
    )
    payload = build_simulation_payload(repo.get(package_id), repo, root_path="")
    assert payload["kinematicsSource"] == "urdf"
    assert payload["articulated"] is True
    assert payload["urdfUrl"] == f"/api/packages/{package_id}/simulation/urdf"
    assert payload["joints"][1]["pivot"] == pytest.approx([0.04, 0.07, 0.446], abs=1e-4)


def test_urdf_with_unmatched_links_is_not_articulated(tmp_path: Path):
    from app.simulation import resolve_kinematics

    if not SIM_URDF.is_file():
        pytest.skip("HH7 URDF 파일이 없습니다.")
    repo, package_id = _repo(tmp_path)
    repo.update_and_rewrite(
        package_id,
        lambda pkg: apply_attachments(pkg, [Attachment("file", "hh7_v3.urdf", SIM_URDF.read_bytes())]),
    )
    kin = resolve_kinematics(repo.get(package_id), ["M1509-prt0", "M1509-prt1"])
    assert kin["source"] == "urdf"
    assert kin["articulated"] is False
    assert any("정지 형상" in item for item in kin["warnings"])
