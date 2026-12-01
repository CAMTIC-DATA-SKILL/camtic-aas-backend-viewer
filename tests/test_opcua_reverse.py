"""OPC-UA Reverse Connect (listen / ReverseHello) 단위·소켓 테스트."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.opc_ua.reverse import (
    ReverseConnectError,
    encode_reverse_hello,
    parse_reverse_hello,
    try_consume_reverse_hello,
    wait_for_reverse_socket,
)
from app.opcua_catalog import load_catalog
from config import OpcUaConfig


def test_reverse_hello_roundtrip():
    raw = encode_reverse_hello("urn:camtic:edge", "opc.tcp://10.0.0.1:4841")
    parsed = parse_reverse_hello(raw)
    assert parsed.server_uri == "urn:camtic:edge"
    assert parsed.endpoint_url == "opc.tcp://10.0.0.1:4841"


def test_try_consume_reverse_hello_partial_and_leftover():
    raw = encode_reverse_hello("urn:a", "opc.tcp://x:1")
    assert try_consume_reverse_hello(raw[:5])[0] is None
    rhe, leftover = try_consume_reverse_hello(raw + b"EXTRA")
    assert rhe is not None
    assert rhe.server_uri == "urn:a"
    assert leftover == b"EXTRA"


def test_try_consume_rejects_non_rhe():
    with pytest.raises(ValueError, match="ReverseHello"):
        try_consume_reverse_hello(b"HELF" + b"\x00" * 20)


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_wait_for_reverse_socket_accepts_rhe():
    port = _free_port()

    async def run() -> None:
        async def peer() -> None:
            for _ in range(50):
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            else:
                raise AssertionError("listen 이 뜨지 않았습니다")
            writer.write(encode_reverse_hello("urn:field", "opc.tcp://127.0.0.1:4841"))
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        peer_task = asyncio.create_task(peer())
        transport, rhe, leftover = await wait_for_reverse_socket(
            "127.0.0.1",
            port,
            timeout=5.0,
            allowed_server_uri="urn:field",
        )
        assert rhe.server_uri == "urn:field"
        assert leftover == b""
        transport.close()
        await peer_task

    asyncio.run(run())


def test_wait_for_reverse_socket_rejects_wrong_uri():
    port = _free_port()

    async def run() -> None:
        async def peer() -> None:
            for _ in range(50):
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            else:
                raise AssertionError("listen 이 뜨지 않았습니다")
            writer.write(encode_reverse_hello("urn:other", "opc.tcp://127.0.0.1:4841"))
            await writer.drain()
            await asyncio.sleep(0.2)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

        peer_task = asyncio.create_task(peer())
        with pytest.raises(ReverseConnectError, match="ServerUri"):
            await wait_for_reverse_socket(
                "127.0.0.1",
                port,
                timeout=5.0,
                allowed_server_uri="urn:field",
            )
        await peer_task

    asyncio.run(run())


def test_catalog_reverse_fields(tmp_path: Path):
    (tmp_path / "catalog.json").write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "id": "field",
                        "endpoint": "opc.tcp://field:4840",
                        "reverseConnect": True,
                        "reverseListenHost": "0.0.0.0",
                        "reverseListenPort": 4841,
                        "reverseHelloTimeout": 60,
                        "reverseServerUri": "urn:camtic:edge",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    server = load_catalog(
        tmp_path,
        fallback=OpcUaConfig(
            server_id="x",
            endpoint="opc.tcp://127.0.0.1:4840",
            client_name="t",
            application_uri="urn:t",
            timeout=1,
            watchdog_interval=1,
            session_timeout_ms=1000,
            auto_reconnect=False,
            reconnect_max_delay=1,
            connect_retry_interval=1,
            connect_max_retries=1,
            username=None,
            password=None,
            security_policy="None",
            security_mode="None",
            client_cert=None,
            client_key=None,
            server_cert=None,
            subscription_period_ms=100,
            sampling_interval_ms=100,
            node_ids=(),
        ),
    ).default_server()
    assert server is not None
    assert server.reverse_connect is True
    assert server.reverse_listen_host == "0.0.0.0"
    assert server.reverse_listen_port == 4841
    assert server.reverse_hello_timeout == 60.0
    assert server.reverse_server_uri == "urn:camtic:edge"
    assert server.to_dict()["reverseConnect"] is True
