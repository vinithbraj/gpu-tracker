"""Read-only GPU probing engine for GPU Tracker.

For each configured node this module:
  1. Connects over SSH using sshpass (username + password).
  2. Runs ``nvidia-smi`` (with sudo) to enumerate every GPU.
  3. Reports per-GPU make/model, driver, total/used/free VRAM, utilization,
     temperature and which processes/users own the GPU.

Everything is strictly read-only -- no compute or power commands are used.
The sudo elevation only re-runs ``nvidia-smi`` in CSV mode and reads
``/proc/<pid>/status`` to recover the owning user name, both of which root
alone is allowed to see.

Remote command design
---------------------
The whole remote program is passed to ssh as a single argument so nothing is
expanded by the *local* shell. To avoid quote-nesting fragility, the privileged
portion is base64-encoded once (it contains no per-node values) and decoded at
runtime inside the remote shell via ``sh -c "$(echo B64 | base64 -d)"``. The
node password is kept separate: also base64-encoded and fed to ``sudo -S`` on
stdin so it never appears in plaintext on the remote process list.

The decoded script emits three sections separated by markers:
  * gpu rows   : index,name,driver_version,memory.total,memory.used,
                 utilization.gpu,temperature.gpu,uuid
  * PROC_MARKER
  * compute-apps rows: pid,name,used_memory,gpu_uuid
  * OWNER_MARKER
  * owner rows : pid|username   (derived from /proc under sudo)
"""

from __future__ import annotations

import base64
import re
import subprocess
import threading
from datetime import datetime, timezone

# Marker separating the two nvidia-smi outputs on the shared stdout stream.
PROC_MARKER = "GPU_TRACKER_PROC_MARKER"
OWNER_MARKER = "GPU_TRACKER_OWNER_MARKER"
NOT_FOUND_TAG = "NVIDIA_SMI_NOT_FOUND"

# Number of seconds between automatic background probes.
PROBE_INTERVAL_SECONDS = 30

# Field identifiers for this driver's modern dotted nvidia-smi schema.
_gpu_query = ("index,name,driver_version,memory.total,memory.used,"
              "utilization.gpu,temperature.gpu,uuid")
_proc_query = "pid,name,used_memory,gpu_uuid"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _to_mib(text):
    """Convert an nvidia-smi memory string (e.g. '8192 MiB', '80 GB') to MB."""
    if text is None:
        return 0
    s = str(text).strip()
    m = re.match(r"^([0-9]*\.?[0-9]+)\s*([A-Za-z]*)", s)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).upper()
    if unit.startswith("T"):
        return int(round(val * 1024 * 1024))
    if unit.startswith("G"):
        return int(round(val * 1024))
    if unit.startswith("K"):
        return int(round(val / 1024))
    # MiB, GiB, B, KB, MB or a bare number are all treated as ~MB granularity.
    return int(round(val))


def _clean_int(text):
    s = str(text).strip()
    digits = re.sub(r"\D", "", s)
    return int(digits) if digits else 0


def build_remote_command(password_b64):
    """Return the bash program executed on the remote node.

    The password is base64-encoded and decoded remotely so it never appears in
    plaintext inside the SSH command line (which would leak into process lists).
    The inner privileged script is base64-encoded first, so any literal ``%s``
    it contains stays opaque -- the outer wrapper below uses simple string
    concatenation only and is therefore free of format-placeholder conflicts.
    """
    inner = f'''export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH
if command -v nvidia-smi >/dev/null 2>&1; then
    NVSMI=$(command -v nvidia-smi)
else
    echo {NOT_FOUND_TAG}
    exit 0
fi

# Section 1: GPU rows (uuid appended for per-GPU process association).
"$NVSMI" --query-gpu={_gpu_query} --format=csv,noheader,nounits
echo {PROC_MARKER}

# Section 2: compute-app rows (read-only): pid,name,used_memory,gpu_uuid.
"$NVSMI" --query-compute-apps={_proc_query} --format=csv,noheader,nounits
echo {OWNER_MARKER}

# Section 3: process owners, derived under sudo so UID -> name is visible.
for pid in $($NVSMI --query-compute-apps=pid --format=csv,noheader,nounits 2>/dev/null); do
    [ -z "$pid" ] && continue
    if [ -r "/proc/$pid/status" ]; then
        uid=$(awk '/^Uid:/ {{print $2}}' "/proc/$pid/status")
        user=$(getent passwd "$uid" 2>/dev/null | cut -d: -f1)
        if [ -z "$user" ]; then user="uid:$uid"; fi
        printf '%s|%s\\n' "$pid" "$user"
    else
        printf '%s|<hidden>\\n' "$pid"
    fi
done
'''
    inner_b64 = base64.b64encode(inner.encode()).decode()
    return ('P=$(echo ' + password_b64 + ' | base64 -d); '
            'printf "%s\\n" "$P" | '
            "sudo -S -p '' sh -c \"$(echo " + inner_b64 + " | base64 -d)\"")


def probe_node(node, timeout=25):
    """Probe a single node dict {'id','name','ip','username','password'}."""
    node_id = node.get("id", "?")
    ip = node.get("ip", "")
    user = node.get("username", "")
    password = node.get("password", "")

    result = {
        "id": node_id,
        "name": node.get("name", node_id),
        "ip": ip,
        "status": "unknown",
        "updated_at": None,
        "error": None,
        "gpu_count": 0,
        "gpus": [],
    }

    if not password:
        result["status"] = "error"
        result["error"] = "No password configured for this node."
        return result

    b64pw = base64.b64encode(password.encode()).decode()
    remote = build_remote_command(b64pw)

    ssh_cmd = [
        "sshpass", "-p", password, "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=12",
        "-o", "NumberOfPasswordPrompts=1",
        "%s@%s" % (user, ip),
        remote,
    ]

    try:
        proc = subprocess.run(
            ssh_cmd, capture_output=True, text=True, timeout=timeout,
        )
    except FileNotFoundError as exc:
        result["status"] = "error"
        result["error"] = "sshpass is not installed on the server (%s)." % exc
        return result
    except subprocess.TimeoutExpired:
        result["status"] = "error"
        result["error"] = "Probe timed out after %ss (host unreachable?)." % timeout
        return result

    out = proc.stdout or ""
    err = (proc.stderr or "").strip()

    # nvidia-smi could not be located even under sudo.
    if NOT_FOUND_TAG in out:
        result["status"] = "error"
        result["error"] = "nvidia-smi not found on remote host."
        return result

    # Authentication failures.
    if ("Permission denied" in out or "Auth fail" in out
            or "password authent" in out.lower()):
        result["status"] = "error"
        result["error"] = "Authentication failed (bad username/password)."
        return result

    # Connection level failure (remote command produced no usable output).
    if proc.returncode != 0 and not out.strip():
        detail = err or out.strip()
        if any(k in out for k in ("Could not resolve", "Name or service",
                                  "Network is unreachable", "Connection refused")):
            result["status"] = "error"
            result["error"] = "Host unreachable."
        elif "command not found" in out.lower():
            result["status"] = "error"
            result["error"] = "nvidia-smi not found on host."
        else:
            result["status"] = "error"
            result["error"] = detail or "Remote command failed."
        return result

    if not out.strip():
        result["status"] = "error"
        result["error"] = "No data returned from host."
        return result

    # Split into the three sections using the embedded markers.
    gpu_part, _, rest = out.partition(PROC_MARKER)
    owner_part = rest.split(OWNER_MARKER, 1)[1] if OWNER_MARKER in rest else ""
    gpus = _parse_gpus(gpu_part)
    procs_raw = _split_lines(rest.split(OWNER_MARKER, 1)[0])
    owners = {}
    for line in _split_lines(owner_part):
        if "|" in line:
            pid, user = line.split("|", 1)
            owners[pid.strip()] = user.strip()

    # Associate each compute-app with its GPU via the shared UUID.
    uuid_to_gpu = {g["uuid"]: g for g in gpus}
    for row in procs_raw:
        cols = [c.strip() for c in row.split(",")]
        if len(cols) < 4:
            continue
        pid, name, used_mib, uuid = cols[0], cols[1], cols[2], cols[3]
        entry = {
            "pid": pid,
            "name": name,
            "user": owners.get(pid, "<hidden>"),
            "used_mib": _to_mib(used_mib),
        }
        gpu = uuid_to_gpu.get(uuid)
        if gpu is not None:
            gpu["processes"].append(entry)
        else:
            result.setdefault("_orphan_processes", []).append(entry)

    for gpu in gpus:
        free = max(gpu["total_mib"] - gpu["used_mib"], 0)
        gpu["free_mib"] = free
        gpu.pop("uuid", None)

    result["gpus"] = gpus
    result["gpu_count"] = len(gpus)
    result["updated_at"] = _now()
    busy = sum(1 for g in gpus if any(p["pid"] != "-" for p in g["processes"]))
    result["busy_gpu_count"] = busy
    result["status"] = "ok"
    return result


def _split_lines(text):
    """Return non-empty, stripped lines from a block of CSV/pipe text."""
    return [ln.strip() for ln in str(text).splitlines() if ln.strip()]


def _parse_gpus(text):
    gpus = []
    for line in _split_lines(text):
        cols = [c.strip() for c in line.split(",")]
        if len(cols) < 8:
            continue
        total = _to_mib(cols[3])
        used = _to_mib(cols[4])
        gpus.append({
            "index": int(re.sub(r"\D", "", cols[0]) or 0),
            "name": cols[1],
            "brand": "NVIDIA",
            "driver_version": cols[2],
            "total_mib": total,
            "used_mib": min(used, total),
            "utilization_percent": _clean_int(cols[5]),
            "memory_used_mib": _to_mib(cols[4]),
            "temperature_c": _clean_int(cols[6]),
            "uuid": cols[7],
            "processes": [],
        })
    return gpus


class ProbeDaemon(threading.Thread):
    """Background thread that refreshes the node cache on an interval."""

    def __init__(self, load_nodes, save_nodes, interval=PROBE_INTERVAL_SECONDS):
        super().__init__(daemon=True)
        self._load_nodes = load_nodes
        self._save_nodes = save_nodes
        self._interval = interval
        self.cache = {}          # node_id -> latest probe result
        self.last_updated = None
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            try:
                nodes = self._load_nodes()
                for n in nodes:
                    try:
                        self.cache[n["id"]] = probe_node(n)
                    except Exception as exc:  # never let one node kill the loop
                        self.cache[n["id"]] = {
                            "id": n.get("id"),
                            "name": n.get("name", n.get("id")),
                            "status": "error",
                            "updated_at": _now(),
                            "error": str(exc),
                            "gpus": [],
                            "gpu_count": 0,
                        }
                self.last_updated = _now()
                if self._save_nodes is not None:
                    try:
                        self._save_nodes(nodes)
                    except Exception:
                        pass
            except Exception:
                pass
            self._stop.wait(self._interval)


def snapshot(nodes=None, cache=None, last_updated=None):
    """Build a JSON-serializable dashboard summary from cache + raw nodes."""
    cache = cache or {}
    out_nodes = []
    total_gpus = 0
    busy_gpus = 0
    free_mib_total = 0

    for n in (nodes or []):
        data = cache.get(n["id"])
        if data is None:
            data = {"id": n["id"], "name": n.get("name", n["id"]),
                    "ip": n.get("ip"), "status": "unknown", "updated_at": None,
                    "error": None, "gpu_count": 0, "gpus": []}
        gpus = data.get("gpus", [])
        total_gpus += len(gpus)
        busy_gpus += sum(1 for g in gpus if any(p["pid"] != "-" for p in g["processes"]))
        free_mib_total += sum(max(g.get("total_mib", 0) - g.get("used_mib", 0), 0)
                              for g in gpus)
        out_nodes.append({
            "id": data["id"],
            "name": data.get("name", n.get("name", n["id"])),
            "ip": data.get("ip", n.get("ip")),
            "status": data.get("status", "unknown"),
            "error": data.get("error"),
            "updated_at": data.get("updated_at"),
            "gpu_count": data.get("gpu_count", len(gpus)),
            "busy_gpu_count": data.get("busy_gpu_count", 0),
            "gpus": gpus,
        })

    return {
        "nodes": out_nodes,
        "last_updated": last_updated,
        "summary": {
            "node_count": len(out_nodes),
            "gpu_count": total_gpus,
            "busy_gpu_count": busy_gpus,
            "free_vram_gib": round(free_mib_total / 1024.0, 2),
        },
    }
