#!/usr/bin/env bash
# GPU Tracker -- installer.
# Creates a self-contained venv, installs Flask, deploys the systemd service,
# and starts it so monitoring survives reboots.
set -euo pipefail

INSTALL_DIR="/opt/gpu_tracker_2"
SERVICE_NAME="gpu-tracker.service"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

require_root() {
  if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: installation must be run as root (use sudo)." >&2
    exit 1
  fi
}

command_exists() { command -v "$1" >/dev/null 2>&1; }

echo "== GPU Tracker installer =="

if [ "$#" -eq 1 ] && [ "$1" = "--prefix" ]; then
  INSTALL_DIR="$2"
fi

require_root

# --- dependencies ------------------------------------------------------
for pkg in python3-venv sshpass; do
  if ! dpkg -s "$pkg" >/dev/null 2>&1; then
    echo "[*] Installing system package: $pkg"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -y
    apt-get install -y "$pkg"
  fi
done

if ! command_exists python3; then
  echo "ERROR: python3 is required but not found." >&2
  exit 1
fi

# --- copy project ------------------------------------------------------
echo "[*] Copying files to ${INSTALL_DIR}"
install -d "$INSTALL_DIR"
cp -a "${HERE}/." "$INSTALL_DIR/"

# --- virtual environment ----------------------------------------------
VENV="${INSTALL_DIR}/.venv"
if [ -x "${HERE}/.venv/bin/python" ]; then
  # The source tree ships a .venv; never reuse it. The installer always builds
  # its own so the service is fully self-contained and pinned to requirements.txt.
  rm -rf "$VENV"
fi
echo "[*] Creating virtual environment (installer-managed)"
python3 -m venv "$VENV"
echo "[*] Installing Python dependencies from requirements.txt"
"${VENV}/bin/pip" install --upgrade pip >/dev/null
"${VENV}/bin/pip" install -r "${INSTALL_DIR}/requirements.txt"

# --- systemd service ---------------------------------------------------
echo "[*] Installing systemd service '${SERVICE_NAME}'"
sed "s#/opt/gpu_tracker_2#${INSTALL_DIR}#g" "${INSTALL_DIR}/${SERVICE_NAME}" \
  > "/etc/systemd/system/${SERVICE_NAME}"
systemctl daemon-reload
systemctl enable --now "$SERVICE_NAME"

sleep 2
if systemctl is-active --quiet "$SERVICE_NAME"; then
  echo ""
  echo "Installation complete. Service is running."
  echo "  Status : systemctl status ${SERVICE_NAME}"
  echo "  Logs   : journalctl -u ${SERVICE_NAME} -f"
  echo "  URL    : http://$(hostname -I | awk '{print $1}'):8080"
else
  echo "ERROR: service failed to start. See:" >&2
  journalctl -u "$SERVICE_NAME" -n 40 --no-pager >&2 || true
  exit 1
fi
