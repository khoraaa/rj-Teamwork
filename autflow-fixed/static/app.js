/* AutoFlow 前端：DAG 画布（只读视图 + 编辑态）+ 状态映射 + 人工干预
   数据来源：GET /api/state（运行快照）+ SSE /api/stream（增量补丁）
             GET /api/editor（草稿与版本）
   设计约束：运行状态只渲染服务端快照，不自行推演；编辑只改草稿，不影响在跑的版本。 */

const NS = 'http://www.w3.org/2000/svg';
const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

const STATUS = {
  PENDING:       { label: '等待',   color: '#94a3b8' },
  READY:         { label: '就绪',   color: '#3b82f6' },
  RUNNING:       { label: '运行中', color: '#2563eb' },
  SUCCESS:       { label: '成功',   color: '#16a34a' },
  FAILED:        { label: '失败',   color: '#dc2626' },
  BLOCKED:       { label: '阻断',   color: '#7c3aed' },
  WAITING_HUMAN: { label: '待人工', color: '#d97706' },
  WAITING_REVIEW:{ label: '待审核', color: '#b45309' },
  SKIPPED:       { label: '跳过',   color: '#94a3b8' },
  CANCELLED:     { label: '已取消', color: '#64748b' },
  UNCERTAIN:     { label: '待核对', color: '#e11d48' }
};

const RUN_STATUS = {
  IDLE: '未启动', RUNNING: '运行中', PAUSED: '已暂停',
  WAITING_HUMAN: '等待人工', WAITING_REVIEW: '待审测试',
  SUCCESS: '运行成功', FAILED: '运行失败', CANCELLED: '已取消',
  RECONCILING: '待核对'
};

const NODE_TYPES = ['start', 'agent', 'condition', 'approval', 'end'];
const NODE_ROLES = ['system', 'pm', 'architect', 'coder', 'qa', 'human'];
const PHASE_ORDER = ['设计', '编码', '测试', '评审', '交付'];

const NW = 200, NH = 62, GAPX = 56, GAPY = 52, PAD = 44;
const PHASE_GAP = 32, PHASE_PAD = 18, PHASE_ROW_GAP = 38;

const app = {
  wf: null, roles: {}, nodes: [], edges: [], run: {}, runId: null,
  nodeById: {}, nodeEls: {}, edgeEls: {}, pos: {},
  world: { w: 1000, h: 800 }, vb: { x: 0, y: 0, w: 1000, h: 800 },
  selected: null, selEdge: null, lastSeq: 0, renderedSeq: 0, built: false,
  es: null, poll: null, drag: null, moved: false, pressNode: false, needFit: true,
  version: 0,              // SSE 快照序号
  mode: 'view',            // view | edit
  viewVersion: 'draft',    // 画布当前查看的定义：draft | vN
  editor: null,            // /api/editor 结果
  versionDefs: {},         // 版本号 → 已发布定义
  runWorkflow: null,       // 运行中快照所绑定的定义
  frozen: false, histId: null,   // 历史回看：冻结实时刷新
  deliver: null,                 // 成果展示：最近一次加载的 /deliverable 清单
  def: null, defKey: '', dirty: false, errors: [],
  specs: [], specId: null, specModules: [], tasks: [],   // 设计规格 → 任务清单
  specBatchSel: null,      // 批量删除模式：null=未展开；Set=当前勾选的规格 id
  specTemplate: null,      // 规格面板选中的流程模板（标准 SE / 敏捷精简 / 企业合规）
  // 分解预览：把"规格编排出来的图"临时画在画布上（只读、不落库），退出即还原
  preview: null, previewMode: 'view', specNewFrom: null,
  ais: [], parts: [], partMeta: {},   // 多 AI 接入点 + 任务分组（颜色/名称）
  taskPhaseOpen: {},
  // 紧凑分组：同阶段同角色的任务折叠成一块，点开可以还原成单个节点
  compact: localStorage.getItem('autflow.compact') !== '0',
  compactOpen: JSON.parse(localStorage.getItem('autflow.compact.open') || '{}'),
  compactMembers: {}, compactRemap: {},
};

/* ------------------------------------------------------------------ utils */
function el(tag, attrs, parent) {
  const e = document.createElementNS(NS, tag);
  if (attrs) for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(e);
  return e;
}
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function fmtClock(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  const m = String(Math.floor(sec / 60)).padStart(2, '0');
  const s = String(sec % 60).padStart(2, '0');
  return m + ':' + s;
}
function fmtDur(v) { return (v || 0).toFixed(1) + 's'; }
function clockNow() {
  return Date.now() / 1000;
}
function markRunClock() {
  app.runClock = {
    elapsed: Number((app.run && app.run.elapsed) || 0),
    at: clockNow(),
    running: !!(app.run && app.run.status === 'RUNNING' && !app.frozen),
  };
}
function liveRunElapsed() {
  const clock = app.runClock;
  if (!clock) return Number((app.run && app.run.elapsed) || 0);
  return clock.elapsed + (clock.running ? Math.max(0, clockNow() - clock.at) : 0);
}
function liveNodeDuration(n) {
  if (!n) return 0;
  if (n.status === 'RUNNING' && n.phase_started_at != null) {
    return Number(n.duration_base || 0)
      + Math.max(0, liveRunElapsed() - Number(n.phase_started_at || 0));
  }
  return Number(n.duration || 0);
}
function truncate(s, n) { s = s || ''; return s.length > n ? s.slice(0, n - 1) + '…' : s; }
function roleLabel(r) { return (app.roles[r] && app.roles[r].label) || r || '系统'; }
function roleColor(r) { return (app.roles[r] && app.roles[r].color) || '#64748b'; }

let toastTimer = null;
function toast(msg, isErr) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast show' + (isErr ? ' err' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = 'toast'; }, 3400);
}
function setFoot(txt) { $('#footLeft').textContent = txt; }

async function api(path, body, method) {
  let r;
  try {
    r = await fetch(path, {
      method: method || 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {})
    });
  } catch (e) {
    showNetError('连不上服务：' + (e && e.message ? e.message : '网络中断'));
    throw e;
  }
  const data = await r.json().catch(() => ({ ok: false, message: '响应解析失败（HTTP ' + r.status + '）' }));
  if (r.status === 404 && path === '/api/specs/discuss') {
    data.ok = false;
    data.message = '当前后端进程版本较旧，不支持需求讨论接口。请关闭旧服务窗口后重新运行 start.bat，再按 Ctrl+F5 刷新页面。';
    delete data.error;
  }
  if (r.status >= 500) {
    showNetError('服务端错误（HTTP ' + r.status + '）：' + (data.message || data.error || '未知错误'));
  } else if (r.status === 404 && data.error) {
    showNetError('接口不存在：' + path);
  } else {
    clearNetError();
  }
  if (data.ok === false && !data.errors) toast(data.message || '操作未执行', true);
  return data;
}
async function getJSON(path) {
  let r;
  try {
    r = await fetch(path);
  } catch (e) {
    showNetError('连不上服务：' + (e && e.message ? e.message : '网络中断'));
    throw e;
  }
  if (!r.ok) {
    showNetError('请求失败（HTTP ' + r.status + '）：' + path);
    throw new Error('HTTP ' + r.status);
  }
  clearNetError();
  return r.json();
}

/* 顶部故障条：断线 / 请求失败有明确提示，可手动重试 */
function showNetError(msg) {
  const bar = $('#netBanner');
  if (!bar) return;
  bar.hidden = false;
  $('#netText').textContent = msg;
}
function clearNetError() {
  const bar = $('#netBanner');
  if (bar) bar.hidden = true;
}

/* ---------------------------------------------------------------- layout */
function workflowPhaseGroups(wf) {
  const tasks = wf.tasks || [];
  const taskById = {};
  const nodeByTask = {};
  tasks.forEach(t => { taskById[t.id] = t; });
  (wf.nodes || []).forEach(n => {
    if (n.task_id && taskById[n.task_id]) nodeByTask[n.task_id] = n;
  });
  const byPhase = {};
  tasks.forEach(t => {
    const node = nodeByTask[t.id];
    if (!node) return;
    const phase = t.phase || '编码';
    (byPhase[phase] = byPhase[phase] || { phase, tasks: [], nodes: [] }).tasks.push(t);
    byPhase[phase].nodes.push(node);
  });
  const phases = PHASE_ORDER.filter(p => byPhase[p])
    .concat(Object.keys(byPhase).filter(p => PHASE_ORDER.indexOf(p) < 0));
  return phases.map(phase => byPhase[phase]);
}

function computePhaseLayout(wf, groups) {
  const nodes = wf.nodes || [];
  if (!groups.length) return null;
  const nodeById = {};
  const incoming = {}, outgoing = {};
  nodes.forEach(n => {
    nodeById[n.id] = n;
    incoming[n.id] = [];
    outgoing[n.id] = [];
  });
  (wf.edges || []).forEach(e => {
    if (!outgoing[e.source] || !incoming[e.target]) return;
    outgoing[e.source].push(e.target);
    incoming[e.target].push(e.source);
  });

  // 车道内的先后一律按「定义里的节点顺序」，不再按 id 里的数字重排：
  // 合并视图的合成节点（G:…）没有数字 id，按数字排会被甩到最前/最后，
  // 这正是合并后顺序和明细对不上的原因。
  const nodeIndex = {};
  nodes.forEach((n, i) => { nodeIndex[n.id] = i; });
  const rank = {};
  const taskNodeIds = new Set();
  groups.forEach((group, i) => group.nodes.forEach(n => {
    rank[n.id] = i;
    taskNodeIds.add(n.id);
  }));
  nodes.forEach(n => {
    if (n.type === 'start') rank[n.id] = -1;
    if (n.type === 'end') rank[n.id] = groups.length;
  });
  for (let pass = 0; pass < nodes.length; pass++) {
    let changed = false;
    nodes.forEach(n => {
      if (rank[n.id] != null) return;
      const prev = incoming[n.id].map(id => rank[id]).filter(r => r >= 0 && r < groups.length);
      const next = outgoing[n.id].map(id => rank[id]).filter(r => r >= 0 && r < groups.length);
      if (prev.length) {
        rank[n.id] = Math.max.apply(null, prev);
        changed = true;
      } else if (next.length) {
        rank[n.id] = Math.min.apply(null, next);
        changed = true;
      }
    });
    if (!changed) break;
  }
  nodes.forEach(n => { if (rank[n.id] == null) rank[n.id] = 0; });

  const pos = {};
  const cols = {};
  const phaseX = PAD + (nodes.some(n => rank[n.id] === -1) ? NW + PHASE_GAP : 0);
  const phaseWidth = NW + PHASE_PAD * 2;
  const phaseStep = phaseWidth + PHASE_GAP;
  const rowStep = NH + PHASE_ROW_GAP;
  const numId = id => parseInt(String(id).replace(/\D/g, ''), 10) || 0;
  let maxRows = 1;
  const columnItems = groups.map((group, i) => {
    const items = nodes.filter(n => rank[n.id] === i)
      .sort((a, b) => (nodeIndex[a.id] || 0) - (nodeIndex[b.id] || 0));
    items.forEach(n => { cols[n.id] = i; });
    maxRows = Math.max(maxRows, items.length);
    return items;
  });
  // 每列顶边对齐，阶段框各自只包住自己的节点（不再拉成等高泳道）
  columnItems.forEach((items, i) => {
    const top = PAD + 42;
    items.forEach((n, row) => {
      pos[n.id] = {
        x: phaseX + i * phaseStep + PHASE_PAD,
        y: top + row * rowStep
      };
    });
  });
  const startNodes = nodes.filter(n => rank[n.id] === -1);
  const endNodes = nodes.filter(n => rank[n.id] === groups.length);
  const startTop = PAD + 42;
  startNodes.forEach((n, row) => {
    pos[n.id] = { x: PAD, y: startTop + row * rowStep };
  });
  const endX = phaseX + groups.length * phaseStep;
  const lastPhaseRight = phaseX + (groups.length - 1) * phaseStep + phaseWidth;
  const endTop = PAD + 42;
  endNodes.forEach((n, row) => {
    pos[n.id] = { x: endX, y: endTop + row * rowStep };
  });
  const auxRows = Math.max(startNodes.length, endNodes.length);
  maxRows = Math.max(maxRows, auxRows);
  const worldW = endNodes.length ? endX + NW + PAD : lastPhaseRight + PAD;
  const worldH = PAD * 2 + 42 + maxRows * NH + Math.max(0, maxRows - 1) * PHASE_ROW_GAP;
  return { pos, worldW: Math.max(worldW, 760), worldH, depth: rank, cols };
}

function computeLayout(wf) {
  const nodes = wf.nodes, edges = wf.edges;
  const groups = workflowPhaseGroups(wf);
  const hasSavedPositions = nodes.some(n =>
    n.pos && typeof n.pos.x === 'number' && typeof n.pos.y === 'number');
  if (groups.length && !hasSavedPositions) {
    return computePhaseLayout(wf, groups);
  }
  const indeg = {}, adj = {};
  nodes.forEach(n => { indeg[n.id] = 0; adj[n.id] = []; });
  edges.forEach(e => { if (adj[e.source] && e.target in indeg) { adj[e.source].push(e.target); indeg[e.target]++; } });

  const depth = {}; nodes.forEach(n => depth[n.id] = 0);
  const q = nodes.filter(n => indeg[n.id] === 0).map(n => n.id);
  const order = [];
  const deg = Object.assign({}, indeg);
  while (q.length) {
    const cur = q.shift(); order.push(cur);
    (adj[cur] || []).forEach(nx => { if (--deg[nx] === 0) q.push(nx); });
  }
  (order.length ? order : nodes.map(n => n.id)).forEach(id => {
    (adj[id] || []).forEach(nx => { depth[nx] = Math.max(depth[nx] || 0, depth[id] + 1); });
  });

  const layers = {};
  nodes.forEach(n => { (layers[depth[n.id]] = layers[depth[n.id]] || []).push(n.id); });
  Object.keys(layers).forEach(k =>
    layers[k].sort((a, b) => parseInt(a.replace(/\D/g, '') || 0) - parseInt(b.replace(/\D/g, '') || 0)));

  const maxDepth = Math.max(...Object.keys(layers).map(Number));
  let maxWidth = 0;
  const layerWidth = {};
  Object.keys(layers).forEach(k => {
    const w = layers[k].length * NW + (layers[k].length - 1) * GAPX;
    layerWidth[k] = w; maxWidth = Math.max(maxWidth, w);
  });
  const worldW = Math.max(maxWidth + PAD * 2, 760);
  const worldH = PAD * 2 + (maxDepth + 1) * NH + maxDepth * GAPY;

  const pos = {};
  Object.keys(layers).forEach(k => {
    const ids = layers[k];
    const startX = (worldW - layerWidth[k]) / 2;
    ids.forEach((id, i) => {
      pos[id] = { x: startX + i * (NW + GAPX), y: PAD + Number(k) * (NH + GAPY) };
    });
  });
  // 手工坐标（编辑后写入 pos）优先于自动分层
  nodes.forEach(n => {
    if (n.pos && typeof n.pos.x === 'number' && typeof n.pos.y === 'number') {
      pos[n.id] = { x: n.pos.x, y: n.pos.y };
    }
  });
  return { pos, worldW, worldH, depth };
}

function defKey(def) {
  if (!def) return '';
  return JSON.stringify([
    def.version || '',
    def.nodes.map(n => [n.id, n.name, n.role, n.type, n.pos ? [Math.round(n.pos.x), Math.round(n.pos.y)] : 0]),
    def.edges.map(e => [e.source, e.target, e.label || ''])
  ]);
}

function _roundPath(pts, r) {
  const clean = [];
  (pts || []).forEach(p => {
    const last = clean[clean.length - 1];
    if (!last || Math.abs(last[0] - p[0]) > 0.5 || Math.abs(last[1] - p[1]) > 0.5) clean.push(p);
  });
  if (clean.length < 2) return '';
  let d = `M ${clean[0][0]} ${clean[0][1]}`;
  for (let i = 1; i < clean.length - 1; i++) {
    const a = clean[i - 1], b = clean[i], c = clean[i + 1];
    const d1 = Math.hypot(b[0] - a[0], b[1] - a[1]) || 1;
    const d2 = Math.hypot(c[0] - b[0], c[1] - b[1]) || 1;
    const rr = Math.min(r, d1 / 2, d2 / 2);
    const ax = b[0] - (b[0] - a[0]) / d1 * rr, ay = b[1] - (b[1] - a[1]) / d1 * rr;
    const cx = b[0] + (c[0] - b[0]) / d2 * rr, cy = b[1] + (c[1] - b[1]) / d2 * rr;
    d += ` L ${ax} ${ay} Q ${b[0]} ${b[1]} ${cx} ${cy}`;
  }
  const last = clean[clean.length - 1];
  return d + ` L ${last[0]} ${last[1]}`;
}

function edgePath(s, t, slot, rects) {
  // 正交排线：右出 → 走列间空隙的竖线 → 左入；跨多列且会压到节点时，
  // 改走列里节点上/下方的通道绕行。同源多条边按 slot 横向错开，互不重合。
  const off = (Number(slot) || 0) * 7;
  const sy = s.y + NH / 2, ty = t.y + NH / 2;
  const sx = s.x + NW, tx = t.x;
  const boxes = rects || [];
  const hitV = (x, y1, y2) => boxes.some(r =>
    x > r.x - 4 && x < r.x + NW + 4 &&
    Math.max(y1, y2) > r.y - 4 && Math.min(y1, y2) < r.y + NH + 4);
  const hitH = (y, x1, x2) => boxes.some(r =>
    y > r.y - 4 && y < r.y + NH + 4 &&
    Math.max(x1, x2) > r.x - 4 && Math.min(x1, x2) < r.x + NW + 4);

  if (tx > s.x + NW + 30) {
    const mid0 = sx + (tx - sx) * 0.5;
    let mx = mid0 + off;
    if (hitV(mx, sy, ty)) {
      // 中缝被节点占用：吸到最近的列间空隙
      const gaps = [sx + 34].concat(boxes.map(r => r.x - 34))
        .filter(x => x > sx + 8 && x < tx - 8)
        .sort((a, b) => Math.abs(a - mid0) - Math.abs(b - mid0));
      if (gaps.length) mx = gaps[0] + off;
    }
    if (Math.abs(ty - sy) < 1.5 && !hitH(ty, sx, tx)) {
      return `M ${sx} ${sy} L ${tx - 4} ${ty}`;
    }
    if (!hitV(mx, sy, ty) && !hitH(ty, mx, tx)) {
      return _roundPath([[sx, sy], [mx, sy], [mx, ty], [tx - 4, ty]], 12);
    }
    // 仍会压节点：从源节点上方或下方的通道绕行
    const above = Math.min(s.y, t.y) > PAD + 70;
    const chY = above
      ? Math.min(s.y, t.y) - 26 - (off % 20)
      : Math.max(s.y, t.y) + NH + 26 + (off % 20);
    const gx1 = sx + 34, gx2 = tx - 34;
    return _roundPath([[sx, sy], [gx1, sy], [gx1, chY], [gx2, chY], [gx2, ty], [tx - 4, ty]], 10);
  }

  // 回边/同列：从底部出，下绕到目标左侧再进入
  const bx = s.x + NW / 2, by = s.y + NH;
  const laneY = by + 26 + (off % 14);
  const mx = Math.min(s.x, t.x) - 26 - off;
  return _roundPath([[bx, by], [bx, laneY], [mx, laneY], [mx, ty], [tx - 4, ty]], 10);
}

/* ------------------------------------------------------- 紧凑分组 */
/* 同一阶段、同一执行角色的任务视为「差不多的任务」：数量 ≥2 时折叠成一个
   分组节点，画布高度立刻压下来。点分组节点弹出成员清单，画布布局不动。 */
function compactRoleKey(node, task) {
  const phase = (task && task.phase) || node.phase || '';
  return phase + '|' + (node.role || '');
}
function isGroupNode(id) { return typeof id === 'string' && id.startsWith('G:'); }
function compactSig() {
  return '|' + (app.compact ? 'C' : 'E') + '|P:' + phaseCollapsed().slice().sort().join(',');
}
/* 阶段框上的展开/折叠：折叠后该阶段只留一个占位条，画布不再给它排高 */
function phaseCollapsed() {
  if (!app.phaseCollapsed) {
    try { app.phaseCollapsed = JSON.parse(localStorage.getItem('autflow.phase.collapsed') || '[]'); } catch (e) { app.phaseCollapsed = []; }
    if (!Array.isArray(app.phaseCollapsed)) app.phaseCollapsed = [];
  }
  return app.phaseCollapsed;
}
function isPhaseCollapsed(phase) { return phaseCollapsed().indexOf(phase) >= 0; }
function togglePhase(phase) {
  const list = phaseCollapsed();
  const i = list.indexOf(phase);
  if (i >= 0) list.splice(i, 1); else list.push(phase);
  try { localStorage.setItem('autflow.phase.collapsed', JSON.stringify(list)); } catch (e) {}
  app.needFit = true; app.defKey = '';
  closeGroupPanel();
  syncCanvas(); render();
}
function toggleCompact() {
  app.compact = !app.compact;
  try { localStorage.setItem('autflow.compact', app.compact ? '1' : '0'); } catch (e) {}
  app.needFit = true; app.defKey = '';
  closeGroupPanel();
  syncCanvas(); render();
}
function closeGroupPanel() {
  const panel = document.getElementById('groupPanel');
  if (!panel) return;
  panel.hidden = true;
  panel.dataset.key = '';
  panel.innerHTML = '';
}
function groupPanelToggle(key) {
  const panel = document.getElementById('groupPanel');
  if (!panel) return;
  if (!panel.hidden && panel.dataset.key === key) { closeGroupPanel(); return; }
  renderGroupPanel(key);
}
function renderGroupPanel(key) {
  const panel = document.getElementById('groupPanel');
  if (!panel) return;
  const gid = 'G:' + key;
  const ids = (app.compactMembers || {})[gid] || [];
  const runById = {}, srcById = {};
  ((app.run && app.run.nodes) || []).forEach(n => { runById[n.id] = n; });
  ((app.defSource && app.defSource.nodes) || []).forEach(n => { srcById[n.id] = n; });
  const head = document.createElement('div');
  head.className = 'gp-head';
  const nameEl = document.createElement('span');
  nameEl.className = 'gp-title';
  const first = srcById[ids[0]] || {};
  nameEl.textContent = (roleLabel(first.role) || '分组') + ' ×' + ids.length;
  const close = document.createElement('button');
  close.className = 'gp-close'; close.type = 'button'; close.textContent = '×'; close.title = '关闭';
  close.addEventListener('click', closeGroupPanel);
  head.appendChild(nameEl); head.appendChild(close);
  const sub = document.createElement('div');
  sub.className = 'gp-sub';
  sub.textContent = '同阶段同类任务，已合并显示';
  const list = document.createElement('div');
  list.className = 'gp-list';
  ids.forEach(id => {
    const n = runById[id] || {};
    const d = srcById[id] || {};
    const row = document.createElement('div');
    row.className = 'gp-row';
    row.dataset.state = n.status || 'PENDING';
    const dot = document.createElement('i'); dot.className = 'gp-dot';
    const nm = document.createElement('span'); nm.className = 'gp-name';
    nm.textContent = d.name || n.name || id;
    nm.title = nm.textContent;
    const st = document.createElement('span'); st.className = 'gp-state';
    st.textContent = (STATUS[n.status] || STATUS.PENDING).label;
    row.appendChild(dot); row.appendChild(nm); row.appendChild(st);
    list.appendChild(row);
  });
  panel.innerHTML = '';
  panel.appendChild(head); panel.appendChild(sub); panel.appendChild(list);
  panel.dataset.key = key;
  panel.hidden = false;
}
function worstStatus(ids) {
  const st = (ids || []).map(id => ((app.nodeById || {})[id] || {}).status || 'PENDING');
  if (!st.length) return 'PENDING';
  for (const s of ['FAILED', 'UNCERTAIN', 'WAITING_REVIEW', 'WAITING_HUMAN', 'RUNNING', 'READY']) {
    if (st.indexOf(s) >= 0) return s;
  }
  if (st.every(s => s === 'SUCCESS')) return 'SUCCESS';
  if (st.every(s => s === 'SKIPPED' || s === 'SUCCESS')) return 'SKIPPED';
  return 'PENDING';
}
function compactWorkflow(def) {
  const empty = { wf: def, members: {}, remap: {} };
  if (!def) return empty;
  const nodes = def.nodes || [];
  const tasks = def.tasks || [];
  // 阶段折叠和合并视图是两件事：明细视图下也要能折叠阶段
  const anyPhaseCollapsed = phaseCollapsed().length > 0;
  if (!app.compact && !anyPhaseCollapsed) return empty;
  if (!anyPhaseCollapsed && nodes.length < 2) return empty;
  const taskOf = {};
  tasks.forEach(t => { taskOf[t.id] = t; });
  const buckets = {}, keep = [], collapsedCount = {};
  const hidden = {}, members = {}, remap = {};
  nodes.forEach(n => {
    const task = n.task_id ? taskOf[n.task_id] : null;
    const phase = (task && task.phase) || n.phase || '';
    // 阶段框被折叠：该阶段所有节点收进占位条，不再参与排版
    if (phase && isPhaseCollapsed(phase)) {
      collapsedCount[phase] = (collapsedCount[phase] || 0) + 1;
      hidden[n.id] = 'P:' + phase;
      return;
    }
    // 审批/人工门要能直接点，不折叠进分组；其余节点按「阶段+角色」归组，
    // 任务行不存在（旧定义或手搭画布）时退回节点自身的 phase 判断。
    if (n.type === 'approval' || n.type === 'start' || n.type === 'end') { keep.push(n); return; }
    // 没有角色、也没有任务行的节点（手工搭出来的画布）不强行合并，避免误伤
    if (!n.role && !task) { keep.push(n); return; }
    // 明细视图：不做同类合并，只保留阶段折叠
    if (!app.compact) { keep.push(n); return; }
    const key = compactRoleKey(n, task);
    (buckets[key] = buckets[key] || []).push(n);
  });
  const outNodes = [], outTasks = [], taskSeen = {};
  const pushTask = t => { if (t && !taskSeen[t.id]) { outTasks.push(t); taskSeen[t.id] = true; } };
  // 只有 ≥2 个成员的桶才真正合并；先把这些成员映射到合成节点 id，
  // 下面是按明细顺序原样输出的阶段。
  Object.keys(buckets).forEach(key => {
    const arr = buckets[key];
    if (arr.length >= 2) arr.forEach(n => { hidden[n.id] = 'G:' + key; });
  });
  // 合并后按「明细里的先后」输出：分组合成节点 / 阶段占位条出现在它第一个
  // 成员所在的位置，保证合并视图的顺序与明细（以及任务面板）一致。
  const emitted = {};
  nodes.forEach(n => {
    const gid = hidden[n.id];
    if (gid) {
      if (emitted[gid]) return;
      emitted[gid] = true;
      if (gid.slice(0, 2) === 'P:') {
        const phase = gid.slice(2);
        const label = phase + ' · ' + collapsedCount[phase] + ' 项';
        outNodes.push({ id: gid, name: label, phase, type: 'phase-collapsed', task_id: 'PT:' + phase });
        outTasks.push({ id: 'PT:' + phase, phase, title: label, count: collapsedCount[phase] });
        members[gid] = [];
      } else {
        const key = gid.slice(2);
        const arr = buckets[key] || [];
        const first = arr[0] || n;
        const task = (first.task_id && taskOf[first.task_id]) || {};
        const label = (roleLabel(first.role) || '节点') + ' ×' + arr.length;
        outNodes.push({
          id: gid, name: label, role: first.role, type: 'group',
          group: true, groupKey: key, task_id: 'GT:' + key
        });
        outTasks.push({ id: 'GT:' + key, phase: task.phase || first.phase || '',
                        title: label, count: arr.length });
        members[gid] = arr.map(x => x.id);
      }
      return;
    }
    outNodes.push(n); if (n.task_id) pushTask(taskOf[n.task_id]);
  });
  const seen = {};
  const edges = (def.edges || []).map(e => {
    const s = hidden[e.source] || e.source;
    const t = hidden[e.target] || e.target;
    if (s === t) return null;
    const k = s + '>' + t;
    if (seen[k]) return null;
    seen[k] = true;
    remap[e.source + '>' + e.target] = k;
    return { source: s, target: t, label: e.label };
  }).filter(Boolean);
  return { wf: Object.assign({}, def, { nodes: outNodes, tasks: outTasks, edges }), members, remap };
}

function buildGraph(defInput) {
  const compacted = compactWorkflow(defInput);
  const wf = compacted.wf;
  app.defSource = defInput;
  app.compactMembers = compacted.members;
  app.compactRemap = compacted.remap;
  app.compactUnmap = {};
  Object.keys(app.compactRemap || {}).forEach(orig => {
    const mapped = app.compactRemap[orig];
    if (!app.compactUnmap[mapped]) app.compactUnmap[mapped] = orig;
  });
  const layout = computeLayout(wf);
  const { pos, worldW, worldH } = layout;
  app.pos = pos;
  app.colOf = layout.cols || {};

  // 世界尺寸按手工坐标扩展，避免节点被拖出画布
  let maxX = worldW - PAD, maxY = worldH - PAD;
  Object.keys(pos).forEach(id => {
    maxX = Math.max(maxX, pos[id].x + NW + PAD);
    maxY = Math.max(maxY, pos[id].y + NH + PAD);
  });
  app.world = { w: Math.max(worldW, maxX), h: Math.max(worldH, maxY) };

  const edgeLayer = $('#edgeLayer'), nodeLayer = $('#nodeLayer');
  edgeLayer.innerHTML = ''; nodeLayer.innerHTML = '';
  drawPhaseGroups(wf, pos);
  app.nodeEls = {}; app.edgeEls = {};

  // 同源多条边按出边序号错位，避免中缝竖线完全重合
  app.edgeSlots = {};
  const _srcCount = {};
  wf.edges.forEach(e => {
    const k = e.source + '>' + e.target;
    const c = _srcCount[e.source] || 0;
    _srcCount[e.source] = c + 1;
    app.edgeSlots[k] = c;
  });
  const edgeRects = Object.keys(pos).map(id => ({ x: pos[id].x, y: pos[id].y }));
  wf.edges.forEach((e) => {
    const s = pos[e.source], t = pos[e.target];
    if (!s || !t) return;
    const key = e.source + '>' + e.target;
    const dEdge = edgePath(s, t, app.edgeSlots[key], edgeRects);
    const p = el('path', { d: dEdge, class: 'edge', 'marker-end': 'url(#arrow)' }, edgeLayer);
    const hit = el('path', { d: dEdge, class: 'edge-hit' }, edgeLayer);
    let label = null;
    if (e.label) {
      label = el('text', {
        x: (s.x + t.x) / 2 + NW / 2, y: (s.y + t.y) / 2 + NH / 2 + 2,
        class: 'edge-label', 'text-anchor': 'middle',
        stroke: '#f7f9fc', 'stroke-width': 4, 'paint-order': 'stroke'
      }, edgeLayer);
      label.textContent = e.label === 'true' ? 'TRUE' : 'FALSE';
    }
    hit.addEventListener('click', (ev) => { ev.stopPropagation(); selectEdge(key); });
    p.addEventListener('click', (ev) => { ev.stopPropagation(); selectEdge(key); });
    app.edgeEls[key] = { path: p, hit, label };
  });

  wf.nodes.forEach(n => {
    const p = pos[n.id];
    const g = el('g', { class: 'node', 'data-state': 'PENDING', 'data-id': n.id,
                        transform: `translate(${p.x},${p.y})` });

    el('rect', { class: 'outline', x: -4, y: -4, width: NW + 8, height: NH + 8, rx: 15 }, g);
    el('rect', { class: 'node-bg', x: 0, y: 0, width: NW, height: NH, rx: 12 }, g);
    el('rect', { class: 'role-bar', x: 0, y: 9, width: 4, height: NH - 18, rx: 2, fill: roleColor(n.role) }, g);
    if (n.part) {
      const pm = partMeta(n.part);
      el('rect', { class: 'part-strip', x: 10, y: 0, width: NW - 20, height: 3,
                   rx: 1.5, fill: pm.color, 'fill-opacity': 0.9 }, g);
    }
    el('rect', { class: 'state-strip', x: 1, y: NH - 16, width: NW - 2, height: 15, rx: 4, fill: '#94a3b8' }, g);

    const name = el('text', { class: 'n-name', x: 16, y: 25 }, g);
    name.textContent = truncate(n.name, 13);
    const meta = el('text', { class: 'n-meta', x: 16, y: 43 }, g);
    meta.textContent = n.type === 'phase-collapsed'
      ? '阶段已折叠 · 点击展开'
      : (n.group
          ? '同阶段同类任务 · 点击查看清单'
          : (n.id + ' · ' + roleLabel(n.role)));

    const dur = el('text', { class: 'n-dur', x: 12, y: NH - 5 }, g);
    dur.textContent = '';
    const st = el('text', { class: 'n-state', x: NW - 12, y: NH - 4, 'text-anchor': 'end' }, g);
    st.textContent = '等待';

    const badge = el('g', { class: 'retry-badge', opacity: 0 }, g);
    el('rect', { class: 'badge-retry-bg', x: NW - 46, y: -10, width: 44, height: 17, rx: 8.5 }, badge);
    const bt = el('text', { class: 'badge-retry', x: NW - 24, y: 2, 'text-anchor': 'middle' }, badge);
    bt.textContent = '×0';

    const port = el('circle', { class: 'port', cx: NW / 2, cy: NH, r: 6 }, g);

    // 选中后出现在右上角的操作按钮：编辑（打开属性表单）/ 删除；分组节点不提供
    let editBtn = null, del = null;
    if (!n.group) {
    editBtn = el('g', { class: 'node-btn' }, g);
    el('circle', { class: 'nb-bg', cx: NW - 34, cy: -8, r: 12 }, editBtn);
    el('path', {
      class: 'nb-icon',
      transform: `translate(${NW - 40},-14) scale(0.5)`,
      d: 'M3 17.25V21h3.75L17.81 9.94l-3.75-3.75L3 17.25zM20.71 7.04a1 1 0 0 0 0-1.41l-2.34-2.34a1 1 0 0 0-1.41 0l-1.83 1.83 3.75 3.75 1.83-1.83z'
    }, editBtn);

    del = el('g', { class: 'node-btn del-btn' }, g);
    el('circle', { class: 'del-bg', cx: NW - 8, cy: -8, r: 12 }, del);
    const delText = el('text', { class: 'del-x', x: NW - 8, y: -3, 'text-anchor': 'middle' }, del);
    delText.textContent = '×';
    for (const btn of [editBtn, del]) {
      btn.addEventListener('pointerdown', (ev) => ev.stopPropagation());
    }
    editBtn.addEventListener('click', (ev) => {
      ev.stopPropagation();
      if (!isEditable()) return;
      selectNode(n.id);
      const inp = $('#paneDetail').querySelector('.insp-row input');
      if (inp && inp.focus) inp.focus();
    });
    del.addEventListener('click', (ev) => {
      ev.stopPropagation();
      if (!isEditable()) return;
      app.selected = n.id;
      deleteSelection();
    });

    }

    if (!n.group) g.addEventListener('pointerdown', (ev) => onNodePointerDown(ev, n.id));
    g.addEventListener('click', (ev) => {
      ev.stopPropagation();
      if (n.type === 'phase-collapsed') { togglePhase(n.phase); return; }
      if (n.group) { groupPanelToggle(n.groupKey); return; }
      selectNode(n.id);
    });
    nodeLayer.appendChild(g);
    app.nodeEls[n.id] = g;
    g.__badge = badge; g.__badgeText = bt; g.__dur = dur; g.__state = st;
    g.__name = name; g.__meta = meta; g.__port = port; g.__del = del; g.__edit = editBtn;
  });

  app.built = true;
  // 面板开着时随画布一起刷新成员清单（运行推进、节点状态变化都能跟上）
  const gp = document.getElementById('groupPanel');
  if (gp && !gp.hidden && gp.dataset.key) renderGroupPanel(gp.dataset.key);
  if (app.needFit) { app.needFit = false; fit(); }
}

function drawPhaseGroups(wf, positions) {
  const layer = $('#phaseLayer');
  if (!layer) return;
  layer.innerHTML = '';
  const cols = app.colOf || {};
  const worldH = (app.world && app.world.h) || 0;
  const groups = workflowPhaseGroups(wf).map((group, index) => {
    // 阶段框按「列」取节点：审批等不挂在任务行上的节点也在本列里，框要一起兜住
    let nodesInCol = wf.nodes.filter(n => cols[n.id] === index);
    if (!nodesInCol.length) nodesInCol = group.nodes;
    const xs = nodesInCol.map(n => positions[n.id] && positions[n.id].x).filter(Number.isFinite);
    const ys = nodesInCol.map(n => positions[n.id] && positions[n.id].y).filter(Number.isFinite);
    if (!xs.length || !ys.length) return null;
    const x = Math.min.apply(null, xs) - PHASE_PAD;
    const right = Math.max.apply(null, xs) + NW + PHASE_PAD;
    // 框只包住本列节点：高度随列内容变化，不做等高拉伸
    const top = Math.max(PAD + 10, Math.min.apply(null, ys) - 34);
    const bottom = Math.max.apply(null, ys) + NH + 16;
    return {
      phase: group.phase,
      count: group.tasks.reduce((a, t) => a + (t.count || 1), 0),
      index,
      x, y: top, width: right - x, height: Math.max(bottom - top, NH + 56)
    };
  }).filter(Boolean);
  const overlapping = new Set();
  groups.forEach((a, i) => groups.slice(i + 1).forEach((b, j) => {
    if (a.x < b.x + b.width && a.x + a.width > b.x
        && a.y < b.y + b.height && a.y + a.height > b.y) {
      overlapping.add(i);
      overlapping.add(i + j + 1);
    }
  }));
  const colors = ['#0ea5e9', '#2563eb', '#14b8a6', '#a855f7', '#64748b'];
  groups.forEach((group, i) => {
    if (overlapping.has(i)) return;
    const color = colors[group.index % colors.length];
    el('rect', {
      class: 'phase-box', 'data-phase': group.phase, 'data-task-count': group.count,
      x: group.x, y: group.y, width: group.width, height: group.height, rx: 15,
      fill: color, 'fill-opacity': 0.045, stroke: color,
      'stroke-opacity': 0.55, 'stroke-width': 1.5, 'stroke-dasharray': '6 4'
    }, layer);
    const label = el('text', {
      class: 'phase-label', x: group.x + 12, y: group.y + 21, fill: color
    }, layer);
    const title = `阶段${group.index + 1} · ${group.phase} · ${group.count}项任务`;
    const collapsedNow = isPhaseCollapsed(group.phase);
    label.textContent = collapsedNow ? `＋ ${title}（已折叠）` : `${title}  ▾`;
    // 去掉胶囊按钮：阶段框顶部这条标题栏本身就是折叠/展开的点击区
    const hit = el('rect', {
      class: 'phase-hit', x: group.x, y: group.y, width: group.width, height: 26, rx: 10
    }, layer);
    hit.addEventListener('click', (ev) => { ev.stopPropagation(); togglePhase(group.phase); });
    label.addEventListener('click', (ev) => { ev.stopPropagation(); togglePhase(group.phase); });
  });
}

/* ---------------------------------------------------------------- render */
function render() {
  syncCanvas();
  const cbtn = $('#btnCompact');
  if (cbtn) {
    cbtn.classList.toggle('on', !!app.compact);
    cbtn.textContent = app.compact ? '合并视图' : '明细视图';
  }
  renderTopbar();
  renderWfBar();
  updateReviewBadge();
  renderNodes();
  renderEdges();
  renderRail();
  renderHud();
  renderDetail();
  renderBanner();
  $('#stEvents').textContent = app.run.seq || 0;
  $('#canvas').classList.toggle('editable', isEditable());
}

function isEditable() {
  return app.mode === 'edit' && app.viewVersion === 'draft' &&
         (!app.run.status || app.run.status === 'IDLE') && !app.preview;
}

function isPreviewing() { return !!app.preview; }

/* 决定画布显示哪份定义：预览 > 运行版本 > 草稿/所选版本 */
function syncCanvas() {
  if (app.preview) {
    // 预览期间画布只认预演出来的那份定义，不跟随草稿或运行快照
    app.def = app.preview.definition;
    app.wf = app.preview.definition;
    const pkey = defKey(app.def) + compactSig();
    if (pkey !== app.defKey) { app.defKey = pkey; buildGraph(app.def); }
    return;
  }
  const running = app.run.status && app.run.status !== 'IDLE';
  let def = null;
  if (running && app.runWorkflow) def = app.runWorkflow;
  else if (app.viewVersion === 'draft') def = app.editor && app.editor.draft && app.editor.draft.definition;
  else def = app.versionDefs[app.viewVersion];
  if (!def) return;
  app.def = def;
  app.wf = def;
  const key = defKey(def) + compactSig();
  if (key !== app.defKey) { app.defKey = key; buildGraph(def); }
}

function renderTopbar() {
  const s = app.run.status || 'IDLE';
  const chip = $('#runStatus');
  chip.textContent = RUN_STATUS[s] || s;
  chip.dataset.s = s;
  $('#runId').textContent = app.run.run_id || '—';
  $('#runClock').textContent = fmtClock(liveRunElapsed());
  $('#wfVer').textContent = (app.def && app.def.version) || '—';

  const active = ['RUNNING', 'PAUSED', 'WAITING_HUMAN', 'WAITING_REVIEW', 'RECONCILING'].includes(s);
  $('#btnStart').disabled = active || app.frozen || isPreviewing();
  $('#btnStart').textContent = ['IDLE'].includes(s) ? '启动运行' : '重新运行';
  $('#btnPause').disabled =
    !['RUNNING', 'PAUSED', 'RECONCILING'].includes(s) || app.frozen || isPreviewing();
  $('#btnPause').textContent = (s === 'PAUSED' || s === 'RECONCILING') ? '继续' : '暂停';
  $('#btnReset').disabled = s === 'IDLE' || app.frozen || isPreviewing();
  $('#btnValidate').disabled = !!app.frozen || isPreviewing();
  const deliverBtn = $('#btnDeliver');
  if (deliverBtn) deliverBtn.disabled = !(app.run && app.run.run_id);
  $('#tglDemo').checked = !!app.run.demo;
  $('#tglFail').checked = app.run.fail_mode === 'persistent';
  $('#selSpeed').value = String(app.run.speed || 1);
  const aiTgl = $('#tglAIReview');
  // 只在运行期间用服务端策略回写：未启动时勾选框归用户控制，否则手动关掉会被下一次渲染改回来
  if (aiTgl && app.run.ai_review_policy && app.run.status && app.run.status !== 'IDLE') {
    aiTgl.checked = app.run.ai_review_policy !== 'off';
    aiTgl.title = app.run.ai_review_policy === 'auto'
      ? 'AI 评审：跟随模型配置（auto）——评审节点读上游真实代码出结论，再交人工审核'
      : 'AI 评审：本次运行已' + (app.run.ai_review_policy === 'on' ? '开启' : '关闭');
  }
}

function renderWfBar() {
  const e = app.editor;
  const pv = app.preview;
  $('#wfName').textContent = app.frozen
    ? ((app.run.workflow_name || '—') + ' · 历史回看')
    : (pv ? '预览 · ' + (pv.definition.name || '未命名')
          : (e ? e.name : '—'));
  const chip = $('#wfState');
  const runStatus = app.run.status || 'IDLE';
  const active = ['RUNNING', 'PAUSED', 'WAITING_HUMAN', 'WAITING_REVIEW', 'RECONCILING'].includes(runStatus);
  const hasRun = runStatus !== 'IDLE';
  if (pv) {
    // 预览不是草稿、也不是已发布版本：必须显式标出来，否则用户会以为图已经保存了
    chip.textContent = '预览 · 未保存';
    chip.dataset.tone = 'draft';
  } else if (app.frozen) {
    chip.textContent = '历史 · ' + (app.run.workflow_version || '—');
    chip.dataset.tone = 'pub';
  } else if (runStatus === 'RECONCILING') {
    chip.textContent = '待核对 · 恢复自中断';
    chip.dataset.tone = 'run';
  } else if (active) {
    chip.textContent = '运行中 · ' + (app.run.workflow_version || '—');
    chip.dataset.tone = 'run';
  } else if (['SUCCESS', 'FAILED', 'CANCELLED'].includes(runStatus)) {
    chip.textContent = ({
      SUCCESS: '已完成', FAILED: '已失败', CANCELLED: '已取消'
    })[runStatus] + ' · ' + (app.run.workflow_version || '—');
    chip.dataset.tone = runStatus === 'SUCCESS' ? 'pub' : 'run';
  } else if (app.viewVersion === 'draft') {
    chip.textContent = '草稿 · 基于 ' + ((e && e.draft && e.draft.base_version) || '—');
    chip.dataset.tone = 'draft';
  } else {
    chip.textContent = '已发布 ' + app.viewVersion;
    chip.dataset.tone = 'pub';
  }
  // 当前草稿由哪个流程模板生成（换模板 = 换能力域词典与阶段编排）
  const tplChip = $('#wfTemplate');
  const curTpl = pv ? (pv.definition.template || '')
    : ((e && e.draft && e.draft.definition && e.draft.definition.template) || '');
  const tplMeta = (app.templates || []).find(t => t.id === curTpl);
  tplChip.hidden = !curTpl;
  tplChip.textContent = curTpl ? ('模板 · ' + (tplMeta ? tplMeta.name : curTpl)) : '';
  tplChip.title = (tplMeta && tplMeta.description) || '生成该草稿所用的流程模板';
  const req = app.frozen ? (app.run.requirement || '')
                         : ((e && e.requirement) || '');
  // 顶栏只显示"画布上这份定义从哪来"：预览 → 规格名 + 未保存；草稿 → 规格名或需求摘要
  const lbl = $('#reqLabel');
  const specId = pv ? (pv.spec && pv.spec.id)
    : ((e && e.draft && e.draft.definition && e.draft.definition.spec_id) || '');
  const specMeta = (app.specs || []).find(s => s.id === specId);
  if (pv) {
    lbl.textContent = '规格：' + truncate((pv.spec && pv.spec.name) || specId, 30) + ' · 预览中';
    lbl.title = '画布上是分解预览的结果，尚未保存为草稿；点「取消分解预览」回到原来的图';
  } else if (specId) {
    const plannedRev = (e && e.draft && e.draft.definition && e.draft.definition.spec_revision) || null;
    const stale = !!(specMeta && plannedRev && specMeta.revision && specMeta.revision !== plannedRev);
    lbl.textContent = '规格：' + truncate(specMeta ? specMeta.name : specId, 30)
      + (stale ? ' · 规格已更新' : '');
    lbl.title = '当前草稿由设计规格 ' + specId
      + (plannedRev ? ' r' + plannedRev : '') + ' 分解编排而来'
      + (stale ? '；当前规格已是 r' + specMeta.revision + '，请重新分解编排' : '');
  } else {
    lbl.textContent = '需求：' + (req ? truncate(req, 34) : '尚未填写，点此设计规格');
    lbl.title = req || '点击填写或生成设计规格';
  }
  $('#wfDirty').hidden = !app.dirty || app.frozen || !!pv;
  $('#wfErr').textContent = (app.errors && app.errors[0] && app.errors[0].msg) || '';
  $('#tglEdit').checked = app.mode === 'edit' && !pv;
  $('#tglEdit').disabled = hasRun || app.frozen || !!pv;
  $('#btnSave').disabled = !app.dirty || app.frozen || !!pv;
  $('#btnPublish').disabled = !(app.mode === 'edit') || hasRun || app.frozen || !!pv;
  $('#paletteBlock').hidden = app.mode !== 'edit' || app.frozen || !!pv;
  renderVersionSelect();
  syncSpecButtons();
}

function renderVersionSelect() {
  const sel = $('#selVersion');
  if (!sel || !app.editor) return;
  const sig = app.editor.versions.map(v => v.version).join(',') + '|' + app.viewVersion;
  if (sel.dataset.sig !== sig) {
    sel.dataset.sig = sig;
    sel.innerHTML =
      `<option value="draft">草稿 · 基于 ${esc(app.editor.draft.base_version)}</option>` +
      app.editor.versions.map(v =>
        `<option value="${v.version}">${v.version} · ${esc((v.note || '').slice(0, 12))}</option>`).join('');
    sel.value = app.viewVersion;
  }
  sel.disabled = (app.run.status && app.run.status !== 'IDLE') || isPreviewing();
}

function renderNodes() {
  const errIds = new Set((app.errors || []).map(x => x.node_id).filter(Boolean));
  // 编辑态按定义遍历：新加的节点不在运行快照里，否则选中高亮/状态刷新会漏掉它
  const list = (app.mode === 'edit' && app.def && app.def.nodes) ? app.def.nodes : app.nodes;
  list.forEach(src => {
    const n = app.nodeById[src.id] || src;
    const g = app.nodeEls[src.id];
    if (!g) return;
    if (src.type === 'phase-collapsed') {
      g.setAttribute('data-state', 'PENDING');
      g.__name.textContent = truncate(src.name, 13);
      g.__meta.textContent = '阶段已折叠 · 点击展开';
      g.__state.textContent = '折叠';
      g.__state.setAttribute('fill', '#64748b');
      g.querySelector('.state-strip').setAttribute('fill', '#94a3b8');
      g.__dur.textContent = '';
      return;
    }
    const meta = STATUS[n.status] || STATUS.PENDING;
    g.setAttribute('data-state', n.status || 'PENDING');
    g.classList.toggle('selected', app.selected === src.id);
    g.classList.toggle('err', errIds.has(src.id));
    g.__state.textContent = meta.label;
    g.__state.setAttribute('fill', meta.color);
    g.querySelector('.state-strip').setAttribute('fill', meta.color);

    let left = '';
    if (n.status === 'RUNNING' || n.status === 'SUCCESS' || n.status === 'FAILED') left = fmtDur(liveNodeDuration(n));
    else if (n.status === 'WAITING_HUMAN' || n.status === 'WAITING_REVIEW') left = '待处理';
    else if (n.status === 'UNCERTAIN') left = '待核对';
    g.__dur.textContent = left;

    g.__name.textContent = truncate(n.name, 13);
    g.__meta.textContent = src.id + ' · ' + roleLabel(n.role);
    g.querySelector('.role-bar').setAttribute('fill', roleColor(n.role));

    if (n.retry_count > 0) {
      g.__badge.setAttribute('opacity', 1);
      g.__badgeText.textContent = '×' + n.retry_count;
    } else {
      g.__badge.setAttribute('opacity', 0);
    }
  });

  // 分组节点：状态取组内最“靠前”的状态，时长位显示成员数
  Object.keys(app.compactMembers || {}).forEach(gid => {
    const g = app.nodeEls[gid];
    const ids = app.compactMembers[gid] || [];
    if (!g || !ids.length) return;
    const st = worstStatus(ids);
    const meta = STATUS[st] || STATUS.PENDING;
    g.setAttribute('data-state', st);
    g.classList.remove('selected');
    g.__state.textContent = meta.label;
    g.__state.setAttribute('fill', meta.color);
    g.querySelector('.state-strip').setAttribute('fill', meta.color);
    const retry = ids.reduce((a, id) => a + (((app.nodeById || {})[id] || {}).retry_count || 0), 0);
    if (retry > 0) {
      g.__badge.setAttribute('opacity', 1);
      g.__badgeText.textContent = '×' + retry;
    } else {
      g.__badge.setAttribute('opacity', 0);
    }
    g.__dur.textContent = ids.length + ' 项';
  });
}

/* 画布上的边来源：编辑态以草稿定义为准（新加的连线还没进服务端快照，
   否则拖拽重绘、选中高亮都会漏掉它们），其它情况用运行快照。 */
function canvasEdges() {
  if (app.mode === 'edit' && app.def && app.def.edges) {
    return app.def.edges.map(e => ({
      source: e.source, target: e.target, label: e.label, active: true
    }));
  }
  return app.edges || [];
}

function renderEdges() {
  const byId = app.nodeById;
  canvasEdges().forEach(e => {
    const origKey = e.source + '>' + e.target;
    const key = (app.compactRemap && app.compactRemap[origKey]) || origKey;
    const rec = app.edgeEls[key];
    if (!rec) return;
    const p = rec.path;
    const s = (byId[e.source] || {}).status, t = (byId[e.target] || {}).status;
    let cls = 'edge', marker = 'url(#arrow)';
    if (!e.active) { cls += ' off'; }
    else if (s === 'SUCCESS' && t === 'SUCCESS') { cls += ' done'; marker = 'url(#arrow-done)'; }
    else if (s === 'SUCCESS' && (t === 'RUNNING' || t === 'READY')) { cls += ' flow'; marker = 'url(#arrow-flow)'; }
    else if (s === 'SUCCESS' && t === 'SKIPPED') { cls += ' off'; }
    if (app.selEdge === origKey) cls += ' sel';
    p.setAttribute('class', cls);
    p.setAttribute('marker-end', marker);
    if (rec.label) rec.label.style.opacity = e.active ? 1 : 0.32;
  });
}

function renderRail() {
  const c = {}, retry = app.nodes.reduce((a, n) => a + (n.retry_count || 0), 0);
  app.nodes.forEach(n => c[n.status] = (c[n.status] || 0) + 1);
  $('#stSuccess').textContent = c.SUCCESS || 0;
  $('#stRunning').textContent = (c.RUNNING || 0) + (c.READY || 0);
  $('#stRetry').textContent = retry;
  $('#stSkip').textContent = c.SKIPPED || 0;

  const legend = $('#legend');
  if (!legend.dataset.built) {
    legend.innerHTML = Object.keys(STATUS).map(k =>
      `<li><i style="background:${STATUS[k].color}"></i>${STATUS[k].label}<span class="cnt" data-k="${k}">0</span></li>`
    ).join('');
    legend.dataset.built = '1';
  }
  Object.keys(STATUS).forEach(k => {
    const s = legend.querySelector(`.cnt[data-k="${k}"]`);
    if (s) s.textContent = c[k] || 0;
  });
  renderPhaseTasks();
}

function renderPhaseTasks() {
  const listEl = $('#phaseTaskList');
  if (!listEl) return;
  const openPhases = Object.assign({}, app.taskPhaseOpen);
  listEl.querySelectorAll('details[data-phase]').forEach(group => {
    openPhases[group.dataset.phase] = group.open;
  });
  app.taskPhaseOpen = openPhases;

  const tasks = taskRows();
  const count = $('#taskListCount');
  const completed = tasks.filter(t => {
    const status = taskStatus(t);
    return status === 'SUCCESS' || status === 'SKIPPED';
  }).length;
  if (count) count.textContent = tasks.length ? `${completed}/${tasks.length}` : '';
  if (!tasks.length) {
    listEl.innerHTML = '<div class="phase-task-empty">当前流程暂无阶段任务</div>';
    return;
  }

  const groups = {};
  tasks.forEach(t => {
    const phase = t.phase || '编码';
    (groups[phase] = groups[phase] || []).push(t);
  });
  const phases = PHASE_ORDER.filter(phase => groups[phase])
    .concat(Object.keys(groups).filter(phase => PHASE_ORDER.indexOf(phase) < 0));
  listEl.innerHTML = phases.map((phase, index) => {
    const phaseTasks = groups[phase];
    const phaseIndex = PHASE_ORDER.indexOf(phase) + 1;
    const open = Object.prototype.hasOwnProperty.call(openPhases, phase)
      ? openPhases[phase] : true;
    const rows = phaseTasks.map(t => {
      const status = taskStatus(t);
      const statusMeta = STATUS[status] || STATUS.PENDING;
      const node = taskNodeFor(t.id);
      const selected = node && node.id === app.selected;
      return `<button type="button" class="phase-task-row${selected ? ' selected' : ''}"`
        + ` data-task-id="${esc(t.id)}" onclick="focusTask(this.dataset.taskId)"`
        + ` title="${esc(t.title || t.id)}">`
        + `<span class="phase-task-main"><span class="phase-task-id">${esc(t.id)}</span>`
        + `<span class="phase-task-name">${esc(t.title || t.id)}</span></span>`
        + `<span class="phase-task-status" style="--task-status:${statusMeta.color}">${statusMeta.label}</span>`
        + '</button>';
    }).join('');
    return `<details class="phase-task-group" data-phase="${esc(phase)}"${open ? ' open' : ''}>`
      + `<summary><span class="phase-dot p${phaseIndex || index + 1}"></span>`
      + `<span class="phase-task-phase">${esc(phase)}</span>`
      + `<span class="phase-task-total">${phaseTasks.length}</span></summary>`
      + `<div class="phase-task-items">${rows}</div></details>`;
  }).join('');
}

function renderHud() {
  const total = app.nodes.length || 1;
  const done = app.nodes.filter(n => n.status === 'SUCCESS' || n.status === 'SKIPPED').length;
  const pct = Math.round(done / total * 100);
  $('#hudText').textContent = `完成 ${done} / ${total}`;
  $('#hudPct').textContent = pct + '%';
  $('#hudBar').style.width = pct + '%';
}

function renderBanner() {
  const b = $('#banner');
  const waiting = app.nodes.find(n => n.status === 'WAITING_HUMAN');
  const reviewing = app.nodes.find(n => n.status === 'WAITING_REVIEW');
  if (app.run.status === 'RECONCILING') {
    const uncertain = app.nodes.filter(n => n.status === 'UNCERTAIN');
    b.hidden = false;
    $('#bannerTitle').textContent = '运行已恢复 · 待核对';
    $('#bannerDesc').textContent = `进程曾中断，${uncertain.length} 个节点执行结果待核对，不会自动重复执行。请在右侧逐节点确认成功 / 重新执行 / 跳过。`;
    $('#bannerActions').innerHTML =
      `<button class="btn primary" onclick="doResume()">核对完成，继续运行</button>`;
    return;
  }
  if ((app.run.status === 'WAITING_HUMAN') && waiting) {
    b.hidden = false;
    if (waiting.type === 'approval') {
      const target = waiting.return_to
        ? ((app.nodeById[waiting.return_to] || {}).name || waiting.return_to)
        : '';
      $('#bannerTitle').textContent = `${waiting.name || '人工审核'} · 等待人工审核`;
      $('#bannerDesc').textContent = `${waiting.id} ${waiting.name}｜请先查看右侧「审核材料」；审核通过后流程继续；` +
        (target ? `退回修改后自动回到 ${waiting.return_to} ${target}。` : '未配置退回目标，退回后保持等待。');
      $('#bannerActions').innerHTML =
        `<button class="btn primary" onclick="doApprove('${waiting.id}','approve')">审核通过</button>
         <button class="btn danger" onclick="doApprove('${waiting.id}','reject')">退回修改</button>`;
    } else {
      $('#bannerTitle').textContent = `节点 ${waiting.id} 需要人工处理`;
      $('#bannerDesc').textContent = `${waiting.name}｜${waiting.message || '重试次数耗尽'}`;
      $('#bannerActions').innerHTML =
        `<button class="btn warn" onclick="doRetry('${waiting.id}')">修正后重试</button>
         <button class="btn ghost" onclick="doSkip('${waiting.id}')">跳过该节点</button>`;
    }
  } else if (app.run.status === 'WAITING_HUMAN' && reviewing && isReviewNode(reviewing)) {
    b.hidden = false;
    $('#bannerTitle').textContent = `${reviewing.name || '代码评审'} · 等待人工审核`;
    $('#bannerDesc').textContent = 'AI 评审已生成报告，请核对后通过评审或退回修改。';
    $('#bannerActions').innerHTML =
      `<button class="btn primary" onclick="selectNode('${reviewing.id}')">查看评审报告</button>`;
  } else if (app.run.status === 'WAITING_REVIEW' && reviewing) {
    b.hidden = false;
    const uncovered = (reviewing.uncovered_acceptance || []).length;
    $('#bannerTitle').textContent = `${reviewing.name || '测试单元'} · 等待审查测试代码`;
    $('#bannerDesc').textContent =
      `${reviewing.id} 已生成 ${ (reviewing.test_files || []).length } 个测试文件，尚未执行。` +
      (uncovered ? ` 有 ${uncovered} 条验收条款未映射。` : ' 验收映射完整。') +
      ' 请在右侧查看代码后通过或带反馈重试。';
    $('#bannerActions').innerHTML =
      `<button class="btn primary" onclick="selectNode('${reviewing.id}')">查看并审查</button>`;
  } else if (app.run.status === 'FAILED' && app.run.failure_reason) {
    const failed = app.nodes.find(n => n.status === 'FAILED');
    b.hidden = false;
    $('#bannerTitle').textContent = '运行失败 · 已终止';
    $('#bannerDesc').textContent = app.run.failure_reason +
      (failed ? `｜失败节点 ${failed.id} ${failed.name}，点右栏查看详情与评分` : '');
    $('#bannerActions').innerHTML =
      `<button class="btn ghost" onclick="doReset()">重置运行</button>`;
  } else if (app.run.status === 'SUCCESS') {
    b.hidden = false;
    $('#bannerTitle').textContent = '运行完成 · 项目成果已就绪';
    $('#bannerDesc').textContent = '全部节点与测试已通过，可以查看交付物并直接试用生成的完整项目。';
    $('#bannerActions').innerHTML =
      `<button class="btn primary" onclick="openDeliver()">查看成果</button>`;
  } else {
    b.hidden = true;
  }
}

/* ---------------------------------------------------------------- detail */
function showDetailTab() {
  const tabs = $$('.tab');
  if (!tabs.length) return;
  tabs.forEach(x => x.classList.toggle('active', x.dataset.tab === 'detail'));
  $('#paneDetail').hidden = false;
  $('#paneTimeline').hidden = true;
  if ($('#paneFiles')) $('#paneFiles').hidden = true;
  if ($('#paneDiagnosis')) $('#paneDiagnosis').hidden = true;
}

function selectNode(id) {
  if (app.nodeEdit && app.nodeEdit !== id) app.nodeEdit = null;
  app.selected = id;
  app.selEdge = null;
  showDetailTab();
  renderNodes();
  renderEdges();
  renderPhaseTasks();
  renderDetail(true);
}

function focusTask(taskId) {
  const node = taskNodeFor(taskId);
  if (!node) {
    toast('该任务尚未生成画布节点', true);
    return;
  }
  selectNode(node.id);
  const pos = app.pos[node.id];
  if (pos) {
    app.vb.x = pos.x + NW / 2 - app.vb.w / 2;
    app.vb.y = pos.y + NH / 2 - app.vb.h / 2;
    applyVB();
  }
}

function selectEdge(key) {
  app.selEdge = (app.compactUnmap && app.compactUnmap[key]) || key;
  app.selected = null;
  showDetailTab();
  renderNodes();
  renderEdges();
  renderPhaseTasks();
  renderDetail(true);
}

function gateChips(n) {
  const names = n.type === 'approval'
    ? { human: '人工审核' }
    : { format: '格式门', compile: '编译门', review: '评审门', human: '人工门' };
  const g = n.gate || {};
  const keys = Object.keys(names);
  return keys.map(k => {
    const waiting = n.type === 'approval' && k === 'human' && n.status === 'WAITING_HUMAN';
    const v = g[k] || (waiting ? 'pending' : 'skip');
    const cls = v === 'pass' ? 'pass' : v === 'fail' ? 'fail' : 'skip';
    const txt = v === 'pass' ? '通过' : v === 'fail' ? '未通过'
      : v === 'pending' ? '待审核' : '未启用';
    return `<span class="chip ${cls}">${names[k]} · ${txt}</span>`;
  }).join('');
}

function jsonHTML(obj) {
  const s = String(JSON.stringify(obj, null, 2))
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  return s.replace(/"([^"]+)":/g, '<span class="k">"$1"</span>:')
          .replace(/: "([^"]*)"/g, ': <span class="s">"$1"</span>')
          .replace(/: (\d+(?:\.\d+)?|true|false|null)/g, ': <span class="n">$1</span>');
}

/* ---------------- 节点产物可视化：架构/接口设计 → 节点图，评审 → 评分卡 ---------------- */
function _entityLabel(e, i) {
  if (e && typeof e === 'object') return { id: e.id || ('ENT' + i), label: e.name || e.id || ('实体' + i), kind: e.kind || 'model' };
  return { id: 'ENT' + i, label: String(e == null ? '实体' + i : e), kind: 'model' };
}
function _endpointLabel(e, i) {
  if (e && typeof e === 'object') return { id: e.id || ('EP' + i), method: e.method || '', path: e.path || '', entity: e.entity || e.target || null };
  const s = String(e || '').trim();
  const m = s.match(/^(\w+)\s+(.+)$/);
  return { id: 'EP' + i, method: m ? m[1] : '', path: m ? m[2] : s, entity: null };
}

function designGraphHTML(o) {
  const ents = (o.entities || []).map(_entityLabel);
  const eps = (o.endpoints || []).map(_endpointLabel);
  const entIdx = {}; ents.forEach((e, i) => { entIdx[e.id] = i; });
  const epIdx = {}; eps.forEach((e, i) => { epIdx[e.id] = i; });
  const links = []; const seen = {};
  (o.relations || []).forEach(r => {
    if (!r || !r.from || !r.to) return;
    const key = r.from + '>' + r.to;
    if (seen[key]) return; seen[key] = 1;
    if (entIdx[r.from] != null && epIdx[r.to] != null) links.push([entIdx[r.from], epIdx[r.to]]);
    else if (epIdx[r.from] != null && entIdx[r.to] != null) links.push([entIdx[r.to], epIdx[r.from]]);
  });
  eps.forEach((e, i) => {
    if (e.entity != null && entIdx[e.entity] != null) {
      const key = 'ent:' + e.entity + '>ep:' + e.id;
      if (!seen[key]) { seen[key] = 1; links.push([entIdx[e.entity], i]); }
    }
  });

  const nodeH = 28, gapY = 8, padX = 8, padY = 22, colW = 126, gutter = 26;
  const rows = Math.max(ents.length, eps.length, 1);
  const W = padX * 2 + colW * 2 + gutter;
  const H = padY + rows * nodeH + (rows - 1) * gapY + 8;
  const lx = padX, rx = padX + colW + gutter;
  const yOf = i => padY + i * (nodeH + gapY);

  let g = '<svg class="dgraph" viewBox="0 0 ' + W + ' ' + H + '" width="100%" role="img" aria-label="架构与接口节点图">';
  g += '<text x="' + lx + '" y="13" class="dg-col">数据模型 / 服务</text>';
  g += '<text x="' + rx + '" y="13" class="dg-col">接口</text>';
  links.forEach(l => {
    const y1 = yOf(l[0]) + nodeH / 2, y2 = yOf(l[1]) + nodeH / 2;
    g += '<line x1="' + (lx + colW) + '" y1="' + y1 + '" x2="' + rx + '" y2="' + y2 + '" class="dg-line"/>';
  });
  ents.forEach((e, i) => {
    const y = yOf(i);
    g += '<rect x="' + lx + '" y="' + y + '" width="' + colW + '" height="' + nodeH + '" rx="7" class="dg-ent"/>'
      + '<text x="' + (lx + colW / 2) + '" y="' + (y + nodeH / 2 + 4) + '" text-anchor="middle" class="dg-t">' + esc(e.label) + '</text>';
  });
  eps.forEach((e, i) => {
    const y = yOf(i);
    const m = e.method ? '<tspan class="dg-m">' + esc(e.method) + '</tspan> ' : '';
    g += '<rect x="' + rx + '" y="' + y + '" width="' + colW + '" height="' + nodeH + '" rx="7" class="dg-ep"/>'
      + '<text x="' + (rx + 10) + '" y="' + (y + nodeH / 2 + 4) + '" class="dg-t">' + m + esc(e.path) + '</text>';
  });
  g += '</svg>';

  let meta = '';
  if (o.tables != null || o.planned_cases != null) {
    meta = '<div class="oviz-meta">数据表 ' + (o.tables != null ? o.tables : '—')
      + ' · 计划用例 ' + (o.planned_cases != null ? o.planned_cases : '—') + '</div>';
  }
  return '<div class="oviz"><div class="oviz-title">' + esc(o.artifact || 'design-v1')
    + ' · 架构 / 接口节点图</div>' + g + meta + '</div>';
}

function reviewGaugeHTML(n, o) {
  const score = (o && o.qa_score != null) ? o.qa_score : null;
  const blocking = (o && Array.isArray(o.blocking)) ? o.blocking : [];
  const passed = (o && o.result) !== false;
  const flagged = (o && o.result) === false;
  const m = String(n.expression || '').match(/qa_score\s*(?:>=|>|<=|<|==)\s*(\d+(?:\.\d+)?)/);
  const threshold = m ? Number(m[1]) : null;
  let ring = '';
  if (score != null) {
    const pct = Math.max(0, Math.min(100, Number(score) || 0));
    const color = flagged ? 'var(--red)' : 'var(--green)';
    const r = 26, c = 2 * Math.PI * r, dash = c * pct / 100;
    ring = '<svg class="gauge" width="72" height="72" viewBox="0 0 72 72" aria-hidden="true">'
      + '<circle cx="36" cy="36" r="' + r + '" class="gauge-bg"/>'
      + '<circle cx="36" cy="36" r="' + r + '" class="gauge-fg" transform="rotate(-90 36 36)" style="stroke:' + color + ';stroke-dasharray:' + dash + ' ' + c + '"/>'
      + '<text x="36" y="42" text-anchor="middle" class="gauge-num">' + Math.round(pct) + '</text></svg>';
  }
  const blocks = blocking.map(b => '<li>' + esc(b) + '</li>').join('');
  const expr = n.expression ? '<div class="oviz-sub">表达式：' + esc(n.expression) + '</div>' : '';
  const scoreLine = (score != null && threshold != null)
    ? '<div class="oviz-sub">评分 ' + Math.round(Number(score) || 0) + ' · 阈值 ' + threshold + '</div>'
    : (score != null ? '<div class="oviz-sub">评分 ' + Math.round(Number(score) || 0) + '</div>' : '');
  const blk = blocking.length ? '<div class="oviz-sub">阻断项：</div><ul class="oviz-blocks">' + blocks + '</ul>' : '';
  return '<div class="oviz"><div class="oviz-title">' + esc(n.type === 'condition' ? '质量门判定' : '评审门')
    + ' · 输出可视化</div><div class="oviz-review ' + (passed ? 'ok' : 'no') + '">' + ring
    + '<div class="oviz-review-body"><b>' + (passed ? '通过' : '未通过') + '</b>' + expr + scoreLine + blk + '</div></div></div>';
}

function outputVisual(n) {
  const o = n && n.output;
  if (!o || typeof o !== 'object') return '';
  const art = o.artifact || n.out_schema;
  if (art === 'design-v1' && Array.isArray(o.entities) && Array.isArray(o.endpoints)) return designGraphHTML(o);
  if (n.type === 'condition' || o.qa_score != null) return reviewGaugeHTML(n, o);
  return '';
}

/* ---------------------------------------------- AI 评审报告（可行性与质量） */
const REVIEW_VERDICT = {
  pass: { label: '通过', cls: 'ok' },
  warn: { label: '有保留', cls: 'warn' },
  fail: { label: '不通过', cls: 'no' },
};
const SEV_LABEL = { critical: '阻断', high: '严重', medium: '中等', low: '轻微', info: '提示' };
const DIM_LABEL = { correctness: '正确性', robustness: '健壮性', security: '安全性',
                    testability: '可测试性', maintainability: '可维护性' };

/* 评审节点：kind=review，或带着 AI 评审报告（老图只有 kind，运行后才有报告） */
function isReviewNode(n) {
  if (!n) return false;
  if (reviewReportOf(n)) return true;
  return String(n.kind || '') === 'review';
}

function reviewReportOf(n) {
  if (!n) return null;
  if (n.ai_report && typeof n.ai_report === 'object') return n.ai_report;
  const o = n.output;
  if (o && typeof o === 'object' && o.kind === 'ai-code-review') return o;
  return null;
}

function reviewReportHTML(n) {
  const r = reviewReportOf(n);
  if (!r) return '';
  const v = REVIEW_VERDICT[r.verdict] || { label: r.verdict || '未知', cls: 'warn' };
  const sev = (s) => `<span class="sev sev-${esc(String(s || 'info'))}">${esc(SEV_LABEL[s] || s)}</span>`;
  const findings = r.findings || [];
  const blocking = r.blocking || [];
  const reviewed = ((r.reviewed || {}).files) || [];
  const reviewedNodes = ((r.reviewed || {}).nodes) || [];
  const dims = r.dimensions || {};
  const dimTxt = Object.keys(DIM_LABEL).filter(k => dims[k] != null)
    .map(k => DIM_LABEL[k] + ' ' + dims[k]).join(' · ');
  const feas = (r.feasibility || {}).score;
  const qual = (r.quality || {}).score;
  const ai = r.ai || {};
  const aiNote = ai.available
    ? 'AI ' + esc(ai.model || '模型') + ' 参与'
      + (ai.elapsed && ai.elapsed >= 0.1 ? ' · ' + fmtDur(ai.elapsed) : '')
    : '仅静态检查：' + esc(ai.note || '未接入模型');
  const fileRows = reviewed.map(f =>
    `<span class="mono rvr-file">${esc(f.path)}${f.node_name ? ' · ' + esc(f.node_name) : ''}</span>`).join('');
  const findingRows = findings.map(f => `
    <li class="rvr-finding">
      ${sev(f.severity)}<b>${esc(f.title)}</b>
      ${f.file ? `<span class="mono rvr-loc">${esc(f.file)}${f.line ? ':' + f.line : ''}</span>`
               : '<span class="muted">全局</span>'}
      ${f.unverified_file ? '<span class="sev sev-medium">路径未核对</span>' : ''}
      ${f.detail ? `<div class="rvr-detail">${esc(f.detail)}</div>` : ''}
      ${f.suggestion ? `<div class="rvr-sug">建议：${esc(f.suggestion)}</div>` : ''}
    </li>`).join('');
  const accRows = (r.acceptance_results || []).map(a => {
    const mark = a.status === 'pass' ? '✓' : (a.status === 'fail' ? '✗' : '·');
    const tone = a.status === 'pass' ? 'acc-pass' : (a.status === 'fail' ? 'acc-fail' : '');
    return `<li class="${tone}">${mark} ${esc(a.criterion || '')}${
      a.evidence && a.status !== 'pass' ? `<div class="muted">${esc(a.evidence)}</div>` : ''}</li>`;
  }).join('');
  return `
    <div class="section-title">AI 评审报告</div>
    <div class="rvr ${v.cls}">
      <div class="rvr-head">
        <span class="rvr-verdict">${esc(v.label)}</span>
        <span class="rvr-score">${r.score != null ? esc(String(r.score)) + ' 分' : '未评分'}</span>
        <span class="rvr-ai">${aiNote}</span>
      </div>
      ${r.summary ? `<div class="rvr-summary">${esc(r.summary)}</div>` : ''}
      ${(feas != null || qual != null || dimTxt) ? `<div class="rvr-dims">${[
        feas != null ? '可行性 ' + feas : '', qual != null ? '质量 ' + qual : '', dimTxt
      ].filter(Boolean).join(' · ')}</div>` : ''}
      ${reviewed.length ? `<div class="rvr-block">
        <div class="rvr-k">被评审文件（${reviewed.length}）${
          reviewedNodes.length ? ' · 上游节点 ' + reviewedNodes.join('、') : ''}</div>${fileRows}</div>` : ''}
      ${blocking.length ? `<div class="rvr-block"><div class="rvr-k">阻断项（${blocking.length}）</div>
        <ul class="rvr-list">${blocking.map(b => `<li>${esc(b)}</li>`).join('')}</ul></div>` : ''}
      ${findings.length
        ? `<details class="rvr-block" open><summary class="rvr-k">问题清单（${findings.length}）</summary>
           <ul class="rvr-list">${findingRows}</ul></details>`
        : '<div class="rvr-block muted">没有发现问题</div>'}
      ${(r.suggestions || []).length ? `<div class="rvr-block"><div class="rvr-k">改进建议</div>
        <ul class="rvr-list">${r.suggestions.map(s => `<li>${esc(s)}</li>`).join('')}</ul></div>` : ''}
      ${accRows ? `<div class="rvr-block"><div class="rvr-k">验收对照</div>
        <ul class="rvr-list">${accRows}</ul></div>` : ''}
      <div class="rvr-foot mono">rubric ${esc(r.rubric_version || '—')} · 静态检查 ${
        (r.static && r.static.checked_files) || 0} 个文件${
        (r.static && r.static.syntax_errors) ? ' · 语法错误 ' + r.static.syntax_errors : ''}</div>
    </div>`;
}

function renderDetail(force) {
  const pane = $('#paneDetail');
  if (app.selEdge) return renderEdgeDetail(pane);
  // 编辑态以定义为准（可能是运行快照里还没有的新节点）
  const draftNode = (app.def && app.selected)
    ? app.def.nodes.find(x => x.id === app.selected) : null;
  const snapNode = app.selected ? app.nodeById[app.selected] : null;
  const dnode = app.mode === 'edit' ? draftNode : null;
  // 视图态：运行状态/产物/日志以快照为准，名称与配置以草稿为准——
  // 否则刚改完的节点名要等下一次运行才会显示
  const n = dnode || (snapNode && draftNode ? Object.assign({}, snapNode, {
    name: draftNode.name, role: draftNode.role, type: draftNode.type,
    deps: draftNode.deps, max_retries: draftNode.max_retries,
    expression: draftNode.expression,
  }) : (snapNode || draftNode));
  if (!n) {
    pane.innerHTML = app.mode === 'edit'
      ? '<div class="empty">编辑态：点击节点修改属性，从节点底部圆点拖到另一个节点即可连线。</div>'
      : '<div class="empty">点击画布中的节点，查看它的配置、质量门、产物与日志。</div>';
    pane.dataset.node = '';
    return;
  }
  // 正在输入（改名称或填审批意见）时不重绘面板，避免打断输入
  if (!force && pane.dataset.node === n.id && pane.contains(document.activeElement)) return;
  pane.dataset.node = n.id;

  if (app.nodeEdit === n.id) return renderNodeEditor(pane, n);
  if (app.mode === 'edit') return renderInspector(pane, n);

  const meta = STATUS[n.status] || STATUS.PENDING;
  const attempts = (n.attempts || []).length;
  const maxR = n.max_retries == null ? '—' : n.max_retries;
  let actions = '';
  if (app.frozen) {
    actions = '';                       // 历史回看只读，不提供操作
  } else if (n.status === 'UNCERTAIN') {
    actions = `<button class="btn primary" onclick="doConfirm('${n.id}')">确认成功（不重复执行）</button>
               <button class="btn warn" onclick="doRetry('${n.id}')">重新执行</button>
               <button class="btn ghost" onclick="doSkip('${n.id}')">跳过</button>`;
  } else if (n.status === 'WAITING_REVIEW' && n.kind === 'verification') {
    actions = `<textarea id="testReviewComment" class="ap-input" rows="3"
                       placeholder="带反馈重试时必填：说明哪个验收没有覆盖、断言哪里不对">${esc(app.testReviewComment || '')}</textarea>
               <div class="ap-btns">
                 <button class="btn primary" onclick="doTestReview('${n.id}','approve')">通过并执行</button>
                 <button class="btn warn" onclick="doTestReview('${n.id}','reject')">带反馈重试</button>
               </div>`;
  } else if (n.status === 'WAITING_HUMAN' && n.type === 'approval') {
    actions = `<input id="apComment" class="ap-input" value="${esc(app.apComment || '')}"
                      oninput="app.apComment = this.value"
                      placeholder="审核意见（可选，会记入运行历史）">
               <div class="ap-btns">
                 <button class="btn primary" onclick="doApprove('${n.id}','approve')">审核通过</button>
                 <button class="btn danger" onclick="doApprove('${n.id}','reject')">退回修改</button>
               </div>`;
  } else if (n.status === 'WAITING_REVIEW') {
    const rv = isReviewNode(n);
    const rep = reviewReportOf(n) || {};
    const targets = ((rep.reviewed || {}).nodes || []).join('、');
    const hint = rv
      ? '通过后下游继续；退回会回到被评审的实现节点'
        + (targets ? '（' + targets + '）' : '') + '重写，意见留空则自动带上 AI 结论'
      : '退回后本节点与全部下游重新排队';
    actions = `<div class="review-box" id="reviewEvidence">正在加载审核证据…</div>
               <input id="rvComment" class="ap-input" value="${esc(app.rvComment || '')}"
                      oninput="app.rvComment = this.value"
                      placeholder="${rv ? '审核意见（可留空，留空时自动带上 AI 结论）'
                                      : '审核意见（退回时必填，会记入运行历史）'}">
               <div class="ap-note">${esc(hint)}</div>
               <div class="ap-btns">
                 <button class="btn primary" onclick="doReviewApprove('${n.id}')">${rv ? '通过评审' : '通过'}</button>
                 <button class="btn danger" onclick="doReviewReturn('${n.id}')">退回修改</button>
               </div>`;
  } else if (n.status === 'WAITING_HUMAN' || n.status === 'FAILED') {
    const lastErr = (n.attempts || []).slice().reverse().find(a => a.error_code);
    const rollbackBtn = n.rollback_to
      ? `<button class="btn warn" onclick="doRollback('${n.id}')">回退到编码环节重试</button>`
      : '';
    actions = `<input id="retryNote" class="ap-input" value="${esc(app.retryNote || '')}"
                      oninput="app.retryNote = this.value"
                      placeholder="这次要改什么（可留空：留空时自动附上失败现场与报错）">
               <div class="ap-note">重试会带上最后一次的真实失败现场（${esc((lastErr && lastErr.error_code) || '无错误码')}）；产物完全没有变化时会被拒绝，避免空转。</div>
               <div class="ap-btns">
                 ${rollbackBtn}
                 <button class="btn warn" onclick="doRetry('${n.id}')">重试该节点</button>
                 <button class="btn ghost" onclick="doSkip('${n.id}')">跳过</button>
               </div>`;
  }

  const lastErr = (n.attempts || []).slice().reverse().find(a => a.error_code);
  const errBlock = (n.status === 'FAILED' || n.status === 'WAITING_HUMAN') ? `
    <div class="section-title">错误</div>
    <div class="errbox">
      <div><b class="mono">${esc((lastErr && lastErr.error_code) || 'E-UNKNOWN')}</b>
        · 第 ${(lastErr && lastErr.attempt) || attempts} 次尝试${n.retry_count ? ' · 已重试 ' + n.retry_count + ' 次' : ''}</div>
      <div class="errmsg">${esc(n.message || '未记录失败原因')}</div>
    </div>` : '';

  const returnTarget = n.type === 'approval' && n.return_to
    ? ((app.nodeById[n.return_to] || (app.def.nodes || []).find(x => x.id === n.return_to) || {}).name
       || n.return_to)
    : '';
  const reworkBox = (n.rework && n.rework.note) ? `
    <div class="rework-box">
      <b>↩ 第 ${n.rework.round || 1} 轮退回意见</b>
      <span>${esc(n.rework.from_name || n.rework.from || '人工审核')}${n.rework.at != null ? ' · ' + fmtDur(n.rework.at) : ''}</span>
      <div>${esc(n.rework.note)}</div>
    </div>` : '';
  const ap = (n.type === 'approval' && n.output && n.output.decision) ? `
    <div class="section-title">人工操作结果</div>
    <div class="apbox ${n.output.decision === 'APPROVED' ? 'ok' : 'no'}">
      <b>${n.output.decision === 'APPROVED' ? '审核通过' : '已退回修改'}</b>
      · ${esc(n.output.approver || '人工')}${n.output.signed_at != null ? ' · ' + fmtDur(n.output.signed_at) : ''}
      <div class="ap-cmt">${esc(n.output.comment || '（无意见）')}</div>
    </div>` : '';
  const approvalHistory = n.type === 'approval' ? (n.approval_history || []) : [];
  const apHistory = approvalHistory.length ? `
    <div class="section-title">审核记录（${approvalHistory.length}）</div>
    <table class="att">
      <thead><tr><th>决定</th><th>时间</th><th>退回目标</th><th>意见</th></tr></thead>
      <tbody>${approvalHistory.map(x => `<tr>
        <td>${x.decision === 'APPROVED' ? '通过' : '退回'}</td>
        <td>${x.at != null ? fmtDur(x.at) : '—'}</td>
        <td class="mono">${esc(x.return_to || '—')}${x.return_to_name ? ' · ' + esc(x.return_to_name) : ''}</td>
        <td>${esc(x.comment || '—')}</td></tr>`).join('')}</tbody>
    </table>` : '';

  const attTable = attempts ? `
    <div class="section-title">尝试记录</div>
    <table class="att">
      <thead><tr><th>#</th><th>开始</th><th>结束</th><th>结果</th><th>错误码</th></tr></thead>
      <tbody>${(n.attempts || []).map(a => `<tr>
        <td>${a.attempt}</td>
        <td>${a.started != null ? fmtDur(a.started) : '—'}</td>
        <td>${a.ended != null ? fmtDur(a.ended) : '—'}</td>
        <td>${esc(a.result || '—')}</td>
        <td class="mono">${esc(a.error_code || '')}</td></tr>`).join('')}</tbody>
    </table>` : '';

  pane.innerHTML = `
    <div class="detail-head">
      <div class="dh-top">
        <div class="dh-name">${esc(n.name)}</div>
        <div class="dh-tools">${contractDetailButton(n)}${nodeEditButton(n)}${nodeCodeButton(n)}</div>
      </div>
      <div class="dh-sub">
        <span class="mono">${esc(n.id)}</span>
        <span class="role-tag" style="background:${roleColor(n.role)}">${esc(roleLabel(n.role))}</span>
        <span>${esc(n.type)}</span>
      </div>
    </div>
    <div class="kv">
      <div><span>当前状态</span><b style="color:${meta.color}">${meta.label}</b></div>
      <div><span>耗时</span><b data-node-duration="${esc(n.id)}">${fmtDur(liveNodeDuration(n))}</b></div>
      <div><span>尝试次数</span><b>${attempts} 次</b></div>
      <div><span>重试上限</span><b>${maxR}</b></div>
    </div>
    ${errBlock}
    ${reworkBox}
    <div class="section-title">质量门</div>
    <div class="chips">${gateChips(n)}</div>
    ${reviewReportHTML(n)}
    ${n.type === 'approval' ? `<div class="section-title">审核规则</div>
      <div class="kv">
        <div><span>退回目标</span><b>${n.return_to
          ? esc(n.return_to + (returnTarget ? ' · ' + returnTarget : ''))
          : '未配置（退回后保持等待）'}</b></div>
        <div><span>已退回</span><b>${n.return_count || 0} 次</b></div>
      </div>` : ''}
    <div class="section-title">执行说明</div>
    ${n.message
      ? `<div class="task-prose">${esc(n.message)}</div>`
      : `<div class="pending-box">${esc(pendingWhy(n))}</div>`}
    ${taskBlock(n)}
    ${testUnitBlock(n)}
    ${ap}
    ${apHistory}
    ${n.expression ? `<div class="section-title">判定表达式</div>
      <div class="mono" style="background:#f8fafc;border:1px solid var(--line);border-radius:8px;padding:7px 10px">${esc(n.expression)}${
        n.branch_taken ? `　→ 命中 <b style="color:${n.branch_taken === 'true' ? '#16a34a' : '#b45309'}">${n.branch_taken.toUpperCase()}</b>` : ''}</div>` : ''}
    ${n.type === 'approval' ? `<div class="section-title">审核材料</div>${approvalReviewHTML(n)}` : ''}
    <div class="section-title">${n.type === 'approval' ? '审核结果' : '产出内容'}</div>
    ${n.type !== 'approval' ? outputVisual(n) : ''}
    ${n.output ? outputBlock(n.output) : (n.type === 'approval'
      ? '<div class="pending-box">审批节点本身不自动生成产物；请根据上方审核材料作出决定，提交后这里会记录结果和意见。</div>'
      : pendingOutputBlock(n))}
    ${attTable}
    <div class="section-title">执行日志</div>
    ${(n.logs || []).length
      ? `<ul class="logs">${n.logs.map(l => `<li>${esc(l)}</li>`).join('')}</ul>`
      : `<div class="pending-box">${esc(pendingWhy(n, true))}</div>`}
    ${actions ? `<div class="actions">${actions}</div>` : ''}
  `;
  if (n.status === 'WAITING_REVIEW') loadReviewEvidence(n.id);
}

/* ---------------------------------------------------- 单个节点的就地编辑 */
function nodeEditButton(n) {
  if (app.frozen) return '<span class="panel-note">历史回看只读</span>';
  if (app.run.status && app.run.status !== 'IDLE') {
    return '<span class="panel-note">运行中：先重置运行再改节点</span>';
  }
  if (app.viewVersion !== 'draft') return '<span class="panel-note">已发布版本只读</span>';
  return `<button class="btn sm primary" onclick="beginNodeEdit()" title="只改这一个节点，写进草稿">编辑此节点</button>`;
}

function deleteNodeInline() {
  if (!app.def) return;
  if (app.nodeEdit) {
    const was = app.mode;
    app.mode = 'edit';
    deleteSelection();
    app.mode = was;
  }
  app.nodeEdit = null;
  renderDetail(true);
}

function beginNodeEdit() {
  if (!app.selected) { toast('先在画布上点一个节点', true); return; }
  if (!app.def) { toast('编辑器还没就绪', true); return; }
  app.nodeEdit = app.selected;
  renderDetail(true);
}

function endNodeEdit(force) {
  app.nodeEdit = null;
  if (force) renderDetail(true); else render();
}

function editTaskField(tid, field, val) {
  const t = ((app.def && app.def.tasks) || []).find(x => x.id === tid);
  if (!t) return;
  if (field === 'files') {
    t.files = String(val).split(/[\n,]/).map(x => x.trim()).filter(Boolean);
  } else if (field === 'acceptance') {
    t.acceptance = String(val).split('\n').map(x => x.trim()).filter(Boolean);
  } else if (field === 'steps') {
    t.steps = String(val).split('\n').map(line => {
      const parts = line.split('|');
      return { title: (parts[0] || '').trim(), how: (parts[1] || '').trim() };
    }).filter(x => x.title || x.how);
  } else if (field === 'estimate') {
    t.estimate = Math.max(1, Math.min(60, +val || 1));
  } else {
    t[field] = val;
  }
  const node = (app.def.nodes || []).find(x => x.task_id === tid);
  if (node && field === 'title') {
    node.name = val;
    const g = app.nodeEls[node.id];
    if (g && g.__name) g.__name.textContent = truncate(val, 13);
  }
  app.defKey = defKey(app.def);
  markDirty();
  renderPhaseTasks();
}

function renderNodeEditor(pane, n) {
  const d = (app.def.nodes || []).find(x => x.id === n.id) || n;
  const t = d.task_id ? ((app.def.tasks || []).find(x => x.id === d.task_id) || null) : null;
  const typeOpts = NODE_TYPES.map(x =>
    `<option value="${x}"${d.type === x ? ' selected' : ''}>${x}</option>`).join('');
  const roleOpts = NODE_ROLES.map(r =>
    `<option value="${r}"${d.role === r ? ' selected' : ''}>${roleLabel(r)}</option>`).join('');
  pane.innerHTML = `
    <div class="detail-head">
      <div class="dh-top">
        <div class="dh-name">编辑：${esc(d.name)}</div>
        <button class="btn sm" onclick="endNodeEdit(true)">完成</button>
      </div>
      <div class="dh-sub"><span class="mono">${esc(d.id)}</span>
        <span>只改这一个节点 · 改动写进草稿，点「保存草稿」生效</span></div>
    </div>
    <div class="insp">
      <div class="insp-row"><label>名称</label>
        <input value="${esc(d.name || '')}" oninput="editNode('${d.id}','name',this.value)"></div>
      <div class="insp-row"><label>类型</label>
        <select onchange="editNode('${d.id}','type',this.value)">${typeOpts}</select></div>
      <div class="insp-row"><label>角色</label>
        <select onchange="editNode('${d.id}','role',this.value)">${roleOpts}</select></div>
      <div class="insp-row"><label>重试上限</label>
        <input type="number" min="0" max="9" value="${d.max_retries == null ? 0 : d.max_retries}"
               oninput="editNode('${d.id}','max_retries',Math.max(0,Math.min(9,+this.value||0)))"></div>
      ${d.type === 'approval' ? `<div class="insp-row"><label>退回目标</label>
        <input value="${esc(d.return_to || '')}" placeholder="留空 = 退回后保持等待"
               oninput="editNode('${d.id}','return_to',this.value)"></div>` : ''}
      ${d.type === 'condition' ? `<div class="insp-row"><label>判定表达式</label>
        <input value="${esc(d.expression || '')}" placeholder="qa_score >= 80"
               oninput="editNode('${d.id}','expression',this.value)"></div>` : ''}
      <div class="insp-row"><label>前置依赖</label>
        <div class="insp-hint">${esc((d.deps || []).join('、') || '无')}（由连线维护）</div></div>
    </div>
    ${t ? `
    <div class="section-title">任务内容（会一起保存）</div>
    <div class="insp">
      <div class="insp-row"><label>任务标题</label>
        <input value="${esc(t.title || '')}" onchange="editTaskField('${t.id}','title',this.value)"></div>
      <div class="insp-row"><label>阶段</label>
        <select onchange="editTaskField('${t.id}','phase',this.value)">${PHASE_ORDER.map(p =>
          `<option value="${p}"${t.phase === p ? ' selected' : ''}>${p}</option>`).join('')}</select></div>
      <div class="insp-row"><label>优先级</label>
        <select onchange="editTaskField('${t.id}','priority',this.value)">${['P0', 'P1', 'P2'].map(p =>
          `<option value="${p}"${t.priority === p ? ' selected' : ''}>${p}</option>`).join('')}</select></div>
      <div class="insp-row"><label>预估人日</label>
        <input type="number" min="1" max="60" value="${t.estimate == null ? 1 : t.estimate}"
               onchange="editTaskField('${t.id}','estimate',this.value)"></div>
      <div class="insp-row col"><label>做什么</label>
        <textarea rows="3" onchange="editTaskField('${t.id}','what',this.value)"
          placeholder="这条任务要产出什么">${esc(t.what || '')}</textarea></div>
      <div class="insp-row col"><label>怎么做</label>
        <textarea rows="3" onchange="editTaskField('${t.id}','how',this.value)"
          placeholder="用什么实现、写哪个文件、跑什么命令">${esc(t.how || '')}</textarea></div>
      <div class="insp-row col"><label>落点文件</label>
        <input value="${esc((t.files || []).join(', '))}"
               onchange="editTaskField('${t.id}','files',this.value)"
               placeholder="src/auth.py, tests/test_auth.py"></div>
      <div class="insp-row col"><label>验收条款</label>
        <textarea rows="3" onchange="editTaskField('${t.id}','acceptance',this.value)"
          placeholder="每行一条可验证的验收">${esc((t.acceptance || []).join('\n'))}</textarea></div>
    </div>` : ''}
    <div class="actions">
      <button class="btn primary" onclick="doSave()">保存草稿</button>
      <button class="btn" onclick="endNodeEdit(true)">完成编辑</button>
      <button class="btn danger" onclick="deleteNodeInline()">删除该节点</button>
    </div>
    <div class="insp-hint">改完保存后，画布与运行都按新内容执行；不想留就点「完成编辑」再刷新页面。</div>`;
}

/* 没执行过的节点：把"为什么是空的"讲清楚，而不是留一片空白 */
function pendingWhy(n, forLogs) {
  const st = n.status || 'PENDING';
  if (st === 'SKIPPED') {
    return forLogs
      ? '该节点没有执行（' + (n.message || '条件分支未命中') + '），所以没有日志。'
      : '该节点没有执行：' + (n.message || '条件分支未命中');
  }
  if (st === 'BLOCKED') return '上游没有成功，这个节点被阻断，还没轮到它执行。';
  if (st === 'WAITING_REVIEW') {
    if (n.kind === 'verification') {
      return forLogs
        ? '测试代码已生成到 staging，正在等待人工审查；尚未执行 pytest。'
        : '测试代码已生成到 staging，等待人工通过或带反馈重试。';
    }
    if (isReviewNode(n)) {
      return forLogs
        ? 'AI 评审报告已生成，等待人工决定是否通过或退回。'
        : 'AI 评审报告已生成，等待人工通过评审或退回修改。';
    }
    return forLogs
      ? '实现产物已生成，正在等待人工审核。'
      : '实现产物已生成，等待人工审核通过或退回。';
  }
  if (st === 'READY' || st === 'RUNNING') {
    return forLogs ? '正在执行，日志会陆续出现在这里。' : '正在执行…';
  }
  if (st === 'FAILED') return '执行失败，详情见上方错误块。';
  return forLogs
    ? '还没运行：点右上角「启动运行」，跑完这个节点就会写日志。'
    : '还没运行：点右上角「启动运行」，跑完这里会写它实际做了什么。';
}

function approvalChecklist(n) {
  if (Array.isArray(n.review_items) && n.review_items.length) return n.review_items;
  const name = String(n.name || '');
  if (/需求|任务/.test(name)) {
    return ['需求范围与目标是否完整、准确', '任务是否覆盖需求且拆分清晰',
      '任务优先级与依赖关系是否合理', '验收标准是否明确、可验证'];
  }
  if (/合规/.test(name)) {
    return ['安全与合规评审结论是否通过', '高危或严重问题是否已解决',
      '隐私、权限和数据风险是否有控制措施', '是否存在未关闭的合规阻断项'];
  }
  if (/交付|上线/.test(name)) {
    return ['整体验收与回归测试是否通过', '代码评审和安全评审的阻断问题是否解决',
      '交付内容是否齐全并符合需求', '遗留问题与风险是否已说明'];
  }
  return ['前置工作结果是否完整且符合预期', '测试、评审和验收问题是否已处理',
    '是否存在尚未说明的阻断项或风险'];
}

function approvalAncestors(n) {
  const byId = app.nodeById || {};
  const defs = {};
  ((app.def && app.def.nodes) || []).forEach(x => { defs[x.id] = x; });
  const found = new Set();
  const queue = (n.deps || []).slice();
  while (queue.length) {
    const id = queue.shift();
    if (found.has(id)) continue;
    found.add(id);
    const source = byId[id] || defs[id];
    if (source) queue.push(...(source.deps || []));
  }
  const ordered = (app.nodes || []).filter(x => found.has(x.id));
  return ordered.length ? ordered : Array.from(found).map(id => byId[id] || defs[id]).filter(Boolean);
}

function isContractGateNode(n) {
  return !!(n && (n.contract_gate
    || (n.type === 'approval' && n.name === '项目契约确认'
        && app.wf && app.wf.project_contract)));
}

function contractDetailButton(n) {
  if (!(n && (n.contract_gate
      || (n.type === 'approval' && n.name === '项目契约确认')))) return '';
  return `<button class="btn sm primary" type="button"
    onclick="openNodeContract('${esc(n.id)}')"
    title="查看项目契约的完整内容">查看完整契约</button>`;
}

function approvalReviewHTML(n) {
  const items = approvalChecklist(n);
  const checklist = `<ul class="approval-checklist">${items.map((x, i) => `
    <li><span>${esc(x)}</span>
      <button type="button" class="btn sm ghost approval-check-detail"
        onclick="openApprovalChecklistDetail('${esc(n.id)}',${i})">查看细节</button></li>`).join('')}</ul>`;
  const isRequirementReview = /需求|任务/.test(String(n.name || ''));
  const isContractReview = isContractGateNode(n);
  const contractBlock = isContractReview
    ? `<div class="approval-contract-bar">
        <div><b>项目冻结契约</b>${n.contract_hash
          ? `<span class="mono contract-hash">${esc(String(n.contract_hash).slice(0, 12))}</span>` : ''}</div>
        <button type="button" class="btn sm primary" onclick="openNodeContract('${esc(n.id)}')">查看完整契约</button>
      </div>
      <details class="approval-task-list">
        <summary>契约摘要（截断预览）</summary>
        <div class="approval-review-note" style="white-space:pre-wrap">${esc(n.contract_summary || '未提供契约摘要')}</div>
      </details>`
    : '';
  const actionNote = isContractReview
    ? '通过后 PRD/验收/设计/测试/编码才会启动；退回将终止本次运行，请修改规格或契约后重新规划。'
    : '请结合以上检查项和前置结果决定通过或退回；退回时请填写具体修改意见。';
  let taskList = '';
  if (isRequirementReview) {
    const tasks = taskRows();
    taskList = tasks.length ? `
      <details class="approval-task-list" open>
        <summary>需求拆解任务（${tasks.length} 项）</summary>
        <div class="approval-task-items">${tasks.map(t => `
          <div class="approval-task-item">
            <b>${esc(t.id)} · ${esc(t.title || '未命名任务')}</b>
            <span>${esc(t.phase || '未分阶段')} · ${esc(t.priority || '未设优先级')} · ${esc(t.role || '未分配角色')}</span>
            ${(t.acceptance || []).length
              ? `<span>验收：${t.acceptance.map(esc).join('；')}</span>`
              : '<span class="approval-missing">尚未填写验收标准</span>'}
          </div>`).join('')}</div>
      </details>` : '<div class="pending-box">当前工作流没有任务拆解清单可供核对。</div>';
  }

  const ancestors = approvalAncestors(n);
  const direct = new Set(n.deps || []);
  const evidence = ancestors.filter(x => x.output || direct.has(x.id));
  const isTestReview = /测试结果审核/.test(String(n.name || ''));
  const testExecutor = app.run && (app.run.agent || app.run.mode);
  const testExecutorNote = isTestReview
    ? `<div class="approval-review-note">测试执行器：${testExecutor === 'mock'
      ? '模拟模式（结果不代表实际运行）'
      : esc(testExecutor || '运行记录未标注')}。请展开下方测试节点，核对命令、数量、验收结果和失败证据。</div>`
    : '';
  const evidenceHTML = evidence.length ? evidence.map(x => {
    const status = (STATUS[x.status] && STATUS[x.status].label) || x.status || '未知';
    const task = isTestReview && x.task_id
      ? taskRows().find(item => item.id === x.task_id) : null;
    const testPlan = task ? `<div class="approval-review-note">
      测试任务计划（不是执行证明）：${esc(task.how || task.what || '未提供测试方式')}
      ${(task.files || []).length ? `<div>涉及文件：${task.files.map(esc).join('、')}</div>` : ''}
    </div>` : '';
    return `<details class="approval-evidence" ${direct.has(x.id) ? 'open' : ''}>
      <summary><span>${esc(x.id)} · ${esc(x.name || '前置节点')}</span><span>${esc(status)}</span></summary>
      ${testPlan}
      ${x.output ? outputBlock(x.output)
        : `<div class="pending-box">该前置节点尚无产出内容（${esc(status)}）。</div>`}
    </details>`;
  }).join('') : '<div class="pending-box">尚无前置节点结果；请先查看需求和任务清单。</div>';

  return `<div class="approval-review">
    <div class="approval-review-label">本次需要你核对</div>
    ${checklist}
    ${contractBlock}
    ${taskList}
    ${testExecutorNote}
    <div class="approval-review-label">前置审核依据</div>
    ${evidenceHTML}
    <div class="approval-review-note">${esc(actionNote)}</div>
  </div>`;
}

function openApprovalChecklistDetail(nodeId, itemIndex) {
  const node = app.nodeById[nodeId]
    || ((app.def && app.def.nodes) || []).find(x => x.id === nodeId);
  const item = node && approvalChecklist(node)[itemIndex];
  if (!item) {
    toast('找不到对应的审核核对项', true);
    return;
  }
  $('#approvalChecklistItem').textContent = item;
  $('#approvalChecklistContent').innerHTML = approvalChecklistDetailHTML(node, item, itemIndex);
  $('#approvalChecklistDialog').showModal();
}

function contractText(value) {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return String(value);
  try { return JSON.stringify(value); } catch (e) { return String(value); }
}

function contractChips(values) {
  if (!Array.isArray(values)) values = values ? [values] : [];
  if (!values.length) return '';
  return `<div class="contract-chips">${values.map(v => `<span class="chip">${esc(contractText(v))}</span>`).join('')}</div>`;
}

function contractDetailMetaHTML(payload, c) {
  const runtime = (c.global && c.global.runtime) || {};
  const integration = c.integration || {};
  const hash = String(payload.contract_hash || c.contract_hash || '');
  const cells = [
    ['契约版本', c.contract_version],
    ['契约状态', c.status],
    ['契约哈希', hash ? hash.slice(0, 16) : '—'],
    ['运行编号', payload.run_id || '—'],
    ['规格', [c.spec_id, c.spec_revision].filter(Boolean).join(' · ') || '—'],
    ['项目', c.project_id || '—'],
    ['运行入口', runtime.entry || integration.entry || '—'],
    ['启动命令', runtime.start_command || integration.start_command || '—'],
    ['测试命令', runtime.test_command || '—'],
    ['就绪探针', integration.ready_probe || '—'],
    ['首页', integration.root_page || '—'],
  ];
  return `<div class="contract-meta">${cells.map(([k, v]) => `
    <div><span>${esc(k)}</span><b>${esc(contractText(v))}</b></div>`).join('')}</div>`;
}

function contractRouteHTML(route) {
  const methods = route.methods || {};
  const names = Object.keys(methods);
  const methodHTML = names.length ? names.map(m => {
    const info = methods[m] || {};
    return `<div class="contract-method">
      <b>${esc(m)}</b>
      <span>成功 ${esc((info.success_statuses || []).join(', ') || '—')}</span>
      <span>错误 ${esc((info.error_statuses || []).join(', ') || '—')}</span>
      ${(info.acceptance_ids || []).length
        ? `<span class="contract-muted">${esc(info.acceptance_ids.join(', '))}</span>` : ''}
    </div>`;
  }).join('') : '<div class="contract-muted">未声明方法</div>';
  const disallowed = (route.disallowed_methods || []).join(', ');
  return `<div class="contract-route">
    <div class="contract-route-head"><code>${esc(route.path || route.declared_path || '')}</code>
      ${disallowed ? `<span class="contract-muted">不支持：${esc(disallowed)}</span>` : ''}
      ${(route.acceptance_ids || []).length
        ? `<span class="contract-muted">${esc(route.acceptance_ids.join(', '))}</span>` : ''}
    </div>
    ${methodHTML}
  </div>`;
}

function contractModelHTML(model) {
  const fields = model.fields;
  let body = '';
  if (Array.isArray(fields) && fields.length) {
    if (typeof fields[0] === 'object' && fields[0] !== null) {
      body = `<div class="contract-chips">${fields.map(f => `<span class="chip">${esc(contractText(f.name || f.field || f))}${f.type ? ' · ' + esc(contractText(f.type)) : ''}${f.required ? ' · 必填' : ''}</span>`).join('')}</div>`;
    } else {
      body = contractChips(fields);
    }
  } else if (fields && typeof fields === 'object') {
    body = contractChips(Object.entries(fields).map(([k, v]) => k + ': ' + contractText(v)));
  } else {
    body = '<div class="contract-muted">未声明字段</div>';
  }
  const ac = (model.acceptance_ids || []).length
    ? `<div class="contract-muted">验收：${esc(model.acceptance_ids.join('、'))}</div>` : '';
  return `<div class="contract-card"><b>${esc(model.name || '未命名模型')}</b>
    <div class="contract-muted">字段模式：${esc(model.mode || '未声明')}</div>${body}${ac}</div>`;
}

function contractTableHTML(table) {
  if (!table || typeof table !== 'object') {
    return `<div class="contract-card"><pre class="contract-pre">${esc(contractText(table))}</pre></div>`;
  }
  const name = table.name || table.table || table.table_name || '未命名表';
  const columns = table.columns || table.fields;
  let body = '';
  if (Array.isArray(columns) && columns.length) {
    body = contractChips(columns.map(c => (c && typeof c === 'object')
      ? (c.name || c.column || contractText(c)) : c));
  } else if (columns && typeof columns === 'object') {
    body = contractChips(Object.keys(columns));
  } else {
    body = `<pre class="contract-pre">${esc(JSON.stringify(table, null, 2))}</pre>`;
  }
  return `<div class="contract-card"><b>${esc(name)}</b>${body}</div>`;
}

function contractAcceptanceHTML(item) {
  const id = item.acceptance_id || item.id || '';
  const title = item.title || '';
  const statement = item.statement || item.text || '';
  const meta = [
    item.level ? '级别 ' + item.level : '',
    item.module_id ? '模块 ' + item.module_id : '',
    item.implemented_by_task_id ? '实现 ' + item.implemented_by_task_id : '',
    item.verified_by_task_id ? '验证 ' + item.verified_by_task_id : '',
    ...(item.test_files || []).map(f => '测试 ' + f),
  ].filter(Boolean);
  return `<details class="contract-item">
    <summary><code>${esc(id)}</code><span>${esc(title || contractText(statement).slice(0, 100) || '未命名验收')}</span></summary>
    <div class="contract-item-body">
      <div class="contract-prose">${esc(statement || '未提供验收正文')}</div>
      ${meta.length ? `<div class="contract-muted">${esc(meta.join(' · '))}</div>` : ''}
      ${item.source ? `<div class="contract-muted">来源：${esc(item.source)}</div>` : ''}
    </div>
  </details>`;
}

function contractTaskHTML(task) {
  const id = task.task_id || task.id || '';
  const title = task.title || '未命名任务';
  const meta = [task.kind, task.phase, task.module_id, task.priority].filter(Boolean);
  const row = (label, values) => (Array.isArray(values) && values.length)
    ? `<div class="contract-metarow"><span>${esc(label)}</span>${contractChips(values)}</div>` : '';
  return `<details class="contract-item">
    <summary><code>${esc(id)}</code><span>${esc(title)}</span></summary>
    <div class="contract-item-body">
      ${meta.length ? `<div class="contract-muted">${esc(meta.map(contractText).join(' · '))}</div>` : ''}
      ${row('依赖任务', task.depends_on || [])}
      ${row('可写文件', task.allowed_write || [])}
      ${row('只读文件', task.readonly || [])}
      ${row('验收条款', task.acceptance_ids || [])}
      ${task.test_scope ? `<div class="contract-muted">测试范围：${esc(contractText(task.test_scope))}</div>` : ''}
    </div>
  </details>`;
}

function contractModuleHTML(mod) {
  const id = mod.module_id || mod.id || '';
  return `<details class="contract-item">
    <summary><code>${esc(id)}</code><span>${esc(mod.name || '未命名模块')}</span></summary>
    <div class="contract-item-body">
      ${mod.kind ? `<div class="contract-muted">类型：${esc(mod.kind)}</div>` : ''}
      ${contractChips(mod.owned_paths || [])}
      ${(mod.public_api || []).length
        ? `<div class="contract-metarow"><span>公开入口</span>${contractChips(mod.public_api)}</div>` : ''}
      ${(mod.depends_on || []).length
        ? `<div class="contract-metarow"><span>依赖模块</span>${contractChips(mod.depends_on)}</div>` : ''}
    </div>
  </details>`;
}

function contractDetailHTML(payload, c) {
  const api = c.api_contract || {};
  const routes = Array.isArray(api.routes) ? api.routes : [];
  const models = Array.isArray(api.models) ? api.models : [];
  const tables = (c.storage_contract && c.storage_contract.tables) || [];
  const acceptance = Array.isArray(c.acceptance) ? c.acceptance : [];
  const tasks = Array.isArray(c.tasks) ? c.tasks : [];
  const modules = Array.isArray(c.modules) ? c.modules : [];
  const raw = JSON.stringify(c, null, 2);
  const extras = JSON.stringify({
    global: c.global || {}, integration: c.integration || {},
    failure_policy: c.failure_policy || {},
  }, null, 2);
  const section = (title, count, body) => `<section class="contract-section">
    <h3>${esc(title)}${count === null ? '' : ` <em>${count}</em>`}</h3>${body}</section>`;
  const empty = (text) => `<div class="pending-box">${esc(text)}</div>`;
  return [
    section('接口路由', routes.length,
      routes.length ? routes.map(contractRouteHTML).join('') : empty('契约没有声明接口路由。')),
    section('响应模型', models.length,
      models.length ? models.map(contractModelHTML).join('') : empty('契约没有声明响应模型。')),
    section('数据库表', tables.length ? tables.length : 0,
      tables.length ? tables.map(contractTableHTML).join('') : empty('契约没有声明数据库表。')),
    section('验收条款', acceptance.length,
      acceptance.length
        ? `<div class="contract-item-list">${acceptance.map(contractAcceptanceHTML).join('')}</div>`
        : empty('契约没有验收条款。')),
    section('任务契约', tasks.length,
      tasks.length
        ? `<div class="contract-item-list">${tasks.map(contractTaskHTML).join('')}</div>`
        : empty('契约没有任务清单。')),
    section('模块契约', modules.length,
      modules.length
        ? `<div class="contract-item-list">${modules.map(contractModuleHTML).join('')}</div>`
        : empty('契约没有模块声明。')),
    section('全局与集成约束', null,
      `<details class="contract-raw"><summary>展开全局约束、集成配置与失败策略</summary><pre>${esc(extras)}</pre></details>`),
    section('原始契约 JSON', null,
      `<details class="contract-raw"><summary>展开完整 contract.json</summary><pre>${esc(raw)}</pre></details>`),
  ].join('');
}

async function openNodeContract(nodeId) {
  const node = app.nodeById[nodeId]
    || ((app.def && app.def.nodes) || []).find(x => x.id === nodeId)
    || { id: nodeId };
  const local = (app.wf && app.wf.project_contract)
    || (app.def && app.def.project_contract) || null;
  const runId = app.histId || (app.run && app.run.run_id) || '';
  let payload = null;
  try {
    const url = '/api/nodes/' + encodeURIComponent(nodeId) + '/contract'
      + (runId ? '?run_id=' + encodeURIComponent(runId) : '');
    const resp = await fetch(url, { cache: 'no-store' });
    if (resp.ok) payload = await resp.json();
  } catch (e) { /* 旧版服务：用当前已加载的工作流契约兜底 */ }
  if (!payload || !payload.ok || !payload.contract) {
    if (!local) {
      toast((payload && payload.message) || '没有可显示的项目契约', true);
      return;
    }
    payload = {
      ok: true, node_id: nodeId, run_id: runId,
      contract_version: node.contract_version,
      contract_hash: node.contract_hash || (app.wf && app.wf.contract_hash) || '',
      contract: local,
    };
  }
  const contract = payload.contract || {};
  $('#contractDetailMeta').innerHTML = contractDetailMetaHTML(payload, contract);
  $('#contractDetailContent').innerHTML = contractDetailHTML(payload, contract);
  $('#contractDetailDialog').showModal();
}

function approvalChecklistDetailHTML(node, item, itemIndex) {
  const kind = approvalChecklistDetailKind(item);
  let title = '相关审核依据';
  let detail = '';
  if (kind === 'scope') {
    title = '需求范围与目标证据';
    const sources = approvalAncestors(node).filter(source => source.output);
    detail = sources.length ? sources.map(source => `
      <details class="approval-check-evidence" open>
        <summary>${esc(source.id)} · ${esc(source.name || '前置节点')}</summary>
        ${outputBlock(source.output)}
      </details>`).join('')
      : '<div class="pending-box">还没有需求分析产出可供核对。</div>';
  } else if (kind === 'coverage') {
    title = '任务覆盖与拆分';
    detail = taskRows().length ? `<div class="approval-check-detail-list">${taskRows().map(task => `
      <div class="approval-check-detail-card">
        <b>${esc(task.id)} · ${esc(task.title || '未命名任务')}</b>
        ${task.what ? `<span>任务内容：${esc(task.what)}</span>` : ''}
        ${task.how ? `<span>实现方式：${esc(task.how)}</span>` : ''}
        <span>${esc(task.phase || '未分阶段')} · ${esc(task.role || '未分配角色')}</span>
      </div>`).join('')}</div>`
      : '<div class="pending-box">当前没有任务拆解结果。</div>';
  } else if (kind === 'planning') {
    title = '优先级与依赖关系';
    detail = taskRows().length ? `<div class="approval-check-detail-list">${taskRows().map(task => `
      <div class="approval-check-detail-card">
        <b>${esc(task.id)} · ${esc(task.title || '未命名任务')}</b>
        <span>优先级：${esc(task.priority || '未设置')} · 阶段：${esc(task.phase || '未分阶段')}</span>
        <span>前置任务：${esc((task.depends_on || []).join('、') || '无')}</span>
      </div>`).join('')}</div>`
      : '<div class="pending-box">当前没有任务优先级和依赖关系可供核对。</div>';
  } else if (kind === 'acceptance') {
    title = '验收标准与结果';
    detail = taskRows().length ? `<div class="approval-check-detail-list">${taskRows().map(task => {
      const taskNode = taskNodeFor(task.id);
      const results = (taskNode && taskNode.output && taskNode.output.acceptance_results) || [];
      const acceptance = (task.acceptance || []).map(criterion => {
        const result = results.find(entry => entry && entry.criterion === criterion);
        const state = result ? (result.status === 'pass' ? '✓ 已通过' : result.status === 'fail' ? '✗ 未通过' : '待核对') : '尚无执行结果';
        return `<div class="approval-check-criterion"><span>${esc(criterion)}</span><b>${state}</b></div>`;
      }).join('');
      return `<div class="approval-check-detail-card">
        <b>${esc(task.id)} · ${esc(task.title || '未命名任务')}</b>
        ${acceptance || '<span class="approval-missing">尚未填写验收标准</span>'}
      </div>`;
    }).join('')}</div>`
      : '<div class="pending-box">当前没有验收标准可供核对。</div>';
  } else {
    title = '上游执行结果';
    const sources = approvalAncestors(node).filter(source => source.output
      && approvalEvidenceMatches(source, kind));
    detail = sources.length ? sources.map(source => `
      <details class="approval-check-evidence" open>
        <summary>${esc(source.id)} · ${esc(source.name || '前置节点')}</summary>
        ${outputBlock(source.output)}
      </details>`).join('')
      : '<div class="pending-box">当前没有与此项直接相关的上游结果；请结合审核节点下方的完整前置依据核对。</div>';
  }
  const fallbackKind = ['scope', 'coverage', 'planning', 'acceptance'].indexOf(kind) < 0
    ? `（第 ${itemIndex + 1} 项）` : '';
  return `<div class="approval-check-detail-hint">${esc(item)}${fallbackKind}。请结合这些材料判断是否满足；不满足时可在退回意见中指出具体问题。</div>
    <div class="approval-check-detail-section"><b>${title}</b>${detail}</div>`;
}

function approvalChecklistDetailKind(item) {
  if (/需求范围|目标/.test(item)) return 'scope';
  if (/覆盖|拆分|分解/.test(item)) return 'coverage';
  if (/优先级|依赖/.test(item)) return 'planning';
  if (/验收/.test(item)) return 'acceptance';
  if (/测试|回归/.test(item)) return 'testing';
  if (/代码评审|安全评审|评审结论/.test(item)) return 'review';
  if (/交付内容/.test(item)) return 'delivery';
  if (/遗留|风险|阻断/.test(item)) return 'risk';
  return 'general';
}

function approvalEvidenceMatches(source, kind) {
  const name = String(source.name || '');
  if (kind === 'testing') return /测试|回归|验收|QA|集成|验证|integration|test/i.test(name);
  if (kind === 'review') return /评审|安全|合规/i.test(name);
  if (kind === 'delivery') return /交付|合并|归档/i.test(name);
  if (kind === 'risk') return /风险|安全|合规|评审/i.test(name);
  return true;
}

/* 没产出时显示"预计产出"：协议、角色、落点文件、验收条款 —— 有事可看，不是空白 */
function pendingOutputBlock(n) {
  const t = n.task_id ? ((app.def && app.def.tasks) || []).find(x => x.id === n.task_id) : null;
  const rows = [];
  if (n.out_schema) rows.push(['预计产物', `<span class="mono">${esc(n.out_schema)}</span>`]);
  rows.push(['执行角色', esc(roleLabel(n.role))]);
  if (t && (t.files || []).length) {
    rows.push(['落点文件', t.files.map(f => `<div class="mono">${esc(f)}</div>`).join('')]);
  }
  if (t && (t.acceptance || []).length) {
    rows.push(['要满足的验收', t.acceptance.map(a => `<div>· ${esc(a)}</div>`).join('')]);
  }
  return `<div class="pending-box">${esc(pendingWhy(n))}</div>
    <div class="kv out-kv">${rows.map(([k, v]) => `<div><span>${k}</span><b>${v}</b></div>`).join('')}</div>`;
}

/* 产出内容：先按类型给人看，再给原始 JSON */
function outputBlock(o) {
  if (!o || typeof o !== 'object') return `<pre class="output">${esc(String(o))}</pre>`;
  const rows = [];
  const push = (k, v) => { if (v !== undefined && v !== null && v !== '') rows.push([k, v]); };
  if (o.artifact) push('产物协议', `<span class="mono">${esc(o.artifact)}</span>`);
  if (o.summary) push('摘要', esc(String(o.summary)));
  if (o.decision) push('人工决定', `<b>${esc(String(o.decision))}</b>`);
  if (o.approver) push('处理人', esc(String(o.approver)));
  if (o.comment) push('意见', esc(String(o.comment)));
  if (o.return_to) push('退回目标', esc(String(o.return_to)) +
    (o.return_to_name ? ' · ' + esc(String(o.return_to_name)) : ''));
  if (o.loc != null) push('代码行数', esc(String(o.loc)) + ' 行');
  if (o.passed != null || o.total != null) {
    const p = o.passed == null ? '—' : o.passed, t = o.total == null ? '—' : o.total;
    push('测试结果', `${p} / ${t} 通过`);
  }
  if (o.failed != null) push('失败数量', esc(String(o.failed)));
  else if (o.total != null && o.passed != null) {
    const failed = Math.max(0, Number(o.total) - Number(o.passed) - Number(o.skipped || 0));
    if (Number.isFinite(failed)) push('失败数量（按总数推算）', esc(String(failed)));
  }
  if (o.skipped != null) push('跳过数量', esc(String(o.skipped)));
  else if (o.total != null) push('跳过数量', '产物未提供');
  if (o.duration_ms != null) push('测试耗时', esc(String(o.duration_ms)) + ' ms');
  if (o.command) push('测试命令', `<span class="mono">${esc(String(o.command))}</span>`);
  if (o.merged != null) push('已合并', o.merged ? '是' : '否');
  if (o.verdict != null) {
    const v = REVIEW_VERDICT[o.verdict] || { label: String(o.verdict) };
    push('评审结论', `<b>${esc(v.label)}</b>` + (o.score != null ? ' · ' + esc(String(o.score)) + ' 分' : ''));
  }
  if (o.feasibility && o.feasibility.score != null) {
    push('可行性', esc(String(o.feasibility.score)) + ' 分'
      + (o.feasibility.note ? `<div class="muted">${esc(o.feasibility.note)}</div>` : ''));
  }
  if (o.quality && o.quality.score != null) {
    push('质量', esc(String(o.quality.score)) + ' 分'
      + (o.quality.note ? `<div class="muted">${esc(o.quality.note)}</div>` : ''));
  }
  if (Array.isArray(o.blocking) && o.blocking.length) {
    push('阻断项', o.blocking.map(b => `<div>${esc(String(b))}</div>`).join(''));
  }
  if (Array.isArray(o.suggestions) && o.suggestions.length) {
    push('改进建议', o.suggestions.map(s => `<div>${esc(String(s))}</div>`).join(''));
  }
  if (o.reviewed && Array.isArray(o.reviewed.files) && o.reviewed.files.length) {
    push('被评审文件', o.reviewed.files.map(f =>
      `<div class="mono">${esc(f.path || '')}${f.node_name ? ' · ' + esc(f.node_name) : ''}</div>`).join(''));
  }
  if (o.ai && typeof o.ai === 'object') {
    push('AI 参与', o.ai.available
      ? '是' + (o.ai.model ? ' · ' + esc(o.ai.model) : '')
      : '否（仅静态检查' + (o.ai.note ? '：' + esc(String(o.ai.note)) : '') + '）');
  }
  if (o.security_score != null) push('安全评分', esc(String(o.security_score)));
  if (Array.isArray(o.files) && o.files.length) {
    push('产物文件', o.files.map(f => `<div class="mono">${esc(typeof f === 'string' ? f : (f.path || JSON.stringify(f)))}</div>`).join(''));
  }
  if (Array.isArray(o.acceptance_results) && o.acceptance_results.length) {
    push('验收结果', o.acceptance_results.map(r =>
      `<div class="${r.status === 'pass' ? 'acc-pass' : (r.status === 'fail' ? 'acc-fail' : '')}">${
        r.status === 'pass' ? '✓ ' : (r.status === 'fail' ? '✗ ' : '· ')}${esc(r.criterion || '')}${
          r.evidence ? `<div class="mono">${esc(String(r.evidence))}</div>` : ''}</div>`).join(''));
  }
  const table = rows.length
    ? `<div class="kv out-kv">${rows.map(([k, v]) => `<div><span>${k}</span><b>${v}</b></div>`).join('')}</div>`
    : '<div class="empty" style="padding:10px">这条产出没有可读摘要，展开看原始 JSON</div>';
  const tail = o.output_tail
    ? `<div class="section-title">原始输出（尾部）</div><pre class="output">${esc(String(o.output_tail).slice(0, 2000))}</pre>` : '';
  return `${table}${tail}
    <details class="raw-json"><summary>原始 JSON</summary>
      <pre class="output">${jsonHTML(o)}</pre></details>`;
}

function renderInspector(pane, n) {
  const d = app.def.nodes.find(x => x.id === n.id) || n;
  const typeOpts = NODE_TYPES.map(t =>
    `<option value="${t}"${d.type === t ? ' selected' : ''}>${t}</option>`).join('');
  const roleOpts = NODE_ROLES.map(r =>
    `<option value="${r}"${d.role === r ? ' selected' : ''}>${roleLabel(r)}</option>`).join('');
  const deps = (d.deps || []).join('、') || '无';
  pane.innerHTML = `
    <div class="detail-head">
      <div class="dh-name">编辑节点 ${esc(d.id)}</div>
      <div class="dh-sub"><span class="mono">${esc(d.id)}</span><span>改动仅写入草稿</span></div>
    </div>
    <div class="insp">
      <div class="insp-row"><label>名称</label>
        <input value="${esc(d.name || '')}" oninput="editNode('${d.id}','name',this.value)"></div>
      <div class="insp-row"><label>类型</label>
        <select onchange="editNode('${d.id}','type',this.value)">${typeOpts}</select></div>
      <div class="insp-row"><label>角色</label>
        <select onchange="editNode('${d.id}','role',this.value)">${roleOpts}</select></div>
      <div class="insp-row"><label>重试上限</label>
        <input type="number" min="0" max="9" value="${d.max_retries == null ? 0 : d.max_retries}"
               oninput="editNode('${d.id}','max_retries',Math.max(0,Math.min(9,+this.value||0)))"></div>
      ${d.type === 'approval' ? `<div class="insp-row"><label>退回目标</label>
        <input value="${esc(d.return_to || '')}" placeholder="上游节点 ID；留空则保持等待"
               oninput="editNode('${d.id}','return_to',this.value)"></div>` : ''}
      <div class="insp-row"><label>前置依赖</label><div class="insp-hint">${esc(deps)}　（由连线自动维护）</div></div>
      ${d.task_id ? `<div class="insp-row"><label>任务归属</label>
        <div class="insp-hint">${esc(d.task_id)} · ${esc(d.module || '—')} · ${esc(d.spec_ref || '')}<br>
        由设计规格分解生成；改名称不会断开与任务清单的对应关系。</div></div>` : ''}
      ${d.type === 'condition' ? `<div class="insp-row"><label>判定表达式</label>
        <input value="${esc(d.expression || '')}" placeholder="qa_score >= 80"
               oninput="editNode('${d.id}','expression',this.value)"></div>` : ''}
      <button class="btn danger insp-danger" onclick="deleteSelection()">删除该节点</button>
      <div class="insp-hint">拖拽节点可调整位置；从底部蓝色圆点拖到另一个节点建立依赖。</div>
    </div>`;
}

/* 任务清单：任务节点显示自己那条，pm 节点显示全表；点行跳到图上对应节点 */
function taskRows() { return (app.def && app.def.tasks) || []; }

/* pm 节点：模板里的类型是 agent，角色才是 pm，两种写法都认 */
function isPmNode(n) { return n.type === 'pm' || n.role === 'pm'; }

function taskNodeFor(tid) {
  return ((app.nodes || []).find(x => x.task_id === tid))
    || ((app.def && app.def.nodes || []).find(x => x.task_id === tid))
    || null;
}

function taskStatus(t) {
  const node = taskNodeFor(t.id);
  return (node && node.status) || 'PENDING';
}

function taskStatusLabel(t) {
  const status = taskStatus(t);
  return (STATUS[status] && STATUS[status].label) || status;
}

function taskAcceptanceHTML(t) {
  const node = taskNodeFor(t.id);
  const results = (node && node.output && node.output.acceptance_results) || [];
  return (t.acceptance || []).map((criterion, i) => {
    const hit = results.find(r => r && r.criterion === criterion);
    const source = (t.acceptance_sources || [])[i] || '';
    const status = hit ? hit.status : '';
    const cls = status === 'pass' ? 'acc-pass' : (status === 'fail' ? 'acc-fail' : '');
    const mark = status === 'pass' ? '✓ ' : (status === 'fail' ? '✗ ' : '· ');
    const tip = hit && hit.evidence ? ` title="证据：${esc(hit.evidence)}"` : '';
    return `<div class="acc-line ${cls}"${tip}>${mark}${esc(criterion)}`
      + (source ? ` <span class="acc-source">${esc(source)}</span>` : '') + '</div>';
  }).join('') || '<span class="muted">无验收条款</span>';
}

function taskRefHTML(t) {
  const rev = t.spec_revision ? ` · r${t.spec_revision}` : '';
  return `<span class="mono">${esc(t.spec_ref || '—')}</span><span class="muted">${rev}</span>`;
}

function syncTaskDependencies() {
  const list = taskRows();
  if (!list.length || !app.def) return;
  const nodeByTask = {};
  (app.def.nodes || []).forEach(n => { if (n.task_id) nodeByTask[n.task_id] = n; });
  list.forEach(t => {
    const n = nodeByTask[t.id];
    if (!n) return;
    t.depends_on = (n.deps || []).map(id => (nodeByTask[id] || {}).task_id)
      .filter(Boolean);
  });
}

function removeTaskForNode(node) {
  if (!node || !node.task_id || !app.def || !Array.isArray(app.def.tasks)) return;
  app.def.tasks = app.def.tasks
    .filter(t => t.id !== node.task_id)
    .map(t => Object.assign({}, t, {
      depends_on: (t.depends_on || []).filter(id => id !== node.task_id)
    }));
}

/* 这个节点用哪个 AI：空 = 按分组/默认 */
function aiSelectHTML(n) {
  if (!app.ais.length) return '默认 AI<span class="muted">（尚未接入模型）</span>';
  const editable = isEditable();
  return `<select class="select sm" ${editable ? '' : 'disabled'}`
    + ` onchange="setNodeAI('${esc(n.id)}', this.value)">`
    + aiOptions(n.ai || '', '（按分组 / 首个可用 AI）') + '</select>';
}

function setNodeAI(id, aiId) {
  const n = app.def && (app.def.nodes || []).find(x => x.id === id);
  if (!n) return;
  n.ai = aiId || '';
  markDirty();
  renderDetail(true);
  toast(aiId ? '这个节点改用 ' + aiId : '这个节点改回分组 / 默认 AI');
}

function partSelectHTML(n) {
  const editable = isEditable();
  const opts = app.parts.map(p =>
    `<option value="${esc(p.id)}"${p.id === n.part ? ' selected' : ''}>${esc(p.label)}</option>`);
  if (!n.part) opts.unshift('<option value="" selected>（未分组）</option>');
  return `<select class="select sm" ${editable ? '' : 'disabled'}`
    + ` onchange="setNodePart('${esc(n.id)}', this.value)">${opts.join('')}</select>`;
}

function setNodePart(id, partId) {
  const n = app.def && (app.def.nodes || []).find(x => x.id === id);
  if (!n) return;
  n.part = partId || '';
  n.part_label = partMeta(partId).label;
  markDirty();
  renderCanvas();
  renderDetail(true);
  toast('已归到「' + partMeta(partId).label + '」');
}

function taskBlock(n) {
  const list = taskRows();
  if (!list.length) return '';
  const t = n.task_id ? list.find(x => x.id === n.task_id) : null;
  const info = t ? `
    <div class="section-title">任务信息</div>
    <div class="kv">
      <div><span>任务</span><b>${esc(t.id)} · ${esc(t.module || '—')}</b></div>
      <div><span>阶段 / 角色</span><b>${esc(t.phase || '—')} · ${esc(t.role || '—')}</b></div>
      <div><span>优先级</span><b>${esc(t.priority || '—')}</b></div>
      <div><span>预估</span><b>${t.estimate} 人日</b></div>
      <div><span>规格出处</span><b>${taskRefHTML(t)}</b></div>
      <div><span>执行器</span><b>${esc(t.agent || '—')}${t.kind ? ' · ' + esc(t.kind) : ''}</b></div>
      <div><span>任务分组</span><b>${partSelectHTML(n)}</b></div>
      <div><span>执行 AI</span><b>${aiSelectHTML(n)}</b></div>
    </div>
    ${t.what ? `<div class="section-title">做什么</div>
      <div class="task-prose">${esc(t.what)}</div>` : ''}
    ${t.how ? `<div class="section-title">怎么做</div>
      <div class="task-prose">${esc(t.how)}</div>` : ''}
    ${(t.files || []).length ? `<div class="section-title">落点文件</div>
      <div class="chips">${t.files.map(f => `<span class="chip file">${esc(f)}</span>`).join('')}</div>` : ''}
    ${(t.steps || []).length ? `<div class="section-title">历史子步骤（只读，${t.steps.length}）</div>
      <div class="insp-hint">旧运行保留的子步骤记录，仅供查看；新任务不再使用子步骤。</div>
      <ol class="step-list">${t.steps.map((st, i) => {
        const meta = [];
        if ((st.symbols || []).length) meta.push('产出 ' + st.symbols.join('、'));
        if (st.assertion) meta.push('验收：' + st.assertion);
        if (st.est_lines) meta.push('~' + st.est_lines + ' 行');
        const stState = (n.steps_state || []).find(s => Number(s.index) === i)
          || ((n.steps_state || [])[i] || null);
        const stStatus = stState ? String(stState.status || 'pending') : '';
        const stLabel = ({done:'已完成', failed:'失败', running:'进行中', pending:'待执行'})[stStatus] || '';
        return `<li class="step-item" data-s="${esc(stStatus)}" title="${esc(st.file || '')}">
          <div class="step-copy"><b>${esc(st.title || '')}${
            stLabel ? ' <span class="step-state" data-s="' + esc(stStatus) + '">' + stLabel + '</span>' : ''}</b>${
            st.how ? '<span>' + esc(st.how) + '</span>' : ''}${
            meta.length ? '<span class="step-meta">' + esc(meta.join(' · ')) + '</span>' : ''}${
            stState && stState.feedback ? '<span class="step-meta">反馈：' + esc(stState.feedback) + '</span>' : ''}</div>
          <button class="btn sm ghost step-preview-btn" type="button"
            onclick="previewStepCode('${esc(t.id)}', ${i})">查看代码</button></li>`;
      }).join('')}</ol>` : ''}
    <div class="section-title">验收条款</div>
    <div class="task-acceptance">${taskAcceptanceHTML(t)}</div>` : '';
  if (!isPmNode(n) && !t) return info;
  const rows = list.map(x => `
    <tr class="${t && x.id === t.id ? 'cur' : ''}" onclick="gotoTask('${esc(x.id)}')"
        data-s="${esc(taskStatus(x))}">
      <td class="task-state" data-s="${esc(taskStatus(x))}">${esc(taskStatusLabel(x))}</td>
      <td class="mono">${esc(x.id)}</td>
      <td>${esc(x.title)}</td>
      <td class="task-acc-cell">${taskAcceptanceHTML(x)}</td>
      <td class="task-source-cell">${taskRefHTML(x)}</td>
    </tr>`).join('');
  return `${info}
    <div class="section-title">任务清单（PM Agent 分解）</div>
    <div class="task-mini-wrap">
      <table class="task-mini">
        <thead><tr><th>状态</th><th>ID</th><th>任务</th><th>验收标准</th><th>规格出处</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>
    <div class="insp-hint">点一行跳到图上对应的节点。</div>`;
}

function testUnitBlock(n) {
  if (n.kind !== 'verification' && !n.test_files && !n.test_report) return '';
  const out = n.output || {};
  const code = out.staged_code || [];
  const uncovered = n.uncovered_acceptance || out.uncovered_acceptance || [];
  const report = n.test_report || out.test_report || {};
  const summary = report.summary || {};
  const coverage = report.coverage || [];
  const manualPending = report.manual_pending || n.manual_pending || out.manual_pending || [];
  const covLabel = { covered: '已覆盖', manual: '待人工验证', uncovered: '未覆盖' };
  const mapping = out.acceptance_map || {};
  const mapped = [];
  Object.keys(mapping).forEach(file => {
    (mapping[file] || []).forEach(item => {
      (item.acceptance_ids || []).forEach(id => mapped.push({ id, caseId: item.case_id, file }));
    });
  });
  return `
    <div class="section-title">测试单元 · 人工审查门</div>
    <div class="kv">
      <div><span>阶段</span><b>${esc(n.test_phase || '未开始')}</b></div>
      <div><span>审查决定</span><b>${esc((n.test_review && n.test_review.status) || '待审查')}</b></div>
      <div><span>回退 / 上限</span><b>${n.rollback_count || 0} / ${n.max_rollbacks || 3}</b></div>
      <div><span>执行超时</span><b>${n.test_timeout || 60}s</b></div>
    </div>
    ${uncovered.length ? `<div class="errbox"><b>有未验证的验收条款</b>
      <div class="errmsg">${esc(uncovered.join('、'))}</div></div>` : ''}
    ${manualPending.length ? `<div class="warnbox"><b>待人工/浏览器验证（${manualPending.length} 条，不算自动通过）</b>
      <div class="errmsg">${manualPending.map(x => `${esc(x.acceptance_id || '')}：${esc(x.case_id || '')}${x.detail ? ' — ' + esc(x.detail) : ''}`).join('<br>')}</div></div>` : ''}
    ${(n.test_files || out.test_files || []).length ? `<div class="chips">${
      (n.test_files || out.test_files || []).map(f => `<span class="chip file">${esc(f)}</span>`).join('')
    }</div>` : ''}
    ${mapped.length ? `<div class="task-mini-wrap"><table class="task-mini">
      <thead><tr><th>验收 ID</th><th>测试用例</th><th>文件</th></tr></thead>
      <tbody>${mapped.map(x => `<tr><td class="mono">${esc(x.id)}</td>
        <td class="mono">${esc(x.caseId)}</td><td class="mono">${esc(x.file)}</td></tr>`).join('')}</tbody>
    </table></div>` : ''}
    ${code.length ? `<div class="section-title">待审查测试代码</div>${
      code.map(item => `<details class="test-code" open>
        <summary class="mono">${esc(item.path)}</summary>
        <pre class="output">${esc(item.code || '')}</pre></details>`).join('')
    }` : ''}
    ${summary && Object.keys(summary).length ? `<div class="section-title">结构化测试报告</div>
      <div class="kv">
        <div><span>通过</span><b>${summary.passed || 0}</b></div>
        <div><span>失败</span><b>${summary.failed || 0}</b></div>
        <div><span>跳过</span><b>${summary.skipped || 0}</b></div>
        <div><span>收集错误</span><b>${summary.collect_errors || 0}</b></div>
      </div>
      ${coverage.length ? `<div class="task-mini-wrap"><table class="task-mini">
        <thead><tr><th>验收 ID</th><th>覆盖状态</th><th>用例</th></tr></thead>
        <tbody>${coverage.map(x => `<tr><td class="mono">${esc(x.acceptance_id)}</td>
          <td>${esc(covLabel[x.status] || x.status)}</td><td class="mono">${esc(x.case_id || '—')}</td></tr>`).join('')}</tbody>
      </table></div>` : ''}` : ''}
    ${n.rework_context ? `<div class="section-title">上一轮失败现场（最后 50 行）</div>
      <pre class="output">${esc(n.rework_context)}</pre>` : ''}`;
}

function gotoTask(tid) {
  const list = (app.def && app.def.nodes) || [];
  const hit = list.find(x => x.task_id === tid);
  if (hit) selectNode(hit.id);
}

const codePreview = {
  code: '', path: '', taskId: '', stepIndex: 0, wholeMode: false,
  nodePreview: false, nodeId: '',
};

function nodeCodeButton(n) {
  if (!n || !n.task_id || n.kind === 'verification' || n.type === 'approval') return '';
  return `<button class="btn sm" type="button" onclick="openNodeCode('${esc(n.id)}')"
    title="读取本次运行工作区里当前已生成的代码（只读）">查看当前生成代码</button>`;
}

function openNodeCode(nodeId, wantedFile) {
  const n = (app.nodeById || {})[nodeId];
  if (!n || !n.task_id) return;
  return openStepCode(n.task_id, -1, true, wantedFile || '', nodeId);
}

function previewStepOf(taskId, stepIndex) {
  const task = ((app.def && app.def.tasks) || []).find(t => t.id === taskId);
  const steps = (task && task.steps) || [];
  return steps[stepIndex] || null;
}

function previewStepText(taskId, stepIndex) {
  const step = previewStepOf(taskId, stepIndex);
  if (!step) return '';
  return step.title || step.how || '';
}

function previewRender() {
  const body = $('#stepCodeBody');
  if (body) body.textContent = codePreview.code || '';
}

function previewStepCode(taskId, stepIndex) {
  return openStepCode(taskId, stepIndex, false, '');
}

function previewWholeCode(taskId, stepIndex) {
  return openStepCode(taskId, stepIndex, true, '');
}

function previewPickFile(path) {
  return openStepCode(codePreview.taskId, codePreview.stepIndex, true, path,
                      codePreview.nodePreview ? codePreview.nodeId : '');
}

function togglePreviewWhole() {
  if (codePreview.nodePreview) return;
  return openStepCode(codePreview.taskId, codePreview.stepIndex,
                      !codePreview.wholeMode, codePreview.path || '');
}

function previewFileTabs(files, active) {
  const box = $('#stepCodeFiles');
  if (!box) return;
  if (!files || !files.length) {
    box.hidden = true;
    box.innerHTML = '';
    return;
  }
  box.hidden = false;
  box.innerHTML = files.map(f =>
    `<button type="button" class="file-tab${f === active ? ' active' : ''}" data-file="${esc(f)}">${esc(f)}</button>`
  ).join('');
  box.querySelectorAll('button').forEach(btn => {
    btn.onclick = () => previewPickFile(btn.dataset.file);
  });
}

async function openStepCode(taskId, stepIndex, whole, wantedFile, nodeId) {
  const nodeMode = !!nodeId;
  const dialog = $('#stepCodeDialog');
  const path = $('#stepCodePath');
  const status = $('#stepCodeStatus');
  const kind = $('#stepCodeKind');
  const title = $('#stepCodeTitle');
  const body = $('#stepCodeBody');
  const step = nodeMode ? {} : (previewStepOf(taskId, stepIndex) || {});
  const wholeBtn = $('#stepCodeWhole');
  codePreview.taskId = taskId;
  codePreview.stepIndex = stepIndex;
  codePreview.wholeMode = !!whole;
  codePreview.nodePreview = nodeMode;
  codePreview.nodeId = nodeId || '';
  title.textContent = nodeMode ? '当前生成代码'
    : (whole ? '完整文件' : (step.title || '子步骤代码'));
  path.textContent = wantedFile || (whole ? '正在读取文件列表…' : '正在确定目标文件…');
  status.textContent = whole ? '正在读取完整文件…' : '正在读取这一步的代码…';
  kind.textContent = '';
  body.textContent = '';
  codePreview.code = '';
  if (wholeBtn) wholeBtn.hidden = nodeMode;
  previewFileTabs([], '');
  if (!dialog.open) dialog.showModal();
  try {
    const payload = {
      task_id: taskId, step_index: stepIndex,
      run_id: (app.run && app.run.run_id) || '', whole: whole ? 1 : 0
    };
    if (whole && wantedFile) payload.path = wantedFile;
    const result = await api('/api/tasks/preview-code', payload);
    if (!result.ok) {
      path.textContent = result.path || '代码不可用';
      status.textContent = result.message || '读取代码失败';
      codePreview.path = result.path || '';
      if (nodeMode) previewSetupNodeActions(nodeId, null);
      else previewSetupActions(taskId, stepIndex, whole, null);
      if (whole) previewFileTabs(result.task_files || [], result.path);
      return;
    }
    codePreview.code = result.code || '';
    path.textContent = result.path;
    if (whole) previewFileTabs(result.task_files || [], result.path);
    else previewFileTabs([], '');
    const note = nodeMode
      ? '来自本次运行的工作区 · 当前已生成 · 只读'
      : '来自本次运行的工作区 · 节点执行时生成 · 只读';
    const slice = result.slice || null;
    const lines = codePreview.code.split('\n').length;
    if (whole) {
      kind.textContent = '整文件 · ' + lines + ' 行';
      status.textContent = note;
    } else if (slice) {
      kind.textContent = '第 ' + slice.start + '–' + slice.end + ' 行 · ' + (slice.names || []).join('、');
      status.textContent = note + ' · 只显示这一步的代码';
    } else {
      kind.textContent = '整文件 · 这一步没有匹配到计划符号';
      status.textContent = note;
    }
    if (result.truncated) status.textContent += ' · 文件较大，已截断';
    previewRender();
    if (nodeMode) previewSetupNodeActions(nodeId, result);
    else previewSetupActions(taskId, stepIndex, whole, result);
  } catch (error) {
    status.textContent = '请求失败：' + (error && error.message ? error.message : '网络错误');
    if (nodeMode) previewSetupNodeActions(nodeId, null);
    else previewSetupActions(taskId, stepIndex, whole, null);
  }
}

function previewReviewNode(taskId) {
  return (app.nodes || []).find(n => n.task_id === taskId && n.status === 'WAITING_REVIEW');
}

function previewSetupActions(taskId, stepIndex, whole, result) {
  const box = $('#stepCodeActions');
  if (!box) return;
  const node = previewReviewNode(taskId);
  const wholeBtn = $('#stepCodeWhole');
  if (wholeBtn) wholeBtn.hidden = false;
  codePreview.nodeId = node ? node.id : '';
  const show = !!node && !whole && result && result.ok && stepIndex >= 0;
  box.hidden = !show;
  if (!show) return;
  const label = $('#stepFeedbackLabel');
  if (label) label.textContent = '人工反馈（重试时把这条要求和上一次的错误代码一起交给模型）';
  const feedback = $('#stepFeedback');
  const edit = $('#stepCodeEdit');
  if (feedback) {
    feedback.value = '';
    feedback.placeholder = '例如：密码没加密，要用 bcrypt 哈希后再存库';
  }
  if (edit) { edit.value = result.code || ''; edit.hidden = true; }
  const msg = $('#stepCodeMsg');
  if (msg) msg.textContent = '';
  const save = $('#btnStepSave');
  const editBtn = $('#btnStepEdit');
  const retry = $('#btnStepRetry');
  if (save) save.hidden = true;
  if (editBtn) editBtn.hidden = false;
  if (retry) retry.textContent = '按反馈重试';
}

function previewSetupNodeActions(nodeId, result) {
  const box = $('#stepCodeActions');
  if (!box) return;
  const node = (app.nodeById || {})[nodeId] || {};
  const canRework = !!(result && result.ok && node.id
    && node.kind !== 'verification'
    && ['WAITING_REVIEW', 'FAILED', 'WAITING_HUMAN', 'UNCERTAIN'].indexOf(node.status) >= 0);
  box.hidden = !canRework;
  if (!canRework) return;
  const label = $('#stepFeedbackLabel');
  if (label) label.textContent = node.status === 'WAITING_REVIEW'
    ? '人工备注（提交后退回当前编码节点重写，会连同当前代码和上一轮现场一起交给模型）'
    : '人工备注（提交后重跑当前编码节点，并连同上一轮现场一起交给模型）';
  const feedback = $('#stepFeedback');
  if (feedback) {
    feedback.value = '';
    feedback.placeholder = '写清要改哪一段、改成什么；不用自己改源码';
  }
  const edit = $('#stepCodeEdit');
  if (edit) edit.hidden = true;
  const msg = $('#stepCodeMsg');
  if (msg) msg.textContent = '';
  const save = $('#btnStepSave');
  const editBtn = $('#btnStepEdit');
  const retry = $('#btnStepRetry');
  if (save) save.hidden = true;
  if (editBtn) editBtn.hidden = true;
  if (retry) retry.textContent = node.status === 'WAITING_REVIEW'
    ? '按备注退回修改' : '按备注重试';
}

function previewToggleEdit() {
  if (codePreview.nodePreview) return;
  const edit = $('#stepCodeEdit');
  const save = $('#btnStepSave');
  const editBtn = $('#btnStepEdit');
  if (!edit || !save) return;
  edit.hidden = !edit.hidden;
  save.hidden = edit.hidden;
  if (editBtn) editBtn.hidden = !edit.hidden;
  if (!edit.hidden) edit.focus();
}

async function previewNodeFeedback() {
  const msg = $('#stepCodeMsg');
  const feedback = ($('#stepFeedback') && $('#stepFeedback').value || '').trim();
  const id = codePreview.nodeId;
  if (!id) return;
  if (!feedback) {
    if (msg) msg.textContent = '先写一句要改什么，再提交。';
    return;
  }
  const node = (app.nodeById || {})[id] || {};
  const isReview = node.status === 'WAITING_REVIEW';
  if (msg) msg.textContent = isReview ? '正在按备注退回修改…' : '正在按备注重跑…';
  try {
    const result = isReview
      ? await api('/api/nodes/' + encodeURIComponent(id) + '/review_return', {
          target: id, reason: feedback
        })
      : await api('/api/nodes/' + encodeURIComponent(id) + '/retry', {
          feedback: feedback
        });
    if (!result || result.ok === false) {
      if (msg) msg.textContent = (result && result.message) || '提交失败';
      return;
    }
    const dialog = $('#stepCodeDialog');
    if (dialog && dialog.open) dialog.close();
    toast(isReview ? '已按备注退回编码节点重写' : '已按备注重跑编码节点');
    await refresh();
  } catch (error) {
    if (msg) msg.textContent = '请求失败：' + (error && error.message ? error.message : '网络错误');
  }
}

async function previewRetryStep() {
  if (codePreview.nodePreview) return previewNodeFeedback();
  const msg = $('#stepCodeMsg');
  const feedback = ($('#stepFeedback') && $('#stepFeedback').value || '').trim();
  if (!codePreview.nodeId) return;
  if (!feedback) {
    if (msg) msg.textContent = '先写一句要改什么，再重试。';
    return;
  }
  if (msg) msg.textContent = '正在按反馈重写这一步…';
  try {
    const result = await api('/api/nodes/' + encodeURIComponent(codePreview.nodeId) + '/steps/retry', {
      step_index: codePreview.stepIndex, feedback: feedback
    });
    if (!result.ok) {
      if (msg) msg.textContent = result.message || '重试失败';
      return;
    }
    await openStepCode(codePreview.taskId, codePreview.stepIndex, false, '');
    if ($('#stepCodeMsg')) $('#stepCodeMsg').textContent = '已按反馈重写。';
  } catch (error) {
    if (msg) msg.textContent = '请求失败：' + (error && error.message ? error.message : '网络错误');
  }
}

async function previewSaveStep() {
  if (codePreview.nodePreview) return;
  const msg = $('#stepCodeMsg');
  const edit = $('#stepCodeEdit');
  if (!codePreview.nodeId || !edit) return;
  if (msg) msg.textContent = '正在保存…';
  try {
    const result = await api('/api/nodes/' + encodeURIComponent(codePreview.nodeId) + '/steps/save', {
      step_index: codePreview.stepIndex, code: edit.value
    });
    if (!result.ok) {
      if (msg) msg.textContent = result.message || '保存失败';
      return;
    }
    await openStepCode(codePreview.taskId, codePreview.stepIndex, false, '');
    if ($('#stepCodeMsg')) $('#stepCodeMsg').textContent = '已保存修改。';
  } catch (error) {
    if (msg) msg.textContent = '请求失败：' + (error && error.message ? error.message : '网络错误');
  }
}

function renderEdgeDetail(pane) {
  const [src, dst] = String(app.selEdge || '').split('>');
  const inEdit = isEditable();
  pane.innerHTML = `
    <div class="detail-head">
      <div class="dh-name">连线 ${esc(src)} → ${esc(dst)}</div>
      <div class="dh-sub"><span>依赖关系：${esc(dst)} 依赖 ${esc(src)}</span></div>
    </div>
    ${inEdit ? `<div class="insp"><button class="btn danger insp-danger" onclick="deleteSelection()">删除该连线</button>
      <div class="insp-hint">删除连线会同时移除 ${esc(dst)} 对 ${esc(src)} 的依赖。</div></div>`
      : '<div class="empty" style="padding:14px">只读视图：进入编辑态后可删除连线。</div>'}`;
}

/* -------------------------------------------------------------- timeline */
function appendEvents(events) {
  const tl = $('#timeline');
  events.forEach(e => {
    if (e.seq <= app.renderedSeq) return;
    app.renderedSeq = e.seq;
    const div = document.createElement('div');
    div.className = 'ev';
    div.dataset.type = e.type;
    const known = e.node_id && (app.nodeById[e.node_id]
      || ((app.def && app.def.nodes) || []).some(n => n.id === e.node_id));
    if (known) {
      div.classList.add('ev-link');
      div.tabIndex = 0;
      div.title = `点击定位到节点 ${e.node_id}`;
    } else {
      div.classList.add('ev-run');
      div.title = '运行级事件，不对应具体节点';
    }
    div.innerHTML = `<div class="t">${fmtClock(e.ts)}</div><div class="d"></div>
      <div class="m">${e.node_id ? `<b>${esc(e.node_id)}</b> ` : ''}${esc(e.message)}${
        known ? '<span class="ev-go">定位 →</span>' : ''}</div>`;
    if (known) {
      const goto = () => focusNodeById(e.node_id);
      div.addEventListener('click', goto);
      div.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); goto(); }
      });
    }
    tl.insertBefore(div, tl.firstChild);
  });
  while (tl.children.length > 260) tl.removeChild(tl.lastChild);
}

function focusNodeById(id) {
  if (!app.nodeById[id] && !((app.def && app.def.nodes) || []).some(n => n.id === id)) {
    toast('事件对应的节点不在当前画布：' + id, true);
    return;
  }
  selectNode(id);
  const pos = app.pos && app.pos[id];
  if (pos) {
    app.vb.x = pos.x + NW / 2 - app.vb.w / 2;
    app.vb.y = pos.y + NH / 2 - app.vb.h / 2;
    applyVB();
  }
}

/* ----------------------------------------------------------------- state */
function diagNodeSignature(nodes) {
  return (nodes || []).map(n => {
    const report = n.test_report || {};
    return [n.id, n.status, n.retry_unchanged || 0, n.rollback_count || 0,
      report.run_id || '', report.node_id || '', report.attempt || '',
      (n.uncovered_acceptance || []).length, (n.attempts || []).length,
      n.error_code || '', ((n.diagnosis || {}).title) || ''].join('~');
  }).join('|');
}

function applySnapshot(s) {
  if (app.frozen) return;          // 历史回看期间不被实时状态覆盖
  if (app.preview) {               // 预览期间画布是人造的，不接受实时快照改图
    app.run = Object.assign({}, app.run, (s && s.run) || {});
    markRunClock();
    renderTopbar();
    return;
  }
  app.roles = s.roles || {};
  if (s.settings) { app.settings = s.settings; renderModeChip(); }
  if (s.workflow) { app.wf = s.workflow; app.runWorkflow = s.workflow; }

  app.run = s.run || {};
  markRunClock();
  app.runId = app.run.run_id || app.runId;
  renderModeChip();
  renderFileBadge();
  app.nodes = s.nodes || [];
  app.edges = s.edges || [];
  app.nodeById = {};
  app.nodes.forEach(n => app.nodeById[n.id] = n);

  // 快照即全量：时间线以快照为准重建（兼容「重置后事件序号归零」）
  app.events = s.events || [];
  app.lastSeq = app.events.length ? app.events[app.events.length - 1].seq : 0;
  app.renderedSeq = 0;
  $('#timeline').innerHTML = '';
  appendEvents(app.events);

  render();
  loadRunDiagnosis(true);
}

function applyPatch(p) {
  if (app.frozen) return;
  if (app.preview) {               // 预览期间只同步顶栏时钟，不重绘画布
    if (p.run) app.run = Object.assign({}, app.run, p.run);
    markRunClock();
    if (p.version != null) app.version = p.version;
    renderTopbar();
    return;
  }
  if (p.version != null && app.version === p.version) return;
  app.version = p.version;

  const prevStatus = app.run.status;
  const prevRunId = app.runId;
  const prevNodeSig = diagNodeSignature(app.nodes);
  // 新的一次运行（run_id 变化）→ 清空时间线，避免旧序号屏蔽新事件
  if (p.run && p.run.run_id && p.run.run_id !== app.runId) {
    app.runId = p.run.run_id;
    app.lastSeq = 0;
    app.renderedSeq = 0;
    app.events = [];
    $('#timeline').innerHTML = '';
    app.selected = null;
  }

  app.run = Object.assign({}, app.run, p.run || {});
  markRunClock();
  renderModeChip();
  renderFileBadge();
  if (p.nodes) {
    app.nodes = p.nodes;
    app.nodeById = {};
    app.nodes.forEach(n => app.nodeById[n.id] = n);
  }
  if (p.edges) app.edges = p.edges;
  if (p.events && p.events.length) {
    app.lastSeq = Math.max(app.lastSeq, p.events[p.events.length - 1].seq);
    appendEvents(p.events);
  }

  // 运行开始/结束时，画布要切换定义（运行版本 ↔ 草稿）
  if (prevStatus === 'IDLE' && app.run.status !== 'IDLE') { refresh(); return; }
  if (prevStatus !== 'IDLE' && app.run.status === 'IDLE') { refresh(); return; }
  render();
  const nodeDiagChanged = !!p.nodes && prevNodeSig !== diagNodeSignature(app.nodes);
  if (prevStatus !== app.run.status || prevRunId !== app.runId || nodeDiagChanged) {
    loadRunDiagnosis(true);
  }
}

async function refresh() {
  try {
    const s = await getJSON('/api/state');
    applySnapshot(s);
  } catch (e) { /* ignore */ }
}

async function loadEditor() {
  try {
    const e = await getJSON('/api/editor');
    if (e && e.ok) { app.editor = e; app.defKey = ''; }
  } catch (err) { /* 兼容旧服务端 */ }
}

/* 流程模板：后端 templates/*.json 的索引，决定规格后续编排的阶段与能力域。 */
async function loadTemplates() {
  const specSel = $('#selSpecTemplate');
  try {
    const r = await getJSON('/api/templates');
    const list = r.templates || [];
    app.templates = list;
    const opts = list.map(t =>
      `<option value="${esc(t.id)}" title="${esc(t.description || '')}">${esc(t.name)} · ${t.stages} 阶段</option>`
    ).join('');
    if (specSel) { specSel.innerHTML = opts; specSel.hidden = !list.length; }
  } catch (e) {
    if (specSel) specSel.hidden = true;
  }
  syncSpecTemplate();
}

/* 规格面板的模板选择：默认跟草稿一致，但用户一旦显式选过就尊重他的选择 */
function syncSpecTemplate() {
  const sel = $('#selSpecTemplate');
  if (!sel) return;
  const def = app.editor && app.editor.draft && app.editor.draft.definition;
  const fromDraft = (def && def.template) || 'default';
  if (!app.specTemplate) app.specTemplate = fromDraft;
  if ((app.templates || []).some(t => t.id === app.specTemplate) && sel.value !== app.specTemplate) {
    sel.value = app.specTemplate;
  }
  renderSpecTplDesc();
}

/* 模板说明直接摊在面板里：光看名字分不清"标准 SE"和"企业合规"差在哪 */
function renderSpecTplDesc() {
  const box = $('#specTplDesc');
  if (!box) return;
  const sel = $('#selSpecTemplate');
  const id = (sel && sel.value) || app.specTemplate || 'default';
  const meta = (app.templates || []).find(t => t.id === id);
  box.textContent = meta
    ? `${meta.name} · ${meta.stages} 阶段 · 并行上限 ${meta.concurrency_limit || '—'}：${meta.description || ''}`
    : '';
}

/* 换模板：预览中就直接按新模板重画，别让人对着上一个模板的图做判断 */
async function changeSpecTemplate(value) {
  app.specTemplate = value || 'default';
  renderSpecTplDesc();
  if (app.preview) {
    if (app.specId) await previewSpec();
  }
}

/* ------------------------------------------------------------ 编辑操作 */
function markDirty() {
  app.dirty = true;
  $('#wfDirty').hidden = false;
  $('#btnSave').disabled = !isEditable();
  renderWfBar();
}

function toWorld(evt) {
  const svg = $('#canvas'), r = svg.getBoundingClientRect();
  return {
    x: app.vb.x + (evt.clientX - r.left) / r.width * app.vb.w,
    y: app.vb.y + (evt.clientY - r.top) / r.height * app.vb.h
  };
}

function onNodePointerDown(ev, id) {
  if (!isEditable() || ev.button !== 0) return;
  const svg = $('#canvas');
  // 指针会被画布捕获，随后的 click 可能改派到 SVG，所以选中必须在这里就完成
  app.pressNode = true;
  selectNode(id);
  if (ev.target.classList && ev.target.classList.contains('port')) {
    ev.preventDefault();
    startLink(ev, id);
    return;
  }
  ev.preventDefault();
  const p = app.pos[id] || { x: 0, y: 0 };
  const w = toWorld(ev);
  app.nodeDrag = { id, dx: w.x - p.x, dy: w.y - p.y, moved: false };
  try { svg.setPointerCapture(ev.pointerId); } catch (e) {}
}

function startLink(ev, fromId) {
  const svg = $('#canvas');
  const p = app.pos[fromId] || { x: 0, y: 0 };
  const w = toWorld(ev);
  const path = el('path', { class: 'edge-linking', d: '' }, $('#edgeLayer'));
  app.link = { from: fromId, x1: p.x + NW / 2, y1: p.y + NH, x2: w.x, y2: w.y, path };
  updateLinkPath();
  try { svg.setPointerCapture(ev.pointerId); } catch (e) {}
}

function updateLinkPath() {
  const l = app.link; if (!l) return;
  const dy = Math.max(24, Math.abs(l.y2 - l.y1) * 0.4);
  l.path.setAttribute('d', `M ${l.x1} ${l.y1} C ${l.x1} ${l.y1 + dy}, ${l.x2} ${l.y2 - dy}, ${l.x2} ${l.y2 - 4}`);
}

function onPointerMove(ev) {
  if (app.nodeDrag) {
    const w = toWorld(ev);
    const id = app.nodeDrag.id;
    const x = w.x - app.nodeDrag.dx, y = w.y - app.nodeDrag.dy;
    app.nodeDrag.moved = true;
    app.pos[id] = { x, y };
    const g = app.nodeEls[id];
    if (g) g.setAttribute('transform', `translate(${x},${y})`);
    repaintEdgesFor(id);
    return true;
  }
  if (app.link) {
    const w = toWorld(ev);
    app.link.x2 = w.x; app.link.y2 = w.y;
    updateLinkPath();
    return true;
  }
  return false;
}

function repaintEdgesFor(id) {
  canvasEdges().forEach(e => {
    if (e.source !== id && e.target !== id) return;
    const rec = app.edgeEls[e.source + '>' + e.target];
    if (!rec) return;
    const s = app.pos[e.source], t = app.pos[e.target];
    if (!s || !t) return;
    const rects = Object.keys(app.pos || {}).map(id => ({ x: app.pos[id].x, y: app.pos[id].y }));
    const d = edgePath(s, t, (app.edgeSlots && app.edgeSlots[e.source + '>' + e.target]) || 0, rects);
    rec.path.setAttribute('d', d);
    rec.hit.setAttribute('d', d);
    if (rec.label) {
      rec.label.setAttribute('x', (s.x + t.x) / 2 + NW / 2);
      rec.label.setAttribute('y', (s.y + t.y) / 2 + NH / 2 + 2);
    }
  });
}

function onPointerUp(ev) {
  if (app.nodeDrag) {
    const id = app.nodeDrag.id;
    const moved = app.nodeDrag.moved;
    const g = app.nodeEls[id];
    if (g) g.classList.remove('dragging');
    if (moved) {
      const n = app.def.nodes.find(x => x.id === id);
      if (n) n.pos = { x: Math.round(app.pos[id].x), y: Math.round(app.pos[id].y) };
      drawPhaseGroups(app.def, app.pos);
      app.defKey = defKey(app.def);
      markDirty();
    }
    app.nodeDrag = null;
  }
  if (app.link) {
    const from = app.link.from;
    app.link.path.remove();
    app.link = null;
    let targetId = null;
    const hitEl = document.elementFromPoint(ev.clientX, ev.clientY);
    const g = hitEl && hitEl.closest ? hitEl.closest('.node') : null;
    if (g) targetId = g.getAttribute('data-id');
    if (targetId) connectNodes(from, targetId);
  }
}

function reachable(start, goal) {
  const seen = new Set(), q = [start];
  while (q.length) {
    const cur = q.shift();
    if (cur === goal) return true;
    if (seen.has(cur)) continue;
    seen.add(cur);
    app.def.edges.filter(e => e.source === cur).forEach(e => q.push(e.target));
  }
  return false;
}

function connectNodes(src, dst) {
  if (!src || !dst) return;
  if (isGroupNode(src) || isGroupNode(dst)) { toast('分组节点不能直接连线，先点开分组', true); return; }
  if (src === dst) { toast('不能连到自己', true); return; }
  if (app.def.edges.some(e => e.source === src && e.target === dst)) {
    toast('这条连线已存在', true); return;
  }
  if (reachable(dst, src)) { toast('该连线会形成环依赖，已阻止', true); return; }
  app.def.edges.push({ source: src, target: dst });
  const t = app.def.nodes.find(n => n.id === dst);
  if (t) { t.deps = t.deps || []; if (!t.deps.includes(src)) t.deps.push(src); }
  syncTaskDependencies();
  app.defKey = '';
  markDirty();
  render();
  toast(`${src} → ${dst} 已连接`);
}

function deleteSelection() {
  if (!isEditable() || !app.def) return;
  if (app.selEdge) {
    const [src, dst] = app.selEdge.split('>');
    app.def.edges = app.def.edges.filter(e => !(e.source === src && e.target === dst));
    const t = app.def.nodes.find(n => n.id === dst);
    if (t && t.deps) t.deps = t.deps.filter(d => d !== src);
    syncTaskDependencies();
    app.selEdge = null;
    toast(`已删除连线 ${src} → ${dst}`);
  } else if (app.selected) {
    const id = app.selected;
    const node = app.def.nodes.find(n => n.id === id);
    if (node && node.type === 'start' && app.def.nodes.filter(n => n.type === 'start').length <= 1) {
      toast('起点节点不能删除', true); return;
    }
    removeTaskForNode(node);
    app.def.nodes = app.def.nodes.filter(n => n.id !== id);
    app.def.edges = app.def.edges.filter(e => e.source !== id && e.target !== id);
    app.def.nodes.forEach(n => { if (n.deps) n.deps = n.deps.filter(d => d !== id); });
    syncTaskDependencies();
    app.selected = null;
    app.nodeById = {};
    toast(`已删除节点 ${id}`);
  } else {
    return;
  }
  app.defKey = '';
  markDirty();
  render();
}

function addNode(kind, role) {
  if (!isEditable() || !app.def) return;
  let k = 1;
  const ids = new Set(app.def.nodes.map(n => n.id));
  while (ids.has('N' + k)) k++;
  const id = 'N' + k;
  const tpl = {
    agent: { name: '新任务', role: role || 'coder', max_retries: 2, out_schema: 'default-v1' },
    condition: { name: '条件判定', role: 'qa', max_retries: 0, expression: 'qa_score >= 80' },
    approval: { name: '人工审批', role: 'human', max_retries: 0 },
    start: { name: '入口', role: 'system', max_retries: 0 },
    end: { name: '结束', role: 'system', max_retries: 0 }
  }[kind] || { name: '新节点', role: 'coder', max_retries: 0 };
  const cx = app.vb.x + app.vb.w / 2 - NW / 2;
  const cy = app.vb.y + app.vb.h / 2 - NH / 2;
  app.def.nodes.push(Object.assign({
    id, type: kind, deps: [], pos: { x: Math.round(cx), y: Math.round(cy) }
  }, tpl));
  app.defKey = '';
  markDirty();
  app.selected = id;
  render();
  toast(`已添加${tpl.name}（${id}），请连线并保存草稿`);
}

function editNode(id, field, val) {
  const n = app.def && app.def.nodes.find(x => x.id === id);
  if (!n) return;
  if (field === 'return_to') {
    const target = String(val || '').trim();
    if (target) n.return_to = target; else delete n.return_to;
  } else {
    n[field] = val;
  }
  if (n.task_id && app.def.tasks) {
    const t = app.def.tasks.find(x => x.id === n.task_id);
    if (t) {
      if (field === 'name') {
        const m = String(val).match(/^T\d+\s+(.+)$/);
        t.title = m ? m[1] : String(val);
      }
      if (field === 'role') {
        t.role = ({ architect: '架构师', coder: '后端', qa: '测试' })[val] || t.role;
        t.out_schema = ({ architect: 'design-v1', coder: 'code-result-v1', qa: 'test-v1' })[val]
          || t.out_schema;
        n.out_schema = t.out_schema;
      }
    }
  }
  const g = app.nodeEls[id];
  if (g) {
    if (field === 'name') g.__name.textContent = truncate(val, 13);
    if (field === 'role') {
      g.querySelector('.role-bar').setAttribute('fill', roleColor(val));
      g.__meta.textContent = id + ' · ' + roleLabel(val);
    }
  }
  if (field === 'type') { renderDetail(true); }
  app.defKey = defKey(app.def);
  markDirty();
}

/* ------------------------------------------------------------ 版本操作 */
function setMode(on) {
  app.nodeEdit = null;
  if (on) {
    if (app.run.status !== 'IDLE') { toast('运行中不可编辑，请先重置', true); $('#tglEdit').checked = false; return; }
    if (app.viewVersion !== 'draft') {
      toast('已发布版本不可编辑，请先切回草稿', true);
      $('#tglEdit').checked = false; return;
    }
    const def = app.editor && app.editor.draft && app.editor.draft.definition;
    if (!def) { toast('编辑器未就绪', true); return; }
    // 冻结当前自动布局，之后按手工坐标渲染
    const { pos } = computeLayout(def);
    def.nodes.forEach(n => { if (!n.pos) n.pos = { x: Math.round(pos[n.id].x), y: Math.round(pos[n.id].y) }; });
    app.mode = 'edit';
    app.defKey = '';
    app.needFit = true;
  } else {
    app.mode = 'view';
  }
  render();
  setFoot(app.mode === 'edit'
    ? '编辑态：拖拽移动、圆点连线、Delete 删除，改完点「保存草稿」'
    : '只读视图：勾选「编辑画布」可修改草稿');
}

async function doSave() {
  if (!app.editor || !app.def) return;
  app.errors = [];
  const r = await api(`/api/workflows/${app.editor.workflow_id}`,
                      { definition: app.def, name: app.editor.name }, 'PUT');
  if (r.ok) {
    app.dirty = false;
    await loadEditor();
    app.errors = [];
    toast('草稿已保存（基于 ' + app.editor.draft.base_version + '）');
  } else {
    app.errors = r.errors || [];
    const first = app.errors[0];
    toast(first ? `校验未通过：${first.msg}` : (r.message || '保存失败'), true);
  }
  render();
}

async function doPublish() {
  if (!app.editor || !app.def) return;
  app.errors = [];
  const r = await api(`/api/workflows/${app.editor.workflow_id}/publish`,
                      { note: '画布编辑发布' });
  if (r.ok) {
    app.dirty = false;
    app.versionDefs = {};
    await loadEditor();
    app.viewVersion = 'draft';
    app.defKey = '';
    toast('已发布 ' + r.version + '，后续运行可指定该版本');
    await refresh();
  } else {
    app.errors = r.errors || [];
    const first = app.errors[0];
    toast(first ? `发布前校验失败：${first.msg}` : (r.message || '发布失败'), true);
  }
  render();
}

async function switchVersion(label) {
  if (label === app.viewVersion) return;
  if (app.dirty && !confirm('草稿有未保存修改，切换后将丢失，继续？')) {
    $('#selVersion').value = app.viewVersion;
    return;
  }
  if (label === 'draft') {
    await loadEditor();
    app.viewVersion = 'draft';
    app.mode = app.mode;           // 保持编辑态开关
    app.defKey = '';
    app.needFit = true;
    render();
    return;
  }
  let def = app.versionDefs[label];
  if (!def && app.editor) {
    const wf = await getJSON('/api/workflows/' + app.editor.workflow_id);
    ((wf.workflow || {}).versions || []).forEach(v => app.versionDefs[v.version] = v.definition);
    def = app.versionDefs[label];
  }
  if (!def) { toast('版本加载失败', true); return; }
  app.viewVersion = label;
  app.mode = 'view';              // 已发布版本只读
  app.selected = null;
  app.selEdge = null;
  app.defKey = '';
  app.needFit = true;
  render();
  setFoot('只读预览：已发布版本 ' + label);
}

/* -------------------------------------------------------------- controls */
async function doStart() {
  const demo = $('#tglDemo').checked;
  if (app.dirty) { toast('草稿有未保存修改，请先保存再运行', true); return; }
  const payload = {
    speed: parseFloat($('#selSpeed').value),
    demo: demo,
    qa_mode: demo ? 'auto' : 'pass',
    review_policy: ($('#tglReview') && $('#tglReview').checked) ? 'per_feature' : 'off',
    // 评审关口：开着就由 AI 先评审，出结论再交人工
    ai_review: ($('#tglAIReview') && $('#tglAIReview').checked) ? 'on' : 'off'
  };
  let r;
  if (app.viewVersion !== 'draft' && app.editor) {
    r = await api(`/api/workflows/${app.editor.workflow_id}/runs`,
                  Object.assign({ version: app.viewVersion }, payload));
  } else {
    r = await api('/api/run/start', payload);
  }
  if (r.ok === false) {
    if (r.errors && r.errors[0]) toast('定义校验未通过：' + r.errors[0].msg, true);
    else if (r.message) toast(r.message, true);
    return;
  }
  app.selected = null;
  app.selEdge = null;
  app.mode = 'view';
  setFoot('运行已启动：' + (demo ? '演示模式（首次失败 + 评审不通过）' : '顺利模式（全部通过）'));
  await refresh();
}
async function doPauseResume() {
  const s = app.run.status;
  if (s === 'RUNNING') { await api('/api/run/pause'); setFoot('已暂停：停止派发新任务，在途任务继续收敛'); }
  else if (s === 'PAUSED' || s === 'RECONCILING') { await doResume(); }
}
async function doResume() {
  const r = await api('/api/run/resume');
  if (r && r.ok === false) toast(r.message || '暂不能恢复', true);
  else { setFoot('运行已恢复'); refresh(); }
}
async function doReset() {
  await api('/api/run/reset');
  app.selected = null; app.selEdge = null;
  app.needFit = true;
  await refresh();
  setFoot('已重置为未启动状态');
}
async function doApprove(id, decision) {
  const box = $('#apComment');
  const comment = String((box ? box.value : app.apComment) || '').trim();
  app.apComment = '';           // 提交后清空，避免带到下一个审批节点
  const r = await api(`/api/nodes/${id}/approval`, { decision, comment });
  if (r && r.ok === false) toast(r.message || '审核未执行', true);
  else { toast(r && r.message && r.message !== 'ok'
    ? r.message
    : (decision === 'approve' ? '审核通过，流程继续' : '已退回修改')); refresh(); }
}
async function doTestReview(id, decision) {
  const box = document.getElementById('testReviewComment');
  const comment = String((box ? box.value : '') || '').trim();
  if (decision === 'reject' && !comment) {
    toast('带反馈重试必须填写反馈', true);
    return;
  }
  const r = await api(`/api/nodes/${id}/test-review`, { decision, comment });
  if (r && r.ok === false) {
    toast(r.message || '测试审查未执行', true);
    return;
  }
  toast(decision === 'approve' ? '测试代码已放行，开始执行' : '已退回重写测试代码');
  refresh();
}
async function doRetry(id) {
  const box = $('#retryNote');
  const feedback = String((box ? box.value : app.retryNote) || '').trim();
  const r = await api(`/api/nodes/${id}/retry`, { feedback });
  if (r && r.ok === false) toast(r.message || '节点不能重试', true);
  else {
    app.retryNote = '';
    toast(feedback ? '已带着你的要求重新执行' : '已带着失败现场重新执行');
    await refresh();
  }
}
async function doRollback(id) {
  const box = $('#retryNote');
  const feedback = String((box ? box.value : app.retryNote) || '').trim()
    || '回到编码环节重试';
  const r = await api(`/api/nodes/${id}/retry`, { feedback, rollback: true });
  if (r && r.ok === false) toast(r.message || '节点不能回退', true);
  else {
    app.retryNote = '';
    toast('已回退到编码环节重新执行');
    await refresh();
  }
}

async function doDiagnosisFix(btn) {
  const id = String(btn.dataset.nodeId || '');
  if (!id) return;
  const rollback = btn.dataset.rollback === '1';
  const feedback = String(btn.dataset.feedback || '').trim()
    || (rollback ? '回到编码环节重试' : '带失败现场重新执行');
  if (rollback && !window.confirm('确认回退到编码环节重新执行？')) return;
  btn.disabled = true;
  try {
    const r = await api(`/api/nodes/${encodeURIComponent(id)}/retry`, { feedback, rollback });
    if (r && r.ok === false) {
      toast(r.message || (rollback ? '节点不能回退' : '节点不能重试'), true);
      return;
    }
    toast(rollback ? '已回退到编码环节重新执行' : '已带着失败现场重新执行');
    await refresh();
  } catch (e) {
    toast('操作失败：' + (e && e.message ? e.message : e), true);
  } finally {
    btn.disabled = false;
  }
}

function doSkip(id) { api(`/api/nodes/${id}/skip`); }

function pendingReviewNodes() {
  return (app.nodes || []).filter(n => n.status === 'WAITING_REVIEW'
    && !(n.kind === 'verification' && n.test_phase === 'review'));
}

function updateReviewBadge() {
  const btn = $('#btnPending');
  if (!btn) return;
  const list = pendingReviewNodes();
  app.pendingReviews = list.map(n => n.id);
  btn.hidden = !list.length;
  btn.textContent = '待审 ' + list.length;
  btn.title = list.map(n => n.name || n.id).join('、');
}

async function doBatchApprove() {
  const ids = (app.pendingReviews || []).slice();
  if (!ids.length) return;
  if (!confirm('一次通过 ' + ids.length + ' 个待审功能？通过后它们会转为成功，下游继续执行。')) return;
  const r = await api('/api/reviews/batch', { node_ids: ids, action: 'approve' });
  if (!r) return;
  const done = (r.done || []).length;
  const failed = (r.failed || []).length;
  toast(failed ? ('通过 ' + done + ' 个，' + failed + ' 个未通过') : ('已通过 ' + done + ' 个功能'), !!failed);
  refresh();
}

async function doReviewApprove(id) {
  const box = $('#rvComment');
  const comment = String((box ? box.value : app.rvComment) || '').trim();
  app.rvComment = '';
  const r = await api(`/api/nodes/${id}/review_approve`, { comment });
  if (r && r.ok === false) toast(r.message || '审核未执行', true);
  else { toast('审核通过，下游继续'); refresh(); }
}

async function doReviewReturn(id) {
  const box = $('#rvComment');
  const reason = String((box ? box.value : app.rvComment) || '').trim();
  const n = app.nodeById[id] || {};
  const rv = isReviewNode(n);
  // 评审节点可以留空：服务端会把 AI 结论摘要写进退回意见
  if (!reason && !rv) { toast('退回请写清原因，方便返工时对照', true); return; }
  app.rvComment = '';
  // 评审节点不传目标：退回被评审的实现节点（拿同一份评审再跑一遍没有意义）
  const r = await api(`/api/nodes/${id}/review_return`, { target: rv ? '' : id, reason });
  if (r && r.ok === false) toast(r.message || '退回未执行', true);
  else {
    toast(rv ? '已退回：回到被评审的实现节点重写，评审结论已带进意见'
              : '已退回，本节点与全部下游重新排队');
    refresh();
  }
}

async function loadReviewEvidence(id) {
  const box = $('#reviewEvidence');
  if (!box) return;
  let data = null;
  try { data = await api('/api/reviews/evidence', { node_id: id }); } catch (e) { data = null; }
  const ev = data && data.evidence;
  const holder = $('#reviewEvidence');
  if (!holder) return;
  if (!ev) { holder.innerHTML = '<span class="muted">证据加载失败</span>'; return; }
  const files = (ev.files || []).map(f => {
    if (f.pending) {
      return `<details class="rv-file"><summary class="mono">${esc(f.path)} <span class="muted">· 待生成</span></summary>`
        + `<div class="muted">${esc(f.note || '代码还没生成')}</div></details>`;
    }
    const meta = `· ${f.lines} 行 / ${f.bytes} B` + (f.stale ? ' · 旧一轮' : '');
    const body = f.diff ? esc(f.diff) : esc(f.preview || '');
    const label = f.diff ? '本轮 diff' : '文件全文';
    return `<details class="rv-file"><summary class="mono">${esc(f.path)} <span class="muted">${meta} · ${label}</span></summary>`
      + (body ? `<pre class="rv-code">${body}</pre>` : '<div class="muted">（空文件）</div>')
      + (f.stale && f.note ? `<div class="muted">${esc(f.note)}</div>` : '')
      + '</details>';
  }).join('') || '<div class="muted">该任务没有登记文件</div>';
  // 评审节点：AI 审的是上游的代码，这里直接把被评审的文件全文给出来
  const reviewedFiles = (ev.reviewed_files || []).map(f => {
    const meta = `· ${f.lines || 0} 行 / ${f.bytes || 0} B` + (f.node_name ? ' · ' + esc(f.node_name) : '');
    return `<details class="rv-file"><summary class="mono">${esc(f.path)} <span class="muted">${meta} · 被评审代码</span></summary>`
      + (f.preview ? `<pre class="rv-code">${esc(f.preview)}</pre>`
                   : '<div class="muted">读不到内容（可能已被后续运行覆盖）</div>')
      + '</details>';
  }).join('');
  const pf = ev.prefetch || null;
  const pfLine = pf && pf.total
    ? `<span class="muted">· 后台预生成 ${pf.done || 0}/${pf.total}${pf.state === 'done' ? '（已完成）' : ''}</span>` : '';
  const acc = (ev.acceptance || []).map(a => `<li>${a.status === 'pass' ? '✓' : a.status === 'fail' ? '✗' : '·'} ${esc(a.text)}${
    a.evidence ? `<div class="muted">${esc(a.evidence)}</div>` : ''}</li>`).join('')
    || '<li class="muted">没有验收条款</li>';
  holder.innerHTML = `
    ${reviewedFiles ? `<div class="rv-title">被评审的代码（${(ev.reviewed_files || []).length}）· 点开看全文</div>
      <div class="rv-files">${reviewedFiles}</div>` : ''}
    <div class="rv-title">${reviewedFiles ? '本节点变更文件' : '变更文件'}（${(ev.files || []).length}）· 点开看代码与 diff
      <button class="btn ghost small" onclick="loadReviewEvidence('${esc(id)}')">刷新证据</button> ${pfLine}</div>
    <div class="rv-files">${files}</div>
    <div class="rv-title">验收对照</div>
    <ul class="rv-list">${acc}</ul>
    <div class="rv-title">测试痕迹</div>
    <ul class="rv-list">${(ev.tests || []).map(t => `<li>${esc(t)}</li>`).join('') || '<li class="muted">本次没有测试输出</li>'}</ul>
    <div class="rv-note mono">产物哈希 ${esc(ev.artifact_hash || '—')} · ${esc(ev.diff_note || '')}</div>`;
}
async function doConfirm(id) {
  const r = await api(`/api/nodes/${id}/confirm`);
  if (r && r.ok === false) toast(r.message || '核对未执行', true);
  else { toast('已确认该节点成功（未重复执行）'); refresh(); }
}

async function doValidate() {
  if (!app.def) return;
  const r = await api('/api/validate', { workflow: app.def });
  const st = r.stats || {};
  // 负例：让首尾成环，验证环检测（图里没有终点节点时跳过负例）
  let negMsg = '';
  const tail = app.def.nodes.find(n => n.type === 'end');
  const head = app.def.nodes.find(n => n.type === 'start') || app.def.nodes[0];
  if (tail && head) {
    const bad = JSON.parse(JSON.stringify(app.def));
    bad.nodes.find(n => n.id === head.id).deps.push(tail.id);
    bad.edges.push({ source: tail.id, target: head.id });
    const rb = await api('/api/validate', { workflow: bad });
    const negErr = rb.errors[0] || {};
    negMsg = '　｜　负例（尾→头成环）已拦截：' +
      (negErr.code ? negErr.code + ' ' : '') + (negErr.msg || '检测到环依赖');
  }
  const msg = r.valid
    ? `校验通过：${st.nodes} 节点 / ${st.edges} 边 / 关键路径 ${(st.critical_path || []).length} 层` + negMsg
    : '校验未通过：' + (r.errors[0] || {}).msg;
  toast(msg, !r.valid);
  app.errors = r.valid ? [] : (r.errors || []);
  renderNodes();
}

/* ------------------------------------------------------------ pan / zoom */
function applyVB() {
  $('#canvas').setAttribute('viewBox', `${app.vb.x} ${app.vb.y} ${app.vb.w} ${app.vb.h}`);
}
function fit() {
  const svg = $('#canvas');
  const r = svg.getBoundingClientRect();
  if (!r.width) return;
  const pad = 26;
  const s = Math.min((r.width - pad * 2) / app.world.w, (r.height - pad * 2) / app.world.h, 1.15);
  const w = r.width / s, h = r.height / s;
  app.vb = { x: app.world.w / 2 - w / 2, y: app.world.h / 2 - h / 2, w, h };
  applyVB();
}
function zoom(factor) {
  const svg = $('#canvas'), r = svg.getBoundingClientRect();
  const cx = app.vb.x + app.vb.w / 2, cy = app.vb.y + app.vb.h / 2;
  const w = Math.max(320, Math.min(app.world.w * 2.4, app.vb.w * factor));
  const h = w * (r.height / r.width);
  app.vb = { x: cx - w / 2, y: cy - h / 2, w, h };
  applyVB();
}

function bindCanvas() {
  const svg = $('#canvas');
  svg.addEventListener('wheel', (e) => {
    e.preventDefault();
    const r = svg.getBoundingClientRect();
    const px = app.vb.x + (e.clientX - r.left) / r.width * app.vb.w;
    const py = app.vb.y + (e.clientY - r.top) / r.height * app.vb.h;
    const k = e.deltaY > 0 ? 1.1 : 1 / 1.1;
    const nw = Math.max(320, Math.min(app.world.w * 2.4, app.vb.w * k));
    const ratio = nw / app.vb.w;
    const nh = app.vb.h * ratio;
    app.vb = { x: px - (px - app.vb.x) * ratio, y: py - (py - app.vb.y) * ratio, w: nw, h: nh };
    applyVB();
  }, { passive: false });

  svg.addEventListener('pointerdown', (e) => {
    if (e.target.closest('.node')) return;
    if (app.nodeDrag || app.link) return;
    app.pressNode = false;                 // 空白处起手 → 允许随后的 click 取消选中
    app.drag = { x: e.clientX, y: e.clientY, vb: Object.assign({}, app.vb) };
    svg.classList.add('dragging');
    try { svg.setPointerCapture(e.pointerId); } catch (err) {}
  });
  svg.addEventListener('pointermove', (e) => {
    if (onPointerMove(e)) return;
    if (!app.drag) return;
    const r = svg.getBoundingClientRect();
    const dx = (e.clientX - app.drag.x) / r.width * app.vb.w;
    const dy = (e.clientY - app.drag.y) / r.height * app.vb.h;
    app.vb.x = app.drag.vb.x - dx;
    app.vb.y = app.drag.vb.y - dy;
    applyVB();
  });
  const end = (e) => {
    if (app.nodeDrag || app.link) { onPointerUp(e); return; }
    if (app.drag) app.moved = Math.hypot(e.clientX - app.drag.x, e.clientY - app.drag.y) > 4;
    app.drag = null;
    svg.classList.remove('dragging');
  };
  svg.addEventListener('pointerup', end);
  svg.addEventListener('pointercancel', end);
  svg.addEventListener('click', (e) => {
    // 节点上的点击可能被指针捕获改派到这里，不能当成"点空白"
    if (app.pressNode) { app.pressNode = false; return; }
    if (e.target.closest('.node') || e.target.closest('.edge-hit') || e.target.closest('.edge')) return;
    if (app.moved) { app.moved = false; return; }   // 平移后不取消选中
    app.selected = null; app.selEdge = null;
    renderNodes(); renderEdges(); renderDetail(true);
  });
}

/* ------------------------------------------------------------------ bind */
function bindUI() {
  $('#btnStart').onclick = doStart;
  $('#btnPause').onclick = doPauseResume;
  $('#btnReset').onclick = doReset;
  $('#btnValidate').onclick = doValidate;
  $('#btnSave').onclick = doSave;
  $('#btnPublish').onclick = doPublish;
  $('#tglEdit').onchange = (e) => setMode(e.target.checked);
  $('#selVersion').onchange = (e) => switchVersion(e.target.value);
  $('#specSel').onchange = (e) => openSpecById(e.target.value);
  const specTpl = $('#selSpecTemplate');
  if (specTpl) specTpl.onchange = (e) => changeSpecTemplate(e.target.value);
  $('#btnZoomIn').onclick = () => zoom(0.82);
  $('#btnZoomOut').onclick = () => zoom(1.22);
  $('#btnFit').onclick = fit;
  const compactBtn = $('#btnCompact');
  if (compactBtn) compactBtn.onclick = toggleCompact;
  $('#selSpeed').onchange = (e) => api('/api/config', { speed: parseFloat(e.target.value) });
  $('#tglDemo').onchange = (e) => api('/api/config', { demo: e.target.checked });
  $('#tglFail').onchange = (e) => api('/api/config', { fail_mode: e.target.checked ? 'persistent' : 'off' });

  $$('.pal').forEach(b => b.onclick = () => addNode(b.dataset.kind, b.dataset.role));

  $$('.tab').forEach(t => t.onclick = () => {
    $$('.tab').forEach(x => x.classList.toggle('active', x === t));
    const tab = t.dataset.tab;
    $('#paneDetail').hidden = tab !== 'detail';
    $('#paneTimeline').hidden = tab !== 'timeline';
    const files = $('#paneFiles');
    if (files) files.hidden = tab !== 'files';
    const diag = $('#paneDiagnosis');
    if (diag) diag.hidden = tab !== 'diagnosis';
    if (tab === 'files') loadRunFiles();
    if (tab === 'diagnosis') loadRunDiagnosis();
  });

  document.addEventListener('keydown', (e) => {
    const typing = /^(INPUT|SELECT|TEXTAREA)$/.test((e.target.tagName || ''));
    if (e.key === 'Escape') {
      closeGroupPanel();
      app.selected = null; app.selEdge = null;
      renderNodes(); renderEdges(); renderDetail(true);
      return;
    }
    if (typing) return;
    if ((e.key === 'Delete' || e.key === 'Backspace') && isEditable()) {
      e.preventDefault();
      deleteSelection();
    }
  });
  window.addEventListener('resize', () => { if (app.built) applyVB(); });
  // 兜底：任何未捕获的请求失败都给出明确提示，而不是静默失败
  window.addEventListener('unhandledrejection', (ev) => {
    const r = ev && ev.reason;
    showNetError('请求失败：' + ((r && r.message) || r || '未知错误'));
  });
}

/* --------------------------------------------------------- 设计规格（spec） */
function openSpec() {
  syncDiscussUI();
  syncRequirementsConversionButton();
  if (app.frozen) { toast('历史回看中，先点「返回当前」', true); return; }
  $('#specPanel').hidden = false;
  $('#histPanel').hidden = true;
  syncSpecTemplate();               // 模板选择器与说明先按当前草稿对好
  if (!app.specs.length) loadSpecs();
  else syncSpecContext();
}
function closeSpec() {
  // 关面板 = "直接退出预览"：画布必须回到之前那张图，不能把预览留在屏幕上
  cancelPreview({ silent: true });
  $('#specPanel').hidden = true;
}

/* 面板里的规格和画布上的草稿可能不是同一份：说清楚当前顶栏显示的是谁 */
function syncSpecContext() {
  const note = $('#specNote');
  if (!note) return;
  if (app.preview) {
    note.textContent = '预览中 · 画布上是「' + ((app.preview.spec && app.preview.spec.name) || '')
      + '」的分解结果，尚未保存';
    return;
  }
  const def = app.editor && app.editor.draft && app.editor.draft.definition;
  const draftSpec = (def && def.spec_id) || '';
  if (!app.specId) return;
  if (!draftSpec) {
    note.textContent = '画布上还不是规格编排出来的图；点「分解预览」可以先看这份规格的流程图';
  } else if (app.specId !== draftSpec) {
    const meta = (app.specs || []).find(s => s.id === draftSpec);
    note.textContent = '画布上仍是「' + truncate(meta ? meta.name : draftSpec, 20)
      + '」编排的图；点「分解预览」看这份规格生成的流程图';
  } else {
    note.textContent = '';
  }
}

/* 面板底部按钮随状态变化：预览中，「分解预览」变成「取消分解预览」 */
function syncSpecButtons() {
  const d = $('#btnSpecDecompose');
  if (!d) return;
  const busy = app.run.status && app.run.status !== 'IDLE';
  d.textContent = app.preview ? '取消分解预览' : '分解预览';
  d.classList.toggle('warn', !!app.preview);
  d.title = app.preview
    ? '退出预览，画布回到之前那张图'
    : '把规格拆成任务，并把生成的流程图直接画在画布上（不保存）';
  d.disabled = !app.preview && !app.specId;
  const p = $('#btnSpecPlan');
  if (p) {
    p.textContent = app.preview ? '就按这个编排' : '分解并编排';
    const spec = (app.specs || []).find(s => s.id === app.specId) || {};
    const reqStatus = spec.requirements_status || '';
    const needsReview = !!reqStatus && reqStatus !== 'frozen';
    const previewBlocked = !!(app.preview
      && (app.preview.contract_problems || []).length);
    p.disabled = busy || (!app.preview && !app.specId) || needsReview || previewBlocked;
    p.title = previewBlocked
      ? '契约校验未通过：先按冲突修订规格，再重新分解预览'
      : (needsReview
        ? '这份规格的需求还没冻结（当前 ' + (reqStatus === 'stale' ? '待重开' : '草稿')
          + '）：先冻结需求再编排'
        : (app.preview
          ? '把预览的这张图保存成草稿（可编辑、可发布）'
          : '按已保存的规格和当前模板生成 DAG 草稿'));
  }
  const s = $('#btnSpecSave');
  if (s) s.disabled = !!app.preview;
  // 删除只对"已保存的当前规格"开放：新建未保存、预览中都没有可删的对象
  const x = $('#btnSpecDelete');
  if (x) {
    x.disabled = !app.specId || !!app.preview || busy;
    x.title = !app.specId
      ? '当前是新建未保存的规格，没有可删除的对象'
      : (busy ? '运行进行中，暂不能删除规格' : '删除当前已保存的设计规格（不可恢复；不影响已生成的工作流）');
  }
  // 批量：没有已保存的规格就没有可勾选的对象
  const b = $('#btnSpecBatch');
  if (b) {
    b.disabled = !(app.specs || []).length;
    b.title = b.disabled ? '还没有已保存的规格' : '批量管理：勾选多份规格一次删除';
  }
}

/* 规格列表里的需求状态标记：frozen / stale / draft */
function specReqTag(s) {
  const st = s && s.requirements_status;
  if (!st) return '';
  const v = s.requirements_version || 1;
  if (st === 'frozen') return '需求 v' + v;
  if (st === 'stale') return '需求 v' + v + ' 待重开';
  return '需求草稿 v' + v;
}

function specReqBadge(meta) {
  if (!meta || !meta.status) return '';
  const v = meta.version || 1;
  if (meta.status === 'frozen') {
    return `<span class="req-badge ok">需求 v${v} 已冻结</span>`
      + (meta.frozen_at
        ? `<span class="req-badge-at">${esc(meta.frozen_at.replace('T', ' '))}</span>` : '');
  }
  if (meta.status === 'stale') {
    return `<span class="req-badge bad">需求 v${v} 待重开</span>`;
  }
  return `<span class="req-badge">需求草稿 v${v}</span>`;
}

async function reopenSpecRequirements() {
  const id = app.specId;
  if (!id) return;
  const reason = window.prompt('为什么要重开这份需求？（写清哪条不对、要改成什么）', '');
  if (!reason || !reason.trim()) return;
  const r = await api('/api/specs/' + encodeURIComponent(id) + '/reopen',
                       { reason: reason.trim() });
  if (!r.ok) return;
  toast('已降为待重开：去「AI 讨论」按这个原因重新收口');
  await loadSpecs(id);
}

async function loadSpecs(selectId) {
  try {
    const r = await getJSON('/api/specs');
    app.specs = r.specs || [];
  } catch (e) {
    app.specs = [];
    $('#specNote').textContent = '读取规格失败：' + (e && e.message ? e.message : e);
  }
  const sel = $('#specSel');
  sel.innerHTML = app.specs.map(s => {
    const tag = specReqTag(s);
    return `<option value="${esc(s.id)}">${esc(s.name)} · ${s.module_count} 模块${tag ? ' · ' + tag : ''}</option>`;
  }).join('');
  // 批量面板开着时跟着刷新，避免删完还显示已经不存在的规格
  const batch = $('#specBatch');
  if (batch && !batch.hidden) {
    if (!app.specBatchSel) app.specBatchSel = new Set();
    for (const id of [...app.specBatchSel]) {
      if (!app.specs.some(s => s.id === id)) app.specBatchSel.delete(id);
    }
    renderSpecBatch();
  }
  if (!app.specs.length) { newSpec(); return; }
  const pick = selectId && app.specs.some(s => s.id === selectId) ? selectId : app.specs[0].id;
  await openSpecById(pick);
}

async function openSpecById(id) {
  if (!id) return;
  if (app.preview) cancelPreview({ silent: true });   // 换规格 = 放弃当前预览
  try {
    const r = await getJSON('/api/specs/' + encodeURIComponent(id));
    renderSpec(r.spec);
  } catch (e) {
    toast('加载规格失败：' + (e && e.message ? e.message : e), true);
  }
}

function renderSpec(spec) {
  app.specId = spec.id || null;
  $('#specName').value = spec.name || '';
  $('#specSummary').value = spec.summary || '';
  $('#specBody').value = spec.body || '';
  $('#specConstraints').value = (spec.constraints || []).join('\n');
  syncConstraintCount();
  app.specModules = (spec.modules || []).map(m => ({
    id: m.id || '', name: m.name || '', goal: m.goal || '',
    priority: m.priority || 'P1', acceptance: m.acceptance || []
  }));
  renderSpecModules();
  const reqBadge = specReqBadge(spec.requirements);
  $('#specMeta').innerHTML = (spec.updated_at
    ? `r${spec.revision || 1} · 更新于 ` + esc(spec.updated_at.replace('T', ' '))
    : '新规格（尚未保存）') + (reqBadge ? ' · ' + reqBadge : '');
  const reopenBtn = $('#btnSpecReopen');
  if (reopenBtn) {
    const meta = spec.requirements || null;
    reopenBtn.hidden = !meta;
    reopenBtn.disabled = !meta || meta.status === 'stale';
    reopenBtn.title = !meta ? ''
      : (meta.status === 'stale'
        ? '已经是待重开状态：去讨论面板让它按新原因重新收口'
        : `把 v${meta.version || 1} 降为待重开（写明要改什么）`);
  }
  // 退出"新建"状态：收起取消按钮、去掉临时占位项
  const back = $('#btnSpecBack');
  if (back) back.hidden = true;
  const ph = document.getElementById('specNewOpt');
  if (ph) ph.remove();
  clearTasks();
  const sel = $('#specSel');
  if (sel && spec.id) sel.value = spec.id;
  syncSpecTemplate();
  syncSpecButtons();
  syncSpecContext();
}

/* 从"新建"退回已保存的规格：新建表单本身不该是个没有出口的死胡同 */
async function backToSavedSpec() {
  const from = app.specNewFrom;
  app.specNewFrom = null;
  app.specId = null;
  const back = $('#btnSpecBack');
  if (back) back.hidden = true;
  if (!(app.specs || []).length) {
    toast('还没有已保存的规格，填完点「保存规格」即可', true);
    return;
  }
  await loadSpecs(from || undefined);
}

/* 删除当前选中的已保存规格：二次确认 → DELETE /api/specs/<id> → 重新载入列表 */
async function deleteSpec() {
  const id = app.specId;
  if (!id) {
    toast('当前是新建未保存的规格，没有可删除的对象', true);
    return;
  }
  const meta = (app.specs || []).find(s => s.id === id);
  const name = meta ? meta.name : id;
  const ok = window.confirm('确定删除设计规格「' + name + '」？\n\n'
    + '删除后不可恢复；已生成/已保存的工作流草稿不受影响。');
  if (!ok) return;
  if (app.preview) cancelPreview({ silent: true });
  const r = await api('/api/specs/' + encodeURIComponent(id), {}, 'DELETE');
  if (!r || r.ok === false) return;      // 失败提示已由 api() 统一弹出
  app.specId = null;
  app.specModules = [];
  app.specs = r.specs || [];
  if (app.specBatchSel) app.specBatchSel.delete(id);
  toast('已删除规格「' + name + '」');
  if (!app.specs.length) {
    // 全删光：留在"新建"状态，不要显示上一份规格的残留字段
    newSpec();
    $('#specNote').textContent = '还没有已保存的规格，填完点「保存规格」即可';
    const box = $('#specBatch');
    if (box && !box.hidden) renderSpecBatch();
    return;
  }
  await loadSpecs();
}

/* ---------------------------------------------------- 批量删除设计规格 */

function toggleSpecBatch(force) {
  const box = $('#specBatch');
  if (!box) return;
  const open = typeof force === 'boolean' ? force : box.hidden;
  if (!open) {
    box.hidden = true;
    app.specBatchSel = null;
    const btn = $('#btnSpecBatch');
    if (btn) btn.classList.remove('active');
    return;
  }
  app.specBatchSel = new Set();
  box.hidden = false;
  const btn = $('#btnSpecBatch');
  if (btn) btn.classList.add('active');
  renderSpecBatch();
}

function renderSpecBatch() {
  const box = $('#specBatchList');
  if (!box) return;
  const list = app.specs || [];
  const sel = app.specBatchSel || (app.specBatchSel = new Set());
  if (!list.length) {
    box.innerHTML = '<div class="empty-mod">还没有已保存的规格</div>';
    syncSpecBatchCount();
    return;
  }
  box.innerHTML = list.map(s => `
    <label class="spec-batch-item" title="${esc(s.name)}">
      <input type="checkbox" data-id="${esc(s.id)}"${sel.has(s.id) ? ' checked' : ''}
             onchange="toggleSpecBatchOne('${esc(s.id)}', this.checked)">
      <span class="nm">${esc(s.name)}</span>
      <span class="mt">${esc(s.id)} · ${s.module_count} 模块 · r${s.revision || 1}</span>
    </label>`).join('');
  syncSpecBatchCount();
}

function toggleSpecBatchOne(id, on) {
  if (!app.specBatchSel) app.specBatchSel = new Set();
  if (on) app.specBatchSel.add(id); else app.specBatchSel.delete(id);
  syncSpecBatchCount();
}

function toggleSpecBatchAll(on) {
  app.specBatchSel = on ? new Set((app.specs || []).map(s => s.id)) : new Set();
  renderSpecBatch();
}

function syncSpecBatchCount() {
  const sel = app.specBatchSel || new Set();
  const n = sel.size;
  const total = (app.specs || []).length;
  const cnt = $('#specBatchCount');
  if (cnt) cnt.textContent = '已选 ' + n + ' / ' + total + ' 份';
  const del = $('#btnSpecBatchDelete');
  if (del) del.disabled = !n || !!(app.run && app.run.status && app.run.status !== 'IDLE');
  const all = $('#specBatchAll');
  if (all) {
    all.checked = !!n && n === total;
    all.indeterminate = n > 0 && n < total;
  }
}

async function deleteSpecsBatch() {
  const ids = app.specBatchSel ? [...app.specBatchSel] : [];
  if (!ids.length) { toast('先勾选要删除的规格', true); return; }
  const picked = (app.specs || []).filter(s => app.specBatchSel.has(s.id));
  const preview = picked.slice(0, 6).map(s => '· ' + s.name).join('\n')
    + (picked.length > 6 ? '\n· …等 ' + picked.length + ' 份' : '');
  const ok = window.confirm('确定删除选中的 ' + ids.length + ' 份设计规格？\n\n' + preview
    + '\n\n删除后不可恢复；已生成/已保存的工作流草稿不受影响。');
  if (!ok) return;
  if (app.preview) cancelPreview({ silent: true });
  const r = await api('/api/specs', { ids }, 'DELETE');
  if (!r || r.ok === false) return;
  const deleted = new Set(r.deleted || ids);
  app.specs = r.specs || [];
  toast(r.message || ('已删除 ' + ids.length + ' 份规格'));
  app.specBatchSel = new Set();
  // 正在编辑的那份也被删了：切到剩下的第一份；一份不剩就回到"新建"
  if (app.specId && deleted.has(app.specId)) {
    app.specId = null;
    app.specModules = [];
    if (!app.specs.length) {
      newSpec();
      $('#specNote').textContent = '还没有已保存的规格，填完点「保存规格」即可';
    } else {
      await loadSpecs();
    }
  }
  const box = $('#specBatch');
  if (box && !box.hidden) renderSpecBatch();
}

function newSpec() {
  if (app.preview) cancelPreview({ silent: true });
  const sel = $('#specSel');
  app.specNewFrom = app.specId || (sel && sel.value) || null;
  app.specId = null;
  app.specModules = [{ id: '', name: '', goal: '', priority: 'P0', acceptance: [] }];
  $('#specName').value = '';
  $('#specSummary').value = '';
  $('#specBody').value = '';
  $('#specConstraints').value = '';
  syncConstraintCount();
  $('#specMeta').textContent = '新规格（尚未保存）';
  $('#specNote').textContent = '';
  clearTasks();
  renderSpecModules();
  // 下拉框加一个占位项，否则它仍显示上一份规格，看起来像"新建没生效"
  if (sel) {
    let opt = document.getElementById('specNewOpt');
    if (!opt) {
      opt = document.createElement('option');
      opt.id = 'specNewOpt';
      opt.value = '';
      opt.textContent = '新建规格（未保存）';
      sel.insertBefore(opt, sel.firstChild);
    }
    sel.value = '';
  }
  const back = $('#btnSpecBack');
  if (back) back.hidden = false;
  syncSpecButtons();
  $('#specName').focus();
}

function renderSpecModules() {
  const box = $('#specModules');
  const list = app.specModules || [];
  if (!list.length) {
    box.innerHTML = '<div class="empty-mod">还没有模块。点下面「+ 添加模块」，每个模块写一行验收条款。</div>';
    return;
  }
  box.innerHTML = list.map((m, i) => `
    <div class="mod" data-i="${i}" data-id="${esc(m.id || '')}">
      <div class="mod-head">
        <span class="mod-no" title="稳定 ID：${esc(m.id || '保存后生成')}">M${i + 1}</span>
        <input class="field" data-f="name" maxlength="60" value="${esc(m.name || '')}"
               placeholder="模块名，例：账号与登录">
        <select class="select sm" data-f="priority" title="优先级">
          ${['P0', 'P1', 'P2'].map(p =>
            `<option${(m.priority || 'P1') === p ? ' selected' : ''}>${p}</option>`).join('')}
        </select>
        <button class="mod-x" title="删除该模块" onclick="removeSpecModule(${i})">×</button>
      </div>
      <input class="field" data-f="goal" maxlength="200" value="${esc(m.goal || '')}"
             placeholder="目标（可选）">
      <textarea class="field" data-f="acceptance" rows="2"
                placeholder="验收条款，每行一条">${esc((m.acceptance || []).join('\n'))}</textarea>
    </div>`).join('');
}

function collectSpecModules() {
  const rows = $('#specModules').querySelectorAll('.mod');
  return Array.prototype.map.call(rows, (row) => ({
    id: row.getAttribute('data-id') || '',
    name: row.querySelector('[data-f="name"]').value.trim(),
    priority: row.querySelector('[data-f="priority"]').value,
    goal: row.querySelector('[data-f="goal"]').value.trim(),
    acceptance: row.querySelector('[data-f="acceptance"]').value
  }));
}

function addSpecModule() {
  app.specModules = collectSpecModules().concat([
    { id: '', name: '', goal: '', priority: 'P1', acceptance: [] }
  ]);
  renderSpecModules();
  const rows = $('#specModules').querySelectorAll('.mod');
  if (rows.length) rows[rows.length - 1].querySelector('[data-f="name"]').focus();
}

function removeSpecModule(i) {
  const list = collectSpecModules();
  list.splice(i, 1);
  app.specModules = list;
  renderSpecModules();
}

async function saveSpec() {
  const payload = {
    name: $('#specName').value.trim(),
    summary: $('#specSummary').value.trim(),
    body: $('#specBody').value.trim(),
    constraints: $('#specConstraints').value,
    modules: collectSpecModules()
  };
  if (!payload.name) { toast('先给规格起个名字', true); $('#specName').focus(); return; }
  const btn = $('#btnSpecSave'), note = $('#specNote');
  btn.disabled = true; btn.textContent = '保存中…';
  try {
    const r = app.specId
      ? await api('/api/specs/' + encodeURIComponent(app.specId), payload, 'PUT')
      : await api('/api/specs', payload);
    if (!r.ok) { note.textContent = r.message || '保存失败'; return; }
    clearTasks();
    toast('设计规格已保存');
    await loadSpecs(r.spec.id);
    note.textContent = `已保存 · ${(r.spec.modules || []).length} 个模块 · ${r.spec.id}`;
    setFoot('规格「' + r.spec.name + '」已保存 · 下一步由 PM Agent 分解成任务');
  } catch (e) {
    note.textContent = '保存失败：' + (e && e.message ? e.message : e);
  } finally {
    btn.disabled = false; btn.textContent = '保存规格';
  }
}

/* ---------------- 规格 → 任务清单 + 流程图预览（PM Agent 分解预览） ----------------
 * 预览是"只读预演"：调 /preview 拿一份编排好的定义，直接画在画布上覆盖原来的图，
 * 服务器不落库、草稿和版本都不动，所以取消预览只需要把画布刷回服务端状态。
 */
async function decomposeSpec() {
  if (app.preview) { await cancelPreview(); return; }
  if (!app.specId) { toast('先保存规格，再预览', true); return; }
  // 预览会把画布换成预演图、退出时从服务端重建：先确保手上没有未保存的改动
  if (app.dirty) { toast('画布上有未保存的修改，先保存再预览', true); return; }
  if (app.run.status && app.run.status !== 'IDLE') {
    toast('运行进行中，画布在跟随运行状态，稍后再预览', true); return;
  }
  await previewSpec();
}

/* 真正去拉一次预演（也用于切换模板后重画） */
async function previewSpec() {
  const btn = $('#btnSpecDecompose'), note = $('#specNote');
  const tplSel = $('#selSpecTemplate');
  const template = (tplSel && tplSel.value) || app.specTemplate || 'default';
  btn.disabled = true; btn.textContent = app.preview ? '重新生成…' : '分解中…';
  try {
    const r = await api('/api/specs/' + encodeURIComponent(app.specId) + '/preview', { template });
    if (!r.ok) { note.textContent = r.message || '分解预览失败'; return; }
    const specName = (r.spec && r.spec.name) || '';
    const g = r.graph || {};
    const tplName = ((app.templates || []).find(t => t.id === template) || {}).name || template;
    startPreview(r);
    app.specTemplate = template;
    renderSpecTplDesc();
    const cps = r.contract_problems || [];
    note.textContent = `预览中 · ${r.tasks.length} 条任务 → ${g.nodes || 0} 节点 · ${tplName} · 尚未保存`
      + (cps.length ? ` · 契约校验未通过 ${cps.length} 项` : '');
    setFoot(`预览「${specName}」× ${tplName} · ${g.nodes || 0} 节点 / ${g.edges || 0} 边 · 未保存，可点「取消分解预览」撤回`);
  } catch (e) {
    note.textContent = '分解预览失败：' + (e && e.message ? e.message : e);
  } finally {
    btn.disabled = false;
    syncSpecButtons();
  }
}

/* 把预演出来的定义接到画布上：节点全部按"待运行"渲染，顶栏标成预览 */
function startPreview(r) {
  const def = r.definition;
  const wasPreviewing = !!app.preview;
  app.preview = {
    spec: r.spec || {}, definition: def, tasks: r.tasks || [],
    trace: r.trace || [], stats: r.stats || {}, template: r.template,
    contract_problems: r.contract_problems || []
  };
  app.tasks = r.tasks || [];
  if (!wasPreviewing) app.previewMode = app.mode;   // 只在首次进入预览时记住原模式（换模板重画不算）
  app.mode = 'view';               // 预览只读，不允许拖动/编辑
  app.dirty = false;
  app.defKey = '';
  app.selected = null;
  app.selEdge = null;
  // 节点全部按"待运行"渲染，同时保留定义里的字段（详情面板要读 out_schema 等）
  app.nodes = (def.nodes || []).map(n => Object.assign(
    { status: 'PENDING', message: '预览 · 尚未运行', duration: 0, retry_count: 0,
      gate: {}, output: null, logs: [], attempts: [], branch_taken: null }, n));
  app.nodeById = {};
  app.nodes.forEach(n => app.nodeById[n.id] = n);
  app.edges = (def.edges || []).map(e => ({
    source: e.source, target: e.target, label: e.label || '', active: true
  }));
  const trace = (r.contract_problems || []).map(p => '契约校验未通过：' + p)
    .concat(r.trace || []);
  renderTasks({ tasks: r.tasks, stats: r.stats, trace: trace });
  syncSpecButtons();
  render();
}

/* 退出预览：画布回到原来的图（草稿或所选版本），任务清单一起收起 */
async function cancelPreview(opts) {
  const o = opts || {};
  if (!app.preview) return false;
  app.preview = null;
  app.mode = app.previewMode || 'view';
  app.defKey = '';
  app.dirty = false;
  app.selected = null;
  app.selEdge = null;
  clearTasks();
  syncSpecButtons();
  try { await refresh(); } catch (e) { /* 离线时保留当前画面 */ }
  render();                        // 从服务端快照重建 app.nodes / app.edges / app.def
  if (!o.silent) {
    setFoot('已取消分解预览 · 画布回到之前那张图');
    toast('已退出预览，画布已还原');
  }
  if ($('#specPanel') && !$('#specPanel').hidden) syncSpecContext();
  return true;
}

function taskRowHTML(t) {
  const files = (t.files || []).map(f => `<span class="tc-file">${esc(f)}</span>`).join('');
  const steps = (t.steps || []).map(s =>
    `<li><b>${esc(s.title || '')}</b> — ${esc(s.how || '')}</li>`).join('');
  const detail = steps
    ? `<details><summary>展开 ${(t.steps || []).length} 个子步骤</summary><ol>${steps}</ol></details>`
    : '';
  return `<tr>
      <td class="tt-state">待编排</td>
      <td class="tt-id">${esc(t.id)}</td>
      <td class="tt-title">${esc(t.title)}
        ${t.module ? `<div class="muted" style="font-size:10.5px">${esc(t.module)}</div>` : ''}
        ${t.part ? `<div><span class="part-tag" style="border-color:${esc(partMeta(t.part).color)}66;`
          + `color:${esc(partMeta(t.part).color)}">${esc(partMeta(t.part).label)}</span>`
          + `${t.ai ? `<span class="ai-tag">🤖 ${esc(t.ai)}</span>` : ''}</div>` : ''}</td>
      <td class="tt-role">${esc(t.role)}</td>
      <td class="tt-deps">${esc((t.depends_on || []).join(',') || '—')}</td>
      <td class="tt-est">${t.estimate}</td>
      <td class="tt-what">
        <div class="tc-what"><b>做什么：</b>${esc(t.what || '')}</div>
        <div class="tc-how"><b>怎么做：</b>${esc(t.how || '')}</div>
        ${files ? `<div class="tc-files">${files}</div>` : ''}
        ${detail}
      </td>
      <td class="tt-acc">${taskAcceptanceHTML(t)}</td>
      <td class="tt-source">${taskRefHTML(t)}</td>
    </tr>`;
}

function renderTasks(r) {
  const tasks = r.tasks || [], stats = r.stats || {};
  $('#specDecomp').hidden = false;
  const ph = stats.phases || {};
  $('#specStats').textContent =
    `${stats.modules} 模块 · ${stats.tasks} 条任务 · `
    + `${stats.estimate} 人日 · 最长 ${stats.depth} 层`;
  const phText = PHASE_ORDER.filter(p => ph[p]).map(p => `${p} ${ph[p]}`).join(' · ');
  $('#specTrace').innerHTML = (r.trace || [])
    .map(t => `<div class="trace-line">· ${esc(t)}</div>`).join('')
    + (phText ? `<div class="trace-line">· 阶段：${esc(phText)}</div>` : '');

  // 按阶段分组：阶段 → 任务 → 子步骤，三层都在这一张表里
  const groups = {};
  tasks.forEach(t => {
    const p = t.phase || '编码';
    (groups[p] = groups[p] || []).push(t);
  });
  const order = PHASE_ORDER.filter(p => groups[p])
    .concat(Object.keys(groups).filter(p => PHASE_ORDER.indexOf(p) < 0));
  let rows = '';
  order.forEach(p => {
    const idx = PHASE_ORDER.indexOf(p) + 1;
    const days = groups[p].reduce((a, t) => a + (t.estimate || 0), 0);
    rows += `<tr class="tt-phase"><td colspan="9">
        <span class="phase-dot p${idx}"></span>${esc(p)}阶段
        <span class="muted">· ${groups[p].length} 条 · ${days} 人日</span>
      </td></tr>`;
    groups[p].forEach(t => { rows += taskRowHTML(t); });
  });
  $('#specTasks').innerHTML =
    '<thead><tr><th>状态</th><th>ID</th><th>任务</th><th>角色</th><th>依赖</th>'
    + '<th>人日</th><th>做什么 / 怎么做</th><th>验收标准</th><th>规格出处</th></tr></thead>'
    + `<tbody>${rows}</tbody>`;
  const box = $('#specDecomp');
  if (box.scrollIntoView) box.scrollIntoView({ block: 'nearest' });
}

function clearTasks() {
  $('#specDecomp').hidden = true;
  $('#specStats').textContent = '';
  $('#specTrace').innerHTML = '';
  $('#specTasks').innerHTML = '';
}

/* 规格 → 任务清单 → DAG 草稿：编排结果直接成为画布上的工作流（从预览里的"就按这个编排"进来） */
async function planSpec() {
  if (!app.specId) { toast('先保存规格，再编排', true); return; }
  const btn = $('#btnSpecPlan'), note = $('#specNote');
  btn.disabled = true; btn.textContent = '编排中…';
  try {
    const tplSel = $('#selSpecTemplate');
    const template = (tplSel && tplSel.value) || app.specTemplate || 'default';
    const r = await api('/api/specs/' + encodeURIComponent(app.specId) + '/plan',
                        { template });
    if (!r.ok) {
      const errs = Array.isArray(r.errors) ? r.errors : [];
      note.textContent = (r.message || '编排失败')
        + (errs.length ? '：' + errs.join('；') : '');
      return;
    }
    if (app.preview) {            // 落库成功后预览就变成正式草稿，撤掉预览壳
      app.preview = null;
      app.mode = app.previewMode || 'view';
      app.defKey = '';
      clearTasks();
    }
    app.tasks = r.tasks || [];
    app.specTemplate = template;
    await loadEditor();
    closeSpec();
    await refresh();
    syncSpecTemplate();
    setFoot(`已按规格编排 ${r.tasks.length} 条任务 · ${r.stats.nodes} 节点 / ${r.stats.edges} 边 · 模板 ${
      ((app.templates || []).find(t => t.id === template) || {}).name || template}`);
    toast('已编排成工作流草稿');
  } catch (e) {
    note.textContent = '编排失败：' + (e && e.message ? e.message : e);
  } finally {
    btn.disabled = false;
    syncSpecButtons();
  }
}

/* ------------------------------------------------------------------ boot */
function connect() {
  if (app.es) { try { app.es.close(); } catch (e) {} }
  let es;
  try { es = new EventSource('/api/stream'); } catch (e) { startPoll(); return; }
  app.es = es;
  const onPatch = (ev) => {
    let p;
    try { p = JSON.parse(ev.data); } catch (e) { return; }
    if (p && p.version != null) applyPatch(p);
  };
  es.onopen = () => { stopPoll(); clearNetError(); setFoot('实时连接已建立 · 状态来自服务端事件流'); };
  // 服务端用命名事件 "patch" 推送增量，同时兼容默认 message
  es.addEventListener('patch', onPatch);
  es.onmessage = onPatch;
  es.onerror = () => {
    showNetError('实时连接已断开，正在自动重连；期间降级为 1.5s 轮询');
    startPoll();
  };
}

function startPoll() {
  if (app.poll) return;
  app.poll = setInterval(async () => {
    if (app.frozen) return;
    try {
      const s = await getJSON('/api/state');
      applySnapshot(s);
      clearNetError();
      stopPoll();
    } catch (e) { /* 继续轮询，故障条保持 */ }
  }, 1500);
}
function stopPoll() { if (app.poll) { clearInterval(app.poll); app.poll = null; } }

function retryNet() {
  clearNetError();
  setFoot('正在重试连接…');
  connect();
  refresh();
  loadEditor();
}

/* ------------------------------------------------------- 设计规格与历史 */
function fmtTs(epoch) {
  if (!epoch) return '—';
  try { return new Date(epoch * 1000).toLocaleString('zh-CN', { hour12: false }); }
  catch (e) { return '—'; }
}

/* ------------------------------------------------------------- 运行历史 */
async function openHist() {
  $('#histPanel').hidden = false;
  $('#histList').innerHTML = '<div class="empty" style="padding:14px">加载中…</div>';
  try {
    const r = await getJSON('/api/runs');
    renderHistList(r.runs || []);
  } catch (e) {
    $('#histList').innerHTML = '<div class="empty" style="padding:14px">加载失败：' + esc(e.message) + '</div>';
  }
}
function closeHist() { $('#histPanel').hidden = true; }

function renderHistList(runs) {
  const box = $('#histList');
  if (!runs.length) {
    box.innerHTML = '<div class="empty" style="padding:14px">还没有已结束的运行。<br>启动一次运行并跑完（或取消），它会自动归档到这里。</div>';
    return;
  }
  const tone = { SUCCESS: 'pass', FAILED: 'fail', CANCELLED: 'skip', RUNNING: 'run', WAITING_HUMAN: 'wait' };
  box.innerHTML = runs.map(r => `
    <div class="hist-item" onclick="viewHistory('${esc(r.run_id)}')">
      <div class="hist-top">
        <span class="chip ${tone[r.status] || 'skip'}">${esc(RUN_STATUS[r.status] || r.status)}</span>
        <span class="hist-id">${esc(r.run_id)}</span>
        <span class="grow"></span>
        <span class="hist-sub">${esc(r.workflow_version || '—')}</span>
      </div>
      <div class="hist-sub">${fmtTs(r.ended_ts)} · 用时 ${fmtDur(r.elapsed)} · ${r.node_count} 节点 · ${r.event_count} 事件${
        (r.stats && r.stats.human_waits) ? ' · ' + r.stats.human_waits + ' 次人工操作' : ''}</div>
      <div class="hist-req">${esc(r.requirement || '（这次运行没有记录需求文本）')}</div>
      ${r.status === 'SUCCESS' ? `<div class="hist-deliver-row"><button class="btn small hist-deliver"
        onclick="event.stopPropagation(); openDeliver('${esc(r.run_id)}')">查看成果 / 下载交付物</button></div>` : ''}
    </div>`).join('');
}

async function viewHistory(runId) {
  try {
    const r = await getJSON('/api/runs/' + encodeURIComponent(runId));
    const it = r.run;
    if (!it || !it.definition) { toast('该记录缺少定义快照，无法回看', true); return; }
    app.frozen = true;
    app.histId = runId;
    app.mode = 'view';
    app.viewVersion = 'hist';
    app.selected = null; app.selEdge = null;
    app.roles = app.roles || {};
    app.def = it.definition;
    app.wf = it.definition;
    app.runWorkflow = it.definition;
    app.defKey = '';
    app.run = {
      run_id: it.run_id, workflow_name: it.workflow_name,
      workflow_version: it.workflow_version, requirement: it.requirement,
      status: it.status, elapsed: it.elapsed, started_at: it.started_at,
      finished_at: it.finished_at, stats: it.stats || {},
      concurrency: 3, speed: 1, demo: false, qa_mode: 'mix', fail_mode: 'off',
      seq: (it.events || []).length
    };
    markRunClock();
    app.nodes = it.nodes || [];
    app.nodeById = {};
    app.nodes.forEach(n => app.nodeById[n.id] = n);
    app.edges = it.edges || [];
    app.events = it.events || [];
    app.lastSeq = app.events.length ? app.events[app.events.length - 1].seq : 0;
    app.renderedSeq = 0;
    $('#timeline').innerHTML = '';
    appendEvents(app.events);
    app.needFit = true;
    render();
    loadRunDiagnosis(true);
    $('#histBanner').hidden = false;
    $('#histBannerText').textContent =
      `正在回看 ${it.run_id} · ${it.workflow_version || '—'} · ${RUN_STATUS[it.status] || it.status} · ${fmtTs(it.ended_ts)}`;
    $('#histPanel').hidden = true;
    setFoot('历史回看为只读视图 · 点「返回当前」恢复实时状态');
  } catch (e) {
    toast('打开历史失败：' + (e && e.message ? e.message : e), true);
  }
}

async function exitHistory() {
  if (!app.frozen) return;
  app.frozen = false;
  app.histId = null;
  app.viewVersion = 'draft';
  app.defKey = '';
  app.selected = null; app.selEdge = null;
  app.needFit = true;
  $('#histBanner').hidden = true;
  await loadEditor();
  await refresh();
  setFoot('已返回当前状态');
}

/* ================================================================ 模型接入
 * 密钥只在服务端保存（data/settings.json），前端只拿到掩码提示；
 * 保存后 /api/state 的 settings.active 表示模型可用于讨论与真实执行；模拟运行不落盘代码。
 */
const PRESET_FALLBACK = [
  { id: 'openai', name: 'OpenAI', base_url: 'https://api.openai.com/v1', model: 'gpt-4o-mini' },
  { id: 'deepseek', name: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', model: 'deepseek-chat' },
  { id: 'anthropic', name: 'Anthropic', base_url: 'https://api.anthropic.com', model: 'claude-sonnet-4-5' },
  { id: 'ollama', name: '本地 Ollama', base_url: 'http://127.0.0.1:11434/v1', model: 'qwen2.5-coder:14b' }
];

function presets() {
  const p = (app.settings && app.settings.presets) || null;
  return Array.isArray(p) && p.length ? p : PRESET_FALLBACK;
}

function openModel() {
  if (app.frozen) { toast('历史回看中，先点「返回当前」', true); return; }
  $('#modelPanel').hidden = false;
  $('#specPanel').hidden = true;
  $('#histPanel').hidden = true;
  if (app.settings) fillSettings(app.settings);
  else loadSettings();
  const aiSel = $('#aiProvider');
  if (aiSel && !aiSel.options.length) {
    aiSel.innerHTML = presets().map(p =>
      `<option value="${esc(p.id)}">${esc(p.label)}</option>`).join('');
  }
  loadAIs();
}

function closeModel() { $('#modelPanel').hidden = true; }

async function loadSettings() {
  try {
    const r = await getJSON('/api/settings');
    app.settings = r.settings;
    fillSettings(r.settings);
    renderModeChip();
    syncDiscussUI();
  } catch (e) {
    toast('读取模型配置失败：' + (e && e.message ? e.message : e), true);
  }
}

function fillSettings(s) {
  if (!s) return;
  renderAISection(s);
}

/* ---------------- 多个 AI 接入 ---------------- */
const ROLE_AI_ROWS = [
  ['pm', '产品经理'], ['architect', '架构师'], ['coder', '开发者'],
  ['tester', '测试'], ['reviewer', '评审'],
];

function aiOptions(selected, emptyLabel) {
  const opts = [`<option value="">${esc(emptyLabel || '默认 AI（首个可用接入点）')}</option>`];
  app.ais.forEach(a => {
    opts.push(`<option value="${esc(a.id)}"${a.id === selected ? ' selected' : ''}>`
      + `${esc(a.label || a.model || a.id)}${a.has_key ? '' : '（未配密钥）'}</option>`);
  });
  return opts.join('');
}

function partMeta(pid) {
  return app.partMeta[pid] || { label: pid || '未分组', color: '#94a3b8' };
}

function renderAISection(s) {
  if (!s) return;
  app.ais = s.ais || app.ais;
  if (Array.isArray(s.parts)) {
    app.parts = s.parts;
    s.parts.forEach(p => { app.partMeta[p.id] = p; });
  }
  const list = $('#aiList');
  if (list) {
    list.innerHTML = app.ais.length ? app.ais.map(a => `
      <div class="ai-card" data-ai="${esc(a.id)}">
        <div>
          <div class="ai-name">${esc(a.label || a.model || a.id)}</div>
          <div class="ai-meta">${esc(a.provider || '')} · ${esc(a.model || '')}
            · ${esc(a.base_url || '')}</div>
          <div class="ai-key">${a.has_key ? '密钥 ' + esc(a.key_hint || '已保存') : '未保存密钥'}</div>
        </div>
        <div class="ai-actions">
          <button class="btn sm ghost" onclick="probeAI('${esc(a.id)}')">测试</button>
          <button class="btn sm ghost danger" onclick="deleteAI('${esc(a.id)}')">删除</button>
        </div>
      </div>`).join('')
      : '<div class="muted">还没有额外的 AI；下面可以直接加一个</div>';
  }
  const roleRows = $('#roleAiRows');
  if (roleRows) {
    const mapping = s.role_ais || {};
    roleRows.innerHTML = ROLE_AI_ROWS.map(([key, label]) => `
      <div class="ai-assign-row"><span>${esc(label)}</span>
        <select class="select sm" onchange="assignAI('role', '${key}', this.value)">
          ${aiOptions(mapping[key] === 'default' ? '' : mapping[key],
                      '自动均衡使用已添加 AI')}
        </select></div>`).join('');
  }
  const partRows = $('#partAiRows');
  if (partRows) {
    const mapping = s.part_ais || {};
    partRows.innerHTML = app.parts.map(p => `
      <div class="ai-assign-row"><span>${esc(p.label)}</span>
        <select class="select sm" onchange="assignAI('part', '${p.id}', this.value)">
          ${aiOptions(mapping[p.id])}
        </select></div>`).join('');
  }
}

async function loadAIs() {
  try {
    const r = await getJSON('/api/ais');
    if (r && r.ok) {
      app.ais = r.ais || [];
      app.parts = r.parts || [];
      (r.parts || []).forEach(p => { app.partMeta[p.id] = p; });
      renderAISection({ ais: r.ais, parts: r.parts, role_ais: r.role_ais,
                        part_ais: r.part_ais });
    }
  } catch (e) { /* 面板打不开也不影响主流程 */ }
}

function aiApplyPreset() {
  const id = ($('#aiProvider') || {}).value;
  const p = (app.settings && app.settings.presets ? app.settings.presets
             : (app.presets || [])).find(x => x.id === id);
  if (!p) return;
  $('#aiBaseUrl').value = p.base_url || '';
  $('#aiModel').value = p.model || '';
}

async function saveAI() {
  const payload = {
    label: ($('#aiLabel').value || '').trim(),
    provider: ($('#aiProvider').value || 'openai'),
    base_url: ($('#aiBaseUrl').value || '').trim(),
    model: ($('#aiModel').value || '').trim(),
    api_key: ($('#aiKey').value || '').trim(),
  };
  if (!payload.base_url || !payload.model) { toast('Base URL 和模型名都要填', true); return; }
  const r = await api('/api/ais', payload);
  if (!r.ok) { toast(r.message || '保存失败', true); return; }
  ['aiLabel', 'aiKey'].forEach(id => { const e = $('#' + id); if (e) e.value = ''; });
  app.settings = r.settings;
  renderAISection(r.settings);
  renderModeChip();
  syncDiscussUI();
  toast('已保存 AI：' + (payload.label || payload.model));
}

async function probeAI(id) {
  toast('正在连这个 AI…');
  const r = await api('/api/ais/' + encodeURIComponent(id) + '/probe', {});
  if (r.ok) toast('连接成功 · ' + (r.probe.model || '') + ' · ' + r.probe.ms + 'ms');
  else toast('连接失败：' + (r.message || ''), true);
}

async function deleteAI(id) {
  if (!confirm('删除这个 AI 接入点？（用到它的角色/分组会按默认路由重新选择）')) return;
  const r = await api('/api/ais/' + encodeURIComponent(id) + '/delete', {});
  if (!r.ok) { toast(r.message || '删除失败', true); return; }
  app.settings = r.settings;
  renderAISection(r.settings);
  renderModeChip();
  syncDiscussUI();
  toast('已删除');
}

async function assignAI(scope, key, aiId) {
  const body = scope === 'role' ? { role_ais: { [key]: aiId || '' } }
                               : { part_ais: { [key]: aiId || '' } };
  const r = await api('/api/assign', body);
  if (!r.ok) { toast(r.message || '指派失败', true); return; }
  app.settings = r.settings;
  toast(aiId ? '已指派' : '将使用自动分配或首个可用 AI');
}

function renderModeChip() {
  // 顶栏只有一个执行模式入口：它既是状态徽标，也是模型配置入口
  const chip = $('#btnModel');
  if (!chip) return;
  const s = app.settings || {};
  const live = app.run && app.run.mode === 'llm'
    && ['RUNNING', 'PAUSED', 'WAITING_HUMAN', 'WAITING_REVIEW', 'RECONCILING'].indexOf(app.run.status) >= 0;
  // 标签里始终保留「模型」二字：它既是状态，也是模型配置入口
  if (live) { chip.textContent = '⚙ 模型 · 运行中'; chip.className = 'mode-chip btn sm on'; }
  else if (s.active) { chip.textContent = '⚙ 模型 · 已配置'; chip.className = 'mode-chip btn sm on'; }
  else { chip.textContent = '⚙ 模型 · 模拟'; chip.className = 'mode-chip btn sm'; }
  chip.title = s.active
    ? ('模型已配置：' + (s.provider || '') + ' / ' + (s.model || '')
       + ' — 可用于 AI 讨论与真实执行；模拟运行不落盘代码；点此修改配置')
    : '工作流默认模拟运行；配置模型后可启用 AI 讨论与真实执行';
  syncDiscussUI();
}

/* ---------------------------------------------------------- 全局约束输入框 */
function syncConstraintCount() {
  const ta = $('#specConstraints');
  const label = $('#specConstraintCount');
  const lines = (ta.value || '').split('\n').map(x => x.trim()).filter(Boolean);
  if (label) label.textContent = lines.length ? lines.length + ' 条' : '0 条';
  // 随内容长高（最多 320px），避免长约束挤在一条窄缝里
  ta.style.height = 'auto';
  ta.style.height = Math.min(320, Math.max(120, ta.scrollHeight)) + 'px';
}

/* ================================================================ 多智能体讨论 */
app.discuss = app.discuss || { sid: null, timer: null, session: null, busy: false, shown: 0 };
app.nodeEdit = app.nodeEdit || null;
app.apComment = '';

const DISCUSS_ROLE_CLASS = {
  pm: 'r-pm', architect: 'r-arch', coder: 'r-coder',
  tester: 'r-qa', reviewer: 'r-rev'
};

function discussConfigured() {
  return !!(app.settings && app.settings.active);
}

function syncDiscussUI() {
  const btn = $('#btnDiscuss'), hint = $('#discussHint');
  if (!btn) {
    syncRequirementsConversionButton();
    return;
  }
  const ok = discussConfigured();
  const busy = !!app.discuss.busy;
  const isRequirements = !app.discuss.session
    || app.discuss.session.mode === 'requirements';
  btn.disabled = !ok || busy;
  btn.textContent = busy ? '讨论中…' : '让 AI 讨论并生成需求文档';
  if (hint) {
    hint.textContent = !ok
      ? '需要启用真实模型：点顶栏「模拟」配置模型地址与密钥后开始讨论'
      : (busy ? (app.discuss.session && app.discuss.session.stage) || '讨论中…'
              : (isRequirements
                ? '多角色先澄清目标、范围、风险和验收；讨论完成后生成可编辑的需求文档'
                : '产品经理 / 架构师 / 开发者 / 测试 / 评审围绕规格讨论'));
  }
  const stop = $('#btnDiscussStop');
  if (stop) stop.hidden = !busy;
  const badge = $('#discussBadge');
  if (badge) {
    const s = app.discuss.session;
    if (busy && s) { badge.hidden = false; badge.textContent = s.stage || '进行中'; badge.className = 'discuss-badge on'; }
    else if (s && s.status === 'done') {
      badge.hidden = false;
      if (s.mode === 'requirements') {
        const meta = ((s.requirements || {}).requirements) || s.requirements_meta || {};
        badge.textContent = `需求文档 v${meta.version || 1} 过门禁 · `
          + ((s.requirements && s.requirements.modules) || []).length + ' 个模块 · '
          + (meta.acceptance_total || 0) + ' 条验收';
      } else {
        badge.textContent = '已完成 · ' + (s.tasks || []).length + ' 条任务';
      }
      badge.className = 'discuss-badge ok';
    }
    else if (s && s.status === 'needs_decision') {
      badge.hidden = false;
      const n = ((s.decision_card || {}).items || []).length;
      badge.textContent = n ? `待人工决策 · ${n} 个问题` : '待人工决策';
      badge.className = 'discuss-badge bad';
    }
    else if (s && s.status === 'rejected') {
      badge.hidden = false;
      badge.textContent = '构想被拒绝 · 未出文档';
      badge.className = 'discuss-badge bad';
    }
    else if (s && s.status === 'error') { badge.hidden = false; badge.textContent = '讨论失败'; badge.className = 'discuss-badge bad'; }
    else if (s && s.status === 'cancelled') { badge.hidden = false; badge.textContent = '已取消'; badge.className = 'discuss-badge'; }
    else badge.hidden = true;
  }
  syncRequirementsConversionButton();
}

function syncRequirementsConversionButton() {
  const btn = $('#btnRequirementsToSpec');
  if (!btn) return;
  const session = app.discuss && app.discuss.session;
  const problems = (session && session.contract_problems) || [];
  const hasDocument = !!(session && session.status === 'done'
    && session.mode === 'requirements' && session.requirements
    && !problems.length);
  btn.disabled = !hasDocument;
  if (!hasDocument) {
    btn.title = (session && session.status === 'done' && problems.length)
      ? `契约校验未通过（${problems.length} 项）：先按冲突修订`
      : ((session && session.status === 'needs_decision')
        ? '还有未关闭的阻断批注、待确认问题或契约冲突：先处理决策卡'
        : '先让需求讨论收敛（三条门禁全绿且契约 0 冲突才会出现可冻结文档）');
  } else {
    const meta = (session.requirements || {}).requirements || {};
    const ver = meta.version || 1;
    btn.title = `冻结为规格 v${ver}：写入规格库，带版本号、门禁计数与人工决策记录`;
  }
}

function resetDiscussLog() {
  const log = $('#discussLog');
  if (log) { log.innerHTML = ''; log.hidden = true; }
  app.discuss.shown = 0;
}

async function startDiscuss() {
  if (app.discuss.busy) return;
  if (!discussConfigured()) {
    toast('先配置真实模型：填 Base URL 与 API Key', true);
    openModel();
    return;
  }
  if (app.run.status && ['RUNNING', 'PAUSED', 'WAITING_HUMAN', 'WAITING_REVIEW', 'RECONCILING'].indexOf(app.run.status) >= 0) {
    toast('运行进行中，稍后再开讨论会', true); return;
  }
  const idea = ($('#ideaText').value || '').trim();
  if (idea.length < 20) {
    toast('请先详细描述你的想法，至少 20 个字', true);
    $('#ideaText').focus();
    return;
  }
  const maxRounds = Number($('#discussMaxRounds').value);
  if (!Number.isInteger(maxRounds) || maxRounds < 1 || maxRounds > 8) {
    toast('讨论轮数上限请设置为 1 到 8 的整数', true);
    $('#discussMaxRounds').focus();
    return;
  }
  const template = ($('#selSpecTemplate') || {}).value || app.specTemplate || 'default';
  resetDiscussLog();
  const log = $('#discussLog');
  try {
    const r = await api('/api/specs/discuss', { idea, template, max_rounds: maxRounds });
    if (!r.ok) { if (log) { log.hidden = false; log.innerHTML = '<div class="dis-err">' + esc(r.message || '讨论没能开始') + '</div>'; } toast(r.message || '讨论没能开始', true); return; }
    app.discuss.sid = r.session_id;
    app.discuss.session = r.session;
    app.discuss.busy = true;
    discussSayRowVisible();
    if (log) log.hidden = false;
    syncDiscussUI();
    pollDiscuss();
  } catch (e) {
    toast('讨论启动失败：' + (e && e.message ? e.message : e), true);
  }
}

function pollDiscuss() {
  clearInterval(app.discuss.timer);
  app.discuss.timer = setInterval(refreshDiscuss, 800);
  refreshDiscuss();
}

async function refreshDiscuss() {
  const sid = app.discuss.sid;
  if (!sid) return;
  let data;
  try {
    const res = await fetch('/api/plan/' + encodeURIComponent(sid));
    data = await res.json();
  } catch (e) {
    return;                     // 网络抖动：下一次轮询接着来
  }
  if (!data || !data.session) return;
  app.discuss.session = data.session;
  renderDiscuss(data.session);
  if (data.session.status === 'running') {
    // 人工补充意见、重开、按冲突修订等入口都可能把会话重新置为 running；
    // 这里统一保证轮询继续，否则只刷新一次会把后续结果留在后台，界面停在“进行中”。
    app.discuss.busy = true;
    if (!app.discuss.timer) pollDiscuss();
  } else {
    clearInterval(app.discuss.timer);
    app.discuss.timer = null;
    app.discuss.busy = false;
  }
  syncDiscussUI();
}

function renderDiscuss(s) {
  const log = $('#discussLog');
  if (!log) return;
  log.hidden = false;
  const minutes = s.minutes || [];
  for (let i = app.discuss.shown; i < minutes.length; i++) {
    const m = minutes[i];
    const div = document.createElement('div');
    const cls = m.kind === 'human' ? 'r-human' : (DISCUSS_ROLE_CLASS[m.role] || '');
    div.className = 'dis-line ' + cls;
    div.innerHTML = `<div class="dis-head">
        <span class="dis-who">${m.kind === 'human' ? '🧑 人工' : esc(m.label || m.role)}</span>
      ${m.ai_label ? `<span class="dis-ai">${esc(m.ai_label)}</span>` : ''}
        <span class="dis-round">第 ${m.round || 1} 轮</span>
        ${m.why ? `<span class="dis-why">${esc(m.why)}</span>` : ''}
        <span class="dis-at">${esc(m.at || '')}</span>
      </div>
      <div class="dis-text">${esc(m.content || '')}</div>`
      + ((m.points || []).length
        ? '<ul class="dis-points">' + m.points.map(p => `<li>${esc(p)}</li>`).join('') + '</ul>'
        : '');
    log.appendChild(div);
    app.discuss.shown = i + 1;
    log.scrollTop = log.scrollHeight;
  }

  const tail = log.querySelector('.dis-tail');
  if (tail) tail.remove();

  const box = document.createElement('div');
  box.className = 'dis-tail';
  if (s.status === 'running') {
    box.innerHTML = `<div class="dis-wait">… ${esc(s.stage || '讨论中')}</div>`;
  } else if (s.status === 'error') {
    const err = s.error || {};
    const hint = err.code === 'E-TRUNCATED'
      ? '模型没写完就被长度上限截断了：把「模型」里的 max_tokens 调大，或把任务条数 / 验收口径收一收再试。'
      : '检查一下模型地址、密钥和额度；也可以直接用「分解预览」走离线规则分解。';
    box.innerHTML = `<div class="dis-err">${esc((err.code || 'E-AGENT') + '：' + (err.message || '讨论失败'))}
      <div class="dis-hint">${esc(hint)}${err.raw_path ? ' 半截输出已留档：' + esc(err.raw_path) : ''}</div></div>`;
  } else if (s.status === 'cancelled') {
    box.innerHTML = '<div class="dis-hint">讨论已取消，没有生成需求文档。</div>';
  } else if (s.status === 'needs_decision' || s.status === 'rejected') {
    if (s.mode === 'requirements' && s.decision_card) {
      box.innerHTML = reqDecisionHTML(s);
    } else {
      const findings = s.findings || [];
      box.innerHTML = `<div class="dis-err">
          <b>${s.status === 'rejected' ? '构想被拒绝' : '待人工决策'}</b>：本轮没有生成需求文档。
          <div class="dis-hint">${esc(s.stage || '')}</div>
        </div>
        ${findings.length ? `<ul class="dis-findings">${findings.map(f => `<li>[${esc(f.severity || '')}] ${esc(f.req || '')} ${esc(f.defect || '')}${f.fix ? '<br><span class="dis-hint">建议：' + esc(f.fix) + '</span>' : ''}</li>`).join('')}</ul>` : ''}
        ${(s.trace || []).map(t => `<div class="trace-line">· ${esc(t)}</div>`).join('')}`;
    }
  } else if (s.status === 'done') {
    if (s.mode === 'requirements') {
      const doc = s.requirements || {};
      const meta = doc.requirements || s.requirements_meta || {};
      const ver = meta.version || 1;
      const decisions = meta.decisions || [];
      const acTotal = (doc.modules || []).reduce((n, m) => n + (m.acceptance || []).length, 0);
      const problems = s.contract_problems || [];
      const contractOk = !problems.length;
      box.innerHTML = `<div class="dis-done">
          <b>${contractOk ? '契约校验通过，需求文档待冻结' : '契约校验未通过'}
            v${ver}</b>：${(s.minutes || []).length} 条发言 ·
          ${(doc.modules || []).length} 个模块 · ${acTotal} 条验收 ·
          ${decisions.length} 条人工决策
          ${s.usage && s.usage.prompt_tokens ? `<span class="dis-usage">token ${s.usage.prompt_tokens}↑ ${s.usage.completion_tokens}↓</span>` : ''}
        </div>
        <div class="trace-line">· 门禁：无未关闭阻断批注 / ${acTotal} 条验收都写明了怎么验证 / 无待确认问题</div>
        <div class="trace-line">· 契约：${contractOk ? '通过（0 个冲突）'
          : `未通过（${problems.length} 个冲突）`}</div>
        ${problems.length ? `<div class="dis-err"><b>验收与规格路由冲突</b>：
          <ul class="dis-findings">${problems.map(p => `<li>${esc(p)}</li>`).join('')}</ul>
          <div class="dis-hint">点「让 AI 按冲突修订」把冲突回传给 AI；0 冲突后才允许冻结。</div>
        </div>` : ''}
        ${(s.trace || []).map(t => `<div class="trace-line">· ${esc(t)}</div>`).join('')}
        <div class="requirements-preview">
          <h3>${esc(doc.name || '需求文档')}</h3>
          <div class="panel-note">${esc(doc.summary || '')}</div>
          ${(doc.modules || []).map(m => `<section class="requirements-module">
            <b>${esc(m.name || '')} · ${esc(m.priority || 'P1')}</b>
            <p>${esc(m.goal || '')}</p>
            <ul>${(m.acceptance || []).map(a => `<li>${esc(a)}</li>`).join('')}</ul>
          </section>`).join('')}
          ${(doc.constraints || []).length ? `<b>全局约束</b><ul>
            ${doc.constraints.map(c => `<li>${esc(c)}</li>`).join('')}</ul>` : ''}
          ${decisions.length ? `<b>已确定的决策（${decisions.length}）</b><ul class="req-decisions">
            ${decisions.map(d => `<li><span class="req-choice">${esc(d.choice || '')}</span>
              <span class="dis-at">← ${esc(d.question || '')}（${esc(d.by || '人工')} ${esc(d.at || '')}）</span></li>`).join('')}
          </ul>` : ''}
          <details class="req-body"><summary>完整正文（Markdown，冻结内容）</summary>
            <div class="requirements-body">${esc(doc.body || '').replace(/\n/g, '<br>')}</div>
          </details>
        </div>
        <div class="dis-actions">
          ${contractOk
            ? `<button class="btn primary dis-freeze" onclick="freezeRequirements()">冻结为规格</button>`
            : `<button class="btn primary" onclick="reqNudgePM()">让 AI 按冲突修订</button>`}
          <button class="btn ghost" onclick="reopenRequirements()">重开再讨论</button>
          <span class="panel-note">${contractOk
            ? '冻结写进规格库 v' + ver + '；重开要写原因，只重审涉及的那几处'
            : '冲突未清零，冻结按钮已禁用；重开或让 AI 修订后重新校验'}</span>
        </div>`;
      log.appendChild(box);
      log.scrollTop = log.scrollHeight;
      return;
    }
    const fixes = s.fixes || [];
    box.innerHTML = `${consensusHTML(s)}<div class="dis-done">
        <b>讨论完成</b>：${(s.minutes || []).length} 条发言 → ${(s.tasks || []).length} 条任务
        ${s.usage && s.usage.prompt_tokens ? `<span class="dis-usage">token ${s.usage.prompt_tokens}↑ ${s.usage.completion_tokens}↓</span>` : ''}
      </div>
      ${(s.trace || []).map(t => `<div class="trace-line">· ${esc(t)}</div>`).join('')}
      ${fixes.length ? `<details class="dis-fixes"><summary>代码侧修正 ${fixes.length} 处</summary>`
        + fixes.map(f => `<div class="trace-line">· ${esc(f)}</div>`).join('') + '</details>' : ''}
      <div class="dis-actions">
        <button class="btn primary dis-apply" onclick="applyDiscussion()">就按这个编排生成工作流</button>
        ${(['blocked', 'partial'].indexOf((s.consensus || {}).status) >= 0 && !s.human_decision)
          ? `<button class="btn warn" onclick="decideDiscussion('accept')">接受当前清单</button>
             <button class="btn ghost" onclick="decideDiscussion('resume')">继续讨论分歧</button>` : ''}
        <span class="panel-note">生成后可继续在画布上手动调整</span>
      </div>`;
  }
  log.appendChild(box);
  log.scrollTop = log.scrollHeight;
}

/* 共识面板：谁同意、谁要改、谁有阻塞，以及人工介入了几次 */
function consensusHTML(s) {
  const c = s.consensus || {};
  const votes = (s.votes && s.votes.length) ? (s.votes[s.votes.length - 1].votes || []) : [];
  if (!votes.length && !c.status) return '';
  const chip = (label, stance) => `<span class="stance stance-${stance}">${esc(label)} · ${
    { agree: '同意', revise: '要改', block: '有阻塞' }[stance] || stance}</span>`;
  const humans = (s.humans || []).length;
  return `<div class="consensus-box">
    <div class="cons-head"><b>共识：${
      { reached: '已达成', adopted: '人工拍板采纳', partial: '部分同意', blocked: '有阻塞',
        none: '未表决' }[c.status] || c.status || '进行中'}</b>
      ${humans ? `<span class="panel-note">人工介入 ${humans} 次</span>` : ''}</div>
    <div class="stance-row">${votes.map(v => chip(v.label, v.stance)).join('')}</div>
    ${(c.unresolved || []).length
      ? `<div class="unresolved"><b>未解决</b>${c.unresolved.map(x =>
          `<div class="trace-line">· ${esc(x)}</div>`).join('')}</div>` : ''}
  </div>`;
}

function discussSayRowVisible() {
  const row = $('#discussSayRow');
  if (row) row.hidden = !app.discuss.sid;
}

async function sendDiscussSay() {
  const inp = $('#discussSay');
  const text = ((inp && inp.value) || '').trim();
  if (!text) { toast('先写一句要引导的话', true); return; }
  if (!app.discuss.sid) { toast('先开一场讨论', true); return; }
  const btn = $('#btnDiscussSay');
  if (btn) btn.disabled = true;
  try {
    const r = await api('/api/plan/' + encodeURIComponent(app.discuss.sid) + '/say',
                        { text: text });
    if (r.ok) {
      if (inp) inp.value = '';
      app.discuss.busy = true;
      pollDiscuss();
      toast('已插话：对口角色会在下一位回应');
    } else toast(r.message || '插话失败', true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function decideDiscussion(action) {
  if (!app.discuss.sid) return;
  const r = await api('/api/plan/' + encodeURIComponent(app.discuss.sid) + '/decide',
                      { action: action });
  if (!r.ok) { toast(r.message || '操作失败', true); return; }
  toast(action === 'accept' ? '已接受当前需求草案' : '已让相关角色继续讨论');
  refreshDiscuss();
}

function discussApplyButton() {
  return document.querySelector('.dis-apply');
}

function reqDecisionHTML(s) {
  const card = s.decision_card || {};
  const items = card.items || [];
  const humanItems = items.filter(it => it.kind !== 'contract');
  const counts = (s.gate || {}).counts || card.counts || {};
  const problems = s.contract_problems || card.contract_problems || [];
  const blockers = (card.blockers || []).filter(b => !problems.includes(b.detail || ''));
  const head = problems.length
    ? `<b>契约校验未通过</b>：仍有 ${problems.length} 个冲突未清零`
      + (humanItems.length ? `，另有 ${humanItems.length} 个门禁问题待答。` : '。')
    : `<b>待人工决策</b>：草案卡在 ${humanItems.length} 个问题上，`
      + '答完自动重跑门禁、够了就冻结。';
  return `<div class="dis-err">
      ${head}
      <div class="dis-hint">${esc(s.stage || '')}</div>
    </div>
    ${problems.length ? `<ul class="dis-findings contract-problems">${problems.map(p => `<li>${esc(p)}</li>`).join('')}</ul>` : ''}
    <div class="trace-line">· 门禁计数：未关闭阻断 ${counts.open_blocking || 0} · 验收缺验证 ${counts.acceptance_bad || 0}/${counts.acceptance_total || 0} · 待确认问题 ${counts.open_questions || 0}</div>
    ${blockers.length ? `<ul class="dis-findings">${blockers.slice(0, 12).map(b => `<li>${esc(b.detail || '')}</li>`).join('')}</ul>` : ''}
    ${humanItems.length ? `<div class="req-card">
      ${humanItems.map(it => `<div class="req-card-item" data-key="${esc(it.id)}">
        <div class="req-q"><code>${esc(it.id)}</code> ${esc(it.question || '')}
          ${it.level ? `<span class="req-level">${esc(it.level)}</span>` : ''}</div>
        ${(it.options || []).length ? `<select class="req-opt">
          <option value="">选择一种处理方式…</option>
          ${it.options.map(o => `<option value="${esc(o.label || '')}">${esc(o.label || '')}${o.impact ? '（' + esc(o.impact) + '）' : ''}</option>`).join('')}
        </select>` : ''}
        <input class="req-free" type="text"
               placeholder="${esc(it.default ? '默认：' + it.default : '写清你的决定，会写进需求文档的决策记录')}">
      </div>`).join('')}
    </div>` : '<div class="panel-note">没有待答的门禁问题；先处理契约冲突或让 AI 再修一轮。</div>'}
    ${(card.overflow && card.overflow.comments) ? `<div class="dis-hint">卡片只列了前 ${items.length} 项，另外还有 ${card.overflow.comments} 条同类阻断没展开；可以逐条改，也可以直接接受剩余风险。</div>` : ''}
    <div class="dis-actions">
      ${humanItems.length ? `<button class="btn primary" onclick="reqSubmitDecisions()">提交决策并重跑门禁</button>` : ''}
      ${humanItems.some(it => it.default) ? `<button class="btn" onclick="reqAcceptDefaults()"
        title="所有带建议默认值的问题都按默认值接受，只留下没有默认值的让你逐条定">按默认值接受可接受的</button>` : ''}
      ${humanItems.length ? `<button class="btn ghost" onclick="reqAcceptRisk()"
        title="把还开着的阻断项一次接受为已知风险，写进决策记录后重跑门禁">接受剩余风险并继续</button>` : ''}
      <button class="btn ghost" onclick="reqNudgePM()">${problems.length ? '让 AI 按冲突修订' : '让产品经理再改一轮'}</button>
      <span class="panel-note">阻断项只有两条路：改掉，或你拍板；契约冲突必须修订到 0 才允许冻结</span>
    </div>`;
}

async function reqAcceptRisk() {
  const sid = app.discuss.sid;
  if (!sid) return;
  const note = window.prompt('为什么可以接受这些风险？（会写进需求文档的决策记录）', '');
  if (note === null) return;
  const r = await api('/api/plan/' + encodeURIComponent(sid) + '/decide',
                      { accept_risk: true, note: (note || '').trim() });
  if (!r.ok) { toast(r.message || '接受风险失败', true); return; }
  toast(r.message || '已接受剩余风险');
  refreshDiscuss();
}

async function reqAcceptDefaults() {
  const sid = app.discuss.sid;
  if (!sid) return;
  const r = await api('/api/plan/' + encodeURIComponent(sid) + '/decide',
                      { accept_defaults: true });
  if (!r.ok) { toast(r.message || '没有可接受的默认值', true); return; }
  toast(r.message || '已按默认值接受');
  refreshDiscuss();
}

async function reqSubmitDecisions() {
  const sid = app.discuss.sid;
  if (!sid) return;
  const nodes = document.querySelectorAll('.req-card-item');
  const answers = [];
  let missing = 0;
  nodes.forEach(node => {
    const key = node.getAttribute('data-key') || '';
    const sel = node.querySelector('.req-opt');
    const free = node.querySelector('.req-free');
    const picked = (sel && sel.value) || '';
    const typed = (free && free.value.trim()) || '';
    const choice = picked || typed;
    if (!choice) { missing += 1; return; }
    answers.push({ id: key, choice: choice, note: picked && typed ? typed : '' });
  });
  if (missing) { toast(`还有 ${missing} 个问题没回答`, true); return; }
  const r = await api('/api/plan/' + encodeURIComponent(sid) + '/decide', { answers });
  if (!r.ok) { toast(r.message || '提交失败', true); return; }
  toast(r.message || '已提交决策');
  refreshDiscuss();
}

async function reqNudgePM() {
  const sid = app.discuss.sid;
  if (!sid) return;
  if (app.discuss.busy) { toast('讨论仍在进行，请稍候', true); return; }
  const text = window.prompt('要产品经理怎么改？（会作为最高优先级要求参与收口）', '');
  if (!text || !text.trim()) return;
  const r = await api('/api/plan/' + encodeURIComponent(sid) + '/say',
                      { text: text.trim() });
  if (!r.ok) { toast(r.message || '提交失败', true); return; }
  toast('已交给产品经理重新收口');
  app.discuss.busy = true;
  syncDiscussUI();
  pollDiscuss();
}

async function freezeRequirements() {
  const sid = app.discuss.sid;
  if (!sid) return;
  const btn = document.querySelector('.dis-freeze') || $('#btnRequirementsToSpec');
  if (btn) { btn.disabled = true; btn.textContent = '写入中…'; }
  try {
    const r = await api('/api/plan/' + encodeURIComponent(sid), {});
    if (!r.ok) {
      const errs = Array.isArray(r.errors) ? r.errors : [];
      const msg = (r.message || '冻结失败') + (errs.length ? '：' + errs.join('；') : '');
      const note = $('#importNote');
      if (note) note.textContent = msg;
      toast(msg, true);
      refreshDiscuss();
      return;
    }
    if (r.spec && r.spec.id) app.discuss.specId = r.spec.id;
    toast(r.message || '已冻结为规格');
    await loadSpecs(r.spec && r.spec.id);
    closeSpec();
    $('#importNote').textContent = r.message || '需求文档已冻结进规格库';
  } catch (e) {
    toast('冻结失败：' + (e && e.message ? e.message : e), true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '冻结为规格'; }
  }
}

async function reopenRequirements() {
  const sid = app.discuss.sid;
  const session = app.discuss.session;
  if (!sid || !session) return;
  if (app.discuss.busy) { toast('讨论仍在进行，请稍候', true); return; }
  const reason = window.prompt('为什么要重开？（写清哪条不对、要改成什么）', '');
  if (!reason || !reason.trim()) return;
  const specId = app.discuss.specId || session.spec_id || '';
  if (specId) {
    try {
      await api('/api/specs/' + encodeURIComponent(specId) + '/reopen',
                { reason: reason.trim() });
    } catch (e) { /* 规格库没写成功也继续重开讨论 */ }
  }
  const r = await api('/api/plan/' + encodeURIComponent(sid) + '/say',
                      { text: reason.trim() });
  if (!r.ok) { toast(r.message || '重开失败', true); return; }
  toast('已重开：产品经理按你的原因重新收口，门禁重跑');
  app.discuss.busy = true;
  syncDiscussUI();
  pollDiscuss();
}

// 兼容老按钮的 onclick（index.html 里的「冻结为规格」）
function applyDiscussionRequirements() {
  freezeRequirements();
}

async function applyDiscussion() {
  if (!app.discuss.sid) return;
  const btn = discussApplyButton();
  if (btn) { btn.disabled = true; btn.textContent = '生成中…'; }
  const template = ($('#selSpecTemplate') || {}).value || app.specTemplate || 'default';
  try {
    const r = await api('/api/plan/' + encodeURIComponent(app.discuss.sid), { template });
    if (!r.ok) {
      toast(r.message || '生成失败', true);
      if (btn) { btn.disabled = false; btn.textContent = '就按这个编排生成工作流'; }
      return;
    }
    if (app.preview) {
      app.preview = null;
      app.mode = app.previewMode || 'view';
      app.defKey = '';
      clearTasks();
    }
    app.tasks = r.tasks || [];
    app.specTemplate = template;
    await loadEditor();
    closeSpec();
    await refresh();
    syncSpecTemplate();
    const d = r.discussion || {};
    setFoot(`已按 AI 讨论结果编排 ${(r.tasks || []).length} 条任务 · ${d.minutes || 0} 条发言 · `
      + `${r.stats.nodes} 节点 / ${r.stats.edges} 边`);
    toast('已按讨论结果生成工作流草稿');
  } catch (e) {
    toast('生成失败：' + (e && e.message ? e.message : e), true);
    if (btn) { btn.disabled = false; btn.textContent = '就按这个编排生成工作流'; }
  }
}

async function stopDiscuss() {
  if (!app.discuss.sid) return;
  try {
    await api('/api/plan/' + encodeURIComponent(app.discuss.sid) + '/cancel', {});
    toast('已请求停止讨论');
  } catch (e) { /* 忽略：下次轮询会拿到最终状态 */ }
}

/* ================================================================ 运行产物 */
function currentRunId() {
  return (app.run && app.run.run_id) || app.runId || null;
}

function renderFileBadge() {
  const badge = $('#fileCount');
  if (!badge) return;
  const n = ((app.run && app.run.artifacts) || []).length;
  badge.textContent = n;
}

/* ================================================================ 问题诊断 */
function updateDiagBadge(summary) {
  const badge = $('#diagCount');
  if (!badge) return;
  const total = Number((summary && summary.total) || 0);
  badge.textContent = total;
  badge.classList.toggle('diag-hot', !!((summary && summary.critical) > 0));
}

function diagSeverityLabel(sev) {
  return ({ critical: '阻塞', warning: '注意', info: '提示' }[sev] || '提示');
}

function diagCategoryLabel(cat) {
  return ({
    contract: '规范契约', node: '节点阻塞', retry: '重复失败',
    test: '测试证据', acceptance: '验收覆盖', deliverable: '交付成果',
    run: '运行状态'
  }[cat] || cat || '运行检查');
}

function renderRunDiagnosis(r) {
  const list = $('#diagList'), hint = $('#diagHint');
  if (!list) return;
  const s = r.summary || {};
  const findings = r.findings || [];
  const fixed = Array.isArray(r.fixed) ? r.fixed : [];
  updateDiagBadge(s);
  const bits = [];
  if (findings.length) bits.push(`共 ${findings.length} 个开放问题`);
  if (fixed.length) bits.push(`待核验 ${fixed.length}`);
  if (s.resolved) bits.push(`已核销 ${s.resolved}`);
  if (s.unresolved) bits.push(`未解决 ${s.unresolved}`);
  if (s.regressed) bits.push(`回归 ${s.regressed}`);
  if (hint) {
    hint.textContent = bits.length
      ? bits.join(' · ') + ` · 阻塞 ${s.critical || 0} · 注意 ${s.warning || 0} · 提示 ${s.info || 0}`
      : '未发现开放问题，也没有待核验项';
  }
  let html = '';
  if (!findings.length) {
    html = `<div class="diag-empty"><b>${fixed.length ? `有 ${fixed.length} 个问题等待核验` : '没有需要处理的问题'}</b>
      <span>${fixed.length ? '问题已从诊断列表消失，但还没有拿到客观通过证据。' : '契约、节点、测试证据与交付检查均未发现异常。'}</span></div>`;
  } else {
    html = findings.map(f => {
      const sev = f.severity || 'info';
      const meta = [
        diagCategoryLabel(f.category),
        f.status === 'regressed' ? '回归' : (f.status === 'unresolved' ? '修复后仍失败' : ''),
        f.error_code ? f.error_code : '',
        (Number(f.occurrences) > 1 ? `出现 ${f.occurrences} 次` : ''),
        f.first_seen ? ('首次发现 ' + String(f.first_seen).slice(0, 19).replace('T', ' ')) : ''
      ].filter(Boolean).join(' · ');
      const actions = (f.fix_actions || []).map(a =>
        `<button type="button" class="diag-fix" data-node-id="${esc(a.node_id || '')}" data-rollback="${a.rollback ? '1' : '0'}" data-feedback="${esc(a.feedback || '')}">${esc(a.label || '修复')}</button>`
      ).join('');
      return `<article class="diag-card ${esc(sev)}">
        <div class="diag-card-head">
          <span class="diag-sev ${esc(sev)}">${esc(diagSeverityLabel(sev))}</span>
          ${f.status && f.status !== 'open' ? `<span class="diag-status ${esc(f.status)}">${esc(f.status === 'regressed' ? '回归' : '未解决')}</span>` : ''}
          ${f.node_id ? `<button type="button" class="diag-node" data-node-id="${esc(f.node_id)}">${esc(f.node_id)}</button>` : ''}
          <b>${esc(f.title || '')}</b>
        </div>
        ${f.detail ? `<div class="diag-detail">${esc(f.detail)}</div>` : ''}
        ${f.evidence ? `<div class="diag-evidence"><span>证据</span>${esc(f.evidence)}</div>` : ''}
        ${f.suggestion ? `<div class="diag-suggestion"><span>建议</span>${esc(f.suggestion)}</div>` : ''}
        ${actions ? `<div class="diag-actions">${actions}</div>` : ''}
        <div class="diag-meta">${esc(meta)}</div>
      </article>`;
    }).join('');
  }
  if (fixed.length) {
    html += `<details class="diag-fixed">
      <summary>等待核验的问题（${fixed.length}）</summary>
      ${fixed.map(f => `<div class="diag-resolved-row">
        <span>${esc(f.title || '')}${f.node_id ? ` · ${esc(f.node_id)}` : ''}${f.pending_reason ? ` · ${esc(f.pending_reason)}` : ''}</span>
        <em>待核验</em>
      </div>`).join('')}
    </details>`;
  }
  if (Array.isArray(r.resolved) && r.resolved.length) {
    html += `<details class="diag-resolved">
      <summary>已核销问题（${r.resolved.length}）</summary>
      ${r.resolved.map(f => `<div class="diag-resolved-row">
        <span>${esc(f.title || '')}${f.closed_evidence ? ` · ${esc(f.closed_evidence)}` : ''}</span>
        <em>${esc(String(f.closed_at || f.resolved_at || '').slice(0, 19).replace('T', ' '))}</em>
      </div>`).join('')}
    </details>`;
  }
  list.innerHTML = html;
  list.querySelectorAll('.diag-node').forEach(btn => {
    btn.onclick = () => focusNodeById(btn.dataset.nodeId || '');
  });
  list.querySelectorAll('.diag-fix').forEach(btn => {
    btn.onclick = () => doDiagnosisFix(btn);
  });
}

let diagRequestSeq = 0;
async function loadRunDiagnosis(silent) {
  const list = $('#diagList'), hint = $('#diagHint');
  const rid = currentRunId();
  if (!rid) {
    diagRequestSeq++;
    updateDiagBadge({});
    if (list) list.innerHTML = '<div class="empty">还没有运行</div>';
    if (hint) hint.textContent = '启动运行后检查契约、阻塞节点、测试证据与交付缺口';
    return;
  }
  const seq = ++diagRequestSeq;
  if (!silent && list) list.innerHTML = '<div class="empty">检查中…</div>';
  try {
    const r = await getJSON('/api/runs/' + encodeURIComponent(rid) + '/diagnose');
    if (seq !== diagRequestSeq) return;   // 已有更新的一次请求，丢弃旧结果
    const pane = $('#paneDiagnosis');
    updateDiagBadge(r.summary || {});
    if (!silent || (pane && !pane.hidden)) renderRunDiagnosis(r);
  } catch (e) {
    if (seq !== diagRequestSeq) return;
    if (!silent && list) {
      list.innerHTML = '<div class="empty">诊断失败：' + esc(e && e.message ? e.message : e) + '</div>';
    }
  }
}

async function loadRunFiles() {
  const list = $('#fileList'), hint = $('#filesHint');
  const rid = currentRunId();
  if (!rid) { list.innerHTML = '<div class="empty">还没有运行</div>'; return; }
  list.innerHTML = '<div class="empty">加载中…</div>';
  try {
    const r = await getJSON('/api/runs/' + encodeURIComponent(rid) + '/files');
    const files = r.files || [];
    const art = {};
    (r.artifacts || []).forEach(a => art[a.path] = a);
    if (!files.length) {
      list.innerHTML = '<div class="empty">这次运行还没有落盘文件'
        + (app.run.mode === 'llm' ? '' : '（当前是模拟模式，配置模型后才有真实产物）') + '</div>';
      hint.textContent = '工作区：' + (r.workspace || '未创建');
      return;
    }
    hint.textContent = `${files.length} 个文件 · 工作区 ${r.workspace || '—'}`;
    list.innerHTML = files.map(f => `
      <div class="file-row" onclick="openRunFile('${esc(f.path)}')" title="${esc(f.path)}">
        <span class="fr-path">${esc(f.path)}</span>
        ${art[f.path] ? '<span class="fr-badge">产物</span>' : ''}
        <span class="fr-size">${fmtBytes(f.bytes)}</span>
      </div>`).join('');
  } catch (e) {
    list.innerHTML = '<div class="empty">读取失败：' + esc(e && e.message ? e.message : e) + '</div>';
  }
}

function fmtBytes(n) {
  n = n || 0;
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1024 / 1024).toFixed(1) + ' MB';
}

async function openRunFile(path) {
  const rid = currentRunId();
  if (!rid) return;
  const view = $('#fileView');
  try {
    const r = await getJSON('/api/runs/' + encodeURIComponent(rid)
      + '/file?path=' + encodeURIComponent(path));
    if (!r.ok && r.error) { toast(r.error, true); return; }
    $('#fileViewPath').textContent = path + (r.truncated ? '（已截断）' : '');
    $('#fileViewBody').textContent = r.content || '';
    view.hidden = false;
  } catch (e) {
    toast('打开文件失败：' + (e && e.message ? e.message : e), true);
  }
}

function closeFileView() { $('#fileView').hidden = true; }

function syncLiveClocks() {
  if (!app.run || app.frozen) return;
  $('#runClock').textContent = fmtClock(liveRunElapsed());
  app.nodes.forEach(n => {
    const g = app.nodeEls && app.nodeEls[n.id];
    if (g && g.__dur && n.status === 'RUNNING') {
      g.__dur.textContent = fmtDur(liveNodeDuration(n));
    }
  });
  document.querySelectorAll('[data-node-duration]').forEach(el => {
    const n = app.nodeById && app.nodeById[el.dataset.nodeDuration];
    if (n && n.status === 'RUNNING') {
      el.textContent = fmtDur(liveNodeDuration(n));
    }
  });
}

/* ================================================================ 成果展示 */
function deliverPlain(x) {
  if (x == null) return '';
  if (typeof x === 'string') return x;
  if (typeof x === 'object') return x.text || x.id || x.message || JSON.stringify(x);
  return String(x);
}

function deliverModal() {
  const dlg = $('#deliverDialog');
  if (!dlg) return null;
  if (!dlg.open) {
    try {
      if (typeof dlg.showModal === 'function') dlg.showModal();
      else dlg.setAttribute('open', '');
    } catch (e) { dlg.setAttribute('open', ''); }
  }
  return dlg;
}

async function openDeliver(runId) {
  const rid = runId || currentRunId();
  if (!rid) { toast('还没有运行，先启动一次工作流'); return; }
  // 切换查看的运行/历史时，旧服务引用不能阻止新运行自动启动试用服务
  app.deliverServe = null;
  deliverModal();
  $('#deliverTitle').textContent = '成果展示';
  $('#deliverStatus').textContent = '加载中';
  $('#deliverStatus').dataset.state = 'pending';
  $('#deliverSub').textContent = rid;
  $('#deliverNote').hidden = true;
  $('#deliverStage').innerHTML = '<div class="empty">正在整理交付成果…</div>';
  try {
    const m = await getJSON('/api/runs/' + encodeURIComponent(rid) + '/deliverable');
    if (m.error) throw new Error(m.error);
    app.deliver = m;
    renderDeliver(m);
    await checkDeliverService();
    if (m.ready && m.service_preview && !app.deliverServe) {
      await startDeliverServe();
    }
  } catch (e) {
    $('#deliverStage').innerHTML = '<div class="empty">加载成果失败：'
      + esc(e && e.message ? e.message : e) + '</div>';
  }
}

function closeDeliver() {
  const dlg = $('#deliverDialog');
  if (!dlg) return;
  if (dlg.open && typeof dlg.close === 'function') dlg.close();
  else dlg.removeAttribute('open');
}

function syncDeliverOpenTab(m, servedUrl) {
  const openTab = $('#deliverOpenTab');
  if (!openTab) return;
  const runnable = !!(m && (m.kind === 'python' || m.kind === 'node'));
  const url = servedUrl || (m && m.preview_url) || '';
  // 可启动项目在服务真正跑起来之前不要展示“新窗口打开”，
  // 否则会打开静态源码预览而不是后端已启动的完整应用。
  const visible = !!url && (!runnable || !!servedUrl);
  openTab.hidden = !visible;
  openTab.href = url || '#';
}

function renderDeliver(m) {
  $('#deliverStatus').textContent = m.ready ? '可试用' : '未就绪';
  $('#deliverStatus').dataset.state = m.ready ? 'ready' : 'pending';
  $('#deliverSub').textContent = [m.run_id, m.requirement || '未命名需求',
    (m.file_count || 0) + ' 个交付文件'].join(' · ');
  syncDeliverOpenTab(m, '');
  $('#deliverDownload').href = m.download_url || '#';
  const note = $('#deliverNote');
  if (!m.ready) {
    note.hidden = false;
    note.textContent = m.not_ready_reason || (m.status === 'FAILED'
      ? '本次运行未通过（运行失败）。下面仅供查看当前工作区内容；在线试用在测试全部通过后开放。'
      : `运行尚未成功结束（当前状态：${m.status || '未知'}）。测试全部通过后即可在此试用完整成果。`);
  } else {
    note.hidden = true;
    note.textContent = '';
  }
  renderDeliverStage(m);
  renderDeliverUsage(m);
  renderDeliverTests(m);
  renderDeliverFiles(m);
  showDeliverTab('usage');
}

function renderDeliverStage(m) {
  const stage = $('#deliverStage');
  syncDeliverOpenTab(m, '');
  if (m.kind === 'web' && m.preview_url && m.ready) {
    stage.innerHTML = `<div class="deliver-web-bar">
        <span class="panel-note">在线预览 · ${esc(m.web_entry)}</span>
        <button class="btn sm ghost" type="button" onclick="reloadDeliverPreview()">重新加载</button>
      </div>
      <iframe class="deliver-frame" id="deliverFrame" title="成果预览" src="${esc(m.preview_url)}"
        sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-modals allow-downloads"></iframe>`;
    return;
  }
  if (m.kind === 'python' || m.kind === 'node') {
    const runner = m.kind === 'python' ? 'python' : 'node';
    const blocked = !m.ready ? (m.not_ready_reason || '运行成功后才能试运行')
      : (m.kind === 'node' && !m.node_available ? '本机未找到 node，无法试运行' : '');
    const dis = blocked ? ' disabled' : '';
    stage.innerHTML = `<div class="deliver-console">
        <div class="deliver-console-head"><b>试运行</b>
          <span class="panel-note">${esc(blocked || '短命令试运行，10 秒超时；常驻 Web 服务请用下方“启动服务并在线预览”')}</span></div>
        <div class="deliver-cmd-row">
          <code class="deliver-cmd">${esc(runner + ' ' + (m.entry || ''))}</code>
          <input class="deliver-args" id="deliverArgs" placeholder="可选参数，如 --name 张三" autocomplete="off"${dis}>
          <button class="btn sm primary" type="button" id="btnDeliverRun" onclick="runDeliverCli()"${dis}>运行</button>
        </div>
        <div class="deliver-cmd-row" style="margin-top:8px">
          <button class="btn sm" type="button" id="btnDeliverServe" onclick="startDeliverServe()"${dis}>启动服务并在线预览</button>
          <span class="panel-note">${esc(blocked || '后台启动入口、自动识别本机端口，并在下方直接嵌入页面')}</span>
        </div>
        <pre class="deliver-out" id="deliverOut">${esc(blocked || '点击「运行」查看短命令输出，或点击「启动服务并在线预览」体验 Web 服务')}</pre>
      </div>`;
    return;
  }
  if (m.kind === 'web') {
    stage.innerHTML = '<div class="empty">网页项目尚未就绪（运行成功且测试全部通过后可在线预览）。<br>可在右侧「交付文件」查看源码。</div>';
    return;
  }
  stage.innerHTML = `<div class="empty">这个运行没有可在线体验的入口（没有 index.html 或可执行的命令行程序）。<br>可在右侧「交付文件」查看源码，或下载交付包。</div>`;
}

function reloadDeliverPreview() {
  const frame = $('#deliverFrame');
  if (!frame) return;
  const base = (app.deliver && app.deliver.preview_url)
    || frame.getAttribute('src') || '';
  if (!base) return;
  frame.setAttribute('src', base + (base.includes('?') ? '&' : '?') + '_t=' + Date.now());
}

function renderDeliverUsage(m) {
  const pane = $('#deliverPaneUsage');
  const kindLabel = { web: '网页应用', python: '命令行程序（Python）',
    node: '命令行程序（Node.js）', other: '源码包' }[m.kind] || '源码包';
  const totals = m.totals || {};
  const cmds = (m.commands || []).map(c => `<div class="deliver-cmd-line">
      <code>${esc(c)}</code>
      <button class="btn sm ghost" type="button" onclick="copyDeliverText(this)" data-copy="${esc(c)}">复制</button>
    </div>`).join('');
  const readme = m.readme_text
    ? `<pre class="deliver-readme">${esc(m.readme_text)}</pre>`
    : '<div class="empty">没有 README</div>';
  pane.innerHTML = `
    <div class="deliver-meta">
      <div class="deliver-meta-row"><span>交付形态</span><b>${esc(kindLabel)}</b></div>
      <div class="deliver-meta-row"><span>程序入口</span><b class="mono">${esc(m.entry || '—')}</b></div>
      <div class="deliver-meta-row"><span>测试结果</span><b>${totals.passed || 0} 通过 / ${totals.failed || 0} 失败 / ${totals.skipped || 0} 跳过</b></div>
    </div>
    <div class="deliver-section-title">启动方式</div>
    ${cmds || '<div class="empty">没有识别到启动命令</div>'}
    <div class="deliver-section-title">README${m.readme ? ' · ' + esc(m.readme) : ''}</div>
    ${readme}`;
}

function renderDeliverTests(m) {
  const pane = $('#deliverPaneTests');
  const totals = m.totals || {};
  const tests = (m.tests || []).map(t => {
    const st = String(t.status || '').toLowerCase();
    const cases = (t.cases || []).map(c => {
      const cs = String(c.status || '').toLowerCase();
      const mark = cs === 'passed' ? '✓' : (cs === 'skipped' ? '–' : '✗');
      return `<div class="deliver-case" data-status="${esc(cs)}">
        <span>${mark}</span>
        <span>${esc(c.acceptance_id || '')} ${esc(c.id || '')}
          ${c.detail ? '<div class="deliver-case-detail">' + esc(c.detail) + '</div>' : ''}</span>
      </div>`;
    }).join('');
    const uncovered = (t.uncovered || []).map(deliverPlain).join('；');
    return `<div class="deliver-test-card">
      <div class="deliver-test-head"><b>${esc(t.node_id || '')} ${esc(t.name || '')}</b>
        <span class="deliver-test-state" data-status="${esc(st)}">${esc(t.status || '—')}</span></div>
      <div class="deliver-test-stats">通过 ${t.passed || 0} · 失败 ${t.failed || 0} · 跳过 ${t.skipped || 0}
        ${t.command ? ' · <code>' + esc(t.command) + '</code>' : ''}</div>
      ${uncovered ? `<div class="deliver-test-warn">未覆盖验收：${esc(uncovered)}</div>` : ''}
      ${(t.manual_pending || []).length ? `<div class="deliver-test-warn">待人工/浏览器验证：
        ${(t.manual_pending || []).map(x => esc(x.acceptance_id || '') + ' ' + esc(x.case_id || '')).join('；')}</div>` : ''}
      ${cases ? `<details class="deliver-cases"><summary>用例明细（${(t.cases || []).length}）</summary>${cases}</details>` : ''}
    </div>`;
  }).join('');
  const acc = (m.acceptance || []).map(a => {
    const st = a.status || 'missing';
    const labels = { passed: '通过', failed: '未通过', skipped: '仅跳过',
      missing: '未覆盖', manual: '待人工验证' };
    return `<div class="deliver-ac" data-status="${esc(st)}">
      <span class="deliver-ac-id">${esc(a.node_id || '')} ${esc(a.id || '')}</span>
      <span class="deliver-ac-text">${esc(a.text || '')}</span>
      <span class="deliver-ac-state">${labels[st] || esc(st)}</span>
    </div>`;
  }).join('');
  pane.innerHTML = `
    <div class="deliver-summary">
      <b>${totals.passed || 0}</b> 通过 ·
      <b>${totals.failed || 0}</b> 失败 ·
      <b>${totals.skipped || 0}</b> 跳过
      ${totals.manual_pending ? ` · <b>${totals.manual_pending}</b> 待人工验证` : ''}
      ${totals.collect_errors ? ` · <b>${totals.collect_errors}</b> 收集错误` : ''}
    </div>
    ${(m.manual_pending || []).length ? `<div class="deliver-test-warn">以下验收由浏览器/人工验证，自动测试已跳过，请部署后人工确认：
      ${(m.manual_pending || []).map(x => `<div>${esc(x.node_id || '')} ${esc(x.acceptance_id || '')}：${esc(x.case_id || '')}${x.detail ? ' — ' + esc(x.detail) : ''}</div>`).join('')}</div>` : ''}
    <div class="deliver-section-title">测试单元（${(m.tests || []).length}）</div>
    ${tests || '<div class="empty">没有测试记录</div>'}
    <div class="deliver-section-title">验收条款覆盖（${(m.acceptance || []).length}）</div>
    ${acc || '<div class="empty">没有验收条款</div>'}`;
}

function renderDeliverFiles(m) {
  const list = $('#deliverFileList');
  const view = $('#deliverFileView');
  if (view) view.hidden = true;
  list.innerHTML = (m.files || []).map(f => `<div class="file-row" onclick="openDeliverFile('${esc(f.path)}')" title="${esc(f.path)}">
      <span class="fr-path">${esc(f.path)}</span>
      <span class="fr-size">${fmtBytes(f.size || 0)}</span>
    </div>`).join('') || '<div class="empty">没有交付文件</div>';
}

function showDeliverTab(name) {
  $$('.deliver-tab').forEach(t => t.classList.toggle('active', t.dataset.dtab === name));
  const map = { usage: '#deliverPaneUsage', tests: '#deliverPaneTests', files: '#deliverPaneFiles' };
  Object.keys(map).forEach(k => {
    const pane = $(map[k]);
    if (pane) pane.hidden = k !== name;
  });
}

async function openDeliverFile(path) {
  const rid = (app.deliver && app.deliver.run_id) || currentRunId();
  if (!rid) return;
  try {
    const r = await getJSON('/api/runs/' + encodeURIComponent(rid)
      + '/file?path=' + encodeURIComponent(path));
    if (!r.ok && r.error) { toast(r.error, true); return; }
    $('#deliverFilePath').textContent = path + (r.truncated ? '（已截断）' : '');
    $('#deliverFileBody').textContent = r.content || '';
    $('#deliverFileView').hidden = false;
  } catch (e) {
    toast('打开文件失败：' + (e && e.message ? e.message : e), true);
  }
}

function closeDeliverFile() {
  const view = $('#deliverFileView');
  if (view) view.hidden = true;
}

async function runDeliverCli() {
  const m = app.deliver;
  const rid = (m && m.run_id) || currentRunId();
  if (!m || !rid) return;
  const btn = $('#btnDeliverRun');
  const out = $('#deliverOut');
  if (!out) return;
  const args = ($('#deliverArgs') && $('#deliverArgs').value) || '';
  if (btn) btn.disabled = true;
  out.textContent = '运行中…';
  out.dataset.state = 'running';
  try {
    const r = await api('/api/runs/' + encodeURIComponent(rid) + '/execute',
      { entry: m.entry, args: args, timeout: 10 });
    if (!r.ok) {
      out.textContent = '无法运行：' + (r.message || '未知错误');
      out.dataset.state = 'err';
      return;
    }
    const parts = [];
    if (r.command) parts.push('$ ' + r.command.map(String).join(' '));
    if (r.timed_out) parts.push('⚠ ' + (r.message || '运行超时'));
    if (r.stdout) parts.push(r.stdout.replace(/\n$/, ''));
    if (r.stderr) parts.push('[stderr]\n' + r.stderr.replace(/\n$/, ''));
    if (!r.stdout && !r.stderr) parts.push('（无输出）');
    parts.push(`退出码：${r.exit_code == null ? '—' : r.exit_code} · 用时 ${r.duration_ms || 0} ms`);
    out.textContent = parts.join('\n');
    out.dataset.state = (r.exit_code === 0 && !r.timed_out) ? 'ok' : 'err';
  } catch (e) {
    out.textContent = '请求失败：' + (e && e.message ? e.message : e);
    out.dataset.state = 'err';
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function checkDeliverService() {
  const m = app.deliver;
  if (!m || !m.run_id || (m.kind !== 'python' && m.kind !== 'node')) return;
  try {
    const s = await getJSON('/api/runs/' + encodeURIComponent(m.run_id) + '/service');
    if (s && s.running && s.url) {
      app.deliverServe = { run_id: m.run_id, url: s.url, port: s.port };
      renderDeliverServed(s);
    } else {
      app.deliverServe = null;
    }
  } catch (e) { /* 旧版本后端没有此接口时保持普通控制台 */ }
}

function renderDeliverServed(s) {
  const stage = $('#deliverStage');
  if (!stage) return;
  const url = s.url || '';
  const apiOnly = !!(app.deliver && app.deliver.api_only);
  const openUrl = apiOnly ? (url.replace(/\/$/, '') + '/api/health') : url;
  syncDeliverOpenTab(app.deliver, openUrl);
  const preview = apiOnly
    ? `<div class="empty">该项目是纯 API 服务，没有网页首页。<br>
        服务已启动，可以打开 <a href="${esc(openUrl)}" target="_blank" rel="noopener">/api/health</a> 检查健康状态，
        或按右侧 README 用 curl 调用接口。</div>`
    : `<iframe class="deliver-frame" title="成果在线试用" src="${esc(url)}"
        sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-modals allow-downloads"></iframe>`;
  stage.innerHTML = `<div class="deliver-web-bar">
      <span class="panel-note">服务已启动 · ${esc(openUrl)}</span>
      <button class="btn sm ghost" type="button" data-url="${esc(openUrl)}" onclick="openDeliverServed(this)">新窗口打开</button>
      <button class="btn sm ghost" type="button" onclick="stopDeliverServe()">停止服务</button>
    </div>
    ${preview}
    <pre class="deliver-out" id="deliverOut">${esc((s.log || '').trim() || '服务已启动')}</pre>`;
}

function openDeliverServed(btn) {
  const url = (btn && btn.dataset && btn.dataset.url) || '';
  if (url) window.open(url, '_blank', 'noopener');
}

async function startDeliverServe() {
  const m = app.deliver;
  const rid = (m && m.run_id) || currentRunId();
  if (!m || !rid) return;
  const btn = $('#btnDeliverServe');
  const out = $('#deliverOut');
  if (btn) btn.disabled = true;
  if (out) {
    out.textContent = '正在启动服务（最多等待 10 秒识别本机地址）…';
    out.dataset.state = 'running';
  }
  const args = ($('#deliverArgs') && $('#deliverArgs').value) || '';
  try {
    const r = await api('/api/runs/' + encodeURIComponent(rid) + '/service',
      { entry: m.entry, args: args }, 'POST');
    if (!r.ok) {
      if (out) {
        out.textContent = '启动失败：' + (r.message || '未知错误') + (r.log ? '\n' + r.log : '');
        out.dataset.state = 'err';
      }
      if (btn) btn.disabled = false;
      return;
    }
    app.deliverServe = { run_id: rid, url: r.url, port: r.port };
    renderDeliverServed(r);
  } catch (e) {
    if (out) {
      out.textContent = '请求失败：' + (e && e.message ? e.message : e);
      out.dataset.state = 'err';
    }
    if (btn) btn.disabled = false;
  }
}

async function stopDeliverServe() {
  const m = app.deliver;
  const rid = (m && m.run_id) || currentRunId();
  if (!rid) return;
  try {
    await api('/api/runs/' + encodeURIComponent(rid) + '/service/stop', {}, 'POST');
  } catch (e) { /* 即使请求失败也恢复控制台 */ }
  app.deliverServe = null;
  if (app.deliver) renderDeliverStage(app.deliver);
  toast('服务已停止');
}

function copyDeliverText(btn) {
  const text = (btn && btn.dataset && btn.dataset.copy) || '';
  const done = () => toast('已复制：' + text);
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done, () => fallbackDeliverCopy(text));
  } else {
    fallbackDeliverCopy(text);
  }
}

function fallbackDeliverCopy(text) {
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    document.body.removeChild(ta);
    toast('已复制');
  } catch (e) {
    toast('复制失败，请手动选中复制', true);
  }
}

(async function boot() {
  bindUI();
  bindCanvas();
  await loadEditor();
  await loadTemplates();
  await refresh();
  if (!app.settings) loadSettings();
  loadAIs();
  connect();
  setInterval(syncLiveClocks, 500);
})();
