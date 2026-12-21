# AgentHub 代码库清点（CODEBASE-INVENTORY）

> 实测日期：2026-12-20（工作区快照）。所有数字都给出「复现命令」，命令在仓库根
> `/fs/1000/ftp/技术文档/agenthub` 下执行。凡文档旧口径与本文不一致的，以本文实测为准。

## 0. 快照摘要

| 项 | 实测值 |
|---|---|
| 分支 | `iteration/20261220` |
| HEAD | `ad9225b5fca031a4ef9be9e914de18ed5d1ca4dc`（2026-12-19 00:51:39 +0800，`v0.13.253`） |
| 工作区 `src/main.py` VERSION | `0.13.255`（有未提交改动；见 §1） |
| `src/` Python 文件 | **182** = 顶层 143 + `adapters/` 5 + `catalog/` 16 + `vendor/` 18 |
| `src/` 代码行 | **74,932**（顶层 68,399 + adapters 1,356 + catalog 3,113 + vendor 2,064） |
| `static/` 文件 | **52**，其中 `.js` **31**（非 vendor 24） |
| `tests/` | `test_*.py` **343**、`verify_*.py` **53**、`probe_*.py` **16** |
| 路由 | OpenAPI **224** 路径 / **253** HTTP 操作（GET 134 / POST 94 / PUT 6 / DELETE 16 / PATCH 3）+ 1 个 WebSocket（不在 OpenAPI） |
| 路由装饰器 | **254** = 上面的 253 + 1 WS；`app.include_router(` **43** 处 |
| SQLite 表 | 源码 `CREATE TABLE` **69** 条 / 68 个不同表名（`meta` 在多处出现）/ 分布在 20 个文件 |
| 实际数据库 | `data/agents.db` 1,041,858,560 B（50 表，含 `sqlite_sequence`）；`data/catalog.db` 2,803,818,496 B（29 表）；`data/tasks.db` **0 B 孤儿空文件** |
| 导入循环 | **顶层 import 环 1 个**（memory ↔ memory_archive）；**含函数内延迟 import 共 4 个 SCC / 31 模块** |

## 1. Git 与版本

```bash
git rev-parse --abbrev-ref HEAD
git rev-parse HEAD
git log -1 --format='%cI %s'
grep -n '^VERSION =' src/main.py
git status --short | wc -l
```

实测输出要点：

- `iteration/20261220`
- `ad9225b5fca031a4ef9be9e914de18ed5d1ca4dc`
- `2026-12-19T00:51:39+08:00 feat(resources): Argus 式资源页增强 — 进程树/搜索排序/详情/批量结束/PID复用防护 (v0.13.253)`
- `src/main.py:133:VERSION = "0.13.255"`

> 注意：HEAD 版本（0.13.253）与工作区 `VERSION`（0.13.255）不同，说明工作区带着
> 未提交的增量改动（`git status` 可见 `CHANGELOG.md`、`src/main.py`、`src/resilience.py` 等）。
> 本清点基于**当前工作区文件**，不是 `git show HEAD:` 的纯提交内容。

## 2. 目录与文件规模

### 2.1 `src/` 分目录

| 目录 | `.py` 数 | 行数 |
|---|---:|---:|
| `src/`（顶层，不含子包） | 143 | 68,399 |
| `src/adapters/` | 5 | 1,356 |
| `src/catalog/` | 16 | 3,113 |
| `src/vendor/` | 18 | 2,064 |
| **合计** | **182** | **74,932** |

```bash
find src -name '*.py' | wc -l
python3 - <<'PY'
import pathlib
root = pathlib.Path('src')
def n(p):
    return sum(1 for _ in open(p, 'rb'))
files = sorted(root.rglob('*.py'))
print('total', len(files), sum(n(p) for p in files))
for sub in ('', 'adapters', 'catalog', 'vendor'):
    ps = sorted((root / sub).glob('*.py')) if not sub else sorted((root / sub).rglob('*.py'))
    print(sub or 'top', len(ps), sum(n(p) for p in ps))
PY
```

### 2.2 `static/`

```bash
find static -type f | wc -l
find static -name '*.js' | wc -l
find static -name '*.js' -not -path 'static/vendor/*' | wc -l
```

实测：`static` 52 个文件，`.js` 31 个（其中非 vendor 24 个）。

### 2.3 `tests/`

```bash
ls tests/test_*.py | wc -l
ls tests/verify_*.py | wc -l
ls tests/probe_*.py | wc -l
```

实测：`test_*.py` 343、`verify_*.py` 53、`probe_*.py` 16。分层定义与收集方式见
`tests/tiers.py`、`scripts/run_tier.py`、`scripts/run_tests.sh`；基线见
`docs/quality/BASELINE.md`（2026-12-21 实测：L0=5573 / L1=79+1 skip / L2=69 文件；初版 2026-12-20 曾记 5065）。

模块职责归类见 [MODULE-MAP.md](MODULE-MAP.md)；三条主链路见 [DATA-FLOW.md](DATA-FLOW.md)。

## 3. 路由实测（取代旧文档的「261」）

### 3.1 运行中 OpenAPI

```bash
curl -sS http://127.0.0.1:3102/openapi.json -o /tmp/agenthub-openapi.json
python3 - <<'PY'
import json, collections
d = json.load(open('/tmp/agenthub-openapi.json'))
c = collections.Counter(k for p in d['paths'].values()
                        for k in p if k.lower() in ('get','post','put','patch','delete'))
print('paths', len(d['paths']), 'ops', sum(c.values()), dict(c))
PY
```

实测（2026-12-20，服务 `127.0.0.1:3102`）：

- 路径 **224**
- HTTP 操作 **253**：`GET 134`、`POST 94`、`PUT 6`、`DELETE 16`、`PATCH 3`
- OpenAPI 不含 WebSocket。装饰器扫描另有 **1** 个 `@router.websocket(`（Web 终端 `src/term.py`），故总端点 **254**。

### 3.2 源码装饰器与路由挂载

```bash
grep -rhoE '@(router|app)\.(get|post|put|patch|delete|websocket)\(' src --include='*.py' | sort | uniq -c
grep -rho 'app\.include_router(' src --include='*.py' | wc -l
```

实测：

```text
@*.get(       134
@*.post(       94
@*.delete(     16
@*.patch(       3
@*.put(         6
@*.websocket(   1
合计           254
app.include_router(   43
```

> 与旧文档口径的差异：旧评估文档写 261 路由。实测为 **224 路径 / 253 HTTP + 1 WS**，
> 推断 261 来自某次包含注释/重复计数或不同版本的快照，已不可复现，不再引用。

## 4. 数据库与持久化

### 4.1 磁盘上的库

```bash
ls -l data/*.db
python3 - <<'PY'
import sqlite3
for name in ('agents.db', 'catalog.db', 'tasks.db'):
    p = f'data/{name}'
    con = sqlite3.connect(f'file:{p}?mode=ro', uri=True)
    ts = [r[0] for r in con.execute(
        "select name from sqlite_master where type='table' order by name")]
    print(name, len(ts), ' '.join(ts))
    con.close()
PY
```

| 文件 | 字节 | 表数 | 说明 |
|---|---:|---:|---|
| `data/agents.db` | 1,041,858,560 | 50 | 主库（含 `sqlite_sequence`）。WAL 模式下 `-wal` 另计 |
| `data/catalog.db` | 2,803,818,496 | 29 | 统一编目库（`catalog/schema.py`）；含 FTS 影表 |
| `data/tasks.db` | **0** | 0 | **孤儿空文件**：任务表实际在 `agents.db`（`tasks`/`task_runs`/`task_run_budgets`），该文件可视为历史残留 |

### 4.2 `agents.db` 表清单（50）

业务表 49 个 + SQLite 内部 `sqlite_sequence`：

```
action_decisions  action_requests  action_results  admission  agent_models
app_prefs  asset_audit  borrow_jobs  borrow_targets  chat_messages  chat_sessions
command_receipts  custom_agents  dataset_items  dataset_versions  datasets
eval_runs  experiences  github_repo_cache  github_settings  github_sources  jobs
manager_messages  mcp_acl  mcp_servers  mcp_source_cache  mcp_sources  memories
memory_docs  menu_items  model_call_logs  model_writes  profile_events
ref_cards  ref_jobs  ref_repo_kb  ref_sources  session_events  skill_assets
sqlite_sequence  task_run_budgets  task_runs  tasks  telemetry_events
term_rec_meta  term_recordings  term_settings  user_credentials  user_perms  users
```

当前行数抽样（只读）：

```bash
python3 - <<'PY'
import sqlite3
con = sqlite3.connect('file:data/agents.db?mode=ro', uri=True)
for t in ('tasks', 'task_runs', 'task_run_budgets'):
    print(t, con.execute(f'select count(*) from {t}').fetchone()[0])
PY
```

实测：`tasks=36`、`task_runs=4`、`task_run_budgets=0`。

### 4.3 `catalog.db` 表清单（29）

```
alias  chunk  chunk_fts  chunk_fts_config  chunk_fts_data  chunk_fts_docsize
chunk_fts_idx  chunk_ftsu  chunk_ftsu_config  chunk_ftsu_data  chunk_ftsu_docsize
chunk_ftsu_idx  chunk_uni  edge  meta  obj  scan_run  sqlite_sequence  sqlite_stat1
src  x_agent  x_doc  x_log  x_memory  x_project  x_service  x_session  x_skill  x_task
```

其中 `chunk_fts*` / `chunk_ftsu*` 是 FTS5 影表（各 4 个，共 8 个），`sqlite_sequence`、
`sqlite_stat1` 为 SQLite 内部表；基础表 19 个（含 `chunk`、`chunk_uni` 两个 FTS 虚表本身）。

### 4.4 源码中的 `CREATE TABLE`

```bash
python3 - <<'PY'
import re, pathlib, collections
rx = re.compile(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"\[]?([A-Za-z0-9_]+)[`"\]]?\s*\(', re.I)
ct = []
for p in sorted(pathlib.Path('src').rglob('*.py')):
    for m in rx.finditer(p.read_text(encoding='utf-8', errors='replace')):
        ct.append((p.relative_to('src').as_posix(), m.group(1)))
c = collections.Counter(n for _, n in ct)
print('statements', len(ct), 'unique', len(c), 'files', len(set(f for f, _ in ct)))
print('dups', {k: v for k, v in c.items() if v > 1})
print(collections.Counter(f for f, _ in ct))
PY
```

实测：**69 条语句 / 68 个不同表名 / 20 个文件**。`meta` 在 `catalog/schema.py` 与
`memindex.py` 各定义一次（两个库的同名表）。按文件：

| 文件 | 语句 | 文件 | 语句 |
|---|---:|---|---:|
| `db.py` | 18 | `catalog/schema.py` | 17 |
| `dataset.py` | 5 | `actionplane.py` | 3 |
| `refscout_base.py` | 3 | `tasks.py` | 3 |
| `borrow.py` / `ghsettings.py` / `mcpgw.py` / `mcpregistry.py` / `memindex.py` / `modelcfg.py` | 各 2 | `admission.py` / `approvals.py` / `cronjobs.py` / `githubprojects.py` / `modelcalls.py` / `refscout_kb.py` / `skill_assets.py` / `term.py` | 各 1 |

> 注意：`memindex.py` 建的是独立的 `data/memindex.db`（当前 `data/` 下并不存在该文件，
> 属按需/投影库）；`catalog/schema.py` 建 `data/catalog.db`；其余绝大多数落 `data/agents.db`。
> 不要把源码里的 68 个表名与某一个库的 50/29 表直接相加比较。

## 5. 导入依赖与循环依赖

用 Python `ast` 解析 182 个 `src/**/*.py` 的 import，Tarjan SCC 求强连通分量。

- **顶层 import 环**（只在模块顶层 `import`/`from … import`）：
  **1 个 SCC / 2 模块**：`memory ↔ memory_archive`。
- **含函数内延迟 import**（`ast.walk` 全节点，架构上常见的破环手法）：
  **4 个 SCC / 31 模块**：

| SCC | 模块数 | 模块 |
|---|---:|---|
| 1 | 22 | `intake`, `llm`, `memfed`, `memory`, `memory_archive`, `modelcfg`, `modelcfg_verify`, `modelcfg_writers`, `modelgate`, `refscout`, `refscout_base`, `refscout_collect`, `refscout_install`, `refscout_rank`, `refscout_render`, `refscout_sources`, `skill`, `skill_assets`, `skill_rerank`, `skill_store`, `tasks_tiers`, `tiercfg` |
| 2 | 4 | `agentscan`, `capabilities`, `profiles`, `vitals` |
| 3 | 3 | `tasks_dag`, `tasks_replan`, `tasks_runner` |
| 4 | 2 | `ghsettings`, `githubprojects` |

```bash
python3 - <<'PY'
import ast, pathlib, collections
root = pathlib.Path('src')
files = sorted(root.rglob('*.py'))
mods = {}
for p in files:
    rel = p.relative_to(root).with_suffix('')
    parts = list(rel.parts)
    if parts[-1] == '__init__': parts = parts[:-1]
    mods[str(p)] = '.'.join(parts)
names = set(mods.values())

def edges(include_lazy):
    g = collections.defaultdict(set)
    for p in files:
        me = mods[str(p)]
        is_pkg = p.name == '__init__.py'
        pkg = me if is_pkg else (me.rsplit('.', 1)[0] if '.' in me else '')
        tree = ast.parse(p.read_text(encoding='utf-8', errors='replace'))
        nodes = list(ast.walk(tree)) if include_lazy else tree.body
        for node in nodes:
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.name in names: g[me].add(a.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    base = pkg.split('.') if pkg else []
                    up = node.level - 1
                    if up > 0: base = base[:-up] if up <= len(base) else []
                    if node.module: base = base + node.module.split('.')
                    n = '.'.join(base)
                    if n in names: g[me].add(n)
                    for a in node.names:
                        cand = (n + '.' + a.name) if n else a.name
                        if cand in names: g[me].add(cand)
                elif node.module:
                    n = node.module
                    if n in names: g[me].add(n)
                    for a in node.names:
                        cand = n + '.' + a.name
                        if cand in names: g[me].add(cand)
    return g

def sccs(g):
    index = 0; stack = []; on = set(); idx = {}; low = {}; out = []
    def go(v):
        nonlocal index
        idx[v] = low[v] = index; index += 1; stack.append(v); on.add(v)
        for w in g[v]:
            if w not in idx:
                go(w); low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], idx[w])
        if low[v] == idx[v]:
            c = []
            while True:
                w = stack.pop(); on.discard(w); c.append(w)
                if w == v: break
            if len(c) > 1: out.append(sorted(c))
    for v in sorted(g):
        if v not in idx: go(v)
    return sorted(out, key=len, reverse=True)

for flag in (False, True):
    s = sccs(edges(flag))
    print('INCLUDE_LAZY' if flag else 'TOPLEVEL_ONLY', len(s))
    for c in s: print(len(c), c)
PY
```

> 读法：顶层只有 `memory`/`memory_archive` 是硬环；另外 3 个 SCC 靠函数内
> `import` 打破，运行期不会形成导入死锁，但模块边界并不干净（见 `MODULE-MAP.md`
> 的「大模块与耦合热点」）。

## 6. 与旧文档/计划口径的差异（需在后续文档统一）

| 旧口径 | 本文实测 | 处理 |
|---|---|---|
| 计划文档 T0-01 写「207 项 `src` 模块」 | `src/**/*.py` = **182**（顶层 143 + adapters 5 + catalog 16 + vendor 18） | 以 182 为准；`MODULE-MAP.md` 覆盖全部 182（143 顶层按 A–K 分组 + 3 个子包单列） |
| 旧评估文档写 261 路由 | OpenAPI 224 路径 / 253 HTTP + 1 WS = 254 端点 | 以实测为准，后续 API 清单（T0-02）按 254 端点逐个登记 |
| 认为 `tasks.db` 承载任务表 | `data/tasks.db` 0 B，任务三表在 `data/agents.db` | 文档与运维脚本不要指向 `tasks.db` |
| 循环依赖未记录 | 顶层 1 环（2 模块）；含 lazy 4 SCC（31 模块） | 重构/拆分时优先看这 31 个模块的边界 |

## 7. 复核清单（一屏）

```bash
cd /fs/1000/ftp/技术文档/agenthub
git rev-parse HEAD && grep -n '^VERSION =' src/main.py
find src -name '*.py' | wc -l
curl -sS http://127.0.0.1:3102/openapi.json | python3 -c \
 'import json,sys,collections;d=json.load(sys.stdin);c=collections.Counter(k for p in d["paths"].values() for k in p if k.lower() in ("get","post","put","patch","delete"));print(len(d["paths"]),sum(c.values()),dict(c))'
python3 -c 'import sqlite3;c=sqlite3.connect("file:data/agents.db?mode=ro",uri=True);print(len(c.execute("select name from sqlite_master where type=\"table\"").fetchall()))'
ls -l data/*.db
```
