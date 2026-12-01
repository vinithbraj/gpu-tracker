"""GPU Tracker -- Flask web service.

Serves a clean dashboard of GPU utilization across all configured nodes,
exposes a small JSON API for adding/removing nodes, and runs a background
daemon that continuously probes every node read-only via sshpass + nvidia-smi.

State (the list of monitored nodes) is persisted to ``config/nodes.json`` so
the service resumes monitoring automatically after a restart / reboot.
"""

from __future__ import annotations

import json
import os
import threading

import gpuprobe

# ---------------------------------------------------------------------------
# Configuration / persistent state
# ---------------------------------------------------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.environ.get(
    "GPU_TRACKER_WORKSPACE", os.path.join(BASE_DIR, "config")
)
NODES_FILE = os.path.join(CONFIG_DIR, "nodes.json")
DEFAULT_PASSWORD_ENV = os.environ.get("GPU_TRACKER_DEFAULT_PASSWORD", "")

_lock = threading.RLock()


def _atomic_write(path, text):
    """Write *text* to *path* atomically (temp file + rename)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_nodes():
    """Load the list of configured nodes from disk."""
    if not os.path.exists(NODES_FILE):
        return []
    try:
        with open(NODES_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (ValueError, OSError):
        return []

    raw = data.get("nodes", []) if isinstance(data, dict) else data
    cleaned, seen = [], set()
    for n in raw:
        nid = str(n.get("id") or n.get("ip")).strip()
        if not nid or nid in seen:
            continue
        seen.add(nid)
        cleaned.append({
            "id": nid,
            "name": str(n.get("name", nid)),
            "ip": str(n.get("ip", "")),
            "username": str(n.get("username", "")),
            # Password is used only at probe time; never returned to the UI.
            "password": str(n.get("password", "")),
        })
    return cleaned


def save_nodes(nodes):
    """Persist nodes atomically and idempotently."""
    payload = {"version": 1, "nodes": nodes}
    _atomic_write(NODES_FILE, json.dumps(payload, indent=2) + "\n")


# ---------------------------------------------------------------------------
# Flask application
# ---------------------------------------------------------------------------

from flask import Flask, abort, jsonify, render_template, request

app = Flask(__name__, static_folder="static", template_folder="templates")
app.config["JSON_SORT_KEYS"] = False

# Background probe daemon lifecycle.
_daemon = None
_auto_probe = os.environ.get("GPU_TRACKER_AUTO_PROBE", "1").lower() != "0"
_interval = int(
    os.environ.get(
        "GPU_TRACKER_INTERVAL", gpuprobe.PROBE_INTERVAL_SECONDS
    )
)


def _ensure_daemon():
    global _daemon
    if not _auto_probe:
        return None
    if _daemon is not None and _daemon.is_alive():
        return _daemon
    _daemon = gpuprobe.ProbeDaemon(load_nodes, save_nodes, interval=_interval)
    _daemon.start()
    return _daemon


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/status")
def api_status():
    """Return the current dashboard snapshot."""
    with _lock:
        d = _ensure_daemon()
        nodes = load_nodes()
        return jsonify(gpuprobe.snapshot(nodes, d.cache, d.last_updated))


@app.route("/api/probe/<node_id>", methods=["POST"])
def api_probe(node_id):
    """Force an immediate read-only probe of a single node."""
    with _lock:
        d = _ensure_daemon()
        nodes = load_nodes()
        target = next((n for n in nodes if str(n["id"]) == node_id), None)
        if target is None:
            abort(404, description="Unknown node.")
        result = gpuprobe.probe_node(target)
        if d is not None:
            d.cache[node_id] = result
        return jsonify(result)


@app.route("/api/nodes", methods=["GET"])
def api_nodes_list():
    """List configured nodes (passwords stripped)."""
    with _lock:
        nodes = load_nodes()
    return jsonify({"nodes": [
        {"id": n["id"], "name": n["name"], "ip": n["ip"],
         "username": n["username"]}
        for n in nodes
    ]})


@app.route("/api/nodes", methods=["POST"])
def api_add_node():
    """Add or update a monitored node."""
    data = request.get_json(silent=True) or {}
    ip = str(data.get("ip", "")).strip()
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", "")).strip()
    name = str(data.get("name", ip)).strip()
    if not ip or not username:
        abort(400, description="IP address and username are required.")

    node_id = str(data.get("id") or ip).strip()
    with _lock:
        nodes = load_nodes()
        existing = next((n for n in nodes if str(n["id"]) == node_id), None)
        new_node = {
            "id": node_id,
            "name": name,
            "ip": ip,
            "username": username,
            "password": password or DEFAULT_PASSWORD_ENV,
        }
        if existing is not None:
            nodes[nodes.index(existing)] = new_node
        else:
            nodes.append(new_node)
        save_nodes(nodes)
    return jsonify({"ok": True, "node": new_node}), 201


@app.route("/api/nodes/<node_id>", methods=["DELETE"])
def api_delete_node(node_id):
    """Remove a monitored node."""
    with _lock:
        nodes = load_nodes()
        kept = [n for n in nodes if str(n["id"]) != node_id]
        if len(kept) == len(nodes):
            abort(404, description="Node not found.")
        save_nodes(kept)
    return jsonify({"ok": True})


@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    port = int(os.environ.get("GPU_TRACKER_PORT", os.environ.get("PORT", "8080")))
    host = os.environ.get("GPU_TRACKER_HOST", "0.0.0.0")
    # Kick off probing immediately so the dashboard isn't empty on first load.
    _ensure_daemon()
    app.run(host=host, port=port, threaded=True)
