/* AI Gateway Dashboard — Vanilla JS */
'use strict';

// ---------------------------------------------------------------------------
// Config
// ---------------------------------------------------------------------------
const API = '/dashboard/api';
const PROVIDER_COLORS = {
  'claude-cli':          '#da7756',
  'gemini-cli':          '#4285f4',
  'gemini-cli-fallback': '#f59e0b',
  'github-vision':       '#8b5cf6',
};
const PROVIDER_LABELS = {
  'claude-cli':          'Claude CLI',
  'gemini-cli':          'Gemini CLI',
  'gemini-cli-fallback': 'Gemini (fallback)',
  'github-vision':       'GitHub Vision',
};
const CATEGORY_COLORS = {
  secret:       '#ef4444',
  pii:          '#f59e0b',
  custom_regex: '#8b5cf6',
  injection:    '#0f172a',
};

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------
let tsChart         = null;
let provChart       = null;
let vlTrendChart    = null;
let vlCatChart      = null;
let dbOnline        = false;
let editingRuleId   = null;
let editingKeyId    = null;
let editingAlertId  = null;
let pendingRevealKey = null;
let selectedMonth   = null; // 'YYYY-MM'

// SSE state
let sseSource       = null;
let ssePaused       = false;
let sseRows         = [];   // buffered rows while paused
let logRows         = [];   // current displayed rows (full list from last fetch)

// ---------------------------------------------------------------------------
// Navigation
// ---------------------------------------------------------------------------
function switchView(name) {
  document.querySelectorAll('.view').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('.nav-item, .tab').forEach(el => el.classList.remove('active'));

  const view = document.getElementById('view-' + name);
  if (view) view.classList.add('active');
  document.querySelectorAll(`[data-view="${name}"]`).forEach(el => el.classList.add('active'));

  const titles = {
    overview:   ['Dashboard',   'AI Proxy Analytics'],
    logs:       ['Live Logs',   'Real-time request audit trail'],
    guardrails: ['Guardrails',  'Content policy rules & violations'],
    keys:       ['API Keys',    'Proxy key management & authentication'],
    alerts:     ['Alerts',      'Usage threshold alert rules'],
    knowledge:  ['Knowledge Base', 'Vector search & RAG context management'],
    agents:     ['Agents',         'Agent registry, runs & workspaces'],
    accounts:   ['Claude Accounts', 'Manage gateway-level Claude OAuth sessions'],
  };
  const [title, sub] = titles[name] || ['Dashboard', ''];
  document.getElementById('page-title').textContent = title;
  document.getElementById('page-sub').textContent   = sub;

  if (name === 'logs')       initLogsView();
  if (name === 'guardrails') loadGuardrailsView();
  if (name === 'keys')       loadKeys();
  if (name === 'alerts')     loadAlerts();
  if (name === 'knowledge')  loadKnowledgeBase();
  if (name === 'agents')     loadAgentsView();
  if (name === 'accounts')   loadAccounts();
}

function switchGuardrailTab(tab) {
  document.querySelectorAll('.gr-tab').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('.sub-tab').forEach(el => el.classList.remove('active'));
  const el = document.getElementById('gr-tab-' + tab);
  if (el) el.classList.add('active');
  document.querySelectorAll(`[data-subtab="${tab}"]`).forEach(el => el.classList.add('active'));
  if (tab === 'violations') loadViolations();
  if (tab === 'gr-stats')   loadGuardrailStats();
}

function loadGuardrailsView() {
  loadRules();
}

// ---------------------------------------------------------------------------
// Formatting helpers
// ---------------------------------------------------------------------------
function fmtNum(n) {
  if (n == null) return '—';
  if (n >= 1e9) return (n / 1e9).toFixed(1) + 'B';
  if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
  return String(n);
}

function fmtCost(v) {
  if (v == null) return '—';
  if (v < 0.0001) return '$0.00';
  if (v < 0.01)   return '$' + v.toFixed(5);
  return '$' + v.toFixed(4);
}

function fmtMs(ms) {
  if (ms == null) return '—';
  if (ms >= 60000) return (ms / 60000).toFixed(1) + 'm';
  if (ms >= 1000)  return (ms / 1000).toFixed(1) + 's';
  return ms + 'ms';
}

function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  const now = new Date();
  const diff = now - d;
  if (diff < 60000)   return Math.round(diff / 1000) + 's ago';
  if (diff < 3600000) return Math.round(diff / 60000) + 'm ago';
  if (diff < 86400000) return Math.round(diff / 3600000) + 'h ago';
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) +
         ' ' + d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
}

function fmtDate(iso) {
  if (!iso) return '—';
  return new Date(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}

function fmtTokens(n) {
  if (n == null || n === 0) return '';
  return '~' + fmtNum(n) + ' tokens';
}

function statusPill(code) {
  const cls = code === 200 ? 'pill-200' : code === 429 ? 'pill-429' : (code >= 500 ? 'pill-502' : code === 400 ? 'pill-400' : 'pill-other');
  return `<span class="pill ${cls}">${code}</span>`;
}

function providerChip(p) {
  if (!p) return '<span class="chip chip-unknown">—</span>';
  let cls = 'chip-unknown', label = PROVIDER_LABELS[p] || p;
  if (p === 'claude-cli')          cls = 'chip-claude';
  else if (p === 'gemini-cli')     cls = 'chip-gemini';
  else if (p.includes('fallback')) cls = 'chip-fallback';
  else if (p === 'github-vision')  cls = 'chip-vision';
  return `<span class="chip ${cls}">${label}</span>`;
}

function categoryChip(cat) {
  const labels = { secret: 'Secret', pii: 'PII', custom_regex: 'Custom', injection: 'Injection' };
  const classes = { secret: 'chip-claude', pii: 'chip-fallback', custom_regex: 'chip-vision', injection: 'chip-unknown' };
  return `<span class="chip ${classes[cat] || 'chip-unknown'}">${labels[cat] || cat}</span>`;
}

function severityPill(s) {
  const cls = s === 'critical' ? 'pill-502' : s === 'high' ? 'pill-429' : s === 'medium' ? 'pill-other' : 'pill-200';
  return `<span class="pill ${cls}">${s}</span>`;
}

function actionChip(a) {
  return a === 'block'
    ? '<span class="chip chip-claude">Block</span>'
    : '<span class="chip chip-gemini">Redact</span>';
}

function roleChip(role) {
  const cls = role === 'admin' ? 'role-chip-admin' : 'role-chip-user';
  return `<span class="${cls}">${role}</span>`;
}

// ---------------------------------------------------------------------------
// API helpers
// ---------------------------------------------------------------------------
async function apiFetch(path, options) {
  try {
    const r = await fetch(API + path, options);
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(body.detail || 'HTTP ' + r.status);
    }
    if (r.status === 204) return null;
    return await r.json();
  } catch (e) {
    console.warn('API fetch failed:', path, e);
    throw e;
  }
}

// ---------------------------------------------------------------------------
// Database status check
// ---------------------------------------------------------------------------
async function checkDbStatus() {
  let data = null;
  try { data = await apiFetch('/logs/recent?limit=1'); } catch (_) {}
  dbOnline = data !== null && !data?.error;

  const dot    = document.getElementById('db-status-dot');
  const label  = document.getElementById('db-status-label');
  const sub    = document.getElementById('db-status-sub');
  const banner = document.getElementById('db-banner');

  if (dbOnline) {
    dot.className     = 'status-dot';
    label.textContent = 'Database';
    sub.textContent   = 'Connected';
    banner.classList.remove('visible');
  } else {
    dot.className     = 'status-dot offline';
    label.textContent = 'Database';
    sub.textContent   = 'Offline';
    banner.classList.add('visible');
  }
}

// ---------------------------------------------------------------------------
// Month helpers
// ---------------------------------------------------------------------------
function isCurrentMonth(m) {
  const now = new Date();
  return m === `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`;
}

function monthBoundsISO(m) {
  const [year, mon] = m.split('-').map(Number);
  const start = new Date(Date.UTC(year, mon - 1, 1));
  const end   = isCurrentMonth(m) ? new Date() : new Date(Date.UTC(year, mon, 1));
  return { start: start.toISOString(), end: end.toISOString() };
}

function buildMonthOptions() {
  const sel = document.getElementById('month-select');
  if (!sel) return;
  sel.innerHTML = '';
  const now = new Date();
  for (let i = 0; i < 12; i++) {
    const d     = new Date(now.getFullYear(), now.getMonth() - i, 1);
    const value = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
    const label = d.toLocaleDateString(undefined, { year: 'numeric', month: 'long' });
    const opt   = document.createElement('option');
    opt.value   = value;
    opt.textContent = i === 0 ? label + ' (current)' : label;
    sel.appendChild(opt);
  }
  selectedMonth = sel.value;
}

// ---------------------------------------------------------------------------
// Overview stats
// ---------------------------------------------------------------------------
async function loadStats(month) {
  const url = month ? `/usage/overview?month=${encodeURIComponent(month)}` : '/usage/overview';
  let data = null;
  try { data = await apiFetch(url); } catch (_) {}
  if (!data || data.error) return;

  const isCurrent = !month || isCurrentMonth(month);

  // When month param is used: data.summary = aggregate, data.today = today's values
  // Legacy (no param): data.today, data.week, data.month
  const agg   = month ? (data.summary || {}) : (data.month || {});
  const today = data.today || {};

  // Requests
  document.getElementById('s-requests').textContent = fmtNum(agg.requests || 0);
  document.getElementById('s-requests-week').innerHTML = isCurrent
    ? `<span class="badge badge-gray">${fmtNum(today.requests || 0)} today</span>`
    : '';

  // Characters
  const totalChars = (agg.prompt_chars || 0) + (agg.response_chars || 0);
  document.getElementById('s-chars').textContent = fmtNum(totalChars);
  const tokEl = document.getElementById('s-chars-tokens');
  tokEl.innerHTML = fmtTokens(agg.est_tokens)
    ? `<span class="badge badge-blue">${fmtTokens(agg.est_tokens)}</span>`
    : '<span style="color:var(--text-label)">No traffic yet</span>';

  // Cost
  document.getElementById('s-cost').textContent = fmtCost(agg.est_cost_usd || 0);
  document.getElementById('s-cost-month').innerHTML = isCurrent
    ? `<span class="badge badge-gray">${fmtCost(today.est_cost_usd || 0)} today</span>`
    : '';

  // Latency
  const lat = agg.avg_latency_ms || 0;
  document.getElementById('s-latency').textContent = lat > 0 ? fmtMs(lat) : '—';
  const latSub = document.getElementById('s-latency-sub');
  if (latSub) latSub.textContent = isCurrent ? 'this month (200 OK)' : 'monthly avg (200 OK)';

  // Guardrail hits
  const violations = agg.blocked || 0;
  document.getElementById('s-violations').textContent = fmtNum(violations);
  const badge = document.getElementById('guardrails-badge');
  if (violations > 0) {
    badge.textContent = violations;
    badge.style.display = '';
  } else {
    badge.style.display = 'none';
  }
  document.getElementById('s-violations-sub').innerHTML = isCurrent
    ? `<span class="badge badge-gray">${fmtNum(today.blocked || 0)} today</span>`
    : '';
}

// ---------------------------------------------------------------------------
// Time series chart
// ---------------------------------------------------------------------------
async function loadTimeseriesChart(month) {
  const { start, end } = monthBoundsISO(month);
  const url = `/usage/timeseries?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}&interval=day`;
  let rows = null;
  try { rows = await apiFetch(url); } catch (_) {}
  if (!rows || rows.error) return;

  // Build labels for every day of the selected month
  const [year, mon] = month.split('-').map(Number);
  const daysInMonth = new Date(year, mon, 0).getDate();
  const labels = [];
  for (let d = 1; d <= daysInMonth; d++) {
    labels.push(`${month}-${String(d).padStart(2, '0')}`);
  }

  const buckets = {};
  const providers = new Set();
  for (const r of rows) {
    const key = r.bucket ? r.bucket.slice(0, 10) : '';
    if (!key) continue;
    if (!buckets[key]) buckets[key] = {};
    buckets[key][r.provider_used] = (buckets[key][r.provider_used] || 0) + (r.requests || 0);
    providers.add(r.provider_used);
  }

  const provList = [...providers].sort();
  const datasets = provList.map(p => ({
    label: PROVIDER_LABELS[p] || p,
    data: labels.map(l => buckets[l]?.[p] || 0),
    backgroundColor: (PROVIDER_COLORS[p] || '#999') + '33',
    borderColor: PROVIDER_COLORS[p] || '#999',
    borderWidth: 2,
    fill: true,
    tension: 0.3,
    pointRadius: 3,
    pointHoverRadius: 5,
  }));

  if (tsChart) { tsChart.destroy(); tsChart = null; }

  const wrap = document.getElementById('chart-timeseries-wrap');
  if (datasets.length === 0) {
    wrap.innerHTML = '<div class="empty-state">No data for this month</div>';
    return;
  }

  if (!wrap.querySelector('canvas')) {
    const c = document.createElement('canvas');
    c.id = 'chart-timeseries';
    wrap.innerHTML = '';
    wrap.appendChild(c);
  }

  tsChart = new Chart(document.getElementById('chart-timeseries'), {
    type: 'line',
    data: { labels: labels.map(l => {
      const d = new Date(l + 'T12:00:00');
      return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
    }), datasets },
    options: {
      responsive: true, maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { position: 'top', labels: { font: { size: 11 }, boxWidth: 10, padding: 12 } },
        tooltip: { backgroundColor: '#fff', titleColor: '#0f172a', bodyColor: '#64748b', borderColor: '#e2e8f0', borderWidth: 1, padding: 10, cornerRadius: 8 },
      },
      scales: {
        x: { grid: { display: false }, ticks: { font: { size: 11 }, color: '#94a3b8' } },
        y: { grid: { color: '#f1f5f9' }, ticks: { font: { size: 11 }, color: '#94a3b8', precision: 0 }, beginAtZero: true },
      },
    },
  });

  const monthName = new Date(year, mon - 1, 1).toLocaleDateString(undefined, { year: 'numeric', month: 'long' });
  document.getElementById('chart-range-label').textContent =
    isCurrentMonth(month) ? `${monthName} (so far)` : monthName;
}

// ---------------------------------------------------------------------------
// Provider breakdown chart + list
// ---------------------------------------------------------------------------
async function loadProviderChart(month) {
  const { start, end } = monthBoundsISO(month);
  let rows = null;
  try { rows = await apiFetch(`/usage/by-provider?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`); } catch (_) {}
  if (!rows || rows.error) return;

  const labels = rows.map(r => PROVIDER_LABELS[r.provider_used] || r.provider_used);
  const data   = rows.map(r => r.requests || 0);
  const colors = rows.map(r => PROVIDER_COLORS[r.provider_used] || '#94a3b8');
  const total  = data.reduce((a, b) => a + b, 0);

  const canvas = document.getElementById('chart-provider');
  if (provChart) { provChart.destroy(); provChart = null; }

  if (data.length === 0 || total === 0) {
    document.getElementById('provider-list').innerHTML =
      '<div style="font-size:12px;color:var(--text-muted);text-align:center;padding:16px">No data yet</div>';
    return;
  }

  provChart = new Chart(canvas, {
    type: 'doughnut',
    data: {
      labels,
      datasets: [{ data, backgroundColor: colors, borderWidth: 2, borderColor: '#fff', hoverOffset: 6 }],
    },
    options: {
      responsive: true, maintainAspectRatio: false, cutout: '65%',
      plugins: {
        legend: { display: false },
        tooltip: { backgroundColor: '#fff', titleColor: '#0f172a', bodyColor: '#64748b', borderColor: '#e2e8f0', borderWidth: 1, padding: 10, cornerRadius: 8 },
      },
    },
  });

  const listEl = document.getElementById('provider-list');
  listEl.innerHTML = rows.map(r => {
    const pct = total > 0 ? Math.round((r.requests / total) * 100) : 0;
    const col = PROVIDER_COLORS[r.provider_used] || '#94a3b8';
    return `<div class="provider-row">
      <div class="provider-dot" style="background:${col}"></div>
      <div class="provider-name">${PROVIDER_LABELS[r.provider_used] || r.provider_used}</div>
      <div class="provider-count">${fmtNum(r.requests)}</div>
      <div class="provider-pct">${pct}%</div>
    </div>`;
  }).join('');

  const [year, mon] = month.split('-').map(Number);
  const monthName = new Date(year, mon - 1, 1).toLocaleDateString(undefined, { year: 'numeric', month: 'long' });
  document.getElementById('provider-range-label').textContent =
    isCurrentMonth(month) ? `${monthName} (so far)` : monthName;
}

// ---------------------------------------------------------------------------
// Recent requests table (overview)
// ---------------------------------------------------------------------------
async function loadRecentTable() {
  let rows = null;
  try { rows = await apiFetch('/logs/recent?limit=10'); } catch (_) {}
  const wrap = document.getElementById('recent-table-wrap');

  if (!rows || rows.error || rows.length === 0) {
    wrap.innerHTML = '<div class="empty-state">No requests logged yet</div>';
    return;
  }
  wrap.innerHTML = buildLogsTable(rows);
}

// ---------------------------------------------------------------------------
// Live Logs view — SSE-powered
// ---------------------------------------------------------------------------

function initLogsView() {
  // Load initial batch from REST, then switch to SSE for new entries
  loadLogsInitial();
  connectSse();
}

async function loadLogsInitial() {
  const provider = document.getElementById('filter-provider')?.value || '';
  const status   = document.getElementById('filter-status')?.value   || '';
  const limit    = document.getElementById('filter-limit')?.value    || '50';

  let qs = `?limit=${limit}`;
  if (provider) qs += `&provider=${encodeURIComponent(provider)}`;
  if (status)   qs += `&status=${encodeURIComponent(status)}`;

  let rows = null;
  try { rows = await apiFetch('/logs/recent' + qs); } catch (_) {}
  const wrap    = document.getElementById('logs-table-wrap');
  const countEl = document.getElementById('log-count');

  if (!rows || rows.error) {
    wrap.innerHTML = '<div class="empty-state">Unable to load logs</div>';
    return;
  }

  logRows = rows;
  if (countEl) countEl.textContent = rows.length + ' rows';
  wrap.innerHTML = rows.length > 0 ? buildLogsTable(rows) : '<div class="empty-state">No requests match the filter</div>';
}

function onLogsFilterChange() {
  loadLogsInitial();
}

function connectSse() {
  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }

  const indicator = document.getElementById('sse-indicator');
  const toggleBtn = document.getElementById('sse-toggle-btn');
  if (indicator) indicator.textContent = '● Connecting…';
  if (indicator) indicator.style.color = 'var(--text-muted)';

  sseSource = new EventSource(API + '/logs/stream');

  sseSource.onopen = () => {
    if (indicator) { indicator.textContent = '● Live'; indicator.style.color = 'var(--green)'; }
    if (toggleBtn) toggleBtn.textContent = ssePaused ? 'Resume' : 'Pause';
  };

  sseSource.onerror = () => {
    if (indicator) { indicator.textContent = '● Disconnected'; indicator.style.color = 'var(--red)'; }
  };

  sseSource.onmessage = (e) => {
    let row;
    try { row = JSON.parse(e.data); } catch (_) { return; }
    if (row.error) return;

    if (ssePaused) {
      sseRows.push(row);
      return;
    }

    // Prepend to displayed rows (newest first), cap at current filter limit
    const limit = parseInt(document.getElementById('filter-limit')?.value || '50');
    logRows = [row, ...logRows].slice(0, limit);
    renderLogsTable();
  };
}

function toggleSse() {
  ssePaused = !ssePaused;
  const btn = document.getElementById('sse-toggle-btn');
  if (btn) btn.textContent = ssePaused ? 'Resume' : 'Pause';

  if (!ssePaused && sseRows.length > 0) {
    // Flush buffered rows
    const limit = parseInt(document.getElementById('filter-limit')?.value || '50');
    logRows = [...sseRows, ...logRows].slice(0, limit);
    sseRows = [];
    renderLogsTable();
  }
}

function renderLogsTable() {
  const wrap    = document.getElementById('logs-table-wrap');
  const countEl = document.getElementById('log-count');
  if (!wrap) return;
  if (countEl) countEl.textContent = logRows.length + ' rows';
  wrap.innerHTML = logRows.length > 0
    ? buildLogsTable(logRows)
    : '<div class="empty-state">No requests match the filter</div>';
}

// Legacy polling path (used by overview)
async function loadLogs() {
  loadLogsInitial();
}

// ---------------------------------------------------------------------------
// Shared table builder (request logs)
// ---------------------------------------------------------------------------
function buildLogsTable(rows) {
  const maxLat = Math.max(...rows.map(r => r.latency_ms || 0), 1);
  const thead = `
    <thead><tr>
      <th>Time</th>
      <th>Model</th>
      <th>Provider</th>
      <th>Prompt</th>
      <th>Response</th>
      <th>Latency</th>
      <th>Shield</th>
      <th>Status</th>
    </tr></thead>`;

  const tbody = rows.map(r => {
    const pct = Math.min(100, Math.round(((r.latency_ms || 0) / maxLat) * 100));
    const latCell = `<div class="latency-bar-wrap">
      <span>${fmtMs(r.latency_ms)}</span>
      <div class="latency-bar"><div class="latency-bar-fill" style="width:${pct}%"></div></div>
    </div>`;
    const shieldCell = r.guardrail_actions > 0
      ? `<span class="shield-badge ${r.blocked_by_guardrail ? 'shield-blocked' : 'shield-active'}" title="${r.guardrail_actions} guardrail action(s)">🛡 ${r.guardrail_actions}</span>`
      : `<span class="shield-badge shield-none">—</span>`;
    return `<tr>
      <td style="white-space:nowrap;color:var(--text-muted);font-size:12px">${fmtTime(r.created_at)}</td>
      <td style="font-weight:500">${r.model_requested || '—'}</td>
      <td>${providerChip(r.provider_used)}</td>
      <td>${fmtNum(r.prompt_chars)} <span style="font-size:11px;color:var(--text-muted)">chars</span></td>
      <td>${fmtNum(r.response_chars)} <span style="font-size:11px;color:var(--text-muted)">chars</span></td>
      <td>${latCell}</td>
      <td>${shieldCell}</td>
      <td>${statusPill(r.status_code)}</td>
    </tr>`;
  }).join('');

  return `<table>${thead}<tbody>${tbody}</tbody></table>`;
}

// ---------------------------------------------------------------------------
// Month selector
// ---------------------------------------------------------------------------
function onMonthChange() {
  const sel = document.getElementById('month-select');
  if (!sel) return;
  selectedMonth = sel.value;
  const hint = document.getElementById('month-bar-hint');
  if (hint) hint.textContent = isCurrentMonth(selectedMonth) ? 'Live data up to now' : 'Historical snapshot';
  loadOverview(selectedMonth);
}

async function loadOverview(month) {
  await Promise.all([loadStats(month), loadTimeseriesChart(month), loadProviderChart(month)]);
  loadRecentTable();
}

// ---------------------------------------------------------------------------
// ── Guardrails ─────────────────────────────────────────────────────────────
// ---------------------------------------------------------------------------

async function loadRules() {
  let rows = null;
  try { rows = await apiFetch('/guardrails'); } catch (_) {}
  const wrap = document.getElementById('rules-table-wrap');
  if (!rows) {
    wrap.innerHTML = '<div class="empty-state">Unable to load rules</div>';
    return;
  }
  if (rows.length === 0) {
    wrap.innerHTML = '<div class="empty-state">No rules yet</div>';
    return;
  }

  const thead = `<thead><tr>
    <th>Name</th><th>Category</th><th>Action</th><th>Severity</th>
    <th>Priority</th><th>Hits 30d</th><th>Last hit</th><th>Enabled</th><th></th>
  </tr></thead>`;

  const tbody = rows.map(r => `<tr class="${r.enabled ? '' : 'row-disabled'}">
    <td style="font-weight:500;max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escHtml(r.description || '')}">${escHtml(r.name)}</td>
    <td>${categoryChip(r.category)}</td>
    <td>${actionChip(r.action)}</td>
    <td>${severityPill(r.severity)}</td>
    <td style="color:var(--text-muted);font-size:12px">${r.priority}</td>
    <td>${r.matches_30d > 0 ? `<span style="color:var(--amber);font-weight:600">${fmtNum(r.matches_30d)}</span>` : '<span style="color:var(--text-label)">0</span>'}</td>
    <td style="color:var(--text-muted);font-size:12px">${r.last_triggered ? fmtTime(r.last_triggered) : '—'}</td>
    <td>
      <label class="toggle">
        <input type="checkbox" ${r.enabled ? 'checked' : ''} onchange="toggleRule('${r.id}', this.checked)"/>
        <span class="toggle-slider"></span>
      </label>
    </td>
    <td>
      <button class="btn btn-sm" onclick="editRule(${JSON.stringify(r).replace(/"/g,'&quot;')})">Edit</button>
      <button class="btn btn-sm btn-danger" onclick="deleteRule('${r.id}', '${escHtml(r.name)}')">Del</button>
    </td>
  </tr>`).join('');

  wrap.innerHTML = `<table>${thead}<tbody>${tbody}</tbody></table>`;
}

async function loadViolations() {
  const severity = document.getElementById('viol-severity')?.value || '';
  const limit    = document.getElementById('viol-limit')?.value    || '50';
  let qs = `?limit=${limit}`;
  if (severity) qs += `&severity=${encodeURIComponent(severity)}`;

  let rows = null;
  try { rows = await apiFetch('/guardrails/violations' + qs); } catch (_) {}
  const wrap    = document.getElementById('violations-table-wrap');
  const countEl = document.getElementById('viol-count');

  if (!rows) {
    wrap.innerHTML = '<div class="empty-state">Unable to load violations</div>';
    return;
  }
  if (countEl) countEl.textContent = rows.length + ' rows';
  if (rows.length === 0) {
    wrap.innerHTML = '<div class="empty-state">No violations logged yet</div>';
    return;
  }

  const thead = `<thead><tr>
    <th>Time</th><th>Rule</th><th>Category</th><th>Severity</th>
    <th>Action</th><th>Location</th><th>Matched text</th>
  </tr></thead>`;

  const tbody = rows.map(r => `<tr>
    <td style="white-space:nowrap;color:var(--text-muted);font-size:12px">${fmtTime(r.created_at)}</td>
    <td style="font-weight:500;font-size:12px">${escHtml(r.rule_name || '—')}</td>
    <td>${categoryChip(r.category)}</td>
    <td>${severityPill(r.severity)}</td>
    <td>${r.action_taken === 'blocked' ? '<span class="pill pill-502">blocked</span>' : '<span class="pill pill-other">redacted</span>'}</td>
    <td style="font-size:11px;color:var(--text-muted);font-family:monospace">${escHtml(r.match_location || '')}</td>
    <td>
      <span class="reveal-wrap">
        <button class="btn btn-sm" onclick="this.nextElementSibling.style.display='';this.style.display='none'">Reveal</button>
        <code style="display:none;font-size:11px;background:var(--red-bg);color:var(--red);padding:2px 6px;border-radius:4px">${escHtml(r.matched_text || '')}</code>
      </span>
    </td>
  </tr>`).join('');

  wrap.innerHTML = `<table>${thead}<tbody>${tbody}</tbody></table>`;
}

async function loadGuardrailStats() {
  let data = null;
  try { data = await apiFetch('/guardrails/stats'); } catch (_) {}
  if (!data) return;

  const today = data.today || {};
  document.getElementById('gs-today-total').textContent   = fmtNum(today.total   || 0);
  document.getElementById('gs-today-blocked').textContent  = fmtNum(today.blocked  || 0);
  document.getElementById('gs-today-redacted').textContent = fmtNum(today.redacted || 0);

  const days    = (data.by_day || []).map(r => r.day ? r.day.slice(0, 10) : '');
  const totals  = (data.by_day || []).map(r => r.violations || 0);
  const blocked = (data.by_day || []).map(r => r.blocked    || 0);

  if (vlTrendChart) { vlTrendChart.destroy(); vlTrendChart = null; }
  const trendCanvas = document.getElementById('chart-violations-trend');
  if (trendCanvas && days.length > 0) {
    vlTrendChart = new Chart(trendCanvas, {
      type: 'bar',
      data: {
        labels: days.map(d => { const dt = new Date(d + 'T12:00:00'); return dt.toLocaleDateString(undefined,{month:'short',day:'numeric'}); }),
        datasets: [
          { label: 'Total',   data: totals,  backgroundColor: '#f59e0b33', borderColor: '#f59e0b', borderWidth: 2 },
          { label: 'Blocked', data: blocked, backgroundColor: '#ef444433', borderColor: '#ef4444', borderWidth: 2 },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        plugins: { legend: { position: 'top', labels: { font: { size: 11 }, boxWidth: 10, padding: 12 } } },
        scales: {
          x: { grid: { display: false }, ticks: { font: { size: 11 }, color: '#94a3b8' } },
          y: { grid: { color: '#f1f5f9' }, ticks: { font: { size: 11 }, color: '#94a3b8', precision: 0 }, beginAtZero: true },
        },
      },
    });
  }

  const cats   = (data.by_category || []).filter(r => r.violations > 0);
  const catColors = cats.map(r => CATEGORY_COLORS[r.category] || '#94a3b8');
  if (vlCatChart) { vlCatChart.destroy(); vlCatChart = null; }
  const catCanvas = document.getElementById('chart-violations-category');
  if (catCanvas && cats.length > 0) {
    vlCatChart = new Chart(catCanvas, {
      type: 'doughnut',
      data: {
        labels: cats.map(r => r.category),
        datasets: [{ data: cats.map(r => r.violations), backgroundColor: catColors, borderWidth: 2, borderColor: '#fff' }],
      },
      options: {
        responsive: true, maintainAspectRatio: false, cutout: '60%',
        plugins: {
          legend: { position: 'bottom', labels: { font: { size: 11 }, boxWidth: 10, padding: 10 } },
          tooltip: { backgroundColor: '#fff', titleColor: '#0f172a', bodyColor: '#64748b', borderColor: '#e2e8f0', borderWidth: 1, padding: 10 },
        },
      },
    });
  }

  const rulesWrap = document.getElementById('gr-stats-rules-wrap');
  const byRule = (data.by_rule || []).filter(r => r.violations > 0);
  if (byRule.length === 0) {
    rulesWrap.innerHTML = '<div class="empty-state">No violations recorded</div>';
  } else {
    const maxV = Math.max(...byRule.map(r => r.violations), 1);
    rulesWrap.innerHTML = '<table><thead><tr><th>Rule</th><th>Category</th><th>Severity</th><th>Violations (30d)</th></tr></thead><tbody>' +
      byRule.map(r => `<tr>
        <td style="font-weight:500">${escHtml(r.rule_name)}</td>
        <td>${categoryChip(r.category)}</td>
        <td>${severityPill(r.severity)}</td>
        <td>
          <div class="latency-bar-wrap">
            <span>${fmtNum(r.violations)}</span>
            <div class="latency-bar"><div class="latency-bar-fill" style="width:${Math.round(r.violations/maxV*100)}%;background:var(--amber)"></div></div>
          </div>
        </td>
      </tr>`).join('') + '</tbody></table>';
  }
}

// ---------------------------------------------------------------------------
// Rule CRUD
// ---------------------------------------------------------------------------
function openRuleForm(rule) {
  editingRuleId = rule ? rule.id : null;
  document.getElementById('rule-form-title').textContent = rule ? 'Edit Rule' : 'New Rule';
  document.getElementById('rf-name').value        = rule?.name        || '';
  document.getElementById('rf-category').value    = rule?.category    || 'secret';
  document.getElementById('rf-action').value      = rule?.action      || 'redact';
  document.getElementById('rf-severity').value    = rule?.severity    || 'high';
  document.getElementById('rf-priority').value    = rule?.priority    ?? 100;
  document.getElementById('rf-replacement').value = rule?.replacement || '[REDACTED]';
  document.getElementById('rf-pattern').value     = rule?.pattern     || '';
  document.getElementById('rf-description').value = rule?.description || '';
  document.getElementById('rf-test-input').value  = '';
  document.getElementById('rf-test-result').innerHTML = '';
  document.getElementById('rule-form-error').textContent = '';
  document.getElementById('rule-form-wrap').style.display = '';
  document.getElementById('rf-name').focus();
}

function closeRuleForm() {
  document.getElementById('rule-form-wrap').style.display = 'none';
  editingRuleId = null;
}

function editRule(ruleObj) {
  openRuleForm(ruleObj);
}

async function submitRuleForm() {
  const body = {
    name:        document.getElementById('rf-name').value.trim(),
    category:    document.getElementById('rf-category').value,
    action:      document.getElementById('rf-action').value,
    severity:    document.getElementById('rf-severity').value,
    priority:    parseInt(document.getElementById('rf-priority').value),
    replacement: document.getElementById('rf-replacement').value.trim() || '[REDACTED]',
    pattern:     document.getElementById('rf-pattern').value.trim() || null,
    description: document.getElementById('rf-description').value.trim() || null,
  };

  const errEl = document.getElementById('rule-form-error');
  if (!body.name) { errEl.textContent = 'Name is required'; return; }

  try {
    if (editingRuleId) {
      await apiFetch(`/guardrails/${editingRuleId}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
    } else {
      await apiFetch('/guardrails', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
    }
    closeRuleForm();
    loadRules();
  } catch (e) {
    errEl.textContent = e.message || 'Save failed';
  }
}

async function toggleRule(id, enabled) {
  try {
    await apiFetch(`/guardrails/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
    loadRules();
  } catch (e) {
    alert('Failed to update rule: ' + (e.message || e));
    loadRules();
  }
}

async function deleteRule(id, name) {
  if (!confirm(`Delete rule "${name}"? Violation history is preserved.`)) return;
  try {
    await apiFetch(`/guardrails/${id}`, { method: 'DELETE' });
    loadRules();
  } catch (e) {
    alert('Delete failed: ' + (e.message || e));
  }
}

async function testCurrentPattern() {
  const ruleId    = editingRuleId;
  const testInput = document.getElementById('rf-test-input').value;
  const resultEl  = document.getElementById('rf-test-result');

  if (!testInput.trim()) { resultEl.innerHTML = '<span style="color:var(--text-muted)">Enter some text to test</span>'; return; }

  if (!ruleId) {
    const pattern = document.getElementById('rf-pattern').value.trim();
    if (!pattern) { resultEl.innerHTML = '<span style="color:var(--text-muted)">Enter a pattern first</span>'; return; }
    try {
      const re = new RegExp(pattern, 'gd');
      const matches = [...testInput.matchAll(re)];
      if (matches.length === 0) {
        resultEl.innerHTML = '<span style="color:var(--green)">✓ No matches found</span>';
      } else {
        resultEl.innerHTML = `<span style="color:var(--amber)">⚠ ${matches.length} match(es): ${matches.map(m => `<code style="background:var(--amber-bg);padding:1px 4px;border-radius:3px">${escHtml(m[0])}</code>`).join(', ')}</span>`;
      }
    } catch (e) {
      resultEl.innerHTML = `<span style="color:var(--red)">Invalid regex: ${e.message}</span>`;
    }
    return;
  }

  try {
    const data = await apiFetch(`/guardrails/${ruleId}/test`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ test_input: testInput }),
    });
    if (data.note) {
      resultEl.innerHTML = `<span style="color:var(--text-muted)">${data.note}</span>`;
    } else if (data.matches.length === 0) {
      resultEl.innerHTML = '<span style="color:var(--green)">✓ No matches found</span>';
    } else {
      resultEl.innerHTML = `<span style="color:var(--amber)">⚠ ${data.matches.length} match(es): ${data.matches.map(m => `<code style="background:var(--amber-bg);padding:1px 4px;border-radius:3px">${escHtml(m.matched_text)}</code>`).join(', ')}</span>`;
    }
  } catch (e) {
    resultEl.innerHTML = `<span style="color:var(--red)">Test failed: ${e.message}</span>`;
  }
}

// ---------------------------------------------------------------------------
// Keys management
// ---------------------------------------------------------------------------

async function loadKeys() {
  const wrap = document.getElementById('keys-table-wrap');
  let rows = null;
  try { rows = await apiFetch('/keys'); } catch (_) {}
  if (!rows || rows.error) {
    wrap.innerHTML = '<div class="empty-state">Unable to load keys — database may not be connected.</div>';
    return;
  }
  if (rows.length === 0) {
    wrap.innerHTML = '<div class="empty-state">No API keys yet. Click "+ New Key" to create one.</div>';
    return;
  }
  wrap.innerHTML = buildKeysTable(rows);
}

function buildUsageBar(used, limit, label) {
  if (!limit) return `<span style="font-size:12px;color:var(--text-muted)">Unlimited</span>`;
  const pct = Math.min(100, Math.round((used / limit) * 100));
  const color = pct >= 90 ? 'var(--red)' : pct >= 75 ? 'var(--amber)' : 'var(--primary)';
  return `
    <div style="min-width:120px">
      <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--text-muted);margin-bottom:3px">
        <span>${label}</span><span>${pct}%</span>
      </div>
      <div class="latency-bar">
        <div class="latency-bar-fill" style="width:${pct}%;background:${color}"></div>
      </div>
      <div style="font-size:10px;color:var(--text-muted);margin-top:2px">${fmtNum(used)} / ${fmtNum(limit)}</div>
    </div>`;
}

function buildKeysTable(rows) {
  const thead = `<thead><tr>
    <th>Name</th><th>Prefix</th><th>Role</th><th>Providers</th>
    <th>Daily Usage</th><th>Monthly Usage</th><th>Active</th><th>Created</th><th>Actions</th>
  </tr></thead>`;
  const tbody = rows.map(k => `<tr class="${k.active ? '' : 'row-disabled'}">
    <td><strong>${escHtml(k.name)}</strong></td>
    <td><code style="font-size:12px">${escHtml(k.key_prefix)}…</code></td>
    <td>${roleChip(k.role)}</td>
    <td>${(k.allowed_providers || []).map(p => providerChip(p.includes('claude') ? 'claude-cli' : p.includes('gemini') ? 'gemini-cli' : 'github-vision')).join(' ')}</td>
    <td>${buildUsageBar(k.chars_today || 0, k.daily_char_limit, 'Today')}</td>
    <td>${buildUsageBar(k.chars_month || 0, k.monthly_char_limit, 'This month')}</td>
    <td>
      <label class="toggle" title="${k.active ? 'Disable key' : 'Enable key'}">
        <input type="checkbox" ${k.active ? 'checked' : ''} onchange="toggleKeyActive('${k.id}', this.checked)" />
        <span class="toggle-slider"></span>
      </label>
    </td>
    <td style="font-size:12px;color:var(--text-muted)">${fmtDate(k.created_at)}</td>
    <td>
      <button class="btn btn-sm" onclick="openKeyForm(${JSON.stringify(k).replace(/"/g,'&quot;')})">Edit</button>
      <button class="btn btn-sm" onclick="regenerateKey('${k.id}', '${escHtml(k.name)}')">Rotate</button>
      <button class="btn btn-sm btn-danger" onclick="deleteKey('${k.id}', '${escHtml(k.name)}')">Delete</button>
    </td>
  </tr>`).join('');
  return `<table><colgroup><col/><col/><col/><col/><col/><col/><col/><col/><col/></colgroup>${thead}<tbody>${tbody}</tbody></table>`;
}

function openKeyForm(key = null) {
  editingKeyId = key ? key.id : null;
  document.getElementById('key-form-title').textContent = key ? 'Edit API Key' : 'New API Key';
  document.getElementById('kf-name').value    = key?.name || '';
  document.getElementById('kf-role').value    = key?.role || 'user';
  document.getElementById('kf-daily').value   = key?.daily_char_limit || '';
  document.getElementById('kf-monthly').value = key?.monthly_char_limit || '';
  const providers = key?.allowed_providers || ['claude', 'gemini', 'vision'];
  document.getElementById('kf-p-claude').checked = providers.includes('claude');
  document.getElementById('kf-p-gemini').checked = providers.includes('gemini');
  document.getElementById('kf-p-vision').checked = providers.includes('vision');
  document.getElementById('kf-expires').value = key?.expires_at
    ? new Date(key.expires_at).toISOString().slice(0, 16) : '';
  document.getElementById('key-form-error').textContent = '';
  document.getElementById('key-form-wrap').style.display = '';
  document.getElementById('kf-name').focus();
  populateAccountsDropdown(key?.claude_account_id || null);
}

function closeKeyForm() {
  document.getElementById('key-form-wrap').style.display = 'none';
  editingKeyId = null;
}

async function submitKeyForm() {
  const errEl = document.getElementById('key-form-error');
  const name = document.getElementById('kf-name').value.trim();
  if (!name) { errEl.textContent = 'Name is required'; return; }

  const providers = [];
  if (document.getElementById('kf-p-claude').checked) providers.push('claude');
  if (document.getElementById('kf-p-gemini').checked) providers.push('gemini');
  if (document.getElementById('kf-p-vision').checked) providers.push('vision');
  if (!providers.length) { errEl.textContent = 'Select at least one provider'; return; }

  const daily   = parseInt(document.getElementById('kf-daily').value)   || null;
  const monthly = parseInt(document.getElementById('kf-monthly').value) || null;
  const expires = document.getElementById('kf-expires').value || null;

  const body = {
    name, role: document.getElementById('kf-role').value,
    allowed_providers: providers,
    daily_char_limit: daily, monthly_char_limit: monthly,
    expires_at: expires ? new Date(expires).toISOString() : null,
    claude_account_id: document.getElementById('key-claude-account').value || null,
  };

  try {
    let data;
    if (editingKeyId) {
      data = await apiFetch(`/keys/${editingKeyId}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
    } else {
      data = await apiFetch('/keys', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (data.key) showKeySecretModal(data.key);
    }
    closeKeyForm();
    loadKeys();
  } catch (e) {
    errEl.textContent = e.message || 'Save failed';
  }
}

async function toggleKeyActive(id, active) {
  try {
    await apiFetch(`/keys/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ active }),
    });
    loadKeys();
  } catch (e) {
    alert('Failed to update key: ' + (e.message || e));
    loadKeys();
  }
}

async function deleteKey(id, name) {
  if (!confirm(`Delete key "${name}"? Existing request logs are preserved.`)) return;
  try {
    await apiFetch(`/keys/${id}`, { method: 'DELETE' });
    loadKeys();
  } catch (e) {
    alert('Delete failed: ' + (e.message || e));
  }
}

async function regenerateKey(id, name) {
  if (!confirm(`Rotate key "${name}"? The current key will stop working immediately.`)) return;
  try {
    const data = await apiFetch(`/keys/${id}/regenerate`, { method: 'POST' });
    if (data.key) showKeySecretModal(data.key);
    loadKeys();
  } catch (e) {
    alert('Rotation failed: ' + (e.message || e));
  }
}

function showKeySecretModal(rawKey) {
  pendingRevealKey = rawKey;
  document.getElementById('key-reveal-text').textContent = rawKey;
  document.getElementById('key-copy-btn').textContent = 'Copy to Clipboard';
  document.getElementById('key-secret-modal').style.display = 'flex';
}

function closeKeyModal() {
  document.getElementById('key-secret-modal').style.display = 'none';
  pendingRevealKey = null;
}

function copyKeyToClipboard() {
  if (!pendingRevealKey) return;
  navigator.clipboard.writeText(pendingRevealKey).then(() => {
    const btn = document.getElementById('key-copy-btn');
    btn.textContent = '✓ Copied!';
    setTimeout(() => { btn.textContent = 'Copy to Clipboard'; }, 2000);
  }).catch(() => {
    prompt('Copy this key:', pendingRevealKey);
  });
}

// Load Claude accounts into the key form dropdown
async function populateAccountsDropdown(selectedId) {
  const sel = document.getElementById('key-claude-account');
  if (!sel) return;
  try {
    const accounts = await apiFetch('/claude-accounts');
    sel.innerHTML = '<option value="">— None (use local CLI) —</option>';
    accounts.forEach(a => {
      const opt = document.createElement('option');
      opt.value = a.id;
      opt.textContent = a.name + ' (' + a.token_prefix + ')';
      if (a.id === selectedId) opt.selected = true;
      sel.appendChild(opt);
    });
  } catch (_) {}
}

// ---------------------------------------------------------------------------
// Alerts management
// ---------------------------------------------------------------------------

let _alertKeyOptions = [];  // cached for dropdown

async function loadAlerts() {
  const wrap = document.getElementById('alerts-table-wrap');
  let rows = null;
  try { rows = await apiFetch('/alerts'); } catch (_) {}

  if (!rows || rows.error) {
    wrap.innerHTML = '<div class="empty-state">Unable to load alerts — database may not be connected.</div>';
    return;
  }

  // Update badge
  const fired = rows.filter(r => r.triggered_at && r.active).length;
  const badge = document.getElementById('alerts-badge');
  if (badge) {
    badge.textContent = fired;
    badge.style.display = fired > 0 ? '' : 'none';
  }

  if (rows.length === 0) {
    wrap.innerHTML = '<div class="empty-state">No alert rules yet. Click "+ New Alert" to create one.</div>';
    return;
  }

  const thead = `<thead><tr>
    <th>Key</th><th>Limit type</th><th>Threshold</th><th>Cooldown</th>
    <th>Notify</th><th>Last fired</th><th>Active</th><th></th>
  </tr></thead>`;

  const tbody = rows.map(r => `<tr class="${r.active ? '' : 'row-disabled'}">
    <td style="font-weight:500">${r.key_name ? escHtml(r.key_name) + ' <span style="font-size:11px;color:var(--text-muted)">(' + escHtml(r.key_prefix || '') + '…)</span>' : '<span style="color:var(--text-muted)">Global</span>'}</td>
    <td><span class="chip chip-gemini">${r.limit_type}</span></td>
    <td style="font-weight:600">${r.threshold_pct}%</td>
    <td style="color:var(--text-muted);font-size:12px">${r.cooldown_minutes}m</td>
    <td style="font-size:12px">${r.notify_method}${r.webhook_url ? ' <span title="' + escHtml(r.webhook_url) + '">🔗</span>' : ''}</td>
    <td style="font-size:12px;${r.triggered_at ? 'color:var(--amber);font-weight:500' : 'color:var(--text-muted)'}">${r.triggered_at ? fmtTime(r.triggered_at) : '—'}</td>
    <td>
      <label class="toggle">
        <input type="checkbox" ${r.active ? 'checked' : ''} onchange="toggleAlert('${r.id}', this.checked)" />
        <span class="toggle-slider"></span>
      </label>
    </td>
    <td>
      <button class="btn btn-sm btn-danger" onclick="deleteAlert('${r.id}')">Delete</button>
    </td>
  </tr>`).join('');

  wrap.innerHTML = `<table>${thead}<tbody>${tbody}</tbody></table>`;
}

async function openAlertForm() {
  // Populate key dropdown
  let keys = [];
  try { keys = await apiFetch('/keys'); } catch (_) {}
  _alertKeyOptions = keys || [];

  const sel = document.getElementById('af-key');
  sel.innerHTML = '<option value="">— Global (all keys) —</option>';
  for (const k of _alertKeyOptions) {
    const opt = document.createElement('option');
    opt.value = k.id;
    opt.textContent = `${k.name} (${k.key_prefix}…)`;
    sel.appendChild(opt);
  }

  document.getElementById('af-threshold').value = 80;
  document.getElementById('af-cooldown').value  = 60;
  document.getElementById('af-limit-type').value = 'daily';
  document.getElementById('af-method').value    = 'dashboard';
  document.getElementById('af-webhook').value   = '';
  document.getElementById('alert-form-error').textContent = '';
  document.getElementById('alert-form-wrap').style.display = '';
}

function closeAlertForm() {
  document.getElementById('alert-form-wrap').style.display = 'none';
}

async function submitAlertForm() {
  const errEl = document.getElementById('alert-form-error');
  const threshold = parseInt(document.getElementById('af-threshold').value);
  if (!threshold || threshold < 1 || threshold > 100) {
    errEl.textContent = 'Threshold must be 1–100'; return;
  }

  const body = {
    key_id:           document.getElementById('af-key').value || null,
    threshold_pct:    threshold,
    limit_type:       document.getElementById('af-limit-type').value,
    notify_method:    document.getElementById('af-method').value,
    webhook_url:      document.getElementById('af-webhook').value.trim() || null,
    cooldown_minutes: parseInt(document.getElementById('af-cooldown').value) || 60,
  };

  try {
    await apiFetch('/alerts', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    closeAlertForm();
    loadAlerts();
  } catch (e) {
    errEl.textContent = e.message || 'Save failed';
  }
}

async function toggleAlert(id, active) {
  try {
    await apiFetch(`/alerts/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ active }),
    });
    loadAlerts();
  } catch (e) {
    alert('Failed: ' + (e.message || e));
    loadAlerts();
  }
}

async function deleteAlert(id) {
  if (!confirm('Delete this alert rule?')) return;
  try {
    await apiFetch(`/alerts/${id}`, { method: 'DELETE' });
    loadAlerts();
  } catch (e) {
    alert('Delete failed: ' + (e.message || e));
  }
}

// ---------------------------------------------------------------------------
// Utilities
// ---------------------------------------------------------------------------
function escHtml(s) {
  return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

// ---------------------------------------------------------------------------
// Refresh all data
// ---------------------------------------------------------------------------
async function refreshData() {
  await checkDbStatus();
  await loadOverview(selectedMonth);
}

// ---------------------------------------------------------------------------
// Knowledge Base view
// ---------------------------------------------------------------------------
async function loadKnowledgeBase() {
  document.getElementById('kb-disabled-banner').style.display = 'none';
  document.getElementById('kb-total-chunks').textContent = '…';
  document.getElementById('kb-model-status').textContent = '…';
  document.getElementById('kb-dirs-count').textContent = '…';
  document.getElementById('kb-collections-wrap').innerHTML = '<div class="empty-state">Loading…</div>';

  let status;
  try {
    status = await apiFetch('/knowledge/status');
  } catch {
    document.getElementById('kb-disabled-banner').style.display = '';
    document.getElementById('kb-disabled-banner').textContent = 'Could not reach /knowledge/status — embeddings may not be enabled.';
    document.getElementById('kb-total-chunks').textContent = '—';
    document.getElementById('kb-model-status').textContent = '—';
    document.getElementById('kb-dirs-count').textContent = '—';
    return;
  }

  if (!status.enabled) {
    document.getElementById('kb-disabled-banner').style.display = '';
  }

  document.getElementById('kb-total-chunks').textContent = status.total_chunks != null ? fmtNum(status.total_chunks) : '—';
  document.getElementById('kb-model-status').textContent = status.model_loaded ? 'Loaded' : 'Not loaded';
  const dirs = status.embed_dirs || [];
  document.getElementById('kb-dirs-count').textContent = dirs.length;
  document.getElementById('kb-dirs-list').textContent = dirs.join(', ') || 'none';

  // Collections
  let colData;
  try {
    colData = await apiFetch('/knowledge/collections');
  } catch {
    document.getElementById('kb-collections-wrap').innerHTML = '<div class="empty-state">Could not load collections.</div>';
    return;
  }
  const cols = colData.collections || [];
  if (!cols.length) {
    document.getElementById('kb-collections-wrap').innerHTML = '<div class="empty-state">No collections indexed yet.</div>';
    return;
  }
  const rows = cols.map(c => `
    <tr>
      <td>${escHtml(c.name)}</td>
      <td>${fmtNum(c.count)}</td>
      <td>${c.last_indexed ? new Date(c.last_indexed).toLocaleString() : '—'}</td>
    </tr>
  `).join('');
  document.getElementById('kb-collections-wrap').innerHTML = `
    <table class="table">
      <thead><tr><th>Collection</th><th>Chunks</th><th>Last Indexed</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>`;
}

async function kbReindex() {
  try {
    await apiFetch('/knowledge/reindex', {method: 'POST'});
    showToast('Re-indexing started in the background…');
    setTimeout(loadKnowledgeBase, 3000);
  } catch (e) {
    showToast('Re-index failed: ' + e.message, true);
  }
}

async function kbSearch() {
  const query = document.getElementById('kb-search-input').value.trim();
  const k = parseInt(document.getElementById('kb-search-k').value) || 5;
  if (!query) return;
  document.getElementById('kb-search-results').innerHTML = '<div class="empty-state">Searching…</div>';
  try {
    const data = await apiFetch('/knowledge/search', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({query, n_results: k}),
    });
    renderKbResults(data.results || []);
  } catch (e) {
    document.getElementById('kb-search-results').innerHTML = `<div class="empty-state" style="color:var(--red)">Search failed: ${escHtml(e.message)}</div>`;
  }
}

function renderKbResults(chunks) {
  if (!chunks.length) {
    document.getElementById('kb-search-results').innerHTML = '<div class="empty-state">No results found.</div>';
    return;
  }
  const html = chunks.map((c, i) => {
    const dist = typeof c.distance === 'number' ? c.distance.toFixed(3) : '—';
    const sim = typeof c.distance === 'number' ? (1 - c.distance).toFixed(2) : '—';
    const simColor = c.distance < 0.3 ? 'var(--green)' : c.distance < 0.5 ? 'var(--yellow)' : 'var(--red)';
    const meta = c.metadata || {};
    const source = escHtml(meta.source || 'unknown');
    const ctype = meta.type ? ` · ${escHtml(meta.type)}` : '';
    const lang = meta.language ? `/${escHtml(meta.language)}` : '';
    const heading = meta.heading ? ` · ${escHtml(meta.heading)}` : '';
    const doc = escHtml((c.document || '').slice(0, 400));
    return `<div style="border:1px solid var(--border);border-radius:8px;padding:12px;margin-bottom:8px">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
        <span style="font-size:12px;font-weight:600;color:var(--text-muted)">${source}${ctype}${lang}${heading}</span>
        <span style="font-size:11px;padding:2px 8px;border-radius:99px;background:${simColor}20;color:${simColor};font-weight:600">sim ${sim}</span>
      </div>
      <pre style="font-size:11px;white-space:pre-wrap;word-break:break-all;margin:0;color:var(--text)">${doc}${(c.document||'').length > 400 ? '…' : ''}</pre>
    </div>`;
  }).join('');
  document.getElementById('kb-search-results').innerHTML = html;
}

function showToast(msg, isError = false) {
  // Reuse existing pattern — log to console and show brief alert if no toast element
  console.log('[toast]', msg);
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------
document.addEventListener('DOMContentLoaded', () => {
  buildMonthOptions();
  onMonthChange();
  setInterval(refreshData, 30_000);
});
