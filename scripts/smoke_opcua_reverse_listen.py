"""Reverse Connect listen 스모크.

본 서버가 ReverseHello 를 받을 때까지 대기한 뒤 Session 을 연다.
현장(또는 테스트 reverse server)이 OPCUA_REVERSE_LISTEN_* 로 붙어야 한다.

    OPCUA_REVERSE_CONNECT=true \\
    OPCUA_REVERSE_LISTEN_HOST=0.0.0.0 \\
    OPCUA_REVERSE_LISTEN_PORT=4841 \\
    OPCUA_ENDPOINT=opc.tcp://127.0.0.1:4840 \\
    python -m scripts.smoke_opcua_reverse_listen
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import settings  # noqa: E402
from app.opc_ua.client import OpcUaClient  # noqa: E402


async def main() -> None:
    cfg = settings.opcua
    if not cfg.reverse_connect:
        print("OPCUA_REVERSE_CONNECT=true 로 실행하세요.", file=sys.stderr)
        raise SystemExit(2)
    print(
        f"listening on {cfg.reverse_listen_host}:{cfg.reverse_listen_port} "
        f"(hello endpoint={cfg.endpoint}, timeout={cfg.reverse_hello_timeout}s)"
    )
    async with OpcUaClient(cfg) as client:
        ns = await client.namespaces()
        rhe = client.last_reverse_hello
        print(f"connected namespaces={ns}")
        if rhe is not None:
            print(f"reverseHello serverUri={rhe.server_uri} endpointUrl={rhe.endpoint_url}")
        items = await client.browse()
        print(f"Objects children={len(items)}")
        for item in items[:10]:
            print(f"  {item.node_id} {item.display_name}")


if __name__ == "__main__":
    asyncio.run(main())
