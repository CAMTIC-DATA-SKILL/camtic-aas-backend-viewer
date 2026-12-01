from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest
from basyx.aas import model
from fastapi.testclient import TestClient

from app.main import create_app
from app.property_edit import PropertyEditError, update_concept_field, update_property_value
from app.repository import AasxPackage, AasxRepository
from app.value_snapshot import _element_at
from config import resolve_storage, settings
from scripts.create_sample_aasx import build_camtic_sample, write_aasx

NAMEPLATE = "https://camtic.or.kr/aas/sample/sm/Nameplate"
TECHNICAL = "https://camtic.or.kr/aas/sample/sm/TechnicalData"
SPINDLE = "https://camtic.or.kr/cd/MaxSpindleSpeed"


def _repository(tmp_path: Path) -> AasxRepository:
    repo = AasxRepository(resolve_storage(tmp_path))
    repo.reload()
    return repo


def _write_sample(tmp_path: Path) -> AasxRepository:
    path = resolve_storage(tmp_path).aasx_path("camtic_sample")
    path.parent.mkdir(parents=True, exist_ok=True)
    write_aasx(path, *build_camtic_sample())
    return _repository(tmp_path)


def _property(package: AasxPackage, submodel_id: str, path: str) -> model.Property:
    submodel = package.get_identifiable(submodel_id, model.Submodel)
    assert submodel is not None
    element = _element_at(submodel, path)
    assert isinstance(element, model.Property)
    return element


def test_update_casts_number_clears_blank_and_rejects_other_elements():
    enabled = model.Property("Enabled", model.datatypes.Boolean, value=True)
    speed = model.Property("Speed", model.datatypes.Int, value=1)
    collection = model.SubmodelElementCollection("Limits", [speed])
    submodel = model.Submodel("urn:test:state", id_short="State", submodel_element=[enabled, collection])
    package = AasxPackage(
        id="pkg",
        path=Path("pkg.aasx"),
        loaded_at=datetime.now(timezone.utc),
        objects=model.DictIdentifiableStore([submodel]),
    )

    cleared = update_property_value(package, "urn:test:state", "Enabled", "")
    assert enabled.value is None
    assert cleared["value"] is None

    stored = update_property_value(package, "urn:test:state", "Enabled", False)
    assert enabled.value is False
    assert stored["value"] == "false"
    assert update_property_value(package, "urn:test:state", "Limits.Speed", 0)["value"] == "0"
    assert speed.value == 0

    with pytest.raises(PropertyEditError) as missing:
        update_property_value(package, "urn:test:state", "Missing", "1")
    assert missing.value.status_code == 404
    with pytest.raises(PropertyEditError) as wrong_type:
        update_property_value(package, "urn:test:state", "Limits", "1")
    assert wrong_type.value.status_code == 400
    with pytest.raises(PropertyEditError):
        update_property_value(package, "urn:test:state", "Limits.Speed", "fast")
    assert speed.value == 0
    assert submodel.administration is not None
    assert submodel.administration.version == "1"
    assert submodel.administration.revision == "3"
    unchanged = update_property_value(package, "urn:test:state", "Limits.Speed", "0")
    assert unchanged["changed"] is False
    assert submodel.administration.revision == "3"


def test_rewrite_persists_property_edits(tmp_path: Path):
    repo = _write_sample(tmp_path)
    saved, updated = repo.update_and_rewrite(
        "camtic_sample",
        lambda pkg: update_property_value(pkg, TECHNICAL, "Axes[0].TravelMm", "810"),
    )
    assert updated["value"] == "810.0"
    assert updated["changed"] is True
    assert updated["version"] == "1"
    assert updated["revision"] == "1"
    assert _property(saved, TECHNICAL, "Axes[0].TravelMm").value == 810.0
    technical = saved.get_identifiable(TECHNICAL, model.Submodel)
    assert technical is not None
    assert technical.administration is not None
    assert technical.administration.revision == "1"

    saved, cleared = repo.update_and_rewrite(
        "camtic_sample",
        lambda pkg: update_property_value(pkg, NAMEPLATE, "SerialNumber", ""),
    )
    assert cleared["value"] is None
    assert cleared["version"] == "3"
    assert cleared["revision"] == "1"
    assert _property(saved, NAMEPLATE, "SerialNumber").value is None
    nameplate = saved.get_identifiable(NAMEPLATE, model.Submodel)
    assert nameplate is not None
    assert nameplate.administration is not None
    assert nameplate.administration.version == "3"
    assert nameplate.administration.revision == "1"

    with pytest.raises(PropertyEditError):
        repo.update_and_rewrite(
            "camtic_sample",
            lambda pkg: update_property_value(pkg, NAMEPLATE, "ManufacturerName", "CAMTIC"),
        )
    reloaded = repo.get("camtic_sample")
    assert reloaded is not None
    assert _property(reloaded, TECHNICAL, "Axes[0].TravelMm").value == 810.0
    assert _property(reloaded, NAMEPLATE, "SerialNumber").value is None


def _iec(package: AasxPackage, concept_id: str) -> model.DataSpecificationIEC61360:
    concept = package.get_identifiable(concept_id, model.ConceptDescription)
    assert concept is not None
    content = next(
        spec.data_specification_content
        for spec in concept.embedded_data_specifications
        if isinstance(spec.data_specification_content, model.DataSpecificationIEC61360)
    )
    assert isinstance(content, model.DataSpecificationIEC61360)
    return content


def test_update_concept_name_unit_and_data_type(tmp_path: Path):
    repo = _write_sample(tmp_path)
    saved, renamed = repo.update_and_rewrite(
        "camtic_sample",
        lambda pkg: update_concept_field(pkg, SPINDLE, "preferredName", "최대 회전수", "ko"),
    )
    assert renamed["changed"] is True
    assert renamed["revision"] == "1"
    assert renamed["preferredName"]["ko"] == "최대 회전수"
    assert dict(_iec(saved, SPINDLE).preferred_name)["ko"] == "최대 회전수"

    saved, unit = repo.update_and_rewrite(
        "camtic_sample",
        lambda pkg: update_concept_field(pkg, SPINDLE, "unit", "rpm", None),
    )
    assert unit["value"] == "rpm"
    assert unit["revision"] == "2"
    assert _iec(saved, SPINDLE).unit == "rpm"

    saved, typed = repo.update_and_rewrite(
        "camtic_sample",
        lambda pkg: update_concept_field(pkg, SPINDLE, "dataType", "INTEGER_MEASURE", None),
    )
    assert typed["dataType"] == "INTEGER_MEASURE"
    assert _iec(saved, SPINDLE).data_type == model.DataTypeIEC61360.INTEGER_MEASURE
    concept = saved.get_identifiable(SPINDLE, model.ConceptDescription)
    assert concept is not None
    assert concept.administration is not None
    assert concept.administration.version == "1"
    assert concept.administration.revision == "3"

    with pytest.raises(PropertyEditError):
        update_concept_field(saved, SPINDLE, "dataType", "not-a-type", None)


def test_patch_property_endpoint(tmp_path: Path):
    _write_sample(tmp_path)
    custom = replace(
        settings,
        storage=resolve_storage(tmp_path),
        manufacturing=replace(settings.manufacturing, enabled=False, auto_connect_opcua=False),
        mqtt=replace(settings.mqtt, enabled=False),
    )
    with TestClient(create_app(custom)) as client:
        response = client.patch(
            "/api/packages/camtic_sample/properties",
            json={"submodelId": TECHNICAL, "path": "MaxSpindleSpeed", "value": "13000"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["value"] == "13000"
        assert body["valueType"] == "xs:int"
        assert body["packageId"] == "camtic_sample"
        assert body["changed"] is True
        assert body["version"] == "1"
        assert body["revision"] == "1"
        assert body["history"][0]["previous"] == "12000"
        assert body["history"][0]["value"] == "13000"

        history = client.get(
            "/api/packages/camtic_sample/properties/history",
            params={"submodelId": TECHNICAL, "path": "MaxSpindleSpeed"},
        )
        assert history.status_code == 200
        assert history.json()["entries"][0]["revision"] == "1"

        concept = client.patch(
            "/api/packages/camtic_sample/concepts",
            json={
                "conceptId": SPINDLE,
                "field": "unit",
                "value": "rpm",
                "submodelId": TECHNICAL,
                "path": "MaxSpindleSpeed",
            },
        )
        assert concept.status_code == 200
        concept_body = concept.json()
        assert concept_body["unit"] == "rpm"
        assert concept_body["revision"] == "1"
        assert concept_body["history"][0]["field"] == "unit"
        assert concept_body["history"][0]["value"] == "rpm"

        rejected = client.patch(
            "/api/packages/camtic_sample/properties",
            json={"submodelId": TECHNICAL, "path": "MaxSpindleSpeed", "value": "fast"},
        )
        assert rejected.status_code == 400
        package = client.app.state.repository.get("camtic_sample")
    assert package is not None
    assert _property(package, TECHNICAL, "MaxSpindleSpeed").value == 13000
