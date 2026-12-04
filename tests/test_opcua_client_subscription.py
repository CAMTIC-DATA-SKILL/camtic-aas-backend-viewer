"""뷰어 OPC-UA 클라이언트의 구독 수명. 상시 발행 구독은 camtic-opcua-mqtt-bridge 가 맡는다."""

import asyncio
from dataclasses import replace

from asyncua import Server, ua

from app.opc_ua.client.client import OpcUaClient
from config import settings


PORT = 14850


def _config():
    return replace(
        settings.opcua,
        endpoint=f"opc.tcp://127.0.0.1:{PORT}/sub-test",
        reverse_connect=False,
        security_policy="None",
        client_cert=None,
        client_key=None,
        connect_max_retries=1,
        auto_reconnect=False,
    )


async def _with_server(body, nodes=6):
    server = Server()
    await server.init()
    server.set_endpoint(f"opc.tcp://127.0.0.1:{PORT}/sub-test")
    idx = await server.register_namespace("sub-test")
    for i in range(nodes):
        await server.nodes.objects.add_variable(ua.NodeId(f"n{i}", idx), f"n{i}", float(i))
    await server.start()
    try:
        client = OpcUaClient(_config())
        await client.connect()
        try:
            return await body(server, client, idx)
        finally:
            await client.disconnect()
    finally:
        await server.stop()


def _server_subscriptions(server) -> int:
    return len(server.iserver.subscription_service.subscriptions)


def test_a_new_subscription_with_no_successful_node_is_deleted():
    async def body(server, client, idx):
        _subscription, failed = await client.subscribe([f"ns={idx};s=gone{i}" for i in range(20)], lambda _c: None)
        assert len(failed) == 20
        assert _server_subscriptions(server) == 0
        assert client._subscriptions == []

        _sub, failed = await client.subscribe([f"ns={idx};s=n0", f"ns={idx};s=gone"], lambda _c: None)
        assert failed == [f"ns={idx};s=gone"]
        assert _server_subscriptions(server) == 1 and len(client._subscriptions) == 1

    asyncio.run(_with_server(body))


def test_subscribe_creates_its_own_subscription_each_call():
    async def body(server, client, idx):
        for _ in range(2):
            await client.subscribe([f"ns={idx};s=n1"], lambda _c: None)
        assert _server_subscriptions(server) == 2
        await client.unsubscribe_all()
        assert _server_subscriptions(server) == 0

    asyncio.run(_with_server(body))
