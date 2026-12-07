from pathlib import Path

from app.urdf_mesh import build_glb_from_stls, parts_match_urdf, stls_from_directory
from config import BASE_DIR


def test_parts_match_urdf_requires_majority():
    links = {"base_link", "link1", "link2", "link3", "link4", "link5", "link6"}
    assert parts_match_urdf(["base_link", "link1", "link2", "link3", "link4"], links)
    assert not parts_match_urdf(["M1509-prt0", "M1509-prt1"], links)


def test_build_glb_from_doosan_stls(tmp_path: Path):
    import trimesh

    mesh_dir = BASE_DIR / "data/robot_specs/urdf/doosan/meshes"
    if not mesh_dir.is_dir():
        return
    stls = stls_from_directory(mesh_dir)
    dest = tmp_path / "doosan.glb"
    info = build_glb_from_stls(stls, dest)
    assert dest.is_file()
    assert info["parts"][:7] == ["base_link", "link1", "link2", "link3", "link4", "link5", "link6"]
    scene = trimesh.load(dest, force="scene")
    extents = scene.extents
    assert extents.max() < 5.0  # mm→m 스케일
    assert extents.max() > 0.2
