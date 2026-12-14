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

