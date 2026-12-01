# GPU Tracker

A self-contained web service that continuously probes a fleet of machines
**read-only**, enumerates their NVIDIA GPUs via `nvidia-smi`, and exposes a
clean Apple-inspired dashboard showing VRAM utilization, processes, and process
owners per GPU.

## What it does

- Probes each configured **node** over SSH using `sshpass` (username + password).
- Runs `nvidia-smi` on the remote host to list every GPU with:
  - make / model (`product_brand`, `name`)
  - driver version
  - total / used / free VRAM
  - GPU utilization %
  - temperature
  - running processes and the **user** that owns each process (via a read-only
    privileged `nvidia-smi --query-compute-apps` call)
- Groups all results per node into an easy-to-read dashboard.
- Continuously refreshes in the background (every 30 s) so data stays live.
- Persists the list of nodes to `config/nodes.json`, so monitoring resumes after
  a restart or reboot.

Everything is strictly **read-only** — no compute or power commands are sent.

## Architecture

| File | Purpose |
|------|---------|
| `app.py` | Flask web service, JSON API, state persistence, probe daemon wiring |
| `gpuprobe.py` | Read-only SSH + `nvidia-smi` probing engine and background daemon |
| `templates/index.html` | Single-page app shell (Dashboard + Settings tabs) |
| `static/css/style.css` | Apple-inspired styling |
| `static/js/app.js` | Front-end controller (fetch-based, no build step) |
| `config/nodes.json` | Persistent list of monitored nodes |
| `gpu-tracker.service` | systemd unit (installed as `gpu-tracker.service`) |
| `install.sh` / `uninstall.sh` | Install/uninstall scripts |
| `requirements.txt` | Single dependency: Flask |

## Requirements

- Ubuntu/Debian with Python 3.10+
- `sshpass`, `systemd`, and network access to the target nodes' SSH ports

## Quick start (development)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# Optionally skip live probing during local testing:
GPU_TRACKER_AUTO_PROBE=0 GPU_TRACKER_PORT=8080 .venv/bin/python app.py
```

Then open http://localhost:8080.

> Node credentials are read **only** at probe time and never returned to the UI.

## Install as a service (reboot-safe)

The installer creates a self-contained virtual environment, installs Flask, and
deploys a systemd unit that restarts on boot:

```bash
sudo ./install.sh
```

To use a different installation directory:

```bash
sudo ./install.sh --prefix /opt/my-service
```

After installation:

```bash
systemctl status gpu-tracker.service      # health
journalctl -u gpu-tracker.service -f       # live logs
```

## Uninstall

```bash
sudo ./uninstall.sh
```

This stops/disables the service and removes all installed files (including the
virtual environment). Pass `--prefix` if you changed the install location.

## Configuration

Environment variables (read by `app.py`, overridable in the systemd unit):

| Variable | Default | Meaning |
|----------|---------|---------|
| `GPU_TRACKER_WORKSPACE` | `<project>/config` | Directory holding `nodes.json` |
| `GPU_TRACKER_PORT` | `8080` | HTTP port |
| `GPU_TRACKER_HOST` | `0.0.0.0` | Bind address |
| `GPU_TRACKER_INTERVAL` | `30` | Seconds between background probes |
| `GPU_TRACKER_AUTO_PROBE` | `1` | Set to `0` to disable probing |
| `GPU_TRACKER_DEFAULT_PASSWORD` | *(empty)* | Fallback password for nodes missing one |

## API

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/status` | Full dashboard snapshot (summary + per-node GPUs) |
| POST | `/api/probe/<node_id>` | Force an immediate read-only probe of one node |
| GET | `/api/nodes` | List configured nodes (passwords stripped) |
| POST | `/api/nodes` | Add/update a node: `{name, ip, username, password}` |
| DELETE | `/api/nodes/<node_id>` | Remove a node |
| GET | `/healthz` | Liveness check |
