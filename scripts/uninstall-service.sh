#!/usr/bin/env bash
set -euo pipefail

UNIT_DIR="/etc/systemd/system"
USER_UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
VIEWER_UNIT="camtic-aas-backend-viewer.service"
PUBLISHER_UNIT="camtic-aas-publisher.service"
TSDB_UNIT="camtic-tsdb-worker.service"
MCAP_UNIT="camtic-mcap-recorder.service"
PIPELINE_TARGET="camtic-pipeline.target"
TARGET_UNIT="camtic-aas.target"

ALL_UNITS=(
  "$TARGET_UNIT"
  "$PIPELINE_TARGET"
  "$VIEWER_UNIT"
  "$MCAP_UNIT"
  "$TSDB_UNIT"
  "$PUBLISHER_UNIT"
)

if [[ -f "$USER_UNIT_DIR/$VIEWER_UNIT" ]]; then
  systemctl --user disable --now "$VIEWER_UNIT" 2>/dev/null || true
  rm -f "$USER_UNIT_DIR/$VIEWER_UNIT"
  systemctl --user daemon-reload || true
fi

sudo systemctl disable --now "${ALL_UNITS[@]}" 2>/dev/null || true
for unit in "${ALL_UNITS[@]}"; do
  sudo rm -f "$UNIT_DIR/$unit"
done
sudo systemctl daemon-reload
echo "removed ${ALL_UNITS[*]}"
