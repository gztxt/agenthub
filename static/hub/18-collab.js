/* 18-collab.js — 协同工作台 v3（2026-12-16；承接 907 成本收益评估 + OSS 编排调研）
 *
 * 设计判据：
 * ① 默认单 Agent（最低成本、上下文连续）；协同拆解只在目标可拆独立子任务时用；
 * ② 零 LLM 模式建议：输入目标即给出单/协同 token 量级对照（/decompose mode=recommend），
 *    把「多 agent 约 3–5× token」摆在花钱之前；
 * ③ 先方案后花钱：预览只调一次 LLM（不再自动连刷 3 轮），可逐任务改，确认才落库；
 * ④ 预算可见：预算输入 + 快捷档；启动后运行页展示进度/已花 token/预算余量；
 * ⑤ 结果页给结论与逐任务证据，tokens 区分 exact/estimated/unknown，不混口径。
 *
 * 兼容契约：04-terminal-ws / 24-collab-tasks 仍通过 taskBodyFromUi→cbTaskBodyFromUi、
 * enterTasksPage→cbEnterTasksPage、openRun 包装接入；id 均保留。
 */
function cbChip(id, text, tone) {
  var el = $(id);
  if (!el) return;
  el.textContent = text;
  el.classList.toggle('bad', tone === 'bad');
  el.classList.toggle('warn', tone === 'warn');
}
function cbStateInit() {
  if (!window.cbState) {
    window.cbState = { plan: null, tab: 'live', run: null, summary: null, advice: null, adviceSeq: 0 };
  }
  return window.cbState;
}
function cbEsc(v) { return escapeHtml(String(v == null ? '' : v)); }
function cbNum(n) {
  n = Number(n || 0);
  if (n >= 1e6) return (Math.round(n / 1e5) / 10) + 'M';
  if (n >= 1e3) return (Math.round(n / 100) / 10) + 'k';
  return String(Math.round(n));
}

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

/* ── 执行模式 + 零 LLM 建议 ──────────────────────────── */
var cbAgentSel = [];
function cbModeValue() {
  var el = $('cbTaskMode');
  return el && el.value === 'collab' ? 'collab' : 'single';
}
function cbSetMode(mode, quiet) {
  var m = mode === 'collab' ? 'collab' : 'single';
  var el = $('cbTaskMode');
  if (el) el.value = m;
  var box = $('cbLeftBody');
  if (box) box.setAttribute('data-mode', m);
  [].slice.call(document.querySelectorAll('#page-tasks [data-cb-mode]')).forEach(function (b) {
    var on = b.getAttribute('data-cb-mode') === m;
    b.classList.toggle('on', on);
    b.setAttribute('aria-checked', on ? 'true' : 'false');
  });
  if (!quiet) cbSyncHintForMode(m);
}
function cbSyncHintForMode(m) {
  var h = $('taskPreview');
  if (!h) return;
  h.textContent = m === 'collab'
    ? '协同拆解：先出 2–4 个任务 DAG（含 1 次评审），确认后才派活；token 约为单 Agent 的 3–5 倍。'
    : '单 Agent：只出 1 个任务，不拆解、不评审，成本最低；可在方案里直接改契约。';
}
function cbRenderAdvice(d) {
  var host = $('cbAdvice');
  if (!host) return;
  if (!d) { host.innerHTML = '<span class="hint">输入目标后给出模式建议与 token 量级（不调用 LLM）</span>'; return; }
  var rec = d.recommended === 'collab' ? 'collab' : 'single';
  var est = d.estimates || {};
  var cur = cbModeValue();
  var html = '<div class="cb-adv-head">'
    + '<span class="cb-badge ' + (rec === 'collab' ? 'warn' : 'ok') + '">建议：'
    + (rec === 'collab' ? '协同拆解' : '单 Agent') + '</span>'
    + (cur !== rec ? '<button type="button" class="btn ghost sm" data-cb-adopt="' + rec + '">采用建议</button>' : '')
    + '</div>'
    + '<div class="cb-adv-est">单 Agent 约 <b>~' + cbNum(est.single) + ' tokens</b>'
    + ' · 协同拆解约 <b>~' + cbNum(est.collab) + ' tokens</b>'
    + (d.ratio ? '（<b>' + d.ratio + '×</b>）' : '') + '</div>';
  var rs = d.reasons || [];
  if (rs.length) {
    html += '<ul class="cb-adv-why">' + rs.slice(0, 3).map(function (x) {
      return '<li>' + cbEsc(x) + '</li>';
    }).join('') + '</ul>';
  }
  host.className = 'cb-advice' + (rec === 'collab' ? ' rec-collab' : '');
  host.innerHTML = html;
}
var cbAdviceTimer = 0;
async function cbLoadAdvice() {
  var goal = (($('taskGoal') || {}).value || '').trim();
  var st = cbStateInit();
  if (goal.length < 4) { st.advice = null; cbRenderAdvice(null); return; }
  var seq = ++st.adviceSeq;
  try {
    var d = await api('/api/tasks/decompose', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ goal: goal, mode: 'recommend' })
    });
    if (seq !== st.adviceSeq) return;
    st.advice = d;
    cbRenderAdvice(d);
  } catch (e) {
    if (seq !== st.adviceSeq) return;
    var host = $('cbAdvice');
    if (host) host.innerHTML = '<span class="hint">模式建议暂不可用：' + cbEsc(e.message) + '</span>';
  }
}

/* ── Agent 多选芯片 ──────────────────────────────────── */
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
  h.textContent = '已选 ' + cbAgentSel.length + ' 个（' + (cbModeValue() === 'collab' && $('cbMode') && $('cbMode').value === 'spread' ? '轮转' : '硬指定') + '）';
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
    else if (cbModeValue() === 'single') cbAgentSel = [id];
    else cbAgentSel.push(id);
    [].slice.call(host.querySelectorAll('[data-ag]')).forEach(function (x) {
      x.classList.toggle('on', cbAgentSel.indexOf(x.getAttribute('data-ag')) >= 0);
    });
    cbSyncAgentsHint();
    cbFillTaskModelSelect();
  });
}

/* ── Tab ─────────────────────────────────────────────── */
var cbTabKey = 'live';
function cbTab(name) {
  var st = cbStateInit();
  cbTabKey = name || 'live';
  st.tab = cbTabKey;
  [].slice.call(document.querySelectorAll('#cbTabs .cb-tab')).forEach(function (b) {
    var on = b.getAttribute('data-ctab') === cbTabKey;
    b.classList.toggle('on', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  [].slice.call(document.querySelectorAll('#page-tasks .cb-view')).forEach(function (p) {
    p.classList.toggle('on', p.getAttribute('data-cpanel') === cbTabKey);
  });
  cbScrollToRight();
  if (cbTabKey === 'stats') {
    if (typeof loadTaskStats === 'function') loadTaskStats();
    cbLoadCostPerf();
    cbLoadStatsKpi();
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
function cbScrollToRight() {
  try {
    if (typeof HUB_NARROW_MQ === 'undefined' || !HUB_NARROW_MQ.matches) return;
    var right = document.querySelector('#page-tasks .cb-right');
    var cb = document.querySelector('#page-tasks .cb');
    if (!right || !cb) return;
    var off = right.getBoundingClientRect().top - cb.getBoundingClientRect().top;
    cb.scrollTop = Math.max(0, cb.scrollTop + off - 6);
  } catch (e) { /* 滚动只是便利 */ }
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

/* ── 请求体 ──────────────────────────────────────────── */
function cbTaskBodyFromUi() {
  var body = { goal: ($('taskGoal') || {}).value || '', auto_run: true };
  body.goal = String(body.goal).trim();
  var collab = cbModeValue() === 'collab';
  body.mode = collab ? 'auto' : 'single';
  if (cbAgentSel.length) {
    if (collab) {
      body.agents = cbAgentSel.slice();
      body.force_agents = true;
      body.assign_mode = (($('cbMode') || {}).value === 'spread') ? 'spread' : 'auto';
    } else {
      body.default_agent = cbAgentSel[0];
    }
  }
  if (!collab) {
    body.plan_review = false; body.rounds = 1;
  } else {
    var profile = ($('cbProfile') || {}).value || 'balanced';
    var r = $('taskRounds');
    var rounds = r && r.value ? parseInt(r.value, 10) : 1;
    if (profile === 'fast') { body.plan_review = false; body.rounds = 1; }
    else if (profile === 'deep') { body.plan_review = true; body.rounds = Math.max(2, rounds || 1); }
    else { body.plan_review = true; body.rounds = rounds || 1; }
  }
  var m = $('taskModel');
  if (m && m.value) body.model = m.value;
  var b = $('cbBudget');
  var budget = b && b.value ? parseInt(b.value, 10) : 0;
  if (budget > 0) body.budget_tokens = budget;
  return body;
}

/* ── 生成方案（单次预览，不再自动连刷 LLM）────────────── */
async function cbPreview(useFix) {
  var body = cbTaskBodyFromUi();
  if (!body.goal) return toast('请输入目标', 'err');
  var st = cbStateInit();
  if (useFix && st.plan) {
    var feed = ((st.plan.warnings || []) || []).concat(st.plan.advisories || []).slice(0, 10);
    if (feed.length) body.fix_warnings = feed;
  }
  body.dry_run = true; body.auto_run = false;
  var btn = $('btnPreview');
  if (btn) { btn.disabled = true; btn.textContent = '生成中…'; }
  var hint = $('taskPreview');
  if (hint) hint.textContent = body.mode === 'single'
    ? '生成单 Agent 方案（不调用拆解/评审）…'
    : '拆解与评审中（约 10–40s，不落库、不派活）…';
  try {
    var d = await api('/api/tasks/decompose', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    st.plan = JSON.parse(JSON.stringify(d || {}));
    cbRenderPlan(st.plan);
    cbEnableConfirm(cbPlanClean(st.plan));
    cbTab('plan');
    var n = cbWarnCount(st.plan);
    if (hint) hint.textContent = cbPlanOneLine(st.plan);
    if (cbPlanClean(st.plan)) toast('方案可启动（无阻断提醒）', 'ok');
    else toast('仍有 ' + n + ' 条提醒：可改卡片，或点「按提醒优化一次」', 'warn');
  } catch (e) {
    if (hint) hint.textContent = '生成失败：' + e.message;
    toast('生成失败：' + e.message, 'err');
  }
  if (btn) { btn.disabled = false; btn.textContent = '生成方案'; }
}
function cbWarnCount(d) { return ((d && d.warnings) || []).length; }
function cbAdvCount(d) { return ((d && d.advisories) || []).length; }
function cbPlanClean(d) {
  if (!d) return false;
  var rev = d.review || {};
  return cbWarnCount(d) === 0 && rev.ok !== false;
}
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
      body: JSON.stringify({ goal: body.goal, tasks: st.plan.tasks, dry_run: true,
        plan_review: true, verify_kind: 'nonempty' })
    });
    st.plan = JSON.parse(JSON.stringify(d || {}));
    cbRenderPlan(st.plan);
    cbEnableConfirm(cbPlanClean(st.plan));
    cbTab('plan');
    if (hint) hint.textContent = cbPlanOneLine(st.plan);
    if (cbPlanClean(st.plan)) toast('评审通过：可确认启动', 'ok');
    else toast('仍有 ' + cbWarnCount(st.plan) + ' 条提醒：继续改卡片或重新生成', 'warn');
  } catch (e) {
    if (hint) hint.textContent = '评审失败：' + e.message;
    toast('评审失败：' + e.message, 'err');
  }
  if (btn) { btn.disabled = false; btn.textContent = '生成方案'; }
}
function cbEnableConfirm(on) {
  ['btnDecompose', 'cbPlanRunBottom'].forEach(function (id) {
    var b = $(id); if (b) b.disabled = !on;
  });
  var fix = $('cbPlanFix');
  if (fix) {
    var st = cbStateInit();
    fix.disabled = !(st.plan && !cbPlanClean(st.plan) && (cbWarnCount(st.plan) + cbAdvCount(st.plan)) > 0);
  }
}
function cbPlanOneLine(d) {
  var n = ((d && d.tasks) || []).length;
  var w = cbWarnCount(d);
  var rev = (d && d.review) || {};
  var a = cbAdvCount(d);
  return '共 ' + n + ' 个任务 · ' + (d.pattern || 'single')
    + (rev.skipped ? '' : (rev.verdict ? ' · 评审 ' + rev.verdict : ''))
    + (w ? ' · ' + w + ' 条阻断提醒' : ' · 无阻断提醒')
    + (a ? ' · ' + a + ' 条评审建议' : '');
}
function cbPlanMeta(d) {
  var rev = d.review || {}, ws = d.warnings || [];
  var est = (d.estimate || {}).tokens;
  var html = '<span class="cb-badge">' + cbEsc(d.mode === 'single' ? '单 Agent' : (d.pattern || 'parallel')) + '</span>'
    + '<span class="cb-badge">' + ((d.tasks || []).length) + ' 个任务</span>'
    + (est ? '<span class="cb-badge">预估 ~' + cbNum(est) + ' tokens</span>' : '')
    + '<span class="cb-badge ' + ((rev.ok === false || ws.length) ? 'warn' : 'ok') + '">'
    + (rev.ok === false ? '评审未完成' + (rev.error ? '：' + rev.error : '') : (rev.skipped ? '跳过评审（单模式）' : (rev.verdict || 'ok'))) + '</span>';
  if (d.cost_gate && d.cost_gate.requires_confirm) {
    html += '<div class="cb-warn" style="flex-basis:100%">成本闸门：预计 ~'
      + cbEsc(d.cost_gate.estimated_tokens) + ' tokens 超过阈值 '
      + cbEsc(d.cost_gate.threshold_tokens) + ' —— 确认启动时会再确认一次</div>';
  }
  if (!cbPlanClean(d)) {
    html += '<div class="cb-warn" style="flex-basis:100%">方案未完善：'
      + (cbWarnCount(d) ? cbWarnCount(d) + ' 条提醒待消除' : '')
      + ((rev.ok === false) ? (cbWarnCount(d) ? ' + ' : '') + '评审未完成' : '')
      + ' —— 可按提醒优化一次，或直接改卡片</div>';
    html += ws.slice(0, 6).map(function (x) { return '<div class="cb-warn" style="flex-basis:100%">· ' + cbEsc(x) + '</div>'; }).join('');
  } else {
    html += '<div class="cb-warn" style="flex-basis:100%;border-left-color:var(--ok);background:var(--ok-soft);color:var(--ok)">无阻断提醒、评审已完成：可确认启动</div>';
  }
  var adv = d.advisories || [];
  if (adv.length) {
    html += '<details style="flex-basis:100%"><summary class="hint">评审建议 ' + adv.length + ' 条（不拦启动）</summary>'
      + adv.slice(0, 6).map(function (x) { return '<div class="hint">· ' + cbEsc(x) + '</div>'; }).join('') + '</details>';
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
    host.innerHTML = '<div class="hint" style="padding:14px">还没有任务。输入目标后点左栏「生成方案」。</div>';
  } else {
    host.innerHTML = tasks.map(function (t) {
      var accept = t.accept ? JSON.stringify(t.accept) : '';
      // 旧计划只有 files：按语义回推成 reads/writes 展示（有 deliverable ⇒ 其余为读）。
      var reads = Array.isArray(t.reads) ? t.reads
        : (t.files || []).filter(function (f) { return f !== t.deliverable; });
      var writes = Array.isArray(t.writes) ? t.writes
        : (t.deliverable ? [t.deliverable] : []);
      return '<article class="cb-card" data-tid="' + cbEsc(t.id) + '">'
        + '<div class="cb-card-hd">'
        + '<span class="cb-badge">' + cbEsc(t.id) + '</span>'
        + '<span class="cb-badge">' + cbEsc(t.role || 'implement') + '</span>'
        + '<span class="grow"><input class="cb-title-in" data-field="title" value="' + cbEsc(t.title || '') + '" placeholder="任务标题"></span>'
        + '<span class="cb-badge">' + cbEsc(t.model_class || 'auto') + '</span>'
        + '</div>'
        + '<textarea data-field="action" placeholder="自包含的执行指令">' + cbEsc(t.action || t.task || '') + '</textarea>'
        + '<details class="cb-task-adv"><summary>高级契约（执行者 / 模型类 / 验收 / 产物 / 回退）</summary>'
        + '<div class="cb-grid">'
        + '<label>执行者<select data-field="agent_id">' + cbAgentOptions(t.agent_id) + '</select></label>'
        + '<label>模型类<select data-field="model_class">' + cbModelClassOptions(t.model_class) + '</select></label>'
        + '<label>角色<select data-field="role">' + cbRoleOptions(t.role) + '</select></label>'
        + '<label>依赖（逗号）<input data-field="deps" value="' + cbEsc((t.deps || []).join(',')) + '"></label>'
        + '<label>输入 reads（必须存在，逗号）<input data-field="reads" value="' + cbEsc(reads.join(',')) + '"></label>'
        + '<label>产物 writes（逗号）<input data-field="writes" value="' + cbEsc(writes.join(',')) + '"></label>'
        + '<label>产物路径<input data-field="deliverable" value="' + cbEsc(t.deliverable || '') + '"></label>'
        + '<label>最多分钟<input data-field="max_minutes" type="number" min="0" max="120" value="' + cbEsc(t.max_minutes || 0) + '"></label>'
        + '</div>'
        + '<label>验收（JSON 数组；kind=artifact/text/json）<textarea data-field="accept">' + cbEsc(accept) + '</textarea></label>'
        + '<label>回退提示（写给执行者；系统只对单文件写类做快照恢复）<textarea data-field="rollback">'
        + cbEsc(t.rollback || '') + '</textarea></label>'
        + '<label>checkpoint<textarea data-field="checkpoint">' + cbEsc(t.checkpoint || '') + '</textarea></label>'
        + '</details>'
        + '</article>';
    }).join('');
    cbBindPlanEdit();
  }
  var hint = $('cbPlanHint');
  if (hint) hint.textContent = cbPlanOneLine(d || {});
  cbEnableConfirm(cbPlanClean(d || {}));
}
function cbAgentOptions(cur) {
  var ids = ['claude','jcode','claude-code','codex','dsh','pi','codebuddy','grok','hermes','omp','cursor'];
  if (cur && ids.indexOf(cur) < 0) ids.unshift(cur);
  return ids.map(function (a) {
    return '<option value="' + cbEsc(a) + '"' + (a === cur ? ' selected' : '') + '>' + cbEsc(a) + '</option>';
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
    if (f === 'deps' || f === 'reads' || f === 'writes') {
      t[f] = v.split(',').map(function (x) { return x.trim(); }).filter(Boolean);
      if (f === 'reads' || f === 'writes') {
        // 兼容列：后端仍用 files 做文件重叠闸门，前端改完保持同步。
        t.files = (t.writes || []).concat((t.reads || []).filter(function (x) {
          return (t.writes || []).indexOf(x) < 0;
        }));
      }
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

/* ── 确认启动 ────────────────────────────────────────── */
/* T-36（2026-12-14）：确认启动只走 /api/tasks/plan/run；404 不再回落旧 /decompose 重拆一遍。
   删除判据：新端点自 v0.13.247 起在役；回落会静默丢掉用户改过的计划卡片。 */
async function cbConfirm() {
  var st = cbStateInit();
  if (!st.plan || !(st.plan.tasks || []).length) return toast('先生成方案', 'err');
  if (!cbPlanClean(st.plan)) {
    return toast('还有 ' + cbWarnCount(st.plan) + ' 条提醒未消除，先优化或修改', 'err');
  }
  var body = cbTaskBodyFromUi();
  body.tasks = st.plan.tasks;
  body.dry_run = false;
  body.auto_run = true;
  var gate = st.plan.cost_gate || {};
  var confirmCost = false;
  if (gate.requires_confirm) {
    if (!window.confirm('预计 ~' + gate.estimated_tokens + ' tokens 超过确认阈值 '
      + gate.threshold_tokens + '（单 Agent 成本更低）。确认启动？')) {
      return toast('已取消启动（成本闸门）', 'warn');
    }
    confirmCost = true;
  }
  var btn = $('btnDecompose');
  if (btn) { btn.disabled = true; btn.textContent = '启动中…'; }
  try {
    var d = await api('/api/tasks/plan/run', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        goal: body.goal, tasks: body.tasks, verify_kind: 'nonempty',
        budget_tokens: body.budget_tokens, rounds: body.rounds || 1,
        auto_run: true, model: body.model, agents: body.agents || null,
        confirm_cost: confirmCost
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
    toast('启动失败：' + e.message, 'err');
  }
  if (btn) { btn.disabled = false; btn.textContent = '确认启动'; }
}

/* ── 结果页 / 运行指标 ───────────────────────────────── */
var cbSummaryTimer = null;
var cbSummaryRun = null;
var cbSummaryBusy = false;
function cbDur(ms) {
  var n = Number(ms || 0);
  if (!n) return '—';
  if (n < 1000) return n + 'ms';
  var s = Math.round(n / 1000);
  if (s < 60) return s + 's';
  var m = Math.floor(s / 60);
  if (m < 60) return m + 'm' + (s % 60 ? (s % 60) + 's' : '');
  return Math.floor(m / 60) + 'h' + (m % 60) + 'm';
}
function cbScheduleSummary(runId, state) {
  if (cbSummaryTimer) { clearTimeout(cbSummaryTimer); cbSummaryTimer = null; }
  cbSummaryRun = runId;
  var terminal = { success: 1, failed: 1, partial: 1, cancelled: 1 };
  if (!runId || terminal[state]) return;
  // 2026-12-17（B6）：结果页以前只拉一次快照，run 在跑时用户看到的是旧数据。
  // 只在非终态轮询，终态立即停；用户切走（cbSummaryRun 变化）后旧定时器自然作废。
  cbSummaryTimer = setTimeout(function () {
    cbSummaryTimer = null;
    if (cbSummaryRun === runId) cbLoadRunSummary(runId, true);
  }, 5000);
}
async function cbLoadRunSummary(runId, quiet) {
  if (!runId || cbSummaryBusy) return;
  cbSummaryBusy = true;
  var st = cbStateInit();
  st.run = runId;
  var host = $('cbResultBody');
  if (host && !st.summary && !quiet) host.innerHTML = '<div class="hint" style="padding:14px">读取中…</div>';
  var hint = $('cbResultHint');
  if (hint) hint.textContent = 'run ' + runId + ' 的结论与逐任务证据';
  try {
    var pair = await Promise.all([
      api('/api/tasks/' + encodeURIComponent(runId) + '/summary'),
      api('/api/tasks/' + encodeURIComponent(runId))
    ]);
    st.summary = pair[0];
    cbRenderResult(pair[0], pair[1]);
    cbRenderRunMetrics(pair[0], pair[1]);
    cbScheduleSummary(runId, pair[0].state);
  } catch (e) {
    if (host && !quiet) host.innerHTML = '<div class="hint" style="padding:14px">读取失败：' + cbEsc(e.message) + '</div>';
    cbScheduleSummary(runId, null);
  } finally {
    cbSummaryBusy = false;
  }
}
function cbBar(ratio, tone) {
  var r = Math.max(0, Math.min(1, Number(ratio || 0)));
  return '<div class="cb-bar ' + (tone || '') + '"><i style="width:' + Math.round(r * 100) + '%"></i></div>';
}
function cbRenderRunMetrics(sum, detail) {
  var host = $('cbRunMetrics');
  if (!host) return;
  var tasks = (detail && detail.tasks) || [];
  var prog = sum.progress || {};
  var done = Number(prog.done || 0), total = Number(prog.total || sum.total || 0);
  var tk = sum.tokens || {};
  var spent = sum.spent || {};
  var budget = sum.budget || {};
  var usedTok = Number(spent.tokens != null ? spent.tokens : (tk.total || 0));
  var bTok = budget && budget.tokens ? Number(budget.tokens) : 0;
  var html = '<div class="cb-rm"><div class="cb-rm-h"><span>任务进度</span><b>' + done + ' / ' + total + '</b></div>'
    + cbBar(total ? done / total : 0, done && done >= total ? 'ok' : '') + '</div>'
    + '<div class="cb-rm"><div class="cb-rm-h"><span>状态</span><b>'
    + cbEsc(sum.state || '-') + '</b></div>'
    + '<div class="hint">墙钟 ' + cbDur(sum.wall_ms) + ' · Σ任务 ' + cbDur(sum.active_ms)
    + ((sum.run && sum.run.stop_reason) ? ' · ' + cbEsc(sum.run.stop_reason) : '') + '</div></div>'
    + '<div class="cb-rm"><div class="cb-rm-h"><span>已花 tokens</span><b>' + cbNum(usedTok) + '</b></div>'
    + (bTok
      ? cbBar(usedTok / bTok, usedTok >= bTok ? 'bad' : (usedTok / bTok > 0.8 ? 'warn' : 'ok'))
        + '<div class="hint">预算 ' + cbNum(bTok) + '（' + Math.round(usedTok / bTok * 100) + '%）</div>'
      : '<div class="hint">未设预算'
        + (tk.estimated_tasks ? ' · ' + tk.estimated_tasks + '/' + (tk.tasks || total) + ' 为估算' : '')
        + (tk.unknown_tasks ? ' · ' + tk.unknown_tasks + ' 未知' : '') + '</div>')
    + '</div>'
    + '<div class="cb-rm"><div class="cb-rm-h"><span>任务状态</span><b>'
    + (sum.success && sum.success.n != null ? sum.success.n : 0) + ' 成功</b></div>'
    + '<div class="hint">' + tasks.length + ' 个子任务'
    + ((sum.failures || []).length ? ' · ' + sum.failures.length + ' 失败/阻塞' : '') + '</div></div>';
  host.innerHTML = html;
  host.hidden = false;
}
function cbRenderResult(sum, detail) {
  var host = $('cbResultBody');
  if (!host) return;
  var tasks = (detail && detail.tasks) || [];
  var synthId = sum.synthesize_task_id || '';
  var synth = (synthId && tasks.find(function (t) { return t.task_id === synthId; }))
    || tasks.find(function (t) { return t.id && t.id.indexOf('t_sum') === 0; })
    || tasks.find(function (t) { return t.role === 'synthesize'; });
  var synthText = sum.summary_text || (synth && (synth.output || synth.error)) || '';
  var s = sum.success || {}, c = sum.cost || {}, tk = sum.tokens || {};
  var kindLabel = ({ synthesis: '结论', digest: '摘录（未二次综合）',
    artifact_pointer: '产物指针 + 正文开头', fallback: '末条成功产物' })[sum.summary_kind] || '';
  var html = '<div class="cb-metrics">'
    + '<div class="cb-metric ' + ((s.n || 0) && (s.n || 0) === (sum.total || 0) ? 'ok' : '') + '"><b>'
    + (s.n || 0) + '/' + (sum.total || 0) + '</b><span>成功 / 总任务</span></div>'
    + '<div class="cb-metric"><b>' + cbNum(tk.total || 0) + '</b><span>tokens'
    + (tk.estimated_tasks ? '（' + tk.estimated_tasks + ' 估算' : '')
    + (tk.unknown_tasks ? (tk.estimated_tasks ? '，' : '（') + tk.unknown_tasks + ' 未知' : '')
    + ((tk.estimated_tasks || tk.unknown_tasks) ? '）' : '') + '</span></div>'
    + '<div class="cb-metric"><b>$' + (c.usd || 0) + '</b><span>credits ' + (c.credits || 0)
    + (c.unmatched ? ' · 未回填 ' + c.unmatched : '') + '</span></div>'
    + '<div class="cb-metric"><b>' + cbDur(sum.wall_ms) + '</b><span>墙钟（Σ任务 '
    + cbDur(sum.active_ms) + '，含重试/并行）</span></div>'
    + '</div>';
  html += '<div class="cb-result-hero"><div class="cb-result-h">结论'
    + (kindLabel ? ' <span class="cb-badge">' + cbEsc(kindLabel) + '</span>' : '')
    + (synthId ? ' <span class="hint">(' + cbEsc(synthId) + ')</span>' : '') + '</div>'
    + '<div class="cb-result-pre">' + cbEsc(synthText || '（还没有结论产物；run 可能仍在运行）') + '</div></div>';
  if ((sum.failures || []).length) {
    html += '<div class="cb-result-h">失败 / 阻塞</div>'
      + '<div class="cb-result-pre">' + cbEsc(sum.failures.map(function (x) {
        return x.task_id + ' [' + x.status + '] ' + (x.error || '');
      }).join('\n')) + '</div>';
  }
  html += '<div class="cb-result-h">逐任务证据</div>';
  html += '<table class="cb-evidence"><thead><tr><th>任务</th><th>状态</th><th>执行者</th><th>模型</th>'
    + '<th>产物</th><th>验收</th><th>tokens</th><th>耗时</th><th>原因</th><th></th></tr></thead><tbody>';
  (sum.evidence || []).forEach(function (e) {
    var retry = (e.status === 'failed' || e.status === 'blocked')
      ? '<button class="btn ghost sm" data-cb-retry="' + cbEsc(e.task_id) + '" data-cb-run="' + cbEsc(sum.run_id) + '">继续执行</button>'
      : '';
    var tok = (e.spent_tokens == null ? '-' : cbNum(e.spent_tokens))
      + (e.tokens_source === 'estimated' || e.tokens_estimated === 1 ? '≈' : '')
      + (e.tokens_source === 'unknown' ? '?' : '');
    html += '<tr><td><b>' + cbEsc(e.task_id) + '</b></td><td>' + cbEsc(e.status) + '</td>'
      + '<td>' + cbEsc(e.agent_id) + '</td><td>' + cbEsc(e.model) + '</td>'
      + '<td>' + cbEsc(e.deliverable) + '</td>'
      + '<td>' + cbEsc((e.accept || '').slice(0, 80)) + '</td>'
      + '<td>' + cbEsc(tok) + '</td>'
      + '<td>' + cbEsc(cbDur(e.duration_ms)) + '</td>'
      + '<td>' + cbEsc((e.verify_reason || '').slice(0, 140)) + '</td>'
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
    cbRetryTask(b.getAttribute('data-cb-run'), b.getAttribute('data-cb-retry'));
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
    + '<span class="cb-oc ok">成功 ' + n.success + '</span>'
    + '<span class="cb-oc bad">失败 ' + n.failed + '</span>'
    + (n.blocked ? '<span class="cb-oc bad">阻塞 ' + n.blocked + '</span>' : '')
    + '<span class="cb-oc run">运行中 ' + n.running + '</span>'
    + '<span class="cb-oc wait">待执行 ' + n.pending + '</span>';
  if (fails.length) {
    html += '<div class="cb-fails">' + fails.map(function (t) {
      var why = (t.error || t.verify_reason || '无原因记录');
      if (why.length > 90) why = why.slice(0, 90) + '…';
      return '<div class="cb-fail"><span class="tid">' + cbEsc(t.task_id) + '</span>'
        + '<span class="why" title="' + cbEsc(t.error || '') + '">'
        + cbEsc(why) + '</span>'
        + '<button class="btn ghost sm" data-cb-retry="' + cbEsc(t.task_id) + '"'
        + ' data-cb-run="' + cbEsc(runId) + '">继续执行</button></div>';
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
    cbRetryTask(b.getAttribute('data-cb-run'), b.getAttribute('data-cb-retry'));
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
    if (typeof runSigLast !== 'undefined') runSigLast = '';
    if (typeof openRun === 'function') openRun(runId);
    if (typeof refreshTasks === 'function') refreshTasks();
    cbLoadRunSummary(runId);
  } catch (e) {
    toast('重新加入失败：' + e.message, 'err');
    if (btn) { btn.disabled = false; btn.textContent = '继续执行'; }
  }
}

/* ── 统计页：KPI + 成本 × 成功率（两个端点，只 join 不重算）── */
async function cbLoadStatsKpi() {
  var host = $('cbStatsKpi');
  if (!host) return;
  var days = ($('statsDays') || {}).value || '30';
  try {
    var d = await api('/api/tasks/stats?days=' + encodeURIComponent(days));
    var s = d.summary || {};
    var rate = s.tasks ? Math.round((s.success || 0) / s.tasks * 100) : null;
    host.innerHTML =
      '<div class="cb-metric"><b>' + (s.runs || 0) + '</b><span>run（全绿 ' + (s.runs_success || 0) + '）</span></div>'
      + '<div class="cb-metric ' + (rate == null ? '' : (rate >= 80 ? 'ok' : (rate >= 50 ? 'warn' : 'bad'))) + '"><b>'
      + (rate == null ? '—' : rate + '%') + '</b><span>任务成功率（' + (s.tasks || 0) + ' 个）</span></div>'
      + '<div class="cb-metric"><b>' + cbNum(s.tokens || 0) + '</b><span>tokens'
      + (s.tokens_estimated_tasks ? '（' + s.tokens_estimated_tasks + ' 估算）' : '') + '</span></div>'
      + '<div class="cb-metric"><b>' + (s.retried || 0) + '</b><span>重试任务</span></div>';
  } catch (e) {
    host.innerHTML = '<span class="hint">统计拉取失败：' + cbEsc(e.message) + '</span>';
  }
}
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
  } catch (e) { /* 取不到就只显示成本 */ }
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
  if (cbAgentSel.length > 1 && cbModeValue() === 'collab') {
    sel.innerHTML = '<option value="">模型：自动（多 agent 各自最合适）</option>';
    sel.value = '';
    if (hint) hint.textContent = '已选多个 Agent：模型按各自模型域自动选，不钉死。';
    return;
  }
  var agent = cbAgentSel[0] || '';
  sel.innerHTML = '<option value="">模型：自动（magpie 路由组）</option>';
  sel.value = '';
  if (!agent) return;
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

/* ── 事件绑定（委托，一次）────────────────────────── */
function cbBindComposer() {
  var box = $('cbLeftBody');
  if (!box || box.dataset.cbBound) return;
  box.dataset.cbBound = '1';
  box.addEventListener('click', function (ev) {
    var m = ev.target.closest('[data-cb-mode]');
    if (m) { cbSetMode(m.getAttribute('data-cb-mode')); return; }
    var pre = ev.target.closest('[data-cb-budget]');
    if (pre) {
      var v = pre.getAttribute('data-cb-budget');
      var inp = $('cbBudget');
      if (inp) inp.value = v && v !== '0' ? v : '';
      [].slice.call(box.querySelectorAll('.cb-pre')).forEach(function (b) { b.classList.toggle('on', b === pre); });
      return;
    }
    var ad = ev.target.closest('[data-cb-adopt]');
    if (ad) { cbSetMode(ad.getAttribute('data-cb-adopt')); return; }
  });
  var goal = $('taskGoal');
  if (goal) {
    goal.addEventListener('input', function () {
      clearTimeout(cbAdviceTimer);
      cbAdviceTimer = setTimeout(cbLoadAdvice, 450);
    });
  }
  var bp = $('btnPreview'); if (bp) bp.addEventListener('click', function () { cbPreview(); });
  var bd = $('btnDecompose'); if (bd) bd.addEventListener('click', cbConfirm);
  var br = $('btnRefreshTasks'); if (br) br.addEventListener('click', function () { refreshTasks(); });
  var pr = $('cbPlanRegen'); if (pr) pr.addEventListener('click', function () { cbPreview(); });
  var pf = $('cbPlanFix'); if (pf) pf.addEventListener('click', function () { cbPreview(true); });
  var pv = $('cbPlanReview'); if (pv) pv.addEventListener('click', cbReReview);
  var pb = $('cbPlanRunBottom'); if (pb) pb.addEventListener('click', cbConfirm);
  var rr = $('cbResultRefresh'); if (rr) rr.addEventListener('click', function () {
    cbLoadRunSummary(cbStateInit().run || (typeof currentRun !== 'undefined' ? currentRun : ''));
  });
  var sd = $('statsDays'); if (sd) sd.addEventListener('change', function () {
    if (typeof loadTaskStats === 'function') loadTaskStats();
    cbLoadCostPerf(); cbLoadStatsKpi();
  });
  var rq = $('runQ'); if (rq) rq.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter') refreshTasks();
  });
  var re = $('runEventsExpand'); if (re) re.addEventListener('click', function () {
    var e = $('runEvents'); if (!e) return;
    e.classList.toggle('expanded');
    re.textContent = e.classList.contains('expanded') ? '收起' : '展开';
  });
}

/* ── 进页入口 ───────────────────────────────────────── */
async function cbEnterTasksPage() {
  cbBindTabs();
  cbBindComposer();
  cbSetMode(cbModeValue(), true);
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
      if (list.length) cbRenderOutcome(id, list);
      else {
        api('/api/tasks/' + encodeURIComponent(id)).then(function (d) {
          window.currentRunTasks = {};
          (d.tasks || []).forEach(function (t) { window.currentRunTasks[t.task_id] = t; });
          cbRenderOutcome(id, d.tasks || []);
        }).catch(function () {});
      }
      cbLoadRunSummary(id);
    });
    return p;
  };
}
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', cbPatchOpenRun);
} else {
  cbPatchOpenRun();
}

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
