"""publisher 의 OPC-UA 구독 구성: 구독은 한 개로 모으고, 없는 노드 재시도는 구독을 늘리지 않는다."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from asyncua import Server, ua

from app.opc_ua.client.client import OpcUaClient
from config import settings
from publisher import service
from publisher.service import SubscriptionPool, _retry_missing, next_missing_retry_delay


# ------------------------------------------------------------------ 가짜 클라이언트


class FakeClient:
    """open_subscription / subscribe 호출만 기록한다. ``absent`` 노드는 구독에 실패한다."""

    def __init__(self, absent=()):
        self.absent = set(absent)
        self.opened = []
        self.calls = []  # (구독 id, 노드 수, into 사용 여부)
        self.is_transport_connected = True

    async def open_subscription(self, _callback, period_ms=None):
        subscription = SimpleNamespace(id=len(self.opened) + 1)
        self.opened.append(subscription)
        return subscription

    async def subscribe(self, node_ids, _callback, *, quiet=False, into=None):
        ids = list(node_ids)
        self.calls.append((into.id, len(ids), quiet))
        return into, [n for n in ids if n in self.absent]


def _nodes(count, prefix="n"):
    return [f"{prefix}{i}" for i in range(count)]


def test_pool_puts_every_chunk_into_one_subscription():
    async def scenario():
        client = FakeClient(absent=_nodes(150, "gone"))
        pool = SubscriptionPool(client, lambda _c: None)
        failed = []
        for chunk in (_nodes(200), _nodes(200, "x"), _nodes(150, "gone")):
            failed.extend(await pool.add(chunk))
        return client, pool, failed

    client, pool, failed = asyncio.run(scenario())
    assert len(client.opened) == 1 and pool.opened == 1
    assert [call[0] for call in client.calls] == [1, 1, 1]
    assert len(failed) == 150


def test_pool_opens_another_subscription_only_past_the_item_cap():
    async def scenario():
        client = FakeClient()
        pool = SubscriptionPool(client, lambda _c: None, max_items=300)
        for chunk in (_nodes(200), _nodes(200, "b"), _nodes(200, "c")):
            await pool.add(chunk)
        return client

    client = asyncio.run(scenario())
    # 200 → 400(상한 300 초과) → 새 구독에 200 → 그다음 200 은 그 구독에 이어 붙는다
    assert [call[0] for call in client.calls] == [1, 1, 2]
    assert len(client.opened) == 2


def test_failed_items_do_not_count_toward_the_cap():
    async def scenario():
        client = FakeClient(absent=_nodes(200))
        pool = SubscriptionPool(client, lambda _c: None, max_items=100)
        for _ in range(5):
            await pool.add(_nodes(200))  # 전부 실패
        return client

    assert len(asyncio.run(scenario()).opened) == 1


# ------------------------------------------------------------------ 재시도 간격


def test_retry_delay_doubles_to_the_cap_and_restarts_when_something_is_gained():
    delay, seen = 15.0, []
    for _ in range(5):
        seen.append(delay)
        delay = next_missing_retry_delay(delay, 0, 60.0)
    assert seen == [15.0, 30.0, 60.0, 60.0, 60.0]
    assert next_missing_retry_delay(60.0, 3, 60.0) == 15.0
    # 상한이 15초보다 짧으면 그 값을 쓴다
    assert next_missing_retry_delay(10.0, 0, 10.0) == 10.0
    assert next_missing_retry_delay(10.0, 2, 10.0) == 10.0


def test_retry_loop_reuses_the_subscription_and_backs_off(monkeypatch):
    sleeps = []

    async def fake_sleep(stop, seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 6:
            stop.set()

    monkeypatch.setattr(service, "_sleep", fake_sleep)

    async def scenario():
        client = FakeClient(absent=_nodes(450, "gone"))
        pool = SubscriptionPool(client, lambda _c: None)
        await pool.add(_nodes(5))  # 처음 구독으로 구독 1개가 열려 있다
        stop = asyncio.Event()
        await _retry_missing(client, pool, _nodes(450, "gone"), stop, None, 60.0)
        return client

    client = asyncio.run(scenario())
    assert sleeps == [15.0, 30.0, 60.0, 60.0, 60.0, 60.0]
    assert len(client.opened) == 1  # 재시도 6회 동안 구독이 늘지 않았다
    assert all(call[2] is True for call in client.calls[1:])  # 재시도는 quiet
    # 여섯 번째 대기 뒤에는 멈추므로 재시도는 5회. 450개를 200개씩 3번 요청한다.
    assert len(client.calls) == 1 + 3 * 5


def test_retry_loop_returns_to_the_short_delay_after_a_node_appears(monkeypatch):
    sleeps = []

    async def fake_sleep(stop, seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            client.absent.discard("late")  # 세 번째 대기 뒤 노드가 생김
        if len(sleeps) >= 5:
            stop.set()

    monkeypatch.setattr(service, "_sleep", fake_sleep)
    monitor = SimpleNamespace(updates=[], update_missing=lambda n: monitor.updates.append(n))
    client = FakeClient(absent={"late", "never"})

    async def scenario():
        pool = SubscriptionPool(client, lambda _c: None)
        await _retry_missing(client, pool, ["late", "never"], asyncio.Event(), monitor, 60.0)

    asyncio.run(scenario())
    assert sleeps[:4] == [15.0, 30.0, 60.0, 15.0]  # 구독되자 처음 간격으로
    assert monitor.updates == [1]  # 개수가 바뀐 때만 갱신


def test_retry_loop_waits_while_the_session_is_down(monkeypatch):
    calls = {"sleep": 0}

    async def fake_sleep(stop, _seconds):
        calls["sleep"] += 1
        if calls["sleep"] >= 3:
            stop.set()

    monkeypatch.setattr(service, "_sleep", fake_sleep)
    client = FakeClient(absent={"x"})
    client.is_transport_connected = False

    async def scenario():
        await _retry_missing(client, SubscriptionPool(client, lambda _c: None), ["x"], asyncio.Event(), None, 60.0)

    asyncio.run(scenario())
    assert client.calls == [] and client.opened == []


# ------------------------------------------------------------------ 실제 asyncua 서버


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


def test_chunks_and_retries_leave_exactly_one_subscription_on_the_server():
    async def body(server, client, idx):
        received = []

        async def on_change(change):
            received.append(change.node_id)

        pool = SubscriptionPool(client, on_change)
        existing = [f"ns={idx};s=n{i}" for i in range(6)]
        absent = [f"ns={idx};s=gone{i}" for i in range(450)]
        failed = []
        for start in range(0, 456, 200):
            failed.extend(await pool.add((existing + absent)[start : start + 200]))
        assert len(failed) == 450
        assert _server_subscriptions(server) == 1

        for _ in range(4):  # 재시도를 여러 번 해도 서버의 구독이 늘지 않는다
            for start in range(0, len(failed), 200):
                await pool.add(failed[start : start + 200], quiet=True)
        assert _server_subscriptions(server) == 1
        await asyncio.sleep(0.3)
        assert {f"ns={idx};s=n{i}" for i in range(6)} <= set(received)

    asyncio.run(_with_server(body))


def test_a_new_subscription_with_no_successful_node_is_deleted():
    async def body(server, client, idx):
        subscription, failed = await client.subscribe([f"ns={idx};s=gone{i}" for i in range(20)], lambda _c: None)
        assert len(failed) == 20
        assert _server_subscriptions(server) == 0
        assert client._subscriptions == []

        _sub, failed = await client.subscribe([f"ns={idx};s=n0", f"ns={idx};s=gone"], lambda _c: None)
        assert failed == [f"ns={idx};s=gone"]
        assert _server_subscriptions(server) == 1 and len(client._subscriptions) == 1

    asyncio.run(_with_server(body))


def test_legacy_subscribe_still_creates_its_own_subscription_each_call():
    async def body(server, client, idx):
        for _ in range(2):
            await client.subscribe([f"ns={idx};s=n1"], lambda _c: None)
        assert _server_subscriptions(server) == 2  # into 를 주지 않으면 예전과 같다 (viewer 의 직접 경로)
        await client.unsubscribe_all()
        assert _server_subscriptions(server) == 0

    asyncio.run(_with_server(body))
