/* 18-collab.js — 协同工作台 v2（2026-11-29 第三轮）
 *
 * 设计判据（用户令：高效 / 智能 / 自动 / 准确）：
 * ① 先方案后花钱：dry_run 拆解 + 评审 → 任务卡片可编辑 → 确认后才落 run；
 * ② 一屏一请求：状态读 /api/tasks/overview，run 收尾读 /api/tasks/{id}/summary；
 * ③ 证据可见：结果页逐任务列产物路径/验收/成本三态；失败就地「继续执行」；
 * ④ 窄屏不丢结果：复用 HUB_NARROW_MQ，不另写断点；浮层只走唯一入口。
 *
 * 兼容：04-terminal-ws.js 的 taskBodyFromUi / enterTasksPage / openRun 仍委派到这里，
 * 旧按钮 ID（btnPreview/btnDecompose）保留；旧渲染器（runsBody/taskBody/runPanel）不动。
 */

/* ── 小工具 ─────────────────────────────────────────── */
function cbChip(id, text, tone) {
  var el = $(id);
  if (!el) return;
  el.textContent = text;
  el.classList.toggle('bad', tone === 'bad');
  el.classList.toggle('warn', tone === 'warn');
}

function cbStateInit() {
  if (!window.cbState) window.cbState = { plan: null, tab: 'live', run: null, summary: null };
  return window.cbState;
}

function cbEsc(v) { return escapeHtml(String(v == null ? '' : v)); }

/* ── 顶部状态条 ─────────────────────────────────────── */
async function cbLoadStatus() {
  var d;
  try { d = await api('/api/tasks/overview?days=7'); }
  catch (e) { cbChip('cbModels', '网关不可读：' + e.message, 'bad'); return; }
  cbApplyStatus(d);
}

function cbApplyStatus(d) {
  if (!d) return;
  var m = d.magpie || {};
  if (m.error) cbChip('cbModels', '网关：' + m.error, 'bad');
  else cbChip('cbModels', '网关 ' + (m.models == null ? '?' : m.models) + ' 个模型');
  var g = d.groups || {};
  if ($('cbModels') && g.enabled && g.map) {
    $('cbModels').title = '路由组：' + Object.keys(g.map).map(function (k) {
      return k + ' → ' + g.map[k];
    }).join('\n');
  }
  var provs = m.providers || {}, blocked = m.blocked || {};
  var names = Object.keys(provs);
  var txt = names.map(function (p) {
    var st = (provs[p] || {}).state, rem = (provs[p] || {}).remaining_pct;
    return p + (st === 'ok' ? '' : '(' + st + ')') + (rem == null ? '' : ' ' + rem + '%');
  }).join(' · ') || 'provider 未知';
  var bad = Object.keys(blocked);
  cbChip('cbProviders', txt, bad.length ? (bad.length === names.length ? 'bad' : 'warn') : '');
  if (bad.length && $('cbProviders')) $('cbProviders').title = bad.map(function (p) {
    return p + '：' + blocked[p];
  }).join('\n');
  var c = d.cost || {};
  cbChip('cbCredits', '近 7 天 ' + (c.credits == null ? '?' : c.credits) + ' credits'
    + (c.usd ? ' / $' + c.usd : '')
    + (c.unmatched ? '（' + c.unmatched + ' 条未回填）' : ''));
  var f = (d.flash || {}).observed || {}, p = (d.flash || {}).planned || {};
  cbChip('cbFlash', 'flash 实测 ' + (f.ratio == null ? '?' : Math.round(f.ratio * 100) + '%')
    + ' / 档位 ' + (p.ratio == null ? '?' : Math.round(p.ratio * 100) + '%'),
    f.ratio != null && f.ratio < 0.5 ? 'warn' : '');
  var r = d.runs || {};
  cbChip('cbRunning', '运行中 ' + (r.running || 0) + ' · 近 7 天 ' + (r.window || 0) + ' 条');
}

/* ── Agent 多选芯片 ──────────────────────────────────── */
var cbAgentSel = [];

function cbRenderAgents(pool) {
  var host = $('cbAgents');
  if (!host) return;
  var agents = (pool && pool.agents) || [];
  if (!agents.length) { host.innerHTML = '<span class="hint">读不到 agent 池</span>'; return; }
  host.innerHTML = agents.map(function (a) {
    var id = a.id || '';
    var ok = !!a.available;
    var why = escapeHtml(a.reason || '');
    var cls = 'cb-ag' + (cbAgentSel.indexOf(id) >= 0 ? ' on' : '');
    return '<button type="button" class="' + cls + '" data-ag="' + escapeHtml(id) + '"'
      + (ok ? '' : ' disabled title="' + why + '"')
      + ' title="' + escapeHtml((a.display || id) + (ok ? '' : '：' + a.reason)) + '">'
      + escapeHtml(id) + '</button>';
  }).join('');
  cbSyncAgentsHint();
}

function cbSyncAgentsHint() {
  var h = $('cbAgentsHint');
  if (!h) return;
  if (!cbAgentSel.length) { h.textContent = '未选 = 自动'; return; }
  h.textContent = '已选 ' + cbAgentSel.length + ' 个（' + (($('cbMode') || {}).value === 'spread' ? '轮转' : '硬指定') + '）';
}

function cbBindAgents() {
  var host = $('cbAgents');
  if (!host || host.dataset.bound) return;
  host.dataset.bound = '1';
  host.addEventListener('click', function (ev) {
    var b = ev.target.closest('[data-ag]');
    if (!b || b.disabled) return;
    var id = b.getAttribute('data-ag');
    var i = cbAgentSel.indexOf(id);
    if (i >= 0) cbAgentSel.splice(i, 1);
    else cbAgentSel.push(id);
    b.classList.toggle('on', i < 0);
    cbSyncAgentsHint();
    cbFillTaskModelSelect();
  });
}

/* ── Tab 切换（状态只活在内存，不写 localStorage）──────── */
var cbTabKey = 'live';

function cbTab(name) {
  var st = cbStateInit();
  cbTabKey = name || 'live';
  st.tab = cbTabKey;
  [].slice.call(document.querySelectorAll('#cbTabs .cb-tab')).forEach(function (b) {
    b.classList.toggle('on', b.getAttribute('data-ctab') === cbTabKey);
  });
  [].slice.call(document.querySelectorAll('#page-tasks .cb-view')).forEach(function (p) {
    p.classList.toggle('on', p.getAttribute('data-cpanel') === cbTabKey);
  });
  cbScrollToRight();
  if (cbTabKey === 'stats') {
    if (typeof loadTaskStats === 'function') loadTaskStats();
    cbLoadCostPerf();
  }
  if (cbTabKey === 'result' && (st.run || (typeof currentRun !== 'undefined' && currentRun))) {
    cbLoadRunSummary(st.run || currentRun);
  }
}

function cbBindTabs() {
  var tabs = $('cbTabs');
  if (!tabs || tabs.dataset.bound) return;
  tabs.dataset.bound = '1';
  tabs.addEventListener('click', function (ev) {
    var b = ev.target.closest('[data-ctab]');
    if (b) cbTab(b.getAttribute('data-ctab'));
  });
}

/* 窄屏把右栏滚进视口。断点复用全站唯一 HUB_NARROW_MQ。 */
function cbScrollToRight() {
  try {
    if (typeof HUB_NARROW_MQ === 'undefined' || !HUB_NARROW_MQ.matches) return;
    var right = document.querySelector('#page-tasks .cb-right');
    var cb = document.querySelector('#page-tasks .cb');
    if (!right || !cb) return;
    var off = right.getBoundingClientRect().top - cb.getBoundingClientRect().top;
    cb.scrollTop = Math.max(0, cb.scrollTop + off - 6);
  } catch (e) { /* 滚动只是便利，失败不影响内容 */ }
}

function cbBindLeftToggle() {
  var hd = $('cbLeftToggle'), left = $('cbLeft');
  if (!hd || !left || hd.dataset.bound) return;
  hd.dataset.bound = '1';
  hd.addEventListener('click', function () {
    var on = !left.classList.contains('open');
    left.classList.toggle('open', on);
    hd.setAttribute('aria-expanded', on ? 'true' : 'false');
    var h = $('cbLeftHint');
    if (h) h.textContent = on ? '点收起' : '点开展开参数';
    if (on) { var t = $('taskGoal'); if (t) t.focus(); }
  });
}

/* ── 请求体：显式选择即硬约束 ─────────────────────────── */
function cbTaskBodyFromUi() {
  var st = cbStateInit();
  var body = { goal: ($('taskGoal') || {}).value || '', auto_run: true };
  body.goal = String(body.goal).trim();
  if (cbAgentSel.length) {
    body.agents = cbAgentSel.slice();
    body.force_agents = true;
    body.assign_mode = (($('cbMode') || {}).value === 'spread') ? 'spread' : 'auto';
  }
  var profile = ($('cbProfile') || {}).value || 'balanced';
  var r = $('taskRounds');
  var rounds = r && r.value ? parseInt(r.value, 10) : 1;
  if (profile === 'fast') { body.plan_review = false; body.rounds = 1; }
  else if (profile === 'deep') { body.plan_review = true; body.rounds = Math.max(2, rounds || 1); }
  else { body.plan_review = true; body.rounds = rounds || 1; }
  var m = $('taskModel');
  if (m && m.value) body.model = m.value;
  var b = $('cbBudget');
  var budget = b && b.value ? parseInt(b.value, 10) : 0;
  if (budget > 0) body.budget_tokens = budget;
  return body;
}

/* ── 生成方案（dry_run）──────────────────────────────── */
async function cbPreview() {
  var body = cbTaskBodyFromUi();
  if (!body.goal) return toast('请输入目标', 'err');
  body.dry_run = true; body.auto_run = false;
  var btn = $('btnPreview');
  if (btn) { btn.disabled = true; btn.textContent = '生成中…'; }
  var hint = $('taskPreview');
  if (hint) hint.textContent = '拆解与评审中（不落库、不派活）…';
  /* 2026-11-30（用户令）：「重新生成要把 parallel · 1 条提醒全部优化完善，
     直到没有提醒才能启动」。所以这里不是一次请求：拿上一轮的 warnings 当**硬约束**
     重拆，最多 3 轮，保留提醒最少的那份。3 轮还有提醒 ⇒ 不自动放行（闸门在 cbEnableConfirm）。 */
  var MAX_FIX = 3;
  var best = null;
  var lastErr = '';
  try {
    for (var round = 1; round <= MAX_FIX; round++) {
      if (btn) btn.textContent = round === 1 ? '生成中…' : ('优化中 ' + round + '/' + MAX_FIX + '…');
      if (hint && round > 1) {
        hint.textContent = '正在按上一轮 ' + ((best && best.warnings) || []).length
          + ' 条提醒重新拆解（第 ' + round + '/' + MAX_FIX + ' 轮）…';
      }
      var d = await api('/api/tasks/decompose', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      if (!best || cbWarnCount(d) < cbWarnCount(best)) best = d;
      if (cbPlanClean(d)) break;
      /* 下一轮约束 = 阻断提醒 + 评审建议 + 评审失败原因（评审没跑完也是“未完善”）。 */
      var feed = (d.warnings || []).concat(d.advisories || []).slice(0, 12);
      if (d.review && d.review.ok === false && d.review.error) {
        feed = feed.concat(['上一轮评审未完成：' + d.review.error + '（本轮必须产出一份可评审、可验收的计划）']);
      }
      if (!feed.length) break;
      body.fix_warnings = feed;
    }
    var st = cbStateInit();
    st.plan = JSON.parse(JSON.stringify(best || {}));
    cbRenderPlan(st.plan);
    cbEnableConfirm(cbPlanClean(st.plan));
    cbTab('plan');
    var n = cbWarnCount(st.plan);
    if (hint) hint.textContent = cbPlanOneLine(st.plan);
    if (cbPlanClean(st.plan)) toast('方案已完善：无提醒，可确认启动', 'ok');
    else toast('仍有 ' + n + ' 条提醒：点「重新生成」继续优化，清零后才能启动', 'warn');
  } catch (e) {
    lastErr = e.message || String(e);
    if (hint) hint.textContent = '生成失败：' + lastErr;
    toast('生成失败：' + lastErr, 'err');
  }
  if (btn) { btn.disabled = false; btn.textContent = '重新生成'; }
}

/* 计划「是否完善」的唯一判据：**零提醒**且评审跑完（ok!==false）。
   2026-11-30 用户令：有提醒就不许启动 —— 闸门放在这一处，预览与启动共用。 */
function cbWarnCount(d) {
  return ((d && d.warnings) || []).length;
}

/* 评审建议（不拦启动）：开放集合，实测“越重生成越多”（6→3→6），所以只展示 + 回写。 */
function cbAdvCount(d) {
  return ((d && d.advisories) || []).length;
}

function cbPlanClean(d) {
  if (!d) return false;
  var rev = d.review || {};
  /* advisories 不计入 —— 见 cbAdvCount 注释与 tasks_dag.py 里的两档判定。 */
  return cbWarnCount(d) === 0 && rev.ok !== false;
}

/* 「仅重新评审」：用户改完卡片后，不必重新拆解就能重跑评审。
   旧实现在 `tasks` 非空时直接跳过评审 ⇒ “改完可能清零”这条路不存在，只能再拆一次。 */
async function cbReReview() {
  var st = cbStateInit();
  if (!st.plan || !(st.plan.tasks || []).length) return toast('先生成方案', 'err');
  var btn = $('btnPreview');
  if (btn) { btn.disabled = true; btn.textContent = '评审中…'; }
  var hint = $('taskPreview');
  if (hint) hint.textContent = '重新评审当前计划（不重新拆解、不落库）…';
  try {
    var body = cbTaskBodyFromUi();
    var d = await api('/api/tasks/decompose', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        goal: body.goal, tasks: st.plan.tasks, dry_run: true,
        plan_review: true, verify_kind: 'nonempty'
      })
    });
    st.plan = JSON.parse(JSON.stringify(d || {}));
    cbRenderPlan(st.plan);
    cbEnableConfirm(cbPlanClean(st.plan));
    cbTab('plan');
    if (hint) hint.textContent = cbPlanOneLine(st.plan);
    if (cbPlanClean(st.plan)) toast('评审通过：无提醒，可确认启动', 'ok');
    else toast('仍有 ' + cbWarnCount(st.plan) + ' 条提醒：继续改卡片或重新生成', 'warn');
  } catch (e) {
    if (hint) hint.textContent = '评审失败：' + e.message;
    toast('评审失败：' + e.message, 'err');
  }
  if (btn) { btn.disabled = false; btn.textContent = '重新生成'; }
}

function cbEnableConfirm(on) {
  ['btnDecompose', 'cbPlanRunBottom'].forEach(function (id) {
    var b = $(id); if (b) b.disabled = !on;
  });
}

function cbPlanOneLine(d) {
  var n = ((d && d.tasks) || []).length;
  var w = ((d && d.warnings) || []).length;
  var rev = (d && d.review) || {};
  var a = cbAdvCount(d);
  return '拆出 ' + n + ' 个任务 · ' + (d.pattern || 'parallel')
    + (rev.verdict ? ' · 评审 ' + rev.verdict : '')
    + (w ? ' · ' + w + ' 条阻断提醒' : ' · 无阻断提醒')
    + (a ? ' · ' + a + ' 条评审建议' : '');
}

function cbPlanMeta(d) {
  var rev = d.review || {}, ws = d.warnings || [];
  var html = '<span class="cb-badge">' + cbEsc(d.pattern || 'parallel') + '</span>'
    + '<span class="cb-badge">' + ((d.tasks || []).length) + ' 个任务</span>'
    + '<span class="cb-badge ' + ((rev.ok === false || rev.verdict === 'issues' || ws.length) ? 'warn' : 'ok') + '">'
    + (rev.ok === false ? '评审未完成' + (rev.error ? '：' + rev.error : '') : (rev.verdict || 'ok')) + '</span>';
  if (d.estimate && d.estimate.tokens) {
    html += '<span class="cb-badge">预估 ~' + d.estimate.tokens + ' tokens</span>';
  }
  /* 2026-11-30（用户令）：提醒未清零 / 评审未完成 ⇒ **不许启动**。
     这里把闸门写成可见的一句话（按钮 disabled 已在 cbEnableConfirm）。 */
  if (!cbPlanClean(d)) {
    html += '<div class="cb-warn" style="flex-basis:100%"><div>· 🚫 方案未完善：'
      + (cbWarnCount(d) ? cbWarnCount(d) + ' 条提醒待消除' : '')
      + ((rev.ok === false) ? (cbWarnCount(d) ? ' + ' : '') + '评审未完成' : '')
      + ' —— 点「重新生成」自动修正，清零后才能启动</div></div>';
  } else {
    html += '<div class="cb-warn" style="flex-basis:100%;color:var(--ok)"><div>· ✅ 无提醒、评审已完成：可确认启动</div></div>';
  }
  if (ws.length) {
    html += '<div class="cb-warn" style="flex-basis:100%">' + ws.slice(0, 6).map(function (x) {
      return '<div>· ' + cbEsc(x) + '</div>';
    }).join('') + '</div>';
  }
  /* 评审建议与阻断提醒**分开展示**：用户能一眼分清「必须先修的」与「评审员的意见」。 */
  var adv = d.advisories || [];
  if (adv.length) {
    html += '<div class="cb-warn" style="flex-basis:100%;opacity:.85">'
      + '<div>· 评审建议 ' + adv.length + ' 条（不拦启动，点「重新生成」会一并修正）</div>'
      + adv.slice(0, 5).map(function (x) { return '<div style="padding-left:12px">· ' + cbEsc(x) + '</div>'; }).join('')
      + '</div>';
  }
  var meta = $('cbPlanMeta');
  if (meta) meta.innerHTML = html;
}

function cbRenderPlan(d) {
  cbPlanMeta(d || {});
  var host = $('cbPlanBody');
  if (!host) return;
  var tasks = (d && d.tasks) || [];
  if (!tasks.length) {
    host.innerHTML = '<div class="hint" style="padding:10px">还没有任务。点「生成方案」。</div>';
  } else {
    host.innerHTML = tasks.map(function (t, i) {
      var accept = t.accept ? JSON.stringify(t.accept) : '';
      return '<div class="cb-card" data-tid="' + cbEsc(t.id) + '">'
        + '<div class="cb-card-hd">'
        + '<span class="cb-badge">' + cbEsc(t.id) + '</span>'
        + '<span class="cb-badge">' + cbEsc(t.role || 'implement') + '</span>'
        + '<span class="grow"><input data-field="title" value="' + cbEsc(t.title || '') + '" placeholder="任务标题"></span>'
        + '<span class="cb-badge">' + cbEsc(t.model_class || 'auto') + '</span>'
        + '</div>'
        + '<textarea data-field="action" placeholder="自包含的执行指令">' + cbEsc(t.action || t.task || '') + '</textarea>'
        + '<div class="cb-grid">'
        + '<label>执行者<select data-field="agent_id">' + cbAgentOptions(t.agent_id) + '</select></label>'
        + '<label>模型类<select data-field="model_class">' + cbModelClassOptions(t.model_class) + '</select></label>'
        + '<label>角色<select data-field="role">' + cbRoleOptions(t.role) + '</select></label>'
        + '<label>依赖（逗号）<input data-field="deps" value="' + cbEsc((t.deps || []).join(',')) + '"></label>'
        + '<label>文件（逗号）<input data-field="files" value="' + cbEsc((t.files || []).join(',')) + '"></label>'
        + '<label>产物路径<input data-field="deliverable" value="' + cbEsc(t.deliverable || '') + '"></label>'
        + '<label>最多分钟<input data-field="max_minutes" type="number" min="0" max="120" value="' + cbEsc(t.max_minutes || 0) + '"></label>'
        + '</div>'
        + '<label>验收（JSON 数组；kind=artifact/text/json）<textarea data-field="accept">' + cbEsc(accept) + '</textarea></label>'
        + '<div class="cb-grid">'
        + '<label>回退<textarea data-field="rollback">' + cbEsc(t.rollback || '') + '</textarea></label>'
        + '<label>checkpoint<textarea data-field="checkpoint">' + cbEsc(t.checkpoint || '') + '</textarea></label>'
        + '</div>'
        + '</div>';
    }).join('');
    cbBindPlanEdit();
  }
  var hint = $('cbPlanHint');
  if (hint) hint.textContent = cbPlanOneLine(d || {});
}

function cbAgentOptions(cur) {
  var ids = ['claude','jcode','claude-code','codex','dsh','pi','codebuddy','grok','hermes','omp','cursor'];
  return ids.map(function (a) {
    return '<option value="' + a + '"' + (a === cur ? ' selected' : '') + '>' + a + '</option>';
  }).join('');
}

function cbModelClassOptions(cur) {
  var opts = [['auto','自动'],['cheap','便宜'],['standard','标准'],['strong','强'],['agent-default','agent 默认']];
  return opts.map(function (o) {
    return '<option value="' + o[0] + '"' + (o[0] === (cur || 'auto') ? ' selected' : '') + '>' + o[1] + '</option>';
  }).join('');
}

function cbRoleOptions(cur) {
  return ['research','implement','review','synthesize'].map(function (r) {
    return '<option value="' + r + '"' + (r === (cur || 'implement') ? ' selected' : '') + '>' + r + '</option>';
  }).join('');
}

function cbBindPlanEdit() {
  var host = $('cbPlanBody');
  if (!host || host.dataset.bound) return;
  host.dataset.bound = '1';
  function findTask(el) {
    var card = el.closest('[data-tid]');
    if (!card) return null;
    var st = cbStateInit();
    var id = card.getAttribute('data-tid');
    return (st.plan && (st.plan.tasks || []).find(function (t) { return t.id === id; })) || null;
  }
  function apply(el) {
    var t = findTask(el); if (!t) return;
    var f = el.getAttribute('data-field');
    var v = el.value;
    if (f === 'deps' || f === 'files') {
      t[f] = v.split(',').map(function (x) { return x.trim(); }).filter(Boolean);
    } else if (f === 'max_minutes') {
      t[f] = parseInt(v || '0', 10) || 0;
    } else if (f === 'accept') {
      try { t[f] = v.trim() ? JSON.parse(v) : []; }
      catch (e) { t[f] = v; }
    } else {
      t[f] = v;
    }
  }
  host.addEventListener('change', function (ev) {
    if (ev.target.matches('[data-field]')) apply(ev.target);
  });
  host.addEventListener('input', function (ev) {
    if (ev.target.matches('[data-field]')) apply(ev.target);
  });
}

/* ── 确认启动（不重新拆解）──────────────────────────── */
async function cbConfirm() {
  var st = cbStateInit();
  if (!st.plan || !(st.plan.tasks || []).length) return toast('先生成方案', 'err');
  /* 后端闸门的前置同口径（防绕过：按钮被 JS 强开的场景）。 */
  if (!cbPlanClean(st.plan)) {
    return toast('还有 ' + cbWarnCount(st.plan) + ' 条提醒未消除，先点「重新生成」', 'err');
  }
  var body = cbTaskBodyFromUi();
  body.tasks = st.plan.tasks;
  body.dry_run = false;
  body.auto_run = true;
  var btn = $('btnDecompose');
  if (btn) { btn.disabled = true; btn.textContent = '启动中…'; }
  try {
    var d = await api('/api/tasks/plan/run', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        goal: body.goal, tasks: body.tasks, verify_kind: 'nonempty',
        budget_tokens: body.budget_tokens, rounds: body.rounds || 1,
        auto_run: true, model: body.model, agents: body.agents || null
      })
    });
    st.run = d.run_id || null;
    st.summary = null;
    if (d.run_id) {
      currentRun = d.run_id;
      toast('已启动 ' + d.run_id + '（' + (d.tasks || []).length + ' 个任务）', 'ok');
      cbTab('live');
      refreshTasks();
      if (typeof openRun === 'function') openRun(d.run_id);
    } else {
      toast('启动失败：没有 run_id', 'err');
    }
  } catch (e) {
    // 过渡兼容：生产进程尚未重启时 /plan/run 还是 404；回落到旧 decompose，
    // 避免「新页面 + 旧后端」直接报错。重启后这条分支自然不再走。
    if (/404|not found/i.test(e.message || '')) {
      try {
        delete body.dry_run;
        body.auto_run = true;
        var old = await api('/api/tasks/decompose', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body)
        });
        st.run = old.run_id || null;
        if (old.run_id) {
          currentRun = old.run_id;
          toast('旧后端：已按当前参数重新拆解启动（未保留卡片编辑）', 'warn');
          cbTab('live'); refreshTasks();
          if (typeof openRun === 'function') openRun(old.run_id);
        }
      } catch (e2) {
        toast('启动失败：' + e2.message, 'err');
      }
    } else {
      toast('启动失败：' + e.message, 'err');
    }
  }
  if (btn) { btn.disabled = false; btn.textContent = '确认启动'; }
}

/* ── 结果页：汇总 + 证据 ─────────────────────────────── */
async function cbLoadRunSummary(runId) {
  if (!runId) return;
  var st = cbStateInit();
  st.run = runId;
  var host = $('cbResultBody');
  if (host) host.innerHTML = '<div class="hint" style="padding:10px">读取中…</div>';
  try {
    var sum = await api('/api/tasks/' + encodeURIComponent(runId) + '/summary');
    var detail = await api('/api/tasks/' + encodeURIComponent(runId));
    st.summary = sum;
    cbRenderResult(sum, detail);
  } catch (e) {
    // 过渡兼容：旧后端没有 /summary；从 /api/tasks/{id} 拼一份同形数据。
    try {
      var d = await api('/api/tasks/' + encodeURIComponent(runId));
      cbRenderResult(cbLegacySummary(runId, d.tasks || []), d);
    } catch (e2) {
      if (host) host.innerHTML = '<div class="hint" style="padding:10px">读取失败：' + cbEsc(e2.message) + '</div>';
    }
  }
}

function cbLegacySummary(runId, tasks) {
  var n = {}, credits = 0, usd = 0, flash = 0, ev = [], fails = [];
  tasks.forEach(function (t) {
    var st = t.status || ''; n[st] = (n[st] || 0) + 1;
    credits += Number(t.credits || 0); usd += Number(t.cost_usd || 0);
    if (String(t.model || t.model_planned || '').toLowerCase().indexOf('flash') >= 0) flash++;
    ev.push({task_id: t.task_id, status: st, title: t.title || '', agent_id: t.agent_id || '',
             model: t.model || t.model_planned || '', deliverable: t.deliverable || '',
             accept: t.accept_json || '', verify_reason: t.verify_reason || '',
             accepted_by: t.accepted_by || '', cost_confidence: t.cost_confidence || '',
             credits: t.credits, cost_usd: t.cost_usd, duration_ms: t.duration_ms});
    if (st === 'failed' || st === 'blocked') {
      fails.push({task_id: t.task_id, status: st, error: t.error || t.verify_reason || ''});
    }
  });
  var auto = tasks.filter(function (t) { return t.status === 'success' && t.accepted_by === 'auto'; }).length;
  var manual = tasks.filter(function (t) { return t.status === 'success' && t.accepted_by && t.accepted_by !== 'auto'; }).length;
  var unattr = tasks.filter(function (t) { return t.status === 'success' && !t.accepted_by; }).length;
  return {run_id: runId, counts: n, total: tasks.length,
          success: {n: n.success || 0, auto: auto, manual: manual, unattributed: unattr},
          cost: {credits: Math.round(credits * 1000) / 1000, usd: Math.round(usd * 10000) / 10000,
                 unmatched: tasks.filter(function (t) { return !t.cost_confidence; }).length},
          flash: {observed: flash, total: tasks.length,
                  ratio: tasks.length ? flash / tasks.length : null},
          failures: fails, evidence: ev};
}

function cbRenderResult(sum, detail) {
  var host = $('cbResultBody');
  if (!host) return;
  var tasks = (detail && detail.tasks) || [];
  // 结论出口由**后端**给定（/summary 的 synthesize_task_id + summary_text）：
  // 旧前端只认 `t_sum*` / role=synthesize，而 Leader 自己写的聚合节点常常是 `t7`
  // 且 role=implement ⇒ 跑完了还写「还没有汇总产物」（实测 run f5ab16d2f5）。
  var synthId = sum.synthesize_task_id || '';
  var synth = (synthId && tasks.find(function (t) { return t.task_id === synthId; }))
    || tasks.find(function (t) { return t.id && t.id.indexOf('t_sum') === 0; })
    || tasks.find(function (t) { return t.role === 'synthesize'; });
  var synthText = sum.summary_text
    || (synth && (synth.output || synth.error)) || '';
  var s = sum.success || {}, c = sum.cost || {}, f = sum.flash || {};
  var html = '<div style="padding:8px 12px">'
    + '<span class="cb-badge ok">成功 ' + (s.n || 0) + '</span> '
    + '<span class="cb-badge">机器验收 ' + (s.auto || 0) + '</span> '
    + '<span class="cb-badge">人工举证 ' + (s.manual || 0) + '</span> '
    + '<span class="cb-badge ' + ((s.unattributed || 0) ? 'bad' : '') + '">无归属 ' + (s.unattributed || 0) + '</span> '
    + '<span class="cb-badge">credits ' + (c.credits || 0) + '</span> '
    + '<span class="cb-badge">$' + (c.usd || 0) + '</span> '
    + '<span class="cb-badge ' + ((c.unmatched || 0) ? 'warn' : '') + '">未回填 ' + (c.unmatched || 0) + '</span> '
    + '<span class="cb-badge">flash ' + (f.ratio == null ? '?' : Math.round(f.ratio * 100) + '%') + '</span>'
    + '</div>';
  html += '<div class="cb-result-h">汇总答案'
    + (synthId ? ' <span class="hint">(' + cbEsc(synthId) + ')</span>' : '') + '</div>';
  html += '<div class="cb-result-pre">' + cbEsc(synthText || '（还没有汇总产物）') + '</div>';
  if ((sum.failures || []).length) {
    html += '<div class="cb-result-h">失败 / 阻塞</div>';
    html += '<div class="cb-result-pre">' + sum.failures.map(function (x) {
      return x.task_id + ' [' + x.status + '] ' + (x.error || '');
    }).join('\n') + '</div>';
  }
  html += '<div class="cb-result-h">逐任务证据</div>';
  html += '<table class="cb-evidence"><thead><tr><th>任务</th><th>状态</th><th>执行者</th><th>模型</th>'
    + '<th>产物</th><th>验收</th><th>credits</th><th>原因</th><th></th></tr></thead><tbody>';
  (sum.evidence || []).forEach(function (e) {
    var retry = (e.status === 'failed' || e.status === 'blocked')
      ? '<button class="btn ghost sm" data-cb-retry="' + cbEsc(e.task_id) + '" data-cb-run="' + cbEsc(sum.run_id) + '">继续执行</button>'
      : '';
    html += '<tr><td>' + cbEsc(e.task_id) + '</td><td>' + cbEsc(e.status) + '</td>'
      + '<td>' + cbEsc(e.agent_id) + '</td><td>' + cbEsc(e.model) + '</td>'
      + '<td>' + cbEsc(e.deliverable) + '</td>'
      + '<td>' + cbEsc((e.accept || '').slice(0, 80)) + '</td>'
      + '<td>' + cbEsc(e.credits) + '</td>'
      + '<td>' + cbEsc((e.verify_reason || '').slice(0, 120)) + '</td>'
      + '<td>' + retry + '</td></tr>';
  });
  html += '</tbody></table>';
  host.innerHTML = html;
  cbBindOutcome();
  cbBindResultActions();
}

function cbBindResultActions() {
  var host = $('cbResultBody');
  if (!host || host.dataset.boundRetry) return;
  host.dataset.boundRetry = '1';
  host.addEventListener('click', function (ev) {
    var b = ev.target.closest('[data-cb-retry]');
    if (!b) return;
    ev.stopPropagation();
    cbRetryTask(b.getAttribute('data-cb-run'), b.getAttribute('data-cb-retry'), b);
  });
}

/* ── 执行结果摘要条（保留旧契约）───────────────────── */
var cbOutcomeBound = false;

function cbRenderOutcome(runId, tasks) {
  var host = $('cbOutcome');
  if (!host) return;
  var n = { success: 0, failed: 0, running: 0, pending: 0, blocked: 0 };
  var fails = [];
  (tasks || []).forEach(function (t) {
    var st = t.status || '';
    if (st === 'success') n.success++;
    else if (st === 'failed') { n.failed++; fails.push(t); }
    else if (st === 'running' || st === 'verifying' || st === 'submitted') n.running++;
    else if (st === 'blocked') { n.blocked++; fails.push(t); }
    else n.pending++;
  });
  var html = ''
    + '<span class="cb-oc ok">✓ 成功 ' + n.success + '</span>'
    + '<span class="cb-oc bad">✗ 失败 ' + n.failed + '</span>'
    + (n.blocked ? '<span class="cb-oc bad">⛔ 阻塞 ' + n.blocked + '</span>' : '')
    + '<span class="cb-oc run">▶ 运行中 ' + n.running + '</span>'
    + '<span class="cb-oc wait">⧗ 待执行 ' + n.pending + '</span>';
  if (fails.length) {
    html += '<div class="cb-fails">' + fails.map(function (t) {
      var why = (t.error || t.verify_reason || '无原因记录');
      if (why.length > 90) why = why.slice(0, 90) + '…';
      return '<div class="cb-fail"><span class="tid">' + escapeHtml(t.task_id) + '</span>'
        + '<span class="why" title="' + escapeHtml(t.error || '') + '">'
        + escapeHtml(why) + '</span>'
        + '<button class="btn ghost sm" data-cb-retry="' + escapeHtml(t.task_id) + '"'
        + ' data-cb-run="' + escapeHtml(runId) + '">继续执行</button></div>';
    }).join('') + '</div>';
  }
  host.innerHTML = html;
  cbBindOutcome();
}

function cbBindOutcome() {
  var host = $('cbOutcome');
  if (!host || cbOutcomeBound) return;
  cbOutcomeBound = true;
  host.addEventListener('click', function (ev) {
    var b = ev.target.closest('[data-cb-retry]');
    if (!b) return;
    ev.stopPropagation();
    cbRetryTask(b.getAttribute('data-cb-run'), b.getAttribute('data-cb-retry'), b);
  });
}

async function cbRetryTask(runId, taskId, btn) {
  if (!runId || !taskId) return;
  if (btn) { btn.disabled = true; btn.textContent = '加入中…'; }
  try {
    await api('/api/tasks/' + runId + '/retry', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ task_id: taskId })
    });
    toast(taskId + ' 已重新加入待执行', 'ok');
    runSigLast = '';
    if (typeof openRun === 'function') openRun(runId);
    if (typeof refreshTasks === 'function') refreshTasks();
    cbLoadRunSummary(runId);
  } catch (e) {
    toast('重新加入失败：' + e.message, 'err');
    if (btn) { btn.disabled = false; btn.textContent = '继续执行'; }
  }
}

/* ── 汇总：成本 × 成功率（两个端点 join，不在前端重算）── */
async function cbLoadCostPerf() {
  var host = $('statsCostPerf');
  if (!host) return;
  var days = ($('statsDays') || {}).value || '30';
  var perf = {}, cost = {};
  try {
    var d = await api('/api/tasks/stats?days=' + encodeURIComponent(days));
    (d.combos || []).forEach(function (c) {
      var k = c.model_eff || c.model || '';
      if (!k) return;
      var slot = perf[k] || (perf[k] = { n: 0, ok: 0 });
      slot.n += Number(c.n || 0);
      slot.ok += Number(c.ok || 0);
    });
  } catch (e) { /* 取不到就只显示成本，不编造 */ }
  try {
    var c2 = await api('/api/tasks/costs?group_by=model');
    (c2.rows || []).forEach(function (r) {
      var k = r.k || '';
      if (k) cost[k] = { credits: Number(r.credits || 0), usd: Number(r.cost_usd || 0), n: Number(r.n || 0) };
    });
  } catch (e) { /* 同理 */ }
  var keys = Object.keys(perf).concat(Object.keys(cost).filter(function (k) { return !perf[k]; }));
  if (!keys.length) { host.innerHTML = '<tr><td colspan="7" class="hint">暂无数据</td></tr>'; return; }
  var rows = keys.map(function (k) {
    var p = perf[k] || { n: 0, ok: 0 };
    var c = cost[k] || { credits: 0, usd: 0, n: 0 };
    return { k: k, n: p.n, ok: p.ok,
             rate: p.n ? Math.round(p.ok / p.n * 100) + '%' : '—',
             credits: Math.round(c.credits * 1000) / 1000,
             usd: Math.round(c.usd * 10000) / 10000,
             per: c.n ? Math.round(c.credits / c.n * 1000) / 1000 : '—',
             sortKey: c.credits };
  });
  rows.sort(function (a, b) { return b.sortKey - a.sortKey; });
  host.innerHTML = rows.map(function (r) {
    return '<tr><td style="font-family:var(--font-mono);font-size:var(--fs-xs)">' + cbEsc(r.k) +
      '</td><td>' + r.n + '</td><td>' + r.ok + '</td><td>' + r.rate + '</td><td>' +
      r.credits + '</td><td>$' + r.usd + '</td><td>' + r.per + '</td></tr>';
  }).join('');
}

/* ── 模型下拉 ───────────────────────────────────────── */
async function cbFillTaskModelSelect() {
  var sel = $('taskModel');
  if (!sel) return;
  var hint = $('taskPreview');
  if (cbAgentSel.length > 1) {
    sel.innerHTML = '<option value="">模型：自动（多 agent 各自最合适）</option>';
    sel.value = '';
    if (hint) hint.textContent = '已选多个 Agent：模型按各自模型域自动选，不钉死。';
    return;
  }
  var agent = cbAgentSel[0] || '';
  sel.innerHTML = '<option value="">模型：自动（magpie 路由组）</option>';
  sel.value = '';
  if (!agent) {
    if (hint) hint.textContent = '未指定 Agent = 自动混排：模型由模型类/难度→magpie 路由组。';
    return;
  }
  try {
    var d = await api('/api/models?agent_id=' + encodeURIComponent(agent));
    var list = (d && d.models) || [];
    if (!list.length) {
      if (hint) hint.textContent = '该 Agent 没有可列模型；留空用自动。';
      return;
    }
    sel.innerHTML += list.map(function (m) {
      var tag = m.billing === 'free' ? ' · 免费' : '';
      return '<option value="' + escapeHtml(m.id) + '">' + escapeHtml(m.id) + tag + '</option>';
    }).join('');
    if (hint) hint.textContent = '已指定 ' + agent + '：可钉死具体模型，留空按路由组。';
  } catch (e) {
    if (hint) hint.textContent = '模型清单拉取失败：' + e.message;
  }
}

/* ── 进页入口 ───────────────────────────────────────── */
async function cbEnterTasksPage() {
  cbBindTabs();
  cbTab(cbTabKey);
  cbBindAgents();
  cbBindLeftToggle();
  var pool = null;
  try { pool = await api('/api/tasks/pool'); } catch (e) { pool = null; }
  if (pool && pool.rounds) fillRoundSelect(pool.rounds);
  else fillRoundSelect(null);
  cbRenderAgents(pool);
  try { var ov = await api('/api/tasks/overview?days=7'); cbApplyStatus(ov); }
  catch (e) { cbLoadStatus(); }
  cbFillTaskModelSelect();
  if (typeof bindTaskAcc === 'function') bindTaskAcc();
  if (typeof bindRunPanelOutside === 'function') bindRunPanelOutside();
  if (typeof bindRunActions === 'function') bindRunActions();
  refreshTasks();
  cbAutoOpenRunning();
}

/* 打开 run 时切到「运行」，并异步拉结果摘要 */
var cbOpenRunPatched = false;
function cbPatchOpenRun() {
  if (cbOpenRunPatched || typeof window.openRun !== 'function') return;
  cbOpenRunPatched = true;
  var orig = window.openRun;
  window.openRun = function (id) {
    cbTab('live');
    cbScrollToRight();
    var empty = $('cbLiveEmpty');
    if (empty) empty.style.display = 'none';
    var p = orig.apply(this, arguments);
    Promise.resolve(p).then(function () {
      var byId = window.currentRunTasks || {};
      var list = Object.keys(byId).map(function (k) {
        var t = byId[k] || {};
        if (!t.task_id) t = Object.assign({ task_id: k }, t);
        return t;
      });
      if (!list.length || list.every(function (t) { return !t.status; })) {
        return api('/api/tasks/' + id).then(function (d) {
          cbRenderOutcome(id, d.tasks || []);
        }).catch(function () {});
      }
      cbRenderOutcome(id, list);
    });
    cbLoadRunSummary(id);
    return p;
  };
}
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', cbPatchOpenRun);
} else {
  cbPatchOpenRun();
}

/* 进页自动打开最近一条非终态 run（只查 running 会漏 pending） */
async function cbAutoOpenRunning() {
  if (currentRun) return;
  try {
    var d = await api('/api/tasks/runs?limit=5');
    var terminal = { success: 1, failed: 1, partial: 1, cancelled: 1 };
    var live = (d.runs || []).filter(function (r) { return !terminal[r.state]; });
    if (!live.length) return;
    var id = live[0].run_id;
    if (!id) return;
    if (typeof openRun === 'function') openRun(id);
  } catch (e) { /* 自动打开失败不影响手动路径 */ }
}
