/* Claude Accounts management — dashboard JS */
'use strict';

// ---------------------------------------------------------------------------
// Load and render accounts table
// ---------------------------------------------------------------------------
async function loadAccounts() {
  const wrap = document.getElementById('accounts-table-wrap');
  if (!wrap) return;
  let rows = null;
  try { rows = await apiFetch('/claude-accounts'); } catch (_) {}

  if (!rows || rows.error) {
    wrap.innerHTML = '<div class="empty-state">Unable to load accounts — database may not be connected.</div>';
    return;
  }
  if (rows.length === 0) {
    wrap.innerHTML = '<div class="empty-state">No Claude accounts connected yet. Click "+ Add Account" to get started.</div>';
    return;
  }

  const thead = `<thead><tr>
    <th>Name</th><th>Token prefix</th><th>Status</th><th>Expires</th>
    <th>Keys bound</th><th>Last used</th><th></th>
  </tr></thead>`;

  const tbody = rows.map(a => {
    const statusChip = {
      connected:     '<span class="chip chip-claude">Connected</span>',
      expiring_soon: '<span class="chip chip-gemini">Expiring soon</span>',
      expired:       '<span class="chip" style="background:var(--red-light);color:var(--red)">Expired</span>',
    }[a.status] || `<span class="chip">${escHtml(a.status)}</span>`;
    const expires   = a.expires_at   ? fmtTime(a.expires_at)   : '—';
    const lastUsed  = a.last_used_at ? fmtTime(a.last_used_at) : '—';
    return `<tr>
      <td style="font-weight:500">${escHtml(a.name)}</td>
      <td style="font-family:monospace;font-size:12px;color:var(--text-muted)">${escHtml(a.token_prefix)}</td>
      <td>${statusChip}</td>
      <td style="font-size:12px;color:var(--text-muted)">${expires}</td>
      <td style="font-size:12px">${a.bound_keys}</td>
      <td style="font-size:12px;color:var(--text-muted)">${lastUsed}</td>
      <td style="white-space:nowrap">
        <button class="btn btn-sm" onclick="testAccount('${a.id}', this)">Test</button>
        <button class="btn btn-sm btn-danger" onclick="deleteAccount('${a.id}', '${escHtml(a.name)}')" style="margin-left:4px">Unlink</button>
      </td>
    </tr>`;
  }).join('');

  wrap.innerHTML = `<table><colgroup>
    <col style="width:20%"><col style="width:18%"><col style="width:10%">
    <col style="width:14%"><col style="width:8%"><col style="width:14%"><col>
  </colgroup>${thead}<tbody>${tbody}</tbody></table>`;
}

// ---------------------------------------------------------------------------
// Test connection
// ---------------------------------------------------------------------------
async function testAccount(id, btn) {
  const orig = btn.textContent;
  btn.textContent = 'Testing…';
  btn.disabled = true;
  try {
    const res = await apiFetch(`/claude-accounts/${id}/test`, { method: 'POST' });
    btn.textContent = res.ok ? '✓ OK' : '✗ Failed';
    btn.style.color = res.ok ? 'var(--green)' : 'var(--red)';
    setTimeout(() => { btn.textContent = orig; btn.style.color = ''; btn.disabled = false; }, 3000);
  } catch (e) {
    btn.textContent = '✗ Error';
    btn.style.color = 'var(--red)';
    setTimeout(() => { btn.textContent = orig; btn.style.color = ''; btn.disabled = false; }, 3000);
  }
}

// ---------------------------------------------------------------------------
// Delete account
// ---------------------------------------------------------------------------
async function deleteAccount(id, name) {
  if (!confirm(`Unlink "${name}"?\nProxy keys bound to this account will fall back to the local CLI.`)) return;
  try {
    await apiFetch(`/claude-accounts/${id}`, { method: 'DELETE' });
    loadAccounts();
  } catch (e) {
    alert('Failed to unlink account: ' + e.message);
  }
}

// ---------------------------------------------------------------------------
// Add Account form
// ---------------------------------------------------------------------------
function openAccountForm() {
  document.getElementById('af-name').value  = 'Local session';
  document.getElementById('af-error').textContent = '';
  hidePasteFields();
  document.getElementById('acct-form-wrap').style.display = '';
}

function closeAccountForm() {
  document.getElementById('acct-form-wrap').style.display = 'none';
}

function showPasteFields() {
  document.getElementById('acct-method-choose').style.display = 'none';
  document.getElementById('acct-paste-fields').style.display  = '';
  document.getElementById('af-token').value = '';
}

function hidePasteFields() {
  document.getElementById('acct-method-choose').style.display = '';
  document.getElementById('acct-paste-fields').style.display  = 'none';
}

// ---------------------------------------------------------------------------
// Import from ~/.claude/credentials.json
// ---------------------------------------------------------------------------
async function importLocalSession() {
  const name = document.getElementById('af-name').value.trim() || 'Local session';
  const err  = document.getElementById('af-error');
  err.textContent = '';
  try {
    await apiFetch('/claude-accounts/import-local', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    });
    closeAccountForm();
    loadAccounts();
  } catch (e) {
    err.textContent = e.message;
  }
}

// ---------------------------------------------------------------------------
// Paste token
// ---------------------------------------------------------------------------
async function submitPasteToken() {
  const name  = document.getElementById('af-name').value.trim();
  const token = document.getElementById('af-token').value.trim();
  const err   = document.getElementById('af-error');
  err.textContent = '';
  if (!name || !token) { err.textContent = 'Name and token are required.'; return; }
  try {
    await apiFetch('/claude-accounts/paste', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, token }),
    });
    closeAccountForm();
    loadAccounts();
  } catch (e) {
    err.textContent = e.message;
  }
}
