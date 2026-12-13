/* 19-borrow.js —— 借鉴台（v0.13.247，2026-12-13）

   四阶段：survey 测绘 → digest 精读 → compare 对标 → adopt 落地方案。
   三条前端纪律（都是从本仓既有事故里抄来的）：
   ① **只用 data-bact + 委托**：inline onclick 会被双引号属性提前截断，
      而截断形态是静默 SyntaxError（tests/test_inline_onclick_shards.py 钉着）；
   ② **部分结果先出**：任务在跑时也要能读到已完成的阶段，不能等 done 才渲染；
   ③ **失败/降级必须显示**：`llm_error`、`skip.reason`、`degraded[]` 都要上屏，
      否则「没补全」会被读成「没问题」。
*/

var bwJobs = [];          // 列表
var bwCur = null;         // 当前详情
var bwTimer = 0;          // 轮询句柄（单条链，避免叠加）
var bwEngines = null;     // 引擎能力探测结果
var bwBusy = false;

function bwEsc(s) { return (typeof escapeHtml === 'function') ? escapeHtml(String(s == null ? '' : s)) : String(s == null ? '' : s); }

/* 阶段名/状态名一律走**函数**，不用模块级常量：
   tests/test_tdz_order 按调用图判「声明前被读」，而本分片排在 01/05 之后 ——
   只要 go()/initSidebar() 能沿调用链走到这里，任何模块级 `var/const` 都会被判 TDZ
   （v0.13.247 首版实测 6 条红；改 var 也无效：闸门认的是**声明位置**，不是提升语义）。
   函数声明是提升的，天然不受这条约束。 */
function bwStageCn(k) {
  return ({ survey: '测绘', digest: '精读', compare: '对标', adopt: '落地' })[k] || k;
}

function bwStageDots(stages) {
  const order = ['survey', 'digest', 'compare', 'adopt'];
  const stateCn = { pass: '通过', fail: '失败', skip: '跳过', pending: '未跑' };
  return order.map(k => {
    const st = (stages || {})[k] || {};
    const state = st.state || 'pending';
    const tip = state === 'skip' ? (st.reason || '跳过') : (st.error || '');
    return '<span class="tag" title="' + bwEsc(tip || bwStageCn(k) + '：' + (stateCn[state] || state)) +
      '" style="margin-right:4px">' + bwStageCn(k) + '·' + (stateCn[state] || state) + '</span>';
  }).join('');
}

function bwStatusTag(status) {
  const map = { ready: '通过', partial: '部分', failed: '失败', running: '进行中', queued: '排队' };
  return '<span class="tag">' + (map[status] || status || '?') + '</span>';
}

/* ── 引擎能力：explore 恒为「不可直连」，这是事实而不是故障 ── */
function bwRenderEngines(d) {
  bwEngines = d;
  const sel = document.getElementById('bwEngine');
  if (!sel) return;
  const cur = sel.value || 'local';
  sel.innerHTML = (d.engines || []).map(e =>
    '<option value="' + bwEsc(e.id) + '"' + (e.id === cur ? ' selected' : '') + '>' +
    bwEsc(({ local: '本机目录（只读遍历）', github: 'GitHub（REST 只读，不克隆）', explore: 'Claude Explore 导入' })[e.id] || e.id) +
    (e.ok === false ? '（不可直连）' : '') + '</option>').join('');
  bwSyncEngineHint();
}

function bwSyncEngineHint() {
  const sel = document.getElementById('bwEngine');
  const hint = document.getElementById('bwEngineHint');
  const imp = document.getElementById('bwImportWrap');
  if (!sel || !hint) return;
  const id = sel.value;
  if (imp) imp.style.display = id === 'explore' ? '' : 'none';
  const tgt = document.getElementById('bwTargets');
  if (tgt) {
    tgt.placeholder = id === 'local' ? '每行一个本机绝对路径，例如 /fs/1000/ftp/技术文档/agenthub'
      : id === 'github' ? '每行一个 owner/repo 或完整 URL，可带 @ref，例如 aliyun/ai-agent-handbook@e97f890d'
        : '每行一个作品名（仅作标签）；正文请粘贴到下方导入框';
  }
  const eng = ((bwEngines || {}).engines || []).find(e => e.id === id) || {};
  const bits = [];
  if (eng.what) bits.push(eng.what);
  if (eng.why) bits.push('限制：' + eng.why);
  if ((eng.degraded || []).length) bits.push('降级：' + eng.degraded.join('、'));
  bits.push('全程只读：不写目标项目、不克隆、不改代码');
  hint.textContent = bits.join(' · ');
}

/* ── 列表 ── */
function bwRenderList() {
  const tb = document.getElementById('bwBody');
  if (!tb) return;
  if (!bwJobs.length) {
    tb.innerHTML = '<tr><td colspan="6" class="hint" style="padding:14px">还没有评估任务。上面填一个目标即可开始。</td></tr>';
    return;
  }
  tb.innerHTML = bwJobs.map(j => {
    const t = (j.targets && j.targets[0]) || {};
    const live = j.status === 'running' || j.status === 'queued';
    return '<tr data-bact="open" data-bwid="' + bwEsc(j.id) + '" style="cursor:pointer">' +
      '<td style="font-family:var(--font-mono);font-size:var(--fs-xs)">' + bwEsc(String(j.created_at || '').replace('T', ' ').slice(5, 16)) + '</td>' +
      '<td>' + bwEsc(j.engine) + '</td>' +
      '<td style="max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' + bwEsc(j.title || t.ref || '') + '</td>' +
      '<td>' + bwEsc(bwStageCn(j.stage || '')) + '</td>' +
      '<td>' + (live ? '<span class="tag">进行中</span>' : bwStatusTag(j.status)) + '</td>' +
      '<td class="hint">' + (j.target_count || 0) + ' 个目标</td></tr>';
  }).join('');
}

/* ── 详情 ── */
function bwRenderDetail(job) {
  const box = document.getElementById('bwDetail');
  if (!box) return;
  if (!job) { box.innerHTML = '<div class="hint" style="padding:12px">选中一条任务查看阶段结果。</div>'; return; }
  const parts = [];
  const meta = job.meta || {};
  parts.push('<div class="sp-hd"><h3>' + bwEsc(job.title || job.id) + '</h3><div class="sp-r">' +
    bwStatusTag(job.status) + '<span class="hint">' + bwEsc(job.engine) + ' · ' +
    bwEsc(String(job.created_at || '').replace('T', ' ').slice(0, 16)) + '</span>' +
    '<button class="btn ghost" data-bact="md" data-bwid="' + bwEsc(job.id) + '">复制 Markdown</button>' +
    '<button class="btn ghost" data-bact="retry" data-bwid="' + bwEsc(job.id) + '">重跑</button>' +
    '<button class="btn ghost" data-bact="del" data-bwid="' + bwEsc(job.id) + '">删除</button>' +
    '</div></div>');

  if (job.error) {
    parts.push('<div class="sp-bd"><div class="hint" style="color:var(--danger-text)">任务失败：' + bwEsc(job.error) + '</div></div>');
  }

  (job.targets || []).forEach(t => {
    const sv = t.survey || {};
    const dg = t.digest || {};
    const st = t.stages || {};
    const stats = sv.stats || {};
    parts.push('<div class="sp-bd box tscroll" style="max-height:none;border-top:1px solid var(--divider)">');
    parts.push('<div style="margin-bottom:8px"><b>' + bwEsc(t.name || t.ref) + '</b> ' +
      '<span class="hint" style="font-family:var(--font-mono);font-size:var(--fs-xs)">' + bwEsc(t.ref || '') + '</span></div>');
    parts.push('<div style="margin-bottom:8px">' + bwStageDots(st) + bwStatusTag(t.status) + '</div>');

    /* 跳过/降级要显眼：一条 skip 若藏在灰字里，等于没跑也像跑完了 */
    Object.keys(st).forEach(k => {
      const v = st[k] || {};
      if (v.state === 'skip' || v.state === 'fail') {
        parts.push('<div class="hint" style="margin:2px 0">' + bwStageCn(k) + ' · ' +
          (v.state === 'skip' ? '跳过：' : '失败：') + bwEsc(v.reason || v.error || '') + '</div>');
      }
    });

    if (stats.files != null) {
      parts.push('<div class="hint" style="margin:4px 0">文件 ' + stats.files +
        '（跳过 ' + (stats.skipped_total || 0) + '）｜代码行 ' + (stats.code_loc || 0) +
        '｜模块 ' + ((sv.modules || []).length) + '｜测试文件 ' + (stats.test_files || 0) + '</div>');
    }
    const lic = sv.license || {};
    parts.push('<div class="hint" style="margin:4px 0">许可证：' + bwEsc(lic.kind || 'unknown') +
      (lic.spdx ? '（' + bwEsc(lic.spdx) + '）' : '') + ' — ' + bwEsc(lic.why || '') + '</div>');
    if ((sv.deps || []).length) {
      parts.push('<div class="hint" style="margin:4px 0">依赖：' + bwEsc((sv.deps || []).slice(0, 12).join('、')) + '</div>');
    }
    if ((sv.entrypoints || []).length) {
      parts.push('<div class="hint" style="margin:4px 0">入口候选：' + bwEsc((sv.entrypoints || []).slice(0, 6).join('、')) + '</div>');
    }
    if ((sv.notes || []).length) {
      parts.push('<div class="hint" style="margin:4px 0">注记：' + bwEsc((sv.notes || []).join('；')) + '</div>');
    }
    if ((sv.skipped && Object.keys(sv.skipped).length)) {
      parts.push('<div class="hint" style="margin:4px 0">跳过目录：' +
        bwEsc(Object.keys(sv.skipped).map(k => k + '×' + sv.skipped[k]).join('、')) + '</div>');
    }
    if (dg.summary) {
      parts.push('<div style="margin:8px 0;padding:8px 10px;background:var(--surface-2);border-radius:8px">' +
        '<div class="hint">逻辑摘要（' + (dg.enriched ? (dg.salvaged ? 'LLM 归纳·截断打捞' : 'LLM 归纳') : '词法兜底') +
        (dg.llm_model ? ' · ' + bwEsc(dg.llm_model) : '') + '）</div>' +
        '<div>' + bwEsc(dg.summary) + '</div></div>');
    }
    if (dg.llm_error) {
      parts.push('<div class="hint" style="margin:4px 0;color:var(--warn-text,var(--text-2))">LLM 未补全：' +
        bwEsc(dg.llm_error) + '（词法契约仍有效）</div>');
    }

    const mods = (sv.modules || []).slice(0, 10);
    if (mods.length) {
      parts.push('<div class="tscroll" style="overflow-x:auto"><table><thead><tr><th>模块</th><th>代码行</th><th>文件</th><th>测试</th><th>导出</th><th>借鉴分</th></tr></thead><tbody>' +
        mods.map(m => '<tr><td>' + bwEsc(m.key) + (m.loc_estimated ? ' <span class="hint">(估)</span>' : '') + '</td>' +
          '<td style="font-variant-numeric:tabular-nums">' + (m.loc || 0) + '</td>' +
          '<td style="font-variant-numeric:tabular-nums">' + (m.files || 0) + '</td>' +
          '<td style="font-variant-numeric:tabular-nums">' + (m.tests || 0) + '</td>' +
          '<td style="font-variant-numeric:tabular-nums">' + ((((m.contract || {}).exports) || []).length) + '</td>' +
          '<td style="font-variant-numeric:tabular-nums">' + (((m.score || {}).score) || 0) + '</td></tr>').join('') +
        '</tbody></table></div>');
    }

    const plan = t.adopt || {};
    if ((plan.items || []).length) {
      parts.push('<div class="sp-sub" style="margin-top:10px">落地方案（只出方案，不改代码）</div>');
      if (plan.note) parts.push('<div class="hint">' + bwEsc(plan.note) + '</div>');
      parts.push(plan.items.slice(0, 12).map(it =>
        '<div class="mem-item" style="padding:8px 0"><p style="margin:0"><b>' + bwEsc(it.capability) +
        '</b> ← ' + bwEsc(it.borrow_from) + '</p>' +
        '<div class="hint">契约：' + bwEsc(it.contract) + '</div>' +
        '<div class="hint">最小改动面：' + bwEsc(it.minimal_surface) + '</div>' +
        ((it.acceptance || []).length ? '<div class="hint">验收：' + bwEsc((it.acceptance || []).join('；')) + '</div>' : '') +
        '</div>').join(''));
    }
    if (plan.prompt_draft) {
      parts.push('<div class="sp-sub" style="margin-top:8px">Make your own 指令草稿</div>' +
        '<pre class="hint" style="white-space:pre-wrap;background:var(--surface-2);padding:8px 10px;border-radius:8px;margin:0">' +
        bwEsc(plan.prompt_draft) + '</pre>');
    }
    parts.push('</div>');
  });

  const comp = (meta.compare || {});
  if ((comp.rows || []).length) {
    const names = (job.targets || []).map(t => t.name || t.ref);
    parts.push('<div class="sp-bd box tscroll"><div class="sp-sub">对标矩阵</div>' +
      '<div class="tscroll" style="overflow-x:auto"><table><thead><tr><th>能力</th><th>判定</th>' +
      names.map(n => '<th>' + bwEsc(n) + '</th>').join('') + '</tr></thead><tbody>' +
      comp.rows.slice(0, 25).map(r => '<tr><td>' + bwEsc(r.capability) + '</td><td>' + bwEsc(r.verdict) + '</td>' +
        (r.cells || []).map(c => '<td>' + (c.match === 'absent' ? '—' : bwEsc(c.match) + '(' + c.loc + ')') + '</td>').join('') +
        '</tr>').join('') + '</tbody></table></div></div>');
  } else if (comp.reason) {
    parts.push('<div class="sp-bd"><div class="hint">未出对标矩阵：' + bwEsc(comp.reason === 'need_two_targets' ? '需要 ≥2 个目标' : comp.reason) + '</div></div>');
  }

  parts.push('<div class="sp-note">只读声明：本页所有分析都未修改目标项目；引用结论前请回原文复核。</div>');
  box.innerHTML = parts.join('');
}

/* ── 数据流 ── */
async function bwFetchJobs() {
  const d = await api('/api/borrow/jobs?limit=50');
  bwJobs = d.jobs || [];
  bwRenderList();
  return d;
}

async function bwOpen(id) {
  const job = await api('/api/borrow/jobs/' + encodeURIComponent(id));
  bwCur = job;
  bwRenderDetail(job);
  bwSchedule();
}

function bwSchedule() {
  if (bwTimer) { clearTimeout(bwTimer); bwTimer = 0; }
  if (!bwCur) return;
  if (bwCur.status !== 'running' && bwCur.status !== 'queued') return;
  bwTimer = setTimeout(async () => {
    bwTimer = 0;
    if (typeof curPage !== 'undefined' && curPage !== 'borrow') return;   // 离页即停
    try {
      await bwFetchJobs();
      if (bwCur) await bwOpen(bwCur.id);
    } catch (e) { /* 下一轮再试；不弹错，避免轮询刷屏 */ }
  }, 2500);
}

async function borrowLoad() {
  const hint = document.getElementById('bwEngineHint');
  try {
    if (!bwEngines) bwRenderEngines(await api('/api/borrow/engines'));
    await bwFetchJobs();
    if (!bwCur && bwJobs.length) await bwOpen(bwJobs[0].id);
    if (!bwJobs.length) bwRenderDetail(null);
  } catch (e) {
    if (hint) hint.textContent = '加载失败：' + (e.message || e);
  }
}

async function bwSubmit() {
  if (bwBusy) return;
  const engine = (document.getElementById('bwEngine') || {}).value || 'local';
  const raw = ((document.getElementById('bwTargets') || {}).value || '').trim();
  const note = ((document.getElementById('bwNote') || {}).value || '').trim();
  const impText = ((document.getElementById('bwImport') || {}).value || '').trim();
  const lines = raw.split('\n').map(s => s.trim()).filter(Boolean);
  const targets = [];
  if (engine === 'explore') {
    if (!impText) return toast('Explore 引擎需要粘贴作品页内容', 'err');
    targets.push({ ref: lines[0] || 'explore-import', text: impText });
  } else {
    if (!lines.length) return toast('请填写至少一个目标', 'err');
    lines.slice(0, 5).forEach(l => targets.push({ ref: l }));
  }
  bwBusy = true;
  try {
    const job = await api('/api/borrow/jobs', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ engine: engine, targets: targets, note: note })
    });
    toast('已提交：' + job.id, 'ok');
    bwCur = job.id;
    await bwFetchJobs();
    await bwOpen(job.id);
  } catch (e) {
    toast('提交失败：' + (e.message || e), 'err');
  } finally {
    bwBusy = false;
  }
}

async function bwCopyMd(id) {
  try {
    const d = await api('/api/borrow/jobs/' + encodeURIComponent(id) + '/report.md');
    const text = d.markdown || '';
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      toast('报告已复制（' + text.length + ' 字符）', 'ok');
    } else {
      toast('当前环境不支持剪贴板，请打开报告端点', 'err');
    }
  } catch (e) { toast('取报告失败：' + (e.message || e), 'err'); }
}

async function bwRetry(id) {
  try {
    const job = await api('/api/borrow/jobs/' + encodeURIComponent(id) + '/retry', { method: 'POST' });
    toast('已重跑：' + job.id, 'ok');
    bwCur = null;
    await bwFetchJobs();
    await bwOpen(job.id);
  } catch (e) { toast('重跑失败：' + (e.message || e), 'err'); }
}

async function bwDelete(id) {
  if (!confirm('删除这条评估记录？（只删 hub 自己的账，不动目标项目）')) return;
  try {
    await api('/api/borrow/jobs/' + encodeURIComponent(id), { method: 'DELETE' });
    if (bwCur && bwCur.id === id) { bwCur = null; bwRenderDetail(null); }
    await bwFetchJobs();
  } catch (e) { toast('删除失败：' + (e.message || e), 'err'); }
}

/* ── 事件绑定：委托一次，容器不随重渲染换壳 ── */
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
      else if (act === 'refresh') borrowLoad();
    });
    const eng = document.getElementById('bwEngine');
    if (eng) eng.addEventListener('change', bwSyncEngineHint);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();
})();