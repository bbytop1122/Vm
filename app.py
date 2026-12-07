#!/usr/bin/env python3
import json
import os
import subprocess
import urllib.error
import urllib.request
import uuid
from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)

# --- Configuration ---
BACKEND = os.environ.get("BACKEND", "api").lower()  # api | cli
DEFAULT_MACHINE_ID = os.environ.get("MACHINE_ID", "instabox-vm")
API_URL = os.environ.get("INSTABOX_API_URL", "https://api.instabox.sh").rstrip("/")
API_KEY = os.environ.get("INSTABOX_API_KEY", "ibk_bjr2n7wgybkeqyf4xbstgbhbn5dzwpfvlrbnyqpijsvctfey3rwq")
CLI_BIN = os.environ.get("CLI_BIN", "instabox")

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>InstaBox VM Manager</title>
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
      --slate: #475569;
    }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      display: flex; justify-content: center; padding: 36px 16px;
    }
    .container { width: 100%; max-width: 860px; }
    .card {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 12px; padding: 22px; margin-bottom: 20px;
    }
    .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; gap: 12px; }
    h1 { margin: 0; font-size: 1.35rem; }
    h2 { margin: 0; font-size: 1.05rem; }
    .badge {
      display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 0.75rem; font-weight: 600;
      text-transform: uppercase; background: #334155; color: var(--muted);
    }
    .badge.running { background: rgba(34, 197, 94, 0.15); color: var(--green); border: 1px solid rgba(34, 197, 94, 0.4); }
    .badge.stopped { background: rgba(239, 68, 68, 0.15); color: var(--red); border: 1px solid rgba(239, 68, 68, 0.4); }
    .row-input { display: flex; gap: 10px; margin-bottom: 14px; }
    input {
      flex: 1; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border);
      background: var(--bg); color: var(--text); font-size: 0.95rem;
    }
    button {
      padding: 9px 14px; border: none; border-radius: 8px; font-weight: 600;
      font-size: 0.85rem; cursor: pointer; transition: opacity 0.15s;
    }
    button:hover { opacity: 0.9; }
    button:disabled { opacity: 0.5; cursor: not-allowed; }
    .btn-start { background: var(--green); color: #052e16; }
    .btn-stop { background: var(--red); color: #fff; }
    .btn-status { background: var(--blue); color: #fff; }
    .btn-ghost { background: var(--slate); color: #fff; }
    .table-wrap { overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
    th, td { text-align: left; padding: 11px 10px; border-bottom: 1px solid var(--border); }
    th { color: var(--muted); font-weight: 600; font-size: 0.8rem; text-transform: uppercase; }
    tr:last-child td { border-bottom: none; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.85rem; }
    .cell-actions { display: flex; gap: 6px; flex-wrap: wrap; }
    pre {
      background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
      padding: 14px; overflow-x: auto; font-size: 0.85rem; color: #e2e8f0;
      margin: 0; white-space: pre-wrap; word-break: break-word; max-height: 280px;
    }
    .meta { font-size: 0.8rem; color: var(--muted); }
  </style>
</head>
<body>
  <div class="container">
    <!-- VM List Table -->
    <div class="card">
      <div class="header">
        <div>
          <h1>InstaBox VMs</h1>
          <div class="meta">Backend mode: <strong>{{ backend }}</strong></div>
        </div>
        <button class="btn-status" onclick="loadVmList()">Refresh VM List</button>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Name</th>
              <th>Machine ID</th>
              <th>Status</th>
              <th>Details</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody id="vmTableBody">
            <tr><td colspan="5" class="meta">Loading VMs...</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Quick Manual Control -->
    <div class="card">
      <div class="header">
        <h2>Direct Machine Control</h2>
      </div>
      <div class="row-input">
        <input id="machineId" type="text" value="{{ default_machine }}" placeholder="Enter Machine ID (e.g. m_12345)" />
        <button class="btn-start" onclick="sendAction('start')">Start</button>
        <button class="btn-stop" onclick="sendAction('stop')">Stop</button>
        <button class="btn-ghost" onclick="sendAction('status')">Status</button>
      </div>
      <pre id="output">Ready.</pre>
    </div>
  </div>

  <script>
    function escapeHtml(val) {
      return String(val ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    function statusBadgeHtml(rawStatus) {
      const s = String(rawStatus || 'unknown');
      const low = s.toLowerCase();
      let cls = 'badge';
      if (low.includes('run') || low.includes('active') || low.includes('ready')) cls += ' running';
      else if (low.includes('stop') || low.includes('off') || low.includes('exit')) cls += ' stopped';
      return `<span class="${cls}">${escapeHtml(s)}</span>`;
    }

    function renderVmRows(machines) {
      const tbody = document.getElementById('vmTableBody');
      if (!Array.isArray(machines) || machines.length === 0) {
        tbody.innerHTML = '<tr><td colspan="5" class="meta">No VMs found.</td></tr>';
        return;
      }

      tbody.innerHTML = machines.map(vm => {
        const id = vm.id || vm.machine_id || vm.name || '';
        const name = vm.name || id || 'Unnamed';
        const status = vm.status || vm.state || 'unknown';
        const details = [vm.region, vm.image, vm.ip, vm.cpus ? `${vm.cpus} vCPU` : '', vm.memory_mb ? `${vm.memory_mb}MB` : '']
          .filter(Boolean)
          .join(' · ') || '—';

        return `
          <tr>
            <td><strong>${escapeHtml(name)}</strong></td>
            <td class="mono">${escapeHtml(id)}</td>
            <td>${statusBadgeHtml(status)}</td>
            <td class="meta">${escapeHtml(details)}</td>
            <td>
              <div class="cell-actions">
                <button class="btn-start" onclick="sendAction('start', '${escapeHtml(id)}')">Start</button>
                <button class="btn-stop" onclick="sendAction('stop', '${escapeHtml(id)}')">Stop</button>
                <button class="btn-ghost" onclick="sendAction('status', '${escapeHtml(id)}')">Inspect</button>
              </div>
            </td>
          </tr>
        `;
      }).join('');
    }

    async function loadVmList() {
      const tbody = document.getElementById('vmTableBody');
      const output = document.getElementById('output');
      tbody.innerHTML = '<tr><td colspan="5" class="meta">Refreshing VM list...</td></tr>';

      try {
        const res = await fetch('/api/vms');
        const data = await res.json();
        if (!data.ok) {
          tbody.innerHTML = `<tr><td colspan="5" style="color:#ef4444;">Error: ${escapeHtml(data.error)}</td></tr>`;
          output.textContent = JSON.stringify(data, null, 2);
          return;
        }
        renderVmRows(data.machines);
      } catch (err) {
        tbody.innerHTML = `<tr><td colspan="5" style="color:#ef4444;">Failed to load VMs: ${escapeHtml(err.message)}</td></tr>`;
      }
    }

    async function sendAction(action, targetId = null) {
      const input = document.getElementById('machineId');
      const machineId = (targetId || input.value).trim();
      const output = document.getElementById('output');
      if (!machineId) {
        output.textContent = 'Error: Please enter or select a Machine ID.';
        return;
      }
      input.value = machineId;
      output.textContent = `Running '${action}' on ${machineId}...`;

      try {
        const res = await fetch(`/api/vm/${action}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ machine_id: machineId })
        });
        const data = await res.json();
        output.textContent = JSON.stringify(data, null, 2);
        await loadVmList();
      } catch (err) {
        output.textContent = 'Request failed: ' + err.message;
      }
    }

    window.addEventListener('DOMContentLoaded', loadVmList);
  </script>
</body>
</html>
"""


def call_api(method: str, path: str, idempotent: bool = False):
    if not API_KEY:
        raise RuntimeError("INSTABOX_API_KEY is not set.")

    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "X-API-Key": API_KEY,
        "Content-Type": "application/json",
    }
    if idempotent:
        headers["Idempotency-Key"] = str(uuid.uuid4())

    req = urllib.request.Request(f"{API_URL}{path}", headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8").strip()
            return json.loads(raw) if raw else {"message": "Success"}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Connection failed: {exc.reason}") from exc


def call_cli(*args: str):
    try:
        proc = subprocess.run([CLI_BIN, *args], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"Exit code {proc.returncode}")
        out = proc.stdout.strip()
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return {"output": out or "Command completed"}
    except FileNotFoundError as exc:
        raise RuntimeError(f"CLI binary '{CLI_BIN}' not found in PATH.") from exc


def normalize_machine_list(payload) -> list[dict]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("machines", "data", "items", "results"):
            if isinstance(payload.get(key), list):
                return payload[key]
        if "id" in payload or "name" in payload:
            return [payload]
        if isinstance(payload.get("output"), str):
            lines = [ln.strip() for ln in payload["output"].splitlines() if ln.strip()]
            return [{"id": ln.split()[0], "name": ln.split()[0], "status": "listed"} for ln in lines]
    return []


@app.get("/")
def index():
    return render_template_string(
        HTML_TEMPLATE,
        default_machine=DEFAULT_MACHINE_ID,
        backend=BACKEND.upper(),
    )


@app.get("/api/vms")
def list_vms():
    try:
        if BACKEND == "cli":
            raw = call_cli("list")
        elif BACKEND == "api":
            raw = call_api("GET", "/v1/machines")
        else:
            raise RuntimeError(f"Unsupported BACKEND '{BACKEND}'")

        machines = normalize_machine_list(raw)
        return jsonify({"ok": True, "machines": machines, "raw": raw})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "machines": []}), 500


@app.post("/api/vm/<action>")
def vm_action(action: str):
    payload = request.get_json(silent=True) or {}
    machine_id = (payload.get("machine_id") or DEFAULT_MACHINE_ID).strip()

    if action not in {"start", "stop", "status"}:
        return jsonify({"ok": False, "error": "Invalid action"}), 400

    try:
        if BACKEND == "cli":
            cmd = "get" if action == "status" else action
            result = call_cli(cmd, machine_id)
        elif BACKEND == "api":
            if action == "start":
                result = call_api("POST", f"/v1/machines/{machine_id}/start", idempotent=True)
            elif action == "stop":
                result = call_api("POST", f"/v1/machines/{machine_id}/stop", idempotent=True)
            else:
                result = call_api("GET", f"/v1/machines/{machine_id}")
        else:
            raise RuntimeError(f"Unsupported BACKEND '{BACKEND}'")

        return jsonify({"ok": True, "action": action, "machine_id": machine_id, "result": result})
    except Exception as exc:
        return jsonify({"ok": False, "action": action, "machine_id": machine_id, "error": str(exc)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
