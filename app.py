#!/usr/bin/env python3
import json
import os
import subprocess
import urllib.error
import urllib.request
import uuid
from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)

# --- Global Configuration ---
DEFAULT_PROVIDER = os.environ.get("DEFAULT_PROVIDER", "instabox").lower()  # instabox | zode
BACKEND = os.environ.get("BACKEND", "api").lower()  # api | cli
DEFAULT_MACHINE_ID = os.environ.get("MACHINE_ID", "")

# --- InstaBox Configuration ---
INSTABOX_API_URL = os.environ.get("INSTABOX_API_URL", "https://api.instabox.sh").rstrip("/")
INSTABOX_API_KEY = os.environ.get("INSTABOX_API_KEY", "ibk_bjr2n7wgybkeqyf4xbstgbhbn5dzwpfvlrbnyqpijsvctfey3rwq")
INSTABOX_CLI_BIN = os.environ.get("INSTABOX_CLI_BIN", "instabox")

# --- Zode.dev Configuration ---
ZODE_API_URL = os.environ.get("ZODE_API_URL", "https://api.zode.dev").rstrip("/")
ZODE_API_KEY = os.environ.get("ZODE_API_KEY", "zode_tok_4da44df76732e908039151065d096b9fe3fa945a683168b5c3bdeeb4d230d032")
ZODE_CLI_BIN = os.environ.get("ZODE_CLI_BIN", "zode")
ZODE_RESOURCE_PATH = os.environ.get("ZODE_RESOURCE_PATH", "/v1/sandboxes")  # e.g. /v1/sandboxes or /v1/machines

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Cloud VM & Sandbox Manager (InstaBox + Zode)</title>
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
      --purple: #a855f7;
      --slate: #475569;
    }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      display: flex; justify-content: center; padding: 36px 16px;
    }
    .container { width: 100%; max-width: 940px; }
    .card {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 12px; padding: 22px; margin-bottom: 20px;
    }
    .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; gap: 12px; flex-wrap: wrap; }
    h1 { margin: 0; font-size: 1.35rem; }
    h2 { margin: 0; font-size: 1.05rem; }
    .controls-top { display: flex; gap: 10px; align-items: center; }
    select, input {
      padding: 9px 12px; border-radius: 8px; border: 1px solid var(--border);
      background: var(--bg); color: var(--text); font-size: 0.9rem;
    }
    .row-input { display: flex; gap: 10px; margin-bottom: 14px; flex-wrap: wrap; }
    .row-input input { flex: 1; min-width: 220px; }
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
    .badge {
      display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 0.75rem; font-weight: 600;
      text-transform: uppercase; background: #334155; color: var(--muted);
    }
    .badge.running { background: rgba(34, 197, 94, 0.15); color: var(--green); border: 1px solid rgba(34, 197, 94, 0.4); }
    .badge.stopped { background: rgba(239, 68, 68, 0.15); color: var(--red); border: 1px solid rgba(239, 68, 68, 0.4); }
    .badge.provider-instabox { background: rgba(59, 130, 246, 0.15); color: #60a5fa; border: 1px solid rgba(59, 130, 246, 0.35); }
    .badge.provider-zode { background: rgba(168, 85, 247, 0.15); color: #c084fc; border: 1px solid rgba(168, 85, 247, 0.35); }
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
    <!-- VM List Card -->
    <div class="card">
      <div class="header">
        <div>
          <h1>Cloud VM & Sandbox Manager</h1>
          <div class="meta">Mode: <strong>{{ backend }}</strong> · Manage <strong>InstaBox</strong> &amp; <strong>Zode.dev</strong> instances</div>
        </div>
        <div class="controls-top">
          <select id="providerFilter" onchange="onProviderChange()">
            <option value="all" {{ 'selected' if default_provider == 'all' else '' }}>All Providers</option>
            <option value="instabox" {{ 'selected' if default_provider == 'instabox' else '' }}>InstaBox (instabox.sh)</option>
            <option value="zode" {{ 'selected' if default_provider == 'zode' else '' }}>Zode (zode.dev)</option>
          </select>
          <button class="btn-status" onclick="loadVmList()">Refresh List</button>
        </div>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Provider</th>
              <th>Name</th>
              <th>Instance ID</th>
              <th>Status</th>
              <th>Details</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody id="vmTableBody">
            <tr><td colspan="6" class="meta">Loading instances...</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Direct Control Card -->
    <div class="card">
      <div class="header">
        <h2>Direct Instance Control</h2>
      </div>
      <div class="row-input">
        <select id="actionProvider">
          <option value="instabox" {{ 'selected' if default_provider != 'zode' else '' }}>InstaBox</option>
          <option value="zode" {{ 'selected' if default_provider == 'zode' else '' }}>Zode.dev</option>
        </select>
        <input id="machineId" type="text" value="{{ default_machine }}" placeholder="Enter Machine / Sandbox ID" />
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

    function onProviderChange() {
      const filter = document.getElementById('providerFilter').value;
      if (filter === 'instabox' || filter === 'zode') {
        document.getElementById('actionProvider').value = filter;
      }
      loadVmList();
    }

    function statusBadgeHtml(rawStatus) {
      const s = String(rawStatus || 'unknown');
      const low = s.toLowerCase();
      let cls = 'badge';
      if (low.includes('run') || low.includes('active') || low.includes('ready') || low.includes('started')) cls += ' running';
      else if (low.includes('stop') || low.includes('off') || low.includes('exit') || low.includes('pause')) cls += ' stopped';
      return `<span class="${cls}">${escapeHtml(s)}</span>`;
    }

    function providerBadgeHtml(provider) {
      const p = String(provider || 'instabox').toLowerCase();
      const label = p === 'zode' ? 'Zode.dev' : 'InstaBox';
      return `<span class="badge provider-${escapeHtml(p)}">${label}</span>`;
    }

    function renderVmRows(machines) {
      const tbody = document.getElementById('vmTableBody');
      if (!Array.isArray(machines) || machines.length === 0) {
        tbody.innerHTML = '<tr><td colspan="6" class="meta">No VMs or sandboxes found for the selected provider.</td></tr>';
        return;
      }

      tbody.innerHTML = machines.map(vm => {
        const provider = vm.provider || 'instabox';
        const id = vm.id || vm.machine_id || vm.sandbox_id || vm.name || '';
        const name = vm.name || id || 'Unnamed';
        const status = vm.status || vm.state || 'unknown';
        const details = [
          vm.region,
          vm.image || vm.template,
          vm.url || vm.ip,
          vm.cpus ? `${vm.cpus} vCPU` : '',
          vm.memory_mb ? `${vm.memory_mb}MB` : ''
        ].filter(Boolean).join(' · ') || '—';

        return `
          <tr>
            <td>${providerBadgeHtml(provider)}</td>
            <td><strong>${escapeHtml(name)}</strong></td>
            <td class="mono">${escapeHtml(id)}</td>
            <td>${statusBadgeHtml(status)}</td>
            <td class="meta">${escapeHtml(details)}</td>
            <td>
              <div class="cell-actions">
                <button class="btn-start" onclick="sendAction('start', '${escapeHtml(id)}', '${escapeHtml(provider)}')">Start</button>
                <button class="btn-stop" onclick="sendAction('stop', '${escapeHtml(id)}', '${escapeHtml(provider)}')">Stop</button>
                <button class="btn-ghost" onclick="sendAction('status', '${escapeHtml(id)}', '${escapeHtml(provider)}')">Inspect</button>
              </div>
            </td>
          </tr>
        `;
      }).join('');
    }

    async function loadVmList() {
      const provider = document.getElementById('providerFilter').value;
      const tbody = document.getElementById('vmTableBody');
      const output = document.getElementById('output');
      tbody.innerHTML = '<tr><td colspan="6" class="meta">Refreshing instance list...</td></tr>';

      try {
        const res = await fetch(`/api/vms?provider=${encodeURIComponent(provider)}`);
        const data = await res.json();
        if (!data.ok && (!data.machines || data.machines.length === 0)) {
          tbody.innerHTML = `<tr><td colspan="6" style="color:#ef4444;">Error: ${escapeHtml(data.error)}</td></tr>`;
          output.textContent = JSON.stringify(data, null, 2);
          return;
        }
        renderVmRows(data.machines);
        if (data.warnings && data.warnings.length > 0) {
          output.textContent = JSON.stringify({ warnings: data.warnings }, null, 2);
        }
      } catch (err) {
        tbody.innerHTML = `<tr><td colspan="6" style="color:#ef4444;">Failed to load list: ${escapeHtml(err.message)}</td></tr>`;
      }
    }

    async function sendAction(action, targetId = null, targetProvider = null) {
      const input = document.getElementById('machineId');
      const provSelect = document.getElementById('actionProvider');
      const machineId = (targetId || input.value).trim();
      const provider = (targetProvider || provSelect.value).trim();
      const output = document.getElementById('output');

      if (!machineId) {
        output.textContent = 'Error: Please enter or select an Instance ID.';
        return;
      }

      input.value = machineId;
      provSelect.value = provider;
      output.textContent = `[${provider}] Running '${action}' on ${machineId}...`;

      try {
        const res = await fetch(`/api/vm/${action}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ provider, machine_id: machineId })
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


def get_provider_config(provider: str) -> dict:
    if provider == "instabox":
        return {
            "name": "instabox",
            "api_url": INSTABOX_API_URL,
            "api_key": INSTABOX_API_KEY,
            "cli_bin": INSTABOX_CLI_BIN,
            "list_path": "/v1/machines",
            "item_path": "/v1/machines/{id}",
            "start_path": "/v1/machines/{id}/start",
            "stop_path": "/v1/machines/{id}/stop",
            "get_cmd": "get",
        }
    if provider == "zode":
        base = ZODE_RESOURCE_PATH.rstrip("/")
        return {
            "name": "zode",
            "api_url": ZODE_API_URL,
            "api_key": ZODE_API_KEY,
            "cli_bin": ZODE_CLI_BIN,
            "list_path": base,
            "item_path": f"{base}/{{id}}",
            "start_path": f"{base}/{{id}}/start",
            "stop_path": f"{base}/{{id}}/stop",
            "get_cmd": "status",
        }
    raise RuntimeError(f"Unsupported provider '{provider}' (expected 'instabox' or 'zode').")


def call_provider_api(cfg: dict, method: str, path: str, idempotent: bool = False):
    if not cfg["api_key"]:
        raise RuntimeError(f"API key is not configured for provider '{cfg['name']}'.")

    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "X-API-Key": cfg["api_key"],
        "Content-Type": "application/json",
    }
    if idempotent:
        headers["Idempotency-Key"] = str(uuid.uuid4())

    req = urllib.request.Request(f"{cfg['api_url']}{path}", headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8").strip()
            return json.loads(raw) if raw else {"message": "Success"}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"[{cfg['name']}] HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"[{cfg['name']}] Connection failed: {exc.reason}") from exc


def call_provider_cli(cfg: dict, *args: str):
    try:
        proc = subprocess.run([cfg["cli_bin"], *args], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"Exit code {proc.returncode}")
        out = proc.stdout.strip()
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return {"output": out or "Command completed"}
    except FileNotFoundError as exc:
        raise RuntimeError(f"CLI binary '{cfg['cli_bin']}' not found in PATH.") from exc


def normalize_machine_list(payload, provider: str) -> list[dict]:
    items = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for key in ("machines", "sandboxes", "instances", "workspaces", "data", "items", "results"):
            if isinstance(payload.get(key), list):
                items = payload[key]
                break
        else:
            if "id" in payload or "name" in payload:
                items = [payload]
            elif isinstance(payload.get("output"), str):
                lines = [ln.strip() for ln in payload["output"].splitlines() if ln.strip()]
                items = [{"id": ln.split()[0], "name": ln.split()[0], "status": "listed"} for ln in lines]

    normalized = []
    for item in items:
        if isinstance(item, dict):
            row = dict(item)
            row["provider"] = provider
            normalized.append(row)
    return normalized


def fetch_provider_vms(provider: str) -> list[dict]:
    cfg = get_provider_config(provider)
    if BACKEND == "cli":
        raw = call_provider_cli(cfg, "list")
    elif BACKEND == "api":
        raw = call_provider_api(cfg, "GET", cfg["list_path"])
    else:
        raise RuntimeError(f"Unsupported BACKEND '{BACKEND}'")
    return normalize_machine_list(raw, provider)


@app.get("/")
def index():
    return render_template_string(
        HTML_TEMPLATE,
        default_provider=DEFAULT_PROVIDER,
        default_machine=DEFAULT_MACHINE_ID,
        backend=BACKEND.upper(),
    )


@app.get("/api/vms")
def list_vms():
    provider = (request.args.get("provider") or DEFAULT_PROVIDER).lower()
    targets = ["instabox", "zode"] if provider == "all" else [provider]

    all_machines = []
    warnings = []

    for target in targets:
        try:
            all_machines.extend(fetch_provider_vms(target))
        except Exception as exc:
            warnings.append({"provider": target, "error": str(exc)})

    if not all_machines and warnings:
        return jsonify({
            "ok": False,
            "error": "; ".join(f"{w['provider']}: {w['error']}" for w in warnings),
            "warnings": warnings,
            "machines": [],
        }), 500

    return jsonify({"ok": True, "machines": all_machines, "warnings": warnings})


@app.post("/api/vm/<action>")
def vm_action(action: str):
    payload = request.get_json(silent=True) or {}
    provider = (payload.get("provider") or DEFAULT_PROVIDER).lower()
    machine_id = (payload.get("machine_id") or DEFAULT_MACHINE_ID).strip()

    if action not in {"start", "stop", "status"}:
        return jsonify({"ok": False, "error": "Invalid action"}), 400
    if not machine_id:
        return jsonify({"ok": False, "error": "machine_id is required"}), 400

    try:
        cfg = get_provider_config(provider)
        if BACKEND == "cli":
            cmd = cfg["get_cmd"] if action == "status" else action
            result = call_provider_cli(cfg, cmd, machine_id)
        elif BACKEND == "api":
            if action == "start":
                result = call_provider_api(cfg, "POST", cfg["start_path"].format(id=machine_id), idempotent=True)
            elif action == "stop":
                result = call_provider_api(cfg, "POST", cfg["stop_path"].format(id=machine_id), idempotent=True)
            else:
                result = call_provider_api(cfg, "GET", cfg["item_path"].format(id=machine_id))
        else:
            raise RuntimeError(f"Unsupported BACKEND '{BACKEND}'")

        return jsonify({
            "ok": True,
            "provider": provider,
            "action": action,
            "machine_id": machine_id,
            "result": result,
        })
    except Exception as exc:
        return jsonify({
            "ok": False,
            "provider": provider,
            "action": action,
            "machine_id": machine_id,
            "error": str(exc),
        }), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
