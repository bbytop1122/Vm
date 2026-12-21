#!/usr/bin/env python3
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from flask import Flask, Response, jsonify, render_template_string, request

app = Flask(__name__)

# --- API Credentials & Endpoints (override via env vars recommended) ---
INSTABOX_API_URL = os.environ.get("INSTABOX_API_URL", "https://api.instabox.sh").rstrip("/")
INSTABOX_API_KEY = os.environ.get(
    "INSTABOX_API_KEY",
    "ibk_bjr2n7wgybkeqyf4xbstgbhbn5dzwpfvlrbnyqpijsvctfey3rwq",
)

ZODE_API_URL = os.environ.get("ZODE_API_URL", "https://api.zode.dev").rstrip("/")
ZODE_API_KEY = os.environ.get(
    "ZODE_API_KEY",
    "zode_tok_4da44df76732e908039151065d096b9fe3fa945a683168b5c3bdeeb4d230d032",
)

PRIZED_API_URL = os.environ.get("PRIZED_API_URL", "https://api.prized.dev").rstrip("/")
PRIZED_API_KEY = os.environ.get(
    "PRIZED_API_KEY",
    "dcp_eebe97a7e6921ff2939d40db5953f0c9995699c8e6063e56",
)

HTTP_TIMEOUT_SEC = float(os.environ.get("HTTP_TIMEOUT_SEC", "6"))
KEEPALIVE_INTERVAL_SEC = int(os.environ.get("TUNNEL_KEEPALIVE_SEC", "20"))
LOG_FILE_PATH = os.environ.get("DEBUG_LOG_FILE", "app_debug.log")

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


# --- Keep-Alive Tunnel Registry ---
TUNNELS_LOCK = threading.Lock()
TUNNELS: dict[str, dict] = {}

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Unified VM Manager (InstaBox + Zode + Prized Dev)</title>
  <style>
    :root {
      --bg: #0f172a;
      --card: #1e293b;
      --border: #334155;
      --text: #f8fafc;
      --muted: #94a3b8;
      --green: #22c55e;
      --red: #ef4444;
      --blue: #3b82f6;
      --amber: #f59e0b;
      --purple: #a855f7;
      --cyan: #06b6d4;
      --slate: #475569;
    }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      display: flex; justify-content: center; padding: 36px 16px;
    }
    .container { width: 100%; max-width: 1120px; }
    .card {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 12px; padding: 22px; margin-bottom: 20px;
    }
    .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; gap: 12px; flex-wrap: wrap; }
    h1 { margin: 0; font-size: 1.35rem; }
    h2 { margin: 0; font-size: 1.05rem; }
    .nav-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    .badge {
      display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 0.74rem; font-weight: 600;
      text-transform: uppercase; background: #334155; color: var(--muted);
    }
    .badge.running { background: rgba(34, 197, 94, 0.15); color: var(--green); border: 1px solid rgba(34, 197, 94, 0.4); }
    .badge.stopped { background: rgba(239, 68, 68, 0.15); color: var(--red); border: 1px solid rgba(239, 68, 68, 0.4); }
    .badge.instabox { background: rgba(59, 130, 246, 0.15); color: #60a5fa; border: 1px solid rgba(59, 130, 246, 0.4); }
    .badge.zode { background: rgba(168, 85, 247, 0.15); color: #c084fc; border: 1px solid rgba(168, 85, 247, 0.4); }
    .badge.prized { background: rgba(6, 182, 212, 0.15); color: #22d3ee; border: 1px solid rgba(6, 182, 212, 0.4); }
    .row-input { display: flex; gap: 10px; margin-bottom: 14px; flex-wrap: wrap; }
    select, input {
      padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border);
      background: var(--bg); color: var(--text); font-size: 0.92rem;
    }
    input { flex: 1; min-width: 200px; }
    input.port-input { flex: 0 0 130px; min-width: 110px; }
    button, a.btn-link {
      padding: 8px 13px; border: none; border-radius: 8px; font-weight: 600;
      font-size: 0.84rem; cursor: pointer; transition: opacity 0.15s; text-decoration: none; display: inline-flex; align-items: center;
    }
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
    pre {
      background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
      padding: 14px; overflow-x: auto; font-size: 0.84rem; color: #e2e8f0;
      margin: 0; white-space: pre-wrap; word-break: break-word; max-height: 260px;
    }
    .meta { font-size: 0.8rem; color: var(--muted); }
    .warn { color: #fbbf24; font-size: 0.82rem; margin-top: 8px; }
    #tunnelCard { display: none; border-color: rgba(6, 182, 212, 0.55); }
    #terminalCard { display: none; border-color: rgba(245, 158, 11, 0.5); }
    .term-screen {
      background: #020617; border: 1px solid #1e293b; border-radius: 8px;
      padding: 14px; height: 260px; overflow-y: auto;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.85rem; line-height: 1.45; color: #e2e8f0;
      white-space: pre-wrap; word-break: break-word; margin-bottom: 12px;
    }
    .term-cmd-line { color: #4ade80; font-weight: 600; }
    .term-err-line { color: #f87171; }
    .term-prompt {
      display: flex; align-items: center; gap: 8px;
      background: #020617; border: 1px solid var(--border); border-radius: 8px; padding: 6px 10px;
    }
    .term-prompt span { color: #4ade80; font-family: ui-monospace, monospace; font-weight: 700; }
    .term-prompt input {
      border: none; background: transparent; padding: 6px; margin: 0; outline: none;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.9rem;
    }
  </style>
</head>
<body>
  <div class="container">
    <div class="card">
      <div class="header">
        <div>
          <h1>Unified VM Manager</h1>
          <div class="meta">Connected providers: <strong>InstaBox</strong>, <strong>Zode Dev</strong> &amp; <strong>Prized Dev</strong></div>
        </div>
        <div class="nav-actions">
          <a class="btn-link btn-ghost" href="/logs">Debugger (/logs)</a>
          <button id="refreshBtn" class="btn-status" onclick="loadAllVms()">Refresh All VMs</button>
        </div>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Provider</th>
              <th>Name</th>
              <th>Machine / Box ID</th>
              <th>Status</th>
              <th>Details</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody id="vmTableBody">
            <tr><td colspan="6" class="meta">Loading instances from InstaBox, Zode &amp; Prized Dev...</td></tr>
          </tbody>
        </table>
      </div>
      <div id="providerWarnings" class="warn"></div>
    </div>

    <div id="tunnelCard" class="card">
      <div class="header">
        <div>
          <h2>Prized Dev Tunnel &mdash; <span id="tunnelTargetLabel" class="mono">none</span></h2>
          <div class="meta">Start a keep-alive tunnel on any port, auto-reconnect, or manually re-tunnel</div>
        </div>
        <button class="btn-ghost" onclick="closeTunnelCard()">Hide</button>
      </div>

      <div class="row-input">
        <input id="tunnelPortInput" class="port-input" type="number" min="1" max="65535" value="8080" placeholder="Port" />
        <button class="btn-tunnel" onclick="startOrUpdateTunnel(false)">Start Tunnel</button>
        <button class="btn-start" onclick="startOrUpdateTunnel(true)">Re-Tunnel</button>
        <button class="btn-stop" onclick="stopTunnel()">Stop Tunnel</button>
        <button class="btn-ghost" onclick="refreshTunnelStatus()">Refresh Status</button>
      </div>

      <pre id="tunnelStatusBox">Select a Prized Dev VM and enter a port to start a keep-alive tunnel.</pre>
    </div>

    <div id="terminalCard" class="card">
      <div class="header">
        <div>
          <h2>Terminal &mdash; <span id="termTargetLabel" class="mono">none</span></h2>
          <div class="meta">Execute remote commands on the selected VM / sandbox</div>
        </div>
        <div class="cell-actions">
          <button class="btn-ghost" onclick="clearTerminal()">Clear</button>
          <button class="btn-stop" onclick="closeTerminal()">Close</button>
        </div>
      </div>

      <div id="termScreen" class="term-screen"></div>

      <form class="term-prompt" onsubmit="runTerminalCommand(event)">
        <span>$</span>
        <input id="termInput" type="text" placeholder="Type a command (e.g. uname -a, ls -la, uptime) and press Enter..." autocomplete="off" />
        <button id="termRunBtn" type="submit" class="btn-term">Run</button>
      </form>
    </div>

    <div class="card">
      <div class="header">
        <h2>Direct Instance Control</h2>
      </div>
      <div class="row-input">
        <select id="providerSelect">
          <option value="instabox">InstaBox</option>
          <option value="zode">Zode Dev</option>
          <option value="prized">Prized Dev</option>
        </select>
        <input id="machineId" type="text" placeholder="Enter Machine / Sandbox ID" />
        <button class="btn-start" onclick="sendAction('start')">Start</button>
        <button class="btn-stop" onclick="sendAction('stop')">Stop</button>
        <button class="btn-ghost" onclick="sendAction('status')">Inspect</button>
        <button class="btn-term" onclick="openTerminalFromBar()">&gt;_ Terminal</button>
        <button class="btn-tunnel" onclick="openTunnelFromBar()">Tunnel</button>
      </div>
      <pre id="output">Ready.</pre>
    </div>
  </div>

  <script>
    let activeTerm = { provider: null, id: null, name: null };
    let activeTunnel = { id: null, name: null };
    let tunnelPollTimer = null;
    let cmdHistory = [];
    let historyIdx = -1;
    let isLoadingVms = false;

    function escapeHtml(val) {
      return String(val ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    function providerBadgeHtml(provider) {
      const p = String(provider || '').toLowerCase();
      if (p === 'zode') return '<span class="badge zode">Zode Dev</span>';
      if (p === 'prized') return '<span class="badge prized">Prized Dev</span>';
      return '<span class="badge instabox">InstaBox</span>';
    }

    function statusBadgeHtml(rawStatus) {
      const s = String(rawStatus || 'unknown');
      const low = s.toLowerCase();
      let cls = 'badge';
      if (low.includes('run') || low.includes('active') || low.includes('ready') || low.includes('start')) cls += ' running';
      else if (low.includes('stop') || low.includes('off') || low.includes('exit') || low.includes('pause')) cls += ' stopped';
      return `<span class="${cls}">${escapeHtml(s)}</span>`;
    }

    function renderVmRows(machines) {
      const tbody = document.getElementById('vmTableBody');
      if (!Array.isArray(machines) || machines.length === 0) {
        tbody.innerHTML = '<tr><td colspan="6" class="meta">No VMs or sandboxes found across InstaBox, Zode, or Prized Dev. Use Direct Instance Control or open <a href="/logs" style="color:#60a5fa;">/logs</a>.</td></tr>';
        return;
      }

      tbody.innerHTML = machines.map(vm => {
        const provider = vm.provider || 'instabox';
        const id = vm.id || '';
        const name = vm.name || id || 'Unnamed';
        const status = vm.status || 'unknown';
        const details = vm.details || '—';
        const tunnelBtn = provider === 'prized'
          ? `<button class="btn-tunnel" onclick="openTunnel('${escapeHtml(id)}', '${escapeHtml(name)}')">Tunnel</button>`
          : '';

        return `
          <tr>
            <td>${providerBadgeHtml(provider)}</td>
            <td><strong>${escapeHtml(name)}</strong></td>
            <td class="mono">${escapeHtml(id)}</td>
            <td>${statusBadgeHtml(status)}</td>
            <td class="meta">${escapeHtml(details)}</td>
            <td>
              <div class="cell-actions">
                <button class="btn-start" onclick="sendAction('start', '${escapeHtml(provider)}', '${escapeHtml(id)}')">Start</button>
                <button class="btn-stop" onclick="sendAction('stop', '${escapeHtml(provider)}', '${escapeHtml(id)}')">Stop</button>
                <button class="btn-ghost" onclick="sendAction('status', '${escapeHtml(provider)}', '${escapeHtml(id)}')">Inspect</button>
                <button class="btn-term" onclick="openTerminal('${escapeHtml(provider)}', '${escapeHtml(id)}', '${escapeHtml(name)}')">&gt;_ Terminal</button>
                ${tunnelBtn}
              </div>
            </td>
          </tr>
        `;
      }).join('');
    }

    async function loadAllVms() {
      if (isLoadingVms) return;
      isLoadingVms = true;

      const refreshBtn = document.getElementById('refreshBtn');
      const tbody = document.getElementById('vmTableBody');
      const warnBox = document.getElementById('providerWarnings');
      refreshBtn.disabled = true;
      tbody.innerHTML = '<tr><td colspan="6" class="meta">Refreshing VMs from InstaBox, Zode &amp; Prized Dev...</td></tr>';
      warnBox.textContent = '';

      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 12000);

      try {
        const res = await fetch('/api/vms', { signal: controller.signal });
        const text = await res.text();
        let data = {};
        try {
          data = text ? JSON.parse(text) : {};
        } catch {
          throw new Error(`Non-JSON response (HTTP ${res.status}): ${text.slice(0, 160)}`);
        }

        renderVmRows(data.machines || []);
        const notices = [];
        if (Array.isArray(data.errors) && data.errors.length > 0) notices.push(...data.errors);
        if (data.durations_ms) {
          notices.push(
            'Latency: ' + Object.entries(data.durations_ms).map(([k, v]) => `${k}=${v}ms`).join(', ')
          );
        }
        warnBox.innerHTML = notices.map(n => `<div>${escapeHtml(n)}</div>`).join('');
      } catch (err) {
        const msg = err.name === 'AbortError' ? 'Request timed out after 12s' : err.message;
        tbody.innerHTML = `<tr><td colspan="6" style="color:#ef4444;">Failed to load VMs: ${escapeHtml(msg)}</td></tr>`;
      } finally {
        clearTimeout(timeoutId);
        refreshBtn.disabled = false;
        isLoadingVms = false;
      }
    }

    async function sendAction(action, targetProvider = null, targetId = null) {
      const providerSel = document.getElementById('providerSelect');
      const input = document.getElementById('machineId');
      const provider = (targetProvider || providerSel.value).trim();
      const machineId = (targetId || input.value).trim();
      const output = document.getElementById('output');

      if (!machineId) {
        output.textContent = 'Error: Please enter or select a Machine / Sandbox ID.';
        return;
      }

      providerSel.value = provider;
      input.value = machineId;
      output.textContent = `[${provider}] Running '${action}' on ${machineId}...`;

      try {
        const res = await fetch(`/api/vm/${action}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ provider, machine_id: machineId })
        });
        const data = await res.json();
        output.textContent = JSON.stringify(data, null, 2);
        await loadAllVms();
      } catch (err) {
        output.textContent = 'Request failed: ' + err.message;
      }
    }

    function openTunnelFromBar() {
      const id = document.getElementById('machineId').value.trim();
      if (!id) {
        document.getElementById('output').textContent = 'Error: Enter a Prized Dev VM ID first.';
        return;
      }
      document.getElementById('providerSelect').value = 'prized';
      openTunnel(id, id);
    }

    function openTunnel(id, name) {
      activeTunnel = { id, name };
      document.getElementById('providerSelect').value = 'prized';
      document.getElementById('machineId').value = id;
      document.getElementById('tunnelTargetLabel').textContent = `${name} (${id})`;
      document.getElementById('tunnelCard').style.display = 'block';
      refreshTunnelStatus();
      if (tunnelPollTimer) clearInterval(tunnelPollTimer);
      tunnelPollTimer = setInterval(refreshTunnelStatus, 10000);
    }

    function closeTunnelCard() {
      document.getElementById('tunnelCard').style.display = 'none';
      if (tunnelPollTimer) {
        clearInterval(tunnelPollTimer);
        tunnelPollTimer = null;
      }
    }

    async function startOrUpdateTunnel(retunnel = false) {
      if (!activeTunnel.id) return;
      const port = parseInt(document.getElementById('tunnelPortInput').value, 10);
      const box = document.getElementById('tunnelStatusBox');
      if (!port || port < 1 || port > 65535) {
        box.textContent = 'Error: Please enter a valid port between 1 and 65535.';
        return;
      }
      box.textContent = `${retunnel ? 'Re-tunneling' : 'Starting keep-alive tunnel'} for ${activeTunnel.id} on port ${port}...`;
      try {
        const endpoint = retunnel ? '/api/prized/tunnel/retunnel' : '/api/prized/tunnel/start';
        const res = await fetch(endpoint, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ machine_id: activeTunnel.id, port })
        });
        const data = await res.json();
        box.textContent = JSON.stringify(data, null, 2);
      } catch (err) {
        box.textContent = 'Tunnel request error: ' + err.message;
      }
    }

    async function stopTunnel() {
      if (!activeTunnel.id) return;
      const box = document.getElementById('tunnelStatusBox');
      try {
        const res = await fetch('/api/prized/tunnel/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ machine_id: activeTunnel.id })
        });
        const data = await res.json();
        box.textContent = JSON.stringify(data, null, 2);
      } catch (err) {
        box.textContent = 'Stop tunnel error: ' + err.message;
      }
    }

    async function refreshTunnelStatus() {
      if (!activeTunnel.id) return;
      const box = document.getElementById('tunnelStatusBox');
      try {
        const res = await fetch(`/api/prized/tunnel/status?machine_id=${encodeURIComponent(activeTunnel.id)}`);
        const data = await res.json();
        if (data.tunnel && data.tunnel.port) {
          document.getElementById('tunnelPortInput').value = data.tunnel.port;
        }
        box.textContent = JSON.stringify(data, null, 2);
      } catch (err) {
        box.textContent = 'Status check failed: ' + err.message;
      }
    }

    function openTerminalFromBar() {
      const provider = document.getElementById('providerSelect').value.trim();
      const id = document.getElementById('machineId').value.trim();
      if (!id) {
        document.getElementById('output').textContent = 'Error: Enter a Machine / Sandbox ID first.';
        return;
      }
      openTerminal(provider, id, id);
    }

    function openTerminal(provider, id, name) {
      activeTerm = { provider, id, name };
      document.getElementById('providerSelect').value = provider;
      document.getElementById('machineId').value = id;
      document.getElementById('termTargetLabel').textContent = `${provider.toUpperCase()} / ${name} (${id})`;
      document.getElementById('terminalCard').style.display = 'block';

      const screen = document.getElementById('termScreen');
      screen.innerHTML = `<div class="meta">Connected to ${escapeHtml(provider)} instance <strong>${escapeHtml(id)}</strong>. Enter a shell command below.</div>\n`;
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
      screen.insertAdjacentHTML('beforeend', htmlContent + '\n');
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
          body: JSON.stringify({
            provider: activeTerm.provider,
            machine_id: activeTerm.id,
            command
          })
        });
        const data = await res.json();
        if (!data.ok) {
          appendTerminalLine(`<span class="term-err-line">${escapeHtml(data.error || 'Command failed')}</span>`);
        } else {
          if (data.stdout) appendTerminalLine(escapeHtml(data.stdout));
          if (data.stderr) appendTerminalLine(`<span class="term-err-line">${escapeHtml(data.stderr)}</span>`);
          if (!data.stdout && !data.stderr) appendTerminalLine('<span class="meta">(no output)</span>');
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

    window.addEventListener('DOMContentLoaded', loadAllVms);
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
  <title>Debug Logs — Unified VM Manager</title>
  <style>
    * { box-sizing: border-box; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    body { margin: 0; background: #020617; color: #e2e8f0; padding: 20px; }
    .top { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
    h1 { margin: 0; font-size: 1.15rem; }
    a, button {
      background: #1e293b; color: #f8fafc; border: 1px solid #334155;
      border-radius: 6px; padding: 7px 12px; text-decoration: none; cursor: pointer; font-size: 0.85rem;
    }
    .entry { border: 1px solid #1e293b; border-left: 4px solid #3b82f6; background: #0f172a; border-radius: 6px; padding: 12px; margin-bottom: 10px; }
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
    function esc(v) {
      return String(v ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
    }
    async function loadLogs() {
      const res = await fetch('/api/logs');
      const data = await res.json();
      const box = document.getElementById('list');
      if (!data.logs.length) {
        box.innerHTML = '<div class="meta">No logs yet. Trigger /api/vms or an action on the dashboard.</div>';
        return;
      }
      box.innerHTML = data.logs.map(l => `
        <div class="entry ${esc(l.level)}">
          <div class="meta">${esc(l.time)} &middot; ${esc(l.level)} &middot; ${esc(l.source)}</div>
          <div class="msg">${esc(l.message)}</div>
          ${l.detail ? `<pre>${esc(l.detail)}</pre>` : ''}
        </div>
      `).join('');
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


def http_json(method: str, url: str, api_key: str, extra_headers: dict | None = None, body: dict | None = None):
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    data_bytes = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
            raw = resp.read().decode("utf-8").strip()
            ms = int((time.monotonic() - t0) * 1000)
            add_log("INFO", "http", f"{method} {url} -> {resp.status} ({ms}ms)", raw[:800])
            return json.loads(raw) if raw else {"message": "Success"}
    except urllib.error.HTTPError as exc:
        ms = int((time.monotonic() - t0) * 1000)
        detail = exc.read().decode("utf-8", errors="replace").strip()
        add_log("ERROR", "http", f"{method} {url} -> HTTP {exc.code} ({ms}ms)", f"{detail[:1000]}\n\n{traceback.format_exc()}")
        raise RuntimeError(f"HTTP {exc.code}: {detail[:180]}") from exc
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        add_log("ERROR", "http", f"{method} {url} FAILED ({ms}ms): {exc}", traceback.format_exc())
        raise RuntimeError(f"Connection failed: {exc}") from exc


def extract_items(payload) -> list[dict]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("machines", "sandboxes", "boxes", "instances", "workspaces", "vms", "data", "items", "results"):
            if isinstance(payload.get(key), list):
                return payload[key]
        if "id" in payload or "name" in payload:
            return [payload]
    return []


def format_details(item: dict) -> str:
    parts = [
        item.get("region"),
        item.get("image") or item.get("template"),
        item.get("ip") or item.get("url") or item.get("domain"),
        f"{item['cpus']} vCPU" if item.get("cpus") else "",
        f"{item['memory_mb']}MB" if item.get("memory_mb") else "",
    ]
    return " · ".join(str(p) for p in parts if p) or "—"


def fetch_instabox_vms() -> list[dict]:
    if not INSTABOX_API_KEY:
        return []
    raw = http_json(
        "GET",
        f"{INSTABOX_API_URL}/v1/machines",
        INSTABOX_API_KEY,
        {"X-API-Key": INSTABOX_API_KEY},
    )
    items = extract_items(raw)
    return [
        {
            "provider": "instabox",
            "id": vm.get("id") or vm.get("machine_id") or vm.get("name") or "",
            "name": vm.get("name") or vm.get("id") or "Unnamed",
            "status": vm.get("status") or vm.get("state") or "unknown",
            "details": format_details(vm),
        }
        for vm in items
    ]


def provider_request(base_url: str, api_key: str, provider_label: str, method: str, candidate_paths: list[str], body: dict | None = None):
    last_err = None
    for path in candidate_paths:
        try:
            return http_json(
                method,
                f"{base_url}{path}",
                api_key,
                {"X-API-Key": api_key},
                body=body,
            )
        except Exception as exc:
            last_err = exc
            msg = str(exc)
            if "HTTP 404" not in msg and "HTTP 405" not in msg:
                raise
    raise last_err or RuntimeError(f"No matching {provider_label} API endpoint succeeded.")


def fetch_zode_vms() -> list[dict]:
    if not ZODE_API_KEY:
        return []
    raw = provider_request(ZODE_API_URL, ZODE_API_KEY, "Zode", "GET", ["/v1/sandboxes", "/v1/boxes", "/v1/machines"])
    items = extract_items(raw)
    return [
        {
            "provider": "zode",
            "id": vm.get("id") or vm.get("sandbox_id") or vm.get("box_id") or vm.get("name") or "",
            "name": vm.get("name") or vm.get("id") or "Unnamed",
            "status": vm.get("status") or vm.get("state") or "unknown",
            "details": format_details(vm),
        }
        for vm in items
    ]


def fetch_prized_vms() -> list[dict]:
    if not PRIZED_API_KEY:
        return []
    raw = provider_request(PRIZED_API_URL, PRIZED_API_KEY, "Prized Dev", "GET", ["/v1/vms", "/v1/machines", "/v1/sandboxes"])
    items = extract_items(raw)
    return [
        {
            "provider": "prized",
            "id": vm.get("id") or vm.get("vm_id") or vm.get("machine_id") or vm.get("name") or "",
            "name": vm.get("name") or vm.get("id") or "Unnamed",
            "status": vm.get("status") or vm.get("state") or "unknown",
            "details": format_details(vm),
        }
        for vm in items
    ]


def prized_open_tunnel_remote(machine_id: str, port: int):
    return provider_request(
        PRIZED_API_URL,
        PRIZED_API_KEY,
        "Prized Dev",
        "POST",
        [
            f"/v1/vms/{machine_id}/tunnels",
            f"/v1/vms/{machine_id}/tunnel",
            f"/v1/machines/{machine_id}/tunnels",
        ],
        body={"port": port, "keep_alive": True},
    )


def extract_tunnel_url(raw) -> str | None:
    if isinstance(raw, dict):
        for key in ("url", "public_url", "tunnel_url", "endpoint", "domain"):
            if raw.get(key):
                return str(raw[key])
        if isinstance(raw.get("data"), dict):
            return extract_tunnel_url(raw["data"])
    return None


def tunnel_keepalive_worker(machine_id: str, port: int, stop_event: threading.Event):
    while not stop_event.wait(KEEPALIVE_INTERVAL_SEC):
        with TUNNELS_LOCK:
            entry = TUNNELS.get(machine_id)
            if not entry or not entry.get("active") or entry.get("port") != port:
                break
        try:
            raw = prized_open_tunnel_remote(machine_id, port)
            url = extract_tunnel_url(raw)
            with TUNNELS_LOCK:
                if machine_id in TUNNELS:
                    TUNNELS[machine_id]["status"] = "alive"
                    TUNNELS[machine_id]["last_heartbeat"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    TUNNELS[machine_id]["last_error"] = None
                    if url:
                        TUNNELS[machine_id]["url"] = url
        except Exception as exc:
            add_log("ERROR", "tunnel", f"Keep-alive failed for {machine_id}:{port}: {exc}", traceback.format_exc())
            with TUNNELS_LOCK:
                if machine_id in TUNNELS:
                    TUNNELS[machine_id]["status"] = "reconnecting"
                    TUNNELS[machine_id]["reconnect_attempts"] += 1
                    TUNNELS[machine_id]["last_error"] = str(exc)


def start_prized_tunnel(machine_id: str, port: int, is_retunnel: bool = False) -> dict:
    with TUNNELS_LOCK:
        old = TUNNELS.get(machine_id)
        if old and old.get("stop_event"):
            old["stop_event"].set()

    raw = prized_open_tunnel_remote(machine_id, port)
    url = extract_tunnel_url(raw)
    stop_event = threading.Event()
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")

    entry = {
        "machine_id": machine_id,
        "port": port,
        "active": True,
        "status": "alive",
        "url": url,
        "started_at": now_str,
        "last_heartbeat": now_str,
        "reconnect_attempts": (old["reconnect_attempts"] + 1) if (old and is_retunnel) else 0,
        "last_error": None,
        "raw": raw,
        "stop_event": stop_event,
    }
    with TUNNELS_LOCK:
        TUNNELS[machine_id] = entry

    threading.Thread(target=tunnel_keepalive_worker, args=(machine_id, port, stop_event), daemon=True).start()
    add_log("INFO", "tunnel", f"{'Re-tunneled' if is_retunnel else 'Started'} {machine_id}:{port}")
    return {k: v for k, v in entry.items() if k != "stop_event"}


def parse_exec_output(raw) -> tuple[str, str]:
    if isinstance(raw, str):
        return raw, ""
    if isinstance(raw, dict):
        data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        stdout = data.get("stdout") or data.get("output") or data.get("result") or ""
        stderr = data.get("stderr") or data.get("error") or ""
        if not stdout and not stderr:
            stdout = json.dumps(raw, indent=2)
        return str(stdout), str(stderr)
    return json.dumps(raw, indent=2), ""


@app.errorhandler(Exception)
def handle_unhandled_exception(exc: Exception):
    tb = traceback.format_exc()
    add_log("CRITICAL", "flask", f"Unhandled error on {request.method} {request.path}: {exc}", tb)
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": str(exc), "trace_at": "/logs"}), 500
    return f"<pre>{tb}</pre>", 500


@app.get("/")
def index():
    return render_template_string(HTML_TEMPLATE)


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
    if os.path.exists(LOG_FILE_PATH):
        with open(LOG_FILE_PATH, "r", encoding="utf-8", errors="replace") as fh:
            content = fh.read()
    else:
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


@app.get("/api/vms")
def list_all_vms():
    providers = {
        "instabox": fetch_instabox_vms,
        "zode": fetch_zode_vms,
        "prized": fetch_prized_vms,
    }
    machines = []
    errors = []
    durations_ms = {}

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {}
        started = {}
        for name, fn in providers.items():
            started[name] = time.monotonic()
            futures[pool.submit(fn)] = name

        for fut in as_completed(futures, timeout=max(HTTP_TIMEOUT_SEC + 2, 8)):
            name = futures[fut]
            durations_ms[name] = int((time.monotonic() - started[name]) * 1000)
            try:
                machines.extend(fut.result(timeout=1))
            except Exception as exc:
                add_log("ERROR", "vms", f"Provider {name} failed: {exc}", traceback.format_exc())
                errors.append(f"{name}: {exc}")

    return jsonify({"ok": True, "machines": machines, "errors": errors, "durations_ms": durations_ms})


@app.post("/api/prized/tunnel/start")
def api_prized_tunnel_start():
    payload = request.get_json(silent=True) or {}
    machine_id = (payload.get("machine_id") or "").strip()
    try:
        port = int(payload.get("port"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Valid numeric port is required"}), 400
    if not machine_id or not (1 <= port <= 65535):
        return jsonify({"ok": False, "error": "machine_id and port (1-65535) are required"}), 400
    try:
        return jsonify({"ok": True, "tunnel": start_prized_tunnel(machine_id, port, is_retunnel=False)})
    except Exception as exc:
        add_log("ERROR", "tunnel", f"Start failed for {machine_id}:{port}: {exc}", traceback.format_exc())
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.post("/api/prized/tunnel/retunnel")
def api_prized_tunnel_retunnel():
    payload = request.get_json(silent=True) or {}
    machine_id = (payload.get("machine_id") or "").strip()
    try:
        port = int(payload.get("port"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Valid numeric port is required"}), 400
    if not machine_id or not (1 <= port <= 65535):
        return jsonify({"ok": False, "error": "machine_id and port (1-65535) are required"}), 400
    try:
        return jsonify({"ok": True, "action": "retunnel", "tunnel": start_prized_tunnel(machine_id, port, is_retunnel=True)})
    except Exception as exc:
        add_log("ERROR", "tunnel", f"Re-tunnel failed for {machine_id}:{port}: {exc}", traceback.format_exc())
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.post("/api/prized/tunnel/stop")
def api_prized_tunnel_stop():
    payload = request.get_json(silent=True) or {}
    machine_id = (payload.get("machine_id") or "").strip()
    if not machine_id:
        return jsonify({"ok": False, "error": "machine_id is required"}), 400
    with TUNNELS_LOCK:
        entry = TUNNELS.get(machine_id)
        if not entry:
            return jsonify({"ok": True, "message": "No active tunnel for this VM."})
        entry["active"] = False
        entry["status"] = "stopped"
        if entry.get("stop_event"):
            entry["stop_event"].set()
        snapshot = {k: v for k, v in entry.items() if k != "stop_event"}
    add_log("INFO", "tunnel", f"Stopped tunnel for {machine_id}")
    return jsonify({"ok": True, "tunnel": snapshot})


@app.get("/api/prized/tunnel/status")
def api_prized_tunnel_status():
    machine_id = (request.args.get("machine_id") or "").strip()
    if not machine_id:
        return jsonify({"ok": False, "error": "machine_id query parameter is required"}), 400
    with TUNNELS_LOCK:
        entry = TUNNELS.get(machine_id)
        if not entry:
            return jsonify({"ok": True, "tunnel": None, "message": "No tunnel configured yet."})
        snapshot = {k: v for k, v in entry.items() if k != "stop_event"}
    return jsonify({"ok": True, "tunnel": snapshot})


@app.post("/api/vm/exec")
def vm_exec():
    payload = request.get_json(silent=True) or {}
    provider = (payload.get("provider") or "instabox").strip().lower()
    machine_id = (payload.get("machine_id") or "").strip()
    command = (payload.get("command") or "").strip()
    if not machine_id or not command:
        return jsonify({"ok": False, "error": "machine_id and command are required"}), 400
    try:
        if provider == "instabox":
            raw = http_json(
                "POST",
                f"{INSTABOX_API_URL}/v1/machines/{machine_id}/exec",
                INSTABOX_API_KEY,
                {"X-API-Key": INSTABOX_API_KEY, "Idempotency-Key": str(uuid.uuid4())},
                body={"command": ["sh", "-lc", command], "cmd": command},
            )
        elif provider == "zode":
            raw = provider_request(ZODE_API_URL, ZODE_API_KEY, "Zode", "POST", [f"/v1/sandboxes/{machine_id}/exec", f"/v1/boxes/{machine_id}/exec"], body={"command": command, "cmd": command})
        elif provider == "prized":
            raw = provider_request(PRIZED_API_URL, PRIZED_API_KEY, "Prized Dev", "POST", [f"/v1/vms/{machine_id}/exec", f"/v1/machines/{machine_id}/exec"], body={"command": command, "cmd": command})
        else:
            return jsonify({"ok": False, "error": f"Unknown provider '{provider}'"}), 400
        stdout, stderr = parse_exec_output(raw)
        return jsonify({"ok": True, "stdout": stdout, "stderr": stderr, "raw": raw})
    except Exception as exc:
        add_log("ERROR", "exec", f"{provider}/{machine_id} `{command}` failed: {exc}", traceback.format_exc())
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.post("/api/vm/<action>")
def vm_action(action: str):
    payload = request.get_json(silent=True) or {}
    provider = (payload.get("provider") or "instabox").strip().lower()
    machine_id = (payload.get("machine_id") or "").strip()
    if action not in {"start", "stop", "status"}:
        return jsonify({"ok": False, "error": "Invalid action"}), 400
    if not machine_id:
        return jsonify({"ok": False, "error": "machine_id is required"}), 400
    try:
        if provider == "instabox":
            idem = {"X-API-Key": INSTABOX_API_KEY, "Idempotency-Key": str(uuid.uuid4())}
            if action == "start":
                result = http_json("POST", f"{INSTABOX_API_URL}/v1/machines/{machine_id}/start", INSTABOX_API_KEY, idem)
            elif action == "stop":
                result = http_json("POST", f"{INSTABOX_API_URL}/v1/machines/{machine_id}/stop", INSTABOX_API_KEY, idem)
            else:
                result = http_json("GET", f"{INSTABOX_API_URL}/v1/machines/{machine_id}", INSTABOX_API_KEY, {"X-API-Key": INSTABOX_API_KEY})
        elif provider == "zode":
            suffix = {"start": "start", "stop": "stop", "status": ""}[action]
            method = "GET" if action == "status" else "POST"
            paths = [f"/v1/sandboxes/{machine_id}/{suffix}".rstrip("/"), f"/v1/boxes/{machine_id}/{suffix}".rstrip("/")]
            result = provider_request(ZODE_API_URL, ZODE_API_KEY, "Zode", method, paths)
        elif provider == "prized":
            suffix = {"start": "start", "stop": "stop", "status": ""}[action]
            method = "GET" if action == "status" else "POST"
            paths = [f"/v1/vms/{machine_id}/{suffix}".rstrip("/"), f"/v1/machines/{machine_id}/{suffix}".rstrip("/")]
            result = provider_request(PRIZED_API_URL, PRIZED_API_KEY, "Prized Dev", method, paths)
        else:
            return jsonify({"ok": False, "error": f"Unknown provider '{provider}'"}), 400
        return jsonify({"ok": True, "provider": provider, "action": action, "machine_id": machine_id, "result": result})
    except Exception as exc:
        add_log("ERROR", "action", f"{provider}/{machine_id} {action} failed: {exc}", traceback.format_exc())
        return jsonify({"ok": False, "provider": provider, "action": action, "machine_id": machine_id, "error": str(exc)}), 500


if __name__ == "__main__":
    add_log("INFO", "startup", f"Starting Unified VM Manager (timeout={HTTP_TIMEOUT_SEC}s, log_file={LOG_FILE_PATH})")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), threaded=True)
