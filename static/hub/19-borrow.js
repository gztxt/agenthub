/* 19-borrow.js —— 借鉴台（v0.13.247，2026-12-13 按功能模块重排）

   布局：左栏「入口 + 任务」，右栏「结果工作区（5 个 tab）」。
   每个 tab 只回答一个问题：
     概览 = 这次评估成不成立、哪里没跑完；
     测绘 = 这个项目长什么样；
     精读 = 哪些模块值得看、契约是什么；
     对标 = 两个项目差在哪；
     落地 = 下一步怎么做、怎么验收。

   四条纪律（都来自本仓既有事故）：
   ① 模块级只用 var：const/let 会被 tests/test_tdz_order 按调用图判「声明前被读」
      （本分片拼在 01/05 之后，go() 能沿调用链走到这里）；
   ② 交互全走 data-bact + 事件委托（inline onclick 会被属性引号截断成静默 SyntaxError）；
   ③ skip / fail / LLM 未补全 / 降级必须上屏 —— 「没跑完」不许读成「没问题」；
   ④ 不新写 CSS：内联 <style> 预算只剩 54 字符，全部用既有骨架类拼（.sp/.sp-grid/
      .sp-col/.sp-cell/.picks/.tag/.mem-item/.sk-budget/.sk-empty）。
*/

var bwJobs = [];
var bwCur = null;          // 当前任务详情
var bwEngines = null;      // 引擎能力（服务端自报）
var bwEngine = 'local';
var bwFilter = 'all';
var bwTab = 'overview';
var bwTarget = 0;          // 当前目标下标（多目标时切换）
var bwTimer = 0;
var bwBusy = false;

var BW_TABS = [['overview', '概览'], ['survey', '测绘'], ['digest', '精读'],
               ['compare', '对标'], ['adopt', '落地']];
var BW_ENGINE_CN = { local: '本机目录', github: 'GitHub', explore: 'Explore 导入' };
var BW_STATUS_CN = { ready: '通过', partial: '部分', failed: '失败',
                     running: '进行中', queued: '排队中' };

/* ── 小工具 ─────────────────────────────────────────────────────────── */
function bwEsc(s) {
  return (typeof escapeHtml === 'function')
    ? escapeHtml(String(s == null ? '' : s)) : String(s == null ? '' : s);
}
function bwStageCn(k) {
  return ({ survey: '测绘', digest: '精读', compare: '对标', adopt: '落地' })[k] || k;
}
function bwStateCn(s) {
  return ({ pass: '通过', fail: '失败', skip: '跳过', pending: '未跑',
            running: '进行中' })[s] || s;
}
function bwColor(state) {
  return ({ pass: 'var(--ok)', fail: 'var(--danger)', skip: 'var(--muted)',
            running: 'var(--busy)' })[state] || 'var(--muted)';
}
function bwTag(text, color) {
  return '<span class="tag"' + (color ? ' style="color:' + color + '"' : '') + '>' +
    bwEsc(text) + '</span>';
}
function bwStatusTag(status) {
  const c = ({ ready: 'var(--ok)', partial: 'var(--warn)', failed: 'var(--danger)',
               running: 'var(--busy)' })[status];
  return bwTag(BW_STATUS_CN[status] || status || '?', c);
}
function bwChips(items, color, limit) {
  const arr = (items || []).filter(Boolean);
  if (!arr.length) return '<span class="hint">无</span>';
  const head = arr.slice(0, limit || 12);
  let html = head.map(x => bwTag(x, color)).join(' ');
  if (arr.length > head.length) {
    html += ' <span class="hint">…等 ' + arr.length + ' 个</span>';
  }
  return html;
}
function bwBytes(n) {
  const v = Number(n || 0);
  if (v < 1024) return v + ' B';
  if (v < 1048576) return (v / 1024).toFixed(1) + ' KB';
  if (v < 1073741824) return (v / 1048576).toFixed(1) + ' MB';
  return (v / 1073741824).toFixed(2) + ' GB';
}
function bwTime(s) { return String(s || '').replace('T', ' ').slice(5, 16); }
/* ISO 时间戳 → `YYYY-MM-DD HH:MM`。原始串（含 +08:00）直接上屏既长又难读。 */
function bwWhen(s) {
  const t = String(s || '').replace('T', ' ').slice(0, 16);
  return t || '未知';
}
/* 长路径只留末两段，完整值挂 title —— 入口候选动辄 60+ 字符，裸铺会把整块撑成噪声。 */
function bwShortPath(p) {
  const parts = String(p || '').split('/').filter(Boolean);
  return parts.length > 2 ? '…/' + parts.slice(-2).join('/') : String(p || '');
}

/* 四阶段流水线：一眼看出跑到哪、哪一站被跳过 */
function bwPipeline(stages) {
  const st = stages || {};
  return ['survey', 'digest', 'compare', 'adopt'].map(k => {
    const rec = st[k] || {};
    const state = rec.state || 'pending';
    const tip = state === 'skip' ? (rec.reason || '跳过') : (rec.error || '');
    return '<span class="tag" style="color:' + bwColor(state) + ';margin-right:4px" title="' +
      bwEsc(tip || bwStageCn(k) + '：' + bwStateCn(state)) + '">' + bwStageCn(k) + '·' +
      bwStateCn(state) + '</span>';
  }).join('');
}

/* ── 左栏：入口 ─────────────────────────────────────────────────────── */
function bwEngineMeta(id) {
  return (((bwEngines || {}).engines) || []).find(e => e.id === id) || {};
}
function bwRenderEnginePicks() {
  const box = document.getElementById('bwEnginePicks');
  if (!box) return;
  const ids = (bwEngines && bwEngines.engines) ? bwEngines.engines.map(e => e.id)
    : ['local', 'github', 'explore'];
  box.innerHTML = ids.map(id => {
    const m = bwEngineMeta(id);
    return '<button class="pick' + (id === bwEngine ? ' on' : '') + '" data-bact="engine" data-bwengine="' +
      bwEsc(id) + '"' + (m.ok === false ? ' title="无公开 API，只能导入"' : '') + '>' +
      bwEsc(BW_ENGINE_CN[id] || id) + (m.ok === false ? '（导入式）' : '') + '</button>';
  }).join('');
  bwSyncEngine();
}
function bwSyncEngine() {
  const m = bwEngineMeta(bwEngine);
  const hint = document.getElementById('bwEngineHint');
  const imp = document.getElementById('bwImportWrap');
  const tgt = document.getElementById('bwTargets');
  if (imp) imp.style.display = bwEngine === 'explore' ? '' : 'none';
  if (tgt) {
    tgt.placeholder = bwEngine === 'local'
      ? '每行一个本机绝对路径\n/fs/1000/ftp/技术文档/agenthub\n/fs/1000/ftp/技术文档/acp-gateway-go'
      : bwEngine === 'github'
        ? '每行一个 owner/repo 或完整 URL，可带 @ref\naliyun/ai-agent-handbook@e97f890d'
        : '每行一个作品名（仅作标签），正文粘到下方导入框';
    /* 导入模式只需要一个标签名：把目标框压成单行，否则两个 3 行框叠起来会把
       「评估任务」卡挤出视口（实测 explore 首卡 595 → 583，本机模式 467）。 */
    tgt.rows = bwEngine === 'explore' ? 1 : 3;
  }
  if (hint) {
    const bits = [];
    if (m.what) bits.push(m.what);
    if (m.why) bits.push('限制：' + m.why);
    if ((m.degraded || []).length) bits.push('降级：' + m.degraded.join('、'));
    hint.textContent = bits.join(' · ') || '加载引擎能力…';
  }
  bwCountTargets();
}
function bwCountTargets() {
  const el = document.getElementById('bwTargetCount');
  const raw = ((document.getElementById('bwTargets') || {}).value || '');
  const n = raw.split('\n').map(s => s.trim()).filter(Boolean).length;
  if (!el) return n;
  el.textContent = bwEngine === 'explore'
    ? '导入 1 个作品（正文必填）'
    : '已识别 ' + n + ' 个目标（上限 5，≥2 个才出对标矩阵）';
  el.style.color = n > 5 ? 'var(--danger)' : '';
  return n;
}

/* ── 左栏：任务列表 ─────────────────────────────────────────────────── */
function bwRenderFilterPicks() {
  const box = document.getElementById('bwFilterPicks');
  if (!box) return;
  const count = { all: bwJobs.length, running: 0, done: 0, failed: 0 };
  bwJobs.forEach(j => {
    if (j.status === 'running' || j.status === 'queued') count.running += 1;
    else if (j.status === 'failed') count.failed += 1;
    else count.done += 1;
  });
  const defs = [['all', '全部 ' + count.all], ['running', '进行中 ' + count.running],
                ['done', '已完成 ' + count.done], ['failed', '失败 ' + count.failed]];
  box.innerHTML = defs.map(d =>
    '<button class="pick' + (d[0] === bwFilter ? ' on' : '') + '" data-bact="filter" data-bwfilter="' +
    d[0] + '">' + bwEsc(d[1]) + '</button>').join('');
}
function bwJobVisible(j) {
  if (bwFilter === 'all') return true;
  if (bwFilter === 'running') return j.status === 'running' || j.status === 'queued';
  if (bwFilter === 'failed') return j.status === 'failed';
  return j.status === 'ready' || j.status === 'partial';
}
function bwRenderList() {
  const box = document.getElementById('bwList');
  const cnt = document.getElementById('bwJobCount');
  if (cnt) cnt.textContent = bwJobs.length + ' 条';
  if (!box) return;
  const rows = bwJobs.filter(bwJobVisible);
  if (!rows.length) {
    box.innerHTML = '<div class="sk-empty">' +
      (bwJobs.length ? '该筛选下没有任务。' : '还没有评估任务。<br>在上面填 1~5 个目标，点「开始评估」。') +
      '</div>';
    return;
  }
  box.innerHTML = rows.map(j => {    const sel = bwCur && bwCur.id === j.id;
    const first = (j.targets && j.targets[0]) || {};
    return '<div class="mem-item" data-bact="open" data-bwid="' + bwEsc(j.id) + '" style="cursor:pointer;' +
      'flex-direction:column;align-items:stretch;gap:4px' + (sel ? ';background:var(--sel-bg)' : '') + '">' +
      '<div style="display:flex;align-items:center;gap:6px">' +
        '<b style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="' +
        bwEsc(j.title || first.ref || j.id) + '">' + bwEsc(j.title || first.ref || j.id) + '</b>' +
        bwTag(BW_ENGINE_CN[j.engine] || j.engine) + bwStatusTag(j.status) +
        '<span class="hint bw-ts" style="margin-left:auto;font-family:var(--font-mono);font-size:var(--fs-xs)">' +
        bwEsc(bwTime(j.created_at)) + '</span>' +
      '</div>' +
      '<div>' + bwPipeline(first.stages) + '</div>' +
      '<div class="hint" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' +
        (j.target_count || 0) + ' 个目标' + (j.note ? ' · ' + bwEsc(j.note) : '') + '</div>' +
      '</div>';
  }).join('') + (rows.length < 4
    /* 任务少时列表面板会被撑满（页级不滚，靠它吃掉剩余高度）：底部补一句说明，
       免得那块白看着像「还有数据没加载出来」。 */
    ? '<div class="sk-empty">共 ' + rows.length + ' 条 · 新的评估会出现在这里</div>' : '');
}

/* ── 右栏：结果工作区 ───────────────────────────────────────────────── */
/* 当前目标（多目标时由 bwTarget 下标切换）。函数名不能与模块级变量同名：
   test_hubjs_split 按「模块内声明重名」判红（ESM 下重复导出会直接报错）。 */
function bwCurTarget() {
  const ts = (bwCur && bwCur.targets) || [];
  if (bwTarget >= ts.length) bwTarget = 0;
  return ts[bwTarget] || null;
}
function bwRenderDetail() {
  const title = document.getElementById('bwTitle');
  const acts = document.getElementById('bwActions');
  const tabs = document.getElementById('bwTabPicks');
  const tp = document.getElementById('bwTargetPicks');
  const view = document.getElementById('bwView');
  if (!view) return;
  if (!bwCur) {
    if (title) title.textContent = '结果工作区';
    if (acts) acts.innerHTML = '';
    if (tabs) tabs.innerHTML = '';
    if (tp) tp.innerHTML = '';
    view.innerHTML = '<div class="sk-empty">从左侧选一条任务，或先新建一次评估。<br>' +
      '右侧会按 <b>概览 / 测绘 / 精读 / 对标 / 落地</b> 分开呈现。</div>';
    return;
  }
  if (title) title.textContent = bwCur.title || bwCur.id;
  if (acts) {
    acts.innerHTML = bwStatusTag(bwCur.status) +
      '<button class="btn ghost sm" data-bact="md" data-bwid="' + bwEsc(bwCur.id) + '">复制报告</button>' +
      '<button class="btn ghost sm" data-bact="retry" data-bwid="' + bwEsc(bwCur.id) + '">重跑</button>' +
      '<button class="btn ghost sm" data-bact="del" data-bwid="' + bwEsc(bwCur.id) + '">删除</button>';
  }
  if (tabs) {
    tabs.innerHTML = BW_TABS.map(t =>
      '<button class="pick' + (t[0] === bwTab ? ' on' : '') + '" data-bact="tab" data-bwtab="' +
      t[0] + '">' + bwEsc(t[1]) + '</button>').join('');
  }
  const ts = bwCur.targets || [];
  if (tp) {
    /* 目标切换与阶段 tab 是两个维度：加一行「目标」标签，免得两排胶囊看着像同一组 */
    tp.innerHTML = ts.length > 1 ? '<span class="hint">目标</span>' + ts.map((t, i) =>
      '<button class="pick' + (i === bwTarget ? ' on' : '') + '" data-bact="target" data-bwidx="' + i +
      '" title="' + bwEsc(t.ref || t.name) + '">' + bwEsc(t.name || t.ref) + '</button>').join('') : '';
  }
  view.innerHTML = bwViewHtml();
}
function bwViewHtml() {
  if (bwTab === 'survey') return bwViewSurvey();
  if (bwTab === 'digest') return bwViewDigest();
  if (bwTab === 'compare') return bwViewCompare();
  if (bwTab === 'adopt') return bwViewAdopt();
  return bwViewOverview();
}

function bwViewOverview() {
  const j = bwCur, ts = j.targets || [];
  const why = { ready: '四阶段全部通过。', partial: '有阶段被跳过或 LLM 未补全 —— 见下方「未完成项」。',
                failed: '有阶段失败。', running: '正在跑，已完成的阶段已可读。' };
  let h = '<div class="sp-cell" style="margin-bottom:10px"><div class="sp-sub">结论</div>' +
    '<div>' + bwStatusTag(j.status) + ' <span class="hint">' + bwEsc(why[j.status] || '') + '</span></div>';
  if (j.error) h += '<div class="hint" style="color:var(--danger)">任务错误：' + bwEsc(j.error) + '</div>';
  h += '</div>';

  /* 未完成项：跳过的、失败的、LLM 没补上的，一条一条摆出来 */
  const issues = [];
  ts.forEach(t => {
    const st = t.stages || {};
    Object.keys(st).forEach(k => {
      const v = st[k] || {};
      if (v.state === 'skip') issues.push([t.name || t.ref, bwStageCn(k), '跳过', v.reason || '']);
      if (v.state === 'fail') issues.push([t.name || t.ref, bwStageCn(k), '失败', v.error || '']);
      if (k === 'digest' && v.state === 'pass' && v.enriched === false) {
        issues.push([t.name || t.ref, 'LLM 归纳', '未补全', v.llm_error || '']);
      }
    });
    const dg = t.digest || {};
    if (dg.salvaged) issues.push([t.name || t.ref, 'LLM 归纳', '截断打捞', '只收到 summary，模块注解缺失']);
  });
  h += '<div class="sp-sub">未完成项（' + issues.length + '）</div>';
  h += issues.length
    ? '<div class="sp-list" style="margin-bottom:10px">' + issues.map(i =>
        '<div class="mem-item" style="flex-direction:column;align-items:stretch;gap:2px">' +
        '<div><b>' + bwEsc(i[0]) + '</b> · ' + bwEsc(i[1]) + ' ' + bwTag(i[2], i[2] === '失败' ? 'var(--danger)' : 'var(--warn)') + '</div>' +
        '<div class="hint">' + bwEsc(i[3] || '（无原因）') + '</div></div>').join('') + '</div>'
    : '<div class="hint" style="margin-bottom:10px">无：四阶段都跑完且 LLM 已补全。</div>';

  h += '<div class="sp-sub">目标</div><div class="tscroll" style="overflow-x:auto"><table><thead><tr>' +
    '<th>目标</th><th>文件</th><th>代码行</th><th>测试</th><th>结论</th></tr></thead><tbody>' +
    ts.map(t => {
      const sv = t.survey || {}, st = sv.stats || {};
      return '<tr><td style="max-width:170px" title="' + bwEsc(t.ref || t.name) + '">' +
        '<div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' + bwEsc(t.name || t.ref) + '</div>' +
        '<div class="hint">' + bwEsc((sv.license || {}).kind || 'unknown') + '</div></td>' +
        '<td style="font-variant-numeric:tabular-nums">' + (st.files != null ? st.files : '—') + '</td>' +
        '<td style="font-variant-numeric:tabular-nums">' + (st.code_loc || 0) + '</td>' +
        '<td style="font-variant-numeric:tabular-nums">' + (st.test_files || 0) + '</td>' +
        '<td>' + bwStatusTag(t.status) + '</td></tr>';
    }).join('') + '</tbody></table></div>';

  h += '<div class="hint" style="margin-top:10px">任务 ' + bwEsc(j.id) + ' · 引擎 ' +
    bwEsc(BW_ENGINE_CN[j.engine] || j.engine) + ' · 创建于 ' + bwEsc(String(j.created_at || '').replace('T', ' ').slice(0, 16)) +
    (j.note ? ' · 备注：' + bwEsc(j.note) : '') + '</div>';
  return h;
}

function bwViewSurvey() {
  const t = bwCurTarget();
  if (!t) return '<div class="sk-empty">该任务没有目标。</div>';
  const sv = t.survey || {}, st = sv.stats || {}, mods = sv.modules || [];
  let h = '<div class="sp-sub">' + bwEsc(t.name || t.ref) + ' · 体量</div>' +
    '<div class="tscroll" style="overflow-x:auto"><table><tbody>' +
    [['文件', (st.files != null ? st.files : '—') + '（跳过 ' + (st.skipped_total || 0) + '）'],
     ['总体积', bwBytes(st.bytes)],
     ['代码行', (st.code_loc || 0) + (mods.some(m => m.loc_estimated) ? '（tree 估算）' : '')],
     ['测试文件', st.test_files || 0],
     ['模块数', mods.length],
     ['许可证', ((sv.license || {}).kind || 'unknown') + ' · ' + ((sv.license || {}).why || '')],
     ['活跃度', bwWhen((sv.activity || {}).last_commit || (sv.activity || {}).pushed_at) +
       ((sv.activity || {}).stars != null ? ' · ★' + sv.activity.stars : '')]
    ].map(r => '<tr><td class="hint" style="width:84px">' + bwEsc(r[0]) + '</td><td>' + bwEsc(r[1]) + '</td></tr>').join('') +
    '</tbody></table></div>';

  /* 语言分布：<1% 的合并成「其他」——实测 agenthub 是 json 97% + 一堆 0%，
     平铺 8 个胶囊有 6 个零信息量，占屏且误导。 */
  const langs = Object.keys(sv.langs || {});
  if (langs.length) {
    const total = langs.reduce((a, k) => a + (sv.langs[k] || 0), 0) || 1;
    const pct = langs.map(k => [k, Math.round((sv.langs[k] || 0) * 100 / total)])
      .sort((a, b) => b[1] - a[1]);
    const main = pct.filter(p => p[1] >= 1).slice(0, 6);
    const restPct = pct.filter(p => !main.includes(p)).reduce((a, p) => a + p[1], 0);
    h += '<div class="sp-sub" style="margin-top:10px">语言分布（按字节）</div><div class="picks">' +
      main.map(p => bwTag(p[0] + ' ' + p[1] + '%')).join('') +
      (restPct > 0 ? bwTag('其他 ' + restPct + '%', 'var(--muted)') : '') + '</div>';
  }
  if ((sv.entrypoints || []).length) {
    h += '<div class="sp-sub" style="margin-top:10px">入口候选</div><div class="picks">' +
      (sv.entrypoints || []).slice(0, 6).map(p =>
        '<span class="tag" title="' + bwEsc(p) + '">' + bwEsc(bwShortPath(p)) + '</span>').join('') +
      '</div>';
  }
  if ((sv.deps || []).length) {
    h += '<div class="sp-sub" style="margin-top:10px">依赖（' + sv.deps.length + '）</div><div class="picks">' +
      bwChips(sv.deps, '', 16) + '</div>';
  }
  if ((sv.notes || []).length) {
    h += '<div class="sp-sub" style="margin-top:10px">注记</div><div class="sp-list">' +
      sv.notes.map(n => '<div class="mem-item"><span class="hint">' + bwEsc(n) + '</span></div>').join('') + '</div>';
  }
  const sk = sv.skipped || {};
  if (Object.keys(sk).length) {
    h += '<div class="sp-sub" style="margin-top:10px">跳过的目录（计数自报）</div><div class="picks">' +
      bwChips(Object.keys(sk).map(k => k + '×' + sk[k]), 'var(--muted)', 12) + '</div>';
  }
  if (mods.length) {
    const top = mods.slice(0, 12);
    const maxLoc = Math.max.apply(null, top.map(m => m.loc || 0)) || 1;
    h += '<div class="sp-sub" style="margin-top:10px">模块地图（前 ' + top.length + ' / 共 ' + mods.length + '）</div>' +
      '<div class="tscroll" style="overflow-x:auto"><table><thead><tr><th>模块</th><th>代码行</th><th>文件</th><th>测试</th><th style="width:90px">占比</th></tr></thead><tbody>' +
      top.map(m => '<tr><td>' + bwEsc(m.key) + (m.loc_estimated ? ' <span class="hint">(估)</span>' : '') + '</td>' +
        '<td style="font-variant-numeric:tabular-nums">' + (m.loc || 0) + '</td>' +
        '<td style="font-variant-numeric:tabular-nums">' + (m.files || 0) + '</td>' +
        '<td style="font-variant-numeric:tabular-nums">' + (m.tests || 0) + '</td>' +
        '<td><div class="sk-budget" style="margin:0"><i style="width:' +
        Math.max(2, Math.round((m.loc || 0) * 100 / maxLoc)) + '%"></i></div></td></tr>').join('') +
      '</tbody></table></div>';
  }
  return h;
}

function bwViewDigest() {
  const t = bwCurTarget();
  if (!t) return '<div class="sk-empty">该任务没有目标。</div>';
  const dg = t.digest || {}, mods = dg.modules || [];
  let h = '';
  if (dg.summary) {
    h += '<div class="sp-cell" style="margin-bottom:10px"><div class="sp-sub">逻辑摘要</div><div>' +
      bwEsc(dg.summary) + '</div><div class="hint" style="margin-top:6px">' +
      (dg.enriched ? (dg.salvaged ? 'LLM 归纳 · 截断打捞（模块注解缺失）' : 'LLM 归纳') : '词法兜底（LLM 未补全）') +
      (dg.llm_model ? ' · 模型 ' + bwEsc(dg.llm_model) : '') +
      (dg.prompt_chars ? ' · 只喂摘要 ' + dg.prompt_chars + ' 字符' : '') + '</div></div>';
  }
  if (dg.llm_error) {
    h += '<div class="hint" style="color:var(--warn);margin-bottom:8px">LLM 未补全：' + bwEsc(dg.llm_error) +
      '（下方词法契约仍有效）</div>';
  }
  if ((dg.llm_tries || []).length) {
    h += '<div class="hint" style="margin-bottom:10px">尝试记录：' + bwEsc(dg.llm_tries.join(' → ')) + '</div>';
  }
  if (!mods.length) return h + '<div class="sk-empty">没有可精读的模块（目标可能为空目录）。</div>';
  h += '<div class="sp-sub">模块契约（' + mods.length + '，按代码行取前 ' + mods.length + '）</div>';
  h += mods.map(m => {
    const c = m.contract || {}, sc = (m.score || {});
    const note = m.llm_note || {};
    return '<div class="sp-cell" style="margin-bottom:10px">' +
      '<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">' +
        '<b>' + bwEsc(m.key) + '</b>' + bwTag('借鉴分 ' + (sc.score != null ? sc.score : '—'),
          (sc.score || 0) >= 60 ? 'var(--ok)' : 'var(--muted)') +
        '<span class="hint">' + (m.loc || 0) + ' 行 · ' + (m.files || 0) + ' 文件 · 测试 ' + (m.tests || 0) + '</span>' +
      '</div>' +
      (sc.why || []).length ? '<div class="hint" style="margin:4px 0">' + bwEsc(sc.why.join('；')) + '</div>' : '' +
      '<div class="hint" style="margin-top:6px">导出</div><div class="picks">' + bwChips(c.exports, '', 10) + '</div>' +
      '<div class="hint" style="margin-top:6px">外部依赖</div><div class="picks">' + bwChips(c.imports, '', 10) + '</div>' +
      '<div class="hint" style="margin-top:6px">跨边界调用（移植需替换）</div><div class="picks">' +
        bwChips(c.boundary, 'var(--warn)', 8) + '</div>' +
      '<div class="hint" style="margin-top:6px">异常处理 ' + (c.error_handlers || 0) + ' 处 · 写操作 ' +
        (c.write_calls || 0) + ' 处</div>' +
      (note.duty ? '<div class="hint" style="margin-top:6px">LLM · 职责：' + bwEsc(note.duty) + '</div>' : '') +
      (note.contract ? '<div class="hint">LLM · 契约：' + bwEsc(note.contract) + '</div>' : '') +
      (note.risk ? '<div class="hint" style="color:var(--warn)">LLM · 风险：' + bwEsc(note.risk) + '</div>' : '') +
      '</div>';
  }).join('');
  return h;
}

function bwViewCompare() {
  const comp = ((bwCur || {}).meta || {}).compare || {};
  if (!comp.comparable) {
    return '<div class="sk-empty"><b>未出对标矩阵</b><br>' +
      bwEsc(comp.reason === 'need_two_targets' ? '需要 ≥2 个目标才谈得上对比。' : (comp.reason || '目标之间没有可比内容')) +
      '</div>';
  }
  const ts = bwCur.targets || [];
  const rows = comp.rows || [];
  const color = { '等价': 'var(--ok)', '部分重合': 'var(--warn)', '不可比': 'var(--muted)' };
  return '<div class="sp-sub">能力对齐（' + rows.length + ' 行）· 词面无重合记「不可比」，不等于对方没有</div>' +
    '<div class="tscroll" style="overflow-x:auto"><table><thead><tr><th>能力</th><th>判定</th>' +
    ts.map(t => '<th>' + bwEsc(t.name || t.ref) + '</th>').join('') + '</tr></thead><tbody>' +
    rows.slice(0, 40).map(r => '<tr><td>' + bwEsc(r.capability) + '</td><td>' +
      bwTag(r.verdict, color[r.verdict]) + '</td>' +
      (r.cells || []).map(c => '<td>' + (c.match === 'absent'
        ? '<span class="hint">—</span>'
        : bwEsc(c.match) + ' <span class="hint">' + c.loc + ' 行 / ' + c.exports + ' 导出</span>') + '</td>').join('') +
      '</tr>').join('') + '</tbody></table></div>';
}

function bwViewAdopt() {
  const t = bwCurTarget();
  if (!t) return '<div class="sk-empty">该任务没有目标。</div>';
  const plan = t.adopt || {}, items = plan.items || [];
  let h = '<div class="sp-sub">' + bwEsc(t.name || t.ref) + ' · 落地方案（只出方案，不改代码）</div>';
  if (plan.note) h += '<div class="hint" style="margin-bottom:8px">' + bwEsc(plan.note) + '</div>';
  if (!items.length) {
    h += '<div class="sk-empty">没有可落地的条目：要么两侧都有，要么两侧都没有。</div>';
  } else {
    h += items.slice(0, 20).map(it =>
      '<div class="sp-cell" style="margin-bottom:10px">' +
      '<div><b>' + bwEsc(it.capability) + '</b> ← ' + bwTag(it.borrow_from, 'var(--ok)') + '</div>' +
      '<div class="hint" style="margin-top:6px">契约：' + bwEsc(it.contract) + '</div>' +
      '<div class="hint">最小改动面：' + bwEsc(it.minimal_surface) + '</div>' +
      ((it.acceptance || []).length
        ? '<div class="hint" style="margin-top:6px">验收判据</div><div class="sp-list">' +
          it.acceptance.map(a => '<div class="mem-item" style="padding:4px 2px"><span class="hint">☐ ' + bwEsc(a) + '</span></div>').join('') + '</div>'
        : '') +
      ((it.risks || []).length
        ? '<div class="hint" style="color:var(--warn);margin-top:6px">风险：' + bwEsc(it.risks.join('；')) + '</div>'
        : '') +
      '</div>').join('');
  }
  if (plan.prompt_draft) {
    h += '<div class="sp-sub" style="margin-top:10px">Make your own 指令草稿（粘进 Claude）</div>' +
      '<pre class="hint" style="white-space:pre-wrap;background:var(--surface-2);padding:10px;border-radius:8px;margin:0">' +
      bwEsc(plan.prompt_draft) + '</pre>';
  }
  return h;
}

/* ── 数据流 ─────────────────────────────────────────────────────────── */
async function bwFetchJobs() {
  const d = await api('/api/borrow/jobs?limit=50');
  bwJobs = d.jobs || [];
  bwRenderFilterPicks();
  bwRenderList();
  return d;
}

async function bwOpen(id) {
  bwCur = await api('/api/borrow/jobs/' + encodeURIComponent(id));
  bwTarget = 0;
  bwRenderDetail();
  bwRenderList();          // 选中态要跟着变
  bwSchedule();
}

function bwSchedule() {
  if (bwTimer) { clearTimeout(bwTimer); bwTimer = 0; }
  if (!bwCur || (bwCur.status !== 'running' && bwCur.status !== 'queued')) return;
  bwTimer = setTimeout(async () => {
    bwTimer = 0;
    if (typeof curPage !== 'undefined' && curPage !== 'borrow') return;   // 离页即停
    try {
      await bwFetchJobs();
      if (bwCur) { bwCur = await api('/api/borrow/jobs/' + encodeURIComponent(bwCur.id)); bwRenderDetail(); }
      bwSchedule();
    } catch (e) { /* 下一轮再试；轮询不弹错，避免刷屏 */ }
  }, 2500);
}

async function borrowLoad() {
  const hint = document.getElementById('bwEngineHint');
  try {
    if (!bwEngines) { bwEngines = await api('/api/borrow/engines'); bwRenderEnginePicks(); }
    await bwFetchJobs();
    if (bwCur) {
      bwCur = await api('/api/borrow/jobs/' + encodeURIComponent(bwCur.id));
      bwRenderDetail();
      bwSchedule();
    } else if (bwJobs.length) {
      await bwOpen(bwJobs[0].id);
    } else {
      bwRenderDetail();
    }
  } catch (e) {
    if (hint) hint.textContent = '加载失败：' + (e.message || e);
  }
}

async function bwSubmit() {
  if (bwBusy) return;
  const raw = ((document.getElementById('bwTargets') || {}).value || '');
  const lines = raw.split('\n').map(s => s.trim()).filter(Boolean);
  const note = ((document.getElementById('bwNote') || {}).value || '').trim();
  const impText = ((document.getElementById('bwImport') || {}).value || '').trim();
  const targets = [];
  if (bwEngine === 'explore') {
    if (!impText) return toast('Explore 引擎需要粘贴作品页内容', 'err');
    targets.push({ ref: lines[0] || 'explore-import', text: impText });
  } else {
    if (!lines.length) return toast('请填写至少一个目标', 'err');
    if (lines.length > 5) return toast('目标上限 5 个', 'err');
    lines.forEach(l => targets.push({ ref: l }));
  }
  bwBusy = true;
  try {
    const job = await api('/api/borrow/jobs', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ engine: bwEngine, targets: targets, note: note })
    });
    toast('已提交：' + job.id, 'ok');
    bwTab = 'overview';
    await bwFetchJobs();
    await bwOpen(job.id);
  } catch (e) {
    toast('提交失败：' + (e.message || e), 'err');
  } finally {
    bwBusy = false;
  }
}

function bwClear() {
  ['bwTargets', 'bwImport', 'bwNote'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.value = '';
  });
  bwCountTargets();
}

async function bwCopyMd(id) {
  try {
    const d = await api('/api/borrow/jobs/' + encodeURIComponent(id) + '/report.md');
    const text = d.markdown || '';
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      toast('报告已复制（' + text.length + ' 字符）', 'ok');
    } else {
      toast('当前环境不支持剪贴板', 'err');
    }
  } catch (e) { toast('取报告失败：' + (e.message || e), 'err'); }
}

async function bwRetry(id) {
  try {
    const job = await api('/api/borrow/jobs/' + encodeURIComponent(id) + '/retry', { method: 'POST' });
    toast('已重跑：' + job.id, 'ok');
    await bwFetchJobs();
    await bwOpen(job.id);
  } catch (e) { toast('重跑失败：' + (e.message || e), 'err'); }
}

async function bwDelete(id) {
  if (!confirm('删除这条评估记录？（只删 hub 自己的账，不动目标项目）')) return;
  try {
    await api('/api/borrow/jobs/' + encodeURIComponent(id), { method: 'DELETE' });
    if (bwCur && bwCur.id === id) { bwCur = null; if (bwTimer) { clearTimeout(bwTimer); bwTimer = 0; } }
    await bwFetchJobs();
    bwRenderDetail();
  } catch (e) { toast('删除失败：' + (e.message || e), 'err'); }
}

/* ── 事件绑定：委托一次，容器不随重渲染换壳 ─────────────────────────── */
(function bwBind() {
  const bind = () => {
    const page = document.getElementById('page-borrow');
    if (!page || page.__bwBound) return;
    page.__bwBound = true;
    page.addEventListener('click', e => {
      const el = e.target.closest('[data-bact]');
      if (!el || !page.contains(el)) return;
      const act = el.dataset.bact, id = el.dataset.bwid;
      if (act === 'open' && id) bwOpen(id);
      else if (act === 'md' && id) bwCopyMd(id);
      else if (act === 'retry' && id) bwRetry(id);
      else if (act === 'del' && id) bwDelete(id);
      else if (act === 'submit') bwSubmit();
      else if (act === 'clear') bwClear();
      else if (act === 'engine') { bwEngine = el.dataset.bwengine || 'local'; bwRenderEnginePicks(); }
      else if (act === 'filter') { bwFilter = el.dataset.bwfilter || 'all'; bwRenderFilterPicks(); bwRenderList(); }
      else if (act === 'tab') { bwTab = el.dataset.bwtab || 'overview'; bwRenderDetail(); }
      else if (act === 'target') { bwTarget = Number(el.dataset.bwidx || 0); bwRenderDetail(); }
    });
    const tgt = document.getElementById('bwTargets');
    if (tgt) tgt.addEventListener('input', bwCountTargets);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();
})();