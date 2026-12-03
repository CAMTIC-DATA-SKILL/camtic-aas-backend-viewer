from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from asyncua import Client, Node, ua
from asyncua.common.subscription import Subscription

from config import OpcUaConfig, settings
from utils.log_setup import LogSetup

from ..reverse import ReverseConnectError, ReverseHello, attach_transport_to_uaclient, wait_for_reverse_socket
from .handler import DataChangeCallback, SubscriptionHandler

logger = LogSetup.get_logger(__name__)

ConnectionLostHook = Callable[[Exception], Awaitable[None] | None]


class OpcUaClientError(Exception):
    pass


@dataclass(frozen=True)
class BrowseItem:
    node_id: str
    browse_name: str
    display_name: str
    node_class: str


class OpcUaClient:
    """
    asyncua 기반 OPC UA 클라이언트 래퍼.

    middleware_gateway_opc_ua 와 같은 형식이다.
    - 최초 접속 실패 시 설정된 간격/횟수만큼 재시도
    - 접속 이후 연결 유실은 asyncua auto_reconnect 로 복구 (구독 포함)

        async with OpcUaClient() as client:
            value = await client.read("ns=2;i=2")
    """

    def __init__(self, cfg: OpcUaConfig | None = None) -> None:
        self._cfg = cfg or settings.opcua
        self._client: Client | None = None
        self._subscriptions: list[Subscription] = []
        self._connection_lost_hook: ConnectionLostHook | None = None
        self._last_reverse_hello: ReverseHello | None = None
        self._listening = False

    def set_connection_lost_hook(self, hook: ConnectionLostHook | None) -> None:
        self._connection_lost_hook = hook

    @property
    def reverse_connect(self) -> bool:
        return bool(self._cfg.reverse_connect)

    @property
    def last_reverse_hello(self) -> ReverseHello | None:
        return self._last_reverse_hello

    @property
    def listening(self) -> bool:
        return self._listening

    async def __aenter__(self) -> OpcUaClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.disconnect()

    @property
    def config(self) -> OpcUaConfig:
        return self._cfg

    @property
    def client(self) -> Client:
        if self._client is None:
            raise OpcUaClientError("OPC UA 서버에 연결되어 있지 않습니다.")
        return self._client

    @property
    def is_connected(self) -> bool:
        return self._client is not None

    @property
    def is_transport_connected(self) -> bool:
        """세션 객체가 아니라 소켓이 CONNECTED 인지. 재연결 중이면 False."""
        raw = self._client
        if raw is None:
            return False
        state = getattr(getattr(raw, "uaclient", None), "state", None)
        return getattr(state, "value", None) == "connected"

    async def _build_client(self) -> Client:
        cfg = self._cfg
        # Reverse 모드는 dial-out 재연결이 불가능하므로 asyncua auto_reconnect 를 끈다.
        auto_reconnect = False if cfg.reverse_connect else cfg.auto_reconnect
        client = Client(
            url=cfg.endpoint,
            timeout=cfg.timeout,
            watchdog_intervall=cfg.watchdog_interval,
            auto_reconnect=auto_reconnect,
            reconnect_max_delay=cfg.reconnect_max_delay,
        )
        client.name = cfg.client_name
        client.description = cfg.client_name
        client.application_uri = cfg.application_uri
        client.session_timeout = cfg.session_timeout_ms
        client.connection_lost_callback = self._on_connection_lost

        if cfg.username:
            client.set_user(cfg.username)
        if cfg.password:
            client.set_password(cfg.password)

        if cfg.use_security:
            parts = [cfg.security_policy, cfg.security_mode, str(cfg.client_cert), str(cfg.client_key)]
            if cfg.server_cert:
                parts.append(str(cfg.server_cert))
            await client.set_security_string(",".join(parts))

        if cfg.reverse_connect:
            client.connect_socket = self._make_reverse_connect_socket(client)  # type: ignore[method-assign]

        return client

    def _make_reverse_connect_socket(self, client: Client):
        cfg = self._cfg

        async def connect_socket() -> None:
            self._listening = True
            try:
                transport, rhe, leftover = await wait_for_reverse_socket(
                    cfg.reverse_listen_host,
                    cfg.reverse_listen_port,
                    timeout=cfg.reverse_hello_timeout,
                    allowed_server_uri=cfg.reverse_server_uri,
                )
            finally:
                self._listening = False
            self._last_reverse_hello = rhe
            # Hello/CreateSession EndpointUrl 은 ReverseHello 논리 URL 을 쓴다.
            if rhe.endpoint_url:
                client._server_url = urlparse(rhe.endpoint_url)
            await attach_transport_to_uaclient(client.uaclient, transport, leftover)

        return connect_socket

    async def connect(self) -> None:
        if self._client is not None:
            return

        cfg = self._cfg
        attempt = 0
        while True:
            attempt += 1
            client = await self._build_client()
            target = (
                f"reverse listen {cfg.reverse_listen_host}:{cfg.reverse_listen_port}"
                if cfg.reverse_connect
                else cfg.endpoint
            )
            try:
                logger.info("OPC UA 서버 접속 시도 (%d회차): %s", attempt, target)
                await client.connect()
            except (OSError, asyncio.TimeoutError, ua.UaError, ReverseConnectError, TimeoutError) as e:
                logger.warning("OPC UA 서버 접속 실패 상세: type=%s repr=%r", type(e).__name__, e)
                if 0 < cfg.connect_max_retries <= attempt:
                    raise OpcUaClientError(
                        f"OPC UA 서버 접속 실패 ({attempt}회 시도): {target}: {type(e).__name__}: {e!r}"
                    ) from e
                logger.warning(
                    "OPC UA 서버 접속 실패: %r - %.1f초 후 재시도", e, cfg.connect_retry_interval
                )
                await asyncio.sleep(cfg.connect_retry_interval)
                continue

            self._client = client
            if cfg.reverse_connect and self._last_reverse_hello is not None:
                logger.info(
                    "OPC UA reverse 접속 성공: listen=%s:%s serverUri=%s helloEndpoint=%s",
                    cfg.reverse_listen_host,
                    cfg.reverse_listen_port,
                    self._last_reverse_hello.server_uri,
                    cfg.endpoint,
                )
            else:
                logger.info("OPC UA 서버 접속 성공: %s", cfg.endpoint)
            return

    async def disconnect(self) -> None:
        if self._client is None:
            return

        await self.unsubscribe_all()
        try:
            await self._client.disconnect()
        except Exception:
            logger.exception("OPC UA 서버 연결 종료 중 오류")
        finally:
            self._client = None
            self._listening = False
            logger.info("OPC UA 서버 연결 종료: %s", self._cfg.endpoint)

    async def _on_connection_lost(self, exc: Exception) -> None:
        if self._cfg.auto_reconnect:
            logger.warning("OPC UA 연결 유실: %r - 자동 재연결 시도", exc)
        else:
            logger.error("OPC UA 연결 유실: %r", exc)
        hook = self._connection_lost_hook
        if hook is None:
            return
        try:
            result = hook(exc)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("연결 유실 훅 처리 중 오류")

    def get_node(self, node_id: str | Node) -> Node:
        return self.client.get_node(node_id)

    async def namespaces(self) -> list[str]:
        return await self.client.get_namespace_array()

    async def read(self, node_id: str) -> Any:
        return await self.get_node(node_id).read_value()

    async def read_data_value(self, node_id: str) -> ua.DataValue:
        return await self.get_node(node_id).read_data_value(raise_on_bad_status=False)

    async def read_many(self, node_ids: Iterable[str]) -> dict[str, Any]:
        ids = list(node_ids)
        if not ids:
            return {}
        values = await self.client.read_values([self.get_node(n) for n in ids])
        return dict(zip(ids, values))

    async def read_many_data_values(self, node_ids: Iterable[str]) -> dict[str, ua.DataValue]:
        ids = list(node_ids)
        if not ids:
            return {}
        nodes = [self.get_node(n) for n in ids]
        values = await asyncio.gather(
            *[node.read_data_value(raise_on_bad_status=False) for node in nodes]
        )
        return dict(zip(ids, values))

    async def write(
        self,
        node_id: str,
        value: Any,
        variant_type: ua.VariantType | None = None,
    ) -> None:
        """variant_type 미지정 시 노드의 DataType 을 조회해 타입을 맞춰 쓴다."""
        node = self.get_node(node_id)
        if variant_type is None:
            variant_type = await node.read_data_type_as_variant_type()
        await node.write_value(ua.DataValue(ua.Variant(value, variant_type)))

    async def browse(self, node_id: str | None = None) -> list[BrowseItem]:
        """node_id 미지정 시 Objects 폴더의 하위 노드를 조회한다."""
        node = self.client.nodes.objects if node_id is None else self.get_node(node_id)
        descriptions = await node.get_children_descriptions()
        return [
            BrowseItem(
                node_id=desc.NodeId.to_string(),
                browse_name=desc.BrowseName.to_string(),
                display_name=(desc.DisplayName.Text or desc.BrowseName.Name or ""),
                node_class=desc.NodeClass.name,
            )
            for desc in descriptions
        ]

    async def read_browse_item(self, node_id: str) -> BrowseItem:
        node = self.get_node(node_id)
        node_class, browse_name, display_name = await asyncio.gather(
            node.read_node_class(),
            node.read_browse_name(),
            node.read_display_name(),
        )
        text = display_name.Text if display_name is not None else ""
        return BrowseItem(
            node_id=node.nodeid.to_string(),
            browse_name=browse_name.to_string(),
            display_name=text or browse_name.Name or node_id,
            node_class=node_class.name,
        )

    async def browse_variables(
        self,
        node_id: str | None = None,
        *,
        max_nodes: int = 200,
        max_depth: int = 10,
    ) -> tuple[list[BrowseItem], bool]:
        from ...opcua_browse_vars import walk_variables

        start_item = await self.read_browse_item(node_id) if node_id else None
        return await walk_variables(
            self.browse,
            node_id,
            start_item=start_item,
            max_nodes=max_nodes,
            max_depth=max_depth,
        )

    async def open_subscription(
        self, callback: DataChangeCallback, period_ms: int | None = None
    ) -> Subscription:
        """항목이 없는 구독을 열어 둔다. ``subscribe(into=...)`` 로 항목을 더하고, 닫을 때는 ``unsubscribe_all`` 이 지운다.

        asyncua 는 세션당 Publish 요청을 하나씩만 보낸다. 구독이 여러 개면 서버가 구독마다 차례로 응답해서,
        RTT 가 길수록 알림이 뭉치고 늦어진다. 한 세션의 구독은 되도록 한 개로 모은다.
        """
        period = period_ms if period_ms is not None else self._cfg.subscription_period_ms
        subscription = await self.client.create_subscription(period, SubscriptionHandler(callback))
        self._subscriptions.append(subscription)
        params = subscription.parameters
        logger.info(
            "구독 열림: id=%s publishing 요청 %dms → 서버 승인 %sms (keepalive %s, lifetime %s)",
            subscription.subscription_id,
            period,
            getattr(params, "RequestedPublishingInterval", None),
            getattr(params, "RequestedMaxKeepAliveCount", None),
            getattr(params, "RequestedLifetimeCount", None),
        )
        return subscription

    async def subscribe(
        self,
        node_ids: Iterable[str],
        callback: DataChangeCallback,
        period_ms: int | None = None,
        sampling_interval_ms: int | None = None,
        *,
        quiet: bool = False,
        into: Subscription | None = None,
    ) -> tuple[Subscription, list[str]]:
        """노드를 구독한다. ``into`` 가 있으면 그 구독에 항목만 더하고 새 구독을 만들지 않는다.

        ``into`` 가 없을 때 새로 만든 구독에 성공한 노드가 하나도 없으면 그 구독은 바로 지우고 등록하지 않는다.
        반환값은 (구독, 실패한 노드 ID). 구독을 지운 경우에도 구독 객체는 돌려주지만 서버에는 없다.
        """
        ids = list(node_ids)
        if not ids:
            raise ValueError("구독할 노드 ID 가 없습니다.")

        period = period_ms if period_ms is not None else self._cfg.subscription_period_ms
        sampling = (
            sampling_interval_ms if sampling_interval_ms is not None else self._cfg.sampling_interval_ms
        )

        created = into is None
        subscription = into if into is not None else await self.client.create_subscription(
            period, SubscriptionHandler(callback)
        )
        # 현장 서버는 값이 그대로여도 SourceTimestamp 를 갱신한다. 기본 필터(StatusValue)는
        # 그 알림을 버리므로 Position·Orientation 이 빠지고, 0 과 -0 이 오가는 Speed 만 남는다.
        data_filter = ua.DataChangeFilter()
        data_filter.Trigger = ua.DataChangeTrigger.StatusValueTimestamp
        data_filter.DeadbandType = ua.DeadbandType.None_
        data_filter.DeadbandValue = 0.0
        try:
            results = await subscription._subscribe(
                [self.get_node(n) for n in ids],
                mfilter=data_filter,
                sampling_interval=sampling,
            )
        except BaseException:
            if created:
                await self._delete_quietly(subscription)
            raise

        failed_ids: list[str] = []
        for node_id, result in zip(ids, results):
            if isinstance(result, ua.StatusCode):
                failed_ids.append(node_id)
                if quiet:
                    continue
                log = logger.warning if result.name == "BadNodeIdUnknown" else logger.error
                log("노드 구독 실패: %s (%s)", node_id, result.name)

        subscribed = len(ids) - len(failed_ids)
        if created:
            if subscribed == 0:
                await self._delete_quietly(subscription)
            else:
                self._subscriptions.append(subscription)
        logger.info(
            "%s: %d/%d개 노드 (period=%dms, sampling=%dms)",
            "구독 항목 추가" if not created else ("구독 생성" if subscribed else "구독 생성 취소(성공 0개)"),
            subscribed,
            len(ids),
            period,
            sampling,
        )
        return subscription, failed_ids

    async def _delete_quietly(self, subscription: Subscription) -> None:
        try:
            await subscription.delete()
        except Exception:
            logger.warning("구독 삭제 실패 (id=%s)", subscription.subscription_id, exc_info=True)

    async def unsubscribe_all(self) -> None:
        while self._subscriptions:
            subscription = self._subscriptions.pop()
            try:
                await subscription.delete()
            except Exception:
                logger.warning("구독 삭제 실패 (id=%s)", subscription.subscription_id, exc_info=True)
