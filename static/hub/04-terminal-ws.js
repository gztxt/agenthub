function termAuthOk() { termAuthWarned = false; }

/* v0.13.244：清单请求的**序号**。轮询（6s）、termNew、termResume、applyChatMode 都会
   并发发 GET /api/term/sessions；先发但晚到的那次会把**刚建好会话之后的**状态倒回
   「空清单」⇒ 芯片被抹、termSid 被当「已回收」而 detach。用户侧就是：点了「新建会话」/
   「历史会话」，终端明明连上过一下，随即又变回「还没有…的终端会话」。
   只允许最后发起的那次响应驱动状态（其余丢弃）。 */
let _termListSeq = 0;

async function termRefreshList() {
  const seq = ++_termListSeq;
  try {
    const d = await api('/api/term/sessions', { headers: termHeaders() });
    if (seq !== _termListSeq) return null;   // 已被更新的请求取代：陈旧样本不驱动任何状态
    // 只显示当前选中 agent 的会话，避免显示其他 agent 的终端
    const live = (d.sessions || []).filter(s => s.alive && s.agent_id === chatPick);
    termAuthOk();   // 拿到清单 = 口令可用，重置去重位
    const el = $('termSessList');
    if (!el) return live;
    // 空清单就什么都不画（用户 09-20：拿掉「暂无活会话」占位字）
    el.innerHTML = live.map(termChipHtml).join('');
    // 当前正看的会话在样本里不见了：**先单次复核**再判死（见下）。
    if (termSid && !live.some(s => s.id === termSid)) {
      /* v0.13.244：清单是轮询采样，刚 POST 出来的会话可能还不在这次样本里
         （实测：GET 与 POST 并发，GET 先发晚到 ⇒ 把刚连上的会话当「已回收」）。
         判死只允许两种证据：**复核一次仍不在**，或 WS 的 4404/4410 业务码。
         复核只在这一个分支发生（正常情况下一次都不多发）。 */
      let live2 = live;
      try {
        const d2 = await api('/api/term/sessions', { headers: termHeaders() });
        if (seq !== _termListSeq) return null;
        live2 = (d2.sessions || []).filter(s => s.alive && s.agent_id === chatPick);
        const el2 = $('termSessList');
        if (el2) el2.innerHTML = live2.map(termChipHtml).join('');
      } catch (e2) { return live; }   // 复核失败 ⇒ 不下结论（宁可留着，也不抹掉好画面）
      if (live2.some(s => s.id === termSid)) return live2;   // 采样偏差，恢复正常
      termDetach();
      /* v0.13.245：空态不再铺 DOM 覆盖层（用户 2026-12-03 裁定：它盖住终端界面）。
         状态栏由 termDetach→termConnecting(false) 派生为「无会话」，是唯一可见提示。 */
      if (term) term.write('\r\n\x1b[90m[当前会话已结束——点「新会话」重新开始]\x1b[0m');
    }
    return live;
  } catch (e) {
    // 改前 GET 不鉴权，走不到这条路；P1-7 之后这里是 401 的唯一出口。
    // 全吐成 null 就是「静默不可用」—— 这是用户自己能修的一种失败，必须上屏。
    termAuthWarn(e);
    return null;
  }
  // 出错回 null（= 没拿到清单），与「清单为空」分开：空清单才清屏给提示，
  // 取不到清单不能把好好一块画面抹掉
}

/* v0.13.245（2026-12-03 用户裁定）：删除「还没有 X 的终端会话 ＋ 启动新会话」DOM 覆盖层。
   它 position:absolute;inset:0;z-index:2 铺满 .term-body ⇒ 直接遮挡终端画面；而撤层走
   `el.hidden = true`，对带行内 `display:flex` 的元素无效（行内样式赢过 UA 的
   `[hidden]{display:none}`）⇒ 一旦铺上就再也不消失，只能刷新页面。用户报的正是这个组合。
   无会话的可见提示只剩状态栏「无会话」（termConnecting 按 termSid 派生）。 */

function termAutoAttach(live) {
  // 只接本实体的活会话；没有就清屏给提示（确保不残留上一实体画面）
  // live = termRefreshList() 已经拿到的清单，别再为同一件事发第二个 GET
  const got = live ? Promise.resolve(live)
    : api('/api/term/sessions', { headers: termHeaders() })
        .then(d => (d.sessions || []).filter(s => s.agent_id === chatPick && s.alive));
  got.then(mine => {
    if (mine.length) {
      const last = mine[mine.length - 1].id;
      /* 已经接在这条会话上就别拆线重连：重连 = 清屏 + 只回放 ring 尾巴，
         用户看到的「离开当前页再回来就白屏」正是这么来的。补一次重绘即可。 */
      if (termSid === last && termWs && termWs.readyState === 1) { termRepaint(); return; }
      termConnect(last, chatPick);   // 自动挂载：刻意不带 user:true，否则手机一进页面就弹键盘
      return;
    }
    // 确保 detached：切换实体时清除旧绑定，避免显示错误会话
    if (termSid && termSidAgent !== chatPick) termDetach();
    term.clear();
    const a = entityById(chatPick);
    term.write('\x1b[90m' + chatPick + ' · ' + (a?.name || chatPick) + ' 终端\x1b[0m\r\n');
    term.write('\x1b[90m提示：点「新会话」拉起 ' + (a?.name || chatPick) + ' 的原生终端\x1b[0m\r\n');
  }).catch(e => { termAuthWarn(e); });
  // 这条 .catch 不是装饰：termAutoAttach 会为拿不到清单而自己补发一次 GET，
  // 无 catch 就只剩控制台里一条没人认领的 rejection，用户侧表现为「什么都没发生」
}

/* termKill()（「销毁当前」整块按钮）已随 v0.10.1 外框统一拿掉；销毁只保留芯片上的 × = termKillOne。 */
async function termKillOne(sid) {
  // 先等服务端确认销毁（含高危审批）再摘芯片；取消/失败时保留芯片并以服务端状态重绘
  try {
    await api('/api/term/sessions/' + sid, { method: 'DELETE', headers: termHeaders() });
    const el = $('termSessList');
    const chip = el && el.querySelector('.sess-item[data-sid="' + sid + '"]');
    if (chip) chip.remove();
    toast('会话已销毁', 'ok');
    if (sid === termSid) termDetach();
    termRefreshList().then(list => termAutoAttach(list));   // 一次 GET：重绘芯片并接上剩下的会话
  } catch (e) {
    toast(e.message, e.cancelled ? 'warn' : 'err');
    termRefreshList();  // 取消/404 等异常：以服务端真实状态重绘，DOM 不骗人
  }
}


/* ── 模型选择器（动态拉取 CCR /v1/models）── */
let CHAT_MODELS = [];
let CHAT_MODEL_PREV = '';

/* ── 工作目录（CWD 选择器）── */
const DEFAULT_CWDS = ['/fs/1000/ftp/技术文档', '/home/gztxt', '/fs/1000/ftp/技术文档/agenthub', '/vol1/1000/技术文档', '/tmp'];

/* ── 会话管理 ── */
let CHAT_SESSIONS = [];
/* ── 记忆中心 ─────────────────────────────────────── */

/* ── v0.13.28 源标识与逐路徽标（记忆页/kb 页共用渲染器）────────────────
 * SRC_ABBR：源名缩写（结果卡 tag 位宽恒定，不因长源名换行）。
 * srcTag()：三变体 .tag.src-doc/.src-session/.src-index（明度区分，不彩虹——
 *   v0.9 设计系统「色相只出现在语义上」的约束；裸拼 `tag turbovec` 无 CSS 定义
 *   静默灰底的根因修复）。kb 路名短别名也入表（tdai/workspace/archived）。 */
const SRC_ABBR = {
  magpie_memory: 'MG', claude_mem: 'CM', claude_projects: 'CP', pi_sessions: 'PI', codex_sessions: 'CX',
  codebuddy_sessions: 'CB',
  grok_memory: 'GK', hermes_memory: 'HM', workbuddy_memory: 'WB',
  workspace_files: 'WS', archived_sessions: 'AR', amr_memory: 'AM',
  experiences: 'EX', unified_archive: 'UA',
  turbovec: 'TV', xerj: 'XJ', tdai_l1: 'TD', tdai: 'TD', local: 'L1'
};
/* fedBadges：逐路健康徽标行（绿=ok 有命中 / 黄=ok 零命中 / 红=挂了点名+错误 tooltip）。
 * 记忆页与 kb 页两处同构消费——从 memFedSearch 内联抽出（DRY，两页口径归一）。 */

/* ── 联邦检索（v0.13.27 E 缺口）：6 路 RRF，逐路 backends 徽标（四态口径
 *   与资产面板一致：ok/空/降级/端点挂，不把「挂了」渲染成「没有」）。
 *   按需触发，进页不自动跑。 ─────────────────────────────────────────── */

/* T-21（2026-12-13）：语义面徽标。回包自报 semantic_state，前端只负责显示，
 * 绝不自己从「结果非空」反推语义可用 —— 那正是 CONTRACTS.md:26 禁的假绿口径。 */


/* v0.13.28 批3：检索回退。用户痛点「搜索完成后无法回退到记忆主界面」——
 * 检索结果覆写结果区后没有清空出口，只能刷新页面。设计三条：
 * ① QueryBar（当前检索 q · N 条 · 清空↺）由检索成功尾部渲染，失败态也挂（可撤销失败展示）；
 * ② Clear 还原初始文案+清 hint/badges/输入框——结果区回到「输入关键词开始检索」；
 * ③ **不碰 CENTER_HEALTH**：侧栏健康点是三中心体检态（上次加载成败的记录），
 *   与「用户清空本次检索结果」语义无关，清空不许把 ok 洗成未知。 */

/* ── 本机旧层（L1/L2/L3）· 2026-10-25 由「设置 · 记忆存储」并回本页 ─────────
 * 三条与本页其它块的关系，改代码前先读：
 * ① **在役记忆 ≠ 本机旧层**：上面 vitals / 联邦检索读的是 TDAI + 各 agent 源，
 *    这里是 hub 自有 SQLite 的档案层。两者互不同步，谁也不许把对方的数字当自己。
 * ② **CENTER_HEALTH 只归 memVitals 写**：旧版 loadMemories 成功就写 'ok'、失败写
 *    'err'，于是展开/收起这个折叠块会把侧栏「记忆中心」健康点从探针结论洗成
 *    「上一次列表查询是否成功」—— 体检态与操作态混成一个信号。已删除。
 * ③ **展开才加载**：判据「进页 1 个请求、首屏 0 按钮」不变（P1 / PT-20261018-08）。
 */
let MX_L1_ROWS = [];        // 最近一次列表回包（编辑/取消只重渲染，不重发查询）
let MX_L1_TOTAL = null;     // 全库条数（与 count 区分：count 受 limit 截断）
let MX_L1_LIMIT = 50;
let MX_EDIT_ID = 0;         // 正在编辑的 L1 id（0 = 无）
const MX_CAT_LABEL = { fact: 'fact · 事实', decision: 'decision · 决策',
                       constraint: 'constraint · 约束', preference: 'preference · 偏好' };


/* Task4 搜索防抖 300ms：Enter 仍可用，输入停 300ms 后查（中文组合键期间 input 也会触发，
   300ms 窗口内连续输入只查最后一次） */
let memQTimer = null;


/* ═══ 记忆中心 P1（PT-20261018-08）：只读 /api/memory/vitals ═══════════════
 * 判据（方案 §4）：进页 1 个请求、首屏 0 个 <button>、计数与投影分组逐源一致。
 * 页面**不做现场探测**：探测由 agenthub-memvitals.timer 每 10 分钟跑一次并落盘，
 * 这里只读文件。旧版进页现场探测 1.9s，且 `memLoaded` 闸让整个会话只加载一次，
 * 绿点会静默变旧 —— 现在每次进页都重读（4ms），`as_of` 明说是哪一刻的状态。
 *
 * ⚠ verdict=unknown 有两种含义，必须分开渲染：
 *   · 文件不存在 ⇒ timer 从没跑过（不是「一切正常」）；
 *   · 文件太旧   ⇒ stale=true，前端不得把它画成现在。
 */
const MX_FAST_SOURCES = 'local,tdai,claude_mem,workbuddy_memory,claude_projects';
const MV_VERDICT = { ok: '可用', warn: '降级', error: '异常', unknown: '未知' };



/* ── 统一归档看板（v0.13.161，PT-20261025-11）─────────────────────────────
 * 三块前端与三个端点一一对应，都是**状态优先**：矩阵渲染真实计数、不猜；
 * 提交有进行中态与失败上屏；列表口径与 L1 对齐（total/truncated 分开）。
 * ① memMatrixLoad  → GET  /api/memory/archive/matrix（实时 COUNT）
 * ② memManualSubmit → POST /api/memory/archive（agent='manual', kind='manual'）
 * ③ memArchList    → GET  /api/memory/archive?agent&category（抽屉里的浏览）      */

let MX_MATRIX_AGENTS = [];   // 矩阵回包（归档抽屉的提交方下拉从这里取，不再另拉一次）






/* 工具区展开才拉注入包 ⇒ 首屏请求数保持 1（判据①）。
   本机旧层的 L1/L2/L3 在下方独立折叠块里，这里只管在役记忆的注入包；
   两个块各自展开各自加载，互不当对方的副作用。 */


/* C：陈旧标识 —— 只报实测到的量，绝不写「已更新」这类无据结论
 * 条数用 **total（全库）** 而不是当前列表条数：带筛选时列表是子集，
 * 拿子集冒充全库会让"L1 共 2 条"这种假结论出现在页面上（旧版就是这么写的）。 */
const MX_STALE_BEFORE = '2026-09-07';
/* 注入预览：旧版写的是 `$('ctxPanel').style.display`，而 ctxPanel 早在 v0.13.40
   改版时就不存在了 ⇒ 点「注入预览」必抛 TypeError（按钮看起来是死的）。
   现在复用「工具与维护」里真正的注入包面板：先把它展开，再把按当前 L1 过滤词
   预检的结果写进 #ctxBody。`dataset.loaded` 先置 1 是为了让 toggle 回调不要
   再发一次无查询词的请求覆盖这次结果（两者会互相盖）。 */


/* ── 技能中心（v0.13.26 批4）────────────────────────── */

let SKILLS = [], SKILL_ROUTES = [], SKILL_STATUS = null, SKILL_ZOMBIES = {}, SKILL_ZOMBYE_ONLY = false;
/* v0.13.128（PT-20261019-03）：total 是**过滤后**的全量条数，SKILLS 是本次拿回的那一页。
 * 两者分开存——只存 SKILLS.length 的话，截断时统计条会把「显示到的」当成「本机有的」，
 * 正是这个 bug 最初骗过探针的方式。 */
let SKILL_TOTAL = 0, SKILL_TRUNCATED = false;
/* v0.13.127 P1（PT-20261019-01 Grill 裁定 5）三份新状态：
 * SKILL_VIEW      当前视图（'catalog' | 'invocations'）——**只存变量不写盘**：
 *                 分档偏好五条之②「加载不写盘」；视图开关不是设备分档，无需记忆。
 * SKILL_DOC       抽屉里正在看的技能（name/route），试调用/复制片段/安装都取它。
 * SKILL_INV       调用流水原始数据（固定近 7 天），只服务目录徽标与统计条；
 *                 与下方 SKILL_INV_VIEW（当前面板窗口）分开，禁止互相覆盖。
 *                 by_skill 映射给目录行徽标与统计条用（页面不存第二个真相）。 */
let SKILL_VIEW = 'catalog', SKILL_DOC = { name: '', route: '' };
/* 调用记录视图的数据与「近 7 天徽标」的数据分开存：
 * 用户把窗口切到 30/90 天时，若复用 SKILL_INV，统计条会在下一次重渲染时
 * 把 30 天数字冒充「近 7 天」（页面上第二个真相）。SKILL_INV 只服务徽标/统计条，
 * SKILL_INV_VIEW 只服务当前调用记录面板。 */
let SKILL_INV_VIEW = null;
let SKILL_INV = null, SKILL_INV_BY_SKILL = {}, SKILL_INV_LOADED = false;
/* 商店视图：targets 来自后端 `_targets()`（只含可写发现点），页面不自己拼路径。 */
let STORE_STATE = { items: [], q: '', busy: false, targets: null, error: '' };
/* 权重榜视图（PT-20261020-01 的展示面）：只读投影，**不在前端重算 score**。
 * 公式在服务端 skill_weights，页面照抄一份必然漂移——那时「同一技能两个分数」
 * 就成了第二个真相。`caller` 过滤也必须打服务端：它是「先过滤再算分」，
 * 前端后过滤会把别人的曝光留在分母里。 */
let SKILL_USAGE = null, SKILL_USAGE_LOADED = false, SKILL_USAGE_BUSY = false;
/* L1 目录抽屉的数据（GET /api/skill/catalog）。只在打开抽屉时拉，首屏零请求。 */
let SKILL_CATALOG = null;

/* ── 参考情报（PT-20261021-04）──────────────────────────────────────────────
 * 异步任务：POST /api/ref/scout 立即回 job_id；检索完先落「词法卡」，重排完成再原地
 * 升级。所以这里**不阻塞**界面等重排——轮询到 job 有 card 就先渲染，stage=rerank 时
 * 提示「词法版已可用」。
 * 只渲染后端字段：三轴分、判定、许可证、as_of 全部来自 /api/ref/cards，页面不重算。
 * 产物只在 hub 库（不写到项目目录），避免前端决定写哪。
 */
let REF_CARDS = [], REF_LOADED = false, REF_POLL = null, REF_CARD_ID = '', REF_SOURCES = [];

/* Task5 目录搜索防抖 300ms（中文组合键期间只在停顿后查一次） */
let skillQTimer = null;
/* ── 知识库中心（v0.13.26 批4）──────────────────── */

/* Task6 检索防抖 300ms：输入停顿后查；切换检索路不重查（只在 Enter/按钮时生效） */
let kbQTimer = null;

/* 文档树浏览：sub=根名单层下钻（后端 kb.py 白名单校验，只支持一层——
 * 根内子目录如实渲染为不可点+hint，不扩后端）。面包屑 KB_SUB 记当前层。
 * var 防外层引用时的 TDZ 静态序风险（test_tdz_order 钉着）。 */
var KB_SUB = '';
var kbPathBound = false;

let currentRun = null;
let currentRunGoal = '';        // v0.13.171：口令桥要用 run 的总目标
let currentRunTasks = {};       // task_id → task（含 prompt），供复制时取正文
let runsOffset = 0;             // 历史分页游标（0 = 首屏/重新筛选）
let runsTotal = 0;
let runsSigLast = '';           // 首屏签名：数据没变就不重建 #runsBody（防焦点被轮询冲掉）
let runSigLast = '';            // 运行详情签名：数据没变就不重建详情（防焦点被 6s 轮询冲掉）
let taskRoundChoices = [1, 2, 3, 5];   // 后端 /api/tasks/pool 下发前的兜底（仅首屏一次）

function taskFmtDur(ms) {
  if (ms == null) return '-';
  var n = Number(ms);
  if (!isFinite(n) || n <= 0) return '-';
  return n < 1000 ? n + 'ms' : (Math.round(n / 100) / 10) + 's';
}
let handoffBound = false;
var runOpenSet = Object.create(null);
var statsOpenSet = Object.create(null);
var runSubsCache = Object.create(null);
var runSubsInFlight = Object.create(null);
var runSumCache = Object.create(null);
var runProcCache = Object.create(null);
var taskAccKey = 'hist';
var taskAccBound = false;
var runPanelOutsideBound = false;
var runPanelPrevAcc = '';
var runSumInFlight = Object.create(null);

var runActBound = false;
var runStateFilter = '';
var runChipsBound = false;

var RUN_ST_PILL = { running: 'info', pending: 'muted', waiting: 'muted', awaiting_accept: 'muted',
                    success: 'ok', failed: 'bad', partial: 'warn' };
var RUN_ST_TEXT = { running: '执行中', pending: '待执行', waiting: '等待输入', awaiting_accept: '待接受',
                    success: '成功', failed: '失败', partial: '部分' };

var TASK_ST_PILL = { success: 'ok', failed: 'bad', blocked: 'warn', cancelled: 'muted',
                     pending: 'muted', waiting_input: 'warn', waiting_approval: 'warn',
                     submitted: 'info', verifying: 'info', running: 'info', paused: 'muted' };
var TASK_ST_TEXT = { blocked: '阻塞', cancelled: '跳过', waiting_input: '等待输入',
                     waiting_approval: '等待审批', submitted: '已提交', verifying: '验证中',
                     pending: '待执行', running: '执行中', success: '成功', failed: '失败',
                     paused: '已暂停' };
var RUN_STOP_TEXT = {
  complete: '已完工（全部达标）',
  complete_by_model: '已完工（Leader 判定无缺口）',
  max_rounds: '到轮次上限，转人工',
  same_failure: '连续两轮同一批失败，原地打转，转人工',
  budget: '预算耗尽',
  unfinished: '仍有未收敛任务'
};
const TASK_TONE_HEX = {
  ok:    cssToken('--ok', '#2f7a4f'),
  bad:   cssToken('--danger', '#a3342c'),
  warn:  cssToken('--warn', '#8a5a00'),
  info:  cssToken('--busy', '#2c5f8a'),
  muted: cssToken('--muted', '#6b6b6b')
};
