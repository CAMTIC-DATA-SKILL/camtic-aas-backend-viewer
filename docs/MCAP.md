# MCAP 자동 저장 및 멀티 워커 파이프라인 설계

작성일: 2026-11-26  
대상: `camtic-aas-backend-viewer`, `camtic-server-infra-compose`  
상태: 확정 및 구현 반영

## 1. 한눈에 보기

현장 OPC-UA 데이터는 `camtic-opcua-mqtt-bridge` 가 받아 MQTT 브로커에 올리고, 그 아래에서 **서로 독립된 세 구독 프로세스(`tsdb-worker`, `mcap-recorder`, `aas-web`)**가 역할을 나누어 처리한다.  
MCAP 은 MQTT 로 들어오는 값 변화 이벤트를 **하나의 시간축(`sourceTimestamp`)**으로 계속 쌓으며, 의미 있는 구간(이벤트)은 파일을 물리적으로 쪼개지 않고 원본 위에 인덱스를 얹어 조회한다.

| # | 항목 | 결정 |
| --- | --- | --- |
| 1 | 프로세스 구조 | 이 저장소의 3개 데몬 (`workers.tsdb`, `workers.mcap`, `app`) + 발행은 `camtic-opcua-mqtt-bridge` |
| 2 | 수신 경로 | MQTT 구독 (`<prefix>/#`, 시스템 토픽 `<prefix>/_sys/#` 제외) |
| 3 | MQTT 세션 | MQTT 5.0. 기록 워커(`tsdb`, `mcap`)는 `clean_start=False` + `SessionExpiryInterval=0xFFFFFFFF` + 고정 `client_id` + `QoS 1` |
| 4 | 정렬 기준 | 메시지에 담긴 `sourceTimestamp` |
| 5 | `sourceTimestamp` 없음 | 해당 메시지는 **폐기**하고 개수만 센다 (NaN 대체 없음) |
| 6 | 장비 간 시계 차이 | 본 서버에서 보정하지 않는다. collector 가 맞춰서 올린다 |
| 7 | 시간 필드 | `log_time` = `sourceTimestamp`, `publish_time` = MQTT 수신 시각 |
| 8 | 도착 순서 뒤섞임 | 수신 시각 기준 2초 재정렬 버퍼. 늦은 메시지도 버리지 않고 기록 |
| 9 | 중복, retain | `(토픽, sourceTimestamp, 값+상태 시그니처)` 키로 중복 제거 |
| 10 | 상태 복원 | 별도 채널 `/_meta/snapshot` 에 파일 시작 시 및 5분 주기 스냅샷 |
| 11 | Deadband | **0** (원본 그대로) |
| 12 | 워커 상태 감시 | 각 워커가 `<prefix>/_sys/health/<worker>` 로 5초 하트비트 + LWT 발행 |

## 2. 프로세스 분리 아키텍처 (Single-Repo, Multi-Daemon)

구독 프로세스는 토픽 규칙(`mqtt_messages.py`), 카탈로그(`opcua_catalog.py`), DB 모델(`manufacturing/models.py`) 계약을 이 저장소에서 공유한다. OPC-UA 상시 구독과 MQTT 발행은 `camtic-opcua-mqtt-bridge` 로 빠져 있고, 뷰어는 발행 계획(`GET /api/bridge/publish-plan`)만 내려 준다. **실행 진입점과 쓰기 소유권(Single-Writer) 및 systemd 수명주기**는 프로세스마다 분리한다.

```mermaid
flowchart TB
    subgraph Field["현장 계층"]
        PLC["Collector / 엣지 OPC-UA 서버"]
    end

    subgraph Pipeline["상시 수집·기록 파이프라인"]
        PUB["1. opcua-mqtt-bridge<br/>(별도 저장소)<br/>유일한 OPC-UA 상시 구독"]
        BROKER[("Mosquitto 브로커<br/>(1883, QoS 1 + Retain)")]
        TSDB_W["2. tsdb-worker<br/>(python -m workers.tsdb)<br/>OpcUaRecorder + Alarm + PackageSync"]
        MCAP_W["3. mcap-recorder<br/>(python -m workers.mcap)<br/>2초 재정렬 + 스냅샷 + 1시간 회전"]
    end

    subgraph Serving["서빙·시각화 계층 (독립 재배포)"]
        WEB["4. aas-web<br/>(python -m app)<br/>AASX/CAD/URDF + 조회 API + 화면용 MqttFeed"]
    end

    subgraph Storage["스토리지 (Single-Writer)"]
        DB[("TimescaleDB")]
        MCAP_DIR[("mcap/ 아카이브<br/>.mcap.tmp → .mcap")]
        DATA_DIR[("data/ 패키지·카탈로그·UI 상태")]
    end

    PLC -->|OPC-UA Sub| PUB
    PUB -->|Publish| BROKER
    BROKER -->|Sub: Persistent Session| TSDB_W
    BROKER -->|Sub: Persistent Session| MCAP_W
    BROKER -->|Sub: Clean Session| WEB

    TSDB_W -->|단독 Write| DB
    MCAP_W -->|단독 Write| MCAP_DIR
    WEB -->|단독 Write| DATA_DIR

    DB -.->|Read Only| WEB
    MCAP_DIR -.->|Read Only| WEB
    DATA_DIR -.->|Read Only| TSDB_W
```

### 2.1 프로세스별 역할과 소유권

| 프로세스 | 진입점 | systemd 유닛 | 단독 쓰기(Write) 권한 | 읽기 전용(Read) 참조 |
| --- | --- | --- | --- | --- |
| `opcua-mqtt-bridge` | `camtic-opcua-mqtt-bridge` | 브리지 compose | 없음 | 뷰어의 발행 계획 API |
| `tsdb-worker` | `python -m workers.tsdb` | `camtic-tsdb-worker.service` | **TimescaleDB** (`opcua_sample`, `alarm_event`, 메타 동기화) | `data/packages`, `catalog.json` |
| `mcap-recorder` | `python -m workers.mcap` | `camtic-mcap-recorder.service` | **`mcap/` 폴더** (`.mcap.tmp` → `.mcap`, `last_state.json`) | 없음 (메시지 자체 완결) |
| `aas-web` | `python -m app` | `camtic-aas-backend-viewer.service` | **`data/` 폴더** (AASX 패키지, 매핑, `ui_live_route.json`) | TimescaleDB, 닫힌 `.mcap` |

### 2.2 운영 분리 원칙

1. **웹 배포와 수집 격리**: `camtic-pipeline.target` 이 `tsdb-worker`, `mcap-recorder` 를 관리한다. OPC-UA 발행은 `camtic-opcua-mqtt-bridge` 가 따로 돈다. 웹 서버(`camtic-aas-backend-viewer.service`)를 재시작해도 기록 파이프라인과 열린 `.mcap.tmp` 는 중단되지 않는다.
2. **UI 상태 격리**: 웹 화면의 실시간 경로 스위치(`live_route.py`)는 공용 `.env` 파일을 직접 고쳐 쓰지 않고 `data/config/ui_live_route.json` 에만 기록한다.
3. **재시작 무손실 (Persistent Session)**: `tsdb-worker` 와 `mcap-recorder` 는 MQTT 5.0 에서 고정 `client_id` 와 `clean_start=False`, `SessionExpiryInterval=0xFFFFFFFF`(세션 만료 없음) 로 구독한다. 세션 만료가 브로커 상한(`max_session_expiry_interval`)보다 길면 브로커가 상한으로 잘라서 적용한다. 워커가 재시작되는 동안 Mosquitto(`max_queued_messages 100000`)가 메시지를 보관했다가 재접속 즉시 전달한다.
4. **안전 종료**: `mcap-recorder.service` 는 `KillSignal=SIGINT`, `TimeoutStopSec=30` 을 사용하여 종료 시 버퍼에 남은 데이터를 모두 기록하고 `.mcap.tmp` 를 `.mcap` 으로 닫은 뒤 종료한다.
5. **워커 헬스 버스**: 각 워커는 5초마다 `<prefix>/_sys/health/<worker>` 토픽에 상태 JSON(`retain=True`)을 올리고, 비정상 종료 시 브로커 LWT(Last Will)가 `"status": "offline"` 을 자동 발행한다.

## 3. 시간 정렬 정책

### 3.1 시간 필드

| MCAP 필드 | 값 | 용도 |
| --- | --- | --- |
| `log_time` | 메시지의 `sourceTimestamp` (나노초 UTC) | 정렬, 재생, 구간 조회의 기준 |
| `publish_time` | MQTT 구독으로 받은 시각 (나노초 UTC) | 지연 측정, 시계 이상 추적 |

### 3.2 `sourceTimestamp` 가 없는 메시지: 폐기

**결정: 폐기한다. 수신 시각 대체나 NaN 처리를 하지 않는다.**

- 변화 이벤트 포맷이므로 고정 주기 빈칸이 없고, NaN 레코드에도 시각을 추정해 넣어야 하므로 타임라인 왜곡이 생긴다.
- boolean, 문자열 채널에는 NaN 개념이 없으며 발행 포맷(`allow_nan=False`)과도 어긋난다.
- 고정 주기 테이블이 필요하면 내보내기(후처리) 단계에서 forward-fill 및 stale NaN 규칙을 적용한다.
- 폐기 건수는 데이터 채널에 넣지 않고 로그, 하트비트 지표(`dropped_no_source_ts`), 파일 종료 Metadata 에만 남긴다.

### 3.3 장비 간 시계 차이: 서버 보정 없음

- 시계 동기화는 **collector 책임**이며, 서버는 `sourceTimestamp` 를 그대로 신뢰한다.
- 서버는 NTP 동기화를 전제로 스냅샷과 파일 회전을 수행하며, `publish_time − log_time` 분포(`lag_p50_ms`, `lag_p99_ms`)만 지표로 남긴다.

### 3.4 도착 순서 뒤섞임: 2초 재정렬 버퍼 + 지각 메시지 보존

1. 검증과 중복 제거를 통과한 메시지를 수신 시각과 함께 최소 힙(정렬 기준 `sourceTimestamp`)에 넣는다.
2. 0.5초마다 **수신한 지 2초(`MCAP_RECORD_REORDER_WINDOW_S`) 이상 지난 메시지**를 꺼내 `sourceTimestamp` 오름차순으로 기록한다.
3. 대기 시간보다 늦게 도착한 지각 메시지도 **폐기하지 않고 그대로 기록**하며 `late_written` 카운터만 올린다. MCAP 청크 인덱스가 시간 순 조회를 지원하므로 원본 보존을 우선한다.
4. 버퍼가 상한(`100,000`건)에 도달하면 가장 오래된 항목부터 앞당겨 기록(`forced_flush`)한다.

## 4. 중복과 retain 처리

| 구분 | 처리 규칙 |
| --- | --- |
| 중복 키 | `(토픽, sourceTimestamp_ns, value_signature)` |
| 토픽별 이력 | 토픽당 최근 16개 키를 메모리에 유지하여 QoS 1 재전송과 동일 retain 재수신을 즉시 무시 (`duplicates` 카운트) |
| 재시작 복원 | 스냅샷 기록 시 및 정상 종료 시 아카이브 폴더의 `.mcap_last_state.json` 에 토픽별 마지막 키·값을 원자적으로 저장해 재기동 직후 retain 중복 기록을 막는다 |

## 5. 주기적 상태 스냅샷

값이 변할 때만 기록되므로 임의 시점 조회와 수집 생존 확인을 위해 파일 시작 시 및 5분마다 전체 토픽의 최신 상태를 별도 채널에 남긴다.

- **채널**: `/_meta/snapshot` (데이터 채널과 분리하여 변화 이벤트 오염 방지)
- **`log_time`**: 플러시 기준 시각(`now − reorder_window`)
- **스키마**: `camtic.StateSnapshot` (`{ snapshotTime, topicCount, values: { <topic>: { value, quality, status, statusCode, sourceTimestamp, packageId, path, nodeId } } }`)

## 6. 파일·채널 규격 및 뷰어 호환성

- **저장 경로**: `MCAP_ARCHIVE_DIR` (기본 `../mcap`)
- **파일 이름**: `<PREFIX>_<YYYYMMDD>_<HHMMSS>.mcap` (기록 중에는 `.mcap.tmp` 로 숨기고 `finish()` 후 원자적 이름 변경)
- **압축**: 청크 단위 ZSTD 압축 (`chunk_size = 4MB`, `export_mcap.py` 와 동일)
- **채널 스키마**: `camtic.NumericSample`, `camtic.BooleanSample`, `camtic.TextSample`, 복합값용 `camtic.JsonSample`
- **메시지 본문**: `{ value, quality, status, statusCode, sourceTimestamp, packageId, path, nodeId }` (`quality` 와 `statusCode` 를 함께 담아 기존 `app/mcap_api.py` 그래프 디코더 및 Foxglove 와 즉시 호환)
- **Deadband**: `0` (`DeadbandType.None_`, 원본 보존)

## 7. 환경 변수

| 이름 | 기본값 | 대상 프로세스 | 의미 |
| --- | --- | --- | --- |
| `MCAP_ENABLED` | `false` | `aas-web`, `mcap-recorder` | MCAP 아카이브 기능 활성화 |
| `MCAP_ARCHIVE_DIR` | `../mcap` | `aas-web`, `mcap-recorder` | `.mcap` 저장 및 조회 폴더 |
| `MCAP_RECORD_ENABLED` | `false` | `mcap-recorder` | MCAP 자동 녹화 활성화 |
| `MCAP_RECORD_TOPICS` | `<MQTT_TOPIC_PREFIX>/#` | `mcap-recorder` | 구독할 MQTT 토픽 패턴 (쉼표 구분 가능) |
| `MCAP_RECORD_REORDER_WINDOW_S` | `2.0` | `mcap-recorder` | 재정렬 버퍼 대기 시간(초) |
| `MCAP_RECORD_SNAPSHOT_INTERVAL_S` | `300` | `mcap-recorder` | `/_meta/snapshot` 기록 주기(초) |
| `MCAP_RECORD_ROTATE_S` | `3600` | `mcap-recorder` | 파일 회전 주기(초) |
| `MCAP_RECORD_FILE_PREFIX` | `CAMTIC` | `mcap-recorder` | 생성 파일 접두사 |
| `MCAP_RECORD_CLIENT_ID` | `camtic-mcap-recorder` | `mcap-recorder` | MQTT 클라이언트 ID (고정 세션용) |
| `TSDB_WORKER_CLIENT_ID` | `camtic-tsdb-worker` | `tsdb-worker` | TSDB 워커 전용 MQTT 클라이언트 ID |
| `MFG_IN_APP_WORKER` | `false` | `aas-web` | `true` 일 때만 웹 프로세스 내부에서 수집 워커를 함께 기동(개발용) |
