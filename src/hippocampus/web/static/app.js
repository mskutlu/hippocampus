let TOKEN = null;
const TABS = [
  'dashboard',
  'fragments',
  'review',
  'triage',
  'graph',
  'working',
  'wiki',
  'a2a',
  'feedback',
  'settings',
];
const RESTRICTED_SETTINGS_FALLBACK = new Set([
  'a2a_peer_policy', 'a2a_enabled',
  'sync_url', 'sync_token', 'sync_server_token', 'sync_e2e_key', 'sync_require_device_tokens',
]);

const fragState = {
  offset: 0,
  limit: 50,
  total: 0,
};

let clientsLoaded = false;
const wikiState = {
  project: '',
  activePage: '',
};

async function getToken() {
  if (TOKEN) return TOKEN;
  const r = await fetch('/api/csrf');
  const j = await r.json();
  TOKEN = j.token;
  return TOKEN;
}

function showError(msg) {
  const banner = document.getElementById('error-banner');
  const text = document.getElementById('error-banner-msg');
  text.textContent = String(msg || 'Request failed');
  banner.hidden = false;
}

function clearError() {
  document.getElementById('error-banner').hidden = true;
  document.getElementById('error-banner-msg').textContent = '';
}

function spin(on) {
  document.getElementById('spin').classList.toggle('on', on);
}

function escapeHtml(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

async function api(path, { method = 'GET', body = null } = {}) {
  spin(true);
  try {
    const headers = { 'Content-Type': 'application/json' };
    if (method !== 'GET') headers['X-Hippo-Token'] = await getToken();
    const r = await fetch(path, {
      method,
      headers,
      body: body !== null ? JSON.stringify(body) : null,
    });
    if (!r.ok) {
      const t = await r.text();
      let msg = t || `HTTP ${r.status}`;
      try {
        const parsed = JSON.parse(t);
        if (parsed && parsed.detail) msg = String(parsed.detail);
      } catch (_) {}
      throw new Error(msg);
    }
    return await r.json();
  } catch (err) {
    showError(err?.message || String(err));
    throw err;
  } finally {
    spin(false);
  }
}

function switchTab(tab) {
  if (!TABS.includes(tab)) return;
  document.querySelectorAll('#main-nav button').forEach(b => {
    b.classList.toggle('active', b.dataset.tab === tab);
  });
  TABS.forEach(t => {
    document.getElementById(`tab-${t}`).hidden = t !== tab;
  });
  if (tab === 'dashboard') loadDashboard().catch(() => {});
  else if (tab === 'fragments') loadFragments().catch(() => {});
  else if (tab === 'review') loadReviewTab().catch(() => {});
  else if (tab === 'triage') loadTriage().catch(() => {});
  else if (tab === 'graph') loadGraph().catch(() => {});
  else if (tab === 'working') loadWorking().catch(() => {});
  else if (tab === 'wiki') loadWiki().catch(() => {});
  else if (tab === 'a2a') loadA2A().catch(() => {});
  else if (tab === 'feedback') loadFeedback().catch(() => {});
  else if (tab === 'settings') loadSettings().catch(() => {});
}

function renderFragmentCell(f) {
  const tags = (f.tags || []).map(t => `<span class="tag">${escapeHtml(t)}</span>`).join('');
  const pin = f.pinned ? '<span class="pinned">📌</span>' : '';
  return { tags, pin };
}

async function loadDashboard() {
  const [stats, health] = await Promise.all([api('/api/stats'), api('/api/health')]);
  const grid = document.getElementById('stats-grid');
  grid.innerHTML = [
    `<div class="panel" style="margin:0"><div class="stat">${stats.total_fragments}<small>fragments</small></div></div>`,
    `<div class="panel" style="margin:0"><div class="stat">${stats.pinned_fragments}<small>pinned</small></div></div>`,
    `<div class="panel" style="margin:0"><div class="stat">${stats.average_confidence?.toFixed?.(3) ?? '—'}<small>avg confidence</small></div></div>`,
    `<div class="panel" style="margin:0"><div class="stat">+${stats.boost_delta}<small>boost delta</small></div></div>`,
    `<div class="panel" style="margin:0"><div class="stat">-${stats.decay_delta}<small>decay / cycle</small></div></div>`,
  ].join('');

  const healthGrid = document.getElementById('health-grid');
  healthGrid.innerHTML = [
    `<div class="panel" style="margin:0"><div class="stat">${health.sessions.open}<small>open sessions</small></div></div>`,
    `<div class="panel" style="margin:0"><div class="stat">${health.sessions.no_activity}<small>no-activity sessions</small></div></div>`,
    `<div class="panel" style="margin:0"><div class="stat">${health.mirror.orphan_files}/${health.mirror.missing_files}<small>mirror orphan/missing</small></div></div>`,
    `<div class="panel" style="margin:0"><div class="stat">${health.fragments.missing_embeddings}<small>missing embeddings</small></div></div>`,
    `<div class="panel" style="margin:0"><div class="stat">${health.tags.singletons}<small>singleton tags</small></div></div>`,
  ].join('');

  const top = await api('/api/top');
  const tbody = document.querySelector('#top-table tbody');
  tbody.innerHTML = top.fragments.map(f => {
    const { tags, pin } = renderFragmentCell(f);
    return `<tr class="clickable-row" data-action="open-fragment" data-id="${escapeHtml(f.id)}">
      <td>${f.confidence.toFixed(2)}</td>
      <td>${escapeHtml(f.summary || f.content.slice(0, 80))}</td>
      <td>${tags}</td>
      <td>${pin}</td>
    </tr>`;
  }).join('');
}

async function runRecall() {
  const q = document.getElementById('recall-q').value;
  const n = parseInt(document.getElementById('recall-n').value, 10) || 5;
  if (!q) return;
  const res = await api('/api/recall', { method: 'POST', body: { query: q, limit: n } });
  const out = document.getElementById('recall-out');
  if (res.count === 0) {
    out.innerHTML = '<em>no hits</em>';
    return;
  }
  out.innerHTML = `<div class="mono">semantic_weight=${res.semantic_weight}, semantic_available=${res.semantic_available}</div>
    <table class="mt-sm"><thead><tr><th>fts#</th><th>sem#</th><th>cos</th><th>conf</th><th>summary</th></tr></thead><tbody>${
    res.fragments.map(f => `<tr class="clickable-row" data-action="open-fragment" data-id="${escapeHtml(f.id)}">
      <td class="hit-score">${f.scores?.fts_rank ?? '—'}</td>
      <td class="hit-score">${f.scores?.semantic_rank ?? '—'}</td>
      <td class="hit-score">${f.scores?.semantic ?? '—'}</td>
      <td>${f.confidence.toFixed(2)}</td>
      <td>${escapeHtml(f.summary || f.content.slice(0, 120))}</td>
    </tr>`).join('')
  }</tbody></table>`;
}

async function loadFragments() {
  const tag = document.getElementById('frag-tag').value || '';
  const project = document.getElementById('frag-project').value || '';
  const mc = parseFloat(document.getElementById('frag-min').value) || 0;
  const limitEl = document.getElementById('frag-limit');
  fragState.limit = parseInt(limitEl.value, 10) || 50;
  try {
    const pj = await api('/api/projects');
    document.getElementById('project-list').innerHTML =
      ['global', ...Object.keys(pj.projects || {})].map(n => `<option value="${escapeHtml(n)}">`).join('');
  } catch (_) {}

  const qs = new URLSearchParams({
    tag,
    project,
    min_confidence: String(mc),
    limit: String(fragState.limit),
    offset: String(fragState.offset),
  });
  const res = await api(`/api/fragments?${qs}`);
  fragState.total = res.total ?? res.count ?? res.fragments.length;
  if (fragState.offset >= fragState.total && fragState.offset > 0) {
    fragState.offset = Math.max(0, Math.floor((fragState.total - 1) / fragState.limit) * fragState.limit);
    return loadFragments();
  }

  const tbody = document.querySelector('#frag-table tbody');
  tbody.innerHTML = res.fragments.map(f => {
    const { tags, pin } = renderFragmentCell(f);
    return `<tr class="clickable-row" data-action="open-fragment" data-id="${escapeHtml(f.id)}">
      <td>${f.confidence.toFixed(2)}</td>
      <td>${f.accessed}</td>
      <td>${escapeHtml(f.project || '')}</td>
      <td>${escapeHtml(f.summary || f.content.slice(0, 80))}</td>
      <td>${tags}</td>
      <td>${pin}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="6"><em>no fragments</em></td></tr>';

  const start = fragState.total === 0 ? 0 : fragState.offset + 1;
  const end = Math.min(fragState.offset + res.fragments.length, fragState.total);
  document.getElementById('frag-page-info').textContent =
    `${start}-${end} of ${fragState.total}`;
  document.getElementById('frag-prev').disabled = fragState.offset <= 0;
  document.getElementById('frag-next').disabled = fragState.offset + fragState.limit >= fragState.total;
}

async function createFragment() {
  const content = document.getElementById('new-content').value.trim();
  if (!content) return;
  const summary = document.getElementById('new-summary').value.trim() || null;
  const tags = (document.getElementById('new-tags').value || '').split(',').map(s => s.trim()).filter(Boolean);
  const pinned = document.getElementById('new-pin').checked;
  await api('/api/fragments', { method: 'POST', body: { content, summary, tags, pinned } });
  ['new-content', 'new-summary', 'new-tags'].forEach(id => { document.getElementById(id).value = ''; });
  document.getElementById('new-pin').checked = false;
  fragState.offset = 0;
  await loadFragments();
}

async function loadReviewTab() {
  await Promise.all([loadReview(), loadRadar()]);
}

async function loadReview() {
  const sourceType = document.getElementById('review-source-type').value.trim();
  const qs = new URLSearchParams({ limit: '50' });
  if (sourceType) qs.set('source_type', sourceType);
  const res = await api(`/api/review?${qs}`);
  const candidates = res.candidates || [];
  document.getElementById('review-count').textContent = `${candidates.length} candidate(s)`;
  const list = document.getElementById('review-list');
  if (!candidates.length) {
    list.innerHTML = '<em>no candidates awaiting review</em>';
    return;
  }
  list.innerHTML = candidates.map(f => {
    const tags = (f.tags || []).map(t => `<span class="tag">${escapeHtml(t)}</span>`).join('');
    const neighbors = (f.review_neighbors || []).map(n => `
      <div class="mt-sm">
        <button type="button" class="link-btn mono" data-action="open-fragment" data-id="${escapeHtml(n.id)}">${escapeHtml(n.id)}</button>
        <span class="mono">(${n.score ?? '—'})</span>
        <span>${escapeHtml(n.summary || n.content || '')}</span>
      </div>
    `).join('');
    return `
      <div class="card">
        <div class="card-head">
          <button type="button" class="link-btn mono" data-action="open-fragment" data-id="${escapeHtml(f.id)}">${escapeHtml(f.id)}</button>
          <span class="badge badge-warn">${escapeHtml(f.source_type || 'candidate')}</span>
          ${f.project ? `<span class="tag">${escapeHtml(f.project)}</span>` : '<span class="tag">global</span>'}
          <span class="mono">${escapeHtml((f.created_at || '').slice(0, 19).replace('T', ' '))}</span>
          <span class="spacer"></span>
          <button type="button" class="act" data-action="review-approve" data-id="${escapeHtml(f.id)}">Approve</button>
          <button type="button" class="act danger" data-action="review-reject" data-id="${escapeHtml(f.id)}">Reject</button>
        </div>
        <div><strong>${escapeHtml(f.summary || '(no summary)')}</strong></div>
        <pre class="pre-wrap mt-sm">${escapeHtml(f.content)}</pre>
        <div class="mt-sm">${tags}</div>
        ${neighbors ? `<div class="neighbors-box"><strong>Similar curated memories</strong>${neighbors}</div>` : ''}
      </div>
    `;
  }).join('');
}

async function reviewAct(id, action) {
  if (action === 'reject' && !confirm('Reject and delete this candidate fragment?')) return;
  await api(`/api/review/${encodeURIComponent(id)}/${action}`, { method: 'POST' });
  await loadReview();
  loadDashboard().catch(() => {});
}

function radarEndpointLabel(item, idKey, summaryKey) {
  const idVal = item?.[idKey];
  const summaryVal = item?.[summaryKey];
  if (!idVal) return '—';
  const btn = `<button type="button" class="link-btn mono" data-action="open-fragment" data-id="${escapeHtml(idVal)}">${escapeHtml(idVal)}</button>`;
  return summaryVal ? `${btn}<div>${escapeHtml(summaryVal)}</div>` : btn;
}

async function loadRadar() {
  const low = parseFloat(document.getElementById('radar-low').value) || 0.80;
  const high = parseFloat(document.getElementById('radar-high').value) || 0.95;
  const limit = parseInt(document.getElementById('radar-limit').value, 10) || 25;
  const qs = new URLSearchParams({
    low: String(low),
    high: String(high),
    limit: String(limit),
  });
  const res = await api(`/api/radar?${qs}`);
  const out = document.getElementById('radar-out');
  const pairs = res.contradictions || res.pairs || [];
  const highHurt = res.high_hurt || res.stale || [];
  if (!pairs.length && !highHurt.length) {
    out.innerHTML = '<em>No potential contradictions or high-hurt fragments detected in this band.</em>';
    return;
  }
  const sections = [];
  if (pairs.length) {
    const rows = pairs.map(p => `<tr>
      <td>${p.score !== undefined ? Number(p.score).toFixed(3) : '—'}</td>
      <td>${escapeHtml(p.project || 'global')}</td>
      <td>${radarEndpointLabel(p, 'fragment_a', 'summary_a')}</td>
      <td>${radarEndpointLabel(p, 'fragment_b', 'summary_b')}</td>
    </tr>`).join('');
    sections.push(`<h3>Near-match / Potential Contradictions (${pairs.length})</h3>
      <table><thead><tr><th>score</th><th>project</th><th>fragment A</th><th>fragment B</th></tr></thead><tbody>${rows}</tbody></table>`);
  }
  if (highHurt.length) {
    const rows = highHurt.map(s => `<tr>
      <td><button type="button" class="link-btn mono" data-action="open-fragment" data-id="${escapeHtml(s.id)}">${escapeHtml(s.id)}</button></td>
      <td>${s.confidence !== undefined ? Number(s.confidence).toFixed(2) : '—'}</td>
      <td>${s.hurt_count ?? '—'} / ${s.helped_count ?? '—'}</td>
      <td>${escapeHtml(s.project || 'global')}</td>
      <td>${escapeHtml(s.summary || '')}</td>
    </tr>`).join('');
    sections.push(`<h3 class="mt-md">High-Hurt / Potentially Stale (${highHurt.length})</h3>
      <table><thead><tr><th>id</th><th>conf</th><th>hurt/helped</th><th>project</th><th>summary</th></tr></thead><tbody>${rows}</tbody></table>`);
  }
  out.innerHTML = sections.join('');
}

async function loadTriage() {
  const res = await api('/api/triage?limit=200');
  const tbody = document.querySelector('#triage-table tbody');
  const days = iso => iso ? `${Math.floor((Date.now() - Date.parse(iso)) / 86400000)}d` : '-';
  tbody.innerHTML = res.fragments.map(f => `<tr>
      <td>${f.accessed}</td>
      <td>${f.confidence.toFixed(2)}</td>
      <td>${f.pinned ? '📌' : ''}</td>
      <td>${(f.size / 1024).toFixed(1)}k</td>
      <td>${days(f.created_at)}</td>
      <td class="clickable-row" data-action="open-fragment" data-id="${escapeHtml(f.id)}">${escapeHtml(f.summary || f.id)}</td>
      <td>
        ${f.pinned ? `<button type="button" class="act" data-action="triage-unpin" data-id="${escapeHtml(f.id)}">Unpin</button>` : ''}
        <button type="button" class="act" data-action="triage-mark" data-id="${escapeHtml(f.id)}">Not useful</button>
        <button type="button" class="act danger" data-action="triage-delete" data-id="${escapeHtml(f.id)}">Forget</button>
      </td>
    </tr>`).join('') || '<tr><td colspan="7"><em>no fragments</em></td></tr>';
}

async function triageAct(id, action) {
  if (action === 'unpin') await api(`/api/fragments/${id}/unpin`, { method: 'POST' });
  if (action === 'mark') await api(`/api/fragments/${id}/mark`, { method: 'POST', body: { useful: false, reason: 'triage' } });
  if (action === 'delete') {
    if (!confirm('Delete this fragment permanently?')) return;
    await api(`/api/fragments/${id}`, { method: 'DELETE' });
  }
  loadTriage();
}

// ---------------------------------------------------------------------------
// Memory Graph (preserved verbatim)
// ---------------------------------------------------------------------------

const graphState = {
  nodes: [],
  edges: [],
  connected: [],
  byId: new Map(),
  transform: { x: 0, y: 0, k: 1 },
  hovered: null,
  selected: null,
  search: '',
  frame: null,
  dragging: false,
  moved: false,
  pointer: null,
};
const graphCanvas = document.getElementById('graph-canvas');
const graphWrap = document.getElementById('graph-canvas-wrap');
const graphTooltip = document.getElementById('graph-tooltip');

function graphParams() {
  const params = new URLSearchParams({
    min_weight: document.getElementById('graph-weight').value || '5',
    min_confidence: document.getElementById('graph-confidence').value || '0',
  });
  const values = {
    tag: document.getElementById('graph-tag').value.trim(),
    source_type: document.getElementById('graph-source').value.trim(),
    created_after: document.getElementById('graph-after').value,
    created_before: document.getElementById('graph-before').value,
  };
  Object.entries(values).forEach(([key, value]) => { if (value) params.set(key, value); });
  if (document.getElementById('graph-pinned').checked) params.set('pinned_only', 'true');
  return params;
}

async function loadGraph() {
  const payload = await api(`/api/graph?${graphParams()}`);
  graphState.nodes = payload.nodes;
  graphState.edges = payload.edges;
  graphState.selected = null;
  graphState.hovered = null;
  graphState.transform = { x: 0, y: 0, k: 1 };
  prepareGraph();
  document.getElementById('graph-status').textContent =
    `${payload.counts.nodes} memories · ${payload.counts.edges} edges · ` +
    `${payload.counts.connected} connected · ${payload.counts.isolated} isolated`;
}

function graphGroup(node) {
  const ignored = new Set(['session-summary', 'auto-distilled', 'codex', 'devin', 'cursor', 'claude-code']);
  return node.tags.find(tag => !ignored.has(tag) && !tag.startsWith('log_progress_auto:')) || node.source_type;
}

function graphHash(value) {
  let hash = 0;
  for (let i = 0; i < value.length; i += 1) hash = ((hash << 5) - hash + value.charCodeAt(i)) | 0;
  return Math.abs(hash);
}

function graphPalette() {
  const style = getComputedStyle(document.documentElement);
  return ['--accent', '--good', '--warn', '--bad', '--violet', '--cyan']
    .map(name => style.getPropertyValue(name).trim());
}

function fitGraphCanvas() {
  const dpr = window.devicePixelRatio || 1;
  const width = graphWrap.clientWidth;
  const height = graphWrap.clientHeight;
  const pixelWidth = Math.max(1, Math.round(width * dpr));
  const pixelHeight = Math.max(1, Math.round(height * dpr));
  if (graphCanvas.width !== pixelWidth) graphCanvas.width = pixelWidth;
  if (graphCanvas.height !== pixelHeight) graphCanvas.height = pixelHeight;
  return { width, height, dpr };
}

function prepareGraph() {
  if (graphState.frame) cancelAnimationFrame(graphState.frame);
  const { width, height } = fitGraphCanvas();
  const degree = new Map(graphState.nodes.map(node => [node.id, 0]));
  graphState.edges.forEach(edge => {
    degree.set(edge.source, (degree.get(edge.source) || 0) + 1);
    degree.set(edge.target, (degree.get(edge.target) || 0) + 1);
  });
  const groups = new Map();
  graphState.nodes.forEach(node => {
    node.degree = degree.get(node.id) || 0;
    node.group = graphGroup(node);
    node.radius = Math.min(9, 2.5 + Math.sqrt(node.accessed) * 0.25 + node.confidence * 1.5);
    node.vx = 0;
    node.vy = 0;
    if (node.degree) {
      if (!groups.has(node.group)) groups.set(node.group, []);
      groups.get(node.group).push(node);
    }
  });
  const activeHeight = height * 0.82;
  const groupEntries = [...groups.entries()].sort((a, b) => b[1].length - a[1].length);
  groupEntries.forEach(([, nodes], groupIndex) => {
    const groupAngle = groupIndex * 2.399963;
    const groupRadius = Math.sqrt(groupIndex / Math.max(1, groupEntries.length)) * Math.min(width, activeHeight) * 0.3;
    const centerX = width / 2 + Math.cos(groupAngle) * groupRadius;
    const centerY = activeHeight / 2 + Math.sin(groupAngle) * groupRadius;
    nodes.forEach((node, index) => {
      const angle = index * 2.399963;
      const radius = Math.sqrt(index + 1) * 5;
      node.x = centerX + Math.cos(angle) * radius;
      node.y = centerY + Math.sin(angle) * radius;
      node.centerX = centerX;
      node.centerY = centerY;
    });
  });
  const isolated = graphState.nodes.filter(node => !node.degree);
  const columns = Math.max(1, Math.floor(width / 8));
  const rows = Math.max(1, Math.ceil(isolated.length / columns));
  isolated.forEach((node, index) => {
    node.x = ((index % columns) + 0.5) * width / columns;
    node.y = activeHeight + ((Math.floor(index / columns) + 0.5) * (height - activeHeight) / rows);
  });
  graphState.connected = graphState.nodes.filter(node => node.degree);
  graphState.byId = new Map(graphState.nodes.map(node => [node.id, node]));
  runGraphLayout(0);
}

function simulateGraph() {
  const nodes = graphState.connected;
  for (let i = 0; i < nodes.length; i += 1) {
    const a = nodes[i];
    for (let j = i + 1; j < nodes.length; j += 1) {
      const b = nodes[j];
      const dx = b.x - a.x;
      const dy = b.y - a.y;
      const distanceSquared = dx * dx + dy * dy + 20;
      if (distanceSquared > 6400) continue;
      const force = 12 / distanceSquared;
      a.vx -= dx * force;
      a.vy -= dy * force;
      b.vx += dx * force;
      b.vy += dy * force;
    }
  }
  graphState.edges.forEach(edge => {
    const a = graphState.byId.get(edge.source);
    const b = graphState.byId.get(edge.target);
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    const distance = Math.sqrt(dx * dx + dy * dy) || 1;
    const force = (distance - 35) * 0.0015 * Math.min(2, Math.log1p(edge.weight));
    a.vx += dx / distance * force;
    a.vy += dy / distance * force;
    b.vx -= dx / distance * force;
    b.vy -= dy / distance * force;
  });
  const activeHeight = graphWrap.clientHeight * 0.82;
  nodes.forEach(node => {
    node.vx += (node.centerX - node.x) * 0.0003;
    node.vy += (node.centerY - node.y) * 0.0003;
    node.vx *= 0.82;
    node.vy *= 0.82;
    node.x = Math.max(8, Math.min(graphWrap.clientWidth - 8, node.x + Math.max(-5, Math.min(5, node.vx))));
    node.y = Math.max(8, Math.min(activeHeight - 8, node.y + Math.max(-5, Math.min(5, node.vy))));
  });
}

function runGraphLayout(iteration) {
  if (iteration < 80) {
    simulateGraph();
    simulateGraph();
  }
  drawGraph();
  if (iteration < 80) graphState.frame = requestAnimationFrame(() => runGraphLayout(iteration + 2));
}

function drawGraph() {
  const { width, height, dpr } = fitGraphCanvas();
  const context = graphCanvas.getContext('2d');
  context.setTransform(dpr, 0, 0, dpr, 0, 0);
  context.clearRect(0, 0, width, height);
  context.save();
  context.translate(graphState.transform.x, graphState.transform.y);
  context.scale(graphState.transform.k, graphState.transform.k);
  const style = getComputedStyle(document.documentElement);
  context.strokeStyle = style.getPropertyValue('--border').trim();
  graphState.edges.forEach(edge => {
    const source = graphState.byId.get(edge.source);
    const target = graphState.byId.get(edge.target);
    context.globalAlpha = Math.min(0.75, 0.15 + Math.log1p(edge.weight) * 0.1);
    context.lineWidth = Math.min(2.5, 0.4 + Math.log1p(edge.weight) * 0.25);
    context.beginPath();
    context.moveTo(source.x, source.y);
    context.lineTo(target.x, target.y);
    context.stroke();
  });
  const palette = graphPalette();
  const search = graphState.search.toLowerCase();
  graphState.nodes.forEach(node => {
    const matches = search && `${node.id} ${node.summary} ${node.tags.join(' ')}`.toLowerCase().includes(search);
    const active = node.id === graphState.hovered || node.id === graphState.selected || matches;
    context.globalAlpha = node.degree ? 0.9 : 0.35;
    context.fillStyle = palette[graphHash(node.group) % palette.length];
    context.beginPath();
    context.arc(node.x, node.y, node.radius + (active ? 2 : 0), 0, Math.PI * 2);
    context.fill();
    if (node.pinned || active) {
      context.globalAlpha = 1;
      context.strokeStyle = style.getPropertyValue(node.pinned ? '--pin' : '--text').trim();
      context.lineWidth = node.pinned ? 1.5 : 1;
      context.stroke();
    }
  });
  const labelled = graphState.byId.get(graphState.hovered || graphState.selected);
  if (labelled) {
    context.globalAlpha = 1;
    context.fillStyle = style.getPropertyValue('--text').trim();
    context.font = '12px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    context.fillText((labelled.summary || labelled.id).slice(0, 80), labelled.x + labelled.radius + 5, labelled.y - 5);
  }
  context.restore();
  context.globalAlpha = 1;
}

function graphPoint(event) {
  const rect = graphCanvas.getBoundingClientRect();
  return {
    screenX: event.clientX - rect.left,
    screenY: event.clientY - rect.top,
    x: (event.clientX - rect.left - graphState.transform.x) / graphState.transform.k,
    y: (event.clientY - rect.top - graphState.transform.y) / graphState.transform.k,
  };
}

function graphNodeAt(point) {
  let closest = null;
  let closestDistance = Infinity;
  graphState.nodes.forEach(node => {
    const distance = Math.hypot(node.x - point.x, node.y - point.y);
    if (distance <= node.radius + 5 / graphState.transform.k && distance < closestDistance) {
      closest = node;
      closestDistance = distance;
    }
  });
  return closest;
}

function showGraphTooltip(node, point) {
  if (!node) {
    graphTooltip.style.display = 'none';
    return;
  }
  graphTooltip.textContent =
    `${node.summary || node.id}\n${node.group} · confidence ${node.confidence.toFixed(3)} · accessed ${node.accessed}` +
    `${node.pinned ? ' · pinned' : ''}`;
  graphTooltip.style.display = 'block';
  graphTooltip.style.maxWidth = `${Math.max(120, graphWrap.clientWidth - 16)}px`;
  graphTooltip.style.left =
    `${Math.max(8, Math.min(graphWrap.clientWidth - graphTooltip.offsetWidth - 8, point.screenX + 14))}px`;
  graphTooltip.style.top = `${Math.max(8, point.screenY - 20)}px`;
}

function resetGraphView() {
  graphState.transform = { x: 0, y: 0, k: 1 };
  drawGraph();
}

graphCanvas.addEventListener('pointerdown', event => {
  const point = graphPoint(event);
  graphState.moved = false;
  if (graphNodeAt(point)) return;
  graphState.dragging = true;
  graphState.pointer = { x: event.clientX, y: event.clientY };
  graphCanvas.classList.add('dragging');
  graphCanvas.setPointerCapture(event.pointerId);
});
graphCanvas.addEventListener('pointermove', event => {
  if (graphState.dragging) {
    const dx = event.clientX - graphState.pointer.x;
    const dy = event.clientY - graphState.pointer.y;
    graphState.transform.x += dx;
    graphState.transform.y += dy;
    graphState.pointer = { x: event.clientX, y: event.clientY };
    graphState.moved = graphState.moved || Math.abs(dx) + Math.abs(dy) > 1;
    drawGraph();
    return;
  }
  const point = graphPoint(event);
  const node = graphNodeAt(point);
  graphState.hovered = node?.id || null;
  showGraphTooltip(node, point);
  drawGraph();
});
graphCanvas.addEventListener('pointerleave', () => {
  graphState.hovered = null;
  graphTooltip.style.display = 'none';
  drawGraph();
});
graphCanvas.addEventListener('pointerup', event => {
  graphState.dragging = false;
  graphCanvas.classList.remove('dragging');
  if (graphCanvas.hasPointerCapture(event.pointerId)) graphCanvas.releasePointerCapture(event.pointerId);
});
graphCanvas.addEventListener('click', event => {
  if (graphState.moved) return;
  const node = graphNodeAt(graphPoint(event));
  if (!node) return;
  graphState.selected = node.id;
  drawGraph();
  openFragment(node.id);
});
graphCanvas.addEventListener('wheel', event => {
  event.preventDefault();
  const point = graphPoint(event);
  const nextScale = Math.max(0.25, Math.min(4, graphState.transform.k * Math.exp(-event.deltaY * 0.001)));
  graphState.transform.x = point.screenX - point.x * nextScale;
  graphState.transform.y = point.screenY - point.y * nextScale;
  graphState.transform.k = nextScale;
  drawGraph();
}, { passive: false });
document.getElementById('graph-search').addEventListener('input', event => {
  graphState.search = event.target.value.trim();
  drawGraph();
});
document.getElementById('graph-search').addEventListener('keydown', event => {
  if (event.key !== 'Enter' || !graphState.search) return;
  const search = graphState.search.toLowerCase();
  const match = graphState.nodes.find(node =>
    `${node.id} ${node.summary} ${node.tags.join(' ')}`.toLowerCase().includes(search)
  );
  if (match) openFragment(match.id);
});
window.addEventListener('resize', () => {
  if (graphState.nodes.length && !document.getElementById('tab-graph').hidden) prepareGraph();
});

// ---------------------------------------------------------------------------
// Fragment Drawer (Inspect, Edit, Supersede, Pin, Forget, Delete)
// ---------------------------------------------------------------------------

async function openFragment(id) {
  const res = await api(`/api/fragments/${id}`);
  const f = res.fragment;
  const assoc = await api(`/api/associations/${id}`);
  const tags = (f.tags || []).map(t => `<span class="tag">${escapeHtml(t)}</span>`).join('');
  const assocRows = assoc.associations.map(a => `<tr>
    <td><button type="button" class="link-btn mono" data-action="open-fragment" data-id="${escapeHtml(a.other)}">${escapeHtml(a.other)}</button></td>
    <td>${a.weight.toFixed(1)}</td>
    <td>${a.co_accessed_count}</td>
  </tr>`).join('') || '<tr><td colspan="3"><em>none</em></td></tr>';
  const supersededBanner = f.superseded_by
    ? `<div class="mt-sm"><span class="badge badge-warn">superseded by</span> <button type="button" class="link-btn mono" data-action="open-fragment" data-id="${escapeHtml(f.superseded_by)}">${escapeHtml(f.superseded_by)}</button></div>`
    : '';
  document.getElementById('drawer-body').innerHTML = `
    <h3>${escapeHtml(f.summary)}</h3>
    <p class="mono">${escapeHtml(f.id)}</p>
    <p>${tags} ${f.pinned ? '<span class="pinned">📌 pinned</span>' : ''} ${f.project ? `<span class="tag">${escapeHtml(f.project)}</span>` : '<span class="tag">global</span>'} <span class="tag">${escapeHtml(f.review_state || 'approved')}</span></p>
    ${supersededBanner}
    <div><strong>conf</strong> ${f.confidence.toFixed(3)} · <strong>acc</strong> ${f.accessed} · <strong>last</strong> ${escapeHtml(f.last_accessed_at || '—')}</div>
    <hr class="drawer-hr" />
    <pre class="pre-wrap">${escapeHtml(f.content)}</pre>
    <hr class="drawer-hr" />
    <div class="row">
      <button type="button" class="act" data-action="toggle-edit-fragment">Edit</button>
      <button type="button" class="act" data-action="toggle-pin" data-id="${escapeHtml(f.id)}" data-pin="${!f.pinned}">${f.pinned ? 'Unpin' : 'Pin'}</button>
      <button type="button" class="act" data-action="forget" data-id="${escapeHtml(f.id)}">Forget</button>
      <button type="button" class="act danger" data-action="delete" data-id="${escapeHtml(f.id)}">Delete</button>
    </div>
    <div id="frag-edit-box" class="edit-box" hidden>
      <label for="edit-summary">Summary</label>
      <input type="text" id="edit-summary" value="${escapeHtml(f.summary || '')}" />
      <label for="edit-project">Project (blank for global)</label>
      <input type="text" id="edit-project" value="${escapeHtml(f.project || '')}" />
      <label for="edit-tags">Tags (comma-separated)</label>
      <input type="text" id="edit-tags" value="${escapeHtml((f.tags || []).join(', '))}" />
      <label for="edit-content">Content</label>
      <textarea id="edit-content">${escapeHtml(f.content || '')}</textarea>
      <div class="row mt-sm">
        <button type="button" class="act" data-action="save-fragment" data-id="${escapeHtml(f.id)}">Save changes</button>
        <button type="button" class="act" data-action="cancel-edit-fragment">Cancel</button>
      </div>
    </div>
    <div class="mt-md">
      <h4 class="mb-sm">Supersede</h4>
      <div class="row">
        <input type="text" id="supersede-replacement" placeholder="Replacement fragment id (frag_...)" />
        <button type="button" class="act" data-action="supersede-fragment" data-id="${escapeHtml(f.id)}">Supersede</button>
      </div>
    </div>
    <h4 class="mt-lg">Associations</h4>
    <table><thead><tr><th>other</th><th>weight</th><th>co-accessed</th></tr></thead><tbody>${assocRows}</tbody></table>
  `;
  document.getElementById('drawer').classList.add('open');
}

function closeDrawer() {
  document.getElementById('drawer').classList.remove('open');
}

function toggleEditFragment(forceOpen) {
  const box = document.getElementById('frag-edit-box');
  if (!box) return;
  box.hidden = forceOpen === undefined ? !box.hidden : !forceOpen;
}

async function saveFragment(id) {
  const summary = document.getElementById('edit-summary').value.trim();
  const projectRaw = document.getElementById('edit-project').value.trim();
  const tags = (document.getElementById('edit-tags').value || '').split(',').map(s => s.trim()).filter(Boolean);
  const content = document.getElementById('edit-content').value.trim();
  if (!content) {
    showError('Content cannot be empty');
    return;
  }
  await api(`/api/fragments/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: {
      summary,
      project: projectRaw || null,
      tags,
      content,
    },
  });
  await openFragment(id);
  loadFragments().catch(() => {});
  loadDashboard().catch(() => {});
}

async function supersedeFragment(id) {
  const replacementId = (document.getElementById('supersede-replacement')?.value || '').trim();
  if (!replacementId) {
    showError('Enter a replacement fragment id');
    return;
  }
  await api(`/api/fragments/${encodeURIComponent(id)}/supersede`, {
    method: 'POST',
    body: { replacement_id: replacementId },
  });
  await openFragment(id);
  loadFragments().catch(() => {});
  loadDashboard().catch(() => {});
}

async function togglePin(id, pin) {
  await api(`/api/fragments/${id}/${pin ? 'pin' : 'unpin'}`, { method: 'POST' });
  openFragment(id);
  loadDashboard();
}

async function doForget(id) {
  await api(`/api/fragments/${id}/forget`, { method: 'POST', body: { reason: 'via web UI' } });
  openFragment(id);
}

async function doDelete(id) {
  if (!confirm('Delete this fragment permanently?')) return;
  await api(`/api/fragments/${id}`, { method: 'DELETE' });
  closeDrawer();
  loadFragments();
  loadDashboard();
}

// ---------------------------------------------------------------------------
// Working Memory, Clients, Handoff, Transcript
// ---------------------------------------------------------------------------

async function loadClients() {
  const select = document.getElementById('wm-client');
  const current = select.value;
  const res = await api('/api/clients');
  const clients = res.clients || [];
  const labels = res.labels || {};
  select.innerHTML = clients.map(name => (
    `<option value="${escapeHtml(name)}">${escapeHtml(labels[name] ? `${labels[name]} (${name})` : name)}</option>`
  )).join('') || '<option value="devin">devin</option>';
  if (current && clients.includes(current)) {
    select.value = current;
  }
  clientsLoaded = true;
}

function selectedClient() {
  return document.getElementById('wm-client').value || 'devin';
}

async function loadWorking() {
  if (!clientsLoaded) {
    await loadClients();
  }
  await Promise.all([loadProgress(), loadHandoff(), loadTranscript()]);
}

async function loadProgress() {
  const client = selectedClient();
  const res = await api(`/api/progress?client=${encodeURIComponent(client)}`);
  const out = document.getElementById('wm-out');
  if (!res.session_id) {
    out.innerHTML = '<em>no active session — first log entry will start one</em>';
    return;
  }
  out.innerHTML = `<div class="mono">session: ${escapeHtml(res.session_id)}</div>
    <table class="mt-sm"><thead><tr><th>turn</th><th>kind</th><th>content</th><th>time</th></tr></thead><tbody>${
    res.entries.map(e => `<tr><td>${e.turn_index}</td><td><span class="kind-badge kind-${escapeHtml(e.kind)}">${escapeHtml(e.kind)}</span></td><td>${escapeHtml(e.content)}</td><td class="mono">${escapeHtml((e.created_at || '').slice(11, 19))}</td></tr>`).join('')
  }</tbody></table>`;
}

async function loadHandoff() {
  const client = selectedClient();
  const res = await api(`/api/handoff?client=${encodeURIComponent(client)}`);
  const meta = document.getElementById('wm-handoff-meta');
  const pre = document.getElementById('wm-handoff-content');
  if (!res.session_id || !res.exists) {
    meta.textContent = res.session_id ? `session ${res.session_id} (no handoff file yet)` : 'no handoff found';
    pre.textContent = '';
    return;
  }
  meta.textContent = `session: ${res.session_id}${res.resumed_from_previous_session ? ' (previous session)' : ''} · ${res.path || ''}`;
  pre.textContent = res.content || '';
}

async function loadTranscript() {
  const client = selectedClient();
  const res = await api(`/api/transcript?client=${encodeURIComponent(client)}&limit=200`);
  const meta = document.getElementById('wm-transcript-meta');
  const out = document.getElementById('wm-transcript-out');
  const entries = res.entries || [];
  meta.textContent = res.session_id ? `session: ${res.session_id} · ${entries.length} entry(s)` : 'no active session';
  if (!entries.length) {
    out.innerHTML = '<em>no captured transcript entries</em>';
    return;
  }
  out.innerHTML = `<table><thead><tr><th>time</th><th>role</th><th>event</th><th>content</th></tr></thead><tbody>${
    entries.map(e => `<tr>
      <td class="mono">${escapeHtml((e.created_at || '').slice(11, 19))}</td>
      <td><span class="tag">${escapeHtml(e.role || '')}</span></td>
      <td class="mono">${escapeHtml(e.source_event || '')}</td>
      <td class="pre-wrap">${escapeHtml(e.content || '')}</td>
    </tr>`).join('')
  }</tbody></table>`;
}

async function logProgress() {
  const kind = document.getElementById('log-kind').value;
  const content = document.getElementById('log-content').value.trim();
  const client = selectedClient();
  if (!content) return;
  await api('/api/progress', { method: 'POST', body: { kind, content, client } });
  document.getElementById('log-content').value = '';
  loadWorking();
}

async function undoProgress() {
  const client = selectedClient();
  await api('/api/progress/undo', { method: 'POST', body: { client } });
  loadWorking();
}

async function endProgress(distill) {
  const client = selectedClient();
  let summary = null;
  if (distill) {
    summary = prompt('Session summary?', '');
    if (summary === null) return;
  }
  await api('/api/progress/end', { method: 'POST', body: { client, distill, summary } });
  loadWorking();
  loadDashboard();
}

// ---------------------------------------------------------------------------
// Wiki Browser
// ---------------------------------------------------------------------------

async function loadWiki() {
  const res = await api('/api/wiki/projects');
  const select = document.getElementById('wiki-project');
  const projects = res.projects || [];
  if (!projects.length) {
    select.innerHTML = '<option value="">(no wiki projects)</option>';
    wikiState.project = '';
    document.getElementById('wiki-pages').innerHTML = '<em>No initialized wiki projects.</em>';
    document.getElementById('wiki-page-view').innerHTML = '<em>Run <code>hippo wiki init</code> to initialize a project wiki.</em>';
    document.getElementById('wiki-query-out').innerHTML = '';
    document.getElementById('wiki-lint-out').innerHTML = '';
    return;
  }
  select.innerHTML = projects.map(p => (
    `<option value="${escapeHtml(p.project_key)}">${escapeHtml(`${p.title} (${p.project_key})`)}</option>`
  )).join('');
  if (wikiState.project && projects.some(p => p.project_key === wikiState.project)) {
    select.value = wikiState.project;
  } else {
    wikiState.project = projects[0].project_key;
    select.value = wikiState.project;
  }
  await loadWikiPages();
}

async function loadWikiPages() {
  const project = document.getElementById('wiki-project').value;
  wikiState.project = project;
  const listEl = document.getElementById('wiki-pages');
  if (!project) {
    listEl.innerHTML = '<em>Select a project.</em>';
    return;
  }
  const res = await api(`/api/wiki/pages?project=${encodeURIComponent(project)}`);
  const pages = res.pages || [];
  if (!pages.length) {
    listEl.innerHTML = '<em>No pages in this wiki project yet.</em>';
    document.getElementById('wiki-page-view').innerHTML = '<em>No pages available.</em>';
    return;
  }
  listEl.innerHTML = pages.map(pg => `
    <button type="button" class="wiki-page-btn${pg.path === wikiState.activePage ? ' active' : ''}" data-action="open-wiki-page" data-id="${escapeHtml(pg.path)}">
      <div>${escapeHtml(pg.title)}</div>
      <small>${escapeHtml(pg.path)} · ${escapeHtml(pg.type || pg.page_type || '')}</small>
    </button>
  `).join('');

  const targetPage = pages.some(pg => pg.path === wikiState.activePage)
    ? wikiState.activePage
    : pages[0].path;
  await openWikiPage(targetPage);
}

async function openWikiPage(pageIdOrPath) {
  const project = wikiState.project || document.getElementById('wiki-project').value;
  if (!project || !pageIdOrPath) return;
  const qs = new URLSearchParams({ project, page: pageIdOrPath });
  const res = await api(`/api/wiki/page?${qs}`);
  const pg = res.page;
  wikiState.activePage = pg.path;
  document.querySelectorAll('#wiki-pages .wiki-page-btn').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.id === pg.path);
  });
  const sourcesHtml = (res.source_records || []).length
    ? `<div class="mt-sm"><strong>Sources:</strong> ${(res.source_records || []).map(s => `<span class="tag">${escapeHtml(s.title)}</span>`).join('')}</div>`
    : '';
  document.getElementById('wiki-page-view').innerHTML = `
    <h3>${escapeHtml(pg.title)}</h3>
    <div class="mono">${escapeHtml(pg.path)} · ${escapeHtml(pg.type || pg.page_type)} · ${escapeHtml(pg.status)}</div>
    ${sourcesHtml}
    <hr class="drawer-hr" />
    <pre class="pre-wrap">${escapeHtml(pg.markdown || '')}</pre>
  `;
}

async function queryWiki() {
  const question = document.getElementById('wiki-query-q').value.trim();
  const project = wikiState.project || document.getElementById('wiki-project').value || null;
  if (!question) return;
  const res = await api('/api/wiki/query', {
    method: 'POST',
    body: { question, project, limit: 8 },
  });
  const out = document.getElementById('wiki-query-out');
  if (res.blocked) {
    out.innerHTML = `<span class="badge badge-warn">blocked</span> ${escapeHtml(res.next_step || res.reason || '')}`;
    return;
  }
  const pages = res.pages || [];
  if (!pages.length) {
    out.innerHTML = '<em>no wiki hits</em>';
    return;
  }
  out.innerHTML = `<table><thead><tr><th>type</th><th>title</th><th>snippet</th></tr></thead><tbody>${
    pages.map(pg => `<tr>
      <td><span class="tag">${escapeHtml(pg.type || '')}</span></td>
      <td><button type="button" class="link-btn" data-action="open-wiki-page" data-id="${escapeHtml(pg.path)}">${escapeHtml(pg.title)}</button></td>
      <td>${escapeHtml(pg.snippet || '')}</td>
    </tr>`).join('')
  }</tbody></table>`;
}

async function lintWiki() {
  const project = wikiState.project || document.getElementById('wiki-project').value || '';
  const qs = project ? `?project=${encodeURIComponent(project)}` : '';
  const res = await api(`/api/wiki/lint${qs}`);
  const out = document.getElementById('wiki-lint-out');
  if (res.blocked) {
    out.innerHTML = `<span class="badge badge-warn">blocked</span> ${escapeHtml(res.next_step || res.reason || '')}`;
    return;
  }
  const issues = res.issues || [];
  const badge = res.ok
    ? '<span class="badge badge-good">lint ok</span>'
    : '<span class="badge badge-bad">lint errors</span>';
  if (!issues.length) {
    out.innerHTML = `${badge} <span class="mono">0 issues</span>`;
    return;
  }
  out.innerHTML = `<div class="mb-sm">${badge} <span class="mono">${issues.length} issue(s)</span></div>
    <table><thead><tr><th>severity</th><th>code</th><th>path</th><th>message</th></tr></thead><tbody>${
    issues.map(i => `<tr>
      <td><span class="badge ${i.severity === 'error' ? 'badge-bad' : 'badge-warn'}">${escapeHtml(i.severity)}</span></td>
      <td class="mono">${escapeHtml(i.code)}</td>
      <td>${i.path ? `<button type="button" class="link-btn mono" data-action="open-wiki-page" data-id="${escapeHtml(i.path)}">${escapeHtml(i.path)}</button>` : '—'}</td>
      <td>${escapeHtml(i.message)}</td>
    </tr>`).join('')
  }</tbody></table>`;
}

// ---------------------------------------------------------------------------
// A2A Console
// ---------------------------------------------------------------------------

async function loadA2A() {
  const res = await api('/api/a2a/status');
  const badges = [
    res.enabled
      ? '<span class="badge badge-good">A2A enabled</span>'
      : '<span class="badge badge-muted">A2A disabled</span>',
    res.paused
      ? '<span class="badge badge-bad">paused</span>'
      : '<span class="badge badge-good">active</span>',
  ];
  document.getElementById('a2a-badges').innerHTML = badges.join('');

  const agents = res.agents || [];
  document.getElementById('a2a-agents').innerHTML = agents.length
    ? `<table><thead><tr><th>agent address</th><th>responder</th><th>last seen</th></tr></thead><tbody>${
      agents.map(a => `<tr>
        <td class="mono">${escapeHtml(a.address)}</td>
        <td>${a.responder ? '<span class="badge badge-good">responder</span>' : '—'}</td>
        <td class="mono">${escapeHtml(a.last_seen || '')}</td>
      </tr>`).join('')
    }</tbody></table>`
    : '<em>No online agents reported.</em>';

  const quarantine = res.quarantine || [];
  document.getElementById('a2a-quarantine').innerHTML = quarantine.length
    ? quarantine.map(q => {
      const args = q.args || {};
      const tags = (args.tags || []).map(t => `<span class="tag">${escapeHtml(t)}</span>`).join('');
      return `
        <div class="card">
          <div class="card-head">
            <span class="mono">${escapeHtml(q.id)}</span>
            <span class="tag">from: ${escapeHtml(q.sender || 'unknown')}</span>
            ${q.client ? `<span class="tag">${escapeHtml(q.client)}</span>` : ''}
            <span class="mono">${escapeHtml((q.created_at || '').slice(0, 19).replace('T', ' '))}</span>
            <span class="spacer"></span>
            <button type="button" class="act" data-action="a2a-approve" data-id="${escapeHtml(q.id)}">Approve</button>
            <button type="button" class="act danger" data-action="a2a-reject" data-id="${escapeHtml(q.id)}">Reject</button>
          </div>
          ${args.summary ? `<div><strong>${escapeHtml(args.summary)}</strong></div>` : ''}
          <pre class="pre-wrap mt-sm">${escapeHtml(args.content || '')}</pre>
          <div class="mt-sm">${tags}</div>
        </div>
      `;
    }).join('')
    : '<em>No quarantined items.</em>';

  const policyEntries = Object.entries(res.policy || {});
  document.getElementById('a2a-policy').innerHTML = policyEntries.length
    ? `<table><thead><tr><th>peer</th><th>policy</th></tr></thead><tbody>${
      policyEntries.map(([peer, pol]) => `<tr>
        <td class="mono">${escapeHtml(peer)}</td>
        <td><span class="badge ${pol === 'block' ? 'badge-bad' : pol === 'act' ? 'badge-warn' : 'badge-good'}">${escapeHtml(pol)}</span></td>
      </tr>`).join('')
    }</tbody></table>`
    : '<em>No peer policies configured (defaults to answer).</em>';

  const audit = res.audit || [];
  document.getElementById('a2a-audit').innerHTML = audit.length
    ? `<table><thead><tr><th>time</th><th>event</th><th>sender</th><th>recipient</th><th>msg_id</th><th>reason</th></tr></thead><tbody>${
      audit.map(a => `<tr>
        <td class="mono">${escapeHtml((a.ts || '').slice(11, 19))}</td>
        <td><span class="tag">${escapeHtml(a.event || '')}</span></td>
        <td class="mono">${escapeHtml(a.sender || '')}</td>
        <td class="mono">${escapeHtml(a.recipient || '')}</td>
        <td class="mono">${escapeHtml(a.msg_id || '')}</td>
        <td>${escapeHtml(a.reason || '')}</td>
      </tr>`).join('')
    }</tbody></table>`
    : '<em>No audit events yet.</em>';
}

async function a2aTogglePause(pause) {
  await api(`/api/a2a/${pause ? 'pause' : 'resume'}`, { method: 'POST' });
  await loadA2A();
}

async function a2aQuarantineAct(qid, action) {
  if (action === 'reject' && !confirm('Reject and discard this quarantined memory?')) return;
  await api(`/api/a2a/quarantine/${encodeURIComponent(qid)}/${action}`, { method: 'POST' });
  await loadA2A();
  loadDashboard().catch(() => {});
}

// ---------------------------------------------------------------------------
// Feedback & Settings
// ---------------------------------------------------------------------------

async function loadFeedback() {
  const res = await api('/api/feedback?limit=100');
  document.querySelector('#fb-table tbody').innerHTML = res.events.map(e => {
    const badge = e.kind === 'negative' ? 'blocker' : e.kind === 'boost' ? 'ask' : 'note';
    return `<tr>
    <td class="mono">${(e.created_at || '').slice(11, 19)}</td>
    <td><span class="kind-badge kind-${badge}">${escapeHtml(e.kind)}</span></td>
    <td>${e.delta ?? ''}</td>
    <td class="mono">${escapeHtml(e.fragment_id)}</td>
    <td>${escapeHtml(e.reason || '')}</td>
  </tr>`;
  }).join('') || '<tr><td colspan="5"><em>no events</em></td></tr>';
}

function formatSettingValue(v) {
  if (v === null || v === undefined) return '';
  if (typeof v === 'object') return JSON.stringify(v);
  return String(v);
}

async function loadSettings() {
  const cfg = await api('/api/config');
  const emb = await api('/api/embeddings/stats');
  const restricted = new Set(cfg.restricted_keys || RESTRICTED_SETTINGS_FALLBACK);
  const form = document.getElementById('cfg-form');
  form.innerHTML = Object.entries(cfg.settings).map(([k, v]) => {
    const isRestricted = restricted.has(k);
    const valType = v !== null && typeof v === 'object' ? 'json' : typeof v;
    return `
    <div class="row mb-sm">
      <label style="width:200px">${escapeHtml(k)}</label>
      <input type="text" value="${escapeHtml(formatSettingValue(v))}" data-key="${escapeHtml(k)}" data-value-type="${escapeHtml(valType)}" ${isRestricted ? 'disabled readonly title="Restricted setting: modify via CLI (hippo config set)"' : ''} />
      ${isRestricted
        ? '<span class="tag">read-only (CLI only)</span>'
        : `<button type="button" class="act" data-action="save-setting" data-key="${escapeHtml(k)}">Save</button><span class="mono cfg-status" data-status-for="${escapeHtml(k)}"></span>`}
    </div>`;
  }).join('') + `<div class="mono mt-sm">${escapeHtml(cfg.path)}</div>`;
  document.getElementById('emb-stats').innerHTML = `
    <div>Embedded: <strong>${emb.embedded}/${emb.total_fragments}</strong> (${(emb.coverage * 100).toFixed(1)}%)</div>
    <div>Model: <code>${escapeHtml(emb.model || '—')}</code> · dim=${emb.dim || '—'} · provider=${emb.provider_available ? 'available' : '<span class="pinned">unavailable</span>'}</div>
  `;
}

async function saveSetting(key) {
  const form = document.getElementById('cfg-form');
  const input = [...form.querySelectorAll('input[data-key]')].find(el => el.dataset.key === key);
  const statusEl = [...form.querySelectorAll('[data-status-for]')].find(el => el.dataset.statusFor === key);
  if (!input || input.disabled) return;
  const setStatus = (msg, ok) => {
    if (!statusEl) return;
    statusEl.textContent = msg;
    statusEl.classList.toggle('ok', ok === true);
    statusEl.classList.toggle('err', ok === false);
  };
  const v = input.value;
  const trimmed = v.trim();
  let parsed = v;
  if (v === '') {
    parsed = null;
  } else if (input.dataset.valueType === 'json' || trimmed.startsWith('{') || trimmed.startsWith('[')) {
    try {
      parsed = JSON.parse(v);
    } catch (_) {
      const msg = `Invalid JSON for ${key}`;
      setStatus(msg, false);
      showError(msg);
      return;
    }
  } else {
    try { parsed = JSON.parse(v); } catch (_) {}
  }
  try {
    await api('/api/config', { method: 'POST', body: { key, value: parsed } });
    await loadSettings();
    const refreshedStatus = [...document.getElementById('cfg-form').querySelectorAll('[data-status-for]')].find(el => el.dataset.statusFor === key);
    if (refreshedStatus) {
      refreshedStatus.textContent = 'saved';
      refreshedStatus.classList.add('ok');
    }
  } catch (err) {
    setStatus(err?.message || 'save failed', false);
  }
}

async function reindex(force) {
  const res = await api('/api/embeddings/reindex', { method: 'POST', body: { force } });
  alert(JSON.stringify(res, null, 2));
  loadSettings();
}

// ---------------------------------------------------------------------------
// Delegated Event Wiring & Bootstrap
// ---------------------------------------------------------------------------

document.getElementById('main-nav').addEventListener('click', event => {
  const btn = event.target.closest('button[data-tab]');
  if (btn?.dataset.tab) switchTab(btn.dataset.tab);
});

const ACTION_HANDLERS = {
  'clear-error': () => clearError(),
  'run-recall': () => runRecall(),
  'create-fragment': () => createFragment(),
  'refresh-fragments': () => { fragState.offset = 0; return loadFragments(); },
  'frag-prev': () => {
    if (fragState.offset > 0) {
      fragState.offset = Math.max(0, fragState.offset - fragState.limit);
      return loadFragments();
    }
  },
  'frag-next': () => {
    if (fragState.offset + fragState.limit < fragState.total) {
      fragState.offset += fragState.limit;
      return loadFragments();
    }
  },
  'load-review': () => loadReview(),
  'load-radar': () => loadRadar(),
  'review-approve': el => el.dataset.id && reviewAct(el.dataset.id, 'approve'),
  'review-reject': el => el.dataset.id && reviewAct(el.dataset.id, 'reject'),
  'load-triage': () => loadTriage(),
  'triage-unpin': el => el.dataset.id && triageAct(el.dataset.id, 'unpin'),
  'triage-mark': el => el.dataset.id && triageAct(el.dataset.id, 'mark'),
  'triage-delete': el => el.dataset.id && triageAct(el.dataset.id, 'delete'),
  'load-graph': () => loadGraph(),
  'reset-graph': () => resetGraphView(),
  'load-working': () => loadWorking(),
  'undo-progress': () => undoProgress(),
  'end-progress': () => endProgress(false),
  'end-progress-distill': () => endProgress(true),
  'log-progress': () => logProgress(),
  'load-handoff': () => loadHandoff(),
  'load-transcript': () => loadTranscript(),
  'load-wiki': () => loadWiki(),
  'lint-wiki': () => lintWiki(),
  'query-wiki': () => queryWiki(),
  'open-wiki-page': el => el.dataset.id && openWikiPage(el.dataset.id),
  'load-a2a': () => loadA2A(),
  'a2a-pause': () => a2aTogglePause(true),
  'a2a-resume': () => a2aTogglePause(false),
  'a2a-approve': el => el.dataset.id && a2aQuarantineAct(el.dataset.id, 'approve'),
  'a2a-reject': el => el.dataset.id && a2aQuarantineAct(el.dataset.id, 'reject'),
  'save-setting': el => el.dataset.key && saveSetting(el.dataset.key),
  'reindex-missing': () => reindex(false),
  'reindex-all': () => reindex(true),
  'close-drawer': () => closeDrawer(),
  'open-fragment': el => el.dataset.id && openFragment(el.dataset.id),
  'toggle-pin': el => el.dataset.id && togglePin(el.dataset.id, el.dataset.pin === 'true'),
  'toggle-edit-fragment': () => toggleEditFragment(),
  'cancel-edit-fragment': () => toggleEditFragment(false),
  'save-fragment': el => el.dataset.id && saveFragment(el.dataset.id),
  'supersede-fragment': el => el.dataset.id && supersedeFragment(el.dataset.id),
  'forget': el => el.dataset.id && doForget(el.dataset.id),
  'delete': el => el.dataset.id && doDelete(el.dataset.id),
};

document.addEventListener('click', event => {
  const target = event.target.closest('[data-action]');
  if (!target) return;
  const handler = ACTION_HANDLERS[target.dataset.action];
  if (!handler) return;
  Promise.resolve(handler(target)).catch(() => {});
});

document.getElementById('cfg-form').addEventListener('submit', event => event.preventDefault());
document.getElementById('frag-limit').addEventListener('change', () => {
  fragState.offset = 0;
  loadFragments().catch(() => {});
});
document.getElementById('wm-client').addEventListener('change', () => {
  loadWorking().catch(() => {});
});
document.getElementById('wiki-project').addEventListener('change', () => {
  wikiState.activePage = '';
  loadWikiPages().catch(() => {});
});
document.getElementById('recall-q').addEventListener('keydown', event => {
  if (event.key === 'Enter') runRecall().catch(() => {});
});
document.getElementById('wiki-query-q').addEventListener('keydown', event => {
  if (event.key === 'Enter') queryWiki().catch(() => {});
});

document.getElementById('host').textContent = location.host;
getToken().then(loadDashboard).then(() => {
  setInterval(() => {
    const activeTab = document.querySelector('#main-nav button.active')?.dataset.tab;
    if (activeTab === 'dashboard') loadDashboard().catch(() => {});
    else if (activeTab === 'working') loadWorking().catch(() => {});
  }, 30000);
}).catch(err => showError(err?.message || String(err)));
