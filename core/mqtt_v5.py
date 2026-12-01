"""MQTT 5.0 연결 공통 설정.

- 모든 클라이언트는 ``PROTOCOL`` (5.0)으로 연결한다.
- 3.1.1의 ``clean_session=False`` 에 해당하는 영구 세션은 5.0에서
  ``clean_start=False`` + ``SessionExpiryInterval`` 로 표현한다.
  (paho 는 5.0에서 ``clean_session`` 인자를 받지 않는다.)
"""

from __future__ import annotations

import aiomqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

PROTOCOL = aiomqtt.ProtocolVersion.V5

# 0xFFFFFFFF = 세션 만료 없음. 브로커 쪽 상한(max_session_expiry_interval)이 있으면 그 값으로 잘린다.
SESSION_NEVER_EXPIRES = 0xFFFFFFFF


def persistent_session_properties() -> Properties:
    """재접속 시 구독·미전달 QoS1 메시지를 이어받기 위한 CONNECT 속성."""
    props = Properties(PacketTypes.CONNECT)
    props.SessionExpiryInterval = SESSION_NEVER_EXPIRES
    return props
