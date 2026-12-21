/* 25-workflow-nav.js — T7-03（2026-12-21）：工作流导航快捷条
   目标：侧栏按工作流（项目 / 任务 / Agent / 记忆知识 / 自动化 / 治理）给入口，**不为美观整页重写**：
   原有 4 个常驻项 + 4 组手风琴（AGENTS / 基础设施 / 系统 / 设置）一字不动，只在 #navTree 上方
   加一条工作流芯片条，把 6 个常用工作流指向既有页面/分组：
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
  const title = document.createElement('div');
  title.className = 'wf-title';
  title.textContent = '工作流';
  box.appendChild(title);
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
