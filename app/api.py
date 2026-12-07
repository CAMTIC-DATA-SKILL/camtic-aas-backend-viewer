import binascii
import io
import json
import zipfile
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import quote

from basyx.aas import model
from basyx.aas.adapter.json import AASToJsonEncoder, object_store_to_json
from basyx.aas.adapter.xml import write_aas_xml_file
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from .documentation import (
    Attachment,
    apply_attachments,
    documentation_needs_patch,
    patch_documentation_slots,
    public_file_url,
    serialize_documentation,
)
from .opc_ua import OpcUaSession
from .opcua_api import captured_property_values, get_opcua
from .opcua_export import ARTIFACT_NAMES, generate_opcua_artifacts, list_artifacts
from .repository import AasxPackage, AasxRepository, write_aasx_bytes
from .publish_plan import current_publish_plan
from .property_edit import (
    PropertyEditError,
    read_revisions,
    record_revision,
    update_concept_field,
    update_property_value,
)
from .serializers import TreeBuilder, decode_id, encode_id, package_summary
from .simulation import build_simulation_payload, ensure_package_mesh, resolve_kinematics
from .value_snapshot import capture_object_store

router = APIRouter(prefix="/api")


class PropertyValueUpdate(BaseModel):
    submodelId: str
    path: str
    value: Any = None


class ConceptFieldUpdate(BaseModel):
    conceptId: str
    field: str
    value: Any = None
    lang: Optional[str] = None
    submodelId: Optional[str] = None
    path: Optional[str] = None

_ARTIFACT_MEDIA = {
    "nodeset.xml": "application/xml",
    "engineering.csv": "text/csv",
    "syscfg.json": "application/json",
}


def get_repository(request: Request) -> AasxRepository:
    return request.app.state.repository


def get_package(package_id: str, repository: AasxRepository = Depends(get_repository)) -> AasxPackage:
    package = repository.get(package_id)
    if package is None:
        raise HTTPException(status_code=404, detail=f"Package '{package_id}' not found")
    return package


def get_loaded_package(package: AasxPackage = Depends(get_package)) -> AasxPackage:
    if package.error:
        raise HTTPException(
            status_code=422, detail=f"Package '{package.id}' failed to load: {package.error}"
        )
    return package


def _decode_identifier(encoded: str) -> str:
    try:
        return decode_id(encoded)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Identifier must be base64url encoded")


def _resolve_shell_id(aas_id: str) -> str:
    """base64url 인코딩된 AAS id 또는 원문 URN/IRI 를 허용한다."""
    try:
        return decode_id(aas_id)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        if ":" in aas_id or "/" in aas_id:
            return aas_id
        raise HTTPException(
            status_code=400,
            detail="AAS id must be base64url encoded, or a raw URN/IRI",
        )


def _package_by_shell_id(aas_id: str, repository: AasxRepository) -> tuple[str, AasxPackage]:
    shell_id = _resolve_shell_id(aas_id)
    package = repository.find_by_shell_id(shell_id)
    if package is None:
        raise HTTPException(
            status_code=404,
            detail=f"No package found for AssetAdministrationShell id '{shell_id}'",
        )
    return shell_id, package


def _artifacts_payload(package: AasxPackage, repository: AasxRepository, shell_id: Optional[str] = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "packageId": package.id,
        "artifacts": list_artifacts(repository.artifact_dir(package.id)),
    }
    if shell_id is not None:
        payload["aasId"] = shell_id
        payload["aasIdBase64"] = encode_id(shell_id)
    return payload


def _artifacts_zip_response(package: AasxPackage, repository: AasxRepository) -> StreamingResponse:
    artifact_dir = repository.artifact_dir(package.id)
    files = [artifact_dir / name for name in ARTIFACT_NAMES if (artifact_dir / name).is_file()]
    if not files:
        raise HTTPException(
            status_code=404, detail="No OPC-UA artifacts found. Upload or regenerate first."
        )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            zf.write(path, arcname=path.name)
    buffer.seek(0)
    filename = f"{package.id}_opcua_artifacts.zip"
    return StreamingResponse(
        buffer,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


def _artifact_file_response(
    package: AasxPackage, repository: AasxRepository, artifact_name: str
) -> FileResponse:
    if artifact_name not in ARTIFACT_NAMES:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown artifact '{artifact_name}'. Allowed: {', '.join(ARTIFACT_NAMES)}",
        )
    path = repository.artifact_dir(package.id) / artifact_name
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"Artifact '{artifact_name}' not found")
    return FileResponse(
        path=path,
        media_type=_ARTIFACT_MEDIA.get(artifact_name, "application/octet-stream"),
        filename=artifact_name,
    )


def _get_identifiable(package: AasxPackage, encoded_id: str, type_: type) -> Any:
    identifier = _decode_identifier(encoded_id)
    obj = package.get_identifiable(identifier, type_)
    if obj is None:
        raise HTTPException(
            status_code=404, detail=f"{type_.__name__} '{identifier}' not found in '{package.id}'"
        )
    return obj


def _aas_json(obj: Any) -> Response:
    return Response(content=json.dumps(obj, cls=AASToJsonEncoder), media_type="application/json")


def _content_disposition(filename: str) -> dict[str, str]:
    return {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}


def _download_headers(filename: str, captured: int) -> dict[str, str]:
    return {**_content_disposition(filename), "X-Captured-Values": str(captured)}


def _captured_store(
    package: AasxPackage, repository: Optional[AasxRepository], session: Optional[OpcUaSession]
) -> tuple[Optional[model.DictIdentifiableStore], int]:
    if package.error or repository is None or session is None:
        return None, 0
    values = captured_property_values(package, repository, session)
    return capture_object_store(package.objects, values)


def _serialize_package(
    package: AasxPackage,
    file_format: Literal["aasx", "json", "xml"],
    repository: Optional[AasxRepository] = None,
    session: Optional[OpcUaSession] = None,
) -> Response:
    """구독 중인 현장 값이 있으면 Property 에 넣은 사본을 내려준다. 원본 파일과 메모리 모델은 그대로 둔다."""
    try:
        captured_store, captured = _captured_store(package, repository, session)
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to capture live values: {e}"
        ) from e

    if file_format == "aasx":
        if captured_store is None:
            if not package.path.is_file():
                raise HTTPException(status_code=404, detail="AASX file not found on disk")
            return FileResponse(
                path=package.path,
                media_type="application/asset-administration-shell-package",
                filename=package.file_name,
                headers={"X-Captured-Values": "0"},
            )
        filename = f"{package.id}_snapshot.aasx"
        return Response(
            content=write_aasx_bytes(package, captured_store),
            media_type="application/asset-administration-shell-package",
            headers=_download_headers(filename, captured),
        )

    if package.error:
        raise HTTPException(
            status_code=422, detail=f"Package '{package.id}' failed to load: {package.error}"
        )

    objects = captured_store if captured_store is not None else package.objects
    stem = f"{package.id}_snapshot" if captured else package.id
    try:
        if file_format == "json":
            content = object_store_to_json(objects, indent=2, ensure_ascii=False)
            filename = f"{stem}.json"
            return Response(
                content=content.encode("utf-8"),
                media_type="application/json; charset=utf-8",
                headers=_download_headers(filename, captured),
            )
        buffer = io.BytesIO()
        write_aas_xml_file(buffer, objects, pretty_print=True)
        filename = f"{stem}.xml"
        return Response(
            content=buffer.getvalue(),
            media_type="application/xml",
            headers=_download_headers(filename, captured),
        )
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to serialize package as {file_format}: {e}"
        ) from e


def _tree_builder(request: Request, package: AasxPackage) -> TreeBuilder:
    root_path = request.scope.get("root_path", "")

    def file_url(name: str) -> str:
        return f"{root_path}/api/packages/{quote(package.id, safe='')}/files/{quote(name.lstrip('/'))}"

    return TreeBuilder(package, file_url)


def _summary(package: AasxPackage, repository: AasxRepository) -> dict[str, Any]:
    artifacts = list_artifacts(repository.artifact_dir(package.id))
    return package_summary(package, artifact_count=len(artifacts))


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/bridge/publish-plan")
def get_bridge_publish_plan() -> dict[str, Any]:
    """브리지(camtic-opcua-mqtt-bridge)가 받아 가는 발행 계획. 호출 시점의 카탈로그·산출물로 계산한다."""
    try:
        return current_publish_plan()
    except LookupError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@router.get("/packages")
def list_packages(repository: AasxRepository = Depends(get_repository)) -> list[dict[str, Any]]:
    return [_summary(p, repository) for p in repository.list()]


@router.post("/packages/reload")
def reload_packages(repository: AasxRepository = Depends(get_repository)) -> list[dict[str, Any]]:
    repository.reload()
    for package in repository.list():
        if package.error or list_artifacts(repository.artifact_dir(package.id)):
            continue
        try:
            generate_opcua_artifacts(package, repository.artifact_dir(package.id))
        except Exception:
            pass
    return [_summary(p, repository) for p in repository.list()]


@router.post("/packages")
async def upload_package(
    request: Request,
    file: UploadFile = File(...),
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    """AASX 파일을 업로드하고 OPC-UA 산출물(nodeset.xml, engineering.csv, syscfg.json)을 생성한다."""
    filename = file.filename or ""
    if not filename.lower().endswith(".aasx"):
        raise HTTPException(status_code=400, detail="Only .aasx files are allowed")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    try:
        package = repository.save_upload(filename, content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    artifacts_info: Optional[dict[str, Any]] = None
    if not package.error:
        try:
            artifacts_info = generate_opcua_artifacts(
                package, repository.artifact_dir(package.id)
            )
        except Exception as e:
            raise HTTPException(
                status_code=500, detail=f"Package saved but artifact generation failed: {e}"
            ) from e

    return {
        "package": _summary(package, repository),
        "artifacts": artifacts_info,
        "documentation": (
            _ensured_documentation_payload(request, repository, package)
            if not package.error
            else None
        ),
    }


@router.get("/packages/{package_id}")
def get_package_summary(
    package: AasxPackage = Depends(get_package),
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    return _summary(package, repository)


@router.delete("/packages/{package_id}")
def delete_package(
    package_id: str,
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    """AASX 패키지와 관련 OPC-UA 산출물을 삭제한다."""
    if repository.get(package_id) is None:
        raise HTTPException(status_code=404, detail=f"Package '{package_id}' not found")
    if not repository.delete(package_id):
        raise HTTPException(status_code=404, detail=f"Package '{package_id}' not found")
    return {"deleted": package_id}


@router.get("/packages/{package_id}/download")
def download_package(
    package: AasxPackage = Depends(get_package),
    file_format: Literal["aasx", "json", "xml"] = Query("aasx", alias="format"),
    repository: AasxRepository = Depends(get_repository),
    session: OpcUaSession = Depends(get_opcua),
) -> Response:
    """패키지를 AASX, JSON, XML 로 다운로드한다.

    이 패키지를 구독 중이면 그 시점의 OPC-UA 값을 Property 에 넣어 내려준다.
    구독 값이 없으면 디스크의 원본을 그대로 내려준다.
    """
    return _serialize_package(package, file_format, repository, session)


@router.patch("/packages/{package_id}/properties")
def patch_property_value(
    body: PropertyValueUpdate,
    package: AasxPackage = Depends(get_loaded_package),
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Property 값을 수정하고 AASX에 저장한다. 빈 값이면 저장된 값을 지운다."""
    try:
        saved, updated = repository.update_and_rewrite(
            package.id,
            lambda pkg: update_property_value(pkg, body.submodelId, body.path, body.value),
        )
    except PropertyEditError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Package '{package.id}' not found") from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to update property: {exc}") from exc
    updated["packageId"] = saved.id
    updated["history"] = record_revision(repository.layout.package_config_path(saved.id), updated)
    return updated


@router.patch("/packages/{package_id}/concepts")
def patch_concept_field(
    body: ConceptFieldUpdate,
    package: AasxPackage = Depends(get_loaded_package),
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Concept Description의 개념 이름, 단위, 데이터 타입을 수정하고 개념 개정을 남긴다."""
    try:
        saved, updated = repository.update_and_rewrite(
            package.id,
            lambda pkg: update_concept_field(pkg, body.conceptId, body.field, body.value, body.lang),
        )
    except PropertyEditError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Package '{package.id}' not found") from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to update concept: {exc}") from exc
    updated["packageId"] = saved.id
    updated["submodelId"] = body.submodelId
    updated["path"] = body.path
    if body.submodelId and body.path:
        updated["history"] = record_revision(repository.layout.package_config_path(saved.id), updated)
    else:
        updated["history"] = []
    return updated


@router.get("/packages/{package_id}/properties/history")
def get_property_history(
    submodelId: str,
    path: str,
    package: AasxPackage = Depends(get_loaded_package),
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Property 값 수정으로 올라간 서브모델 개정 이력을 최신순으로 반환한다."""
    return {
        "packageId": package.id,
        "submodelId": submodelId,
        "path": path,
        "entries": read_revisions(repository.layout.package_config_path(package.id), submodelId, path),
    }


@router.get("/packages/{package_id}/tree")
def get_package_tree(
    request: Request, package: AasxPackage = Depends(get_loaded_package)
) -> dict[str, Any]:
    return _tree_builder(request, package).package_tree()


@router.get("/packages/{package_id}/environment")
def get_environment(package: AasxPackage = Depends(get_loaded_package)) -> Response:
    """패키지 전체를 표준 AAS JSON Environment 형식으로 반환한다."""
    return Response(content=object_store_to_json(package.objects), media_type="application/json")


@router.get("/packages/{package_id}/shells/{aas_id}")
def get_shell(aas_id: str, package: AasxPackage = Depends(get_loaded_package)) -> Response:
    return _aas_json(_get_identifiable(package, aas_id, model.AssetAdministrationShell))


@router.get("/packages/{package_id}/submodels/{submodel_id}")
def get_submodel(submodel_id: str, package: AasxPackage = Depends(get_loaded_package)) -> Response:
    return _aas_json(_get_identifiable(package, submodel_id, model.Submodel))


@router.get("/packages/{package_id}/submodels/{submodel_id}/tree")
def get_submodel_tree(
    submodel_id: str, request: Request, package: AasxPackage = Depends(get_loaded_package)
) -> dict[str, Any]:
    submodel = _get_identifiable(package, submodel_id, model.Submodel)
    return _tree_builder(request, package).submodel_node(submodel)


@router.get("/packages/{package_id}/concept-descriptions/{cd_id}")
def get_concept_description(
    cd_id: str, package: AasxPackage = Depends(get_loaded_package)
) -> Response:
    return _aas_json(_get_identifiable(package, cd_id, model.ConceptDescription))


@router.get("/packages/{package_id}/thumbnail")
def get_thumbnail(package: AasxPackage = Depends(get_loaded_package)) -> Response:
    if package.thumbnail is None:
        raise HTTPException(status_code=404, detail="Package has no thumbnail")
    return Response(content=package.thumbnail, media_type=_guess_image_type(package.thumbnail))


@router.get("/packages/{package_id}/files/{file_path:path}")
def get_file(file_path: str, package: AasxPackage = Depends(get_loaded_package)) -> Response:
    """AASX 패키지에 포함된 보조 파일(File 요소, 썸네일 등)을 반환한다."""
    name = "/" + file_path
    if name not in package.files:
        raise HTTPException(status_code=404, detail=f"File '{name}' not found in '{package.id}'")
    content, content_type = package.read_file(name)
    file_name = name.rsplit("/", 1)[-1]
    return Response(
        content=content,
        media_type=content_type or "application/octet-stream",
        headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(file_name)}"},
    )


def _documentation_payload(request: Request, package: AasxPackage) -> dict[str, Any]:
    root_path = request.scope.get("root_path", "")

    def file_url(name: str) -> str:
        return public_file_url(root_path, package.id, name)

    return serialize_documentation(package, file_url)


def _ensured_documentation_payload(
    request: Request, repository: AasxRepository, package: AasxPackage
) -> dict[str, Any]:
    extra = {"created": False, "patched": []}
    if documentation_needs_patch(package):
        package, extra = repository.update_and_rewrite(package.id, patch_documentation_slots)
    payload = _documentation_payload(request, package)
    payload["created"] = bool(extra.get("created"))
    payload["patched"] = list(extra.get("patched") or [])
    return payload


@router.get("/packages/{package_id}/documentation")
def get_documentation(
    request: Request,
    package: AasxPackage = Depends(get_loaded_package),
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Documentation Submodel 항목과 첨부 파일 목록을 반환한다.

    메인 CAD/USD File 슬롯이 없으면 SemanticID를 붙인 빈 슬롯으로 패치한 뒤 반환한다.
    """
    return _ensured_documentation_payload(request, repository, package)


@router.post("/packages/{package_id}/documentation/files")
async def upload_documentation_files(
    request: Request,
    package: AasxPackage = Depends(get_loaded_package),
    repository: AasxRepository = Depends(get_repository),
    files: Optional[list[UploadFile]] = File(default=None),
    kinds: Optional[list[str]] = Form(default=None),
    names: Optional[list[str]] = Form(default=None),
    step: Optional[UploadFile] = File(default=None),
    usd: Optional[UploadFile] = File(default=None),
) -> dict[str, Any]:
    """Documentation Submodel에 STEP / USD / 기타 DT 모델링 파일을 첨부하고 AASX를 다시 저장한다."""
    attachments: list[Attachment] = []
    try:
        attachments.extend(await _as_named_attachments(files or [], kinds or [], names or []))
        attachments.extend(await _as_attachments("step", [step] if step else []))
        attachments.extend(await _as_attachments("usd", [usd] if usd else []))
        if not attachments:
            raise ValueError("첨부할 파일이 없습니다.")
        saved, added = repository.update_and_rewrite(
            package.id,
            lambda pkg: apply_attachments(
                pkg,
                attachments,
                store_twin=lambda kind, filename, content: repository.write_digital_twin_file(
                    pkg.id, kind, filename, content
                ),
            ),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except KeyError as e:
        raise HTTPException(status_code=404, detail=f"Package '{package.id}' not found") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to attach documentation files: {e}") from e

    if any(item.get("kind") == "step" for item in added.get("added") or []):
        try:
            ensure_package_mesh(repository, saved)
        except Exception:
            pass

    payload = _documentation_payload(request, saved)
    payload["created"] = added["created"]
    payload["patched"] = added.get("patched") or []
    payload["added"] = added["added"]
    payload["package"] = _summary(saved, repository)
    return payload


@router.get("/packages/{package_id}/simulation")
def get_simulation(
    request: Request,
    package: AasxPackage = Depends(get_loaded_package),
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    """Documentation 메인 STEP과 선택 URDF로 위젯 구동 정보를 반환한다."""
    root_path = request.scope.get("root_path", "")
    payload = build_simulation_payload(package, repository, root_path)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get("/packages/{package_id}/simulation/mesh")
def get_simulation_mesh(
    package: AasxPackage = Depends(get_loaded_package),
    repository: AasxRepository = Depends(get_repository),
) -> FileResponse:
    """변환된 STEP 메시(GLB)를 반환한다."""
    info = ensure_package_mesh(repository, package)
    mesh_path = info.get("meshPath")
    if mesh_path is None or not Path(mesh_path).is_file():
        detail = info.get("error") or "변환된 시뮬레이션 메시가 없습니다. Documentation에 STEP을 첨부하세요."
        raise HTTPException(status_code=404, detail=detail)
    return FileResponse(
        path=mesh_path,
        media_type="model/gltf-binary",
        filename=Path(mesh_path).name,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/packages/{package_id}/simulation/urdf")
def get_simulation_urdf(
    package: AasxPackage = Depends(get_loaded_package),
    repository: AasxRepository = Depends(get_repository),
) -> Response:
    """urdf-loader 에 넘길 URDF. Documentation 첨부 URDF가 없으면 링크 이름 기반 추정 URDF를 합성한다."""
    info = ensure_package_mesh(repository, package)
    kin = resolve_kinematics(package, list(info.get("parts") or []))
    if not kin["urdfText"]:
        raise HTTPException(status_code=404, detail="시뮬레이션용 URDF가 없습니다. Documentation에 .urdf를 첨부하세요.")
    return Response(
        content=kin["urdfText"],
        media_type="application/xml; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


async def _as_named_attachments(
    uploads: list[UploadFile], kinds: list[str], names: list[str]
) -> list[Attachment]:
    attachments: list[Attachment] = []
    for index, upload in enumerate(uploads):
        if upload is None or not (upload.filename or "").strip():
            continue
        content = await upload.read()
        if not content:
            raise ValueError(f"빈 파일은 첨부할 수 없습니다: {upload.filename}")
        kind = (kinds[index] if index < len(kinds) else "file").strip().lower()
        if kind not in {"step", "usd", "file"}:
            raise ValueError(f"알 수 없는 파일 종류입니다: {kind}")
        attachments.append(
            Attachment(
                kind=kind,  # type: ignore[arg-type]
                filename=upload.filename,
                content=content,
                content_type=upload.content_type or "",
                id_short=names[index] if index < len(names) else "",
            )
        )
    return attachments


async def _as_attachments(kind: str, uploads: list[Optional[UploadFile]]) -> list[Attachment]:
    attachments: list[Attachment] = []
    for upload in uploads:
        if upload is None or not (upload.filename or "").strip():
            continue
        content = await upload.read()
        if not content:
            raise ValueError(f"빈 파일은 첨부할 수 없습니다: {upload.filename}")
        attachments.append(
            Attachment(
                kind=kind,  # type: ignore[arg-type]
                filename=upload.filename,
                content=content,
                content_type=upload.content_type or "",
            )
        )
    return attachments


@router.get("/packages/{package_id}/artifacts")
def get_artifacts(
    package: AasxPackage = Depends(get_package),
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    return _artifacts_payload(package, repository)


@router.post("/packages/{package_id}/artifacts/generate")
def regenerate_artifacts(
    package: AasxPackage = Depends(get_loaded_package),
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    try:
        info = generate_opcua_artifacts(package, repository.artifact_dir(package.id))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    return info


@router.get("/packages/{package_id}/artifacts/download")
def download_artifacts_zip(
    package: AasxPackage = Depends(get_package),
    repository: AasxRepository = Depends(get_repository),
) -> StreamingResponse:
    """OPC-UA 산출물(nodeset.xml, engineering.csv, syscfg.json)을 ZIP으로 다운로드한다."""
    return _artifacts_zip_response(package, repository)


@router.get("/packages/{package_id}/artifacts/{artifact_name}")
def download_artifact(
    artifact_name: str,
    package: AasxPackage = Depends(get_package),
    repository: AasxRepository = Depends(get_repository),
) -> FileResponse:
    return _artifact_file_response(package, repository, artifact_name)


# ---------------------------------------------------------------- shells (by AAS id)
# aas_id: AAS Part 2 와 동일하게 base64url 인코딩 권장. 슬래시가 없는 URN 원문도 허용.


@router.get("/shells/{aas_id}/artifacts")
def get_shell_artifacts(
    aas_id: str,
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    """AAS id 로 OPC-UA 산출물 목록을 반환한다."""
    shell_id, package = _package_by_shell_id(aas_id, repository)
    return _artifacts_payload(package, repository, shell_id)


@router.post("/shells/{aas_id}/artifacts/generate")
def regenerate_shell_artifacts(
    aas_id: str,
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    shell_id, package = _package_by_shell_id(aas_id, repository)
    if package.error:
        raise HTTPException(
            status_code=422, detail=f"Package '{package.id}' failed to load: {package.error}"
        )
    try:
        info = generate_opcua_artifacts(package, repository.artifact_dir(package.id))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    info["aasId"] = shell_id
    info["aasIdBase64"] = encode_id(shell_id)
    return info


@router.get("/shells/{aas_id}/artifacts/download")
def download_shell_artifacts_zip(
    aas_id: str,
    repository: AasxRepository = Depends(get_repository),
) -> StreamingResponse:
    """AAS id 로 nodeset.xml / engineering.csv / syscfg.json ZIP 을 다운로드한다."""
    _, package = _package_by_shell_id(aas_id, repository)
    return _artifacts_zip_response(package, repository)


@router.get("/shells/{aas_id}/artifacts/{artifact_name}")
def download_shell_artifact(
    aas_id: str,
    artifact_name: str,
    repository: AasxRepository = Depends(get_repository),
) -> FileResponse:
    """AAS id 로 개별 OPC-UA 산출물을 다운로드한다."""
    _, package = _package_by_shell_id(aas_id, repository)
    return _artifact_file_response(package, repository, artifact_name)


@router.get("/shells/{aas_id}")
def get_shell_by_id(
    aas_id: str,
    repository: AasxRepository = Depends(get_repository),
) -> dict[str, Any]:
    """AssetAdministrationShell.id 로 패키지/셸 요약을 반환한다."""
    shell_id, package = _package_by_shell_id(aas_id, repository)
    shell = next(s for s in package.shells if s.id == shell_id)
    return {
        "aasId": shell_id,
        "aasIdBase64": encode_id(shell_id),
        "idShort": shell.id_short,
        "globalAssetId": shell.asset_information.global_asset_id,
        "package": _summary(package, repository),
    }


def _guess_image_type(data: bytes) -> Optional[str]:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data[8:12] == b"WEBP":
        return "image/webp"
    if data.lstrip().startswith(b"<svg") or b"<svg" in data[:256]:
        return "image/svg+xml"
    return "application/octet-stream"
