/* Agent Hub v0.3.0 教室视图 — 复刻 Agent_Manager(Dashboard/Manager/Memory/Ports) 交互语义
   v0.10 chat: 动态模型选择器 + 工作目录 + 会话管理（服务 claude/jcode）*/
/* ── 断点唯一真源（不变量 3）─────────────────────────────────────
   全站只允许这一处 `matchMedia('(max-width: 767px)')`。放在 01 是因为 05 的顶层
   语句也要读它，而 `window.isNarrow` 要等 initSidebar 跑起来才被赋值。 */
const HUB_NARROW_MQ = window.matchMedia('(max-width: 767px)');
const hubNarrow = () => HUB_NARROW_MQ.matches;

/* 空闲多久算「在忙」（原在 12-activity.js）：会话活着但没动静超过 2 分钟 ⇒
   只亮常点不闪。取 2 分钟照终端心跳（TERM_HB）量级定，人 thinking 一轮通常 <2min。
   ⚠ 必须留在 01：侧栏行渲染（05 的 navItemHtml→activityDotHtml）会被顶层的
   initSidebar()/loadAgents()/go() 同步调到，声明晚于这些语句就是 TDZ（09-23 事故同型）。 */
const ACTIVITY_BUSY_S = 120;

/* ── 行内 markdown（仅白名单两件套，2026-10-04）─────────────────────────────
 * 技能描述取自 `SKILL.md` 的 frontmatter，那些文件里本来就写着 markdown
 * （如 `**仅当任务落在 wigolo / obscura 覆盖不到的平台时使用**`），
 * 而本仓一律按纯文本渲染 ⇒ 星号原样显示，看着像乱码。
 *
 * 【安全口径：只渲染「行内」且只认两个标记】
 * 支持：`**粗体**`、`` `行内代码` ``。
 * **不支持**：链接 `[x](url)`、图片、标题、列表、表格、原始 HTML。
 * 理由不是「不想要」，是**不能要**：
 *   · 描述来自 **20+ 个发现点**，其中包含第三方仓（mattpocock-skills / hallmark /
 *     Agent-Reach / crawl4ai）—— 它们是**外部内容**，不是本仓自己写的文案；
 *   · hub 的 origin 里有**终端**（能起 pty）。一个能写进 SKILL.md frontmatter 的
 *     恶意描述，一旦渲染成 `<img onerror=…>` 或 `<a href="javascript:…">`，
 *     就是**存储型 XSS** 且能直接摸到终端。所以「渲染 markdown」这件事本身
 *     必须按**处理不可信输入**来做，不是按「显示 nicer 一点」来做。
 *
 * 【为什么先转义再替换，顺序不可颠倒】
 * 先 `escapeHtml` ⇒ 串里不再有裸 `< > & "`，此后再插入的 `<strong>` / `<code>`
 * 是**唯一**由我们放进去的标签。若反序（先按 markdown 切、再转义），
 * 切出来的「标签」会被自己的转义吃掉，且永远想不起该放行哪些。
 *
 * 【为什么不做斜体】`_italic_`（或 `*i*`）会把 `snake_case_name`、`a * b` 这类
 * **标识符与通配符**吃成斜体 —— 技能描述里路径和变量名很常见，是实打实的误伤。
 * 真要用斜体得先定词边界规则，那是另一个决定。本轮只做两个误伤面为零的标记。
 */
const MD_CODE_PH = '\u0001';   // 行内代码的占位符；输入里的同字符会被先剥掉
function mdInline(s) {
  // 占位符冲突防护：输入里若本来就含 \u0001，先剥掉，否则下面的还原正则会错位。
  let t = escapeHtml(String(s == null ? '' : s)).replace(/\u0001/g, '');
  const codes = [];
  // 行内代码**先**摘出来占位：否则 `**` 落在代码里也会被当成粗体切开。
  t = t.replace(/`([^`\n]+)`/g, function (_m, c) {
    codes.push(c); return MD_CODE_PH + (codes.length - 1) + MD_CODE_PH;
  });
  t = t.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  t = t.replace(new RegExp(MD_CODE_PH + '(\\d+)' + MD_CODE_PH, 'g'),
                function (_m, i) { return '<code>' + codes[+i] + '</code>'; });
  return t;
}

/* ── 模糊搜索（全站共用，2026-10-03）────────────────────────────────────
 * 放在 01 而不是 04-terminal-ws：本函数被 04/05/09/10 **五个分片**用
 *（技能中心、agents 命令面板、侧栏搜索、端口表、本地项目、GitHub 项目），
 * 挂在 terminal/WS 那一片会让下一个找它的人以为「只有终端用」。
 * 同 01 已有的两处跨片工具（断点唯一真源、localStorage 守卫）一个理由。

 * 【为什么加】搜索框原本一律是纯 `includes()` 子串匹配，于是**一个字符的手误即零命中**：
 * 真名 `crawl4ai`（crawl4ai/skill/crawl4ai/SKILL.md 的 frontmatter）搜 `crawl1ai`
 * （数字 1）得 0 条——而这条技能明明在盘上、已被扫进清单。
 *
 * 【为什么不引库】与后端 `skill_relevance.py` 同一判断：几百条语料、纯前端，
 * 引 rank_bm25/jieba 是拿维护成本换零收益。要的只是「容忍手误 + 可排序」。

 * 【口径：先精确后模糊，且不静默】
 *   · 精确子串命中 → 恒 1000 分，**压倒一切**近似 ⇒ 精确结果不会被近似挤下去；
 *   · 否则算编辑距离，容忍度随长度给（≤4 字不容忍，≥5 字容忍 1，≥8 字容忍 2）。
 *     短词不容忍：`cc` 容忍 1 会把 `crawler` 之类召回一片。
 *   · 字段权重由调用方给（name 高于 desc / path），分高者胜。
 * 返回 0 = 不匹配。调用方拿 <1000 的分当「近似命中」并据此打 `≈近似` 徽标——
 * 面板必须能回答「为什么这条出现在这里」，只给一个排序就答不上
 * （同 `skill_relevance.py` 的 `matched` 可解释性纪律）。
 */

/* Levenshtein 编辑距离，带上限早退（超限即返回 limit+1，不做完整 DP）。
 * 纯 JS、O(len*m)；本规模下开销可忽略。 */
function _levenshtein(a, b, limit) {
  if (a === b) return 0;
  if (Math.abs(a.length - b.length) > limit) return limit + 1;
  const prev = new Array(b.length + 1);
  const cur = new Array(b.length + 1);
  for (let j = 0; j <= b.length; j++) prev[j] = j;
  for (let i = 1; i <= a.length; i++) {
    cur[0] = i;
    let best = cur[0];
    for (let j = 1; j <= b.length; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      cur[j] = Math.min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost);
      if (cur[j] < best) best = cur[j];
    }
    if (best > limit) return limit + 1;          // 行内已超限 ⇒ 整体必然超限
    for (let j = 0; j <= b.length; j++) prev[j] = cur[j];
  }
  return prev[b.length];
}

/* 查询长度 → 容忍的编辑距离。短词不容忍。 */
function _fuzzyTolerance(q) {
  if (q.length >= 8) return 2;
  if (q.length >= 5) return 1;
  return 0;
}

/* 对**一个字段**打分：0 = 不匹配，>0 = 匹配（越大越靠前）。 */
function _fuzzyFieldScore(fieldText, q, tol) {
  if (!fieldText) return 0;
  let best = 0;
  // 按分隔符切段：连字符/点分名与长描述整串各参与一次，避免大段文本拖慢 DP。
  const parts = fieldText.split(/[\s,，、:：()（）\-_/.]+/).filter(Boolean);
  for (const p of parts) {
    if (Math.abs(p.length - q.length) > tol) continue;
    const d = _levenshtein(q, p, tol);
    if (d <= tol) best = Math.max(best, (tol + 1 - d) * 10);
  }
  const d2 = _levenshtein(q, fieldText, tol);
  if (d2 <= tol) best = Math.max(best, (tol + 1 - d2) * 10);
  return best;
}

/* 全站搜索统一入口。`pairs` = [[文本, 权重], …]（权重大的字段说了算）。
 * 空查询 ⇒ 返回 1（全匹配），保持旧行为：空搜索本就该显示全部。 */
function fuzzyMatch(pairs, qRaw) {
  const q = String(qRaw || '').trim().toLowerCase();
  if (!q) return 1;
  const tol = _fuzzyTolerance(q);
  let best = 0;
  for (const [text, weight] of pairs) {
    const t = String(text || '').toLowerCase();
    if (!t) continue;
    if (t.includes(q)) return 1000;             // 精确子串压倒一切近似
    if (!tol) continue;
    const s = _fuzzyFieldScore(t, q, tol);
    if (s > 0) best = Math.max(best, s * (weight || 1));
  }
  return best;
}

'use strict';

/* ── localStorage 守卫（v0.13.13，2026-09-24）──────────────────────────────────
   为什么要这一层：全站原有 45 处**裸**读写 localStorage，任何一处抛异常都会打断启动链。
   本项已有过两次“顶层语句抛异常 ⇒ 整段 hub.js 当场死亡 ⇒ 端侧看起来随机坏”的事故
   （09-23 TDZ、09-23 响应体被截断）。会抛的三种真实场景：
     ① 隐私模式 / WebView 禁 DOM Storage —— 连取 window.localStorage 本身都抛；
     ② 配额满（QuotaExceededError / NS_ERROR_DOM_QUOTA_REACHED）—— setItem 抛；
     ③ 跨源 iframe 被策略拦下 —— 读写都抛。
   口径：**只加兜底，不改语义**。取不到给 fallback（默认 null，与浏览器原生「键不存在」
   返回值一致）；写失败返回 false，**不假装写进去了**；异常一律计数 + 留最后一条摘要，
   经 window.__lsDiag 上 ?diag=1 面板 ⇒ 端侧能自证“是不是存储被禁了”。
   位置必须在 01 最前面：02/05/06 都有顶层语句直接读存储（let chatPick = …  /
   const navOpenStored = …  /  go(lsGet('hub.page'))），顺序由 tests/test_ls_guard.py 钉住。
   两个计数助手自带初始化：这层存在的理由就是「不许抛」，它自己更不能抛。 */
window.__lsDiag = { fails: 0, ok: 0, lastErr: '' };
function lsDiagStore() {
  return window.__lsDiag || (window.__lsDiag = { fails: 0, ok: 0, lastErr: '' });
}
function lsDiagHit() { lsDiagStore().ok++; }
function lsDiagFail(op, key, e) {
  const d = lsDiagStore();
  d.fails++;
  d.lastErr = op + ' ' + key + ': ' + String((e && (e.name || e.message)) || e).slice(0, 90);
}
function lsGet(key, fallback) {
  try {
    const v = window.localStorage.getItem(key);
    lsDiagHit();
    return v === null ? (fallback === undefined ? null : fallback) : v;
  } catch (e) {
    lsDiagFail('get', key, e);
    return fallback === undefined ? null : fallback;
  }
}
function lsSet(key, value) {
  try {
    window.localStorage.setItem(key, value);
    lsDiagHit();
    return true;
  } catch (e) {
    lsDiagFail('set', key, e);
    return false;      // ★调用方可以选择察觉；写失败不静默假装成功
  }
}
function lsRemove(key) {
  try {
    window.localStorage.removeItem(key);
    lsDiagHit();
    return true;
  } catch (e) {
    lsDiagFail('rm', key, e);
    return false;
  }
}

/* ── v0.7.3 统一图标：全站图形唯一出口 ──────────────────────────────
   sprite 定义在 index.html（24 网格 / stroke=currentColor / 粗细由 CSS 统一）。
   尺寸只允许 xs|sm(默认)|md|lg|xl 五档，任何地方都不要再给图标写 font-size。
   例：ico('server') / ico('plus','xs') / ico('chevron-down',null,'caret') */
function ico(name, size, cls) {
  return '<svg class="i' + (size ? ' ' + size : '') + (cls ? ' ' + cls : '') +
         '" aria-hidden="true"><use href="#i-' + name + '"/></svg>';
}


const $ = id => document.getElementById(id);

/* ── v0.8.0 CSS token 读取：JS 侧不再写死任何颜色 / 字号 ─────────────
   改配色只需动 index.html 的 :root，JS 自动跟随。
   注意：只能读「具体值」的 token。getPropertyValue 返回的是未解析的原始声明，
   读 var() 包装的别名会拿到字符串 "var(--ok)" 而不是颜色。 */
function cssToken(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}
function cssNum(name, fallback) {
  const v = parseFloat(cssToken(name, ''));
  return Number.isFinite(v) ? v : fallback;
}

let AGENTS = [], PORTS = [], portsLoaded = false, skillsLoaded = false, kbLoaded = false;
/* v0.13.30 本机项目页懒加载标志：声明在 01（拼接序最先）而赋值/读取在 09 分片。
   ⚠ 声明只允许存在于 01 这一处。历史错误（v0.13.32~v0.13.103）：09/10 分片顶层又各
   写了一份 `var lpLoaded = false`，并在注释里断言「同名 var 是刻意冗余、赋值不
   会覆盖」——**该断言是错的**：`var` 的初始化语句在 09/10 顶层执行，晚于 06 顶层
   的 go(lsGet('hub.page'))，会把 go() 刚置上的 true **重置回 false** ⇒ ① 每次
   导航回本机项目都重跑一次多根 git 扫描；② 掩盖了「落地页=本机项目时 agent
   下拉恒空」的竞速故障（再点一次菜单意外自愈）。声明重复由
   tests/test_localprojects.py::test_loaded_flags_declared_once 钉死。 */
var lpLoaded = false;
/* v0.13.31 GitHub 页同型：声明同样只在 01 一处（理由见上）。 */
var ghLoaded = false;
/* v0.13.43 设置页懒加载标志：go() 在 06 分片顶层就会跑（可能早于 01 里
   其它初始化），故同样用 var 提升规避 TDZ —— 与 lpLoaded / ghLoaded 同一条
   纪律；真值在 go() 里首次进页时才置。2026-11-17 模型页删除后去掉 setModelPageLoaded。 */
var setGithubPageLoaded = false;
var setLogsPageLoaded = false;   // v0.13.46：日志页（进页才拉，日志量级大不能每次导航都拉）
/* 2026-10-25：setMemPageLoaded 随「设置 · 记忆存储」页一并删除（并入记忆中心折叠块）。 */
var resLoaded = false;           // v0.13.52：资源监控页懒加载标志（同 lpLoaded/ghLoaded 纪律）
/* v0.13.32 TDZ 补丁（真事故驱动的修复）：06 顶层 go(lsGet('hub.page')) 在
   09/10 分片顶层初始化**之前**就能调到 loadLocalProjects()/loadGithubRepos()
   （函数声明提升），而 LP/GH/lpStars… 的 `var X = …` 初始化还没跑 ⇒ 函数里
   读 LP.length 直接 TypeError ⇒ promise reject ⇒ 列表永远停在「加载中…」。
   修法与 lpLoaded 同型：状态声明+初始化前置到 01（拼接序最先）。注意这里的前置
   是**必须**的（09/10 顶层赋值晚于 06 的 go()），且不允许在 09/10 再留第二份声明
   —— 第二份声明不会「无害冗余」，它会把 go() 置上的懒加载标志重置回 false。 */
var LP = [], GH = [];
var lpStars = new Set(), lpHiddenSet = new Set();
var ghStars = new Set(), ghHiddenSet = new Set();

/* ── 基础 ─────────────────────────────────────────── */

/* 2026-11-07 C 档：全站单一认证面。写端点由 write_gate 的登录闸门保护，
   身份只认登录会话 Cookie / HTTP Basic，不再索取任何共享 token。 */
const WRITE_METHODS = { POST: 1, PUT: 1, PATCH: 1, DELETE: 1 };
/* 2026-11-07 修复：29c0e08 重写 api() 时把这一行函数定义一起删掉了，
   但 api() 里三处仍在调用 ⇒ 每次请求都抛
   `ReferenceError: isWriteMethod is not defined`，登录后所有数据拉取全被
   这个异常吃掉，页面只剩骨架（用户报「登录后不正常 / 刷新就白屏」）。
   判据：01-core-boot.js 里 `isWriteMethod(` 的出现次数必须同时有定义。 */
function isWriteMethod(m) { return !!WRITE_METHODS[String(m || 'GET').toUpperCase()]; }
/* 2026-11-07 登录收集器（与 03 分片 openLoginModal 配套）：
   401 时弹账号密码框，成功 ⇒ true；取消/超时 ⇒ false。不再读写任何 token。 */
async function _promptLoginAsync() {
  if (typeof openLoginModal !== 'function') return false;   // 03 分片未加载兜底
  /* 与 maybeAutoLoginPrompt 共用同一个「已弹过」标记：用户在这里点了取消，
     600ms 后的首访自动弹窗就不该再糊他一次。 */
  try { sessionStorage.setItem('hub.login.prompted', '1'); } catch (e) {}
  const race = await Promise.race([
    openLoginModal({ auto: true }).catch(() => false),
    new Promise(res => setTimeout(() => res(false), 90000))
  ]);
  return !!race;
}

/* 2026-11-07 用户授权：启动时问后端 whoami，按 user_perms 隐藏无权限菜单项。
   兼容旧令牌 / 回环匿名 ⇒ user_perms=null（全模块，零行为变化）。 */
let AUTH_PERMS = null;   // null=全模块；set=可见模块；'loading'=还没问完
let AUTH_USER = null;    // 2026-11-07：whoami 返回的登录名（Cookie 会话）；null=未登录
async function loadAuthPerms() {
  try {
    const data = await api('/api/users/whoami');
    AUTH_PERMS = (data && data.user_perms) ? new Set(data.user_perms) : null;
    AUTH_USER = (data && data.username) || null;
    if (AUTH_USER) lsSet('hub.login.user', AUTH_USER);
  } catch (e) { AUTH_PERMS = null; }   // 拿不到 = 不隐藏（fail-open，同旧行为）
  applyAuthToNav();
  renderAuthBox();
  maybeAutoLoginPrompt();
}
function _permOk(mod) { return AUTH_PERMS === null || AUTH_PERMS.has(mod); }
/* 把权限套到顶栏 4 项 + 手风琴 4 组。无权限的节点不渲染（不是灰显——用户例子要的就是“不显示”）。 */
function applyAuthToNav() {
  /* 顶栏 4 项（HTML 直写，data-sys 即模块 id） */
  const top = { classroom: 'btnNavHome', localprojects: 'btnNavProjects', github: 'btnNavGithub', resources: 'btnNavResources' };
  Object.entries(top).forEach(([mod, id]) => {
    const el = $(id); if (el) el.style.display = _permOk(mod) ? '' : 'none';
  });
  /* 手风琴组：renderNav 已渲染时直接隐藏对应行；未渲染则交给 renderNav 下次刷新 */
  if (typeof renderNav === 'function') renderNav();
}
/* 2026-11-07：hub.js 改为登录闸门通过后**动态注入**，那时 DOMContentLoaded 早已触发 ⇒
   只挂事件会永远等不到，顶栏不会出现身份/退出，权限也套不上。按 readyState 分流。 */
if (typeof window !== 'undefined') {
  if (document.readyState === 'loading') window.addEventListener('DOMContentLoaded', () => { loadAuthPerms(); });
  else loadAuthPerms();
}

/* 2026-11-07 登录入口：顶栏常显，不依赖 401 触发。
   之前只有读/写 401 才会弹 openLoginModal，而 LAN 访问走「兼容旧令牌」分支返回 200
   ⇒ 永远不弹窗，用户看到的就是「只显示需要你处理、没有登录框」。
   现在：无 token 常显「登录」；有 token 显示身份 + 退出。
   非回环首次访问自动弹一次（sessionStorage 去重，避免每次刷新糊脸）。 */
function _isLocalHost() {
  const h = (location.hostname || '');
  return h === '127.0.0.1' || h === 'localhost' || h === '::1' || h === '[::1]';
}
function renderAuthBox() {
  const box = $('authBox');
  if (!box) return;
  const user = String(AUTH_USER || lsGet('hub.login.user') || '').trim();
  if (user) {
    /* 2026-11-08 用户要求：「右上角显示当前用户，点击可以注销」。
       身份本身即注销入口（不再依赖旁边的小按钮）；title 写明动作。 */
    box.innerHTML = '<button class="who" type="button" data-authact="logout" title="当前用户：'
      + escapeHtml(user) + ' · 点击退出登录">' + escapeHtml(user) + '<span class="who-sep">·</span>'
      + '<span class="who-out">退出</span></button>';
  } else {
    box.innerHTML = '<button class="btn xs pri" type="button" data-authact="login">登录</button>';
  }
  if (!box.dataset.bound) {
    box.dataset.bound = '1';
    box.addEventListener('click', (e) => {
      const b = e.target.closest('[data-authact]');
      if (!b) return;
      if (b.dataset.authact === 'login') {
        if (typeof openLoginModal === 'function') openLoginModal();
      } else if (b.dataset.authact === 'logout') {
        /* 2026-11-07：退出必须真的吊销服务端会话（HttpOnly Cookie 前端删不掉），
           再 reload 回登录闸门。 */
        fetch('/api/users/logout', { method: 'POST', credentials: 'same-origin' })
          .catch(() => {})
          .then(() => { lsRemove('hub.login.user'); location.reload(); });
      }
    });
  }
}
function maybeAutoLoginPrompt() {
  if (_isLocalHost()) return;
  if (AUTH_USER) return;   // 已有 Cookie 会话
  try {
    if (sessionStorage.getItem('hub.login.prompted')) return;
    sessionStorage.setItem('hub.login.prompted', '1');
  } catch (e) { /* 隐私模式：退化为显示按钮即可 */ }
  setTimeout(() => { if (typeof openLoginModal === 'function') openLoginModal({ auto: true }); }, 600);
}
function _apiErr(r, data) {
  const d = data && data.detail;
  const msg = (d && (d.error || (Array.isArray(d) ? d.map(x => x.msg).join(';') : d))) || ('HTTP ' + r.status);
  const err = new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
  err.http = r.status; err.payload = data;
  return err;
}
async function _apiParse(r) {
  const text = await r.text();
  try { return JSON.parse(text); } catch (e) { return { raw: text }; }
}
/* T1-03：高危写操作被审批闸门拦下时后端回 202 requires_approval。
   弹预览确认 → 批准换一次性票据 → 带 x-hub-approval 重放原请求；
   取消则登记拒绝并抛出 cancelled 错误，调用方不会误报成功。 */
async function _apiApproval(path, o, data) {
  const ap = data.approval || {}, pv = ap.preview || {};
  const info = [
    (pv.method || ap.method || o.method || '') + ' ' + (pv.path || ap.path || path) + (pv.query ? '?' + pv.query : ''),
    '原因：' + (ap.reason || data.detail || '高危操作')
  ];
  if (data.why) info.push('说明：' + data.why);
  if (pv.body_chars) {
    info.push('请求体 ' + pv.body_chars + ' 字符' + (pv.truncated ? '（仅预览片段）' : ''));
    if (pv.body_snippet) info.push(String(pv.body_snippet).slice(0, 500));
  }
  if (pv.redactions) info.push('已脱敏 ' + pv.redactions + ' 处');
  info.push('批准并立即执行？');
  const aid = ap.id;
  if (!aid) throw _apiErr({ status: 202 }, data);
  if (!confirm(info.join('\n'))) {
    try {
      await fetch('/api/approvals/' + encodeURIComponent(aid) + '/deny', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reason: '用户取消' })
      });
    } catch (e0) { /* 拒绝登记失败不阻断取消 */ }
    const err = new Error('已取消：' + (ap.reason || data.detail || '需要审批'));
    err.http = 202; err.payload = data; err.cancelled = true;
    throw err;
  }
  const appr = () => fetch('/api/approvals/' + encodeURIComponent(aid) + '/approve',
                           { method: 'POST', credentials: 'same-origin' });
  let ar = await appr();
  let ad = await _apiParse(ar);
  if (ar.status === 401 && await _promptLoginAsync()) {
    ar = await appr();
    ad = await _apiParse(ar);
  }
  if (!ar.ok) throw _apiErr(ar, ad);
  if (!ad || !ad.ticket) throw new Error('审批未返回票据');
  const hs = Object.assign({}, o.headers || {});
  Object.keys(hs).forEach(k => { if (k.toLowerCase() === 'x-hub-approval') delete hs[k]; });
  hs['x-hub-approval'] = aid + ':' + ad.ticket;
  const o2 = Object.assign({}, o, { headers: hs });
  delete o2.__retried401;
  const r2 = await fetch(path, o2);
  const d2 = await _apiParse(r2);
  if (!r2.ok) throw _apiErr(r2, d2);
  if (r2.status === 202 && d2 && d2.requires_approval) {
    const err = new Error('审批后仍被拦截：' + (d2.why || d2.detail || '需要再次审批'));
    err.http = 202; err.payload = d2;
    throw err;
  }
  return d2;
}

/* Phase3：签名守卫——html 无变化跳过重绘；api 取消——opt.signal 透传 fetch，
   opt.page=true 时绑当前页 AbortController，切页自动取消在途请求。 */
function setHtml(el, html) { if (!el || el._h === html) return false; el._h = html; el.innerHTML = html; return true; }
let _pageAbort = null;
async function api(path, opt) {
  const o = Object.assign({ credentials: 'same-origin' }, opt || {});
  if (o.page && _pageAbort && !o.signal) o.signal = _pageAbort.signal;
  delete o.page;
  /* body 是字符串时默认补 JSON Content-Type；已有显式头不覆盖。 */
  if (typeof o.body === 'string') {
    const hs = Object.assign({}, o.headers || {});
    if (!Object.keys(hs).some(k => k.toLowerCase() === 'content-type')) hs['Content-Type'] = 'application/json';
    o.headers = hs;
  }
  /* 401 = 会话缺失/过期 ⇒ 弹登录框，登录成功后只重试一次（不循环）。 */
  let r = await fetch(path, o);
  if (r.status === 401 && !o.__retried401) {
    const body0 = await _apiParse(r);
    const needLogin = isWriteMethod(o.method) || (body0 && (body0.read_auth_required || body0.login_required));
    if (needLogin && await _promptLoginAsync()) {
      o.__retried401 = true;
      r = await fetch(path, o);
      const d1 = await _apiParse(r);
      if (!r.ok) throw _apiErr(r, d1);
      if (r.status === 202 && d1 && d1.requires_approval) return _apiApproval(path, o, d1);
      return d1;
    }
    throw _apiErr(r, body0);
  }
  const data = await _apiParse(r);
  if (!r.ok) throw _apiErr(r, data);
  if (r.status === 202 && data && data.requires_approval) return _apiApproval(path, o, data);
  return data;
}

/* v0.13.185：toast 增强 —— 可选动作按钮 + 同文去重。
 *
 * 签名保持 `(msg, cls)` 向后兼容：第三参 opts 缺省时行为与旧版一致（4.2s 自动消失）。
 * 为什么要去重：`loadAgents` 失败每 30s 一条、`pollHealth` 每 15s 一条，Hub 一挂
 * 屏幕 4 分钟内能堆 12 条同样的字 —— 用户读到的是"页面在抖"而不是"服务不可达"。
 * 同 msg + 同 cls 在存活期内再次出现 ⇒ 复用原节点并重置计时（不新增节点）。
 *
 * opts.action = {label, fn}：错误提示带上「重试」入口。fn 抛错不影响关闭
 * （finally 里收节点），否则一次失败的重试会把提示永久钉在屏幕上。
 */
const _toastLive = new Map();     // "cls\u0000msg" -> 节点（同文复用）
function toast(msg, cls, opts = {}) {
  opts = opts || {};   // 显式传 null 也兜住（默认参数只挡 undefined）
  const ttl = Number.isFinite(opts.ttl) ? opts.ttl : 4200;
  const key = (cls || '') + '\u0000' + msg;
  const live = _toastLive.get(key);
  if (live && live.isConnected) {
    if (live._hubT) clearTimeout(live._hubT);
    live._hubT = setTimeout(() => { live.remove(); _toastLive.delete(key); }, ttl);
    return live;
  }
  const el = document.createElement('div');
  el.className = cls || '';
  const body = document.createElement('span');
  body.textContent = msg;
  el.appendChild(body);
  if (opts.action && opts.action.label && typeof opts.action.fn === 'function') {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'toast-act';
    b.textContent = opts.action.label;
    b.addEventListener('click', () => {
      try { opts.action.fn(); } finally { el.remove(); _toastLive.delete(key); }
    });
    el.appendChild(b);
  }
  el._hubT = setTimeout(() => { el.remove(); _toastLive.delete(key); }, ttl);
  $('toast').appendChild(el);
  _toastLive.set(key, el);
  return el;   // v0.13.6：返回节点，供「链路恢复后收掉同一条提示」用（老调用方忽略返回值，行为不变）
}

/* F1（2026-10-31）：统一 toast 门面 —— kind ∈ {info, ok, warn, error}。
 *
 * 为什么是**包装**而不是改 toast() 签名：toast(msg, cls) 有 134 处调用，且
 * 03/02 消费它的返回值「链路恢复后收掉同一条提示」（tests/test_toast_a11y.py 钉着）。
 * 这里只做 kind → 既有 CSS 类 的映射，旧调用零改动、零语义变化。
 * 映射表同时是白名单：未知 kind 按 info 处理并留一条 console.warn（不静默吞掉）。
 * `error` 复用既有 .err 类（含 --danger-border/--danger-text token），不新增色值。 */
const TOAST_KIND_CLASS = { info: 'info', ok: 'ok', warn: 'warn', error: 'err' };
function showToast(kind, msg, opts = {}) {
  const k = Object.prototype.hasOwnProperty.call(TOAST_KIND_CLASS, kind) ? kind : 'info';
  if (k !== kind) console.warn('showToast(): 未知 kind "' + kind + '"，按 info 处理');
  return toast(String(msg == null ? '' : msg), TOAST_KIND_CLASS[k], opts);
}
window.showToast = showToast;   // 供其它分片与探针调用（bundle 非模块，显式挂更清楚）

function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

/** P2-D 密钥纵深：把字符串安全地塞进 **JS 字面量**（inline onclick 用）。
 *
 *  为什么需要它：`escapeHtml` 只处理 HTML 上下文。HTML 属性里的 JS 代码
 * （`onclick="f('…')"`）先按 HTML 解码、再按 JS 解析——两道语境，
 * 所以 HTML 实体转义**不足以**让任意 id 安全进 JS 字面量：形如
 * `x&#39;);evil(//` 的 id 经 HTML 解码后就是 `' );evil(//`，能提前闭合参数列表。
 * 当前所有 id 来源（画像白名单 / 系统标识）都不含引号 ⇒ 实测不可利用；
 * 这是"上游现在干净"的性质，不是前端的保证，故在 helper 层补齐。
 *
 *  与 AGENTS.md「侧栏/菜单内的按钮禁止用 inline onclick」不冲突：本函数
 *  服务的是**主内容区**（详情抽屉正文、卡片内按钮），那里 inline 合法
 *  （06 分片 Esc 优先级、01 分片注释原文口径）；侧栏仍一律走 data-* 委托。 */
function jsStr(s) {
  /* JSON.stringify 出的是合法 JS 字面量（含双引号与反斜杠转义）；再把
     < / 与 U+2028/29 转掉：前两个防 </script> 提前收尾与 HTML 解析歧义，
     后两个在 ES2019 前是非法行分隔符。 */
  return JSON.stringify(String(s == null ? '' : s))
    .replace(/</g, '\\u003c').replace(/>/g, '\\u003e')
    .replace(/\u2028/g, '\\u2028').replace(/\u2029/g, '\\u2029');
}

/* ── v0.13.27 三态加载助手（B 统一加载）──────────────────────────────
 * 三中心的 loader 统一走 busy→数据/失败 三态（此前失败只 toast，列表区停旧内容
 * ——用户分不清「没数据」与「还没加载」与「加载挂了」）。遥测页「加载中…」
 * 占位先例（index.html:988-991）从页内文案升格为全站函数。
 * 主内容区 inline onclick 合法（侧栏禁令不涉这里——浮层三条配套红线原文口径）。 */
function boxBusy(id, msg) {
  const el = $(id);
  if (!el) return false;
  /* F1：busy 态用骨架占位而不是一行「加载中…」——列表区高度不塌、失败时不会
     因为「空白 → 突然出现内容」而被当成两次不同的加载。文字只留给读屏（aria-label）。
     纯几何骨架，颜色全部来自 :root token（--surface-2 / --hover），不新增色值。 */
  const label = escapeHtml(msg || '加载中…');
  el.innerHTML = '<div class="skel" role="status" aria-label="' + label + '">' +
    '<div class="skel-row"></div><div class="skel-row short"></div><div class="skel-row"></div>' +
    '</div>';
  return true;
}
function boxFail(id, err, retryFn) {
  const el = $(id);
  if (!el) return;
  const retry = retryFn ? ' <button class="btn sm" onclick="' + retryFn + '()">重试</button>' : '';
  el.innerHTML = '<div class="hint" style="color:var(--st-error,var(--danger))">加载失败：' +
    escapeHtml(String(err && err.message || err || '')) + retry + '</div>';
}

/* 三中心健康（供侧栏系统项挂 s-badge 点；loader 完成时写入）。
 * var 声明防 TDZ：renderNav（05 分片，拼接序在前）会读它。 */
var CENTER_HEALTH = { memory: '', skills: '', kb: '' };

/* ── 浮层唯一性（2026-09-23 事故：窄屏「设置」抽屉盖掉 92% 画面且没人关）────────
   三个浮层（侧栏抽屉 / detailDrawer / settingsDrawer）此前各开各的
   （v0.13.43 起设置抽屉已拆成左侧手风琴 + 正文页，剩 detailDrawer / skillDocDrawer 两个）：
   开设置不关侧栏、导航不收抽屉、遮罩只管侧栏 —— 窄屏抽屉宽 min(400px,92vw)，
   一旦残留就把整页压成"白板 + 点不动"。规则钉死三条：
   ① 同一时刻最多一个抽屉是 on（开新的必先清旧的）；
   ② 导航 = 清抽屉（go 里做，不留给调用方自觉）；
   ③ 遮罩只有一个计算出口（06 的 syncOverlayMask），且点它一定关干净 ——
      手机上没有 ESC 键，点空白是唯一逃生路径。 */
// v0.13.165：skillCatalogDrawer（L1 目录）也是浮层 ⇒ 必须登记，否则
// 抽屉唯一性 / 导航清收 / Esc / inert 四条红线对它全部失效。
const OVERLAY_IDS = ['detailDrawer', 'skillDocDrawer', 'skillCatalogDrawer', 'usersModal'];   // v0.13.43：设置抽屉已拆；v0.13.196：用户授权模态登记（复用唯一入口/ESC/inert/遮罩）
const overlayOpen = id => { const el = $(id); return !!(el && el.classList.contains('on')); };
window.overlayAnyOpen = () => OVERLAY_IDS.some(overlayOpen);

/* ── P1-21（2026-09-30）：抽屉的键盘/无障碍契约 ──────────────────────────────
   改动前的实测缺口（不是"锦上添花"，是三条会真出问题的路）：
   ① Esc 关不干净：全局 Esc 出口（06）只调 closeDetail()，skillDocDrawer 完全没接；
   ② 焦点在抽屉内的输入位时 Esc 整体失效 —— 06 的 keyTargetIsEditing 提前 return，
      用户在详情里选完文本按 Esc 没反应，而抽屉里恰好有 input/select（云CLI 项目搜索）；
   ③ 抽屉打开后焦点仍留在页面上被遮住的元素，键盘用户在抽屉外裸奔（读屏会串页）。
   手机没有 ESC 这条已有（遮罩点击 = 唯一逃生路径，09-23 军规），这里不重复造。
   口径：inert 一次性解决"抽屉外不可聚焦"（比逐个 tabindex=-1 更省事且不漏网），
        焦点进抽屉首个可聚焦元素、关闭后归还给开启者。 */
const overlayFocusables = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
function overlayFocusablesIn(el) {
  if (!el) return [];
  return Array.from(el.querySelectorAll(overlayFocusables)).filter(
    n => n.offsetWidth > 0 || n.offsetHeight > 0 || n === document.activeElement);
}
let overlayOpener = null;   // 开启抽屉前的焦点，关抽屉时原样还回去
function syncOverlayA11y() {
  const openId = OVERLAY_IDS.find(overlayOpen);
  OVERLAY_IDS.forEach(id => {
    const el = $(id);
    if (!el) return;
    el.setAttribute('aria-modal', openId === id ? 'true' : 'false');
    el.setAttribute('aria-hidden', openId && openId !== id ? 'true' : 'false');
  });
  /* 抽屉开着时把页面其余部分整体 inert：Tab 不再能跑到遮住的元素上，
     读屏也不会串到抽屉外面去。这是 03 里"焦点陷阱"的实现方式。 */
  const page = document.getElementById('mainWrap') || document.body;
  /* 双向写：不是"开着才置 inert"，而是每次都按当前状态**显式赋值**。
     只在开时置 true 会留下永久残留 —— 抽屉全关后 openId 为 undefined，
     旧代码走不进任何分支，detailDrawer.inert 永远卡在 true；此后往那个抽屉里
     塞的任何元素都收不到焦点（真渲染探针 O8a 实测：焦点掉到 BODY），
     而且该抽屉再打开时**整个抽屉点不动**。 */
  OVERLAY_IDS.forEach(id => {
    const el = $(id);
    if (el && el !== page) el.inert = !!(openId && openId !== id);
  });
  if (page && page !== document.body) {
    page.inert = !!openId;
  }
}
function rememberOverlayOpener() {
  const a = document.activeElement;
  if (a && a.nodeType === 1 && !OVERLAY_IDS.includes(a.id)) overlayOpener = a;
}
function closeDrawers() {
  let changed = false;
  OVERLAY_IDS.forEach(id => {
    const el = $(id);
    if (el && el.classList.contains('on')) { el.classList.remove('on'); changed = true; }
  });
  if (changed) {
    syncOverlayA11y();
    if (window.syncOverlayMask) syncOverlayMask();
    /* 焦点归还：原来落在被遮住的页面上，关闭后必须能接回去，
       否则键盘用户会掉回 body 顶（等于"页面没了"）。 */
    if (overlayOpener && document.contains(overlayOpener) && overlayOpener.focus) {
      try { overlayOpener.focus(); } catch (e) { /* 元素已不可聚焦：静默降级 */ }
    }
    overlayOpener = null;
  }
  return changed;
}
function closeOverlay(id) {
  const el = $(id);
  const wasOpen = !!(el && el.classList.contains('on'));
  if (wasOpen) el.classList.remove('on');
  if (wasOpen) {
    syncOverlayA11y();
    if (overlayOpener && document.contains(overlayOpener) && overlayOpener.focus) {
      try { overlayOpener.focus(); } catch (e) { }
      overlayOpener = null;
    }
  }
  if (window.syncOverlayMask) syncOverlayMask();
}
function openOverlay(id) {
  rememberOverlayOpener();
  closeDrawers();                      // ① 只允许一个抽屉在开
  const el = $(id);
  if (el) el.classList.add('on');
  if (window.collapseSidebar) collapseSidebar();   // 窄屏别让侧栏抽屉和它叠着
  if (window.syncOverlayMask) syncOverlayMask();
  syncOverlayA11y();
  /* 焦点进抽屉：落在首个可聚焦元素上（关闭按钮），键盘用户不必先 Tab 一圈找路。
     用 setTimeout 是因为 openOverlay 常在刚写完 innerHTML 后调用，要等渲染。 */
  setTimeout(() => {
    const cur = $(id);
    if (!cur || !cur.classList.contains('on')) return;   // 期间已被关掉就别再抢焦点
    const f = overlayFocusablesIn(cur)[0] || cur;
    if (f && f.focus) { try { f.focus({ preventScroll: true }); } catch (e) { f.focus(); } }
  }, 0);
}
/* 抽屉开着时 Tab 在抽屉内循环（inert 之外的显式兜底：Safari 对 inert 支持不齐，
   且 <11 的 Chromium 也没有；两条一起上，任何一档都能兜住）。 */
document.addEventListener('keydown', e => {
  if (e.key !== 'Tab') return;
  const openId = OVERLAY_IDS.find(overlayOpen);
  if (!openId) return;
  const el = $(openId);
  const list = overlayFocusablesIn(el);
  if (!list.length) { e.preventDefault(); return; }
  const first = list[0], last = list[list.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
});

function go(page) {
  /* 持久化状态必须校验后回退（2026-09-23 事故第二幕）：启动时直接吃
     `localStorage.getItem('hub.page')`，而这个值可能是**跨版本已改名的页名**（09-20
     「界面统一」改过一批）。下面原本只有 `toggle('on', s.id === 'page-' + page)` ⇒
     一旦认不出来就**把所有页面一起关掉** ⇒ 正文整块空白、页内零个可点元素。
     而 localStorage 是按 origin 隔离的 ⇒ 同一份代码在局域网那个源正常、
     在 Tailscale 那个源空白。认不出就退回总览，并留下可取证的 warn。 */
  if (!document.getElementById('page-' + page)) {
    console.warn('go(): 未知页面 "' + page + '"，退回 classroom');
    page = 'classroom';
  }
  curPage = page;
  if (_pageAbort) _pageAbort.abort();
  _pageAbort = (typeof AbortController !== 'undefined') ? new AbortController() : null;
  if (window.closeUserModal) closeUserModal();   // 导航即清用户授权模态（抽屉那条只管窄屏，模态无条件清）
  // ② 导航即清浮层（只在窄屏强制：桌面上抽屉是右侧常驻面板，收掉反而影响操作）
  if (window.isNarrow && window.closeDrawers && isNarrow() && overlayAnyOpen()) closeDrawers();
  document.querySelectorAll('.sidebar button[data-page], .sidebar .side-item[data-sys]').forEach(b => {
    const on = (b.dataset.page || b.dataset.sys) === page;   // 常驻顶栏项用 data-sys，取值要看两个属性
    b.classList.toggle('on', on);
    if (b.getAttribute('role') === 'tab') b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  document.querySelectorAll('section.page').forEach(s => s.classList.toggle('on', s.id === 'page-' + page));
  lsSet('hub.page', page);  // T9：记忆上次所在页，刷新后回落
  renderNav();            // v0.7：同步左侧手风琴（实体/系统项的选中态）
  renderPageCrumb(page);  // v0.7：系统页面包屑（实体页由 renderModeBar 接管）
  // P1（PT-20261018-08）：每次进页重读一次 vitals 投影（<5ms，带 as_of）。
  // 不再用 memLoaded 闸：整会话只加载一次会让绿点静默变旧，而这份数据本来就是
  // 「哪一刻采的」而不是「现在怎样」——重读成本远低于误导成本。
  // v0.13.161：矩阵与 vitals **分两个请求**——vitals 是定时器落盘的快照（可陈旧），
  // 矩阵是实时 COUNT（归档计数随写变，10 分钟陈旧会让「刚提交的记忆」在看板上不存在）。
  // P1 判据由此从「进页 1 请求」改为「进页 2 请求、首屏按钮=手动提交框 1 个」：
  // 用户令 PT-20261025-11 明要写入入口可见，折叠它等于没有。
  if (page === 'memory') { memVitals(); memMatrixLoad(); }
  // 技能页：skillsLoaded 只挡「整页重载」。重进页必须补刷调用徽标——
  // 那个闸会让徽标永远停在会话首屏那一刻（2026-10-20 用户报「一直显示 0」）。
  if (page === 'skills') {
    if (!skillsLoaded) { skillsLoaded = true; loadSkills(); loadSkillBudget(); }
    else loadSkillInvBadges(false);
  }
  if (page === 'kb' && !kbLoaded) { kbLoaded = true; loadKbStatus(); kbBrowse(); }
  if (page === 'localprojects' && !lpLoaded) { lpLoaded = true; loadLocalProjects(); }   // v0.13.30 本机项目页（09 分片）
  /* v0.13.247 借鉴台：进页即拉一次（内部有 bwCur 记忆，重复进页不重置详情）。
     typeof 守卫而不是布尔闸：分片缺失时这里只少一个加载器，不该让整页导航抛错。 */
  if (page === 'borrow' && typeof borrowLoad === 'function') borrowLoad();
  /* v0.13.256 Token 监控：每次进页重读（用量随时间变；后端 60s 缓存兜底）。 */
  if (page === 'tokenmon' && typeof tmLoad === 'function') tmLoad();
  if (page === 'github' && !ghLoaded) { ghLoaded = true; loadGithubRepos(); }   // v0.13.31 GitHub 项目页（10 分片）
  // v0.13.43 设置页：与系统页同口径，进页才拉（GitHub 现值）
  if (page === 'settings-github' && !setGithubPageLoaded) { setGithubPageLoaded = true; settingsGithubLoad(); }
  if (page === 'settings-logs' && !setLogsPageLoaded) { setLogsPageLoaded = true; settingsLogsLoad(); }
  /* 2026-11-07 用户授权页：每次进页都重读（用户/token 可能随时被其他 admin 改） */
  if (page === 'settings-users') { usersPanelLoad(); }
  /* 2026-11-07 模型计量页：每次进页都重读（计量数据随调用实时增长） */
  if (page === 'settings-modelcalls') { mclPanelLoad(); }
  /* 2026-11-17 重启页：每次进页都重读状态（版本/活会话/是否待重启） */
  if (page === 'settings-restart') { settingsRestartStatus(); }
  if (page === 'settings-shutdown') { settingsShutdownStatus(); }
  /* 2026-10-25：settings-memory 页已并入「记忆中心」（#page-memory 的本机旧层折叠块），
     不再有独立的进页钩子 —— 折叠块展开时才由 mxLegacyToggle() 拉 L1/L2/L3。 */
  if (page === 'ports' && !portsLoaded) { portsLoaded = true; loadPorts(); }
  if (page === 'resources' && !resLoaded) { resLoaded = true; loadResources(); }
  // v0.13.47：原运行日志页的进页钩子随页面一并删除（内容并入设置→日志）
  if (page === 'chat') renderChatSide();
  // 2026-11-03 四框改版：进页只调一个入口（Agent/模型/轮次三框 + 历史 + 汇总）
  if (page === 'tasks') enterTasksPage();
  if (page === 'jobs') { fillAgentSelect($('jobAgent'), false); loadJobs(); }
  /* 2026-11-25：应用页。进页才拉目录（远程注册表 15s 超时，不放在总览首屏）。
     已装状态会随着安装动作变，所以**每次进页都重读**，不像只读页那样只拉一次。 */
  if (page === 'apps') { loadApps(); }
  if (page === 'mcp') { loadMcp(); loadAcl(); }
}

function fillAgentSelect(sel, withAuto) {
  if (!sel) return;
  const cur = sel.value;
  sel.innerHTML = (withAuto ? '<option value="">自动选择执行 Agent</option>' : '<option value="">默认 jcode</option>') +
    AGENTS.map(a => '<option value="' + a.id + '">' + escapeHtml(a.name) + '</option>').join('');
  if (cur) sel.value = cur;
}

/* 卡片地址 → 当前访问主机（2026-10-24 扩写；原来只换 127.0.0.1）
 *
 * 为什么必须换：服务端给的 URL 里是**某一个**网卡的地址（dsh 甚至只能绑一张网卡：
 * 192.168.5.102:3080），而同一个 hub 会被 局域网 / Tailscale(100.x) / Tailscale IPv6
 * (fd7a::) / MagicDNS 名 访问。不换的后果就是「局域网能开、手机和外面全打不开」。
 *
 * 规则（只改 host 段，路径与 ?token=... 一个字节都不动）：
 *   ① 回环 127.0.0.1 / localhost / ::1 → 当前主机（上游原语义，保留）；
 *   ② 命中 SELF_ADDRS（后端 /api/agents 下发的本机自有地址）→ 当前主机。
 *      只做**整段 host 相等**匹配，不做子串替换 —— 否则 192.168.5.10 会吃掉
 *      192.168.5.102 这种前缀相同的地址。
 *   ③ 其它 host（外站链接、真远程机器）原样返回。
 * SELF_ADDRS 为空（接口未返回 / ip 命令不可用）时退化为只做 ①。
 */
/* 端口避让表（2026-11-15，被控端控制台 v3.6）。
 *
 * 经 tailcat 隧道从 Windows 访问 hub 时，本机某个端口可能已被别的程序占用（3000/8080/8088
 * 都是常见占用面），控制台会把该端口映射到另一个本地端口，并用 ?pmap=3201:13201,...[原始:实际]
 * 告知本页。**只参与「卡片地址 → 浏览器地址」的端口改写**；hub 自己的 API / WebSocket 仍走
 * location.host（控制台改的是 hub 入口端口本身，与本表无关）。
 * 没有 pmap（局域网直连、老控制台）⇒ 空表，行为与改动前逐字节一致。 */
let PORT_MAP = (function () {
  const m = {};
  try {
    const q = (typeof location !== 'undefined' && location.search) || '';
    (new URLSearchParams(q).get('pmap') || '').split(',').forEach(function (pair) {
      const a = pair.split(':');
      const from = parseInt(a[0], 10), to = parseInt(a[1], 10);
      if (from >= 1 && to >= 1 && from <= 65535 && to <= 65535 && from !== to) m[from] = to;
    });
  } catch (e) { /* 老浏览器没有 URLSearchParams ⇒ 不避让，退回改动前行为 */ }
  return m;
})();
let SELF_ADDRS = [];
function _selfHost(cur) {
  /* location.hostname 在部分浏览器对 IPv6 带方括号，统一成可拼进 URL 的形式 */
  const bare = String(cur || '').replace(/^\[|\]$/g, '');
  return bare.indexOf(':') >= 0 ? '[' + bare + ']' : bare;
}
function lanUrl(url) {
  if (!url) return url;
  const cur = _selfHost(location.hostname);
  if (!cur) return url;
  const out = url.replace(/^(https?:\/\/)(\[[0-9a-fA-F:]+\]|[^\/:?#]+)/, function (m, scheme, host) {
    const bare = host.replace(/^\[|\]$/g, '');
    if (bare === '127.0.0.1' || bare === 'localhost' || bare === '::1') return scheme + cur;
    if (SELF_ADDRS.indexOf(bare) >= 0) return scheme + cur;
    return m;
  });
  /* ② 端口避让：只改「本机自有地址」的端口 —— 外站链接哪怕端口巧合也一个字节都不动 */
  return out.replace(/^(https?:\/\/)(\[[^\]]+\]|[^\/:?#]+):(\d+)/, function (m, scheme, host, port) {
    if (host !== cur) return m;
    const from = parseInt(port, 10);
    const to = (typeof PORT_MAP !== 'undefined' && PORT_MAP[from]) || 0;
    if (!to || to === from) return m;
    return scheme + host + ':' + to;
  });
}

/* ── 教室 ─────────────────────────────────────────── */
let HUB_HEALTH = null;  /* P2 工作台（v0.13.193）：pollHealth 每 15s 写入，15-workbench 只读 */



let agentFailStreak = 0;
async function loadAgents() {
  /* 2026-10-05：页面隐藏时早退。/api/agents 是全站最重的只读端点（25 个 agent，
   * 每次跑 docker ps + systemctl —— 见 profiles.py 的 TTL 缓存），30s 一次在后台
   * 标签里纯属白烧。守卫放**函数体内**不动 setInterval 注册（06:339）。
   * 语义无副作用：loadAgents 失败时本就「沿用旧值」，早退不改变可见行为。 */
  if (document.hidden) return;
  try {
    const d = await api('/api/agents');
    AGENTS = d.agents || [];
    /* 本机自有地址（后端 ip 实测）：卡片地址里的这些字面量在渲染时会被换成
       location.hostname，见 lanUrl。空表时 lanUrl 只做回环替换（旧行为）。 */
    if (Array.isArray(d.self_addrs)) SELF_ADDRS = d.self_addrs;
    agentFailStreak = 0;
    /* 2026-11-07：数据一到就先渲染左侧手风琴，再做可选的增强渲染。
       此前 renderNav() 排在 renderWorkbench() 之后，而后者一旦抛异常
       （v0.13.193 的 x.a 误用）就把整段 try 打断 ⇒ 侧栏永远停在
       「AGENTS 0 加载中…」，用户看到的就是「登录后页面不正常」。
       渲染顺序不该由增强面决定主面是否可见。 */
    renderNav();
    /* 进程级 token 的入口（dsh / reasonix）：服务一重启地址里的 token 就换，
       而 embedFrame 只在 dataset.src 变化时才导航 ⇒ 页面开着不动的话，帧里会一直
       停着旧 token 那份 401。数据到位点跟进一次，不等用户手动「重试嵌入」。
       （2026-10-30 报障「dsh web authentication required」的恢复面。） */
    if (typeof syncEmbedUrlIfChanged === 'function') syncEmbedUrlIfChanged();
    renderHomeStats();
    if (typeof renderWorkbench === 'function') renderWorkbench();  /* P2 工作台：agent 数据到位点重渲 */
    if (typeof loadWbTasks === 'function') loadWbTasks();          /* 任务面异步到位后再重渲一次 */
    renderNav();   // v0.7.1：Agent / 基础设施的唯一入口是左侧手风琴，随数据刷新
    /* v0.13.103 补画项目页的 agent 下拉（用户 2026-10-11 报障：「本机项目」右侧
       agent 框不能正常显示，点 GitHub 项目菜单后才正常）。根因是**竞速**：
       06 顶层 go(lsGet('hub.page')) 同步跑，落地页=本机项目时 loadLocalProjects()
       立刻发请求，而 AGENTS 由本函数异步填；/api/localprojects 先回来时
       lpRenderAgents()/ghRenderAgents() 把 select 的 option 清成 0 个（框塌成
       46px 空白），此后再无人重画。终态一致性因此放在**数据到位点**：agent
       清单一到就补画一次，谁先谁后都对。
       typeof 守卫：两函数在 09/10 分片（拼接序在后），且分片被裁剪时不该炸。 */
    if (typeof lpRenderAgents === 'function') lpRenderAgents();
    if (typeof ghRenderAgents === 'function') ghRenderAgents();
    /* 2026-10-08（用户裁定，两次）：顶栏的「Agents: N（可用 N · 未实测 N · 待检 N）」
       整块摘除——先删括号明细（顶栏宽度紧张、窄屏被 ellipsis 截断），
       后删整块（明细在左侧手风琴的卡片徽章上已有，顶栏不必复述）。
       本函数原来那三个 filter 与 `const ag` 一并删除，现在只负责异常块。
       口径未变：异常仍由 countBadAgents 单点判定（test_health_verdict_single_source 钉住）。 */
    const errs = countBadAgents(AGENTS);
    $('hErrors').innerHTML = errs ? '<span class="hdot r" title="启动异常的 Agent（vitals 实测结论）">异常 ' + errs + '</span>' : '';
    /* 2026-11-17：设置→模型页删除后，SET_AGENTS 不再有进页钩子填充。
       终端模型选择器（04-terminal-ws.js:149/186）读它的 value_prefix（opencode 的 ccr/ 前缀），
       故数据加载上移到启动链路，与页面解耦；空值不影响其它 agent（前缀默认 ''）。 */
    loadSetAgents();
  } catch (e) {
    // 服务重启窗口容忍瞬时失败；连续 ≥2 次才报（避免误报）。
    // 2026-10-08：原先这里的 setHealthDot('r', …) 随健康灯一起摘掉了——
    // 那是 Hub 不可达在顶栏唯一的灯色提示，兜底就是下面这条 toast。
    agentFailStreak++;
    if (agentFailStreak === 2) {
      /* v0.13.185：错误提示带「重试」动作 —— 旧行为是只报错，用户唯一出路是刷新整页
         （会丢掉终端与对话上下文）。action 走 toast 第三参，不改 134 处旧调用。 */
      toast('Hub 数据连续 ' + agentFailStreak + ' 次拉取失败：' + e.message, 'err',
            { ttl: 8000, action: { label: '重试', fn: () => { agentFailStreak = 0; loadAgents(); } } });
    }
  }
}

/* ── v0.7.1 首页统计摘要（取代 renderSeats：Agent / 基础设施已全收拢至左侧手风琴）── */
function renderHomeStats() {
  const ag = AGENTS.filter(a => a.kind === 'agent');
  const infra = AGENTS.filter(a => a.kind !== 'agent');
  const running = ag.filter(a => a.attested === true).length;   /* 「可用」只统计有实测凭据的 */
  const errs = countBadAgents(AGENTS);   /* P1-20：与顶栏异常块同一判据 */
  const set = (id, v) => { const el = $(id); if (el) el.textContent = v; };
  set('cntAgent', ag.length);
  set('cntInfra', infra.length);
  // v0.13.74：窄屏文案是**另一份 DOM**（.only-narrow 隐藏宽屏那份），
  // 计数器要同样写两份，否则窄屏上会一直显示模板里的占位「–」。
  // 两份文案由 CSS 断点二选一，数字只从这一个地方发 —— 不另起真相源。
  set('cntAgent2', ag.length);
  set('cntInfra2', infra.length);
  set('hsAgent', ag.length);
  set('hsRunning', running);   /* 标签在模板里已改「可用」：取 vitals 结论，无结论时退为在线 */
  set('hsInfra', infra.length);
  set('hsError', errs);
  const errCard = $('hsError');
  if (errCard && errCard.parentElement) errCard.parentElement.classList.toggle('alert', errs > 0);
  /* Task2 补新鲜度：/api/agents 无 vitals 采集时刻字段（后端改造属非目标），
     这里 as_of = 本次渲染时刻（AGENTS 到位点），与 M3/M8 同名口径。 */
  const asOfEl = $('hsAsOf');
  if (asOfEl) asOfEl.textContent = 'as_of ' + new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  /* Task2 钻取：统计卡点击展开左侧对应分组（agents/infra，复用 navOpen 手风琴）。
     「过滤到不可用」无现成过滤器（navMatch 是搜索框专用），故只开组不另起过滤。 */
  const hsGroup = { agents: 'agents', running: 'agents', infra: 'infra', error: 'agents' };
  document.querySelectorAll('#homeStat [data-hs]').forEach(b => {
    b.onclick = () => { const g = hsGroup[b.dataset.hs]; if (!g) return; navOpen = g; lsSet('hub.nav.open', g); renderNav(); };
  });
}

/* ── T5：定时拉 /health，驱动顶栏「需重启」标签 ──
 * 2026-10-08（用户裁定）：顶栏的健康灯圆点 + 「Hub 在岗」文字**整块删除** ⇒
 * `setHealthDot` 连同它在 pollHealth 里的两处调用（success 的 g/y、catch 的 r）
 * 一并摘掉——留着一个 target 恒为 null 的写端，就是 P1-18 注释里点名的死调用。
 * pollHealth 本身**保留**：它现在的唯一职责是兑 needs_restart（需重启报警，用户同裁定保留）。
 * ⚠ 代价（已知并接受）：Hub 整体不可达时顶栏不再有灯色提示，只剩 loadAgents 的 toast。 */
async function pollHealth() {
  /* 2026-10-05：页面隐藏时早退（15s 一次的健康轮询在后台标签里白跑）。
   * 守卫放函数体内，不动 06:340 的 setInterval 注册。 */
  if (document.hidden) return;
  try {
    const d = await api('/health');
    HUB_HEALTH = d;  /* P2 工作台：陈旧码行数据源 */
    HUB_HEALTH = d;  /* P2 工作台（v0.13.193）：15-workbench.js 读陈旧码行 */
    if (typeof renderWorkbench === 'function') renderWorkbench();
    // P1-19：把 needs_restart 兑到顶栏。
    // 字段名以 src/selfattest.py 的 snapshot() 为准：needs_restart 才是本体，
    // code_stale 只是兼容别名，且「不可判定」时被压成 False —— 那种情况
    // 另有 code_stale_reason 说明，所以只在明确为 true 时才提示。
    const staleEl = $('hStale');
    if (staleEl) {
      const needRestart = d && d.needs_restart === true;
      if (needRestart) {
        staleEl.innerHTML = '<button type="button" class="stale-tag stale-btn" title="' +
          escapeHtml('运行中的代码与磁盘不一致（启动于 ' + ((d && d.git_sha_boot) || '?') +
                      '，当前磁盘 ' + ((d && d.git_sha_now) || '?') +
                      '）。点此重启 agenthub 让改动生效。') + '">需重启</button>';
        const b = staleEl.querySelector('button');
        if (b) b.addEventListener('click', restartHub);
      } else {
        staleEl.innerHTML = '';
      }
    }
  } catch (e) {
    /* 灯色提示已随「Hub 在岗」删除，这里**不再弹 toast**——pollHealth 每 15s 一次，
     * Hub 真不可达时会连着弹十几条，比没提示更糟。Hub 不可达的兜底提示由
     * loadAgents 的 toast 承担（30s 一次、连续 ≥2 次才报，见其 catch 分支）。 */
  }
}


/* 点「需重启」→ 自重启 agenthub（后端 POST /api/system/restart）。
   有活终端会话时后端回 409，确认后再带 force=1（与 agent-hubctl 的 guard 同口径）。
   重启窗口内 /health 必然不可达 ⇒ 轮询到恢复再刷新页面拿新静态资产。 */
async function restartHub(ev) {
  const btn = ev.currentTarget;
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '重启中…';
  /* 真重启判据：新进程 pid/boot_at 与请求前基线不同；旧进程未退时 /health 一直有响应，
     不能把「/health 可达」当成已重启。 */
  let base = null;
  try { base = await api('/health'); } catch (e0) { /* 读不到基线时退化为先断后通 */ }
  const hid = (d) => d ? String(d.pid || '') + '|' + String(d.boot_at || '') : '';
  const baseId = hid(base);
  const post = (force) => api('/api/system/restart' + (force ? '?force=1' : ''), { method: 'POST' });
  try {
    try { await post(false); }
    catch (e) {
      if (e.http !== 409) throw e;
      const n = (e.payload && e.payload.detail && e.payload.detail.term_sessions) || '?';
      if (!confirm('当前有 ' + n + ' 个终端会话在跑，重启会中断它们。确认重启 agenthub？')) {
        btn.disabled = false; btn.textContent = old; return;
      }
      await post(true);
    }
  } catch (e) {
    toast((e.cancelled ? '' : '重启请求失败：') + e.message, e.cancelled ? 'warn' : 'err');
    btn.disabled = false; btn.textContent = old; return;
  }
  let back = false, down = false;
  for (let i = 0; i < 90; i++) {                 // 最多 ~90s
    await new Promise((r) => setTimeout(r, 1000));
    let d = null;
    try { d = await api('/health'); } catch (e) { down = true; continue; }
    if (!d || !d.status) { down = true; continue; }
    if (baseId ? hid(d) !== baseId : down) { back = true; break; }
  }
  if (back) { toast('agenthub 已重启'); setTimeout(() => location.reload(), 600); }
  else { toast('重启后 90s 内未恢复，请检查服务', 'err'); btn.disabled = false; btn.textContent = old; }
}

/* 设置→重启页：读 /health 显示当前版本/活会话/代码新鲜度。
   与顶栏「需重启」同源数据，失败不抛错（页内说明已覆盖含义）。 */
async function settingsRestartStatus() {
  const box = $('rstStatus');
  if (!box) return;
  try {
    const d = await api('/health');
    const ver = (d && d.version) || '?';
    const sess = (d && d.term_sessions) || 0;
    const need = d && (d.needs_restart === true || d.code_stale === true);
    box.innerHTML = '版本 <b>' + escapeHtml(String(ver)) + '</b> · 活会话 <b>' + sess +
      '</b> · 代码 <b>' + (need ? '待重启生效' : '已同步') + '</b>';
  } catch (e) {
    box.textContent = '读不到 /health（服务可能正在重启）';
  }
}

/* 设置→关机页：显示本机当前活会话与版本（与重启页同源 /health）。
   关机不可逆 ⇒ 不做轮询恢复；下发成功后就地提示页面即将失联。 */
async function settingsShutdownStatus() {
  const box = $('shutdownStatus');
  if (!box) return;
  try {
    const d = await api('/health');
    const ver = (d && d.version) || '?';
    const sess = (d && d.term_sessions) || 0;
    box.innerHTML = '版本 <b>' + escapeHtml(String(ver)) + '</b> · 活会话 <b>' + sess +
      '</b> · 关机后本机断电，需现场开机';
  } catch (e) {
    box.textContent = '读不到 /health（服务可能已停止）';
  }
}

async function shutdownHost(btn) {
  const inp = $('shutdownConfirm');
  if (!inp || String(inp.value || '').trim() !== '关机') {
    toast('请先在确认框输入「关机」', 'err');
    if (inp) inp.focus();
    return;
  }
  const post = (force) => api('/api/system/shutdown?confirm=poweroff' + (force ? '&force=1' : ''),
                              { method: 'POST' });
  try {
    try { await post(false); }
    catch (e) {
      if (e.http !== 409) throw e;
      const n = (e.payload && e.payload.detail && e.payload.detail.term_sessions) || '?';
      if (!confirm('当前有 ' + n + ' 个终端会话在跑。关机会中断它们并彻底关闭本机，且无法从页面重新开机。确认关机？')) {
        return;
      }
      await post(true);
    }
  } catch (e) {
    toast('关机请求失败：' + e.message, 'err');
    return;
  }
  toast('关机指令已下发，本机将在数秒内断电', 'ok');
  if (btn) { btn.disabled = true; btn.textContent = '关机中…'; }
  if (inp) inp.disabled = true;
  const box = $('shutdownStatus');
  if (box) box.textContent = '已下发 poweroff；页面即将失联。';
}

/* 模型层情报（rt_state）→ 短标。它只影响副标文案，永远不影响「可用」。 */
const RT_LABELS = {
  answered: '已应答', blocked_by_account: '额度/登录', rate_limited: '上游限流',
  model_unsupported: '模型标识', timeout: '应答超时', probe_rejected: '探针缺陷',
  no_output: '无输出', skipped: '未实测'
};
/* ── P1-20（2026-09-30）：全站唯一「这个 Agent 到底算不算异常」判据 ────────────
   修的是**口径打架**：同一份 /api/agents 数据，四处各判各的 ——
     顶栏可用数   a.attested === true          （10/10）
     卡片标签     a.verdict === 'usable'        （6/10）
     异常计数     a.status === 'error'          （恒为 0：vitals 从不把 status 打成 error）
     导航排序     NAV_RANK[a.status]
   用户看到的现象是「顶栏说 10 个可用，列表里有 4 个标着别的东西，异常数永远是 0」，
   而 0 是**结构性假象**（判据取了一个永远不取该值的字段），不是「真没异常」。

   口径按证据强度排，只认 vitals 的实测结论：
     usable   实测通过                       → 正常
     broken   启动异常（实测起不来）           → 异常
     其余     账号受限/未运行/未安装/待体检   → 都不是「异常」，各自保留原标签
   非 agent 类型（网关/服务/工具/记忆）不参与这套裁决：它们的 status 由 systemd
   与 docker 判定，与 vitals 的 agent 结论不是一回事，混进来会把「服务没起」算成 agent 异常。 */
function agentHealth(a) {
  if (!a || a.kind !== 'agent') return { bad: false, verdict: a ? a.verdict : null };
  const v = a.verdict;
  return { bad: v === 'broken', verdict: v || null };
}
/** 异常 Agent 的唯一计数口径：顶栏异常块与首页摘要都调它，不允许各自 filter。 */
function countBadAgents(list) {
  return (list || []).filter(a => agentHealth(a).bad).length;
}

function seatStateOf(a) {
  /* 生死只看 verdict（能否打开窗口 + 能否自检）。额度/限流/超时是账号与上游条件，
     不配把菱形打成「异常」—— 那正是上一版误伤 claude/jcode/grok 的地方。 */
  if (a.kind === 'agent' && a.verdict === 'broken')
    return 'error';
  return a.status === 'running' ? 'running' : (a.status === 'installed' ? 'installed' : (a.status === 'error' ? 'error' : 'stopped'));
}
const SEAT_LABELS = { running: '在线', installed: '可启动', stopped: '离线', error: '异常' };
/* 判定结果给人看的短标：宁可短句，详情进 tooltip 与详情抽屉 */
const VERDICT_LABELS = { usable: '可用', blocked_by_account: '账号受限', broken: '启动异常',
                         stopped: '未运行', not_installed: '未安装', pending: '待体检',
                         unknown: '未判定' };
function seatLabelOf(a) {
  const st = seatStateOf(a);
  // 只有真跑通过应答（或自有端点在应声）才叫「可用」；仅自检正常 → 「未见异常」
  if (a.kind === 'agent' && a.verdict === 'usable') {
    const base = a.attested === false ? '未见异常' : '可用';
    // 模型层有情况就在标签里带一句，但底色仍是正常态（不是异常）
    const r = RT_LABELS[a.rt_state];
    return (a.rt_state && a.rt_state !== 'answered' && r) ? base + '·' + r : base;
  }
  if (a.kind === 'agent' && a.verdict && a.verdict !== 'stopped' && VERDICT_LABELS[a.verdict])
    return VERDICT_LABELS[a.verdict];
  return SEAT_LABELS[st];
}




function showDetail(id) {
  const a = AGENTS.find(x => x.id === id);
  if (!a) return;
  bindDetailDelegation();
  $('detailTitle').textContent = a.name + '（' + (a.type || a.kind || '-') + ' · ' + a.status + '）';
  const rows = [['endpoint', a.endpoint], ['config_path', a.config_path], ['working_dir', a.working_dir], ['description', a.description]];
  let html = rows.filter(([, v]) => v).map(([k, v]) =>
    '<div style="margin:6px 0"><div class="hint">' + k + '</div>' +
    '<div style="font-family:var(--font-mono);font-size:var(--fs-sm);word-break:break-all;color:var(--text-1)">' + escapeHtml(v) + '</div></div>').join('');
  const es = a.entries || [];
  /* vitals 台账：判定是什么、凭什么判的、什么时候判的 —— 可审计，不只是个颜色 */  if (a.kind === 'agent' && a.verdict) {
    html += '<div class="hint" style="margin:10px 0 4px">可用性判定</div>' +
      '<div style="font-size:var(--fs-sm);color:var(--text-1)">' +
      escapeHtml(VERDICT_LABELS[a.verdict] || a.verdict) +
      ' （来源 ' + escapeHtml(a.verdict_source || '-') +
      (a.verdict_confidence != null ? '，置信 ' + a.verdict_confidence.toFixed(2) : '') + '）</div>' +
      '<div class="hint" style="margin-top:2px">' + escapeHtml(a.verdict_reason || '') + '</div>' +
      '<div class="hint" style="margin-top:2px">模型层：' +
      escapeHtml(RT_LABELS[a.rt_state] || a.rt_state || '未实测') +
      (a.rt_model ? '（模型 ' + escapeHtml(a.rt_model) + '）' : '') +
      (a.rt_note ? '<div style="font-family:var(--font-mono);font-size:11px;color:var(--text-3);word-break:break-all;margin-top:2px">' + escapeHtml(a.rt_note) + '</div>' : '') +
      '</div>' +
      '<div class="hint" style="margin-top:2px">' +
      '<button class="act-btn" style="display:inline-block;padding:2px 8px" ' +
      'data-sk-verify="' + escapeHtml(a.id) + '" ' +
      'title="跑一次真实请求（耗 token，只出模型层情报，不改可用性结论）">实测应答</button>' +
      (a.verdict_at ? ' 上次 ' + escapeHtml(String(a.verdict_at).slice(0, 19).replace('T', ' ')) + 'Z' : '') +
      '</div>';
  }
  html += '<div class="hint" style="margin:10px 0 4px">entries</div>' +
    (es.length ? es.map(e => '<span class="tag agent" style="display:inline-block;margin:2px 4px 2px 0;max-width:100%;overflow-wrap:anywhere">' +
      escapeHtml(e.type) + (e.url ? ': ' + escapeHtml(e.url) : '') + '</span>').join('') : '<span class="hint">无</span>');
  $('detailBody').innerHTML = html || '<span class="hint">无附加信息</span>';
  openOverlay('detailDrawer');
  /* v0.13.29：claude 实体的详情抽屉追加「CloudCLI 项目」面板——用户核心诉求
     「加载本机所有项目、精确显示名称、点击快速开始」。列表直读 auth.db 与
     cloudcli 服务活死解耦；点「开始会话」走 cloudcliStart（04 分片）。 */
  if (id === 'claude' && typeof loadCloudcliProjects === 'function') loadCloudcliProjects();
}
function closeDetail() { closeOverlay('detailDrawer'); }

/* v0.13.131（PT-20261019-02）：详情抽屉里的动作按钮改 data-* + 委托。
 *
 * 原形态 `onclick="verifyAgent(<jsStr(id)>)"`：jsStr 产出**双引号**字面量，
 * 嵌在双引号界定的属性里会被 HTML 解析器提前截断成 `verifyAgent(` ⇒
 * 点击静默 SyntaxError（v0.13.59 起 19 天，静态闸门看不出来）。
 * data-* 值走 escapeHtml（`"` → `&quot;`），dataset 读回原值，任意 id 都不断属性。
 *
 * 一个容器两处受益：#1 verifyAgent（showDetail 渲染）与 #4 cloudcliStart
 * （04 分片 loadCloudcliProjects 也渲染进 #detailBody）共用这一个监听。
 * #detailBody 是静态元素，抽屉多次 innerHTML 重写不掉监听；marker 防重复挂。
 */
function bindDetailDelegation() {
  const el = $('detailBody');
  if (!el || el.__detailDeleg) return;
  el.__detailDeleg = true;
  el.addEventListener('click', e => {
    const v = e.target.closest('[data-sk-verify]');
    if (v && el.contains(v)) {
      e.stopPropagation();
      verifyAgent(v.dataset.skVerify || '');
      return;
    }
    const c = e.target.closest('[data-sk-ccstart]');
    if (c && el.contains(c)) {
      e.stopPropagation();
      cloudcliStart(c.dataset.skCcstart || '');
    }
  });
}

/* L4 体检：让 hub 现场跑一次真实一次性请求（耗 token、冷启动可近 60s），完事刷列表 */
async function verifyAgent(id) {
  toast('体检 ' + id + '：正在跑真实请求（模型层实测，最长 40s）…');
  try {
    const d = await api('/api/agents/' + encodeURIComponent(id) + '/verify', { method: 'POST' });
    const ev = d.evidence || {};
    const rts = (d.rt_state || (d.evidence || {}).rt_state || 'skipped');
    toast(id + ' → ' + (VERDICT_LABELS[d.verdict] || d.verdict) +
      '｜模型层 ' + (RT_LABELS[rts] || rts),
      d.verdict === 'usable' ? 'ok' : 'err');
    await loadAgents();
    showDetail(id);
  } catch (e) { toast('体检失败：' + e.message, 'err'); }
}

/* ── 设置（2026-11-07 C 档：全站单一认证面 = 用户名+密码登录）──
   三个子页（模型 / GitHub / 认证状态）是 main 里的 section.page，由左侧「设置」
   手风琴组切换 —— 入口走 data-sys ⇒ 委托 ⇒ go(page)。
   HUB_PASSCODE / TERM_TOKEN 两套共享口令已废弃，写端点由 writeauth.write_gate
   登录闸门保护，浏览器请求自带 HttpOnly 会话 Cookie，不再收任何口令。 */


/* ── 设置（2026-11-20）──────────────────────────────────────────────
   设置→模型页已于 2026-11-17 删除；本文件的 SET_AGENTS 只剩一个消费点：
   终端模型选择器读它的 value_prefix（opencode 用 ccr/ 前缀）。 */
let SET_AGENTS = [];          // /api/settings/models 的 agents 段

/* 设置页 id —— 委托与 go() 懒加载共用这一份清单，别再各处写字面量 */
const SET_PAGE_IDS = ['page-settings-github',
                      'page-settings-logs', 'page-settings-users', 'page-settings-modelcalls', 'page-settings-restart',
                      'page-settings-shutdown'];   // 重启/关机页手动触发 /api/system/*

/* 2026-11-17：设置→模型页删除后，SET_AGENTS 的加载从页面解耦到启动链路。
   终端模型选择器读它的 value_prefix（opencode 用 ccr/ 前缀），这是唯一仍在的消费点。 */
let setAgentsLoading = null;
async function loadSetAgents(force) {
  if (setAgentsLoading && !force) return setAgentsLoading;
  setAgentsLoading = (async () => {
    try {
      const d = await api('/api/settings/models');
      SET_AGENTS = d.agents || [];
    } catch (e) { /* 终端 value_prefix 取不到时按空串兜底，不阻断启动 */ }
  })();
  return setAgentsLoading;
}



/* v0.13.85：漂移体检结果必须**在页面上出现**。
   此前 /api/settings/models 一直在算 drift（后端 drift_report），前端却一个字都没渲染
   ⇒ 「网关/客户端改写 agent 的 env 模型」这类问题在界面上完全不可见，
   与"体检全绿"无从区分。这里把它摆到明面上；只读，不提供写回按钮
   （写回属共享配置写入，走既有的 repair_drift + 用户授权，不在本页扩张）。 */






/* ── 模型计费标记（判定在后端 `api_models.model_billing`，这里只渲染）──
   为什么要有：CCR 清单里免费与付费混在同一个 vendor 分组里，
   `alibaba/qwen3.8-max` 与 `openrouter/nvidia/nemotron-3.5-lightning:free`
   在下拉里长得一模一样，选错就是真扣费。后端给 `billing` 字段，这里只负责
   **让它可见**并在落到付费档时挡一次确认。
   ⚠ 缺 `billing` 字段（旧后端 / 旧缓存串）时按付费处理 —— 宁可多问一次。 */
function modelIsFree(m) { return !!m && m.billing === 'free'; }
function modelBillingTag(m) { return modelIsFree(m) ? '免费' : '付费'; }
function modelOptionLabel(mid, m) {
  const base = (m && m.name && m.name !== mid) ? (mid + ' — ' + m.name) : mid;
  return '[' + modelBillingTag(m) + '] ' + base;
}
/* 付费确认：**同一个模型 ID 只问一次**（记住答案，不每次弹）。
   不用自定义浮层：这里只需要一个是/否，原生 confirm 不引入第二套浮层状态，
   手机端也是系统弹窗 —— 是 §4.2「浮层唯一性」成本最低的满足方式。
   confirmFn 可注入：闸门在 node 里跑，不需要 DOM。 */
function modelConfirmPaid(mid, m, confirmFn) {
  if (!mid || modelIsFree(m)) return true;
  const key = 'hub.paidack.' + mid;
  if (lsGet(key) === '1') return true;
  const ask = confirmFn || (typeof window !== 'undefined' && window.confirm
    ? function (t) { return window.confirm(t); }
    : null);
  if (!ask) return true;          // 宿主没有弹窗能力时不阻塞（标记仍然可见）
  const yes = ask(mid + '\n\n按量计费，使用会计入账单（可能扣费）。确认使用？');
  if (yes) lsSet(key, '1');
  return !!yes;
}



/* v0.13.86：下拉下方的一行口径说明。存在的理由：write_mode 的三类语义里，
   只有 argv 型（claude 之外那些「无配置文件可落」的）需要提醒"只影响 hub 拉起的会话"；
   native 型（qoder）必须说清"CCR 模型不写进该字段、只经 --model 注入"，
   否则用户会以为选了原生名就等于把 qoder 接到了 CCR 上。 */
/* 从 select 的**值**反查模型元数据。
   为什么单独成函数：设置页与对话页两个下拉的 value 形状不同（opencode 带
   `ccr/` 前缀），而「值 → 模型」这一步一旦两边各写一遍就会漏掉前缀 ⇒
   计费标记在其中一个页面静默变成「付费」（缺 m 时按 paid 兜底）。
   返回 null = 空值（撤销项），不是错误。 */
function modelMetaFromValue(val, a, models) {
  if (!val) return null;
  const list = models || [];
  const prefix = (a && a.value_prefix) || '';
  const mid = (prefix && val.indexOf(prefix) === 0) ? val.slice(prefix.length) : val;
  let m = list.find(x => x.id === mid);
  /* 前缀兜底：`SET_AGENTS` 还没加载时前端拿不到 `value_prefix`（opencode 的
     `ccr/` 就是这么丢的），但**值一定以模型 ID 结尾**。不加这层会走向反面：
     匹配不到 ⇒ `m` 为 null ⇒ 按 paid 兜底 ⇒ 连免费模型也弹「会扣费」，
     用户会以为整个功能坏了。 */
  if (!m) m = list.find(x => val.length > x.id.length && val.endsWith('/' + x.id));
  return { id: m ? m.id : mid, m: m || null };
}




/* password 框显示/隐藏切换（GitHub PAT 等）：原生细节，只改 type 属性，不用新依赖 */
function passEye(btn, id) {
  const inp = $(id);
  if (!inp) return;
  inp.type = inp.type === 'password' ? 'text' : 'password';
  btn.textContent = inp.type === 'password' ? '显示' : '隐藏';
}



/* 保存结果必须**常驻在页内**：09-27 报障「保存并不能生效」的真身是——保存其实成功
   了，但页面只闪一条 4 秒的 toast，状态行与下拉全都停在保存前的样子，用户据此判定
   没生效。所以成功要把落盘清单 + 备份路径写出来，失败要把 HTTP 状态与原因写出来，
   两样都不许只靠 toast。 */






/* v0.13.164：执行逻辑自证。
   用户反复报"设置好了没用"，而页面原来只有"已生效"三个字 —— 那三个字的唯一依据是
   HTTP 200。现在把四条判据（落点/清单/注入/通道）逐条摆出来，错了就指出哪一条错。
   live=true 会真打一次网关（付费模型计费）。 */




/* 状态行渲染的**唯一出口**（选 agent 时与保存后刷新都走它，别各写一份文案）：
   v0.13.85 起把「这个 agent 的模型字段认什么」写进来；v0.13.164 再把
   「实际会追加的命令」（grok 注入的是 ccr-hub 而不是模型 ID）与「会失效的风险」摆出来。 */




/* ── 撤销上一次保存（v0.13.181，借 magpie 的 disconnect 语义）────────────
   为什么要这个：落盘前有备份，但回滚要人自己去目录里挑 .bak、判断哪份对、
   再手工 cp —— 手机上根本做不了。后端把「刚写的那次」记在 model_writes 表里，
   这里一键还原（还原前它还会再备份一次当前状态，撤错了还能再撤回去）。
   破坏性动作 ⇒ 必须 confirm。 */




/* ── 设置 → GitHub 子菜单（v0.13.42）──────────────────────────────────────
   把原来写死在 githubprojects.py 里的三样东西（API 基址 / token 文件 / 克隆落点）
   变成运行时可配。三条纪律与模型页同源：
     ① 不新增浮层（第三个设置页，与模型页并列在 main 里）；
     ② 按钮一律 data-settings-act 走同一委托，无 inline onclick；
     ③ key 是**只写**字段：页面只显示掩码与来源，输入框留空 = 不改动（清除走按钮）。
   读取顺序 Hub 设置 → 环境变量 → 内置默认，改完即时生效（服务端每次现读）。 */
let GH_VIEW = null;                 // GET /api/settings/github 的现值

async function settingsGithubLoad(force) {
  try {
    GH_VIEW = await api('/api/settings/github');
  } catch (e) {
    const st = $('ghStatus');
    if (st) { st.style.display = ''; st.textContent = 'GitHub 设置加载失败：' + e.message; }
    return;
  }
  const v = GH_VIEW || {};
  const put = (id, val) => { const el = $(id); if (el && (force || !el.value)) el.value = val || ''; };
  put('ghApiBase', v.api_base);
  put('ghGitHost', v.git_host);
  put('ghOwner', v.owner);
  put('ghCloneBase', v.clone_base);
  const src = v.sources || {};
  const srcLabel = { db: '本页设置', env: '环境变量', default: '内置默认' };
  const stamp = (id, key) => { const el = $(id); if (el) el.textContent = '（' + (srcLabel[src[key]] || '内置默认') + '）'; };
  stamp('ghApiBaseSrc', 'api_base');
  stamp('ghGitHostSrc', 'git_host');
  stamp('ghCloneBaseSrc', 'clone_base');
  const t = v.token || {};
  const ts = $('ghTokenState');
  if (ts) ts.textContent = t.set ? ('已设置 ' + (t.mask || '') + ' · ' + (t.type || '') + ' · 来源 ' +
    (srcLabel[t.source] || t.source || '?')) : '未设置';
  await settingsGithubSources();
  settingsGithubStatus();
}

function settingsGithubStatus(note) {
  const box = $('ghStatus');
  if (!box || !GH_VIEW) return;
  const v = GH_VIEW;
  const L = v.list || {};
  const rows = [
    ['远程地址', v.api_base],
    ['Git 主机', v.git_host || '（按地址派生）'],
    ['归属', v.owner || '（当前账号全部）'],
    ['克隆落点', v.clone_base + (v.clone_base_exists ? '' : '（尚不存在，首次克隆时创建）')],
    ['key', (v.token && v.token.set) ? ((v.token.mask || '') + ' · ' + (v.token.type || '') +
      ' · 来源 ' + (v.token.source || '?')) : '未设置'],
    ['远端清单', L.count + ' 个仓库' + (L.cached ? '（缓存 ' + L.age_s + 's，点刷新重拉）' : '（未拉取）')],
  ];
  box.innerHTML = rows.map(r => '<div><span class="k">' + escapeHtml(r[0]) + '：</span>' +
    '<span class="v">' + escapeHtml(r[1]) + '</span></div>').join('') +
    (note ? '<div style="margin-top:6px">' + escapeHtml(note) + '</div>' : '');
  box.style.display = '';
}

/* ── 仓库源列表（v0.13.197）：设置页维护，项目页按源分组 ──────────────── */
var GH_SOURCES = [];
/* v0.13.198：源以标签页并列（tab 名＝归属账号，如 gztxt），点一个看一个；
   状态只存内存（偏好不改交互分支，见 AGENTS.md 4.1 ⑤）。 */
var ghSrcTab = '';

async function settingsGithubSources() {
  try {
    const d = await api('/api/settings/github/sources');
    GH_SOURCES = (d && d.sources) || [];
  } catch (e) {
    GH_SOURCES = [];
  }
  ghRenderSources();
}

function ghSourceTabName(s) {
  return (s && (s.owner || s.label || s.git_host)) || '默认';
}

function settingsGithubSourceTab(sid) {
  ghSrcTab = sid || '';
  ghRenderSources();
}

function ghRenderSources() {
  const tabs = $('ghSrcTabs');
  const box = $('ghSrcList');
  if (!box) return;
  if (!GH_SOURCES.length) {
    if (tabs) { tabs.innerHTML = ''; tabs.style.display = 'none'; }
    box.innerHTML = '<div class="v">（还没有仓库源：上面添加一条，或保存「远程 / 归属」后会自动生成一条默认源）</div>';
    box.style.display = '';
    return;
  }
  if (!ghSrcTab || !GH_SOURCES.some(s => s.id === ghSrcTab)) ghSrcTab = GH_SOURCES[0].id;
  if (tabs) {
    tabs.innerHTML = GH_SOURCES.map(s =>
      '<button type="button" class="tab" role="tab" data-settings-act="gh-src-tab" data-sid="' +
      escapeHtml(s.id) + '" aria-selected="' + (s.id === ghSrcTab ? 'true' : 'false') + '">' +
      escapeHtml(ghSourceTabName(s)) +
      '<span class="n">' + (s.repo_count || 0) + '</span>' +
      (s.enabled ? '' : '<span class="n">停用</span>') + '</button>').join('');
    tabs.style.display = '';
  }
  const s = GH_SOURCES.filter(x => x.id === ghSrcTab)[0] || GH_SOURCES[0];
  box.innerHTML = '<div class="set-diff-row">' +
    '<div class="k">' + escapeHtml(s.label || s.owner || s.git_host || '') + '</div>' +
    '<div class="v">' + escapeHtml(s.api_base || '') +
    (s.owner ? ' · ' + escapeHtml(s.owner) : ' · 当前 key 可见全部') +
    ' · ' + (s.repo_count || 0) + ' 仓' +
    (s.enabled ? '' : ' · 已停用') +
    (s.last_error ? ' · ⚠ ' + escapeHtml(s.last_error) : '') + '</div>' +
    '<button class="btn ghost sm" data-settings-act="gh-src-toggle" data-sid="' +
    escapeHtml(s.id) + '">' + (s.enabled ? '停用' : '启用') + '</button>' +
    '<button class="btn ghost sm" data-settings-act="gh-src-del" data-sid="' +
    escapeHtml(s.id) + '">删除</button></div>';
  box.style.display = '';
}

async function settingsGithubSourceAdd() {
  const el = $('ghSrcInput');
  const val = el ? el.value.trim() : '';
  if (!val) { toast('先填账号或地址', 'err'); return; }
  try {
    const d = await ghPost('/api/settings/github/sources', { value: val });
    if (el) el.value = '';
    await settingsGithubSources();
    await settingsGithubLoad(true);
    toast(d.deduped ? '这个源已经存在' : ('已添加仓库源' + (d.note ? '：' + d.note : '')), 'ok');
  } catch (e) {
    toast('添加失败：' + e.message, 'err');
  }
}

async function settingsGithubSourceToggle(sid, on) {
  try {
    await api('/api/settings/github/sources/' + encodeURIComponent(sid), {
      method: 'PATCH', body: JSON.stringify({ enabled: !!on }) });
    await settingsGithubSources();
    await settingsGithubLoad(true);
    toast(on ? '已启用该源' : '已停用该源', 'ok');
  } catch (e) {
    toast('切换失败：' + e.message, 'err');
  }
}

async function settingsGithubSourceDel(sid) {
  if (!confirm('删除这个仓库源？（只影响本页清单，不删本地仓库、不删 key）')) return;
  try {
    await api('/api/settings/github/sources/' + encodeURIComponent(sid), { method: 'DELETE' });
    await settingsGithubSources();
    await settingsGithubLoad(true);
    toast('已删除仓库源', 'ok');
  } catch (e) {
    toast('删除失败：' + e.message, 'err');
  }
}

function ghPayload(extra) {
  const v = (id) => { const el = $(id); return el ? el.value.trim() : ''; };
  const p = { api_base: v('ghApiBase'), git_host: v('ghGitHost'), owner: v('ghOwner'),
    clone_base: v('ghCloneBase') };
  const tok = v('ghToken');
  if (tok) p.token = tok;                     // 留空 = 不改动
  if ($('ghWriteFiles') && $('ghWriteFiles').checked) p.write_files = true;
  return Object.assign(p, extra || {});
}

/* 2026-11-07 C 档：错误直接呈现，不再有任何口令输入环节。 */
function ghRenderError(prefix, e) {
  const box = $('ghStatus');
  if (!box) return;
  box.innerHTML = '<div class="v">' + escapeHtml(prefix + '：' + (e.message || String(e))) +
    (e.http ? '（HTTP ' + escapeHtml(String(e.http)) + '）' : '') + '</div>';
  box.style.display = '';
}


function ghPost(path, body) {
  /* 2026-11-07 C 档：四个写端点走 write_gate 登录闸门，请求自带 HttpOnly Cookie。 */
  return api(path, { method: 'POST', noToken: true,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body) });
}

async function settingsGithubTest() {
  const p = ghPayload({ api_base: $('ghApiBase').value.trim() || undefined });
  try {
    const d = await ghPost('/api/settings/github/test', p);
    if (!d.ok) return settingsGithubStatus('试连失败：' + (d.error || '未知'));
    const rate = d.rate || {};
    settingsGithubStatus('试连成功：' + (d.login || '?') + ' · key ' + (d.token_type || '') +
      ' ' + (d.token_mask || '') + ' · 配额 ' + (rate.remaining === undefined ? '?' :
        rate.remaining + '/' + rate.limit) + ' · 列仓库 ' + (d.repo_probe && d.repo_probe.ok ? '可用' : '不可用') +
      ' · ' + (d.took_ms || 0) + 'ms');
  } catch (e) {
    toast('试连失败：' + e.message, 'err');
  }
}

async function settingsGithubApply() {
  const p = ghPayload({});
  try {
    const d = await ghPost('/api/settings/github/apply', p);
    const box = $('ghDiff');
    if (box) {
      const ch = d.changes || [], fw = d.files_written || [];
      box.innerHTML = '<div class="set-diff"><div class="set-diff-hd">已保存 ' + ch.length +
        ' 项' + (fw.length ? '（回写 ' + fw.length + ' 个文件）' : '（仅 Hub 侧，未落文件）') + '</div>' +
        ch.map(c => '<div class="set-diff-row"><div class="k">' + escapeHtml(c.key) + '</div>' +
          '<div class="v">' + escapeHtml(c.from) + ' → ' + escapeHtml(c.to) + '</div></div>').join('') +
        (d.backups || []).map(b => '<div class="set-diff-row"><div class="v">备份 ' +
          escapeHtml(b) + '</div></div>').join('') + '</div>';
      box.style.display = '';
    }
    $('ghToken').value = '';
    await settingsGithubLoad(true);
    toast('GitHub 设置已保存（' + (d.applied || []).join('、') + '）', 'ok');
  } catch (e) {
    toast('保存失败：' + e.message, 'err');
  }
}

async function settingsGithubClear() {
  if (!confirm('清除 Hub 侧的 GitHub 设置（地址/key/归属/落点），回落到环境变量与内置默认？')) return;
  try {
    const d = await ghPost('/api/settings/github/clear', {});
    await settingsGithubLoad(true);
    toast('已清除：' + ((d.cleared || []).join('、') || '（本来就是空的）'), 'ok');
  } catch (e) {
    toast('清除失败：' + e.message, 'err');
  }
}

async function settingsGithubRefresh() {
  try {
    const d = await ghPost('/api/settings/github/refresh', {});
    await settingsGithubLoad(true);
    if (d.errors && d.errors.length) toast('重拉完成但有告警：' + d.errors[0], 'err');
    else toast('已重拉远端清单：' + d.count + ' 个仓库', 'ok');
  } catch (e) {
    toast('刷新失败：' + e.message, 'err');
  }
}

/* ── 设置 → 日志子菜单（v0.13.46）────────────────────────────────────────
   数据源 GET /api/hublog：journald 服务日志 + profile_events 操作事件，合并按时间倒序。
   三条纪律与另三个设置页同源：① 无浮层（正文出页，筛选控件全在页内）；
   ② 按钮一律 data-settings-act 走同一委托，无 inline onclick；
   ③ **鉴权失败不弹 prompt**（手机/APP WebView 吞弹窗 ⇒ 点了没反应）：原因写进页内 #logStats。
   2026-11-07 C 档：读端点身份就是会话 Cookie（api() 同源自动带），不再拼 x-hub-token、
   不再二次输入口令；未登录 401 时提示重新登录。
   var 声明而非 let：go()（06 分片顶层就会跑）可能经 settingsLogsLoad 读到它，
   与 setGithubPageLoaded 同一条 TDZ 纪律。 */
var LOG_LAST = null;      // 最近一次结果：复制/导出复用，不再为同一次查看打两次后端
var logPage = 0;          // Task11 日志分页（JS 变量，每页 100 行）
var logQTimer = null;
function logQDebounced() {
  if (logQTimer) clearTimeout(logQTimer);
  logQTimer = setTimeout(function () { logPage = 0; settingsLogsLoad(); }, 300);
}
function logPageGo(d) {
  logPage = Math.max(0, logPage + d);
  if (LOG_LAST) settingsLogsRender(LOG_LAST);
}

function settingsLogsParams() {
  const p = new URLSearchParams();
  const v = id => { const el = $(id); return el && el.value ? el.value : ''; };
  if (v('logSource')) p.set('source', v('logSource'));
  if (v('logLevel')) p.set('level', v('logLevel'));
  if (v('logWindow')) p.set('window', v('logWindow'));
  if (v('logQ')) p.set('q', v('logQ'));
  if (v('logSubject')) p.set('subject', v('logSubject'));
  p.set('limit', '200');
  return p;
}

/* ── 用户授权面板（2026-11-07；2026-11-08 UI 收口）──
   读 /api/users 渲染；非 admin 只渲染自己的概览。写操作需 admin，被后端 403 时
   由模态内错误位说明原因。
   浮层：登记进 OVERLAY_IDS，复用 openOverlay/closeOverlay 唯一入口（§4.2 三条）；
   本页所有弹窗走 openUserModal 一个出口，不再用原生 prompt/confirm。 */
const USERS_MODAL_ID = 'usersModal';
let _usersCache = null;
let _usersModalCfg = null;
let _usersModalOpenedAt = 0;

/* 本页唯一浮层出口：表单 / 确认 / 结果三种形态共用一个壳。
   cfg = { title, fields?, text?, confirmText?, danger?, onSubmit? }
     fields: [{id,label,type?,placeholder?,value?,required?,min?,help?,autocomplete?}]
     onSubmit(vals, m, setErr) → Promise；resolve 即关闭，抛错则把 message 写进错误位；
       返回 false 表示调用方已自行接管（例如切到结果态），不自动关闭。
     confirmText 为空且无 onSubmit ⇒ 结果态（只留「关闭」）。 */
function openUserModal(cfg) {
  let m = $(USERS_MODAL_ID);
  if (!m) {
    m = document.createElement('div');
    m.id = USERS_MODAL_ID;
    m.className = 'modal-mask';
    m.style.zIndex = '95';        // 高于抽屉(60)，与 #tokenModal 同档
    m.innerHTML =
      '<div class="modal" role="dialog" aria-modal="true" aria-labelledby="usersModalTitle">' +
      '<h3 id="usersModalTitle"></h3>' +
      '<div id="usersModalBd"></div>' +
      '<div id="usersModalErr" class="hint" role="status" style="color:var(--danger-text);min-height:16px;margin:4px 0"></div>' +
      '<div class="row" style="justify-content:flex-end;margin-top:10px">' +
      '<button class="btn ghost" data-ux-close>取消</button>' +
      '<button class="btn" data-ux-ok></button></div></div>';
    document.body.appendChild(m);
    let downOnMask = false;
    m.addEventListener('pointerdown', e => { downOnMask = (e.target === m); });
    m.addEventListener('click', e => {
      if (e.target !== m || !downOnMask) return;
      downOnMask = false;
      if (Date.now() - _usersModalOpenedAt < 400) return;   // 幽灵点击守卫（照 03:1157）
      closeUserModal();
    });
    m.querySelector('[data-ux-close]').addEventListener('click', () => closeUserModal());
    m.querySelector('[data-ux-ok]').addEventListener('click', () => _usersModalSubmit());
    m.addEventListener('keydown', e => {
      if (e.key === 'Escape') { e.stopPropagation(); closeUserModal(); }
      else if (e.key === 'Enter' && e.target.tagName === 'INPUT') { e.preventDefault(); _usersModalSubmit(); }
    });
    /* 菜单授权树的组头/叶子联动：整个弹窗只此一个 change 监听点。 */
    m.querySelector('#usersModalBd').addEventListener('change', _usersTreeCascade);
  }
  const bd = m.querySelector('#usersModalBd');
  const fields = cfg.fields || [];
  m.querySelector('#usersModalTitle').textContent = cfg.title || '';
  m.querySelector('#usersModalErr').textContent = '';
  bd.innerHTML = (cfg.text || '') + fields.map(f =>
    '<div class="row" style="align-items:center">' +
    '<label for="uf-' + f.id + '" style="min-width:100px;font-size:var(--fs-sm);color:var(--text-2)">' + escapeHtml(f.label) + '</label>' +
    /* input 作为 flex item 默认 min-width:auto，会顶住固有宽度把窄屏 .modal 撑出边
       （375 实测 input 右缘 364 > 模态 360）；min-width:0 才让 .row input{flex:1} 真收缩。 */
    '<input id="uf-' + f.id + '" type="' + (f.type || 'text') + '"' +
    (f.type === 'checkbox' ? ' style="flex:0 0 auto;width:auto"' : ' style="min-width:0"') + '></div>' +
    (f.help ? '<div class="hint" style="margin:-4px 0 8px 108px">' + escapeHtml(f.help) + '</div>' : '')
  ).join('');
  fields.forEach(f => {
    const el = bd.querySelector('#uf-' + f.id);
    if (!el) return;
    if (f.placeholder) el.placeholder = f.placeholder;
    if (f.value != null) el.value = f.value;
    if (f.autocomplete) el.autocomplete = f.autocomplete;
  });
  const ok = m.querySelector('[data-ux-ok]');
  const cancel = m.querySelector('[data-ux-close]');
  const result = !cfg.onSubmit;
  ok.style.display = result ? 'none' : '';
  ok.disabled = false;
  ok.textContent = cfg.confirmText || '确认';
  ok.className = 'btn' + (cfg.danger ? ' danger' : '');
  cancel.textContent = result ? '关闭' : '取消';
  _usersModalCfg = cfg;
  _usersModalOpenedAt = Date.now();
  openOverlay(USERS_MODAL_ID);      // 唯一入口：清其它浮层 + inert + 焦点 + 遮罩
  if (!result) setTimeout(() => { const f = bd.querySelector('input'); if (f) f.focus(); }, 30);
}
function closeUserModal() {
  closeOverlay(USERS_MODAL_ID);
  _usersModalCfg = null;
}
async function _usersModalSubmit() {
  const cfg = _usersModalCfg;
  if (!cfg || !cfg.onSubmit) return;
  const m = $(USERS_MODAL_ID);
  if (!m) return;
  const err = m.querySelector('#usersModalErr');
  const ok = m.querySelector('[data-ux-ok]');
  const vals = {};
  (cfg.fields || []).forEach(f => {
    const el = m.querySelector('#uf-' + f.id);
    vals[f.id] = el ? (el.value || '').trim() : '';
  });
  for (const f of (cfg.fields || [])) {
    if (f.required && !vals[f.id]) { err.textContent = '请填写「' + f.label + '」'; return; }
    if (f.min && vals[f.id].length < f.min) { err.textContent = '「' + f.label + '」至少 ' + f.min + ' 位'; return; }
  }
  ok.disabled = true;
  err.textContent = '处理中…';
  try {
    const r = await cfg.onSubmit(vals, m, s => { err.textContent = s; });
    if (r === false) return;      // 调用方已切到结果态，别把新弹窗关掉
    closeUserModal();
  } catch (e) {
    err.textContent = (e && e.message) || '操作失败，请重试';
    ok.disabled = false;
  }
}

async function usersPanelLoad() {
  const box = $('usersPanel');
  if (!box) return;
  if (!boxBusy('usersPanel', '正在加载用户')) return;
  try {
    const d = await api('/api/users');
    _usersCache = d;
    usersPanelRender(d);
  } catch (e) {
    box.innerHTML = '<div class="hint" style="color:var(--danger-text)">加载失败：' +
      escapeHtml(e.message) + '。请检查网络后重试。' +
      ' <button class="btn sm" data-settings-act="users-load">重试</button></div>';
  }
}
function usersPanelRender(d) {
  const box = $('usersPanel');
  if (!box) return;
  if (!d.rows || !d.rows.length) {
    box.innerHTML = '<div class="hint">还没有用户。点「新建用户」创建第一个（仅管理员可操作）。</div>';
    return;
  }
  const isAdmin = !!d.admin;
  const meName = String(lsGet('hub.login.user') || '').trim();
  const btn = (act, name, label, cls) =>
    '<button class="btn xs ghost' + (cls ? ' ' + cls : '') + '" data-uact="' + act + '" data-uname="' +
    escapeHtml(name) + '" aria-label="' + escapeHtml(label + '：' + name) + '" title="' +
    escapeHtml(label + '：' + name) + '">' + escapeHtml(label) + '</button>';
  box.innerHTML = d.rows.map(u => {
    const name = u.username;
    const ops = isAdmin
      ? btn('token', name, '签发令牌') + btn('revoke', name, '吊销令牌') +
        btn('perms', name, '编辑授权') + btn('del', name, '删除', 'danger')
      : '';
    /* 2026-11-07 用户裁定：所有用户都能改自己的密码，超管也能改自己的/替别人改。 */
    const pw = (isAdmin || meName === name) ? btn('pw', name, '修改密码') : '';
    return '<div class="sp-card" style="margin-bottom:10px">' +
      '<div class="sp-hd"><b>' + escapeHtml(name) +
      (u.is_admin ? ' <span class="hint">（管理员）</span>' : '') + '</b>' +
      '<span class="hint">' + (u.live_tokens || 0) + ' 个有效令牌 · ' +
      (u.perm_count || 0) + ' 项授权</span></div>' +
      '<div class="sp-bd" style="display:flex;gap:6px;flex-wrap:wrap">' + pw + ops + '</div></div>';
  }).join('');
  /* 卡片按钮不再逐元素绑定：统一由 settingsDelegates 的 data-* 出口接管（§4.2）。 */
}
/* 改密码：所有用户可改自己的，admin 可替别人改（2026-11-07 裁定）。
   自己改须带旧密码；改完后端会吊销该用户全部会话 ⇒ 必须明确引导重新登录，
   不让 toast 在 location.reload() 前一闪而过。 */
async function usersChangePw(name) {
  const meName = String(lsGet('hub.login.user') || '').trim();
  const isSelf = meName === name;
  const fields = [];
  if (isSelf) fields.push({ id: 'old', label: '当前密码', type: 'password',
    autocomplete: 'current-password', help: '首次设置可留空。' });
  fields.push({ id: 'np', label: '新密码', type: 'password', required: true, min: 8,
    autocomplete: 'new-password', help: '至少 8 位。' });
  fields.push({ id: 'np2', label: '确认新密码', type: 'password', required: true,
    autocomplete: 'new-password' });
  const text = isSelf ? '' :
    '<div class="hint" style="margin-bottom:10px">正在为「' + escapeHtml(name) +
    '」设置新密码，无需其原密码。</div>';
  openUserModal({
    title: isSelf ? '修改我的密码' : '设置 ' + name + ' 的密码',
    text, fields, confirmText: '保存新密码',
    onSubmit: async (v, m) => {
      if (v.np !== v.np2) throw new Error('两次输入的新密码不一致，请重新输入');
      await api('/api/users/' + encodeURIComponent(name) + '/password', {
        method: 'POST', body: JSON.stringify({ old_password: v.old || '', new_password: v.np })
      });
      if (isSelf) {
        openUserModal({
          title: '密码已更新',
          text: '<div class="hint" style="line-height:1.7">你的登录会话已失效，请用<b>新密码</b>重新登录。<br>点「重新登录」会刷新页面并清除本地登录态。</div>',
          confirmText: '重新登录',
          onSubmit: async () => {
            lsRemove('hub.login.user'); lsRemove('hub.term.token');
            location.reload();
          }
        });
        return false;             // 已切到结果态，别把新弹窗关掉
      }
      toast('已更新 ' + name + ' 的密码', 'ok');
      usersPanelLoad();
    }
  });
}
async function usersIssue(name) {
  /* P2（2026-12-08）：签发令牌时可选 scope 白名单与有效期。
   * 为什么改这里：后端 `IssueTokenIn{scopes,expires_in_days}` 已上线，但前端此前
   * 硬编码 `body: '{}'` ⇒ 实测 zzst 签发的 `api-dbf8` 落库是 scopes=NULL/expires=NULL，
   * 等于新能力对 UI 用户不存在（后端有、前端看不见 = 功能静默不可用）。
   *
   * 两个字段都留空 ⇒ 与历史行为逐字相同（全权 + 永不过期），不替用户收紧。
   * scope 清单与 `src/authz.py:SCOPES` 逐条对应；新增 scope 须同步本表（
   * `tests/test_authz_scopes.py` 只守后端，前端靠这条注释提醒）。
   */
  const SCOPE_LABELS = [
    ['hub.task.write',    '任务（起/停/重排）'],
    ['hub.agent.write',   'Agent（注册/对话/pty）'],
    ['hub.memory.write',  '记忆（L1/L2/L3）'],
    ['hub.skill.write',   '技能（调用/安装）'],
    ['hub.catalog.write', '编目/参考库/KB'],
    ['hub.mcp.write',     'MCP server 与 ACL'],
    ['hub.settings.write','设置（模型/GitHub）'],
    ['hub.ops.write',     '运维（重启/扫描/审批）'],
    ['hub.user.admin',    '用户与凭据管理'],
    ['project.read',      '项目（读取）'],
    ['project.write',     '项目（新建/修改）'],
    ['task.create',       '任务（创建）'],
    ['task.execute',      '任务（执行）'],
    ['task.approve',      '任务（审批）'],
    ['terminal.create',   '终端（新建）'],
    ['terminal.control',  '终端（输入/关闭）'],
    ['process.inspect',   '进程（查看）'],
    ['process.kill',      '进程（终止）'],
    ['memory.read',       '记忆（读取）'],
    ['memory.write',      '记忆（写入）'],
    ['memory.promote',    '记忆（提升/归档）'],
    ['knowledge.read',    '知识库（读取）'],
    ['knowledge.write',   '知识库（写入/导入）'],
    ['skill.read',        '技能（读取/调用）'],
    ['skill.install',     '技能（安装/卸载）'],
    ['mcp.read',          'MCP（读取）'],
    ['mcp.write',         'MCP（配置）'],
    ['mcp.execute',       'MCP（执行工具）'],
    ['github.read',       'GitHub（读取）'],
    ['github.write',      'GitHub（写入）'],
    ['system.admin',      '系统管理'],
  ];
  const scopeHtml = '<div class="hint" style="margin:10px 0 4px;line-height:1.7">' +
    '<b>权限范围</b>：全不勾 = 与以前一样（全权）。勾选则只能做勾上的事。</div>' +
    '<div id="uf-scopes" style="display:grid;grid-template-columns:1fr 1fr;gap:2px 12px;margin-bottom:8px">' +
    SCOPE_LABELS.map(([v, t]) =>
      '<label style="display:flex;align-items:center;gap:6px;font-size:var(--fs-sm)">' +
      '<input type="checkbox" data-scope="' + v + '" style="flex:0 0 auto">' +
      escapeHtml(t) + '</label>').join('') +
    '</div>';
  openUserModal({
    title: '签发令牌：' + name,
    text: '<div class="hint" style="line-height:1.7">将签发一枚新的访问令牌。<b>明文只显示这一次</b>，请立即复制保存。</div>' +
          scopeHtml,
    fields: [
      { id: 'expires', label: '有效期（天）', type: 'text',
        help: '留空 = 永不过期（与以前一致）；填正整数则到期自动失效。' },
    ],
    confirmText: '签发',
    onSubmit: async (v, m) => {
      const body = {};
      const picked = Array.from(m.querySelectorAll('#uf-scopes input[data-scope]:checked'))
        .map(el => el.getAttribute('data-scope'));
      if (picked.length) body.scopes = picked;
      const days = (v.expires || '').trim();
      if (days) {
        if (!/^\d+$/.test(days) || parseInt(days, 10) <= 0) {
          throw new Error('有效期必须是正整数（天数），留空表示永不过期');
        }
        body.expires_in_days = parseInt(days, 10);
      }
      const d = await api('/api/users/' + encodeURIComponent(name) + '/credentials',
        { method: 'POST', body: JSON.stringify(body) });
      if (!d.token) throw new Error(d.detail || '签发失败，请重试');
      /* 回包回显实际生效的 scopes/expires —— 让用户自己看到“到底签了什么”，
       * 而不是签完只能去库里查。两个都 null 时明确说“全权/永不过期”。 */
      const eff = [
        '<div class="hint" style="margin-top:6px">权限：' +
          (d.scopes && d.scopes.length ? escapeHtml(d.scopes.join(', ')) : '<b>全权</b>（沿用现行）') + '</div>',
        '<div class="hint">有效期：' +
          (d.expires_at ? escapeHtml(d.expires_at) : '<b>永不过期</b>') + '</div>',
      ].join('');
      openUserModal({
        title: '令牌已签发',
        text: '<div class="token-box" id="usersNewToken">' + escapeHtml(d.token) + '</div>' +
              '<div class="hint">请立即复制保存，关闭后不再显示。</div>' + eff,
        confirmText: '复制令牌',
        onSubmit: async () => {
          try { await navigator.clipboard.writeText(d.token); toast('已复制令牌', 'ok'); }
          catch (e) { throw new Error('浏览器未给剪贴板权限，请长按选中上面的令牌手动复制'); }
        }
      });
      return false;
    }
  });
}
async function usersRevoke(name) {
  openUserModal({
    title: '吊销令牌：' + name,
    text: '<div class="hint" style="line-height:1.7">将吊销「' + escapeHtml(name) +
      '」的全部有效令牌，旧令牌立即失效，使用该令牌的客户端需重新登录。</div>',
    confirmText: '吊销', danger: true,
    onSubmit: async () => {
      const d = await api('/api/users/' + encodeURIComponent(name) + '/revoke',
        { method: 'POST', body: '{}' });
      toast('已吊销 ' + (d.revoked || 0) + ' 个令牌', 'ok');
      usersPanelLoad();
    }
  });
}
async function usersPerms(name) {
  let detail;
  try {
    detail = await api('/api/users/' + encodeURIComponent(name));
  } catch (e) { toast('读取授权失败：' + e.message, 'err'); return; }
  const cur = detail.perms || [];
  /* 2026-11-08 用户裁定：授权 = 左侧菜单栏（含子菜单）的显示/隐藏。
     旧「平铺模块名单」已删除 —— 名字与 id 对不上真实侧栏，用户看不懂。
     现在直接渲染菜单树，数据源与 renderNav 同源（AGENTS/SYS_PAGES/SET_PAGES/NAV_*）。 */
  const tree = (typeof authMenuTreeHtml === 'function')
    ? authMenuTreeHtml(cur)
    : '<div class="hint">菜单树不可用：前端菜单分片未加载。</div>';
  openUserModal({
    title: '编辑授权：' + name,
    text: '<div class="hint" style="margin-bottom:4px">勾选 = 该用户左侧菜单<b>显示</b>此项；取消 = <b>不显示</b>。' +
          '勾组头 = 整组同开同关；组内只勾部分项时组头显示为半选。管理员默认可见全部，无需逐项勾选。</div>' +
          tree,
    confirmText: '保存修改',
    onSubmit: async (v, m) => {
      /* 叶子 + 整组（组头勾满时才存 group:xxx，避免「有授权但整组空白」） */
      const picked = [];
      m.querySelectorAll('[data-umod]:checked').forEach(n => picked.push(n.dataset.umod));
      m.querySelectorAll('[data-ugroup]:checked').forEach(n => picked.push(n.dataset.ugroup));
      await api('/api/users/' + encodeURIComponent(name) + '/perms',
        { method: 'PUT', body: JSON.stringify({ modules: picked }) });
      toast('已保存 ' + name + ' 的菜单授权', 'ok');
      usersPanelLoad();
    }
  });
  if (typeof syncAuthTreeGroups === 'function') syncAuthTreeGroups($(USERS_MODAL_ID));
}
/* 组头三态联动：组头 ⇒ 整组同开同关；叶子 ⇒ 回写组头 checked/indeterminate。
   绑在弹窗正文的 change 上（唯一监听点，禁 inline onclick，§4.2）。 */
function _usersTreeCascade(e) {
  const bd = e.currentTarget, t = e.target;
  if (!bd || !t || t.type !== 'checkbox') return;
  if (t.dataset.ugroup) {
    const sel = '[data-umod][data-ugrp="' + t.dataset.ugroup + '"]';
    bd.querySelectorAll(sel).forEach(n => { n.checked = t.checked; });
    t.indeterminate = false;
    return;
  }
  if (t.dataset.umod && t.dataset.ugrp) {
    const g = bd.querySelector('[data-ugroup="' + t.dataset.ugrp + '"]');
    if (!g) return;
    const kids = Array.from(bd.querySelectorAll(
      '[data-umod][data-ugrp="' + t.dataset.ugrp + '"]'));
    const on = kids.filter(n => n.checked).length;
    g.checked = kids.length > 0 && on === kids.length;
    g.indeterminate = on > 0 && on < kids.length;
  }
}
async function usersDel(name) {
  openUserModal({
    title: '删除用户：' + name,
    text: '<div class="hint" style="line-height:1.7">将永久删除「' + escapeHtml(name) +
      '」及其授权。<br>若仍有有效令牌，后端会拒绝删除 —— 请先「吊销令牌」。</div>',
    confirmText: '删除', danger: true,
    onSubmit: async () => {
      await api('/api/users/' + encodeURIComponent(name), { method: 'DELETE' });
      toast('已删除 ' + name, 'ok');
      usersPanelLoad();
    }
  });
}
async function usersPanelNew() {
  openUserModal({
    title: '新建用户',
    text: '<div class="hint" style="margin-bottom:8px">创建后在列表里点「编辑授权」，按左侧菜单树勾选可见项。</div>',
    fields: [
      { id: 'name', label: '用户名', required: true, placeholder: '小写字母 / 数字 / - / _',
        help: '创建后不可修改。' },
      { id: 'display', label: '显示名', placeholder: '可留空，默认同用户名' },
      { id: 'admin', label: '管理员', type: 'checkbox',
        help: '管理员可见全部菜单，无需逐项授权。' }
    ],
    confirmText: '创建',
    onSubmit: async (v, m) => {
      const ad = m.querySelector('#uf-admin');
      await api('/api/users', {
        method: 'POST',
        body: JSON.stringify({ username: v.name, display: v.display || v.name,
          is_admin: !!(ad && ad.checked), perms: [] })
      });
      toast('已创建 ' + v.name, 'ok');
      usersPanelLoad();
    }
  });
}

/* ── 模型调用计量面板（2026-11-07 上线，2026-11-08 改为行级明细 + 各列排序）──
   表格一行 = UTC 日 × agent(client) × model，列：Agent / 模型 / 日期 / 调用 /
   用量(tokens) / 均耗时 / 总耗时。排序纯前端内存排序，一次取数，不重复请求。
   数据源 = /api/monitor/model-calls/overview（magpie 用量账本 usage --csv 只读聚合）。 */
let mclRows = [];
let mclSort = { key: 'total_tokens', dir: -1 };
const MCL_COLS = [
  { key: 'agent_name',   label: 'Agent',        type: 'str' },
  { key: 'model',        label: '模型',          type: 'str' },
  { key: 'date',         label: '日期 (UTC)',    type: 'str' },
  { key: 'requests',     label: '调用',          type: 'num' },
  { key: 'total_tokens', label: '用量 (tokens)', type: 'num' },
  { key: 'avg_ms',       label: '均耗时 (ms)',   type: 'num' },
  { key: 'total_ms',     label: '总耗时 (s)',    type: 'num' },
];

async function mclPanelLoad() {
  const box = $('mclPanel');
  if (!box) return;
  box.textContent = '加载中…';
  const win = ($('mclWindow') ? $('mclWindow').value : '7');
  try {
    const d = await api('/api/monitor/model-calls/overview?window_days=' + win);
    mclRender(d);
  } catch (e) {
    box.innerHTML = '<span class="hint">加载失败：' + escapeHtml(e.message) + '</span>';
  }
}
/* 稳定排序：数值列做减法、字符串列 localeCompare；相等时按 日期→模型→Agent
   做确定性 tiebreak，避免同分行每次点击顺序漂移。 */
function mclSorted(rows, sort) {
  const col = MCL_COLS.find(c => c.key === sort.key) || MCL_COLS[4];
  const dir = sort.dir || -1;
  return rows.slice().sort((a, b) => {
    let c;
    if (col.type === 'num') c = Number(a[col.key] || 0) - Number(b[col.key] || 0);
    else c = String(a[col.key] || '').localeCompare(String(b[col.key] || ''), 'zh');
    if (c === 0) c = String(a.date || '').localeCompare(String(b.date || '')) ||
                    String(a.model || '').localeCompare(String(b.model || '')) ||
                    String(a.agent_name || a.client || '').localeCompare(
                      String(b.agent_name || b.client || ''));
    return c * dir;
  });
}
function mclSortKey(key) {
  const col = MCL_COLS.find(c => c.key === key);
  if (!col) return;
  if (mclSort.key === key) mclSort = { key: key, dir: -mclSort.dir };
  else mclSort = { key: key, dir: col.type === 'num' ? -1 : 1 };
  mclRenderTable();
}
function mclNum(v) { return Number(v || 0).toLocaleString(); }
/* 耗时列固定 1 位小数 + 千分位：不能 `mclNum(x.toFixed(1))`——那会把字符串
   再 Number() 一次，27.0 又变回 27，列内小数位不齐。 */
function mclFixed1(v) {
  return Number(v || 0).toLocaleString(undefined,
    { minimumFractionDigits: 1, maximumFractionDigits: 1 });
}
function mclRenderTable() {
  const t = $('mclTable');
  if (!t) return;
  const rows = mclSorted(mclRows, mclSort);
  const th = MCL_COLS.map(c => {
    const on = c.key === mclSort.key;
    const arrow = on ? (mclSort.dir < 0 ? ' ▼' : ' ▲') : '';
    return '<th data-mcl-sort="' + c.key + '" style="text-align:' +
           (c.type === 'str' ? 'left' : 'right') +
           ';padding:5px 6px;cursor:pointer;white-space:nowrap;user-select:none" ' +
           'title="点击按此列排序">' + escapeHtml(c.label) + arrow + '</th>';
  }).join('');
  let body = '';
  rows.forEach(r => {
    const secs = Number(r.total_ms || 0) / 1000;
    /* Agent 列显示 **agents 清单里的名字**（后端按 profiles 映射）。
       未匹配的行显示「未归属」，原始凭据名进 title —— 旧后端（没有 agent_name）
       退回显示 client，不假装已归因。 */
    const known = typeof r.agent_name === 'string';
    const an = known ? r.agent_name : (r.client || '—');
    const raw = r.client_raw || r.client || '';
    const at = !known ? ('网关来源：' + raw)
      : (r.agent_id ? ('网关凭据：' + raw)
                    : ('该凭据未匹配 agents 清单（原始来源：' + raw + '）'));
    body += '<tr>' +
      '<td style="padding:4px 6px" title="' + escapeHtml(at) + '">' +
        escapeHtml(an) +
        (known && !r.agent_id && raw
          ? ' <span class="hint" style="opacity:.7">(' + escapeHtml(raw) + ')</span>' : '') +
        '</td>' +
      '<td style="padding:4px 6px;font-family:monospace">' + escapeHtml(r.model || '—') + '</td>' +
      '<td style="padding:4px 6px;white-space:nowrap">' + escapeHtml(r.date || '—') + '</td>' +
      '<td style="padding:4px 6px;text-align:right">' + mclNum(r.requests) + '</td>' +
      '<td style="padding:4px 6px;text-align:right">' + mclNum(r.total_tokens) + '</td>' +
      '<td style="padding:4px 6px;text-align:right">' + mclFixed1(r.avg_ms) + '</td>' +
      '<td style="padding:4px 6px;text-align:right">' + mclFixed1(secs) + '</td>' +
      '</tr>';
  });
  t.innerHTML = '<table class="tbl" style="width:100%;border-collapse:collapse">' +
    '<thead><tr style="border-bottom:1px solid var(--line,#ddd)">' + th + '</tr></thead>' +
    '<tbody>' + (body || '<tr><td colspan="' + MCL_COLS.length +
      '" class="hint" style="padding:8px">窗口内无明细行。</td></tr>') + '</tbody></table>';
}
function mclRender(d) {
  const box = $('mclPanel');
  if (!box) return;
  if (d.note) { box.innerHTML = '<span class="hint">' + escapeHtml(d.note) + '</span>'; return; }
  if (!d.total_calls) { box.innerHTML = '<span class="hint">窗口内暂无计量记录（' + (d.window_days) + ' 天）。</span>'; return; }
  const hasRows = Array.isArray(d.rows) && d.rows.length > 0;
  /* 旧后端（代码已落盘但未重启）没有 rows：用 by_model 退化成「无日期维度」的行。
     排序照样生效，日期/总耗时显 —，并在表上方点明原因，不假装数据完整。 */
  mclRows = hasRows ? d.rows : (d.by_model || []).map(m => ({
    client: '—', model: m.model, date: '—', requests: m.calls,
    total_tokens: m.total_tokens, avg_ms: m.avg_ms, total_ms: 0
  }));
  let h = '<div class="hint" style="margin-bottom:8px">共 <b>' + d.total_calls +
          '</b> 次调用 · <b>' + (d.total_tokens || 0).toLocaleString() + '</b> tokens（窗口 ' +
          d.window_days + ' 天，' + (d.as_of || '').slice(0, 16).replace('T', ' ') + ' UTC）· ' +
          mclRows.length + ' 行明细</div>';
  if (!hasRows) {
    h += '<div class="hint" style="margin-bottom:8px">当前后端未提供按天明细（需重启 agenthub 生效）；' +
         '下表暂按「模型」聚合，日期与总耗时不可用，但各列排序已生效。</div>';
  }
  h += '<div id="mclTable"></div>';
  h += '<div class="hint" style="margin-top:8px">点击表头按该列排序（再点一次反向）。' +
       '用量 = total_tokens；均耗时 = 该组 AVG(duration_ms)；总耗时 = SUM(duration_ms)。</div>';
  /* 归因口径必须写在页面上：Agent 列取自 magpie 账本的 agent 列，再按 agents
     清单映射显示名；非 agent 客户端（curl/Python/Provider 探测等）显示「未归属」并
     保留原始来源值 —— 不能让读的人误以为是某某个 agent。 */
  h += '<div class="hint" style="margin-top:4px">Agent 列取自 magpie 账本（agent 列）并按 agents 清单映射；' +
       '「未归属」= 非 agent 客户端（原始来源见行首列悬停）。</div>';
  if (d.by_agent && Object.keys(d.by_agent).length) {
    h += '<div class="hint" style="margin-top:6px">Agent 调用分布：' +
         Object.entries(d.by_agent).map(([s, n]) => escapeHtml(s) + '=' + n).join(' · ') + '</div>';
  }
  if (d.by_scene && Object.keys(d.by_scene).length) {
    h += '<div class="hint" style="margin-top:6px">原始来源分布（magpie agent 列）：' +
         Object.entries(d.by_scene).map(([s, n]) => escapeHtml(s) + '=' + n).join(' · ') + '</div>';
  }
  box.innerHTML = h;
  mclRenderTable();
}

async function settingsLogsLoad() {
  const body = $('logBody');
  if (!body) return;
  boxBusy('logBody', '加载中…');
  // 2026-11-07：日志读端点的身份就是浏览器会话 Cookie（api() 同源自动带），
  // 不再让用户在这里二次输入口令 / 不再拼 x-hub-token。
  settingsLogsSyncSubject();
  try {
    const d = await api('/api/hublog?' + settingsLogsParams().toString());
    LOG_LAST = d;
    logPage = 0;
    settingsLogsRender(d);
  } catch (e) {
    LOG_LAST = null;
    settingsLogsError(e);
  }
}

/* subject 下拉（三中心检索的 subject 枚举，后端随包给清单）：只填一次，
   不覆盖用户已选值；服务日志那一路没有 subject ⇒ 选中时把它藏掉，避免「选了没反应」。 */
function settingsLogsSyncSubject() {
  const sel = $('logSubject'), src = $('logSource');
  if (sel && src) sel.style.display = (src.value === 'journal') ? 'none' : '';
}

function settingsLogsFillSubjects(d) {
  const sel = $('logSubject');
  if (!sel) return;
  const list = (d && d.subjects) || [];
  if (!list.length || sel.options.length > 1) return;
  sel.innerHTML = '<option value="">全部 subject</option>' +
    list.map(s => '<option>' + escapeHtml(s) + '</option>').join('');
}

function settingsLogsRender(d) {
  const body = $('logBody');
  if (!body) return;
  const es = (d && d.entries) || [];
  settingsLogsFillSubjects(d);
  if (!es.length) {
    body.innerHTML = '<div class="hint">该筛选下没有条目 —— 可放宽时间窗、换成「全部来源」，' +
      '或确认单元名（服务端未走 systemd 时 journald 一路为空）。</div>';
  } else {
    /* 复用 .set-diff/.set-diff-row 既有骨架（不新增 CSS 类与色 token）；
       级别只在行头的 .k 上着色，error=--danger / warn=--warn（:root 既有）。 */
    /* Task11 日志分页：每页 100 行，滚动位置由浏览器保留（不另存） */
    const per = 100;
    const pages = Math.max(1, Math.ceil(es.length / per));
    if (logPage >= pages) logPage = pages - 1;
    const pageEs = es.slice(logPage * per, (logPage + 1) * per);
    body.innerHTML = (pages > 1 ? '<div class="toolbar" style="margin-bottom:6px"><button class="btn ghost sm" onclick="logPageGo(-1)"' + (logPage === 0 ? ' disabled' : '') + '>上一页</button><span class="hint">第 ' + (logPage + 1) + '/' + pages + ' 页（共 ' + es.length + ' 条）</span><button class="btn ghost sm" onclick="logPageGo(1)"' + (logPage >= pages - 1 ? ' disabled' : '') + '>下一页</button></div>' : '') +
      '<div class="set-diff">' + pageEs.map(e => {
      const lv = e.level === 'error' ? 'ERR' : e.level === 'warn' ? 'WARN' : 'INFO';
      const col = e.level === 'error' ? 'var(--danger)' : e.level === 'warn' ? 'var(--warn)' : 'var(--muted)';
      return '<div class="set-diff-row"><div class="k" style="color:' + col + '">' +
        escapeHtml((e.ts || '').slice(0, 19) + '  ' + lv + '  ' + e.src + ':' + (e.tag || '')) +
        '</div><div class="v">' + escapeHtml(e.msg || '') + '</div></div>';
    }).join('') + '</div>';
  }
  settingsLogsStats(d);
}

function settingsLogsStats(d) {
  const box = $('logStats');
  if (!box) return;
  const s = (d && d.stats) || {};
  const rows = [
    ['条数', (d && d.count != null ? d.count : 0) + (d && d.truncated ? '（已到上限，可缩小时间窗或加关键字）' : '')],
    ['错误 / 警告', (s.error || 0) + ' / ' + (s.warn || 0)],
    ['来源', ((d && d.sources) || []).map(x => x.label + ' ' + x.count +
      (x.ok ? '' : '（不可用：' + (x.note || '') + ')')).join('；') || '—'],
  ];
  box.innerHTML = rows.map(r => '<div><span class="k">' + escapeHtml(r[0]) + '：</span>' +
    '<span class="v">' + escapeHtml(String(r[1])) + '</span></div>').join('');
  box.style.display = '';
}

function settingsLogsError(e) {
  const box = $('logStats');
  const body = $('logBody');
  const msg = (e && e.message) || String(e);
  if (body) body.innerHTML = '';
  if (box) {
    box.innerHTML = '<div class="v" style="color:var(--danger)">读取失败：' + escapeHtml(msg) +
      (e && e.http ? '（HTTP ' + escapeHtml(String(e.http)) + '）' : '') + '</div>' +
      '<div class="hint">本页身份是登录会话 Cookie：若会话已过期，重新登录后刷新即可。' +
      'HTTP 401 = 未登录；503 = 用户库不可用（C 档后不再有口令可填）。</div>';
    box.style.display = '';
  }
  toast('日志读取失败：' + msg, 'err');
}

function settingsLogsText() {
  if (!LOG_LAST || !LOG_LAST.entries || !LOG_LAST.entries.length) return '';
  return LOG_LAST.entries.map(e => (e.ts || '') + ' [' + String(e.level || '').toUpperCase() + '] ' +
    e.src + ':' + (e.tag || '') + ' ' + (e.msg || '')).join('\n');
}

/* 复制的两级兜底（09-27 实测）：navigator.clipboard 只在**安全上下文**可用，
   而手机走的是 http://192.168.x.x:3102（非 https ⇒ 不是安全上下文）⇒ 直接抛
   "Write permission denied"。所以先 clipboard、再 execCommand，两级都失败才
   明确告诉用户改用「导出 .log」，而不是一句"复制失败"让人以为是页面坏了。
   临时 textarea 挂在视口外 + pointer-events:none，不遮挡、不截点击。 */
async function settingsLogsCopyText(t) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(t);
      return true;
    }
  } catch (e) { /* 落到 execCommand 兜底 */ }
  try {
    const ta = document.createElement('textarea');
    ta.value = t;
    ta.setAttribute('readonly', '');
    ta.style.cssText = 'position:fixed;top:-1000px;opacity:0;pointer-events:none';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return !!ok;
  } catch (e) {
    return false;
  }
}

async function settingsLogsCopy() {
  const t = settingsLogsText();
  if (!t) return toast('先刷新出日志再复制', 'err');
  if (await settingsLogsCopyText(t)) {
    toast('已复制 ' + LOG_LAST.entries.length + ' 条', 'ok');
  } else {
    toast('复制失败：浏览器不给剪贴板权限（局域网 http 地址常见）——请改用「导出 .log」', 'err');
  }
}

function settingsLogsExport() {
  const t = settingsLogsText();
  if (!t) return toast('先刷新出日志再导出', 'err');
  /* 走 Blob 而不是 format=text 端点：已在页里的结果不必再打一次后端，
     也免得把凭据塞进 URL（?token= 会进 uvicorn 访问行）—— C 档后走会话 Cookie，无需拼串。 */
  const blob = new Blob([t], { type: 'text/plain;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'agent-hub-' + ((LOG_LAST.query && LOG_LAST.query.source) || 'all') + '-' +
    new Date().toISOString().slice(0, 19).replace(/[:T]/g, '') + '.log';
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  toast('已导出 ' + LOG_LAST.entries.length + ' 条', 'ok');
}

/* 三个设置正文页的**唯一**委托出口：选 agent / 预览 / 保存 / GitHub / 日志 */
function settingsDelegates() {
  SET_PAGE_IDS.forEach(id => {
    const page = document.getElementById(id);
    if (!page) return;
    page.addEventListener('click', e => {
    /* 模型计量：表头排序走同一委托出口，禁 inline onclick */
    const mth = e.target.closest('[data-mcl-sort]');
    if (mth) return mclSortKey(mth.dataset.mclSort);
    const act = e.target.closest('[data-settings-act]');
    if (act) {
      const a = act.dataset.settingsAct;
      if (a === 'gh-test') return settingsGithubTest();
      if (a === 'gh-apply') return settingsGithubApply();
      if (a === 'gh-clear') return settingsGithubClear();
      if (a === 'gh-refresh') return settingsGithubRefresh();
      if (a === 'gh-src-add') return settingsGithubSourceAdd();
      if (a === 'gh-src-tab') return settingsGithubSourceTab(act.dataset.sid);
      if (a === 'gh-src-toggle') return settingsGithubSourceToggle(
        act.dataset.sid, (act.textContent || '').trim() === '启用');
      if (a === 'gh-src-del') return settingsGithubSourceDel(act.dataset.sid);
      /* 日志页（v0.13.46）：刷新 / 复制 / 导出 */
      if (a === 'log-refresh') return settingsLogsLoad();
      if (a === 'log-copy') return settingsLogsCopy();
      if (a === 'log-export') return settingsLogsExport();
      /* 用户授权页（2026-11-07） */
      if (a === 'users-load') return usersPanelLoad();
      if (a === 'users-new') return usersPanelNew();
      /* 模型计量页（2026-11-07，借鉴 LangChat） */
      if (a === 'mcl-load') return mclPanelLoad();
      /* 设置→重启页：手动重启 agenthub，复用顶栏「需重启」的 restartHub
         （含活会话 409 二次确认、轮询恢复、自动刷新）。 */
      if (a === 'hub-restart') return restartHub({ currentTarget: act });
      if (a === 'rst-refresh') return settingsRestartStatus();
      /* 设置→关机页：输入「关机」+ 二次确认后 POST /api/system/shutdown。 */
      if (a === 'shutdown-host') return shutdownHost(act);
      if (a === 'shutdown-refresh') return settingsShutdownStatus();
    }
    /* 用户授权页：卡片按钮统一走 data-uact 委托（禁 inline onclick，§4.2）。
       刻意放在既有分支之后：test_ghsettings.py 用固定 1400 字符窗口截本函数开头查 gh-，
       插在开头会把 gh-test 挤出窗口 ⇒ L0 假红。窗口缺陷属报请项，不顺手改测试。 */
    const ua = e.target.closest('[data-uact]');
    if (ua) {
      const n = ua.dataset.uname || '';
      switch (ua.dataset.uact) {
        case 'pw': return usersChangePw(n);
        case 'token': return usersIssue(n);
        case 'revoke': return usersRevoke(n);
        case 'perms': return usersPerms(n);
        case 'del': return usersDel(n);
      }
      return;
    }
    });
    /* 筛选下拉变了就重拉（关键字框要等敲完 ⇒ 走「刷新」按钮，不逐字符打后端）。
       change 也挂在同一个委托出口里，不另起监听点。 */
    page.addEventListener('change', e => {
      const id = e.target && e.target.id;
      if (id === 'logSource' || id === 'logLevel' || id === 'logWindow' ||
          id === 'logSubject') return settingsLogsLoad();
    });
    /* Task11 日志关键字防抖：挂在同一委托出口（input 事件），不写 inline */
    page.addEventListener('input', e => {
      if (e.target && e.target.id === 'logQ') logQDebounced();
    });
  });
}
/* 注意：settingsDelegates() 的**调用**放在启动尾（06 分片），不在这里立即执行 ——
   它会经 api() 一路读到 04 分片声明的 `let term`，而 TDZ 闸门（tests/test_tdz_order.py）
   判的是"调用点早于声明点"：在 01 分片里直接调用必然踩线。注册动作本身没有时序要求
   （只是挂监听），放在启动尾零成本。 */
async function delAgent(id) {
  if (!confirm('删除自定义 Agent: ' + id + '？（仅注销视图，不停止其自身服务）')) return;
  try { await api('/api/agents/' + encodeURIComponent(id), { method: 'DELETE' }); toast('已删除', 'ok'); loadAgents(); }
  catch (e) { toast(e.message, 'err'); }
}

function openRegister() { $('regMask').classList.add('on'); }
function closeRegister() { $('regMask').classList.remove('on'); $('regDetect').style.display = 'none'; }
async function detectDir() {
  const dir = $('regDir').value.trim();
  if (!dir) return toast('请输入目录', 'err');
  try {
    const d = await api('/api/agents/detect', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ dir: dir }) });
    $('regDetect').style.display = 'block';
    $('regDetect').textContent = JSON.stringify(d, null, 2);
  } catch (e) { toast(e.message, 'err'); }
}
async function registerAgent() {
  const dir = $('regDir').value.trim();
  if (!dir) return toast('请输入目录', 'err');
  try {
    const body = { dir: dir };
    if ($('regName').value.trim()) body.name = $('regName').value.trim();
    const d = await api('/api/agents', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    toast('已注册: ' + d.id, 'ok');
    closeRegister(); loadAgents();
  } catch (e) { toast(JSON.stringify(e.message), 'err'); }
}

/* ── 统一对话（三模式：embed 原生UI / term pty终端 / chat 对话框）── */

let chatPick = lsGet('hub.chat.pick') || 'claude';
/* v0.13.21 换键 hub.chatmode. → hub.chatmode2.：旧键里躺着的是**默认推导**被无差别落盘形成的
   假偏好（gotoChat 每次点击都写）。不换键，就算改了默认形态，已被旧值钉在嵌入页的浏览器仍进不去
   终端 —— 与 09-23「交互结果不得依赖存量」同源。新键只在用户**点名**形态时写。 */
const MODE_KEY = 'hub.chatmode2.';
// 上次**显式**选过的形态；空串=没选过，由 applyChatMode 走 defaultModeOf（唯一真源）
let chatMode = lsGet(MODE_KEY + chatPick) || '';
function sessKey(id) { return 'hub.sess.' + id; }

function entityById(id) { return AGENTS.find(a => a.id === id); }
/* 原生界面形态（统一对话页内，embed 面板）下的「CloudCLI 项目直达」面板。
   用户 2026-10-05 指令：CloudCLI 的独立原生界面从 Claude Code 卡里拆出，
   作为 Agents 菜单下独立子菜单（cloudcli）；claude 终端页保持纯终端，
   但**嵌进 CloudCLI 原生界面里**（本函数负责：渲染 embed 面板后把项目清单追加到
   iframe 下方，点「开始会话」直达对应项目的新会话，不再需要进 Claude Code 详情抽屉）。 */
function renderCloudcliProjects() {
  if (typeof loadCloudcliProjects !== 'function') return;
  const body = document.getElementById('embedBody');
  if (!body) {  // 降级：embedBody 尚未挂到 index.html（旧缓存）→ 走旧抽屉路径
    loadCloudcliProjects();
    return;
  }
  if (body.querySelector('#ccProjects')) return;   // 防重复渲染（切换 agent 多次）
  bindCloudcliDelegation();   // v0.13.131：行/按钮走 data-* 委托（见函数注释）
  const holder = document.createElement('div');
  holder.id = 'ccProjects';
  holder.innerHTML = '<div class="hint" style="margin:8px 10px 2px">CloudCLI 项目（本机全部 · 点「开始会话」直达）</div><div class="hint" style="padding:0 10px">加载中…</div>';
  body.appendChild(holder);
  api('/api/cloudcli/projects').then(d => {
    if (!d.ok) { holder.innerHTML = '<div class="hint" style="margin:8px 10px 2px">CloudCLI 项目</div>' +
      '<div class="hint" style="padding:0 10px;color:var(--st-error,var(--danger))">加载失败：' + escapeHtml(d.error || '?') + '</div>'; return; }
    const rows = (d.projects || []).map(p =>
      '<div class="mem-item" style="gap:6px;padding:6px 10px;border-bottom:1px solid var(--border);cursor:pointer" ' +
      'data-sk-ccstart="' + escapeHtml(p.path) + '">' +
      '<p style="min-width:0;margin:0"><b>' + escapeHtml(p.name) + '</b>' + (p.starred ? ' ★' : '') +
      (p.sessions ? ' <span class="hint">' + p.sessions + ' 会话</span>' : '') +
      '<br><span class="hint" style="font-family:var(--font-mono);font-size:var(--fs-xs)">' +
      escapeHtml(String(p.path).slice(0, 60)) +
      (p.last_activity ? ' · ' + String(p.last_activity).slice(5, 16).replace('T', ' ') : '') + '</span></p>' +
      '<button class="btn sm" style="align-self:center">▶ 开始会话</button></div>').join('');
    holder.innerHTML = '<div class="hint" style="margin:8px 10px 2px">CloudCLI 项目（' + (d.count || 0) + ' 个 · 点行或「开始会话」直达）</div>' +
      '<div class="tscroll" style="max-height:220px;overflow-y:auto">' + (rows || '<div class="hint" style="padding:0 10px">无项目</div>') + '</div>';
  }).catch(e => {
    holder.innerHTML = '<div class="hint" style="margin:8px 10px 2px">CloudCLI 项目</div>' +
      '<div class="hint" style="padding:0 10px;color:var(--st-error,var(--danger))">加载失败：' + escapeHtml(e.message || '') + '</div>';
  });
}
/* v0.13.131（PT-20261019-02）：CloudCLI 项目行/按钮改 data-* + 委托。
 * 原 `onclick="cloudcliStart(<jsStr(path)>)"` 被双引号属性提前截断 ⇒ 静默 SyntaxError。
 * 行与按钮同值 ⇒ closest() 取最近祖先，点按钮也只触发一次，**不再需要 stopPropagation**。
 * #embedBody 是静态容器（holder 每次重渲染不换壳），监听只挂一次。 */
function bindCloudcliDelegation() {
  const el = document.getElementById('embedBody');
  if (!el || el.__ccDeleg) return;
  el.__ccDeleg = true;
  el.addEventListener('click', e => {
    const row = e.target.closest('[data-sk-ccstart]');
    if (row && el.contains(row)) {
      e.stopPropagation();
      cloudcliStart(row.dataset.skCcstart || '');
    }
  });
}

/* 工作台默认形态 —— **唯一真源**（openEntity 也走这里；两处各写一份优先级必然漂移）。
   有原生终端的 Agent 先给终端：它的独立 Web 宿主（claude←cloudcli :3010）自带一套登录，
   嵌进 hub 就是一张要重新登录的白页，而终端页里的 TUI 与本机命令行完全一致。
   宿主界面保留为可切换的第二形态（终端页头部「原生界面」按钮）。
   cloudcli 独立子菜单：无终端卡（纯服务型），默认形态 = embed（原生界面）+ 项目直达面板。
   dsh 默认 embed、但**保留**终端形态（2026-10-24 01:15 改判，见 profiles.py 同名注释）：
   DSH 本体不带终端前端，可 `dsh --profile tui`（外置插件 @tomowang/dsh-tui）就是全屏 TUI。
   裸 `dsh` 仍会变成 `dsh web`（启动器 `case "${1:-web}"`）⇒ 命令由后端画像钉死成
   `dsh --profile tui`，前端只按画像的 term entry 决定是否出「终端」按钮。
   早先的 NO_TERM 结论（点一次多起一个 dsh web、3081/3082 争写 ~/.dsh，判例 252 §四.2）
   对**裸 dsh** 仍然成立，所以机制保留、只是集合里不再有 dsh。 */
const EMBED_FIRST = new Set(['cloudcli', 'dsh']);
/* 没有 CLI 交互会话的实体 —— 「终端」形态对它们必然是死屏（不是"不好用"，是"没有这个东西"）。
   2026-10-24 01:15 起为空集：dsh 已有 TUI（dsh --profile tui）。 */
const NO_TERM = new Set();
function defaultModeOf(a) {
  const es = (a && a.entries) || [];
  const has = t => es.some(e => e.type === t);
  /* v0.13.151：EMBED_FIRST 加 has('embed') 前置。改前它无条件返回 'embed'，
     而 applyChatMode 的「形态不可用回落默认」又会再问一次 defaultModeOf ⇒ 若该实体
     的 embed entry 不在（frame_deny / 入口被过滤 / 画像改动），两步都落到 embed，
     用户点开的是一张 url 为空的空白嵌页，且没有按钮能出去。
     2026-10-25 报障「dsh的原生界面按钮也没有了」同源：后端入口恢复后这里是第二道闸。 */
  if (a && EMBED_FIRST.has(a.id) && has('embed')) return 'embed';
  if (a && !NO_TERM.has(a.id) && a.kind === 'agent' && has('term')) return 'term';
  if (has('embed')) return 'embed';
  if (has('term')) return 'term';
  return 'chat';
}
/* 用户明确的进入动作（点菜单行 / 点侧栏图标 / 点模式按钮）⇒ 允许在嵌入目标未运行时
   **自动拉起**。一次性标志：applyChatMode 消费后即清，后台定时刷新不会顺手起服务。 */
let _embedAutoStartPending = false;
function gotoChat(id, mode) {
  chatPick = id;
  lsSet('hub.chat.pick', id);  // T9：记忆上次实体
  const a = entityById(id);
  chatMode = mode || lsGet(MODE_KEY + id) || defaultModeOf(a) || 'chat';
  if (mode) lsSet(MODE_KEY + id, mode);   // 只有点名了形态才算偏好；推导出来的不写盘
  _embedAutoStartPending = true;
  go('chat');
  renderChatSide();
}

function renderChatSide() {
  const side = $('chatAgents');
  if (!AGENTS.length) { boxBusy('chatAgents', '加载 Agent 列表…'); loadAgents().then(renderChatSide); return; }
  // 显示有Web UI可嵌入的实体（agent + 有embed entry的实体）
  const list = AGENTS.filter(a => a.kind === 'agent' || (a.entries || []).some(e => e.type === 'embed'));
  setHtml(side, list.map(a => {
    const hasEmbed = (a.entries || []).some(e => e.type === 'embed');
    const badge = a.status === 'running' ? 'running' : (a.status === 'installed' ? 'installed' : 'stopped');
    const icon = hasEmbed ? ico('monitor', 'xs') : '';
    return '<div class="item' + (a.id === chatPick ? ' on' : '') + '" onclick="pickChatEntity(\'' + a.id + '\')">' +
      '<span>' + escapeHtml(a.name) + '</span>' + (icon ? '<span class="kindtag">' + icon + '</span>' : '') + '<span class="s-badge ' + badge + '" style="position:static"></span></div>';
  }).join(''))
  applyChatMode();
}

function pickChatEntity(id) {
  chatPick = id;
  lsSet('hub.chat.pick', id);
  // T9：模式记忆优先——只认用户**显式**选过的形态（新键），没选过就走默认
  chatMode = lsGet(MODE_KEY + id) || defaultModeOf(entityById(id));
  _embedAutoStartPending = true;
  renderChatSide();
}

function applyChatMode(opts) {
  const a = entityById(chatPick);
  renderModeBar(a);
  const en = $('chatEntName');
  if (en) en.textContent = a ? a.name : '';
  if (!a) return;   // 实体已被删除（localStorage 里留着旧 pick）：保持默认面板，不再往下猜模式
  const es = a.entries || [];
  // 形态对该实体不可用（没选过、或 entry 被删/改）：回落默认形态。
  // 这是**推导**，绝不写盘 —— 一写就把默认固化成偏好，改默认也救不回来。
  if (!es.some(e => e.type === chatMode)) chatMode = defaultModeOf(a) || 'chat';
  // NO_TERM 的实体即便本地存着 'term' 偏好也当无效：那个形态本身就是死屏（见 NO_TERM 注释），
  // 尊重它就等于每次点开都在后台多起一个 dsh web —— 偏好不该能把用户带进已知坏形态。
  if (NO_TERM.has(chatPick) && chatMode === 'term') chatMode = defaultModeOf(a) || 'embed';
  // 面板头互切按钮：菜单行内的动作图标自 v0.12.3 起 display:none、模式 tab 也已停用，
  // 站内不留这条出口，embed 与 term 就互相锁死（点进哪个就再也切不到另一个）。
  const toTerm = $('embedToTerm'), toEmbed = $('termToEmbed');
  if (toTerm) toTerm.style.display = (!NO_TERM.has(chatPick) && es.some(e => e.type === 'term')) ? '' : 'none';
  if (toEmbed) toEmbed.style.display = es.some(e => e.type === 'embed') ? '' : 'none';
  $('embedPane').classList.toggle('on', chatMode === 'embed');
  $('termPane').classList.toggle('on', chatMode === 'term');
  $('chatPane').classList.toggle('on', chatMode === 'chat');
  if (chatMode === 'embed') {
    const e = (a.entries || []).find(x => x.type === 'embed');
    const url = entryUrl(e);
    $('embedTitle').textContent = a.name;   // 用户 09-20：删掉「原生界面」后缀（宽屏要把地址并进同一行，标题越短越好）
    // 地址行：#embedUrlHint 现为 <button><span>URL</span><svg/></button>，直接写 textContent 会把图标抹掉
    const hintEl = $('embedUrlHint');
    const hintTxt = hintEl ? hintEl.querySelector('span') : null;
    if (hintTxt) hintTxt.textContent = url; else if (hintEl) hintEl.textContent = url;
    const f = $('embedFrame');
    if (f.dataset.src !== url) { f.src = url; f.dataset.src = url; }
    probeEmbed(url, !!(opts && opts.auto));
    /* 独立 cloudcli 子菜单：embed 面板下挂 CloudCLI 项目直达（渲染到 #embedBody 槽位，
       旧缓存无槽位时 loadCloudcliProjects 兜底走 claude 详情抽屉旧路径）。 */
    if (chatPick === 'cloudcli') renderCloudcliProjects();
  } else if (chatMode === 'term') {
    $('termTitle').textContent = (a.name || chatPick);   // 用户 09-20：行首只留实体名，不加“· 终端会话”后缀，给芯片腾位
    ensureTerm();
    // ★ 修复核心：切换实体时解绑异主会话，画面不再残留上一个 Agent
    if (termSid && termSidAgent && termSidAgent !== chatPick) termDetach();
    termRefreshList().then(list => termAutoAttach(list));   // 清单直接接力给 autoAttach，一次 GET 就够
  } else {
    openChatSession();
    // 对话工具栏三联动：模型 / 工作目录 / 会话列表
    loadChatModels(false);
    chatCwdLoad();
    chatSessLoad();
  }
}
/* 模式切换栏 v0.7：右侧顶栏仅显示实体名，无分割线 */
function renderModeBar(a) {
  const bar = $('chatModeBar'), tabs = $('opTabs'), crumb = $('crumb');
  if (bar) bar.style.display = 'none';
  // 聊天页顶栏本来就是空的（模式 tab 已停用，实体名走 #chatEntName）：
  // 旧代码只在 !a 时清空，导致从其他页切进来时面包屑残留上一页标题（实测残留「总览」）。
  if (tabs) tabs.innerHTML = '';
  if (crumb) crumb.innerHTML = '';
  syncOpBar();
}
function switchMode(m) {
  /* NO_TERM 实体：终端形态不存在。回落到原生界面前先把话说清楚，
     否则点了没反应的按钮比没有按钮更耗人（2026-10-24 报障同款）。 */
  if (m === 'term' && NO_TERM.has(chatPick)) {
    toast('这个 Agent 没有命令行会话，交互都在「原生界面」');
    m = 'embed';
  }
  chatMode = m;
  lsSet(MODE_KEY + chatPick, m);  // T9：按实体记忆模式（这里是用户点名切换 ⇒ 算真偏好）
  /* v0.13.153：用户点「原生界面」＝明确的拉起意图。2026-10-24 起全 agent 按需拉起，
     停着是常态；只挂「目标界面未响应」再让用户点第二次「启动」正是 2026-10-25 报障
     「点击原生界面没有拉起」的原样。这里把意图传下去，死链时直接启动。 */
  applyChatMode({ auto: m === 'embed' });
}

/* 嵌入地址：默认按当前访问名改写（lanUrl），但 `pin_host` 的入口必须原样。
   dsh 只能 bind 具体网卡（192.168.5.102），lanUrl 会把地址改写成 127.0.0.1
   ⇒ 嵌页 ERR_CONNECTION_REFUSED（2026-10-25 影子实测）。改写到"当前访问名"
   只对绑 0.0.0.0 的 agent 成立。 */
function entryUrl(e) {
  if (!e) return '';
  return e.pin_host ? (e.url || '') : lanUrl(e.url);
}
/* 地址变了就跟进（由 loadAgents 在每次拿到新 /api/agents 后调用）。
   存在的理由：`applyChatMode` 只在 `dataset.src` ≠ 新地址时才设 `f.src`，而
   dsh/reasonix 的地址带**进程级 token** —— 服务重启后新地址来了却没人触发
   applyChatMode，帧里就一直停着旧 token 那份 401（用户看到 "dsh web
   authentication required"）。这里把「数据变了」翻译成「界面跟进」。 */
function syncEmbedUrlIfChanged() {
  if (!chatPick || chatMode !== 'embed') return;
  const a = entityById(chatPick);
  const e = a && (a.entries || []).find(x => x.type === 'embed');
  const f = $('embedFrame');
  if (!e || !f) return;
  const url = entryUrl(e);
  if (url && url !== f.dataset.src) applyChatMode();
}
/* 嵌入存活探测：no-cors fetch 失败=目标端口无响应 → 覆盖层引导切换 */
async function _embedAlive(url) {
  try {
    await Promise.race([
      fetch(url, { mode: 'no-cors', cache: 'no-store' }),
      new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), 4000))
    ]);
    return true;
  } catch (e) { return false; }
}
/* 并发探活序号：applyChatMode 会被 renderChatSide / switchMode / 启动成功后重载
   多次调入，旧实现每次都在 await 之后 append 一层 ⇒ 2026-10-25 实测同一只停着的
   agent 叠出 **2 个 .embed-dead**（同文案两个按钮，上层还挡住下层点击点）。
   只允许最后发起的那次探活挂覆盖层。 */
let _embedProbeSeq = 0;

/* 就绪判定：有启动描述的卡一律问**服务端**（/api/agents/{id}/ui-status，hub 本机双栈探）。
   浏览器侧探活对 IPv6-only 后端是假死（qwenpaw 实测只监听 [::]:8088，其 UI 走 hub 注入
   代理 :3103；客户端探 127.0.0.1/lanUrl 永远失败）。没有启动描述的入口保持浏览器探活。 */
async function _uiReady(a, e, url) {
  if (e && e.start) {
    try {
      const d = await api('/api/agents/' + encodeURIComponent(a.id) + '/ui-status');
      return !!d.ready;
    } catch (x) { /* 端点不可用 ⇒ 退回浏览器探活，不因后端缺端点把界面判死 */ }
  }
  return await _embedAlive(lanUrl((e && e.health_url) || url || (e && e.url) || ''));
}

async function probeEmbed(url, autoWant) {
  const pane = $('embedPane');
  const seq = ++_embedProbeSeq;
  // 存活信号只保留"死时"的那一份：失败会有整屏覆盖层（含切模式/重试按钮），
  // 活着时行内再挂一句「可达」是纯噪声 —— 用户 09-20 要求删掉该字样。
  pane.querySelectorAll('.embed-dead').forEach(n => n.remove());
  const a = entityById(chatPick);
  const entry = (a && (a.entries || []).find(x => x.type === 'embed')) || null;
  if (await _uiReady(a, entry, url)) return;
  if (seq !== _embedProbeSeq) return;   // 期间已有更新的探活接管，别叠第二层
  /* 自动拉起意图在这里**消费**而不是在 applyChatMode 入口消费：go('chat') 与
     renderChatSide() 会连着调两次 applyChatMode，入口消费会让第二次（真正挂覆盖层
     的那次，见上面的 seq）拿到 false ⇒ 自动拉起永不触发（2026-10-25 实测）。 */
  const autoStart = autoWant || _embedAutoStartPending;
  _embedAutoStartPending = false;
  const dead = document.createElement('div');
  dead.className = 'embed-dead';
  dead.style.cssText = 'position:absolute;inset:0;display:flex;flex-direction:column;gap:12px;align-items:center;justify-content:center;background:var(--mask);z-index:5';
  /* 按需拉起（2026-10-24 起全 agent 不长驻）⇒ 停着是常态。覆盖层必须给出**拉起**
     的按钮，否则用户只剩自己去终端敲 systemctl（2026-10-25 报障「要使用原生界面
     都没有拉起的地方」）。start 由后端画像声明（profiles.UI_START），未登记的
     TUI-only agent 不出这个按钮。 */
  const canStart = !!(entry && entry.start);
  dead.innerHTML = '<div class="embed-dead-msg" style="font-size:var(--fs-base);color:var(--danger-text)">目标界面未响应（' + escapeHtml(url) + '）</div>' +
    '<div style="display:flex;gap:8px">' +
    (canStart ? '<button class="btn sm" data-act="start" onclick="startNativeUI(this)">启动原生界面</button>' : '') +
    '<button class="btn sm ghost" onclick="switchMode(\'chat\')">改用对话模式</button>' +
    '<button class="btn sm ghost" onclick="switchMode(\'term\')">改用终端</button>' +
    '<button class="btn sm ghost" onclick="embedRefresh()">重试嵌入</button></div>';
  if (getComputedStyle(pane).position === 'static') pane.style.position = 'relative';
  pane.appendChild(dead);
  /* 用户是点「原生界面」进来的（autoStart）就直接拉起，不再让用户点第二次：
     按需拉起后「点开 = 目标停着」是常态，二次确认等于把报障原样保留。 */
  if (canStart && autoStart) {
    const msg = dead.querySelector('.embed-dead-msg');
    if (msg) { msg.style.color = 'var(--text-1)'; msg.textContent = '原生界面未运行，正在拉起…'; }
    startNativeUI(dead.querySelector('[data-act="start"]'));
  }
}

/* 启动原生界面（按需拉起）：POST /api/agents/{id}/ui-start → 轮询真实后端 → 重载嵌页。
   服务冷启动实测数秒（dsh/qwenpaw），所以轮询 2s × 10 次；成功前按钮保持禁用，
   失败要**如实报**并恢复可点，不静默吞掉。 */
async function startNativeUI(btn) {
  const a = entityById(chatPick);
  if (!a) return;
  const e = (a.entries || []).find(x => x.type === 'embed');
  if (!e || !e.start) return;
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '启动中…'; }
  try {
    /* 凭据由浏览器会话 Cookie 承担（api() 同源自动带），不再注入任何 token 头。
       调用处**不要**再传 termHeaders()：2026-10-25 实测在缺 token 的浏览器上
       这会先弹一次口令框，api() 再弹一次；两次都取消即回 401「缺少凭据」，
       用户看到的就是「启动失败：缺少凭据…」——即本次报障。 */
    const d = await api('/api/agents/' + encodeURIComponent(a.id) + '/ui-start',
                        { method: 'POST' });
    toast(d.status === 'already_running' ? '原生界面已在运行' : '已派发启动，等待界面就绪…', 'ok');
    for (let i = 0; i < 10; i++) {
      await new Promise(r => setTimeout(r, 2000));
      if (await _uiReady(a, e, e.url)) {
        await loadAgents();          // dsh 的 token/端口可能随启动变化，先取新 entries
        applyChatMode();             // 重建 embed（含新 URL）并重新探活
        /* 同一 URL 不会被重新导航（applyChatMode 只在 dataset.src != url 时才赋值），
           而**启动前那一次失败加载的嵌页会一直白在那儿**——2026-10-25 实测 qwenpaw
           自动拉起成功后 iframe 仍是空白，必须显式重载一次。 */
        const f = $('embedFrame');
        if (f) f.src = f.src;
        return;
      }
    }
    toast('已启动，但界面仍未响应；稍后可点「重试嵌入」', 'err');
    if (btn) { btn.disabled = false; btn.textContent = old; }
  } catch (err) {
    toast(err.http === 401
      ? '启动需要写凭据：请在「设置 → 口令」应用 TERM_TOKEN 后重试'
      : '启动失败：' + err.message, 'err');
    if (btn) { btn.disabled = false; btn.textContent = old; }
  }
}

async function embedRefresh() { const f = $('embedFrame'); f.src = f.src; probeEmbed(f.dataset.src || ''); }
function embedNewTab() { const a = entityById(chatPick); const e = (a.entries || []).find(x => x.type === 'embed'); if (e) window.open(entryUrl(e), '_blank'); }
/* 地址行点击复制（非安全上下文无 navigator.clipboard，降级用 execCommand）*/
function embedCopyUrl() {
  const raw = $('embedFrame').dataset.src || $('embedUrlHint').textContent || '';
  const uu = raw.trim();
  if (!uu) return;
  const ok = () => toast('已复制：' + uu);
  const fb = () => {
    const ta = document.createElement('textarea');
    ta.value = uu; ta.style.cssText = 'position:fixed;left:-9999px;top:0';
    document.body.appendChild(ta); ta.select();
    let done = false;
    try { done = document.execCommand('copy'); } catch (err) { done = false; }
    ta.remove();
    if (done) { ok(); return; }
    // 降级失败就不假装成功：把地址显式选中，提示手动复制
    const el = $('embedUrlHint');
    try { const rg = document.createRange(); rg.selectNodeContents(el);
          const sl = getSelection(); sl.removeAllRanges(); sl.addRange(rg); } catch (err) {}
    toast('未能自动复制，地址已选中，请手动复制', 'err');
  };
  if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(uu).then(ok, fb); else fb();
}

/* ── pty 终端（xterm.js + WebSocket）── 修复：会话按实体隔离，切换即换绑 ── */

let term = null, termFit = null, termWs = null, termSid = null, termSidAgent = null;
/* 渲染器与搜索插件的实际挂载结果（v0.13.3x：xterm 默认 DomRenderer 是每字符一个 DOM span，
   大输出/滚屏时与原生终端差一个数量级 —— 换 GPU 渲染器是「不好用」的首要解药）。
   termRendererName ∈ webgl|dom，dom 表示 webgl addon 没挂上（此时只是慢，不会白屏）。 */
let termRendererName = 'dom', termSearch = null;

/* ── 终端链路自愈（v0.13.6 P1-1）：应用层心跳 + 退避重连 + 显式失败 ──────────────
   实测缺陷（09-23 取证，非推断）：termConnect() 只有一个 new WebSocket，全仓零重连、
   零心跳、零用户可见失败——手机切网络 / hub 重启后 socket 以 1006 静默死透，画面冻在
   最后一帧，唯一恢复手段是手动点行1 芯片。这就是本仓库反复被烧的「静默不可用」。
   规矩：任何带重试的组件必须 心跳 + 超时 + 显式失败，三者齐了才算自愈。

   协议（服务端 term.py 已实现，09-23 工作树）：
     客户端 → {"type":"hb"}   服务端 → {"type":"hb","t":<epoch float>}
     任何 hb 回执都重置看门狗；回执本身不进画面（display 一律忽略）。
   关闭码分诊：4404/4410 = 会话在服务端已不存在 ⇒ 永不重连（重连只会复活用户已经离开的会话）；
     4401 = 未鉴权 ⇒ 停手并给出「重新应用口令」的路径（拿同一个错口令重连只会永远 4401）；
     1005/1006/1011/1012 等传输码 = 链路断了但 pty 多半还活着 ⇒ 自动重连，
     服务端会保留会话到 idle TTL 并回放 ring（最近 64KB），所以重连后画面自己就回来了。
   退避 1/2/4/8/16/30s 封顶后每 30s 继续试，绝不静默放弃；只有 hb 真往返成功才回到 1s 档。 */
/* resize 去抖（B2 / paseo 融合）：拖窗口、分屏动画、手机键盘弹起会在几十毫秒里
   打出几十上百次几何事件，每一次都是一次 TIOCSWINSZ ioctl + xterm 整屏 refresh。
   100ms 是 paseo 的取值（terminal-pane.tsx:95）。注意它只作用于**几何变化**：
   连接建立 / 重连 / 用户点芯片 / 白块自愈这些必须立刻发，走 force 路径不受它延迟。 */
const TERM_RESIZE_DEBOUNCE_MS = 100;
const TERM_HB_SEND_MS = 15000;    // 每 15s 发一帧 {"type":"hb"}
const TERM_HB_DEAD_MS = 30000;    // 距上一次 hb 回执 ≥30s ⇒ 判定半开，主动断开进重连
const TERM_RC_DELAYS = [1000, 2000, 4000, 8000, 16000, 30000];   // 封顶 30s，之后一直 30s
let termHbTimer = null;           // 全仓唯一「发帧」interval（同一时刻最多 1 个）
let termHbDeadline = null;        // 全仓唯一「判死」一次性定时器（每次回执重新武装）
let termHbLastReply = 0, termHbLastSend = 0, termHbBaseline = 0;
let termRcTimer = null;           // 待触发的重连（同一时刻最多 1 个）
let termRcAttempt = 0;            // 退避档位；仅 hb 往返成功后清零
let termInputWarned = false;      // 「输入没送达」只提示一次，不按 keystroke 刷屏
let termToastEl = null;           // 本模块自己那条 toast，链路恢复时收掉

/* 链路提示走既有 toast()（不改 index.html/CSS 的前提下唯一可见出口）；
   同一时刻只留最新一条，重连成功即清除，不留「正在重连」的僵尸提示。 */
function termToast(msg, cls) {
  termToastClear();
  const el = toast(msg, cls);
  if (el && el.nodeType) termToastEl = el;
}
function termToastClear() {
  if (termToastEl) { try { termToastEl.remove(); } catch (e) {} termToastEl = null; }
}
/* 缓冲区里也留一行：toast 4.2s 自动消失，画面历史必须能事后追责 */
function termNotice(s) { if (term) term.write('\r\n\x1b[90m' + s + '\x1b[0m'); }

/* ── 鼠标上报闸门（v0.8.1）───────────────────────────────────────────────
   症状：挂上嵌入式终端后，鼠标在终端里划过就在屏幕上刷出一串 35;29;1m35;26;3m35;22;4m… 的乱码。
   根因（实测，非推断）：WS 建立瞬间服务端会 send_bytes(sess.ring) 回放最近 64KB 输出
   （term.py:238「回放最近输出（重连不白屏）」）。这段历史里若含某个 TUI 的 \x1b[?1003h
   （any-event 鼠标跟踪），重挂后的新 xterm 实例会把它当成"当前状态"重新进入鼠标跟踪——
   可那个 TUI 早退出了，pty 那头现在是 bash，于是每动一下鼠标就生成一条 SGR 上报
   \x1b[<35;x;yM 灌进 pty，被回显/被 readline 打散成字面量，屏幕立刻刷成乱码。
   实测证据：CDP 派发 5 次真实 mousemove → 该 WS 出站 12 帧，其中
     {"data":"\u001b[<35;66;10M"} {"data":"\u001b[<35;67;11M"} {"data":"\u001b[<0;71;11m"}
   （Cb=35 即"无按键按下时的移动"，正是 1003 模式的产物。）
   对策：只认「实时输出」里的鼠标开关指令，回放帧一律不算；未开启时鼠标上报不发给 pty。
   正在跑的 TUI 会自己重新发 \x1b[?1003h（连上时我们已发过 resize，它会重画）→ 届时照常放行。 */
 let termMouseLive = false;
const TERM_MOUSE_MODES = new Set(['9', '1000', '1001', '1002', '1003', '1005', '1006', '1007', '1015', '1016']);
/* ── 鼠标模式分层（v0.13.84）──────────────────────────────────────────────
   termMouseLive 过去一身二职：既表「app 声明要鼠标」又被 v0.13.81 看门狗
   在 wheel/mousedown 瞬间置 false。对线性主屏一族（codex/cursor/shell：轮子
   归 scrollback）这是对的治疗；对全屏重画一族（claude/opencode）它把两条滚动
   路径同时掐死：它们的历史不在 scrollback（每帧全屏绝对定位重画，主屏 buffer
   只有一屏高、viewportY 恒 0 —— 真 PTY 实测），「向上翻看」只能把滚轮 SGR
   上报喂回 pty 由 app 自滚（实测：wheel-up ×12 能把 claude 翻回问句、
   opencode 钳在顶）。
   分层后：
     - termMouseWant = app 在**实时帧**里声明着的模式全集（DECSET h 加、l 删）
       —— app 的真实意图，只有实时帧与回放信任路径能改写；
     - termMouseLive = want 非空 —— termSend 上报转发口径，看门狗不再碰它；
     - xterm 的跟踪态才由 mousedown 摘（拖选/复制归浏览器），mouseup 立即回装。 */
const termMouseWant = new Set();
function termMouseWantReset() { termMouseWant.clear(); termMouseLive = false; }
/* want 缓存（v0.13.84）：per-sid 记「该会话的 TUI 声明过哪些鼠标模式」。
   为什么必须有它：opencode 开机只断言一次、resize/打字都不重发（真 PTY 实测
   /tmp/mouse_probe3~7），而 ring 只留最近 64KB —— 会话跑久之后整页刷新，
   回放尾巴里已经没有那份 DECSET，客户端无从接住 ⇒ 滚轮又回不到 app。
   可信度：非 shell 画像里 TUI 就是 pty 进程本体，pty 死 ⇒ 会话死 ⇒ ws 收 4410，
   本表同步清条目 —— 不存在「bash 里 vim 被 SIGKILL」那种残留窗口（shell 画像
   也不写本表，v0.8.1 的乱码教训原样保留）。 */
const TERM_WANT_KEY = 'hub.term.mousewant';
function termWantCachePut(sid, modes) {
  if (!sid) return;
  let m = {};
  try { m = JSON.parse(lsGet(TERM_WANT_KEY, '{}') || '{}'); } catch (e) { m = {}; }
  if (modes && modes.length) m[sid] = modes; else delete m[sid];
  const ks = Object.keys(m);
  for (let i = 0; i < ks.length - 48; i++) delete m[ks[i]];
  lsSet(TERM_WANT_KEY, JSON.stringify(m));
}
function termWantCacheGet(sid) {
  try { return JSON.parse(lsGet(TERM_WANT_KEY, '{}') || '{}')[sid] || []; } catch (e) { return []; }
}
/* 把 app 声明的模式装回 xterm 解析器。⚠️ term.write 是**显示数据流**（pty→画面方向），
   不是发给 pty —— app 从没感知被摘过，它内部的鼠标状态一直是开的（实测 claude
   只在重画时重新断言、opencode 开机断言一次就再不重发；不靠回装的话，一次拖选
   之后 opencode 的滚轮永远回不到 app 手里）。want 为空则什么都不做。

   ★ v0.13.92：**有选区时不回装**（2026-10-08 用户报障「嵌入式终端文字无法选择、复制」）。
   机制（vendor/xterm.js 5.5/6.0 逐字实证）：
     CoreMouseService 协议一从 NONE 变非 NONE，xterm 就调
     `SelectionService.disable()`，而它的实现是 `clearSelection(); _enabled=false`
     —— **回装 = 当场把刚拖出来的选区抹掉**。时序正是用户的体感：
       拖选（mousedown 复位 ⇒ 选区能建）→ 松开鼠标（window 上挂的 mouseup
       ⇒ setTimeout(termMouseArm)）⇒ 选区在用户看到之前就没了 ⇒「选不中/复制不动」。
     真 chromium + CDP 实测（本机修复前）：程序化建选区后调 termMouseArm()，
     `term.getSelection()` 由 '❯ echo …' 变 ''；只调 termMouseResetNow() 则保留。
   所以鼠标此刻归浏览器：等选区清掉（下一次点击/滚轮）再回装，见 termWheelNow。 */
function termMouseArm() {
  if (!term || !termMouseWant.size) return;
  if (term.hasSelection()) return;
  try { term.write('\x1b[?' + Array.from(termMouseWant).join(';') + 'h'); } catch (e) {}
}

/* ── 粘贴闸门（bracketed paste, DECSET 2004）────────────────────────────────
   痛点（方案 P1-3，属**正确性**问题不是锦上添花）：多行脚本粘进终端时，readline 把
   第一行当命令立刻执行、其余行当垃圾逐条报错——多行 prompt / 多行命令会被打散执行。
   对端开 2004 后 xterm 会自动把粘贴包成 ESC[200~ … ESC[201~（vendor/xterm.js 里
   `decPrivateModes.bracketedPasteMode` 分支，6.0.0 升版后重新实测仍在），shell 侧就不再逐行解释。
   Hub 自己要补的是 xterm **没做**的那一半：粘贴内容里若夹着终止序列 ESC[201~，
   xterm 原样包进去 ⇒ 对端提前结束粘贴模式，剩下的字节被当普通按键执行（注入面）。
   paseo 的处理见 terminal-paste.ts:27 —— 把内嵌的终止序列降级成字面量 `[201~`。
   状态只从**实时帧**判定（回放帧不扫，与鼠标模式同口径）：历史里的 2004 是过期状态。 */
let termBracketed = false;
const TERM_PASTE_END = '\x1b[201~';
const TERM_DECSET_RE = /\x1b\[\?([0-9;]+)([hl])/g;
/* 三种鼠标编码：SGR(\x1b[<b;x;yM|m) / X10(\x1b[M + 3 字节) / 1015(\x1b[b;x;yM|m) */
const TERM_MOUSE_REPORT_RE = /\x1b\[(?:<[0-9]+;[0-9]+;[0-9]+[Mm]|M[\s\S]{3}|[0-9]+;[0-9]+;[0-9]+[Mm])/g;
/* 回放结束后就地复位鼠标跟踪：xterm 处于跟踪态时会吞掉拖拽选中，界面像是"选不中文字" */
const TERM_MOUSE_OFF = '\x1b[?9l\x1b[?1000l\x1b[?1001l\x1b[?1002l\x1b[?1003l'
                     + '\x1b[?1005l\x1b[?1006l\x1b[?1015l\x1b[?1016l';

/* ── 备用屏：v0.13.82 的「退出序列」已于 v0.13.83 删除 ──────────────────────
   历史（保留，因为它是「终端不能向上滚动」那次报障的完整根因，半年后还有人要查）：
   跑过一次 codex 的嵌入式终端后**所有** agent 都滚不动。根因是 codex 的 TUI 开机发
   `\x1b[?1049h` 进「备用屏」，而 **xterm.js 的备用屏按设计没有 scrollback**
   （vendor 里是 `new Buffer(!1, …)`）；整页只有一个 xterm 实例，切会话走的
   `term.clear()` 只清当前缓冲区的行、**不退出备用屏** ⇒ 一次污染跨会话传染，
   直到整页刷新。cloudcli 一直正常，因为它走普通 shell→TTY，从不发 ?1049h。

   v0.13.82 的对策是「换会话那一帧补写退出序列」（`TERM_ALT_OFF`/`TERM_STATE_RESET`）
   外加一个手点按钮。**v0.13.83 用户裁定改为从根上禁止**：直接在解析层把
   `?1049h` 吞掉（见 03-agents-cards.js 的 `termAltScreenBlock()`），于是终端
   恒定主屏，退出序列与按钮都没有存在意义，已一并删除。
   ⚠️ 这条路径**不要**再退回「按滚轮触发退出序列」：实测 codex 的 ?1049h 开机只发一次、
   不随重画重发，在 TUI 活着时把它踢出备用屏会让画面停在不含 TUI 输出的缓冲区上，
   看起来像「冻住」且回不去。吞进入序列没有这个问题（从未进入 ⇒ 无需退出）。 */

/* ── 回放查询闸门（v0.12.4）───────────────────────────────────────────────
   ring 里除了画面字节，还夹着上一个 TUI 开机时发过的终端查询：\x1b[c（设备属性）、
   \x1b[6n / \x1b[5n（光标位置 / 状态）、\x1b]10;? 之类（配色）。xterm 会替终端**自动作答**，
   答案顺着 onData 灌进 pty，shell 不认这些字节就原样回显成
   `?1;2c` `1;1R` `0n` `]10;rgb:2424/2727/2b2b` —— 正是用户报的「白色遮挡时还有一串数字字母乱码」。
   实测（CDP 直查 xterm 5.5）：DA1 / DSR6 / DSR5 / OSC 10 / OSC 11 / OSC 4 六类全部会作答。
   对策：只在回放那一帧的解析期间把这几类注册成「吞掉不答」，写完 dispose 交还默认实现
   ⇒ 正在跑的 TUI 现场提问照样能得到答案，只有历史里的过期提问被静音。 */
const TERM_QUERY_OSC = [4, 10, 11, 12, 52];
function termWriteReplay(raw) {
  const gate = [];
  try {
    /* CSI 的私有前缀走独立派发表（注册 id 用 prefix 字段，写成 params 不生效——实测踩过）：
       \x1b[c \x1b[>c \x1b[?c（DA1/DA2/**DA3**）、\x1b[6n \x1b[5n \x1b[?6n（DSR）。
       实测漏掉 `?6n` 就会往 pty 吐一串 `?26;118R`。
       DA3（\x1b[?c）顺手也注册了，但要说清：grep 本仓 vendor 的 xterm 5.5，
       final:"c" 只注册了 primary 与 secondary 两个（{prefix:\"?\",final:\"c\"} **不存在**），
       所以在这个版本上 DA3 查询不会被作答 —— 这一条是**版本升级保险**，
       不是本次乱码的根因（原计划把它当根因，实测证伪）。 */
    for (const id of [{ final: 'c' }, { prefix: '>', final: 'c' }, { prefix: '?', final: 'c' },
                      { final: 'n' }, { prefix: '?', final: 'n' }])
      gate.push(term.parser.registerCsiHandler(id, () => true));
    /* DCS 这一类是本地实测补上的：原先整个闸门只管 CSI/OSC，漏了 DECRQPS。
       `ESC P $ q "q ESC \`（保护属性）与 `ESC P $ qr ESC \`（滚动区）都会被作答。
       实测（tests/verify_replay_gate.py，真代码抽取 + chromium，xterm 5.5 本仓 vendor）：
         不设防 ⇒ onData 收到 "\x1bP1$r0\"q" 与 "\x1bP1$r1;10r" 两个包
         注册后 ⇒ 两包消失，而对照组 \x1b[?6n 照常作答（不是把解析器整个闷掉）
       这些应答灌进 pty 后回显成 `P1$r0"q` / `P1$r1;10r`，与用户报的
       「白屏时夹带一串数字字母乱码」同形 —— 是 v0.12.4 那道闸门没覆盖完的分支。
       线序陷阱：中间码只有 `$`。多一个空格 intermediates 就变成 "$ "，压根匹配不上
       处理器，会得出"DECRQPS 不会作答"的假结论（本探针第一版就是这么错的）。 */
    gate.push(term.parser.registerDcsHandler({ intermediates: '$', final: 'q' }, () => true));
    // OSC 只在「是查询」时吞（带 ? 才是问，带颜色值是设色，不能误杀）
    for (const code of TERM_QUERY_OSC)
      gate.push(term.parser.registerOscHandler(code, s => String(s).includes('?')));
  } catch (e) { /* 注册失败就退回普通写入：宁可多几行乱码，也不能不显示画面 */ }
  term.write(raw, () => { while (gate.length) { try { gate.pop().dispose(); } catch (e) {} } });
}

/* 每帧 new TextDecoder() 是**正确性**问题，不只是浪费：
   UTF-8 多字节字符（中文、box-drawing、emoji）常被 WS 帧从中间劈开，
   独立解码器无法携带"半个字符"的状态 ⇒ 断点处固定吐出 U+FFFD。
   共用一个实例 + {stream:true} 才能把尾巴留到下一帧。
   每条新连接重置一次：上一连接残留的半个字符不该污染新会话的画面。 */
let termDecoder = new TextDecoder();
let termScanTail = '';
function termDecodeReset() { termDecoder = new TextDecoder(); termScanTail = ''; }
function termDecodeFrame(raw) {
  if (typeof raw === 'string') return raw;
  return termDecoder.decode(raw, { stream: true });
}

/* DECSET 扫描的两个便宜招：
   ① 预筛 —— 绝大多数帧里没有 `\x1b[?`，不必动那条全局正则；
   ② 带尾巴 —— `\x1b[?1003h` 恰好跨帧时（旧实现两帧都匹配不上，
      结果实时 TUI 开了鼠标跟踪却没被记下来，滚轮上报被闸门吃掉），
      把上一帧尾部 64 字符接在当前帧前面一起扫；同一条被扫到两次只是
      重复赋同一个值，幂等。
     64（2026-12-16，由 24 扩）：合并 DECSET 最长约 43B，24 的尾巴会切掉头部丢整条声明。 */
function termScanMouseFrame(text) {
  const chunk = termScanTail + text;
  termScanTail = text.slice(-64);
  if (chunk.indexOf('\x1b[?') < 0) return;
  termScanMouseMode(chunk);
}

function termScanMouseMode(text) {
  let m;
  TERM_DECSET_RE.lastIndex = 0;
  while ((m = TERM_DECSET_RE.exec(text))) {
    /* v0.13.84 分层：逐模式记账（h 加 l 删），live 由 want 派生。
       旧实现一条 `termMouseLive = (m[2]==='h')` 会被同帧里后到的非鼠标 DECSET
       无视、也被看门狗改写 —— app 意图和本端临时态必须分家，见文件上方分层注释。 */
    for (const n of m[1].split(';')) {
      if (!TERM_MOUSE_MODES.has(n)) continue;
      if (m[2] === 'h') termMouseWant.add(n); else termMouseWant.delete(n);
    }
    /* 2004 与鼠标同批扫描：不同 Set 是因为语义不同（一个是上报开关，一个是粘贴模式开关），
       混进 TERM_MOUSE_MODES 会让「鼠标开关」的判定多认一个不属于它的模式。 */
    if (m[1].split(';').indexOf('2004') >= 0) termBracketed = (m[2] === 'h');
  }
  termMouseLive = termMouseWant.size > 0;
  /* 非 shell 画像才落缓存：shell 里 TUI 的开关是「bash 存活期间的过客态」，
     缓存它 = 给 v0.8.1 乱码开回放后门。 */
  if (termSid && termSidAgent && termSidAgent !== 'shell')
    termWantCachePut(termSid, Array.from(termMouseWant));
}

/* 输入不许静默丢弃：现在的做法是「socket 没开就把 keystroke 吃掉」，用户对着冻屏打字
   而毫无反馈——正是静默不可用的另一半。改成显式失败 + 立刻确认重连在排队。
   不跨重连排队回放：半途敲下的一行被打进另一个上下文（比如重连后已经是别的程序）比丢更糟。 */
function termInputLost() {
  /* 输入进不去通常意味着 onclose 已排过重连；这里只补漏（连接在飞时不打扰它） */
  if (termSid && !termRcTimer && termWs && termWs.readyState !== 0) termScheduleReconnect(termWs);
  if (termInputWarned) return;
  termInputWarned = true;
  termToast('终端未连接，输入不会被送达（不排队重放，避免打进错误上下文）', 'err');
}

function termSend(data) {
  if (!termWs || termWs.readyState !== 1) { termInputLost(); return; }
  let payload = data;
  if (!termMouseLive) {
    payload = data.replace(TERM_MOUSE_REPORT_RE, '');
    if (!payload) return;   // 整帧都是鼠标上报 → 丢弃，别污染 pty
  }
  termWs.send(JSON.stringify({ data: payload }));
}

/* ── 重新可见 / 尺寸变化的统一出口 ─────────────────────────────────────────
   两条实测出来的坑：
   ① 容器被 display:none 藏起来时宽高为 0，此时 fit 会算出 1 行的怪尺寸 ⇒ 一律先判可见；
   ② pane 从 none→flex 重新显示后，xterm 的 DOM 渲染层不会自己补画 ⇒ 屏幕留白块
      （用户报的「切页面 / 换会话标签后有白色遮挡」）。重新可见时把全部行 refresh 一遍。
   ResizeObserver 在 0→实际尺寸那一刻自动进来；浏览器标签页切回来走 visibilitychange。 */
let termPaintedAt = '';
/* 本客户端是否主张终端尺寸所有权（B2 / paseo 融合）。
   场景：桌面正开着 vim（120×40），手机端同一个会话的页面在后台被 ResizeObserver
   或 visibilitychange 唤醒，发来一个 80×24 ⇒ 桌面的 vim 被压扁。用户看到的是
   「我什么都没做，终端自己乱了」，极难归因。
   规则：只有**前台且用户主动**的那一端才 claim；后台端只 update（服务端会静默忽略
   非所有者的 update）。claim 一次即置位，之后本端的几何变化继续以主人身份更新。 */
let termSizeClaimed = false;
function termVisible() {
  const el = $('termEl');
  return !!(el && el.clientWidth && el.clientHeight);
}
/* ── 连接分级探测（借鉴 t3code connection-runtime 思路，只借逻辑不抄代码）──────────
   本块 = 「命名常量 + 纯函数」：不读 DOM、不注册监听、加载时零副作用，
   便于静态测试从源码断言，也便于 node -e 单独加载跑数值判据。
   与运行时的耦合点（visibilitychange 探测 / 退避计数 / offline 守卫）在下方函数里标注。
   纯块起止用 conn-probe:pure-begin / pure-end 包住，供 tests/test_conn_probe.py 抽取。 */
/* conn-probe:pure-begin */
const CONN_PROBE_LAN_MS = 3000;         // LAN 直连：轻量探测超时 3s
const CONN_PROBE_TUNNEL_MS = 15000;     // 隧道 / Tailscale：轻量探测超时 15s
const CONN_RC_MAX_MS = 300000;          // 退避上限：5 分钟（抖动后也不超过）
const CONN_RC_JITTER_RATIO = 0.2;      // 抖动幅度 ±20%

/* 判连接来源档：内网/LAN 直连 vs 隧道/外网。纯函数，只吃入参 host，不读 location。
   - localhost / 127.0.0.1 / ::1 / .local / 10.* / 172.16-31.* / 192.168.* / 169.254.* / fc00::/7 ⇒ LAN
   - *.ts.net / *.tailnet / tailscale 域名 / Tailscale 100.64/10 CGNAT / 其余公网域名 ⇒ 隧道 */
function connIsTunnelHost(host) {
  const h = String(host || '').toLowerCase().replace(/^\[|\]$/g, '');
  if (!h) return false;
  if (h === 'localhost' || h === '127.0.0.1' || h === '::1') return false;
  if (h.endsWith('.local')) return false;
  if (/^10\./.test(h) || /^192\.168\./.test(h) || /^169\.254\./.test(h) ||
      /^172\.(1[6-9]|2[0-9]|3[0-1])\./.test(h)) return false;
  if (/^f[cd][0-9a-f]{2}:/i.test(h)) return false;            // IPv6 ULA fc00::/7
  if (h.endsWith('.ts.net') || h.endsWith('.tailnet') || /(^|\.)tailscale/.test(h)) return true;
  // 其余（含公网域名、Tailscale 100.64/10 CGNAT 段）一律按隧道档
  return true;
}

/* 按连接来源选分级探测超时：LAN 3s / 隧道 15s。纯函数。 */
function pickProbeTimeoutMs(host) {
  return connIsTunnelHost(host) ? CONN_PROBE_TUNNEL_MS : CONN_PROBE_LAN_MS;
}

/* 保留现有指数退避档位（TERM_RC_DELAYS）作为基数，补「抖动 + 5 分钟硬上限」。
   纯函数：baseMs / rand 都是入参（运行时 rand=Math.random，测试给固定值便于复现）。 */
function pickBackoffMs(baseMs, rand) {
  const r = (typeof rand === 'number' && isFinite(rand)) ? Math.min(1, Math.max(0, rand)) : 0.5;
  const jitter = 1 + (r * 2 - 1) * CONN_RC_JITTER_RATIO;   // ±20%
  return Math.round(Math.min(Math.max(0, baseMs) * jitter, CONN_RC_MAX_MS));
}

/* 离线守卫（纯函数）：offline 时暂停重试计数，不把离线期间的失败累计进退避。 */
function connOnline(nav) { return !(nav && nav.onLine === false); }
function connRetryAllowed(online) { return online !== false; }
function connNextAttempt(attempt, online) {
  return connRetryAllowed(online) ? (attempt | 0) + 1 : (attempt | 0);
}
/* conn-probe:pure-end */

/* 前台探测定时器（运行时状态，非纯块）：与心跳定时器一样，同一时刻只许有一条。 */
let termProbeTimer = null;

/* 尺寸意图（B2）：claim = 「我是主人，按我的尺寸来」；update = 「我只是几何变了」。
   服务端对非所有者的 update 一律静默忽略 ⇒ 后台手机端偷不走 PTY 尺寸。
   force（连接建立 / 重连 / 点芯片 / 自愈）一律 claim：那是用户主动动作，
   也保证至少有一端能拿到所有权（否则谁都只发 update，尺寸会永远卡在 80×24）。 */
function termSizeIntent(force) {
  if (force) return 'claim';
  if (document.hidden) return 'update';   // 后台标签/切走的手机：不夺权
  return termSizeClaimed ? 'claim' : 'update';
}
function termSendSize(cols, rows, force) {
  if (!termWs || termWs.readyState !== 1) return;
  const intent = termSizeIntent(force);
  try {
    termWs.send(JSON.stringify({ type: 'resize', intent: intent, cols: cols, rows: rows }));
    if (intent === 'claim') termSizeClaimed = true;
  } catch (e) { /* 正在关：交给 onclose */ }
}

/* 几何变化走 debounce，force 走立刻。
   debounce 只压几何变化：连拖窗口时中间那些尺寸一个都不必真的下发，
   ioctl + 整屏 refresh 才是最贵的那部分。 */
let termRepaintTimer = null;
function termRepaint(force) {
  if (!term || !termFit) return;
  if (!termVisible()) { termPaintedAt = ''; return; }
  if (force) {
    if (termRepaintTimer) { clearTimeout(termRepaintTimer); termRepaintTimer = null; }
    termRepaintNow(true);
    return;
  }
  if (termRepaintTimer) clearTimeout(termRepaintTimer);
  termRepaintTimer = setTimeout(() => { termRepaintTimer = null; termRepaintNow(false); },
                                TERM_RESIZE_DEBOUNCE_MS);
}
function termRepaintNow(force) {
  try { termFit.fit(); } catch (e) {}
  const size = term.cols + 'x' + term.rows;
  // pty 那边可能被别的客户端改过尺寸，重连时（force）无条件报一次当前行列
  if ((size !== termPaintedAt || force)) termSendSize(term.cols, term.rows, force);
  termPaintedAt = size;
  try { term.refresh(0, term.rows - 1); } catch (e) {}
  termHealNow();   // 隐藏期间攒下的「回放只剩半屏」在这里补做
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) termRepaint(); });

/* ── 心跳 / 看门狗（每个 socket 最多一条心跳定时器）────────────────────────────
   半开连接（手机切网络的典型形态）表现为 TCP 还在、WS readyState 仍是 1、但永不回数据：
   只有应用层往返能识破它，所以判据是「回执账本」而不是 readyState。 */
function termSockOpen(ws) { return !!ws && ws === termWs && ws.readyState === 1; }
function termIsHb(text) {
  if (!text || text.charCodeAt(0) !== 123) return false;   // 不以 '{' 开头的帧不去解析，省掉每帧 try
  try { return JSON.parse(text).type === 'hb'; } catch (e) { return false; }
}
function termHbStop() {
  if (termHbTimer) { clearInterval(termHbTimer); termHbTimer = null; }
  if (termHbDeadline) { clearTimeout(termHbDeadline); termHbDeadline = null; }
  if (termProbeTimer) { clearTimeout(termProbeTimer); termProbeTimer = null; }
  termHbLastReply = 0; termHbLastSend = 0; termHbBaseline = 0;
}
function termHbSend(ws) {
  termHbLastSend = Date.now();
  try { ws.send('{"type":"hb"}'); } catch (e) { /* 正在关：交给 onclose */ }
}
/* 两个定时器各司其职，而不是一个轮询 tick：发帧按 15s 节流，判死按「回执 +30s」精确定点。
   后台标签页会被浏览器节流，所以判死不能只靠这个定时器：另有一条按账本补算的唤醒路（termLinkWake）。 */
function termHbArm() {
  if (termHbDeadline) clearTimeout(termHbDeadline);
  termHbDeadline = setTimeout(termHbTimeout, TERM_HB_DEAD_MS);
}
function termHbStart(ws) {
  termHbStop();                       // 先收上一条线的，绝不留下第二个定时器
  termHbBaseline = Date.now();        // 还没有回执时，以「本连接建立时刻」为账本基准
  termHbSend(ws);                     // 连上立刻首发：一次往返即确认链路，也尽早把画面判活
  termHbArm();
  termHbTimer = setInterval(termHbSendTick, TERM_HB_SEND_MS);
}
function termHbSendTick() {
  const ws = termWs;
  if (!ws) { termHbStop(); return; }                     // 已解绑：心跳自己收口，不等 close 事件
  if (ws.readyState !== 1) return;                       // closing/closed：由 onclose 进重连
  termHbSend(ws);
}
function termHbTimeout() {
  termHbDeadline = null;
  const ws = termWs;
  if (!ws) { return; }
  if (ws.readyState !== 1) return;                       // 已经断了：close 事件在负责重连
  if (Date.now() - (termHbLastReply || termHbBaseline) < TERM_HB_DEAD_MS) { termHbArm(); return; }  // 回执刚来过：重新武装，不误杀
  termHbFail(ws);
}
function termHbReply(ws) {
  if (!termSockOpen(ws)) return;
  if (termProbeTimer) { clearTimeout(termProbeTimer); termProbeTimer = null; }  // 轻量探测已回执：撤掉探测定时器
  termHbLastReply = Date.now();
  termRcAttempt = 0;        // 退避只在这里清零：真往返过 = 链路确实通了
  termInputWarned = false;
  termToastClear();         // 「正在重连」那条提示到此结案
  termHbArm();              // 每一次回执都把 30s 看门狗拨回原点
}
function termHbFail(ws, deadMs) {
  termHbStop();
  termNotice('[心跳超时：' + Math.round((deadMs || TERM_HB_DEAD_MS) / 1000) + 's 无回执，判定链路半开——主动断开重连]');
  try { ws.close(); } catch (e) {}
  /* 半开时浏览器可能迟迟不派发 onclose，重连不能干等它；termRcTimer 有则不重复排 */
  termScheduleReconnect(ws);
}

/* ── 退避重连（全仓唯一待触发重连；任何新连接/解绑都先作废它）─────────────────── */
function termRcCancel() { if (termRcTimer) { clearTimeout(termRcTimer); termRcTimer = null; } }

function termScheduleReconnect(ws) {
  if (ws && termWs !== ws) return;        // 迟到的旧事件不驱动重连
  if (termRcTimer) return;                // 同一条线只许排一次（防重入：visibility/online/close 同时进来）
  if (!termSid) return;                   // 已解绑 / 会话已结束 ⇒ 不复活用户已经离开的会话
  const online = connIsOnline();          // 离线守卫：navigator.onLine === false ⇒ 暂停重试计数
  const base = TERM_RC_DELAYS[Math.min(termRcAttempt, TERM_RC_DELAYS.length - 1)];  // 保留现有指数退避档位
  const delay = pickBackoffMs(base, Math.random());   // 补抖动 + 5 分钟硬上限
  termRcAttempt = connNextAttempt(termRcAttempt, online);  // offline：不推进计数（离线失败不累计进退避）
  const stRc = $('termStatus');
  if (stRc) { stRc.className = 'term-status st-rc'; const txRc = $('termStatusTxt'); if (txRc) txRc.textContent = '重连中（第 ' + termRcAttempt + ' 次，' + Math.round(delay / 1000) + 's 后）'; }
  termNotice('[连接中断——自动重连中，第 ' + termRcAttempt + ' 次（' + Math.round(delay / 1000) + 's 后）]');
  termToast('终端连接中断，正在重连（第 ' + termRcAttempt + ' 次）', 'err');
  termRcTimer = setTimeout(termRcFire, delay);
}

function termRcFire() {
  termRcTimer = null;
  if (!termSid) return;                                   // 等待期间用户已解绑/切实体
  const ws = termWs;
  if (ws && ws.readyState === 1 && termHbTimer) return;   // 期间已被别的入口接活
  /* 重连前先向服务端对一次账。必须对账的实测理由：4404（会话不存在）是服务端在 accept
     之前 close 的，浏览器拿不到那个业务码，只能看到握手被拒→1006（与“链路断了”同签名）。
     不对账就会对着一个已经不存在的 sid 无限重连——正是「陈旧的重试环复活用户已经离开的会话」。
     拿不到清单（live=null，接口错）时不下结论，照旧重连；只有服务端明确说「清单里没它了」才停。 */
  termRefreshList().then(live => {
    if (!termSid) {                     // 对账结果：会话已不在清单（termRefreshList 顺手解了绑）
      termToast('终端会话已结束，请重新打开', 'err');   // 那条路径原本只往缓冲区写一行，补上可见失败
      return;
    }
    termConnect(termSid, termSidAgent, { reconnect: true });
  });
}

/* 回前台 / 网络恢复：iOS 与安卓后台会冻掉定时器，切回前台那一刻按账本补算一次。
   只走唯一的重连出口，且靠 termRcTimer 去重 ⇒ 不会开出第二个 socket。 */
function termLinkWake() {
  if (!termSid) return;
  const ws = termWs;
  if (!ws || ws.readyState === 0) return;                 // 无绑定 / 连接在飞：交给它自己的事件
  if (ws.readyState !== 1) { termScheduleReconnect(ws); return; }
  if (termHbTimer && Date.now() - (termHbLastReply || termHbBaseline) >= TERM_HB_DEAD_MS) termHbFail(ws);
}
window.addEventListener('online', termLinkWake);

/* 连接来源的在线判据：navigator.onLine === false ⇒ 离线（离线守卫的取数口）。 */
function connIsOnline() {
  return connOnline(typeof navigator !== 'undefined' ? navigator : null);
}

/* 回前台先探测：visibilitychange 变可见时不立刻全量重连，先在现有 socket 上发一帧
   hb 轻量探测，按连接来源分级等回执（LAN 3s / 隧道 15s）——只有探测超时才走全量重连。
   离线（navigator.onLine === false）或链路已断时跳过探测，交回 termLinkWake 原路；
   重试预算的离线暂停由 termScheduleReconnect 内的 connNextAttempt 保证。 */
function termProbeThenWake() {
  if (!termSid) return;
  const ws = termWs;
  if (!connIsOnline() || !ws || ws.readyState !== 1) { termLinkWake(); return; }
  const since = termHbLastReply;
  termHbSend(ws);
  if (termProbeTimer) { clearTimeout(termProbeTimer); termProbeTimer = null; }
  const probeMs = pickProbeTimeoutMs(typeof location !== 'undefined' ? location.hostname : '');
  termProbeTimer = setTimeout(() => {
    termProbeTimer = null;
    if (!termSockOpen(ws)) return;           // 期间已换绑/断开：交给原事件
    if (termHbLastReply !== since) return;   // 探测窗口内来了新回执 ⇒ 链路通，不重连
    termHbFail(ws, probeMs);                // 无回执 ⇒ 判定半开，才走全量重连
  }, probeMs);
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) termProbeThenWake(); });

/* 连接中反馈：终端区顶部一条 2px 走马灯。不往缓冲区写字，回放到了自然被盖掉。 */
function termConnecting(on, ws) {
  if (ws && termWs !== ws) return;   // 迟到的旧连接事件不算数
  const pane = $('termPane');
  if (pane) pane.classList.toggle('connecting', !!on);
  /* Task3 状态条：连接中/已连接/无会话（重连中由 termScheduleReconnect 置 st-rc）。
     v0.13.242：第三态是**由绑定事实派生**的，不再由调用点决定。
     2026-12-02 实测红基线（影子实例 :3199 + 真 chromium，点侧栏 ▶ 启动 omp）：
     t=1587ms 时 `termSid=null`、`termWs=null`，而这里无条件写 st-ok ⇒ 用户看到
     「黑屏 + 已连接」，只能靠刷新自愈。与 v0.13.241 修的「黑屏」是同一观感的两条路径
     （那条是 termAutoAttach 的空清单，这条是 termDetach / 冷启动窗口）。
     判据：没有 termSid 就没有「已连接」这个说法。 */
  const bound = (typeof termSid !== 'undefined') && !!termSid;
  const st = $('termStatus');
  if (st) {
    st.className = 'term-status ' + (on ? 'st-conn' : (bound ? 'st-ok' : 'st-off'));
    const tx = $('termStatusTxt');
    if (tx) tx.textContent = on ? '连接中…' : (bound ? '已连接' : '无会话');
  }
}

/* ring 是「最近 64KB 原始输出」，对整屏 TUI 往往只剩最后几帧增量：回放完屏幕大半是空的，
   而同尺寸 resize 不会让内核发 SIGWINCH ⇒ TUI 永不重画，白块就一直挂着
   （CDP 实测：换标签 / 离开页面回来后 26 行里 21 行空白，挪一次尺寸立刻满屏）。
   这里在回放之后确认画面确实空了，才把 pty 尺寸挪一行再挪回来逼它重画整屏。
   回放落在隐藏态时先挂着（termHealPending），等 termRepaint() 在重新可见时补做。 */
let termHealPending = false;
/* force = 不看空白率，一律整屏重建。给「差分行渲染」的整屏 TUI 用（见 termAltAgent）。 */
let termHealForce = false;
function termHealBlank(force) {
  termHealPending = true;
  if (force) termHealForce = true;
  setTimeout(termHealNow, 250);
}

/* ── 差分行渲染的整屏 TUI：连接后必须强制整屏重建（PT-20261030-01）──────────
   为什么单列一张名单：hub 从 v0.13.83 起恒用主屏 —— `?1049h` 当场吞掉并 term.clear()
   （见 termAltScreenBlock）。但有一类 TUI（pi-tui 的 TuiAltScreen，dsh 在用）只重画
   **与上一帧不同的行**，且把备用屏当空白画布。于是两份状态会分叉：
     · TUI 的模型里：第 3 行还是 `you › …`、第 20 行还是提示符；
     · 我们的屏幕上：term.clear() 之后只剩 ring 尾巴重放出来的半屏。
   没变化的行**永远不会被重画** ⇒ 换会话 / 断线重连 / 刷新页面后长期挂着半屏空白。
   实测（真 pty + 影子实例 3113 + chromium，2026-10-30）：dsh 重连后 26 行里 21 行空白；
   把 pty 尺寸挪一行再挪回来（SIGWINCH）后整屏 26 行立刻补齐。
   ⚠️ 为什么不一刀切对所有 agent 都做：claude / opencode / jcode 虽也发 `?1049h`，但每帧
   整屏重画（cursor home + 全量帧）或走行内输出 ⇒ 自己就会补上；对它们发 resize 只会让
   scrollback 重新折行、凭空多出一次重排。名单只收「差分渲染」这一类。
   新增这类 agent 时：先确认它只重画变化行（`?2026h` 同步块里只有少数行），再加进来。
   2026-12-15 增 freehand：prompt_toolkit `full_screen=log is not None`
   （freehand/tui.py:765、1521，ui.py:1652 手写 ?1049h、1674 结束才退出），渲染器只重画
   变化行，与 dsh 同类。实测两轮交互：启动 2× ?1049h（信任菜单＋主界面）＋鼠标
   1000/1003，轮内零备用屏进出、零整屏重画 ⇒ 「页面无法滚动」是全屏 TUI 的固有形态
   （备用屏按设计无 scrollback，滚轮被鼠标协议送给 app），**不是本名单能治的**；
   本条只治该类在重连/刷新回放后「清过屏＋64KB 尾巴半屏」的空白（强制整屏重建）。
   滚动诉求的出口是 freehand 自有 web 界面或行内（非全屏）输出，另行裁定。 */
const TERM_ALT_DIFF_AGENTS = ['dsh', 'freehand'];
function termAltAgent(agent) {
  return !!agent && TERM_ALT_DIFF_AGENTS.indexOf(String(agent)) >= 0;
}

/* ── 终端链接带外通道：登录(auth_url) / 页面(page_url) 两路（v0.13.87）──────
   场景（v0.13.64 原意）：手机上跑 `claude setup-token` / 任何 OAuth 登录，登录 URL
   只出现在 pty 输出里。窄屏上那串 URL 要靠肉眼抄 —— 又长又断行，抄错一个字符就白跑。
   这里把 URL 提成**可点按钮**：一眼可按，按完直接开浏览器。

   ★ v0.13.87 改了两件事（用户报障「嵌入式终端总是提示登录链接，实际所有终端我都
     不需要登录」）：
     ① **文案不许再一律叫「登录」**。旧实现只有一条通道、文案写死「检测到登录链接」，
        于是 agent 印一条文档/仓库地址（`See https://github.com/openai/codex`）也弹
        「检测到登录链接」——纯误报。现在两路各说各话：真相来源是服务端的 `type`
        字段，前端**不猜**（猜 = 第二份会漂的真相）。连画在终端里的那行标记也跟着分：
        登录路 `[登录链接]`，页面路 `[链接]`。同理不再把 URL 写死成洋红/紫色（那颜色
        本身就是「登录」的暗示），统一次要色。
     ② 两条通道各自去重（服务端按 `通道|URL` 分键），故这里不需要额外状态。
   为什么默认不自动开：现代浏览器只允许「用户手势内」window.open，程序性调用会被拦成
   弹窗 ⇒ 用户看到的是"点了没反应"，比不给按钮更糟。服务端只在**登录路**且输出里
   明说 "press enter to open" 之类时才给 auto=true；页面路恒为 false —— 普通链接
   绝不该替用户自动弹浏览器。 */
function termLinkAnno(kind, url, auto) {
  const safe = String(url || '');
  if (!/^https?:\/\//i.test(safe)) return;     // 双保险：只放行 http/https
  const isAuth = kind === 'auth';
  /* 画面上也留一行可复制的纯文本：按钮被拦、或用户想手动拷时仍有出路。
     刻意用 OSC 8 之外的方式（普通可见文本）—— 它要"看得见"，不是隐藏超链接。
     用 [90m（次要色）而非旧版的 [95m（洋红）：颜色不该暗示"这是登录"。 */
  const note = '\r\n\x1b[90m[' + (isAuth ? '登录链接' : '链接') + '] ' + safe + '\x1b[0m\r\n';
  try { if (term) term.write(note); } catch (e) {}
  const open = () => { try { window.open(safe, '_blank', 'noopener'); } catch (e) { toast('请手动复制上面的链接', 'err'); } };
  /* toast() 的签名是 (msg, cls)，**没有** onClick 参数（01-core-boot.js:283）——
     早先这里多传了个 open 当第三参，函数会静默忽略 ⇒ 按钮点不动。这里显式
     把 toast 节点改成可点，而不是给 toast() 硬加参数（那会波及其余 40+ 调用方）。 */
  try {
    const el = toast(isAuth ? '检测到登录链接，点此打开 ↗' : '检测到链接，点此打开 ↗', 'info');
    if (el) {
      el.style.cursor = 'pointer';
      el.style.textDecoration = 'underline';
      el.addEventListener('click', open);
      el.title = safe;
    }
  } catch (e) { open(); }
  if (auto) open();
}
/* 兼容别名：v0.13.64 的旧名。仓内已无调用方（帧处理改走 termLinkAnno），
   保留它是给「端侧仍缓存着旧 hub.js 片段」留一条不断链的路。 */
function termAuthUrl(url, auto) { termLinkAnno('auth', url, auto); }
/* 数「视口内」的空行 —— 必须从 viewportY 起算，不能从缓冲区第 0 行起算。
   buffer.active.getLine(0) 是**绝对坐标**，即 scrollback 的最老一行；
   一旦屏上有历史（输出超过一屏、或用户滚动过），0..rows-1 读到的是早滚出屏幕的旧行，
   与用户此刻看到的画面无关。旧写法在这里空耗两个后果：
     · 画面明明全白，绝对行却有内容 ⇒ blank 偏低 ⇒ 自愈被误抑制（P2-8 的实际症状）
     · 反之画面有内容但顶部历史是空的 ⇒ 会对着不白屏的 pty 乱发 resize 打扰它
   抽成函数是为了能在真浏览器里取证（tests/verify_term_heal_viewport.py 会
   同时算新旧两种口径，红绿放在同一份产物里对比）。 */
function termViewportBlankRows(t) {
  const b = t.buffer.active;
  const rows = t.rows;
  const top = (typeof b.viewportY === 'number' && b.viewportY >= 0) ? b.viewportY : 0;
  let blank = 0;
  for (let i = 0; i < rows; i++) {
    const l = b.getLine(top + i);
    if (!l || !l.translateToString(true).trim()) blank++;
  }
  return blank;
}

function termHealNow() {
  if (!termHealPending || !term || !termWs || termWs.readyState !== 1 || !termVisible()) return;
  termHealPending = false;
  const force = termHealForce;
  termHealForce = false;
  const blank = termViewportBlankRows(term);
  /* force 档只对差分行渲染的 TUI 生效（调用方已用它把关），这里不再看空白率：
     它们的「看起来有内容」恰恰可能是**过期**内容，空白率判据会放它过去。 */
  if (!force && blank * 3 < term.rows * 2) return;   // 画面有内容就别去打扰 pty
  const c = term.cols, r = term.rows;
  /* 自愈是**主动干预**（不是被动的几何变化），两帧都必须 claim：
     一是它得能真的改到尺寸，二是顺手把所有权收回本端——白块往往正是被别的端
     改小尺寸压出来的。它有自己的 120ms 定时器，不经过 resize debounce。 */
  termSendSize(c, Math.max(1, r - 1), true);
  setTimeout(() => termSendSize(c, r, true), 120);
}

/* ── 渲染器选择 ────────────────────────────────────────────────────────────────
   实测（@xterm/xterm 6.0.0，grep vendor/xterm.js）：核心只内置 DomRenderer，
   `_createRenderer()` 直接 `createInstance(DomRenderer, ...)` —— 每个字符格子是一个
   DOM <span>，80×24 就 1920 个节点，scrollback 5000 行上限下最多约 40 万节点在 DOM 里。
   原生终端是 GPU 画的位图，这是「跟系统终端差很远」的首要技术原因。
   WebGL 渲染器是**独立包**，必须自己挂：挂不上就留 DOM（慢，但不白屏）。
   必须在 term.open() **之后**挂：渲染器要拿真实 DOM 容器。 */

/* 渲染器偏好：URL `?term=webgl|dom` 优先（并记进 localStorage），其次 localStorage，
   `?term=auto` 清除记忆回到默认。留这个后门是因为「哪个渲染器能用」取决于客户端字体与
   GPU，服务端看不见也测不到 —— 出事时用户能自己一键切，不用等我。
   `canvas` 曾是中间档，xterm 6.0 已移除该 addon（peerDependencies 仍锁 `^5.0.0`，
   取证见 vendor/README.md）⇒ 老链接里的 `?term=canvas` 现在**显式降级 dom 并告警**，
   不静默改写成别的档：留着旧 URL 的人要能看见"这条后门没了"，否则他只会当成
   "改了参数没生效"再来报一次。 */
function termRendererPref() {
  try {
    const q = new URLSearchParams(location.search).get('term');
    if (q === 'auto') { lsRemove('hubTermRenderer'); return ''; }
    if (q === 'canvas') {
      console.warn('[term] ?term=canvas 在 xterm 6.0 已不存在（canvas addon 停止维护且不兼容 6.0）→ 按 dom 处理');
      lsSet('hubTermRenderer', 'dom');
      return 'dom';
    }
    if (/^(webgl|dom)$/.test(q || '')) {
      lsSet('hubTermRenderer', q);
      return q;
    }
    // 走 01 分片的 lsGet 守卫（隐私模式/配额满时不抛，见 tests/test_ls_guard.py）
    const s = lsGet('hubTermRenderer', '');
    if (s === 'canvas') {
      console.warn('[term] 本地记忆的渲染器偏好 canvas 已失效（xterm 6.0 移除该 addon）→ 按 dom 处理');
      lsSet('hubTermRenderer', 'dom');
      return 'dom';
    }
    return /^(webgl|dom)$/.test(s || '') ? s : '';
  } catch (e) { return ''; }
}

/* CJK 字形可用性探测 —— 决定敢不敢用 GPU/Canvas 渲染器。
   为什么需要这道闸：GPU/Canvas 渲染器把每个字形光栅化进一张纹理图集，对「不是来自字体栈
   里点名的那几个字体、而是靠 generic monospace 兜回来的 CJK」处理很差 —— 汉字被画成白色
   方块/空白，同一行的拉丁字母却完全正常（siteboon/claudecodeui#822 同款）。
   DOM 渲染器走浏览器原生文本渲染，字体回退链是完整的，永远不会出这个问题（代价是慢）。
   探测法：用**同一个字体栈**在 canvas 2d 上画「中」，再画一个私用区码点（正常字体必然缺
   该字形，会画成缺字方块）；两者墨迹量接近 ⇒ 「中」画出来的也是缺字方块而不是汉字。
   探测本身失败时返回 true（不阻断，维持原行为）—— 闸门只该在确证有问题时落下。 */
function termCjkUsable() {
  try {
    const cv = document.createElement('canvas');
    cv.width = 48; cv.height = 48;
    // willReadFrequently：这块画布的唯一用途就是 getImageData 读回像素量字形墨水，
    // 默认（GPU 后端）每次 readback 都会强制同步回读，Chrome 实测会刷
    // 「Multiple readback operations using getImageData are faster with the
    //  willReadFrequently attribute set to true」并走慢路径（2026-10-31 控制台实测）。
    const cx = cv.getContext('2d', { willReadFrequently: true });
    if (!cx) return true;
    // 字体栈里带换行缩进，先压成单行空白再交给 canvas font 解析
    const stack = cssToken('--term-font', 'monospace').replace(/\s+/g, ' ');
    const ink = ch => {
      cx.clearRect(0, 0, 48, 48);
      cx.font = '28px ' + stack;
      cx.fillStyle = '#ffffff';
      cx.fillText(ch, 4, 34);
      const d = cx.getImageData(0, 0, 48, 48).data;
      let n = 0;
      for (let i = 3; i < d.length; i += 4) if (d[i] > 40) n++;
      return n;
    };
    const zh = ink('\u4e2d');       // 中
    if (zh <= 0) return false;       // 汉字一个像素都没画出来
    const tofu = ink('\ue000');      // 私用区：正常字体必然缺字形
    return Math.abs(zh - tofu) > 10;
  } catch (e) { return true; }
}

/* 诊断出口：控制台里 `hubTermDiag()` 可查渲染器/CJK/字体栈，排障不用猜。 */
window.hubTermDiag = function () {
  return {
    renderer: termRendererName,
    pref: termRendererPref(),
    cjkUsable: termCjkUsable(),
    font: cssToken('--term-font', '')
  };
};

/* WebGL 图集显存止血（v0.13.60）：webgl 渲染器把每个用到的字形光栅化进一张纹理
   图集，上游只按 LRU 换页、**从不主动清空**；终端会跑数小时（长会话 / tail -f / 编译进度），
   字形集单调增长 ⇒ 图集页用满后换页开销上升，长期挂着会出现显存占用偏高、GPU 进程吃紧。
   上游 5.5.0 与 6.0.0 都提供公开的 `clearTextureAtlas()`，本项目从未调用过 ⇒ 这是未修态。
   这里定时调它：字形表是**惰性重建**的（清掉后用到哪个字形重新光栅化，多一次几十微秒的工作），
   换来显存不单调涨。放在终端不可见时跳过，不打扰后台标签页。 */
const TERM_ATLAS_SWEEP_MS = 120000;
function termAtlasSweep(addon) {
  const tick = () => {
    if (!termVisible() || document.hidden) return;
    try { addon.clearTextureAtlas(); } catch (e) {
      /* 上游若改签名就安静停掉这条止血线：宁可显存涨，也不能因为清理失败把终端带崩 */
      console.warn('[term] 图集清理失败，已停用定时清理：' + ((e && e.message) || e));
      clearInterval(id);
    }
  };
  const id = setInterval(tick, TERM_ATLAS_SWEEP_MS);
  /* term 是全局单例、整个页面生命周期不 dispose，所以定时器不用随 term 清理 */
  return id;
}

function termLoadRenderer() {
  const pref = termRendererPref();
  if (pref === 'dom') {
    termRendererName = 'dom';
    console.info('[term] 渲染器：dom（按 ?term=dom / localStorage 指定）');
    return;
  }
  if (!termCjkUsable()) {
    /* 中文是硬需求，性能是软需求：宁可慢，不能看不见字。 */
    termRendererName = 'dom';
    console.warn('[term] 字体栈取不到 CJK 字形（汉字会画成方块）→ 放弃 GPU，改走 DOM 渲染');
    return;
  }
  /* 只有 GPU 一档，失败即 DOM：canvas addon 的 peerDependencies 仍锁 @xterm/xterm ^5.0.0，
     与 6.0 不兼容（取证见 vendor/README.md），挂着它只会得到一个白屏的终端。 */
  let tries = [
    ['webgl', window.WebglAddon && window.WebglAddon.WebglAddon]
  ];
  if (pref === 'webgl') tries = tries.filter(t => t[0] === pref);
  for (let i = 0; i < tries.length; i++) {
    const name = tries[i][0], Ctor = tries[i][1];
    if (typeof Ctor !== 'function') continue;
    try {
      const addon = new Ctor();
      term.loadAddon(addon);
      /* WebGL 上下文会被系统回收（GPU 进程崩溃 / 驱动重置 / 标签页后台久了被丢弃）。
         xterm 会自己摘掉渲染器退回 DOM，这里补一条可见日志 + 强制重画把画面补回来。 */
      if (name === 'webgl') {
        if (addon.onContextLoss) addon.onContextLoss(() => {
          termRendererName = 'dom';
          console.warn('[term] WebGL 上下文丢失，已回落 DOM 渲染');
          try { term.refresh(0, term.rows - 1); } catch (e) {}
        });
        if (typeof addon.clearTextureAtlas === 'function') termAtlasSweep(addon);
      }
      termRendererName = name;
      console.info('[term] 渲染器：' + name);
      return;
    } catch (e) {
      console.warn('[term] ' + name + ' 渲染器不可用：' + ((e && e.message) || e));
    }
  }
  termRendererName = 'dom';
  console.warn('[term] 未挂上 WebGL 渲染器，停留在 DOM 渲染（可用但会卡）');
}

function ensureTerm() {
  if (term) return;
  // 字号 / 字族 / 配色全部取自 index.html 的 --term-* token（唯一真值源）。
  // 改前是 fontSize:13 + 'Menlo,Consolas,monospace' + 全灰 ANSI：字号不落在站点音阶内、
  // 缺 CJK 等宽导致中文掉字体、16 色全是灰阶导致 ls/git diff 的着色输出完全看不出区别。
  const T = (k, fb) => cssToken('--term-' + k, fb);
  term = new window.Terminal({
    /* allowProposedApi 必须开：term.unicode（Unicode11 宽字符）是 proposed API，
       不开的话写 `term.unicode.activeVersion='11'` 会抛
       "You must set the allowProposedApi option to true" —— 实测踩到（09-29 CDP 取证）。
       它只解锁 proposed 接口访问，不改变已有行为。 */
    allowProposedApi: true,
    fontSize: cssNum('--term-fs', 14),
    lineHeight: cssNum('--term-lh', 1.5),
    fontFamily: T('font', 'monospace'),
    cursorStyle: 'bar', cursorBlink: true, scrollback: 5000,
    /* v0.13.63 滚轮灵敏度：xterm 6.0 新增 consumeWheelEvent 里有
       `if (|deltaY| < 50) r *= 0.3` 再 `Math.floor` 取整 —— 默认 scrollSensitivity=1
       时，一格标准滚轮(deltaY=120，行高 24px) 只走 120/24*0.3 = 1.5 → 取整 1~2 行。
       实测（CDP 真派发，2000 行 scrollback、24 行视口）：
         sens=1  → 2.1 行/格   sens=3 → 6.2   sens=5 → 10.5   sens=10 → 20.8（严格线性）
       也就是说默认配置下要从底部滚到顶得摇约 940 格，体感就是「无法上翻」。
       5.5.0 没有这段逻辑（A/B 实测两版行为一致），但 5.5 是按 deltaY/行高 走的，
       同样幅度的滚动本来就该是 5 行/格 ⇒ 6.0 的 0.3 折相当于把滚动体验砍到 1/5。
       取 5：与「不按 6.0 打折时的自然值」(5 行/格) 对齐，滚到顶约 390 格，
       且按住 Alt/Ctrl/Shift 仍走 fastScrollSensitivity(=5) 走得更远，不丢快速滚动能力。 */
    scrollSensitivity: 5,
    theme: {
      /* 兜底值与 token 真值同步为深色（黑底白字），token 缺失时也不回浅色 */
      background: T('bg', '#000000'), foreground: T('fg', '#ffffff'),
      cursor: T('cursor', '#ffffff'), cursorAccent: T('bg', '#000000'),
      selectionBackground: T('sel', '#b0d0ff40'),
      black: T('black', '#7f7f7f'), red: T('red', '#cd3131'), green: T('green', '#0dbc79'), yellow: T('yellow', '#e5e510'),
      blue: T('blue', '#2472c8'), magenta: T('magenta', '#bc3fbc'), cyan: T('cyan', '#3b8ea6'), white: T('white', '#e5e5e5'),
      brightBlack: T('bblack', '#666666'), brightRed: T('bred', '#f14c4c'), brightGreen: T('bgreen', '#23d18b'), brightYellow: T('byellow', '#f1f14c'),
      brightBlue: T('bblue', '#3c85cc'), brightMagenta: T('bmagenta', '#d73fd7'), brightCyan: T('bcyan', '#49c2d6'), brightWhite: T('bwhite', '#ffffff')
    }
  });
  /* Unicode11 必须在 open **之前**挂并激活：CJK / emoji 的 cell 宽度判定在渲染器初始化时
     就固化进 cell 尺寸表，之后再改 activeVersion 不会重算已布局的行 ⇒ 中文整体错位。 */
  try {
    if (window.Unicode11Addon && typeof window.Unicode11Addon.Unicode11Addon === 'function') {
      term.loadAddon(new window.Unicode11Addon.Unicode11Addon());
      term.unicode.activeVersion = '11';
    }
  } catch (e) { console.warn('[term] Unicode11 不可用：' + ((e && e.message) || e)); }

  termFit = new window.FitAddon.FitAddon();
  term.loadAddon(termFit);
  term.open($('termEl'));
  /* 渲染器必须紧跟 open()：它要拿真实容器量 cell 尺寸。挂晚了会先以 DOM 渲染一阵子再切换。 */
  termLoadRenderer();

  /* 其余插件统一在这里挂，单个失败不影响别的（vendor 文件缺失 / 版本错都不会拖垮终端）。 */
  try {
    if (window.SearchAddon && typeof window.SearchAddon.SearchAddon === 'function') {
      termSearch = new window.SearchAddon.SearchAddon();
      term.loadAddon(termSearch);
    }
  } catch (e) { console.warn('[term] SearchAddon 挂载失败：' + ((e && e.message) || e)); }
  try {
    /* P4：传自定义 provider（termCopyProvider：navigator.clipboard → execCommand 双路兜底）。
       默认 provider 只认 navigator.clipboard，局域网 http（非安全上下文）下远端 TUI 的
       OSC 52 写剪贴板会静默落空。类型与运行时不一致时 cast，沿用仓内既有的 try 包裹风格。 */
    const clipCtor = window.ClipboardAddon && window.ClipboardAddon.ClipboardAddon;
    if (typeof clipCtor === 'function')
      term.loadAddon(new clipCtor(undefined, termCopyProvider()));
  } catch (e) { console.warn('[term] ClipboardAddon 挂载失败：' + ((e && e.message) || e)); }
  try {
    if (window.WebLinksAddon && typeof window.WebLinksAddon.WebLinksAddon === 'function')
      term.loadAddon(new window.WebLinksAddon.WebLinksAddon());
  } catch (e) { console.warn('[term] WebLinksAddon 挂载失败：' + ((e && e.message) || e)); }

  term.onData(termSend);
  /* v0.13.83：xterm 自带的 helper textarea 也要对鼠标失效（用户裁定：终端页的文字输入
     控件不吃鼠标，鼠标只保留页面/scrollback 滚动）。
     ⚠️ 为什么光靠 vendor CSS 不够（实测读 vendor 源码 + 我第一版就写错了这条）：
     vendor 静态 CSS 里它确实是 `0×0 / left:-9999em / z-index:-5`，**静息态**吃不到鼠标；
     但 xterm 的 `updateCompositionElements()` 在**输入法组字期间**（`_isComposing` 为真、
     compositionstart/update 都会直接调它，不等渲染帧）会改写它的 inline style：
     `style.left/top/width/height` 被设到**光标所在处**并撑到至少 1px×cell 高
     ⇒ 组字那一刻它就是个真实可点的小方块，正好落在用户天天用的中文/IME 输入路径上。
     inline style 压过 vendor 的 class ⇒ 必须在运行时钉死。六个被 xterm 改写的属性里
     **不含 pointer-events**，所以这一行不会被它盖掉；IME 也不需要鼠标点它
     （走 compositionstart/update/end + focus），故关闭鼠标不影响组字。 */
  try { if (term.textarea) term.textarea.style.pointerEvents = 'none'; } catch (e) {}
  /* 用户亲手点到终端 / 焦点落进来 ⇒ 本端主张尺寸所有权（见 termSizeIntent 注释）。
     这是「谁在用谁说了算」：正在操作的那一端永远能拿回尺寸，后台那一端拿不走。 */
  try { term.onFocus(() => { termSizeClaimed = true; }); } catch (e) {}
  const tEl = $('termEl');
  if (tEl && !tEl.dataset.claimBound) {
    tEl.dataset.claimBound = '1';
    tEl.addEventListener('pointerdown', () => { termSizeClaimed = true; });
  }
  /* 回调一律包一层：termRepaint(force) 的形参不能接 addEventListener/ResizeObserver 的事件对象 */
  window.addEventListener('resize', () => termRepaint());
  /* 软键盘弹起只改 visualViewport（iOS/Android 的 window 不 resize）⇒ 旧实现 rows 不变、
     光标与底栏被键盘盖住。整屏 TUI（dsh）的输入区就压在最底行，最先中招；termRepaint
     内部走 100ms 防抖，连发 resize 不会打爆重排。 */
  try {
    if (window.visualViewport)
      window.visualViewport.addEventListener('resize', () => termRepaint());
  } catch (e) { /* 无 visualViewport：退回 window resize 那条 */ }
  new ResizeObserver(() => termRepaint()).observe($('termEl'));
  requestAnimationFrame(() => termRepaint());
  setTimeout(() => termRepaint(), 150);
  termFindBind();
  termPasteBind();
  termCopyBind();   /* P1/P2：复制通道（有选区拦 C/V + 容器 copy 兜底），与粘贴通道对称 */
  termCtxBind();    /* v0.13.92：右键菜单（复制/粘贴/全选），替掉 canvas 的「图片另存为」 */
  /* 触摸层最后挂：它要读 term.options（字号/行高）做手势换算，构造完才有意义。
     内部自带 touch 判定，桌面端这行是空操作。 */
  if (typeof termTouchBind === 'function') termTouchBind();
  termMouseResetBind();
  termAltScreenBlock();   /* v0.13.83：从根上吞掉 ?1049h，终端恒在主屏（见函数注释） */
}

/* ── 鼠标跟踪看门狗（v0.13.81）───────────────────────────────────────────────
   用户报障（2026-10-06）：agent-hub 嵌入式终端「向上浏览有时不行、无法复制、
   codex 终端会抢鼠标焦点」；cloudcli 终端（普通 shell→TTY 场景）踩中少所以
   「正常」。实测根因（真 chromium + CDP，探针 /tmp/probe_*）：
   TUI 程序（claude/codex 的交互界面）开启 xterm 鼠标跟踪（DECSET ?1002h/?1003h）
   后，滚轮与拖拽选中会被 xterm 原样吞掉转成 SGR 上报发给 pty 程序 —— xterm
   既把它当「程序内的滚动/点击」重画界面（codex 表现为输入框跟着动、焦点被抢），
   浏览器侧也不再滚 scrollback。TUI 异常退出时没发关闭序列（?1003l），xterm
   内部 mouseTrackingMode 就卡死在 any，只能靠重连（termConnect 写 TERM_MOUSE_OFF）
   复位 —— 这就是「时好时坏」和「打开 cloudcli 后再回来就能滑了」的机制。
   为什么用 capture 阶段监听 + 同步协议复位（试错试出来的最优解）：
     ① xterm 6.0 attachCustomWheelEventHandler 返回 false 不够 —— 事件已被
        preventDefault，浏览器默认滚动被禁，滚轮照样不动（实测 a/b/c）。
     ② passive wheel 监听里只写 term.write(1003l) 是异步的，首格滚轮被吞
        （onProtocolChange 要等下一帧才把 handleMouseWheel 翻回来）。
     ③ 唯一「首事件即恢复」的做法：capture 阶段同步把 coreMouseService
        .activeProtocol 切回 'NONE' —— setter 同步触发 onProtocolChange，
        把 _scrollableElement 的 handleMouseWheel 立刻翻回 true，当次 wheel
        事件就走默认滚动；再异步写 TERM_MOUSE_OFF 到 pty 让对端也退出跟踪态。
   实测数据（probe_final_watchdog.py，1003 跟踪态下）：
     首滚一格 viewportY 50→40（恢复滚动）｜首拖选 sel=12 选中文本（恢复复制）
     纯点击 mode any→none（点击回到浏览器，不再被 TUI 抢焦点）
    设计约束（改这几行前先读）：
      - 只在 mouseTrackingMode !== 'none' 时动手：正常态零开销、不碰任何行为。
      - mousedown 也复位：拖选第一帧（mousedown）就把协议切回 NONE，
        xterm 自带选择才能在这帧启动（实测只挂 wheel 时 sel 选不中）。
        代价：跟踪态下的纯点击也会回到浏览器行为 —— 这正是用户要的「点终端
        不再被 TUI 抢焦点」。
      - ⚠️ v0.13.84 起本复位**不再动 termMouseLive**：那是 app 的意图（want 表
        派生），本端临时摘合装由 mouseup 的 termMouseArm() 负责。旧口径
        「termMouseLive 同步置 false」会把 claude/opencode 这类全屏 TUI 的
        应用内滚动永久掐死（它们的历史不在 scrollback，只有轮子上报喂回 pty
        这一条路 —— 真 PTY 实测与 tests/verify_term_mouse_apps.py 红基线）。
      - 只绑一次（dataset 标记），#termEl 是整页生命周期同一个节点。 */
 let termMouseResetBound = false;
function termMouseResetNow() {
  /* 同步切协议：让当次 wheel/mousedown 事件立刻回到浏览器默认路径 */
  try {
    if (term && term._core && term._core.coreMouseService
        && term._core.coreMouseService.activeProtocol !== 'NONE')
      term._core.coreMouseService.activeProtocol = 'NONE';
  } catch (e) { /* 内部结构升级就退回纯异步复位，不抛 */ }
  if (term && term.modes.mouseTrackingMode !== 'none') {
    try { term.write(TERM_MOUSE_OFF); } catch (e) {}   // 只清本端解析态（见 termMouseArm 注释）
  }
}
/* wheel 分层入口（v0.13.84，v0.13.92 修回装时机）：
   - app 声明要鼠标（live）⇒ 让 xterm 生成本格滚轮上报，termSend 闸门放行
     ⇒ 上报进 pty ⇒ 全屏 TUI 应用内翻历史（用户判据「向上翻看内容」）；
     · v0.13.92：装回跟踪态的时机从 mouseup 挪到这里 —— **有选区就不装**。
       mouseup 时若是拖选，装回会经 xterm `SelectionService.disable()`
       （`clearSelection()`）把刚建好的选区抹掉（2026-10-08「选不中/复制不动」根因，
       见 termMouseArm 注释）。选区在 = 用户要复制，此时滚轮走 scrollback 不打扰它；
       选区清掉后（下一次点击/滚轮）这里把上报通道装回来，应用内滚动照常恢复。
   - 未声明（shell/codex/线性族）⇒ 维持 v0.13.81 自愈复位，当次事件走原生 scrollback。 */
function termWheelNow() {
  if (termMouseLive) {
    if (!term.hasSelection()) termMouseArm();
    return;
  }
  termMouseResetNow();
}
/* mousedown 分道（2026-10-30，用户报障「dsh 终端比 codebuddy 差很远」）：
   原实现 mousedown 无条件 termMouseResetNow()（同步把 xterm 协议切 NONE），
   理由见上：让「点终端不被 TUI 抢焦点」+ 拖选第一帧就归浏览器。

   为什么这条对 dsh 是致命的：dsh 的 TUI 是**自绘 UI**——按钮、列表、滚动条、
   输入框焦点全靠 SGR 鼠标上报驱动（pi-tui 的 TuiAltScreen 建的时候就是
   `{mouse:true}`，开机发 `?1000h?1002h?1003h?1004h?1006h`）。press 一被本地
   吞掉，app 永远收不到，用户侧就是「看得见按钮，怎么点都没反应」；
   codebuddy 的界面里没有鼠标交互（包内 0 处 `?1000h`），所以同一条代码在它身上
   完全无感 —— 这就是「两个 agent 用起来差很远」的主体差异，不是渲染性能。

   分道判据：**当前会话是差分行整屏 TUI（TERM_ALT_DIFF_AGENTS）且 app 实时声明要
   鼠标**才让点击直达；其余一律照旧（shell / 线性输出 / 未声明鼠标的 TUI 不受影响）。
   代价：dsh 里普通点选不再选中文本 —— xterm 内建 `shouldForceSelection()`
   （非 mac 按 Shift、mac 按 Option，vendor xterm.js:120411）在跟踪态下就是官方
   逃生口，按住 Shift 拖照样选；右键菜单「全选/复制」也在。 */
function termMouseDownNow() {
  if (termMouseLive && termAltAgent(termSidAgent)) return;
  termMouseResetNow();
}
function termMouseResetBind() {
  const el = term && term.element;
  if (!el || el.dataset.mouseResetBound) return;
  el.dataset.mouseResetBound = '1';
  /* capture 阶段 + passive：抢在 xterm 任何内部处理器之前，且不吞事件。
     mousedown 走捕获是为了纯点击也能复位（用户诉求「不抢焦点」）。 */
  el.addEventListener('wheel', termWheelNow, { capture: true, passive: true });
  el.addEventListener('mousedown', termMouseDownNow, { capture: true });
  /* 松手即回装 app 声明的跟踪态：拖选/点击归浏览器的窗口只到 mouseup 为止，
     下一次 wheel 立刻回到「喂给 app」的分层上。绑在 window：选区常越出终端盒，
     element 上的 mouseup 会漏装（实测漏装后 wheel 回不来，只有等 app 重画重新断言
     —— claude 会、opencode 不会，不能赌 app 行为）。
     ⚠️ 必须 bubble + 下一个宏任务：窗口 capture 会抢在 xterm 自己的 mouseup
     （document/element bubble）之前把跟踪态装回去，xterm 的 mouseup 一看
     「鼠标归 app」就把刚建立的选区清了（v0.13.84 第一版实测 B1 双红）。
     bubble 在事件流最后，setTimeout(0) 再让出一步，选区落定后装回才安全。 */
  window.addEventListener('mouseup', function () { setTimeout(termMouseArm, 0); });
}

/* ── 备用屏永久关闭（v0.13.83）──────────────────────────────────────────────
   用户裁定（2026-10-07）：嵌入式终端**只用主屏**，v0.13.82 那套「状态字 + 退出备用屏
   按钮」连同 UI 一并删除，改成从根上不让终端进备用屏。

   为什么值得从根上拦：xterm.js 的备用屏按设计没有 scrollback（vendor 里是
   `new Buffer(!1,…)`），TUI 一进去就永远滚不动；而整页只有一个 xterm 实例，
   一次污染会跨会话传染到所有 agent，直到整页刷新。

   做法：把 DECSET（`?h`）里的 1049 / 1047 / 47 注册成「吞掉」—— 解析器**先**遍历
   用户 handler，全部返回 false 才落 `_csiHandlerFb`（内建）⇒ 返回 true 即拦下，
   内建的 `activateAltBuffer()` 不执行。实测依据（本仓 vendor）：
   `registerCsiHandler({prefix:'?',final:'h'},…)` 的注册表键 = `_collect<<8|final`，
   prefix 已编进 `_collect` ⇒ 与内建 DECSET 共用同一张表，且该表在**内建之前**被咨询。

   ⚠️ **只吞「进入」、不吞「退出」**：内建 1049h = `saveCursor()` + `activateAltBuffer()`，
   而 `restoreCursor()` 实测只恢复 x/y/attr、**不恢复滚动位置**。既然从没进去过，
   就没有什么要还原；万一某个程序仍旧发 `?1049l`，内建会走 `activateNormalBuffer()`
   （本就是 normal，幂等无害）。

   其余 DECSET（鼠标 1000/1002/1003、粘贴 2004、同步块 2026…）一律放行 —— 只点名这三个，
   不是把 `?h` 整个闷掉。
   逃生口（不占 UI）：万一端侧仍卡在异常状态，浏览器控制台执行 `term.reset()` 即可。 */
const TERM_ALT_BLOCKED = new Set(['1049', '1047', '47']);
function termAltScreenBlock() {
  if (!term || !term.parser || typeof term.parser.registerCsiHandler !== 'function') return;
  try {
    term.parser.registerCsiHandler({ prefix: '?', final: 'h' }, p => {
      /* ⚠️ **参数形状实测**（本仓 vendor，CDP 直接打印 handler 实参）：
         handler 收到的是**参数数组本身** —— `p[0] === 1049`、`Array.isArray(p) === true`、
         `p.params === undefined`。我第一版按 `String(p.params[0])` 取参，`undefined[0]`
         当场抛 TypeError，被下面的 catch 吞掉 ⇒ 返回 false ⇒ 照旧进备用屏；
         而验收探针 B3 一句 "写 ?1049h 后仍在主屏" 立刻把它抓红。故此处以参数数组为准、
         `p.params` 只作老签名的兼容兜底。
         ⚠️ 判据从「只看 p[0]」改为「任一参数命中」：DECSET 允许合并（`?1049;1003h`），
         只认 p[0] 时 `?1003;1049h` 会漏吞 ⇒ 照旧进备用屏。代价是这种合并串被**整条**
         吞掉（同串里的 1003 鼠标也就丢了）——但两条已知 TUI（jcode/claude）都分开发，
         而「进了备用屏」是本仓反复报障的形态，两害相权取其轻。 */
      let vals = [];
      try {
        if (p && p.length != null) vals = Array.from(p);
        else if (p && p.params) vals = Array.from(p.params);
      } catch (e) { vals = []; }
      const hasAlt = vals.some(x => TERM_ALT_BLOCKED.has(String(x)));
      if (!hasAlt) {
        /* ★ v0.13.92：**有选区时吞掉 app 的鼠标跟踪 DECSET**（2026-10-08「选不中」第二半根因）。
           为什么只挡不够、还得加这一条：我们在「有选区」时故意把协议留成 NONE
           （termMouseArm 早退，见 02 注释），但 claude/codex 这类 TUI **每帧重画都会重断言**
           `?1000;1002;1003;1006h`。协议一旦 NONE→非 NONE，xterm 的
           `SelectionService.disable()`（`clearSelection()`）就把用户刚拖出的选区抹掉 ——
           于是「agent 正在流式输出时永远选不中」。吞掉重断言，xterm 的跟踪态维持 NONE，
           选区保住；app 侧无感（这是显示方向的数据流，不是发给 pty 的）。
           选区清掉后由 termMouseArm() 按 want 表回装（want 由 02 的原始帧扫描维护，不受本吞影响）。 */
        if (vals.some(x => TERM_MOUSE_MODES.has(String(x))) && term.hasSelection()) return true;
        return false;
      }

      /* ★ v0.13.91 根治「jcode 启动嵌入式终端带入乱码」（2026-10-08 用户报障）——
         病灶：内建 1049h = `saveCursor()` + `activateAltBuffer()`，而 xterm.js 的备用屏是
         **初始空白的新缓冲**。本函数只吞「进入」、从不切缓冲 ⇒ TUI 会在**旧画面上**按绝对
         坐标作画：hub 头部（「jcode · 终端」「提示：点『新会话』…」）与 jcode 自己的
         「Connecting to server...」留在第 0~2 行，和 TUI 首帧叠在一起 —— 用户看到的「乱码」。
         实测（真 chromium + 本仓 vendor xterm，喂 jcode v0.91.0 真首帧 2895B）：
           吞而不清 ⇒ 0-2 行残影（`jcode · 终端` / `Connecting to server...`）＋ TUI 正常；
           吞 + 同步 term.clear() ⇒ 屏面干净、TUI 完好（正是真终端里进备用屏的观感）。
         对策：吞掉的**同一刻**同步清屏，等价于备用屏那块「空白画布」。

         ⚠️ 必须**同步** `term.clear()`，不能写成 `term.write('\\x1b[2J')`：xterm 的 write 是
         异步队列，嵌套 write 会被排到本帧全部字节之后 ⇒ 把刚画好的 TUI 一起抹掉
         （实测那一档：整屏空白、TUI 全丢）。`term.clear()` 直接操作缓冲、同步生效，
         其后同一帧里的 TUI 字节照常落在干净画布上。
         ⚠️ `term.clear()` 连 scrollback 一起清（`buffer.lines.length=1`）。对备用屏类 TUI
         这与真终端「主屏被备用屏遮住」的观感等价；而**要进 scrollback 的 codex 走
         `--no-alt-screen`、根本不发 ?1049h**，不受影响（见 src/profiles.py）。
         ⚠️ 已知与 xterm 的差异（如实登记，不做守卫）：xterm 内建 `activateAltBuffer()` 在
         **已在备用屏时提前返回**（不清），故重复 `?1049h` 不重清；本实现无条件清。
         实测 jcode v0.91.0 一次会话只发 1 次（喂输入 + 59 对同步块重画后仍是 1 次），
         codex 走 --no-alt-screen、claude/opencode 开机各一次 ⇒ 现实里不会命中"重复清"。
         若将来真遇到会重发的 TUI，再加"进入态"守卫（代价是守卫失同步会让残影复发，
         故此刻意不加）。 */
      try { term.clear(); } catch (e) { /* 清屏失败也要吞：宁可留残影，绝不放它进备用屏 */ }
      return true;
    });
  } catch (e) { /* 注册失败：终端仍可用，只是退回「换会话复位」那层兜底 */ }
}

/* ── 粘贴（bracketed paste 安全包装）──────────────────────────────────────────
   接 xterm 自己的 textarea paste（用户 Ctrl/Cmd+V、右键粘贴都走这条路），但**抢在它前面**：
   捕获阶段接下 → 自己做安全处理 → 再交给 term.paste()（term.paste 会按 2004 状态包装）。
   两件 xterm 不做、我们必须做的事：
     ① 内嵌终止序列降级：粘贴内容里若含 ESC[201~，原样包进 bracketed 段会让对端**提前**
        结束粘贴模式，其后字节降级为普通按键被逐条执行（这就是注入面）。
        paseo 同款处理见 terminal-paste.ts:27（replaceAll(BRACKETED_PASTE_END, "[201~")）。
     ② 换行归一：\r\n / \n 统一成 \r（终端的"回车"语义），否则 readline 会把 CRLF 里的
        LF 再解释一次，多出一个空行。
   termBracketed 为 false（对端没声明支持）时**不自己发明包装**：发出去的 ESC[200~ 会被
   当成字面量糊在屏幕上，比不包更糟。此时只做换行归一，行为与改前一致。 */
function termPasteText(txt) {
  if (!term || !txt) return;
  let s = String(txt).replace(/\r\n/g, '\r').replace(/\n/g, '\r');
  if (termBracketed && s.indexOf(TERM_PASTE_END) >= 0) s = s.split(TERM_PASTE_END).join('[201~');
  try { term.paste(s); } catch (e) { /* paste 不可用就退回 input，至少别把内容丢了 */
    try { term.input(s, true); } catch (e2) {}
  }
}
function termPasteBind() {
  const ta = term && term.textarea;
  if (!ta || ta.dataset.pasteBound) return;
  ta.dataset.pasteBound = '1';
  ta.addEventListener('paste', e => {
    const cd = e.clipboardData || window.clipboardData;
    const txt = cd ? cd.getData('text') : '';
    if (!txt) return;
    e.preventDefault();
    e.stopPropagation();   // 别让 xterm 的原生 paste 再处理一遍（那遍不转义内嵌终止序列）
    termPasteText(txt);
  }, true);
}

/* ── 终端复制（P1–P4，2026-10-05 借鉴 cloudcli 的 useShellTerminal 移植）────────────
   病灶：agent-hub 只有粘贴通道（termPasteBind），没有复制通道——xterm 选中文本后
   Ctrl+C 被 term.onData(termSend) 原样灌进 pty（= bash SIGINT），没有任何路径把选区
   写进系统剪贴板，体感就是"终端里选不中/复制不动"。四处改动（按授权 P1–P4）：
   P1 attachCustomKeyEventHandler：仅 hasSelection() 时拦 C（内置复制选区）/V（粘贴），
      否则一律 return true 放行（无选区 Ctrl+C 照旧进 pty，不误伤 SIGINT 语义）；
      ⚠️ v0.13.126 起 C 只 return false、**不** preventDefault（交给浏览器原生 copy 链，
      见 termCopyBind 分支内的端侧取证）；
   P2 #termEl 容器 copy 事件兜底：有选区时 clipboardData.setData 覆盖右键/Cmd+Shift+C
      等原生路径（很多嵌入式/非 HTTPS 环境 navigator.clipboard 不可用）；
   P3 termCopySelection：navigator.clipboard.writeText → 失败退回隐藏 textarea
      execCommand（与 L1324 settingsLogsCopyText 同款两级兜底；局域网 http 必需要）；
   P4 ClipboardAddon 构造传自定义 provider（同款双路兜底），让远端 TUI 的 OSC 52
      写剪贴板在非 HTTPS 下也能成（默认 provider 只认 navigator.clipboard）。 */
function termCopyFallback(text) {
  /* P3 核心：两级兜底写剪贴板（navigator.clipboard → 隐藏 textarea execCommand）。
     局域网 http（非安全上下文）navigator.clipboard 常缺失/被拒，必须有第二路。

     ★ v0.13.126（2026-10-18 用户报障「Mac 下复制/粘贴键盘快捷键失效」）：
     非安全上下文那条路必须**同步**执行，不能排进 Promise 微任务。
     端侧取证：Mac 主机 192.168.5.101 走 `http://192.168.5.102:3102`（生产照常 200），
     即 isSecureContext=false、navigator.clipboard===undefined ⇒ 复制只剩 execCommand
     这一条路；而 WebKit/Safari 的用户手势只在**当前任务**有效，改前把它放在
     `p.then(...)` 里跑，手势已过期 ⇒ execCommand('copy') 返回 false、剪贴板没内容
     ⇒ 紧接着的 Cmd+V 自然「粘不出东西」，看起来就是复制粘贴整块坏掉。
     Chromium 的瞬态激活能跨微任务（Linux 端到端闸门一直绿），所以这个缺陷只在
     Mac/Safari 侧显形 —— 这正是本仓「端侧不可观测」的典型形态。
     修法：安全上下文仍走异步 clipboard API（无手势依赖）；非安全上下文直接同步调
     execCommand，手势必然有效。同步化不改变焦点归还义务（见下面 finally）。 */
  if (!text) return Promise.resolve(false);
  /* 同步写剪贴板：临时 textarea + execCommand。返回 boolean（不返回 Promise），
     便于非安全上下文在**同一个任务**里完成复制。 */
  const viaExec = () => {
    /* ★ 焦点归还（2026-10-07 用户报障「复制粘贴/键盘快捷键全都用不了」的根因）。
       execCommand('copy') 这条路**必须**先把临时 textarea 选中 ⇒ 它会把焦点从
       xterm 的 helper textarea 抢到 body。改前复制完就不还了，而 xterm 的
       键盘通路完全依赖那个 textarea 持有焦点 ⇒ 用户复制一次之后**所有**按键
       都不再进终端（看起来就是"快捷键全哑、连打字都没反应"）。
       实测（真 chromium + CDP，局域网 http）：复制前 focus=termTA，
       复制后 focus=BODY，且此后 Ctrl+V 的 paste 事件计数恒为 0。
       所以这里记下复制前的焦点宿主，复制完原样还回去。 */
    const prev = document.activeElement;
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;top:-1000px;opacity:0;pointer-events:none';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return !!ok;
    } catch (e) { return false; }
    finally {
      /* finally 保证「复制成功/失败/抛异常」三条路都把焦点还回去；
         宿主已从 DOM 摘掉（或本来就不可聚焦）时退回终端，
         终端不在时保持浏览器默认行为，不硬抢。 */
      try {
        if (prev && prev.isConnected && typeof prev.focus === 'function') prev.focus();
        else if (term && term.textarea) term.textarea.focus();
      } catch (e) {}
    }
  };
  /* 安全上下文（https / loopback）优先用标准 API；它失败才退同步 execCommand。
     非安全上下文没有标准 API 可用，**同步**走 execCommand（见上面的端侧取证）。 */
  if (window.isSecureContext && navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text).then(() => true).catch(() => viaExec());
  }
  return Promise.resolve(viaExec());
}
function termCopySelection() {
  if (!term) return Promise.resolve(false);
  const sel = term.getSelection();
  if (!sel) return Promise.resolve(false);
  return termCopyFallback(sel);
}
function termCopyProvider() {
  /* P4：OSC 52 provider。vendor 的 ClipboardAddon 默认 provider 只走
     navigator.clipboard（非安全上下文 undefined）；换成同一个双路兜底，
     远端 TUI 发 OSC 52 写剪贴板时非 HTTPS 也能落地。 */
  return {
    readText(reg) {
      if (reg !== 'c') return Promise.resolve('');
      if (navigator.clipboard && navigator.clipboard.readText)
        return navigator.clipboard.readText();
      return Promise.resolve('');
    },
    writeText(reg, text) {
      if (reg !== 'c') return Promise.resolve();
      return termCopyFallback(text).then(() => {});
    }
  };
}
function termCopyBind() {
  /* P1：键位拦截。attachCustomKeyEventHandler 的契约：返回 false = 吞掉该键不让
     xterm 处理（但**不**等于阻止浏览器默认行为 —— 那要靠 preventDefault）。
     三档口径（v0.13.90 订正，改前写的是「V 走安全粘贴链」）：
       · 无选区 Ctrl+C → return true：照旧进 pty = SIGINT，bash 语义不能破坏；
       · 有选区 Ctrl/Cmd+C → **只 return false，不 preventDefault**：
         xterm 自己不处理该键（不会把 ^C 送进 pty），浏览器的原生复制链照常跑
         —— `copy` 事件会冒泡到 `.xterm`，xterm 6.0 自带的 copy handler
         （vendor 实证：`copyHandler(e,t){e.clipboardData.setData('text/plain',
         t.selectionText), e.preventDefault()}`）把终端选区写进 clipboardData，
         本文件 #termEl 上那条容器级 copy 兼底再叠一层。v0.13.126 改到这里，
         依据见下面 `if (k === 'c' …)` 分支内的实测。
       · Ctrl/Cmd+V → **一律 return false 且不 preventDefault**：
         让浏览器的原生粘贴落到 xterm 的 helper textarea，由 termPasteBind 接住。
         （改前是「有选区才拦、且 preventDefault + readText」—— 非安全上下文
           没有 navigator.clipboard，那条路把粘贴整个废掉了，见函数内注释。） */
  if (term.attachCustomKeyEventHandler) {
    term.attachCustomKeyEventHandler(e => {
      if (e.type === 'keydown' && (e.ctrlKey || e.metaKey) && !e.altKey) {
        const k = String(e.key || '').toLowerCase();
        if (k === 'c' && term.hasSelection()) {
          /* ★ v0.13.126（2026-10-18 用户报障「Mac 下复制/粘贴键盘快捷键失效」）：
             这里**不再** preventDefault + 自己调 termCopySelection()，改为放给浏览器
             的原生复制链。理由：JS 写剪贴板那条路在端侧只有 `execCommand` 可走
             （局域网 http 无 navigator.clipboard），而 WebKit/Safari 的用户手势
             不跨微任务 —— 一旦排进 Promise 就是“静默失败、剪贴板没内容”，
             紧接着的 Cmd+V 也就“粘不出东西”。原生链不需要任何剪贴板 API，
             也不碰焦点（不建临时 textarea），三平台同一条路。
             实测（真 chromium + CDP，2026-10-18，`work/probe_copy_native_path.py`）：
               点终端取焦 → term.select(0,0,16) → Ctrl+C：
                 `copy` 事件派发到 #termEl（copyEvt=1），事件末端 clipboardData
                 读到 `MAC_COPY_SEL_202`（=终端选区），xterm 已 preventDefault
                 （默认动作不会覆盖写入的数据），pty 零收到 ^C；
                 随后 Cmd+V（meta 修饰符）→ pasteEvt=1、termPasteText 收到同一串
                 ⇒ 复制→粘回去回环成立。
             保留 SIGINT 语义：无选区时仍是 return true，^C 照旧进 pty。 */
          return false;
        }
        /* ★ 粘贴：**不拦**，交给浏览器原生路径（2026-10-07 根治）。
           改前的两个错，实测（真 chromium + CDP，局域网 http）逐条钉过：
             ① 只在 `term.hasSelection()` 时才接管 ⇒ 用户最常用的
                「无选区直接 Ctrl+V」根本没进这条分支；
             ② 就算进了，`preventDefault()` 会**掐断浏览器自己的粘贴**，
                而这条路上我们唯一能拿剪贴板的办法是 navigator.clipboard.readText
                —— 它还只在**安全上下文**存在。局域网 http（用户实际访问方式）
                实测 navigator.clipboard === undefined ⇒ 拦住之后既没读到、
                也没让浏览器粘，等于把粘贴功能整个删掉。
           正确做法：返回 false 只是让 xterm **不要**把 ^V 当输入字节送进 pty；
           不 preventDefault ⇒ 浏览器照常把剪贴板内容粘进 xterm 的 helper
            textarea ⇒ 触发 paste 事件 ⇒ 被 termPasteBind（上方）接住并做
            bracketed-paste 安全包装。这条路**不需要** navigator.clipboard，
           非安全上下文照样通。实测：返回 false 且不 preventDefault ⇒
            pasteEvt 计数 1→2，termPasteText 被调用，pty 收到 ESC[200~…ESC[201~。
           焦点兜底：若此刻焦点已经不在终端上（例如别的代码抢过焦点），
           原生粘贴没有宿主，先补一个 focus 再放行。 */
        if (k === 'v') {
          /* 焦点兜底也走**同一个**谓词（tests/test_term_focus_policy.py 的结构护栏）：
             按 Ctrl+V 是用户主动动作 ⇒ 用 termFocusWanted({ user: true }) 如实表达，
             而不是绕过策略直接抢焦点。只在焦点确实不在终端时才补。 */
          if (term.textarea && document.activeElement !== term.textarea) {
            try { if (termFocusWanted({ user: true })) term.focus(); } catch (err) {}
          }
          return false;
        }
      }
      return true;
    });
    term.dataset_copyBound = 1;
  }
  /* P2：容器级 copy 兜底（原生右键复制 / Cmd+Shift+C 路径带上选区内容）。 */
  const el = $('termEl');
  if (!el || el.dataset_copyBound) return;
  el.dataset_copyBound = '1';
  el.addEventListener('copy', e => {
    if (!term || !term.hasSelection()) return;
    const sel = term.getSelection();
    if (!sel) return;
    e.preventDefault();
    if (e.clipboardData) e.clipboardData.setData('text/plain', sel);
    else void termCopySelection();
  });
}

/* ── 终端右键菜单（v0.13.92）──────────────────────────────────────────────────
   用户报障（2026-10-08）：「agent-hub 嵌入式终端 页面文字无法选择 复制，
   按右键显示是图片」。
   为什么必须自己出菜单：终端是 WebGL 渲染器画在 <canvas> 上的（`?term=webgl` / 默认），
   浏览器眼里那块就是一张图 —— 右键给的是「图片另存为/复制图片」，没有文字的
   「复制」项；而容器上那条原生 `copy` 兜底因此永远等不到触发（那条路只在浏览器
   给出文字的复制菜单项时才走）。所以这里把右键接管过来，给回终端真正该有的三项。
   浮层纪律（AGENTS 4.2）：开启只有 termCtxOpen 一个入口（内部只此一处 add('on')）；
   关闭只有 termCtxClose；document 捕获阶段 pointerdown 关（含触屏点空白逃生）、
   Escape 关、窗口失焦关、终端滚动/尺寸变化关 —— 导航点击同样会先落到 pointerdown。
   三项的可用性在打开时按当时状态定（复制要有选区、粘贴要有可读剪贴板的 API），
   按钮点击即关菜单，不留「菜单开着但点了没反应」的状态。 */
function termCtxClose() {
  const el = $('termCtx');
  if (el && el.classList.contains('on')) el.classList.remove('on');
}
function termCtxOpen(x, y) {
  const el = $('termCtx');
  const host = $('termEl');
  if (!el || !host) return;
  const cp = $('termCtxCopy'), ps = $('termCtxPaste'), sa = $('termCtxSelAll');
  if (cp) cp.disabled = !(term && term.hasSelection());
  /* 只允许一个浮层接收点击（AGENTS 4.2 ①）：右键菜单开时收掉终端内查找条。 */
  if (typeof termFindClose === 'function') termFindClose();
  /* 非安全上下文（局域网 http，用户实际访问方式）没有 navigator.clipboard.readText
     ⇒ 菜单粘贴给不出内容。这时**不隐藏**：点了转「请按 ⌘V / Ctrl+V」的显式提示
     （按平台给对键名 —— Mac 上写 Ctrl+V 等于教错键），
     比留一个静默无效的按钮好（与 v0.13.90 的「显式失败」同一口径）。 */
  if (ps) ps.disabled = false;
  if (sa) sa.disabled = !term;
  el.classList.add('on');
  /* 先加 on 再量尺寸：display:none 时 getBoundingClientRect 全是 0，定位会算飞。 */
  const r = el.getBoundingClientRect(), a = host.getBoundingClientRect();
  let left = x - a.left, top = y - a.top;
  left = Math.max(4, Math.min(left, Math.max(4, a.width - r.width - 4)));
  top = Math.max(4, Math.min(top, Math.max(4, a.height - r.height - 4)));
  el.style.left = left + 'px';
  el.style.top = top + 'px';
  const first = el.querySelector('button:not([disabled])');
  if (first) { try { first.focus({ preventScroll: true }); } catch (e) {} }
}
function termCtxPasteManual() {
  if (term && typeof termFocusWanted === 'function') {
    try { if (termFocusWanted({ user: true })) term.focus(); } catch (e) {}
  }
  if (typeof toast === 'function') toast('此环境不支持读取剪贴板，请按 ' + (/(^|\W)Mac/i.test(String(navigator.userAgent)) ? '⌘V' : 'Ctrl+V') + ' 粘贴', 'err');
}
function termCtxBind() {
  const el = $('termEl');
  if (!el || el.dataset.ctxBound) return;
  el.dataset.ctxBound = '1';
  /* 只接管终端区的右键；菜单自身在 .term-body 内、不在 #termEl 内，不会自触发。 */
  el.addEventListener('contextmenu', e => {
    if (!term) return;
    e.preventDefault();            // 盖掉浏览器对 canvas 的「图片另存为」
    termCtxOpen(e.clientX, e.clientY);
  });
  const cp = $('termCtxCopy'), ps = $('termCtxPaste'), sa = $('termCtxSelAll');
  if (cp) cp.addEventListener('click', () => { termCtxClose(); void termCopySelection(); });
  if (ps) ps.addEventListener('click', () => {
    termCtxClose();
    if (navigator.clipboard && navigator.clipboard.readText) {
      navigator.clipboard.readText().then(t => { if (t) termPasteText(t); },
                                          () => termCtxPasteManual());
    } else termCtxPasteManual();
  });
  if (sa) sa.addEventListener('click', () => {
    termCtxClose();
    if (term && typeof term.selectAll === 'function') { try { term.selectAll(); } catch (e) {} }
  });
  /* 关闭路径（唯一出口）：菜单外 pointerdown（捕获，先于任何业务点击）/ Escape /
     窗口失焦 / 终端滚动与尺寸变化。触屏没有 ESC 也没有右键外的关闭手势 ⇒
     点空白这一条是必需的逃生口（AGENTS 4.2 ③）。 */
  document.addEventListener('pointerdown', e => {
    const m = $('termCtx');
    if (m && m.classList.contains('on') && !m.contains(e.target)) termCtxClose();
  }, true);
  document.addEventListener('keydown', e => { if (e.key === 'Escape') termCtxClose(); });
  window.addEventListener('blur', termCtxClose);
  if (term) {
    try { term.onScroll(termCtxClose); } catch (e) {}
    try { term.onResize(termCtxClose); } catch (e) {}
  }
}

/* ── 终端内查找（Ctrl/Cmd + F）─────────────────────────────────────────────────
   SearchAddon 挂上之后必须给它一个入口，否则只是「插件挂了但用户够不着」。
   keydown 走**捕获阶段**：xterm 会吞掉大部分按键，只有捕获阶段能抢在它前面拦下。
   搜索条是 absolute 浮层，不占 flex 空间 ⇒ 不影响 #termEl 的内容盒（FitAddon 算行数靠它）。 */
let termFindTimer = null;
function termFindNote(s) { const el = $('termFindNote'); if (el) el.textContent = s || ''; }
function termFindOpen() {
  if (!term) return;
  const box = $('termFind');
  if (!box) return;
  /* 单浮层纪律（AGENTS 4.2 ①）：开查找条时收掉右键菜单，两个浮层不并存。 */
  if (typeof termCtxClose === 'function') termCtxClose();
  box.classList.add('on');
  const inp = $('termFindInput');
  if (inp) { try { inp.focus(); inp.select(); } catch (e) {} }
  termFindRun(1);
}
function termFindClose() {
  const box = $('termFind');
  if (box) box.classList.remove('on');
  try { if (termSearch) termSearch.clearDecorations(); } catch (e) {}
  termFindNote('');
  /* 回焦必须走同一谓词（L0 护栏 test_only_guarded_term_focus 盯的就是这一条）：
     关闭查找框是**用户**动作（Ctrl+F 是他自己按的），不是自动挂载/重连那类会偷偷弹软键盘
     的路径 ⇒ 传 user:true 如实表达「这是用户主动」，而不是绕过守卫写裸 focus。 */
  if (term && termFocusWanted({ user: true })) term.focus();
}
function termFindRun(dir) {
  if (!term || !termSearch) { termFindNote('查找不可用'); return; }
  const inp = $('termFindInput');
  const q = inp ? inp.value : '';
  if (!q) { try { termSearch.clearDecorations(); } catch (e) {} termFindNote(''); return; }
  /* incremental:true —— 边输边跳到当前匹配，不等回车；否则用户看不到自己打到哪了 */
  const opt = { caseSensitive: false, wholeWord: false, regex: false, incremental: true };
  try {
    const hit = dir < 0 ? termSearch.findPrevious(q, opt) : termSearch.findNext(q, opt);
    termFindNote(hit ? '有匹配' : '无匹配');
  } catch (e) { termFindNote('查找失败'); }
}
function termFindBind() {
  const inp = $('termFindInput');
  if (inp && !inp.dataset.bound) {
    inp.dataset.bound = '1';
    inp.addEventListener('input', () => {
      if (termFindTimer) clearTimeout(termFindTimer);
      termFindTimer = setTimeout(() => termFindRun(1), 120);   // 节流：别每敲一键扫一遍全部缓冲区
    });
    inp.addEventListener('keydown', e => {
      if (e.key === 'Enter') { e.preventDefault(); termFindRun(e.shiftKey ? -1 : 1); }
      else if (e.key === 'Escape') { e.preventDefault(); termFindClose(); }
      e.stopPropagation();      // 查找框里的按键绝不能漏进 pty
    });
  }
  const bind = (id, fn) => {
    const el = $(id);
    if (el && !el.dataset.bound) { el.dataset.bound = '1'; el.addEventListener('click', fn); }
  };
  bind('termFindPrev', () => termFindRun(-1));
  bind('termFindNext', () => termFindRun(1));
  bind('termFindClose', termFindClose);
  /* Task3 桌面字号：只存 JS 变量（不落盘），与触摸端捏合同一个 termFontDelta */
  bind('termFontDown', () => termFontStep(-1));
  bind('termFontUp', () => termFontStep(1));
}
/* Task3 桌面字号步进：termFontDelta 只在内存，刷新即回基准（不落盘） */
let termFontDelta = 0;
function termFontStep(d) {
  termFontDelta = Math.max(-4, Math.min(10, termFontDelta + d));
  if (term) term.options.fontSize = cssNum('--term-fs', 14) + termFontDelta;
}
/* 终端没在显示时不抢 Ctrl+F —— 那时浏览器自己的页内查找才是用户想要的 */
document.addEventListener('keydown', e => {
  if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
  if (e.key !== 'f' && e.key !== 'F') return;
  if (!termVisible()) return;
  e.preventDefault(); e.stopPropagation();
  termFindBind();
  termFindOpen();
}, true);

function termDetach() {
  termRcCancel();          // 用户显式离开 ⇒ 任何在排的重连一律作废，不许把会话拖回来
  termTouchReset();        // 清掉残留手势态（否则新会话第一次滑动就"自己动了"）
  termHbStop();
  termRcAttempt = 0;
  termInputWarned = false;
  termToastClear();
  if (termWs) { try { termWs.close(); } catch (e) {} termWs = null; }
  termSid = null; termSidAgent = null;
  termConnecting(false);   // 解绑后 close 事件会被 termWs!==ws 守卫吃掉，连接中状态在这儿自己收
  termHealPending = false;
}

/* 登录 / 凭据鉴权（后端强制校验）。2026-11-07：原生 prompt() 换成模态框（浮层唯一性三条：
   唯一入口 openLoginModal、导航即清、遮罩单出口+触屏可关）。无 token 时不阻塞调用方——
   同步返回已存值，后台异步弹框收集；收集到后重试由 api() 的 401 分支负责。
   弹窗带「用户名 + 密码」双输入（登录页形态），登录成功自动存会话 token 到 localStorage；
   也可切「直接输 token」兼容旧 .env 口令入口。 */
let _tokenModalPromise = null;
let _tokenAutoPrompted = false;  // 无 token 时自动弹窗只做一次（防 15s 轮询反复打断输入）
let _tokenOpenedAt = 0;        // 幽灵点击守卫：打开后 400ms 内忽略遮罩点击
function openLoginModal(opts) {
  if (document.querySelector('#tokenModal.on')) return _tokenModalPromise || Promise.resolve('');
  let m = $('tokenModal');
  if (!m) {
    m = document.createElement('div');
    m.id = 'tokenModal';
    m.className = 'modal-mask';
    m.innerHTML =
      '<div class="modal-box" role="dialog" aria-label="登录" style="max-width:340px">' +
      '<div class="modal-hd"><b>登录 AgentHub</b><button class="modal-x" data-tokx aria-label="关闭">×</button></div>' +
      '<div class="modal-bd">' +
      '<input id="loginUser" class="inp" placeholder="用户名（如 gztxt）" style="width:100%;margin-bottom:6px" autocomplete="username">' +
      '<input id="loginPw" type="password" class="inp" placeholder="密码" style="width:100%" autocomplete="current-password">' +
      '<div id="loginErr" class="hint" style="color:#f88;margin-top:6px;min-height:14px"></div></div>' +
      '<div class="modal-ft"><button class="btn ghost" data-tokcancel>取消</button>' +
      '<button class="btn pri" data-tokok>登录</button></div></div>';
    document.body.appendChild(m);
    /* 遮罩单出口（AGENTS 4.2 ③）：点空白关。但**打开瞬间的幽灵点击必须挡掉** ——
       自动弹窗来自 setTimeout/401 重试，触摸用户那一指还按在屏幕上，抬手合成的
       click 会落在刚出现的遮罩上 ⇒ 弹窗「弹一下就没有了」（2026-11-07 用户报障）。
       判据：pointerdown 必须落在遮罩本身，且距打开 ≥400ms。 */
    let _maskDownOk = false;
    m.addEventListener('pointerdown', (e) => { _maskDownOk = (e.target === m); });
    m.addEventListener('click', (e) => {
      if (e.target !== m || !_maskDownOk) return;
      _maskDownOk = false;
      if (Date.now() - _tokenOpenedAt < 400) return;
      _closeTokenModal(null);
    });
    m.querySelector('[data-tokx]').addEventListener('click', () => _closeTokenModal(null));
    m.querySelector('[data-tokcancel]').addEventListener('click', () => _closeTokenModal(null));
    /* 2026-11-07：只保留「用户名 + 密码」一种登录方式，Token 输入面板已删除。 */
    m.querySelector('[data-tokok]').addEventListener('click', () => {
      const u = (m.querySelector('#loginUser').value || '').trim();
      const p = m.querySelector('#loginPw').value || '';
      if (!u || !p) { m.querySelector('#loginErr').textContent = '用户名和密码都要填'; return; }
      m.querySelector('#loginErr').textContent = '登录中…';
      m.querySelector('[data-tokok]').disabled = true;
      _doLogin(u, p).then((ok) => {
        m.querySelector('[data-tokok]').disabled = false;
        if (!ok) m.querySelector('#loginErr').textContent = '登录失败：用户名或密码错误（或被限速）';
      });
    });
    m.querySelector('#loginPw').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') m.querySelector('[data-tokok]').click();
      if (e.key === 'Escape') _closeTokenModal(null);
    });
  }
  m.classList.add('on');
  _tokenOpenedAt = Date.now();
  m.querySelector('#loginUser').value = '';
  m.querySelector('#loginPw').value = '';
  m.querySelector('#loginErr').textContent = '';
  /* 只有用户主动点「登录」才抢焦点；自动弹（首访/401 重试）不抢 —— 手机上那一下
     会立刻顶起软键盘、把弹窗挤得只剩上半截，用户观感就是「闪一下就没了」。 */
  if (!(opts && opts.auto)) setTimeout(() => m.querySelector('#loginUser').focus(), 30);
  if (!_tokenModalPromise) _tokenModalPromise = new Promise((res) => { _tokenModalResolve = res; });
  return _tokenModalPromise;
}
/* 账号密码登录：POST /api/users/login 拿会话 token 存 localStorage（与旧口径同 key，
   后续请求由浏览器会话 Cookie 自动鉴权）。失败返回 false（弹窗留着让用户重试/切 tab）。 */
async function _doLogin(u, p) {
  try {
    const r = await fetch('/api/users/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: u, password: p })
    });
    const d = await r.json();
    if (r.ok && d && d.username) {
      /* 2026-11-07：服务端已种 HttpOnly 会话 Cookie；前端不存任何 token。 */
      lsSet('hub.login.user', d.username);
      _closeTokenModal(true);                // true = 登录成功，api() 重试分支据此重发
      AUTH_USER = d.username;
      if (typeof applyAuthToNav === 'function') applyAuthToNav();
      if (typeof renderAuthBox === 'function') renderAuthBox();   // 顶栏身份/退出即时刷新
      return true;
    }
    return false;
  } catch (e) { return false; }
}
/* 向后兼容：旧代码调 openTokenModal 的地方统一映射到 openLoginModal（2026-11-07 更名） */
function openTokenModal(opts) { return openLoginModal(opts); }
let _tokenModalResolve = null;
function _closeTokenModal(val) {
  const m = $('tokenModal');
  if (m) m.classList.remove('on');
  if (_tokenModalResolve) { _tokenModalResolve(val); _tokenModalResolve = null; }
  _tokenModalPromise = null;
}
/* 导航即清浮层：切页时若弹窗还开着，按取消收场（§4.2 浮层唯一性②） */
if (typeof go !== 'undefined') {
  const _go = go;
  go = function (page) { _closeTokenModal(null); return _go(page); };
}
/* 2026-11-07 用户裁定：浏览器不再持有任何 token。
   termToken() 仅作兼容桩保留（全仓还有调用点），恒返回空串；
   终端鉴权改由 HttpOnly 会话 Cookie 自动携带（WS 握手同样带 Cookie）。 */
function termToken(force) { return ''; }
function termHeaders(extra) { return Object.assign({}, extra || {}); }

function wsUrl(path) {
  /* 2026-11-07：不再把 token 拼进 URL（?token= 会进浏览器历史/代理日志），
     会话由同源 WS 握手自动携带的 Cookie 证明。 */
  return (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + path;
}

/* 是否该抢焦点：只有用户主动动作（新会话 / 点芯片 / 续聊历史）才聚焦。
   自动挂载与退避重连一律不抢 —— 手机上那两条路径每次都无条件弹出软键盘
   （用户描述为「手机一进来键盘就顶着脸」），桌面端则表现为离开页面回来被硬抢焦点。 */
function termFocusWanted(opts) { return !!(opts && opts.user); }

function termConnect(sid, agent, opts) {
  /* opts.reconnect：由 termRcFire 起的自动重连。目前与普通连接同路（都清屏 + 靠 ring 回放补画面），
     留着这个入参是为了「重连场景」与「用户点芯片」在后续分诊时不必再改调用方签名。 */
  const o = opts || {};
  termRcCancel();          // 新连接开始 ⇒ 作废旧的一切实重连计划（防第二个 socket / 防漏定时器）
  termHbStop();            // 心跳定时器全仓唯一，换绑即回收
  termInputWarned = false;
  const oldAlive = !!termWs && termWs.readyState === 1;   // 关旧线之前先记下它还活着
  if (termWs) { try { termWs.close(); } catch (e) {} termWs = null; }
  /* 只有「回到同一条会话且旧 socket 还活着」才保留画面。旧 socket 已死时画面里挂着
     [连接断开] 那行提示，必须清掉——清屏后的空屏由 termHealBlank 逼 pty 重画补回来。 */
  const keepScreen = (sid === termSid) && oldAlive;
  termSid = sid;
  termSidAgent = agent || termSidAgent;
  /* 行1 芯片的「当前」标记跟着走：点芯片回看另一路时 termConnect 不重绘列表，
     不手动改 class 的话 .cur 会停在旧芯片上（实测缺陷：点 first 后 cur 仍在 second）。 */
  const row = $('termSessList');
  if (row) row.querySelectorAll('.sess-item').forEach(x => x.classList.toggle('cur', x.dataset.sid === sid));
   termMouseWantReset();   // 新连接：鼠标意图从零判定（v0.13.84 连 want 表一起清），别继承上一会话
  termBracketed = false;   // 粘贴模式同理：新会话的 2004 要等它自己实时发来才算数
  termHealPending = false; // 上一条会话攒下的补画请求作废，新连接的回放自己会再挂
  termHealForce = false;   // force 标记同理：别把上一条会话的「强制整屏」带过来
  if (!o.reconnect) termToastClear();   // 用户主动接的线：收掉「正在重连」提示；自动重连则留到 hb 往返成功才结案
  /* 保留画面时别清屏：清屏 = 先给用户一屏白底，而服务端只回放 ring 里最近 64KB
     （整屏帧早被增量帧挤出去）⇒ 补不满就一直白着，就是用户报的现象。 */
  if (!keepScreen) {
    term.clear();
    /* v0.13.92：换会话时清掉上一会话遗留的选区。不清的话，新会话来声明鼠标模式时
       termMouseArm 会因「有选区」早退（见其注释），滚轮上报通道建不起来
       —— 实测 verify_term_mouse_apps 的 opencode A1 因此 rep=0 转红。新会话 = 新画面，
       旧选区本就无意义。term.clear() 不清选区（vendor 实证：只动 buffer.lines）。 */
    try { term.clearSelection(); } catch (e) {}
  }
  termConnecting(true);   // v0.13.245：空态覆盖层已删除，状态栏是唯一的无会话提示
  termDecodeReset();   // 上一连接可能残留半个 UTF-8 字符，别带进新会话
  const ws = new WebSocket(wsUrl('/ws/term/' + sid));
  ws.binaryType = 'arraybuffer';
  /* 连接后的第一帧 = 服务端的历史回放（term.py 里 ring 是整块 send_bytes 出去的，一帧到底）：
     只回显、不复位也不参与「当前是否需要鼠标」的判定——历史里的 TUI 开关是过期状态。
     见文件上方「鼠标上报闸门」与「回放查询闸门」注释。 */
  let replayFrame = true;
  /* 服务端会话级鼠标态（term_mouse 控制帧）：只暂存、回放帧末尾才落 want 表
    （立刻回装会被随后解析的回放字节覆盖）。用途：ring 64KB 挤掉开机声明 +
    新设备无 want 缓存时，服务端从会话出生起的追踪是唯一真值（2026-12-16）。 */
  let pendingMouse = [];
  ws.onmessage = ev => {
    if (termWs !== ws) return;
    const raw = typeof ev.data === 'string' ? ev.data : new Uint8Array(ev.data);
    /* 心跳回执只喂看门狗，不进画面、也不占「首帧=回放」那次判定 */
    if (typeof raw === 'string' && termIsHb(raw)) { termHbReply(ws); return; }
    /* v0.13.64 auth_url 旁路（P2）：服务端把登录 URL 以 JSON 文本帧带外送来。
       必须**在写进画面之前**拦掉 —— 否则 {"type":"auth_url",...} 会被 xterm 当正文
       画到屏幕上（这正是旁路通道存在的理由：绝不污染输出流）。
       同理不能占用 replayFrame 那次判定：它是画面帧，不是控制帧。 */
    if (typeof raw === 'string' && raw.charCodeAt(0) === 123 /* { */) {
      let m = null;
      try { m = JSON.parse(raw); } catch (e) { m = null; }
      /* v0.13.87：两种带外链接帧。type 是**服务端**给的真相 —— 前端只做映射，
         绝不自己按 URL 形状猜「这像不像登录」（v0.13.64 的误报就是这么来的）。 */
      if (m && (m.type === 'auth_url' || m.type === 'page_url') && typeof m.url === 'string') {
        termLinkAnno(m.type === 'auth_url' ? 'auth' : 'page', m.url, !!m.auto);
        return;
      }
       /* 服务端鼠标态只暂存（见 pendingMouse 声明处）；控制帧不占 replayFrame 判定。 */
      if (m && m.type === 'term_mouse' && Array.isArray(m.modes)) {
        pendingMouse = m.modes.map(String).filter(n => TERM_MOUSE_MODES.has(n));
        return;
      }
    }
    if (replayFrame) {
      replayFrame = false;
      termWriteReplay(raw);   // 回放走闸门：历史里的终端查询不许替它作答
      /* 回放帧的鼠标态分两类（v0.13.84）：
         - 非 shell 画像：TUI 本身**就是 pty 进程**，会话活着 ⇔ TUI 活着
           （死了这条线立刻 4410 收口），ring 尾巴里那份鼠标声明就是现势。
           opencode 开机只断言一次、永不重发（真 PTY 实测）—— 重连时若不从这里
           接住，它的应用内滚动永远回不来；顺带这也治了「新会话无回放、首帧
           被当 replayFrame 跳过扫描」的盲区（claude 红基线里 rep=0 有它一半）。
           want 表照扫，xterm 态按 want 回装；
         - shell 画像维持 v0.8.1 口径：历史里的过期开关不算数
           （bash 里跑完 vim 被 SIGKILL 没发 DECRST，回放会把跟踪态焊死在屏上），
           清掉即可，用户随后开 TUI 由实时帧正常接管。 */
      if (termSidAgent && termSidAgent !== 'shell') {
        /* termScanMouseFrame（带尾巴）而非 termScanMouseMode：回放末尾劈断的 DECSET
           要靠下一活帧补齐，尾巴须从回放帧起播种（2026-12-16）。 */
        termScanMouseFrame(termDecodeFrame(raw));
     /* 服务端鼠标态覆盖扫描结果（源头真值，见 pendingMouse 声明处）。 */
        if (pendingMouse.length) {
          termMouseWant.clear();
          pendingMouse.forEach(n => termMouseWant.add(n));
          termMouseLive = termMouseWant.size > 0;
          pendingMouse = [];
        }
        /* ring 尾巴已被增量帧挤掉时（长会话刷新），从 per-sid want 缓存接住。 */
        if (!termMouseWant.size) {
          termWantCacheGet(sid).forEach(n => termMouseWant.add(n));
          termMouseLive = termMouseWant.size > 0;
        }
        termMouseArm();
      } else {
        term.write(TERM_MOUSE_OFF);
      }
      /* 回放可能只是 64KB 尾巴里的半屏，见函数注释。差分行渲染的 TUI（termAltAgent）
         则更狠：只要清过屏就一定和它的内部模型对不上，不看空白率、直接整屏重建。
         keepScreen 时屏幕原样保留，不存在分叉，不用强制。 */
      termHealBlank(!keepScreen && termAltAgent(termSidAgent));
      return;
    }
    term.write(raw);
    termScanMouseFrame(termDecodeFrame(raw));
  };
  /* 重连成功后必须跑的仍是原来那三件事（收连接中灯 + 聚焦 + force 重绘报行列），
     之后额外挂上这条线自己的心跳。 */
  ws.onopen = () => { termConnecting(false, ws);
    if (termFocusWanted(opts)) term.focus();   // 自动挂载/重连不抢焦点、不弹软键盘
    termRepaint(true); termHbStart(ws); };
  ws.onclose = ev => {
    if (termWs !== ws) return;  // 旧连接的 close 不污染新会话画面
    termConnecting(false, ws);
    const stOff = $('termStatus');
    if (stOff) { stOff.className = 'term-status st-off'; const txOff = $('termStatusTxt'); if (txOff) txOff.textContent = '已断开（' + ev.code + '）'; }
    termHbStop();               // 本线心跳随本线收尸；重连成功后由新 socket 重新起一条
    const code = ev.code;
    if (code === 4404 || code === 4410) {   // 已退出/不存在 → 明确提示并刷新列表，绝不重连
      /* 会话已死 ⇒ app 的鼠标意图同归零（pty 本体就是 TUI，这条 close 即死讯，
         SIGKILL 也没有「bash 还活着」的残留窗口）：清 want + 缓存。
         没有这步，之后在同一页里 wheel 会因 live 卡在 true 而被当上报喂给空气——
         「死轮」，比报障原文更难看。 */
      termWantCachePut(termSid, null);
      termMouseWantReset();
      termNotice('[该会话已结束或不存在——点行1 芯片重连，或按「新会话」]');
      termToast('终端会话已结束，请重新打开', 'err');
      termDetach();
      termRefreshList();
      return;
    }
    if (code === 4403) {                     // 2026-11-08：会话归属隔离，别人的 pty 不接管
      termWantCachePut(termSid, null);
      termMouseWantReset();
      termNotice('[无权访问：该终端会话属于其他用户]');
      termToast('该终端会话属于其他用户，已停止重连', 'err');
      termDetach();
      termRefreshList();
      return;
    }
    if (code === 4401) {                     // 未鉴权：同一个错口令重连只会一直被拒，停手指路
      termNotice('[鉴权失败（4401）——在「设置」里重新应用 TERM_TOKEN 后再打开终端]');
      termToast('终端鉴权失败（TERM_TOKEN 不符），已停止重连', 'err');
      termDetach();
      return;
    }
    // 1005/1006/1011/1012…：链路断了但 pty 多半还在服务端（ring 会回放）⇒ 退避自动重连
    term.write('\r\n\x1b[90m' + '[连接断开——点行1 芯片重连或新建]' + '\x1b[0m');
    termScheduleReconnect(ws);
  };
  termWs = ws;
}

async function termNew() {
  /* NO_TERM 实体（dsh）没有 CLI 交互会话：这里每放行一次，就多起一个 dsh web
     抢 3080 之后的端口并争写 ~/.dsh（判例 252 §四.2 / 253）。按钮在 UI 上已不给，
     这条是兜底 —— 别让"点在别处的入口"仍然能把它拉起来。 */
  if (NO_TERM.has(chatPick)) {
    toast(chatPick + ' 没有命令行会话，交互在「原生界面」');
    switchMode('embed');
    return;
  }
  try {
    const d = await api('/api/term/sessions', { method: 'POST', headers: termHeaders({ 'Content-Type': 'application/json' }), body: JSON.stringify({ agent_id: chatPick }) });
    toast('已拉起 ' + chatPick + ' 终端会话', 'ok');
    termConnect(d.session.id, chatPick, { user: true });
    // 即时可见：不等服务端回写，先把新芯片本地插进去（termConnect 已设 termSid，所以自带 .cur）
    const el = $('termSessList');
    if (el && !el.querySelector('.sess-item[data-sid="' + d.session.id + '"]'))
      el.insertAdjacentHTML('beforeend', termChipHtml(Object.assign({ alive: true, title: '' }, d.session)));
    termRefreshList();   // 再拿服务端清单覆写，DOM 不骗人
  } catch (e) { toast(e.message, 'err'); }
}

/* 芯片模板：行1 内联会话项。v0.13.0 起标签＝历史会话的问题原文（中文），
   取不到标题（刚新建、agent 还没落摘要 / 无 pid 登记表）退显「新会话 MM-DD」。
   字母 sid 只留在 data-sid 里作 DOM 键，用户可见处一律不再出现。 */
/* 芯片点击的具名入口：内联 onclick 只能走全局作用域，所以在这里统一带上 user:true（点击=用户主动，该聚焦） */
function termOpenChip(sid, agent) { termConnect(sid, agent, { user: true }); }

function termChipHtml(s) {
  const label = (s.title && s.title.trim()) ? s.title.trim() : ('新会话 ' + hhTime(Math.floor(s.created)));
  const active = s.updated || s.created;
  const fullTitle = label + ' · 最后活跃 ' + (active ? hhTime(Math.floor(active)) : '未知');
  return '<span class="sess-item' + (s.id === termSid ? ' cur' : '') + '" data-sid="' + s.id + '">' +
         '<a href="javascript:void(0)" title="' + escapeHtml(fullTitle) + '"' +
         ' onclick="termOpenChip(\'' + s.id + '\',\'' + s.agent_id + '\')"><span class="s-t">' +
         escapeHtml(label) + '</span></a>' +
         '<button class="sess-x" title="关闭此会话" aria-label="关闭此会话" ' +
         'onclick="termKillOne(\'' + s.id + '\')">' + ico('x', 'xs') + '</button></span>';
}

/* P1-7：清单类 GET 的 401 只能报一次 —— termRefreshList 是轮询调用，不去重就会
   反复弹同款错误把界面活埋。拿到过清单就重置，允许下次再错时重新报。 */
let termAuthWarned = false;
function termAuthWarn(e) {
  const m = String((e && e.message) || e || '');
  if (!/401|token/i.test(m)) return;      // 网络错/5xx 不归因到「口令」
  if (termAuthWarned) return;
  termAuthWarned = true;
  toast('终端清单需要 TERM_TOKEN：在「设置」里应用口令后重试', 'err');
}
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
function jobKindChange() {
  const k = $('jobKind').value;
  $('jobAgent').style.display = k === 'agent_prompt' ? '' : 'none';
  $('jobPayload').placeholder = k === 'shell' ? '白名单命令，如 echo hello' : k === 'agent_prompt' ? '发给 Agent 的 Prompt' : 'http://127.0.0.1:3102/health';
}
async function loadJobs() {
  try {
    const d = await api('/api/jobs');
    $('jobAllow').textContent = 'shell 白名单: ' + (d.shell_allow || []).join(', ');
    $('jobsBody').innerHTML = (d.jobs || []).map(j =>
      '<tr><td><b>' + escapeHtml(j.name) + '</b><br><span class="hint">' + j.id + '</span></td>' +
      '<td style="font-family:var(--font-mono)">' + j.cron + '</td><td>' + j.kind + '</td>' +
      '<td><button class="btn sm ' + (j.enabled ? '' : 'ghost') + '" onclick="toggleJob(\'' + j.id + '\',' + (j.enabled ? 0 : 1) + ')">' + (j.enabled ? '✔ 启用' : '‖ 停用') + '</button></td>' +
      '<td class="hint">' + (j.last_run || '').slice(5, 16).replace('T', ' ') + '</td>' +
      '<td>' + (j.last_status === 'success' ? ico('check-circle', 'xs') : j.last_status === 'fail' ? ico('alert', 'xs') : '-') + '</td>' +
      '<td style="max-width:220px"><details><summary class="hint">' + escapeHtml((j.last_result || '').slice(0, 30)) + '</summary><pre style="font-size:var(--fs-sm);white-space:pre-wrap">' + escapeHtml(j.last_result || '') + '</pre></details></td>' +
      '<td style="white-space:nowrap"><button class="btn sm ghost" onclick="runJobNow(\'' + j.id + '\')">' + ico('play', 'xs') + '立即</button> ' +
      '<button class="btn sm danger" onclick="delJob(\'' + j.id + '\')">' + ico('x') + '</button></td></tr>').join('') ||
      '<tr><td colspan="8" class="hint">暂无任务</td></tr>';
  } catch (e) { toast(e.message, 'err'); }
}
async function toggleJob(id, en) {
  /* Task7 乐观更新：点击即改本地按钮，回包失败回滚 + toast（5xx 进待重试态由 toast 提示） */
  const btn = document.querySelector('button[onclick*="toggleJob(\'' + id + '\'"]');
  const oldTxt = btn ? btn.textContent : '';
  if (btn) btn.textContent = en ? '✔ 启用' : '‖ 停用';
  try { await api('/api/jobs/' + id, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: !!en }) }); loadJobs(); }
  catch (e) { if (btn) btn.textContent = oldTxt; toast('开关回滚：' + e.message, 'err'); }
}
async function runJobNow(id) { toast('执行中…'); try { const d = await api('/api/jobs/' + id + '/run', { method: 'POST' }); toast(d.status === 'success' ? '执行成功: ' + (d.result || '').slice(0, 60) : '执行失败: ' + (d.result || ''), d.status === 'success' ? 'ok' : 'err'); loadJobs(); } catch (e) { toast(e.message, 'err'); } }
async function delJob(id) { if (!confirm('删除任务 ' + id + '？')) return; try { await api('/api/jobs/' + id, { method: 'DELETE' }); loadJobs(); } catch (e) { toast(e.message, 'err'); } }

/* ── S4 MCP 网关 ──────────────────────────────────── */

let mcpToolSel = null;

async function addServer() {
  const body = { name: $('mcName').value.trim(), transport: $('mcTransport').value };
  const argsRaw = $('mcArgs').value.trim();
  if (!body.name) return toast('名称必填', 'err');
  if (body.transport === 'stdio') {
    if (!$('mcCmd').value.trim()) return toast('stdio 需 command', 'err');
    body.command = $('mcCmd').value.trim();
    body.args = argsRaw ? argsRaw.split(/\s+/) : [];
  } else {
    if (!argsRaw) return toast('http 需 URL', 'err');
    body.url = argsRaw;
  }
  try { await api('/mcp/servers', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }); toast('已注册，聚合刷新中…', 'ok'); $('mcName').value = $('mcCmd').value = $('mcArgs').value = ''; loadMcp(); } catch (e) { toast(e.message, 'err'); }
}
async function probeServer() {
  const cmd = $('mcCmd').value.trim();
  if (!cmd) return toast('先填 command', 'err');
  $('mcProbe').style.display = 'block'; $('mcProbe').textContent = '连接探测…';
  try {
    const d = await api('/mcp/servers/probe', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ command: cmd, args: $('mcArgs').value.trim() ? $('mcArgs').value.trim().split(/\s+/) : [] }) });
    $('mcProbe').textContent = JSON.stringify(d.tools, null, 1);
  } catch (e) { $('mcProbe').textContent = '探测失败: ' + e.message; }
}
async function delServer(id) {
  if (!confirm('删除 MCP server: ' + id + '？（聚合工具列表将随之刷新）')) return;
  try { await api('/mcp/servers/' + id, { method: 'DELETE' }); loadMcp(); } catch (e) { toast(e.message, 'err'); }
}
async function loadMcp() {
  bindChatDelegation();   // v0.13.131：工具行/命令项走 data-* 委托（幂等）
  bindMcpDelegation();    // PT-20261110-01：源/目录/编排按钮走同一套委托
  loadMcpSources();
  mcpCatalog('');
  try {
    const s = await api('/mcp/servers');
    /* P1-2：magpie library MCP 分发面只读展示（重名标出，不互相覆盖） */
    const ml = s.magpie_library || [];
    $('mcMagpieLib').innerHTML = s.magpie_error
      ? '<span class="hint">magpie library 不可读：' + escapeHtml(s.magpie_error) + '</span>'
      : (!ml.length ? '<span class="hint">library 无 MCP 条目</span>' :
        '<table><thead><tr><th>名称</th><th>传输</th><th>agents</th><th>hub</th></tr></thead><tbody>' +
        ml.map(x => '<tr><td><b>' + escapeHtml(x.name) + '</b></td><td>' + escapeHtml(x.transport || '') + '</td>' +
          '<td class="hint">' + escapeHtml((x.agents || []).join(', ') || '-') + '</td>' +
          '<td class="hint">' + (x.in_hub ? '同名（两个执行面）' : '仅 magpie') + '</td></tr>').join('') +
        '</tbody></table>');
    $('mcServers').innerHTML = '<table><thead><tr><th>名称</th><th>传输</th><th>目标</th><th>来源</th><th>信任</th><th>版本</th><th>调用</th><th>最近使用</th><th></th></tr></thead><tbody>' +
      (s.servers || []).map(x => '<tr><td><b>' + escapeHtml(x.name) + '</b></td><td>' + x.transport + '</td>' +
        /* v0.13.40：补 white-space:nowrap —— 只写 overflow/text-overflow 而没 nowrap
           时省略号不生效，长 command 会把行撑成三行（1440 截图实测）。父级 .tscroll
           已给横向滚动，兜住超长值。 */
        '<td style="font-family:var(--font-mono);font-size:var(--fs-sm);max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="' + escapeHtml(x.transport === 'stdio' ? (x.command || '') + ' ' + (x.args || []).join(' ') : x.url || '') + '">' + escapeHtml(x.transport === 'stdio' ? (x.command || '') + ' ' + (x.args || []).join(' ') : x.url || '') + '</td>' +
        '<td class="hint">' + escapeHtml(x.registry_name || '手工') + '</td>' +
        '<td class="hint">' + escapeHtml(x.trust || 'manual') + '</td>' +
        '<td class="hint">' + escapeHtml(x.version || '-') + '</td>' +
        '<td class="hint">' + (x.use_count || 0) + '</td>' +
        '<td class="hint">' + escapeHtml((x.last_used_at || '-').slice(5, 16).replace('T', ' ')) + '</td>' +
        '<td><button class="btn sm danger" onclick="delServer(\'' + x.id + '\')">' + ico('x') + '</button></td></tr>').join('') +
      '</tbody></table>';
    $('mcTools').innerHTML = '聚合工具中（stdio 会临时拉起进程）…';
    const t = await api('/mcp/tools');
    const errs = Object.entries(t.errors || {});
    $('mcTools').innerHTML = (t.tools || []).map(x =>
      // v0.13.78：① 描述改走 mdInline（与技能描述同口径）；
      //            ② **工具名 `x.name` 原先既没转义、也没过 jsStr** ——
      //               它同时进了 HTML 正文（`<b>` 内）与 `onclick` 的 JS 字面量，
      //               两个语境都不设防。工具名来自 MCP server（外部注册），
      //               本仓 `jsStr` 的注释早写明「escapeHtml 只处理 HTML 上下文，
      //               HTML 实体转义不足以让任意 id 安全进 JS 字面量」，此处却没用。
      //               现补：`escapeHtml` 管 HTML 语境、`jsStr` 管 JS 字面量语境。
      '<div class="mem-item" style="cursor:pointer" data-sk-pt-server="' + escapeHtml(x.server) + '" data-sk-pt-name="' + escapeHtml(x.name) + '" id="mt_' + escapeHtml(x.server) + '_' + escapeHtml(x.name) + '"><span class="tag agent">' + escapeHtml(x.server_name) + '</span><p><b>' + escapeHtml(x.name) + '</b> <span class="hint">' + mdInline(x.description) + '</span></p></div>').join('') ||
      '<div class="hint">无工具——注册 server 后此处聚合</div>' +
      (errs.length ? '<div class="hint" style="color:var(--danger-text)">异常 server: ' + errs.map(x => x[0] + '(' + x[1].slice(0, 40) + ')').join('; ') + '</div>' : '');
  } catch (e) { $('mcTools').innerHTML = '<span style="color:var(--danger-text)">' + e.message + '</span>'; }
}
/* v0.13.131（PT-20261019-02）：MCP 工具行与 ⌘K 命令项改 data-* + 委托。
 *
 * 原形态 `onclick="pickTool(<jsStr>…)"` / `onclick="cmdGo(<jsStr>)"`：jsStr 出双引号
 * 字面量，被双引号界定的属性提前截断 ⇒ 点击静默 SyntaxError（只有控制台可见）。
 * data-* 值走 escapeHtml，dataset 读回原值。#mcTools / #cmdList 都是静态容器，
 * innerHTML 反复重写不掉监听，故 marker 防重复挂。
 * pickTool 双参数拆两个 dataset（工具名来自外部 MCP server，两个语境都不设防过）。 */
function bindChatDelegation() {
  const tools = $('mcTools');
  if (tools && !tools.__chatDeleg) {
    tools.__chatDeleg = true;
    tools.addEventListener('click', e => {
      const t = e.target.closest('[data-sk-pt-server]');
      if (t && tools.contains(t)) pickTool(t.dataset.skPtServer || '', t.dataset.skPtName || '');
    });
  }
  const cmd = $('cmdList');
  if (cmd && !cmd.__cmdDeleg) {
    cmd.__cmdDeleg = true;
    cmd.addEventListener('click', e => {
      const c = e.target.closest('[data-sk-cmdgo]');
      if (c && cmd.contains(c)) cmdGo(c.dataset.skCmdgo || '');
    });
  }
  /* 变量名刻意不用 `mask`：02 分片的侧栏遮罩绑定就叫 mask，测试
     test_overlay_exclusion 用 `mask.addEventListener('click'` 定位它 —— 同名会被抢到本块。 */
  const cmdMaskEl = $('cmdMask');
  if (cmdMaskEl && !cmdMaskEl.__cmdMaskDeleg) {
    cmdMaskEl.__cmdMaskDeleg = true;
    /* 遮罩单一出口（v0.13.185）：只认「点在遮罩本身」。模板原来的 inline
       `onclick="if(event.target===this)closeCmd()"` 已删 —— 同一语义改到委托里，
       既少一处内联处理器，也保证「导航即清浮层」只有 closeCmd 一个出口。 */
    cmdMaskEl.addEventListener('click', e => { if (e.target === cmdMaskEl) closeCmd(); });
    // 悬停跟随高亮：键盘 ↑↓ 与鼠标共用同一 `.sel` 语义，不维护两套选中态
    cmdMaskEl.addEventListener('mousemove', e => {
      const it = e.target && e.target.closest && e.target.closest('.cmd-item');
      if (!it) return;
      const items = Array.from(cmdMaskEl.querySelectorAll('.cmd-item'));
      cmdHighlight(items.indexOf(it));
    });
  }
}

function pickTool(server, tool) {
  mcpToolSel = { server: server, tool: tool };
  document.querySelectorAll('[id^=mt_]').forEach(el => el.style.background = '');
  const el = document.getElementById('mt_' + server + '_' + tool);
  if (el) el.style.background = 'var(--surface-2)';
}

/* ── T3 MCP ACL 管理（契约见 src/mcpgw.py：POST {agent_id, tool_pattern, server_id?, allow}；GET {rules:[{id,agent_id,server_id,tool_pattern,allow}]}；DELETE /mcp/acl/{id}）── */
async function loadAcl() {
  const el = $('aclList');
  if (!el) return;
  try {
    const d = await api('/mcp/acl');
    el.innerHTML = (d.rules || []).map(r =>
      '<div class="mem-item"><span class="tag ' + (r.allow ? 'fact' : 'constraint') + '">' + (r.allow ? 'allow' : 'deny') + '</span>' +
      '<p><b>' + escapeHtml(r.agent_id) + '</b> · <code>' + escapeHtml(r.tool_pattern) + '</code>' +
      (r.server_id ? ' · server=' + escapeHtml(r.server_id) : ' · 任意server') + '</p>' +
      '<button class="btn sm danger" aria-label="删除规则 ' + r.id + '" onclick="delAcl(' + r.id + ')">' + ico('x') + '</button></div>').join('') ||
      '<div class="hint">暂无规则——<b>零规则行时</b>所有 agent 默认放行（首次接入零摩擦）；'
      + '但只要存在任何一条适用规则（<b>含 <code>*</code> 通配行</b>），即进入白名单语义：未覆盖即拒，且 deny 优先。</div>';
  } catch (e) { el.innerHTML = '<span style="color:var(--danger-text)">' + escapeHtml(e.message) + '</span>'; }
}
async function addAcl() {
  const body = {
    agent_id: $('aclAgent').value.trim(),
    tool_pattern: $('aclPattern').value.trim(),
    allow: $('aclAllow').value === '1'
  };
  const sid = $('aclServer').value.trim();
  if (sid) body.server_id = sid;  // 后端按 id 或 name 解析（mcpgw.add_acl）
  if (!body.agent_id || !body.tool_pattern) return toast('agent_id 与工具模式必填', 'err');
  try {
    await api('/mcp/acl', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    toast('ACL 规则已添加', 'ok');
    $('aclAgent').value = $('aclPattern').value = $('aclServer').value = '';
    loadAcl();
  } catch (e) { toast(e.message, 'err'); }
}
async function delAcl(id) {
  try { await api('/mcp/acl/' + id, { method: 'DELETE' }); toast('规则已删除', 'ok'); loadAcl(); }
  catch (e) { toast(e.message, 'err'); }
}
async function callToolSel() {
  if (!mcpToolSel) return toast('先点击选择一个工具', 'err');
  let args = {};
  const raw = $('mcCallArgs').value.trim();
  if (raw) { try { args = JSON.parse(raw); } catch (e) { return toast('args 需为 JSON：' + e.message, 'err'); } }
  $('mcCallOut').style.display = 'block'; $('mcCallOut').textContent = '调用中…';
  try {
    const d = await api('/mcp/call', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ server: mcpToolSel.server, tool: mcpToolSel.tool, args: args, agent_id: 'manager' }) });
    $('mcCallOut').textContent = JSON.stringify(d, null, 1);
  } catch (e) { $('mcCallOut').textContent = '失败: ' + e.message; }
}

/* ── PT-20261110-01 · MCP 源 / 目录 / 一键编排 ────────────────────────────
 * 所有按钮一律 data-mcp-act + 事件委托：inline onclick 在双引号属性里会被
 * 外部 id 里的引号截断 ⇒ 点击静默 SyntaxError（v0.13.131 的回归）。
 * 委托挂在 #page-mcp 上（容器静态、innerHTML 反复重写不掉监听），marker 防重复挂。
 */
function bindMcpDelegation() {
  const page = $('page-mcp');
  if (!page || page.__mcpDeleg) return;
  page.__mcpDeleg = true;
  page.addEventListener('click', async e => {
    const b = e.target.closest('[data-mcp-act]');
    if (!b || !page.contains(b)) return;
    const act = b.dataset.mcpAct, id = b.dataset.id || '', key = b.dataset.key || '';
    try {
      if (act === 'src-add') return await mcpSourceAdd();
      if (act === 'src-sync-all') return await mcpSourceSyncAll();
      if (act === 'src-sync') return await mcpSourceSync(id);
      if (act === 'src-toggle') return await mcpSourceToggle(id, b.dataset.val === '1');
      if (act === 'src-del') return await mcpSourceDel(id);
      if (act === 'cat-search') return await mcpCatalog($('mcatQ').value.trim());
      if (act === 'cat-list') return await mcpCatalog('');
      if (act === 'cat-install') return await mcpInstall(key);
      if (act === 'run') return await mcpRun();
    } catch (err) { toast(err.message || String(err), 'err'); }
  });
}

function _mcpJson(id, label) {
  const raw = ($(id) && $(id).value || '').trim();
  if (!raw) return {};
  try { const v = JSON.parse(raw); if (typeof v !== 'object' || !v || Array.isArray(v)) throw new Error('需为 JSON 对象'); return v; }
  catch (e) { throw new Error(label + ' 需为 JSON 对象：' + e.message); }
}

async function loadMcpSources() {
  const el = $('msrcList'); if (!el) return;
  try {
    const d = await api('/mcp/sources');
    if (d.default_base_url) $('msrcUrl').placeholder = d.default_base_url;
    el.innerHTML = (d.sources || []).map(s =>
      '<div class="mem-item"><span class="tag ' + (s.enabled ? 'fact' : 'constraint') + '">' + escapeHtml(s.kind) + '</span>' +
      '<p><b>' + escapeHtml(s.label) + '</b> <span class="hint">' + escapeHtml(s.base_url) + '</span><br>' +
      '<span class="hint">卡片 ' + (s.server_count || 0) + ' · 同步 ' + escapeHtml((s.synced_at || '从未').slice(5, 16).replace('T', ' ')) +
      (s.last_error ? ' · <span style="color:var(--danger-text)">' + escapeHtml(String(s.last_error).slice(0, 60)) + '</span>' : '') + '</span></p>' +
      '<button class="btn sm ghost" type="button" data-mcp-act="src-sync" data-id="' + escapeHtml(s.id) + '">同步</button> ' +
      '<button class="btn sm ghost" type="button" data-mcp-act="src-toggle" data-id="' + escapeHtml(s.id) + '" data-val="' + (s.enabled ? '0' : '1') + '">' + (s.enabled ? '停用' : '启用') + '</button> ' +
      '<button class="btn sm danger" type="button" data-mcp-act="src-del" data-id="' + escapeHtml(s.id) + '">删</button></div>'
    ).join('') || '<div class="hint">暂无源——填上方地址添加（官方 Registry 地址已作占位提示）</div>';
  } catch (e) { el.innerHTML = '<span style="color:var(--danger-text)">' + escapeHtml(e.message) + '</span>'; }
}

async function mcpSourceAdd() {
  const body = { kind: $('msrcKind').value, label: $('msrcLabel').value.trim(), base_url: $('msrcUrl').value.trim() };
  if (!body.base_url) return toast('源地址必填', 'err');
  const d = await api('/mcp/sources', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  toast(d.deduped ? '该源已存在' : '源已添加', 'ok');
  $('msrcLabel').value = $('msrcUrl').value = '';
  await loadMcpSources();
}

async function mcpSourceSync(id) {
  toast('同步中…');
  const d = await api('/mcp/sources/' + encodeURIComponent(id) + '/sync', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  toast(d.degraded ? ('同步降级：' + d.last_error) : ('同步完成，落卡 ' + d.fetched), d.degraded ? 'err' : 'ok');
  await loadMcpSources(); await mcpCatalog('');
}

async function mcpSourceSyncAll() {
  const d = await api('/mcp/sources');
  const ids = (d.sources || []).filter(s => s.enabled).map(s => s.id);
  if (!ids.length) return toast('没有启用的源', 'err');
  for (const id of ids) {
    try { await api('/mcp/sources/' + encodeURIComponent(id) + '/sync', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }); }
    catch (e) { toast('源 ' + id + ' 同步失败：' + e.message, 'err'); }
  }
  toast('已同步 ' + ids.length + ' 个源', 'ok');
  await loadMcpSources(); await mcpCatalog('');
}

async function mcpSourceToggle(id, enabled) {
  await api('/mcp/sources/' + encodeURIComponent(id), { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: enabled }) });
  await loadMcpSources();
}

async function mcpSourceDel(id) {
  if (!confirm('删除源 ' + id + '？（缓存卡保留，但不再出现在目录）')) return;
  await api('/mcp/sources/' + encodeURIComponent(id), { method: 'DELETE' });
  await loadMcpSources(); await mcpCatalog('');
}

async function mcpCatalog(q) {
  const el = $('mcatList'); if (!el) return;
  el.innerHTML = '<div class="hint">检索中…</div>';
  try {
    const d = await api('/mcp/catalog?q=' + encodeURIComponent(q || '') + '&n=20');
    const rows = d.items || [];
    el.innerHTML = rows.map(x =>
      '<div class="mem-item"><span class="tag ' + (x.trust === 'official' ? 'fact' : 'agent') + '">' + escapeHtml(x.transport_hint || '-') + '</span>' +
      '<p><b>' + escapeHtml(x.title || x.name) + '</b> <span class="hint">' + escapeHtml(x.name) + '</span><br>' +
      '<span class="hint">' + escapeHtml(String(x.description || '').slice(0, 150)) + '</span>' +
      (x.required_secrets && x.required_secrets.length ? '<br><span class="hint" style="color:var(--danger-text)">需凭据：' + escapeHtml(x.required_secrets.join(', ')) + '（值不落库）</span>' : '') +
      (!x.installable ? '<br><span class="hint" style="color:var(--danger-text)">不可安装：' + escapeHtml(x.install_reason || '') + '</span>' : '') + '</p>' +
      (x.installable ? '<button class="btn sm" type="button" data-mcp-act="cat-install" data-key="' + escapeHtml(x.cache_key) + '">安装</button>' : '') +
      '</div>'
    ).join('') || '<div class="hint">' + escapeHtml(d.why || '无候选') + '</div>' +
      (d.note ? '<div class="hint">' + escapeHtml(d.note) + '</div>' : '');
  } catch (e) { el.innerHTML = '<span style="color:var(--danger-text)">' + escapeHtml(e.message) + '</span>'; }
}

async function mcpInstall(key) {
  const d = await api('/mcp/install', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ cache_key: key }) });
  toast(d.status === 'installed' ? ('已安装 ' + d.name) : '已安装过（幂等）', 'ok');
  await loadMcp();
}

async function mcpRun() {
  const out = $('mrunOut'); out.style.display = 'block'; out.textContent = '运行中…';
  let body;
  try {
    body = {
      task: ($('mrunTask').value || '').trim(),
      agent_id: ($('mrunAgent').value || 'manager').trim() || 'manager',
      mode: $('mrunMode').value,
      auto_install: $('mrunAuto').checked,
      call_args: _mcpJson('mrunArgs', 'call_args'),
      call_env: _mcpJson('mrunEnv', 'call_env')
    };
  } catch (e) { out.textContent = '参数错：' + e.message; return; }
  try {
    const d = await api('/mcp/run', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    out.textContent = JSON.stringify(d, null, 1);
    if (d.mode === 'exec' && d.installed && d.installed.length) loadMcp();
  } catch (e) { out.textContent = '失败：' + e.message; }
}

/* ── T8 命令面板（⌘K/Ctrl+K）：搜实体直达工作台 ──
 * v0.13.185：从「只搜实体」扩成三类目（页面 / 实体 / 动作），并支持 ↑↓ 选择。
 * 结构约束（改前先读）：
 *  ① 浮层容器仍是**同一个** #cmdMask —— 不新建第二套遮罩（AGENTS.md 4.2 浮层唯一性）。
 *  ② 开启/关闭仍只有 openCmd/closeCmd 两个入口，别处不许直接 classList.add('on')。
 *  ③ 列表项一律 data-* + 委托（`onclick` 在双引号属性里会被 id 内含引号截断，
 *     见 v0.13.131 的回归：点击静默 SyntaxError，只有控制台可见）。
 *  ④ 选择值带前缀（p:/a:/x:）以区分动作类型；**裸 id 仍按实体处理**（向后兼容旧书签/旧节点）。 */
const CMD_MAX_PER_GROUP = 8;
let _cmdRows = [];        // 当前可见行（键盘 ↑↓ 用），reset 于每次 render

function cmdCatalog() {
  const rows = [];
  // 页面：运行时按 #page-<id> 过滤 —— 静态清单会在删页/改名后指向不存在的页，
  // 而 go() 对未知页会静默退回 classroom（用户看到「点了没反应」）。
  Object.keys(PAGE_LABELS).forEach(p => {
    if (!document.getElementById('page-' + p)) return;
    rows.push({ k: 'p', id: p, label: PAGE_LABELS[p], sub: '页面' });
  });
  (AGENTS || []).forEach(a => {
    rows.push({ k: 'a', id: a.id, label: a.name || a.id, sub: a.id });
  });
  rows.push({ k: 'x', id: 'terminal', label: '打开终端（当前 Agent）', sub: '动作' });
  rows.push({ k: 'x', id: 'settings', label: '打开设置', sub: '动作' });
  rows.push({ k: 'x', id: 'register', label: '注册自定义 Agent', sub: '动作' });
  rows.push({ k: 'x', id: 'scan', label: '自动扫描本机 Agent', sub: '动作' });
  rows.push({ k: 'x', id: 'reload', label: '刷新实体与健康', sub: '动作' });
  return rows;
}

function cmdAction(id) {
  if (id === 'reload') {
    try { loadAgents(); pollHealth(); } catch (e) { toast('刷新失败：' + e.message, 'err'); }
    return;
  }
  /* F1：动作条目复用既有入口（go / gotoChat / openRegister / runScan），不新造导航。
     终端动作不写死 agent：优先当前选中的实体，否则取第一个带 term 入口的 Agent；
     两者都没有（首屏 AGENTS 还没到）时给一条 warn toast，而不是静默无反应。 */
  if (id === 'terminal') {
    const pick = chatPick || ((AGENTS || []).find(
      a => a.kind === 'agent' && (a.entries || []).some(e => e.type === 'term')) || {}).id;
    if (!pick) { showToast('warn', '还没有可打开终端的 Agent（列表仍在加载）'); return; }
    gotoChat(pick, 'term');
    return;
  }
  if (id === 'settings') { go('settings-github'); return; }
  if (id === 'register') { openRegister(); return; }
  if (id === 'scan') { runScan(); return; }
}

function openCmd() {
  bindChatDelegation();   // v0.13.131：⌘K 列表项走 data-* 委托（幂等）
  $('cmdMask').classList.add('on');
  const i = $('cmdInput');
  i.value = '';
  renderCmdList('');
  i.focus();
}
function closeCmd() {
  $('cmdMask').classList.remove('on');
  _cmdRows = [];
}
/* 跨源嵌页的 ⌘/Ctrl+K（PT-20261101-09）───────────────────────────────────
   iframe 是跨源（每个宿主一个端口），帧内 keydown 不会冒泡到本页 —— 用户报障
   「必须先点页面最顶部才能唤起」就是这个。发送端是 hub 自己的注入代理往嵌页 HTML 里
   插的那段 script（src/embed_proxy.py 的 KEYS_JS）。
   校验两件：来源必须是当前 embedFrame 的 window（别让任意窗口/广告帧开面板），
   消息形状必须是 {hub:'cmd-k'}。 */
window.addEventListener('message', e => {
  const f = $('embedFrame');
  if (!f || e.source !== f.contentWindow) return;
  const d = e.data;
  if (!d || d.hub !== 'cmd-k') return;
  if ($('cmdMask') && $('cmdMask').classList.contains('on')) closeCmd(); else openCmd();
});
function renderCmdList(q) {
  const box = $('cmdList');
  if (!box) return;
  const score = r => (q ? fuzzyMatch([[r.label, 3], [r.sub, 2], [r.id, 1]], q) : 1);
  const hit = cmdCatalog().map(r => ({ r, s: score(r) })).filter(x => !q || x.s > 0);
  const byKind = { p: [], a: [], x: [] };
  hit.sort((x, y) => (y.s - x.s) || String(x.r.label).localeCompare(String(y.r.label)))
     .forEach(x => byKind[x.r.k].push(x.r));
  const groups = [['页面', byKind.p], ['实体', byKind.a], ['动作', byKind.x]];
  const shown = [];
  let html = '';
  groups.forEach(([title, list]) => {
    const part = list.slice(0, CMD_MAX_PER_GROUP);
    if (!part.length) return;
    html += '<div class="cmd-group">' + escapeHtml(title) + '</div>';
    part.forEach(r => {
      shown.push(r);
      html += '<div class="cmd-item" role="option" data-sk-cmdgo="' +
        escapeHtml(r.k + ':' + r.id) + '"><span>' + escapeHtml(r.label) +
        '</span><span class="hint">' + escapeHtml(r.sub) + '</span></div>';
    });
  });
  _cmdRows = shown;
  box.innerHTML = html || '<div class="hint" style="padding:8px">无匹配项</div>';
  if (shown.length) cmdHighlight(0);
}

/** 键盘 ↑↓ 与鼠标悬停共用的选中态：只改 class，不重渲染（重渲染会丢焦点）。 */
function cmdHighlight(idx) {
  const box = $('cmdList');
  if (!box) return;
  const items = Array.from(box.querySelectorAll('.cmd-item'));
  if (!items.length) return;
  const i = (idx + items.length) % items.length;
  items.forEach((el, n) => el.classList.toggle('sel', n === i));
  const cur = items[i];
  if (cur && cur.scrollIntoView) { try { cur.scrollIntoView({ block: 'nearest' }); } catch (e) {} }
  return i;
}
function cmdMove(delta) {
  const box = $('cmdList');
  if (!box) return;
  const items = Array.from(box.querySelectorAll('.cmd-item'));
  if (!items.length) return;
  const at = items.findIndex(el => el.classList.contains('sel'));
  cmdHighlight((at < 0 ? 0 : at) + delta);
}
function cmdSubmit() {
  const box = $('cmdList');
  const sel = box && box.querySelector('.cmd-item.sel');
  const first = box && box.querySelector('.cmd-item');
  const t = sel || first;
  if (t) cmdGo(t.dataset.skCmdgo || '');
}
function cmdGo(sel) {
  const s = String(sel || '');
  closeCmd();
  if (s.indexOf('p:') === 0) { go(s.slice(2)); return; }
  if (s.indexOf('x:') === 0) { cmdAction(s.slice(2)); return; }
  if (s.indexOf('a:') === 0) { gotoChat(s.slice(2)); return; }
  gotoChat(s);   // 兼容：无前缀 = 实体 id（旧版只产出这种）
}

/* ── 启动 ─────────────────────────────────────────── */

/* ── v0.7 左侧手风琴导航：单开模式 + 搜索 + 展开态持久化 ──
   20 个实体全部收拢进左栏（AGENTS 8 / 基础设施 12），系统功能仍走 go(page) ── */
const NAV_GROUPS = { agents: 'AGENTS', infra: '基础设施', system: '系统', settings: '设置' };
const NAV_ICONS = { agents: 'hubmark', infra: 'server', system: 'sliders', settings: 'settings' };   // 收起成图标条时仍可辨认（sprite id）
const NAV_ORDER = ['agents', 'infra', 'system', 'settings'];
const NAV_SUB_KINDS = [['gateway', '网关'], ['service', '服务'], ['tool', '工具'], ['memory', '记忆'], ['file', '文件管理']];
/* 2026-11-20：记忆/技能/MCP 三页改为 magpie 原生实现（同一份数据不再两处画）；
   本机知识库（turbovec + TDAI）magpie 没有，保留。 */
/* 2026-11-20 用户令：'magpie 统一' 从系统组删除（网关 magpie 卡的 panel 已等价，同页两份）。 */
const SYS_PAGES = [['ports', '端口', 'share'],
                   ['kb', '知识库', 'book'], ['jobs', '定时', 'clock'], ['tasks', '协同', 'flow'],
                   /* 2026-11-25：应用（CLI Apps）页 —— vendored nanobot 应用模块的管理面。
                      图标 layers：sprite 里已有且未被其它系统项占用（test_sprite_refs 会核）。 */
                   ['apps', '应用', 'layers'],
                   /* 2026-12-13 借鉴台（v0.13.247）：跨项目解构/对标/落地方案。
                      图标 radar 与「设置·模型计量」同 id，但分属不同手风琴组、不同时可见，
                      不构成收起态误读（test_nav_icons 只硬判收起态那 8 项）。 */
                   ['borrow', '借鉴台', 'radar'],
                   /* v0.13.256 Token 监控（用户令 2026-12-21）：token-monitor 只读桥。
                      图标 zap（用量/消耗语义）：sprite 已有；不用 cpu —— test_nav_icons 钉住 cpu 全表零使用。 */
                   ['tokenmon', 'Token 监控', 'zap']];
/* v0.13.47：运行日志页删除，内容并入设置→日志。
   2026-11-20：遥测 / 资产 / Botboy 三页按实测（21 天 0~1 次调用）删除，端点保留。 */
const MODE_LABEL = { embed: '嵌入', term: '终端', chat: '对话', detail: '详情', open: '新窗口' };
/* v0.13.43 设置子菜单：与系统页同形态（data-sys → go(page) ⇒ 正文出页、窄屏自动收侧栏），
   只是单独成组挂在「系统」之下；这三项此前是右侧抽屉里的三个 tab。 */
const SET_PAGES = [['settings-github', 'GitHub', 'globe'],
                   ['settings-logs', '日志', 'activity'],
                   ['settings-users', '用户授权', 'eye'],
                   ['settings-restart', '重启', 'refresh'],
                   ['settings-shutdown', '关机', 'power']];
/* 2026-10-25：「设置 · 记忆存储」并入「系统 · 记忆中心」（同一份本机记忆的读写入口
   不该分居两个菜单，设置组也不该为 4 条便签单占一个一级项）。 */
const PAGE_LABELS = { classroom: '总览', chat: '统一对话', tasks: '协同', jobs: '定时',
                      magpie: 'magpie 统一',   /* 页面已删，label 留作旧链接兜底 */
                      memory: '记忆中心', skills: '技能中心', apps: '应用',
                      kb: '知识库', mcp: 'MCP服务器', ports: '端口',
                      borrow: '借鉴台', tokenmon: 'Token 监控',
                      localprojects: '本机项目', github: 'GitHub 项目', resources: '资源监控',
                      'settings-github': '设置 · GitHub',
                      'settings-logs': '设置 · 日志',
                      'settings-users': '设置 · 用户授权',
                      'settings-modelcalls': '设置 · 模型计量',
                      'settings-restart': '设置 · 重启',
                      'settings-shutdown': '设置 · 关机' };
const navOpenStored = lsGet('hub.nav.open');
let navOpen = navOpenStored === null ? 'agents' : navOpenStored;   // 首屏默认展开 AGENTS；'' = 用户主动全收起
let curPage = '';
/* 排序：异常置顶 > running > installed > stopped，同级按名称。
   P1-20：异常档改用 agentHealth()（vitsals 实测 verdict）而不是 a.status。
   旧口径 NAV_RANK.error 这一档实际永远命中不到 —— vitals 不把 status 打成
   'error'，于是"启动异常"的 Agent 照样按 running 排在中间，异常项被埋在列表里，
   与顶栏那个恒为 0 的异常计数是同一个病根（判据取了一个永远不取该值的字段）。 */
const NAV_RANK = { running: 1, installed: 2, stopped: 3 };
function navRank(a) {
  if (typeof agentHealth === 'function' && agentHealth(a).bad) return 0;
  return NAV_RANK[a.status] == null ? 9 : NAV_RANK[a.status];
}
function navItemHtml(a, child) {
  const st = seatStateOf(a);
  const on = (curPage === 'chat' && a.id === chatPick) ? ' on' : '';
  // 子项（画像 parent 指向本组父行，如 xray/openrung 挂在 proxy-panel 下）：
  // 只加一个缩进类，交互语义与普通行完全相同。
  const cls = 'nav-item' + (child ? ' is-child' : '') + on;
  // 悬停只给「状态 · 功能」：窄栏名称截断时补回全名；
  // 端口 / 判定理由 / 描述全文不再进 title（用户 2026-11-08）。
  const tip = seatLabelOf(a) + ' · ' + (a.name || a.id);
  // 搜索高亮：名称用 hlMatch，ID 和端口保持原样
  const nameHtml = escapeHtml(a.name || a.id);
  // 操作按钮：按 entries 类型渲染（最多3个）
  const es = a.entries || [];
  const actBtns = [];
  if (es.some(e => e.type === 'embed')) actBtns.push('<span class="act-btn" onclick="event.stopPropagation();gotoChat(\'' + a.id + '\',\'embed\')" title="嵌入会话">' + ico('monitor') + '</span>');
  if (es.some(e => e.type === 'term')) actBtns.push('<span class="act-btn" onclick="event.stopPropagation();gotoChat(\'' + a.id + '\',\'term\')" title="终端">' + ico('terminal') + '</span>');
  /* v0.10.1：删掉「对话」图标。智管对话（hub 自带会话页）已在 v0.10 移除，profile 里残留的
     chat entry 实测为死入口：claude / jcode 两个实体 POST /api/agents/{id}/chat 均 HTTP 500。
     留着它 = 坏入口（比没入口更糟），且让无 Web UI 的 Agent 行多出第三个图标。 */
  // 启动按钮：installed/stopped 状态的 agent
  if (a.kind === 'agent' && (st === 'installed' || st === 'stopped') && es.some(e => e.type === 'term')) {
    actBtns.push('<span class="act-btn start-btn" onclick="event.stopPropagation();startAgent(\'' + a.id + '\')" title="启动">' + ico('play') + '</span>');
  }
  const actsHtml = actBtns.length ? '<span class="nav-acts">' + actBtns.join('') + '</span>' : '';
  /* P2-B：行尾忙碌点。有活着的终端会话才亮（12-activity 的 ACTIVITY 口径），
     无会话返回空串 ⇒ 零会话时侧栏与改动前逐像素一致。 */
  const busyDot = (typeof activityDotHtml === 'function') ? activityDotHtml(a) : '';
  return '<button class="' + cls + '" data-entity="' + escapeHtml(a.id) + '"' +
    ' title="' + escapeHtml(tip) + '" aria-label="' + escapeHtml(a.name + ' ' + seatLabelOf(a)) + '">' +
    '<span class="s-badge ' + st + '"></span>' +
    '<span class="lbl">' + nameHtml + '</span>' +
    (a.port ? '<span class="nav-port">:' + a.port + '</span>' : '') +
    busyDot + actsHtml + '</button>';
}
/* v0.12.3：行内状态文字（.nav-st）与其横向滚动窗（rollNavStatus / st-roll）已按用户要求整体删除。
   行内只留 .s-badge 方块表达在线/离线；完整状态串在上面的 tip（hover）与工作台卡片里给。 */
// 启动 agent：创建新的终端会话
async function startAgent(id) {
  try {
    const d = await api('/api/term/sessions', { method: 'POST', headers: termHeaders({ 'Content-Type': 'application/json' }), body: JSON.stringify({ agent_id: id }) });
    toast('已拉起 ' + id + ' 终端', 'ok');
    gotoChat(id, 'term');
    setTimeout(() => termConnect(d.session.id, id, { user: true }), 100);
  } catch (e) { toast(e.message, 'err'); }
}
/* ── v0.13.0 左侧历史下拉：同一时刻只展开一个 agent（与 navOpen 手风琴同构，D3）。
   histOpen 进 localStorage；数据缓存在 HIST —— 30s loadAgents 重绘时不闪空白。 ── */
const HIST_LIMIT = 15;                                   // v0.13.49：每 agent 8 条（原 5 条）；2026-11-08 提到 15 条
/* ⚠ 声明位置是硬约束，不许往下挪：下面 histBootstrap() 是**顶层 IIFE**，会同步走
histLoad() → renderNav() → 读本变量。09-23 自研 APP 事故就是顺序被破坏：手机那份
localStorage 有 hub.term.token ⇒ 早期路径被激活，而 let 声明在 renderNav 之后 ⇒
抛 ReferenceError: Cannot access '_navHtml' before initialization（hub.js:1907），
hub.js 当场死亡 ⇒ 菜单空白 + initSidebar 从未执行 + 抽屉停在展开态遮住正文。
浏览器那份没有 hub.term.token，走不到这条路 ⇒ 这就是「局域网正常/Tailscale 异常」
的真判据（不是缓存、不是网络、不是 origin 的 IP 段）。
闸门：tests/test_tdz_order.py（静态扫同类顺序违规；红基线取修复前的 git 版本）。 */
let _navHtml = '';   // 上一次渲染的菜单 HTML，用于跳过无变化的重写
const TERM_HIST_AGENTS = ['grok', 'claude', 'jcode', 'hermes', 'codex', 'qoder', 'opencode', 'cursor', 'codebuddy', 'dsh', 'omp', 'pi', 'prime-agent', 'agy', 'freehand'];   // 与后端 SESSION_STORES 同集合（tests/test_sessions_store.py 对账）
// ★窄屏首屏**不恢复**上次的历史展开项。`hub.hist` 是按 origin 隔离的存量，一旦参与
// 首屏判定，同一个动作在不同入口（局域网 IP / Tailscale IP）就会走出不同结果：
// 09-23 23:3x 四格实测 —— hist 空 ⇒ 点 agent 名称只展开列表、侧栏不收起；
// hist='claude' ⇒ 点名称即收起侧栏。两个 origin 各自一致、彼此不同 ⇒ 差异纯属存量，
// 与网络/Tailscale 无关。闸门：tests/verify_collapse_symmetry.py。
let histOpen = hubNarrow() ? '' : (lsGet('hub.hist') || '');
const HIST = {};                                        // agent_id -> {items,note,loading,err}

function hhTime(ts) {                                   // 绝对日期：相对时间每轮变化会破 DOM diff
  // v0.13.49：**不再带 HH:MM**。侧栏只有 240px 可用宽，时间占的那 5 个字符直接从
  // 摘要里抢走一小半可视长度（实测标题被挤到 0 宽）；挑哪条续聊也不靠天数内的钟点，
  // 日期足够定位。精确到分钟的信息没丢——它还在 title 悬停里。
  // 2026-10-30（用户裁定）：**一律绝对日期 M-DD**。原先「今天 / 昨天」虽短，
  // 但每隔一天就翻一次字面（2 字 ↔ 5 字），行尾日期右对齐后仍会跳宽度；
  // 用户要的是「同一列、同一形状」。跨年补两位年份，否则去年同月同日与今年无法区分。
  if (!ts) return '';
  const d = new Date(ts * 1000), now = new Date(), p = n => String(n).padStart(2, '0');
  const md = p(d.getMonth() + 1) + '-' + p(d.getDate());
  return d.getFullYear() === now.getFullYear() ? md : p(d.getFullYear() % 100) + '-' + md;
}

/* 悬停里放**列表里删掉的那些**：精确到分钟的完整时间、消息条数。
   侧栏宽度只够一列摘要，越删越需要悬停兜底；没有悬停兜底就等于信息真的丢了。 */
function hhFull(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000), p = n => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) +
         ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
}

/* 跳目录之后，同名会话可能来自不同工程：只在「不属于画像目录」时补一个目录尾名，
   画像目录本身不标（多数条目都是它，标了反而吵）。 */
function hhDir(cwd, home) {
  if (!cwd || !home || cwd === home) return '';
  const seg = String(cwd).replace(/\/+$/, '').split('/').filter(Boolean);
  return seg.length ? seg[seg.length - 1] : '';
}

function histHtml(aid) {
  const h = HIST[aid];
  /* 首次读取才显示占位；**重取时保留上一次的行**（2026-10-30）：
     原先每次展开都把整块换成「读取历史…」，侧栏瞬间塌成一行再弹回来（高度跳一次），
     连着切换两个 agent 时像闪屏。旧行继续显示，取回后原地替换即可。 */
  if (!h || (h.loading && !(h.items || []).length)) return '<div class="nav-hist"><div class="hh-note">读取历史…</div></div>';
  // 有上次的行就继续显示，错误挂在下面；没有行才整块写错误（否则一块空表 + 一行提示）。
  if (h.err && !(h.items || []).length) return '<div class="nav-hist"><div class="hh-note">历史读取失败：' + escapeHtml(h.err) + '</div></div>';
  const rows = (h.items || []).map(it => {
    /* 悬停补齐被列宽挤掉的信息：完整时间、条数、完整 cwd。
       顺序与行内一致（摘要 → 目录 → 时间），读起来不用二次对位。 */
    const tip = it.title + (it.msgs ? ' · ' + it.msgs + ' 条' : '');
    return '<div class="hh-row" data-agent="' + escapeHtml(aid) + '" data-sid="' + escapeHtml(it.id) + '"' +
      ' title="' + escapeHtml(tip) + '">' +
      '<span class="hh-t">' + escapeHtml(it.title) + '</span>' +
      /* ⚠ hhDir 的返回值是**磁盘目录名**，与标题同属不可信输入：漏转义＝一个叫
         `<img onerror=...>` 的目录就能在侧栏执行脚本（同文件其余插值都转义了，只有这处漏）。 */
      '<span class="hh-cw">' + escapeHtml(hhDir(it.cwd, h.home)) + '</span>' +
      '<span class="hh-ts">' + hhTime(it.ts) + '</span></div>';
  }).join('');
  /* v0.13.49：删掉「历史会话（N）」标题行。
     侧栏 240px 里它白白吃掉一行高度，而且它宣告的信息（这是历史、共几条）
     从「行本身就是会话条目 + 一共就这几行」已经自己说清了；条数还能从行尾日期
     与滚动位置看出来。留着它只会把 8 条记录往下顶。 */
  // note 在“已经有行”时也要显：截断/降级被吞掉的话，残缺结果看着就像完整清单
  // （09-22 jcode 只显 1 条那次，正是“扫描窗口用尽”的 note 没人看见）。
  const tail = ((rows && h.note) ? '<div class="hh-note">' + escapeHtml(h.note) + '</div>' : '') +
               (h.err ? '<div class="hh-note">历史读取失败（仍显示上次结果）：' + escapeHtml(h.err) + '</div>' : '');
  /* 高危续聊标记（2026-12-06，借鉴 Rex 的 resume trust rule）。
     hub 的续聊命令全由后端模板拼装，所以不存在「程序自报 argv」那个注入面；
     缺的是**可见性** —— 带全权限 flag 的入口（如 agy-magpie）现在会被默默恢复，
     用户看下拉时并不知道点下去就是「不要确认地续命」。risk 是后端静态表算出来的，
     不解析任何用户输入。 */
  const riskNote = (h.risk || []).length
    ? '<div class="hh-note hh-risk">⚠ 续聊入口带高危 flag：' +
      escapeHtml((h.risk || []).map(r => r.why).join('；')) + '</div>'
    : '';
  return '<div class="nav-hist">' +
         (rows || '<div class="hh-note">' + escapeHtml(h.note || '该目录暂无可续会话') + '</div>') + tail + riskNote + '</div>';
}

function histLoad(aid) {
  /* 重取时别把已有行清空（见 histHtml 的注释）：只把状态改成 loading，
     items/home 沿用上一次的值，失败分支也不会把已经显示出来的清单抹成空。 */
  const prev = HIST[aid] || {};
  HIST[aid] = { items: prev.items || [], note: prev.note || '', home: prev.home || '', loading: true, err: '' };
  renderNav();
  api('/api/term/history/' + encodeURIComponent(aid) + '?limit=' + HIST_LIMIT, { headers: termHeaders() })
    .then(d => { HIST[aid] = { items: d.items || [], note: d.note || '', home: d.cwd || '', loading: false, err: '' }; })
    .catch(e => { const m = String((e && e.message) || e);
      // 新前端 + 未重启的旧后端＝路由不存在（FastAPI 回 Not Found）。说人话，别抛生涩 404。
      // ⚠️ 单元名 2026-10-08 起是 agenthub.service；写旧名的后果是教用户去重启一个
      // 已停用的单元（restart 它既起不来又会在 journald 里刷重试），等于给错药方。
      // 401 同理：后端现在只说 `login required`（Cookie/Basic），直接透出等于没提示。
      const hint = /not\s*found|404/i.test(m) ? '后端未更新：需重启 agenthub.service 后生效'
                 : /401|login required|term token/i.test(m) ? '登录已失效：请刷新页面，或重新登录 hub 后重试'
                 : m;
      // 失败时保留上一次成功取到的行（有的话），只把提示挂上去——一次抖动不该清空清单。
      HIST[aid] = { items: prev.items || [], note: '', home: prev.home || '', loading: false, err: hint }; })
    .then(() => renderNav());                            // 无 finally 依赖：老 Safari 也走得到
}

/* 刷新后 histOpen 会从 localStorage 复原，但 HIST 缓存是空的——不补一次拉取，下拉就
   永远停在「读取历史…」（实测 reload 必现）。未登录时干脆收起：留个展开空壳更误导，
   而且 C 档后读端点只认会话 Cookie / HTTP Basic，token 弹窗已废弃。 */
(function histBootstrap() {
  if (!histOpen) return;
  if (!TERM_HIST_AGENTS.includes(histOpen) || (!AUTH_USER && !lsGet('hub.login.user'))) {
    histOpen = '';
    lsRemove('hub.hist');
    return;
  }
  histLoad(histOpen);
})();

async function termResume(agentId, sid) {
  try {
    const d = await api('/api/term/sessions', { method: 'POST',
      headers: termHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ agent_id: agentId, session_id: sid }) });
    toast('已在终端里续聊该历史会话', 'ok');
    gotoChat(agentId, 'term');
    termConnect(d.session.id, agentId, { user: true });
    termRefreshList();
  } catch (e) { toast('续聊失败：' + e.message, 'err'); }
}

/* 菜单行 = 实体行本体 + （命中展开项时）历史块。renderNav 的三分支 map 统一走这里。 */
function navRow(a, child) { return navItemHtml(a, child) + (a.id === histOpen ? histHtml(a.id) : ''); }

function renderNav() {
  const box = $('navTree');
  if (!box) return;
  const all = AGENTS.filter(a => a.kind === 'agent').filter(a => (typeof _permOk !== 'function') || _permOk(a.id));
  const infra = AGENTS.filter(a => a.kind !== 'agent').filter(a => (typeof _permOk !== 'function') || _permOk(a.id));
  const _sysOk = SYS_PAGES.filter(([p]) => (typeof _permOk !== 'function') || _permOk(p));
  const _setOk = SET_PAGES.filter(([p]) => (typeof _permOk !== 'function') || _permOk(p));
  const sorter = (x, y) => navRank(x) - navRank(y) || String(x.name||'').localeCompare(String(y.name||''), 'zh');
  const lists = {
    agents: all.slice().sort(sorter),
    infra: infra.slice().sort(sorter),
    system: _sysOk,
    settings: _setOk,   // 2026-11-07 用户授权：叶子级按 user_perms 过滤
  };
  /* 2026-11-08：分组本身也可授权（group:<g>）。组头无权限且组内无可见叶子
     ⇒ 整组不渲染（此前会留一个空手风琴头，用户看到的就是「点了没东西」）。 */
  const _authLimited = (typeof AUTH_PERMS !== 'undefined') && AUTH_PERMS !== null;
  const _grpOk = g => (typeof _permOk !== 'function') || _permOk('group:' + g) || lists[g].length > 0;
  const html = NAV_ORDER.map(g => {
    const list = lists[g];
    if (!_grpOk(g)) return '';
    const open = navOpen === g;
    let body = '';
    if (g === 'infra') {
      /* 子项分组（2026-11-07 用户要求「proxy panel 下加 xray/openrung 子菜单」）：
         画像写 `parent: <id>` 的卡不单列，紧跟父行缩进显示。父子关系只认服务端
         `parent` 字段，前端不另存映射；父行缺席（搜索命中子项而父项不匹配）时
         子项退回普通行，不丢入口。 */
      const byId = new Map(list.map(a => [a.id, a]));
      const kidsOf = {};
      list.forEach(a => { if (a.parent && byId.has(a.parent)) (kidsOf[a.parent] = kidsOf[a.parent] || []).push(a); });
      const isKid = a => !!(a.parent && byId.has(a.parent));
      const withKids = a => navRow(a) + (kidsOf[a.id] || []).map(c => navRow(c, true)).join('');
      NAV_SUB_KINDS.forEach(([k, label]) => {
        const sub = list.filter(a => a.kind === k && !isKid(a));
        if (sub.length) body += '<div class="nav-sub">' + label + '</div>' + sub.map(withKids).join('');
      });
      const rest = list.filter(a => !NAV_SUB_KINDS.some(([k]) => k === a.kind) && !isKid(a));
      if (rest.length) body += '<div class="nav-sub">其他</div>' + rest.map(withKids).join('');
    } else if (g === 'system' || g === 'settings') {
      /* 设置组与系统页同渲染（data-sys ⇒ 侧栏委托 go(page)），只是不挂健康点。 */
      /* v0.13.27：三中心（memory/skills/kb）行尾挂健康点（CENTER_HEALTH，
         loader 完成时写入；空=未加载不显示，ok/warn/err 对应 s-badge 色族）。 */
      const hlth = p => (typeof CENTER_HEALTH !== 'undefined' && CENTER_HEALTH[p]) ?
        '<span class="s-badge ' + (CENTER_HEALTH[p] === 'ok' ? 'running' : CENTER_HEALTH[p] === 'warn' ? 'installed' : 'error') + '"></span>' : '';
      const HLTH_PAGE = { memory: 1, skills: 1, kb: 1 };
      /* P1-18：补 #badge-<page> 挂载点。setBadge 一直在写这两个元素的 textContent，
         此前模板里不存在 ⇒ 每次都 el 为 null 直接 return，MCP 服务器数 / 启用中的
         定时任务数算了但永远显示不出来。空内容靠 CSS :empty 不占位。 */
      const badge = p => '<span class="nav-badge" id="badge-' + p + '"></span>';
      body = list.map(([p, label, ic]) =>
        // v0.13.74：补 title/aria-label。收起态（窄屏 48~52px 图标条）下 .lbl 是
        // display:none，**手机上又没有 hover** ⇒ 这些图标此前既没有可见文字、
        // 也没有可访问名，屏幕阅读器只能读出「按钮」。label 直接复用现成的变量，
        // 不新建映射（PAGE_LABELS 才是页名→中文名的唯一真源）。
        '<button class="nav-item' + (curPage === p ? ' on' : '') + '" data-sys="' + p + '"' +
        ' title="' + escapeHtml(label) + '" aria-label="' + escapeHtml(label) + '">' +
        ico(ic) + '<span class="lbl">' + label + '</span>' + (HLTH_PAGE[p] ? hlth(p) : '') +
        badge(p) + '</button>').join('');
    } else {
      body = list.map(navRow).join('');
    }
    if (!body) {
      /* 授权过滤后无可见项：整组不渲染（真实菜单还在加载时仍给「加载中…」） */
      if (_authLimited && !q && AGENTS.length) return '';
      body = '<div class="nav-empty">' + (AGENTS.length ? '无匹配' : '加载中…') + '</div>';
    }
    return '<div class="nav-acc' + (open ? ' open' : '') + '">' +
      // v0.13.74：同上，收起态下手风琴头也只有图标，补 title/aria-label。
      '<button class="nav-acc-head" data-group="' + g + '" role="button" aria-expanded="' + (open ? 'true' : 'false') + '"' +
      ' title="' + escapeHtml(NAV_GROUPS[g]) + '" aria-label="' + escapeHtml(NAV_GROUPS[g]) + '">' +
      ico(open ? 'chevron-down' : 'chevron-right', null, 'caret') +
      ico(NAV_ICONS[g], 'md') +
      '<span class="lbl">' + NAV_GROUPS[g] + '</span>' +
      '<span class="badge">' + list.length + '</span></button>' +
      '<div class="nav-acc-body">' + body + '</div></div>';
  }).join('');
  /* 内容没变就不重写 DOM —— loadAgents 每 30s 刷一次，重写会把 #navTree 的滚动位置弹回顶部 */
  if (html !== _navHtml) { box.innerHTML = html; _navHtml = html; }
  /* 2026-11-07 用户授权：顶栏 4 项（HTML 直写，data-sys=模块 id）按 user_perms 显隐 */
  if (typeof _permOk === 'function') {
    const _top = { classroom: 'btnNavHome', localprojects: 'btnNavProjects', github: 'btnNavGithub', resources: 'btnNavResources' };
    Object.entries(_top).forEach(([mod, id]) => {
      const el = $(id); if (el) el.style.display = _permOk(mod) ? '' : 'none';
    });
  }
  // 搜索结果计数提示
  const countEl = $('navSearchCount');
  if (countEl) countEl.textContent = q ? ' 共 ' + totalMatch + ' 项' : '';
}

/* ── 2026-11-08 用户授权：左侧菜单树（含子菜单）─────────────────────────
   用户裁定「用户授权就是把左边菜单栏（包括子菜单）显示/隐藏」，旧的平铺
   模块名单因只给 id、与真实侧栏对不上而删除。这里从与 renderNav 同源的
   数据建树：顶栏 4 项 / AGENTS / 基础设施（按 kind 分子组、按 parent 缩进）
   / 系统 / 设置。勾选值 = 节点 id，组头 = group:<g>；id 只进 title 不再外露。
   注意：本函数只产 HTML，组头三态由 syncAuthTreeGroups() 在插入 DOM 后回填。 */
function authMenuTreeHtml(cur) {
  const has = id => cur.indexOf(id) >= 0;
  const leaf = (id, label, gid, depth) => {
    const on = has(id) || (gid ? has(gid) : false);
    return '<label style="display:flex;align-items:center;gap:6px;padding:2px 0 2px ' +
      (14 + (depth || 0) * 14) + 'px;font-size:var(--fs-sm)" title="' + escapeHtml(id) + '">' +
      '<input type="checkbox" data-umod="' + escapeHtml(id) + '"' +
      (gid ? ' data-ugrp="' + escapeHtml(gid) + '"' : '') + (on ? ' checked' : '') + '>' +
      escapeHtml(label) + '</label>';
  };
  const head = (gid, label) =>
    '<label style="display:flex;align-items:center;gap:6px;margin-top:12px;font-weight:600;font-size:var(--fs-sm)">' +
    '<input type="checkbox" data-ugroup="' + gid + '">' + escapeHtml(label) + '</label>';
  const sub = label => '<div class="hint" style="padding:6px 0 0 24px">' + escapeHtml(label) + '</div>';
  const sorter = (x, y) => (typeof navRank === 'function' ? navRank(x) - navRank(y) : 0) ||
    String(x.name || '').localeCompare(String(y.name || ''), 'zh');
  const ags = (typeof AGENTS !== 'undefined' && AGENTS) ? AGENTS : [];
  let h = '<div style="margin-top:12px;font-weight:600;font-size:var(--fs-sm)">顶栏</div>' +
    ['classroom', 'localprojects', 'github', 'resources']
      .map(id => leaf(id, (PAGE_LABELS[id] || id), null, 0)).join('');

  const asAgents = ags.filter(a => a.kind === 'agent').sort(sorter);
  h += head('group:agents', NAV_GROUPS.agents) +
    (asAgents.length ? asAgents.map(a => leaf(a.id, a.name || a.id, 'group:agents', 1)).join('')
                     : '<div class="hint" style="padding:3px 0 3px 24px">Agent 列表尚未加载</div>');

  const asInfra = ags.filter(a => a.kind !== 'agent');
  const byId = new Map(asInfra.map(a => [a.id, a]));
  const isKid = a => !!(a.parent && byId.has(a.parent));
  const kidsOf = {};
  asInfra.forEach(a => { if (isKid(a)) (kidsOf[a.parent] = kidsOf[a.parent] || []).push(a); });
  const rowFor = a => leaf(a.id, a.name || a.id, 'group:infra', 1) +
    (kidsOf[a.id] || []).sort(sorter).map(c => leaf(c.id, c.name || c.id, 'group:infra', 2)).join('');
  let infraBody = '';
  NAV_SUB_KINDS.forEach(([k, label]) => {
    const list = asInfra.filter(a => a.kind === k && !isKid(a)).sort(sorter);
    if (list.length) infraBody += sub(label) + list.map(rowFor).join('');
  });
  const rest = asInfra.filter(a => !NAV_SUB_KINDS.some(([k]) => k === a.kind) && !isKid(a)).sort(sorter);
  if (rest.length) infraBody += sub('其他') + rest.map(rowFor).join('');
  h += head('group:infra', NAV_GROUPS.infra) +
    (infraBody || '<div class="hint" style="padding:3px 0 3px 24px">基础设施列表尚未加载</div>');

  h += head('group:system', NAV_GROUPS.system) +
    SYS_PAGES.map(([id, label]) => leaf(id, label, 'group:system', 1)).join('');
  h += head('group:settings', NAV_GROUPS.settings) +
    SET_PAGES.map(([id, label]) => leaf(id, label, 'group:settings', 1)).join('');
  return '<div style="max-height:52vh;overflow:auto;padding-right:4px">' + h + '</div>';
}

/* 组头三态：全勾=checked、部分=indeterminate、全空=不勾。插入 DOM 后调用一次。 */
function syncAuthTreeGroups(m) {
  if (!m) return;
  m.querySelectorAll('[data-ugroup]').forEach(g => {
    const kids = Array.from(m.querySelectorAll(
      '[data-umod][data-ugrp="' + g.dataset.ugroup + '"]'));
    const on = kids.filter(n => n.checked).length;
    g.checked = kids.length > 0 && on === kids.length;
    g.indeterminate = on > 0 && on < kids.length;
  });
}
function toggleGroup(g) {
  navOpen = (navOpen === g) ? '' : g;   // 单开：展开一个自动收起其他
  lsSet('hub.nav.open', navOpen);
  renderNav();
}

/* 手风琴头键盘化（2026-11-05 Task 1，MDN Keyboard-navigable JS widgets 口径）：
   组头已是原生 <button role=button>（Enter/Space 的切换由浏览器原生触发 click
   ⇒ 委托里的 data-group 分支完成展开切换，本函数不重复处理）；这里只补
   **组间移焦**：方向键上下在 .nav-acc-head 之间移动焦点，Home/End 跳首尾。
   手风琴是单列垂直 widget：箭头键移动焦点（不是 Tab 序），tabindex 全部保持
   0（原生 button 默认即 0，不写正值）。监听挂在侧栏静态容器上（#navTree
   内容每 30s 被 renderNav 重写，监听不能挂在动态头上）。 */
function navAccKeydown(e) {
  if (keyTargetIsEditing(e)) return;
  const head = e.target.closest && e.target.closest('.nav-acc-head');
  if (!head) return;
  const heads = Array.from(document.querySelectorAll('.nav-acc-head'));
  let i = heads.indexOf(head);
  if (i < 0) return;
  let n = null;
  if (e.key === 'ArrowDown') n = Math.min(i + 1, heads.length - 1);
  else if (e.key === 'ArrowUp') n = Math.max(i - 1, 0);
  else if (e.key === 'Home') n = 0;
  else if (e.key === 'End') n = heads.length - 1;
  else return;
  e.preventDefault();
  heads[n].focus();
}
/* 点左侧实体 → 右侧加载该实体工作台（复用既有 gotoChat / showDetail，不另起炉灶）
   形态一律交给 defaultModeOf()：它自己会读「上次显式选过的形态」再回落默认。
   这里以前另写了一份 embed > term > chat 优先级 —— 那份就是 09-25 故障的本体：
   Claude Code 是唯一同时有 embed（cloudcli 宿主端口活 ⇒ discovery 注入）与 term 的 Agent，
   于是点行必进那张要独立登录的 iframe，而站内没有任何按钮能切回终端。 */
function openEntity(id) {
  const a = entityById(id);
  if (!a) return;
  const es = a.entries || [];
  const has = t => es.some(e => e.type === t);
  if (has('embed') || has('term') || has('chat')) return gotoChat(id);
  if (has('detail')) return showDetail(id);
  const o = es.find(e => e.type === 'open');
  if (o) return window.open(lanUrl(o.url), '_blank');
  showDetail(id);
}
/* 右侧操作区：实体工作台的面包屑与形态 tab 由 renderModeBar 写；系统页一律不写。
   v0.13.34 用户裁定（2026-09-26）：两个项目页顶部不要标题和分割线。
   v0.13.40 用户裁定（2026-09-27）：「系统菜单里的子菜单点进去，右边内容框顶部的
   标题和分割线都要删除」⇒ 把那条口径从两个项目页**推广到全部系统页**（含总览）。
   理由同源：侧栏项本身就是入口语义，页内再顶一条「遥测」+ opBar 底边线是重复装饰，
   还白占 37px。清空 crumb/opTabs ⇒ syncOpBar 判 void ⇒ 整条 opBar 收起。
   PAGE_LABELS 保留：它仍是页名→中文名的唯一映射（工具提示/后续复用），且
   tests/test_asset_panel.py 钉着 `assets: '资产'` 这一条。 */
function renderPageCrumb(page) {
  if (page === 'chat') return;   // 实体工作台由 renderModeBar 接管，别互相覆盖
  const crumb = $('crumb'), tabs = $('opTabs');
  if (!crumb) return;
  crumb.innerHTML = '';
  if (tabs) tabs.innerHTML = '';
  syncOpBar();
}
/* ── 多选源 → 芯片行（v0.13.40 视觉重排）───────────────────────────
   问题：memFedSrcs（11 项，size=8）/ kbRoutes（5 项）/ instTo（4 项）都是原生
   <select multiple>，摆在 .toolbar 里做多选。原生 listbox 的行高由 size 撑开，
   于是同一行的检索按钮被挤到中间、卡片下边框被顶穿（1440×1000 截图里
   memFedSrcs 的下沿越出卡片），而 11 项里同时只能看到 8 项。
   口径：**原生 select 仍是唯一数据源**——它的 option 清单、selectedOptions
   都不动（测试钉的源清单、JS 的读法全部零改动），只是被 CSS 隐藏，前面插一行
   可换行的芯片复刻勾选语义：点芯片 = 翻转该 option.selected = 派发 change。
   芯片行高度由内容与换行决定，不再需要 size 撑开，也不再顶穿卡片。
   幂等：重复调用会先摘掉旧芯片行（loadSkills 每次重写 instTo 的 option 后要重挂）。 */
function mountPicks(selId) {
  const sel = $(selId);
  if (!sel) return;
  const old = $(selId + 'Picks');
  if (old) old.remove();
  const wrap = document.createElement('div');
  wrap.className = 'picks';
  wrap.id = selId + 'Picks';
  wrap.setAttribute('role', 'group');
  wrap.setAttribute('aria-label', selId + ' 多选');
  Array.from(sel.options).forEach((o, i) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'pick' + (o.selected ? ' on' : '');
    b.dataset.i = String(i);
    b.textContent = o.textContent;
    b.setAttribute('aria-pressed', o.selected ? 'true' : 'false');
    b.addEventListener('click', () => {
      o.selected = !o.selected;            // 芯片只是壳：真值只写回原生 option
      b.classList.toggle('on', o.selected);
      b.setAttribute('aria-pressed', o.selected ? 'true' : 'false');
      sel.dispatchEvent(new Event('change', { bubbles: true }));
    });
    wrap.appendChild(b);
  });
  sel.classList.add('picks-src');
  sel.parentNode.insertBefore(wrap, sel);
}

/* v0.10.1：#opBar 无标题也无 tab 时整条收起，窄屏省 37px，宽屏也不留空带 */
function syncOpBar() {
  const ob = $('opBar'), c = $('crumb'), t = $('opTabs');
  if (!ob) return;
  const empty = !((c && c.textContent.trim()) || (t && t.textContent.trim()));
  ob.classList.toggle('void', empty);
}
/* 模式 tab 点击：embed/term/chat 走既有 switchMode，open/detail 各自直行 */
function navMode(m) {
  if (m === 'detail') { showDetail(chatPick); return; }
  if (m === 'open') {
    const a = entityById(chatPick);
    const e = ((a && a.entries) || []).find(x => x.type === 'open');
    if (e) window.open(lanUrl(e.url), '_blank');
    return;
  }
  switchMode(m);
}

/* ── 侧栏：手风琴导航委托绑定 + 折叠记忆 ───────────── */
/* ── v0.13.7 侧栏抽屉：偏好按视口档位分存 ─────────────────────────────
   事故（2026-09-23）：旧实现用一个**与宽度无关**的全局键 hub.sidebar 存折叠态，
   并在**加载时**就写盘。于是一次宽屏访问就把 "展开(0)" 存成全局偏好；手机再打开时
   stored==='0' ⇒ 不收起 ⇒ CSS @media(max-width:767px) 的 .sidebar:not(.collapsed)
   是 position:fixed / width:236px / z-index:46 的白色覆盖层 —— 390px 屏上盖掉 61%
   视口（实测 overlays: [{id:sidebar,bg:rgb(255,255,255),z:46,pct:61}]），用户看到
   就是「整页被白板糊住」。且 resize 只重画终端，抽屉态永不重算 ⇒ 刷新也不会好。

   三条不变量（本文件里全部可被 tests/test_sidebar_breakpoint.py 打到）：
     1 一档一键，宽屏的偏好永不污染窄屏；
     2 加载不写盘，只有真点过才算偏好（污染路径从根上断掉）；
     3 断点只有一个定义（matchMedia 767px，与 CSS 同值），跨断点必重算。 */
const mqNarrow = HUB_NARROW_MQ;   // 断点唯一真源在 01（不变量 3）
const sidebarPrefKey = () => mqNarrow.matches ? 'hub.sidebar.narrow' : 'hub.sidebar.wide';

/* 纯判定，单列成顶层函数是为了让探针能原样抽出**真代码**跑（手抄即假绿）。
   stored：本档已存偏好；legacy：旧的全局键 hub.sidebar。
   legacy 只在宽屏当一次性迁移用 —— 它几乎必然由宽屏写入；窄屏一律回到默认收起，
   这样存量已被污染的手机（值='0'）首屏即自愈，不需用户清缓存。 */
function sidebarWantCollapsed(narrow, stored, legacy) {
  if (stored !== null) return stored === '1';
  if (!narrow && legacy !== null) return legacy === '1';
  /* 窄档无存档时的默认值 = 收起（48px 图标条）——用户 2026-09-24 裁定。
     本次没改行为：实测（冷 profile + 清 localStorage，390x768）本来就是
     collapsed=true / offsetWidth=48，故只把这行**钉成断言**：
     tests/verify_narrow_default_iconbar.py（附两格灵敏度对照：本档存过 '0' → 必须展开；
     掐 hub.js → collapsed 必须 false，证明闸门能判红、不是 stuck-true 假绿）。
     谁要把这行改成 false，先去看那两格为什么红。 */
  return narrow;
}

function initSidebar() {
  const sb = document.getElementById('sidebar'), btn = document.getElementById('btnSideToggle');
  if (!sb || !btn) return;
  const narrow = () => mqNarrow.matches;
  const apply = (c, persist) => {
    sb.classList.toggle('collapsed', c);
    btn.innerHTML = c ? ico('panel-expand', 'xs') : ico('panel-collapse', 'xs') + '<span class="lbl">收起</span>';
    if (persist !== false) lsSet(sidebarPrefKey(), c ? '1' : '0');
    if (window.syncOverlayMask) syncOverlayMask();   // 遮罩不在这里算，统一走下面那个出口
  };
  /* ③ 遮罩的唯一计算出口（浮层唯一性）：窄屏 且（侧栏抽屉展开 或 任一抽屉浮层在开）
     才存遮罩。以前这里是个与 apply() 平行的写入点，开设置/导航都不过它 —— 所以
     设置抽屉盖住 92% 画面时遮罩还是没开，用户点哪儿都落在抽屉上。 */
  function syncOverlayMask() {
    const m = document.getElementById('sideMask');
    if (!m) return;
    m.classList.toggle('on', mqNarrow.matches &&
      (!sb.classList.contains('collapsed') || (window.overlayAnyOpen ? overlayAnyOpen() : false)));
  }
  // 用命名函数而不是 `window.x = () => {}`：后者 tests/_hub_extract 抽不到，闸门会变成假绿
  window.syncOverlayMask = syncOverlayMask;
  window.collapseSidebar = () => { if (mqNarrow.matches && !sb.classList.contains('collapsed')) apply(true); };
  window.isNarrow = () => mqNarrow.matches;   // 断点单一真源：外面只准问这个，不准再写 767
  // 首屏解析档位偏好：persist=false ⇒ 加载本身不再写盘（老代码正是在这一步把宽屏的"展开"存成全局值）
  const resolve = () => apply(sidebarWantCollapsed(narrow(), lsGet(sidebarPrefKey()),
                                                   lsGet('hub.sidebar')), false);
  resolve();
  // v0.13.76（2026-10-04 用户报「窄屏左侧菜单栏展开不正常」后的**回归修复**）：
  // `<head>` 里的 `narrow-rail` 标记是**第一帧专用**的（它让窄屏首屏就是图标条，
  // 而不是 236px 白板盖住 60~74% 视口）。但我当初**打完就没再摘**，它变成永久标记 ⇒
  // `html.narrow-rail .sidebar:not(.collapsed)` 的**特异性高于** `.sidebar:not(.collapsed)`，
  // 用户点“展开”时 JS 确实移除了 `collapsed`，几何却仍被我的规则按回 52px 图标条
  // ⇒ **抽屉永远打不开**，而遮罩照样亮（用户点哪都点不到 = 整页锁死）。
  // 实测：展开后 `class=sidebar` 但 `width=52px / position:relative`（应为 236px/fixed）。
  //
  // 修法：**JS 一接管就摘标记**，语义回到本意「JS 还没跑（或没跑起来）」。
  // 失败模式也是对的：bundle 挂了 → 标记留下 → 窄屏仍是可读图标条，
  // 而不是一块盖住大半屏的白板。
  document.documentElement.classList.remove('narrow-rail');
  btn.onclick = () => apply(!sb.classList.contains('collapsed'));
  // 跨断点（转屏/窗口拖窄/桌面缩放）重新解析本档偏好；老代码只重画终端，抽屉状态永远停在加载那一刻
  const onBreak = () => resolve();   // apply() 自己会带遮罩，不再加一个平行的掩码同步路径
  if (mqNarrow.addEventListener) mqNarrow.addEventListener('change', onBreak);
  else if (mqNarrow.addListener) mqNarrow.addListener(onBreak);   // Safari < 14
  // 事件委托：静态常驻项 + 手风琴动态项（含系统页）统一走这里
  // 手风琴头键盘化：方向键/Home/End 在组头间移焦（监听挂静态 sb，不随 renderNav 重写丢）
  sb.addEventListener('keydown', navAccKeydown);
  sb.addEventListener('click', e => {
    let el = e.target.closest('button[data-page]');
    if (el) { go(el.dataset.page); if (narrow()) apply(true); return; }
    el = e.target.closest('button[data-sys]');
    if (el) { go(el.dataset.sys); if (narrow()) apply(true); return; }
    el = e.target.closest('.hh-row');                     // 历史条目：续聊，窄屏顺手收抽屉
    if (el) { termResume(el.dataset.agent, el.dataset.sid); if (narrow()) apply(true); return; }
    el = e.target.closest('button[data-entity]');
    if (el) {
      const aid = el.dataset.entity;
      if (TERM_HIST_AGENTS.includes(aid)) {
        if (histOpen === aid) histOpen = '';              // 再点当前行 = 只收起，不离开页面
        else { histOpen = aid; histLoad(aid); }           // 展开新的（自动收起上一个）
        lsSet('hub.hist', histOpen);
        renderNav();
      }
      openEntity(aid);                                    // 进工作台照旧（A：两件事一次点击）
      /* 窄屏：抽屉是**临时浮层**，导航即清（AGENTS.md 4.2②）。
         v0.13.243 前这里是 `if (narrow() && !histOpen) apply(true)` —— 而 histOpen 刚在
         上面被设成 aid，条件恒假 ⇒ **点任何 agent 行都不会收回抽屉**。
         2026-12-02 实测（真 chromium + 生产 :3102，390×844）：点 oh-my-pi(omp) 后
         `termSid`/`ws=1` 已经连上、终端就在工作台里，但抽屉仍 236px 展开在 236/390=60%
         的位置把终端盖住，且无遮罩 ⇒ 用户看到的就是「点了没反应」，F5 后按偏好收起
         才「显示出来」。14 个 TERM_HIST_AGENTS（pi/claude/omp/codex/grok/opencode…）全中。
         历史展开态照旧写盘，重开抽屉就能看到 —— 不能用「行不行先看存量」决定交互分支
         （AGENTS.md 4.1⑤）。 */
      if (narrow()) apply(true);
      return;
    }
    el = e.target.closest('button[data-group]');
    if (el) {
      // 收起态下点组图标 = 先展开侧栏并定位到该组（否则手风琴体被 display:none，点了没反应）
      if (sb.classList.contains('collapsed')) {
        navOpen = el.dataset.group;
        lsSet('hub.nav.open', navOpen);
        apply(false);
        renderNav();
      } else toggleGroup(el.dataset.group);
    }
  });
  const mask = document.getElementById('sideMask');
  // 点遮罩 = 一次关干净（抽屉 + 侧栏）：手机上没 ESC 键，这是唯一逃生路径
  if (mask) mask.addEventListener('click', () => {
    if (window.closeDrawers) closeDrawers();
    apply(true);
    if (window.syncOverlayMask) syncOverlayMask();
  });
  /* 左侧搜索框已删（2026-11-01 用户裁定：改由 ⌘/Ctrl+K 命令面板承担全功能检索），
     输入监听一并摘掉；renderNav 里 `$('navSearch')` 的读取都是空值守卫，保持不动。 */
}

function setBadge(page, n) {
  const el = document.getElementById('badge-' + page);
  if (el) el.textContent = (n > 0 ? String(n) : '');
}
/* 徽章只取现有接口的现成数据，不新增后端 */
async function updateBadges() {
  /* 2026-10-05：页面隐藏时早退（本函数一次 3 个 fetch，60s 一轮）。 */
  if (document.hidden) return;
  /* 2026-10-05：agent 徽章改读全局 AGENTS，不再自己 fetch /api/agents。
   * 理由（实测）：loadAgents 每 30s 拉一次 /api/agents 灌进 AGENTS（01:520），
   * 而本函数每 60s 又拉同一 URL ⇒ 每 30s 两次、每 60s 三次重复请求。
   * 而 /api/agents 是全站最重的只读端点（25 个 agent，每次跑 docker ps + systemctl）。
   * 顺带消掉一个竞态：两条路径可能用**不同快照**渲染出不一致的徽章计数。
   * /mcp/servers 与 /api/jobs 是不同数据（AGENTS 里没有），仍单独请求，
   * 但 2026-11-07 起改走 api() —— 裸 fetch 不带凭据，LAN 下这两个徽章恒 401。 */
  /* 2026-10-08 用户要求删掉「总览」后面的数字 ⇒ setBadge('classroom', …) 随之删除
     （挂载点 #badge-classroom 已从 templates/index.html 摘掉；只删一边会留下永远
     el=null 的死调用）。all 仍被下面的 chat 徽章用着，AGENTS 这条读取保留。 */
  try {
    const all = AGENTS || [];
    setBadge('chat', all.length);
  } catch (e) { /* 静默：徽章是增强，失败不影响主流程 */ }
  try {
    const d = await api('/mcp/servers');
    setBadge('mcp', (d.servers || []).length);
  } catch (e) {}
  try {
    const d = await api('/api/jobs');
    setBadge('jobs', (d.jobs || []).filter(j => j.enabled).length);
  } catch (e) {}
}
initSidebar();
updateBadges();
setInterval(updateBadges, 60000);
$('regMask').addEventListener('click', ev => { if (ev.target === $('regMask')) closeRegister(); });
// T8：chip 键盘可达（Enter/Space 等价点击）
const HOME_CHIPS = $('homeChips');   // 首页快捷问句 chip 键盘可达（原 infraGrid，随座位矩阵一并移除）
if (HOME_CHIPS) HOME_CHIPS.addEventListener('keydown', e => {
  if ((e.key === 'Enter' || e.key === ' ') && e.target.classList && e.target.classList.contains('chip')) {
    e.preventDefault(); e.target.click();
  }
});
// T8：命令面板输入/键盘（v0.13.185：↑↓ 选择 + Enter 走选中项）
$('cmdInput').addEventListener('input', e => renderCmdList(e.target.value.trim()));
$('cmdInput').addEventListener('keydown', e => {
  if (e.key === 'ArrowDown') { e.preventDefault(); cmdMove(1); return; }
  if (e.key === 'ArrowUp') { e.preventDefault(); cmdMove(-1); return; }
  if (e.key === 'Enter') {
    e.preventDefault();
    /* 空查询按 Enter = 关闭，不跳转（原口径保留：⌘K 之后反悔的路径）。
       有查询时走当前高亮项；高亮未建立则退回第一条。 */
    if (!e.target.value.trim()) { closeCmd(); return; }
    cmdSubmit();
  } else if (e.key === 'Escape') closeCmd();
});
/* 快捷键的作用域（2026-11-01 用户报障 + 裁定：
   「Ctrl+K 在本会话页面无法唤起，有时又好像可以，应该全局唤起，任何页面都可以」）

   根因不是键没绑上，而是**它被放在"输入位一律 return"之后**：会话页默认焦点就在
   #chatInput（发完消息焦点不会离开），按 Ctrl+K 什么都不发生；点一下页面空白处焦点
   回到 body，同一个键立刻能用 ⇒ 用户看到的就是"有时行、有时不行"。

   现在按**应用级**快捷键处理：⌘/Ctrl+K 在任何焦点下都生效（聊天输入框、侧栏搜索框、
   详情抽屉里的输入位、终端 xterm）。为此拆成两个监听：

   ① 捕获阶段（第三个参数 true）只接 ⌘/Ctrl+K。
      **必须捕获**：xterm 把 keydown 挂在自己的 helper textarea 上，冒泡阶段拦已经晚了
      —— 键先被送进 pty（\x0b），面板再跟着开，等于"删掉半行 + 弹出面板"。捕获阶段
      preventDefault + stopPropagation 才真把键从 pty 手里拿走。
      代价（已知、已告知用户）：终端里 bash/zsh 的 Ctrl+K（kill-line）、vim 的 Ctrl+K
      （digraph）从此归面板，不再送达 pty。要还给 pty 就在此对 `.xterm` 直接 return ——
      但那正是本次报障的复现条件，别默认改回。
   ② 冒泡阶段保留 Esc 与 `/` 的输入位豁免（原注释保留在下方）：终端里敲 `/`（路径
      分隔符，一天几百次）不能被跳转搜索框；vim 的 Esc 归 pty，不顺手关浮层。

   IME：组字中（isComposing / keyCode 229）一律不抢，否则中文输入法里敲 k 会吃掉组字。 */
function keyTargetIsEditing(e) {
  const t = e && e.target;
  if (!t || !t.closest) return false;
  if (t.closest('.xterm')) return true;
  const tag = t.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || t.isContentEditable === true;
}
document.addEventListener('keydown', e => {
  if (!((e.metaKey || e.ctrlKey) && !e.altKey && (e.key === 'k' || e.key === 'K'))) return;
  if (e.isComposing || e.keyCode === 229) return;      // IME 组字中不抢
  e.preventDefault();
  e.stopPropagation();                                  // 别让 xterm 再把 \x0b 送进 pty
  if ($('cmdMask') && $('cmdMask').classList.contains('on')) closeCmd(); else openCmd();
}, true);                                               // ★捕获阶段，见上方①
document.addEventListener('keydown', e => {
  const editing = keyTargetIsEditing(e);
  if (e.key === 'Escape') {
    /* P1-21 优先级：抽屉 > 命令面板 > 搜索框 > 终端/输入位。
       改前两处真缺口：
       · 只调 closeDetail()，skillDocDrawer 没接 ⇒ 技能正文抽屉键盘关不掉；
       · editing 分支在最前面 return，于是**焦点在抽屉里的输入位时 Esc 整体失效**
         （详情抽屉的云CLI 项目搜索框就在里面），用户只能去点遮罩 —— 手机能点、
         键盘不能，等于"没有关闭"。
       终端里的 Esc 仍原样给 pty（bash/vim 不能被抢），命令面板自己的 keydown
       在 input 上先冒泡认领 closeCmd，这里不重复。 */
    if (e.target && e.target.closest && e.target.closest('.xterm')) return;   // 终端 Esc 归 pty
    if (window.overlayAnyOpen && overlayAnyOpen()) { closeDrawers(); return; }   // 单一出口：关干净所有抽屉
    if ($('cmdMask') && $('cmdMask').classList.contains('on')) { closeCmd(); return; }
    if (editing) return;
    return;
  }
  if (editing) return;
  if (e.key === '/') {          // 搜索框已删：`/` 直接开命令面板（与 ⌘K 同一入口）
    e.preventDefault();
    openCmd();
  }
});
/* 终端页不许把按键丢在地上（2026-09-25 用户报障「Grok 会话窗口空格不能用，一按就出现重复的文字内容」）。
   实测：焦点一旦落到终端外（手机上点过标题/会话芯片、桌面上点过页面任意处），敲进去的字符
   既不进 pty 也没有任何提示 —— 影子实例里把 pty 设成 `-echo -icanon` 交给 cat 逐字对账，
   焦点=BODY 时敲 'c'+空格+'d'，pty 实收 0 份。用户的下一步必然是点一下终端再敲，而 Grok TUI
   在主屏缓冲区里反复重画整屏（首帧无 ?1049h 备用屏）⇒ 同一份文字在 xterm 里出现两遍，
   于是现象被报成"空格一按就重复"。
   规则：终端页可见 + 焦点不在任何输入位（含 xterm 自己的 helper textarea，那条路本来通）
   ⇒ 把键交给终端，并 preventDefault 挡掉浏览器把空格当翻页。

   ★ v0.13.99（用户 2026-10-09 报障「嵌入式终端输入框无法使用上下左右光标键，
     输入框只是不需要鼠标焦点，但键盘的全部原生功能都是需要的」）：
   **把「编辑键」从「单字符」放宽为一张显式映射表。**

   【根因取证，勿凭推断改动】先量了三轮（work/probe-arrow/probe_focus_chain.py，
   真 chromium + CDP，真鼠标/真键盘事件，pty 侧 `stty -echo -icanon` 交给 cat 逐字对账）：
     ① v0.13.83 那行 `textarea.style.pointerEvents='none'`（本仓为解决「输入框与内容
        抢鼠标焦点致滚轮不能向上翻」而钉的）**没有**打断键盘：实测点终端后焦点照样落在
        `.xterm-helper-textarea` 上，方向键 `^[[A/B/C/D` 全到 pty。
        ⇒ **滚轮与键盘是两条独立通路，本次一行滚轮代码都不动。**
        （pointer-events 只管命中测试，不管 JS focus()；xterm 的 `focus()` 是
          `textarea.focus({preventScroll:true})`，两者互不干涉。）
     ② 真正的缺口在**焦点离开终端之后**：实测焦点=BODY 时，方向键与
        Enter/Backspace/Tab/Home/End/PageUp/Delete **全部消失**（pty 收 0 份，
        浏览器也没拿它做别的）—— 因为本函数在 `e.key.length !== 1` 处 return，
        只接力可打印单字符。改前那句「非可打印键一律放行」在本场景下等于
        **「全部键都丢了」**，因为焦点不在终端时 xterm 根本收不到它们。
     ③ 用户那句「之前按→会自动填入」是 TUI 的 ghost-text 功能（走 SS3 `ESC O C`），
        与本条同形：都是「键必须到达 pty」而不是「键被谁拦下」。

   【为什么用显式映射表，而不是放开所有非单字符键】
     放行 = 把语义交还给浏览器，于是方向键变成**滚动页面**（实测焦点在 BODY 时
     doc/viewport scrollTop 均 0 —— 键彻底消失，连滚动都没有），
     F5/Ctrl+W 等还会被浏览器吃掉。终端输入位上这些键的语义**只有一个来源：pty**。
     故逐个映射到标准 VT 序列，交给 `term.input()`（其下游 onData 与真实按键
     同一条路，xterm 侧不做特殊处理）。
     ⚠ 只列**终端行编辑**真正认的键。功能键/媒体键/浏览器保留键一律仍放行 ——
        那是浏览器语义，不发明新行为（P2-11「快捷键不得劫持输入位」原样保留）。
   ⚠ **Escape 刻意不在表内**：它归 pty（bash/vim 极常用），且上面的 Esc 分支
     已明确把终端内的 Esc 让给 pty。这里若补上就与那条分支打架。
   ⚠ Ctrl/Cmd/Alt 组合键整体仍在函数开头 return：那是终端与浏览器各自的语义
     （Ctrl+C=SIGINT、Ctrl+K=kill-line），不在本次范围。 */
const TERM_EDIT_KEYS = {
  /* 方向键：CSI 形态。应用光标键模式（DECCKM）下真实按键会发 SS3（ESC O X），
     而 xterm 只在**自己收到焦点**时才会按模式切换；本函数是「焦点不在」时的
     兜底通路，此时解析态由 pty 侧序列决定，映射成 CSI 是绝大多数 TUI 的兼容形态
     （claude/codex 的 readline 系都两档都收）。 */
  ArrowUp: '\x1b[A', ArrowDown: '\x1b[B', ArrowRight: '\x1b[C', ArrowLeft: '\x1b[D',
  /* 行首/行尾：CSI H / CSI F。Home 也可能是 `ESC[1~`，但 CSI H 是 readline 通用形态。 */
  Home: '\x1b[H', End: '\x1b[F',
  /* 翻页：CSI 5~ / 6~。与方向键不同，PageUp/PageDown 没有 CSI 字母形态。 */
  PageUp: '\x1b[5~', PageDown: '\x1b[6~',
  /* 插入/删除：CSI 2~ / 3~。Delete 尤其重要 —— 焦点不在时它是编辑输入的常用键。 */
  Insert: '\x1b[2~', Delete: '\x1b[3~',
  /* 回车/制表/退格：三个最常用的行编辑键，缺任何一个都会让「打字能进、编辑不能」。 */
  Enter: '\r', Tab: '\t', Backspace: '\x7f',
};
document.addEventListener('keydown', e => {
  if (e.defaultPrevented || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
  if (keyTargetIsEditing(e)) return;
  const pg = $('page-chat'), tp = $('termPane');
  if (!pg || !tp || !pg.classList.contains('on') || !tp.classList.contains('on')) return;
  if (!term || !termWs || termWs.readyState !== 1) return;   // 没接上线就别假装送达（termSend 那条路会自己报警）
  /* 两条投递口径，按 e.key 形状分：单字符原样送；编辑键送映射后的 VT 序列。
     ⚠ 分派前先算 seq —— 下面 preventDefault 之前必须知道「有没有命中」，
     否则会拦掉一个我们并不投递的键（那才是真的劫持）。 */
  const seq = (typeof e.key === 'string' && e.key.length === 1) ? e.key : TERM_EDIT_KEYS[e.key];
  if (seq === undefined) return;          // 表外的键（功能键/媒体键/浏览器保留键）一律放行
  e.preventDefault();
  const opts = { user: true };   // 用户亲手敲的键＝主动意图，走同一条焦点策略（P2-10：只跟"用户主动"）
  if (termFocusWanted(opts)) term.focus();
  term.input(seq);
});

/* 2026-10-08（用户裁定）：底部状态栏删除 ⇒ tick() 与它的 setInterval(tick,1000)
   **整体删除**。tick 的唯一消费者是 #ftTime（页脚时钟），挂载点已摘；
   只删挂载点留写端＝每1000ms 往null 上写一次（P1-18 注释点名的死调用形态）。
   顶部 hTime 早于本批就已移除，故此处一并了结，页面上不再有任何走秒显示。 */
setInterval(loadAgents, 30000);  // T4：8s→30s（左栏手风琴与首页摘要随 loadAgents 一起刷新，无需高频）
pollHealth(); setInterval(pollHealth, 15000);  // T5：健康灯独立于 agent 列表轮询
/* 2026-10-05：回到可见时立刻补一次。loadAgents / pollHealth / updateBadges 都加了
   `if (document.hidden) return` 的隐藏守卫（省后台流量），但守卫只省「隐藏时」的，
   若没有唤醒路径，笔记本合盖再打开就会先看到一份过期快照直到下个周期。
   这里一次补齐三路；`loadActivity` 的唤醒在 12-activity.js 里（各自就近）。 */
document.addEventListener('visibilitychange', () => {
  if (document.hidden) return;
  loadAgents(); updateBadges(); pollHealth();
  /* T-36（2026-12-13）：切回前台立刻补一次页面位（含任务位）—— SSE 在后台标签里
     仍收事件，但 `pollTasksBits` 有 document.hidden 早退（省 DOM 重排），不补这一次
     就会出现「合盖再打开先看到旧快照」。tests/test_polling_hygiene 也按这条判。 */
  pollPageBits();
});
/* 2026-11-12（T6）：页面隐藏时早退 —— 与 loadAgents/pollHealth/updateBadges/loadActivity
   同一纪律（守卫在函数体内，不动 setInterval 周期字面量）。停在 tasks/jobs/chat 页的
   后台标签原先每 6s 仍打 3 个端点，是这条纪律唯一的漏网点。
   ⚠ 周期只有 6s：切回前台最多等一个周期，不另加 visibilitychange 补拉。 */
function pollTasksBits() {
  if (document.hidden) return;
  if (!document.getElementById('page-tasks').classList.contains('on')) return;
  loadRuns(); loadRunCounts();
  /* 2026-11-03 用户报「鼠标焦点被抢 / 点哪儿都跳到详细信息」：
     轮询里 openRun(currentRun) 会顺手 setTaskAcc('run') 把详情卡设为单开 ⇒
     用户正在看协同历史/汇总时每 6s 被切到详情。现在**只有详情卡已展开**才刷数据；
     收起后只留 currentRun，点「查看」或详情卡头即可再展开。 */
  if (currentRun && typeof taskAccKey !== 'undefined' && taskAccKey === 'run') openRun(currentRun);
}

/* T-36（2026-12-13）：tasks 页状态改走 SSE，jobs/chat 仍轮询。
   为什么仍保留轮询分支：EventSource 在反代/休眠网络下会静默失败，断了必须有兜底；
   但兜底**只在流没连上时**启用（taskStreamOk=false），不是两套并行打请求。 */
let taskStream = null, taskStreamOk = false, taskStreamLast = '';

function startTaskStream() {
  if (typeof EventSource === 'undefined') return;
  try { taskStream = new EventSource('/api/tasks/stream'); } catch (e) { return; }
  taskStream.onopen = function () { taskStreamOk = true; };
  taskStream.addEventListener('tasks', function (ev) {
    taskStreamOk = true;
    let d = {};
    try { d = JSON.parse(ev.data || '{}'); } catch (e) { d = {}; }
    /* 服务端只在指纹变化时发事件；这里再比一次是防「重连后收到重复首帧」
       导致刚渲染完又重拉一遍。 */
    if (d.digest && d.digest === taskStreamLast) return;
    taskStreamLast = d.digest || '';
    pollTasksBits();
  });
  /* onerror 不关闭：浏览器会自动重连；期间把轮询兜底打开，避免页面上什么都不动 */
  taskStream.onerror = function () { taskStreamOk = false; };
}

function pollPageBits() {
  if (document.hidden) return;
  if (!taskStreamOk) pollTasksBits();
  if (document.getElementById('page-jobs').classList.contains('on')) loadJobs();
  // 终端面板可见时轮询会话记录：进程退出/超时/TTL 回收都会让死条目自动消失，无需手动点「会话」
  // 只看 termPane 的 on 不够：整块 page-chat 被 display:none 藏起来时它仍是 on，白轮询
  if (document.getElementById('page-chat').classList.contains('on')
      && document.getElementById('termPane').classList.contains('on')) termRefreshList();
  // v0.13.253 资源页自动刷新：复用统一轮询（6s + 隐藏守卫 + visibilitychange 唤醒），
  // 不新增 setInterval（前端 timer 预算 MAX_SETINTERVAL=11 已满）。
  if (typeof resState !== 'undefined' && resState.auto
      && document.getElementById('page-resources').classList.contains('on')) loadResources(true);
}
setInterval(pollPageBits, 6000);
startTaskStream();
loadAgents();
/* v0.13.40：两个多选源的 option 是模板里写死的（memFedSrcs / kbRoutes），boot 期
   一次性挂芯片行即可；instTo 的 option 由 loadSkills 每次重写 ⇒ 在那边重挂。
   hub.js 在 </body> 前加载，此刻 DOM 已就绪。 */
['memFedSrcs', 'kbRoutes'].forEach(mountPicks);
/* v0.13.41：设置抽屉的委托在这里挂（函数定义在 01 分片，调用点必须晚于 04 分片的
   `let term` —— 见 01 里 settingsDelegates 上方的注释：TDZ 闸门判的是调用点顺序）。 */
settingsDelegates();
go(lsGet('hub.page') || 'classroom');  // T9：默认落点 = 上次所在页（chatPick/chatMode 已在声明处恢复）
/* ── 本机项目页（v0.13.30）────────────────────────────────────────
 * 分片头注释（军规：分片源，不是 build 产物；产物在 static/hub.js 由
 * scripts/build_hubjs.sh 按字典序拼接，直接改产物会被 test_hubjs_split 判红）。
 *
 * 数据源：GET /api/localprojects（后端多根 git 扫描 + cloudcli auth.db 合并，
 * 只读不鉴权）。列表三态（busy/数据/失败含重试）；errors 里点名的降级源
 * 用 hint 展示——「查不了」不能糊成「没有」。
 * 新建会话：复用 startAgent 的链路（POST /api/term/sessions），仅多传 cwd；
 * 后端 _cwd_or_none 校验后只进 os.chdir，命令仍出自画像白名单。
 * v0.13.32 行内动作：
 *   收藏（★）——lpStars 集合（localStorage 持久，键 = 项目 path）；收藏行
 *   置顶（多条按原序在前），行首星标高亮，再点取消；
 *   隐藏（👁off 图标）——lpHiddenSet（localStorage 持久）；隐藏行不再出现，
 *   勾选顶部 #lpHidden「显示隐藏」才回列（回列时半透明以示状态）。
 * 状态变量用 var：go()（01 分片，拼接序在前）会经顶层 go(lsGet('hub.page'))
 * 同步走到本分片函数体，let 的 TDZ 静态序风险会被 test_tdz_order 判红——
 * 原 08-runlog 分片同教训（RL_FIRST/RL_CUR，v0.13.47 随运行日志页一并删除）。localStorage 一律走 lsGet/lsSet 守卫
 * （test_ls_guard R1：裸调用判红）。
 * 分档呈现：后端打分 tier=main（自有代码仓）| ref（第三方克隆/知识库/副本/嵌套）。
 *   main 默认平铺；ref 进 <details> 折叠组（搜索时自动展开），点开行内动作照常用
 *   ——分档只管呈现顺序，不删除条目；缺 tier 字段（旧后端）按 main 处理，不丢条目。 */

var LP = [];         // 全量项目（过滤前的缓存）
var lpSel = '';      // 当前选中项目 path（'' = 未选）
var lpSelName = '';
/* lpLoaded 的声明在 01-core-boot.js（**只此一处**）：go() 在 06 顶层同步调用，
   若在此处再写一份 `var lpLoaded = false`，其初始化晚于 go() ⇒ 把懒加载标志
   重置回 false（2026-10-11 报障的掩盖因素）。见 01 的说明与静态闸门。 */

/* v0.13.32 收藏/隐藏状态：localStorage 里的 JSON 数组（path 列表）。
   解析失败（旧值形状漂移）按空集处理，绝不让坏存档打断渲染。 */
function _lpSet(key) {
  try { return new Set(JSON.parse(lsGet(key) || '[]')); } catch (e) { return new Set(); }
}
var lpStars = _lpSet('hub.lp.stars');
var lpHiddenSet = _lpSet('hub.lp.hidden');

/* v0.13.101 删除墓碑：并集同步的**必要配套**，不是可选优化。
   并集（服务端 ∪ 本地）解决了「旧子集抹小服务端」，但它自带一个副作用：
   用户在这台设备点「取消收藏」后，本地集合少了它、服务端还留着 ⇒
   下次同步的并集把它**复活**。不配墓碑就是拿一个 bug 换另一个 bug。
   墓碑记「这台设备明确删过哪些 key」，并集时据此把服务端那份也剔除，
   并让本次 PUT 把删除真正落到服务端。墓碑本身**只在本机localStorage**，
   不上传——它表达的是单机意图，别的设备不需要也不该继承它。
   只存 key（path 字符串），不存任何内容，与 lpStars 同口径。 */
var lpTomb = _lpSet('hub.lp.tomb');

function _lpTombAdd(key) {
  lpTomb.add(key);
  lsSet('hub.lp.tomb', JSON.stringify([...lpTomb]));
}
function _lpTombDrop(key) {
  lpTomb.delete(key);
  lsSet('hub.lp.tomb', JSON.stringify([...lpTomb]));
}
/* 服务端有、本地没有、且没有墓碑 ⇒ 真·新增，收进来并清掉可能残留的墓碑。 */
function _lpAdopt(serverSet, localSet) {
  serverSet.forEach(function (k) {
    if (localSet.has(k)) { lpTomb.delete(k); return; }
    if (lpTomb.has(k)) return;      /* 墓碑：这台设备删过，别复活 */
    localSet.add(k);
  });
  lsSet('hub.lp.tomb', JSON.stringify([...lpTomb]));
}

function _lpSave(key, set) {
  lsSet(key, JSON.stringify([...set]));
}

/* v0.13.36 收藏/隐藏落服务端（跨浏览器/端侧一致）。
   v0.13.101（用户 2026-10-09 报障「重启后又显示没有收藏」）改掉两处，
   根因与红向取证见 work/probe-lp-sync-once.py（A/B/C/D 四段，全 PASS）：

   ★ 缺陷①（用户所见的直接成因）：一次性闸门 + 静默 catch。
     原写法进门即 `lpPrefSynced = true`，GET 失败走**空catch** ⇒ 本页面生命周期内
     **永不再拉**。而 localStorage 按 origin 隔离（AGENTS.md 4.1⑤）⇒ 局域网 IP /
     Tailscale / 手机 WebView 各一套存档；只要那一套是空的（或被清过站点数据），
     一次网络抖动 / 一次重启期间的后端 502，就让它**永远显示零收藏**，
     刷新与页内来回导航都不自愈。
     修法：失败**不置位**（下次进页/重试自然重来），并把原因落到 hint 上——
     静默失败与「真的没有收藏」在屏幕上是同形的，用户分不出就不可能自查。

   ★ 缺陷②：以本地为准 ⇒ 过时子集覆盖服务端。
     原分支注释写「后台静默合并推送（并集）」，**但 lpPushPref 推的是本地全量**，
     是覆盖不是并集。审计时间线实测到多次条数下降（asset_audit projects.lp：
     10-09T06:42:14 stars=17 → 09:57:45 stars=15），即另一台设备的旧子集把
     服务端更大的集合**抹小了**。
     修法：同步时以**服务端为基准**做并集（本地独有补进去），并用
     **删除墓碑**（_lpAdopt + lpTomb）让「取消收藏」不会被并集复活；
     删除意图由 lpToggleStar 自己 PUT 上去。 */
var lpPrefSynced = false;
var lpPrefErrShown = false;
var lpPrefLastErr = '';

/* 同步失败时不置 lpPrefSynced，允许下次重试；错误落 var 供 hint 显示。 */
function lpPrefFail(why) {
  lpPrefLastErr = why || '未知原因';
  lpPrefErrShown = true;
}

function lpCountsText() {
  return (lpStars.size ? ' · 收藏 ' + lpStars.size : '') +
    (lpHiddenSet.size ? ' · 已隐藏 ' + lpHiddenSet.size : '') +
    (lpPrefErrShown ? ' · ⚠ 云端同步失败（' + escapeHtml(lpPrefLastErr) + '，仅本机存档）' : '');
}

async function lpSyncPrefs() {
  if (lpPrefSynced) return;
  try {
    const d = await api('/api/prefs/projects.lp');
    /* 成功后才置位——这是缺陷①的修法：一次失败不许让本页面终身不再拉。 */
    lpPrefSynced = true;
    lpPrefErrShown = false;
    lpPrefLastErr = '';
    if (d && d.value) {
      const serverStars = new Set(d.value.stars || []);
      const serverHidden = new Set(d.value.hidden || []);
      const before = serverStars.size + serverHidden.size;
      /* 缺陷②修法：以服务端为基准做**并集**（原来「本地非空就整份推上去」是覆盖），
         墓碑让本机显式删过的项不被服务端旧值复活。 */
      _lpAdopt(serverStars, lpStars);
      _lpAdopt(serverHidden, lpHiddenSet);
      _lpSave('hub.lp.stars', lpStars);
      _lpSave('hub.lp.hidden', lpHiddenSet);
      lpRenderList();
      /* 合并后与服务端有差异（含墓碑剔除）⇒ 补推，让服务端收敛到同一状态。 */
      if (before !== serverStars.size + serverHidden.size
          || lpStars.size !== serverStars.size || lpHiddenSet.size !== serverHidden.size) {
        lpPushPref();
      }
      const hint = $('lpHint');
      if (hint && LP.length) hint.textContent = LP.length + ' 个项目' + lpCountsText();
    }
  } catch (e) {
    lpPrefFail((e && e.http) ? ('HTTP ' + e.http) : ((e && e.message) || '网络失败'));
    const hint = $('lpHint');
    if (hint && LP.length) hint.textContent = LP.length + ' 个项目' + lpCountsText();
  }
}

async function lpPushPref() {
  try {
    await api('/api/prefs/projects.lp', { method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ stars: [...lpStars], hidden: [...lpHiddenSet] }) });
    lpPrefErrShown = false;
    lpPrefLastErr = '';
  } catch (e) {
    const why = (e && e.http) ? ('HTTP ' + e.http) : ((e && e.message) || '网络失败');
    const first = !lpPrefErrShown;          /* toast 只响一次，hint 每次都更新 */
    lpPrefFail(why);
    if (first) toast('收藏/隐藏已存本机，云端同步失败（' + why + '）', 'err');
    const hint = $('lpHint');
    if (hint && LP.length) hint.textContent = LP.length + ' 个项目' + lpCountsText();
  }
}

function lpTime(la) {
  if (!la) return '';
  return String(la).slice(5, 16).replace('T', ' ');
}

/* 行内动作图标：act-btn（既有 CSS）。stopPropagation 防触发行选中。 */
function lpRowHtml(p, i) {
  const on = p.path === lpSel ? ' on' : '';
  const starred = lpStars.has(p.path);
  const hidden = lpHiddenSet.has(p.path);
  const src = (p.git ? '<span class="tag agent">git</span>' : '') +
              (p.cloudcli ? '<span class="tag">cc</span>' : '');
  const acts = '<span class="nav-acts" style="display:inline-flex;gap:2px;align-self:center">' +
    '<span class="act-btn" style="' + (starred ? 'color:var(--warn,#d90)' : '') + '"' +
    ' data-lp-star="' + i + '"' +
    ' title="' + (starred ? '取消收藏' : '收藏——置顶排序') + '">' + ico('star') + '</span>' +
    '<span class="act-btn" data-lp-hide="' + i + '"' +
    ' title="' + (hidden ? '取消隐藏' : '隐藏——不再显示（可勾选顶部「显示隐藏」找回）') + '">' +
    ico('eye') + '</span></span>';
  return '<div class="mem-item' + on + (hidden ? ' lp-hidden-row' : '') + '" data-i="' + i +
    '" style="gap:6px;cursor:pointer' + (hidden ? ';opacity:.45' : '') + '"' +
    ' data-lp-row="' + i + '"' +
    ' title="' + escapeHtml(p.path) + '">' +
    '<p style="min-width:0">' + (starred ? '<span style="color:var(--warn,#d90)">★ </span>' : '') +
    '<b>' + escapeHtml(p.name) + '</b>' + src +
    (p.sessions ? ' <span class="hint">' + p.sessions + ' 会话</span>' : '') +
    (p.last_activity ? ' <span class="hint">' + escapeHtml(lpTime(p.last_activity)) + '</span>' : '') +
    '<br><span class="hint" style="font-family:var(--font-mono);font-size:var(--fs-xs)">' +
    escapeHtml(String(p.path).slice(0, 72)) + '</span></p>' + acts + '</div>';
}

function lpToggleStar(i) {
  const p = LP[i];
  if (!p) return;
  if (lpStars.has(p.path)) {
    lpStars.delete(p.path);
    _lpTombAdd(p.path);       /* v0.13.101：取消收藏记墓碑，否则同步的并集会把它复活 */
  } else {
    lpStars.add(p.path);
    _lpTombDrop(p.path);      /* 重新收藏 ⇒ 撤墓碑，否则它永远进不来 */
  }
  _lpSave('hub.lp.stars', lpStars);
  lpRenderList();
  lpPushPref();
}

function lpToggleHide(i) {
  const p = LP[i];
  if (!p) return;
  if (lpHiddenSet.has(p.path)) {
    lpHiddenSet.delete(p.path);
    _lpTombAdd(p.path);
  } else {
    lpHiddenSet.add(p.path);
    _lpTombDrop(p.path);
    if (lpSel === p.path) { lpSel = ''; lpSelName = ''; }   // 隐藏选中项即解除选中
  }
  _lpSave('hub.lp.hidden', lpHiddenSet);
  lpRenderList();
  lpPushPref();
  const hint = $('lpHint');
  if (hint && lpHiddenSet.size) hint.textContent += '（已隐藏 ' + lpHiddenSet.size + ' 项）';
}

function lpSelect(i) {
  const p = LP[i];
  if (!p) return;
  lpSel = p.path;
  lpSelName = p.name;
  const nameEl = $('lpSelName');
  if (nameEl) { nameEl.textContent = p.name; nameEl.title = p.path; }
  const btn = $('lpStartBtn');
  if (btn) btn.disabled = false;
  lpRenderList();   // 重画选中态（.on）
}

/* Task8 搜索防抖 300ms（过滤词只存 JS 变量，不进 localStorage） */
var lpQTimer = null;
function lpQDebounced() {
  if (lpQTimer) clearTimeout(lpQTimer);
  lpQTimer = setTimeout(lpRenderList, 300);
}
function lpRenderList() {
  const box = $('lpList');
  if (!box) return;
  const q = ($('lpQ') ? $('lpQ').value.trim() : '').toLowerCase();
  const showHidden = !!($('lpHidden') && $('lpHidden').checked);
  /* 顺序：收藏置顶（保持原相对序）→ 未收藏；隐藏行仅在勾选「显示隐藏」时出现。 */
  const visible = LP.filter(p => !lpHiddenSet.has(p.path) || showHidden);
  const ordered = visible.filter(p => lpStars.has(p.path))
    .concat(visible.filter(p => !lpStars.has(p.path)));
  /* 2026-10-05：原 `LP.indexOf(p)` 在 map 里对每个项目做一次线性查找 ⇒ O(n²)。
   * 改一次性建 **path→下标** 的 Map。用 path 而不是对象引用作键：LP 来自后端
   * JSON 数组（`d.projects`），同一次渲染内对象引用稳定，但 path 才是项目的
   * 唯一标识（lpStars / lpHiddenSet 也都以 path 为键，口径一致）。
   * 若真出现重复 path，Map 保留**最后**一个下标，而 indexOf 给**第一个** ——
   * 这类重复本就不该存在（后端按目录枚举），且只影响列表里那一行的序号显示。 */
  const order = new Map(LP.map((p, i) => [p.path, i]));
  const idx = ordered.map(p => [p, order.get(p.path)])
    .filter(([p]) => !q || fuzzyMatch([[p.name, 3], [p.path, 1]], q) > 0);
  /* 分档分组：main 平铺、ref 折叠。收藏置顶仍在其组内先行（ordered 已排好序）。 */
  const mainRows = idx.filter(([p]) => p.tier !== 'ref');
  const refRows = idx.filter(([p]) => p.tier === 'ref');
  const rows = (list) => list.map(([p, i]) => lpRowHtml(p, i)).join('');
  let html = '';
  if (mainRows.length || !refRows.length) {
    html += rows(mainRows) ||
      (q ? '<div class="hint" style="padding:10px">无匹配的日常项目</div>' : '');
  }
  if (refRows.length) {
    html += '<details' + (q ? ' open' : '') + ' style="margin-top:8px">' +
      '<summary class="hint" style="cursor:pointer;padding:6px 10px">参考 / 归档（' +
      refRows.length + '）——第三方克隆 · 知识库 · 脚本集 · 旧副本，点开仍可用</summary>' +
      rows(refRows) + '</details>';
  }
  box.innerHTML = html || '<div class="hint" style="padding:10px">' +
    (q ? '无匹配项目 <button class="btn ghost sm" onclick="lpClearFilter()">清除筛选</button>' : '无项目') + '</div>';
}

function lpClearFilter() {
  var q = $('lpQ');
  if (q) { q.value = ''; q.focus(); }
  lpRenderList();
}
function lpRenderAgents() {
  const sel = $('lpAgent');
  if (!sel) return;
  const cur = sel.value;
  /* NO_TERM 的实体（dsh）虽有 term entry，但那条命令起的是 Web 服务器不是会话 ——
     在这里被选中就会在后台多起一个实例（判例 252 §四.2 / 253），故排除。 */
  const items = AGENTS.filter(a => a.kind === 'agent' && !NO_TERM.has(a.id)
    && (a.entries || []).some(e => e.type === 'term'));
  /* v0.13.103：AGENTS 异步来（loadAgents），本函数在 loadLocalProjects 数据一到
     就同步跑 —— 清单未到时**早退保占位**，不把 innerHTML 清成 0 个 option
     （清空会让 select 塌成 46px 空白，且此后无人重画：2026-10-11 报障）。
     真实清单由 01 分片 loadAgents 的补画钩子补上。 */
  if (!items.length) return;
  sel.innerHTML = items.map(a =>
    '<option value="' + escapeHtml(a.id) + '">' + escapeHtml(a.name) + '</option>').join('');
  if (cur && items.some(a => a.id === cur)) sel.value = cur;   // 轮询重绘不覆盖用户选择
  else if (!cur && items.length) sel.value = items[0].id;
}

async function loadLocalProjects(force) {
  const box = $('lpList');
  const hint = $('lpHint');
  if (!box) return;
  if (force) LP = [];
  if (!LP.length) box.innerHTML = '<div class="hint" style="padding:10px">扫描本机项目中…</div>';
  if (hint) hint.textContent = '加载中…';
  try {
    const d = await api('/api/localprojects');
    LP = d.projects || [];
    lpRenderList();
    lpRenderAgents();
    if (hint) hint.textContent = (d.tiers && d.tiers.main != null
      ? '日常 ' + d.tiers.main + ' · 参考 ' + d.tiers.ref + ' · 共 ' : '') +
      (d.count || 0) + ' 个项目' + lpCountsText();
    lpSyncPrefs();
    const meta = $('lpMeta');
    if (meta) meta.textContent = (d.roots || []).join(' · ') +
      ((d.errors || []).length ? ' ｜ 降级源：' + d.errors.join('；') : '') +
      (d.took_ms != null ? ' ｜ ' + d.took_ms + 'ms' : '');
  } catch (e) {
    if (hint) hint.textContent = '加载失败';
    box.innerHTML = '<div class="hint" style="padding:10px">加载失败：' + escapeHtml(e.message || '') +
      ' <button class="btn sm" onclick="loadLocalProjects(true)">重试</button></div>';
  }
}

/* 核心：选中项目 + agent → 拉起 pty 会话 → 跳该 agent 终端工作台。
   逐字仿 startAgent（05 分片），仅多传 cwd。 */
async function lpStart() {
  const agent = $('lpAgent') ? $('lpAgent').value : '';
  if (!lpSel || !agent) { toast('先选项目与 Agent', 'err'); return; }
  try {
    const d = await api('/api/term/sessions', { method: 'POST',
      headers: termHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ agent_id: agent, cwd: lpSel }) });
    toast('已在 ' + lpSelName + ' 拉起 ' + agent + ' 终端会话', 'ok');
    gotoChat(agent, 'term');
    setTimeout(() => termConnect(d.session.id, agent, { user: true }), 100);
  } catch (e) { toast('新建会话失败：' + e.message, 'err'); }
}

/* ── P1-17（2026-09-30）：行内动作按钮改事件委托，撤掉 inline onclick ──────────
   为什么必须改：inline `onclick` 旁路事件委托（浮层唯一性红线第 2 条配套条款）。
   行内按钮一旦自己 onclick，整段「点完收场」逻辑就被跳过 —— 抽屉/浮层开着的
   情况下点收藏或隐藏，浮层留在原地，第二个浮层会把正文和第一个一起压住。
   委托是**唯一出口**：所有分支都从这里过，stopPropagation 也在这一处统一做，
   不依赖每个渲染点记得写。 */
(function () {
  var box = document.getElementById('lpList');
  if (!box) return;
  box.addEventListener('click', function (ev) {
    var t = ev.target;
    while (t && t !== box) {
      var ds = t.dataset || {};
      if (ds.lpStar != null) { ev.stopPropagation(); lpToggleStar(Number(ds.lpStar)); return; }
      if (ds.lpHide != null) { ev.stopPropagation(); lpToggleHide(Number(ds.lpHide)); return; }
      if (ds.lpRow != null)  { lpSelect(Number(ds.lpRow)); return; }
      t = t.parentNode;
    }
  });
})();

/* ── GitHub 项目页（v0.13.31）────────────────────────────────────────
 * 分片头注释（军规：分片源，不是 build 产物；产物在 static/hub.js 由
 * scripts/build_hubjs.sh 按字典序拼接，直接改产物会被 test_hubjs_split 判红）。
 *
 * 数据源：GET /api/github/repos（远端清单 + strict remote 本地匹配，
 * 只读不鉴权；token/token 失效由后端信封 errors 点名——「查不了」≠「没有」）。
 * v0.13.33 缓存裁定（用户：「拉取一次后就在本地缓存，每次拉取就是浪费资源；
 * 只有选中后进入编辑状态之前再次拉取同步；总目录是手动刷新」）：
 *   · 列表：服务端内存缓存**拉一次永久有效**（重启自然清空）；进页/过滤/翻看
 *     永不重拉；「刷新」按钮（force=1）是唯一整表重拉入口；
 *   · 选中（ghSelect）→ ghSyncCheck 打一次 /api/github/sync 单仓核对
 *     （1 次 git ls-remote 比对 HEAD），结果只作 #ghMeta 提示，不打断。
 * fork 默认隐藏（34 个 fork 多为别人的仓库），#ghForks 勾选即显。
 * 新建会话（ghStart）两段式：
 *   ① local.found → 与本机项目页同路：POST /api/term/sessions {agent_id, cwd}；
 *   ② 本地无 → POST /api/github/clone {repo}（按钮禁用 + 克隆中 toast）
 *      → 拿 d.path 作 cwd → 走同一条会话链 → gotoChat('term') + termConnect。
 * v0.13.32 行内动作（同 09 分片）：
 *   收藏（★）——ghStars（localStorage，键 = full_name）置顶 + 行首高亮；
 *   隐藏——ghHiddenSet（localStorage）；勾选 #ghHidden「显示隐藏」才回列（半透明）。
 * 状态变量用 var：go()（01 分片，拼接序在前）会经顶层 go(lsGet('hub.page'))
 * 同步走到本分片函数体，let 的 TDZ 静态序风险会被 test_tdz_order 判红——
 * 08/09 分片同教训。localStorage 一律走 lsGet/lsSet 守卫（test_ls_guard R1）。 */

var GH = [];          // 全量远端仓库（过滤前缓存；扁平，跨源）
var GH_GROUPS = [];   // v0.13.197：按仓库源分组（自建 / fork / star）
var ghSel = null;     // 当前选中索引（null = 未选）
var ghSelName = '';
/* ghLoaded 的声明在 01-core-boot.js（**只此一处**）：理由同 09 分片的 lpLoaded ——
   在此处再写一份 `var ghLoaded = false` 会把 06 顶层 go() 置上的懒加载标志重置回 false。 */

/* v0.13.32 收藏/隐藏状态（同 09 的 _lpSet 形态；解析失败按空集，不打断渲染）。 */
function _ghSet(key) {
  try { return new Set(JSON.parse(lsGet(key) || '[]')); } catch (e) { return new Set(); }
}
var ghStars = _ghSet('hub.gh.stars');
var ghHiddenSet = _ghSet('hub.gh.hidden');

/* v0.13.101 删除墓碑（与 09 的 lpTomb 同型同理由）：并集同步的配套，
   防止「取消收藏」在下次同步时被服务端旧值复活。同 09：墓碑只在本机、不上传。 */
var ghTomb = _ghSet('hub.gh.tomb');

function _ghTombAdd(key) {
  ghTomb.add(key);
  lsSet('hub.gh.tomb', JSON.stringify([...ghTomb]));
}
function _ghTombDrop(key) {
  ghTomb.delete(key);
  lsSet('hub.gh.tomb', JSON.stringify([...ghTomb]));
}
function _ghAdopt(serverSet, localSet) {
  serverSet.forEach(function (k) {
    if (localSet.has(k)) { ghTomb.delete(k); return; }
    if (ghTomb.has(k)) return;
    localSet.add(k);
  });
  lsSet('hub.gh.tomb', JSON.stringify([...ghTomb]));
}

function _ghSave(key, set) {
  lsSet(key, JSON.stringify([...set]));
}

/* v0.13.36 收藏/隐藏落服务端（同 09 分片 lpSyncPrefs/lpPushPref 的 gh 对称版）。
   v0.13.101 同步修掉与09 完全同型的两处缺陷（用户 2026-10-09 报障
   「重启后又显示没有收藏」，红向取证 work/probe-lp-sync-once.py）：
     ① 一次性闸门 + 静默 catch ⇒ 一次失败后本页面终身不再拉（成功后才置位）；
     ② 「本地非空就整份推上去」是以过时子集**覆盖**服务端（同型代码必须同型修，
        两页各自一套同步逻辑正是同型缺陷容易漏改的地方）。 */
var ghPrefSynced = false;
var ghPrefErrShown = false;
var ghPrefLastErr = '';

function ghPrefFail(why) {
  ghPrefLastErr = why || '未知原因';
  ghPrefErrShown = true;
}

function ghCountsText() {
  return (ghStars.size ? ' · 收藏 ' + ghStars.size : '') +
    (ghHiddenSet.size ? ' · 已隐藏 ' + ghHiddenSet.size : '') +
    (ghPrefErrShown ? ' · ⚠ 云端同步失败（' + escapeHtml(ghPrefLastErr) + '，仅本机存档）' : '');
}

async function ghSyncPrefs() {
  if (ghPrefSynced) return;
  try {
    const d = await api('/api/prefs/projects.gh');
    ghPrefSynced = true;              /* 成功后才置位（缺陷①修法） */
    ghPrefErrShown = false;
    ghPrefLastErr = '';
    if (d && d.value) {
      const serverStars = new Set(d.value.stars || []);
      const serverHidden = new Set(d.value.hidden || []);
      const before = serverStars.size + serverHidden.size;
      /* 以服务端为基准做并集（缺陷②修法），墓碑剔除本机显式删过的项。 */
      _ghAdopt(serverStars, ghStars);
      _ghAdopt(serverHidden, ghHiddenSet);
      _ghSave('hub.gh.stars', ghStars);
      _ghSave('hub.gh.hidden', ghHiddenSet);
      ghRenderList();
      if (before !== serverStars.size + serverHidden.size
          || ghStars.size !== serverStars.size || ghHiddenSet.size !== serverHidden.size) {
        ghPushPref();
      }
      const hint = $('ghHint');
      if (hint && GH.length) hint.textContent = GH.length + ' 个仓库' + ghCountsText();
    }
  } catch (e) {
    ghPrefFail((e && e.http) ? ('HTTP ' + e.http) : ((e && e.message) || '网络失败'));
    const hint = $('ghHint');
    if (hint && GH.length) hint.textContent = GH.length + ' 个仓库' + ghCountsText();
  }
}

async function ghPushPref() {
  try {
    await api('/api/prefs/projects.gh', { method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ stars: [...ghStars], hidden: [...ghHiddenSet] }) });
    ghPrefErrShown = false;
    ghPrefLastErr = '';
  } catch (e) {
    const why = (e && e.http) ? ('HTTP ' + e.http) : ((e && e.message) || '网络失败');
    const first = !ghPrefErrShown;
    ghPrefFail(why);
    if (first) toast('收藏/隐藏已存本机，云端同步失败（' + why + '）', 'err');
    const hint = $('ghHint');
    if (hint && GH.length) hint.textContent = GH.length + ' 个仓库' + ghCountsText();
  }
}

function ghTime(iso) {
  if (!iso) return '';
  return String(iso).slice(0, 10);
}

function ghRowHtml(r, i) {
  const on = i === ghSel ? ' on' : '';
  const starred = ghStars.has(r.full_name);
  const hidden = ghHiddenSet.has(r.full_name);
  const tags = (r.fork ? '<span class="tag">fork</span>' : '') +
               (r.language ? '<span class="tag agent">' + escapeHtml(r.language) + '</span>' : '') +
               (r.archived ? '<span class="tag">archived</span>' : '');
  const local = (r.local && r.local.found)
    ? '<span class="tag" style="align-self:center">本地已有</span>'
    : '<span class="hint" style="align-self:center">本地无</span>';
  const path = (r.local && r.local.path)
    ? '<br><span class="hint" style="font-family:var(--font-mono);font-size:var(--fs-xs)">' +
      escapeHtml(String(r.local.path).slice(0, 72)) + '</span>' : '';
  const acts = '<span class="nav-acts" style="display:inline-flex;gap:2px;align-self:center">' +
    '<span class="act-btn" style="' + (starred ? 'color:var(--warn,#d90)' : '') + '"' +
    ' data-gh-star="' + i + '"' +
    ' title="' + (starred ? '取消收藏' : '收藏——置顶排序') + '">' + ico('star') + '</span>' +
    '<span class="act-btn" data-gh-hide="' + i + '"' +
    ' title="' + (hidden ? '取消隐藏' : '隐藏——不再显示（可勾选顶部「显示隐藏」找回）') + '">' +
    ico('eye') + '</span></span>';
  return '<div class="mem-item' + on + '" data-i="' + i +
    '" style="gap:6px;cursor:pointer' + (hidden ? ';opacity:.45' : '') + '"' +
    ' data-gh-row="' + i + '"' +
    ' title="' + escapeHtml(r.full_name || '') + '">' +
    '<p style="min-width:0">' + (starred ? '<span style="color:var(--warn,#d90)">★ </span>' : '') +
    '<b>' + escapeHtml(r.name || '') + '</b>' + tags +
    (r.pushed_at ? ' <span class="hint">' + ghTime(r.pushed_at) + '</span>' : '') + path + '</p>' +
    local + acts + '</div>';
}

function ghToggleStar(i) {
  const r = GH[i];
  if (!r) return;
  const fn = r.full_name;
  if (ghStars.has(fn)) { ghStars.delete(fn); _ghTombAdd(fn); }
  else { ghStars.add(fn); _ghTombDrop(fn); }
  _ghSave('hub.gh.stars', ghStars);
  ghRenderList();
  ghPushPref();
}

function ghToggleHide(i) {
  const r = GH[i];
  if (!r) return;
  const fn = r.full_name;
  if (ghHiddenSet.has(fn)) { ghHiddenSet.delete(fn); _ghTombAdd(fn); }
  else {
    ghHiddenSet.add(fn);
    _ghTombDrop(fn);
    if (ghSel === i) { ghSel = null; ghSelName = ''; }   // 隐藏选中项即解除选中
  }
  _ghSave('hub.gh.hidden', ghHiddenSet);
  ghRenderList();
  ghPushPref();
  const hint = $('ghHint');
  if (hint && ghHiddenSet.size) hint.textContent += '（已隐藏 ' + ghHiddenSet.size + ' 项）';
}

function ghSelect(i) {
  const r = GH[i];
  if (!r) return;
  ghSel = i;
  ghSelName = r.full_name || r.name || '';
  const nameEl = $('ghSelName');
  if (nameEl) { nameEl.textContent = ghSelName; nameEl.title = ghSelName; }
  const btn = $('ghStartBtn');
  if (btn) {
    btn.disabled = false;
    btn.lastChild.textContent = (r.local && r.local.found) ? '新建会话' : '克隆并开会话';
  }
  ghRenderList();   // 重画选中态（.on）
  ghSyncCheck(r);   // v0.13.33：选中即核对（用户裁定「进入编辑状态之前才同步」）
}

/* v0.13.33 单仓核对：选中仓库时打一次 /api/github/sync（1 次 git ls-remote，
   绝不整表重拉）。结果只影响 #ghMeta 的一行提示（behind 时提示 git pull），
   不打断、不弹窗——列表本身永远吃缓存。 */
var ghSyncBusy = false;
async function ghSyncCheck(r) {
  if (ghSyncBusy || !r || !r.full_name) return;
  ghSyncBusy = true;
  const meta = $('ghMeta');
  const orig = meta ? meta.textContent : '';
  try {
    const d = await api('/api/github/sync?repo=' + encodeURIComponent(r.full_name) +
      '&source=' + encodeURIComponent(r.source_id || ''));
    if (meta && d && d.note) {
      const mark = d.state === 'synced' ? '✓ ' : (d.state === 'behind' ? '⚠ ' : '');
      meta.textContent = mark + d.note + (orig ? ' ｜ ' + orig : '');
    }
  } catch (e) { /* 核对失败静默：提示不是关键路径 */ }
  ghSyncBusy = false;
}

function ghFilter() {
  /* 纯函数（可被探针抽出真代码跑）：fork 默认隐藏，勾选即显；
     隐藏行仅在 #ghHidden 勾选时回列。 */
  const showForks = !!($('ghForks') && $('ghForks').checked);
  const showHidden = !!($('ghHidden') && $('ghHidden').checked);
  return GH.map((r, i) => [r, i]).filter(([r]) =>
    (!r.fork || showForks) && (!ghHiddenSet.has(r.full_name) || showHidden));
}

/* Task8 搜索防抖 300ms（过滤词只存 JS 变量，不进 localStorage） */
var ghQTimer = null;
function ghQDebounced() {
  if (ghQTimer) clearTimeout(ghQTimer);
  ghQTimer = setTimeout(ghRenderList, 300);
}
/* v0.13.198：项目页按仓库源分页 —— tab 名＝归属账号（如 gztxt），一次只看一个源。
   只用内存状态（不改交互分支的持久偏好）。 */
var ghGroupTab = '';

function ghGroupTabName(g) {
  return (g && (g.owner || g.label || g.git_host)) || '默认';
}

function ghRenderList() {
  const box = $('ghList');
  if (!box) return;
  const q = ($('ghQ') ? $('ghQ').value.trim() : '').toLowerCase();
  const pairs = ghFilter().filter(([r]) =>
    !q || fuzzyMatch([[r.name, 3], [r.full_name, 1]], q) > 0);
  /* 收藏置顶：每组每一段各自分流（保持原相对序）——ghStars.has + concat 是
     v0.13.32 的行为契约，L0 用固定窗口盯这两个符号，别挪走。 */
  const ord = (rows) => rows.filter(r => ghStars.has(r.full_name))
    .concat(rows.filter(r => !ghStars.has(r.full_name)));
  const sec = (title, rows) => rows.length ? (
    '<div class="gh-sec-hd" style="padding:6px 10px 2px;font-size:var(--fs-xs);' +
    'color:var(--fg-dim);letter-spacing:.04em">' + title + ' · ' + rows.length + '</div>' +
    ord(rows).map(r => ghRowHtml(r, r.idx)).join('')) : '';
  const groups = GH_GROUPS.length ? GH_GROUPS
    : [{ id: '', label: '默认', git_host: '', owner: '', ok: true, repos: GH,
         counts: {}, errors: [] }];
  if (!ghGroupTab && groups.length) ghGroupTab = groups[0].id || '';
  if (ghGroupTab && !groups.some(g => (g.id || '') === ghGroupTab)) {
    ghGroupTab = groups[0].id || '';
  }
  const tabs = '<div class="tabstrip" role="tablist">' + groups.map(g => {
    const c = g.counts || {};
    const bad = (g.errors || []).length ? ' ⚠' : '';
    return '<button type="button" class="tab" role="tab" data-gh-tab="' +
      escapeHtml(g.id || '') + '" aria-selected="' +
      ((g.id || '') === ghGroupTab ? 'true' : 'false') + '">' +
      escapeHtml(ghGroupTabName(g)) +
      '<span class="n">' + (c.total || 0) + bad + '</span></button>';
  }).join('') + '</div>';
  const g = groups.filter(x => (x.id || '') === ghGroupTab)[0] || groups[0];
  const rows = pairs.filter(([r]) => !g.id || r.source_id === g.id).map(([r]) => r);
  const c = g.counts || {};
  const empty = rows.length ? '' : ('<div class="hint" style="padding:10px">' +
    (q ? '无匹配仓库 <button class="btn ghost sm" onclick="ghClearFilter()">清除筛选</button>'
       : '这个源没有仓库') + '</div>');
  let html = tabs + '<div class="gh-grp">' +
    '<div class="gh-grp-hd" style="display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;' +
    'padding:7px 10px 3px">' +
    '<b>' + escapeHtml(g.label || g.owner || g.git_host || '默认') + '</b>' +
    '<span class="hint">' + escapeHtml(g.git_host || '') +
    (g.owner ? ' · ' + escapeHtml(g.owner) : ' · 当前 key 可见全部') +
    ' · 自建 ' + (c.own || 0) + ' · fork ' + (c.fork || 0) + ' · star ' + (c.star || 0) +
    (g.cached ? ' · 缓存' : '') + '</span>' +
    ((g.errors || []).length ? '<span class="hint" style="color:var(--danger,#c33)">⚠ ' +
      escapeHtml(g.errors.join('；')) + '</span>' : '') + '</div>' +
    sec('自建', rows.filter(r => r.bucket === 'own' || !r.bucket)) +
    sec('fork', rows.filter(r => r.bucket === 'fork')) +
    sec('star', rows.filter(r => r.bucket === 'star')) + empty + '</div>';
  box.innerHTML = html;
  const hint = $('ghHint');
  if (hint) hint.textContent = '显示 ' + pairs.length + ' / ' + GH.length + ' 个仓库 · ' +
    groups.length + ' 个源' + ghCountsText();
}

function ghClearFilter() {
  var q = $('ghQ');
  if (q) { q.value = ''; q.focus(); }
  ghRenderList();
}
function ghRenderAgents() {
  const sel = $('ghAgent');
  if (!sel) return;
  const cur = sel.value;
  /* 同 09 分片：NO_TERM 实体排除（它的 term entry 起的是 Web 服务器，不是会话）。 */
  const items = AGENTS.filter(a => a.kind === 'agent' && !NO_TERM.has(a.id)
    && (a.entries || []).some(e => e.type === 'term'));
  /* v0.13.103：同 09 分片lpRenderAgents——AGENTS 未到时早退保占位，不清空 option。 */
  if (!items.length) return;
  sel.innerHTML = items.map(a =>
    '<option value="' + escapeHtml(a.id) + '">' + escapeHtml(a.name) + '</option>').join('');
  if (cur && items.some(a => a.id === cur)) sel.value = cur;   // 轮询重绘不覆盖用户选择
  else if (!cur && items.length) sel.value = items[0].id;
}

async function loadGithubRepos(force) {
  const box = $('ghList');
  const hint = $('ghHint');
  if (!box) return;
  if (force) GH = [];
  if (!GH.length) box.innerHTML = '<div class="hint" style="padding:10px">拉取 GitHub 仓库清单…</div>';
  if (hint) hint.textContent = '加载中…';
  try {
    const d = await api('/api/github/repos' + (force ? '?force=1' : ''));
    GH = d.repos || [];
    GH.forEach((r, i) => { if (r.idx == null) r.idx = i; });
    GH_GROUPS = (d.groups && d.groups.length) ? d.groups : [];
    ghSel = null;                     // 重拉后旧选中索引失效
    ghRenderList();
    ghRenderAgents();
    if (hint) hint.textContent = (d.token === false ? 'token 不可用 · ' : '') +
      (d.count || 0) + ' 个仓库 · ' + (GH_GROUPS.length || 1) + ' 个源 · 本地已有 ' +
      (d.local_total || 0) + ' 个' + ghCountsText();
    ghSyncPrefs();
    const meta = $('ghMeta');
    /* v0.13.33 用户裁定「拉取一次后本地缓存，每次拉取就是浪费资源」：
       服务端内存缓存永久有效（重启才清），只有「刷新」按钮（force=1）强拉。
       此处如实显示缓存年龄，不催促重新拉取。 */
    if (meta) meta.textContent =
      (d.cached ? '缓存（' + (ageText(d.age_s)) + '前拉取，点「刷新」强制更新）' : '首次拉取') +
      ((d.errors || []).length ? ' ｜ ' + d.errors.join('；') : '') +
      (d.took_ms != null ? ' ｜ ' + d.took_ms + 'ms' : '');
  } catch (e) {
    if (hint) hint.textContent = '加载失败';
    box.innerHTML = '<div class="hint" style="padding:10px">加载失败：' + escapeHtml(e.message || '') +
      ' <button class="btn sm" onclick="loadGithubRepos(true)">重试</button></div>';
  }
}

function ageText(sec) {
  const s = Number(sec) || 0;
  if (s < 90) return s + 's ';
  if (s < 5400) return Math.round(s / 60) + ' 分钟 ';
  return Math.round(s / 3600) + ' 小时 ';
}

/* 核心：选中仓库 + agent → 拉起 pty 会话 → 跳该 agent 终端工作台。
   本地已有：lpStart 同路；本地无：先 POST /api/github/clone（即时同步），
   拿返回 path 作 cwd 再开会话。 */
async function ghStart() {
  const agent = $('ghAgent') ? $('ghAgent').value : '';
  const r = GH[ghSel];
  if (ghSel == null || !r || !agent) { toast('先选仓库与 Agent', 'err'); return; }
  const btn = $('ghStartBtn');
  let cwd = (r.local && r.local.found) ? r.local.path : null;
  try {
    if (!cwd) {
      if (btn) { btn.disabled = true; btn.dataset.oldTxt = btn.textContent; btn.textContent = '克隆中…'; }
      toast('克隆中：' + (r.full_name || r.name) + '（首次可能较慢）…');
      const d = await api('/api/github/clone', {
        method: 'POST',
        headers: termHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ repo: r.full_name, source_id: r.source_id || '' })
      });
      cwd = d.path;
      if (d.existed) toast('目录已存在（同仓），直接开会话', 'ok');
    }
    const s = await api('/api/term/sessions', { method: 'POST',
      headers: termHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ agent_id: agent, cwd: cwd }) });
    toast('已在 ' + (r.name || cwd) + ' 拉起 ' + agent + ' 终端会话', 'ok');
    gotoChat(agent, 'term');
    setTimeout(() => termConnect(s.session.id, agent, { user: true }), 100);
  } catch (e) {
    toast('新建会话失败：' + (e.message || ''), 'err');
  } finally {
    if (btn && ghSel != null && GH[ghSel]) { btn.disabled = false; if (btn.dataset.oldTxt) btn.textContent = btn.dataset.oldTxt; }
  }
}

/* ── P1-17（2026-09-30）：行内动作按钮改事件委托，撤掉 inline onclick ──────────
   为什么必须改：inline `onclick` 旁路事件委托（浮层唯一性红线第 2 条配套条款）。
   行内按钮一旦自己 onclick，整段「点完收场」逻辑就被跳过 —— 抽屉/浮层开着的
   情况下点收藏或隐藏，浮层留在原地，第二个浮层会把正文和第一个一起压住。
   委托是**唯一出口**：所有分支都从这里过，stopPropagation 也在这一处统一做，
   不依赖每个渲染点记得写。 */
(function () {
  var box = document.getElementById('ghList');
  if (!box) return;
  box.addEventListener('click', function (ev) {
    var t = ev.target;
    while (t && t !== box) {
      var ds = t.dataset || {};
      if (ds.ghStar != null) { ev.stopPropagation(); ghToggleStar(Number(ds.ghStar)); return; }
      if (ds.ghHide != null) { ev.stopPropagation(); ghToggleHide(Number(ds.ghHide)); return; }
      if (ds.ghTab != null)  { ev.stopPropagation(); ghGroupTab = ds.ghTab; ghRenderList(); return; }
      if (ds.ghRow != null)  { ghSelect(Number(ds.ghRow)); return; }
      t = t.parentNode;
    }
  });
})();

/** 资源监控页（v0.13.52 起；v0.13.253 Argus 式增强）——列出运行中 Agent 的进程资源，支持 Kill。
 *
 *  v0.13.54（2026-09-29 报障「资源页面还是无法加载」的真身）：删掉原第 5 行
 *  `if (resLoaded && !force) return;`。go()（01 分片）写的是
 *  `if (page === 'resources' && !resLoaded) { resLoaded = true; loadResources(); }`
 *  —— **先置位、后调用**，所以首次进页这道内部闸门必然命中，函数直接空返回：
 *  既不发请求也不写 hint，页面就永远停在「加载中…」，而且**控制台零报错**
 *  （没抛异常，什么都没发生）。probe 实测量到的正是：page_on=true、
 *  resLoaded=true、cards=0、hint=""。
 *  同型的 lpLoaded / ghLoaded 两个页面没炸，是因为 loadLocalProjects /
 *  loadGithubRepos 内部**没有**这道闸门 —— 「进页只由 go() 一处把关」
 *  是本仓既定纪律，资源页是唯一一个在加载函数里又关了一道的。
 *
 *  v0.13.253：按 Ray-lea/Argus（Windows 任务管理器）的进程页思路做 Linux 原生增强：
 *  搜索/排序、进程树缩进、进程详情（ppid/状态/启动时间/exe/cwd/IO/FD/线程）、
 *  单 Agent 批量结束、5s 自动刷新（页面不可见/不在资源页时暂停）。
 *  只借鉴交互模型，不搬 Argus 的 AGPL 代码；仍全部走 data-* 事件委托，不写 inline onclick。 */
var resLoaded = false;

/* 页面态：筛选/排序/自动刷新/展开状态。集中一处，重渲染不丢展开与筛选。
 * 自动刷新不另起周期定时器：并入 06-manager-tasks.js 的统一轮询 pollPageBits（6s，
 * 已有 document.hidden 守卫与 visibilitychange 唤醒），避免撞前端 timer 预算。 */
var resState = {
    data: null,
    query: "",
    sort: "rss",
    auto: false,
    busy: false,
    controlsBound: false,
    expanded: {}
};

async function loadResources(force = false) {
    const listEl = document.getElementById("resList");
    const hintEl = document.getElementById("resHint");
    const summaryEl = document.getElementById("resSummary");
    if (!listEl) return;
    resEnsureControls();
    if (resState.busy) return;
    resState.busy = true;

    hintEl && (hintEl.textContent = "采样中…");
    if (!resLoaded) {
        listEl.innerHTML = '<div class="hint" style="padding:10px">采样中…</div>';
    }

    try {
        const resp = await api("/api/resources");
        if (!resp.ok) throw new Error(resp.error || "请求失败");
        renderResources(resp);
        hintEl && (hintEl.textContent = resSummaryText(resp, false));
        if (summaryEl) summaryEl.textContent = resSummaryText(resp, true);
        resLoaded = true;
    } catch (e) {
        console.error("[Resources] load failed:", e);
        hintEl && (hintEl.textContent = "加载失败");
        /* P1-24：此前直吐 e.message 进 innerHTML —— 后端 message 里带 &<>"' 就破版，
           且与全站其它页的 boxFail 口径不一致（少了 escapeHtml 与「重试」按钮）。
           统一走 boxFail：同一个渲染 + 同一个转义 + 同一条重试路径。 */
        /* 重试入口用显式函数名：onclick="loadResources()" 会把事件对象当 force 传进去
           （隐式 truthy），重试语义恰好也该强制刷新，但不该靠这个巧合成立。 */
        boxFail("resList", e, "resourcesRetry");
    } finally {
        resState.busy = false;
    }
}

/** 资源页摘要文案（纯文本，调用方写 textContent）。 */
function resSummaryText(resp, compact) {
    const procs = (resp.total_processes != null) ? resp.total_processes : "";
    const threads = (resp.total_threads != null) ? resp.total_threads : "";
    let s = "共 " + resp.total_agents + " 个 Agent" +
        (procs !== "" ? " · " + procs + " 进程" : "") +
        (threads !== "" ? " · " + threads + " 线程" : "") +
        " · 总 CPU " + resp.total_cpu + "% · 总内存 " + resp.total_rss_mb + " MB";
    return compact ? s.replace(/^共 /, "总计：") : s;
}

/** 资源页「重试」按钮的显式入口（不依赖 onclick 传参的隐式 truthy）。 */
function resourcesRetry() { loadResources(true); }

/** 绑定工具栏控件（幂等；模板里只给 id，不写 inline onclick）。 */
function resEnsureControls() {
    if (resState.controlsBound) return;
    const search = document.getElementById("resSearch");
    const sort = document.getElementById("resSort");
    const autoBtn = document.getElementById("resAutoBtn");
    if (!search && !sort && !autoBtn) return;
    resState.controlsBound = true;
    if (search) {
        search.addEventListener("input", function () {
            resState.query = String(search.value || "").trim().toLowerCase();
            resRenderList();
        });
    }
    if (sort) {
        sort.addEventListener("change", function () {
            resState.sort = sort.value || "rss";
            resRenderList();
        });
    }
    if (autoBtn) autoBtn.addEventListener("click", resToggleAuto);
}

/** 自动刷新开关（实际轮询在 06-manager-tasks.js 的统一 pollPageBits 里，6s）。 */
function resToggleAuto() {
    const btn = document.getElementById("resAutoBtn");
    resState.auto = !resState.auto;
    if (btn) {
        btn.textContent = "自动刷新：" + (resState.auto ? "开" : "关");
        btn.setAttribute("aria-pressed", resState.auto ? "true" : "false");
    }
}

function renderResources(data) {
    resState.data = data;
    resRenderList();
}

/** 单个进程是否命中搜索串（pid/ppid/comm/cmdline/exe/cwd/state 任一含查询串）。 */
function resProcMatches(proc, q) {
    if (!q) return true;
    const fields = [proc.pid, proc.ppid, proc.comm, proc.cmdline, proc.exe, proc.cwd, proc.state];
    for (let i = 0; i < fields.length; i++) {
        const v = fields[i];
        if (v !== null && v !== undefined && String(v).toLowerCase().indexOf(q) !== -1) return true;
    }
    return false;
}

/** 进程排序比较器。 */
function resProcComparator(sort) {
    if (sort === "cpu") {
        return function (a, b) { return (b.cpu_percent || 0) - (a.cpu_percent || 0) || a.pid - b.pid; };
    }
    if (sort === "name") {
        return function (a, b) {
            return String(a.comm || "").localeCompare(String(b.comm || "")) || a.pid - b.pid;
        };
    }
    if (sort === "pid") {
        return function (a, b) { return a.pid - b.pid; };
    }
    return function (a, b) { return (b.rss_mb || 0) - (a.rss_mb || 0) || a.pid - b.pid; };
}

/** 按 ppid 关系排成进程树（同级按当前排序），返回 [{proc, depth}]；孤儿/环安全降级。 */
function resOrderProcesses(procs, sort) {
    const byPid = {};
    procs.forEach(function (p) { byPid[p.pid] = p; });
    const children = {};
    const roots = [];
    procs.forEach(function (p) {
        const ppid = p.ppid;
        if (ppid && ppid !== p.pid && byPid[ppid]) {
            (children[ppid] = children[ppid] || []).push(p);
        } else {
            roots.push(p);
        }
    });
    const cmp = resProcComparator(sort);
    const out = [];
    const seen = {};
    function walk(list, depth) {
        list.slice().sort(cmp).forEach(function (p) {
            if (seen[p.pid]) return;
            seen[p.pid] = true;
            out.push({ proc: p, depth: Math.min(depth, 8) });
            if (children[p.pid]) walk(children[p.pid], depth + 1);
        });
    }
    walk(roots, 0);
    // 环或父进程不在本 Agent 集合内的残留节点：按 depth=0 补入，保证一条不漏。
    procs.slice().sort(cmp).forEach(function (p) {
        if (!seen[p.pid]) {
            seen[p.pid] = true;
            out.push({ proc: p, depth: 0 });
        }
    });
    return out;
}

function resFormatBytes(n) {
    if (n === null || n === undefined) return "—";
    const v = Number(n);
    if (!isFinite(v)) return "—";
    if (v < 1024) return v + " B";
    if (v < 1024 * 1024) return (v / 1024).toFixed(1) + " KB";
    if (v < 1024 * 1024 * 1024) return (v / (1024 * 1024)).toFixed(1) + " MB";
    return (v / (1024 * 1024 * 1024)).toFixed(2) + " GB";
}

function resFormatEpoch(sec) {
    if (sec === null || sec === undefined) return "—";
    const t = Number(sec);
    if (!isFinite(t) || t <= 0) return "—";
    try {
        return new Date(t * 1000).toLocaleString();
    } catch (e) {
        return "—";
    }
}

function resRenderList() {
    const listEl = document.getElementById("resList");
    if (!listEl) return;
    const data = resState.data;
    if (!data || !data.agents) return;

    const q = resState.query || "";
    const sort = resState.sort || "rss";
    let agents = [];
    for (const agent of data.agents) {
        const allProcs = agent.processes || [];
        const hay = [agent.agent_id, agent.agent_name, agent.kind].join(" ").toLowerCase();
        const agentHit = !q || hay.indexOf(q) !== -1;
        const procs = agentHit ? allProcs : allProcs.filter(function (p) { return resProcMatches(p, q); });
        if (q && !agentHit && procs.length === 0) continue;
        if (q && agentHit && procs.length === 0) continue;
        agents.push({ agent: agent, procs: procs });
    }

    if (agents.length === 0) {
        listEl.innerHTML = '<div class="hint" style="padding:20px;text-align:center">' +
            (q ? "没有匹配当前搜索的 Agent 进程" : "当前没有运行中的 Agent 进程") + '</div>';
        return;
    }

    agents.sort(function (a, b) {
        const sa = a.agent.summary || {};
        const sb = b.agent.summary || {};
        if (sort === "cpu") return (sb.cpu_percent || 0) - (sa.cpu_percent || 0);
        if (sort === "name") return String(a.agent.agent_name || "").localeCompare(String(b.agent.agent_name || ""));
        if (sort === "pid") {
            const pa = a.procs.length ? Math.min.apply(null, a.procs.map(function (p) { return p.pid; })) : 0;
            const pb = b.procs.length ? Math.min.apply(null, b.procs.map(function (p) { return p.pid; })) : 0;
            return pa - pb;
        }
        return (sb.rss_mb || 0) - (sa.rss_mb || 0);
    });

    let html = "";
    for (const item of agents) {
        const agent = item.agent;
        const agentId = agent.agent_id;
        const agentName = agent.agent_name;
        const kind = agent.kind;
        const summary = agent.summary || {};
        const ordered = resOrderProcesses(item.procs, sort);
        const expanded = !!resState.expanded[agentId];

        // 根据 kind 给不同颜色标记
        const kindBadge = {
            agent: '<span class="s-badge running"></span>',
            gateway: '<span class="s-badge" style="background:var(--accent);color:var(--on-accent)">网关</span>',
            /* 三个色值全走 :root 实名 token。此前 service 用 var(--primary)、
               tool/memory 写字面色，而这三个变量在 :root 里**定义数为 0**
               ⇒ var() 解析失败回退到初始值（透明），服务徽章看起来「没上色」。
               语义映射：service/工具/记忆都是「非交互的分类标识」，
               用灰阶 --text-2 / --muted 表达层级差，不与 --accent（可点击主色）抢语义。 */
            service: '<span class="s-badge" style="background:var(--text-2);color:var(--on-accent)">服务</span>',
            tool: '<span class="s-badge" style="background:var(--muted);color:var(--on-accent)">工具</span>',
            memory: '<span class="s-badge" style="background:var(--accent);color:var(--on-accent)">记忆</span>'
        }[kind] || '<span class="s-badge"></span>';

        /* P2-D：agent_id / pid 一律 escapeHtml + data-*，不再拼进 inline onclick。
           两层理由（任一层单独成立就该改）：
           ① 纪律层——inline onclick 旁路事件委托（本批 P1-17 已把 09/10 两个页面
              改成 data-* 走委托；inline 会跳过「点完收场」逻辑）。
           ② 纵深层——id 直接进属性字符串，一个含引号的 id 就能破出属性、加第二个
              onclick。实测不可利用（agent_id 来自画像白名单、后端输出经净化），
              但「不可利用」是后端当前的性质，不是前端的保证：纵深该在前端补，
              否则哪天画像来源放宽（自定义 Agent 名 / 扫到奇怪进程名）就是真漏洞。 */
        html +=
        '<div class="agent-card" data-agent="' + escapeHtml(agentId) + '" style="border:1px solid var(--divider);border-radius:8px;margin-bottom:8px;background:var(--bg);overflow:hidden">' +
            '<div class="agent-header" data-toggle="1" data-agent="' + escapeHtml(agentId) + '" style="display:flex;align-items:center;gap:8px;padding:10px 12px;background:var(--surface-2);cursor:pointer;border-bottom:1px solid var(--divider);flex-wrap:wrap">' +
                kindBadge +
                '<span class="agent-name" style="flex:1;min-width:120px;font-weight:500">' + escapeHtml(agentName) + '</span>' +
                '<span class="agent-meta" style="font-size:12px;color:var(--text-2)">' +
                    'CPU <b>' + (summary.cpu_percent || 0) + '%</b> · 内存 <b>' + (summary.rss_mb || 0) + ' MB</b> · <b>' + (summary.count || 0) + '</b> 进程' +
                '</span>' +
                '<button class="btn sm danger" data-kill-all="SIGTERM" data-agent="' + escapeHtml(agentId) + '" title="结束该 Agent 全部进程 (SIGTERM)">结束全部</button>' +
                '<svg class="i xs chevron" aria-hidden="true" style="transition:transform .15s;flex:none;transform:' + (expanded ? 'rotate(180deg)' : '') + '"><use href="#i-chevron-down"/></svg>' +
            '</div>' +
            '<div class="agent-procs" id="procs-' + agentId + '" style="display:' + (expanded ? 'block' : 'none') + ';padding:8px 12px;max-height:300px;overflow:auto">' +
                '<table style="width:100%;border-collapse:collapse;font-size:12px">' +
                    '<thead>' +
                        '<tr style="position:sticky;top:0;background:var(--surface-2);z-index:1">' +
                            '<th style="text-align:left;padding:4px 8px;border-bottom:1px solid var(--divider)">PID</th>' +
                            '<th style="text-align:left;padding:4px 8px;border-bottom:1px solid var(--divider)">进程</th>' +
                            '<th style="text-align:left;padding:4px 8px;border-bottom:1px solid var(--divider)">CPU%</th>' +
                            '<th style="text-align:left;padding:4px 8px;border-bottom:1px solid var(--divider)">内存</th>' +
                            '<th style="text-align:left;padding:4px 8px;border-bottom:1px solid var(--divider)">线程</th>' +
                            '<th style="text-align:left;padding:4px 8px;border-bottom:1px solid var(--divider)">FD</th>' +
                            '<th style="text-align:left;padding:4px 8px;border-bottom:1px solid var(--divider)">IO(读/写)</th>' +
                            '<th style="text-align:left;padding:4px 8px;border-bottom:1px solid var(--divider)">命令行</th>' +
                            '<th style="text-align:center;padding:4px 8px;border-bottom:1px solid var(--divider);width:150px">操作</th>' +
                        '</tr>' +
                    '</thead>' +
                    '<tbody>';

        for (const node of ordered) {
            const proc = node.proc;
            const depth = node.depth || 0;
            const treePrefix = depth > 0 ? "└─ ".repeat(depth) : "";
            const startAttr = (proc.start_ticks !== null && proc.start_ticks !== undefined)
                ? ' data-start="' + escapeHtml(proc.start_ticks) + '"' : '';
            const pidStr = escapeHtml(proc.pid);
            const agentAttr = escapeHtml(agentId);
            const detailTitle = "进程详情";
            html +=
                        '<tr data-pid="' + pidStr + '">' +
                            '<td style="padding:4px 8px;border-bottom:1px solid var(--divider)">' + escapeHtml(proc.pid) + '</td>' +
                            '<td class="res-name" style="padding:4px 8px;border-bottom:1px solid var(--divider)" title="' + escapeHtml(proc.exe || proc.comm || "") + '">' + escapeHtml(treePrefix + (proc.comm || "")) + '</td>' +
                            '<td style="padding:4px 8px;border-bottom:1px solid var(--divider)">' + (proc.cpu_percent || 0) + '%</td>' +
                            '<td style="padding:4px 8px;border-bottom:1px solid var(--divider)">' + (proc.rss_mb || 0) + ' MB</td>' +
                            '<td style="padding:4px 8px;border-bottom:1px solid var(--divider)">' + (proc.threads !== null && proc.threads !== undefined ? escapeHtml(proc.threads) : "—") + '</td>' +
                            '<td style="padding:4px 8px;border-bottom:1px solid var(--divider)">' + (proc.fd_count !== null && proc.fd_count !== undefined ? escapeHtml(proc.fd_count) : "—") + '</td>' +
                            '<td class="res-io" style="padding:4px 8px;border-bottom:1px solid var(--divider)">' + escapeHtml(resFormatBytes(proc.io_read_bytes) + " / " + resFormatBytes(proc.io_write_bytes)) + '</td>' +
                            '<td class="res-cmd" style="padding:4px 8px;border-bottom:1px solid var(--divider);overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="' + escapeHtml(proc.cmdline) + '">' + escapeHtml(proc.cmdline) + '</td>' +
                            '<td style="padding:4px 8px;border-bottom:1px solid var(--divider);text-align:center">' +
                                '<button class="btn sm danger" data-kill="SIGTERM" data-agent="' + agentAttr + '" data-pid="' + pidStr + '"' + startAttr + ' title="优雅结束 (SIGTERM)">结束</button>' +
                                '<button class="btn sm danger" style="margin-left:4px" data-kill="SIGKILL" data-agent="' + agentAttr + '" data-pid="' + pidStr + '"' + startAttr + ' title="强制结束 (SIGKILL)">强杀</button>' +
                                '<button class="btn sm ghost" style="margin-left:4px" data-detail="1" data-agent="' + agentAttr + '" data-pid="' + pidStr + '" title="' + detailTitle + '">详情</button>' +
                            '</td>' +
                        '</tr>' +
                        '<tr class="res-detail" data-detail-row="' + pidStr + '" style="display:none">' +
                            '<td colspan="9" style="padding:6px 8px;border-bottom:1px solid var(--divider)">' +
                                '<div class="res-detail-meta">' +
                                    '<span>PPID <b>' + escapeHtml(proc.ppid !== null && proc.ppid !== undefined ? proc.ppid : "—") + '</b></span>' +
                                    '<span>状态 <b>' + escapeHtml(proc.state || "—") + '</b></span>' +
                                    '<span>启动 <b>' + escapeHtml(resFormatEpoch(proc.start_time)) + '</b></span>' +
                                    '<span>线程/FD <b>' + escapeHtml((proc.threads !== null && proc.threads !== undefined ? proc.threads : "—") + " / " + (proc.fd_count !== null && proc.fd_count !== undefined ? proc.fd_count : "—")) + '</b></span>' +
                                    '<span>IO 读/写 <b>' + escapeHtml(resFormatBytes(proc.io_read_bytes) + " / " + resFormatBytes(proc.io_write_bytes)) + '</b></span>' +
                                '</div>' +
                                '<div class="res-detail-meta">' +
                                    '<span>exe <b>' + escapeHtml(proc.exe || "—") + '</b></span>' +
                                    '<span>cwd <b>' + escapeHtml(proc.cwd || "—") + '</b></span>' +
                                '</div>' +
                            '</td>' +
                        '</tr>';
        }

        html +=
                    '</tbody>' +
                '</table>' +
            '</div>' +
        '</div>';
    }
    setHtml(listEl, html);
    bindResourceActions(listEl);
}

/** P2-D：卡片展开 / 结束 / 强杀 / 批量结束 / 详情 的唯一出口（事件委托）。
 *
 *  为什么不是 inline onclick：
 *   - inline 属性里的 JS 字符串要求 id 必须是「安全的 JS 字面量」，任何引号都要
 *     转义层级，转义错了就是 XSS；data-* 只是属性值，escapeHtml 一层就够。
 *   - 委托是本批 P1-17 定的纪律（inline 旁路收场逻辑），三处动作保持同一出口。
 *  bind 幂等：容器上打标记，重渲染（采样轮询）不会重复绑。 */
function bindResourceActions(listEl) {
    if (!listEl || listEl.dataset.resBound === "1") return;
    listEl.dataset.resBound = "1";
    listEl.addEventListener("click", function (e) {
        const killBtn = e.target.closest("[data-kill]");
        if (killBtn) {
            /* stopPropagation 收拢到委托这一处统一做：kill 按钮在可展开的卡片头语义
               之外，必须不冒泡到头部的展开动作，否则点「结束」会顺手把卡片展开。 */
            e.stopPropagation();
            const stRaw = killBtn.dataset.start;
            const st = (stRaw !== undefined && stRaw !== "") ? parseInt(stRaw, 10) : null;
            killProc(killBtn.dataset.agent, parseInt(killBtn.dataset.pid, 10),
                     killBtn.dataset.kill, (st !== null && !isNaN(st)) ? st : null);
            return;
        }
        const killAllBtn = e.target.closest("[data-kill-all]");
        if (killAllBtn) {
            e.stopPropagation();
            killAgentAll(killAllBtn.dataset.agent, killAllBtn.dataset.killAll);
            return;
        }
        const detailBtn = e.target.closest("[data-detail]");
        if (detailBtn) {
            e.stopPropagation();
            resToggleDetail(detailBtn.dataset.agent, detailBtn.dataset.pid);
            return;
        }
        const head = e.target.closest(".agent-header[data-toggle]");
        if (head) toggleAgentProcs(head.dataset.agent);
    });
}

function resToggleDetail(agentId, pid) {
    const procsEl = document.getElementById("procs-" + agentId);
    if (!procsEl) return;
    const rows = procsEl.querySelectorAll("tr.res-detail");
    for (let i = 0; i < rows.length; i++) {
        if (rows[i].getAttribute("data-detail-row") === String(pid)) {
            rows[i].style.display = (rows[i].style.display === "none") ? "table-row" : "none";
            return;
        }
    }
}

function toggleAgentProcs(agentId) {
    const procEl = document.getElementById("procs-" + agentId);
    const chevron = document.querySelector('[data-agent="' + agentId + '"] .chevron');
    if (!procEl) return;
    const isHidden = procEl.style.display === "none";
    procEl.style.display = isHidden ? "block" : "none";
    if (chevron) chevron.style.transform = isHidden ? "rotate(180deg)" : "";
    resState.expanded[agentId] = isHidden;
}

async function killProc(agentId, pid, signal, startTicks) {
    if (!confirm("确定要 " + (signal === "SIGTERM" ? "结束" : "强制结束") + " Agent「" + agentId + "」的进程 PID " + pid + " 吗？此操作不可逆。")) return;

    const rowEl = document.querySelector('#procs-' + agentId + ' tr[data-pid="' + pid + '"]');
    const detailEl = document.querySelector('#procs-' + agentId + ' tr.res-detail[data-detail-row="' + pid + '"]');
    const killBtns = rowEl ? rowEl.querySelectorAll('button') : [];
    killBtns.forEach(b => { b.disabled = true; b.style.opacity = '0.5'; });

    try {
        const payload = { agent_id: agentId, pid: pid, signal_name: signal };
        if (startTicks !== null && startTicks !== undefined) payload.start_ticks = startTicks;
        const resp = await api("/api/resources/kill", {
            method: "POST",
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });

        if (!resp.ok) {
            const failedPids = resp.failed || [pid];
            const killedPids = resp.killed || [];
            let msg = "";
            if (killedPids.length && failedPids.length) {
                msg = "部分成功：PID " + killedPids.join(',') + " 已结束；PID " + failedPids.join(',') + " 失败";
            } else if (failedPids.length) {
                msg = "失败：PID " + failedPids.join(',') + " 未能结束";
            } else {
                msg = resp.error || "Kill 失败";
            }
            throw new Error(msg);
        }

        toast("PID " + pid + " " + (signal === "SIGTERM" ? "已结束" : "已强杀"), "ok");

        // 实时移除该进程行与详情行
        if (rowEl) {
            rowEl.style.transition = "opacity 0.2s, height 0.2s";
            rowEl.style.opacity = "0";
            rowEl.style.height = "0";
            setTimeout(() => rowEl.remove(), 200);
        }
        if (detailEl) detailEl.remove();

        // 更新 Agent 汇总信息
        updateAgentSummary(agentId, -1);

        // 若该 Agent 已无进程，移除整张卡片
        checkAndRemoveEmptyAgent(agentId);

    } catch (e) {
        console.error("[Resources] kill failed:", e);
        killBtns.forEach(b => { b.disabled = false; b.style.opacity = ''; });
        toast("操作失败：" + e.message, "err");
    }
}

async function killAgentAll(agentId, signal) {
    if (!confirm("确定要 " + (signal === "SIGTERM" ? "结束" : "强制结束") + " Agent「" + agentId + "」的全部进程吗？此操作不可逆。")) return;
    try {
        const resp = await api("/api/resources/kill", {
            method: "POST",
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ agent_id: agentId, signal_name: signal })
        });
        if (!resp.ok) {
            const failedPids = resp.failed || [];
            throw new Error(failedPids.length ? ("失败 PID：" + failedPids.join(',')) : (resp.error || "Kill 失败"));
        }
        toast("Agent「" + agentId + "」全部进程已结束", "ok");
        loadResources(true);
    } catch (e) {
        console.error("[Resources] kill-all failed:", e);
        toast("操作失败：" + e.message, "err");
    }
}

function updateAgentSummary(agentId, deltaCount) {
    const cardEl = document.querySelector('[data-agent="' + agentId + '"]');
    if (!cardEl) return;
    const metaEl = cardEl.querySelector('.agent-meta');
    if (!metaEl) return;
    /* P1-24：此前读的是 textContent（纯文本，形如 "2 进程 · 120MB"），
       却拿它去跑 /<b>(\d+)<\/b>/ 这种**只可能匹配 innerHTML** 的正则 ——
       永远匹配不上，计数更新是死代码；即便某次碰巧匹配上，把 textContent
       的结果塞回 innerHTML 也会把实体（&<>）重新解释成标签。
       改成对纯文本做正则，输出也走 textContent：不碰解析器就没有二次解释。 */
    const text = metaEl.textContent || '';
    const m = text.match(/(\d+)\s*进程/);
    if (m) {
        const newCount = Math.max(0, parseInt(m[1], 10) + deltaCount);
        metaEl.textContent = text.replace(/\d+\s*进程/, newCount + ' 进程');
    }
}

function checkAndRemoveEmptyAgent(agentId) {
    const procsEl = document.getElementById('procs-' + agentId);
    if (!procsEl) return;
    const rows = procsEl.querySelectorAll('tbody tr[data-pid]');
    if (rows.length === 0) {
        const cardEl = document.querySelector('[data-agent="' + agentId + '"]');
        if (cardEl) {
            cardEl.style.transition = "opacity 0.2s, height 0.2s, margin 0.2s";
            cardEl.style.opacity = "0";
            cardEl.style.height = "0";
            cardEl.style.margin = "0";
            setTimeout(() => {
                cardEl.remove();
                checkEmptyList();
            }, 200);
        }
    }
}

function checkEmptyList() {
    const listEl = document.getElementById("resList");
    if (!listEl) return;
    const cards = listEl.querySelectorAll('.agent-card');
    if (cards.length === 0) {
        listEl.innerHTML = '<div class="hint" style="padding:20px;text-align:center">当前没有运行中的 Agent 进程</div>';
    }
}

/* P2-D：此处原有的 escapeHtml **副本**已删除，统一用 01-core-boot.js 的那份。
   两个理由：
     ① 同一语义两份实现＝迟早漂（副本里转义表用 \u0026 写码点、正本用字面量，
        读的人得逐个解码才知道它们等价）；本仓已因「异常判据四处各判各的」吃过
        一次同型亏（P1-20）。
     ② 副本有真 bug：`(s || "")` 对 0 / false 会返回空串——pid=0、计数 0
        都会被渲染成空白。正本用 `String(s == null ? '' : s)`，无此问题。 */

// 供外部调用（如从其它页面跳转）
window.loadResources = loadResources;
/* ── P1-16（2026-09-30）：资源页窄屏档 ─────────────────────────────────
   症状：命令行列写死 max-width:400px，加 PID/CPU/RSS/操作四列后在 390px 视口
   必然横向溢出（手机上表现为整页左右拖、右侧「结束/强杀」按钮点不到）。
   修法：宽度交给 CSS 表格布局按视口分配。min-width:0 是关键 —— 表格单元格默认
   min-width:auto，内容多宽就撑多宽，text-overflow 永远不生效。
   断点 767px 与 01-core-boot.js 的 HUB_NARROW_MQ / templates/index.html 的
   @media(max-width:767px) 同源同值（分档偏好不变量第 3 条：断点只允许一处定义）。
   注意：本文件是 JS 分片，裸 CSS 文本不会被解析，必须 insertRule 真注入。 */
(function () {
    var CSS = [
        ".res-cmd { max-width: 400px; }",
        ".res-detail td { background: var(--surface-2); }",
        ".res-detail-meta { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: var(--fs-xs); color: var(--text-2); margin-top: 3px; }",
        ".res-detail-meta b { color: var(--text-1); font-weight: 500; word-break: break-all; }",
        "@media (max-width: 767px) {",
        "  .res-cmd { max-width: none; }",
        "  #resList .agent-card table { table-layout: fixed; width: 100%; }",
        "  #resList .agent-card td, #resList .agent-card th { padding: 4px 6px; }",
        "  #resList .agent-card td.res-cmd { word-break: break-all; white-space: normal; }",
        "}"
    ].join("");
    if (typeof CSSStyleSheet === "undefined" || !CSSStyleSheet.prototype.insertRule) return;
    var sheet = new CSSStyleSheet();
    sheet.replaceSync(CSS);
    document.adoptedStyleSheets = document.adoptedStyleSheets.concat([sheet]);
})();
/* ── P2-B（2026-09-30）：跨 Agent 活动指示 ──────────────────────────────────────
   兑现「多 Agent 统一管理中心」最核心的那条承诺：**现在要看谁在跑必须逐个点开**。
   本批走计划里的低成本路径 —— 复用既有 /api/term/sessions（不依赖服务端 pyte，
   融合计划的 P2-1 真值方案成本高风险大，本批不做，另登记）。

   两处上屏：
     ① 侧栏每个实体行尾一个忙碌点：有 alive 终端会话 ⇒ 亮；无 ⇒ 不占位
        （用 :empty 语义，零会话时侧栏与改动前逐像素一致）。
     ② 顶栏「在跑 N」：**在跑 = 有活着的终端会话的 Agent 数**，与「可用数」是两个
        概念，刻意分开 —— Agent 服务在跑（usable）不等于此刻有人在用它。

   口径纪律（与 P1-20 同一个教训）：判据只认 /api/term/sessions 的 alive，
   不用 last_seen / 进程表去猜「有没有人在用」—— 那些是「服务活着」不是「人在用」。
   拉取失败一律**保持上一次的值**并 console.warn，不清零：指示消失比指示滞后更糟。 */
var ACTIVITY = {};          // agent_id → { n, latest, active_s }
var activityLoaded = false;
var activityFailed = false;

/* 空闲多久算「在忙」的定义迁到 01-core-boot.js（2026-11-07）：navItemHtml 会经
   navRow 同步调到 activityDotHtml，而 05 的顶层 initSidebar()/loadAgents()/go()
   都在 12 之前执行 —— const 留在本文件就是 TDZ 风险（tests/test_tdz_order.py 判红）。 */

function activityMap(perAgent) {
  /* 输入是 /api/term/activity 的 per_agent（[{agent_id, n}]）。
     口径不变：只认**活着的**会话数，一个 Agent 多条就累加。
     改前吃的是 /api/term/sessions 的整份清单（含 sid/activity_s），
     那样必须带口令；现在服务端已经在服务端把 alive 过滤掉了，
     所以这里不再重复 alive 判断 —— 但要**显式拒绝零值**，
     免得服务端将来多回一条 n=0 的占位就在这里亮出一个假忙碌点。 */
  const m = {};
  (perAgent || []).forEach(x => {
    if (!x || !x.agent_id || !(x.n > 0)) return;
    m[x.agent_id] = { n: x.n, active_s: x.activity_s || 0, prog: x.prog || null };
  });
  return m;
}

async function loadActivity() {
  /* 2026-10-05：页面隐藏时早退（别在后台标签里白拉）。
   * ⚠ 守卫放在**函数体内**而不是 `setInterval` 注册处 ——
   * tests/test_activity_indicator.py:114 断言的字面量是
   * `setInterval(loadActivity,\s*\d+)`，动注册会撞红。
   * 语义无副作用：停表期间不更新 ACTIVITY，而「拉不到就保持旧值」本来就是
   * 本函数的既定失败语义（见下面 catch），所以早退不改变可见行为。 */
  if (document.hidden) return;
  try {
    /* 走**免 token** 的只读聚合端点 /api/term/activity（v0.13.90）。
       改前这里读 lsGet('hub.term.token')，没 token 就直接放弃 ——
       用户报的「会话数一时显示一时不显示」就是它：localStorage 按 origin 隔离，
       局域网那个源没存过口令（或口令过期被清）时整块指示直接消失，
       而屏幕上「读不到」与「真的零会话」长得一模一样。
       现在既不读口令也不弹口令框（那条铁律原样保留：被动展示绝不逼人交密码），
       端点本身也不需要凭据 —— 它只回聚合计数，不含任何 sid/cmd/cwd。 */
    const d = await api('/api/term/activity');
    ACTIVITY = activityMap(d && d.per_agent, d && d.alive);
    activityLoaded = true;
    activityFailed = false;
    renderActivity();
  } catch (e) {
    /* 拉不到就保持旧值：宁可指示滞后，也不要让「在跑 N」闪成 0 再闪回来。
       首次就失败则标记出来，让顶栏不假装自己知道。 */
    activityFailed = true;
    if (!activityLoaded) ACTIVITY = {};
    console.warn('[activity] 拉取终端会话失败，沿用上次值：', e && e.message);
    renderActivity();
  }
}

/** 自报状态的展示档。未列出的状态（idle / 未知值）退回旧的活跃度逻辑。 */
var PROG_DOT = {
  working:  { cls: 'busy prog working',  label: '正在跑' },
  blocked:  { cls: 'busy prog blocked',  label: '等你确认' },
  failed:   { cls: 'prog failed',   label: '执行失败' },
  finished: { cls: 'prog finished', label: '刚完成' }
};

/** 侧栏行尾忙碌点（只亮不闪，hover 给具体会话数）。 */
function activityDotHtml(a) {
  const st = ACTIVITY[a.id];
  if (!st) return '';
  /* 自报状态优先（2026-12-06）：active_s 只能回答「有没有动静」，
     回答不了「在等我」还是「在跑」，更回答不了「已经失败」——
     这三种在旧点上长得一模一样，用户只能逐个点开看。
     prog 由 agent 自己上报（借鉴 Rex OSC 7501 的语义），过 TTL 后
     服务端就不再下发，这里因此不需要自己判过期。 */
  const pg = st.prog && PROG_DOT[st.prog.state];
  if (pg) {
    return '<span class="nav-busy ' + pg.cls + '" title="' + pg.label +
      '" aria-label="' + pg.label + '"></span>';
  }
  const busy = (st.active_s || 0) <= ACTIVITY_BUSY_S;
  return '<span class="nav-busy' + (busy ? ' busy' : '') + '" title="' +
    escapeHtml(st.n > 1 ? st.n + ' 个终端会话在跑' : '终端会话在跑') +
    '" aria-label="' + (st.n > 1 ? st.n + ' 个终端会话在跑' : '终端会话在跑') + '"></span>';
}

/** 顶栏「在跑 N」+ 侧栏点。只在有会话时出现，零会话时不占位。 */
function renderActivity() {
  const ids = Object.keys(ACTIVITY);
  const n = ids.length;
  const el = $('hBusy');
  if (el) {
    if (activityFailed && !activityLoaded) {
      el.innerHTML = '';
    } else if (n) {
      /* 口径（用户 2026-10-07 追认）：在跑 = 有活会话的 **Agent 数**；
         会话 N = 活会话 **总条数**（每行一个条数，不是每行一条）。
         两者永远是 会话数 ≥ Agent 数，且**同时**给出来 —— 改前只在
         sess > n 时才附「（N 会话）」，单会话的 agent 看不出总条数。 */
      const sess = ids.reduce((s, id) => s + (ACTIVITY[id].n || 0), 0);
      el.innerHTML = '<span class="hdot b" title="有活着的终端会话的 Agent"></span>在跑 ' + n +
        '<span class="hbusy-sep">·</span>会话 ' + sess;
    } else {
      el.innerHTML = '';
    }
  }
  /* 侧栏点：renderNav 有「内容没变就不重写 DOM」的省写逻辑，直接重渲即可，
     但为免打断滚动位置，这里只在状态确实变了时才让 nav 重绘。 */
  const sig = ids.map(id => id + ':' + ACTIVITY[id].n +
    ':' + ((ACTIVITY[id].prog && ACTIVITY[id].prog.state) || '')).sort().join(',');
  if (sig !== renderActivity._sig) {
    renderActivity._sig = sig;
    if (typeof renderNav === 'function') renderNav();
  }
}

/* 轮询节奏：活动变化比实体状态快得多（人开终端是秒级，实体启动是分钟级），
   故独立 8s 一次，比 loadAgents 的 30s 密。终端在跑时 xterm 已有自己的心跳，
   这里只读不写，不与 TERM_HB 抢。 */
loadActivity();
setInterval(loadActivity, 8000);
/* 回到可见时**立刻补一次**。否则笔记本合盖唤醒后，指示会停在休眠前的快照
   直到下一个 8s 周期 —— 用户第一眼看到的是过期数据。
   （这一条闸门没有约束，是我按「隐藏守卫必须有唤醒路径」补的；
    闸门真正约束的只有上面那条 setInterval 字面量。） */
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadActivity(); });
/* 13-term-touch.js —— 终端移动端触摸层（P1：惯性滚动 / 长按选区 / 双指缩放字号）
 *
 * 为什么有这层：xterm.js 在触摸设备上只做 1:1 跟手，**松手即停、没有惯性**，
 * 选区手柄在部分 WebView 上也不出现 ⇒ 手机上「连得上终端，但选不中文本、滚不动」。
 * 本层只补这三件事，不碰终端协议、不改后端。
 *
 * 设计约束（三条，改动前先读）：
 *  ① **桌面零开销**：`ttIsTouch()` 为假直接返回，桌面端不注册任何监听器。
 *  ② **绝不��� #termEl / .term-body 加 padding/inset**：FitAddon 按父层内容盒算行数，
 *     父层多 1px inset 就会多算一行、底部被 overflow:hidden 裁掉（模板 720 行铁律）。
 *     `touch-action` 不是 inset、不影响尺寸，可以加（见模板 767px 档）。
 *  ③ **字号改了必须重算尺寸**：只改 --term-fs 不同步 term.options.fontSize 会让前端
 *     cell 与 PTY 尺寸脱节 ⇒ 下一帧输入错位。故强制重发 resize。
 *
 * 规格参考：CloudCLI(claudecodeui, AGPL-3.0-or-later) 的 mobileTerminalSelection.ts。
 * 本文件为**独立重写**，不含任何上游代码/常量/表达式，AGPL 风险为零。
 */
'use strict';

/* ── 手感常量 ──────────────────────────────────────────────────────────────
   刻意用 `var` 而非 `let/const`：本分片拼接序在 12（末位），但 01/02 的顶层语句
   （initSidebar() / go()）会同步调到本文件的函数 ⇒ 若这里用 let/const，被调函数读到
   的是尚未初始化的绑定 ⇒ 真 TDZ ReferenceError（tests/test_tdz_order.py 判红）。
   var 提升 + 值在顶层立即赋值，两种顺序都安全。与 09-local-projects.js 的 LP 同款理由。 */
var TT_LONG_PRESS_MS = 600;      // 短于此读成"滑动"，长于此用户以为没反应
var TT_MOVE_TOLERANCE_PX = 10;   // 长按期间允许的抖动；超过即判定为滚动
var TT_FLING_DECEL = 0.94;       // 惯性每 16ms 的速度衰减（半衰期约 11 帧）
var TT_FLING_MIN_PXMS = 40;      // 低于此速度不再甩，否则会无限小步长抖动
var TT_FLING_MAX_MS = 1200;      // 甩动最长时长，防止一甩到底过头
var TT_ZOOM_THROTTLE_MS = 50;    // 捏合节流：高频 touchmove 不节流会发疯
var ttResidPx = 0;               // ttScrollByPx 的跨帧余量（不足一行的位移不许丢，见函数内注释）
var TT_FONT_MIN = 8, TT_FONT_MAX = 48;
var TT_FONT_LS_KEY = 'hub.term.fontsize';

/* ── 状态 ────────────────────────────────────────────────────────────────── */
var ttState = null;   // 非空 = 正在进行手势

/* ── 设备判定 ────────────────────────────────────────────────────────────── */
function ttIsTouch() {
  try {
    if (window.matchMedia && window.matchMedia('(pointer: coarse)').matches) return true;
  } catch (e) { /* 老浏览器无 matchMedia */ }
  return ('ontouchstart' in window) || (navigator.maxTouchPoints > 0);
}

/* ── 尺寸换算 ────────────────────────────────────────────────────────────── */
/* 行高（px）。优先问 xterm 已经算好的（最准），拿不到退回 fontSize×lineHeight。
   term._core 是内部 API，版本升级可能变——所以整段包 try，失败即走回退。 */
function ttCellPx() {
  try {
    const d = term && term._core && term._core._renderService && term._core._renderService.dimensions;
    const h = d && d.css && d.css.cell && d.css.cell.height;
    if (h > 0) return h;
  } catch (e) { /* 内部字段变了，用回退值 */ }
  const fs = (term && term.options && term.options.fontSize) || 14;
  const lh = (term && term.options && term.options.lineHeight) || 1;
  return fs * lh;
}

/* 屏幕上第 y 像素所在的**视口行号**（0 起）。用视口元素的 getBoundingClientRect，
   不需要碰 buffer 内部结构。 */
function ttViewportRow(clientY) {
  try {
    const el = term && term.element;
    const vp = (el && el.querySelector('.xterm-viewport')) || el;
    if (!vp) return 0;
    const top = vp.getBoundingClientRect().top;
    return Math.max(0, Math.floor((clientY - top) / ttCellPx()));
  } catch (e) { return 0; }
}

/* ── 滚动（**唯一**换算入口，符号只在这里定一次） ──────────────────────────
   ⚠️ 为什么用 scrollToLine(绝对行号) 而不是 scrollLines(相对行数)——这是本层
   踩得最深的一个坑，真机闸门 T2/T2b 抓出来的：

   xterm 6.0 的 scrollLines(amount) 内部是 `this._viewport.scrollLines(e)`，
   而后者落到 **DOM 滚动**：`setScrollPosition({scrollTop: cur + e*rowHeight})`。
   当视口已经在最底（或最顶）时，DOM 那条路被 clamp 住 ⇒ **静默不生效**
   （实测：viewportY=376 已是底部时 scrollLines(±n) 全部纹丝不动；滚到 200 中段
   才正常工作）。而"手指往上滑看新内容"恰恰总从底部起步 ⇒ 用户 100% 感觉失效。
   scrollToLine(n) 走的是 buffer 绝对行号，不经 DOM clamp，底部/顶部/中段一致有效
   （实测 376→300、300→0 均生效）。所以这里一律换算成绝对行号再调。

   符号：手指向下拖（deltaY > 0）＝ 要看更早的内容 ＝ viewportY 变小。
   所以目标行号 = 当前 viewportY - deltaY/行高。 */
/* ── 整屏 TUI 的滑动：转成滚轮上报喂回 pty（2026-10-30）─────────────────────
   为什么单独一条路：dsh 这类**差分整屏渲染**的 TUI，内容不在 scrollback 里
   （每帧绝对定位重画，buffer 只有一屏高 ⇒ baseY 恒 0）。上滑时
   `scrollToLine(0)` 是空操作，用户侧就是「手机上怎么滑都不动」；
   而同一个 TUI 的『向上翻看』能力其实存在——它靠滚轮 SGR 上报自滚
   （桌面端这条路一直是通的，见 02-nav-and-poll.js 的 termWheelNow 分层）。
   所以触摸层做同一件事：把「按行折算后的位移」合成为**真实 WheelEvent** 派发到
   xterm 的滚动容器上。不自己拼 SGR 滚轮序列（64/65 号键）的理由：行列坐标、
   1-based/0-based、utf8/utf16 编码全由 xterm 的 coreMouseService 负责，
   自己拼就是第二份会漂的真相。
   派发目标必须是 `.xterm-scrollable-element`（xterm 的 wheel 监听在它身上；
   派到 #termEl 只会冒泡向上，根本到不了它）。
   判据（2026-12-16 放宽，原只对 TERM_ALT_DIFF_AGENTS）：**termMouseLive 就走这条路，
   与桌面分层（02 termWheelNow）同口径**；不声明才走 scrollback。放宽理由：
   claude/opencode/jcode 与 dsh/freehand 同为应用内自滚、buffer 一屏高，
   名单（为「force 整屏重建」划的）不该兼管滚轮归属——旧闸门下它们触摸零上报。 */
function ttWheelToApp(deltaYPx) {
  const cell = ttCellPx();
  const el = term && term.element &&
             (term.element.querySelector('.xterm-scrollable-element') || term.element);
  if (!cell || !el) return false;
  ttResidPx += deltaYPx;
  const rows = Math.trunc(ttResidPx / cell);
  if (!rows) return true;                 // 不足一行：留余量，下一帧补（与 scrollToLine 同款）
  ttResidPx -= rows * cell;
  const n = Math.min(6, Math.abs(rows));  // 一帧最多 6 行：一次大跳会让对端连发重绘、卡顿
  const dir = rows > 0 ? -cell : cell;    // 手指下滑(正) = 看更早 = 滚轮向上(负 deltaY)
  const r = el.getBoundingClientRect();
  for (let i = 0; i < n; i++) {
    try {
      el.dispatchEvent(new WheelEvent('wheel', {
        deltaY: dir, deltaMode: 0,
        clientX: r.left + r.width / 2, clientY: r.top + r.height / 2,
        bubbles: true, cancelable: true
      }));
    } catch (e) { return false; }         // 老浏览器没有 WheelEvent 构造器 ⇒ 退回 scrollToLine
  }
  return true;
}

function ttScrollByPx(deltaYPx) {
  if (!term || !deltaYPx) return;
  const cell = ttCellPx();
  if (!cell) return;
  if (termMouseLive && ttWheelToApp(deltaYPx)) return;   /* 2026-12-16: 与桌面同口径，不再挂名单 */
  try {
    const buf = term.buffer && term.buffer.active;
    const top = (buf && typeof buf.viewportY === 'number' && buf.viewportY >= 0) ? buf.viewportY : 0;
    const maxTop = Math.max(0, (buf ? buf.baseY : 0));
    /* 跨帧余量（10-02 补）：**不累积就等于把惯性尾巴扔掉**。
       惯性每帧位移 = v·dt/1000，轻甩（v≈-1000px/s）时每帧 ≈16px 不足半行；
       若每帧独立 round(px/cell)，小数当场被抹平、且**没有下一次来补** ⇒ 尾巴整段消失。
       实测（真机闸门 T2b）：v=-1010px/s 只滑 2 行，而按 0.27·v 推算应有 ≈10 行。
       累积后位移有连续性；单次大位移（跟手拖动）的行为与原来**逐位一致**（余量从 0 起算）。*/
    ttResidPx += deltaYPx;
    const rows = Math.round(ttResidPx / cell);
    if (!rows) return;
    ttResidPx -= rows * cell;
    let target = top + rows;
    if (target < 0) { target = 0; ttResidPx = 0; }      // 撞顶：余量作废，否则攒出假位移
    if (target > maxTop) { target = maxTop; ttResidPx = 0; }
    if (target === top) return;
    term.scrollToLine(target);
  } catch (e) { /* 终端已 dispose */ }
}

/* ── 字号 ────────────────────────────────────────────────────────────────── */
function ttFontRead() {
  const v = parseFloat(lsGet(TT_FONT_LS_KEY, ''));
  return Number.isFinite(v) ? Math.min(TT_FONT_MAX, Math.max(TT_FONT_MIN, v)) : null;
}
function ttFontApply(px) {
  const size = Math.min(TT_FONT_MAX, Math.max(TT_FONT_MIN, Math.round(px)));
  try { document.documentElement.style.setProperty('--term-fs', size + 'px'); } catch (e) { /* 无效模式 */ }
  lsSet(TT_FONT_LS_KEY, String(size));
  try {
    if (typeof term !== 'undefined' && term) {
      term.options.fontSize = size;          // 约束③：前后端尺寸必须同步
      if (typeof termRepaint === 'function') termRepaint(true);
    }
  } catch (e) { /* term 还没建好，下轮构造时自然读到新值 */ }
  return size;
}

/* ── 入口 ────────────────────────────────────────────────────────────────── */
function termTouchBind() {
  const el = $('termEl');
  if (!el || !ttIsTouch()) return;
  if (el.dataset.touchBound === '1') return;   // #termEl 全生命周期同一个节点 ⇒ 只绑一次
  el.dataset.touchBound = '1';

  const saved = ttFontRead();                 // 上次捏合留下的字号，touch 设备启动即生效
  if (saved) { try { document.documentElement.style.setProperty('--term-fs', saved + 'px'); } catch (e) {} }

  let lpTimer = null;
  let pinch = null;

  function cancelLP() { if (lpTimer) { clearTimeout(lpTimer); lpTimer = null; } }

  el.addEventListener('touchstart', e => {
    if (!term || !termVisible()) return;
    cancelLP();
    if (e.touches.length !== 1) return;                     // 双指留给捏合
    const t = e.touches[0];
    ttResidPx = 0;                 // 新手势从零起算，别把上一次剩下的半行带进来
    ttState = { mode: 'press', x: t.clientX, y: t.clientY, moved: 0,
                lastY: t.clientY, lastT: Date.now(), v: 0 };
    lpTimer = setTimeout(() => {
      lpTimer = null;
      /* 长按成立的前提是**没怎么动**：动过就是在滚动，别把人硬拽进选区。 */
      if (!ttState || ttState.moved > TT_MOVE_TOLERANCE_PX) return;
      ttState.mode = 'longpress';
      /* 选中手指所在的那**一整行**，并**记住行号**。
         两个踩过的坑（都是真机闸门 T3 抓出来的）：
         ① 用 selectLines(start,end) 而不是 select(col,row,len)：后者第三参是
            「长度」不是终点，且行号是 buffer 绝对坐标 ⇒ select(0,row) 选中为空。
         ② **光选中不够**：xterm 自己在 document 上注册了 touchstart/touchend
            （非 passive，见 vendor/xterm.js 的 TouchGestureSource.onTouchStart），
            松手时它的 onTouchEnd 会 clearSelection ⇒ 选区在用户看到之前就被抹掉。
            实测：长按 1s 时 getSelection()='L15'，touchend 后 0.3s 变成 ''。
            对策：把行号存进 ttState.lpRow，等 touchend 之后再补一次 selectLines。 */
        const base = (term.buffer && term.buffer.active && term.buffer.active.viewportY) || 0;
        const row = base + ttViewportRow(ttState.y);
        ttState.lpRow = row;
        try { term.selectLines(row, row); } catch (e) { /* 老版本无 selectLines */ }
    }, TT_LONG_PRESS_MS);
  }, { passive: true });

  el.addEventListener('touchmove', e => {
    if (!ttState) return;

    if (e.touches.length === 2) {                            // ── 捏合：缩字号
      cancelLP();
      const a = e.touches[0], b = e.touches[1];
      const dist = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
      if (!pinch) {
        pinch = { dist: dist, font: parseFloat(cssToken('--term-fs', '14')) || 14, last: 0 };
        ttState.mode = 'pinch';
        /* 捏合期间禁掉浏览器页面级缩放：否则整个页面（含顶栏、侧栏）跟着一起变形。
           类打在 #termEl 上，与模板 767px 档的 `tterm-pinch` 规则配对。 */
        try { e.target.classList.add('tterm-pinch'); } catch (err) {}
        return;
      }
      const now = Date.now();
      if (now - pinch.last < TT_ZOOM_THROTTLE_MS) return;
      pinch.last = now;
      ttFontApply(pinch.font * (dist / Math.max(1, pinch.dist)));
      e.preventDefault();
      return;
    }
    if (e.touches.length !== 1 || !term) return;

    const t = e.touches[0];
    const dy = t.clientY - ttState.y;
    /* 采样瞬时速度（px/s）供松手后起惯性：只取最近一段，整段平均会把「先慢后快」
       稀释掉，甩不动。 */
    const now = Date.now();
    const dt = now - ttState.lastT;
    if (dt > 0) ttState.v = ((t.clientY - ttState.lastY) / dt) * 1000;
    ttState.lastY = t.clientY; ttState.lastT = now;

    ttState.moved += Math.abs(dy);
    if (ttState.moved > TT_MOVE_TOLERANCE_PX) {
      cancelLP();
      ttState.mode = 'scroll';
      ttScrollByPx(dy);       // 1:1 跟手
    }
    ttState.y = t.clientY;
  }, { passive: false });

  el.addEventListener('touchend', e => {
    cancelLP();
    pinch = null;
    try { el.classList.remove('tterm-pinch'); } catch (err) {}
    const s = ttState;
    ttState = null;

    /* 长按选区的**补刀**。
       实测时序（CDP 逐 tick 取证，别凭猜）：
         touchend 捕获/bubble 各阶段 → selection 仍是 'L15'
         +0ms → ''        ← xterm 的手势收尾在这之后清掉
         我的补刀 setTimeout(0) 确实执行了（selectLines 被调到 '14-14'）
         但**结果仍是空** —— 因为 xterm 的清理排在更晚一拍。
       所以补刀必须**晚于**它：0ms 会被追平，改 60ms（实测 '+60ms' 时 xterm 已收工）。
       为什么不是同步补：本监听器在 #termEl，xterm 的在 document 冒泡，同步补必被抹。 */
    if (s && s.mode === 'longpress' && typeof s.lpRow === 'number') {
      const row = s.lpRow;
      setTimeout(() => {
        try {
          if (term && termVisible()) term.selectLines(row, row);
        } catch (e) { /* 终端已换会话 */ }
      }, 60);
    }

    if (!s || s.mode !== 'scroll' || !term || !termVisible()) return;
    /* 松手接惯性：速度够快、且刚动过不久（久按停住后松手不该甩）。 */
    const idle = Date.now() - s.lastT;
    if (Math.abs(s.v) < TT_FLING_MIN_PXMS || idle > 150) return;
    let v = s.v, last = performance.now();
    const t0 = last;
    (function frame(now) {
      if (!term || !termVisible()) return;
      if (now - t0 > TT_FLING_MAX_MS || now - last < 8) { requestAnimationFrame(frame); return; }
      const dt = now - last; last = now;
      v *= Math.pow(TT_FLING_DECEL, dt / 16);
      if (Math.abs(v) < TT_FLING_MIN_PXMS) return;
      ttScrollByPx(v * dt / 1000);          // v(px/s)·dt(ms) ⇒ 位移 px
      requestAnimationFrame(frame);
    })(last);
  }, { passive: true });

  el.addEventListener('touchcancel', () => {
    cancelLP(); pinch = null; ttState = null;
    try { el.classList.remove('tterm-pinch'); } catch (err) {}
  }, { passive: true });

  /* 键栏只给"主指针是手指"的设备。ttIsTouch 还会认 maxTouchPoints（触屏笔记本也真），
     那类机器有实体键盘 ⇒ 建条键栏只是占高度；pi-web 同样用 pointer:coarse 判定。 */
  try { if (window.matchMedia && window.matchMedia('(pointer: coarse)').matches) termKeysBind(); }
  catch (e) { /* 无 matchMedia：不建键栏 */ }
}

/* 换绑/离开时清手势态。
   只清状态、**不摘监听器**，且是刻意为之：#termEl 是整页生命周期里同一个 DOM 节点
   （换会话不换节点），监听器只需绑一次（dataset 闸门保证），不存在泄漏。
   反过来"解绑"才会踩坑：清了 dataset 但监听器还在 ⇒ 下次 ensureTerm 重新绑 ⇒ 两套手势。 */
function termTouchReset() {
  ttState = null;
  termKeysReset();   // 键栏的粘滞修饰键与连发定时器同属"会话态"，换会话一并复位
}

/* ── 移动端虚拟键栏（2026-11-08，借鉴 @agegr/pi-web 0.15.0 的终端键栏，MIT）────
 *
 * 为什么需要：手机软键盘只有字符键，**ESC / TAB / 方向键 / Ctrl-C 一个都发不出去**。
 * 触摸层已经解决了滚动、长按选区、捏合字号（上面那套），但「连得上、却进不了 TUI
 * 菜单」的缺口一直留着：claude / codex 的对话框、vim 的模式切换全要 ESC。
 *
 * 三条约束：
 *  ① **桌面零开销**：只在 `ttIsTouch()` 为真的路径里建 DOM（调用点在 termTouchBind
 *     末尾），桌面端页面上根本不存在这条键栏，也不注册任何监听器。
 *  ② **不另造发送栈**：一律走 `term.input(seq)` —— 它的下游就是 onData → termSend，
 *     与真实按键同一条路（焦点策略、鼠标上报过滤、未连接告警全部自动继承）。
 *  ③ **不占 FitAddon 的口径**：键栏是 .term-body 的 flex 子项（和状态条同级），
 *     只压缩 #termEl 的高度；绝不给 #termEl / .term-body 加 padding/inset。
 *
 * 与 pi-web 的差异（不是照抄）：pi-web 的键栏固定发 CSI，本实现按 xterm 的
 * 应用光标键模式（DECCKM）在 CSI/SS3 之间切换 —— vi/vim 认为方向键的基态是
 * `ESC O X`，只发 CSI 会被当成字面字符。判据取 xterm 自己维护的 modes，
 * 不靠扫屏输出猜（那是第二份会漂的真相）。
 * 粘滞 CTRL/ALT 为一次性：发完一个键即复位，避免「以为松开了其实还按着」。
 */
var TT_KEY_REPEAT_DELAY = 400;   // 长按多久开始连发
var TT_KEY_REPEAT_EVERY = 50;    // 连发间隔
var ttKeyMods = { ctrl: false, alt: false };
var ttKeyTimer = null, ttKeyRepeat = null;

/* 键表：seq = 基态序列；arrow = 方向键字母（A/B/C/D，修饰键/模式在此之上算）；
   mod = 粘滞修饰键，按下只切状态、不发序列。 */
var TT_KEYS = [
  { id: 'esc',   label: 'ESC',  seq: '\x1b' },
  { id: 'tab',   label: 'TAB',  seq: '\t' },
  { id: 'int',   label: '^C',   seq: '\x03' },
  { id: 'ctrl',  label: 'CTRL', mod: 'ctrl' },
  { id: 'alt',   label: 'ALT',  mod: 'alt' },
  { id: 'left',  label: '←',    arrow: 'D', repeat: 1 },
  { id: 'down',  label: '↓',    arrow: 'B', repeat: 1 },
  { id: 'up',    label: '↑',    arrow: 'A', repeat: 1 },
  { id: 'right', label: '→',    arrow: 'C', repeat: 1 },
  { id: 'home',  label: 'HOME', seq: '\x1b[H', repeat: 1 },
  { id: 'end',   label: 'END',  seq: '\x1b[F', repeat: 1 },
  { id: 'pgup',  label: 'PGUP', seq: '\x1b[5~', repeat: 1 },
  { id: 'pgdn',  label: 'PGDN', seq: '\x1b[6~', repeat: 1 }
];

/* 应用光标键模式：xterm 6.0 的 term.modes 是公开 getter（proposed API 之外）；
   老版本可能没有 ⇒ 整段 try，取不到按 CSI 处理（绝大多数 TUI 两档都收）。 */
function ttAppCursor() {
  try { return !!(term && term.modes && term.modes.applicationCursorKeysMode); }
  catch (e) { return false; }
}

/* 键 → 实际字节序列（唯一换算点，符号只在这里定一次）。 */
function ttKeySeq(k) {
  if (!k) return '';
  if (k.mod) return '';
  if (k.arrow) {
    /* ALT+方向 = readline 的按词移动（ESC b/f/p/n，与 pi-web 同款）；
       CTRL+方向 = CSI 1;5X（xterm 的 ctrl 修饰档）。 */
    if (ttKeyMods.alt) return '\x1b' + ({ A: 'p', B: 'n', C: 'f', D: 'b' })[k.arrow];
    if (ttKeyMods.ctrl) return '\x1b[1;5' + k.arrow;
    return (ttAppCursor() ? '\x1bO' : '\x1b[') + k.arrow;
  }
  if (k.id === 'home' || k.id === 'end') {
    /* 应用光标键模式（DECCKM）只管**方向键**；Home/End 在两种模式下都是 CSI H/F，
       给它们套 SS3 会把键送成字面字符（实测过，别"顺手"改）。 */
    var c = k.id === 'home' ? 'H' : 'F';
    if (ttKeyMods.ctrl) return '\x1b[1;5' + c;
    if (ttKeyMods.alt) return '\x1b' + (k.id === 'home' ? '<' : '>');
    return '\x1b[' + c;
  }
  return k.seq || '';
}

function ttKeySync() {
  var bar = document.getElementById('termKeys');
  if (!bar) return;
  bar.querySelectorAll('.tk[data-mod]').forEach(function (b) {
    b.classList.toggle('on', !!ttKeyMods[b.dataset.mod]);
    b.setAttribute('aria-pressed', ttKeyMods[b.dataset.mod] ? 'true' : 'false');
  });
}

function ttKeyFire(k) {
  if (!k) return;
  if (k.mod) {                       // 粘滞修饰键：只切状态
    ttKeyMods[k.mod] = !ttKeyMods[k.mod];
    ttKeySync();
    return;
  }
  var seq = ttKeySeq(k);
  /* 修饰键一次性生效：先复位再发送，避免重复触发时状态粘住。 */
  ttKeyMods.ctrl = false; ttKeyMods.alt = false;
  ttKeySync();
  if (!seq || !term) return;
  try { term.input(seq); } catch (e) { /* 终端已 dispose */ }
}

function ttKeyStop() {
  if (ttKeyTimer) { clearTimeout(ttKeyTimer); ttKeyTimer = null; }
  if (ttKeyRepeat) { clearInterval(ttKeyRepeat); ttKeyRepeat = null; }
}

/* 建键栏。挂在 .term-body 里（flex 列），位置在状态条之前 —— 视觉上贴着软键盘，
   且 #termEl 仍是唯一的 flex:1 子项，尺寸口径不变。 */
function termKeysBind() {
  var body = document.querySelector('#termPane .term-body');
  if (!body || document.getElementById('termKeys')) return;
  var bar = document.createElement('div');
  bar.id = 'termKeys';
  bar.className = 'term-keys';
  bar.setAttribute('role', 'toolbar');
  bar.setAttribute('aria-label', '终端快捷键');
  TT_KEYS.forEach(function (k) {
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'tk';
    b.textContent = k.label;
    b.title = k.mod ? '粘滞修饰键（作用于下一个键）' : ('发送 ' + k.label);
    b.setAttribute('aria-label', b.title);
    if (k.mod) { b.dataset.mod = k.mod; b.setAttribute('aria-pressed', 'false'); }
    else { b.dataset.tk = k.id; }
    /* 长按连发：只给可重复的键；按下即发一次（即时反馈），松手/移出即停。
       pointerdown 里 preventDefault 是必需的 —— 否则按钮抢焦点、软键盘被收起，
       用户点一次键就得重新点输入位。 */
    b.addEventListener('pointerdown', function (e) {
      e.preventDefault(); e.stopPropagation();
      ttKeyStop();
      ttKeyFire(k);
      if (!k.repeat) return;
      ttKeyTimer = setTimeout(function () {
        ttKeyRepeat = setInterval(function () { ttKeyFire(k); }, TT_KEY_REPEAT_EVERY);
      }, TT_KEY_REPEAT_DELAY);
    });
    b.addEventListener('pointerup', ttKeyStop);
    b.addEventListener('pointercancel', ttKeyStop);
    b.addEventListener('pointerleave', ttKeyStop);
    /* 安卓长按会弹「选择/打开链接」菜单，这条把它按掉（键栏是工具条，不是文本）。 */
    b.addEventListener('contextmenu', function (e) { e.preventDefault(); });
    bar.appendChild(b);
  });
  var st = body.querySelector('.term-status');
  body.insertBefore(bar, st || null);
}

/* 换会话 / 断线时清掉修饰键残留态（视觉与语义必须同时复位）。 */
function termKeysReset() { ttKeyStop(); ttKeyMods.ctrl = false; ttKeyMods.alt = false; ttKeySync(); }/* 15-workbench.js — P2 工作台（v0.13.193，方案 AgentHub优化设计方案.md §4.3）
 * 首页注意力排序：待人工验收 > 失败24h > code_stale/异常 > 终端等待 > 运行中 > 已停止折叠。
 * 数据源全部是既有端点：/api/agents（AGENTS 全局）、/health（HUB_HEALTH）、/api/tasks/queue。
 * 纪律：只读渲染，不新增写端点；排序规则固定，不让用户先配置。
 */
const WB_DONE_S = 24 * 3600;  /* 「失败 24h 内」窗口 */

/* 任务队列缓存：数据源 /api/tasks/runs（L0 test_contracts 只校路径存在性，本端点实测在册） */

function wbClassify(a) {
  /* 返回 {rank, label, state}：rank 越小越靠前；state 用于徽章色。 */
  if (a.kind !== 'agent') return { rank: 99, label: '基础设施', state: 'infra' };
  const rt = a.rt_state || '';
  if (rt === 'waiting_input' || rt === 'waiting') return { rank: 4, label: '终端等待', state: 'wait' };
  if (a.verdict === 'error' || a.verdict === 'unusable' || a.verdict === 'broken')
    return { rank: 3, label: '异常 ' + ((a.verdict_reason || '').slice(0, 24)), state: 'err' };
  if (a.attested === true || a.status === 'running') return { rank: 5, label: '运行中', state: 'run' };
  if (a.status === 'stopped') return { rank: 6, label: '已停止', state: 'stop' };
  return { rank: 5, label: '可启动', state: 'ok' };
}

function wbStaleLine() {
  const h = HUB_HEALTH || null;
  if (!h) return null;
  if (h.needs_restart === true)
    return '陈旧码：运行 ' + String(h.git_sha_boot || '?').slice(0, 7) + ' vs 磁盘 ' + String(h.git_sha_now || '?').slice(0, 7) + '（需重启）';
  if (h.code_stale === true)
    return '陈旧码：' + (h.code_stale_reason || '已改未重启');
  return '自证一致 ' + String(h.git_sha_boot || '?').slice(0, 7);
}

function wbTasksLine() {
  if (!WB_TASKS) return null;
  const submitted = WB_TASKS.submitted;
  const failed24h = WB_TASKS.failed_24h;
  if (submitted == null && failed24h == null) return null;  /* 任务面不可用：整行省略 */
  if (!submitted && !failed24h) return null;
  return ('待人工验收 ' + (submitted || 0) + ' · 失败(24h) ' + (failed24h || 0));
}

function renderWorkbench() {
  const el = $('wbAttention');
  if (!el) return;
  const rows = [];
  /* 0. 读令牌门横幅（v0.13.195）：非本机打开且 /health.read_auth.state!=ok
     ⇒ 红色横幅 + 「输入令牌」按钮（走 termToken() 既有弹窗入口）。 */
  const ra = (HUB_HEALTH && HUB_HEALTH.read_auth) || null;
  if (ra && ra.state !== 'ok' && !(location.hostname === '127.0.0.1' || location.hostname === 'localhost')) {
    rows.push({ rank: 0, html: '<span class="wb-ico !">🔒</span> 读接口需凭据：当前访问非本机，已存令牌无效或未存'
      + '<button class="btn ghost sm" data-wbact="token">输入令牌</button>' });
  }
  /* 1. 自证行（C code_stale 或异常） */
  const stale = wbStaleLine();
  if (stale && /需重启|已改未重启/.test(stale))
    rows.push({ rank: 3, html: '<span class="wb-ico !">!</span> 陈旧码 <span class="wb-stxt">' + escapeHtml(stale) + '</span><button class="btn ghost sm" data-wbact="restart">重启</button>', rank: 3 });
  /* 2. 任务行（待验收/失败24h） */
  const tk = wbTasksLine();
  if (tk) rows.push({ rank: 2, html: '<span class="wb-ico ?">✎</span> 任务 <span class="wb-stxt">' + escapeHtml(tk) + '</span><button class="btn ghost sm" data-wbact="tasks">去验收</button>' });
  /* 3. Agent 行 */
  const byRank = {};
  AGENTS.forEach(a => {
    const c = wbClassify(a);
    (byRank[c.rank] = byRank[c.rank] || []).push({ a, c });
  });
  /* 2026-11-08 用户报「总览内容怎么变了」：旧实现把 rank 5（运行中/可启动）也塞进
     「需要你处理」⇒ 面板恒定列出全部 Agent，把品牌与统计压到首屏之外，且与面板标题
     的语义相反。这里只留真正需要人工介入的档位：3=异常 / 4=终端等待。
     正常态 rows 为空 ⇒ 下面把整块 #wbPanel 收起，总览恢复原布局。 */
  [3, 4].forEach(r => {
    (byRank[r] || []).forEach(x => {
      rows.push({
        rank: r,
        html: '<span class="s-badge ' + x.c.state + '" title="' + escapeHtml(x.a.id) + '"></span> ' +
               '<b>' + escapeHtml(x.a.name || x.a.id) + '</b> <span class="wb-stxt">' + escapeHtml(x.c.label) + '</span>' +
               '<button class="btn ghost sm" data-wbact="open" data-agent="' + escapeHtml(x.a.id) + '">打开</button>'
      });
    });
  });
  const panel = $('wbPanel');
  if (panel) panel.style.display = rows.length ? '' : 'none';
  if (!rows.length) {
    el.innerHTML = '';
    const stopEl = $('wbStopped');
    if (stopEl) stopEl.innerHTML = '';
    return;
  }
  /* 4. 已停止折叠组 */
  const stopped = (byRank[6] || []).map(x => x.a);
  const stoppedEl = $('wbStopped');
  if (stoppedEl) {
    stoppedEl.style.display = stopped.length ? '' : 'none';
    stoppedEl.innerHTML = '<div class="wb-hd">已停止（' + stopped.length + '）<button class="linklike" data-wbact="stopped">展开</button></div>' +
      '<div class="wb-stlist" style="display:none">' + stopped.map(x =>
        '<div class="wb-row off"><span class="s-badge stop"></span> <b>' + escapeHtml(x.name || x.id) + '</b>' +
        '<button class="btn ghost sm" data-wbact="open" data-agent="' + escapeHtml(x.id) + '">打开</button></div>').join('') + '</div>';
  }
  el.innerHTML = rows.map(r => '<div class="wb-row" data-rank="' + r.rank + '">' + r.html + '</div>').join('') ||
    '<div class="wb-row"><span class="hint">全部正常。还没有纳管对象 → 点「自动扫描」。</span></div>';
}

async function loadWbTasks() {
  try {
    /* 2026-12-05（性能）：只取**任务计数**，不取 agent 清单。
       为什么：本函数由 loadAgents 在同一个 30s 周期里调用，而 loadAgents 刚刚
       才打过 /api/agents（同一个 discover_all：25 画像 + 15 个端口探活）。
       原实现打完整 wb-summary ⇒ 实测 10 分钟内 /api/agents 23 次 +
       wb-summary 22 次，同一份数据算两遍，wb-summary 单次 113ms。
       本函数只用 submitted / failed_24h（见 wbTasksLine），agent 面一律读
       AGENTS 全局 ⇒ `bits=tasks` 是不改语义的最小切面。 */
    const q = await api('/api/agents/wb-summary?bits=tasks');
    WB_TASKS = q;
    if (typeof renderWorkbench === 'function') renderWorkbench();
  } catch (e) { /* 任务面不可用不阻断首页：行省略 */ }
}
var WB_TASKS = null;  /* 顶层 var 避免 TDZ（06 分片 go() 早于本分片初始化，纪律同 01 声明） */
/* HUB_HEALTH 由 pollHealth 每 15s 写入（01-core-boot），本分片只读。 */

/* 委托：本页按钮不写 inline onclick（浮层纪律 §4.2），一律 data-* 走这里。 */
document.addEventListener('click', function (e) {
  const b = e.target.closest('[data-wbact]');
  if (!b) return;
  const act = b.dataset.wbact;
  if (act === 'token') {
    /* 读令牌门横幅的「输入令牌」：走 03 分片既有的 termToken()（prompt 一次存 localStorage），
       存好后下一次读请求自动带 header，横幅随 /health.read_auth 变 ok 消失。 */
    if (typeof termToken === 'function') { termToken(true); loadWbTasks(); }
    return;
  }
  if (act === 'open' && b.dataset.agent) {
    /* openAgent 不存在时落到既有入口 gotoChat（02-nav-and-poll.js），不另开新接口 */
    if (typeof gotoChat === 'function') gotoChat(b.dataset.agent, 'term');
    else if (typeof go === 'function') go('chat');
  }
  else if (act === 'tasks' && typeof go === 'function') go('tasks');
  else if (act === 'restart' && typeof restartHub === 'function') restartHub({ currentTarget: b });
  else if (act === 'stopped') { const l = b.closest('.wb-stlist'); if (l) l.style.display = l.style.display === 'none' ? '' : 'none'; }
});
/* 当前会话的结构化事件面板（P3 v1，自动关联）。 */
let evTimer = null;
let evLastSig = '';

function evToggle(show) {
  const termBody = document.querySelector('#termPane .term-body');
  const box = $('evBody');
  if (!termBody || !box) return;
  const want = (typeof show === 'boolean') ? show : (box.style.display === 'none');
  box.style.display = want ? 'flex' : 'none';
  termBody.style.display = want ? 'none' : '';
  if (want) { evLastSig = ''; evLoad(); if (!evTimer) evTimer = setInterval(evLoad, 2000); }
  else { if (evTimer) { clearInterval(evTimer); evTimer = null; } if (typeof termRepaint === 'function') termRepaint(true); }
}

function evItem(cls, key) {
  const list = $('evList'); if (!list) return null;
  const d = document.createElement('div');
  d.className = 'ev-item' + (cls ? ' ' + cls : '');
  if (key) { const k = document.createElement('span'); k.className = 'ev-k'; k.textContent = key; d.appendChild(k); }
  list.appendChild(d); return d;
}

function evScroll() { const l = $('evList'); if (l) l.scrollTop = l.scrollHeight; }
function _evTime(ts) { const m = /T(\d{2}:\d{2}:\d{2})/.exec(String(ts || '')); return m ? m[1] : ''; }

function evRender(ev) {
  if (!ev || typeof ev !== 'object') return;
  const t = ev.type, tm = _evTime(ev.ts), head = (tm ? tm + ' · ' : '') + t;
  if (t === 'turn_started') {
    const d = evItem('', head + ' · 第 ' + (ev.turn || '?') + ' 轮');
    if (ev.message) { const p = document.createElement('div'); p.className = 'ev-text'; p.textContent = ev.message; d.appendChild(p); }
  } else if (t === 'message_delta') {
    const d = evItem('ev-text', head); const b = document.createElement('div'); b.textContent = ev.text || ''; d.appendChild(b);
  } else if (t === 'tool_call' || t === 'tool_result') {
    const d = evItem('', head + (ev.name ? ' · ' + ev.name : '') + (ev.call_id ? ' · ' + String(ev.call_id).slice(0, 12) : ''));
    const det = document.createElement('details'), sum = document.createElement('summary');
    sum.textContent = (t === 'tool_call') ? '查看入参' : ('查看结果' + (ev.status ? ' · ' + ev.status : ''));
    const pre = document.createElement('pre'); const val = (t === 'tool_call') ? ev.input : ev.output;
    pre.textContent = (typeof val === 'string') ? val : JSON.stringify(val == null ? '' : val, null, 2);
    det.appendChild(sum); det.appendChild(pre); d.appendChild(det);
  } else if (t === 'usage') {
    const parts = []; Object.keys(ev).forEach(function (k) { if (['v','seq','ts','sid','turn_id','agent_id','type'].indexOf(k) < 0) parts.push(k + '=' + ev[k]); });
    evItem('', head + ' · ' + parts.join(' '));
  } else if (t === 'turn_completed') {
    evItem('', head + ' · success=' + !!ev.success + (ev.ms != null ? ' · ' + ev.ms + 'ms' : '') + (ev.reason ? ' · ' + ev.reason : ''));
  } else if (t === 'error') {
    const d = evItem('ev-error', head + ' · ' + (ev.reason || ''));
    if (ev.message) { const m = document.createElement('div'); m.textContent = ev.message; d.appendChild(m); }
  } else {
    const d = evItem('', head); const pre = document.createElement('pre'); pre.textContent = JSON.stringify(ev, null, 2); d.appendChild(pre);
  }
}

function evSummary(d) {
  const el = $('evSum'); if (!el) return;
  const s = d.summary || {}; const bits = [];
  if (d.session_id) bits.push('会话 ' + String(d.session_id).slice(0, 8));
  if (d.transcript) bits.push('转录 ' + String(d.transcript).slice(0, 8));
  if (s.turns != null) bits.push(s.turns + ' 轮');
  if (s.messages != null) bits.push(s.messages + ' 条回复');
  if (s.tool_calls != null) bits.push(s.tool_calls + ' 次工具');
  if (s.tokens != null) bits.push('上下文 ' + s.tokens + ' tokens');
  if (s.duration_ms != null) bits.push('时长 ' + Math.round(s.duration_ms / 1000) + 's');
  bits.push(d.live ? '● 进行中' : '已结束');
  el.textContent = bits.join(' · '); el.className = 'ev-sum' + (d.live ? ' live' : '');
}

function evRenderAll(d) {
  evSummary(d);
  const hint = $('evSidHint'); if (hint) hint.textContent = d.agent_id || '';
  if (d.supported === false) {
    const list = $('evList'); if (list) { list.textContent = ''; const x = document.createElement('div'); x.className = 'hint'; x.textContent = d.note || '该会话类型暂不支持结构化事件。'; list.appendChild(x); }
    return;
  }
  const sig = JSON.stringify([d.transcript, d.total_events, d.live, d.summary && d.summary.updated]);
  if (sig === evLastSig) return; evLastSig = sig;
  const list = $('evList'); if (!list) return; list.textContent = '';
  const evs = d.events || [];
  if (!evs.length) { const x = document.createElement('div'); x.className = 'hint'; x.textContent = d.note || '当前会话还没有可展示的事件。'; list.appendChild(x); return; }
  evs.forEach(evRender); evScroll();
}

function evLoad() {
  const hint = $('evSidHint');
  if (!termSid) {
    if (hint) hint.textContent = '无活动会话';
    const list = $('evList'); if (list) { list.textContent = ''; const x = document.createElement('div'); x.className = 'hint'; x.textContent = '先在左侧打开一个终端会话，事件会随该会话自动展示。'; list.appendChild(x); }
    return;
  }
  const sid = termSid;
  fetch('/api/term/sessions/' + encodeURIComponent(sid) + '/events?limit=300', { credentials: 'same-origin', cache: 'no-store' })
    .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
    .then(function (d) { if (sid !== termSid) return; evRenderAll(d); })
    .catch(function (e) { const el = $('evSum'); if (el) el.textContent = '事件读取失败：' + e.message; });
}

function evInterrupt() {
  if (!termSid) { toast('当前没有活动会话', 'err'); return; }
  if (typeof termSend !== 'function') { toast('终端未连接', 'err'); return; }
  termSend('\x03'); toast('已向当前会话发送 Ctrl+C', 'ok');
}
/* 17-apps.js — 「应用」（CLI Apps）页 · 2026-11-25
 *
 * 数据源：`/api/apps`（目录+已装）、`/api/apps/installed`、`/api/apps/health`。
 * 实现在 hub 的 `src/api_apps.py`，后端是 vendored 的 nanobot 应用模块（字节级副本）。
 *
 * 纪律：
 * ① 只读渲染走 api()；所有写动作（装/卸/更新/测试/运行）都**先弹确认**——
 *    它们会真的跑 npm/pip 装包或起子进程，误点一次就是全机环境变化；
 * ② 装完的「技能桥」结果必须显示出来（`skill_bridge.linked=false` 是**降级不是失败**，
 *    藏起来就等于让 agent 静默找不到这个应用，判例 268）；
 * ③ 契约只有 `/api/apps*` 这几个端点，别在前端拼第二条数据源。
 */
/* 用 var 而不是 let：go()/initSidebar() 在更早的分片里就会读到这三个名字，
   let 会构成 TDZ（tests/test_tdz_order.py 判据），var 提升后是 undefined 而不是崩。 */
var appsLoaded = false;
var appsRows = [];
var appsOnlyInstalled = false;
var appsHealth = null;

function appsEsc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

async function loadApps(force) {
  const hint = $('appsHint');
  const body = $('appsBody');
  if (!body) return;
  if (force) appsOnlyInstalled = false;
  if (hint) hint.textContent = '加载目录…';
  try {
    const [cat, health] = await Promise.all([
      api(appsOnlyInstalled ? '/api/apps/installed' : '/api/apps'),
      appsHealth ? Promise.resolve(appsHealth) : api('/api/apps/health').catch(() => null),
    ]);
    appsHealth = health;
    appsRows = (cat && cat.apps) || [];
    appsRender(cat);
  } catch (e) {
    if (hint) hint.textContent = '目录加载失败：' + (e && e.message ? e.message : e);
    body.innerHTML = '';
  }
}

function appsRender(cat) {
  const hint = $('appsHint');
  const body = $('appsBody');
  if (!body) return;
  const q = ($('appsQ') && $('appsQ').value || '').trim().toLowerCase();
  const rows = appsRows.filter(r => {
    if (appsOnlyInstalled && !r.installed) return false;
    if (!q) return true;
    return fuzzyMatch([[r.name, 3], [r.display_name, 2], [r.description, 1]], q) > 0;
  });
  const installed = appsRows.filter(r => r.installed).length;
  if (hint) {
    const h = appsHealth || {};
    const notes = (h.notes || []).join('；');
    hint.textContent = (cat && cat.catalog_updated_at ? '目录缓存 ' + cat.catalog_updated_at + ' · ' : '')
      + '共 ' + appsRows.length + ' 条 / 已装 ' + installed
      + (h.yaml === false ? ' · ⚠ PyYAML 缺失（技能用 fallback 模板）' : '')
      + (notes ? ' · ' + notes : '');
  }
  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="5" class="hint">'
      + (q ? '没有匹配「' + appsEsc(q) + '」的应用' : '目录为空：先点「刷新目录」拉一次远程注册表')
      + '</td></tr>';
    return;
  }
  body.innerHTML = rows.map(r => {
    const name = String(r.name || '');
    const ins = !!r.installed;
    const btns = ins
      ? '<button class="btn ghost sm" data-appact="run" data-app="' + appsEsc(name) + '">运行</button>'
        + '<button class="btn ghost sm" data-appact="test" data-app="' + appsEsc(name) + '">测试</button>'
        + '<button class="btn ghost sm" data-appact="update" data-app="' + appsEsc(name) + '">更新</button>'
        + '<button class="btn ghost sm" data-appact="uninstall" data-app="' + appsEsc(name) + '">卸载</button>'
      : '<button class="btn ghost sm" data-appact="install" data-app="' + appsEsc(name) + '">安装</button>';
    return '<tr>'
      + '<td>' + appsEsc(r.display_name || name) + '<div class="hint" style="font-size:11px">' + appsEsc(name) + '</div></td>'
      + '<td>' + appsEsc(r.category || '-') + '</td>'
      + '<td>' + (ins ? '已装' : '-') + '</td>'
      + '<td class="hint" style="max-width:320px">' + appsEsc((r.description || '').slice(0, 110)) + '</td>'
      + '<td style="white-space:nowrap">' + btns + '</td>'
      + '</tr>';
  }).join('');
}

function appsOut(text) {
  const el = $('appsOut');
  if (!el) { toast(text, 'ok'); return; }
  el.style.display = '';
  el.textContent = text;
}

async function appsAct(name, act) {
  if (!name) return;
  if (!window.confirm(appsConfirmText(name, act))) return;
  appsOut('[' + act + '] ' + name + ' …（最长 5 分钟，别关页面）');
  try {
    let data;
    if (act === 'run') {
      const raw = ($('appsArgs') && $('appsArgs').value || '').trim();
      data = await api('/api/apps/' + encodeURIComponent(name) + '/run',
        { method: 'POST', body: JSON.stringify({ args: raw ? raw.split(/\s+/) : [] }) });
      appsOut(data.output || '(无输出)');
      return;
    }
    data = await api('/api/apps/' + encodeURIComponent(name) + '/' + act, { method: 'POST' });
    const bridge = data && data.skill_bridge;
    const msg = (data && data.last_action && data.last_action.message) || (act + ' 完成');
    appsOut(msg + '\n' + (bridge
      ? '技能桥：' + (bridge.linked ? '已链接 ' : '未链接 ') + (bridge.link || '') + ' — ' + (bridge.reason || '')
      : '技能桥：本次响应未包含'));
    await loadApps(false);
  } catch (e) {
    appsOut('[' + act + '] 失败：' + (e && e.message ? e.message : e));
  }
}

function appsConfirmText(name, act) {
  const map = {
    install: '装 ' + name + '：会真的执行 npm/pip 全局安装，改全机环境。继续？',
    uninstall: '卸 ' + name + '：会卸包 + 删技能目录 + 收软链，不可自动回滚。继续？',
    update: '更新 ' + name + ' 到注册表最新版？',
    test: '对 ' + name + ' 跑一次 `--help` 验证可用性？',
    run: '用上方参数运行 ' + name + '？（工作目录锁在工作区内）',
  };
  return map[act] || (act + '：' + name + '？');
}

function appsToggleInstalled() {
  appsOnlyInstalled = !appsOnlyInstalled;
  const b = $('appsOnlyBtn');
  if (b) b.textContent = appsOnlyInstalled ? '看全部' : '只看已装';
  loadApps(false);
}

async function appsBridge() {
  try {
    const d = await api('/api/apps/bridge', { method: 'POST' });
    appsOut('技能桥重扫：' + (d.count || 0) + ' 个已装应用\n'
      + (d.items || []).map(i => i.name + ' → ' + (i.linked ? 'ok' : i.reason)).join('\n'));
    await loadApps(false);
  } catch (e) {
    appsOut('重扫失败：' + (e && e.message ? e.message : e));
  }
}

/* 事件委托：表体按钮与顶栏按钮都走 data-appact，不写 inline onclick
   （侧栏/表单内 inline onclick 会旁路委托，判例 39）。 */
document.addEventListener('click', function (ev) {
  const t = ev.target && ev.target.closest ? ev.target.closest('[data-appact]') : null;
  if (!t) return;
  const act = t.getAttribute('data-appact');
  const name = t.getAttribute('data-app');
  if (act === 'bridge') { appsBridge(); return; }
  if (act === 'refresh') { loadApps(true); return; }
  if (act === 'only') { appsToggleInstalled(); return; }
  appsAct(name, act);
});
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
})();// 20-memory-page.js — 记忆页函数（T-30 第一段，2026-12-14）
// 来源：04-terminal-ws.js 记忆段的顶层 function 声明（38 个）；顶层 const 留 04 原位。

function srcTag(srcName) {
  const key = String(srcName || '');
  const abbr = SRC_ABBR[key] || (key.slice(0, 2).toUpperCase() || '??');
  const cls = (key === 'turbovec' || key === 'xerj' || key === 'local') ? 'src-index'
    : (key.indexOf('session') >= 0 || key === 'claude_mem') ? 'src-session'
    : 'src-doc';
  return '<span class="tag src-' + cls + '" title="' + escapeHtml(key) + '" style="align-self:flex-start">' +
    escapeHtml(abbr) + '</span>';
}

function fedBadges(d) {
  return (d.backends || []).map(b => {
    const col = b.ok ? (b.count ? 'var(--st-running)' : 'var(--st-installed)') : 'var(--st-error)';
    const nm = b.ok ? b.name : b.name + ' 挂了';
    return '<span style="display:inline-flex;align-items:center;gap:3px;margin-right:10px">' +
      '<span class="hdot" style="background:' + col + '"></span>' +
      '<span class="hint">' + escapeHtml(nm) + (b.ok && b.count != null ? ' ' + b.count : '') +
      (b.error ? ' <span title="' + escapeHtml(String(b.error).slice(0, 100)) + '">?</span>' : '') + '</span></span>';
  }).join('');
}

function semStateHint(d) {
  return (d && d.semantic_state === 'none_degraded') ? ' · 未启用语义（仅词法）' : '';
}

async function memFedSearch() {
  const q = ($('memFedQ') ? $('memFedQ').value : '').trim();
  if (!q) { toast('输入检索词', 'err'); return; }
  const sources = Array.from($('memFedSrcs').selectedOptions).map(o => o.value).join(',');
  const hint = $('memFedHint');
  if (hint) hint.textContent = '检索中…';
  boxBusy('memFedResults', '联邦检索中…');
  const badges = $('memFedBadges');
  try {
    /* v0.13.65 D1.5：全不选时的兜底从 local,tdai 升到快路联邦集，与后端
     memory.FED_FAST_SOURCES 逐字一致（workbuddy 47 / claude_mem 148 / claude_projects
     261ms 三个实测快源）；慢三路（pi/codex/archived）不默认开——实测 rg 超时
     1.9~2.5s，默认带上等于每次检索都等 3s。等 A4 索引投影落地后再扩。 */
    const d = await api('/api/memory/search?q=' + encodeURIComponent(q) + '&sources=' + encodeURIComponent(sources || 'local,tdai,claude_mem,workbuddy_memory,claude_projects'));
    if (hint) hint.textContent = (d.count || 0) + ' 条 · ' + (d.took_ms || '?') + 'ms · ' + (d.engine || 'none') + semStateHint(d);
    /* 逐路徽标：绿=ok 有命中 / 黄=ok 零命中 / 红=挂了（点名，不糊成绿） */
    if (badges) badges.innerHTML = fedBadges(d);
    renderQueryBar('memFedQueryBar', q, d.count || 0, 'memFedClear');
    $('memFedResults').innerHTML = (d.memories || []).map(m =>
      '<div class="mem-item"><span class="tag ' + (m.category || m.type || 'fact') + '" style="align-self:flex-start">' +
      escapeHtml(m.category || m.type || m.layer || '?') + '</span>' +
      '<p>' + escapeHtml(String(m.content || '').slice(0, 300)) +
      '<br><span class="hint">' + escapeHtml(m.source || m.id || '') + '</span></p></div>').join('') ||
      '<div class="hint">零命中。' + ((d.degraded || []).length ? '降级路：' + d.degraded.join(',') + '（清单不完整，不代表没资产）' : '全部路可用且零命中（真没有）') + '</div>';
  } catch (e) {
    if (hint) hint.textContent = '加载失败';
    boxFail('memFedResults', e, 'memFedSearch');
  }
}

function renderQueryBar(id, q, n, clearFn) {
  const bar = $(id);
  if (!bar) return;
  bar.style.display = '';
  bar.innerHTML = '<span class="hint">当前检索「<b>' + escapeHtml(q) + '</b>」· ' + n + ' 条</span>' +
    '<button class="btn ghost sm" onclick="' + clearFn + '()">清空 ↺</button>';
}

function memFedClear() {
  const bar = $('memFedQueryBar');
  if (bar) { bar.style.display = 'none'; bar.innerHTML = ''; }
  const results = $('memFedResults');
  if (results) results.innerHTML = '输入关键词开始联邦检索';
  const badges = $('memFedBadges');
  if (badges) badges.innerHTML = '';
  const hint = $('memFedHint');
  if (hint) hint.textContent = '';
  const input = $('memFedQ');
  if (input) input.value = '';
  /* 注意：CENTER_HEALTH 故意不清（见函数头注释③） */
}

function mxLegacyToggle(el) {
  if (!el.open || el.dataset.loaded) return;
  el.dataset.loaded = '1';
  loadMemories(); loadDoc('l2'); loadDoc('l3');
  memArchList();   // v0.13.161：抽屉里新增的 ARCH 段，同懒加载纪律
}

function mxCatOptions(cur) {
  return Object.keys(MX_CAT_LABEL).map(k =>
    '<option value="' + k + '"' + (k === cur ? ' selected' : '') + '>' +
    MX_CAT_LABEL[k] + '</option>').join('');
}

function memRowHtml(m) {
  const id = Number(m.id);
  const cat = String(m.category || 'fact');
  const catLabel = MX_CAT_LABEL[cat] || cat;
  if (id === MX_EDIT_ID) {
    return '<div class="mem-item" data-edit="1">' +
      '<div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:6px">' +
      '<textarea class="doc" id="memEditBox" style="min-height:64px">' + escapeHtml(m.content || '') + '</textarea>' +
      '<div class="toolbar" style="margin:0">' +
      '<select id="memEditCat" aria-label="分类" style="max-width:120px">' + mxCatOptions(cat) + '</select>' +
      '<button class="btn sm" onclick="saveMemoryEdit(' + id + ', this)">保存</button>' +
      '<button class="btn ghost sm" onclick="cancelMemoryEdit()">取消</button>' +
      '</div></div></div>';
  }
  return '<div class="mem-item">' +
    '<span class="tag ' + escapeHtml(cat) + '" style="align-self:flex-start">' + escapeHtml(catLabel) + '</span>' +
    '<p>' + escapeHtml(m.content || '') +
    '<br><span class="hint">' + escapeHtml(m.source || '') + ' · ' +
    escapeHtml(String(m.created_at || '').slice(0, 10)) + '</span></p>' +
    '<div style="display:flex;gap:4px;flex:none">' +
    '<button class="btn ghost sm" onclick="startMemoryEdit(' + id + ')" title="编辑这条便签">' + ico('pencil') + '</button>' +
    '<button class="btn sm danger" onclick="delMemory(' + id + ')" title="删除这条便签（软删）">' + ico('x') + '</button>' +
    '</div></div>';
}

function renderMemRows() {
  const box = $('memList');
  if (!box) return;
  const filtered = ($('memQ') && $('memQ').value.trim()) || ($('memCat') && $('memCat').value);
  box.innerHTML = MX_L1_ROWS.map(memRowHtml).join('') ||
    '<div class="hint">' + (filtered ? '当前筛选零命中。' : '空空如也。可手动添加，或由指挥官/外部 Hook 写入。') + '</div>';
}

function startMemoryEdit(id) {
  MX_EDIT_ID = Number(id);
  renderMemRows();
  const t = $('memEditBox');
  if (t) { t.focus(); t.setSelectionRange(t.value.length, t.value.length); }
}

function cancelMemoryEdit() { MX_EDIT_ID = 0; renderMemRows(); }

async function saveMemoryEdit(id, btn) {
  const box = $('memEditBox'), cat = $('memEditCat');
  const content = box ? box.value.trim() : '';
  if (!content) { toast('内容不能为空', 'err'); return; }
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
  try {
    await api('/api/memory/l1/' + id, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content: content, category: cat ? cat.value : 'fact' })
    });
    MX_EDIT_ID = 0;
    toast('已更新', 'ok');
    loadMemories();
  } catch (e) {
    toast(e.message, 'err');
    if (btn) { btn.disabled = false; btn.textContent = old; }
  }
}

function memQDebounced() {
  if (memQTimer) clearTimeout(memQTimer);
  memQTimer = setTimeout(loadMemories, 300);
}

async function loadMemories() {
  const p = new URLSearchParams();
  const q = ($('memQ') && $('memQ').value.trim()) || '';
  if (q) p.set('q', q);
  if ($('memCat') && $('memCat').value) p.set('category', $('memCat').value);
  boxBusy('memList');
  try {
    const d = await api('/api/memory/l1?' + p.toString());
    MX_L1_ROWS = d.memories || [];
    /* Task4 排序：recent=最近写入，cat=分类后最近（前端排序，后端分页不变） */
    const sort = ($('memSort') && $('memSort').value) || 'recent';
    MX_L1_ROWS.sort((a, b) => sort === 'cat'
      ? String(a.category || '').localeCompare(String(b.category || '')) || String(b.created_at || '').localeCompare(String(a.created_at || ''))
      : String(b.created_at || '').localeCompare(String(a.created_at || '')));
    MX_L1_TOTAL = (typeof d.total === 'number') ? d.total : MX_L1_ROWS.length;
    MX_L1_LIMIT = d.limit || 50;
    MX_EDIT_ID = 0;
    const hint = $('memListHint');
    if (hint) {
      const shown = MX_L1_ROWS.length;
      hint.textContent = (q || p.get('category'))
        ? '筛选结果 ' + shown + ' 条 / 全部 ' +
          ((typeof d.total_unfiltered === 'number') ? d.total_unfiltered : MX_L1_TOTAL) + ' 条'
        : '共 ' + MX_L1_TOTAL + ' 条' +
          (d.truncated ? '，当前显示最近 ' + shown + ' 条（上限 ' + MX_L1_LIMIT + '）' : '');
    }
    renderMemRows();
    memStaleNote();   // C：用实测口径刷新「本机旧层档案」陈旧标识
  } catch (e) {
    boxFail('memList', e, 'loadMemories');   // 失败上屏（不再只 toast——列表区停旧内容=分不清挂没挂）
  }
}

async function addMemory(btn) {
  const el = $('memNew');
  const c = el ? el.value.trim() : '';
  if (!c) { toast('内容不能为空', 'err'); return; }
  const cat = ($('memNewCat') && $('memNewCat').value) || 'fact';
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '写入中…'; }
  try {
    await api('/api/memory/l1', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content: c, category: cat, source: 'web' }) });
    el.value = ''; toast('已保存', 'ok'); loadMemories();
  } catch (e) { toast(e.message, 'err'); }
  finally { if (btn) { btn.disabled = false; btn.textContent = old; } }
}

async function delMemory(id) {
  if (!confirm('删除这条记忆？（软删，可在审计里追溯）')) return;
  try { await api('/api/memory/l1/' + id, { method: 'DELETE' }); loadMemories(); } catch (e) { toast(e.message, 'err'); }
}

async function loadDoc(lv) {
  const st = $(lv + 'Status');
  try {
    const d = await api('/api/memory/' + lv);
    $(lv + 'content').value = d.content || '';
    $(lv + 'manual').value = d.manual || '';
    if (st) {
      st.style.color = '';
      st.textContent = d.updated_at
        ? '更新于 ' + String(d.updated_at).slice(0, 16).replace('T', ' ') +
          ' · 正文 ' + ((d.content || '').length) + ' 字符 · manual ' + ((d.manual || '').length) + ' 字符'
        : '尚无内容（保存后会显示更新时间）';
    }
    memStaleNote();   // C：L2/L3 也参与陈旧口径
  } catch (e) {
    // 旧版这里 `catch (e) { /* 首次为空 */ }` —— 读失败与"首次为空"长得一模一样，
    // 用户对着空 textarea 点保存就会把服务端内容覆盖成空串。失败必须上屏。
    if (st) { st.style.color = 'var(--danger)'; st.textContent = '读取失败：' + e.message; }
  }
}

function mxDocDirty(lv) {
  const st = $(lv + 'Status');
  if (st) { st.style.color = 'var(--warn)'; st.textContent = '有未保存的修改'; }
}

function mxSet(id, v) { const e = $(id); if (e) e.textContent = v; }

function mxMs(v) { return (v === null || v === undefined) ? '—' : (Math.round(v * 10) / 10) + ' ms'; }

function mvAgo(iso) {
  if (!iso) return '—';
  const t = Date.parse(iso);
  if (isNaN(t)) return '—';
  const s = Math.max(0, (Date.now() - t) / 1000);
  if (s < 90) return Math.round(s) + ' 秒前';
  if (s < 5400) return Math.round(s / 60) + ' 分钟前';
  if (s < 172800) return Math.round(s / 3600) + ' 小时前';
  return Math.round(s / 86400) + ' 天前';
}

function mvHHMM(dt) {
  return String(dt.getHours()).padStart(2, '0') + ':' + String(dt.getMinutes()).padStart(2, '0');
}

function mvDur(ms) {
  if (ms === null || ms === undefined) return '—';
  return ms < 1000 ? Math.round(ms) + 'ms' : (Math.round(ms / 100) / 10) + 's';
}

async function memVitals() {
  try {
    const d = await api('/api/memory/vitals');
    mvRender(d);
    CENTER_HEALTH.memory = d.verdict === 'error' ? 'err' : (d.verdict === 'ok' ? 'ok' : 'warn');
  } catch (e) {
    const strip = $('mvStrip'); if (strip) strip.dataset.verdict = 'error';
    mxSet('mvVerdict', '读取失败');
    mxSet('mvFacts', '');
    const asof = $('mvAsOf'); if (asof) asof.textContent = e.message;
    CENTER_HEALTH.memory = 'err';
  }
}

async function memMatrixLoad() {
  try {
    const d = await api('/api/memory/archive/matrix');
    MX_MATRIX_AGENTS = d.agents || [];
    const ua = d.unified_api || {};
    mxSet('mxMatrixApi', '统一接口 · 写 REST ' + (ua.rest || '/api/memory/archive') +
      ' · MCP ' + (ua.mcp_tool || 'hub_memory_archive') + ' · 读 ' +
      ((ua.read_tools || []).join(' / ')) + '（全部 agent 可用，写带身份与审计）');
    const body = $('mxMatrixBody');
    if (body) {
      body.innerHTML = (d.agents || []).map(a => {
        const srcs = (a.sources || []).map(s =>
          escapeHtml(s.id) + (s.enabled ? '' : '（停用）')).join('、') || '<span class="hint">—</span>';
        const when = a.last_write ? String(a.last_write).slice(0, 16).replace('T', ' ') : '—';
        return '<tr><td class="mx-a-id">' + escapeHtml(a.id) + '</td>' +
          '<td class="mx-a-srcs">' + srcs + '</td>' +
          '<td class="mx-a-cnt"><b>' + (a.archive_active || 0) + '</b>' +
          '<span class="sup"> / ' + (a.archive_superseded || 0) + '</span></td>' +
          '<td class="mx-a-when">' + escapeHtml(when) + '</td>' +
          '<td class="mx-flag ' + (a.mcp_wired ? 'on' : 'off') + '">' +
          (a.mcp_wired ? '已接' : '未接') + '</td></tr>';
      }).join('');
    }
    const st = d.stats || {};
    mxSet('mxMatrixStats', '质量门 · 活跃 ' + (st.active || 0) + ' 条 · 取代(去重/上限) ' +
      (st.superseded || 0) + ' 条 · 取代率 ' + Math.round((st.dedup_ratio || 0) * 100) + '% · ' +
      '近似阈值 simhash≤' + (st.simhash_max_dist || 0) + '/64 · 每 agent 上限 ' + (st.per_agent_cap || 0));
    memArchAgentsFill();
  } catch (e) {
    mxSet('mxMatrixApi', '读取失败：' + e.message);
    const body = $('mxMatrixBody');
    if (body) body.innerHTML = '<tr><td colspan="5" class="hint">读取失败：' + escapeHtml(e.message) + '</td></tr>';
  }
}

function memArchAgentsFill() {
  // 归档抽屉的提交方下拉：矩阵里 archive_active>0 或 manual/hub 恒列。懒填充——
  // 每次拉矩阵后同步一次，不单独发请求（一个数据源一个出口）。
  const sel = $('memArchAgent');
  if (!sel) return;
  const cur = sel.value;
  const opts = ['<option value="">全部提交方</option>'].concat(
    MX_MATRIX_AGENTS.filter(a => (a.archive_active || 0) > 0 || a.id === 'manual' || a.id === 'hub')
      .map(a => '<option value="' + escapeHtml(a.id) + '">' + escapeHtml(a.id) +
        '（' + (a.archive_active || 0) + '）</option>'));
  sel.innerHTML = opts.join('');
  sel.value = cur;
}

async function memManualSubmit(btn) {
  const box = $('memManNew');
  const content = box ? box.value.trim() : '';
  if (!content) { toast('内容不能为空', 'err'); if (box) box.focus(); return; }
  const cat = ($('memManCat') && $('memManCat').value) || 'fact';
  const note = ($('memManNote') && $('memManNote').value.trim()) || '';
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '提交中…'; }
  try {
    const d = await api('/api/memory/archive', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content: content, category: cat, agent: 'manual',
                             kind: 'manual', note: note })
    });
    if (d.status === 'duplicate') {
      toast('已存在相同记忆（#' + d.id + '），未重复入库', 'warn');
    } else if (d.status === 'superseded') {
      toast('已入库，旧版被标取代（#' + d.id + '）', 'ok');
    } else {
      toast('已补齐（#' + d.id + '）', 'ok');
    }
    if (box) box.value = '';
    const nt = $('memManNote'); if (nt) nt.value = '';
    memMatrixLoad();          // 矩阵计数与取代率即时刷新——刚写的必须看得见
    if ($('mxLegacyBox') && $('mxLegacyBox').open) memArchList();
  } catch (e) {
    toast(e.message, 'err');
  } finally { if (btn) { btn.disabled = false; btn.textContent = old; } }
}

async function memArchList() {
  const p = new URLSearchParams();
  const ag = $('memArchAgent'), ct = $('memArchCat');
  if (ag && ag.value) p.set('agent', ag.value);
  if (ct && ct.value) p.set('category', ct.value);
  // 取代行必须进抽屉：降噪 + 「已被 #N 取代」标记是给浏览器看的证据，
  // 不带 include_superseded 后端只回活跃行，标记就成死代码（UI 探针实测抓到）。
  p.set('include_superseded', '1');
  boxBusy('memArchList');
  try {
    const d = await api('/api/memory/archive?' + p.toString());
    const hint = $('memArchHint');
    if (hint) {
      const all = (typeof d.total_unfiltered === 'number') ? d.total_unfiltered : d.total;
      hint.textContent = (ag && ag.value) || (ct && ct.value)
        ? '筛选结果 ' + d.count + ' 条 / 全部 ' + all + ' 条'
        : '共 ' + d.total + ' 条' + (d.truncated ? '，当前显示最近 ' + d.count + ' 条（上限 ' + d.limit + '）' : '');
    }
    $('memArchList').innerHTML = (d.memories || []).map(m => {
      const sup = m.status === 'superseded';
      return '<div class="mem-item"' + (sup ? ' style="opacity:.55"' : '') + '>' +
        '<span class="tag ' + escapeHtml(m.category || 'fact') + '" style="align-self:flex-start">' +
        escapeHtml(m.category || 'fact') + '</span>' +
        '<p>' + escapeHtml(m.content || '') + '<br><span class="hint">' +
        escapeHtml(m.source || '') + (m.kind === 'manual' ? ' · 手动补齐' : '') +
        (sup ? ' · 已被 #' + (m.superseded_by || '?') + ' 取代' : '') +
        ' · ' + escapeHtml(String(m.created_at || '').slice(0, 10)) + '</span></p></div>';
    }).join('') || '<div class="hint">' +
      ((ag && ag.value) || (ct && ct.value)
        ? '当前筛选零命中。'
        : '归档还是空的——上方「手动补齐」或 agent 经统一接口提交。') + '</div>';
  } catch (e) { boxFail('memArchList', e, 'memArchList'); }
}

function mvRender(d) {
  const strip = $('mvStrip'); if (!strip) return;
  strip.dataset.verdict = d.verdict || 'unknown';
  const s = d.summary || {};
  mxSet('mvVerdict', MV_VERDICT[d.verdict] || d.verdict || '未知');
  mxSet('mvFacts', d.verdict === 'unknown' ? '' :
    '源 ' + (s.sources_ok || 0) + '/' + (s.sources_total || 0) +
    (s.sources_off ? '（停用 ' + s.sources_off + '）' : '') +
    ' · 探针 ' + (s.probes_ok || 0) + '/' + (s.probes_total || 0));

  // as_of：不给「刚刚」这种模糊话——本次数据是几点采的、下次几点采，都写出来
  const asof = $('mvAsOf');
  if (asof) {
    if (!d.as_of) {
      asof.textContent = d.reason || '尚无探测结果（检查 agenthub-memvitals.timer）';
    } else {
      const now = new Date();
      const next = new Date(now.getTime());
      next.setSeconds(0, 0); next.setMinutes(Math.floor(now.getMinutes() / 10) * 10 + 10);
      // 2026-12-21 用户令：「无异常」是状态，跟在状态条行尾（不再单占一行）
      const noAnom = d.verdict && d.verdict !== 'unknown' && !(d.anomalies || []).length;
      asof.textContent = '探测于 ' + mvHHMM(new Date(d.as_of)) + '（' + mvAgo(d.as_of) + '）' +
        (d.stale ? ' · 数据已过期，定时器可能没在跑' : ' · 下次 ' + mvHHMM(next)) +
        (noAnom ? ' · 无异常' : '');
    }
  }

  // 异常/说明清单：「无异常」已并到状态条行尾（见上）⇒ 这里只在真有条目时显示
  const box = $('mvAnoms');
  if (box) {
    const anoms = d.anomalies || [];
    const notes = d.notes || [];
    box.innerHTML = anoms.map(a => {
      const lvl = a.status === 'warn' ? 'warn' : 'error';
      return '<div class="mv-anom" data-level="' + lvl + '">' +
        '<b>' + escapeHtml(a.name || a.id || '') + '</b> ' +
        '<span class="mv-why">' + escapeHtml(a.reason || '') + '</span>' +
        (a.evidence ? '<details><summary>证据</summary><pre>' +
          escapeHtml(JSON.stringify(a.evidence, null, 1)) + '</pre></details>' : '') +
        '</div>';
    }).join('');
    // notes：可见但不染色 ⇒ 用 muted 左边框，不参与 verdict
    if (notes.length) {
      box.innerHTML += notes.map(n => '<div class="mv-anom" data-level="note">' +
        '<b>说明</b> <span class="mv-why">' + escapeHtml(n.name || '') + '：' +
        escapeHtml(n.reason || '') + '</span></div>').join('');
    }
    box.style.display = (anoms.length || notes.length) ? '' : 'none';
  }

  // 分源表：条数来自 fed_proj 分组（P0 已修「三行同数」），off 源划掉但仍列出
  const srcs = d.sources || [];
  const okN = srcs.filter(x => x.enabled && x.ok).length;
  const enN = srcs.filter(x => x.enabled).length;
  mxSet('mvSrcHint', '启用 ' + enN + ' 路 · 可用 ' + okN + ' 路 · 停用 ' +
    srcs.filter(x => !x.enabled).length + ' 路');
  const list = $('mvSrcs');
  if (list) {
    const head = '<div class="mx-src mx-hd">' +
      '<span></span><span class="mx-src-n">源</span>' +
      '<span class="mx-src-k">最新</span><span class="mx-src-c">条数</span>' +
      '<span class="mx-src-t">耗时</span></div>';
    list.innerHTML = head + (srcs.map(x => {
      const cls = !x.enabled ? 'off' : (x.ok ? 'ok' : 'bad');
      const cnt = (!x.enabled) ? '—'
        : ((typeof x.count === 'number') ? x.count.toLocaleString('zh-CN') + ' 条' : '—');
      const fresh = x.fresh_at ? mvAgo(x.fresh_at) : '—';
      let tail;
      if (!x.enabled) tail = '停用';
      else if (!x.ok) tail = '不可达';
      else if (typeof x.ms === 'number') tail = Math.round(x.ms) + 'ms';
      else tail = 'ok';
      const title = [x.reason, x.note].filter(Boolean).join(' · ');
      return '<div class="mx-src' + (x.enabled ? '' : ' off') + '" title="' + escapeHtml(title) + '">' +
        '<span class="mx-dot ' + cls + '"></span>' +
        '<span class="mx-src-n">' + escapeHtml(x.label || x.id || '') + '</span>' +
        '<span class="mx-src-k">' + escapeHtml(fresh) + '</span>' +
        '<span class="mx-src-c">' + cnt + '</span>' +
        '<span class="mx-src-t">' + escapeHtml(tail) + '</span>' +
        '</div>';
    }).join('') || '<div class="hint">无源</div>');
  }

  // 探针明细（折叠区的载荷）
  const hint = $('mvProbeHint');
  if (hint) hint.textContent = (s.probes_ok || 0) + '/' + (s.probes_total || 0) +
    ' ok · 采集 ' + mvDur(s.took_ms) + ' · L0 可达 · L1 新鲜 · L2 语义 · L3 一致性';
  const pbox = $('mvProbes');
  if (pbox) {
    pbox.innerHTML = (d.checks || []).map(c => {
      const cls = c.status === 'ok' ? 'ok' : (c.status === 'info' ? '' : 'bad');
      const why = c.reason ? ' · ' + c.reason : '';
      return '<div class="mv-chk">' +
        '<span class="mx-dot ' + cls + '"></span>' +
        '<span class="mv-chk-l">' + escapeHtml(c.layer || '') + '</span>' +
        '<span class="mv-chk-n">' + escapeHtml(c.name || c.id || '') + escapeHtml(why) + '</span>' +
        '<span class="mv-chk-r">' + escapeHtml(c.status || '') + '</span>' +
        '</div>';
    }).join('') || '<div class="hint">无检查项</div>';
  }
}

function mvToolsToggle(el) {
  if (!el.open || el.dataset.loaded) return;
  el.dataset.loaded = '1';
  memCtxPreview();
}

async function memCtxPreview(q) {
  const body = $('ctxBody');
  if (!body) return;
  const qq = typeof q === 'string' ? q.trim() : '';
  const url = '/api/memory/context?sources=' + encodeURIComponent(MX_FAST_SOURCES) +
    (qq ? '&q=' + encodeURIComponent(qq) : '');
  body.textContent = qq ? '按「' + qq + '」预检注入包…' : '读取注入包…';
  try {
    const d = await api(url);
    /* 实测形状（2026-10-03）：fed.sources 是**数字**不是数组（对数字取 .length ⇒ undefined）；
       总字符数在顶层 d.chars，fed.chars 只是联邦段贡献量（可为 0）；
       d.context 才是正文（无 d.text）。三处都按实测取，不猜。 */
    const fed = d.fed || {};
    const nSrc = (typeof fed.sources === 'number') ? fed.sources : ((fed.sources || []).length || 0);
    const failed = fed.failed || [];
    const head = (qq ? '查询「' + qq + '」· ' : '无查询词（注入最近记忆）· ') +
      '快路请求 ' + MX_FAST_SOURCES.split(',').length + ' 路 · 命中 ' + nSrc + ' 路 · 注入 ' +
      (typeof d.chars === 'number' ? d.chars : '—') + ' 字符（联邦段 ' +
      (typeof fed.chars === 'number' ? fed.chars : '—') + '）· 墙钟 ' + mxMs(d.took_ms) +
      (failed.length ? '\n注意：本次失败 ' + failed.length + ' 路 → ' + failed.join(', ') : '') +
      ((d.degraded || []).length ? '\n注意：降级 → ' + d.degraded.join(', ') : '') +
      '\n\n';
    body.textContent = head + (d.context || JSON.stringify(d).slice(0, 4000));
  } catch (e) {
    body.textContent = '注入包预检失败：' + e.message;
  }
}

function memStaleNote() {
  const el = $('mxStale'); if (!el) return;
  const l2 = ($('l2content') && $('l2content').value || '').trim();
  const l3 = ($('l3content') && $('l3content').value || '').trim();
  const dates = MX_L1_ROWS.map(r => String(r.created_at || '').slice(0, 10)).filter(Boolean).sort();
  const newest = dates.length ? dates[dates.length - 1] : '无';
  el.classList.toggle('is-stale', dates.length > 0 && dates[dates.length - 1] < MX_STALE_BEFORE);
  const total = (MX_L1_TOTAL === null) ? '—' : MX_L1_TOTAL;
  const shown = MX_L1_ROWS.length;
  el.innerHTML = '本机旧层与在役联邦记忆是<b>两套独立存储</b>：L1 共 <b>' + total + '</b> 条' +
    (shown !== Number(total) ? '（当前列表 ' + shown + ' 条）' : '') + '，最新 <b>' + newest + '</b>；' +
    'L2 自动内容 <b>' + l2.length + '</b> 字符（仅由 L1 压缩而来）；L3 人工确认区 <b>' + l3.length +
    '</b> 字符。上方「源健康 / 注入上下文包 / 联邦检索」展示的是在役记忆，不受这里改动影响；' +
    '「用 LLM 重建」只压缩<b>近 30 天</b>的 L1，不会更新此处显示。';
}

async function saveDoc(lv, btn) {
  const body = {};
  if (lv === 'l3') body.content = $(lv + 'content').value;
  body.manual = $(lv + 'manual').value;
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
  try {
    await api('/api/memory/' + lv, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    toast(lv.toUpperCase() + ' 已保存', 'ok');
    await loadDoc(lv);            // 回读 updated_at/字符数，避免状态行停在上一次
  } catch (e) { toast(e.message, 'err'); }
  finally { if (btn) { btn.disabled = false; btn.textContent = old; } }
}

async function rebuildL2(btn) {
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '重建中…（10–60s）'; }
  toast('LLM 压缩近 30 天 L1 → L2，请稍候…');
  try {
    const d = await api('/api/memory/l2/rebuild', { method: 'POST' });
    toast('L2 重建完成（' + d.items + ' 条，LLM: ' + d.llm + '）', 'ok');
    await loadDoc('l2');
  } catch (e) {
    toast('重建失败：' + e.message, 'err');
  } finally { if (btn) { btn.disabled = false; btn.textContent = old; } }
}

async function previewCtx(btn) {
  const q = ($('memQ') && $('memQ').value.trim()) || '';
  const box = $('mvToolsBox');
  if (box) { box.dataset.loaded = '1'; if (!box.open) box.open = true; }
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '预检中…'; }
  try {
    await memCtxPreview(q);
    const body = $('ctxBody');
    if (body && body.scrollIntoView) body.scrollIntoView({ block: 'nearest' });
  } finally { if (btn) { btn.disabled = false; btn.textContent = old; } }
}

async function loadSkills() {
  bindSkillTabs();   // 标题行 tab 的点击/键盘委托（幂等；视图可先于数据切换）
  bindUsageFilters();   // 权重榜三个下拉走委托（过滤打服务端，不在前端后过滤）
  bindStoreActions();   // 商店行的安装按钮走委托（数据来自远端，禁 inline onclick）
  boxBusy('skillList');
  try {
    // v0.13.128（PT-20261019-03）：显式要上限 1000。旧代码不传 limit ⇒ 后端默认 200，
    // 371 条里 12 路整路不可见，而界面把 200 当总量（探针原话「200 技能 / 21 路」）。
    // 后端仍可能截断（>1000 时）⇒ 读 total/truncated 并在统计条上明示，不静默。
    const d = await api('/api/skill/list?limit=1000');
    CENTER_HEALTH.skills = (d.degraded || []).length ? 'warn' : 'ok';
    SKILLS = d.items || d || [];
    SKILL_TOTAL = (d.total != null) ? d.total : SKILLS.length;
    SKILL_TRUNCATED = !!d.truncated;
    // 发现点下拉（过滤器 + 安装选择器共用）
    SKILL_ROUTES = (d.backends ? d.backends.filter(b => b.name !== 'tdai').map(b => b.name) : []) || [];
    const opt = SKILL_ROUTES.map(r => '<option value="' + r + '">' + r + '</option>').join('');
    $('skillRoute').innerHTML = '<option value="">全部发现点</option>' + opt;
    $('instFrom').innerHTML = opt;
    $('instTo').innerHTML = opt;
    mountPicks('instTo');   // v0.13.40：option 每次重写 ⇒ 芯片壳跟着重挂（函数幂等）
    $('instName').innerHTML = SKILLS.map(s => '<option value="' + escapeHtml(s.name) + '">' + escapeHtml(s.name) + '</option>').join('');
    $('skillHint').textContent = SKILL_TOTAL + ' 个技能 · ' + SKILL_ROUTES.length + ' 路发现点';
    if (SKILL_TRUNCATED) $('skillHint').textContent += '（本次只显示 ' + SKILLS.length + ' 条，单次有上限）';
    if ((d.degraded || []).length) $('skillHint').textContent += ' · 降级路：' + d.degraded.join(',');
    // 工具条那句同样不再写死（它与 skillHint 同源，不然后面会再次漂移）
    $('skillRouteHint').textContent = '点行或「查看」读正文（脱敏）';
  } catch (e) {
    CENTER_HEALTH.skills = 'err';
    boxFail('skillList', e, 'loadSkills');
  }
  // 诊断数据与主列表**分开拉**：自检/零调用失败不该把主列表一起拖黑。
  loadSkillStatus();
  loadSkillZombies();
  // v0.13.127 P1：调用徽标/统计条的数据源（/api/skill/invocations 的 summary.by_skill）。
  // 同样分开拉：它失败只掉徽标，不掉列表。
  loadSkillInvBadges();
  // 「查看」委托绑定（幂等；渲染器每次重建行，绑定只挂一次）
  bindSkillViewDelegation();
}

async function loadSkillInvBadges(rebuildRows) {
  try {
    const d = await api('/api/skill/invocations?days=7&limit=100');
    SKILL_INV_BY_SKILL = (d.summary && d.summary.by_skill) || {};
    SKILL_INV = d;
  } catch (e) {
    SKILL_INV_BY_SKILL = {};
    SKILL_INV = null;
  }
  renderSkillStats();
  if (rebuildRows !== false) renderSkillList();
}
// 21-chat-page.js — 对话页（chat 会话/模型/CWD/CloudCLI 直达）+ 会话导出
// 来源：04-terminal-ws.js 的 openChatSession… 与文末会话导出段。
// T-30 第二段（2026-12-14）：本分节的顶层状态声明按 TDZ 口径留 04-terminal-ws.js 原位
// （initSidebar 等加载期调用会同步读它们，见 tests/test_tdz_order.py）；函数与顶层绑定随段迁入。

async function openChatSession() {
  const box = $('chatMsgs');
  box.innerHTML = '';
  chatSessLoad();
  chatCwdLoad();
  const sid = lsGet(sessKey(chatPick));
  if (!sid) { box.innerHTML = '<div class="hint" style="margin:auto">开始新会话（' + escapeHtml(chatPick) + '）</div>'; return; }
  try {
    const d = await api('/api/sessions/' + encodeURIComponent(sid) + '/messages');
    for (const m of d.messages || []) {
      box.appendChild(renderChatMsg(m));
    }
  } catch (e) { lsRemove(sessKey(chatPick)); }
}

function renderChatMsg(m) {
  const el = document.createElement('div');
  el.className = 'msg ' + (m.role === 'user' ? 'user' : m.role === 'error' ? 'err' : 'assistant');
  el.textContent = m.content || '';
  return el;
}

async function chatSend() {
  const input = $('chatInput');
  const model = $('chatModel')?.value || '';
  const cwd = $('chatCwd')?.value || '';
  const msg = input.value.trim();
  if (!msg) return;
  const sendBtn = $('chatSendBtn');
  if (sendBtn) sendBtn.disabled = true;
  input.value = '';
  const box = $('chatMsgs');
  const me = document.createElement('div');
  me.className = 'msg user'; me.textContent = msg;
  box.appendChild(me); box.scrollTop = box.scrollHeight;
  let sid = lsGet(sessKey(chatPick));
  if (!sid) { sid = Math.random().toString(36).slice(2, 14); lsSet(sessKey(chatPick), sid); }
  const busy = document.createElement('div');
  busy.className = 'msg assistant'; busy.textContent = '回复中…';
  box.appendChild(busy);
  const body = { message: msg, session_id: sid, model: model, cwd: cwd || null };
  // 统一走 /api/agents/{id}/chat
  try {
    const d = await api('/api/agents/' + encodeURIComponent(chatPick) + '/chat',
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    busy.className = 'msg ' + (d.success ? 'assistant' : 'err');
    let txt = (d.response || d.error || JSON.stringify(d.hint || d));
    if (d.model) txt += '\n· model: ' + d.model;
    if (d.usage) txt += '\n· tokens: in ' + (d.usage.prompt_tokens || d.usage.input_tokens || '-') + ' / out ' + (d.usage.completion_tokens || d.usage.output_tokens || '-');
    busy.textContent = txt;
    chatSessLoad();  // 刷新会话列表（title 等信息更新）
  } catch (e) { busy.className = 'msg err'; busy.textContent = '[错误] ' + e.message; }
  if (sendBtn) sendBtn.disabled = false;
  box.scrollTop = box.scrollHeight;
}
/* 上一个合法值：付费档取消确认时回滚（与设置页 SET_MODEL_PREV 同语义，
   但两个下拉各自记忆 —— 切换 agent 会整表重渲染，共用一个变量会串档）。 */
async function loadChatModels(force) {
  const sel = $('chatModel');
  if (!sel) return;
  const cached = !force && CHAT_MODELS.length && (Date.now() - (CHAT_MODELS._ts || 0) < 60000);
  if (!cached) {
    try {
      const d = await api('/api/models');
      CHAT_MODELS = (d.models || []).map(m => ({ ...m, _groups: d.groups || {} }));
      CHAT_MODELS._ts = Date.now();
      CHAT_MODELS._src = d.source;
    } catch (e) {
      sel.innerHTML = '<option value="">模型加载失败</option>';
      return;
    }
  }
  // 当前 agent 的 value_prefix（与设置页保持一致：opencode 用 ccr/，其它为空）
  const pa = SET_AGENTS.find(x => x.id === chatPick) || {};
  const prefix = pa.value_prefix || '';
  // 当前 agent 默认 model（localStorage 记忆）
  const saved = lsGet('hub.model.' + chatPick) || '';
  // 按 vendor 分组
  const groups = (CHAT_MODELS._groups) || {};
  const groupedKeys = Object.keys(groups);
  let html = '<option value="">默认（网关路由）</option>';
  for (const gk of groupedKeys) {
    html += '<optgroup label="' + escapeHtml(gk) + '">';
    for (const mid of groups[gk]) {
      const m = CHAT_MODELS.find(x => x.id === mid);
      const label = modelOptionLabel(mid, m);   // 前置 [免费]/[付费]，值不变
      const val = prefix + mid;
      // 选中态：兼容旧存储（裸 ID）与新存储（带前缀）
      const isSel = (val === saved) || (mid === saved);
      html += '<option value="' + escapeHtml(val) + '"' + (isSel ? ' selected' : '') + '>' + escapeHtml(label) + '</option>';
    }
    html += '</optgroup>';
  }
  // 兜底：未分组的也展示
  const grouped = new Set(groupedKeys.flatMap(k => groups[k]));
  const leftovers = CHAT_MODELS.filter(m => !grouped.has(m.id));
  if (leftovers.length) {
    html += '<optgroup label="其他">';
    for (const m of leftovers) {
      const val = prefix + m.id;
      const isSel = (val === saved) || (m.id === saved);
      html += '<option value="' + escapeHtml(val) + '"' + (isSel ? ' selected' : '') + '>' + escapeHtml(modelOptionLabel(m.id, m)) + '</option>';
    }
    html += '</optgroup>';
  }
  sel.innerHTML = html;
  CHAT_MODEL_PREV = sel.value || '';
}
$('chatModel')?.addEventListener?.('change', e => {
  const sel = e.target;
  const a = SET_AGENTS.find(x => x.id === chatPick) || null;
  const meta = modelMetaFromValue(sel.value, a, CHAT_MODELS);
  /* 「默认（网关路由）」= 空值，不确认（它不指向具体计费模型）。 */
  if (meta && !modelConfirmPaid(meta.id, meta.m)) {
    sel.value = CHAT_MODEL_PREV;
    toast('已取消：' + meta.id + ' 按量计费', 'err');
    return;
  }
  CHAT_MODEL_PREV = sel.value;
  lsSet('hub.model.' + chatPick, sel.value);
});
function chatCwdLoad() {
  const sel = $('chatCwd');
  if (!sel) return;
  // 1) agent 画像默认 cwd（claude/jcode/hermes/bash）
  const a = entityById(chatPick);
  const profCwd = a && a.working_dir;
  // 2) localStorage 历史选择
  const saved = lsGet('hub.cwd.' + chatPick) || '';
  // 3) 合并去重
  const seen = new Set();
  const list = [];
  if (profCwd) { list.push({ v: profCwd, label: profCwd + ' ★画像' }); seen.add(profCwd); }
  if (saved && !seen.has(saved)) { list.push({ v: saved, label: saved + ' ★最近' }); seen.add(saved); }
  for (const d of DEFAULT_CWDS) {
    if (!seen.has(d)) { list.push({ v: d, label: d }); seen.add(d); }
  }
  sel.innerHTML = list.map(x => '<option value="' + escapeHtml(x.v) + '"' +
    (x.v === saved || (!saved && x.v === profCwd) ? ' selected' : '') + '>' + escapeHtml(x.label) + '</option>').join('');
}
function chatCwdCustom() {
  const cur = $('chatCwd')?.value || '';
  const v = prompt('自定义工作目录（绝对路径）', cur);
  if (v && v.trim()) {
    $('chatCwd').value = v.trim();
    lsSet('hub.cwd.' + chatPick, v.trim());
    toast('已设 cwd: ' + v.trim(), 'ok');
  }
}
$('chatCwd')?.addEventListener?.('change', e => {
  lsSet('hub.cwd.' + chatPick, e.target.value);
});
async function chatSessLoad() {
  const sel = $('chatSessList');
  if (!sel) return;
  const cur = lsGet(sessKey(chatPick)) || '';
  try {
    const d = await api('/api/sessions?agent_id=' + encodeURIComponent(chatPick) + '&limit=30');
    CHAT_SESSIONS = d.sessions || [];
    const opts = ['<option value="">当前会话</option>'];
    opts.push('<option value="__new__">新会话</option>');
    for (const s of CHAT_SESSIONS) {
      const title = (s.title || '未命名').slice(0, 24);
      const ts = (s.updated_at || '').slice(5, 16).replace('T', ' ');
      opts.push('<option value="' + escapeHtml(s.id) + '"' + (s.id === cur ? ' selected' : '') + '>' +
        escapeHtml(ts + ' · ' + title) + '</option>');
    }
    sel.innerHTML = opts.join('');
  } catch (e) { /* ignore */ }
}
function chatSessNew() {
  lsRemove(sessKey(chatPick));
  openChatSession();
  toast('已开新会话', 'ok');
}
async function chatSessRename() {
  const sid = lsGet(sessKey(chatPick));
  if (!sid) return toast('当前无会话', 'err');
  const cur = CHAT_SESSIONS.find(s => s.id === sid);
  const title = prompt('新标题', (cur && cur.title) || '');
  if (!title) return;
  try {
    await api('/api/sessions/' + encodeURIComponent(sid), { method: 'PATCH',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ title: title }) });
    chatSessLoad();
    toast('已重命名', 'ok');
  } catch (e) { toast(e.message, 'err'); }
}
$('chatSessList')?.addEventListener?.('change', async e => {
  const v = e.target.value;
  if (v === '__new__') { chatSessNew(); return; }
  if (!v) return;
  lsSet(sessKey(chatPick), v);
  openChatSession();
});
// T7：删除当前会话（后端 DELETE /api/sessions/{id} 连同消息一并清理）
async function chatSessDel() {
  const sid = lsGet(sessKey(chatPick));
  if (!sid) return toast('当前无会话', 'err');
  if (!confirm('删除当前会话 ' + sid.slice(0, 8) + ' 及其全部消息？不可恢复。')) return;
  try {
    await api('/api/sessions/' + encodeURIComponent(sid), { method: 'DELETE' });
    lsRemove(sessKey(chatPick));
    openChatSession();
    toast('会话已删除', 'ok');
  } catch (e) { toast(e.message, 'err'); }
}

/* applyChatMode 已内置：切换到 chat 模式时三联动刷新 */


/* ── CloudCLI 项目直达（v0.13.29 → v0.13.80 双出口）────────────────────────────
 * v0.13.80（2026-10-05）：cloudcli 拆出为 Agents 菜单独立子菜单，其原生界面
 * （:3010 embed）下方内嵌项目直达面板（renderCloudcliProjects，02-nav-and-poll.js）；
 * 本函数降级为「嵌入面板渲染失败时的兜底」：claude 详情抽屉点入时走这条旧路径。
 * 用户诉求（原始）：「cloudcli 项目检索要完善、无法加载本机所有项目、精确显示项目名称、
 * 点击对应项目快速开始」。
 * 列表：GET /api/cloudcli/projects（直读 auth.db，与 cloudcli 服务活死解耦）；
 * 启动：POST /api/cloudcli/start {path} → {sessionId, url} → iframe 直达
 * /session/{id}（gotoChat('cloudcli') 进 embed 面板后覆写 src——dataset 同步
 * 防 applyChatMode 重置；embed 顶栏地址行同步）。
 * 嵌入 iframe 的鉴权态由 cloudcli 自己的 localStorage 管（跨源但同浏览器持久，
 * 知识文档 50 号已证）；hub 不传 token 不越权。 */
async function loadCloudcliProjects() {
  const body = $('detailBody');
  if (!body) return;
  const holder = document.createElement('div');
  holder.id = 'ccProjects';
  holder.innerHTML = '<div class="hint" style="margin:10px 0 4px">CloudCLI 项目（本机全部）</div><div class="hint">加载中…</div>';
  body.appendChild(holder);
  try {
    const d = await api('/api/cloudcli/projects');
    if (!d.ok) {
      holder.innerHTML = '<div class="hint" style="margin:10px 0 4px">CloudCLI 项目</div>' +
        '<div class="hint" style="color:var(--st-error,var(--danger))">加载失败：' + escapeHtml(d.error || '?') + '</div>';
      return;
    }
    const rows = (d.projects || []).map(p =>
      '<div class="mem-item" style="gap:6px">' +
      '<p style="min-width:0"><b>' + escapeHtml(p.name) + '</b>' + (p.starred ? ' ★' : '') +
      (p.sessions ? ' <span class="hint">' + p.sessions + ' 会话</span>' : '') +
      '<br><span class="hint" style="font-family:var(--font-mono);font-size:var(--fs-xs)">' +
      escapeHtml(String(p.path).slice(0, 48)) +
      (p.last_activity ? ' · ' + String(p.last_activity).slice(5, 16).replace('T', ' ') : '') + '</span></p>' +
      '<button class="btn sm" style="align-self:center" data-sk-ccstart="' +
      escapeHtml(p.path) + '" title="在 CloudCLI 开始此项目的新会话">▶ 开始会话</button></div>').join('');
    holder.innerHTML = '<div class="hint" style="margin:10px 0 4px">CloudCLI 项目（' + (d.count || 0) + ' 个 · 点「开始会话」直达）</div>' +
      '<div class="tscroll" style="max-height:300px;overflow-y:auto">' + (rows || '<div class="hint">无项目</div>') + '</div>';
  } catch (e) {
    holder.innerHTML = '<div class="hint" style="margin:10px 0 4px">CloudCLI 项目</div>' +
      '<div class="hint" style="color:var(--st-error,var(--danger))">加载失败：' + escapeHtml(e.message || '') + '</div>';
  }
}

async function cloudcliStart(path) {
  toast('CloudCLI 创建会话中…');
  try {
    const d = await api('/api/cloudcli/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: path })
    });
    const full = 'http://127.0.0.1:3010' + (d.url || '');
    /* v0.13.80：cloudcli 独立子菜单成为原生界面入口。会话创建在 :3010 根域，
       跨源 iframe 里 cloudcli 自己的 localStorage 鉴权态与根页面同源（:3010），
       与 hub 面板里嵌的是否同一 iframe 无关。gotoChat('cloudcli') 进 embed 面板
       再覆写 src 到 /session/{id}（dataset 必须同步，防 applyChatMode 重置回实体
       ui.url）。地址行（embedUrlHint 的 span）同步显示。 */
    if (typeof gotoChat === 'function') gotoChat('cloudcli');
    const f = $('embedFrame');
    if (f) {
      const url = lanUrl(full);
      f.dataset.src = url;
      f.src = url;
      const hintTxt = $('embedUrlHint') ? $('embedUrlHint').querySelector('span') : null;
      if (hintTxt) hintTxt.textContent = url;
    }
    closeOverlay('detailDrawer');
    toast('会话已创建：' + (d.session_name || d.sessionId), 'ok');
  } catch (e) { toast('创建会话失败：' + e.message, 'err'); }
}

/* ── 会话导出（件 1 / spec §3）──────────────────────────────────────────
   三个实测出来的坑，决定了这里为什么长这样：
   ① 不能走 api()：它按方法决定是否带凭据，而 /api/sessions/export 是 **GET 却要写级鉴权**
      （后端显式 writeauth.decide_req(request, "POST")）⇒ 无凭据必 401。
   ② 不能用 api() 取体：它会 JSON.parse 成对象，CSV/JSON **文件字节**就毁了 ⇒ 必须 blob。
   ③ 凭据由浏览器会话 Cookie 自动携带（同源 fetch 默认带），不拼任何 token/URL。
   文案四态互斥（照抄 07-asset-panel.js 的红向口径）：**被拒绝不许说成"没有会话"**。
   窄屏口径：只加 1 个图标按钮，不做 format/redact 的一排开关（chrome 单行化优先级更高）；
   CSV 与 redact=0 走 API 参数，不在本轮做 UI（YAGNI，且给原文出口做 UI 需单独裁定）。 */
function exportStateOf(status, count, detail) {
  if (status === 503) return 'misconfig';
  if (status === 401) return 'need-token';   // 2026-11-07 起只有一种 401：未登录/会话失效
  if (status !== 200) return 'error';
  return (count > 0) ? 'ok' : 'empty';
}

function exportStateText(state, count, extra) {
  const n = (count == null || count < 0) ? '?' : String(count);
  const code = (extra && extra.status) ? String(extra.status) : '?';
  const hits = (extra && typeof extra.hits === 'number') ? extra.hits : 0;
  if (state === 'ok') {
    return '已导出 ' + n + ' 条会话（默认脱敏，命中 ' + hits + ' 处' +
           (hits > 0 ? '，正文已打码）' : '）');
  }
  if (state === 'empty') return '导出成功，但这个范围内确实是 0 条会话（文件是空的，不是被拒）';
  if (state === 'need-token') return '导出被拒：尚未登录 —— 不是没有会话。请先在 hub 登录后重试';
  if (state === 'bad-token') return '导出被拒：登录已失效 —— 不是没有会话。请刷新页面重新登录后重试';
  if (state === 'misconfig') return '导出被拒：服务端未配置口令（fail-closed）—— 不是没有会话';
  // 'error' 必须是**显式分支**而不是掉进兜底：闸门按状态名逐个点名（缺一个即红），
  // 而兜底留给"将来新增状态忘了配文案"这种情况 —— 那时也要说清不是没有会话。
  if (state === 'error') return '导出失败（HTTP ' + code + '）—— 不是没有会话';
  return '导出失败（未知状态 ' + state + '）—— 不是没有会话';
}

async function chatSessExport() {
  /* 2026-11-07：导出是数据外流动作，服务端按写端点同等鉴权；
     浏览器身份由 HttpOnly 会话 Cookie 自动携带，不再要 token。 */
  const p = new URLSearchParams({ format: 'json', limit: '1000',
                                  with_messages: '1', redact: '1' });
  if (chatPick) p.set('agent_id', chatPick);
  let r;
  try {
    r = await fetch('/api/sessions/export?' + p.toString(),
                    { credentials: 'same-origin' });
  } catch (e) {
    toast('导出失败：网络不可达（' + e.message + '）—— 不是没有会话', 'err');
    return;
  }
  const cnt = parseInt(r.headers.get('X-Export-Count') || '-1', 10);
  const hits = parseInt(r.headers.get('X-Export-Redacted-Hits') || '0', 10);
  if (r.status !== 200) {
    let detail = '';
    try { const d = await r.json(); detail = (d && d.detail) || ''; } catch (e) { detail = ''; }
    const st = exportStateOf(r.status, cnt, detail);
    toast(exportStateText(st, cnt, { status: r.status, hits: hits }), 'err');
    return;
  }
  let body;
  try { body = await r.blob(); } catch (e) {
    toast('导出失败：读不到响应体 —— 不是没有会话', 'err'); return;
  }
  const cd = r.headers.get('Content-Disposition') || '';
  const m = cd.match(/filename="?([^";]+)"?/);
  const name = (m && m[1]) || 'agent-hub-sessions.json';   // 后端保证纯 ASCII 文件名
  const obj = URL.createObjectURL(body);
  const a = document.createElement('a');
  a.href = obj;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  setTimeout(function () { URL.revokeObjectURL(obj); a.remove(); }, 0);
  toast(exportStateText(exportStateOf(200, cnt, ''), cnt, { hits: hits }), 'ok');
}

/* data-export 委托：新按钮一律走委托，不用 inline onclick（AGENTS.md 浮层配套红线，口径取最严）。
   挂在 document 上而不是某个面板里 ⇒ 工具条重渲染后不必重新绑定。 */
document.addEventListener('click', function (e) {
  const b = e.target && e.target.closest ? e.target.closest('[data-export]') : null;
  if (!b) return;
  if (b.getAttribute('data-export') === 'sessions') chatSessExport();
});
// 22-skill-center.js — 技能中心（目录/商店/参考情报/调用记录/权重榜/预算）
// 来源：04-terminal-ws.js 技能中心分节。
// T-30 第二段（2026-12-14）：本分节的顶层状态声明按 TDZ 口径留 04-terminal-ws.js 原位
// （initSidebar 等加载期调用会同步读它们，见 tests/test_tdz_order.py）；函数与顶层绑定随段迁入。


/* v0.13.69 D7 技能门面：一份数据源、一个扫描口径。
 * 主列表 + 三张诊断卡（自检 / 相关性实验室 / 注入预算）都读同一批后端字段，
 * **页面不存第二个真相**——原先那句写死的「7 路发现点」已于 D1 改成 20 路后变成谎话。
 * 另：零调用榜的 confidence 封顶 medium（各家直读磁盘未取证）必须在界面上显示，
 * 藏起来的 medium 会被读成 high。 */


/* v0.13.127 P1：拉一次调用流水汇总，供①目录行调用徽标 ②统计条 ③tab 徽标 用。
 * 只取汇总不取明细：明细是「调用记录」视图的事（switchSkillView 懒加载）。
 * 失败静默降级为「徽标不可用」——徽标是增强信息，不该把主列表拖黑。
 * `rebuildRows=false` 只刷数字不重绘目录行：进页/轮询时行要不要重建是两回事，
 * 每 60 秒重建 375 行会打断正在滚动/选中的用户。 */

/* 统计条：每个数字都来自后端字段（list 的 items/backends、invocations 的 summary、
 * zombies 的 counted）。**不许在页面上写死任何数**——本仓吃过「7 路发现点」的亏。
 * 降级路从 /status 的 disk[*].available 现算（该端点无顶层 degraded 字段，
 * 别读一个不存在的键然后当成「没有降级」）。 */
function renderSkillStats() {
  const el = $('skillStats');
  if (!el) return;
  const nSkill = SKILL_TOTAL || SKILLS.length;
  const nRoute = SKILL_ROUTES.length;
  const invTotal = SKILL_INV ? (SKILL_INV.matched_total != null ? SKILL_INV.matched_total : 0) : 0;
  const nInvoked = Object.keys(SKILL_INV_BY_SKILL || {}).length;
  const zCount = Object.keys(SKILL_ZOMBIES || {}).length;
  const degraded = [];
  const disk = (SKILL_STATUS && SKILL_STATUS.disk) || {};
  Object.keys(disk).forEach(k => { if (disk[k] && disk[k].available === false) degraded.push(k); });
  let html = '<span>共 <b>' + nSkill + '</b> 个技能 ·</span>' +
    '<span><b>' + nRoute + '</b> 路发现点 ·</span>' +
    '<span>近 7 天调用 <b>' + invTotal + '</b> 次 ·</span>' +
    '<span>（<b>' + nInvoked + '</b> 个技能被调用过）·</span>' +
    '<span>零调用 <b>' + zCount + '</b> 个</span>';
  if (SKILL_TRUNCATED) {
    // 「共 N 个」与「列表里有几条」必须分开说：把截断后的条数写成总数 = 这个 bug 的原始形态
    html += '<span class="sk-stat-warn">本次只显示 ' + SKILLS.length +
      ' 条（单次上限），用搜索缩小范围</span>';
  }
  if (degraded.length) {
    html += '<span class="sk-stat-warn">降级路：' + escapeHtml(degraded.join(', ')) + '</span>';
  }
  if (SKILL_INV && SKILL_INV.bad_detail) {
    html += '<span class="sk-stat-warn">' + SKILL_INV.bad_detail + ' 条坏账已跳过</span>';
  }
  // tab 上的调用数徽标：数据未到不显示；到 0 也显示 0（用户能一眼看出「记录确实为空」，
  // 而不是怀疑 tab 没加载）。
  const tabBadge = $('skillInvTabBadge');
  if (tabBadge) {
    tabBadge.textContent = SKILL_INV ? String(invTotal) : '';
    tabBadge.hidden = !SKILL_INV;
  }
  el.innerHTML = html;
}

/* L1 目录：GET /api/skill/catalog 的只读呈现（v0.13.165）。
 * 与 /list 共用同一批扫描缓存，但**不混记账数据**：catalog 只给静态发现面
 * （digest/pkg_files/pkg_bytes/est_tokens），调用次数走 /invocations。
 * 懒加载：点按钮才发请求，首屏请求数不增加。 */
async function skillShowCatalog() {
  const hint = $('skillCatalogHint'), body = $('skillCatalogBody');
  if (!hint || !body) return;
  openOverlay('skillCatalogDrawer');
  hint.textContent = '读取中…';
  body.textContent = '读取中…';
  try {
    const d = await api('/api/skill/catalog?limit=1000');
    SKILL_CATALOG = d;
    hint.innerHTML = '共 <b>' + (d.total != null ? d.total : 0) + '</b> 条 · 本次返回 ' +
      (d.count != null ? d.count : 0) + ' 条 · ' + escapeHtml(String(d.took_ms || 0)) + 'ms' +
      '<br>这一面给 agent 启动时发现技能：digest 可比对是否被改过，est_tokens 是读它的成本。';
    body.textContent = JSON.stringify(d.items || [], null, 2);
  } catch (e) {
    SKILL_CATALOG = null;
    hint.textContent = '读取失败：' + (e.message || e);
    body.textContent = '';
  }
}

function closeSkillCatalog() { closeOverlay('skillCatalogDrawer'); }

async function skillCopyCatalog() {
  if (!SKILL_CATALOG) { toast('目录还没加载', 'err'); return; }
  const txt = JSON.stringify(SKILL_CATALOG.items || [], null, 2);
  if (await settingsLogsCopyText(txt)) toast('已复制 ' + (SKILL_CATALOG.count || 0) + ' 条', 'ok');
  else toast('复制失败：浏览器不给剪贴板权限（局域网 http 地址常见）', 'err');
}

/* 视图切换（Grill 裁定 5：技能目录 / 调用记录两视图）。
 * 懒加载：调用记录第一次切到才拉数据——首屏请求数不因它增加。 */
function switchSkillView(v) {
  if (v !== 'catalog' && v !== 'invocations' && v !== 'store' &&
      v !== 'weights' && v !== 'refs') return;
  SKILL_VIEW = v;
  /* Task5 tab 记忆：只写 URL hash（不落盘 localStorage，加载不写盘口径） */
  if (('skill-' + v) !== String(location.hash || '').replace(/^#/, '')) {
    try { history.replaceState(null, '', '#skill-' + v); } catch (e) { location.hash = 'skill-' + v; }
  }
  ['catalog', 'invocations', 'store', 'weights', 'refs'].forEach(k => {
    const tab = $('skillTab' + k[0].toUpperCase() + k.slice(1));
    const view = $('skillView' + k[0].toUpperCase() + k.slice(1));
    if (tab) {
      const on = k === v;
      tab.classList.toggle('on', on);
      tab.setAttribute('aria-selected', on ? 'true' : 'false');
      // roving tabindex（WAI-ARIA APG Tabs）：只有当前 tab 在 Tab 序列里，
      // 左右箭头在 tablist 内移动——避免键盘用户被迫逐个 Tab 穿过两个控件。
      tab.tabIndex = on ? 0 : -1;
    }
    if (view) view.style.display = (k === v) ? '' : 'none';
  });
  if (v === 'invocations' && !SKILL_INV_LOADED) {
    SKILL_INV_LOADED = true;
    loadSkillInvocations();
  }
  if (v === 'invocations') {
    renderSkillInvocations();
    // tab 徽标固定近 7 天，视图窗口可切 30/90 天——进这个视图就重取一次汇总，
    // 不拿列表结果冒充徽标（2026-10-20：徽标停在首屏那次的 0）。
    loadSkillInvBadges(false);
  }
  if (v === 'store') {
    // 首进只查 CLI 状态与目标（不自动搜——搜索是用户的显式动作，别擅自发网络请求）。
    loadStoreStatus();
    renderStore();
  }
  if (v === 'weights') {
    // 懒加载：与调用记录同理，首屏请求数不因这个视图增加。
    // 首进必须先拉一次（榜单窗口默认近 30 天，与端点默认一致）。
    if (!SKILL_USAGE_LOADED) { SKILL_USAGE_LOADED = true; loadSkillUsage(); }
    else renderSkillUsage();
  }
  if (v === 'refs') {
    bindRefActions();
    if (!REF_LOADED) { REF_LOADED = true; loadRefCards(); loadRefSources(); }
    else renderRefCards();
  }
}

/* ── 技能商店（SkillHub 门面）────────────────────────────────────────────
 * 分工：后端只暴露 search / install / status 三个动作；安装目标是后端
 * `skill.SKILL_DIRS` 现算的可写发现点，前端**不自己拼路径**（拼路径＝让浏览器决定写哪）。
 * 「调用」不在本视图里另开一条链路：装完回技能目录，用既有 read/invoke（正文不出机器）。
 * 不接 `skillhub run`（在线执行会把正文发到第三方服务）。 */

function _fillStoreTargets(targets, preferred) {
  const sel = $('storeRoute');
  if (!sel || !targets || !targets.length) return;
  const keep = sel.value;
  sel.innerHTML = targets.map(t =>
    '<option value="' + escapeHtml(t.route) + '"' + (t.writable ? '' : ' disabled') + '>' +
    escapeHtml(t.route) + (t.writable ? '' : '（只读）') + '</option>').join('');
  // 默认选**自动兜底的那个目标**，不是列表第一个。否则面板说「自动兜底 → techdocs」
  // 而下拉停在 claude，用户点安装就把技能写进了另一个 agent 的发现点（实测 2026-10-20）。
  if (keep && targets.some(t => t.route === keep && t.writable)) {
    sel.value = keep;
  } else if (preferred && targets.some(t => t.route === preferred && t.writable)) {
    sel.value = preferred;
  }
}

async function loadStoreStatus() {
  try {
    const d = await api('/api/skill/store/status');
    STORE_STATE.targets = d.targets || [];
    STORE_STATE.available = !!d.available;
    STORE_STATE.error = d.available ? '' : (d.error || 'SkillHub CLI 不可用');
    _fillStoreTargets(STORE_STATE.targets, (d.auto || {}).route);
    _renderStoreMeta(d);
    const hint = $('storeHint');
    if (hint) {
      hint.innerHTML = STORE_STATE.available
        ? '来源 SkillHub（' + escapeHtml(String(d.version || '')) +
          '）· 安装＝把技能文件落到所选发现点 · 调用走本仓 /api/skill/invoke，正文不出机器'
        : '<span class="sk-inv-bad">SkillHub 不可用：' + escapeHtml(STORE_STATE.error) +
          '</span> <span class="hint">（CLI 缺失或不可执行，安装见 skillhub.cn/install/skillhub.md）</span>';
    }
  } catch (e) {
    STORE_STATE.error = e.message || String(e);
  }
}

/* 自动兜底与账号：**只渲染后端字段**（/store/status 的 auto / auth）。
 * 阈值、额度、目标目录都在服务端现算，前端不复制一份——复制就会漂移，
 * 漂移的形态是「界面说还能装，实际 429」。 */
function _renderStoreMeta(d) {
  const auto = (d && d.auto) || {};
  const a = $('storeAutoLine');
  if (a) {
    let text;
    if (auto.enabled) {
      text = '开启 · 目标 ' + escapeHtml(String(auto.route || '')) +
        (auto.route_writable ? '' : '（不可写）') +
        ' · 本小时 ' + escapeHtml(String(auto.used_last_hour || 0)) + '/' +
        escapeHtml(String(auto.max_per_hour || 0));
    } else {
      text = '关闭（SKILL_STORE_AUTO=0）';
    }
    a.innerHTML = '<b>自动兜底</b><span>' + text + '</span>';
  }
  _renderStoreAuth((d && d.auth) || {});
}

/* 账号态单独一个渲染器：`/store/status` 与 `GET /store/auth`（刷新按钮）共用。
 * `can_check=false` 必须显示原因——把「CLI 缺失」画成「未登录」会让用户白填 Token。 */
function _renderStoreAuth(au) {
  const b = $('storeAuthLine');
  if (!b) return;
  const refresh = '<button class="btn ghost sm" data-store-auth="1" title="GET /api/skill/store/auth：重新查一次账号态">刷新</button>';
  if (au && au.can_check === false) {
    b.innerHTML = '<b>账号</b><span class="sk-store-token">无法查询：' +
      escapeHtml(String(au.detail || 'SkillHub CLI 不可用')) + refresh + '</span>';
    return;
  }
  if (au && au.logged_in) {
    b.innerHTML = '<b>账号</b><span class="sk-store-token">已登录（' +
      escapeHtml(String(au.detail || '')) + '）' + refresh +
      '<button class="btn ghost sm" data-store-logout="1">退出</button></span>';
  } else {
    b.innerHTML = '<b>账号</b><span class="sk-store-token">未登录 · ' +
      '搜索/下载免登录；发布、评论、在线运行需 skh_ Token' + refresh +
      '<input id="storeToken" type="password" placeholder="skh_…" autocomplete="off"' +
      ' aria-label="SkillHub API Token">' +
      '<button class="btn sm" data-store-login="1">保存 Token</button></span>';
  }
}

async function storeRefreshAuth() {
  try {
    const d = await api('/api/skill/store/auth');
    _renderStoreAuth(d || {});
    toast('账号态已刷新', 'ok');
  } catch (e) {
    toast('刷新账号态失败：' + (e.message || e), 'err');
  }
}

async function storeLogin() {
  const inp = $('storeToken');
  const key = String((inp && inp.value) || '').trim();
  if (!/^skh_[A-Za-z0-9_-]{8,}$/.test(key)) {
    toast('Token 形状不对：应以 skh_ 开头', 'err');
    return;
  }
  const btn = document.querySelector('[data-store-login]');
  if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
  try {
    await api('/api/skill/store/login', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: key }),
    });
    if (inp) inp.value = '';       // 不在页面上留副本
    toast('Token 已保存到 ~/.skillhub（hub 不落库）', 'ok');
    await loadStoreStatus();
  } catch (e) {
    toast('登录失败：' + (e.message || e), 'err');
    if (btn) { btn.disabled = false; btn.textContent = '保存 Token'; }
  }
}

async function storeLogout() {
  try {
    await api('/api/skill/store/logout', { method: 'POST' });
    toast('已退出 SkillHub 账号', 'ok');
    await loadStoreStatus();
  } catch (e) {
    toast('退出失败：' + (e.message || e), 'err');
  }
}

async function searchStore(q) {
  const box = $('storeQ');
  const query = String(q != null ? q : (box ? box.value : '')).trim();
  if (!query) { toast('先输入关键词', 'err'); return; }
  STORE_STATE.q = query;
  STORE_STATE.busy = true;
  STORE_STATE.error = '';
  STORE_STATE.items = [];
  renderStore();
  const btn = $('storeSearchBtn');
  if (btn) btn.disabled = true;
  try {
    const d = await api('/api/skill/store/search?q=' + encodeURIComponent(query) + '&limit=12');
    STORE_STATE.items = d.items || [];
    if (d.targets) { STORE_STATE.targets = d.targets; _fillStoreTargets(d.targets); }
  } catch (e) {
    STORE_STATE.error = e.message || String(e);
  } finally {
    STORE_STATE.busy = false;
    if (btn) btn.disabled = false;
    renderStore();
  }
}

/* 按任务自动取技能：POST /api/skill/store/acquire（v0.13.165 的 UI 入口）。
 * 默认 `dry_run=true`：面板只做**预演**，把「将会装什么、为什么」摆出来；
 * 用户取消勾选才会真安装（写盘）。agent 侧同一端点默认允许安装，差别在这里。 */
async function storeAcquire() {
  const box = $('storeTask');
  const task = String((box && box.value) || '').trim();
  if (!task) { toast('先写一句任务（不是技能名）', 'err'); return; }
  const dry = !($('storeAcqDry') && $('storeAcqDry').checked === false);
  const btn = $('storeAcqBtn'), out = $('storeAcqResult');
  if (btn) { btn.disabled = true; btn.textContent = '评估中…'; }
  if (out) out.textContent = '本地匹配 + 商店打分中…';
  try {
    const d = await api('/api/skill/store/acquire', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query: task, task: task, caller: 'web',
                             dry_run: dry, allow_install: !dry }),
    });
    if (out) out.innerHTML = _storeAcqHtml(d, dry);
    if (!dry && d.ok) {
      STORE_STATE.installed = STORE_STATE.installed || {};
      if (d.slug) STORE_STATE.installed[d.slug] = d.route;
      toast('已取用 ' + (d.name || d.slug || '') + ' → ' + (d.route || ''), 'ok');
      loadSkills();
    }
  } catch (e) {
    if (out) out.innerHTML = '<span class="sk-inv-bad">取用失败：' + escapeHtml(String(e.message || e)) + '</span>';
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '自动取'; }
  }
}

/* 只渲染后端字段：ok/reason/would_install/local.candidates/store.ranking。
 * **不在这里重算分数**，也不把「预演」写成「已安装」。 */
function _storeAcqHtml(d, dry) {
  d = d || {};
  const who = d.name
    ? '<b>' + escapeHtml(String(d.name)) + '</b>' +
      (d.route ? ' → ' + escapeHtml(String(d.route)) : '') +
      (d.source ? ' · 来源 ' + escapeHtml(String(d.source)) : '')
    : '';
  let html = (d.ok ? '已交付：' + who : '未取到' + (who ? '：' + who : '')) +
    (d.reason ? ' · ' + escapeHtml(String(d.reason)) : '');
  if (d.would_install) {
    const w = d.would_install;
    html += '<br>将会安装：<b>' + escapeHtml(String(w.name || w.slug || '')) + '</b>' +
      (w.route ? ' → ' + escapeHtml(String(w.route)) : '') +
      (w.security ? ' · 安全报告 ' + escapeHtml(String(w.security)) : '') +
      (w.needs_key ? ' · <span class="sk-inv-bad">需自带 Key</span>' : '') +
      (w.how_to_proceed ? '<br><span class="hint">' + escapeHtml(String(w.how_to_proceed)) + '</span>' : '');
  }
  const cands = ((d.local || {}).candidates || []).slice(0, 3);
  if (cands.length) {
    html += '<br>本地候选：' + cands.map(c =>
      escapeHtml(String(c.name || '')) + (c.norm != null ? '（' + Number(c.norm).toFixed(2) + '）' : ''))
      .join('、');
  }
  const rank = ((d.store || {}).ranking || []).slice(0, 3);
  if (rank.length) {
    html += '<br>商店排行：' + rank.map(r =>
      escapeHtml(String(r.name || r.slug || '')) +
      (r.quality != null ? '（quality ' + Number(r.quality).toFixed(2) + '）' : '') +
      (r.veto ? ' <span class="sk-inv-bad">否决：' + escapeHtml(String(r.veto)) + '</span>' : ''))
      .join('；');
  }
  if (dry) html += '<br><span class="hint">本次是预演（dry_run），未写盘。</span>';
  return html;
}

function fmtCount(n) {
  const v = Number(n);
  if (!isFinite(v) || v <= 0) return '0';
  if (v >= 10000) return (v / 10000).toFixed(v >= 100000 ? 0 : 1) + '万';
  if (v >= 1000) return (v / 1000).toFixed(1) + 'k';
  return String(v);
}

function renderStore() {
  const el = $('storeList');
  if (!el) return;
  const cnt = $('storeCount');
  if (cnt) cnt.textContent = STORE_STATE.q
    ? (STORE_STATE.busy ? '搜索中…' : STORE_STATE.items.length + ' 条结果')
    : '';
  if (STORE_STATE.busy) { el.innerHTML = '<div class="sk-empty">搜索中…</div>'; return; }
  if (STORE_STATE.error) {
    el.innerHTML = '<div class="sk-empty"><b>商店不可用</b><br>' +
      escapeHtml(STORE_STATE.error) + '</div>';
    return;
  }
  if (!STORE_STATE.items.length) {
    el.innerHTML = '<div class="sk-empty">' + (STORE_STATE.q
      ? '<b>没有匹配的技能</b><br>换个关键词（中文/英文都可），或到 skillhub.cn 看分类。'
      : '输入关键词后按回车或点「搜索」。安装会写到你上方选的发现点目录。') + '</div>';
    return;
  }
  el.innerHTML = STORE_STATE.items.map(it => {
    const installed = STORE_STATE.installed && STORE_STATE.installed[it.slug];
    const meta = [it.version ? 'v' + it.version : '', it.namespace || it.source || '']
      .filter(Boolean).map(escapeHtml).join(' · ');
    // 同类技能很多，光看名字分不出该装哪个 ⇒ 把选择依据摆出来（下载量/是否要 Key）。
    // 下载量可能为 null（CLI 兜底路径拿不到）——显示“未知”，不显示 0。
    const sig = [];
    if (it.downloads === 0 || it.downloads) sig.push('下载 ' + fmtCount(it.downloads));
    else sig.push('下载未知');
    if (it.needs_key) sig.push('<span class="sk-inv-bad">需自带 Key</span>');
    if (it.verified) sig.push('已认证');
    return '<div class="mem-item sk-store-row">' +
      '<div class="sk-store-main">' +
        '<div class="sk-inv-head"><span class="sk-inv-name">' + escapeHtml(it.name || it.slug) +
          '</span>' + (meta ? '<span class="sk-inv-route">' + meta + '</span>' : '') + '</div>' +
        '<div class="sk-store-desc">' + escapeHtml(it.description || '（无描述）') + '</div>' +
        '<div class="sk-inv-meta">' + sig.join(' · ') + '</div>' +
        '<div class="sk-store-slug">' + escapeHtml(it.slug) + '</div>' +
      '</div>' +
      '<div class="sk-store-act">' +
        (installed
          ? '<span class="sk-inv-ok">已装到 ' + escapeHtml(installed) + '</span>'
          : '<button class="btn sm" data-store-install="' + escapeHtml(it.slug) +
            '" data-store-name="' + escapeHtml(it.name || it.slug) + '">安装</button>') +
      '</div></div>';
  }).join('');
}

async function installStore(slug, name, force) {
  const sel = $('storeRoute');
  const route = sel ? sel.value : '';
  if (!route) { toast('没有可写的发现点，先确认 SKILL_DIRS 配置', 'err'); return; }
  const btn = Array.from(document.querySelectorAll('[data-store-install]'))
    .find(b => b.dataset.storeInstall === slug);
  if (btn) { btn.disabled = true; btn.textContent = '安装中…'; }
  try {
    const d = await api('/api/skill/store/install', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ slug: slug, route: route,
                             check_security: true, force: !!force }),
    });
    STORE_STATE.installed = STORE_STATE.installed || {};
    STORE_STATE.installed[slug] = d.route;
    const sec = (d.security || {}).verdict;
    toast('已安装 ' + (d.name || name || slug) + ' → ' + d.route +
      '（安全报告：' + (sec === 'benign' ? '通过' : sec === 'suspicious' ? '可疑（你已确认）' : '无公开报告') +
      '）', 'ok');
    // 目录重扫：不刷的话新技能要等 TTL，用户会以为没装上。
    loadSkills();
    loadSkillInvBadges(false);
  } catch (e) {
    const msg = String(e.message || e);
    // 409 = 安全报告可疑被默认拦下。此时必须**把报告摆出来**再问，不能一句「失败」了事；
    // 用户明确知情后仍要装，才带 force 重试（后端只认显式 force）。
    if (msg.indexOf('可疑') >= 0 && !force && confirm('安全报告标记可疑：\n' + msg +
        '\n\n确认知情并仍要安装？')) {
      if (btn) { btn.disabled = false; btn.textContent = '安装'; }
      return installStore(slug, name, true);
    }
    toast('安装失败：' + msg, 'err');
    if (btn) { btn.disabled = false; btn.textContent = '安装'; }
  }
  renderStore();
}

function bindStoreActions() {
  const box = $('storeList');
  if (!box || box.__skStore) return;
  box.__skStore = true;
  box.addEventListener('click', e => {
    const b = e.target.closest('[data-store-install]');
    if (b && box.contains(b)) installStore(b.dataset.storeInstall, b.dataset.storeName);
  });
  // 登录/退出按钮在 `#storeAuthLine`（不在 #storeList 里），故挂在容器外层。
  const meta = $('storeAuthLine');
  if (meta && !meta.__skAuth) {
    meta.__skAuth = true;
    meta.addEventListener('click', e => {
      if (e.target.closest('[data-store-login]')) storeLogin();
      else if (e.target.closest('[data-store-logout]')) storeLogout();
      else if (e.target.closest('[data-store-auth]')) storeRefreshAuth();
    });
  }
  // 自动取技能：按钮在 #storeAcqBox（不在 #storeList 里），单独挂委托。
  const acq = $('storeAcqBox');
  if (acq && !acq.__skAcq) {
    acq.__skAcq = true;
    acq.addEventListener('click', e => {
      if (e.target.closest('[data-store-acquire]')) storeAcquire();
    });
  }
}

/* 顶部「刷新」按当前视图刷新：目录页刷新技能清单与徽标，调用记录页刷新流水**和徽标**。
 * 只留一个刷新入口——原来两个视图各有一个按钮，切视图后按错是常态。
 * 调用记录页必须同时刷徽标：徽标是固定近 7 天汇总，而视图窗口可切 30/90 天，
 * 两者不是同一份数据，不能拿列表结果冒充。（2026-10-20 实测：列表 4 条、徽标仍 3。） */
function refreshSkillView() {
  if (SKILL_VIEW === 'invocations') {
    loadSkillInvocations();
    loadSkillInvBadges();
  } else if (SKILL_VIEW === 'store') {
    // 商店页的「刷新」＝重查状态 + 重跑当前关键词（没搜过就只查状态，不发网络搜索）。
    loadStoreStatus();
    if (STORE_STATE.q) searchStore(STORE_STATE.q);
  } else loadSkills();
}

/* 标题行 tab 的点击 + 键盘（WAI-ARIA APG Tabs pattern）。
 * 自动激活：箭头落到哪个 tab 就切到哪个视图（两个面板都在本地，切换无网络代价）。
 * 交互一律 data-* 委托，不用 inline onclick（§4.2 同族口径）。 */
function bindSkillTabs() {
  const bar = $('skillTabs');
  if (!bar || bar.__skTabs) return;
  bar.__skTabs = true;
  /* hash 存在时按 hash 开对应 tab（刷新回目录的例外只在带 hash 时生效） */
  const h = String(location.hash || '').replace(/^#skill-/, '');
  if (['catalog', 'invocations', 'store', 'weights', 'refs'].includes(h)) switchSkillView(h);
  const tabs = () => Array.from(bar.querySelectorAll('[role="tab"]'));
  bar.addEventListener('click', e => {
    const t = e.target.closest('[data-skill-view]');
    if (t && bar.contains(t)) switchSkillView(t.dataset.skillView);
  });
  bar.addEventListener('keydown', e => {
    const ts = tabs();
    const i = ts.indexOf(document.activeElement);
    if (i < 0) return;
    let next = null;
    if (e.key === 'ArrowRight') next = (i + 1) % ts.length;
    else if (e.key === 'ArrowLeft') next = (i - 1 + ts.length) % ts.length;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = ts.length - 1;
    else return;
    e.preventDefault();          // 横向 tablist 不劫持上下键，页面仍可正常滚动
    ts[next].focus();
    switchSkillView(ts[next].dataset.skillView);
  });
}

function clearSkillFilter() {
  const q = $('skillQ');
  if (!q) return;
  q.value = '';
  renderSkillList();
  q.focus();
}

function refStatusText(st) {
  return ({
    lexical: '仅词法', reranked: '已重排', lexical_fallback: '重排失败·仅词法'
  })[st] || st || '—';
}

function bindRefActions() {
  const box = $('refCards');
  if (box && !box.__refBind) {
    box.__refBind = true;
    box.addEventListener('click', e => {
      const btn = e.target.closest('[data-ref-act]');
      if (!btn || !box.contains(btn)) return;
      const id = btn.dataset.id || '';
      if (btn.dataset.refAct === 'open') openRefCard(id);
      else if (btn.dataset.refAct === 'refresh') refreshRefCard(id);
    });
  }
  const detail = $('refDetailBox');
  if (detail && !detail.__refBind) {
    detail.__refBind = true;
    detail.addEventListener('click', e => {
      const btn = e.target.closest('[data-ref-act="close"]');
      if (btn) { detail.style.display = 'none'; REF_CARD_ID = ''; }
    });
  }
  // 来源 chip 的删除走委托：chips 每次 loadRefSources 都会整体重绘，
  // 逐个挂 onclick 会在重绘后失效（且 §4.2 禁止用 inline onclick 旁路委托）。
  const srcBox = $('refSources');
  if (srcBox && !srcBox.__refSrcBind) {
    srcBox.__refSrcBind = true;
    srcBox.addEventListener('click', e => {
      const b = e.target.closest('[data-ref-src-del]');
      if (b && srcBox.contains(b)) delRefSource(b.dataset.refSrcDel);
    });
  }
}

/* 来源（自有 GitHub 仓，含 fork）：后端在**检索时**拉取并并入候选池，
 * 页面只管增删与显示「上次同步到几个仓」。同步失败要留在 chip 上，
 * 不能只弹一次 toast —— 用户下次打开页面仍需知道这个来源是坏的。 */
async function loadRefSources() {
  const el = $('refSources');
  if (!el) return;
  try {
    const d = await api('/api/ref/sources');
    REF_SOURCES = d.items || [];
    renderRefSources();
  } catch (e) {
    el.textContent = '来源加载失败：' + e.message;
  }
}

function renderRefSources() {
  const el = $('refSources');
  if (!el) return;
  if (!REF_SOURCES.length) { el.innerHTML = '<span class="hint">未添加</span>'; return; }
  el.innerHTML = REF_SOURCES.map(s => {
    const cnt = s.synced_at ? (' · ' + (s.repo_count || 0) + ' 仓') : ' · 待同步';
    const err = s.last_error ? ' · 失败' : '';
    const tip = s.value + (s.last_error ? '：' + s.last_error : '') + '（点击移除）';
    return '<button class="btn ghost sm" data-ref-src-del="' + escapeHtml(s.id) +
      '" title="' + escapeHtml(tip) + '">' + escapeHtml(s.label) + cnt + err + ' ×</button>';
  }).join('');
}

async function addRefSource() {
  const inp = $('refSrcInput'), hint = $('refSrcHint');
  const kind = (($('refSrcKind') || {}).value) || 'owner';
  let v = ((inp && inp.value) || '').trim();
  if (!v) { if (hint) hint.textContent = '先填账号 / 组织 / owner/repo'; return; }
  // 星标来源由前端拼成 `gztxt:starred` 交给同一个接口：后端只认这一种字符串形态，
  // 这样粘贴 `?tab=stars` 地址、或直接敲 `gztxt:starred` 走的是同一条归一化路径。
  if (kind === 'starred' && !/(^|[:/])starred(:|$)/i.test(v) && !/[?&]tab=stars/i.test(v)) v += ':starred';
  try {
    const d = await api('/api/ref/sources', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ value: v })
    });
    if (inp) inp.value = '';
    if (hint) hint.textContent = d.deduped ? ('已存在：' + d.value)
      : ('已添加：' + d.value + '（下次检索时同步）');
    await loadRefSources();
  } catch (e) {
    if (hint) hint.textContent = '添加失败：' + e.message;
  }
}

async function delRefSource(id) {
  if (!id) return;
  try {
    await api('/api/ref/sources/' + encodeURIComponent(id), { method: 'DELETE' });
    await loadRefSources();
  } catch (e) {
    toast('移除来源失败：' + e.message, 'err');
  }
}

async function loadRefCards() {
  const el = $('refCards');
  if (!el) return;
  boxBusy('refCards');
  try {
    const d = await api('/api/ref/cards?limit=50');
    REF_CARDS = d.items || [];
    renderRefCards();
  } catch (e) {
    boxFail('refCards', e, 'loadRefCards');
  }
}

function renderRefCards() {
  const el = $('refCards');
  if (!el) return;
  if (!REF_CARDS.length) {
    el.innerHTML = '<div class="sk-empty"><b>还没有情报卡</b>：在上方填一个功能模块，点「检索」。' +
      '第一次会走 GitHub 多臂检索（约 20~60s），词法版先出，语义重排随后原地升级。</div>';
    return;
  }
  el.innerHTML = REF_CARDS.map(c => {
    const top = c.top || {};
    const deg = (c.degraded || 0) > 0
      ? '<span class="badge" title="有检索臂失败，卡内「逐路表态」列了原因">降级 ' + c.degraded + '</span>' : '';
    return '<div class="mem-item">' +
      '<span class="tag agent" style="align-self:flex-start">' + escapeHtml(c.module) + '</span>' +
      '<p><b>' + escapeHtml(refStatusText(c.status)) + '</b> · ' +
      '<span class="hint">' + escapeHtml(String(c.as_of || '').replace('T', ' ').slice(0, 19)) +
      ' · 候选 ' + (c.candidates || 0) + '（实现 ' + (c.impl_count || 0) + '）</span>' +
      (top.repo ? '<br>最相关：<b>' + escapeHtml(top.repo) + '</b>　功能/实现/设计 ' +
        Number(top.func || 0).toFixed(2) + ' / ' + Number(top.impl || 0).toFixed(2) + ' / ' +
        Number(top.design || 0).toFixed(2) : '') +
      '</p>' + deg +
      '<button class="btn ghost sm" data-ref-act="open" data-id="' + escapeHtml(c.id) + '">查看</button>' +
      '<button class="btn ghost sm" data-ref-act="refresh" data-id="' + escapeHtml(c.id) +
        '" title="重跑沿用上方「允许付费重排」勾选；自动刷新永不付费">重跑</button>' +
      '</div>';
  }).join('');
}

async function submitRefScout() {
  const mod = ($('refModule').value || '').trim();
  const hint = $('refHint');
  if (mod.length < 2) { hint.textContent = '先填功能模块名（至少 2 个字）'; return; }
  const kws = ($('refKeywords').value || '').split(',').map(x => x.trim()).filter(Boolean);
  // 代码标识符臂：在 GitHub 代码里搜这个串，命中它的仓额外加分。限额 10 次/分，
  // 所以后端只取前 2 个（多填的会被静默丢弃，输入框已写明「最多 2 个」）。
  const idents = (($('refIdent') || {}).value || '').split(',').map(x => x.trim()).filter(Boolean).slice(0, 2);
  // 语言先验：只影响打分（`lang_ok` 0.10），不改进查询。实测 cron 模块 python 把
  // apscheduler 从 #14 抬到 #4 —— 不填时该权重对所有人都是 1.0，等于没有区分。
  const lang = (($('refLang') || {}).value || '').trim().toLowerCase();
  const btn = $('refSubmit');
  btn.disabled = true;
  hint.textContent = '提交中…';
  try {
    const d = await api('/api/ref/scout', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        module: mod, keywords: kws, identifiers: idents, lang: lang,
        allow_paid: !!($('refPaid') && $('refPaid').checked)
      })
    });
    if (d.cached) {
      /* 查询级缓存命中（后端 REF_QUERY_TTL_H，默认 24h）：同参数不会重跑重排、不烧 token。
         没有 job_id 可轮询 —— 直接把已有卡刷出来并展开，用户看到的是「秒出」。
         想强制重跑：卡片上的「重跑」按钮（带 refresh_of，永远绕过缓存）。 */
      const age = Math.round((d.cached_age_s || 0) / 60);
      hint.textContent = '命中缓存（' + (age >= 60 ? Math.round(age / 60) + ' 小时' : Math.max(1, age) + ' 分钟')
        + '前的同参数结果）· 要重新检索请点卡片上的「重跑」';
      await loadRefCards();
      openRefCard(d.card_id);
      return;
    }
    hint.textContent = '已排队：' + d.job_id + (d.deduped ? '（同一模块已有任务，复用）' : '');
    pollRefJob(d.job_id, d.card_id);
  } catch (e) {
    hint.textContent = '提交失败：' + e.message;
    toast('参考情报提交失败：' + e.message, 'err');
  } finally {
    btn.disabled = false;
  }
}

/* 轮询：任务状态是**唯一真相**。卡先出现就渲染（stage=rerank 时已经能看词法结果），
 * job 结束才停——不用固定等待时间猜「应该差不多了」。 */
function pollRefJob(jobId, cardId) {
  if (REF_POLL) { clearInterval(REF_POLL); REF_POLL = null; }
  let ticks = 0;
  const hint = $('refHint');
  const tick = async () => {
    ticks += 1;
    try {
      const d = await api('/api/ref/jobs/' + encodeURIComponent(jobId));
      const st = d.status + '/' + (d.stage || '');
      if (d.card) {
        hint.textContent = st + ' · 卡已可用（' + refStatusText(d.card.status) + '）';
        await loadRefCards();
      } else {
        hint.textContent = st + ' …';
      }
      if (d.status === 'done' || d.status === 'failed') {
        clearInterval(REF_POLL); REF_POLL = null;
        hint.textContent = d.status === 'failed'
          ? ('任务失败：' + (d.error || '见卡内逐路表态'))
          : ('完成（' + (d.card ? refStatusText(d.card.status) : '') + '）');
        await loadRefCards();
        loadRefSources();          // 本轮同步过的「N 仓」要跟着刷新
        if (cardId) openRefCard(cardId);
      }
    } catch (e) {
      hint.textContent = '轮询失败：' + e.message;
      clearInterval(REF_POLL); REF_POLL = null;
    }
    if (ticks > 120 && REF_POLL) {   // 5 分钟硬上限：不无限轮询
      clearInterval(REF_POLL); REF_POLL = null;
      hint.textContent = '任务仍在后台运行，稍后点刷新查看';
    }
  };
  REF_POLL = setInterval(tick, 2500);
  tick();
}

async function openRefCard(id) {
  if (!id) return;
  try {
    const d = await api('/api/ref/cards/' + encodeURIComponent(id));
    REF_CARD_ID = id;
    const box = $('refDetailBox');
    box.style.display = '';
    $('refDetailTitle').textContent = d.module + ' · ' + refStatusText(d.status) +
      ' · as of ' + String(d.as_of || '').replace('T', ' ').slice(0, 19) +
      ' · 下次刷新 ' + String(d.next_refresh || '').slice(0, 10);
    $('refDetail').textContent = d.md || '';
    /* 详情在 DOM 里已前置到列表上方，这里再兜一次滚动：窄屏/长列表下
       「展开在视口外」会被用户读成「点了没反应」（2026-10-31 实测 y≈751 / vh=757）。
       block:'nearest' = 已经在视口内就不动，避免每次点都跳。 */
    try { box.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch (e) { /* 老浏览器 */ }
    $('refDetail').scrollTop = 0;
  } catch (e) {
    toast('读取情报卡失败：' + e.message, 'err');
  }
}

async function refreshRefCard(id) {
  if (!id) return;
  const hint = $('refHint');
  const paid = !!($('refPaid') && $('refPaid').checked);
  hint.textContent = '正在重跑（' + (paid ? '付费重排' : '仅免费档') + '）…';
  try {
    const d = await api('/api/ref/cards/' + encodeURIComponent(id) +
      '/refresh?allow_paid=' + (paid ? '1' : '0'), { method: 'POST' });
    pollRefJob(d.job_id, id);
  } catch (e) {
    hint.textContent = '重跑失败：' + e.message;
  }
}

/* 徽标保活：停在技能页时，后台 agent 的调用不会自己冒出来。
 * 60s 只重取一次 summary（不重绘 375 行），离开技能页或标签页不可见就跳过。
 * 这不是「实时推送」——真推送需要 SSE，代价远大于收益；这里只保证数字不会
 * 停留在打开页面那一刻（2026-10-20 用户报「一直显示 0」）。 */
setInterval(function () {
  if (typeof curPage !== 'undefined' && curPage === 'skills' &&
      document.visibilityState === 'visible') loadSkillInvBadges(false);
}, 60000);

function clearInvFilters() {
  ['invName', 'invCaller'].forEach(id => { const el = $(id); if (el) el.value = ''; });
  renderSkillInvocations();
}

/* 技能中心的匹配字段表：**必须与 `src/skill.py` 的 `_Q_FIELDS` 同表同权重**。
 * 加 `realpath`（权重 1）是为了能按来源仓名找技能——`path` 是软链那一侧，
 * `mattpocock-skills` 这类仓名只出现在 `realpath` 里，不加就搜不到。
 * 两边只要有一处漏改，`tests/test_skill_list_q_parity.py` 就会红（分数逐条比对）。
 * 别在这里「顺手简化」成只有 name+desc。 */
function skillFields(s) {
  return [[s.name, 3], [s.description, 1], [s.path, 1], [s.route, 1], [s.realpath, 1]];
}

function toggleSkillZombieOnly() {
  SKILL_ZOMBYE_ONLY = !SKILL_ZOMBYE_ONLY;
  $('skillZombieOnly').classList.toggle('on', SKILL_ZOMBYE_ONLY);
  renderSkillList();
}

/* 排序用的两个派生值：都取页面已有的后端数据，不另发请求、不存第二个真相。 */
function skillInvCount(s) { return (SKILL_INV_BY_SKILL && SKILL_INV_BY_SKILL[s.name]) || 0; }
function skillIdleDays(s) {
  const z = SKILL_ZOMBIES[s.name];
  return z ? (Number(z.days_idle) || 0) : -1;   // 不在僵尸榜 = 有调用痕迹，排最后
}

/* 清除目录视图的全部筛选（搜索词/发现点/排序/只看零调用）——空状态里的出口。 */
function resetSkillFilters() {
  ['skillQ', 'skillRoute', 'skillSort'].forEach(id => { const el = $(id); if (el) el.value = ''; });
  SKILL_ZOMBYE_ONLY = false;
  const chip = $('skillZombieOnly');
  if (chip) chip.classList.remove('on');
  renderSkillList();
}
function skillQDebounced() {
  if (skillQTimer) clearTimeout(skillQTimer);
  skillQTimer = setTimeout(renderSkillList, 300);
}
function renderSkillList() {
  const q = ($('skillQ').value || '').toLowerCase();
  const route = $('skillRoute').value;
  const sort = ($('skillSort') && $('skillSort').value) || '';
  // 模糊打分 + 排序：精确命中（1000 分）在前，近似命中在后且按接近度排。
  const scored = SKILLS
    .filter(s => (!route || (s.routes || []).includes(route) || s.route === route))
    .map(s => ({ s, score: fuzzyMatch(skillFields(s), q) }))
    .filter(x => !q || x.score > 0)
    .sort((a, b) => (b.score - a.score) || String(a.s.name || '').localeCompare(String(b.s.name || '')));
  const rows = scored.map(x => x.s);
  const nearCount = q ? scored.filter(x => x.score < 1000).length : 0;
  // 「只看零调用」是**后端给的名单**，不是前端自己数出来的：零调用要看的是
  // 注入/读取两个通道的记账，而不是「页面上没点过查看」。
  const zrows = SKILL_ZOMBYE_ONLY ? rows.filter(s => SKILL_ZOMBIES[s.name]) : rows;
  // 排序（默认保持上面的相关性/名称顺序；只在筛选后才需要另一种视角）
  if (sort === 'calls') {
    zrows.sort((a, b) => (skillInvCount(b) - skillInvCount(a)) ||
      String(a.name || '').localeCompare(String(b.name || '')));
  } else if (sort === 'idle') {
    zrows.sort((a, b) => (skillIdleDays(b) - skillIdleDays(a)) ||
      String(a.name || '').localeCompare(String(b.name || '')));
  }
  const el = $('skillList');
  if (!el) return;
  // 结果计数 + 搜索清除钮：输入框有自己的「清除」出口，不用整页重置。
  const total = SKILL_TOTAL || SKILLS.length;
  const cnt = $('skillCount');
  if (cnt) cnt.textContent = (SKILL_ZOMBYE_ONLY ? '零调用 ' : (q ? '命中 ' : '显示 ')) +
    zrows.length + ' / ' + total + ' 条';
  const clearBtn = $('skillQClear');
  if (clearBtn) clearBtn.hidden = !q;
  if (SKILL_ZOMBYE_ONLY && !Object.keys(SKILL_ZOMBIES).length) {
    el.innerHTML = '<div class="sk-empty"><b>零调用榜为空</b>（可能记账尚未建立）。' +
      '这不是「所有技能都没人用」——先跑一次相关性实验室建立记账，或' +
      '<button class="btn ghost sm" onclick="resetSkillFilters()">查看全部技能</button></div>';
    return;
  }
  const nearHint = (q && nearCount)
    ? '<div class="hint" style="padding:8px 10px 0">其中 <b>' + nearCount + '</b> 条为<b>近似匹配</b>（容忍手误，标 ≈近似）——无精确命中项。</div>'
    : '';
  el.innerHTML = nearHint + zrows.map(s => {
    const rt = (s.routes && s.routes.length) ? s.routes[0] : s.route;   // 首路作为查看默认 route
    const z = SKILL_ZOMBIES[s.name];
    const used = z
      ? '<span class="badge" title="建议：' + escapeHtml(String(z.suggested_action || '')) + '（只是建议，不自动删）">' + escapeHtml(String(z.days_idle)) + ' 天零调用</span>'
      : '';
    // 近似徽标：这条是靠编辑距离进来的，不是精确子串。**必须标出来**，
    // 否则用户看到一条「搜不完全对」的记录却不知道为什么。
    const sc = fuzzyMatch(skillFields(s), q);
    const near = (q && sc > 0 && sc < 1000)
      ? '<span class="badge" title="无精确子串命中，这条靠模糊匹配（容忍手误）召回">≈近似</span>'
      : '';
    // v0.13.127 P1：调用次数徽标（Grill 裁定 5「调用次数徽标」）。数据来自
    // /api/skill/invocations 的 summary.by_skill —— **hub 通道口径**（各家 agent
    // 直读磁盘的旁路未接入，title 里写清，别让人读成「总调用次数」）。
    const nInv = (SKILL_INV_BY_SKILL && SKILL_INV_BY_SKILL[s.name]) || 0;
    const inv = nInv
      ? '<span class="badge sk-inv" title="近 7 天被显式调用 ' + nInv + ' 次（/api/skill/invoke，hub 通道口径；agent 直读磁盘的旁路未接入）">调用 ' + nInv + '</span>'
      : '';
    // digest 指纹：整包摘要前 8 位（hover 看全文）——「技能是否被改过」的比对依据。
    const fp = s.pkg_digest
      ? '<span class="sk-fp" title="整包摘要（SKILL.md + 同目录脚本，' + (s.pkg_files || 0) + ' 个文件 ' + (s.pkg_bytes || 0) + 'B）：' + escapeHtml(String(s.pkg_digest)) + '">指纹 ' + escapeHtml(String(s.pkg_digest).slice(0, 8)) + '</span>'
      : '';
    const invLine = nInv
      ? '近 7 天调用 <b>' + nInv + '</b> 次'
      : (z ? '末次调用：无（从未调用）' : '近 7 天无 hub 通道调用记录');
    // 整行可点（data-sk-row）：查看详情不必精准命中右侧小按钮；
    // 右侧「查看」仍是独立按钮，供键盘/读屏直接聚焦。
    return '<div class="mem-item sk-row" data-sk-row="1" data-name="' + escapeHtml(s.name) +
      '" data-route="' + escapeHtml(rt == null ? '' : rt) + '" title="点击查看详情">' +
    '<span class="tag agent" style="align-self:flex-start">' + escapeHtml(s.name) + '</span>' +
    // 描述走 mdInline（行内白名单 + 先转义），不再 escapeHtml —— 见 01-core-boot 的口径注释
    '<p>' + mdInline(String(s.description || '').slice(0, 160)) +
    '<br><span class="hint">' + escapeHtml((s.routes || [s.route]).join(', ')) +
    ' · ' + invLine + (fp ? ' · ' + fp : '') + '</span></p>' +
    '<span style="align-self:flex-start;display:flex;gap:4px">' + used + inv + near +
    // v0.13.127 P1：「查看」走 data-* 委托，**不再 inline onclick + jsStr**——
    // jsStr 出双引号字面量，嵌在双引号界定的 onclick 属性里会被 HTML 解析器提前截断
    // （v0.13.59 引入，渲染出的属性值只剩函数名+左括号 ⇒ 点击静默 SyntaxError，见
    // bindSkillViewDelegation 注释）。属性值走 escapeHtml（含 " 转义），dataset 读回原值。
    '<button class="btn sm" data-sk-view="1" data-name="' + escapeHtml(s.name) +
    '" data-route="' + escapeHtml(rt == null ? '' : rt) + '" title="读全文（脱敏）">查看</button></span></div>';
  }).join('') || ('<div class="sk-empty"><b>没有匹配的技能</b>（当前 ' + zrows.length + ' / ' +
    total + ' 条）。' + (q ? '已启用模糊匹配仍无结果 ⇒ 换关键词，或到「诊断 → 发现点自检」查该目录是否被扫到。' :
      '当前筛选条件下没有条目。') +
    '<br><button class="btn ghost sm" onclick="resetSkillFilters()">清除全部筛选</button></div>');
}

/* 零调用榜：/api/skill/zombies。**confidence 封顶 medium**——只接了 hub 通道
 * （profile_events 的 skill.read/skill.inject），各家直读磁盘的旁路本批未实现。
 * 界面上必须把它写出来，否则 medium 会被读成 high。
 *
 * ★判例 103：`counted===0` 必须与「有记账但都是 0」**视觉上分开**。
 *   改之前这里只写「记账覆盖 0 条」，与「真的一个都没被用」同形 ——
 *   而 2026-10-09 实测就是这样把 `agent-dispatch`（真被调用 166 次、全机最热）
 *   摆进了僵尸榜。**账空时整榜不可用于删除决策**，所以要横幅，不能只写进note。 */
async function loadSkillZombies() {
  try {
    const d = await api('/api/skill/zombies?days=7');
    SKILL_ZOMBIES = {};
    (d.zombies || []).forEach(z => { SKILL_ZOMBIES[z.name] = z; });
    const c = d.confidence || 'medium';
    const counted = d.counted || 0;
    const noLedger = counted === 0;
    let html = '零调用榜：' + (d.zombies_count || 0) + ' / ' + (d.total || 0) +
      ' 条 · 记账覆盖 <b>' + counted + '</b> 条 · 置信度 <b>' + escapeHtml(c) + '</b>' +
      (d.direct_source === 'not-implemented' ? '（第二数据源未接入，置信度封顶，不封顶就是自欺）' : '');
    if (noLedger) {
      /* 措辞与 07-asset-panel.js 的「部分后端不可用」同型（判例 103）：
         明确说「下面这份不是零使用」，否则用户读成「都没用」就会去删。 */
      html = '<div class="hint" style="color:var(--warn)"><b>没有记账数据，不能当「零使用」看</b>：' +
        '下面 ' + (d.zombies_count || 0) + ' 条只是「账本里查不到痕迹」，' +
        '不是「确认无人调用」。<b>据此删技能会误删</b>（2026-10-09 实测：' +
        '本机最热的 agent-dispatch 被用 166 次，却出现在这份榜里）。</div>' + html;
    }
    $('skillBudgetHint').innerHTML = html;
  } catch (e) {
    $('skillBudgetHint').innerHTML = '<span class="hint">零调用榜不可用：' + escapeHtml(e.message || e) + '</span>';
  }
  renderSkillList();
  renderSkillStats();
}

/* 发现点自检：/api/skill/status。四态 + 排除段 + 白名单外拒读数。
 * 排除段必须在界面上公开理由（D1 的硬要求），否则「为什么这条没进来」无从回答。 */
async function loadSkillStatus() {
  const el = $('skillSelfCheck');
  if (!el) return;
  try {
    const d = await api('/api/skill/status');
    SKILL_STATUS = d;
    const LABEL = { ok: '正常', empty: '目录空', missing: '未安装', error: '读失败' };
    const rows = Object.keys(d.disk || {}).sort().map(k => {
      const s = d.disk[k] || {};
      const st = LABEL[s.state] || s.state || '?';
      const skip = (s.skipped_outside || []).length;
      return '<div class="mem-item"><span class="tag agent" style="align-self:flex-start">' + escapeHtml(k) + '</span>' +
        '<p>' + escapeHtml(st) + ' · <b>' + (s.entries || 0) + '</b> 条' +
        (skip ? ' · <span class="badge">' + skip + ' 条白名单外拒读</span>' : '') +
        ((s.fm_missing || []).length ? ' · ' + s.fm_missing.length + ' 条缺 frontmatter' : '') +
        '<br><span class="hint">' + escapeHtml((s.roots || []).join('  ')) + '</span>' +
        (s.error ? '<br><span class="hint">' + escapeHtml(String(s.error).slice(0, 140)) + '</span>' : '') +
        '</p></div>';
    });
    const dd = d.dedup || {};
    const exc = d.excluded || {};
    const excRows = Object.keys(exc).map(p => '<div class="mem-item"><span class="tag agent" style="align-self:flex-start">排除</span>' +
      '<p>' + escapeHtml(p) + '<br><span class="hint">' + escapeHtml(String(exc[p])) + '</span></p></div>');
    el.innerHTML = rows.join('') +
      '<div class="hint" style="padding:8px 10px">去重前走 ' + (dd.walked || 0) + ' 条 → 去重后 ' +
      (dd.unique || 0) + ' 条 · 合并 ' + ((dd.aliases || []).length) + ' 个同源副本</div>' +
      (excRows.length ? '<div class="hint" style="padding:8px 10px">排除 ' + excRows.length + ' 项（不算发现点，但理由公开）</div>' + excRows.join('') : '');
  } catch (e) {
    boxFail('skillSelfCheck', e, 'loadSkillStatus');
  }
  renderSkillStats();
}

/* 相关性实验室：/api/skill/relevant。
 * **默认 rerank=false 是硬要求**：rerank=true 时本地判定附注（Ollama CPU 推理）
 * 会把端点拖到数秒，而 hub-facade 的 input 钩子预算是 600ms（见 src/main.py
 * 0.13.68 版本注释；该延迟判据 2026-10-22 用外部 jev 实测为 1064.5ms，切本地模型后更慢）。
 * 界面上给开关，但默认关；BM25 层实测 12–53ms。
 * 2026-10-23：外部 jev 下线 ⇒ 开关从「用 jev 精排」改为「本地判定附注」：
 * 只附注（每候选一个 choice 概率 + 选中项置信），不改 BM25 排序。 */
async function skillLabSearch() {
  const q = ($('skillLabQ').value || '').trim();
  const el = $('skillLab'), hint = $('skillLabHint');
  if (!el) return;
  if (!q) { if (hint) hint.textContent = '先输入一句话'; return; }
  boxBusy('skillLab');
  const useJudge = $('skillLabJudge') && $('skillLabJudge').checked;
  try {
    const d = await api('/api/skill/relevant?q=' + encodeURIComponent(q) +
      '&n=5&rerank=' + (useJudge ? 'true' : 'false'));
    const b = d.bm25 || {};
    const items = b.items || [];
    const jd = d.judge || {};
    const judgeHint = jd.ok
      ? (' · 判定选中 ' + escapeHtml(String(jd.picked)) + '（置信 ' +
         escapeHtml(String(jd.confidence)) + '，' + escapeHtml(String(jd.model || '?')) + '）')
      : (jd.why ? ' · 判定未生效：' + escapeHtml(String(jd.why)) : '');
    if (hint) hint.textContent = '命中 ' + items.length + ' / 语料 ' + (d.total || 0) +
      ' · ' + (d.took_ms != null ? d.took_ms + 'ms' : '?') +
      (useJudge ? '（本地判定附注已开，CPU 推理慢数秒）' : '') + judgeHint;
    el.innerHTML = items.map(x => {
      const j = x.judge;
      const judgeTxt = j ? ' · 判定概率 ' + escapeHtml(String(j.prob)) + (j.picked ? ' ✅' : '') : '';
      return '<div class="mem-item"><span class="tag agent" style="align-self:flex-start">' +
        escapeHtml(String(x.name)) + '</span><p><b>' + escapeHtml(String(x.bm25)) + '</b> 分' + judgeTxt +
        '<br><span class="hint">命中词：' + escapeHtml((x.matched || []).join(' ')) +
        (x.matched_in && x.matched_in.length ? '（' + escapeHtml(x.matched_in.join(' ')) + '）' : '') +
        ' · ' + escapeHtml((x.routes || [x.route]).join(', ')) +
        ' · 约 ' + (x.tokens_est || 0) + ' tok</span>' +
        '<br>' + mdInline(String(x.description || '').slice(0, 120)) + '</p></div>';
    }).join('') || '<div class="hint">无命中</div>' +
      '<div class="hint" style="padding:8px 10px">注入时 hub 取 top-3 全描述、其余仅名字；' +
      '被预算裁掉的条目 = agent 根本看不到它。</div>';
  } catch (e) {
    boxFail('skillLab', e, 'skillLabSearch');
  }
}

/* v0.13.127 P1：「查看」入口的委托绑定（§4.2 口径：交互一律 data-* 走委托）。
 *
 * 【为什么必须换掉 inline onclick】v0.13.59 为防双语境注入给三处 inline onclick
 * 换了 jsStr()，但 jsStr 出的是**双引号** JS 字面量，嵌在双引号界定的属性里会被
 * HTML 解析器提前截断 ⇒ 属性值只剩「函数名+左括号」⇒ 点击即静默 SyntaxError。
 * 实测（本批 P1 探针抓到）：技能行「查看」自 2026-09-30 起点了没反应。
 * 同族还有 4 处（agents 的 verifyAgent / 本地项目的 cloudcliStart / 工具选择的
 * pickTool / 命令面板的 cmdGo）——不在本 PT 范围，已报请并登记 PT，不顺手修。
 *
 * data-* + escapeHtml 进属性（" 被转成 &quot;，任何名字都不断属性），dataset 读回原值。
 * 绑定幂等（loadSkills 每次刷新都调；marker 防重复挂——重复挂会一点开两个抽屉调用）。 */
function bindSkillViewDelegation() {
  ['skillList', 'skillInvocations', 'skillDocDrawer'].forEach(id => {
    const el = $(id);
    if (!el || el.__skDeleg) return;
    el.__skDeleg = true;
    el.addEventListener('click', e => {
      const un = e.target.closest('[data-sk-unbind]');
      if (un && el.contains(un)) {
        e.stopPropagation();
        skillUnbind(un.dataset.name || '', un.dataset.route || '');
        return;
      }
      const b = e.target.closest('[data-sk-view]');
      if (b && el.contains(b)) {
        e.stopPropagation();
        skillRead(b.dataset.name || '', b.dataset.route || '');
        return;
      }
      // 目录行整行可点（2026-10-19）：右侧「查看」仍是独立按钮；
      // 点在行内其它位置同样打开详情，减少「必须精准点小按钮」的操作成本。
      const row = e.target.closest('[data-sk-row]');
      if (row && el.contains(row)) {
        e.stopPropagation();
        skillRead(row.dataset.name || '', row.dataset.route || '');
      }
    });
  });
}

/* 技能详情抽屉（v0.13.127 P1，Grill 裁定 5）：行上「查看」入口。
 * 打开抽屉 → 载入元信息/分布路由/调用统计 → 载入正文（/read，**不记账**）。
 * 409 多路冲突时读 err.payload.detail.candidates 渲染候选按钮（api() 已挂 payload）。
 * 抽屉只经 openOverlay 开（浮层三条红线：禁止裸 classList.add('on')）。
 *
 * 与 /invoke 的分钮（裁定 3）：本函数走 /read 不记账；抽屉里「试调用」走
 * /invoke 记账（caller=web 自报）。两条链路的口径在服务端单一出处
 * （_resolve_skill），前端只负责把「查看」与「操作」分成两个按钮。 */
async function skillRead(name, route) {
  SKILL_DOC = { name: name, route: route || '' };
  const title = $('skillDocTitle');
  if (title) title.textContent = name + (route ? ' · ' + route : '');
  const meta = $('skillDocMeta'), routesEl = $('skillDocRoutes'), usage = $('skillDocUsage');
  if (meta) meta.innerHTML = '读取中…';
  if (routesEl) routesEl.innerHTML = '读取中…';
  if (usage) usage.innerHTML = '读取中…';
  openOverlay('skillDocDrawer');
  skillRenderDocMeta();
  skillLoadDocUsage();
  await skillReadDoc();
  skillFillInstTo(route);
}

/* 抽屉内「查看正文」：只重取正文（脱敏）。查看不记账——与「试调用」分钮。 */
async function skillReadDoc() {
  const body = $('skillDocBody');
  if (!body) return;
  body.textContent = '读取中…';
  try {
    const d = await api('/api/skill/read?name=' + encodeURIComponent(SKILL_DOC.name) +
      (SKILL_DOC.route ? '&route=' + encodeURIComponent(SKILL_DOC.route) : ''));
    let txt = d.content || '';
    if (d.truncated) {
      txt += '\n\n[正文 ' + (d.bytes_total || '?') + 'B 超过读取上限已截断；需要全文请直接读磁盘路径 ' + (d.realpath || '?') + ']';
    }
    body.textContent = txt;
  } catch (e) {
    const cands = (e.payload && e.payload.detail && e.payload.detail.candidates) || [];
    if (e.http === 409 && cands.length) {
      body.innerHTML = '<div class="hint">同名多路且指向不同文件，请选一路：</div>' +
        cands.map(c => '<div class="mem-item" style="cursor:pointer" data-sk-view="1" data-name="' +
          escapeHtml(SKILL_DOC.name) + '" data-route="' + escapeHtml(String(c.route || '')) + '">' +
          '<b>' + escapeHtml(String(c.route || '')) + '</b> <span class="hint">' +
          escapeHtml(String(c.path || '')) + (c.via_symlink ? '（软链）' : '') + '</span></div>').join('');
    } else {
      body.textContent = '读取失败：' + (e.message || e);
    }
  }
}

/* 抽屉元信息 + 分布路由：全部取自 /api/skill/list 已拉回的 SKILLS（**不发新请求**，
 * 页面不存第二个真相）。找不到该项（竞态删了）就如实说，不编。 */
function skillRenderDocMeta() {
  const meta = $('skillDocMeta'), routesEl = $('skillDocRoutes');
  if (!meta || !routesEl) return;
  const s = (SKILLS || []).find(x => x.name === SKILL_DOC.name);
  if (!s) {
    meta.innerHTML = '<span class="hint">列表中已找不到该技能（可能刚被卸载）——正文仍可按名读取。</span>';
    routesEl.innerHTML = '<span class="hint">—</span>';
    return;
  }
  const fmtB = n => (n == null ? '—' : (n > 1024 ? (n / 1024).toFixed(1) + ' KB' : n + ' B'));
  meta.innerHTML =
    kv('整包大小', fmtB(s.pkg_bytes) + '（' + (s.pkg_files || 0) + ' 个文件）') +
    kv('SKILL.md', fmtB(s.bytes) + (s.fm ? '' : ' · <b>缺 frontmatter</b>')) +
    kv('指纹', '<span class="sk-fp" title="' + escapeHtml(String(s.pkg_digest || '')) + '">' +
      escapeHtml(String(s.pkg_digest || '—').slice(0, 12)) + '</span>') +
    kv('到达方式', s.via_symlink ? '软链' : '实体目录') +
    kv('编码', escapeHtml(String(s.encoding || '—')));
  // 逐路事实优先用后端 v0.13.165 的 `links`（每路自己的 path/via_symlink）。
  // 旧响应没有 links 时退回 routes（只说明「在哪几路」，不谎称可卸载）。
  const links = (s.links && s.links.length)
    ? s.links
    : (s.routes || [s.route]).map(r => ({ route: r, path: '', via_symlink: false }));
  routesEl.innerHTML = links.map(l => {
    const r = String(l.route || '');
    const kind = (r === 'local') ? '项目本地' : (l.via_symlink ? '软链到达' : '实体目录');
    const un = l.via_symlink
      ? ' <button class="btn ghost sm" data-sk-unbind="1" data-name="' +
        escapeHtml(SKILL_DOC.name) + '" data-route="' + escapeHtml(r) +
        '" title="DELETE /api/skill/remove：只删这条软链，真实目录（本体）不动">卸载软链</button>'
      : '';
    return '<div>' + escapeHtml(r) + '：<b>' + kind + '</b>' + un + '</div>';
  }).join('') || '<span class="hint">—</span>';
  function kv(k, v) { return '<div>' + k + '：<b>' + v + '</b></div>'; }
}

/* 抽屉调用统计：/api/skill/invocations?name=…（hub 通道口径，title/文案写清）。
 * 失败不炸抽屉——统计区单独表态，正文照常可看。 */
async function skillLoadDocUsage() {
  const usage = $('skillDocUsage');
  if (!usage) return;
  usage.innerHTML = '读取中…';
  try {
    const d = await api('/api/skill/invocations?name=' + encodeURIComponent(SKILL_DOC.name) + '&days=30&limit=20');
    const n = d.matched_total != null ? d.matched_total : 0;
    const byCaller = (d.summary && d.summary.by_caller) || {};
    const callers = Object.keys(byCaller).map(c => escapeHtml(c) + ' × ' + byCaller[c]).join('，') || '无';
    const last = (d.items && d.items.length) ? d.items[0].created_at : null;
    usage.innerHTML = n
      ? '近 30 天被显式调用 <b>' + n + '</b> 次 · 调用方：' + callers +
        (last ? ' · 最近一次 ' + escapeHtml(String(last)) : '') +
        '<br><span class="hint">口径：hub 通道（/api/skill/invoke）遥测；各家 agent 直读磁盘的旁路未接入 ⇒ 这是**下限**不是总量。</span>'
      : '<span class="hint">近 30 天无 hub 通道调用记录（=下限为 0，不等于没人用）。</span>';
  } catch (e) {
    usage.innerHTML = '<span class="hint">调用统计不可用：' + escapeHtml(e.message || e) + '</span>';
  }
}

/* 抽屉「试调用」（v0.13.127 P1，Grill 裁定 1/3）：POST /api/skill/invoke。
 * caller=web 是**自报**（服务端落 caller_reported=true），task 固定文案说明来源。
 * 成功：回指令正文直接渲染进正文区（用户要的就是「拿到指令」），并刷新统计与徽标。 */
async function skillInvokeCur() {
  if (!SKILL_DOC.name) { toast('先点一条技能', 'err'); return; }
  const body = $('skillDocBody');
  if (body) body.textContent = '调用中…';
  try {
    const d = await api('/api/skill/invoke', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: SKILL_DOC.name, route: SKILL_DOC.route || '',
        caller: 'web', task: 'web 面板试调用（用户点击抽屉「试调用」）' }) });
    let txt = d.content || d.instructions || '';
    if (d.truncated) {
      txt += '\n\n[正文 ' + (d.bytes_total || '?') + 'B 超过读取上限已截断；需要全文请直接读磁盘路径 ' + (d.realpath || '?') + ']';
    }
    if (body) body.textContent = txt || '（技能无正文）';
    toast('已激活并记账：' + SKILL_DOC.name + '（caller=web，subject=skill.invoke）', 'ok');
    skillLoadDocUsage();
    loadSkillInvBadges();
    if (SKILL_VIEW === 'invocations') loadSkillInvocations();
  } catch (e) {
    const cands = (e.payload && e.payload.detail && e.payload.detail.candidates) || [];
    if (e.http === 409 && cands.length && body) {
      body.innerHTML = '<div class="hint">同名多路且指向不同文件，请选一路：</div>' +
        cands.map(c => '<div class="mem-item" style="cursor:pointer" data-sk-view="1" data-name="' +
          escapeHtml(SKILL_DOC.name) + '" data-route="' + escapeHtml(String(c.route || '')) + '">' +
          '<b>' + escapeHtml(String(c.route || '')) + '</b> <span class="hint">' +
          escapeHtml(String(c.path || '')) + (c.via_symlink ? '（软链）' : '') + '</span></div>').join('');
      toast('同名技能有多路，先在正文区选一路', 'err');
    } else if (e.http === 401 && body) {
      // 2026-10-19 实测：用户点「试调用」后调用记录仍为 0，生产日志是
      // `[writegate] 401 ... 凭据不匹配`。旧 token 被 api() 清空但用户不知道，
      // 必须把「为什么没记账 + 下一步」讲清楚，否则只会读成「功能坏了」。
      body.textContent = '调用失败（401 未授权）：浏览器保存的 TERM_TOKEN 与服务端不一致。\n' +
        '旧凭据已被自动清空。请再点一次「试调用」，在弹窗里输入当前 TERM_TOKEN。\n\n服务端返回：' +
        (e.message || e);
      toast('调用未记账：TERM_TOKEN 已失效，已清空旧凭据；请重试并输入当前 token', 'err');
    } else if (body) {
      body.textContent = '调用失败：' + (e.message || e);
      toast('调用失败：' + (e.message || e), 'err');
    } else {
      toast('调用失败：' + (e.message || e), 'err');
    }
  }
}

/* 复制接入片段（裁定 2「统一调用接口」的落地面）：给 REST 与 MCP 两种形态。
 * 片段同时**显示**在抽屉里（#skillDocSnippet）——复制失败（局域网 http 非安全上下文
 * 常见）时用户还能手动选学。复制走 settingsLogsCopyText 的两级兜底（clipboard →
 * execCommand），不新造第三份实现。 */
async function skillCopySnippet() {
  if (!SKILL_DOC.name) { toast('先点一条技能', 'err'); return; }
  const nm = SKILL_DOC.name, rt = SKILL_DOC.route || '';
  const base = location.origin;
  const rest = [
    'curl -s -X POST ' + base + '/api/skill/invoke \\',
    "  -u '<用户名>:<密码>' \\",
    "  -H 'Content-Type: application/json' \\",
    '  -d \'{"name": "' + nm + '", "caller": "my-agent", "task": "<要干什么>"}\'',
  ].join('\n');
  const mcp = 'MCP 工具 hub_skill_invoke(name="' + nm + '", caller="my-agent", task="<要干什么>")';
  const txt = '# REST\n' + rest + '\n\n# MCP（hub MCP server）\n' + mcp +
    '\n\n# 返回 SKILL.md 指令正文；执行由你（agent 侧）完成，hub 不代跑代码。';
  const box = $('skillDocSnippet');
  if (box) {
    box.style.display = '';
    box.innerHTML = '<div class="sp-sub">接入片段（REST / MCP）</div>' + escapeHtml(txt);
  }
  if (await settingsLogsCopyText(txt)) {
    toast('接入片段已复制（REST + MCP）', 'ok');
  } else {
    toast('复制失败：浏览器不给剪贴板权限（局域网 http 常见）——片段已显示在抽屉里，可手动选择复制', 'err');
  }
}

/* 抽屉内安装：目标路下拉（skInstTo）→ POST /api/skill/install（软链，不动本体）。
 * local 路是只读发现面，install 不接受它——下拉里就不该出现。 */
function skillFillInstTo(route) {
  const sel = $('skInstTo');
  if (!sel) return;
  const opts = (SKILL_ROUTES || []).filter(r => r !== route && r !== 'local' && r !== 'tdai')
    .map(r => '<option value="' + escapeHtml(r) + '">' + escapeHtml(r) + '</option>').join('');
  sel.innerHTML = opts || '<option value="">（无可用目标）</option>';
}
async function skillInstallFromDrawer() {
  const to = $('skInstTo') && $('skInstTo').value;
  if (!SKILL_DOC.name || !SKILL_DOC.route) { toast('缺少技能或源路', 'err'); return; }
  if (!to) { toast('没有可选目标发现点', 'err'); return; }
  try {
    const d = await api('/api/skill/install', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: SKILL_DOC.name, from_route: SKILL_DOC.route, targets: [to] }) });
    toast('已软链到 ' + to + '：' + ((d.created || []).join(', ') || '（幂等跳过，已存在）'), 'ok');
    loadSkills();
  } catch (e) { toast(e.message, 'err'); }
}

/* ── 调用记录视图（v0.13.127 P1，裁定 3）────────────────────────────────────
 * 数据源 GET /api/skill/invocations：profile_events 里 subject='skill.invoke' 的
 * 只读投影（零新表）。坏 detail 行由服务端跳过并计数（bad_detail）——面板照常渲染。
 * 汇总口径是**抓取窗口**（window_fetched），界面必须照抄这个 scope，不许写成「全部历史」。 */
async function loadSkillInvocations() {
  boxBusy('skillInvocations');
  const days = ($('invDays') && $('invDays').value) || '7';
  try {
    const d = await api('/api/skill/invocations?days=' + encodeURIComponent(days) + '&limit=100');
    SKILL_INV_VIEW = d;
    SKILL_INV_LOADED = true;
    renderSkillInvocations();
  } catch (e) {
    boxFail('skillInvocations', e, 'loadSkillInvocations');
  }
}

/* 客户端二次过滤（名称/调用方）：与目录视图同一口径——**也必须走 fuzzyMatch**
 * （v0.13.71 起全仓搜索框统一；test_search_fuzzy 反向扫「小写化 + 子串判断」旧写法）。
 * 调用流水里按 caller 找人名/按 name 找技能，手误同样要能容忍。 */
function renderSkillInvocations() {
  const sumEl = $('skillInvSummary'), el = $('skillInvocations');
  if (!el) return;
  if (!SKILL_INV_VIEW) { el.innerHTML = '<div class="hint">加载中…</div>'; return; }
  const wantName = (($('invName') || {}).value || '').trim();
  const wantCaller = (($('invCaller') || {}).value || '').trim();
  const all = SKILL_INV_VIEW.items || [];
  const items = all.filter(x =>
    (!wantName || fuzzyMatch([[x.name, 3]], wantName) > 0) &&
    (!wantCaller || fuzzyMatch([[x.caller, 3]], wantCaller) > 0));
  const cnt = $('invCount');
  if (cnt) cnt.textContent = '显示 ' + items.length + ' / ' + all.length + ' 条';
  if (sumEl) {
    const byCaller = (SKILL_INV_VIEW.summary && SKILL_INV_VIEW.summary.by_caller) || {};
    const byRoute = (SKILL_INV_VIEW.summary && SKILL_INV_VIEW.summary.by_route) || {};
    const bySkill = (SKILL_INV_VIEW.summary && SKILL_INV_VIEW.summary.by_skill) || {};
    const fmt = o => Object.keys(o).map(k => escapeHtml(k) + ' × ' + o[k]).join('，') || '无';
    const hot = Object.keys(bySkill).slice(0, 3).map(k => escapeHtml(k) + ' × ' + bySkill[k]).join('，') || '无';
    // 两列网格：标签列 max-content ⇒ 每个值的起点同一 x（旧写法是 flex 流式，
    // 标签与值被拆成并列项，折行位置随内容漂移，用户看到的就是「没对齐」）。
    const rows = [
      ['窗口内', '<b>' + (SKILL_INV_VIEW.matched_total != null ? SKILL_INV_VIEW.matched_total : 0) + '</b> 条'],
      ['按调用方', fmt(byCaller)],
      ['按技能来源', fmt(byRoute)],
      ['最热', hot],
    ];
    // 自动下发单独一组：这是「agent 在任务开始时被推了哪些技能」（subject=skill.relevant），
    // 与上面的「有人点名调用」是两种证据。混成一桶就是把曝光当使用，权重会失真。
    const auto = SKILL_INV_VIEW.auto;
    if (auto) {
      const un = auto.unknown_caller ? '（其中 ' + auto.unknown_caller + ' 次未自报调用方）' : '';
      // query/legacy 单列：它们是「同端点的另一种用途」，混进自动下发会把
      // 人工检索和旧账算成曝光，权重分母凭空变大（656 那次就是这么来的）。
      const other = [];
      if (auto.query) other.push('人工检索 ' + auto.query + ' 条');
      if (auto.legacy) other.push('旧事件未自报 ' + auto.legacy + ' 条');
      rows.push(['自动下发', '<b>' + (auto.total || 0) + '</b> 次 · 按调用方 ' +
        fmt(auto.by_caller || {}) + un +
        (other.length ? '（另有 ' + other.join('、') + '，不计入）' : '') +
        (auto.error ? ' <span class="sk-inv-bad">读取失败：' + escapeHtml(String(auto.error)) +
          '</span>' : '')]);
    }
    sumEl.innerHTML = rows.map(([k, v]) =>
      '<span class="sk-k">' + k + '</span><span class="sk-v">' + v + '</span>').join('') +
      '<span class="sk-note hint">汇总口径＝本次抓取窗口（' +
      (SKILL_INV_VIEW.window_fetched || 0) + ' 条，上限 ' + (SKILL_INV_VIEW.fetch_cap || 0) +
      '），不是全历史' +
      (SKILL_INV_VIEW.bad_detail ? '；' + SKILL_INV_VIEW.bad_detail + ' 条坏账已跳过' : '') +
      '</span>';
  }
  el.innerHTML = items.map(x => {
    // 运行日志的成功状态是 'success'（旧写法 'ok' 也兼容）：别把成功渲染成警告色。
    const ok = (x.status === 'ok' || x.status === 'success');
    const st = ok ? '<span class="sk-inv-ok">成功</span>'
      : '<span class="sk-inv-bad">' + escapeHtml(String(x.status || '?')) + '</span>';
    const who = String(x.name || '');
    const route = String(x.route || '');
    // 行内「查看」复用目录页同一条 read 链路（不记账）；从流水直接跳到技能详情，
    // 不用切回目录再搜一次。**必须带 route**：同名多路时不带会 409 或看错那一路。
    const viewBtn = who
      ? '<button class="btn sm" data-sk-view="1" data-name="' + escapeHtml(who) +
        '" data-route="' + escapeHtml(route) + '" title="查看该技能详情（read 不记账）">查看</button>'
      : '';
    // 时间只显示「月-日 时:分:秒」，完整时间戳进 title：右列定宽后逐行对齐，
    // 不再因为秒的小数位不同而参差。
    const ts = String(x.created_at || '');
    const m = ts.match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2}:\d{2})/);
    const tsShort = m ? m[2] + '-' + m[3] + ' ' + m[4] : ts;
    return '<div class="mem-item sk-inv-row">' +
      '<div class="sk-inv-main">' +
        '<div class="sk-inv-head">' +
          '<span class="sk-inv-name">' + escapeHtml(who || '（无名次）') + '</span>' +
          (route ? '<span class="sk-inv-route">' + escapeHtml(route) + '</span>' : '') +
          // 两源必须可分辨：hub 显式调用 vs 转录采集（agent 自己读了 SKILL.md）。
          // 混成一色会让「记账坏了」和「扫描没跑」在面板上长得一样。
          (x.source === 'scan'
            ? '<span class="sk-inv-route" title="从会话转录采集：该 agent 读过此技能的 SKILL.md">转录采集</span>'
            : '') +
          '<span class="sk-inv-caller">由 <b>' + escapeHtml(String(x.caller || 'anonymous')) +
            '</b> 调用' + (x.caller_reported ? '（自报）' : '') + '</span>' + st +
        '</div>' +
        (x.task ? '<div class="sk-inv-task">' + mdInline(String(x.task).slice(0, 120)) + '</div>' : '') +
        '<div class="sk-inv-meta">' +
          '<span class="sk-inv-time" title="' + escapeHtml(ts) + '">' + escapeHtml(tsShort) + '</span>' +
          '<span class="sk-inv-dur">' + (x.duration_ms != null ? x.duration_ms + ' ms' : '—') + '</span>' +
        '</div>' +
      '</div>' +
      '<div class="sk-inv-side">' + viewBtn + '</div></div>';
  }).join('') || ('<div class="sk-empty"><b>这个窗口内没有调用记录</b>（近 ' +
    (SKILL_INV_VIEW.days || 7) + ' 天）。<br>' +
    '本页合并两个数据源：<b>hub 通道</b>（POST /api/skill/invoke、MCP hub_skill_invoke）' +
    '与<b>会话转录采集</b>（每 10 分钟扫 pi/claude/codebuddy/codex 的会话，认「读 SKILL.md」' +
    '与 Skill 工具调用，行内标「转录采集」）。' +
    (wantName || wantCaller ? '<br>当前有过滤条件，也可能是被过滤掉了。' : '') +
    '<br>想验证 hub 通道记账正常：到「技能目录」点任一技能，在抽屉里点「试调用（记账）」。' +
    '<br><span class="hint">若刚点过试调用仍为 0，多半是浏览器 TERM_TOKEN 与服务端不一致（401）——' +
    '旧凭据会被自动清空，重试时按提示输入当前 token 即可。</span>' +
    '<div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">' +
    (wantName || wantCaller ? '<button class="btn ghost sm" onclick="clearInvFilters()">清空过滤</button>' : '') +
    '<button class="btn ghost sm" onclick="switchToCatalog()">去技能目录</button></div></div>');
}

/* ── 权重榜视图（PT-20261020-01 的展示面，v0.13.140）────────────────────
 * 端点 `/api/skill/usage` 2026-10-20 就有了、14 例测试也齐，但页面**零入口**
 * ⇒ 「数据有了没人看」，与「登记不等于入役」同型。这里补渲染。
 *
 * 三条口径（写死在此，勿在渲染里另算）：
 *  ① 分数只在服务端算：前端重算必然与 `skill_weights` 漂移，漂移后「同一技能
 *     两个分数」就是第二个真相；
 *  ② 过滤打服务端：`caller` 是**先过滤再算分**，前端后过滤会把别人的曝光留在
 *     分母里（分数虚低），所以三个下拉一律触发重新请求；
 *  ③ 失败态与空态分开：空榜的语义是「这个窗口内没人用」，不能与 500 同形。 */
async function loadSkillUsage() {
  if (SKILL_USAGE_BUSY) return;
  SKILL_USAGE_BUSY = true;
  boxBusy('skillUsageList');
  const days = (($('usageDays') || {}).value || '30');
  const route = (($('usageRoute') || {}).value || '');
  const caller = (($('usageCaller') || {}).value || '');
  let qs = 'days=' + encodeURIComponent(days) + '&limit=200';
  if (route) qs += '&route=' + encodeURIComponent(route);
  if (caller) qs += '&caller=' + encodeURIComponent(caller);
  try {
    const d = await api('/api/skill/usage?' + qs);
    SKILL_USAGE = d || { items: [] };
    SKILL_USAGE.error = '';
    fillUsageFacets(SKILL_USAGE);
    renderSkillUsage();
  } catch (e) {
    SKILL_USAGE = { items: [], error: String((e && e.message) || e || '未知错误'), days: days };
    renderSkillUsage();
  } finally {
    SKILL_USAGE_BUSY = false;
  }
}

/* 下拉选项由**本次返回**聚合而来，不写死 agent 名单：
 * caller 是自报字段，写死清单会让新接入的 agent 永远筛不出来。 */
function fillUsageFacets(d) {
  const routes = new Set(), callers = new Set();
  (d.items || []).forEach(it => {
    if (it.route) routes.add(it.route);
    ['explicit', 'read', 'auto_use', 'auto'].forEach(b => {
      const m = (it.by_caller || {})[b] || {};
      Object.keys(m).forEach(c => callers.add(c));
    });
  });
  const fill = (id, label, set) => {
    const sel = $(id);
    if (!sel) return;
    const cur = sel.value;
    sel.innerHTML = '<option value="">' + label + '</option>' +
      Array.from(set).sort().map(x =>
        '<option value="' + escapeHtml(x) + '">' + escapeHtml(x) + '</option>').join('');
    if (cur && set.has(cur)) sel.value = cur;   // 刷新时保留用户的选择
  };
  fill('usageRoute', '全部发现点', routes);
  fill('usageCaller', '全部 agent', callers);
}

function renderSkillUsage() {
  const el = $('skillUsageList'), sum = $('skillUsageSummary');
  if (!el) return;
  const d = SKILL_USAGE;
  if (!d) { el.innerHTML = '<div class="hint">加载中…</div>'; return; }
  if (d.error) {
    // 失败与空分开：这里必须给出错误原文，否则「0 条」会被读成「没人用」。
    el.innerHTML = '<div class="hint" style="color:var(--st-error,var(--danger))">' +
      '读取权重失败：' + escapeHtml(d.error) + '</div>';
    if (sum) sum.innerHTML = '';
    return;
  }
  const items = d.items || [];
  const t = d.totals || {};
  if (sum) {
    /* 逐桶对账（v0.13.141）：`totals` 是全量聚合、`items` 是 limit 后的子集，
     * 无名事件又不进榜单 ⇒ 同一个「点名」有两个数。差额拆成两份、逐桶报出，
     * 而不是只给一个全局 no_name（那个数解释不了任何一桶）。 */
    const ub = t.unnamed_by_bucket || {};
    const lb = t.listed_by_bucket || {};
    const nb = t.named_by_bucket || {};
    // 静态文件是**即时生效**的，而 API 要等进程重启才有新字段 ⇒ 老后端 + 新前端
    // 会让 `lb[b]` 恒 0，把每一桶都说成「榜内 0」。没有 listed_by_bucket 就不显示差额，
    // 而不是显示一个假的 0。
    const hasListed = t.listed_by_bucket && typeof t.listed_items === 'number';
    const cell = (label, b) => {
      const total = t[b] || 0, listed = lb[b] || 0, off = hasListed ? total - listed : 0;
      const pre = label ? label + ' ' : '';
      if (off <= 0) return pre + '<b>' + total + '</b>';
      const cut = (nb[b] || 0) - listed;
      // 单位必须写清：total / listed / cut 数的是**事件条数**，而 listed_items /
      // dropped_by_limit 数的是**技能行数**。一行可含多条同名事件（如一次会话
      // 里点名 6 次），混着写成「拿掉 N 行」会让人以为少渲染了 N 个技能。
      // ⚠ `t.named` 是**有名事件数**不是行数（实测 927 vs 138），拿它当「共 M 行」
      // 会再犯一次同款量纲错；总行数只能用 listed_items + dropped_by_limit。
      const rowsTotal = (t.listed_items || 0) + (t.dropped_by_limit || 0);
      return pre + '<b>' + total + '</b><span class="hint" title="差额 ' + off +
        ' 条事件 = 无技能名 ' + (ub[b] || 0) + ' 条 + 榜外技能行占 ' + cut +
        ' 条（榜单渲染 ' + (t.listed_items || 0) + ' 行 / 共 ' + rowsTotal +
        ' 行）">（榜内 ' + listed + ' 条）</span>';
    };
    const rows = [
      ['窗口', '<b>' + escapeHtml(String(d.days || 30)) + '</b> 天'],
      ['使用', cell('点名', 'explicit') + ' · ' + cell('自动激活', 'auto_use') +
        ' · ' + cell('读取', 'read')],
      ['曝光', cell('', 'auto') + ' 次（只作分母，不计分）'],
      ['技能身份', escapeHtml(String(d.identity || '(name, route)')) +
        ' · 同名多路分开计'],
    ];
    const notes = [escapeHtml(String(d.formula || ''))];
    if (t.no_name) notes.push('另有 ' + t.no_name + ' 条事件没有技能名（旧账/计划态），未计入榜单');
    if (t.dropped_by_limit) {
      notes.push('榜单只渲染前 ' + (t.listed_items || 0) + ' 行，按分数排在后面的 ' +
        t.dropped_by_limit + ' 行未显示（汇总仍含它们）');
    }
    sum.innerHTML = rows.map(([k, v]) =>
      '<span class="sk-k">' + k + '</span><span class="sk-v">' + v + '</span>').join('') +
      '<span class="sk-note hint">' + notes.join('　·　') + '</span>';
  }
  const cnt = $('usageCount');
  if (cnt) {
    cnt.textContent = '显示 ' + items.length + ' 个技能' +
      (t.dropped_by_limit ? '（共 ' + (items.length + t.dropped_by_limit) + ' 个，其余被 limit 截断）' : '');
  }
  if (!items.length) {
    el.innerHTML = '<div class="sk-empty"><b>这个窗口内还没有可计分的技能</b>（近 ' +
      escapeHtml(String(d.days || 30)) + ' 天）。<br>' +
      '只有 <b>点名调用</b>（/api/skill/invoke）、<b>自动激活</b>（/api/skill/auto）与' +
      '<b>读正文</b>才计分；注入曝光只进分母。<br>' +
      '<span class="hint">若刚调用过仍是 0：先看「调用记录」页有没有这条流水——' +
      '流水有而这里空，说明事件缺 name 字段。</span></div>';
    return;
  }
  el.innerHTML = items.map(it => {
    const cls = String(it.usage_class || '');
    // 三类证据各自给数字，不做「加权后只剩一个总分」——那样没人能解释分数怎么来的。
    const parts = [
      '点名 <b>' + (it.explicit || 0) + '</b>',
      '自动激活 <b>' + (it.auto_use || 0) + '</b>',
      '读取 <b>' + (it.read || 0) + '</b>',
      '曝光 <b>' + (it.auto || 0) + '</b>',
    ];
    const byCaller = it.by_caller || {};
    const who = ['explicit', 'auto_use', 'read']
      .map(b => Object.keys(byCaller[b] || {}).map(c => c + '×' + byCaller[b][c]).join('、'))
      .filter(Boolean).join('；');
    const ev = it.evidence_total || {};
    const evAll = (ev.explicit || 0) + (ev.read || 0) + (ev.auto_use || 0);
    const ts = String(it.last_used_at || '');
    const m = ts.match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2})/);
    const tsShort = m ? m[2] + '-' + m[3] + ' ' + m[4] : (ts || '—');
    return '<div class="mem-item sk-inv-row">' +
      '<div class="sk-inv-main">' +
        '<div class="sk-inv-head">' +
          '<span class="sk-inv-name">' + escapeHtml(String(it.name || '（无名）')) + '</span>' +
          (it.route ? '<span class="sk-inv-route">' + escapeHtml(String(it.route)) + '</span>' : '') +
          (cls ? '<span class="sk-inv-route">' + escapeHtml(cls) + '</span>' : '') +
          '<span class="sk-inv-caller">' + parts.join(' · ') + '</span>' +
        '</div>' +
        (who ? '<div class="sk-inv-meta"><span class="sk-inv-time">按调用方 ' +
          escapeHtml(who) + '</span></div>' : '') +
        '<div class="sk-inv-meta">' +
          '<span class="sk-inv-time" title="' + escapeHtml(ts) + '">最近 ' + escapeHtml(tsShort) + '</span>' +
          '<span class="sk-inv-dur">存续 ' + (it.idle_days != null ? it.idle_days + ' 天' : '—') + '</span>' +
          '<span class="sk-inv-dur" title="可追溯到 profile_events 的具体行 id">证据 ' +
            evAll + ' 条</span>' +
        '</div>' +
      '</div>' +
      '<div class="sk-inv-side"><b style="font-size:18px">' +
        escapeHtml(String(it.score != null ? it.score : '—')) + '</b>' +
        '<div class="hint">score</div></div>' +
      '</div>';
  }).join('');
}

/* 三个下拉共用一条委托：切换即重新请求（口径②：过滤必须打服务端）。
 * 用 data-usage-filter 而不是 inline onchange——与 §4.2 的委托口径一致。 */
function bindUsageFilters() {
  const bar = $('skillViewWeights');
  if (!bar || bar.__skUsage) return;
  bar.__skUsage = true;
  bar.addEventListener('change', e => {
    const t = e.target;
    if (!t || !t.dataset || t.dataset.usageFilter === undefined) return;
    loadSkillUsage();
  });
}

/* 空状态的出口：切回目录视图（不需要加载新数据）。 */
function switchToCatalog() { switchSkillView('catalog'); }

function closeSkillDoc() { closeOverlay('skillDocDrawer'); }

/* 卸载一条**软链**（DELETE /api/skill/remove）。真实目录是权威本体，后端 409 拒绝——
 * 前端不做第二套判据，把后端的拒绝原样摆出来。 */
async function skillUnbind(name, route) {
  if (!name || !route) return;
  if (!confirm('卸载 ' + route + '/' + name + ' 的软链？\n\n只删这条软链，真实目录（本体）不动。')) return;
  try {
    await api('/api/skill/remove?name=' + encodeURIComponent(name) +
      '&route=' + encodeURIComponent(route), { method: 'DELETE' });
    toast('已卸载 ' + route + '/' + name + '（本体未动）', 'ok');
    await loadSkills();
    skillRenderDocMeta();
  } catch (e) {
    toast('卸载失败：' + (e.message || e), 'err');
  }
}

async function skillInstall() {
  const name = $('instName').value;
  const from = $('instFrom').value;
  const to = Array.from($('instTo').selectedOptions).map(o => o.value).filter(t => t !== from);
  if (!name || !from || !to.length) { toast('选择技能、源与至少一个目标', 'err'); return; }
  try {
    const d = await api('/api/skill/install', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: name, from_route: from, targets: to }) });
    toast('已软链：' + (d.created || []).join(', ') + (d.existed && d.existed.length ? '（幂等跳过 ' + d.existed.join(', ') + '）' : ''), 'ok');
    loadSkills();
  } catch (e) { toast(e.message, 'err'); }
}

async function loadSkillBudget() {
  const tok = parseInt($('skillTok').value, 10) || 1200;
  const route = ($('skillBudgetRoute') && $('skillBudgetRoute').value) || '';
  boxBusy('skillBudget');
  try {
    const d = await api('/api/skill/budget?max_tokens=' + tok + (route ? '&route=' + encodeURIComponent(route) : ''));
    /* 下拉选项由后端 routes_available 填充——不写死路名，磁盘加一路就自动多一项；
       dataset.filled 防重复追加（面板会反复刷）。 */
    const sel = $('skillBudgetRoute');
    if (sel && !sel.dataset.filled && (d.routes_available || []).length) {
      (d.routes_available || []).forEach(r => {
        const o = document.createElement('option');
        o.value = r; o.textContent = r; sel.appendChild(o);
      });
      sel.dataset.filled = '1';
      if (route) sel.value = route;
    }
    const full = (d.full || []).map(f => escapeHtml(f.name) + (f.description ? ' — ' + mdInline(f.description.slice(0, 80)) : ''));
    const names = (d.name_only || []).map(n => escapeHtml(n));
    // 三档分区：full（全描述）/ name_only（仅名）/ truncated（被裁）
    const pct = Math.min(100, Math.round((d.used_est || 0) * 100 / Math.max(1, d.budget || 1)));
    const bar = $('skillBudgetBar'), fill = $('skillBudgetFill');
    if (bar && fill) {
      fill.style.width = pct + '%';
      bar.setAttribute('aria-valuenow', String(pct));
      bar.setAttribute('aria-label', '注入预算占用 ' + pct + '%');
      bar.classList.toggle('over', (d.used_est || 0) > (d.budget || 1));
    }
    const scope = (d.route_filter && d.route_filter.length) ? d.route_filter.join(',') : '全部路';
    const unknown = (d.route_unknown || []).length ? ' · <b>未知路 ' + d.route_unknown.map(escapeHtml).join(',') + '</b>' : '';
    const failed = (d.routes_failed || []).length
      ? ' · <b>' + d.routes_failed.length + ' 路扫描失败</b>（' + d.routes_failed.map(f => escapeHtml(f.route)).join(',') + '，total 偏低）'
      : '';
    // 子章节不是技能：`_is_nested_doc` 已把它们排除在名录外（否则模型可能选中分册、
    // 绕过父技能的强制规则）。排除必须可见，否则面板会变成「总数对不上却查不出为什么」。
    const nested = (d.nested_docs || []).length
      ? ' · ' + d.nested_docs.length + ' 条子文档已排除（' + d.nested_docs.map(n => escapeHtml(n)).join(',') + '，属父技能分册）'
      : '';
    /* 「为什么只剩 N 条」必须能回答（v0.13.141）。三段占用都由服务端给数，
     * 前端不重算：full_cap / full_used_est / name_used_est / remaining_est。
     * 注意算法是 `break`——下一个名字装不下就停，之后按名排序的整段一起丢，
     * 所以被裁必然是一段连续的尾部，而不是「随机丢了 308 条」。 */
    const why = (d.truncated && d.full_cap != null)
      ? '<br><span class="hint">为什么被裁 <b>' + d.truncated + '</b> 条：' +
        '全条目档位上限 ' + d.full_cap + ' tok（预算 70%）装了 ' + full.length + ' 条（' +
        d.full_used_est + ' tok）；其余 ' + (d.total - full.length) + ' 条降级为仅名，' +
        '仅名区可用 ' + Math.max(0, d.budget - d.full_used_est) + ' tok，装了 ' + names.length +
        ' 个（' + d.name_used_est + ' tok）；剩 ' + d.remaining_est + ' tok 装不下下一个名字' +
        (d.truncated_head ? '「' + escapeHtml(d.truncated_head) + '」' : '') +
        ' ⇒ 从它起按名排序其后 ' + d.truncated + ' 条全部丢弃（不是随机少）。</span>'
      : '';
    $('skillBudget').innerHTML =
      '范围 ' + escapeHtml(scope) + ' · 预算 ' + d.budget + ' tok · 实际约 ' + d.used_est + '（' + pct + '%） · 全条目 ' + full.length + ' / 仅名 ' + names.length +
      (d.truncated ? ' / <b>被裁 ' + d.truncated + '</b>' : '') + '（共 ' + d.total + '）' + unknown + failed + nested + why + '<br>' +
      full.concat(names).map(s => '· ' + s).join('<br>') +
      '<br><span class="hint">被裁 = 预算不够时连名字都留不下 ⇒ 注入时 agent <b>看不到</b>它。' +
      '本面板只预览清单；agent 实际注入走 /api/skill/relevant（BM25 top-3），不受此预算约束。</span>';
  } catch (e) { boxFail('skillBudget', e, 'loadSkillBudget'); }
}

// 23-kb-ports.js — 知识库中心 + 端口 + S2 自动扫描
// 来源：04-terminal-ws.js 知识库/端口/扫描分节。
// T-30 第二段（2026-12-14）：本分节的顶层状态声明按 TDZ 口径留 04-terminal-ws.js 原位
// （initSidebar 等加载期调用会同步读它们，见 tests/test_tdz_order.py）；函数与顶层绑定随段迁入。

function kbQDebounced() {
  if (kbQTimer) clearTimeout(kbQTimer);
  kbQTimer = setTimeout(() => { if ($('kbQ') && $('kbQ').value.trim()) kbSearch(); }, 300);
}
async function kbSearch() {
  const q = $('kbQ').value.trim();
  if (!q) { toast('输入检索词', 'err'); return; }
  const routes = Array.from($('kbRoutes').selectedOptions).map(o => o.value).join(',');
  $('kbHint').textContent = '检索中…';
  boxBusy('kbResults');
  try {
    const d = await api('/api/kb/search?q=' + encodeURIComponent(q) + '&routes=' + encodeURIComponent(routes) + '&k=12');
    CENTER_HEALTH.kb = 'ok';
    $('kbHint').textContent = d.count + ' 条 · ' + d.took_ms + 'ms · ' + (d.engine || '') +
      semStateHint(d) +
      ((d.count || 0) >= 12 ? '（已达单次上限 12 条，可能有更多）' : '');
    /* v0.13.28 批3/批4：逐路徽标（与记忆页 fedBadges 同构——替换只 toast 的半吊子表态） */
    const badges = $('kbBadges');
    if (badges) badges.innerHTML = fedBadges(d);
    renderQueryBar('kbQueryBar', q, d.count || 0, 'kbClear');
    /* Task6 结果按检索路分组（kbGroup 小标题） */
    const kbGroups = {};
    (d.results || []).forEach(r => { const g = String(r.source || r.from || 'unknown'); (kbGroups[g] = kbGroups[g] || []).push(r); });
    const kbGrouped = Object.keys(kbGroups).map(g => ({ g, rows: kbGroups[g] }));
    $('kbResults').innerHTML = kbGrouped.map(grp =>
      '<div class="kb-group">' + escapeHtml(grp.g) + ' · ' + grp.rows.length + ' 条</div>' +
      grp.rows.map(r => {
      /* v0.13.28 批4：源徽标走 SRC_ABBR + src-* 三变体（替换裸拼 `tag turbovec`——
         CSS 无定义静默灰底的根因）；路径行可溯源，workspace/archived 命中且首段
         是 KB 四根之一 ⇒ 下钻按钮（复用 kbBrowse 单层能力，零后端改动）。 */
      const srcName = String(r.source || r.from || '');
      const path = String(r.path || (r.id || '').replace(/:\d+$/, '') || '');
      const seg = path.split('/').filter(Boolean)[0] || '';
      const KB_ROOTS = ['MEMORY.md', 'memory', 'agent-knowledge', 'digest'];
      const drill = (srcName === 'workspace_files' || srcName === 'archived_sessions') &&
                    KB_ROOTS.indexOf(seg) >= 0
        ? ' <button class="btn ghost sm" data-kb-path="' + escapeHtml(seg) + '" title="在文档树中查看">↖ ' + escapeHtml(seg) + '</button>' : '';
      return '<div class="mem-item">' + srcTag(srcName) +
      '<p>' + escapeHtml(String(r.title || r.path || r.id || '').slice(0, 100)) +
      '<br><span class="hint">' + escapeHtml(String(r.content || r.preview || '').slice(0, 200)) + '</span>' +
      (path ? '<br><span class="hint" style="font-family:var(--font-mono);font-size:var(--fs-xs)">' + escapeHtml(path.slice(0, 120)) + '</span>' + drill : '') +
      '</p></div>';
    }).join('')).join('') ||
      '<div class="hint">零命中。' + (d.note || '') + '</div>';
    // 逐路表态：哪路挂了要说出来（不许全绿假装没挂）——徽标行已表达，toast 保留作主动提醒
    const bad = (d.backends || []).filter(b => !b.ok);
    if (bad.length) {
      CENTER_HEALTH.kb = 'warn';
      toast('降级路：' + bad.map(b => b.name).join(', '), 'err');
    }
  } catch (e) {
    CENTER_HEALTH.kb = 'err';
    boxFail('kbResults', e, 'kbSearch');
  }
}
function kbClear() {
  const bar = $('kbQueryBar');
  if (bar) { bar.style.display = 'none'; bar.innerHTML = ''; }
  const results = $('kbResults');
  if (results) results.innerHTML = '输入关键词开始检索';
  const badges = $('kbBadges');
  if (badges) badges.innerHTML = '';
  const hint = $('kbHint');
  if (hint) hint.textContent = '';
  const input = $('kbQ');
  if (input) input.value = '';
  /* CENTER_HEALTH 故意不清（与 memFedClear 同口径） */
}

async function loadKbStatus() {
  boxBusy('kbStatus');
  try {
    const d = await api('/api/kb/status');
    const seg = (name, v) => '<div><b>' + name + '</b>：' +
      (v.available ? '✅ 可用' : '❌ 不可用') +
      (v.count != null ? ' · ' + v.count : '') +
      (v.chunks ? ' chunks' : '') +
      (v.index_mtime_age_days != null ? ' · 索引 ' + v.index_mtime_age_days + ' 天前' : '') +
      (v.ms != null ? ' · ' + v.ms + 'ms' : '') +
      (v.error ? ' · <span style="color:var(--red)">' + escapeHtml(String(v.error).slice(0, 120)) + '</span>' : '') + '</div>';
    /* local_memory 用 state（fresh/stale/empty）而非 available——旧行硬套
       available 三元判 undefined ⇒ 永远渲染 ❌ 不可用，把「陈旧便签」演成「挂了」
       （2026-09-26 用户误报记忆模块不可用的直接观感来源）。如实三态：
       fresh=✅ / stale=⚠ 陈旧（不参与决策，非故障） / empty=⭕ 空。 */
    const segState = (name, v) => {
      const st = v.state || 'unknown';
      const icon = st === 'fresh' ? '✅' : st === 'stale' ? '⚠️' : '⭕';
      const tag = st === 'stale' ? ' 陈旧便签（非故障，主源在 TDAI）' : st === 'empty' ? ' 空' : '';
      return '<div><b>' + name + '</b>：' + icon + st + tag +
        (v.rows != null ? ' · ' + v.rows + ' 行' : '') +
        (v.authoritative_source ? ' · 主源 ' + v.authoritative_source : '') +
        (v.reason ? ' · <span class="hint">' + escapeHtml(String(v.reason).slice(0, 100)) + '</span>' : '') + '</div>';
    };
    $('kbStatus').innerHTML =
      seg('TDAI L1', d.tdai || {}) +
      seg('XERJ 全文', d.xerj || { available: false, error: '后端未重载（重启 agenthub 后生效）' }) +
      seg('workspace 全文', d.workspace || {}) +
      seg('archived 会话备份', d.archived || {}) +
      segState('local 便签', d.local_memory || {});
  } catch (e) { boxFail('kbStatus', e, 'loadKbStatus'); }
}
/* KB 下钻同族：`onclick="kbBrowse('目录名')"` 的实参是**文件系统目录名**，
   escapeHtml 只保 HTML 层，目录名带引号就会穿进 JS 字面量。改 data-kb-path + 委托。 */
function bindKbPath() {
  var host = $('kbBrowse');
  if (!host || kbPathBound) return;
  kbPathBound = true;
  host.addEventListener('click', function (ev) {
    var el = ev.target.closest('[data-kb-path]');
    if (!el || !host.contains(el)) return;
    kbBrowse(el.getAttribute('data-kb-path') || '');
  });
}

async function kbBrowse(sub) {
  bindKbPath();
  KB_SUB = sub || '';
  boxBusy('kbBrowse');
  try {
    const d = await api('/api/kb/browse' + (KB_SUB ? '?sub=' + encodeURIComponent(KB_SUB) : ''));
    const crumb = $('kbCrumb');
    if (crumb) crumb.innerHTML = KB_SUB
      ? '<button class="btn ghost sm" onclick="kbBrowse()">知识库根</button> ▸ ' + escapeHtml(KB_SUB)
      : '<span class="hint">知识库根（点目录名下钻一层）</span>';
    $('kbBrowse').innerHTML = (d.entries || []).map(e => {
      const meta = e.files != null ? e.files + ' 文件' : Math.round((e.size || 0) / 1024) + 'KB';
      // 顶层（无 sub）目录条目可点下钻；进了 sub 之后，后端只支持单层——如实说
      const clickable = !KB_SUB && e.dir;
      return clickable
        ? '<div class="mem-item" style="cursor:pointer" data-kb-path="' + escapeHtml(e.name) + '" title="下钻 ' + escapeHtml(e.name) + '">' +
          '📁 <b>' + escapeHtml(e.name) + '</b> <span class="hint">' + meta + '</span></div>'
        : '<div class="mem-item">' + (e.dir ? '📁' : '📄') + ' ' + escapeHtml(e.name) +
          ' <span class="hint">' + meta + (KB_SUB && e.dir ? '（暂只支持下钻一层）' : '') + '</span></div>';
    }).join('') || '空目录';
    if (d.errors && d.errors.length) {
      $('kbBrowse').innerHTML += '<div class="hint" style="color:var(--st-error,var(--danger))">' +
        d.errors.map(escapeHtml).join('<br>') + '</div>';
    }
  } catch (e) { boxFail('kbBrowse', e, 'kbBrowse'); }
}

/* ── 端口 ─────────────────────────────────────────── */

async function loadPorts() {
  try { const d = await api('/api/ports'); PORTS = d.listeners || []; renderPorts(); }
  catch (e) { toast(e.message, 'err'); }
}
function renderPorts() {
  const f = ($('portFilter') ? $('portFilter').value.trim() : '').toLowerCase();
  // 模糊：端口号与进程名分开打分，不用「拼成一个大串」——串起来后编辑距离会把
  // 分隔符也算进失配，`80` 搜 `8080` 会被四个无关空格抵掉（实测 `includes` 反而能用，
  // 故此处保留精确快路：fuzzyMatch 内部先判子串，只有子串不中才走编辑距离）。
  const rows = PORTS.filter(r => !f || fuzzyMatch([
    [r.port, 3], [r.process, 2], [r.address, 1], [r.agent, 1]], f) > 0);
  $('portsBody').innerHTML = rows.map(r =>
    '<tr><td>' + r.proto + '</td><td><b>' + r.port + '</b></td><td style="font-family:var(--font-mono);font-size:var(--fs-sm)">' + escapeHtml(r.address) + '</td>' +
    '<td>' + (r.pid || '-') + '</td><td>' + escapeHtml(r.process || '-') + '</td>' +
    '<td>' + (r.agent ? '<span class="tag agent">' + escapeHtml(r.agent) + '</span>' : '') + '</td></tr>').join('');
}

/* ── S2 自动扫描 ──────────────────────────────────── */

async function runScan() {
  toast('扫描发现源（docker / systemd / CLI 名单）…');
  try {
    const d = await api('/api/scan/run', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"auto_register":true}' });
    toast('发现 ' + d.found.length + '，新增 ' + d.added.length + '，已存在 ' + d.skipped_existing.length, 'ok');
    loadAgents();
  } catch (e) { toast(e.message, 'err'); }
}

// 24-collab-tasks.js — 协同 DAG 页（S3）+ 定时任务入口（S4）
// 来源：04-terminal-ws.js S3/S4 分节。
// T-30 第二段（2026-12-14）：本分节的顶层状态声明按 TDZ 口径留 04-terminal-ws.js 原位
// （initSidebar 等加载期调用会同步读它们，见 tests/test_tdz_order.py）；函数与顶层绑定随段迁入。

/* ── S3 协同 DAG（2026-11-03 四框改版）──────────────────────────────
   四框 = 目标 / Agent / 模型 / 未完成轮次。三条设计判据（都来自实物运维）：
   ① **预览与执行分开**：预览走 `dry_run=true`（不落库不花钱），执行才真派活。
      原来一个按钮直接开跑，选错模型或选错轮次就是一轮 token 打水漂。
   ② **模型框跟着 Agent 走**：钉死模型只对模型域在网关上的 Agent 生效；未选 Agent 时
      模型框只有「自动」一项，并明写原因（塞网关模型 ID 给 codebuddy 必报 unknown model）。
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
      var msg = (d && d.error) ? ('模型清单取不到：' + d.error) : '该 Agent 没有可列模型（模型域不在网关）';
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

/* 25-workflow-nav.js — T7-03（2026-12-21）：工作流导航快捷条
   目标：按工作流（项目 / 任务 / Agent / 记忆知识 / 自动化 / 治理）给入口，**不为美观整页重写**：
   原有 4 个常驻项 + 4 组手风琴（AGENTS / 基础设施 / 系统 / 设置）一字不动；
   **v0.13.259（用户令 2026-12-22）：芯片条不再挂侧栏**（纯快捷方式占手风琴空间），
   改挂总览页 #page-classroom 的 #wfNav，6 个常用工作流仍指向既有页面/分组：
     项目→本机项目(localprojects) · 任务→协同(tasks) · Agent→展开 AGENTS 组 ·
     记忆知识→记忆中心(memory) · 自动化→定时(jobs) · 治理→用户授权(settings-users)
   权限：沿用 _permOk(...)，无权限的芯片不渲染（与侧栏其它叶子同一判据）。
   纪律：芯片用 createElement + addEventListener 绑定（不写内联 onclick）；存储只走 lsSet。 */

const WORKFLOW_NAV = [
  { id: 'projects', label: '项目', icon: 'folder', page: 'localprojects' },
  { id: 'tasks', label: '任务', icon: 'flow', page: 'tasks' },
  { id: 'agents', label: 'Agent', icon: 'hubmark', group: 'agents' },
  { id: 'memory', label: '记忆知识', icon: 'database', page: 'memory' },
  { id: 'automation', label: '自动化', icon: 'clock', page: 'jobs' },
  { id: 'governance', label: '治理', icon: 'check-circle', page: 'settings-users' }
];

function wfAllowed(wf) {
  if (typeof _permOk !== 'function') return true;
  try { return wf.group ? !!_permOk(wf.group) : !!_permOk(wf.page); } catch (e) { return true; }
}

function wfActive(wf) {
  return wf.group ? navOpen === wf.group : curPage === wf.page;
}

function wfPick(wf) {
  if (wf.group) {
    navOpen = wf.group;
    lsSet('hub.nav.open', navOpen);
    if (typeof renderNav === 'function') renderNav();
    return;
  }
  if (typeof go === 'function') go(wf.page);
}

function renderWorkflowNav() {
  const box = $('wfNav');
  if (!box) return;
  const list = WORKFLOW_NAV.filter(wfAllowed);
  box.textContent = '';
  if (!list.length) return;
  /* 2026-12-21：不再渲染「工作流」标题行（占 26px 挤压手风琴可见区；容器已有 aria-label） */
  const row = document.createElement('div');
  row.className = 'wf-row';
  list.forEach(wf => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'wf-chip' + (wfActive(wf) ? ' on' : '');
    b.dataset.wf = wf.id;
    b.title = wf.label;
    b.setAttribute('aria-label', wf.label);
    b.innerHTML = ico(wf.icon, 'sm') + '<span class="lbl">' + escapeHtml(wf.label) + '</span>';
    b.addEventListener('click', () => wfPick(wf));
    row.appendChild(b);
  });
  box.appendChild(row);
}

/* 挂在 renderNav 之后：go()/loadAgents() 每次刷新侧栏时同步刷新工作流条高亮；不重定义 renderNav 本体。 */
if (typeof renderNav === 'function') {
  const _wfRenderNav = renderNav;
  renderNav = function () { _wfRenderNav(); renderWorkflowNav(); };
}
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
