// GPU Tracker -- front-end controller. Pure fetch-based; no build step.

const INTERVAL_MS = Number(document.documentElement.dataset.interval || 30000);

/* ----------------------------- helpers ---------------------------- */
async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    ...opts,
  });
  if (res.status === 204) return null;
  let data = null;
  try { data = await res.json(); } catch (_) {}
  if (!res.ok) throw new Error((data && data.error) || (`Request failed (${res.status})`));
  return data;
}

const $ = (sel) => document.querySelector(sel);
const el = (tag, cls, html) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (html != null) {
    // Append arrays of nodes instead of coercing them to "[object Object]...".
    if (Array.isArray(html)) { for (const child of html) n.appendChild(child); }
    else if (typeof html === "string") { n.textContent = html; }
    else if (typeof Node !== "undefined" && html instanceof Node) { n.appendChild(html); }
    else {
      // Descriptor object -> inline style / attributes (fixes the
      // "[object Object]" that innerHTML would otherwise inject).
      for (const [k, v] of Object.entries(html)) {
        if (k === "style") {
          for (const [sk, sv] of Object.entries(v || {})) n.style[sk] = sv;
        } else if (k.startsWith("width") || k.startsWith("height")) {
          n.style[k] = v;
        } else {
          n.setAttribute(k, v);
        }
      }
    }
  }
  return n;
};
const fmtTime = (iso) => {
  if (!iso) return "—";
  try { return new Date(iso).toLocaleTimeString(); } catch (_) { return iso; }
};
const gib = (mib) => (mib / 1024).toFixed(2);

/* --------------------------- view switching ----------------------- */
function switchView(view) {
  document.querySelectorAll(".tab").forEach((t) =>
    t.classList.toggle("is-active", t.dataset.view === view));
  document.querySelectorAll(".view").forEach((v) =>
    v.classList.toggle("hidden", v.id !== `view-${view}`));
  if (view === "dashboard") loadDashboard();
  if (view === "settings") loadNodesList();
}
document.querySelectorAll(".tab").forEach((t) =>
  t.addEventListener("click", () => switchView(t.dataset.view)));

/* ------------------------- dashboard rendering -------------------- */
function statusPill(node) {
  if (node.status === "ok") return el("span", "pill pill-ok", "Monitoring");
  // Return a real DOM node so head.append() renders it instead of escaping
  // the markup; surface the actual failure reason when available.
  const detail = node.error ? String(node.error).trim() : "";
  return el("span", "pill pill-down", detail || "error");
}

function escapeHtml(s = "") {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function renderStats(summary) {
  const grid = $("#stat-grid");
  grid.innerHTML = "";
  const cards = [
    { value: summary.node_count, label: "Nodes", badge: null },
    { value: summary.gpu_count, label: "GPUs found", badge: null },
    { value: `${summary.busy_gpu_count}/${summary.gpu_count}`, label: "Busy / total", badge: "green" },
    { value: `${gib(summary.free_vram_gib * 1024)} GiB`, label: "Free VRAM", badge: "amber" },
  ];
  for (const c of cards) {
    const card = el("div", "stat-card");
    const val = el("div", "stat-value", String(c.value));
    const lab = el("div", "stat-label", c.label);
    card.append(val, lab);
    if (c.badge === "green") {
      const b = el("span", "stat-badge badge-green", "Active");
      card.appendChild(b);
    } else if (c.badge === "amber") {
      const b = el("span", "stat-badge badge-amber", "Available");
      card.appendChild(b);
    }
    grid.appendChild(card);
  }
}

function renderGpuCard(g) {
  const util = g.utilization_percent || 0;
  const used = g.used_mib || 0;
  const total = g.total_mib || 0;
  const free = Math.max(total - used, 0);
  const memPct = total ? Math.round((used / total) * 100) : 0;

  let sub = `${g.brand || ""} · driver ${g.driver_version || "?"}`.trim();
  if (g.temperature_c) sub += ` · ${g.temperature_c}°C`;

  const card = el("div", "gpu-card");

  const top = el("div", "gpu-top");
  const tbox = el("div");
  tbox.appendChild(el("div", "gpu-title", g.name));
  tbox.appendChild(el("div", "gpu-sub", sub));
  top.append(tbox, el("div", "temp", `#${g.index}`));
  card.appendChild(top);

  // Utilization bar
  const uRow = el("div");
  uRow.appendChild(el("div", "metric-row",
    [el("span", null, "Utilization"), el("span", "val", `${util}%`)]));
  const ubar = el("div", "bar bar-util");
  ubar.appendChild(el("span", "", { width: `${util}%` }));
  uRow.appendChild(ubar);
  card.appendChild(uRow);

  // Memory bar
  const mRow = el("div");
  mRow.appendChild(el("div", "metric-row",
    [el("span", null, "VRAM"), el("span", "val", `${gib(used)} / ${gib(total)} GiB (${memPct}%)`)]));
  const mbar = el("div", "bar bar-mem");
  mbar.appendChild(el("span", "", { width: `${memPct}%` }));
  mRow.appendChild(mbar);
  card.appendChild(mRow);

  // Processes (only if used)
  const procs = g.processes || [];
  if (procs.length > 0) {
    const list = el("ul", "processes");
    for (const p of procs) {
      const li = el("li");
      li.appendChild(el("span", "pid", `PID ${p.pid}`));
      li.appendChild(el("span", "pname", escapeHtml(p.name)));
      const right = el("span", "puser", `${escapeHtml(p.user)} · ${(p.used_mib / 1024).toFixed(2)} GiB`);
      li.appendChild(right);
      list.appendChild(li);
    }
    card.appendChild(list);
  } else {
    card.appendChild(el("div", "empty-note", "No active processes — GPU idle"));
  }
  return card;
}

function renderNode(node) {
  const section = el("section", "node-section");
  const head = el("div", "node-head");
  head.append(
    el("span", "node-name", node.name),
    el("span", "node-ip", `${node.ip || ""} · ${node.gpu_count} GPU${node.gpu_count === 1 ? "" : "s"}`),
    statusPill(node),
  );
  if (node.updated_at) {
    head.appendChild(el("span", "status-pill", `Updated ${fmtTime(node.updated_at)}`));
  }
  section.appendChild(head);

  const grid = el("div", "gpu-grid");
  for (const g of node.gpus || []) grid.appendChild(renderGpuCard(g));
  if (!node.gpus || node.gpus.length === 0) {
    grid.appendChild(el("div", "empty-state",
      node.error || "No data yet — awaiting probe."));
  }
  section.appendChild(grid);
  return section;
}

async function loadDashboard() {
  try {
    const data = await api("/api/status");
    renderStats(data.summary);
    const list = $("#node-list");
    list.innerHTML = "";
    document.getElementById("live-status").textContent =
      data.last_updated ? `Updated ${fmtTime(data.last_updated)}` : "Waiting…";
    if (!data.nodes.length) {
      list.appendChild(el("div", "empty-state", "No nodes configured. Add one in Settings →."));
      return;
    }
    for (const n of data.nodes) list.appendChild(renderNode(n));
  } catch (e) {
    $("#node-list").innerHTML = `<div class="empty-state">${escapeHtml(e.message)}</div>`;
  }
}

/* --------------------------- settings ----------------------------- */
const form = $("#add-node-form");
const testBtn = $("#test-btn");
const msg = $("#form-msg");

function showMsg(text, kind) {
  msg.textContent = text;
  msg.className = `form-msg ${kind === "ok" ? "ok" : kind === "err" ? "err" : ""}`;
}

// Enable Test button once IP + username are present.
for (const input of form.querySelectorAll("input")) {
  input.addEventListener("input", () => {
    const hasIp = !!form.ip.value.trim();
    const hasUser = !!form.username.value.trim();
    testBtn.disabled = !(hasIp && hasUser);
  });
}

form.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const payload = Object.fromEntries(new FormData(form).entries());
  try {
    await api("/api/nodes", { method: "POST", body: JSON.stringify(payload) });
    showMsg("Node added.", "ok");
    form.reset();
    testBtn.disabled = true;
    setTimeout(loadNodesList, 100);
  } catch (e) {
    showMsg(e.message, "err");
  }
});

testBtn.addEventListener("click", async () => {
  const ip = form.ip.value.trim();
  if (!ip || !form.username.value.trim()) return;
  testBtn.disabled = true;
  testBtn.textContent = "Testing…";
  try {
    const node = Object.fromEntries(new FormData(form).entries());
    const result = await api(`/api/probe/${node.id || ip}`, { method: "POST" });
    if (result.status === "ok") {
      showMsg(`Connected · ${result.gpu_count} GPU(s), ${result.busy_gpu_count || 0} busy.`, "ok");
    } else {
      showMsg(`Connection failed: ${result.error || "unknown error"}`, "err");
    }
  } catch (e) {
    showMsg(e.message, "err");
  } finally {
    testBtn.textContent = "Test connection";
    testBtn.disabled = false;
  }
});

async function loadNodesList() {
  const list = $("#nodes-list");
  try {
    const { nodes } = await api("/api/nodes");
    list.innerHTML = "";
    for (const n of nodes) {
      const row = el("li", "node-row");
      const info = el("div", "info");
      info.appendChild(el("div", "title", `${n.name} (${n.ip})`));
      info.appendChild(el("div", "sub", `user: ${n.username}`));
      const del = el("button", "btn btn-danger", "Remove");
      del.addEventListener("click", async () => {
        if (!confirm(`Remove node "${n.name}"?`)) return;
        try {
          await api(`/api/nodes/${encodeURIComponent(n.id)}`, { method: "DELETE" });
          loadNodesList();
        } catch (e) {
          alert(e.message);
        }
      });
      row.append(info, del);
      list.appendChild(row);
    }
    if (!nodes.length) list.appendChild(el("p", "empty-state", "No nodes yet."));
  } catch (e) {
    list.innerHTML = `<p class="empty-state">${escapeHtml(e.message)}</p>`;
  }
}

/* --------------------------- bootstrap ---------------------------- */
$("#refresh-btn").addEventListener("click", loadDashboard);
loadDashboard();
loadNodesList();
setInterval(loadDashboard, INTERVAL_MS);
