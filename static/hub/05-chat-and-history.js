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
                   ['kb', '知识库', 'book'],
                   /* 2026-12-29 用户令：记忆中心此前只有工作流快捷条/Ctrl+K，
                      与知识库同属「Agent 记忆与知识」归系统组、紧随知识库；
                      图标 database 与工作流快捷条同图标（test_nav_icons 白名单
                      已含 database），健康点 HLTH_PAGE 本已含 memory。 */
                   ['memory', '记忆中心', 'database'],
                   /* 2026-12-29 用户令：技能中心/MCP 服务器此前只有 Ctrl+K 入口，
                      与知识库同属「Agent 能力与工具」归系统组。图标 star/wrench
                      sprite 已有且系统组内未占用。 */
                   ['skills', '技能中心', 'star'], ['mcp', 'MCP 服务器', 'wrench'],
                   ['jobs', '定时', 'clock'], ['tasks', '协同', 'flow'],
                   /* 2026-11-25：应用（CLI Apps）页 —— vendored nanobot 应用模块的管理面。
                      图标 layers：sprite 里已有且未被其它系统项占用（test_sprite_refs 会核）。 */
                   ['apps', '应用', 'layers'],
                   /* 2026-12-13 借鉴台（v0.13.247）：跨项目解构/对标/落地方案。
                      图标 radar，系统组内未占用。 */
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
                   /* 2026-12-29 用户令：模型计量此前只有 Ctrl+K 入口，归设置组。
                      图标 message（模型调用语义），全表未占用不撞车。 */
                   ['settings-modelcalls', '模型计量', 'message'],
                   ['settings-restart', '重启', 'refresh'],
                   ['settings-shutdown', '关机', 'power']];
/* 2026-10-25：「设置 · 记忆存储」并入「系统 · 记忆中心」（同一份本机记忆的读写入口
   不该分居两个菜单，设置组也不该为 4 条便签单占一个一级项）。 */
const PAGE_LABELS = { classroom: '总览', chat: '统一对话', tasks: '协同', jobs: '定时',
                      memory: '记忆中心', skills: '技能中心', apps: '应用',
                      kb: '知识库', mcp: 'MCP 服务器', ports: '端口',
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
