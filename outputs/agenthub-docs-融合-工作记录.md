# AgentHub 使用文档优化并融合进项目仓库

## 任务要求

### 用户原始 QUERY
> 继续优化本文件夹的agenthub的使用文档 登录192.168.5.102 融合进agenthub项目说明文档 提交 推送到远程仓库 注意 涉及隐私和敏感数据请处理好

### 明确调整
- 2026-12-17 20:50 用户澄清（question 答复）：要的是**把整个详细说明页面更新成 README 文档**，即 README.md 本体承载完整详细说明，而不是只在 docs/ 新增一份手册（原答复：“是把整个详细说明页面更新成README文档”）

### 需求清单
- [ ] r1（must, content_quality）继续优化本文件夹（outputs）中的 AgentHub 使用文档（5 个 HTML 页面 + assets）
- [ ] r2（must, delivery）登录 192.168.5.102，把使用文档内容融合进 agenthub 项目自身的说明文档
- [ ] r3（must, delivery）在服务器 agenthub 仓库提交并推送到远程
- [ ] r4（must, delivery）隐私与敏感数据处理：不写入密码、令牌、个人账号、手机号等；内网地址按需泛化
- [ ] r5（must, content_quality）README.md 本体成为完整详细说明（融合五页 HTML 站内容），并保留原有知识索引与融合评估
- [ ] r6（must, delivery）同步清理：移除 docs/HANDBOOK.md 与 QUICKSTART 中的交叉引用，避免双口真源；重新提交并推送
- [ ] r7（must, content_quality）README.md 内所有 Markdown 表格源码对齐规整（列宽按显示宽度补齐，分隔行同宽）

## 环境理解
- 本机 Windows + git-bash；SSH 用 paramiko 密码认证，密码在 D:\date1\Desktop\zzst.txt（不记录明文）
- 服务器 192.168.5.102（zzst, Debian 12）；agenthub 位于 /vol1/1000/技术文档/agenthub（远端 github.com/gztxt/agenthub）
- 上次会话停留在版本 0.13.249 / b076028 附近；HTML 站点已含概览、架构、模块、快速上手、运维五页

## 规划及进度

### 当前计划
- [x] 核对服务器仓库状态（干净工作树、HEAD ef08231、远端 github.com/gztxt/agenthub、ahead 6）
- [x] 优化本地 5 个 HTML 文档（版本 0.13.250、提交 ef08231、路由 261、行数 73,646、测试 416、docs 18、日期 2026-12-17、内网 IP 泛化为 hub.lan/127.0.0.1）
- [x] 新增 docs/HANDBOOK.md（353 行）并接进 README 与 docs/QUICKSTART.md；已提交 8f14e66
- [x] 运行 prepush 闸门（后台 /tmp/hub-prepush.log）：①–⑤ 全 PASS，L0 hermetic-clean 全绿零跳过，L0+L1 全绿，selfcheck 通过，EXIT=0
- [x] 推送 origin master：pre-push 钩子全绿，`7bbf66c..8f14e66 master -> master`，EXIT=0
- [x] 核对远端：HEAD=origin/master=8f14e6631cf7…（git ls-remote 同值）
- [x] 按用户澄清重写 README.md（完整说明，479 行）并规整 13 张表；删除 docs/HANDBOOK.md；QUICKSTART 恢复原版
- [x] 按用户裁定放宽 README 体量闸门：`test_readme_is_not_bloated_again` 上限 200→500，并在 docstring 与 README 记录改判
- [x] 提交 7b236a5（README 443 行变更 + test 10 行 + 删 HANDBOOK + 恢复 QUICKSTART），pre-commit L0 全绿
- [x] 推送 origin master：pre-push 全绿，`8f14e66..7b236a5 master -> master`，EXIT=0
- [x] 远端核对：commits/master=7b236a5（4 文件：README/HANDBOOK 删/QUICKSTART/test）；raw README 482 行、23 个二级标题、103 行表格行、无内网 IP/个人路径；docs 目录 18 项且 HANDBOOK 已移除

### 未解决项与下一步
- 提交被 pre-commit 拦住：L0 唯一失败 `tests/test_knowledge_index_l0.py::test_readme_is_not_bloated_again` —— 断言 README 行数 < 200（防流水账），而新 README 479 行（ran 5009，其余全绿）
- 冲突已裁定（用户选“放宽到 500 行”）：README 482 行 < 500，闸门保留其余 3 条约束（Python 3 / 知识索引节 / 历史流水指针）
- 已收尾：本地交付副本 outputs/README.md（与远端逐字一致），旧的 HANDBOOK.md 副本已删
- 行尾陷阱：Windows 上 write_text 默认 CRLF，上传后整文件重写（+290/-290）；已强制转 LF 后重传，diff 回到 +10/-? 正常范围

## 关键证据及证据分析
- 端口 22 开放，banner OpenSSH_9.2p1 Debian-2+deb12u10
- 实例 /health：version 0.13.250、git_sha_boot=git_sha_now=ef082318、code_stale=false、running_matches_head=true、term_sessions=0
- /api/agents：31 个对象（agent 23 / service 3 / gateway 2 / memory 1 / file 1 / tool 1）；src 180 个 .py 73,646 行；装饰器路由 261；static/hub/*.js 21 片；tests/*.py 416；docs/*.md 18
- 仓库提交 8f14e66（docs(handbook)）：README +2、QUICKSTART +3/-1、新增 docs/HANDBOOK.md（353 行）
- 脱敏扫描：HANDBOOK.md 中内网 IP/个人绝对路径/令牌 0 命中（唯一 `?token=` 为旧口径说明）
- 远端复核（GitHub API，2026-12-17 20:46）：default_branch=master、private=false；commits/master=8f14e66（2026-12-17T12:19:49Z）；contents/docs 19 项含 HANDBOOK.md（size 23484，sha e7bb2d8e）；raw README 第 9 行有 HANDBOOK 链接；pushed_at=12:41:23Z
- 文档闸门（tests/test_knowledge_index_l0.py）：`test_readme_is_not_bloated_again` 断言 `len(README lines) < 200`；`test_readme_has_knowledge_index`/`test_readme_refs_history_features`/`test_python_version_requirement_stated` 另三条约束（新 README 均满足：含 Python 3、知识索引节、历史流水指针）

## 工具使用与问题反馈
- paramiko 5.1.0：Transport 无 open_sftp/connect(timeout)，SFTP 对中文路径 put 报 No such file；改用 exec_command + base64 管道传输（rsh.py put/get），远端路径须 `MSYS_NO_PATHCONV=1` 防止 MSYS 改写
- 长命令（git commit 钩子跑 L0、prepush）超过沙箱 120s，必须 setsid/nohup 后台 + 日志轮询；commit 已完成后再启动后台任务前先清理遗留 run_tier 进程

## 中间产物与文档
- 本地站点：index.html / architecture.html / modules.html / quickstart.html / ops.html + assets/site.css, site.js