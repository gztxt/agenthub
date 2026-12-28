/* 26-tokenmon.js —— Token 监控信息看板（v0.13.262，2026-12-23 用户令）
   主账 token-monitor（导出文件 / 自建 Hub，会话全量含 cacheRead）；
   网关账 magpie usage --csv（逐调用 in+out，cache_read 单列），记录重叠禁止相加。
   口径：agents / tools / models 三视图恒取主账同源拆分，份额分母恒为 totals[scope].tokens；
   cost 取 cost_<scope>，缺值记 0 不回退累计；未接入如实空态不画零用量。
   纪律：模块级只用 var，交互全走 data-tm* + 事件委托，不新写 CSS。
*/

var tmData = null;
var tmTab = 'agents';
var tmScope = 'week';
var tmSort = 'tokens';
var tmSortDir = 'desc';
var tmBusy = false;
var tmErr = '';

var TM_TABS = [['agents', 'CLI×模型'], ['tools', '工具(CLI)'], ['models', '模型'],
               ['overview', '对账'], ['daily', '趋势'], ['limits', '限额'], ['setup', '接入']];
var TM_SCOPES = [['today', '今日'], ['week', '近 7 天'], ['month', '本月'], ['allTime', '累计']];
var TM_SORTS = [['tokens', '用量'], ['cost', '成本'], ['calls', '调用'], ['name', '名称']];
var TM_HINTS = { agents: 'CLI × 模型（主账）', tools: '工具 / CLI 汇总（主账）',
                 models: '模型汇总（主账）', overview: '时段对账与两源口径',
                 daily: '近 30 天趋势', limits: '来自 Hub', setup: '接入说明' };
var TM_RANK_VIEWS = { agents: 1, tools: 1, models: 1 };

/* ── 小工具 ─────────────────────────────────────────────────────────── */
function tmEsc(s) {
  return (typeof escapeHtml === 'function')
    ? escapeHtml(String(s == null ? '' : s)) : String(s == null ? '' : s);
}
function tmNum(n) {
  const v = Number(n || 0);
  if (!isFinite(v) || v <= 0) return '0';
  if (v >= 1e9) return (v / 1e9).toFixed(2) + 'B';
  if (v >= 1e6) return (v / 1e6).toFixed(2) + 'M';
  if (v >= 1e4) return (v / 1e3).toFixed(1) + 'k';
  return String(Math.round(v));
}
function tmMoney(n) {
  const v = Number(n || 0);
  if (!isFinite(v) || v <= 0) return '$0';
  if (v < 0.01) return '$' + v.toFixed(4);
  if (v < 1) return '$' + v.toFixed(3);
  return '$' + v.toFixed(2);
}
function tmDate(s) {
  if (!s) return '—';
  const d = new Date(s);
  if (isNaN(d.getTime())) return tmEsc(String(s).slice(0, 19).replace('T', ' '));
  const p = x => String(x).padStart(2, '0');
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' +
    p(d.getHours()) + ':' + p(d.getMinutes());
}
function tmBar(pct, color) {
  const w = Math.max(0, Math.min(100, Number(pct) || 0));
  return '<span class="tm-bar">' +
    '<span class="tm-bar-fill" style="width:' + w + '%;background:' +
    (color || 'var(--accent-2)') + '"></span></span>';
}
function tmPicks(id, items, active, attr, label) {
  const box = document.getElementById(id);
  if (!box) return;
  box.innerHTML = (label ? '<span class="tm-pick-label">' + label + '</span>' : '') +
    items.map(([k, text]) =>
      '<button class="pick' + (active === k ? ' on' : '') + '" ' + attr + '="' + k + '">' +
      text + '</button>').join('');
}
function tmScopeLabel() {
  return (TM_SCOPES.filter(x => x[0] === tmScope)[0] || ['', tmScope])[1];
}
function tmVal(r, key) {
  if (key === 'name' || key === 'agent' || key === 'model' || key === 'date' || key === 'month') {
    return String(r[key] || r.name || '');
  }
  if (key === 'cost') return Number(r['cost_' + tmScope] || 0);
  if (key === 'calls') return Number(r.calls || r.requests || 0);
  return Number(r[tmScope] || 0);
}
function tmSortRows(list, key, dirStr) {
  const key_ = key || tmSort, dir = (dirStr || tmSortDir) === 'asc' ? 1 : -1;
  return (list || []).slice().sort((a, b) => {
    const x = tmVal(a, key_), y = tmVal(b, key_);
    const c = typeof x === 'string' ? x.localeCompare(y, 'zh') : (x - y);
    return c ? (c > 0 ? dir : -dir) : String(a.name || a.agent || '').localeCompare(String(b.name || b.agent || ''), 'zh');
  });
}
function tmShare(part, total) {
  return total > 0 ? Math.round((Number(part || 0) / total) * 100) : 0;
}
function tmDenom(d) {
  /* 份额分母恒用 totals[scope].tokens（全量），绝不用截断后的行求和。 */
  return Number(((d.totals || {})[tmScope] || {}).tokens || 0);
}
function tmNote(text) {
  return text ? '<div class="tm-note">' + text + '</div>' : '';
}
function tmCell(label, tk, cs) {
  return '<div class="tm-kpi"><div class="hint">' + label + '</div>' +
    '<div class="tm-kpi-num">' + (tk == null ? '—' : tmNum(tk)) + '</div>' +
    '<div class="hint">' + (cs == null ? '—' : tmMoney(cs)) + ' · USD</div></div>';
}

/* ── 渲染：数据源 + KPI ─────────────────────────────────────────────── */
function tmRenderSources() {
  const box = document.getElementById('tmSources');
  const hint = document.getElementById('tmSrcHint');
  if (!box) return;
  const d = tmData || {};
  const src = d.sources || {};
  const ex = src.export || {};
  const hub = src.hub || {};
  const m = d.magpie || {};
  const rows = [];
  if (hub.configured) {
    rows.push('<div class="mem-item"><b>token-monitor Hub</b> ' +
      (hub.reachable
        ? '<span class="tag tm-ok">在线</span> ' +
          '<span class="hint">' + tmEsc(hub.role || 'hub') + ' v' + tmEsc(hub.version || '—') +
          (d.device_count ? ' · ' + d.device_count + ' 台设备' : '') +
          (d.generated_at ? ' · ' + tmDate(d.generated_at) : '') + '</span>'
        : '<span class="tag tm-bad">不可达</span> ' +
          '<span class="hint">' + tmEsc(hub.error || '连接失败') + '</span>') +
      '</div>');
  }
  if (ex.present) {
    rows.push('<div class="mem-item"><b>本地导出</b> ' +
      '<span class="tag tm-ok">已就绪</span> ' +
      '<span class="hint">' + tmEsc(ex.dir) + ' · ' + tmDate(ex.generated_at) + '</span></div>');
  }
  rows.push('<div class="mem-item"><b>magpie 账本</b> ' +
    (m.available
      ? '<span class="tag tm-ok">在线</span> ' +
        '<span class="hint">' + tmNum(m.total_calls) + ' 次调用 · 近 ' +
        (m.window_days || 30) + ' 天窗口</span>'
      : '<span class="tag">未接入</span>') + '</div>');
  if ((d.warnings || []).length) {
    rows.push('<div class="mem-item tm-warn"><b>提示</b> ' +
      '<span class="hint">' + tmEsc(d.warnings.join('；')) + '</span></div>');
  }
  box.innerHTML = rows.join('');
  if (hint) {
    const used = (d.used || []).concat(m.available ? ['magpie'] : []);
    hint.textContent = d.configured ? '来源：' + used.join(' + ') : '未接入';
  }
}

function tmRenderKpis() {
  const box = document.getElementById('tmKpis');
  if (!box) return;
  const d = tmData || {};
  const cmp = d.comparison || {};
  const t = d.totals || {};
  const m = (d.magpie || {}).totals || {};
  if (!d.configured) {
    box.innerHTML = '<div class="sk-empty">尚未接入：先看「接入」视图。</div>';
    return;
  }
  const dual = !!(d.magpie || {}).available && cmp.policy !== 'single_source';
  const srcs = (d.totals_source || {})[tmScope] || '—';
  let html = '<div class="tm-kpi-head"><b>' + tmScopeLabel() + ' · 主账</b>' +
    '<span class="hint">' + tmEsc(srcs) + '</span></div>';
  if (dual) {
    const per = (cmp.periods || {})[tmScope] || {};
    html += '<div class="tm-kpi-grid two">' +
      tmCell('token-monitor 会话全量（含 cacheRead）', (t[tmScope] || {}).tokens, (t[tmScope] || {}).cost) +
      tmCell('magpie 网关逐调用（in+out）', (m[tmScope] || {}).tokens, (m[tmScope] || {}).cost) +
      '</div><div class="tm-note">两源记录重叠，禁止相加' +
      (per.ratio != null ? ' · 网关/主账 ' + Math.round(per.ratio * 100) + '%' : '') + '</div>';
  } else {
    html += '<div class="tm-kpi-grid two">' +
      tmCell('tokens', (t[tmScope] || {}).tokens, (t[tmScope] || {}).cost) + '</div>';
  }
  html += '<div class="tm-note">' + tmEsc(d.scope_note || '') + '</div>';
  box.innerHTML = html;
}

function tmRenderControls() {
  tmPicks('tmTabs', TM_TABS, tmTab, 'data-tmtab');
  tmPicks('tmScopes', TM_SCOPES, tmScope, 'data-tmscope', '时段');
  tmPicks('tmSorts', TM_SORTS, tmSort, 'data-tmsort', '排序');
  const rank = !!TM_RANK_VIEWS[tmTab];
  const scopeBox = document.getElementById('tmScopes');
  const sortBox = document.getElementById('tmSorts');
  if (scopeBox) scopeBox.style.display = (tmTab === 'setup' || tmTab === 'limits') ? 'none' : '';
  if (sortBox) sortBox.style.display = rank ? '' : 'none';
  const hint = document.getElementById('tmViewHint');
  if (hint) hint.textContent = TM_HINTS[tmTab] || '';
}

/* ── 渲染：看板视图 ─────────────────────────────────────────────────── */
function tmTable(head, rows, keys) {
  const th = head.map((h, i) =>
    '<th' + (keys && keys[i] ? ' class="tm-sortable" data-tmcol="' + keys[i] + '"' : '') + '>' +
    h + (keys && keys[i] && keys[i] === tmSort ? (tmSortDir === 'desc' ? ' ↓' : ' ↑') : '') + '</th>').join('');
  return '<table><thead><tr>' + th + '</tr></thead><tbody>' + rows.join('') + '</tbody></table>';
}
function tmTr(hint, text) {
  return '<div class="tm-hint-row"><span>' + hint + '</span><span class="hint">' + text + '</span></div>';
}

function tmRankRows(list, nameField, opts) {
  const o = opts || {};
  const sorted = tmSortRows(list);
  const total = tmDenom(tmData);
  const shown = sorted.reduce((s, r) => s + tmVal(r, 'tokens'), 0);
  const max = Math.max.apply(null, sorted.map(r => tmVal(r, 'tokens')).concat([1]));
  const rows = sorted.map(r => {
    const tk = tmVal(r, 'tokens');
    const label = r[nameField] || r.name || '—';
    const sub = (nameField === 'agent' && r.model) ? '<div class="hint">' + tmEsc(r.model) + '</div>' : '';
    return '<tr><td>' + tmEsc(label) + sub + '</td>' +
      '<td class="tm-r">' + tmNum(tk) + '</td>' +
      '<td class="tm-bar-cell">' + tmBar((tk / max) * 100) + '</td>' +
      '<td class="tm-r">' + tmShare(tk, total) + '%</td>' +
      '<td class="tm-r">' + tmMoney(tmVal(r, 'cost')) + '</td></tr>';
  });
  const cut = list.some(r => r && r.truncated === true);
  const foot = tmScopeLabel() + ' · ' + (cut ? '显示前 ' : '共 ') + sorted.length + ' 项 · 合计 ' +
    tmNum(shown) + ' tokens（占总量 ' + tmShare(shown, total) + '%）' +
    (cut ? ' · 后端按累计截断，余项未列出' : '');
  return tmNote(o.note || '') + tmTable(
      [nameField === 'agent' ? 'CLI / 模型' : '名称', 'tokens', '占比', '份额', '成本'],
      rows, [nameField === 'agent' ? 'agent' : 'name', 'tokens', null, 'tokens', 'cost']) +
    tmNote(foot);
}

function tmOverviewView() {
  const d = tmData || {};
  const t = d.totals || {}, m = d.magpie || {}, mt = m.totals || {};
  const cmp = d.comparison || {};
  const srcs = d.totals_source || {};
  const dual = !!(m.available && cmp.policy !== 'single_source');
  let html = tmNote(tmEsc(d.scope_note || '') + ' tools / models / agents 为同源拆分，禁止相加。');
  if (dual) {
    const rows = TM_SCOPES.map(([k, label]) => {
      const p = (cmp.periods || {})[k] || {};
      return tmTr(label, (p.ratio != null ? '网关/主账 ' + Math.round(p.ratio * 100) + '%' : '')) +
        '<tr><td>' + label + '</td>' +
        '<td class="tm-r">' + tmNum((t[k] || {}).tokens) + '</td>' +
        '<td class="tm-r">' + tmNum((mt[k] || {}).tokens) + '</td>' +
        '<td class="tm-r">' + (p.ratio != null ? Math.round(p.ratio * 100) + '%' : '—') + '</td>' +
        '<td class="tm-r">' + tmMoney((t[k] || {}).cost) + '</td>' +
        '<td class="tm-r">' + tmMoney((mt[k] || {}).cost) + '</td></tr>';
    }).join('');
    html += tmTable(['时段', '主账 tokens', '网关 tokens', '网关/主账', '主账成本', '网关成本'], [rows]);
    html += tmNote(tmEsc(m.scope_note || '') +
      (m.today_stale ? ' · 网关最新数据日 ' + (m.today_date || '—') + '，非实时今日。' : ''));
    return html;
  }
  const rows = TM_SCOPES.map(([k, label]) => {
    const e = (t[k] || {}), b = (d.totals_breakdown || {})[k] || {};
    const gap = Number(e.tokens || 0) - Number(b.models_tokens || 0);
    return '<tr><td>' + label + '</td>' +
      '<td class="tm-r">' + tmNum(e.tokens) + '</td>' +
      '<td class="tm-r">' + tmMoney(e.cost) + '</td>' +
      '<td class="tm-r">' + tmNum(b.tools_tokens) + '</td>' +
      '<td class="tm-r">' + tmNum(b.models_tokens) + '</td>' +
      '<td class="tm-r">' + tmNum(b.agents_tokens) + '</td>' +
      '<td class="tm-r">' + tmNum(gap) + '</td>' +
      '<td>' + tmEsc(srcs[k] || '—') + '</td></tr>';
  });
  return html + tmTable(['时段', '总量 tokens', '成本', '工具', '模型', 'CLI×模型', '截断差额', '口径来源'], rows);
}

function tmDailyView() {
  const d = tmData || {};
  let list = (d.daily || []).slice(-30);
  if (!list.length && (d.monthly || []).length) {
    const rows = tmSortRows(d.monthly.slice(-12), 'month', 'asc').map(r =>
      '<tr><td>' + tmEsc(r.month) + '</td><td class="tm-r">' + tmNum(r.tokens) +
      '</td><td class="tm-r">' + tmMoney(r.cost) + '</td></tr>');
    return tmNote('没有每日明细，展示月度汇总（按月份升序）。') +
      tmTable(['月份', 'tokens', '成本'], rows, ['month', 'tokens', 'cost']);
  }
  if (!list.length) return '<div class="sk-empty">导出文件里没有趋势数据（桌面版需开启 Trend history）。</div>';
  const max = Math.max.apply(null, list.map(r => r.tokens).concat([1]));
  const rows = list.slice().reverse().map(r =>
    '<tr><td>' + tmEsc(r.date) + '</td><td class="tm-r">' + tmNum(r.tokens) +
    '</td><td class="tm-bar-cell">' + tmBar((r.tokens / max) * 100) +
    '</td><td class="tm-r">' + tmMoney(r.cost) + '</td></tr>');
  return tmNote('近 30 个自然日，按日期倒序（时间轴不随排序控件打乱）。') +
    tmTable(['日期', 'tokens', '占比', '成本'], rows);
}

function tmLimitsView() {
  const d = tmData || {};
  const list = d.limits || [];
  if (!list.length) {
    return '<div class="sk-empty">没有限额数据：限额来自 token-monitor Hub（' +
      '桌面版单机需自建 Hub 或把多设备数据汇入 Hub）。</div>';
  }
  return list.map(p => {
    const ws = (p.windows || []).map(w => {
      const used = w.used_percent;
      const color = used >= 90 ? 'var(--danger)' : used >= 70 ? 'var(--warn)' : 'var(--ok)';
      return '<div class="tm-limit-win"><div class="tm-hint-row"><span>' + tmEsc(w.kind || '窗口') +
        '</span><span class="hint">已用 ' + used + '% · 剩余 ' + w.remaining_percent + '%' +
        (w.resets_at ? ' · 重置 ' + tmDate(w.resets_at) : '') + '</span></div>' +
        tmBar(used, color) + '</div>';
    }).join('');
    return '<div class="mem-item"><b>' + tmEsc(p.provider) + '</b>' +
      '<div class="tm-limits">' + (ws || '<div class="hint">无窗口</div>') + '</div></div>';
  }).join('');
}

function tmSetupView() {
  return '<div class="sp-list">' +
    '<div class="mem-item"><b>① token-monitor 桌面版导出</b>' +
    '<div class="hint">Settings → Collection → Data export →「Auto-export to a folder」，' +
    '指向 <code>data/token-monitor/</code>（或设置 <code>AH_TOKENMON_EXPORT_DIR</code>）。</div></div>' +
    '<div class="mem-item"><b>② 自建 Hub（多设备 + 限额）</b>' +
    '<div class="hint">设置 <code>AH_TOKENMON_HUB_URL</code> 与 <code>AH_TOKENMON_HUB_SECRET</code>；' +
    '只发 GET /api/health、/api/stats、/api/history，密钥不回显、不落库。</div></div>' +
    '<div class="mem-item"><b>③ magpie 账本（可选）</b>' +
    '<div class="hint">经 <code>magpie usage --csv</code> 读逐调用明细；只在「对账」视图与' +
    '主账并列比较，与 token-monitor 记录重叠、禁止相加。</div></div>' +
    '<div class="mem-item"><b>④ 只读边界</b>' +
    '<div class="hint">不写 token-monitor / magpie 任何数据；Hub 的 accountKey / 邮箱 / 设备名一律不展示。</div></div>' +
    '</div>';
}

function tmRenderView() {
  const box = document.getElementById('tmView');
  if (!box) return;
  if (tmErr) { box.innerHTML = '<div class="sk-empty tm-bad">' + tmEsc(tmErr) + '</div>'; return; }
  if (!tmData) { box.innerHTML = '<div class="sk-empty">加载中…</div>'; return; }
  const d = tmData;
  if (tmTab === 'setup') { box.innerHTML = tmSetupView(); return; }
  if (!d.configured) {
    box.innerHTML = '<div class="sk-empty">未接入：先看「接入」视图，或点左侧「刷新」重试。</div>';
    return;
  }
  const srcs = { agents: d.agents || [], tools: d.tools || [], models: d.models || [] };
  if (TM_RANK_VIEWS[tmTab]) {
    const src = srcs[tmTab];
    let note = '主账 token-monitor（' + (d.used || []).join(' + ') +
      '）· 与「工具(CLI)」「模型」同源拆分，禁止相加。';
    if (tmTab === 'agents' && d.agents_week_scope === 'cli_only' && tmScope === 'week') {
      note += ' · 近 7 天无 CLI×模型交叉明细，可切「工具(CLI)」看 CLI 汇总。';
    }
    if (!src.length) {
      box.innerHTML = tmNote(note) +
        '<div class="sk-empty">当前范围没有明细，请换时段或切「工具(CLI)」视图。</div>';
      return;
    }
    box.innerHTML = tmRankRows(src, tmTab === 'agents' ? 'agent' : 'name', { note: note });
    return;
  }
  if (tmTab === 'overview') box.innerHTML = tmOverviewView();
  else if (tmTab === 'daily') box.innerHTML = tmDailyView();
  else if (tmTab === 'limits') box.innerHTML = tmLimitsView();
}

/* ── 加载 ─────────────────────────────────────────────────────────── */
async function tmLoad(force) {
  if (tmBusy) return;
  tmBusy = true;
  tmErr = '';
  if (!tmData) {
    const view = document.getElementById('tmView');
    if (view) view.innerHTML = '<div class="sk-empty">加载中…</div>';
  }
  try {
    tmData = await api('/api/tokenmon/summary' + (force ? '?force=1' : ''));
  } catch (e) {
    tmErr = '读取失败：' + (e && e.message ? e.message : e);
  } finally {
    tmBusy = false;
  }
  tmRender();
}

function tmRender() {
  tmRenderControls();
  tmRenderSources();
  tmRenderKpis();
  tmRenderView();
}

/* ── 事件绑定：委托一次，容器不随重渲染换壳 ─────────────────────────── */
(function tmBind() {
  const bind = () => {
    const page = document.getElementById('page-tokenmon');
    if (!page || page.__tmBound) return;
    page.__tmBound = true;
    page.addEventListener('click', e => {
      const el = e.target.closest('[data-tmact],[data-tmtab],[data-tmscope],[data-tmsort],[data-tmcol]');
      if (!el || !page.contains(el)) return;
      if (el.dataset.tmtab) { tmTab = el.dataset.tmtab; tmRenderControls(); tmRenderView(); return; }
      if (el.dataset.tmscope) { tmScope = el.dataset.tmscope; tmRenderControls(); tmRenderSources(); tmRenderKpis(); tmRenderView(); return; }
      if (el.dataset.tmsort) { tmSort = el.dataset.tmsort; tmSortDir = 'desc'; tmRenderControls(); tmRenderView(); return; }
      if (el.dataset.tmcol) {
        if (tmSort === el.dataset.tmcol) tmSortDir = tmSortDir === 'desc' ? 'asc' : 'desc';
        else { tmSort = el.dataset.tmcol; tmSortDir = 'desc'; }
        tmRenderControls(); tmRenderView(); return;
      }
      if (el.dataset.tmact === 'refresh') tmLoad(true);
    });
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();
})();
