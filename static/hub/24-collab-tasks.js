// 24-collab-tasks.js — 协同 DAG 页（S3）+ 定时任务入口（S4）
// 来源：04-terminal-ws.js S3/S4 分节。
// T-30 第二段（2026-12-14）：本分节的顶层状态声明按 TDZ 口径留 04-terminal-ws.js 原位
// （initSidebar 等加载期调用会同步读它们，见 tests/test_tdz_order.py）；函数与顶层绑定随段迁入。

/* ── S3 协同 DAG（2026-11-03 四框改版）──────────────────────────────
   四框 = 目标 / Agent / 模型 / 未完成轮次。三条设计判据（都来自实物运维）：
   ① **预览与执行分开**：预览走 `dry_run=true`（不落库不花钱），执行才真派活。
      原来一个按钮直接开跑，选错模型或选错轮次就是一轮 token 打水漂。
   ② **模型框跟着 Agent 走**：钉死模型只对模型域是 CCR 的 Agent 生效；未选 Agent 时
      模型框只有「自动」一项，并明写原因（塞 CCR ID 给 codebuddy 必报 unknown model）。
   ③ **轮次是预算不是开关**：档位由后端 `ROUND_CHOICES` 下发（唯一真值），默认 1 =
      不自动重拆；前端不写死 [1,2,3,5]，否则后端调上限时前端还挂着旧档。 */

function taskFmtTokens(n) {
  var v = Number(n || 0);
  return v >= 1000 ? (Math.round(v / 100) / 10) + 'k' : String(v);
}

/* 轮次下拉：档位与上限都来自后端（`/api/tasks/pool` 的 rounds 段）。
   后端没下发时才用兜底值，且下拉里只有兜底那一次 —— 不在前端另写第二份真值表。 */
function fillRoundSelect(d) {
  var sel = $('taskRounds');
  if (!sel) return;
  if (d && d.choices && d.choices.length) taskRoundChoices = d.choices;
  var cur = sel.value || '1';
  sel.innerHTML = taskRoundChoices.map(function (n) {
    return '<option value="' + n + '">' + (n == 1 ? '1 轮 · 不自动重拆' : n + ' 轮 · 未完成自动重拆') + '</option>';
  }).join('');
  sel.value = cur;
}

/* 模型下拉：按当前 Agent 的 `/api/models` 填充。未选 Agent（自动混排）时不列任何具体模型
   —— 自动混排下「钉死一个模型」与「让不同 agent 各自最合适」是互斥的，列出就是误导。 */
async function fillTaskModelSelect() {
  if (typeof cbFillTaskModelSelect === 'function') return cbFillTaskModelSelect();
  var sel = $('taskModel');
  if (!sel) return;
  var agent = $('taskAgent') ? $('taskAgent').value : '';
  if (!agent) {
    sel.innerHTML = '<option value="">模型：自动（按难度 t1/t2/t3）</option>';
    sel.value = '';
    var hint = $('taskPreview');
    if (hint) hint.textContent = '未指定 Agent = 自动混排：模型由难度→档位决定（失败自动升档）。要钉死模型请先选一个 Agent。';
    return;
  }
  sel.innerHTML = '<option value="">模型：自动（按难度 t1/t2/t3）</option>';
  try {
    var d = await api('/api/models?agent_id=' + encodeURIComponent(agent));
    var list = (d && d.models) || [];
    if (!list.length) {
      var msg = (d && d.error) ? ('模型清单取不到：' + d.error) : '该 Agent 没有可列模型（模型域不在 CCR）';
      var h = $('taskPreview');
      if (h) h.textContent = msg + '。钉死模型对它不生效，请用「自动」。';
      return;
    }
    sel.innerHTML += list.map(function (m) {
      var tag = m.billing === 'free' ? ' · 免费' : '';
      return '<option value="' + escapeHtml(m.id) + '">' + escapeHtml(m.id) + tag + '</option>';
    }).join('');
  } catch (e) {
    var h2 = $('taskPreview');
    if (h2) h2.textContent = '模型清单拉取失败：' + e.message + '（不影响「自动」）';
  }
}

function onTaskAgentChange() { fillTaskModelSelect(); }

function taskBodyFromUi() {
  // 2026-11-27（T6）：协同工作台的实现移到 18-collab.js。这里只做委派 + 兜底，
  // 不复制第二份逻辑（跨分片同名会让 test_hubjs_split 判红，也会让两处口径漂移）。
  if (typeof cbTaskBodyFromUi === 'function') return cbTaskBodyFromUi();
  var body = { goal: $('taskGoal').value.trim(), auto_run: true };
  if ($('taskAgent') && $('taskAgent').value) body.default_agent = $('taskAgent').value;
  if ($('taskModel') && $('taskModel').value) body.model = $('taskModel').value;
  if ($('taskRounds') && $('taskRounds').value) body.rounds = parseInt($('taskRounds').value, 10);
  return body;
}

function taskPreviewText(d) {
  var tasks = d.tasks || [];
  var pin = d.model_policy || {};
  var parts = ['拆出 ' + tasks.length + ' 个子任务；最多 ' + (d.rounds || 1) + ' 轮'];
  var combos = tasks.map(function (t) { return (t.agent_id || '?') + ':' + (t.model || t.model_planned || '默认'); });
  parts.push('组合：' + (combos.slice(0, 4).join('，') || '—') + (combos.length > 4 ? ' …' : ''));
  if (pin.mode === 'pinned') parts.push(pin.note || '');
  if (d.synthesis && d.synthesis.added) parts.push('已追加汇总节点 ' + d.synthesis.id);
  return parts.filter(Boolean).join(' · ');
}

async function previewRun() {
  var body = taskBodyFromUi();
  if (!body.goal) return toast('请输入目标', 'err');
  body.dry_run = true; body.auto_run = false;
  var btn = $('btnPreview');
  if (btn) { btn.disabled = true; btn.textContent = '预览中…'; }
  var hint = $('taskPreview');
  try {
    if (hint) hint.textContent = '拆解中（不落库、不派活）…';
    var d = await api('/api/tasks/decompose', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    if (hint) hint.textContent = taskPreviewText(d);
    // 预览结果回填轮次档位（后端唯一真值），避免前端与后端档位漂移
    if (d.round_choices) { taskRoundChoices = d.round_choices; fillRoundSelect({ choices: d.round_choices }); }
    toast('预览完成：未落库，确认后点「拆解并启动」', 'ok');
  } catch (e) {
    if (hint) hint.textContent = '预览失败：' + e.message;
    toast(e.message, 'err');
  }
  if (btn) { btn.disabled = false; btn.textContent = '仅预览'; }
}

async function decomposeRun() {
  var body = taskBodyFromUi();
  if (!body.goal) return toast('请输入目标', 'err');
  var btn = $('btnDecompose'); btn.disabled = true; btn.textContent = '拆解中…';
  try {
    var d = await api('/api/tasks/decompose', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    currentRun = d.run_id;
    toast('已拆解 ' + d.tasks.length + ' 个子任务并启动（最多 ' + (d.rounds || 1) + ' 轮）', 'ok');
    var hint = $('taskPreview');
    if (hint) hint.textContent = taskPreviewText(d);
    runsOffset = 0; refreshTasks(); openRun(d.run_id);
  } catch (e) { toast(e.message, 'err'); }
  btn.disabled = false; btn.textContent = '拆解并启动';
}

/* ── B 口令桥（v0.13.171）：把 hub 子任务转成 DS Bot 可粘贴的派活文本 ──
   为什么只做复制、不做自动发送：hub 的 chat() 无工具，DS Bot 的 Bot 才有；
   但本机未装 ds-bot，且 `send` 是不可重试的 mutation（protocol.md §16.4），
   自动发一旦超时就会重复派活。人工粘贴一步，换零风险。
   文本里刻意不带 bot 名：团队还没建时名字未知，写死就是假信息。 */

function handoffText(t) {
  const goal = String(currentRunGoal || '').trim();
  const prompt = String(t.prompt || '').trim();
  // 首行是**机器键**：C 方案（执行适配器）用它做幂等去重与结果回填，
  // 不能让它去解析人类语。格式与 work/botboy-probe/spike_send.py 的 key 逐字一致。
  const key = '[hub:' + currentRun + '/' + t.task_id + ']';
  const out = [key + ' [agenthub → DS Bot] run ' + currentRun + ' / ' + t.task_id];
  if (goal) out.push('总目标：' + goal);
  out.push('子任务：' + (prompt || '（该任务没留存 prompt，请按任务名补全）'));
  if ((t.deps || []).length) out.push('上游：' + t.deps.join(', '));
  out.push('验收：产出必须可核（文件路径 / 命令输出 / 引用来源）；只回「收到」不算完成。');
  out.push('');
  out.push('（在 DS Bot 里 @ 一个 Bot 或进群聊粘贴；hub 不会代发。）');
  return out.join('\n');
}

async function copyHandoff(taskId) {
  const t = currentRunTasks[taskId];
  if (!t) return toast('这条任务不在当前 run 里，先刷新', 'err');
  const ok = await settingsLogsCopyText(handoffText(t));
  toast(ok ? '已复制 ' + t.task_id + ' 的派活文本' : '复制失败：浏览器不允许写剪贴板', ok ? 'ok' : 'err');
}

async function copyAllHandoff() {
  const ids = Object.keys(currentRunTasks);
  if (!ids.length) return toast('先打开一个 run', 'err');
  const text = ids.map(id => handoffText(currentRunTasks[id])).join('\n\n---\n\n');
  const ok = await settingsLogsCopyText(text);
  toast(ok ? '已复制 ' + ids.length + ' 条派活文本' : '复制失败：浏览器不允许写剪贴板', ok ? 'ok' : 'err');
}

function bindHandoff() {
  if (handoffBound) return;
  const body = $('taskBody');
  if (!body) return;          // 页还没渲染：下次进页再绑，不能把标志位提前置 true
  handoffBound = true;
  body.addEventListener('click', function (ev) {
    const btn = ev.target.closest('[data-bb-copy]');
    if (!btn) return;
    ev.preventDefault();
    copyHandoff(btn.getAttribute('data-bb-copy'));
  });
}

/* 协同页的行内动作走**事件委托**，不用 inline onclick 带字符串实参。
   原因（2026-11-03 混排核验实测）：`onclick="openRun(\'' + run_id + '\')"` 是
   **双语境**——HTML 先解码、JS 再解析，`escapeHtml` 只保 HTML 那一层；run_id 现在是
   `uuid4().hex[:10]` 所以打不进来，但那是数据的性质不是前端的保证。闸门
   `test_html_js_escape_depth` 的正则对「实参里含括号」结构性失明（首个 `)` 之后不是
   `"` 就不匹配），6 处漏转义它全放过、pytest 照样全绿。 */
/* ── 协同历史手风琴状态（纯前端，不入库）──────────────────────────────
   展开态为什么不落后端：`task_runs` 表里没有任何展开/折叠列，为它加一列等于把
   「某个浏览器上谁点开了哪一行」写进领域模型。所以状态只活在这两个对象里：
     runOpenSet   当前展开的 run_id 集合（内存，刷新页面即收起，这是**设计意图**）。
                  **不变式：同时最多一个 key** —— 手风琴语义，见 toggleRun。
     runSubsCache 已拉过的 tasks[]，按 run_id 缓存 —— 列表页 20 行不能发 20 个请求，
                  只有真正展开的那一行才发；重渲染（续跑/筛选后 loadRuns 全量重刷）
                  时靠它把已展开的副标题原样铺回来，不会闪回「加载中」。 */
/* t4（2026-11-03）：#statsAgents（执行结果汇总·按 agent 分组）复用同一套手风琴语义
   （同容器内单开 / 点头部切换 / .run-item.open 驱动箭头与 max-height），但展开态
   **按容器分桶**：若与 runsBody 共用一个 set，「同一容器内单开」会退化成「全局单开」——
   点开一个 agent 行会顺手把协同历史里已展开的 run 收起。不变式同 runOpenSet：
   每桶同时最多一个 key。 */
function accOpenSet(hostId) { return hostId === 'statsAgents' ? statsOpenSet : runOpenSet; }
/* 2026-11-30（用户令「存档到历史任务的总结」）：run 级总结摘要。
   后端在 run 收敛时就写进 task_runs（见 src/run_summary.py），这里只读。 */
/* 2026-12-02（用户令）：最上级只显示「主任务 + 执行结果」。执行过程（子任务规模 / 轮次 /
   耗时 / 执行者 / 模型 / run_id / 创建时间）不占行头，收进展开区的折叠块。
   过程块由 loadRuns 生成并存这里 —— loadRunSubs 拿回 tasks 后重渲染时不会丢。 */

/* ── 协同页卡头手风琴（2026-11-03）────────────────────────────────────
   用户报「协同页点开后要整页滚动，鼠标很难控制」。照左侧菜单（提交 7150fef）的做法：
   卡头常驻、同容器**单开**、展开的那张吃满剩余高度，内容只在卡体 .sp-scroll 里滚。
   于是点开/收起都不会把上下卡片推来推去，鼠标不用重新找位置。
   状态只活在 taskAccKey 一个字符串里（**不写 localStorage**）：这是视图开关，
   不是跨会话偏好（分档偏好五条之②：加载不写盘）。
   四个 key：new（新建）/ hist（协同历史）/ stats（执行结果汇总）/ run（运行详情）。 */
function taskAccCards() {
  return [].slice.call(document.querySelectorAll('#page-tasks .sp-card[data-task-acc]'));
}
function setTaskAcc(key) {
  taskAccKey = key || '';
  taskAccCards().forEach(function (card) {
    var on = !!taskAccKey && card.getAttribute('data-task-acc') === taskAccKey;
    card.classList.toggle('open', on);
    var hd = card.querySelector('[data-task-acc-head]');
    if (hd) hd.setAttribute('aria-expanded', on ? 'true' : 'false');
  });
}
function toggleTaskAcc(key) { setTaskAcc(taskAccKey === key ? '' : key); }
/* ── 运行详情卡的收起口径（2026-11-03 用户令）───────────────────────────
   病：点「查看」会把详情卡设为单开那张 ⇒ 协同历史被压成卡头、页面重排；而
       6s 轮询（06-manager-tasks.js）又**无条件** openRun(currentRun) 顺势
       setTaskAcc('run') —— 用户正在看历史/汇总时每 6s 被切回详情，主观就是
       「焦点被抢 / 点哪儿都跳到详细信息」。
   药（两条同时做）：
   ① 轮询侧：详情卡只有**已展开**时才刷数据，收起后只留 currentRun，不再抢卡；
   ② 交互侧：点击**卡外任意位置**即收起详情并回落到展开它之前的那张卡（默认历史）。
   「卡外」判据：既不在 #runPanel 里，也不是一条 [data-run-act="open"] 入口 ——
   后者会先走 openRun 把卡打开，先收后开会把刚点「查看」顶掉。
   收起后 #runPanel 只 display:none（卡片仍在四卡序列里），点它的卡头可再展开。 */
function closeRunPanel() {
  var p = $('runPanel');
  if (p) p.style.display = 'none';
  /* 详情卡仍是当前展开的那张 ⇒ 回落到「展开它之前」的那张（默认协同历史）；
     用户已经先点了别的卡头（单开把详情压成卡头）⇒ 尊重他当前的选择，别再替他跳。 */
  if (taskAccKey === 'run') setTaskAcc(runPanelPrevAcc === 'run' ? '' : (runPanelPrevAcc || 'hist'));
  runPanelPrevAcc = '';
}
function bindRunPanelOutside() {
  var pg = $('page-tasks');
  if (!pg || runPanelOutsideBound) return;
  runPanelOutsideBound = true;
  document.addEventListener('click', function (ev) {
    if (taskAccKey !== 'run') return;
    var t = ev.target;
    if (t && t.closest && (t.closest('#runPanel') || t.closest('[data-run-act="open"]'))) return;
    closeRunPanel();
  });
}
function bindTaskAcc() {
  var pg = $('page-tasks');
  if (!pg || taskAccBound) return;
  taskAccBound = true;
  setTaskAcc(taskAccKey);          // 首屏把 HTML 里的静态 open 与内存状态对齐
  pg.addEventListener('click', function (ev) {
    var hd = ev.target.closest('[data-task-acc-head]');
    if (!hd) return;
    /* 卡头右侧的下拉（汇总的时间窗）与 <details>（详情里的「更多指标」）是独立控件，
       点它们不该顺手把整张卡收起来 */
    if (ev.target.closest('select, input, button, a, summary, details, label')) return;
    toggleTaskAcc(hd.getAttribute('data-task-acc-head'));
  });
  pg.addEventListener('keydown', function (ev) {
    var hd = ev.target.closest('[data-task-acc-head]');
    if (!hd) return;
    if (ev.key !== 'Enter' && ev.key !== ' ' && ev.key !== 'Spacebar') return;
    ev.preventDefault();           // 空格否则会滚卡体
    toggleTaskAcc(hd.getAttribute('data-task-acc-head'));
  });
}

function runSubsHtml(runId) {
  var tasks = runSubsCache[runId];
  /* 过程与标识一律折叠：默认收起，点「执行过程与标识」才看（2026-12-02 用户令）。 */
  var proc = runProcCache[runId]
    ? '<details class="run-proc"><summary class="hint">执行过程与标识</summary>'
      + runProcCache[runId] + '</details>'
    : '';
  if (!tasks) return proc + '<div class="run-sub run-sub-hint">展开后加载该 run 的拆解任务…</div>';
  if (!tasks.length) return proc + '<div class="run-sub run-sub-hint">这个主任务没有拆解任务</div>';
  /* 2026-11-28 用户重申：历史必须一眼看出「主任务（目标框输入的）→ 拆解子任务」。
     旧渲染只给「task_id + 状态 + prompt 一整句」，看不出谁跑的/哪个模型/多久/为什么挂。
     现在每条子任务分两行：行1 = 编号 + 状态 + 执行者·模型·耗时；行2 = 指令全文（可折行）；
     失败时再加一行原因（截断，title 带全文）。数据全部来自同一份 /api/tasks/{runId}。 */
  var head = '<div class="run-subs-h">共 ' + tasks.length + ' 个子任务（拆解结果）· 点任一条看它的过程与结果</div>';
  /* 2026-11-30：结论排在最前面 —— 用户展开历史行，第一个要知道的就是「这条得出了什么」。
     没有归档（未收敛/旧 run 且现算也空）就不占位，不写「还没有汇总产物」这种噪音。 */
  var sum = runSumCache[runId];
  if (sum && sum.summary_text) {
    var sid = sum.synthesize_task_id ? ' <span class="hint">(' + escapeHtml(sum.synthesize_task_id) + ')</span>' : '';
    head = '<div class="run-subs-h">总结摘要' + sid + '</div>'
      + '<div class="run-sub run-sub-sum">' + escapeHtml(String(sum.summary_text)) + '</div>'
      + head;
  }
  /* 2026-12-02（用户令）：**子任务的执行过程与结果也折叠**，行上只给「编号 · 状态 · 谁跑的」
     和一行摘要；点开才看指令全文、重试历史、结果/失败原因。
     失败的任务**没有结果**（只给失败原因）；只有 success 且有正文时才有「结果」块。 */
  return proc + head + tasks.map(function (t) {
    var p = t.prompt || '(无 prompt)';
    var st = String(t.status || '');
    var who = [t.agent_id || '-',
               (String(t.model || t.model_sent || t.model_planned || '') || '-').split('/').pop(),
               (t.duration_ms == null ? '' : taskFmtDur(t.duration_ms))]
              .filter(Boolean).join(' · ');
    var err = String(t.error || '').replace(/\s+/g, ' ').trim();
    var out = (st === 'success' ? String(t.output || '') : '').replace(/\s+/g, ' ').trim();
    var peek = out || err;                       // 行上只给一行提示；结果正文在展开区
    return '<details class="run-sub" data-task-row="' + escapeHtml(t.task_id || '') + '">' +
      '<summary class="run-sub-h">' +
        '<span class="run-sub-id">' + escapeHtml(t.task_id || '-') + '</span>' +
        taskStatePill(t.status) +
        '<span class="run-sub-who" title="执行者 · 模型 · 耗时">' + escapeHtml(who) + '</span>' +
        (peek ? '<span class="hint run-sub-peek" title="' + escapeHtml(peek) + '">' +
          escapeHtml(peek.slice(0, 60)) + (peek.length > 60 ? '…' : '') + '</span>' : '') +
      '</summary>' +
      '<div class="run-sub-txt" title="' + escapeHtml(p) + '">' + escapeHtml(p) + '</div>' +
      /* 2026-11-28（用户令）：子任务也要能单独重跑，并且**换 agent/模型**。 */
      (/pending|running|verifying|submitted/.test(st)
        ? '' : '<div class="run-sub-acts"><button class="btn ghost sm" data-task-retry="'
          + escapeHtml(runId + ':' + (t.task_id || '')) + '">重新执行（换模型/agent）</button></div>') +
      (function () {
        /* 2026-11-28（用户令）：重跑/重拆不许另起记录 —— 但执行情况必须合并在原任务上，
           所以这里补一行「重试 ×N · 换组 …」，让"跑过几次、换过谁"留在原位可见。 */
        var s2 = subSwap(t);
        var n2 = Number(t.attempts || 0);
        var bits = [];
        if (n2) bits.push('重试 ×' + n2);
        if (s2) bits.push(s2);
        return bits.length ? '<div class="run-sub-hist" title="' + escapeHtml(bits.join(' · ')) + '">'
          + escapeHtml(bits.join(' · ')) + '</div>' : '';
      })() +
      (out ? '<div class="run-subs-h">结果</div><div class="run-sub-txt run-sub-out">' +
             escapeHtml(String(t.output || '')) + '</div>' : '') +
      (err ? '<div class="run-sub-err" title="' + escapeHtml(err) + '">' + escapeHtml(err.slice(0, 160)) +
             (err.length > 160 ? '…' : '') + '</div>' : '') +
      '</details>';
  }).join('');
}

function runItemEl(runId, hostId) {
  var host = $(hostId || 'runsBody');
  if (!host) return null;
  for (var i = 0; i < host.children.length; i++) {
    if (host.children[i].getAttribute('data-run-item') === runId) return host.children[i];
  }
  return null;
}

/* 2026-12-02：摘要单独懒加载 —— 历史展开区的「总结摘要」与列表行的 `r.summary` 预览
   不是一回事（前者是全文）。缓存命中路径（先点「查看」再展开）不能因为 tasks 在缓存里
   就把摘要一起跳过。 */
async function loadRunSum(runId) {
  if (runId in runSumCache || runSumInFlight[runId]) return;
  runSumInFlight[runId] = true;
  try {
    runSumCache[runId] = await api('/api/tasks/' + encodeURIComponent(runId) + '/summary');
  } catch (e) {
    runSumCache[runId] = null;
  }
  runSumInFlight[runId] = false;
  var it = runItemEl(runId);
  var bx = it ? it.querySelector('[data-run-subs]') : null;
  if (bx && runOpenSet[runId]) bx.innerHTML = runSubsHtml(runId);
}

async function loadRunSubs(runId) {
  /* 2026-12-02：缓存命中也要**重铺一次 DOM**。旧实现直接 return，而 `openRun()`（点「查看」）
     会把 tasks 写进同一份缓存 ⇒ 先点「查看」再展开这一行，就永远停在那句
     「展开后加载该 run 的拆解任务…」的旧占位（实测 v0.13.238 首版就踩了这个）。 */
  var item0 = runItemEl(runId);
  var box0 = item0 ? item0.querySelector('[data-run-subs]') : null;
  if (runSubsCache[runId]) {
    if (box0) box0.innerHTML = runSubsHtml(runId);
    loadRunSum(runId);          // 摘要与 tasks 两个端点分开拿：缓存命中也要补一次
    return;
  }
  if (runSubsInFlight[runId]) return;
  runSubsInFlight[runId] = true;
  var box = null;
  var item = runItemEl(runId);
  if (item) box = item.querySelector('[data-run-subs]');
  try {
    var d = await api('/api/tasks/' + encodeURIComponent(runId));
    runSubsCache[runId] = d.tasks || [];
    /* 总结摘要是**归档值**（run 收敛时落库），与 tasks 分两个端点：
       一个失败不能把另一半带倒 —— 拆解列表比摘要更重要。 */
    try {
      runSumCache[runId] = await api('/api/tasks/' + encodeURIComponent(runId) + '/summary');
    } catch (e2) {
      runSumCache[runId] = null;
    }
  } catch (e) {
    runSubsCache[runId] = [];
    if (box) box.innerHTML = '<div class="run-sub run-sub-hint">副标题加载失败：' + escapeHtml(e.message || '') + '</div>';
    runSubsInFlight[runId] = false;
    return;
  }
  runSubsInFlight[runId] = false;
  /* 请求回来时用户可能已经又收起了（或列表被重刷成新节点）⇒ 按当前 DOM 重取一次 */
  item = runItemEl(runId);
  box = item ? item.querySelector('[data-run-subs]') : null;
  if (box) box.innerHTML = runSubsHtml(runId);
}

function toggleRun(runId, hostId) {
  if (!runId) return;
  hostId = hostId || 'runsBody';
  var openSet = accOpenSet(hostId);
  var willOpen = !openSet[runId];
  if (!willOpen) {
    /* 收起：只动这一行 */
    delete openSet[runId];
    setRunOpen(runId, false, hostId);
    return;
  }
  /* 手风琴语义：**同一容器内**同时只开一个。先把本容器里已展开的其它行收起并清掉状态，
     否则 openSet 会越积越多 —— 下次重刷时那些「用户以为收起」的行会凭残留状态全部弹回来。
     按容器分桶（accOpenSet）⇒ 协同历史与 agent 分组各自单开，互不牵连。
     收起不发请求、也不清缓存（缓存是为了不重复拉，不是展开态）。 */
  Object.keys(openSet).forEach(function (other) {
    if (other === runId) return;
    delete openSet[other];
    setRunOpen(other, false, hostId);
  });
  openSet[runId] = true;
  setRunOpen(runId, true, hostId);
  /* 懒加载：只 runsBody 这一族需要（副标题数据不在列表接口里）；statsAgents 的展开内容
     在 loadTaskStats 一次响应里就齐了，渲染时已铺进 .run-subs，展开不再发请求。 */
  if (hostId === 'runsBody') loadRunSubs(runId);
}

/* 单个 run 行的开合落到 DOM：class 驱动 max-height 过渡与箭头旋转，
   aria-expanded 供读屏；两处必须同步改，只改一处等于「看得见但读屏不知道」。 */
function setRunOpen(runId, open, hostId) {
  var item = runItemEl(runId, hostId);
  if (!item) return;
  if (open) item.classList.add('open');
  else item.classList.remove('open');
  var hd = item.querySelector('.run-hd');
  if (hd) hd.setAttribute('aria-expanded', open ? 'true' : 'false');
}
function bindRunActions() {
  var body = $('runsBody');
  var chain = $('runChain');
  var stats = $('statsAgents');   /* t4：agent 分组手风琴复用同一套委托，不另写一份 */
  if (!body && !chain && !stats) return;
  if (runActBound) return;
  runActBound = true;
  [body, chain, stats].forEach(function (host) {
    if (!host) return;
    host.addEventListener('click', function (ev) {
      /* 主标题行整行可点：先看是不是展开了某一行，再落到行内按钮。
         按钮（查看/续跑/重拆）自己也住在 .run-hd 里，所以必须先判 data-run-act
         并把这次点击整个吞掉，否则点「查看」会顺带把副标题也翻一下。 */
      /* 子任务级重新执行（按钮在 .run-subs 里，必须**先**于 run-hd 手风琴判定，
         否则点击会被当成展开/收起）。 */
      var tr = ev.target.closest('[data-task-retry]');
      if (tr && host.contains(tr)) {
        ev.preventDefault();
        var pair = (tr.getAttribute('data-task-retry') || '').split(':');
        retryRun(pair[0], pair[1] || '', true);
        return;
      }
      var actEl = ev.target.closest('[data-run-act]');
      var tgl = ev.target.closest('[data-run-toggle]');
      /* 按钮住在 .run-hd 里，所以按钮点击也会命中 data-run-toggle。
         必须先判按钮并让开路（不是 `return`——那会把「查看」整个吞掉，
         2026-11-03 实测：点按钮无任何反应，currentRun 仍是 None）。 */
      if (tgl && host.contains(tgl) && !actEl) {
        ev.preventDefault();
        toggleRun(tgl.getAttribute('data-run-toggle'), host.id);
        return;
      }
      var el = actEl;
      if (!el || !host.contains(el)) return;
      var id = el.getAttribute('data-run-id') || '';
      if (!id) return;
      ev.preventDefault();
      var act = el.getAttribute('data-run-act');
      if (act === 'open') openRun(id);
      else if (act === 'start') startRun(id);
      else if (act === 'replan') replanRun(id);
      /* 2026-11-27 用户令：「可以点击历史任务后重新执行」—— 失败/阻塞的 run 直接
         把失败项拉回待执行队列并启动，不必先点「查看」再点两下。 */
      else if (act === 'retry') retryRun(id);
    });
    /* 键盘可达（role=button + tabindex=0 只是承诺，Enter/Space 得自己接） */
    host.addEventListener('keydown', function (ev) {
      if (ev.key !== 'Enter' && ev.key !== ' ') return;
      var tgl = ev.target.closest('[data-run-toggle]');
      if (!tgl || !host.contains(tgl)) return;
      ev.preventDefault();
      toggleRun(tgl.getAttribute('data-run-toggle'), host.id);
    });
  });
}

/* ── 协同历史的状态筛选芯片 + 计数（2026-11-03）──────────────────────
   为什么把下拉换成芯片：下拉得点开才知道「有几个失败」，而用户要的是「一眼」。
   计数**不另开口径** —— 用同一个 `GET /api/tasks/runs` 加 `limit=1` 读 `total`，
   搜索词也一并带上，所以芯片数字与列表条数永远对得上（两套 SQL 各算一次必然漂移，
   判例 316）。选中态只有一份：`runStateFilter` 变量，`.on` 只是它的投影。 */

/* run / task 状态一律用徽章而不是裸文本：裸文本里 success 与 failed 只差几个字母，
   扫一列时读不出来；颜色是唯一能横向扫的信号。 */
function runStatePill(s) {
  return '<span class="stat-pill ' + (RUN_ST_PILL[s] || 'muted') + '">' +
    escapeHtml(RUN_ST_TEXT[s] || s || '-') + '</span>';
}

/* 状态文案唯一出口（2026-11-03 需求①）：徽章、表格、DAG 三处都从这里取词，
   不再各存一份映射（判例 316「两套口径必漂移」）。词表没覆盖到的新状态回显
   原始码（可排查），字段缺失才写「未知」——缺状态 ≠ 没状态，不能崩也不能空着。 */
function taskStText(s) {
  return TASK_ST_TEXT[s] || s || '未知';
}
function taskStTone(s) {
  return TASK_ST_PILL[s] || 'muted';
}

function taskStatePill(s) {
  return '<span class="stat-pill ' + taskStTone(s) + '">' + escapeHtml(taskStText(s)) + '</span>';
}

function bindRunChips() {
  var host = $('runChips');
  if (!host || runChipsBound) return;
  runChipsBound = true;
  host.addEventListener('click', function (ev) {
    var el = ev.target.closest('[data-run-chip]');
    if (!el || !host.contains(el)) return;
    ev.preventDefault();
    runStateFilter = el.getAttribute('data-run-chip') || '';
    Array.prototype.forEach.call(host.querySelectorAll('[data-run-chip]'), function (b) {
      b.classList.toggle('on', (b.getAttribute('data-run-chip') || '') === runStateFilter);
    });
    loadRuns();
  });
}

async function loadRunCounts() {
  bindRunChips();
  var q = $('runQ') ? $('runQ').value.trim() : '';
  await Promise.all(['', 'running', 'failed', 'partial', 'success'].map(async function (st) {
    var p = new URLSearchParams();
    p.set('limit', '1');
    if (st) p.set('state', st);
    if (q) p.set('q', q);
    try {
      var d = await api('/api/tasks/runs?' + p.toString());
      var el = document.querySelector('[data-chip-n="' + (st || 'all') + '"]');
      if (el) el.textContent = String(d.total || 0);
    } catch (e) { /* 计数失败不影响列表：保持上一次数字，不写成 0 冒充「没有失败」 */ }
  }));
}

/* 一处入口 = 「刷新」按钮、切页、筛选后都走这里，否则又会出现
   「某个按钮漏刷一半」的老毛病（09-25 store 不同步 / 10-27 双实现）。 */
function refreshTasks() {
  loadRuns();
  loadRunCounts();
  loadTaskStats();
}

async function loadRuns(append) {
  bindRunActions();
  if (!append) runsOffset = 0;
  var p = new URLSearchParams();
  p.set('limit', '20');
  p.set('offset', String(runsOffset));
  if ($('runQ') && $('runQ').value.trim()) p.set('q', $('runQ').value.trim());
  if (runStateFilter) p.set('state', runStateFilter);
  try {
    var d = await api('/api/tasks/runs?' + p.toString());
    runsTotal = d.total || 0;
    var rows = d.runs || [];
    /* 6s 轮询每轮都重建 #runsBody 的 innerHTML：内容没变也照样重排 ⇒
       展开的行被换成新节点、键盘/鼠标焦点掉到 body（「鼠标焦点被抢」的另一半）。
       数据指纹没变就整段跳过 —— 跑着的 run 的 state/success/... 任一变了仍会重刷。 */
    var runsSig = (runStateFilter || '') + '|' + (rows.map(function (r) {
      return [r.run_id, r.state, r.success, r.total, r.failed, r.blocked,
              r.round, r.stop_reason, r.duration_ms].join('~');
    }).join('|'));
    if (!append && runsSig === runsSigLast) return;
    if (!append) runsSigLast = runsSig;
    var html = rows.map(function (r) {
      var rid = r.run_id || '';
      var agents = (r.agents || '').split(',').filter(Boolean).slice(0, 3).join('+') || '-';
      var models = (r.models || '').split(',').filter(Boolean);
      var modelTxt = models.length ? (models[0].split('/').pop() + (models.length > 1 ? ' +' + (models.length - 1) : '')) : '-';
      var roundTxt = '第' + (r.round || 1) + '/' + (r.max_rounds || '?') + '轮';
      var st = runStatePill(r.state);
      var act = ((r.failed || 0) + (r.blocked || 0) > 0
          ? '<button class="btn sm danger" data-run-act="retry" data-run-id="' + escapeHtml(rid) +
            '" title="把失败/阻塞的子任务重新执行，并换掉上次失败的 agent 与模型">重新执行</button>'
          : '') +
          '<button class="btn sm ghost" data-run-act="open" data-run-id="' + escapeHtml(rid) + '">查看</button>' +
        (r.state === 'running' || r.state === 'pending' || r.state === 'waiting'
          ? '<button class="btn sm ghost" data-run-act="start" data-run-id="' + escapeHtml(rid) + '">续跑</button>' : '') +
        ((r.state === 'failed' || r.state === 'partial') && (r.round || 1) < (r.max_rounds || 2)
          ? '<button class="btn sm ghost" data-run-act="replan" data-run-id="' + escapeHtml(rid) + '">重拆下一轮</button>' : '');
      /* 2026-11-28：主任务 = **创建时目标框原文**。来源由 API 的 goal_source 给出：
         `task_runs` = 落库原文（唯一权威，全仓没有任何 UPDATE 它的路径）；
         `tasks` = 老数据缺 task_runs 行时的回退；空 = 未记录（不猜，也不写"无目标"）。
         `goal_origin=replan` 的会话是重拆轮 —— 目标是上一轮派生的、不是用户原文，
         必须在行头写明，否则会被读成"主任务被改写"。 */
      var goalTxt = r.goal || '';
      var goalNote = (r.goal_source === 'task_runs') ? ''
        : (r.goal_source === 'tasks' ? '（旧数据）' : '（目标未记录）');
      var originNote = (String(r.goal_origin || '') === 'replan') ? '重拆目标' : '';
      var open = !!runOpenSet[rid];
      /* 2026-12-02：列表行直接给结论预览。后端 `/api/tasks/runs` 早就返回 280 字摘要
         （`tasks.py` 的 `r["summary"]`），但这里一直没渲染 ⇒ 用户要逐行展开才知道得出了什么。
         换行压成单行、CSS 夹 2 行，全文进 title。 */
      var sumTxt = String(r.summary || '').replace(/\s+/g, ' ').trim();
      /* 2026-12-02（用户令）：执行过程不占行头 —— 子任务规模 / 轮次 / 耗时 / 执行者 / 模型 /
         run_id / 创建时间全部进展开区的「执行过程与标识」，收起时一个都看不见。
         stop_reason 可能是**整段报错**（实测有一行 200+ 字的 replan_error: 网关 401…），截 24 字。 */
      runProcCache[rid] = '<div class="run-meta">' +
        '<span>' + (r.total || 0) + ' 子任务</span>' +
        '<span title="' + escapeHtml(r.stop_reason || '') + '">' + escapeHtml(roundTxt) +
          (r.stop_reason ? ' · ' + escapeHtml(String(r.stop_reason).slice(0, 24))
             + (String(r.stop_reason).length > 24 ? '…' : '') : '') + '</span>' +
        (r.duration_ms ? '<span>' + taskFmtDur(r.duration_ms) + '</span>' : '') +
        '<span>' + escapeHtml(agents) + '</span>' +
        '<span>' + escapeHtml(modelTxt) + '</span>' +
        '<span class="run-id">' + escapeHtml(rid) + '</span>' +
        '<span>' + escapeHtml((r.created_at || '').slice(5, 16).replace('T', ' ')) + '</span>' +
        '</div>';
      /* 主标题 = run.goal（这一次需求），副标题 = 它拆出来的 tasks[].prompt。
         副标题数据不在列表接口里 ⇒ 首次展开才拉 /api/tasks/<id> 并缓存；已缓存的
         直接铺好内容，重渲染（续跑/筛选后 loadRuns 会整个重刷）也还在。 */
      return '<div class="run-item' + (open ? ' open' : '') + '" data-run-item="' + escapeHtml(rid) + '">' +
        '<div class="run-hd" role="button" tabindex="0" aria-expanded="' + (open ? 'true' : 'false') + '"' +
        ' data-run-toggle="' + escapeHtml(rid) + '" title="点击展开该 run 的拆解任务">' +
        '<span class="run-caret" aria-hidden="true">▸</span>' +
        /* 2026-11-28：显式写出「主任务」——用户的原话是「主任务 = 目标框输入的那条」，
           之前的行头只有一段 goal 文字，读起来像日志而不是一次任务。标签是
           `aria-hidden` 的视觉锚（读屏由 run-hd 的 role/title 承担，不重复念）。 */
        '<span class="run-title" title="' + escapeHtml(goalTxt || '(目标未记录)') + '">' +
          '<span class="run-kicker" aria-hidden="true">主任务</span>' +
          escapeHtml(goalTxt || '(目标未记录)') +
          (goalNote ? '<span class="run-goalnote">' + escapeHtml(goalNote) + '</span>' : '') +
          (originNote ? '<span class="run-goalnote">' + escapeHtml(originNote) + '</span>' : '') +
        '</span>' +
        /* 2026-12-02（用户令）：**最上级只显示主任务执行结果** —— 状态 + 成功/失败（结果，不是过程）。
           子任务规则、轮次、耗时、执行者、模型、run_id 全在展开区的折叠块里。 */
        '<span class="run-meta">' +
        '<span>' + st + '</span>' +
        '<span class="stat-ok">' + (r.success || 0) + ' 成功</span>' +
        (r.failed ? '<span class="stat-fail">' + r.failed + ' 失败</span>' : '') +
        (r.blocked ? '<span class="stat-block">' + r.blocked + ' 阻塞</span>' : '') +
        '</span>' +
        (sumTxt ? '<span class="run-sum1" title="' + escapeHtml(sumTxt) + '">' +
          escapeHtml(sumTxt) + '</span>' : '') +
        '<span class="run-acts">' + act + '</span>' +
        '</div>' +
        '<div class="run-subs" data-run-subs="' + escapeHtml(rid) + '">' + runSubsHtml(rid) + '</div>' +
        '</div>';
    }).join('');
    if (!append) $('runsBody').innerHTML = html || '<div class="runs-empty hint">没匹配的协同任务</div>';
    else $('runsBody').insertAdjacentHTML('beforeend', html);
    runsOffset = runsOffset + rows.length;
    var cnt = $('runsCount'); if (cnt) cnt.textContent = '共 ' + runsTotal + ' 条 · 已列 ' + runsOffset + ' 条';
    var more = $('runsMore');
    if (more) more.innerHTML = (runsOffset < runsTotal)
      ? '<button class="btn ghost sm" onclick="loadRuns(true)">加载更多（还有 ' + (runsTotal - runsOffset) + ' 条）</button>'
      : (runsTotal ? '<span class="hint">已列全部</span>' : '');
  } catch (e) {
    var mo = $('runsMore'); if (mo) mo.textContent = '历史拉取失败：' + e.message;
  }
}

/* 2026-12-02：「运行」卡里也要有结论正文 —— 以前只有「结果」页签与历史展开区有，
   用「查看」打开详情的人会以为没总结（后端 task_runs.summary_text 其实早就有值）。
   与历史展开区共用同一份归档值（/summary 的 summary_text），不在这里另算一遍。 */
async function loadRunDetailSum(runId) {
  var el = $('runDetailSum');
  if (!el) return;
  el.innerHTML = '<div class="hint">读取总结…</div>';
  try {
    var s = await api('/api/tasks/' + encodeURIComponent(runId) + '/summary');
    if (currentRun !== runId) return;            // 用户已经切走：别把旧 run 的结论盖上去
    runSumCache[runId] = s;                      // 与历史展开区共用这一份（避免二次请求）
    var txt = String((s && s.summary_text) || '');
    var sid = (s && s.synthesize_task_id) ? String(s.synthesize_task_id) : '';
    if (!txt.trim()) {
      el.innerHTML = '<div class="hint">还没有结论正文（run 未收敛时正常；收敛后这里应出现）</div>';
      return;
    }
    el.innerHTML = '<div class="hint run-detail-sum-h">总结摘要'
      + (sid ? '（结论出口 ' + escapeHtml(sid) + '）' : '') + '</div>'
      + '<div class="run-detail-sum-body">' + escapeHtml(txt) + '</div>';
  } catch (e) {
    el.innerHTML = '<div class="hint">总结读取失败：' + escapeHtml(e.message || '') + '</div>';
  }
}

async function openRun(runId) {
  var prevRun = currentRun;
  currentRun = runId;
  loadRunDetailSum(runId);   // 不依赖下方 tasks 指纹是否变化：摘要可能是后来才归档的
  try {
    var d = await api('/api/tasks/' + runId);
    var panel = $('runPanel');
    if (panel) panel.style.display = '';   // v0.13.40：卡是 flex 列，显隐只切 inline 值
    /* 2026-11-03：详情是手风琴里的一项 —— 点「查看」自动展开它（并收起历史），
       页面高度不变，鼠标不需要再滚整页去找刚打开的内容。
       展开前先记住「原来开着哪张」（点击外部收起时回落它，见 bindRunPanelOutside）。 */
    if (taskAccKey !== 'run') runPanelPrevAcc = taskAccKey;
    setTaskAcc('run');
    /* 6s 轮询在卡已展开时会重打这里：数据没变就别重建表格/DAG/时间线 ——
       否则用户在详情里滚动/展开时内容被整个换掉，焦点和滚动位置又被抢一次。
       run_id 换了（用户点了另一行「查看」）必重建；数据指纹没变只把面板亮出来。 */
    var runSig = runId + '|' + (d.tasks || []).map(function (t) {
      return [t.task_id, t.status, t.agent, t.model, t.duration_ms].join('~');
    }).join('|') + '|' + ((d.run || {}).stop_reason || '');
    if (prevRun === runId && runSig === runSigLast && $('taskBody').children.length) {
      $('runTitle').textContent = '主任务 · 第 ' + ((d.run || {}).round || 1) + '/'
        + ((d.run || {}).max_rounds || '?') + ' 轮 · ' + (d.goal || '').slice(0, 60);
      return;
    }
    runSigLast = runSig;
    /* 2026-11-28：标题以**主任务**为主，run_id 退到「更多指标」——
       重拆会换 run_id，用 id 打头会让用户以为"又起了一条新记录"。 */
    $('runTitle').textContent = '主任务 · 第 ' + ((d.run || {}).round || 1) + '/'
      + ((d.run || {}).max_rounds || '?') + ' 轮 · ' + (d.goal || '').slice(0, 60);
    currentRunGoal = d.goal || '';
    currentRunTasks = {};
    (d.tasks || []).forEach(function (t) { currentRunTasks[t.task_id] = t; });
    /* 详情接口与副标题用的是同一份 tasks[]：这里顺手回填缓存，
       用户「查看」过的 run 再展开就不会多打一次请求。 */
    runSubsCache[runId] = d.tasks || [];
    renderRunSummary(d);
    renderTaskTable(d.tasks);
    renderDag(d.tasks);
    loadRunChain(runId);
    loadRunEvents(runId);
  } catch (e) { toast(e.message, 'err'); }
}

/* run 级结论行（需求④）：总数/成功/失败/阻塞/耗时/token/stop_reason。
   `stop_reason` 直接翻成人话，否则 `same_failure` / `max_rounds` 这两个关键状态
   只能靠用户自己记 —— 它们是「该转人工了」的唯一信号。 */

function renderRunSummary(d) {
  var ts = d.tasks || [];
  var cnt = {};
  ts.forEach(function (t) { cnt[t.status] = (cnt[t.status] || 0) + 1; });
  var ms = 0, tok = 0;
  ts.forEach(function (t) { ms += Number(t.duration_ms || 0); tok += Number(t.spent_tokens || 0); });
  var meta = d.run || {};
  /* stop_reason 只有「自动重拆链」才会写（`_maybe_replan` 对 auto_rounds=0 直接返回）⇒
     手动 run 全绿时它仍是 null。这里**不伪造** stop_reason，只在展示层把“已收敛但没声明
     重拆”与“真在跑”分开：该字段的语义是“重拆为什么停”，不是“run 成没成”。 */
  var open = ts.some(function (t) {
    return ['pending', 'running', 'verifying', 'waiting_input', 'waiting_approval', 'submitted'].indexOf(t.status) >= 0;
  });
  var stop;
  if (meta.stop_reason) stop = RUN_STOP_TEXT[meta.stop_reason] || meta.stop_reason;
  else if (open) stop = '进行中';
  else stop = (cnt.failed || cnt.blocked) ? '已停（有失败项，可重试/重拆）' : '已完工（全部达标）';
  /* 精简渲染（2026-11-03 子任务③）：原来一行塞满 7 段指标，人工读不动。
     现在结论行只留「轮次 · 成功/失败 · 停因」；阻塞/总数/耗时/tokens
     收进标题栏的「更多指标」折叠区（#runSummaryMore，默认收起）。
     数据全部仍在前端手里，一个不删，只改渲染位置。 */
  /* Task7 runPanel 三态：拆解中（全 pending）/运行中（有进行中）/已完成（其余） */
  var panel = $('runPanel');
  if (panel) {
    var started = ts.some(function (t) { return t.status !== 'pending'; });
    panel.className = 'sp-card ' + (open ? 'run-running' : (started ? 'run-done' : 'run-decomposing'));
  }
  var el = $('runSummary');
  if (!el) return;
  el.textContent = '第 ' + (meta.round || 1) + '/' + (d.max_rounds || '?') + ' 轮 · '
    + (cnt.success || 0) + ' 成功 / ' + (cnt.failed || 0) + ' 失败 · ' + stop;
  var more = $('runSummaryMore'), det = $('runSummaryDetail');
  if (more && det) {
    det.textContent = 'run ' + (currentRun || '?') + ' · ' + ts.length + ' 总任务 · 阻塞 ' + (cnt.blocked || 0)
      + ' · 耗时 ' + taskFmtDur(ms) + ' · ' + taskFmtTokens(tok) + ' tokens';
    more.style.display = '';
  }
}

async function loadRunChain(runId) {
  var el = $('runChain');
  if (!el) return;
  try {
    var d = await api('/api/tasks/' + encodeURIComponent(runId) + '/chain');
    var chain = d.chain || [];
    if (chain.length <= 1) { el.textContent = '单轮 run（未重拆）'; return; }
    el.innerHTML = '轮次链：' + chain.map(function (n) {
      var st = RUN_STOP_TEXT[n.stop_reason] || n.stop_reason || '进行中';
      var cur = n.run_id === runId ? ' style="font-weight:bold"' : '';
      return '<a href="javascript:void(0)" data-run-act="open" data-run-id="' + escapeHtml(n.run_id) + '"' + cur + '>第' + (n.round || 1) + '轮 ' +
        (n.success || 0) + '/' + (n.total || 0) + ' · ' + escapeHtml(st) + '</a>';
    }).join(' → ');
  } catch (e) { el.textContent = '轮次链拉取失败：' + e.message; }
}

async function loadRunEvents(runId) {
  var el = $('runEvents');
  if (!el) return;
  try {
    /* 精简渲染（2026-11-03 子任务③）：明细列以前整段铺出来，一行日志能撑几屏。
       现在收进「展开明细」<details>（默认收起，摘要截 80 字加省略号）；命中 limit
       时如实说明截断口径——完整日志留在 profile_events，agent 走
       GET /api/tasks/{run_id}/events?limit=1000 取，前端不替它裁数据。 */
    var LIMIT = 200;
    var d = await api('/api/tasks/' + encodeURIComponent(runId) + '/events?limit=' + LIMIT);
    var evs = d.events || [];
    if (!evs.length) { el.innerHTML = '<span class="hint">无事件记录（存量 run 或尚未派发）</span>'; return; }
    el.innerHTML = '<table><thead><tr><th>时间</th><th>类型</th><th>主体</th><th>状态</th><th>明细</th></tr></thead><tbody>' +
      evs.map(function (e) {
        var dt = String(e.detail || '');
        var cell = dt
          ? '<details><summary class="hint">' + escapeHtml(dt.slice(0, 80)) + (dt.length > 80 ? '…' : '') + '</summary>' +
            '<pre style="white-space:pre-wrap;font-size:var(--fs-sm);max-height:180px;overflow:auto">' + escapeHtml(dt) + '</pre></details>'
          : '<span class="hint">—</span>';
        return '<tr><td class="hint">' + escapeHtml((e.created_at || '').slice(5, 19).replace('T', ' ')) + '</td>' +
          '<td>' + escapeHtml(e.source || '') + '</td><td>' + escapeHtml(e.subject || '') + '</td>' +
          '<td>' + escapeHtml(e.status || '') + '</td>' +
          '<td style="max-width:420px">' + cell + '</td></tr>';
      }).join('') + '</tbody></table>' +
      (evs.length >= LIMIT ? '<div class="hint" style="padding-top:6px">仅显示最近 ' + LIMIT + ' 条；更早的事件在数据层完整保留（profile_events），可供 agent 按需读取。</div>' : '');
  } catch (e) { el.textContent = '时间线拉取失败：' + e.message; }
}

/* 需求③④⑤（t4，2026-11-03）：执行结果汇总。
   主线 = 按 agent 分组的可展开列表（#statsAgents，复用协同历史那套手风琴）；
   原始数据 = 单表融合视图（#statsCombos，收进「原始数据」折叠区，功能不减）；
   顶部仍是一行 verdict。样本量永远跟着比率一起上屏。
   数据只来自 GET /api/tasks/stats 一次响应，agent 维度在前端上卷，不新增后端接口。 */
async function loadTaskStats() {
  var days = $('statsDays') ? $('statsDays').value : '30';
  try {
    var d = await api('/api/tasks/stats?days=' + encodeURIComponent(days) + '&top=6');
    var s = d.summary || {};
    var v = $('taskStatsVerdict');
    /* 精简渲染（2026-11-03 子任务③）：verdict 一句话 + 一行成功/失败计数留在
       页面上；重试/耗时/中位/tokens 收进默认收起的 <details>「更多指标」。
       五项变两行，底层字段一个不删（都在同一次 /api/tasks/stats 响应里）。 */
    if (v) {
      v.innerHTML = '<div class="hint" style="padding:0 0 8px">' + escapeHtml(d.verdict || '') + '</div>' +
        '<div style="display:flex;gap:18px;flex-wrap:wrap;font-size:var(--fs-sm)">' +
        '<span>run ' + (s.runs || 0) + ' · 全绿 ' + (s.runs_success || 0) + '</span>' +
        '<span>任务 ' + (s.tasks || 0) + ' · 成功 ' + (s.success || 0) + ' / 失败 ' + (s.failed || 0) + ' / 阻塞 ' + (s.blocked || 0) + '</span>' +
        '</div>' +
        '<details style="margin-top:6px"><summary class="hint">更多指标（重试 / 耗时 / tokens）</summary>' +
        '<div style="display:flex;gap:18px;flex-wrap:wrap;font-size:var(--fs-sm);padding-top:6px">' +
        '<span>重试 ' + (s.retried || 0) + '</span>' +
        '<span>总耗时 ' + taskFmtDur(s.duration_ms) + ' · 中位 ' + (s.p50_ms == null ? '?' : taskFmtDur(s.p50_ms)) + '</span>' +
        '<span>' + taskFmtTokens(s.tokens) + ' tokens</span></div></details>';
    }
    /* ── 主线视图：按 agent 分组（t4）────────────────────────────────────
       combos 的粒度是 agent × 模型，同一 agent 换过模型就裂成多行；这里在**前端**
       按 agent_id 上卷（需求③：不加后端接口）。失败原因明细来自 failures 桶的
       agents 归因（后端只给 top 桶 × top3 agent，属抽样口径，展开区里如实标注）。
       排序：失败+阻塞多的在前，同分按任务数降序 ——「谁出了问题」第一行就是答案。 */
    var ag = Object.create(null);
    (d.combos || []).forEach(function (c) {
      var id = c.agent_id || '-';
      var a = ag[id] || (ag[id] = { id: id, n: 0, ok: 0, failed: 0, blocked: 0,
                                    retried: 0, escalated: 0, ms: 0, models: [] });
      a.n += c.n || 0; a.ok += c.ok || 0; a.failed += c.failed || 0;
      a.blocked += c.blocked || 0; a.retried += c.retried || 0;
      a.escalated += c.escalated || 0; a.ms += c.ms || 0;
      a.models.push(c);
    });
    var failByAgent = {};
    (d.failures || []).forEach(function (f) {
      (f.agents || []).forEach(function (kv) {
        (failByAgent[kv[0]] = failByAgent[kv[0]] || []).push({ bucket: f.bucket, n: kv[1], sample: f.sample });
      });
    });
    var agList = Object.keys(ag).map(function (k) { return ag[k]; }).sort(function (x, y) {
      var d1 = (y.failed + y.blocked) - (x.failed + x.blocked);
      return d1 !== 0 ? d1 : y.n - x.n;
    });
    var host = $('statsAgents');
    if (host) {
      if (!agList.length) {
        host.innerHTML = '<div class="runs-empty hint">该时间窗内没有任务记录</div>';
      } else {
        host.innerHTML = agList.map(function (a) {
          var rate = a.n ? a.ok / a.n : 0;
          var pct = Math.round(rate * 100);
          /* 徽章配色即「一眼判据」：全绿 ok / ≥80% ok / ≥50% warn / <50% bad */
          var cls = (a.failed + a.blocked === 0 || rate >= 0.8) ? 'ok' : (rate >= 0.5 ? 'warn' : 'bad');
          var fs = failByAgent[a.id] || [];
          var open = !!statsOpenSet[a.id];
          var failHtml = fs.length
            ? fs.map(function (f) {
                return '<div class="stat-fail-row"><b>' + escapeHtml(f.bucket) + '</b> ×' + f.n +
                  (f.sample ? '<div class="hint" style="overflow-wrap:anyword;overflow-wrap:anywhere" title="' +
                    escapeHtml(f.sample) + '">' + escapeHtml(String(f.sample).slice(0, 100)) + '</div>' : '') +
                  '</div>';
              }).join('')
            : '<div class="hint">该时间窗的 top 失败桶里没有归因到它的记录</div>';
          var modelRows = a.models.map(function (c) {
            return '<tr><td style="font-family:var(--font-mono)">' + escapeHtml(c.model_eff || '') + '</td>' +
              '<td>' + c.n + '</td><td>' + c.ok + '</td>' +
              '<td' + (c.failed ? ' class="stat-fail"' : '') + '>' + c.failed + '</td>' +
              '<td' + (c.blocked ? ' class="stat-block"' : '') + '>' + c.blocked + '</td>' +
              '<td>' + Math.round((c.rate || 0) * 100) + '%</td>' +
              '<td>' + taskFmtDur(c.avg_ms) + '</td></tr>';
          }).join('');
          return '<div class="run-item' + (open ? ' open' : '') + '" data-run-item="' + escapeHtml(a.id) + '">' +
            '<div class="run-hd" role="button" tabindex="0" aria-expanded="' + (open ? 'true' : 'false') + '"' +
            ' data-run-toggle="' + escapeHtml(a.id) + '" title="点击展开该 agent 的失败原因与模型组合">' +
            '<span class="run-caret" aria-hidden="true">▸</span>' +
            '<span class="run-title">' + escapeHtml(a.id) + '</span>' +
            /* 精简渲染（2026-11-03 子任务③）：行头只留结论三件（成功/失败/阻塞）
               + 右侧徽章；重试/均耗时/升档是过程量，挪进展开区首行。n= 仍在徽章里
               （probe B：比率必须带样本）。 */
            '<span class="run-meta">' +
            '<span>成功 ' + a.ok + '</span>' +
            '<span' + (a.failed ? ' class="stat-fail"' : '') + '>失败 ' + a.failed + '</span>' +
            '<span' + (a.blocked ? ' class="stat-block"' : '') + '>阻塞 ' + a.blocked + '</span>' +
            '</span>' +
            '<span class="run-acts"><span class="stat-pill ' + cls + '">' + pct + '% 成功 · n=' + a.n + '</span></span>' +
            '</div>' +
            '<div class="run-subs" data-run-subs="' + escapeHtml(a.id) + '">' +
            '<div class="stat-sub">' +
            '<div class="hint" style="margin-bottom:6px">重试 ' + a.retried + ' · 均耗时 ' + taskFmtDur(a.n ? Math.round(a.ms / a.n) : 0) + (a.escalated ? ' · 其中 ' + a.escalated + ' 条发生过升档/换人' : '') + '</div>' +
            '<div class="stat-sub-h">失败原因（top 桶归因，抽样口径）</div>' + failHtml +
            '<div class="stat-sub-h">模型组合（' + a.models.length + '）</div>' +
            '<table class="stat-models"><thead><tr><th>模型（实测优先）</th><th>n</th><th>成功</th><th>失败</th><th>阻塞</th><th>成功率</th><th>均耗时</th></tr></thead>' +
            '<tbody>' + modelRows + '</tbody></table>' +
            '</div></div>' +
            '</div>';
        }).join('');
        /* 展开态按 statsOpenSet 复原（重刷时间窗后已展开的行不闪回收起）；
           委托由 bindRunActions 统一绑（statsAgents 是它的第三个 host），此处确保已绑。 */
        bindRunActions();
      }
    }
    /* 2026-11-03 单表融合：#statsCombos 是**唯一** tbody（t4 后收进「原始数据」折叠区）。
       失败原因按 agent 归到对应 combo 行的「失败原因」列（多条用 <details> 折叠，行高不撑爆）；
       没归到任何 combo 的桶追加在表尾。轮次分布作为表尾一条 details 行，不再另起平行表。 */
    var FCOL = 9;
    var byAgent = {};
    (d.failures || []).forEach(function (f) { (f.agents || []).forEach(function (kv) { (byAgent[kv[0]] = byAgent[kv[0]] || []).push(f); }); });
    function failCell(fs) {
      if (!fs || !fs.length) return '<td class="hint">—</td>';
      var total = fs.reduce(function (a, f) { return a + f.n; }, 0);
      var items = fs.map(function (f) {
        return '<div style="padding:2px 0"><b>' + escapeHtml(f.bucket) + '</b> ×' + f.n +
          (f.sample ? '<div class="hint" style="max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="' +
            escapeHtml(f.sample) + '">' + escapeHtml(String(f.sample).slice(0, 60)) + '</div>' : '') +
          '</div>';
      }).join('');
      return '<td><details><summary class="hint">' + fs.length + ' 类 · ' + total + ' 次</summary>' + items + '</details></td>';
    }
    var cb = $('statsCombos');
    if (cb) {
      var comboRows = (d.combos || []).map(function (c) {
        var fs = byAgent[c.agent_id || '-'] || [];
        return '<tr><td>' + escapeHtml(c.agent_id || '-') + '</td><td style="font-family:var(--font-mono)">' + escapeHtml(c.model_eff || '') + '</td>' +
          '<td>' + c.n + '</td><td>' + c.ok + '</td><td>' + c.failed + '</td><td>' + c.blocked + '</td>' +
          '<td>' + Math.round((c.rate || 0) * 100) + '%</td><td>' + taskFmtDur(c.avg_ms) + '</td>' + failCell(fs) + '</tr>';
      });
      if (!comboRows.length) comboRows.push('<tr><td colspan="' + FCOL + '" class="hint">该时间窗内没有任务记录</td></tr>');
      // 未被任何 combo 行消费掉的失败桶（agent 侧统计缺失时仍要上屏，不能静默丢）
      var used = {};
      (d.combos || []).forEach(function (c) { used[c.agent_id || '-'] = 1; });
      var orphan = (d.failures || []).filter(function (f) {
        return !(f.agents || []).some(function (kv) { return used[kv[0]]; });
      });
      if (orphan.length) {
        comboRows.push('<tr><td colspan="8" class="hint">未归属到具体 agent 的失败</td>' + failCell(orphan) + '</tr>');
      }
      var rounds = (d.rounds || []);
      if (rounds.length) {
        var rt = rounds.map(function (r) {
          var rate = r.n ? Math.round((r.ok || 0) / r.n * 100) : 0;
          return '<tr><td>第 ' + r.round + ' 轮</td><td colspan="2">run ' + r.runs + ' · 任务 ' + r.n +
            '</td><td>' + (r.ok || 0) + '</td><td colspan="5">成功率 ' + rate + '%</td></tr>';
        }).join('');
        comboRows.push('<tr><td colspan="' + FCOL + '"><details><summary class="hint">轮次分布（' +
          rounds.length + ' 轮）</summary><table><thead><tr><th>轮次</th><th colspan="2">规模</th><th>成功</th><th colspan="5">成功率</th></tr></thead><tbody>' +
          rt + '</tbody></table></details></td></tr>');
      }
      cb.innerHTML = comboRows.join('');
    }
  } catch (e) {
    var v2 = $('taskStatsVerdict');
    if (v2) v2.textContent = '汇总拉取失败：' + e.message;
  }
}

// 色值必须是具体十六进制：下面 fill = 描边色 + '22' 透明度派生，拿到 "var(--x)" 会变成非法色值
/* DAG 配色不再按状态各存一份（判例 316：表格徽章与 DAG 两套映射各存一份、无对账 ⇒
   submitted/verifying/waiting_* 5 个合法态落到 --border 兜底，节点灰成一片）。
   现在只剩一条链：status → 色档（TASK_ST_PILL，唯一词表）→ 十六进制。
   新增状态只在 TASK_ST_PILL 加一行，DAG 自动跟着变。 */
function taskStColor(s) {
  return TASK_TONE_HEX[taskStTone(s)] || cssToken('--border', '#8a8a8a');
}

/* 换组摘要：`escalated_from_*` 只记**上一个**，`models_tried` 是全量尝试史。
   子任务行与详情表共用这两个函数，避免两处各拼一套（同一事实两种写法必漂移）。 */
function subSwap(t) {
  var from = String((t && t.escalated_from_agent) || '');
  var cur = String((t && t.agent_id) || '');
  var fromM = String((t && t.escalated_from_model) || '');
  var curM = String((t && (t.model || t.model_sent || t.model_planned)) || '');
  var parts = [];
  if (from && from !== cur) parts.push('agent ' + from + '→' + cur);
  if (fromM && fromM !== curM) parts.push('模型 ' + fromM.split('/').pop() + '→' +
    (curM ? curM.split('/').pop() : 'agent 默认'));
  var tried = [];
  try { tried = JSON.parse((t && t.models_tried) || '[]') || []; } catch (e) { tried = []; }
  if (tried.length) parts.push('试过 ' + tried.length + ' 个模型');
  if (Number((t && t.model_fallbacks) || 0)) parts.push('模型回退 ' + t.model_fallbacks + ' 次');
  return parts.join(' · ');
}
function shortSwap(t) {
  var s = subSwap(t);
  if (!s) return '-';
  return s.length > 28 ? s.slice(0, 28) + '…' : s;
}

function renderTaskTable(tasks) {
  currentRunTasks = {};
  (tasks || []).forEach(t => { currentRunTasks[t.task_id] = t; });
  $('taskBody').innerHTML = (tasks || []).map(t =>
    '<tr><td><b>' + escapeHtml(t.task_id) + '</b></td><td>' + escapeHtml(t.agent_id || '-') + '</td>' +
    '<td style="font-family:var(--font-mono);font-size:var(--fs-xs)">' + escapeHtml(t.model || t.model_planned || t.model_choice || '默认') + '</td>' +
    '<td>' + escapeHtml(t.tier || (t.tier_reason ? '' : '-')) + '</td>' +
    '<td>' + escapeHtml((t.deps || []).join(',')) + '</td><td>' + taskStatePill(t.status) + '</td>' +
    /* 2026-11-28（用户令）：「重新执行/重拆」不另起记录，但**执行情况必须合并在原任务上**。
       这三列就是合并面：重试次数、换组前后（agent 与模型）、判定结论。 */
    '<td>' + (Number(t.attempts || 0) ? '×' + t.attempts : '-') + '</td>' +
    '<td title="' + escapeHtml(subSwap(t)) + '">' + escapeHtml(shortSwap(t)) + '</td>' +
    '<td title="' + escapeHtml(String(t.verify_reason || '')) + '">' +
      escapeHtml(t.verdict || (t.verify_kind ? String(t.verify_kind) : '-')) + '</td>' +
    '<td>' + taskFmtDur(t.duration_ms) + '</td>' +
    /* 2026-11-27（T6）：成本列。credits 来自 magpie 账本（cost_backfill），
       没有回填时显示「-」而不是 0 —— 0 会被读成「零成本」。 */
    '<td>' + (t.credits == null ? '-' : '<span title="' + escapeHtml(t.cost_confidence || '') + '">' + t.credits + '</span>') + '</td>' +
    /* 摘要截 50 字并补省略号（子任务③：截断要看得见），展开仍是全文 <pre>。 */
    '<td><details><summary class="hint">' + escapeHtml((t.output || t.error || '').slice(0, 50)) + ((t.output || t.error || '').length > 50 ? '…' : '') + '</summary><pre style="white-space:pre-wrap;font-size:var(--fs-sm);max-height:220px;overflow:auto">' + escapeHtml(t.output || t.error || '') + '</pre></details></td>' +
    '<td><button class="btn ghost sm" data-bb-copy="' + escapeHtml(t.task_id) + '" title="生成可粘贴到 DS Bot 的派活文本">复制派活</button></td></tr>').join('');
  bindHandoff();
}

/* Task7 DAG 缩放：缩放状态只存 JS 变量（window._dagZoom），适配宽度为默认 */
window._dagZoom = 1;
function dagZoom(mode) {
  var z = window._dagZoom || 1;
  if (mode === 'fit') z = 1;
  else if (mode === '100') z = 1;
  else if (mode === 'in') z = Math.min(3, z + 0.25);
  else if (mode === 'out') z = Math.max(0.25, z - 0.25);
  window._dagZoom = z;
  var host = $('dagSvg');
  if (host) { host.style.transform = 'scale(' + z + ')'; host.style.transformOrigin = 'top left'; }
}
function renderDag(tasks) {
  const byId = {};
  tasks.forEach(t => byId[t.task_id] = t);
  const depthMemo = {};
  function depth(id, guard) {
    guard = guard || new Set();
    if (depthMemo[id] != null) return depthMemo[id];
    if (guard.has(id)) return 0;
    guard.add(id);
    const t = byId[id];
    const dv = (t && t.deps && t.deps.length) ? 1 + Math.max(...t.deps.map(d => depth(d, guard))) : 0;
    depthMemo[id] = dv;
    return dv;
  }
  const layers = {};
  tasks.forEach(t => { const L = depth(t.task_id); (layers[L] = layers[L] || []).push(t); });
  const NW = 170, NH = 56, GX = 220, GY = 86;
  const maxRows = Math.max(1, ...Object.values(layers).map(l => l.length));
  const W = (Math.max(...Object.keys(layers).map(Number), 0) + 1) * GX + 40;
  const H = maxRows * GY + 20;
  const pos = {};
  Object.entries(layers).forEach(([L, list]) => list.forEach((t, i) => { pos[t.task_id] = { x: 30 + L * GX, y: 20 + i * GY }; }));
  let svg = '<svg width="' + W + '" height="' + H + '" style="min-width:' + W + 'px">';
  const DAG_LINE = cssToken('--muted', '#6b6b6b');
  const DAG_ST = n => cssNum(n, 13);
  svg += '<defs><marker id="arw" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,0L8,4L0,8z" fill="' + DAG_LINE + '"/></marker></defs>';
  tasks.forEach(t => (t.deps || []).forEach(dp => {
    const a = pos[dp], b = pos[t.task_id];
    if (a && b) svg += '<line x1="' + (a.x + NW) + '" y1="' + (a.y + NH / 2) + '" x2="' + b.x + '" y2="' + (b.y + NH / 2) + '" stroke="' + DAG_LINE + '" stroke-width="1.5" marker-end="url(#arw)"/>';
  }));
  tasks.forEach(t => {
    const p = pos[t.task_id];
    const c = taskStColor(t.status);
    svg += '<g><rect x="' + p.x + '" y="' + p.y + '" width="' + NW + '" height="' + NH + '" rx="10" fill="' + c + '22" stroke="' + c + '" stroke-width="1.5"/>' +
      '<text x="' + (p.x + 8) + '" y="' + (p.y + 18) + '" fill="' + cssToken('--text-1') + '" font-size="' + DAG_ST('--fs-xs') + '" font-weight="bold">' + escapeHtml(t.task_id) + ' · ' + escapeHtml(t.agent_id || '') + '</text>' +
      '<text x="' + (p.x + 8) + '" y="' + (p.y + 34) + '" fill="' + cssToken('--text-2') + '" font-size="' + DAG_ST('--fs-xs') + '">' + escapeHtml((t.prompt || '').slice(0, 18)) + '</text>' +
      '<text x="' + (p.x + 8) + '" y="' + (p.y + 48) + '" fill="' + c + '" font-size="' + DAG_ST('--fs-xs') + '">' + escapeHtml(taskStText(t.status)) + (t.duration_ms != null ? ' · ' + Math.round(t.duration_ms / 100) / 10 + 's' : '') + '</text></g>';
  });
  svg += '</svg>';
  $('dagSvg').innerHTML = svg;
}

async function startRun(id) { if (!id) return; try { await api('/api/tasks/' + id + '/start', { method: 'POST' }); toast('已调度', 'ok'); runSigLast = ''; setTimeout(() => { openRun(id); loadRuns(); }, 1200); } catch (e) { toast(e.message, 'err'); } }

/* 重拆下一轮（需求②「继续执行」的另一半）：已失败/部分完成时人工推一轮。
   闸门在后端同一套 `replan_gate` —— 这里不做前置判断，只把结论如实转述，
   否则前端自己判一遍就又变成「两个入口两套口径」（2026-10-27 的教训）。 */
async function replanRun(id) {
  if (!id) return;
  if (!confirm('对 run ' + id + ' 重拆下一轮？会真的调用 LLM 并消耗 token。')) return;
  try {
    var d = await api('/api/tasks/' + id + '/replan', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"auto_run":true}' });
    var g = d.gate || {};
    if (d.created) { toast('已生成下一轮 ' + d.created, 'ok'); openRun(d.created); }
    else toast('闸门未放行：' + (g.reason || g.kind || '未知原因'), 'err');
    loadRuns(); loadTaskStats();
    loadRunCounts();   // 重拆会新增 run，芯片计数必须跟着变，否则「失败 10」成了僵数字
  } catch (e) { toast(e.message, 'err'); }
}

/* 进入协同页的**唯一入口**（boot 里只调这一个）：先拉 Agent/轮次/模型三框，再拉历史+汇总。
   顺序有依赖：模型下拉靠 Agent 清单判定域，所以 fillAgentSelect 必须先行。 */
async function enterTasksPage() {
  if (typeof cbEnterTasksPage === 'function') return cbEnterTasksPage();
  fillAgentSelect($('taskAgent'), true);
  try {
    var pool = await api('/api/tasks/pool');
    if (pool && pool.rounds) fillRoundSelect(pool.rounds);
  } catch (e) { fillRoundSelect(null); }
  fillTaskModelSelect();
  bindTaskAcc();
  bindRunPanelOutside();   // 点外部收起运行详情（焦点不被轮询抢走）
  bindRunActions();
  refreshTasks();
}
async function retryRun(id, taskId, reassign) {
  /* 2026-11-28（用户令）：重新执行要**换 agent / 换模型**（上次失败说明那组不行）。
     后端 `reassign=true` 会逐条换并回传「从谁换成谁」，这里如实转述 ——
     不写出来的话，用户无法判断"到底换没换"。 */
  if (!id) return;
  var payload = { reassign: reassign !== false };
  if (taskId) payload.task_id = taskId;
  try {
    var d = await api('/api/tasks/' + id + '/retry', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)});
    var rows = d.tasks || [];
    var changed = rows.filter(function (x) { return x.changed; });
    var msg;
    if (!rows.length) msg = '没有失败/阻塞的任务可重跑';
    else if (!changed.length) {
      var why = (rows[0] && rows[0].reason) || '无路可换';
      msg = '已重置 ' + rows.length + ' 条（未能换模型：' + why + '）';
    } else {
      var first = changed[0];
      msg = '已重置 ' + rows.length + ' 条，其中 ' + changed.length + ' 条换组：'
        + first.from_agent + (first.from_model ? '·' + String(first.from_model).split('/').pop() : '')
        + ' → ' + first.to_agent + (first.to_model ? '·' + String(first.to_model).split('/').pop() : '');
    }
    toast(msg, changed.length ? 'ok' : 'warn');
    runSigLast = '';
    setTimeout(function () { openRun(id); }, 1200);
  } catch (e) { toast(e.message, 'err'); }
}
async function delRun(id) { if (!id || !confirm('删除 run ' + id + '？')) return; try { await api('/api/tasks/' + id, { method: 'DELETE' }); currentRun = null; $('runPanel').style.display = 'none'; if (taskAccKey === 'run') setTaskAcc('hist'); refreshTasks(); } catch (e) { toast(e.message, 'err'); } }

/* ── S4 定时任务 ──────────────────────────────────── */

async function createJob() {
  const body = { name: $('jobName').value.trim(), cron: $('jobCron').value.trim(), kind: $('jobKind').value, payload: $('jobPayload').value.trim() };
  if (!$('jobName').value.trim() || !body.cron || !body.payload) return toast('名称/cron/载荷必填', 'err');
  if ($('jobAgent').value) body.agent_id = $('jobAgent').value;
  try {
    await api('/api/jobs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    toast('已创建', 'ok'); $('jobName').value = $('jobCron').value = $('jobPayload').value = '';
    loadJobs();
  } catch (e) { toast(e.message, 'err'); }
}

