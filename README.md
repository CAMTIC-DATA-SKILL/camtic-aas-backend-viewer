# camtic-aas-backend-viewer

AAS 표준 템플릿을 Python Eclipse BaSyx SDK로 파싱하고, AASX 패키지 관리·뷰어·OPC-UA 산출물 생성·현장 OPC-UA 서버 조회를 제공하는 데이터 플랫폼입니다.

시작 시 지정 폴더의 `.aasx` 파일을 메모리에 로드하고, FastAPI로 다음을 제공합니다.

- 데이터 플랫폼 홈 (`/`) — AASX 패키지 목록, 업로드/다운로드
- HTML 트리 뷰어 (`/viewer.html`) — 패키지 클릭 시 AAS 구조 탐색, **실시간 그래프**
- 표준 AAS v3 JSON (BaSyx SDK 직렬화)
- AASX 업로드 시 OPC-UA용 `nodeset.xml`, `engineering.csv`, `syscfg.json` 자동 생성
- AASX / OPC-UA 산출물 다운로드
- 현장 OPC-UA 서버 클라이언트 (접속 · browse · 읽기/쓰기 · 구독)

## 실행

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 프로젝트 루트에 .env 파일을 만들고 DATA_ROOT 등을 설정 (비우면 data/ 아래 트리)

# (선택) 테스트용 샘플 AASX 생성 → DATA_ROOT/packages/{id}/package.aasx
python -m scripts.create_sample_aasx

# 서버 실행 (호스트/포트 등은 .env 설정을 따름)
python -m app
```

- 플랫폼: http://127.0.0.1:8000/
- 뷰어: http://127.0.0.1:8000/viewer.html?package={package_id}
- API 문서(Swagger): http://127.0.0.1:8000/docs

## Docker Compose

화면(`python -m app`), TSDB 적재(`python -m workers.tsdb`), MCAP 기록(`python -m workers.mcap`)을 한 이미지로 띄웁니다. 발행은 `camtic-opcua-mqtt-bridge` 를 따로 올립니다. `network_mode: host` 라 `.env` 의 `127.0.0.1` MQTT·DB 주소가 호스트 서비스를 가리킵니다. 컨테이너 사용자는 uid 1000 입니다. `data/` 와 `../mcap` 은 그 사용자가 쓸 수 있어야 합니다.

```bash
mkdir -p ../mcap
docker compose up -d --build
```

| 작업 | 명령 |
| --- | --- |
| 기동 | `docker compose up -d --build` |
| 중지 | `docker compose down` |
| 화면만 재시작 | `docker compose restart viewer` |
| 로그 | `docker compose logs -f viewer` |
| 주소 | http://127.0.0.1:8100/ (`.env` 의 `SERVER_PORT`) |

systemd 유닛과 동시에 켜면 MQTT client id 가 겹칩니다. 로그는 컨테이너 표준 출력으로 모으고, `.env` 의 `LOG_DIR` 은 compose 가 비웁니다.

## Linux 서비스 (재부팅 자동 기동)

화면(`python -m app`)과 기록 워커(`tsdb-worker`, `mcap-recorder`)는 `camtic-aas.target` 이 같이 켭니다. OPC-UA 구독과 MQTT 발행은 이 저장소 밖 `camtic-opcua-mqtt-bridge` 가 맡습니다. 프로세스는 설치한 사용자 권한으로 실행됩니다. 화면 서비스만 재시작해도 기록 워커와 브리지의 OPC-UA 구독은 유지되고, 화면은 브로커에 남은 마지막 값을 계속 보여 줍니다.

```bash
chmod +x scripts/install-service.sh scripts/uninstall-service.sh
./scripts/install-service.sh
```

설치 중 `sudo` 암호를 묻습니다. 예전에 사용자 유닛(`systemctl --user`)으로 올려 둔 경우, 설치 스크립트가 그 유닛을 제거하고 시스템 유닛으로 바꿉니다.

| 작업 | 명령 |
| --- | --- |
| 같이 기동 | `sudo systemctl start camtic-aas.target` |
| 같이 중지 | `sudo systemctl stop camtic-aas.target` |
| 같이 재시작 | `sudo systemctl restart camtic-aas.target` |
| 상태 | `systemctl status camtic-aas.target` |
| 화면만 재시작 | `sudo systemctl restart camtic-aas-backend-viewer` |
| 화면 로그 | `journalctl -u camtic-aas-backend-viewer -f` |
| 해제 | `./scripts/uninstall-service.sh` |

호스트/포트는 `.env` 의 `SERVER_HOST` / `SERVER_PORT` 를 따릅니다. 개발 중 포그라운드로 띄울 때는 `python -m app` 를 실행합니다. 발행은 `camtic-opcua-mqtt-bridge` 를 따로 띄웁니다.

## 설정 (.env)

모든 설정은 레포 루트의 `.env` 에서 읽으며, 코드에서는 `config.py` 의 `settings` 만 참조합니다.
OS 환경 변수가 이미 설정되어 있으면 `.env` 값보다 우선합니다.
`DATA_ROOT` 의 상대 경로는 레포 루트 기준이고, 그 아래 저장 경로는 `DATA_ROOT` 기준입니다. 비우면 `data/` 아래 fallback 을 씁니다.

패키지 하나는 `PACKAGES_DIR/{package_id}/` 입니다. AASX 는 `PACKAGE_AASX_NAME`, OPC-UA 산출물은 `PACKAGE_OPCUA_DIR`, STEP 과 GLB 는 `PACKAGE_CAD_DIR`, USD 는 `PACKAGE_USD_DIR`, 패키지 매핑은 `PACKAGE_CONFIG_DIR/mapping.json` 입니다.

| 변수 | 설명 | 기본값 |
| --- | --- | --- |
| `DATA_ROOT` | 저장 루트. HDD 로 옮길 때 이 값만 마운트 지점으로 바꿉니다. | `data` |
| `PACKAGES_DIR` | 패키지 폴더 | `packages` |
| `ARCHIVE_DIR` | 교체된 AASX 를 둘 폴더 | `archive` |
| `SITE_CONFIG_DIR` | 현장 설정 폴더 | `config` |
| `OPCUA_CATALOG_DIR` | `catalog.json` / `catalog.local.json` | `config/opcua` |
| `MAPPINGS_DIR` | 저장소 기본 AAS↔OPC-UA 매핑 | `config/mappings` |
| `PACKAGE_AASX_NAME` | 패키지 폴더 안의 AASX 파일 이름 | `package.aasx` |
| `PACKAGE_OPCUA_DIR` | 패키지 폴더 안의 OPC-UA 산출물 폴더 | `opcua` |
| `PACKAGE_CAD_DIR` | 패키지 폴더 안의 STEP/GLB 폴더 | `cad` |
| `PACKAGE_USD_DIR` | 패키지 폴더 안의 USD 폴더 | `usd` |
| `PACKAGE_CONFIG_DIR` | 패키지 폴더 안의 설정 폴더 | `config` |
| `SERVER_HOST` | 바인딩 주소 | `127.0.0.1` |
| `SERVER_PORT` | 포트 | `8000` |
| `SERVER_RELOAD` | 코드 변경 시 자동 재시작 (개발용) | `false` |
| `CORS_ORIGINS` | 허용할 Origin, 콤마 구분 | `*` |
| `LOG_LEVEL` | `DEBUG` / `INFO` / `WARNING` / `ERROR` / `CRITICAL` | `INFO` |
| `LOG_DIR` | 로그 파일 폴더, 비우면 콘솔에만 출력 | (없음) |
| `LOG_FILE_NAME` | 로그 파일 이름 | `app.log` |
| `LOG_MAX_BYTES` | 로그 파일 회전 크기 | `10485760` |
| `LOG_BACKUP_COUNT` | 보관할 이전 로그 파일 수 | `5` |
| `OPCUA_ENDPOINT` | 현장 OPC-UA 서버 주소 (카탈로그가 없을 때 기본값) | `opc.tcp://127.0.0.1:4840` |
| `OPCUA_USERNAME` / `OPCUA_PASSWORD` | 인증 (비우면 Anonymous) | (없음) |
| `OPCUA_SECURITY_POLICY` | `None` 또는 보안 정책 | `None` |
| `OPCUA_CONNECT_MAX_RETRIES` | 최초 접속 재시도 횟수 (`0` = 무제한) | `3` |
| `OPCUA_SUBSCRIPTION_PERIOD_MS` | 구독 publishing 주기 | `100` |
| `MQTT_ENABLED` | true 이면 live·DB 기록은 MQTT, 시작 시 OPC-UA 상시 구독 없음 | `false` |
| `MQTT_HOST` / `MQTT_PORT` | 브로커 주소 | `127.0.0.1` / `1883` |
| `MQTT_TOPIC_PREFIX` | AasPath 앞에 붙는 토픽 | `aas` |

## 로그

로그 설정은 `utils/log_setup.py` 의 `LogSetup` 에서 정의합니다. 새 모듈에서는 다음과 같이 로거를 얻습니다.

```python
from utils.log_setup import LogSetup

logger = LogSetup.get_logger(__name__)
```

uvicorn, BaSyx SDK 로그도 같은 형식으로 콘솔과 로그 파일에 함께 기록됩니다.

폴더에 파일을 추가/교체한 뒤에는 플랫폼의 "목록 새로고침" 또는 `POST /api/packages/reload` 로 다시 로드합니다.

## 플랫폼 사용

1. `/` 에서 AASX 패키지 목록을 확인합니다.
2. **AAS 데이터 업로드**로 `.aasx` 파일을 올리면 서버가 패키지를 저장·파싱하고 OPC-UA 산출물을 생성합니다.
3. 행을 클릭하면 해당 패키지의 AAS 트리 뷰어로 이동합니다. **실시간 그래프**는 매핑된 AAS Property를 시계열로 그립니다.
4. 라디오로 패키지를 선택한 뒤 **AAS 데이터 다운로드**(원본 AASX), **OPC-UA 산출물 다운로드**(ZIP), 또는 **삭제**를 사용할 수 있습니다.

### OPC-UA 산출물

업로드(또는 최초 로드) 시 패키지별로 `PACKAGES_DIR/{package_id}/PACKAGE_OPCUA_DIR/` 아래에 다음이 생성됩니다.

| 파일 | 설명 |
| --- | --- |
| `nodeset.xml` | OPC UA NodeSet2 XML (AAS Shell/Submodel/Property → Object/Variable) |
| `engineering.csv` | 노드·AAS 경로·semanticId·값 매핑 엔지니어링 테이블 |
| `syscfg.json` | 네임스페이스, 엔드포인트 템플릿, AAS 요약 시스템 설정 |

매핑은 AAS V3 / IDTA 구조와 OPC UA Companion Spec for AAS(OPC 30270, I4AAS) 개념을 따릅니다.

### OPC-UA 클라이언트

`middleware_gateway_opc_ua` 와 같은 `asyncua` 래퍼입니다. 유틸리티 → OPC-UA에서 카탈로그 서버를 고르고 접속하면 주소 공간을 탐색하고, 해당 AAS 산출물 `engineering.csv` 의 Variable NodeId를 한 번에 구독합니다. 뷰어의 **현장 값 불러오기**와 **실시간 그래프**도 같은 NodeId를 씁니다. 미들웨어가 `engineering.csv` 와 같은 식별자를 올리면 별도 매핑 파일이 필요 없습니다. 현장 네임스페이스만 다르면 catalog 의 `nodeIdNamespace` 로 `ns=1` 을 바꿉니다.

서버 목록은 `OPCUA_CATALOG_DIR/catalog.json` 에 두고, 현장 주소는 git에 올리지 않는 같은 폴더의 `catalog.local.json` 으로 덮어씁니다. 카탈로그에는 엔드포인트·보안 정책·(선택) `aasId`·`nodeIdNamespace` 만 적습니다.

현장 IP가 유동이거나 NAT 뒤이면 **OPC-UA Reverse Connect** 를 씁니다. `.env` 의 `OPCUA_REVERSE_CONNECT=true` 와 `OPCUA_REVERSE_LISTEN_HOST` / `OPCUA_REVERSE_LISTEN_PORT` 로 본 서버가 listen 하고, 현장이 그 고정 주소로 TCP·ReverseHello 를 보냅니다. 카탈로그 `endpoint` 는 Hello 에 쓰는 논리 URL 로 두고, 서버별로 `reverseConnect` / `reverseListenPort` 로 덮을 수 있습니다. Reverse 모드에서는 asyncua dial-out 자동 재연결 대신 listen 대기로 복구합니다.

PLC 태그처럼 NodeId 자체가 다를 때만 `MAPPINGS_DIR/{package_id}.json` 또는 패키지 `PACKAGE_CONFIG_DIR/mapping.json` 을 씁니다. 유틸리티의 **선택 패키지 AAS 매핑 읽기**는 매핑 파일이 있으면 그 테이블을, 없으면 `engineering.csv` 를 읽습니다.

`MQTT_ENABLED=false`(기본)이면 서버 시작 시 카탈로그 기본 서버에 자동 접속하고, 해당 AAS 산출물 `engineering.csv` 의 화면용 Variable NodeId를 구독합니다. `MQTT_ENABLED=true` 이면 이 상시 구독은 하지 않고, 아래 MQTT 경로로 받은 값을 캐시에 넣습니다. 뷰어 **실시간 그래프**는 `GET /api/opcua/packages/{package_id}/live` 와 `/live/stream` 으로 이 캐시만 읽습니다. 웹 뷰어는 현장 OPC-UA 구독을 걸거나 해제하지 않습니다.

클라이언트 모듈은 `app/opc_ua/client/` 에 있고, 유틸리티가 접속한 동안의 연결은 `OpcUaSession` 이 유지합니다. MQTT 경로에서 유틸리티의 **접속**은 browse·read·write 용 세션만 열고, Variable 전체 구독은 걸지 않습니다. 일부 노드 구독은 유틸리티에서 구독을 누른 동안만 동작합니다.

### MQTT 실시간 값

현장 값의 상시 OPC-UA 구독은 `camtic-opcua-mqtt-bridge` 가 맡습니다. 브리지는 뷰어가 내려 주는 발행 계획을 읽고, 값이 바뀔 때만 AasPath 로 MQTT에 올립니다. 브로커는 토픽마다 마지막 값을 보관합니다. AAS 서버와 외부 프로그램은 브로커만 구독합니다.

```bash
# 브로커 정의는 camtic-server-infra-compose/mqtt-compose 에 있다.
# 1883 에 mosquitto 가 이미 떠 있으면 다시 실행하지 않는다.
docker compose -f ../camtic-server-infra-compose/mqtt-compose/docker-compose.yml up -d

# 발행은 형제 저장소에서 띄운다.
docker compose -f ../camtic-opcua-mqtt-bridge/docker-compose.yml up -d
```

토픽 예: `aas/Hyundai_HH7_AAS_Template_v0.3/HH7/RobotKinematicState/JointPosition/J1`

```json
{
  "packageId": "Hyundai_HH7_AAS_Template_v0.3",
  "path": "RobotKinematicState/JointPosition/J1",
  "nodeId": "ns=1;s=Hyundai_HH7_AAS_Template_v0.3/HH7/RobotKinematicState/JointPosition/J1",
  "value": -82.4,
  "status": "Good",
  "sourceTimestamp": "2026-11-10T04:00:00Z",
  "statusCode": 0
}
```

`statusCode` 는 TimescaleDB 품질 기록용입니다. 카탈로그 `nodeIdNamespace` 가 `ns=1` 과 다르면 구독·메시지의 NodeId 만 그 번호로 바꿉니다.

발행이 토픽에 도착하는 것을 확인한 뒤 `.env` 에서 `MQTT_ENABLED=true` 로 화면 서비스만 재시작합니다. 그 전에도 화면은 기존 OPC-UA 구독으로 동작합니다. `MQTT_ENABLED=true` 이면 `OPCUA_AUTO_CONNECT` 와 관계없이 시작 시 상시 구독을 하지 않고, live 캐시와 `MFG_RECORD_OPCUA` 기록은 MQTT 수신으로 갱신됩니다. 패키지를 추가하면 브리지가 발행 계획을 다시 읽어 구독을 갱신합니다. 현장 쓰기는 MQTT로 만들지 않고, 유틸리티의 요청 시 OPC-UA 연결만 사용합니다.

### 네트워크 (OPC-UA 통신 측정 · MQTT 발행 측정)

메뉴 **네트워크** 아래 두 페이지가 엣지에서 viewer까지의 경로를 두 구간으로 나눠 잽니다. publisher 와 AAS 서버는 서로 다른 프로세스라서 둘 사이의 연결은 브로커 토픽뿐입니다.

```
엣지 OPC-UA ──(OPC-UA 통신 측정)──▶ publisher 콜백 → 대기열 ──(MQTT 발행 측정)──▶ 브로커 ──▶ viewer
```

| 페이지 | 주소 | API | publisher 가 올리는 토픽 |
|---|---|---|---|
| OPC-UA 통신 측정 | `#network/opcua` | `GET /api/network/tree?scope=opcua`, `GET /api/network/opcua-cadence` | `<prefix>/_sys/monitor/opcua-cadence` |
| MQTT 발행 측정 | `#network/mqtt` | `GET /api/network/mqtt-publish` | `<prefix>/_sys/monitor/mqtt-publish`, 프로브 `<prefix>/_sys/probe/publisher` |

모든 토픽은 `_sys` 하위라 TSDB·MCAP·MQTT 로그는 읽지 않습니다. AAS 서버는 실시간 경로(OPC-UA 직접/MQTT)와 상관없이 `_sys/monitor/+`, `_sys/probe/+`, `_sys/health/+` 만 구독합니다(`app/network_monitor.py`). 옛 주소 `#utility/network` 는 `#network/opcua` 로 이동합니다.

**OPC-UA 통신 측정** (`camtic-opcua-mqtt-bridge` 의 cadence) — 구독 콜백에서 알림을 값 중복 제거와 MQTT 발행 **앞에서** 셉니다.
- 도착률(스캔 간격 수 ÷ 기대 틱 수), 스캔 간격 분포(1틱·2틱…·격자 밖), 수집기 틱 주기와 위상 드리프트
- 지연(수신 − SourceTimestamp)과 지터, 엣지 서버 구간(ServerTimestamp − SourceTimestamp), 수신 구간(수신 − ServerTimestamp)
- publisher 단계별 개수: OPC-UA 알림 → 값 중복 제외 → 발행 대기열 → 덮어써서 버림 → MQTT 발행

**MQTT 발행 측정** (`camtic-opcua-mqtt-bridge` 의 publish stats) — 콜백 뒤 구간입니다.
- **장비별 발행 주기**: 브로커에 실제로 올라간 메시지의 SourceTimestamp 간격으로, 장비 와일드카드(`<prefix>/<패키지>/<장비>/#`)마다 샘플링 주기·SSOT 대비 드리프트·발행 스캔 속도·간격 분포(1~5틱 이상/격자 밖)·토픽별 갱신 간격·매 틱 변하는 토픽 수·발행이 많은 토픽을 보여 줍니다. 어느 호스트의 시계와도 무관합니다. 값이 안 바뀐 틱은 발행되지 않으므로 간격이 벌어진 것은 무변화인지 유실인지 구분되지 않아 판정하지 않고(격자 밖 간격 5% 주의·25% 이상), 틱 유실은 OPC-UA 통신 측정의 도착률로 봅니다.
- 대기열 대기: 발행 대기열에 오른 뒤 `publish()` 를 부르기까지
- 브로커 PUBACK: `publish()` 를 부른 뒤 QoS 1 PUBACK 을 받기까지. 대기 + PUBACK = 발행 합계
- SourceTimestamp → 브로커 수신: 엣지 시계가 섞이는 값
- 발행 배치(한 번에 비운 토픽 수·소요 시간)와 대기열 덮어쓰기 비율(참고 수치이며 상태 판정에는 쓰지 않음)
- 브로커 왕복: publisher 가 1초마다 보내는 프로브(`retain` 없음)가 자기 구독으로 돌아오는 시간. 단조 시계로 재므로 시계와 무관
- 발행 → viewer: 같은 프로브를 viewer 가 받는 데 걸린 시간. publisher 와 viewer 호스트의 시계가 같아야 의미가 있음(같은 호스트면 유효)

**읽는 법과 주의**
- 구독 직후 첫 알림은 현재 값이라 오래된 SourceTimestamp 를 가질 수 있어 모든 지연 통계에서 뺍니다. 연결이 끊긴 뒤 복구 첫 알림도 같습니다.
- 지연 중 SourceTimestamp 가 들어가는 값(OPC-UA 지연, SourceTimestamp → 브로커 수신)은 엣지·수집기 시계와 publisher 호스트 시계가 동기돼 있어야 의미가 있습니다.
- 판정 기준은 잠정값입니다. 도착률 95% 이상 정상·80% 이상 주의, MQTT 합계 p99 50 ms 이상 주의·100 ms 이상 이상, 장비 발행 간격의 격자 밖 비율 5% 이상 주의·25% 이상 이상(`app/network_monitor.py` 의 `ARRIVAL_*`, `MQTT_*`, `DEVICE_OFF_GRID_*`).
- 계측을 보려면 브리지와 화면 서비스가 같이 떠 있어야 합니다. 브리지가 계측 토픽을 올리기 전에는 두 페이지에 "계측 토픽을 아직 받지 못했습니다" 가 보입니다.
- 뷰어 설정은 `.env.example` 의 `NETWORK_MONITOR_*` (수집 주기 SSOT, 통계 구간, 오래됨 판정)입니다. 계측을 올리는 간격과 프로브 간격은 브리지 설정입니다.

### 실시간 그래프

뷰어에서 **실시간 그래프**를 누르면 AAS 트리를 유지한 채, 매핑된 Property를 시계열로 그립니다.

- 시리즈 키는 AAS 경로 (`OperationalData/ActualDataMonitoring.EquipmentState.PowerYesno`)
- 트리의 LIVE 속성을 클릭하면 그래프 표시 on/off, GRAPH 배지로 표시
- JSON은 AAS 스냅샷(서브모델 → 컬렉션 → Property)
- Joint / Cartesian 차트는 해당 AAS 경로가 매핑된 경우에만 나타남
- 시간 범위: 60초 / 10분 / 30분 / 1시간

`MQTT_ENABLED=false` 이면 유틸리티 → OPC-UA에서 카탈로그 서버에 접속한 뒤 사용합니다. `MQTT_ENABLED=true` 이면 브로커 값으로 그래프가 갱신되고, 유틸리티 접속은 browse·read·write 에만 씁니다. 차트는 Chart.js CDN을 쓰므로 브라우저에 인터넷이 필요합니다.

### TimescaleDB 모니터링

기존 운영 DB `127.0.0.1:25432/seongjang_testbed`의 `manufacturing` 스키마를 사용합니다.
DB 생성·마이그레이션·시드·시뮬레이터는 제공하지 않습니다.
AAS Viewer 탭에서 설비·노드·최신값·이력(CSV)·SSE·알람·DB 상태를 조회합니다.
`.env`에 실제 운영 계정과 접속정보를 설정하세요. 기존 `.env` 값이 코드 기본값보다 우선합니다.
실제 수집 승인 전에는 `MFG_RECORD_OPCUA=false`, `MFG_ALARMS_ENABLED=false`,
`OPCUA_AUTO_CONNECT=false`로 두고 OPC-UA 연결 API를 호출하지 마세요.
`MFG_SYNC_PACKAGES=true`(기본, 60초)이면 DB 연결 중 `packages/` 의 AASX 템플릿 `engineering.csv` 를 읽어
`equipment`, `equipment_node`, `aas_node_mapping` 에 메타를 올립니다. 대상은 카탈로그 `aasIds` 의 셸이고,
DataAcquisition 매핑의 `StorageTarget` 이 `TSDB`(시계열) 또는 `EventDB`(상태)인 속성과
PLC `IOInterfaceMapping` 이 가리키는 신호입니다. 미들웨어가 같은 NodeId 로 값을 올리면 `opcua_sample` 에 기록됩니다.
같은 NodeId 가 설비 둘에 있으면 `MFG_EQUIPMENT_ID` 쪽을 우선합니다.
읽기 전용 점검: `python -m scripts.mfg_inspect` (앱 시작이나 OPC-UA 연결 없음).

## API

`{package_id}` 는 AASX 파일명(확장자 제외)입니다. AAS/Submodel/ConceptDescription id 는
AAS Part 2 API와 동일하게 **base64url 인코딩**해서 전달합니다. 트리 응답의 `idBase64` 값을 그대로 쓰면 됩니다.

| Method | Path | 설명 |
| --- | --- | --- |
| GET | `/api/packages` | 로드된 패키지 목록과 요약 |
| POST | `/api/packages` | AASX 업로드 + OPC-UA 산출물 생성 (`multipart/form-data`, 필드명 `file`) |
| POST | `/api/packages/reload` | 폴더 재스캔 |
| GET | `/api/packages/{package_id}` | 패키지 요약 |
| DELETE | `/api/packages/{package_id}` | AASX 패키지 + OPC-UA 산출물 삭제 |
| GET | `/api/packages/{package_id}/download` | 원본 AASX 다운로드 |
| GET | `/api/packages/{package_id}/tree` | 간소화 트리 (AAS → Submodel → Element) |
| GET | `/api/packages/{package_id}/environment` | 표준 AAS JSON Environment 전체 |
| GET | `/api/packages/{package_id}/shells/{aas_id}` | AAS 표준 JSON |
| GET | `/api/packages/{package_id}/submodels/{submodel_id}` | Submodel 표준 JSON |
| GET | `/api/packages/{package_id}/submodels/{submodel_id}/tree` | Submodel 간소화 트리 |
| GET | `/api/packages/{package_id}/concept-descriptions/{cd_id}` | ConceptDescription 표준 JSON |
| GET | `/api/packages/{package_id}/thumbnail` | 패키지 썸네일 |
| GET | `/api/packages/{package_id}/files/{path}` | AASX 내부 첨부 파일 |
| GET | `/api/packages/{package_id}/artifacts` | OPC-UA 산출물 목록 |
| POST | `/api/packages/{package_id}/artifacts/generate` | OPC-UA 산출물 재생성 |
| GET | `/api/packages/{package_id}/artifacts/download` | 산출물 ZIP 다운로드 |
| GET | `/api/packages/{package_id}/artifacts/{name}` | 개별 산출물 다운로드 (`nodeset.xml` 등) |
| GET | `/api/shells/{aas_id}` | AAS id(URN/IRI)로 셸·패키지 요약 |
| GET | `/api/shells/{aas_id}/artifacts` | AAS id로 OPC-UA 산출물 목록 |
| POST | `/api/shells/{aas_id}/artifacts/generate` | AAS id로 산출물 재생성 |
| GET | `/api/shells/{aas_id}/artifacts/download` | AAS id로 산출물 ZIP |
| GET | `/api/shells/{aas_id}/artifacts/{name}` | AAS id로 개별 산출물 (`nodeset.xml` 등) |
| GET | `/api/opcua/status` | OPC-UA 클라이언트 연결 상태 · 구독 목록 |
| GET | `/api/opcua/catalog` | OPC-UA 서버 카탈로그 |
| POST | `/api/opcua/connect` | 현장 서버 접속 (`serverId` 또는 `endpoint`, `aasId` 있으면 해당 AAS 매핑 전체 구독) |
| POST | `/api/opcua/disconnect` | 연결 종료 |
| GET | `/api/opcua/namespaces` | 네임스페이스 배열 |
| GET | `/api/opcua/browse` | 하위 노드 조회 (`nodeId` 없으면 Objects) |
| POST | `/api/opcua/read` | `{ "nodeIds": ["ns=2;s=..."] }` 값 읽기 |
| POST | `/api/opcua/write` | `{ "nodeId": "...", "value": ... }` 값 쓰기 |
| POST | `/api/opcua/subscribe` | 노드 구독 (이후 `GET /api/opcua/values`) |
| POST | `/api/opcua/unsubscribe` | 구독 해제 |
| GET | `/api/opcua/values` | 구독으로 수신한 최신 값 |
| GET | `/api/opcua/packages/{package_id}/nodes` | 산출물 `engineering.csv` 노드 목록 |
| GET | `/api/opcua/packages/{package_id}/mapping` | AAS Property ↔ 현장 NodeId 매핑 |
| GET | `/api/opcua/packages/{package_id}/live` | 구독 캐시의 매핑 값 · 그래프 프레임 (구독 변경 없음) |
| POST | `/api/opcua/packages/{package_id}/read` | AAS 속성을 현장에서 읽기 (기본 `engineering.csv`, `?source=mapping` 이면 매핑 파일) |

`{aas_id}` 는 목록 API의 `shells[].idBase64`(base64url) 사용을 권장합니다. 슬래시가 없는 URN 원문도 허용합니다.

### 간소화 트리 형식

```jsonc
{
  "package": { "id": "camtic_sample", "fileName": "camtic_sample.aasx", "counts": { ... } },
  "shells": [
    {
      "modelType": "AssetAdministrationShell",
      "id": "...", "idBase64": "...", "idShort": "CNCMachine001",
      "assetInformation": { "assetKind": "Instance", "globalAssetId": "...", "thumbnail": { "url": "..." } },
      "submodels": [
        {
          "modelType": "Submodel", "id": "...", "idShort": "Nameplate", "semanticId": "...",
          "children": [
            { "modelType": "MultiLanguageProperty", "path": "ManufacturerName",
              "value": { "ko": "캠틱종합기술원", "en": "CAMTIC" }, "conceptId": "0173-1#02-AAO677#002" },
            { "modelType": "Property", "path": "SerialNumber", "valueType": "xs:string", "value": "CNC-2024-0001" },
            { "modelType": "SubmodelElementCollection", "path": "ContactInformation", "children": [ ... ] }
          ]
        }
      ]
    }
  ],
  "orphanSubmodels": [ ... ],            // 어떤 AAS 에도 연결되지 않은 Submodel
  "conceptDescriptions": { "<id>": { "preferredName": { ... }, "unit": "...", ... } }
}
```

- `path` 는 Submodel 기준 idShortPath 입니다 (리스트 요소는 `Axes[0].Name` 형태).
- 값이 없는 필드는 응답에서 생략됩니다.
- `conceptId` 가 있으면 `conceptDescriptions[conceptId]` 에서 IEC 61360 이름/정의/단위를 찾을 수 있습니다.

## 구조

```
config.py          .env / 환경 변수 → settings
utils/
  log_setup.py     공용 로그 설정 (LogSetup)
app/
  __main__.py      서버 진입점 (python -m app)
  main.py          FastAPI 앱 생성, CORS, 정적 뷰어 마운트
  api.py           REST 엔드포인트
  repository.py    폴더 내 AASX 로드/업로드 (basyx AASXReader)
  opcua_catalog.py OPC-UA 서버 카탈로그 (endpoint 목록)
  opcua_export.py  OPC-UA nodeset/engineering/syscfg 생성
  opcua_mapping.py AAS Property ↔ 현장 NodeId 매핑
  opcua_api.py     OPC-UA 클라이언트 REST
  live_frame.py    실시간 그래프 프레임 정규화
  opc_ua/          asyncua 클라이언트 래퍼 + 세션 (middleware 형식)
  manufacturing/   TimescaleDB 저장·조회 (/api/v1/timeseries, 현장 기록, AAS 매핑 조회)
  serializers.py   간소화 트리 변환
  static/          플랫폼 홈 + HTML 트리 뷰어 (tsdb-monitor.js: TimescaleDB 모니터링 탭)
sql/               읽기 전용 점검·조회 SQL
deploy/
  camtic-aas.target.in                  화면·기록 워커를 같이 켜는 systemd 타깃
  camtic-aas-backend-viewer.service.in  화면 서비스 템플릿
scripts/
  create_sample_aasx.py  샘플 AASX 생성 (python -m scripts.create_sample_aasx)
  mfg_inspect.py         기존 DB 읽기 전용 카탈로그 점검
  mfg_verify_readonly.py 읽기 전용 DB/API 검증 (requirements-dev 필요)
  install-service.sh     시스템 systemd 등록 (재부팅 자동 기동)
  uninstall-service.sh   서비스 해제
```
