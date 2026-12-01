"""OPC-UA 서버 카탈로그.

접속 정보(엔드포인트·보안 정책)만 둔다.
한 서버의 구독 캐시는 `aasId` 하나 또는 `aasIds` 여러 AAS 가 함께 읽는다.
구독 토픽은 각 AAS 산출물 engineering.csv 이고, 같은 OPC-UA 주소는 한 번만 구독한다.
현장 네임스페이스가 산출물(`ns=1`)과 다르면 `nodeIdNamespace` 를 적는다.

찾는 순서:
1. `{OPCUA_CATALOG_DIR}/catalog.json` (기본 `DATA_ROOT/config/opcua`)
2. 같은 폴더의 `catalog.local.json` 이 있으면 id 기준으로 덮어씀
3. 파일이 없으면 `.env` 의 OPCUA_* 한 대를 카탈로그로 쓴다

비밀번호는 카탈로그에 넣지 않는다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from config import OpcUaConfig, settings

CATALOG_FILENAME = "catalog.json"
LOCAL_CATALOG_FILENAME = "catalog.local.json"


@dataclass(frozen=True)
class CatalogServer:
    id: str
    name: str
    endpoint: str
    security_policy: str = "None"
    security_mode: str = "SignAndEncrypt"
    aas_ids: tuple[str, ...] = ()
    node_id_namespace: Optional[int] = None
    reverse_connect: Optional[bool] = None
    reverse_listen_host: Optional[str] = None
    reverse_listen_port: Optional[int] = None
    reverse_hello_timeout: Optional[float] = None
    reverse_server_uri: Optional[str] = None

    @property
    def aas_id(self) -> str:
        return self.aas_ids[0] if self.aas_ids else ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "endpoint": self.endpoint,
            "securityPolicy": self.security_policy,
            "securityMode": self.security_mode,
        }
        if self.aas_id:
            payload["aasId"] = self.aas_id
        if len(self.aas_ids) > 1:
            payload["aasIds"] = list(self.aas_ids)
        if self.node_id_namespace is not None:
            payload["nodeIdNamespace"] = self.node_id_namespace
        if self.reverse_connect is not None:
            payload["reverseConnect"] = self.reverse_connect
        if self.reverse_listen_host:
            payload["reverseListenHost"] = self.reverse_listen_host
        if self.reverse_listen_port is not None:
            payload["reverseListenPort"] = self.reverse_listen_port
        if self.reverse_hello_timeout is not None:
            payload["reverseHelloTimeout"] = self.reverse_hello_timeout
        if self.reverse_server_uri:
            payload["reverseServerUri"] = self.reverse_server_uri
        return payload


@dataclass(frozen=True)
class OpcUaCatalog:
    source: str
    default_server_id: str
    servers: tuple[CatalogServer, ...] = ()

    def get(self, server_id: str) -> Optional[CatalogServer]:
        key = (server_id or "").strip()
        if not key:
            return None
        for server in self.servers:
            if server.id == key:
                return server
        return None

    def default_server(self) -> Optional[CatalogServer]:
        return self.get(self.default_server_id) or (self.servers[0] if self.servers else None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "defaultServerId": self.default_server_id or None,
            "servers": [server.to_dict() for server in self.servers],
        }


def catalog_dir() -> Path:
    return settings.storage.opcua_catalog_dir


def catalog_candidates(directory: Path | None = None) -> list[Path]:
    root = directory or catalog_dir()
    return [root / CATALOG_FILENAME, root / LOCAL_CATALOG_FILENAME]


def load_catalog(
    directory: Path | None = None,
    fallback: OpcUaConfig | None = None,
) -> OpcUaCatalog:
    root = directory or catalog_dir()
    base_path, local_path = catalog_candidates(root)
    catalog: OpcUaCatalog | None = None
    sources: list[str] = []

    if base_path.is_file():
        catalog = _read_catalog(base_path)
        sources.append(str(base_path))
    if local_path.is_file():
        local = _read_catalog(local_path)
        sources.append(str(local_path))
        catalog = _merge_catalog(catalog, local) if catalog else local

    if catalog is None:
        return _from_config(fallback or settings.opcua)

    return OpcUaCatalog(
        source="+".join(sources),
        default_server_id=catalog.default_server_id,
        servers=catalog.servers,
    )


def _from_config(cfg: OpcUaConfig) -> OpcUaCatalog:
    server = CatalogServer(
        id=cfg.server_id or "default",
        name=cfg.client_name or cfg.server_id or "default",
        endpoint=cfg.endpoint,
        security_policy=cfg.security_policy,
        security_mode=cfg.security_mode,
        aas_ids=(),
    )
    return OpcUaCatalog(source="env", default_server_id=server.id, servers=(server,))


def _read_catalog(path: Path) -> OpcUaCatalog:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"카탈로그는 객체여야 합니다: {path}")
    servers = tuple(_parse_server(item, index) for index, item in enumerate(raw.get("servers") or []))
    if not servers:
        raise ValueError(f"카탈로그 서버가 없습니다: {path}")
    ids = [server.id for server in servers]
    if len(ids) != len(set(ids)):
        raise ValueError(f"카탈로그 서버 id 가 중복됩니다: {path}")
    default_id = str(raw.get("defaultServerId") or servers[0].id).strip()
    return OpcUaCatalog(source=str(path), default_server_id=default_id, servers=servers)


def _parse_server(raw: dict[str, Any], index: int) -> CatalogServer:
    if not isinstance(raw, dict):
        raise ValueError(f"servers[{index}] 는 객체여야 합니다.")
    server_id = str(raw.get("id") or "").strip()
    endpoint = str(raw.get("endpoint") or "").strip()
    if not server_id or not endpoint:
        raise ValueError(f"servers[{index}] 에 id/endpoint 가 필요합니다.")
    name = str(raw.get("name") or server_id).strip() or server_id
    return CatalogServer(
        id=server_id,
        name=name,
        endpoint=endpoint,
        security_policy=str(raw.get("securityPolicy") or "None").strip() or "None",
        security_mode=str(raw.get("securityMode") or "SignAndEncrypt").strip() or "SignAndEncrypt",
        aas_ids=_parse_aas_ids(raw, index),
        node_id_namespace=_parse_namespace(raw.get("nodeIdNamespace"), index),
        reverse_connect=_parse_optional_bool(raw.get("reverseConnect"), index, "reverseConnect"),
        reverse_listen_host=_parse_optional_str(raw.get("reverseListenHost")),
        reverse_listen_port=_parse_optional_int(raw.get("reverseListenPort"), index, "reverseListenPort", minimum=1),
        reverse_hello_timeout=_parse_optional_float(
            raw.get("reverseHelloTimeout"), index, "reverseHelloTimeout", minimum=0.0
        ),
        reverse_server_uri=_parse_optional_str(raw.get("reverseServerUri")),
    )


def _parse_optional_str(raw: Any) -> Optional[str]:
    text = str(raw or "").strip()
    return text or None


def _parse_optional_bool(raw: Any, index: int, field: str) -> Optional[bool]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"servers[{index}].{field} 는 bool 이어야 합니다.")


def _parse_optional_int(raw: Any, index: int, field: str, *, minimum: int | None = None) -> Optional[int]:
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"servers[{index}].{field} 는 정수여야 합니다.") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"servers[{index}].{field} 는 {minimum} 이상이어야 합니다.")
    return value


def _parse_optional_float(raw: Any, index: int, field: str, *, minimum: float | None = None) -> Optional[float]:
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"servers[{index}].{field} 는 숫자여야 합니다.") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"servers[{index}].{field} 는 {minimum} 이상이어야 합니다.")
    return value


def _parse_aas_ids(raw: dict[str, Any], index: int) -> tuple[str, ...]:
    """`aasId` 하나와 `aasIds` 목록을 합친다. 순서를 유지하고 같은 id 는 한 번만 둔다."""
    found: list[str] = []

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in found:
            found.append(text)

    many = raw.get("aasIds")
    if isinstance(many, str):
        add(many)
    elif isinstance(many, list):
        for item in many:
            add(item)
    elif many not in (None, ""):
        raise ValueError(f"servers[{index}].aasIds 는 문자열 목록이어야 합니다.")
    add(raw.get("aasId"))
    return tuple(found)


def _parse_namespace(raw: Any, index: int) -> Optional[int]:
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"servers[{index}].nodeIdNamespace 는 정수여야 합니다.") from exc
    if value < 0:
        raise ValueError(f"servers[{index}].nodeIdNamespace 는 0 이상이어야 합니다.")
    return value


def _merge_catalog(base: OpcUaCatalog, overlay: OpcUaCatalog) -> OpcUaCatalog:
    by_id = {server.id: server for server in base.servers}
    for server in overlay.servers:
        by_id[server.id] = server
    default_id = overlay.default_server_id or base.default_server_id
    return OpcUaCatalog(
        source=f"{base.source}+{overlay.source}",
        default_server_id=default_id,
        servers=tuple(by_id.values()),
    )
