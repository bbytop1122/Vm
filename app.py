#!/usr/bin/env python3
"""
Prized Dev VM Manager.

A small Flask dashboard on top of the Prized Dev HTTP API:
  control plane  https://api.prized.dev/api/v1   (boxes, billing, port shares)
  edge           $EDGE/v1/box/{box}/             (commands)

Set PRIZED_API_KEY in the environment before running.
"""
from collections import deque
import json
import os
import re
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from flask import Flask, Response, jsonify, render_template_string, request

app = Flask(__name__)

# --- Prized Dev configuration (https://prized.dev/docs/api) ---
PRIZED_API_KEY = os.environ.get(
    "PRIZED_API_KEY",
    "dcp_eebe97a7e6921ff2939d40db5953f0c9995699c8e6063e56",
).strip()
PRIZED_API_BASE = os.environ.get("PRIZED_API_BASE", "https://api.prized.dev/api/v1").rstrip("/")
PRIZED_EDGE_FALLBACK = os.environ.get("PRIZED_EDGE", "https://term.prized.dev").rstrip("/")

HTTP_TIMEOUT_SEC = float(os.environ.get("HTTP_TIMEOUT_SEC", "20"))
EXEC_TIMEOUT_SEC = float(os.environ.get("EXEC_TIMEOUT_SEC", "120"))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE_PATH = os.environ.get("DEBUG_LOG_FILE", os.path.join(BASE_DIR, "app_debug.log"))
BOOKMARKS_FILE_PATH = os.environ.get("PRIZED_BOOKMARKS_FILE", os.path.join(BASE_DIR, "prized_vms.json"))

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

# --- In-memory ring buffer + file logger ---
DEBUG_LOGS = deque(maxlen=500)
DEBUG_LOGS_LOCK = threading.Lock()


def add_log(level: str, source: str, message: str, detail: str = "") -> None:
    entry = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "level": level.upper(),
        "source": source,
        "message": message,
        "detail": detail,
    }
    with DEBUG_LOGS_LOCK:
        DEBUG_LOGS.appendleft(entry)
        try:
            with open(LOG_FILE_PATH, "a", encoding="utf-8") as fh:
                fh.write(f"[{entry['time']}] [{entry['level']}] {source}: {message}\n")
                if detail:
                    fh.write(detail.rstrip() + "\n---\n")
        except OSError:
            pass
    print(f"[{entry['time']}] [{entry['level']}] {source}: {message}", flush=True)


# --- Bookmarked boxes (fallback when the API is unavailable) ---
BOOKMARKS_LOCK = threading.Lock()


def load_bookmarks() -> list[dict]:
    with BOOKMARKS_LOCK:
        if not os.path.exists(BOOKMARKS_FILE_PATH):
            return []
        try:
            with open(BOOKMARKS_FILE_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, list) else []
        except Exception as exc:
            add_log("ERROR", "bookmarks", f"Failed to read {BOOKMARKS_FILE_PATH}: {exc}", traceback.format_exc())
            return []


def save_bookmark(vm_id: str, name: str = "") -> list[dict]:
    vm_id = vm_id.strip()
    name = (name or vm_id).strip()
    with BOOKMARKS_LOCK:
        items = []
        if os.path.exists(BOOKMARKS_FILE_PATH):
            try:
                with open(BOOKMARKS_FILE_PATH, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, list):
                    items = raw
            except Exception:
                items = []
        items = [x for x in items if x.get("id") != vm_id]
        items.append({"id": vm_id, "name": name, "status": "saved", "details": "Saved bookmark"})
        with open(BOOKMARKS_FILE_PATH, "w", encoding="utf-8") as fh:
            json.dump(items, fh, indent=2)
        return items


# --- Cloudflare quick-tunnel helpers ---
# Tunnels run as detached cloudflared processes on the box itself; the pid/log
# files under ~/.cloudflared-logs on the box are the source of truth so state
# survives app restarts (and restarts of this Flask app on Railway).
TUNNEL_DIR_EXPR = '"$HOME/.cloudflared-logs"'
CLOUDFLARED_BIN = os.environ.get("CLOUDFLARED_BIN", "cloudflared").strip() or "cloudflared"
TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
TUNNEL_WAIT_SEC = int(os.environ.get("TUNNEL_WAIT_SEC", "30"))

# --- Edge URL cache ---
EDGE_LOCK = threading.Lock()
EDGE_CACHE = {"url": PRIZED_EDGE_FALLBACK, "fetched_at": 0.0}


class PrizedAPIError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        super().__init__(message or f"HTTP {status} {code}")


def _error_from_body(status: int, raw: str) -> PrizedAPIError:
    code, message = "http_error", ""
    try:
        parsed = json.loads(raw)
        err = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(err, dict):
            code = err.get("code") or code
            message = err.get("message") or err.get("detail") or ""
        elif isinstance(err, str):
            code = err
        if not message and isinstance(parsed, dict):
            message = parsed.get("message") or ""
    except Exception:
        message = raw.strip()[:200]
    return PrizedAPIError(status, code, f"HTTP {status} {code}: {message}".strip(": "))


def _http(method: str, url: str, body: dict | None = None, timeout: float | None = None):
    if not PRIZED_API_KEY:
        raise PrizedAPIError(0, "missing_api_key", "PRIZED_API_KEY is not set in the environment")
    headers = {
        "Authorization": f"Bearer {PRIZED_API_KEY}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout or HTTP_TIMEOUT_SEC) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            ms = int((time.monotonic() - t0) * 1000)
            add_log("INFO", "http", f"{method} {url} -> {resp.status} ({ms}ms)", raw[:800])
            if not raw:
                return {}
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {"raw": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        ms = int((time.monotonic() - t0) * 1000)
        err = _error_from_body(exc.code, raw)
        add_log("ERROR", "http", f"{method} {url} -> {exc.code} ({ms}ms) {err.code}", raw[:1200])
        raise err from exc
    except urllib.error.URLError as exc:
        add_log("ERROR", "http", f"{method} {url} FAILED: {exc.reason}", traceback.format_exc())
        raise PrizedAPIError(0, "connection_failed", f"Cannot reach {url}: {exc.reason}") from exc
    except Exception as exc:
        add_log("ERROR", "http", f"{method} {url} FAILED: {exc}", traceback.format_exc())
        raise PrizedAPIError(0, "request_failed", str(exc)) from exc


def api(method: str, path: str, body: dict | None = None):
    """Control-plane call, path relative to /api/v1."""
    return _http(method, f"{PRIZED_API_BASE}{path}", body)


def edge_url() -> str:
    with EDGE_LOCK:
        fresh = time.monotonic() - EDGE_CACHE["fetched_at"] < 600
        if fresh and EDGE_CACHE["url"]:
            return EDGE_CACHE["url"]
    try:
        me = api("GET", "/me")
        url = ((me.get("edge") or {}).get("url") or "").rstrip("/") if isinstance(me, dict) else ""
        if url:
            with EDGE_LOCK:
                EDGE_CACHE["url"] = url
                EDGE_CACHE["fetched_at"] = time.monotonic()
            return url
    except Exception as exc:
        add_log("WARN", "edge", f"Could not read edge.url from /me: {exc}")
    with EDGE_LOCK:
        EDGE_CACHE["fetched_at"] = time.monotonic()
        return EDGE_CACHE["url"] or PRIZED_EDGE_FALLBACK


def edge(method: str, box: str, path: str, body: dict | None = None, timeout: float | None = None):
    """Edge call, path relative to /v1/box/{box}/."""
    return _http(method, f"{edge_url()}/v1/box/{urllib.parse.quote(box, safe='')}{path}", body, timeout)


def list_boxes() -> list[dict]:
    payload = api("GET", "/boxes?live=1")
    boxes = payload.get("boxes") if isinstance(payload, dict) else None
    if not isinstance(boxes, list):
        boxes = payload if isinstance(payload, list) else []
    return [b for b in boxes if isinstance(b, dict)]


BOXES_CACHE_LOCK = threading.Lock()
BOXES_CACHE = {"boxes": [], "fetched_at": 0.0}


def cached_boxes(max_age: float = 5.0) -> list[dict]:
    with BOXES_CACHE_LOCK:
        if time.monotonic() - BOXES_CACHE["fetched_at"] < max_age and BOXES_CACHE["boxes"]:
            return list(BOXES_CACHE["boxes"])
    boxes = list_boxes()
    with BOXES_CACHE_LOCK:
        BOXES_CACHE["boxes"] = boxes
        BOXES_CACHE["fetched_at"] = time.monotonic()
    return boxes


def resolve_box_id(ref: str) -> str:
    """Accept a box uuid or its hostname/name, return the uuid."""
    ref = (ref or "").strip()
    if not ref:
        raise PrizedAPIError(400, "bad_request", "A box id or hostname is required")
    if UUID_RE.match(ref):
        return ref
    for box in cached_boxes():
        if ref in {box.get("id"), box.get("hostname"), box.get("name")}:
            return str(box.get("id") or ref)
    # Unknown name: let the API answer with its own not_found error.
    return ref


def format_details(box: dict) -> str:
    parts = [
        box.get("tier"),
        box.get("kind"),
        box.get("instanceType"),
        box.get("region"),
        box.get("boxIp"),
        f"{box['diskGb']}GB disk" if box.get("diskGb") else "",
    ]
    return " · ".join(str(p) for p in parts if p) or "—"


def normalize_box(box: dict) -> dict:
    box_id = str(box.get("id") or "")
    observed = box.get("observedState") or box.get("state") or "unknown"
    desired = box.get("desiredState")
    display_name = box.get("hostname") or box.get("name") or box_id
    status = observed
    if desired and desired != observed:
        status = f"{observed} → {desired}"
    return {
        "id": box_id,
        "name": display_name,
        "status": status,
        "observed_state": observed,
        "desired_state": desired,
        "tier": box.get("tier"),
        "region": box.get("region"),
        "kind": box.get("kind"),
        "box_ip": box.get("boxIp"),
        "paused_at": box.get("pauseAt"),
        "running_since": box.get("runningSince"),
        "details": format_details(box),
    }


def billing_summary(me: dict) -> dict:
    billing = (me or {}).get("billing") or {}
    balance = billing.get("balanceMicros")
    return {
        "balance_usd": round(balance / 1_000_000, 2) if isinstance(balance, (int, float)) else None,
        "runway_hours": billing.get("runwayHours"),
        "trial": billing.get("trial"),
        "billing_url": billing.get("billingUrl"),
    }


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Prized Dev VM Manager</title>
  <style>
    :root {
      --bg: #0f172a; --card: #1e293b; --border: #334155; --text: #f8fafc;
      --muted: #94a3b8; --green: #22c55e; --red: #ef4444; --blue: #3b82f6;
      --amber: #f59e0b; --cyan: #06b6d4; --slate: #475569;
    }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    body { margin: 0; background: var(--bg); color: var(--text); display: flex; justify-content: center; padding: 36px 16px; }
    .container { width: 100%; max-width: 1150px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 22px; margin-bottom: 20px; }
    .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; gap: 12px; flex-wrap: wrap; }
    h1 { margin: 0; font-size: 1.35rem; }
    h2 { margin: 0; font-size: 1.05rem; }
    .nav-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    .badge { display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 0.74rem; font-weight: 600; text-transform: uppercase; background: #334155; color: var(--muted); }
    .badge.running { background: rgba(34,197,94,0.15); color: var(--green); border: 1px solid rgba(34,197,94,0.4); }
    .badge.stopped { background: rgba(239,68,68,0.15); color: var(--red); border: 1px solid rgba(239,68,68,0.4); }
    .badge.pending { background: rgba(245,158,11,0.15); color: var(--amber); border: 1px solid rgba(245,158,11,0.4); }
    .badge.prized { background: rgba(6,182,212,0.15); color: #22d3ee; border: 1px solid rgba(6,182,212,0.4); }
    .row-input { display: flex; gap: 10px; margin-bottom: 14px; flex-wrap: wrap; }
    input { padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--bg); color: var(--text); font-size: 0.92rem; flex: 1; min-width: 190px; }
    input.port-input { flex: 0 0 130px; min-width: 110px; }
    button, a.btn-link { padding: 8px 13px; border: none; border-radius: 8px; font-weight: 600; font-size: 0.84rem; cursor: pointer; transition: opacity 0.15s; text-decoration: none; display: inline-flex; align-items: center; }
    button:hover, a.btn-link:hover { opacity: 0.9; }
    button:disabled { opacity: 0.5; cursor: not-allowed; }
    .btn-start { background: var(--green); color: #052e16; }
    .btn-stop { background: var(--red); color: #fff; }
    .btn-status { background: var(--blue); color: #fff; }
    .btn-term { background: var(--amber); color: #1c1917; }
    .btn-tunnel { background: var(--cyan); color: #083344; }
    .btn-ghost { background: var(--slate); color: #fff; }
    .table-wrap { overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
    th, td { text-align: left; padding: 11px 10px; border-bottom: 1px solid var(--border); }
    th { color: var(--muted); font-weight: 600; font-size: 0.8rem; text-transform: uppercase; }
    tr:last-child td { border-bottom: none; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.84rem; }
    .cell-actions { display: flex; gap: 6px; flex-wrap: wrap; }
    pre { background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 14px; overflow-x: auto; font-size: 0.84rem; color: #e2e8f0; margin: 0; white-space: pre-wrap; word-break: break-word; max-height: 280px; }
    .meta { font-size: 0.8rem; color: var(--muted); }
    .warn { color: #fbbf24; font-size: 0.82rem; margin-top: 8px; }
    .warn div { margin-bottom: 4px; }
    .err { color: var(--red); }
    #tunnelCard { display: none; border-color: rgba(6,182,212,0.55); }
    .tunnel-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 6px; }
    .tunnel-row:last-child { margin-bottom: 0; }
    .tunnel-link { color: #22d3ee; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.84rem; text-decoration: none; border-bottom: 1px dashed rgba(34,211,238,0.5); word-break: break-all; }
    .tunnel-link:hover { color: #67e8f9; border-bottom-color: #67e8f9; }
    .tunnel-open { background: var(--cyan); color: #083344; padding: 4px 9px; border-radius: 6px; font-size: 0.76rem; font-weight: 700; text-decoration: none; }
    .tunnel-open:hover { opacity: 0.9; }
    .tunnel-state { color: var(--muted); font-size: 0.78rem; }
    #tunnelStatusBox { max-height: 220px; }
    #terminalCard { display: none; border-color: rgba(245,158,11,0.5); }
    .term-screen { background: #020617; border: 1px solid #1e293b; border-radius: 8px; padding: 14px; height: 300px; overflow-y: auto; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.85rem; line-height: 1.45; color: #e2e8f0; white-space: pre-wrap; word-break: break-word; margin-bottom: 12px; }
    .term-cmd-line { color: #4ade80; font-weight: 600; }
    .term-err-line { color: #f87171; }
    .term-meta-line { color: #64748b; }
    .term-prompt { display: flex; align-items: center; gap: 8px; background: #020617; border: 1px solid var(--border); border-radius: 8px; padding: 6px 10px; }
    .term-prompt span { color: #4ade80; font-family: ui-monospace, monospace; font-weight: 700; }
    .term-prompt input { border: none; background: transparent; padding: 6px; margin: 0; outline: none; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.9rem; }
  </style>
</head>
<body>
  <div class="container">
    <div class="card">
      <div class="header">
        <div>
          <h1>Prized Dev VM Manager</h1>
          <div class="meta">Provider: <span class="badge prized">Prized Dev</span> &middot; API: <span class="mono">{{ api_base }}</span> &middot; <span id="billingLine">account: loading…</span></div>
        </div>
        <div class="nav-actions">
          <a class="btn-link btn-ghost" href="/logs">Debugger (/logs)</a>
          <button id="refreshBtn" class="btn-status" onclick="loadVms()">Refresh VMs</button>
        </div>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr><th>Name</th><th>Box ID</th><th>Status</th><th>Details</th><th>Actions</th></tr>
          </thead>
          <tbody id="vmTableBody">
            <tr><td colspan="5" class="meta">Loading Prized Dev boxes…</td></tr>
          </tbody>
        </table>
      </div>
      <div id="providerWarnings" class="warn"></div>
    </div>

    <div id="tunnelCard" class="card">
      <div class="header">
        <div>
          <h2>Cloudflare Tunnel &mdash; <span id="tunnelTargetLabel" class="mono">none</span></h2>
          <div class="meta">Expose a port on the box through a Cloudflare quick tunnel (<span class="mono">*.trycloudflare.com</span>)</div>
        </div>
        <button class="btn-ghost" onclick="closeTunnelCard()">Hide</button>
      </div>

      <div class="row-input">
        <input id="tunnelPortInput" class="port-input" type="number" min="1" max="65535" value="8080" placeholder="Port" />
        <button class="btn-tunnel" onclick="createShare()">Start Tunnel</button>
        <button class="btn-ghost" onclick="refreshShares()">Refresh</button>
        <button class="btn-stop" onclick="revokeAllShares()">Stop All</button>
      </div>

      <div id="tunnelStatusBox" class="tunnel-status"><span class="tunnel-state">Select a box and a port to start a Cloudflare tunnel.</span></div>
    </div>

    <div id="terminalCard" class="card">
      <div class="header">
        <div>
          <h2>Terminal &mdash; <span id="termTargetLabel" class="mono">none</span></h2>
          <div class="meta">Run commands on the selected box through the Prized edge</div>
        </div>
        <div class="cell-actions">
          <button class="btn-ghost" onclick="clearTerminal()">Clear</button>
          <button class="btn-stop" onclick="closeTerminal()">Close</button>
        </div>
      </div>

      <div id="termScreen" class="term-screen"></div>

      <form class="term-prompt" onsubmit="runTerminalCommand(event)">
        <span>$</span>
        <input id="termInput" type="text" placeholder="uname -a, ls -la, uptime…" autocomplete="off" />
        <button id="termRunBtn" type="submit" class="btn-term">Run</button>
      </form>
    </div>

    <div class="card">
      <div class="header">
        <h2>Direct control &amp; bookmark</h2>
      </div>
      <div class="row-input">
        <input id="vmId" type="text" placeholder="Box id or hostname" />
        <input id="vmName" type="text" placeholder="Optional label" style="max-width: 200px;" />
        <button class="btn-ghost" onclick="saveVmId()">Save ID</button>
        <button class="btn-start" onclick="sendAction('start')">Start</button>
        <button class="btn-stop" onclick="sendAction('stop')">Stop</button>
        <button class="btn-status" onclick="sendAction('status')">Inspect</button>
        <button class="btn-term" onclick="openTerminalFromBar()">&gt;_ Terminal</button>
        <button class="btn-tunnel" onclick="openTunnelFromBar()">Tunnel</button>
      </div>
      <pre id="output">Ready.</pre>
    </div>
  </div>

  <script>
    let activeTerm = { id: null, name: null };
    let activeShare = { id: null, name: null };
    let cmdHistory = [];
    let historyIdx = -1;
    let isLoadingVms = false;
    let lastVms = [];

    function escapeHtml(val) {
      return String(val ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
    }

    function statusBadgeHtml(rawStatus) {
      const s = String(rawStatus || 'unknown');
      const low = s.toLowerCase().split('→')[0].trim();
      let cls = 'badge';
      if (low === 'running' || low === 'starting' || low === 'resuming') cls += ' running';
      else if (low === 'suspended' || low === 'paused' || low === 'stopped' || low === 'failed' || low === 'deleted') cls += ' stopped';
      else if (low === 'suspending' || low === 'pausing' || low === 'waking') cls += ' pending';
      return `<span class="${cls}">${escapeHtml(s)}</span>`;
    }

    function renderVmRows(vms) {
      const tbody = document.getElementById('vmTableBody');
      if (!Array.isArray(vms) || vms.length === 0) {
        tbody.innerHTML = '<tr><td colspan="5" class="meta">No boxes on this workspace. Create one with <code>prized box new</code>, or bookmark an id below.</td></tr>';
        return;
      }
      tbody.innerHTML = vms.map(vm => {
        const id = escapeHtml(vm.id || '');
        const name = escapeHtml(vm.name || vm.id || 'Unnamed');
        const details = escapeHtml(vm.details || '—');
        return `
          <tr>
            <td><strong>${name}</strong></td>
            <td class="mono">${id}</td>
            <td>${statusBadgeHtml(vm.status)}</td>
            <td class="meta">${details}</td>
            <td>
              <div class="cell-actions">
                <button class="btn-start" onclick="sendAction('start','${id}')">Start</button>
                <button class="btn-stop" onclick="sendAction('stop','${id}')">Stop</button>
                <button class="btn-status" onclick="sendAction('status','${id}')">Inspect</button>
                <button class="btn-term" onclick="openTerminal('${id}','${name}')">&gt;_ Terminal</button>
                <button class="btn-tunnel" onclick="openTunnel('${id}','${name}')">Tunnel</button>
              </div>
            </td>
          </tr>`;
      }).join('');
    }

    function showLoadError(msg) {
      document.getElementById('vmTableBody').innerHTML =
        `<tr><td colspan="5" class="err">Failed to load boxes: ${escapeHtml(msg)}</td></tr>`;
    }

    async function loadVms() {
      if (isLoadingVms) return;
      isLoadingVms = true;
      const refreshBtn = document.getElementById('refreshBtn');
      const tbody = document.getElementById('vmTableBody');
      const warnBox = document.getElementById('providerWarnings');
      refreshBtn.disabled = true;
      tbody.innerHTML = '<tr><td colspan="5" class="meta">Loading Prized Dev boxes…</td></tr>';
      warnBox.innerHTML = '';

      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 20000);
      try {
        const res = await fetch('/api/vms', { signal: controller.signal, cache: 'no-store' });
        const text = await res.text();
        let data;
        try { data = text ? JSON.parse(text) : {}; }
        catch { throw new Error(`Non-JSON response (HTTP ${res.status})`); }

        if (!data.ok) throw new Error(data.error || `HTTP ${res.status}`);

        lastVms = data.vms || [];
        renderVmRows(lastVms);

        if (data.billing) {
          const b = data.billing;
          document.getElementById('billingLine').textContent = b.balance_usd == null
            ? 'account: n/a'
            : `balance $${b.balance_usd} · runway ${Math.round(b.runway_hours || 0)}h`;
        }

        const notices = [];
        (data.errors || []).forEach(e => notices.push(`⚠ ${e}`));
        if (typeof data.duration_ms === 'number') notices.push(`Fetched in ${data.duration_ms}ms`);
        warnBox.innerHTML = notices.map(n => `<div>${escapeHtml(n)}</div>`).join('');
      } catch (err) {
        const msg = err.name === 'AbortError' ? 'request timed out after 20s' : (err.message || String(err));
        showLoadError(msg);
      } finally {
        clearTimeout(timeoutId);
        refreshBtn.disabled = false;
        isLoadingVms = false;
      }
    }

    async function saveVmId() {
      const id = document.getElementById('vmId').value.trim();
      const name = document.getElementById('vmName').value.trim();
      const output = document.getElementById('output');
      if (!id) { output.textContent = 'Error: enter a box id or hostname.'; return; }
      try {
        const res = await fetch('/api/vms/bookmark', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id, name })
        });
        output.textContent = JSON.stringify(await res.json(), null, 2);
        await loadVms();
      } catch (err) {
        output.textContent = 'Bookmark failed: ' + err.message;
      }
    }

    async function sendAction(action, targetId = null) {
      const input = document.getElementById('vmId');
      const vmId = (targetId || input.value).trim();
      const output = document.getElementById('output');
      if (!vmId) { output.textContent = 'Error: enter or select a box.'; return; }
      input.value = vmId;
      output.textContent = `[prized] ${action} ${vmId}…`;
      try {
        const res = await fetch(`/api/vm/${action}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ vm_id: vmId })
        });
        output.textContent = JSON.stringify(await res.json(), null, 2);
        await loadVms();
      } catch (err) {
        output.textContent = 'Request failed: ' + err.message;
      }
    }

    /* --- Cloudflare tunnels --- */
    function openTunnelFromBar() {
      const id = document.getElementById('vmId').value.trim();
      if (!id) { document.getElementById('output').textContent = 'Error: enter a box id first.'; return; }
      openTunnel(id, id);
    }

    function openTunnel(id, name) {
      activeShare = { id, name };
      document.getElementById('vmId').value = id;
      document.getElementById('tunnelTargetLabel').textContent = `${name} (${id})`;
      document.getElementById('tunnelCard').style.display = 'block';
      refreshShares();
    }

    function closeTunnelCard() {
      document.getElementById('tunnelCard').style.display = 'none';
    }

    function tunnelStatusHtml(tunnels) {
      if (!tunnels.length) {
        return '<span class="tunnel-state">No Cloudflare tunnels running on this box.</span>';
      }
      return tunnels.map(t => {
        const state = t.alive ? 'running' : 'stopped';
        const pidTxt = t.pid ? `pid ${t.pid}` : 'no pid';
        const link = t.url
          ? `<a class="tunnel-link" href="${escapeHtml(t.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(t.url)}</a>
             <a class="tunnel-open" href="${escapeHtml(t.url)}" target="_blank" rel="noopener noreferrer">Open</a>`
          : '<span class="tunnel-state">no URL yet</span>';
        return `<div class="tunnel-row"><span class="mono">port ${escapeHtml(t.port ?? '?')}</span>${link}<span class="tunnel-state">${state} &middot; ${pidTxt}</span></div>`;
      }).join('');
    }

    async function createShare() {
      if (!activeShare.id) return;
      const port = parseInt(document.getElementById('tunnelPortInput').value, 10);
      const box = document.getElementById('tunnelStatusBox');
      if (!port || port < 1 || port > 65535) {
        box.innerHTML = '<span class="tunnel-state err">Error: port must be 1-65535.</span>';
        return;
      }
      box.innerHTML = `<span class="tunnel-state">Starting Cloudflare tunnel for ${escapeHtml(activeShare.id)} on port ${port}… (first start can take 10-20s)</span>`;
      try {
        const res = await fetch('/api/tunnels', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ vm_id: activeShare.id, port })
        });
        const data = await res.json();
        if (!data.ok) {
          box.innerHTML = `<span class="tunnel-state err">Failed: ${escapeHtml(data.error)}</span>`;
        } else {
          const replaced = (data.tunnel.replaced || []).length;
          const note = replaced ? `<div class="tunnel-state">replaced ${replaced} previous tunnel${replaced > 1 ? 's' : ''}</div>` : '';
          box.innerHTML = tunnelStatusHtml([{ ...data.tunnel, alive: true }]) + note;
        }
      } catch (err) {
        box.innerHTML = `<span class="tunnel-state err">Request error: ${escapeHtml(err.message)}</span>`;
      }
      refreshShares();
    }

    async function refreshShares() {
      if (!activeShare.id) return;
      const box = document.getElementById('tunnelStatusBox');
      try {
        const res = await fetch(`/api/tunnels?vm_id=${encodeURIComponent(activeShare.id)}`);
        const data = await res.json();
        if (!data.ok) {
          box.innerHTML = `<span class="tunnel-state err">Failed: ${escapeHtml(data.error)}</span>`;
          return;
        }
        box.innerHTML = tunnelStatusHtml(data.tunnels || []);
      } catch (err) {
        box.innerHTML = `<span class="tunnel-state err">Status check failed: ${escapeHtml(err.message)}</span>`;
      }
    }

    async function revokeAllShares() {
      if (!activeShare.id) return;
      const box = document.getElementById('tunnelStatusBox');
      try {
        const res = await fetch(`/api/tunnels?vm_id=${encodeURIComponent(activeShare.id)}`, { method: 'DELETE' });
        const data = await res.json();
        box.innerHTML = data.ok
          ? '<span class="tunnel-state">Stopped all Cloudflare tunnels on this box.</span>'
          : `<span class="tunnel-state err">Failed: ${escapeHtml(data.error)}</span>`;
      } catch (err) {
        box.innerHTML = `<span class="tunnel-state err">Stop failed: ${escapeHtml(err.message)}</span>`;
      }
      refreshShares();
    }

    /* --- Terminal --- */
    function openTerminalFromBar() {
      const id = document.getElementById('vmId').value.trim();
      if (!id) { document.getElementById('output').textContent = 'Error: enter a box id first.'; return; }
      openTerminal(id, id);
    }

    function openTerminal(id, name) {
      activeTerm = { id, name };
      document.getElementById('vmId').value = id;
      document.getElementById('termTargetLabel').textContent = `${name} (${id})`;
      document.getElementById('terminalCard').style.display = 'block';
      const screen = document.getElementById('termScreen');
      screen.innerHTML = `<div class="term-meta-line">Connected to box ${escapeHtml(id)}. Commands run through the Prized edge.</div>\\n`;
      document.getElementById('termInput').focus();
    }

    function closeTerminal() {
      document.getElementById('terminalCard').style.display = 'none';
    }

    function clearTerminal() {
      document.getElementById('termScreen').innerHTML = '';
    }

    function appendTerminalLine(htmlContent) {
      const screen = document.getElementById('termScreen');
      screen.insertAdjacentHTML('beforeend', htmlContent + '\\n');
      screen.scrollTop = screen.scrollHeight;
    }

    async function runTerminalCommand(event) {
      event.preventDefault();
      if (!activeTerm.id) return;
      const input = document.getElementById('termInput');
      const runBtn = document.getElementById('termRunBtn');
      const command = input.value.trim();
      if (!command) return;

      cmdHistory.push(command);
      historyIdx = cmdHistory.length;
      input.value = '';
      input.disabled = true;
      runBtn.disabled = true;

      appendTerminalLine(`<span class="term-cmd-line">$ ${escapeHtml(command)}</span>`);
      try {
        const res = await fetch('/api/vm/exec', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ vm_id: activeTerm.id, command })
        });
        const data = await res.json();
        if (!data.ok) {
          appendTerminalLine(`<span class="term-err-line">${escapeHtml(data.error || 'Command failed')}</span>`);
        } else {
          if (data.stdout) appendTerminalLine(escapeHtml(data.stdout));
          if (data.stderr) appendTerminalLine(`<span class="term-err-line">${escapeHtml(data.stderr)}</span>`);
          if (!data.stdout && !data.stderr) appendTerminalLine('<span class="term-meta-line">(no output)</span>');
          if (data.timed_out) appendTerminalLine('<span class="term-err-line">(timed out)</span>');
          if (data.exit_code != null) appendTerminalLine(`<span class="term-meta-line">[exit ${data.exit_code}]</span>`);
        }
      } catch (err) {
        appendTerminalLine(`<span class="term-err-line">Request error: ${escapeHtml(err.message)}</span>`);
      } finally {
        input.disabled = false;
        runBtn.disabled = false;
        input.focus();
      }
    }

    document.getElementById('termInput').addEventListener('keydown', (e) => {
      if (e.key === 'ArrowUp' && cmdHistory.length > 0) {
        e.preventDefault();
        historyIdx = Math.max(0, historyIdx - 1);
        e.target.value = cmdHistory[historyIdx] || '';
      } else if (e.key === 'ArrowDown' && cmdHistory.length > 0) {
        e.preventDefault();
        historyIdx = Math.min(cmdHistory.length, historyIdx + 1);
        e.target.value = cmdHistory[historyIdx] || '';
      }
    });

    window.addEventListener('DOMContentLoaded', () => {
      loadVms();
      setInterval(loadVms, 30000);
    });
  </script>
</body>
</html>
"""

LOGS_HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Debug Logs — Prized Dev VM Manager</title>
  <style>
    * { box-sizing: border-box; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    body { margin: 0; background: #020617; color: #e2e8f0; padding: 20px; }
    .top { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
    h1 { margin: 0; font-size: 1.15rem; }
    a, button { background: #1e293b; color: #f8fafc; border: 1px solid #334155; border-radius: 6px; padding: 7px 12px; text-decoration: none; cursor: pointer; font-size: 0.85rem; }
    .entry { border: 1px solid #1e293b; border-left: 4px solid #3b82f6; background: #0f172a; border-radius: 6px; padding: 12px; margin-bottom: 10px; }
    .entry.ERROR, .entry.CRITICAL { border-left-color: #ef4444; }
    .entry.WARN { border-left-color: #f59e0b; }
    .meta { font-size: 0.8rem; color: #94a3b8; margin-bottom: 6px; }
    .msg { font-weight: 600; margin-bottom: 6px; word-break: break-word; }
    pre { margin: 0; white-space: pre-wrap; word-break: break-word; font-size: 0.78rem; color: #cbd5e1; max-height: 280px; overflow-y: auto; }
  </style>
</head>
<body>
  <div class="top">
    <h1>/logs &mdash; Full Debugger &amp; Tracebacks</h1>
    <div>
      <a href="/">Back to Dashboard</a>
      <a href="/api/logs/download">Download .log</a>
      <button onclick="loadLogs()">Refresh</button>
      <button onclick="clearLogs()">Clear</button>
    </div>
  </div>
  <div id="list">Loading logs...</div>
  <script>
    function esc(v) {
      return String(v ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
    }
    async function loadLogs() {
      try {
        const res = await fetch('/api/logs');
        const data = await res.json();
        const box = document.getElementById('list');
        if (!data.logs || !data.logs.length) {
          box.innerHTML = '<div class="meta">No logs yet.</div>';
          return;
        }
        box.innerHTML = data.logs.map(l => `
          <div class="entry ${esc(l.level)}">
            <div class="meta">${esc(l.time)} &middot; ${esc(l.level)} &middot; ${esc(l.source)}</div>
            <div class="msg">${esc(l.message)}</div>
            ${l.detail ? `<pre>${esc(l.detail)}</pre>` : ''}
          </div>`).join('');
      } catch (err) {
        document.getElementById('list').innerHTML = '<div class="meta">Failed to load logs: ' + esc(err.message) + '</div>';
      }
    }
    async function clearLogs() {
      await fetch('/api/logs/clear', { method: 'POST' });
      loadLogs();
    }
    loadLogs();
    setInterval(loadLogs, 3000);
  </script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.before_request
def log_incoming_request():
    if request.path not in ("/api/logs", "/favicon.ico"):
        add_log("INFO", "req", f"{request.method} {request.path} from {request.remote_addr}")


@app.errorhandler(PrizedAPIError)
def handle_api_error(exc: PrizedAPIError):
    status = exc.status if 400 <= (exc.status or 0) < 600 else 502
    return jsonify({"ok": False, "error": str(exc), "code": exc.code}), status


@app.errorhandler(Exception)
def handle_unhandled_exception(exc: Exception):
    tb = traceback.format_exc()
    add_log("CRITICAL", "flask", f"Unhandled error on {request.method} {request.path}: {exc}", tb)
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": str(exc), "trace_at": "/logs"}), 500
    return f"<pre>{tb}</pre>", 500


@app.get("/")
def index():
    return render_template_string(HTML_TEMPLATE, api_base=PRIZED_API_BASE)


@app.get("/favicon.ico")
def favicon():
    return "", 204


@app.get("/logs")
def logs_page():
    return render_template_string(LOGS_HTML_TEMPLATE)


@app.get("/api/logs")
def api_logs():
    with DEBUG_LOGS_LOCK:
        logs = list(DEBUG_LOGS)
    return jsonify({"ok": True, "logs": logs})


@app.get("/api/logs/download")
def api_logs_download():
    with DEBUG_LOGS_LOCK:
        content = "\n".join(
            f"[{l['time']}] [{l['level']}] {l['source']}: {l['message']}\n{l['detail']}"
            for l in reversed(DEBUG_LOGS)
        )
    return Response(
        content,
        mimetype="text/plain; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=app_debug.log"},
    )


@app.post("/api/logs/clear")
def api_logs_clear():
    with DEBUG_LOGS_LOCK:
        DEBUG_LOGS.clear()
    try:
        open(LOG_FILE_PATH, "w", encoding="utf-8").close()
    except OSError:
        pass
    add_log("INFO", "logs", "Logs cleared by user")
    return jsonify({"ok": True})


@app.get("/api/health")
def api_health():
    return jsonify({"ok": True, "has_api_key": bool(PRIZED_API_KEY), "api_base": PRIZED_API_BASE})


@app.get("/api/vms")
def list_vms():
    t0 = time.monotonic()
    errors: list[str] = []
    vms: list[dict] = []
    billing = None

    if not PRIZED_API_KEY:
        errors.append("PRIZED_API_KEY is not set — export it and restart the app.")
    else:
        try:
            boxes = list_boxes()
            vms = [normalize_box(b) for b in boxes]
            with BOXES_CACHE_LOCK:
                BOXES_CACHE["boxes"] = boxes
                BOXES_CACHE["fetched_at"] = time.monotonic()
        except Exception as exc:
            add_log("ERROR", "vms", f"Box list failed: {exc}", traceback.format_exc())
            errors.append(f"Box list failed: {exc}")
        try:
            billing = billing_summary(api("GET", "/me"))
        except Exception as exc:
            add_log("WARN", "billing", f"/me failed: {exc}")

    bookmarks = load_bookmarks()
    seen = {v.get("id") for v in vms if v.get("id")}
    for bm in bookmarks:
        if bm.get("id") and bm["id"] not in seen:
            vms.append({**bm, "bookmarked": True})

    return jsonify({
        "ok": True,
        "vms": vms,
        "billing": billing,
        "errors": errors,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    })


@app.post("/api/vms/bookmark")
def api_bookmark_vm():
    payload = request.get_json(silent=True) or {}
    vm_id = (payload.get("id") or "").strip()
    name = (payload.get("name") or "").strip()
    if not vm_id:
        return jsonify({"ok": False, "error": "id is required"}), 400
    items = save_bookmark(vm_id, name)
    add_log("INFO", "bookmarks", f"Saved box {vm_id} ({name or vm_id})")
    return jsonify({"ok": True, "bookmarks": items})


@app.post("/api/vm/<action>")
def vm_action(action: str):
    payload = request.get_json(silent=True) or {}
    vm_ref = (payload.get("vm_id") or "").strip()
    if action not in {"start", "stop", "status", "delete", "metrics"}:
        return jsonify({"ok": False, "error": f"Unknown action '{action}'"}), 400
    if not vm_ref:
        return jsonify({"ok": False, "error": "vm_id is required"}), 400

    box_id = resolve_box_id(vm_ref)
    if action == "status":
        result = api("GET", f"/boxes/{box_id}")
    elif action == "start":
        result = api("POST", f"/boxes/{box_id}/wake")
    elif action == "stop":
        result = api("POST", f"/boxes/{box_id}/suspend")
    elif action == "delete":
        result = api("DELETE", f"/boxes/{box_id}")
    else:  # metrics
        result = api("GET", f"/boxes/{box_id}/metrics")

    add_log("INFO", "action", f"{action} {box_id} ok")
    return jsonify({"ok": True, "action": action, "vm_id": box_id, "result": result})


@app.post("/api/vm/exec")
def vm_exec():
    payload = request.get_json(silent=True) or {}
    vm_ref = (payload.get("vm_id") or "").strip()
    command = (payload.get("command") or "").strip()
    cwd = (payload.get("cwd") or "").strip() or None
    if not vm_ref or not command:
        return jsonify({"ok": False, "error": "vm_id and command are required"}), 400

    box_id = resolve_box_id(vm_ref)
    body = {"command": command, "timeoutSeconds": int(payload.get("timeout") or 60)}
    if cwd:
        body["cwd"] = cwd
    raw = edge("POST", box_id, "/exec", body, timeout=EXEC_TIMEOUT_SEC)
    stdout, stderr, exit_code, timed_out = parse_exec_output(raw)
    add_log("INFO", "exec", f"{box_id}: exit={exit_code} `{command[:80]}`")
    return jsonify({
        "ok": True,
        "vm_id": box_id,
        "stdout": stdout,
        "stderr": stderr,
        "exit_code": exit_code,
        "timed_out": timed_out,
    })


def parse_exec_output(raw) -> tuple[str, str, int | None, bool]:
    if not isinstance(raw, dict):
        return (json.dumps(raw, indent=2) if raw is not None else "", "", None, False)
    data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
    stdout = data.get("stdout") or ""
    stderr = data.get("stderr") or ""
    exit_code = data.get("exitCode", data.get("exit_code"))
    timed_out = bool(data.get("timedOut") or data.get("timed_out"))
    if exit_code is not None:
        try:
            exit_code = int(exit_code)
        except (TypeError, ValueError):
            exit_code = None
    if not stdout and not stderr and not raw.get("ok", True):
        stderr = json.dumps(raw, indent=2)
    return str(stdout), str(stderr), exit_code, timed_out


# --------------------------------------------------------------------------- #
# Cloudflare quick tunnels
# --------------------------------------------------------------------------- #
# Each tunnel is a detached `cloudflared tunnel --url http://127.0.0.1:PORT`
# process on the box. Per-tunnel state lives in ~/.cloudflared-logs on the box:
#   t<port>.pid   pid of the cloudflared process
#   t<port>.log   cloudflared log (the trycloudflare URL is parsed from it)
#   t<port>.meta  key=value metadata (port, url, pid, started)
# Keeping state on the box means tunnels keep running independently of this app.

TUNNEL_LIST_SCRIPT = """D=$HOME/.cloudflared-logs
[ -d "$D" ] || exit 0
for f in "$D"/t*.meta; do
  [ -f "$f" ] || continue
  pid=$(sed -n 's/^pid=//p' "$f")
  port=$(sed -n 's/^port=//p' "$f")
  url=$(sed -n 's/^url=//p' "$f")
  started=$(sed -n 's/^started=//p' "$f")
  alive=no
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && alive=yes
  printf 'META\\t%s\\t%s\\t%s\\t%s\\t%s\\n' "$port" "$pid" "$alive" "$url" "$started"
done
pgrep -af 'cloudflared tunnel --url' 2>/dev/null | sed 's/^/PROC\\t/'
exit 0
"""


def _box_sh(box_id: str, script: str, timeout: int = 60) -> tuple[str, str, int | None]:
    """Run a shell snippet on the box through the Prized edge."""
    raw = edge("POST", box_id, "/exec", {"command": script, "timeoutSeconds": timeout}, timeout=timeout + 30)
    stdout, stderr, exit_code, _ = parse_exec_output(raw)
    return stdout, stderr, exit_code


def parse_tunnels(stdout: str) -> tuple[list[dict], list[str]]:
    """Turn the TUNNEL_LIST_SCRIPT output into tunnel records + stray processes."""
    tunnels: list[dict] = []
    procs: list[str] = []
    for line in (stdout or "").splitlines():
        parts = line.split("\t")
        if parts[0] == "META" and len(parts) >= 6:
            port, pid, alive, url, started = parts[1:6]
            tunnels.append({
                "port": int(port) if port.isdigit() else None,
                "pid": int(pid) if pid.isdigit() else None,
                "alive": alive == "yes",
                "url": url or None,
                "started": started or None,
            })
        elif parts[0] == "PROC" and len(parts) > 1:
            procs.append(parts[1])
    return tunnels, procs


def list_tunnels(box_id: str) -> list[dict]:
    stdout, stderr, code = _box_sh(box_id, TUNNEL_LIST_SCRIPT, timeout=25)
    if code not in (0, None):
        add_log("WARN", "tunnel", f"list on {box_id} exited {code}: {stderr[:200]}")
    tunnels, _ = parse_tunnels(stdout)
    return tunnels


def start_tunnel(box_id: str, port: int) -> dict:
    """Start a quick tunnel and wait for its trycloudflare URL.

    Only one tunnel is kept per box: every tunnel already running on the box
    is stopped first, whatever port it was on, so starting a new one always
    replaces the old one.
    """
    killed = []
    try:
        existing = list_tunnels(box_id)
    except PrizedAPIError as exc:
        add_log("WARN", "tunnel", f"pre-start list on {box_id} failed: {exc}")
        existing = []

    live = [t for t in existing if t.get("alive")]
    if live:
        ports = ", ".join(str(t.get("port")) for t in live)
        add_log("INFO", "tunnel", f"replacing tunnel(s) on port {ports} with port {port} for {box_id}")
        stop_tunnel(box_id)
        killed = live

    script = f"""D=$HOME/.cloudflared-logs
mkdir -p "$D"
rm -f "$D/t{port}.pid" "$D/t{port}.log" "$D/t{port}.meta"
exec 1>&2
setsid nohup {CLOUDFLARED_BIN} tunnel --url http://127.0.0.1:{port} --no-autoupdate \\
  --logfile "$D/t{port}.log" --loglevel info </dev/null >/dev/null 2>&1 &
echo $! > "$D/t{port}.pid"
echo "started pid=$(cat "$D/t{port}.pid")"
"""
    stdout, stderr, code = _box_sh(box_id, script, timeout=40)
    if code not in (0, None):
        raise PrizedAPIError(502, "tunnel_start_failed", (stderr or stdout or "cloudflared did not start").strip()[:400])
    add_log("INFO", "tunnel", f"cloudflared starting on {box_id} for port {port}")

    url, last_output = None, ""
    deadline = time.time() + TUNNEL_WAIT_SEC
    while time.time() < deadline:
        time.sleep(2)
        probe = f"""D=$HOME/.cloudflared-logs
pid=$(cat "$D/t{port}.pid" 2>/dev/null)
alive=no; [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && alive=yes
url=$(grep -oE 'https://[a-z0-9-]+\\.trycloudflare\\.com' "$D/t{port}.log" 2>/dev/null | head -1)
echo "ALIVE=$alive"
echo "URL=$url"
tail -3 "$D/t{port}.log" 2>/dev/null
"""
        stdout, stderr, code = _box_sh(box_id, probe, timeout=25)
        last_output = (stdout or "") + (stderr or "")
        alive = "ALIVE=yes" in last_output
        match = TUNNEL_URL_RE.search(last_output)
        if match and alive:
            url = match.group(0)
            break
        if not alive and "ALIVE=no" in last_output:
            break

    if not url:
        detail = last_output.strip()[-600:] or "no output from cloudflared"
        add_log("ERROR", "tunnel", f"no URL for port {port} on {box_id}", detail)
        raise PrizedAPIError(502, "tunnel_no_url", f"cloudflared did not report a URL: {detail}")

    meta_script = f"""D=$HOME/.cloudflared-logs
printf 'port={port}\\npid=%s\\nurl=%s\\nstarted=%s\\n' \\
  "$(cat "$D/t{port}.pid" 2>/dev/null)" '{url}' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$D/t{port}.meta"
cat "$D/t{port}.meta"
"""
    _box_sh(box_id, meta_script, timeout=25)
    add_log("INFO", "tunnel", f"Tunnel up on {box_id}: {url} -> localhost:{port}")
    return {"port": port, "url": url, "box_id": box_id, "alive": True, "replaced": killed}


def stop_tunnel(box_id: str, port: int | None = None) -> dict:
    """Kill one tunnel (by port) or every tunnel on the box."""
    if port:
        script = f"""D=$HOME/.cloudflared-logs
pid=$(cat "$D/t{port}.pid" 2>/dev/null)
if [ -n "$pid" ]; then
  pkill -P "$pid" 2>/dev/null
  kill -TERM "$pid" 2>/dev/null
  sleep 1
  kill -KILL "$pid" 2>/dev/null
fi
# Match the cloudflared process by name only so this shell is never a target.
for p in $(pgrep -x cloudflared 2>/dev/null); do
  if tr '\\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -q '127.0.0.1:{port}'; then
    kill -TERM "$p" 2>/dev/null
  fi
done
rm -f "$D/t{port}.pid" "$D/t{port}.log" "$D/t{port}.meta"
echo "stopped port {port}"
exit 0
"""
    else:
        script = """D=$HOME/.cloudflared-logs
for f in "$D"/t*.pid; do
  [ -f "$f" ] || continue
  pid=$(cat "$f" 2>/dev/null)
  [ -n "$pid" ] && kill -TERM "$pid" 2>/dev/null
done
for p in $(pgrep -x cloudflared 2>/dev/null); do
  kill -TERM "$p" 2>/dev/null
done
sleep 1
rm -f "$D"/t*.pid "$D"/t*.log "$D"/t*.meta
echo "stopped all tunnels"
exit 0
"""
    stdout, stderr, code = _box_sh(box_id, script, timeout=30)
    add_log("INFO", "tunnel", f"stop on {box_id} (port={port or 'all'}) exit={code}")
    return {"box_id": box_id, "port": port, "exit_code": code, "output": (stdout or stderr).strip()[:400]}


@app.get("/api/tunnels")
def api_list_tunnels():
    vm_ref = (request.args.get("vm_id") or "").strip()
    if not vm_ref:
        return jsonify({"ok": False, "error": "vm_id query parameter is required"}), 400
    box_id = resolve_box_id(vm_ref)
    tunnels = list_tunnels(box_id)
    return jsonify({"ok": True, "vm_id": box_id, "tunnels": tunnels})


@app.post("/api/tunnels")
def api_start_tunnel():
    payload = request.get_json(silent=True) or {}
    vm_ref = (payload.get("vm_id") or "").strip()
    try:
        port = int(payload.get("port"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "A numeric port is required"}), 400
    if not vm_ref or not (1 <= port <= 65535):
        return jsonify({"ok": False, "error": "vm_id and port (1-65535) are required"}), 400
    box_id = resolve_box_id(vm_ref)
    tunnel = start_tunnel(box_id, port)
    return jsonify({"ok": True, "vm_id": box_id, "tunnel": tunnel})


@app.delete("/api/tunnels")
def api_stop_tunnel():
    vm_ref = (request.args.get("vm_id") or "").strip()
    if not vm_ref:
        return jsonify({"ok": False, "error": "vm_id query parameter is required"}), 400
    raw_port = (request.args.get("port") or "").strip()
    port = int(raw_port) if raw_port.isdigit() else None
    box_id = resolve_box_id(vm_ref)
    result = stop_tunnel(box_id, port)
    return jsonify({"ok": True, **result})


# Backwards-compatible aliases for the old tunnel endpoints.
@app.post("/api/prized/tunnel/start")
@app.post("/api/prized/tunnel/retunnel")
def legacy_tunnel_start():
    payload = request.get_json(silent=True) or {}
    vm_ref = (payload.get("vm_id") or "").strip()
    try:
        port = int(payload.get("port"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "A numeric port is required"}), 400
    if not vm_ref:
        return jsonify({"ok": False, "error": "vm_id is required"}), 400
    tunnel = start_tunnel(resolve_box_id(vm_ref), port)
    return jsonify({"ok": True, "tunnel": tunnel})


@app.post("/api/prized/tunnel/stop")
def legacy_tunnel_stop():
    payload = request.get_json(silent=True) or {}
    vm_ref = (payload.get("vm_id") or "").strip()
    if not vm_ref:
        return jsonify({"ok": False, "error": "vm_id is required"}), 400
    return jsonify({"ok": True, **stop_tunnel(resolve_box_id(vm_ref))})


@app.get("/api/prized/tunnel/status")
def legacy_tunnel_status():
    vm_ref = (request.args.get("vm_id") or "").strip()
    if not vm_ref:
        return jsonify({"ok": False, "error": "vm_id query parameter is required"}), 400
    box_id = resolve_box_id(vm_ref)
    tunnels = list_tunnels(box_id)
    return jsonify({"ok": True, "tunnel": tunnels[0] if tunnels else None, "tunnels": tunnels})


if __name__ == "__main__":
    add_log(
        "INFO",
        "startup",
        f"Prized Dev VM Manager starting (api={PRIZED_API_BASE}, key={'set' if PRIZED_API_KEY else 'MISSING'})",
    )
    if not PRIZED_API_KEY:
        add_log("WARN", "startup", "PRIZED_API_KEY is not set; the dashboard will show an error until it is exported.")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), threaded=True)
