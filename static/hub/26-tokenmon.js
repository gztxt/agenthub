/* 26-tokenmon.js —— Token 监控（v0.13.256，2026-12-21 用户令）

   系统菜单「Token 监控」子菜单的前端半程：只读桥接 Javis603/token-monitor
   （桌面版导出文件 / 自建 Hub API），左侧数据源与概览，右侧五个视图：
     工具 / 模型 / 每日趋势 / 限额 / 接入。

   纪律（同 19-borrow，均为本仓事故换来的）：
   ① 模块级只用 var：const/let 会被 test_tdz_order 按调用图判「声明前被读」
      （本分片拼在 01/05 之后，go() 能沿调用链走到这里）；
   ② 交互全走 data-tm* + 事件委托（inline onclick 会旁路委托、且吃预算）；
   ③ 「未接入 / Hub 不可达 / 导出文件解析失败」必须上屏 —— 不许把「没数据」
      画成「零用量」；KPI 在无来源时显示「—」而不是 0；
   ④ 不新写 CSS：全部用既有骨架类（.sp/.sp-grid/.sp-col/.sp-card/.sp-hd/
      .sp-tools/.sp-bd.box.tscroll/.picks/.tag/.sk-empty）。
*/

var tmData = null;
var tmTab = 'tools';
var tmBusy = false;
var tmErr = '';

var TM_TABS = [['tools', '工具'], ['models', '模型'], ['daily', '每日趋势'],
               ['limits', '限额'], ['setup', '接入']];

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
  return '<span style="display:block;height:6px;border-radius:3px;background:var(--surface-2)">' +
    '<span style="display:block;height:6px;border-radius:3px;width:' + w + '%;background:' +
    (color || 'var(--accent-2)') + '"></span></span>';
}

/* ── 渲染：数据源 + 概览 ───────────────────────────────────────────── */
function tmRenderSources() {
  const box = document.getElementById('tmSources');
  const hint = document.getElementById('tmSrcHint');
  if (!box) return;
  const d = tmData || {};
  const src = d.sources || {};
  const ex = src.export || {};
  const hub = src.hub || {};
  const rows = [];
  rows.push('<div class="mem-item"><b>导出文件</b> ' +
    (ex.present
      ? '<span class="tag" style="color:var(--ok)">已就绪</span> ' +
        '<span class="hint">' + tmEsc(ex.dir) + ' · 生成于 ' + tmDate(ex.generated_at) +
        ((ex.app && ex.app.version) ? ' · token-monitor ' + tmEsc(ex.app.version) : '') + '</span>'
      : '<span class="tag" style="color:var(--muted)">未发现</span> ' +
        '<span class="hint">目录 ' + tmEsc(ex.dir || '—') + ' 下没有 token-monitor-export.json</span>') +
    '</div>');
  if (hub.configured) {
    rows.push('<div class="mem-item"><b>Hub</b> ' +
      (hub.reachable
        ? '<span class="tag" style="color:var(--ok)">在线</span> ' +
          '<span class="hint">' + tmEsc(hub.role || 'hub') +
          (hub.version != null ? ' · v' + tmEsc(String(hub.version)) : '') +
          (d.device_count ? ' · ' + d.device_count + ' 台设备' : '') + '</span>'
        : '<span class="tag" style="color:var(--danger)">不可达</span> ' +
          '<span class="hint">' + tmEsc(hub.error || '连接失败') + '</span>') +
      '</div>');
  } else {
    rows.push('<div class="mem-item"><b>Hub</b> ' +
      '<span class="tag" style="color:var(--muted)">未配置</span> ' +
      '<span class="hint">设置 AH_TOKENMON_HUB_URL / AH_TOKENMON_HUB_SECRET 后启用多设备聚合与限额</span></div>');
  }
  if ((d.warnings || []).length) {
    rows.push('<div class="mem-item" style="color:var(--warn)"><b>提示</b> ' +
      '<span class="hint">' + tmEsc(d.warnings.join('；')) + '</span></div>');
  }
  box.innerHTML = rows.join('');
  if (hint) {
    hint.textContent = d.configured
      ? '来源：' + (d.used || []).join(' + ')
      : '未接入';
    hint.style.color = d.configured ? '' : 'var(--warn)';
  }
  const asOf = document.getElementById('tmAsOf');
  if (asOf) asOf.textContent = d.generated_at ? '数据时间：' + tmDate(d.generated_at) : '';
}

function tmRenderKpis() {
  const box = document.getElementById('tmKpis');
  if (!box) return;
  const d = tmData || {};
  if (!d.configured) {
    box.innerHTML = '<div class="sk-empty">尚未接入 token-monitor：' +
      '把桌面版「Data export」写到 data/token-monitor/，或配置 Hub 地址（见「接入」视图）。</div>';
    return;
  }
  const t = d.totals || {};
  const cell = (label, p) => {
    p = p || {};
    return '<div class="sp-cell"><div class="hint">' + label + '</div>' +
      '<div style="font-size:20px;font-weight:600">' + tmNum(p.tokens) + ' tokens</div>' +
      '<div class="hint">' + tmMoney(p.cost) + '</div></div>';
  };
  box.innerHTML = '<div class="sp-grid two" style="gap:8px">' +
    cell('今日', t.today) + cell('本月', t.month) + cell('累计', t.allTime) + '</div>';
}

function tmRenderTabs() {
  const box = document.getElementById('tmTabs');
  if (!box) return;
  box.innerHTML = TM_TABS.map(([k, label]) =>
    '<button class="pick' + (tmTab === k ? ' on' : '') + '" data-tmtab="' + k + '">' +
    label + '</button>').join('');
}

/* ── 渲染：五个视图 ─────────────────────────────────────────────────── */
function tmTable(head, rows) {
  return '<table><thead><tr>' + head.map(h => '<th>' + h + '</th>').join('') + '</tr></thead>' +
    '<tbody>' + rows.join('') + '</tbody></table>';
}

function tmRowsView(list, empty) {
  if (!list || !list.length) return '<div class="sk-empty">' + empty + '</div>';
  const rows = list.map(r => '<tr><td>' + tmEsc(r.name) + '</td>' +
    '<td style="text-align:right">' + tmNum(r.today) + '</td>' +
    '<td style="text-align:right">' + tmNum(r.month) + '</td>' +
    '<td style="text-align:right">' + tmNum(r.allTime) + '</td>' +
    '<td style="text-align:right">' + tmMoney(r.cost_allTime) + '</td></tr>');
  return tmTable(['名称', '今日', '本月', '累计', '累计成本'], rows);
}

function tmDailyView() {
  const d = tmData || {};
  let list = (d.daily || []).slice(-30);
  if (!list.length && (d.monthly || []).length) {
    const rows = d.monthly.slice(-12).map(r => '<tr><td>' + tmEsc(r.month) + '</td>' +
      '<td style="text-align:right">' + tmNum(r.tokens) + '</td>' +
      '<td style="text-align:right">' + tmMoney(r.cost) + '</td></tr>');
    return '<div class="hint" style="margin-bottom:6px">没有每日明细，展示月度汇总。</div>' +
      tmTable(['月份', 'tokens', '成本'], rows);
  }
  if (!list.length) return '<div class="sk-empty">导出文件里没有趋势数据（桌面版需开启 Trend history）。</div>';
  const max = Math.max.apply(null, list.map(r => r.tokens).concat([1]));
  const rows = list.map(r => {
    const w = Math.round((r.tokens / max) * 100);
    return '<tr><td>' + tmEsc(r.date) + '</td>' +
      '<td style="text-align:right">' + tmNum(r.tokens) + '</td>' +
      '<td style="width:40%">' + tmBar(w, 'var(--accent-2)') + '</td>' +
      '<td style="text-align:right">' + tmMoney(r.cost) + '</td></tr>';
  });
  return tmTable(['日期', 'tokens', '', '成本'], rows);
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
      const rem = w.remaining_percent;
      const color = rem <= 10 ? 'var(--danger)' : rem <= 30 ? 'var(--warn)' : 'var(--ok)';
      const used = w.used_percent;
      return '<div style="margin:4px 0 8px">' +
        '<div class="hint">' + tmEsc(w.kind || '窗口') + ' · 已用 ' + used + '% · 剩余 ' + rem + '%' +
        (w.resets_at ? ' · 重置 ' + tmDate(w.resets_at) : '') + '</div>' +
        tmBar(rem, color) + '</div>';
    }).join('');
    return '<div class="mem-item"><b>' + tmEsc(p.provider) + '</b>' +
      '<div style="margin-top:6px">' + (ws || '<div class="hint">无窗口</div>') + '</div></div>';
  }).join('');
}

function tmSetupView() {
  return '<div class="sp-list">' +
    '<div class="mem-item"><b>① 桌面版导出（最简单）</b>' +
    '<div class="hint">token-monitor → Settings → Collection → Data export →「Auto-export to a folder」，' +
    '把目标目录指向本机的 <code>data/token-monitor/</code>（或任意目录并设置环境变量 ' +
    '<code>AH_TOKENMON_EXPORT_DIR</code>）。hub 读 <code>token-monitor-export.json</code>，' +
    '只含用量数字，不含提示词、代码与账号。</div></div>' +
    '<div class="mem-item"><b>② 自建 Hub（多设备 + 限额）</b>' +
    '<div class="hint">桌面版内建 Hub 或 <code>token-monitor-cli hub</code> 起一个 Node Hub，' +
    '然后设置 <code>AH_TOKENMON_HUB_URL</code>（如 http://127.0.0.1:8787）与 ' +
    '<code>AH_TOKENMON_HUB_SECRET</code>（与 Hub 的 secret 一致）。hub 只发 GET ' +
    '/api/health、/api/stats、/api/history，Bearer 头带密钥；密钥不回显、不落库。</div></div>' +
    '<div class="mem-item"><b>③ 只读边界</b>' +
    '<div class="hint">本页不写 token-monitor 的任何数据，也不改它的配置；' +
    'Hub 返回的 accountKey / 邮箱 / 设备名一律不展示，只留 provider、窗口百分比与重置时间。</div></div>' +
    '<div class="mem-item"><b>项目与评估</b>' +
    '<div class="hint">上游：<a href="https://github.com/Javis603/token-monitor" target="_blank" ' +
    'rel="noopener noreferrer">Javis603/token-monitor</a>（MIT）—— 本地优先桌面应用，追踪 57+ ' +
    'AI 编码工具的 token/成本/限额，支持多设备同步、CLI 与插件。集成取舍：hub 只做展示层，' +
    '采集口径沿用上游，避免两套统计漂移。</div></div>' +
    '</div>';
}

function tmRenderView() {
  const box = document.getElementById('tmView');
  const hint = document.getElementById('tmViewHint');
  if (!box) return;
  if (hint) {
    hint.textContent = ({ tools: '按累计用量排序', models: '按累计用量排序',
                          daily: '近 30 天', limits: '来自 Hub', setup: '接入步骤与边界' })[tmTab] || '';
  }
  if (tmErr) { box.innerHTML = '<div class="sk-empty" style="color:var(--danger)">' + tmEsc(tmErr) + '</div>'; return; }
  if (!tmData) { box.innerHTML = '<div class="sk-empty">加载中…</div>'; return; }
  const d = tmData;
  if (tmTab === 'setup') { box.innerHTML = tmSetupView(); return; }
  if (!d.configured) {
    box.innerHTML = '<div class="sk-empty">未接入：先看「接入」视图，或点左侧「刷新」重试。</div>';
    return;
  }
  if (tmTab === 'tools') box.innerHTML = tmRowsView(d.tools, '导出/Hub 里没有工具用量。');
  else if (tmTab === 'models') box.innerHTML = tmRowsView(d.models, '没有模型明细（导出文件需含 model 历史）。');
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
  tmRenderTabs();
  tmRenderSources();
  tmRenderKpis();
  tmRenderView();
}

function tmRender() {
  tmRenderTabs();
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
      const el = e.target.closest('[data-tmact],[data-tmtab]');
      if (!el || !page.contains(el)) return;
      if (el.dataset.tmtab) { tmTab = el.dataset.tmtab; tmRenderTabs(); tmRenderView(); return; }
      if (el.dataset.tmact === 'refresh') tmLoad(true);
    });
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();
})();