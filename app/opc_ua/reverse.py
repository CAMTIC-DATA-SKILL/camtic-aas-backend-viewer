"""OPC UA Reverse Connect (client listen side).

현장 서버가 본 서버 고정 IP로 TCP를 열고 ReverseHello(RHE)를 보낸 뒤,
기존 Hello → SecureChannel → Session 흐름으로 이어진다.
asyncua 는 공식 Reverse Connect 가 없어 소켓 accept 만 직접 처리한다.
"""

from __future__ import annotations

import asyncio
import logging
import struct
from dataclasses import dataclass

from asyncua.client.ua_client import UaClient, UaClientState, UASocketProtocol

logger = logging.getLogger(__name__)

_RHE_HEADER = b"RHEF"


@dataclass(frozen=True)
class ReverseHello:
    server_uri: str
    endpoint_url: str


class ReverseConnectError(Exception):
    pass


def encode_string(value: str) -> bytes:
    raw = value.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def encode_reverse_hello(server_uri: str, endpoint_url: str) -> bytes:
    body = encode_string(server_uri) + encode_string(endpoint_url)
    return _RHE_HEADER + struct.pack("<I", 8 + len(body)) + body


def parse_reverse_hello(data: bytes) -> ReverseHello:
    if len(data) < 8:
        raise ValueError("ReverseHello 헤더가 짧습니다")
    if data[:4] != _RHE_HEADER:
        raise ValueError(f"ReverseHello 가 아닙니다: {data[:4]!r}")
    total = struct.unpack("<I", data[4:8])[0]
    if len(data) < total:
        raise ValueError("ReverseHello 가 불완전합니다")
    if len(data) != total:
        # 호출측에서 leftover 를 쓰려면 try_consume 을 쓴다.
        raise ValueError("ReverseHello 뒤에 추가 바이트가 있습니다")
    offset = 8
    uri_len = struct.unpack("<I", data[offset : offset + 4])[0]
    offset += 4
    server_uri = data[offset : offset + uri_len].decode("utf-8")
    offset += uri_len
    url_len = struct.unpack("<I", data[offset : offset + 4])[0]
    offset += 4
    endpoint_url = data[offset : offset + url_len].decode("utf-8")
    return ReverseHello(server_uri=server_uri, endpoint_url=endpoint_url)


def try_consume_reverse_hello(buffer: bytes) -> tuple[ReverseHello | None, bytes]:
    """버퍼에서 RHE 한 개를 떼어낸다. 부족하면 (None, buffer)."""
    if len(buffer) < 8:
        return None, buffer
    if buffer[:4] != _RHE_HEADER:
        raise ValueError(f"첫 메시지가 ReverseHello 가 아닙니다: {buffer[:4]!r}")
    total = struct.unpack("<I", buffer[4:8])[0]
    if total < 8:
        raise ValueError("ReverseHello 크기가 잘못되었습니다")
    if len(buffer) < total:
        return None, buffer
    message = buffer[:total]
    leftover = buffer[total:]
    return parse_reverse_hello(message), leftover


class _RheCollector(asyncio.Protocol):
    """첫 ReverseHello 만 받은 뒤 transport 를 넘긴다."""

    def __init__(self, ready: asyncio.Future[tuple[asyncio.Transport, ReverseHello, bytes]]) -> None:
        self._ready = ready
        self._buf = bytearray()
        self.transport: asyncio.Transport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]
        peer = transport.get_extra_info("peername")
        logger.info("OPC-UA reverse TCP 수신: peer=%s", peer)

    def data_received(self, data: bytes) -> None:
        if self._ready.done():
            return
        self._buf.extend(data)
        try:
            rhe, leftover = try_consume_reverse_hello(bytes(self._buf))
        except ValueError as exc:
            if not self._ready.done():
                self._ready.set_exception(ReverseConnectError(str(exc)))
            if self.transport is not None:
                self.transport.close()
            return
        if rhe is None:
            return
        assert self.transport is not None
        self._ready.set_result((self.transport, rhe, leftover))

    def connection_lost(self, exc: Exception | None) -> None:
        if self._ready.done():
            return
        self._ready.set_exception(
            ReverseConnectError(f"ReverseHello 전에 연결이 끊겼습니다: {exc!r}")
        )


async def wait_for_reverse_socket(
    host: str,
    port: int,
    *,
    timeout: float | None,
    allowed_server_uri: str | None = None,
) -> tuple[asyncio.Transport, ReverseHello, bytes]:
    """한 번의 reverse TCP + ReverseHello 를 기다린다. listen 소켓은 수락 후 닫는다."""
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[tuple[asyncio.Transport, ReverseHello, bytes]] = loop.create_future()
    server = await loop.create_server(lambda: _RheCollector(ready), host, port)
    sockets = ", ".join(str(sock.getsockname()) for sock in server.sockets or ())
    logger.info("OPC-UA reverse listen: %s (timeout=%s)", sockets or f"{host}:{port}", timeout)
    try:
        try:
            if timeout is None or timeout <= 0:
                transport, rhe, leftover = await ready
            else:
                transport, rhe, leftover = await asyncio.wait_for(ready, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise ReverseConnectError(
                f"ReverseHello 대기 시간 초과 ({timeout}s) listen={host}:{port}"
            ) from exc

        # Server.wait_closed() 는 수락된 클라이언트 연결까지 기다리므로
        # Hello 전에 await 하면 교착이 난다. listen 만 닫고 진행한다.
        server.close()

        closing = transport.is_closing()
        logger.info(
            "OPC-UA ReverseHello 수신: serverUri=%s endpointUrl=%s transportClosing=%s",
            rhe.server_uri,
            rhe.endpoint_url,
            closing,
        )
        if allowed_server_uri and rhe.server_uri != allowed_server_uri:
            transport.close()
            raise ReverseConnectError(
                f"ReverseHello ServerUri 불일치: got={rhe.server_uri!r} want={allowed_server_uri!r}"
            )
        if closing:
            raise ReverseConnectError(
                "ReverseHello 직후 peer 가 TCP 를 닫았습니다. "
                "현장 reverse 구현이 RHE 이후 Hello 를 기다리는지 확인하세요."
            )
        return transport, rhe, leftover
    except Exception:
        server.close()
        raise


async def attach_transport_to_uaclient(
    uaclient: UaClient,
    transport: asyncio.Transport,
    leftover: bytes = b"",
) -> UASocketProtocol:
    """수락한 소켓을 asyncua UaClient 프로토콜에 붙인다."""
    if transport.is_closing():
        raise ReverseConnectError("ReverseHello 직후 transport 가 이미 닫혀 있습니다")
    transport.pause_reading()
    try:
        protocol = uaclient._make_protocol()
        transport.set_protocol(protocol)
        protocol.connection_made(transport)
        if leftover:
            protocol.data_received(leftover)
        uaclient._set_state(UaClientState.SOCKET_OPEN)
        return protocol
    finally:
        transport.resume_reading()
