// agents.js — Agent registry, flow visualizer, run trace, workspaces
'use strict';

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------
let currentAgentId   = null;
let currentRunId     = null;
let currentWsId      = null;
let runPollInterval  = null;

// ---------------------------------------------------------------------------
// Entry point (called from switchView in app.js)
// ---------------------------------------------------------------------------
function loadAgentsView() {
  switchAgentTab('registry');
}

// ---------------------------------------------------------------------------
// Sub-tab switching
// ---------------------------------------------------------------------------
function switchAgentTab(tab) {
  ['registry', 'runs', 'workspaces'].forEach(t => {
    const btn = document.getElementById('agent-tab-' + t);
    const pane = document.getElementById('agent-subtab-' + t);
    if (btn)  btn.classList.toggle('active', t === tab);
    if (pane) pane.style.display = t === tab ? '' : 'none';
  });
  if (tab === 'registry')   loadAgents();
  if (tab === 'runs')       loadAgentRuns();
  if (tab === 'workspaces') loadWorkspaces();
}

// ---------------------------------------------------------------------------
// Registry
// ---------------------------------------------------------------------------
async function loadAgents() {
  const wrap = document.getElementById('agents-table-wrap');
  wrap.innerHTML = '<div class="empty-state">Loading…</div>';
  try {
    const agents = await apiFetch('/agents');
    if (!agents.length) {
      wrap.innerHTML = '<div class="empty-state">No agents registered. Configure AGENT_REPO_URL and sync.</div>';
      return;
    }
    const rows = agents.map(a => `
      <tr style="cursor:pointer" onclick="openAgentDetail('${esc(a.id)}', ${JSON.stringify(JSON.stringify(a)).slice(1,-1)})">
        <td><strong>${esc(a.name)}</strong></td>
        <td><code style="font-size:11px">${esc(a.model)}</code></td>
        <td>${(a.tools_json || []).length}</td>
        <td>${esc(a.source_file || '—')}</td>
        <td>${a.run_count || 0}</td>
        <td>${a.last_run_at ? relTime(a.last_run_at) : '—'}</td>
        <td><span class="badge ${a.active ? 'badge-success' : 'badge-muted'}">${a.active ? 'active' : 'inactive'}</span></td>
        <td>
          <button class="btn btn-sm" onclick="event.stopPropagation();openAgentDetail('${esc(a.id)}')">View</button>
          <button class="btn btn-sm btn-danger" onclick="event.stopPropagation();deleteAgent('${esc(a.id)}','${esc(a.name)}')">Delete</button>
        </td>
      </tr>`).join('');
    wrap.innerHTML = `
      <table class="data-table">
        <thead><tr>
          <th>Name</th><th>Model</th><th>Tools</th><th>Source</th>
          <th>Runs</th><th>Last Run</th><th>Status</th><th>Actions</th>
        </tr></thead>
        <tbody>${rows}</tbody>
      </table>`;
  } catch(e) {
    wrap.innerHTML = `<div class="empty-state error">Error: ${esc(e.message)}</div>`;
  }
}

async function openAgentDetail(agentId) {
  const panel = document.getElementById('agent-detail-panel');
  currentAgentId = agentId;
  panel.style.display = '';
  document.getElementById('agent-detail-name').textContent = 'Loading…';
  document.getElementById('agent-flow-canvas').innerHTML = '<div class="empty-state">Loading…</div>';
  try {
    const a = await apiFetch(`/agents/${agentId}`);
    document.getElementById('agent-detail-name').textContent = a.name;
    document.getElementById('agent-detail-meta').textContent =
      `Model: ${a.model} · Max iterations: ${a.max_iterations} · Timeout: ${a.timeout_s}s · v${a.version}`;
    renderFlowGraph(a);
  } catch(e) {
    document.getElementById('agent-flow-canvas').innerHTML =
      `<div class="empty-state error">Error: ${esc(e.message)}</div>`;
  }
}

function closeAgentDetail() {
  document.getElementById('agent-detail-panel').style.display = 'none';
  currentAgentId = null;
}

async function deleteAgent(id, name) {
  if (!confirm(`Deactivate agent "${name}"?`)) return;
  try {
    await apiFetch(`/agents/${id}`, { method: 'DELETE' });
    loadAgents();
  } catch(e) {
    alert('Error: ' + e.message);
  }
}

async function agentSync() {
  const btn = event.target;
  btn.disabled = true;
  btn.textContent = 'Syncing…';
  try {
    const r = await apiFetch('/agents/sync', { method: 'POST' });
    alert(`Synced ${r.synced} agents from ${r.repo}`);
    loadAgents();
  } catch(e) {
    alert('Sync failed: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = 'Sync from Git';
  }
}

// ---------------------------------------------------------------------------
// Flow graph visualizer (SVG hub-and-spoke, Langflow-inspired)
// ---------------------------------------------------------------------------
const TOOL_ICONS = {
  http:      '🌐',
  git:       '🔧',
  git_diff:  '🔧',
  git_local: '🔧',
  code:      '💻',
  sub_agent: '🤖',
};

const TOOL_COLORS = {
  http:      '#3b82f6',
  git:       '#8b5cf6',
  git_diff:  '#8b5cf6',
  git_local: '#8b5cf6',
  code:      '#f59e0b',
  sub_agent: '#10b981',
};

function renderFlowGraph(agent) {
  const canvas = document.getElementById('agent-flow-canvas');
  const tools  = agent.tools_json || [];
  const workspace = agent.workspace || {};

  // Dimensions
  const W      = Math.max(canvas.clientWidth || 600, 600);
  const CX     = W / 2;
  const LLM_Y  = 80;
  const TOOL_Y = 200;
  const WS_Y   = 320;
  const BOX_W  = 130;
  const BOX_H  = 60;

  // Position tool nodes in a row centred under LLM
  const toolSpacing = Math.min(160, (W - 40) / Math.max(tools.length, 1));
  const toolsStartX = CX - (tools.length - 1) * toolSpacing / 2;

  let svgContent = '';

  // Draw edges: LLM → each tool
  tools.forEach((t, i) => {
    const tx = toolsStartX + i * toolSpacing;
    svgContent += `<line x1="${CX}" y1="${LLM_Y + BOX_H}" x2="${tx}" y2="${TOOL_Y}" stroke="#94a3b8" stroke-width="1.5" stroke-dasharray="4"/>`;
  });

  // Draw workspace edges (if used)
  if (workspace.read || workspace.write) {
    svgContent += `<line x1="${CX}" y1="${TOOL_Y + BOX_H}" x2="${CX}" y2="${WS_Y}" stroke="#94a3b8" stroke-width="1.5" stroke-dasharray="4"/>`;
  }

  // LLM node
  svgContent += `
    <g>
      <rect x="${CX - BOX_W/2}" y="${LLM_Y - 20}" width="${BOX_W}" height="${BOX_H}"
            rx="8" fill="#1e40af" stroke="#3b82f6" stroke-width="2"/>
      <text x="${CX}" y="${LLM_Y + 8}" text-anchor="middle" fill="white" font-size="13" font-weight="600">🧠 LLM</text>
      <text x="${CX}" y="${LLM_Y + 24}" text-anchor="middle" fill="#93c5fd" font-size="10">${esc(agent.model)}</text>
    </g>`;

  // Tool nodes
  tools.forEach((t, i) => {
    const tx = toolsStartX + i * toolSpacing;
    const color = TOOL_COLORS[t.type] || '#64748b';
    const icon = TOOL_ICONS[t.type] || '⚙️';
    svgContent += `
      <g style="cursor:pointer" onclick="showToolDetail(${JSON.stringify(JSON.stringify(t)).slice(1,-1)})">
        <rect x="${tx - BOX_W/2}" y="${TOOL_Y - 20}" width="${BOX_W}" height="${BOX_H}"
              rx="8" fill="${color}22" stroke="${color}" stroke-width="1.5"/>
        <text x="${tx}" y="${TOOL_Y + 4}" text-anchor="middle" fill="${color}" font-size="12" font-weight="600">${icon} ${esc(t.name || t.type)}</text>
        <text x="${tx}" y="${TOOL_Y + 20}" text-anchor="middle" fill="#64748b" font-size="10">${esc(t.type)}</text>
      </g>`;
  });

  // Workspace node
  if (workspace.read || workspace.write) {
    const readKeys  = (workspace.read  || []).join(', ');
    const writeKeys = (workspace.write || []).join(', ');
    svgContent += `
      <g>
        <rect x="${CX - BOX_W/2}" y="${WS_Y - 20}" width="${BOX_W}" height="${BOX_H + 10}"
              rx="8" fill="#f0fdf4" stroke="#16a34a" stroke-width="1.5" stroke-dasharray="5"/>
        <text x="${CX}" y="${WS_Y + 4}" text-anchor="middle" fill="#16a34a" font-size="12" font-weight="600">📦 Workspace</text>
        <text x="${CX}" y="${WS_Y + 18}" text-anchor="middle" fill="#64748b" font-size="9">R: ${esc(readKeys || '—')}</text>
        <text x="${CX}" y="${WS_Y + 30}" text-anchor="middle" fill="#64748b" font-size="9">W: ${esc(writeKeys || '—')}</text>
      </g>`;
  }

  const svgHeight = (workspace.read || workspace.write) ? WS_Y + 80 : TOOL_Y + 80;
  canvas.innerHTML = `
    <svg width="100%" height="${svgHeight}" viewBox="0 0 ${W} ${svgHeight}" xmlns="http://www.w3.org/2000/svg">
      ${svgContent}
    </svg>
    <div id="tool-detail-popup" style="display:none;margin-top:8px;padding:12px;background:var(--card-bg);border:1px solid var(--border);border-radius:8px;font-size:12px"></div>
    <div style="margin-top:12px;padding:12px;background:var(--bg);border-radius:8px;font-size:12px;color:var(--text-muted)">
      <strong>System Prompt:</strong>
      <pre style="margin:8px 0 0;white-space:pre-wrap;font-size:11px">${esc(agent.system_prompt)}</pre>
    </div>`;
}

function showToolDetail(toolJson) {
  const tool = JSON.parse(toolJson);
  const popup = document.getElementById('tool-detail-popup');
  if (!popup) return;
  popup.style.display = '';
  popup.innerHTML = `
    <strong>${esc(TOOL_ICONS[tool.type] || '⚙️')} ${esc(tool.name || tool.type)}</strong>
    <span style="margin-left:8px;color:var(--text-muted)">${esc(tool.type)}</span>
    <div style="margin-top:6px">${esc(tool.description || '')}</div>
    ${tool.schema ? `<pre style="margin-top:8px;font-size:11px">${esc(JSON.stringify(tool.schema, null, 2))}</pre>` : ''}`;
}

// ---------------------------------------------------------------------------
// Runs
// ---------------------------------------------------------------------------
async function loadAgentRuns() {
  const wrap   = document.getElementById('runs-table-wrap');
  const status = document.getElementById('runs-filter-status')?.value || '';
  wrap.innerHTML = '<div class="empty-state">Loading…</div>';
  try {
    const params = new URLSearchParams({ limit: 100 });
    if (status) params.set('status', status);
    const runs = await apiFetch('/runs?' + params);
    if (!runs.length) {
      wrap.innerHTML = '<div class="empty-state">No runs yet.</div>';
      return;
    }
    const rows = runs.map(r => `
      <tr style="cursor:pointer" onclick="openRunTrace('${esc(r.id)}')">
        <td><code style="font-size:11px">${esc((r.id || '').slice(0,8))}…</code></td>
        <td><strong>${esc(r.agent_name || '—')}</strong></td>
        <td>${statusBadge(r.status)}</td>
        <td style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(r.task || '')}</td>
        <td>${r.iterations || 0}</td>
        <td>${r.started_at ? relTime(r.started_at) : '—'}</td>
        <td>${r.started_at && r.finished_at ? durationMs(r.started_at, r.finished_at) : '—'}</td>
      </tr>`).join('');
    wrap.innerHTML = `
      <table class="data-table">
        <thead><tr>
          <th>Run ID</th><th>Agent</th><th>Status</th><th>Task</th>
          <th>Iters</th><th>Started</th><th>Duration</th>
        </tr></thead>
        <tbody>${rows}</tbody>
      </table>`;
  } catch(e) {
    wrap.innerHTML = `<div class="empty-state error">Error: ${esc(e.message)}</div>`;
  }
}

async function openRunTrace(runId) {
  stopRunPoll();
  currentRunId = runId;
  const panel = document.getElementById('run-trace-panel');
  panel.style.display = '';
  document.getElementById('run-trace-title').textContent = 'Run ' + runId.slice(0,8) + '…';
  document.getElementById('run-trace-steps').innerHTML = '<div class="empty-state">Loading…</div>';
  await fetchAndRenderTrace(runId);
}

async function fetchAndRenderTrace(runId) {
  try {
    const resp = await fetch(`/v1/runs/${runId}`);
    if (!resp.ok) throw new Error((await resp.json().catch(()=>({}))).detail || 'HTTP ' + resp.status);
    const run = await resp.json();
    document.getElementById('run-trace-title').textContent =
      `${run.agent_name} — ${statusBadge(run.status)}`;
    document.getElementById('run-trace-meta').innerHTML =
      `Task: <em>${esc(run.task)}</em> · Iterations: ${run.iterations}` +
      (run.started_at ? ` · Started: ${relTime(run.started_at)}` : '') +
      (run.finished_at ? ` · Duration: ${durationMs(run.started_at, run.finished_at)}` : '');

    const cancelBtn = document.getElementById('run-cancel-btn');
    cancelBtn.style.display = ['queued','running'].includes(run.status) ? '' : 'none';

    renderRunSteps(run);

    // Poll for live updates if still running
    if (['queued','running'].includes(run.status)) {
      runPollInterval = setInterval(() => fetchAndRenderTrace(runId), 3000);
    } else {
      stopRunPoll();
    }
  } catch(e) {
    document.getElementById('run-trace-steps').innerHTML =
      `<div class="empty-state error">Error: ${esc(e.message)}</div>`;
  }
}

function renderRunSteps(run) {
  const steps  = run.steps || [];
  const result = run.result;
  const error  = run.error;
  const container = document.getElementById('run-trace-steps');

  let html = `
    <div style="display:flex;flex-direction:column;gap:0;position:relative;padding-left:28px">
      <div style="position:absolute;left:10px;top:0;bottom:0;width:2px;background:var(--border)"></div>
      <!-- Start node -->
      <div style="position:relative;margin-bottom:16px">
        <div style="position:absolute;left:-24px;top:4px;width:12px;height:12px;border-radius:50%;background:#3b82f6;border:2px solid white;box-shadow:0 0 0 2px #3b82f6"></div>
        <div style="font-size:12px;color:var(--text-muted);margin-bottom:4px">Start</div>
        <div style="background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:10px 14px;font-size:13px">
          <strong>Task:</strong> ${esc(run.task)}
        </div>
      </div>`;

  steps.forEach(step => {
    const isAssistant  = step.role === 'assistant';
    const isToolResult = step.role === 'tool_result';

    const dotColor  = isAssistant ? '#3b82f6' : (isToolResult ? '#10b981' : '#f59e0b');
    const cardColor = isAssistant ? 'rgba(59,130,246,0.06)' : (isToolResult ? 'rgba(16,185,129,0.06)' : 'rgba(245,158,11,0.06)');
    const borderColor = isAssistant ? '#3b82f6' : (isToolResult ? '#10b981' : '#f59e0b');

    const label = isAssistant
      ? `Step ${step.step_num + 1} — LLM Response`
      : `Step ${step.step_num + 1} — Tool Result: ${esc(step.tool_name || '')}`;

    const content = isAssistant
      ? `<pre style="white-space:pre-wrap;margin:0;font-size:12px;max-height:200px;overflow:auto">${esc(step.content || '')}</pre>`
      : `
        ${step.tool_input ? `<div style="margin-bottom:6px"><strong>Input:</strong> <code style="font-size:11px">${esc(JSON.stringify(step.tool_input))}</code></div>` : ''}
        <div><strong>Output:</strong><pre style="white-space:pre-wrap;margin:4px 0 0;font-size:11px;max-height:160px;overflow:auto">${esc(step.tool_output || '')}</pre></div>`;

    html += `
      <div style="position:relative;margin-bottom:16px">
        <div style="position:absolute;left:-24px;top:8px;width:12px;height:12px;border-radius:50%;background:${dotColor};border:2px solid white;box-shadow:0 0 0 2px ${dotColor}"></div>
        <div style="font-size:11px;color:var(--text-muted);margin-bottom:4px">${label}</div>
        <div style="background:${cardColor};border:1px solid ${borderColor}33;border-left:3px solid ${borderColor};border-radius:8px;padding:10px 14px;font-size:13px">
          ${content}
        </div>
      </div>`;
  });

  // Terminal node
  if (run.status === 'done' && result) {
    html += `
      <div style="position:relative;margin-bottom:16px">
        <div style="position:absolute;left:-24px;top:8px;width:14px;height:14px;border-radius:50%;background:#16a34a;border:2px solid white;box-shadow:0 0 0 3px #16a34a"></div>
        <div style="font-size:11px;color:#16a34a;margin-bottom:4px;font-weight:600">DONE</div>
        <div style="background:rgba(22,163,74,0.08);border:1px solid #16a34a44;border-left:3px solid #16a34a;border-radius:8px;padding:12px 14px;font-size:13px">
          <pre style="white-space:pre-wrap;margin:0;font-size:12px">${esc(result)}</pre>
        </div>
      </div>`;
  } else if (run.status === 'failed' && error) {
    html += `
      <div style="position:relative;margin-bottom:16px">
        <div style="position:absolute;left:-24px;top:8px;width:14px;height:14px;border-radius:50%;background:#dc2626;border:2px solid white;box-shadow:0 0 0 3px #dc2626"></div>
        <div style="font-size:11px;color:#dc2626;margin-bottom:4px;font-weight:600">FAILED</div>
        <div style="background:rgba(220,38,38,0.08);border:1px solid #dc262644;border-left:3px solid #dc2626;border-radius:8px;padding:10px 14px;font-size:13px">
          ${esc(error)}
        </div>
      </div>`;
  } else if (['queued','running'].includes(run.status)) {
    html += `
      <div style="position:relative;margin-bottom:16px">
        <div style="position:absolute;left:-28px;top:8px;width:18px;height:18px;border-radius:50%;background:var(--bg);border:2px solid #3b82f6;animation:spin 1s linear infinite"></div>
        <div style="font-size:12px;color:#3b82f6;padding:8px 0">Running… (auto-refreshing every 3s)</div>
      </div>`;
  }

  html += '</div>';
  container.innerHTML = html;
}

function closeRunTrace() {
  stopRunPoll();
  document.getElementById('run-trace-panel').style.display = 'none';
  currentRunId = null;
}

async function cancelCurrentRun() {
  if (!currentRunId) return;
  if (!confirm('Cancel this run?')) return;
  try {
    await fetch(`/v1/runs/${currentRunId}`, { method: 'DELETE' });
    stopRunPoll();
    await fetchAndRenderTrace(currentRunId);
  } catch(e) {
    alert('Error: ' + e.message);
  }
}

function stopRunPoll() {
  if (runPollInterval) { clearInterval(runPollInterval); runPollInterval = null; }
}

// ---------------------------------------------------------------------------
// Workspaces
// ---------------------------------------------------------------------------
async function loadWorkspaces() {
  const wrap = document.getElementById('workspaces-table-wrap');
  wrap.innerHTML = '<div class="empty-state">Loading…</div>';
  try {
    const wss = await apiFetch('/workspaces');
    if (!wss.length) {
      wrap.innerHTML = '<div class="empty-state">No workspaces yet. They are created automatically when agents run with a workspace name.</div>';
      return;
    }
    const rows = wss.map(w => `
      <tr style="cursor:pointer" onclick="openWorkspaceDetail('${esc(w.id)}','${esc(w.name)}')">
        <td><strong>${esc(w.name)}</strong></td>
        <td>${esc(w.description || '—')}</td>
        <td>${relTime(w.updated_at)}</td>
        <td>
          <button class="btn btn-sm" onclick="event.stopPropagation();openWorkspaceDetail('${esc(w.id)}','${esc(w.name)}')">View</button>
          <button class="btn btn-sm btn-danger" onclick="event.stopPropagation();deleteWorkspace('${esc(w.id)}','${esc(w.name)}')">Delete</button>
        </td>
      </tr>`).join('');
    wrap.innerHTML = `
      <table class="data-table">
        <thead><tr><th>Name</th><th>Description</th><th>Updated</th><th>Actions</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>`;
  } catch(e) {
    wrap.innerHTML = `<div class="empty-state error">Error: ${esc(e.message)}</div>`;
  }
}

async function openWorkspaceDetail(wsId, wsName) {
  currentWsId = wsId;
  const panel = document.getElementById('workspace-detail-panel');
  panel.style.display = '';
  document.getElementById('ws-detail-name').textContent = `Workspace: ${wsName}`;
  document.getElementById('ws-state-json').textContent = 'Loading…';
  try {
    const ws = await apiFetch(`/workspaces/${wsId}`);
    document.getElementById('ws-state-json').textContent = JSON.stringify(ws.state, null, 2);
  } catch(e) {
    document.getElementById('ws-state-json').textContent = 'Error: ' + e.message;
  }
}

function closeWorkspaceDetail() {
  document.getElementById('workspace-detail-panel').style.display = 'none';
  currentWsId = null;
}

async function clearCurrentWorkspace() {
  if (!currentWsId) return;
  if (!confirm('Clear all state from this workspace?')) return;
  try {
    await apiFetch(`/workspaces/${currentWsId}`, {
      method: 'PATCH',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ state: {} }),
    });
    document.getElementById('ws-state-json').textContent = '{}';
  } catch(e) {
    alert('Error: ' + e.message);
  }
}

async function deleteWorkspace(wsId, wsName) {
  if (!confirm(`Delete workspace "${wsName}"? This is permanent.`)) return;
  try {
    await apiFetch(`/workspaces/${wsId}`, { method: 'DELETE' });
    closeWorkspaceDetail();
    loadWorkspaces();
  } catch(e) {
    alert('Error: ' + e.message);
  }
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
function statusBadge(status) {
  const map = {
    queued:    ['badge-muted',    'Queued'],
    running:   ['badge-info',     'Running'],
    done:      ['badge-success',  'Done'],
    failed:    ['badge-danger',   'Failed'],
    cancelled: ['badge-muted',    'Cancelled'],
  };
  const [cls, label] = map[status] || ['badge-muted', status];
  return `<span class="badge ${cls}">${label}</span>`;
}

function durationMs(start, end) {
  if (!start || !end) return '—';
  const ms = new Date(end) - new Date(start);
  if (ms < 1000) return ms + 'ms';
  if (ms < 60000) return (ms/1000).toFixed(1) + 's';
  return Math.round(ms/60000) + 'm ' + Math.round((ms%60000)/1000) + 's';
}

function relTime(ts) {
  if (!ts) return '—';
  const diff = Date.now() - new Date(ts);
  const s = Math.floor(diff / 1000);
  if (s < 60)   return s + 's ago';
  if (s < 3600) return Math.floor(s/60) + 'm ago';
  if (s < 86400) return Math.floor(s/3600) + 'h ago';
  return Math.floor(s/86400) + 'd ago';
}

function esc(s) {
  if (s == null) return '';
  return String(s)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;')
    .replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
