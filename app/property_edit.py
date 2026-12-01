"""AASX에 저장된 Property 값을 수정하고 서브모델 개정 이력을 남긴다."""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from basyx.aas import model

from utils.log_setup import LogSetup

from .repository import AasxPackage
from .value_snapshot import _coerce_property_value, _element_at

logger = LogSetup.get_logger(__name__)

HISTORY_FILE = "property-revisions.json"
MAX_HISTORY = 200
IEC61360_SPEC = "https://admin-shell.io/DataSpecificationTemplates/DataSpecificationIEC61360/3/0"
CONCEPT_FIELDS = frozenset({"preferredName", "unit", "dataType"})


class PropertyEditError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def update_property_value(
    package: AasxPackage, submodel_id: str, path: str, raw: Any
) -> dict[str, Any]:
    """Submodel 안의 Property 값을 바꾼다. 값이 바뀌면 서브모델 revision 을 올린다.

    빈 문자열과 None 은 값을 지운다. 저장된 값과 같으면 개정하지 않는다.
    """
    submodel_id = submodel_id.strip()
    path = path.strip()
    if not submodel_id or not path:
        raise PropertyEditError("submodelId 와 path 가 필요합니다.")

    submodel = package.get_identifiable(submodel_id, model.Submodel)
    if submodel is None:
        raise PropertyEditError(f"Submodel '{submodel_id}' 를 찾을 수 없습니다.", status_code=404)

    element = _element_at(submodel, path)
    if element is None:
        raise PropertyEditError(f"Property '{path}' 를 찾을 수 없습니다.", status_code=404)
    if not isinstance(element, model.Property):
        raise PropertyEditError(f"{path} 는 Property 가 아니라 {type(element).__name__} 입니다.")

    value_type = element.value_type
    if value_type is None:
        raise PropertyEditError(f"{path} 의 valueType 이 없어 저장할 수 없습니다.")

    previous = _stored_text(element.value)
    coerced: Any = None
    if _is_empty(raw):
        stored: Optional[str] = None
    else:
        try:
            coerced = _coerce_property_value(raw, value_type)
        except (TypeError, ValueError) as exc:
            type_name = model.datatypes.XSD_TYPE_NAMES.get(value_type, value_type.__name__)
            raise PropertyEditError(
                f"{path} 값은 {type_name} 형식으로 저장할 수 없습니다."
            ) from exc
        stored = _stored_text(coerced)

    version, revision = _administration(submodel)
    changed = stored != previous
    if changed:
        element.value = coerced
        version, revision = _bump_revision(submodel)
        logger.info(
            "Updated property %s / %s (revision %s)",
            submodel.id_short or submodel_id,
            path,
            revision,
        )

    return {
        "submodelId": submodel.id,
        "submodelIdShort": submodel.id_short,
        "path": path,
        "idShort": element.id_short,
        "valueType": model.datatypes.XSD_TYPE_NAMES.get(value_type),
        "previous": previous,
        "value": stored,
        "changed": changed,
        "version": version,
        "revision": revision,
    }


def update_concept_field(
    package: AasxPackage,
    concept_id: str,
    field: str,
    raw: Any,
    lang: Optional[str] = None,
) -> dict[str, Any]:
    """Concept Description의 개념 이름, 단위, 데이터 타입을 수정하고 개념 개정을 올린다."""
    concept_id = concept_id.strip()
    if field not in CONCEPT_FIELDS:
        raise PropertyEditError("field 는 preferredName, unit, dataType 중 하나여야 합니다.")
    concept = package.get_identifiable(concept_id, model.ConceptDescription)
    if concept is None:
        raise PropertyEditError(f"ConceptDescription '{concept_id}' 를 찾을 수 없습니다.", status_code=404)

    content = _iec61360(concept)
    previous = _concept_field_text(content, field, lang)
    stored = _apply_concept_field(content, field, raw, lang)
    version, revision = _administration(concept)
    changed = stored != previous
    if changed:
        version, revision = _bump_revision(concept)
        logger.info("Updated concept %s %s (revision %s)", concept_id, field, revision)
    return {
        "conceptId": concept.id,
        "field": field,
        "lang": lang,
        "previous": previous,
        "value": stored,
        "changed": changed,
        "version": version,
        "revision": revision,
        **_concept_snapshot(content),
    }


def record_revision(config_dir: Path, updated: dict[str, Any]) -> list[dict[str, Any]]:
    """값이 바뀐 경우에만 개정이력을 추가하고, 이 Property 의 최신순 이력을 돌려준다."""
    entries = _read_entries(config_dir)
    if updated.get("changed"):
        entries.append(
            {
                "at": datetime.now(timezone.utc).isoformat(),
                "submodelId": updated["submodelId"],
                "path": updated["path"],
                "idShort": updated.get("idShort"),
                "field": updated.get("field") or "value",
                "lang": updated.get("lang"),
                "previous": updated.get("previous"),
                "value": updated.get("value"),
                "version": updated.get("version"),
                "revision": updated.get("revision"),
            }
        )
        entries = entries[-MAX_HISTORY:]
        _write_entries(config_dir, entries)
    return _for_property(entries, updated["submodelId"], updated["path"])


def read_revisions(config_dir: Path, submodel_id: str, path: str) -> list[dict[str, Any]]:
    return _for_property(_read_entries(config_dir), submodel_id, path)


def _administration(identifiable: Any) -> tuple[Optional[str], Optional[str]]:
    admin = identifiable.administration
    if admin is None:
        return None, None
    return admin.version, admin.revision


def _bump_revision(identifiable: Any) -> tuple[str, str]:
    """개정 번호만 올린다. 버전이 없으면 AASd-005 에 맞춰 버전 1에서 시작한다."""
    admin = identifiable.administration
    if admin is None or not admin.version:
        version = "1"
        revision = "1"
        identifiable.administration = model.AdministrativeInformation(version=version, revision=revision)
        return version, revision
    current = admin.revision or "0"
    admin.revision = str(int(current) + 1) if str(current).isdigit() else "1"
    return admin.version, admin.revision


def _iec61360(concept: model.ConceptDescription) -> model.DataSpecificationIEC61360:
    for spec in concept.embedded_data_specifications:
        content = spec.data_specification_content
        if isinstance(content, model.DataSpecificationIEC61360):
            return content
    content = model.DataSpecificationIEC61360(
        preferred_name=model.PreferredNameTypeIEC61360({"en": concept.id_short or "concept"})
    )
    reference = model.ExternalReference(
        (model.Key(model.KeyTypes.GLOBAL_REFERENCE, IEC61360_SPEC),)
    )
    concept.embedded_data_specifications.append(
        model.EmbeddedDataSpecification(reference, content)
    )
    return content


def _concept_snapshot(content: model.DataSpecificationIEC61360) -> dict[str, Any]:
    return {
        "preferredName": dict(content.preferred_name) if content.preferred_name else {},
        "unit": content.unit,
        "dataType": content.data_type.name if content.data_type else None,
    }


def _concept_field_text(
    content: model.DataSpecificationIEC61360, field: str, lang: Optional[str]
) -> Optional[str]:
    if field == "unit":
        return content.unit
    if field == "dataType":
        return content.data_type.name if content.data_type else None
    names = dict(content.preferred_name or {})
    return names.get((lang or "").strip())


def _apply_concept_field(
    content: model.DataSpecificationIEC61360, field: str, raw: Any, lang: Optional[str]
) -> Optional[str]:
    if field == "unit":
        content.unit = None if _is_empty(raw) else str(raw).strip()
        return content.unit
    if field == "dataType":
        if _is_empty(raw):
            content.data_type = None
            return None
        name = str(raw).strip().upper().replace("-", "_")
        try:
            content.data_type = model.DataTypeIEC61360[name]
        except KeyError as exc:
            raise PropertyEditError(f"데이터 타입 '{raw}' 는 사용할 수 없습니다.") from exc
        return content.data_type.name
    language = (lang or "").strip()
    if not language:
        raise PropertyEditError("개념 이름에는 lang 이 필요합니다.")
    names = dict(content.preferred_name or {})
    if _is_empty(raw):
        names.pop(language, None)
        if not names:
            raise PropertyEditError("개념 이름은 한 개 이상 필요합니다.")
        stored = None
    else:
        names[language] = str(raw).strip()
        stored = names[language]
    content.preferred_name = model.PreferredNameTypeIEC61360(names)
    return stored


def _stored_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return model.datatypes.xsd_repr(value)


def _is_empty(raw: Any) -> bool:
    return raw is None or (isinstance(raw, str) and raw == "")


def _history_file(config_dir: Path) -> Path:
    return config_dir / HISTORY_FILE


def _read_entries(config_dir: Path) -> list[dict[str, Any]]:
    path = _history_file(config_dir)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("Property revision history를 읽지 못했습니다: %s", path, exc_info=True)
        return []
    entries = payload.get("entries") if isinstance(payload, dict) else None
    return [item for item in entries or [] if isinstance(item, dict)]


def _write_entries(config_dir: Path, entries: list[dict[str, Any]]) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    _history_file(config_dir).write_text(
        json.dumps({"entries": entries}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _for_property(entries: list[dict[str, Any]], submodel_id: str, path: str) -> list[dict[str, Any]]:
    matched = [
        item for item in entries if item.get("submodelId") == submodel_id and item.get("path") == path
    ]
    return list(reversed(matched))
