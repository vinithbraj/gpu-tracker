#!/usr/bin/env bash
# GPU Tracker -- uninstaller.
# Stops and disables the systemd service and removes installed files.
set -euo pipefail

INSTALL_DIR="/opt/gpu_tracker_2"
SERVICE_NAME="gpu-tracker.service"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

command_exists() { command -v "$1" >/dev/null 2>&1; }

echo "== GPU Tracker uninstaller =="

if [ "$#" -eq 1 ] && [ "$1" = "--prefix" ]; then
  INSTALL_DIR="$2"
fi

require_root() {
  if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: removal must be run as root (use sudo)." >&2
    exit 1
  fi
}

if ! command_exists systemctl; then
  echo "systemctl not found; skipping service management."
else
  SERVICE_PATH="/etc/systemd/system/${SERVICE_NAME}"
  if [ -f "$SERVICE_PATH" ]; then
    echo "[*] Stopping and disabling ${SERVICE_NAME}"
    systemctl stop "$SERVICE_NAME" || true
    systemctl disable "$SERVICE_NAME" || true
    rm -f "$SERVICE_PATH"
    systemctl daemon-reload
  else
    echo "[*] Service unit not present; nothing to remove."
  fi
fi

# Remove the project directory unless it does not exist.
if [ -d "$INSTALL_DIR" ]; then
  echo "[*] Removing installed files from ${INSTALL_DIR}"
  rm -rf "$INSTALL_DIR"
else
  echo "[*] Install directory not found; nothing to remove."
fi

echo ""
echo "Uninstall complete. GPU Tracker has been removed."
