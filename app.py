#!/usr/bin/env python3
import json
import os
import urllib.error
import urllib.request
import uuid
from flask import Flask, jsonify, render_template_string, request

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

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Unified VM Manager (InstaBox + Zode)</title>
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
      --slate: #475569;
    }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      display: flex; justify-content: center; padding: 36px 16px;
    }
    .container { width: 100%; max-width: 1020px; }
    .card {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 12px; padding: 22px; margin-bottom: 20px;
    }
    .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; gap: 12px; flex-wrap: wrap; }
    h1 { margin: 0; font-size: 1.35rem; }
    h2 { margin: 0; font-size: 1.05rem; }
    .badge {
      display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 0.74rem; font-weight: 600;
      text-transform: uppercase; background: #334155; color: var(--muted);
    }
    .badge.running { background: rgba(34, 197, 94, 0.15); color: var(--green); border: 1px solid rgba(34, 197, 94, 0.4); }
    .badge.stopped { background: rgba(239, 68, 68, 0.15); color: var(--red); border: 1px solid rgba(239, 68, 68, 0.4); }
    .badge.instabox { background: rgba(59, 130, 246, 0.15); color: #60a5fa; border: 1px solid rgba(59, 130, 246, 0.4); }
    .badge.zode { background: rgba(168, 85, 247, 0.15); color: #c084fc; border: 1px solid rgba(168, 85, 247, 0.4); }
    .row-input { display: flex; gap: 10px; margin-bottom: 14px; flex-wrap: wrap; }
    select, input {
      padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border);
      background: var(--bg); color: var(--text); font-size: 0.92rem;
    }
    input { flex: 1; min-width: 220px; }
    button {
      padding: 8px 13px; border: none; border-radius: 8px; font-weight: 600;
      font-size: 0.84rem; cursor: pointer; transition: opacity 0.15s;
    }
    button:hover { opacity: 0.9; }
    button:disabled { opacity: 0.5; cursor: not-allowed; }
    .btn-start { background: var(--green); color: #052e16; }
    .btn-stop { background: var(--red); color: #fff; }
    .btn-status { background: var(--blue); color: #fff; }
    .btn-term { background: var(--amber); color: #1c1917; }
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

    /* Terminal Panel */
    #terminalCard { display: none; border-color: rgba(245, 158, 11, 0.5); }
    .term-screen {
      background: #020617; border: 1px solid #1e293b; border-radius: 8px;
      padding: 14px; height: 280px; overflow-y: auto;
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
    <!-- Combined VM List -->
    <div class="card">
      <div class="header">
        <div>
          <h1>Unified VM Manager</h1>
          <div class="meta">Connected providers: <strong>InstaBox</strong> &amp; <strong>Zode Dev</strong></div>
        </div>
        <button class="btn-status" onclick="loadAllVms()">Refresh All VMs</button>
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
            <tr><td colspan="6" class="meta">Loading instances from InstaBox and Zode...</td></tr>
          </tbody>
        </table>
      </div>
      <div id="providerWarnings" class="warn"></div>
    </div>

    <!-- Interactive Terminal Card -->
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

    <!-- Direct Machine Control -->
    <div class="card">
      <div class="header">
        <h2>Direct Instance Control</h2>
      </div>
      <div class="row-input">
        <select id="providerSelect">
          <option value="instabox">InstaBox</option>
          <option value="zode">Zode Dev</option>
        </select>
        <input id="machineId" type="text" placeholder="Enter Machine / Sandbox ID" />
        <button class="btn-start" onclick="sendAction('start')">Start</button>
        <button class="btn-stop" onclick="sendAction('stop')">Stop</button>
        <button class="btn-ghost" onclick="sendAction('status')">Inspect</button>
        <button class="btn-term" onclick="openTerminalFromBar()">&gt;_ Terminal</button>
      </div>
      <pre id="output">Ready.</pre>
    </div>
  </div>

  <script>
    let activeTerm = { provider: null, id: null, name: null };
    let cmdHistory = [];
    let historyIdx = -1;

    function escapeHtml(val) {
      return String(val ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    function providerBadgeHtml(provider) {
      const p = String(provider || '').toLowerCase();
      const cls = p === 'zode' ? 'badge zode' : 'badge instabox';
      const label = p === 'zode' ? 'Zode Dev' : 'InstaBox';
      return `<span class="${cls}">${label}</span>`;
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
        tbody.innerHTML = '<tr><td colspan="6" class="meta">No VMs or sandboxes found across InstaBox or Zode.</td></tr>';
        return;
      }

      tbody.innerHTML = machines.map(vm => {
        const provider = vm.provider || 'instabox';
        const id = vm.id || '';
        const name = vm.name || id || 'Unnamed';
        const status = vm.status || 'unknown';
        const details = vm.details || '—';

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
              </div>
            </td>
          </tr>
        `;
      }).join('');
    }

    async function loadAllVms() {
      const tbody = document.getElementById('vmTableBody');
      const warnBox = document.getElementById('providerWarnings');
      tbody.innerHTML = '<tr><td colspan="6" class="meta">Refreshing VMs from InstaBox &amp; Zode...</td></tr>';
      warnBox.textContent = '';

      try {
        const res = await fetch('/api/vms');
        const data = await res.json();
        renderVmRows(data.machines || []);
        if (data.errors && data.errors.length > 0) {
          warnBox.textContent = 'Provider notices: ' + data.errors.join(' | ');
        }
      } catch (err) {
        tbody.innerHTML = `<tr><td colspan="6" style="color:#ef4444;">Failed to load VMs: ${escapeHtml(err.message)}</td></tr>`;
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
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8").strip()
            return json.loads(raw) if raw else {"message": "Success"}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Connection failed: {exc.reason}") from exc


def extract_items(payload) -> list[dict]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("machines", "sandboxes", "boxes", "instances", "workspaces", "data", "items", "results"):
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


def zode_request(method: str, candidate_paths: list[str], body: dict | None = None):
    last_err = None
    for path in candidate_paths:
        try:
            return http_json(
                method,
                f"{ZODE_API_URL}{path}",
                ZODE_API_KEY,
                {"X-API-Key": ZODE_API_KEY},
                body=body,
            )
        except Exception as exc:
            last_err = exc
            if "HTTP 404" not in str(exc):
                raise
    raise last_err or RuntimeError("No matching Zode API endpoint succeeded.")


def fetch_zode_vms() -> list[dict]:
    if not ZODE_API_KEY:
        return []
    raw = zode_request("GET", ["/v1/sandboxes", "/v1/boxes", "/v1/machines", "/api/v1/sandboxes"])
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


@app.get("/")
def index():
    return render_template_string(HTML_TEMPLATE)


@app.get("/api/vms")
def list_all_vms():
    machines = []
    errors = []

    try:
        machines.extend(fetch_instabox_vms())
    except Exception as exc:
        errors.append(f"InstaBox: {exc}")

    try:
        machines.extend(fetch_zode_vms())
    except Exception as exc:
        errors.append(f"Zode: {exc}")

    return jsonify({"ok": True, "machines": machines, "errors": errors})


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
            raw = zode_request(
                "POST",
                [
                    f"/v1/sandboxes/{machine_id}/exec",
                    f"/v1/boxes/{machine_id}/exec",
                    f"/v1/machines/{machine_id}/exec",
                ],
                body={"command": command, "cmd": command},
            )
        else:
            return jsonify({"ok": False, "error": f"Unknown provider '{provider}'"}), 400

        stdout, stderr = parse_exec_output(raw)
        return jsonify({"ok": True, "stdout": stdout, "stderr": stderr, "raw": raw})
    except Exception as exc:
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
            if action == "start":
                result = zode_request("POST", [
                    f"/v1/sandboxes/{machine_id}/start",
                    f"/v1/boxes/{machine_id}/start",
                    f"/v1/machines/{machine_id}/start",
                ])
            elif action == "stop":
                result = zode_request("POST", [
                    f"/v1/sandboxes/{machine_id}/stop",
                    f"/v1/boxes/{machine_id}/stop",
                    f"/v1/machines/{machine_id}/stop",
                ])
            else:
                result = zode_request("GET", [
                    f"/v1/sandboxes/{machine_id}",
                    f"/v1/boxes/{machine_id}",
                    f"/v1/machines/{machine_id}",
                ])
        else:
            return jsonify({"ok": False, "error": f"Unknown provider '{provider}'"}), 400

        return jsonify({"ok": True, "provider": provider, "action": action, "machine_id": machine_id, "result": result})
    except Exception as exc:
        return jsonify({"ok": False, "provider": provider, "action": action, "machine_id": machine_id, "error": str(exc)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
