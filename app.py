#!/usr/bin/env python3
from collections import deque
import json
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from flask import Flask, Response, jsonify, render_template_string, request

app = Flask(__name__)

# --- Prized Dev Configuration ---
PRIZED_API_URL = os.environ.get("PRIZED_API_URL", "https://api.prized.dev/api/v1").rstrip("/")
PRIZED_API_KEY = os.environ.get(
    "PRIZED_API_KEY",
    "dcp_eebe97a7e6921ff2939d40db5953f0c9995699c8e6063e56",
)
PRIZED_EDGE_URL = os.environ.get("PRIZED_EDGE_URL", "https://term.prized.dev").rstrip("/")

# --- Cloudflare Quick Tunnel Configuration ---
CLOUDFLARED_BIN = os.environ.get("CLOUDFLARED_BIN") or shutil.which("cloudflared") or "cloudflared"
CF_TUNNEL_HOST = os.environ.get("CF_TUNNEL_HOST", "127.0.0.1").strip()

HTTP_TIMEOUT_SEC = float(os.environ.get("HTTP_TIMEOUT_SEC", "8"))
KEEPALIVE_INTERVAL_SEC = int(os.environ.get("TUNNEL_KEEPALIVE_SEC", "5"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE_PATH = os.environ.get("DEBUG_LOG_FILE", os.path.join(BASE_DIR, "app_debug.log"))
BOOKMARKS_FILE_PATH = os.environ.get("PRIZED_BOOKMARKS_FILE", os.path.join(BASE_DIR, "prized_vms.json"))

TRYCF_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)

# --- In-Memory Ring Buffer + File Debugger ---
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


# --- Cached Edge URL & Bookmarked Boxes ---
EDGE_LOCK = threading.Lock()
CACHED_EDGE_URL = PRIZED_EDGE_URL
BOOKMARKS_LOCK = threading.Lock()


def set_cached_edge_url(url: str | None) -> None:
    global CACHED_EDGE_URL
    if not url:
        return
    clean = str(url).rstrip("/")
    with EDGE_LOCK:
        CACHED_EDGE_URL = clean


def get_edge_url() -> str:
    with EDGE_LOCK:
        return CACHED_EDGE_URL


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


def save_bookmark(box_id: str, name: str = "") -> list[dict]:
    box_id = box_id.strip()
    name = (name or box_id).strip()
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
        items = [x for x in items if x.get("id") != box_id]
        items.append({"id": box_id, "name": name, "status": "saved", "details": "Saved Box ID"})
        with open(BOOKMARKS_FILE_PATH, "w", encoding="utf-8") as fh:
            json.dump(items, fh, indent=2)
        return items


# --- Keep-Alive Cloudflare Quick Tunnel Manager ---
TUNNELS_LOCK = threading.Lock()
TUNNELS: dict[str, dict] = {}


def _build_cf_cmd(port: int) -> list[str]:
    return [CLOUDFLARED_BIN, "tunnel", "--no-autoupdate", "--url", f"http://{CF_TUNNEL_HOST}:{port}"]


def _drain_cf_output(box_id: str, proc: subprocess.Popen) -> None:
    try:
        assert proc.stdout is not None
        for raw_line in iter(proc.stdout.readline, ""):
            line = raw_line.strip()
            if not line:
                continue
            match = TRYCF_URL_RE.search(line)
            with TUNNELS_LOCK:
                entry = TUNNELS.get(box_id)
                if entry and entry.get("pid") == proc.pid:
                    tail = entry.setdefault("output_tail", deque(maxlen=40))
                    tail.append(line)
                    if match:
                        entry["url"] = match.group(0)
                        entry["status"] = "alive"
    except Exception:
        pass


def _supervisor_loop(box_id: str, port: int, stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        with TUNNELS_LOCK:
            entry = TUNNELS.get(box_id)
            if not entry or not entry.get("active"):
                break
            proc = entry.get("proc")

        if proc is None or proc.poll() is not None:
            exit_code = proc.returncode if proc is not None else None
            cmd = _build_cf_cmd(port)
            try:
                new_proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
            except Exception as exc:
                add_log("ERROR", "cloudflared", f"Spawn failed for {box_id}:{port}: {exc}", traceback.format_exc())
                with TUNNELS_LOCK:
                    if box_id in TUNNELS:
                        TUNNELS[box_id]["status"] = "error"
                        TUNNELS[box_id]["last_error"] = str(exc)
                if stop_event.wait(KEEPALIVE_INTERVAL_SEC):
                    break
                continue

            with TUNNELS_LOCK:
                if box_id in TUNNELS:
                    if exit_code is not None:
                        TUNNELS[box_id]["restarts"] += 1
                        add_log("WARN", "cloudflared", f"Restarting {box_id}:{port} (exit={exit_code})")
                    TUNNELS[box_id]["proc"] = new_proc
                    TUNNELS[box_id]["pid"] = new_proc.pid
                    TUNNELS[box_id]["status"] = "starting"
                    TUNNELS[box_id]["last_heartbeat"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    TUNNELS[box_id]["last_error"] = None

            threading.Thread(target=_drain_cf_output, args=(box_id, new_proc), daemon=True).start()

        with TUNNELS_LOCK:
            if box_id in TUNNELS:
                TUNNELS[box_id]["last_heartbeat"] = time.strftime("%Y-%m-%d %H:%M:%S")

        if stop_event.wait(KEEPALIVE_INTERVAL_SEC):
            break

    with TUNNELS_LOCK:
        entry = TUNNELS.get(box_id)
        proc = entry.get("proc") if entry else None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()


def _snapshot_tunnel(box_id: str) -> dict | None:
    with TUNNELS_LOCK:
        entry = TUNNELS.get(box_id)
        if not entry:
            return None
        proc = entry.get("proc")
        running = bool(proc is not None and proc.poll() is None)
        return {
            "box_id": entry["box_id"],
            "port": entry["port"],
            "active": entry["active"],
            "running": running,
            "pid": entry.get("pid"),
            "status": "alive" if (entry["active"] and running and entry.get("url")) else entry["status"],
            "url": entry.get("url"),
            "started_at": entry["started_at"],
            "last_heartbeat": entry["last_heartbeat"],
            "restarts": entry["restarts"],
            "retunnels": entry["retunnels"],
            "last_error": entry.get("last_error"),
            "output_tail": list(entry.get("output_tail") or []),
        }


def start_cf_tunnel(box_id: str, port: int, is_retunnel: bool = False) -> dict:
    with TUNNELS_LOCK:
        old = TUNNELS.get(box_id)
        prev_retunnels = old["retunnels"] if old else 0
        if old:
            old["active"] = False
            if old.get("stop_event"):
                old["stop_event"].set()
            old_proc = old.get("proc")
        else:
            old_proc = None

    if old_proc is not None and old_proc.poll() is None:
        old_proc.terminate()
        try:
            old_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            old_proc.kill()

    stop_event = threading.Event()
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    entry = {
        "box_id": box_id,
        "port": port,
        "active": True,
        "status": "starting",
        "url": None,
        "pid": None,
        "proc": None,
        "started_at": now_str,
        "last_heartbeat": now_str,
        "restarts": 0,
        "retunnels": prev_retunnels + (1 if is_retunnel else 0),
        "last_error": None,
        "output_tail": deque(maxlen=40),
        "stop_event": stop_event,
    }
    with TUNNELS_LOCK:
        TUNNELS[box_id] = entry

    threading.Thread(target=_supervisor_loop, args=(box_id, port, stop_event), daemon=True).start()

    for _ in range(18):
        time.sleep(0.25)
        snap = _snapshot_tunnel(box_id)
        if snap and (snap.get("url") or snap.get("last_error")):
            break

    add_log("INFO", "cloudflared", f"{'Re-tunneled' if is_retunnel else 'Started'} quick tunnel {box_id}:{port}")
    return _snapshot_tunnel(box_id) or {}


def stop_cf_tunnel(box_id: str) -> dict | None:
    with TUNNELS_LOCK:
        entry = TUNNELS.get(box_id)
        if not entry:
            return None
        entry["active"] = False
        entry["status"] = "stopped"
        if entry.get("stop_event"):
            entry["stop_event"].set()
        proc = entry.get("proc")

    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    add_log("INFO", "cloudflared", f"Stopped quick tunnel for {box_id}")
    return _snapshot_tunnel(box_id)


HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Prized Dev Box Manager</title>
  <style>
    :root {
      --bg: #0f172a; --card: #1e293b; --border: #334155; --text: #f8fafc;
      --muted: #94a3b8; --green: #22c55e; --red: #ef4444; --blue: #3b82f6;
      --amber: #f59e0b; --cyan: #06b6d4; --slate: #475569;
    }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    body { margin: 0; background: var(--bg); color: var(--text); display: flex; justify-content: center; padding: 36px 16px; }
    .container { width: 100%; max-width: 1120px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 22px; margin-bottom: 20px; }
    .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; gap: 12px; flex-wrap: wrap; }
    h1 { margin: 0; font-size: 1.35rem; }
    h2 { margin: 0; font-size: 1.05rem; }
    .nav-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    .badge { display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 0.74rem; font-weight: 600; text-transform: uppercase; background: #334155; color: var(--muted); }
    .badge.running { background: rgba(34, 197, 94, 0.15); color: var(--green); border: 1px solid rgba(34, 197, 94, 0.4); }
    .badge.stopped { background: rgba(239, 68, 68, 0.15); color: var(--red); border: 1px solid rgba(239, 68, 68, 0.4); }
    .badge.prized { background: rgba(6, 182, 212, 0.15); color: #22d3ee; border: 1px solid rgba(6, 182, 212, 0.4); }
    .row-input { display: flex; gap: 10px; margin-bottom: 14px; flex-wrap: wrap; align-items: center; }
    input { padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--bg); color: var(--text); font-size: 0.92rem; flex: 1; min-width: 180px; }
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
    pre { background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 14px; overflow-x: auto; font-size: 0.84rem; color: #e2e8f0; margin: 0; white-space: pre-wrap; word-break: break-word; max-height: 260px; }
    .meta { font-size: 0.8rem; color: var(--muted); }
    .warn { color: #fbbf24; font-size: 0.82rem; margin-top: 8px; }
    .url-banner { display: none; margin-bottom: 12px; padding: 10px 14px; border-radius: 8px; background: rgba(6, 182, 212, 0.12); border: 1px solid rgba(6, 182, 212, 0.45); align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
    .url-banner a { color: #22d3ee; font-weight: 600; text-decoration: none; }
    #tunnelCard { display: none; border-color: rgba(6, 182, 212, 0.55); }
    #terminalCard { display: none; border-color: rgba(245, 158, 11, 0.5); }
    .term-screen { background: #020617; border: 1px solid #1e293b; border-radius: 8px; padding: 14px; height: 260px; overflow-y: auto; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.85rem; line-height: 1.45; color: #e2e8f0; white-space: pre-wrap; word-break: break-word; margin-bottom: 12px; }
    .term-cmd-line { color: #4ade80; font-weight: 600; }
    .term-err-line { color: #f87171; }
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
          <h1>Prized Dev Box Manager</h1>
          <div class="meta">
            <span class="badge prized">Prized Dev</span>
            API: <span class="mono">{{ api_url }}</span> &middot;
            Edge: <span id="edgeLabel" class="mono">{{ edge_url or 'pending /me' }}</span> &middot;
            Runway: <span id="runwayLabel" class="mono">—</span>
          </div>
        </div>
        <div class="nav-actions">
          <a class="btn-link btn-ghost" href="/logs">Debugger (/logs)</a>
          <button id="refreshBtn" class="btn-status" onclick="loadBoxes()">Refresh Boxes</button>
        </div>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr><th>Hostname</th><th>Box ID</th><th>State</th><th>Details</th><th>Actions</th></tr>
          </thead>
          <tbody id="vmTableBody">
            <tr><td colspan="5" class="meta">Loading Prized Dev boxes from /api/v1/me...</td></tr>
          </tbody>
        </table>
      </div>
      <div id="providerWarnings" class="warn"></div>
    </div>

    <div id="tunnelCard" class="card">
      <div class="header">
        <div>
          <h2>Cloudflare Quick Tunnel &mdash; <span id="tunnelTargetLabel" class="mono">none</span></h2>
          <div class="meta">Exposes any local port via <span class="mono">trycloudflare.com</span> with automatic restart &amp; keep-alive</div>
        </div>
        <button class="btn-ghost" onclick="closeTunnelCard()">Hide</button>
      </div>

      <div class="row-input">
        <input id="tunnelPortInput" class="port-input" type="number" min="1" max="65535" value="8080" placeholder="Port" />
        <button class="btn-tunnel" onclick="startOrUpdateTunnel(false)">Start Quick Tunnel</button>
        <button class="btn-start" onclick="startOrUpdateTunnel(true)">Re-Tunnel</button>
        <button class="btn-stop" onclick="stopTunnel()">Stop</button>
        <button class="btn-ghost" onclick="refreshTunnelStatus()">Status</button>
      </div>

      <div id="tunnelUrlBanner" class="url-banner">
        <span>Live URL: <a id="tunnelUrlLink" href="#" target="_blank" rel="noopener noreferrer" class="mono"></a></span>
        <button class="btn-ghost" onclick="copyTunnelUrl()">Copy URL</button>
      </div>

      <pre id="tunnelStatusBox">Select a Prized Dev box and port to start a Quick Tunnel.</pre>
    </div>

    <div id="terminalCard" class="card">
      <div class="header">
        <div>
          <h2>Commands &mdash; <span id="termTargetLabel" class="mono">none</span></h2>
          <div class="meta">Queries recent commands via <span class="mono">/boxes/{id}/commands</span> or sends edge exec when configured</div>
        </div>
        <div class="cell-actions">
          <button class="btn-ghost" onclick="loadBoxCommands()">History</button>
          <button class="btn-ghost" onclick="clearTerminal()">Clear</button>
          <button class="btn-stop" onclick="closeTerminal()">Close</button>
        </div>
      </div>

      <div id="termScreen" class="term-screen"></div>

      <form class="term-prompt" onsubmit="runTerminalCommand(event)">
        <span>$</span>
        <input id="termInput" type="text" placeholder="Type a command to execute on edge (or click History)..." autocomplete="off" />
        <button id="termRunBtn" type="submit" class="btn-term">Run</button>
      </form>
    </div>

    <div class="card">
      <div class="header"><h2>Direct Box Control &amp; Bookmark</h2></div>
      <div class="row-input">
        <input id="boxId" type="text" placeholder="Enter Prized Dev Box ID" />
        <input id="boxName" type="text" placeholder="Optional label (for Save ID)" style="max-width: 220px;" />
        <button class="btn-ghost" onclick="saveBoxId()">Save ID</button>
        <button class="btn-start" onclick="sendAction('wake')">Wake</button>
        <button class="btn-status" onclick="sendAction('status')">Inspect</button>
        <button class="btn-term" onclick="openTerminalFromBar()">&gt;_ Commands</button>
        <button class="btn-tunnel" onclick="openTunnelFromBar()">Tunnel</button>
      </div>
      <pre id="output">Ready.</pre>
    </div>
  </div>

  <script>
    let activeTerm = { id: null, name: null };
    let activeTunnel = { id: null, name: null, url: null };
    let tunnelPollTimer = null;
    let cmdHistory = [];
    let historyIdx = -1;
    let isLoadingBoxes = false;

    function escapeHtml(val) {
      return String(val ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }

    function statusBadgeHtml(rawStatus) {
      const s = String(rawStatus || 'unknown');
      const low = s.toLowerCase();
      let cls = 'badge';
      if (low.includes('run') || low.includes('active') || low.includes('ready') || low.includes('wake')) cls += ' running';
      else if (low.includes('stop') || low.includes('sleep') || low.includes('off') || low.includes('exit')) cls += ' stopped';
      return `<span class="${cls}">${escapeHtml(s)}</span>`;
    }

    function renderBoxRows(boxes) {
      const tbody = document.getElementById('vmTableBody');
      if (!Array.isArray(boxes) || boxes.length === 0) {
        tbody.innerHTML = '<tr><td colspan="5" class="meta">No boxes returned by /api/v1/me. Save a Box ID below or check <a href="/logs" style="color:#60a5fa;">/logs</a>.</td></tr>';
        return;
      }
      tbody.innerHTML = boxes.map(box => {
        const id = box.id || '';
        const name = box.name || id || 'Unnamed';
        const status = box.status || 'unknown';
        const details = box.details || '—';
        return `
          <tr>
            <td><strong>${escapeHtml(name)}</strong></td>
            <td class="mono">${escapeHtml(id)}</td>
            <td>${statusBadgeHtml(status)}</td>
            <td class="meta">${escapeHtml(details)}</td>
            <td>
              <div class="cell-actions">
                <button class="btn-start" onclick="sendAction('wake', '${escapeHtml(id)}')">Wake</button>
                <button class="btn-ghost" onclick="sendAction('status', '${escapeHtml(id)}')">Inspect</button>
                <button class="btn-term" onclick="openTerminal('${escapeHtml(id)}', '${escapeHtml(name)}')">&gt;_ Commands</button>
                <button class="btn-tunnel" onclick="openTunnel('${escapeHtml(id)}', '${escapeHtml(name)}')">Tunnel</button>
              </div>
            </td>
          </tr>
        `;
      }).join('');
    }

    function updateTunnelBanner(tunnel) {
      const banner = document.getElementById('tunnelUrlBanner');
      const link = document.getElementById('tunnelUrlLink');
      if (tunnel && tunnel.url) {
        activeTunnel.url = tunnel.url;
        link.href = tunnel.url;
        link.textContent = tunnel.url;
        banner.style.display = 'flex';
      } else {
        activeTunnel.url = null;
        banner.style.display = 'none';
      }
    }

    async function copyTunnelUrl() {
      if (!activeTunnel.url) return;
      try { await navigator.clipboard.writeText(activeTunnel.url); }
      catch { prompt('Copy Quick Tunnel URL:', activeTunnel.url); }
    }

    async function loadBoxes() {
      if (isLoadingBoxes) return;
      isLoadingBoxes = true;
      const refreshBtn = document.getElementById('refreshBtn');
      const tbody = document.getElementById('vmTableBody');
      const warnBox = document.getElementById('providerWarnings');
      refreshBtn.disabled = true;
      tbody.innerHTML = '<tr><td colspan="5" class="meta">Loading Prized Dev boxes from /api/v1/me...</td></tr>';
      warnBox.innerHTML = '';

      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 12000);
      try {
        const res = await fetch('/api/vms', { signal: controller.signal });
        const text = await res.text();
        const data = text ? JSON.parse(text) : {};
        if (data.edge_url) document.getElementById('edgeLabel').textContent = data.edge_url;
        if (data.billing && typeof data.billing.runwayHours === 'number') {
          document.getElementById('runwayLabel').textContent = `${data.billing.runwayHours.toFixed(1)}h`;
        }
        renderBoxRows(data.vms || []);
        const notices = [];
        if (Array.isArray(data.errors) && data.errors.length > 0) notices.push(...data.errors);
        if (typeof data.duration_ms === 'number') notices.push(`Latency: ${data.duration_ms}ms`);
        warnBox.innerHTML = notices.map(n => `<div>${escapeHtml(n)}</div>`).join('');
      } catch (err) {
        const msg = err.name === 'AbortError' ? 'Request timed out after 12s' : err.message;
        tbody.innerHTML = `<tr><td colspan="5" style="color:#ef4444;">Failed to load boxes: ${escapeHtml(msg)}</td></tr>`;
      } finally {
        clearTimeout(timeoutId);
        refreshBtn.disabled = false;
        isLoadingBoxes = false;
      }
    }

    async function saveBoxId() {
      const id = document.getElementById('boxId').value.trim();
      const name = document.getElementById('boxName').value.trim();
      const output = document.getElementById('output');
      if (!id) { output.textContent = 'Error: Enter a Box ID to save.'; return; }
      const res = await fetch('/api/vms/bookmark', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id, name }) });
      output.textContent = JSON.stringify(await res.json(), null, 2);
      await loadBoxes();
    }

    async function sendAction(action, targetId = null) {
      const input = document.getElementById('boxId');
      const boxId = (targetId || input.value).trim();
      const output = document.getElementById('output');
      if (!boxId) { output.textContent = 'Error: Please enter or select a Box ID.'; return; }
      input.value = boxId;
      output.textContent = `[prized] Running '${action}' on ${boxId}...`;
      try {
        const res = await fetch(`/api/vm/${action}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ box_id: boxId }) });
        output.textContent = JSON.stringify(await res.json(), null, 2);
        await loadBoxes();
      } catch (err) { output.textContent = 'Request failed: ' + err.message; }
    }

    function openTunnelFromBar() {
      const id = document.getElementById('boxId').value.trim();
      if (!id) { document.getElementById('output').textContent = 'Error: Enter a Prized Dev Box ID first.'; return; }
      openTunnel(id, id);
    }

    function openTunnel(id, name) {
      activeTunnel = { id, name, url: null };
      document.getElementById('boxId').value = id;
      document.getElementById('tunnelTargetLabel').textContent = `${name} (${id})`;
      document.getElementById('tunnelCard').style.display = 'block';
      refreshTunnelStatus();
      if (tunnelPollTimer) clearInterval(tunnelPollTimer);
      tunnelPollTimer = setInterval(refreshTunnelStatus, 4000);
    }

    function closeTunnelCard() {
      document.getElementById('tunnelCard').style.display = 'none';
      if (tunnelPollTimer) { clearInterval(tunnelPollTimer); tunnelPollTimer = null; }
    }

    async function startOrUpdateTunnel(retunnel = false) {
      if (!activeTunnel.id) return;
      const port = parseInt(document.getElementById('tunnelPortInput').value, 10);
      const box = document.getElementById('tunnelStatusBox');
      if (!port || port < 1 || port > 65535) { box.textContent = 'Error: Enter a valid port (1-65535).'; return; }
      box.textContent = `${retunnel ? 'Re-tunneling' : 'Starting'} Quick Tunnel on port ${port}...`;
      const endpoint = retunnel ? '/api/prized/tunnel/retunnel' : '/api/prized/tunnel/start';
      const res = await fetch(endpoint, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ box_id: activeTunnel.id, port }) });
      const data = await res.json();
      updateTunnelBanner(data.tunnel);
      box.textContent = JSON.stringify(data, null, 2);
    }

    async function stopTunnel() {
      if (!activeTunnel.id) return;
      const res = await fetch('/api/prized/tunnel/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ box_id: activeTunnel.id }) });
      const data = await res.json();
      updateTunnelBanner(data.tunnel);
      document.getElementById('tunnelStatusBox').textContent = JSON.stringify(data, null, 2);
    }

    async function refreshTunnelStatus() {
      if (!activeTunnel.id) return;
      const res = await fetch(`/api/prized/tunnel/status?box_id=${encodeURIComponent(activeTunnel.id)}`);
      const data = await res.json();
      if (data.tunnel && data.tunnel.port) document.getElementById('tunnelPortInput').value = data.tunnel.port;
      updateTunnelBanner(data.tunnel);
      document.getElementById('tunnelStatusBox').textContent = JSON.stringify(data, null, 2);
    }

    function openTerminalFromBar() {
      const id = document.getElementById('boxId').value.trim();
      if (!id) { document.getElementById('output').textContent = 'Error: Enter a Prized Dev Box ID first.'; return; }
      openTerminal(id, id);
    }

    function openTerminal(id, name) {
      activeTerm = { id, name };
      document.getElementById('boxId').value = id;
      document.getElementById('termTargetLabel').textContent = `${name} (${id})`;
      document.getElementById('terminalCard').style.display = 'block';
      document.getElementById('termScreen').innerHTML = `<div class="meta">Box <strong>${escapeHtml(id)}</strong> selected. Loading command history...</div>\n`;
      loadBoxCommands();
      document.getElementById('termInput').focus();
    }

    function closeTerminal() { document.getElementById('terminalCard').style.display = 'none'; }
    function clearTerminal() { document.getElementById('termScreen').innerHTML = ''; }
    function appendTerminalLine(htmlContent) {
      const screen = document.getElementById('termScreen');
      screen.insertAdjacentHTML('beforeend', htmlContent + '\n');
      screen.scrollTop = screen.scrollHeight;
    }

    async function loadBoxCommands() {
      if (!activeTerm.id) return;
      const res = await fetch(`/api/vm/commands?box_id=${encodeURIComponent(activeTerm.id)}`);
      const data = await res.json();
      appendTerminalLine(data.ok ? escapeHtml(JSON.stringify(data.commands, null, 2)) : `<span class="term-err-line">${escapeHtml(data.error)}</span>`);
    }

    async function runTerminalCommand(event) {
      event.preventDefault();
      if (!activeTerm.id) return;
      const input = document.getElementById('termInput');
      const runBtn = document.getElementById('termRunBtn');
      const command = input.value.trim();
      if (!command) return;
      cmdHistory.push(command); historyIdx = cmdHistory.length;
      input.value = ''; input.disabled = true; runBtn.disabled = true;
      appendTerminalLine(`<span class="term-cmd-line">$ ${escapeHtml(command)}</span>`);
      try {
        const res = await fetch('/api/vm/exec', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ box_id: activeTerm.id, command }) });
        const data = await res.json();
        if (!data.ok) appendTerminalLine(`<span class="term-err-line">${escapeHtml(data.error || 'Command failed')}</span>`);
        else appendTerminalLine(escapeHtml(data.stdout || data.stderr || JSON.stringify(data.raw, null, 2)));
      } finally {
        input.disabled = false; runBtn.disabled = false; input.focus();
      }
    }

    document.getElementById('termInput').addEventListener('keydown', (e) => {
      if (e.key === 'ArrowUp' && cmdHistory.length > 0) { e.preventDefault(); historyIdx = Math.max(0, historyIdx - 1); e.target.value = cmdHistory[historyIdx] || ''; }
      else if (e.key === 'ArrowDown' && cmdHistory.length > 0) { e.preventDefault(); historyIdx = Math.min(cmdHistory.length, historyIdx + 1); e.target.value = cmdHistory[historyIdx] || ''; }
    });

    window.addEventListener('DOMContentLoaded', loadBoxes);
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
  <title>Debug Logs — Prized Dev Box Manager</title>
  <style>
    * { box-sizing: border-box; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    body { margin: 0; background: #020617; color: #e2e8f0; padding: 20px; }
    .top { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
    h1 { margin: 0; font-size: 1.15rem; }
    a, button { background: #1e293b; color: #f8fafc; border: 1px solid #334155; border-radius: 6px; padding: 7px 12px; text-decoration: none; cursor: pointer; font-size: 0.85rem; }
    .entry { border: 1px solid #1e293b; border-left: 4px solid #3b82f6; background: #0f172a; border-radius: 6px; padding: 12px; margin-bottom: 10px; }
    .entry.WARN { border-left-color: #f59e0b; }
    .entry.ERROR, .entry.CRITICAL { border-left-color: #ef4444; }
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
    function esc(v) { return String(v ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
    async function loadLogs() {
      const data = await (await fetch('/api/logs')).json();
      const box = document.getElementById('list');
      box.innerHTML = data.logs.length ? data.logs.map(l => `
        <div class="entry ${esc(l.level)}">
          <div class="meta">${esc(l.time)} &middot; ${esc(l.level)} &middot; ${esc(l.source)}</div>
          <div class="msg">${esc(l.message)}</div>
          ${l.detail ? `<pre>${esc(l.detail)}</pre>` : ''}
        </div>
      `).join('') : '<div class="meta">No logs yet.</div>';
    }
    async function clearLogs() { await fetch('/api/logs/clear', { method: 'POST' }); loadLogs(); }
    loadLogs(); setInterval(loadLogs, 3000);
  </script>
</body>
</html>
"""


def http_json(method: str, url: str, body: dict | None = None, extra_headers: dict | None = None):
    headers = {"Authorization": f"Bearer {PRIZED_API_KEY}", "Content-Type": "application/json", "Accept": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    data_bytes = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            ms = int((time.monotonic() - t0) * 1000)
            add_log("INFO", "http", f"{method} {url} -> {resp.status} ({ms}ms)", raw[:1000])
            return json.loads(raw) if raw else {"message": "Success"}
    except urllib.error.HTTPError as exc:
        ms = int((time.monotonic() - t0) * 1000)
        detail = exc.read().decode("utf-8", errors="replace").strip()
        add_log("ERROR", "http", f"{method} {url} -> HTTP {exc.code} ({ms}ms)", f"{detail[:1200]}\n\n{traceback.format_exc()}")
        raise RuntimeError(f"HTTP {exc.code}: {detail[:180]}") from exc
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        add_log("ERROR", "http", f"{method} {url} FAILED ({ms}ms): {exc}", traceback.format_exc())
        raise RuntimeError(f"Connection failed: {exc}") from exc


def api_call(method: str, path: str, body: dict | None = None, idempotent: bool = False):
    extra = {"Idempotency-Key": str(uuid.uuid4())} if idempotent else None
    return http_json(method, f"{PRIZED_API_URL}{path}", body=body, extra_headers=extra)


def extract_items(payload) -> list[dict]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("boxes", "items", "shares", "commands", "data", "results"):
            if isinstance(payload.get(key), list):
                return payload[key]
        if isinstance(payload.get("data"), dict):
            return extract_items(payload["data"])
    return []


def format_box_details(box: dict) -> str:
    vitals = box.get("vitals") if isinstance(box.get("vitals"), dict) else {}
    parts = [
        box.get("region"),
        box.get("instanceType"),
        box.get("boxIp"),
        f"{box['diskGb']}GB" if box.get("diskGb") else "",
        f"CPU {vitals['cpu_pct']}%" if vitals.get("cpu_pct") is not None else "",
        f"MEM {vitals['mem_pct']}%" if vitals.get("mem_pct") is not None else "",
        f"user={box['loginUser']}" if box.get("loginUser") else "",
    ]
    return " · ".join(str(p) for p in parts if p) or "—"


def fetch_me_and_boxes() -> tuple[list[dict], str, dict | None]:
    me = api_call("GET", "/me")
    edge_url = ""
    billing = me.get("billing") if isinstance(me, dict) and isinstance(me.get("billing"), dict) else None
    if isinstance(me, dict) and isinstance(me.get("edge"), dict) and me["edge"].get("url"):
        edge_url = str(me["edge"]["url"]).rstrip("/")
        set_cached_edge_url(edge_url)
    boxes = [
        {
            "id": b.get("id") or b.get("boxId") or "",
            "name": b.get("hostname") or b.get("name") or b.get("id") or "Unnamed",
            "status": b.get("observedState") or b.get("desiredState") or b.get("status") or "unknown",
            "details": format_box_details(b),
        }
        for b in extract_items(me)
    ]
    return boxes, edge_url or get_edge_url(), billing


@app.before_request
def log_incoming_request():
    if request.path not in ("/api/logs", "/favicon.ico"):
        add_log("INFO", "req", f"{request.method} {request.path} from {request.remote_addr}")


@app.errorhandler(Exception)
def handle_unhandled_exception(exc: Exception):
    tb = traceback.format_exc()
    add_log("CRITICAL", "flask", f"Unhandled error on {request.method} {request.path}: {exc}", tb)
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": str(exc), "trace_at": "/logs"}), 500
    return f"<pre>{tb}</pre>", 500


@app.get("/")
def index():
    return render_template_string(HTML_TEMPLATE, api_url=PRIZED_API_URL, edge_url=get_edge_url())


@app.get("/favicon.ico")
def favicon():
    return "", 204


@app.get("/logs")
def logs_page():
    return render_template_string(LOGS_HTML_TEMPLATE)


@app.get("/api/logs")
def api_logs():
    with DEBUG_LOGS_LOCK:
        items = list(DEBUG_LOGS)
    return jsonify({"ok": True, "count": len(items), "logs": items})


@app.get("/api/logs/download")
def api_logs_download():
    content = ""
    if os.path.exists(LOG_FILE_PATH):
        with open(LOG_FILE_PATH, "r", encoding="utf-8", errors="replace") as fh:
            content = fh.read()
    return Response(content, mimetype="text/plain; charset=utf-8", headers={"Content-Disposition": "attachment; filename=app_debug.log"})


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


@app.get("/api/vms")
def list_boxes():
    t0 = time.monotonic()
    errors, boxes, edge_url, billing = [], [], get_edge_url(), None
    try:
        boxes, edge_url, billing = fetch_me_and_boxes()
    except Exception as exc:
        add_log("ERROR", "vms", f"GET /me failed: {exc}", traceback.format_exc())
        errors.append(f"Prized /me: {exc}")

    seen = {b.get("id") for b in boxes if b.get("id")}
    for bm in load_bookmarks():
        if bm.get("id") and bm["id"] not in seen:
            boxes.append(bm)
    return jsonify({
        "ok": True,
        "vms": boxes,
        "edge_url": edge_url,
        "billing": billing,
        "errors": errors,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    })


@app.post("/api/vms/bookmark")
def api_bookmark_box():
    payload = request.get_json(silent=True) or {}
    box_id = (payload.get("id") or "").strip()
    if not box_id:
        return jsonify({"ok": False, "error": "id is required"}), 400
    return jsonify({"ok": True, "bookmarks": save_bookmark(box_id, (payload.get("name") or "").strip())})


@app.post("/api/vm/<action>")
def box_action(action: str):
    payload = request.get_json(silent=True) or {}
    box_id = (payload.get("box_id") or "").strip()
    if not box_id:
        return jsonify({"ok": False, "error": "box_id is required"}), 400
    try:
        if action == "status":
            result = api_call("GET", f"/boxes/{box_id}")
        elif action == "wake":
            result = api_call("POST", f"/boxes/{box_id}/wake", idempotent=True)
        else:
            return jsonify({"ok": False, "error": f"Unsupported action '{action}'"}), 400
        return jsonify({"ok": True, "action": action, "box_id": box_id, "result": result})
    except Exception as exc:
        return jsonify({"ok": False, "action": action, "box_id": box_id, "error": str(exc)}), 500


@app.get("/api/vm/commands")
def vm_commands():
    box_id = (request.args.get("box_id") or "").strip()
    if not box_id:
        return jsonify({"ok": False, "error": "box_id is required"}), 400
    try:
        raw = api_call("GET", f"/boxes/{box_id}/commands")
        return jsonify({"ok": True, "commands": extract_items(raw) or raw})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.post("/api/vm/exec")
def vm_exec():
    payload = request.get_json(silent=True) or {}
    box_id = (payload.get("box_id") or "").strip()
    command = (payload.get("command") or "").strip()
    if not box_id or not command:
        return jsonify({"ok": False, "error": "box_id and command are required"}), 400
    edge_url = get_edge_url()
    if not edge_url:
        return jsonify({"ok": False, "error": "No edge.url from /api/v1/me (set PRIZED_EDGE_URL)."}), 400
    try:
        raw = http_json("POST", f"{edge_url}/v1/box/{box_id}/exec", body={"command": command, "cmd": command})
        return jsonify({"ok": True, "stdout": str(raw.get("stdout") or raw.get("output") or ""), "stderr": str(raw.get("stderr") or ""), "raw": raw})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.post("/api/prized/tunnel/start")
def api_tunnel_start():
    payload = request.get_json(silent=True) or {}
    box_id = (payload.get("box_id") or "").strip()
    try:
        port = int(payload.get("port"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Valid numeric port is required"}), 400
    if not box_id or not (1 <= port <= 65535):
        return jsonify({"ok": False, "error": "box_id and port (1-65535) are required"}), 400
    return jsonify({"ok": True, "tunnel": start_cf_tunnel(box_id, port, False)})


@app.post("/api/prized/tunnel/retunnel")
def api_tunnel_retunnel():
    payload = request.get_json(silent=True) or {}
    box_id = (payload.get("box_id") or "").strip()
    try:
        port = int(payload.get("port"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Valid numeric port is required"}), 400
    if not box_id or not (1 <= port <= 65535):
        return jsonify({"ok": False, "error": "box_id and port (1-65535) are required"}), 400
    return jsonify({"ok": True, "action": "retunnel", "tunnel": start_cf_tunnel(box_id, port, True)})


@app.post("/api/prized/tunnel/stop")
def api_tunnel_stop():
    payload = request.get_json(silent=True) or {}
    box_id = (payload.get("box_id") or "").strip()
    if not box_id:
        return jsonify({"ok": False, "error": "box_id is required"}), 400
    return jsonify({"ok": True, "tunnel": stop_cf_tunnel(box_id)})


@app.get("/api/prized/tunnel/status")
def api_tunnel_status():
    box_id = (request.args.get("box_id") or "").strip()
    if not box_id:
        return jsonify({"ok": False, "error": "box_id query parameter is required"}), 400
    return jsonify({"ok": True, "tunnel": _snapshot_tunnel(box_id)})


if __name__ == "__main__":
    add_log("INFO", "startup", f"Starting Prized Dev Box Manager (api={PRIZED_API_URL}, edge={PRIZED_EDGE_URL})")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), threaded=True)
