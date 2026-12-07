"""URDF 첨부 STL을 링크 이름 파트 GLB로 묶어 시뮬레이션 메시에 쓴다."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
from typing import Any, Iterable, Optional

from utils.log_setup import LogSetup

logger = LogSetup.get_logger(__name__)

_LINK_COLOR = (171, 195, 218, 255)
_TIP_COLOR = (71, 159, 217, 255)
_NAMED_LINKS = ("base_link", "link1", "link2", "link3", "link4", "link5", "link6")

# 패키지 id → data/robot_specs/urdf/<name>/meshes
PACKAGE_URDF_MESH_DIRS = {
    "Doosan_M1509_AAS_Template_v0.3": "doosan",
    "Hyundai_HH7_AAS_Template_v0.3": "hh7",
    "Epson_LS6_602_AAS_Template_v0.1": "epson",
    "Igus_DLE_DR_0001_AAS_Template_v0.1": "delta",
}


def urdf_mesh_cache_path(package_dir: Path) -> Path:
    return package_dir / "sim" / "urdf_parts.glb"


def parts_match_urdf(parts: Iterable[str], urdf_link_names: set[str]) -> bool:
    """STEP/GLB 파트 이름이 URDF 링크와 맞아 관절 구동에 쓸 수 있는지."""
    if not urdf_link_names:
        return False
    available = set(parts)
    # base 제외한 자식 링크 중 하나라도 맞으면 부분 구동 가능, 절반 이상이면 STEP 우선
    children = {name for name in urdf_link_names if name != "base_link"}
    if not children:
        return "base_link" in available
    matched = sum(1 for name in children if name in available)
    return matched >= max(1, (len(children) + 1) // 2)


def build_glb_from_stls(
    stls: dict[str, bytes],
    dest: Path,
    *,
    meters_per_unit: float = 0.001,
) -> dict[str, Any]:
    """링크 이름 → STL 바이트로 flat 파트 GLB를 만든다.

    robot_specs URDF visual 은 ``scale="0.001 0.001 0.001"``(mm→m) 이므로
    기본도 동일하게 미터로 맞춘다. STEP 기반 HH7 GLB 와 같은 월드 좌표(m)다.
    """
    import numpy as np
    import trimesh

    if not stls:
        raise ValueError("STL 메시가 없습니다.")
    if meters_per_unit <= 0:
        raise ValueError("meters_per_unit 은 양수여야 합니다.")

    out = trimesh.Scene()
    parts: list[str] = []
    rank = {name: index for index, name in enumerate(_NAMED_LINKS)}

    def sort_key(name: str) -> tuple[int, int, str]:
        if name in rank:
            return (0, rank[name], name)
        return (1, 0, name)

    scale = float(meters_per_unit)
    for name in sorted(stls, key=sort_key):
        raw = stls[name]
        mesh = trimesh.load_mesh(io.BytesIO(raw), file_type="stl")
        if not isinstance(mesh, trimesh.Trimesh) or len(mesh.vertices) == 0:
            continue
        mesh = mesh.copy()
        if scale != 1.0:
            mesh.apply_scale(scale)
        mesh.remove_unreferenced_vertices()
        # HH7 STEP GLB 와 같이 material 기반으로 보낸다(COLOR_0 없음).
        rgba = _TIP_COLOR if name in {"link6", "moving_platform"} else _LINK_COLOR
        mesh.visual = trimesh.visual.TextureVisuals(
            material=trimesh.visual.material.PBRMaterial(
                baseColorFactor=np.array(rgba, dtype=np.uint8),
                metallicFactor=0.18,
                roughnessFactor=0.2,
            )
        )
        out.add_geometry(mesh, geom_name=name, node_name=name)
        parts.append(name)

    if not parts:
        raise RuntimeError("유효한 STL 파트를 만들지 못했습니다.")

    dest.parent.mkdir(parents=True, exist_ok=True)
    out.export(dest)
    if not dest.is_file() or dest.stat().st_size == 0:
        raise RuntimeError("URDF 파트 GLB를 쓰지 못했습니다.")
    logger.info("Built URDF mesh GLB %s (%d bytes, %d parts)", dest, dest.stat().st_size, len(parts))
    return {"path": dest, "parts": parts, "bytes": dest.stat().st_size}


def _fingerprint(stls: dict[str, bytes], meters_per_unit: float = 0.001) -> str:
    digest = hashlib.sha1()
    digest.update(f"scale={meters_per_unit:.9f}\n".encode("utf-8"))
    for name in sorted(stls):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(stls[name])
    return digest.hexdigest()


def ensure_urdf_parts_glb(
    package_dir: Path,
    stls: dict[str, bytes],
    *,
    meters_per_unit: float = 0.001,
) -> dict[str, Any]:
    """동일 STL·스케일 지문이 있으면 캐시 GLB를 재사용한다."""
    dest = urdf_mesh_cache_path(package_dir)
    stamp = package_dir / "sim" / "urdf_parts.sha1"
    digest = _fingerprint(stls, meters_per_unit)
    if dest.is_file() and stamp.is_file() and stamp.read_text().strip() == digest:
        from .step_mesh import glb_part_names

        return {
            "path": dest,
            "parts": glb_part_names(dest),
            "bytes": dest.stat().st_size,
            "cached": True,
        }
    info = build_glb_from_stls(stls, dest, meters_per_unit=meters_per_unit)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(digest + "\n")
    info["cached"] = False
    return info


def stls_from_bytes(files: list[tuple[str, bytes]]) -> dict[str, bytes]:
    """파일명(확장자 제외)을 링크 이름으로 쓴다."""
    out: dict[str, bytes] = {}
    for name, content in files:
        if not content:
            continue
        path = Path(name)
        if path.suffix.lower() != ".stl":
            continue
        out[path.stem] = content
    return out


def stls_from_directory(mesh_dir: Path) -> dict[str, bytes]:
    if not mesh_dir.is_dir():
        return {}
    return {path.stem: path.read_bytes() for path in sorted(mesh_dir.glob("*.stl")) if path.is_file()}


def resolve_robot_specs_meshes(data_root: Path, package_id: str) -> Optional[Path]:
    key = PACKAGE_URDF_MESH_DIRS.get(package_id)
    if not key:
        return None
    path = data_root / "robot_specs" / "urdf" / key / "meshes"
    return path if path.is_dir() else None
