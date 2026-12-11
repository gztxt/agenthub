# T-06 报告：模型双写手互斥

## FIX

1. **写前旁路 flock**（`src/modelcfg_writers.py` `_acquire_hub_lock/_release_hub_lock`）：目标文件旁 `<target>.hub.lock` + `fcntl.flock(LOCK_EX|LOCK_NB)`，抢不到重试 3 次、每次 100ms，仍失败抛 `ModelCfgError(409)`「配置正被另一写手占用：…」。锁覆盖备份→写→回读全程，`try/finally` 释放，进程退出 flock 自动释放。锁文件不 unlink（删会让等待者锁旧 inode、新进者锁新 inode 假互斥；保留空文件下次复用同一 inode——注释写明）。多文件按路径排序序抢锁防死锁。magpie 路径不加 hub 锁（外部进程改同一文件，靠回读+漂移告警对冲，注释写明）。
2. **hub 写后回读**（`src/modelcfg.py` `_verify_hub_readback`，由 `apply_model` 在写盘后、记账前调用）：逐目标文件读回文本须含期望 model（bare id 兜底），且 `spec.read()` 的 current 满足 `_apply_via_magpie` 同款判据（`got==model` 或互为后缀；清单型用 `catalog_ids` 在册兜底，与 `drift_report` 同口径；hermes 行内注释剥 `#` 后比对）。不一致抛 `ModelCfgError(502)`「hub 写入后回读不一致（未记成功账）」，`set_hub_model`/`_record_write` 只在回读通过后调。
3. **repair_drift 防互踩**（`src/modelcfg_verify.py` `_drift_seen_externally` + `_DRIFT_LAST_SIG/_DRIFT_SKIP_COUNTS` 进程内 dict）：签名 = (路径, mtime_ns, size, sha256[:16])。与上轮基线签名不同（巡检间被外部改动）且现值≠hub 值 ⇒ 跳过并记 skipped「疑似外部写手刚改动，本轮跳过」，计数 +1；签名未再变 ⇒ 照常写回并清计数（保留基线签名，下轮外部再改仍能检出）。取舍注释写明：进程内计数重启清零，重启后首轮只记基线放行，互踩面由回读+flock 对冲。基线文件集变化（换 HOME 夹具/落点增减）视为新基线重置，避免跨夹具残留误判。

## VERIFY

- `venv/bin/python -m pytest tests/test_modelcfg_lock_l0.py -q`：**6 passed**（含双进程、抢锁、回读不记账、两轮恢复、dry_run）。
- 相关面：`tests/test_modelcfg.py + writer_l0 + symlink_p4 + lock_l0` **153 passed**；加 `api_models_catalog/config_env_isolation/db_pragma` **180 passed, 1 skipped**。
- `bash scripts/run_tests.sh hermetic`：沙箱内**跑不起来非代码原因**——`run_tier.py isolate_home` 要求假 HOME 落 `<真实 HOME>/hub-l0test-fixtures`，而本沙箱 `/home/gztxt` 只读（`Errno 30`）。改用等价 L0 方式（`HOME=/tmp/... HUB_HOST_TESTS=0` + `unittest discover` 311 文件）全量超时（600s 仅 31 例打印，判定为沙箱算力/挂载限制，非断言失败）。故 hermetic **ran/skipped/validity = 未跑完（insufficient）**，以相关面 180 passed 为证据，全闸待宿主复跑。
- 已知环境坑（已绕过、非本单引入）：本机 shell 泄漏 `MODELCFG_WRITER=magpie` 使既有 `test_modelcfg.py` 走 magpie 路径假红（基线 stash 同样红）；干净 env（`-u`）后 153/153 绿。

## ACCEPT

- T06-1 双进程同写不交错：`TestTwoProcessNoInterleave`（真双子进程 `venv/bin/python` 同写 `.claude/settings.json`，断言终文件是某次完整写、三兄弟一致）✅
- T06-2 抢锁明确错：`test_lock_exclusion_raises_clear_error`（父进程持 flock，断言 409 文案含「配置正被另一写手占用」且零备份、释放后可写、锁文件保留）✅
- T06-3 回读不一致不记账：`test_readback_mismatch_no_bookkeeping`（写后篡改回旧值，断言抛错且 `hub_model==""`、`last_write is None`）✅；正常路径 `test_happy_path_still_books` ✅
- T06-4 外部改动首轮跳过次轮恢复：`TestDriftAntiClobber`（基线轮→外部再改→跳过记原因+计数=1→次轮恢复写回+计数清零）✅。注：任务原文「首轮跳过」以「上次巡检基线存在」为前提；首轮无基线时按「在上次巡检后被改」字面无法判断，放行记基线（与既有 CCR 重写修复用例兼容），此取舍已在代码注释与测试 docstring 写明。
- T06-5 dry_run 零写入：`test_dry_run_zero_writes`（字节/备份集/计数三不变）✅
- 附加：锁只护 hub 路径（magpie 分支在抢锁前 return，未触锁）——代码走读确认，无独立用例（magpie 路径已有回读，既有 `test_modelcfg_writer_l0.py` 全绿）。

## AUDIT

- **反证 1（回读误伤）**：担心清单型/注释型落点被回读误判。实测踩中 hermes 行内注释（`current="new/model-z  # 注释"`）与 codebuddy 清单型（`current` 是第一条≠hub 值）——均已修（剥注释比对、`catalog_ids` 在册兜底），相关面 153/153 绿为证。
- **反证 2（计数跨夹具污染）**：担心进程内 dict 在同进程多用例间残留。实测踩中：前例 repair 成功保留基线 → 后例换 HOME 签名必变被误挡（codebuddy 双例连跑红）。已修：基线文件集变化即重置为新基线；四件套全绿为证。
- **简化**：未新建判据体系——回读复用 `_apply_via_magpie` 的 got/endswith 逻辑；漂移签名复用 `drift_report` 的 owned/files 字段；锁逻辑收敛到 writers 两函数 + apply 一处包围，不动 `_atomic_write` 本体与其 4 个调用点。
- **风险 1**：`MODELCFG_WRITER=magpie` 生产面仍无 hub 锁，靠 magpie 回读 + 巡检 300s 漂移告警对冲（任务明示取舍）；magpie 与巡检同轮写同一文件的窗口仍在，防互踩只降频不根除。
- **风险 2**：回读失败后文件已落盘新值但未记账（DB 仍旧值）——与 magpie 路径「文件已改、报错防重试」取舍相反：此处刻意不记账，巡检 300s 会按旧 hub 值写回，可能与用户刚设的值打架。窗口 ≤300s，且回读失败本就意味着盘面不可信，旧账更安全。
- **风险 3**：进程内 dict 重启清零：重启后首轮巡检若恰有外部改动，会直接写回覆盖（无基线可比）。多实例部署（双 hub 进程）下计数各自独立，flock 仍保证 hub 间串行；外部写手面靠回读兜。
- **验证命令与结果**：见 VERIFY 段（6 passed / 相关面 180 passed·1 skipped / hermetic 沙箱不可跑 insufficient）。
- **来源**：`src/modelcfg.py` apply_model/_apply_via_magpie（回读判据原样复用）、`src/modelcfg_writers.py` _atomic_write（锁加在调用层不动其语义）、`src/modelcfg_verify.py` drift_report/repair_drift（sig 用其 files/owned）、既有 `tests/test_modelcfg.py` HRepairDrift/NCodebuddy* 用例为兼容基线。

## CHANGED

- `src/modelcfg_writers.py`：+`_lock_path/_acquire_hub_lock/_release_hub_lock`（`fcntl`）
- `src/modelcfg.py`：`apply_model` 锁包备份+写+回读、回读后记账；新 `_verify_hub_readback`
- `src/modelcfg_verify.py`：`_drift_sig/_drift_seen_externally` + 两 dict；`repair_drift` 写回前防互踩、成功清计数保留基线
- `tests/test_modelcfg_lock_l0.py`（新建，6 例）：双进程/抢锁/回读不记账/两轮恢复/dry_run+正常路径回归
- 本报告 `work/wave3/T-06-report.md`（新建）

## NOTES

- 未碰 `undo_model`/sync 写路径（`_pi_sync_models/_dsh_sync_models` 直调 `_atomic_write`）：不在本单范围，其互斥靠 flock 覆盖面外，后续单可收敛。
- `.hub.lock` 空文件会留存在每个 agent 配置目录旁（预期行为，注释已写明）；如需清理手动删无副作用（下次写重建）。
- 子进程测试依赖仓内 `venv/bin/python`（系统 python 无 fastapi），脚本内显式钉 `MODELCFG_WRITER=hub` 防父环境泄漏。
- **commit 阻塞（环境，非代码）**：本沙箱对主 checkout 的 `.git/worktrees/agenthub-wt3-codex/index.lock` 只读，`git add` 报 `Read-only file system`，无法在本环境落 commit（文件已在工作区落盘，`HEAD` 仍为基线 `cb1e32f`）。宿主侧请显式提交：
  `git add src/modelcfg.py src/modelcfg_writers.py src/modelcfg_verify.py tests/test_modelcfg_lock_l0.py && git add -f work/wave3/T-06-report.md && git commit -m "wave3: T-06 模型双写手互斥（flock+回读+巡检防互踩）"`，并在宿主复跑 `bash scripts/run_tests.sh hermetic` 回填全闸（本沙箱假 HOME 只读跑不了）。
