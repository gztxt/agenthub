// 20-memory-page.js — 记忆页函数（T-30 第一段，2026-12-14）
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
