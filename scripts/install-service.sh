#!/usr/bin/env bash
# 기록 파이프라인(camtic-pipeline.target: tsdb-worker, mcap-recorder)과
# 웹 서버(camtic-aas-backend-viewer.service)를 분리해 등록하고 camtic-aas.target 으로 통합 기동합니다.
# OPC-UA → MQTT 발행은 camtic-opcua-mqtt-bridge 가 맡는다. 이 저장소는 발행 프로세스를 띄우지 않는다.
# 웹 배포 시에는 camtic-aas-backend-viewer.service 만 재시작하여 수집·MCAP 기록 중단을 막습니다.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"
UNIT_DIR="/etc/systemd/system"
USER_UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
RUN_USER="${SUDO_USER:-$USER}"
RUN_GROUP="$(id -gn "$RUN_USER")"

VIEWER_UNIT="camtic-aas-backend-viewer.service"
LEGACY_PUBLISHER_UNIT="camtic-aas-publisher.service"
TSDB_UNIT="camtic-tsdb-worker.service"
MCAP_UNIT="camtic-mcap-recorder.service"
PIPELINE_TARGET="camtic-pipeline.target"
TARGET_UNIT="camtic-aas.target"

ALL_UNITS=(
  "$VIEWER_UNIT"
  "$TSDB_UNIT"
  "$MCAP_UNIT"
  "$PIPELINE_TARGET"
  "$TARGET_UNIT"
)

if [[ ! -x "$PYTHON" ]]; then
  echo "가상환경이 없습니다: $PYTHON" >&2
  echo "먼저 python -m venv .venv && .venv/bin/pip install -r requirements.txt 를 실행하세요." >&2
  exit 1
fi

if [[ ! -f "$ROOT/.env" ]]; then
  echo ".env 파일이 없습니다: $ROOT/.env" >&2
  echo "프로젝트 루트에 .env 를 만들어 설정(DATA_ROOT 등)한 뒤 다시 실행하세요." >&2
  exit 1
fi

if [[ -f "$USER_UNIT_DIR/$VIEWER_UNIT" ]]; then
  systemctl --user disable --now "$VIEWER_UNIT" 2>/dev/null || true
  rm -f "$USER_UNIT_DIR/$VIEWER_UNIT"
  systemctl --user daemon-reload || true
fi

install_unit() {
  local template="$1"
  local name="$2"
  local tmp
  tmp="$(mktemp)"
  sed -e "s|@ROOT@|$ROOT|g" -e "s|@USER@|$RUN_USER|g" -e "s|@GROUP@|$RUN_GROUP|g" "$template" > "$tmp"
  sudo install -m 644 "$tmp" "$UNIT_DIR/$name"
  rm -f "$tmp"
}

for unit in "${ALL_UNITS[@]}"; do
  install_unit "$ROOT/deploy/${unit}.in" "$unit"
done

if [[ -f "$UNIT_DIR/$LEGACY_PUBLISHER_UNIT" ]]; then
  sudo systemctl disable --now "$LEGACY_PUBLISHER_UNIT" 2>/dev/null || true
  sudo rm -f "$UNIT_DIR/$LEGACY_PUBLISHER_UNIT"
fi

sudo systemctl daemon-reload
for unit in "${ALL_UNITS[@]}"; do
  sudo systemctl reenable "$unit"
done
sudo systemctl start "$TARGET_UNIT"
sudo systemctl --no-pager --full status "${ALL_UNITS[@]}"
