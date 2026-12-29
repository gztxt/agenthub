"""profiles_registry —— CLI 路径解析地基（断环阶段 C）。

_nvm_bins/extra_path_dirs/cli_env/which 从 profiles.py 逐字迁入；零内部依赖。
vitals/agentscan 改指本模块，profiles 门面 re-export 同一函数对象；
patch 探测目录须打本模块（profiles._nvm_bins 赋值不传导到 which 内部）。
"""
import os
import shutil
import time
from pathlib import Path
from typing import Dict, List, Optional


def _nvm_bins() -> List[Path]:
    """`~/.nvm/versions/node/*/bin`（多版本按目录名倒序，新版优先）。

    为什么必须补这一路（2026-09-27 实测，不是假想）：hub 跑在 systemd 用户单元里，
    其 `PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin` —— 没有
    nvm。而 `pi`（v0.85.1）这个 npm 全局 CLI 只存在于 `~/.nvm/versions/node/v24.18.0/bin`，
    于是生产进程里 `which('pi')` 落空 ⇒ vitals 判 not_installed ⇒ **整张卡被拦**，
    本机项目页候选框里当然也没有它（交互 shell 里能 which 到，纯属 PATH 假象）。
    只补搜索目录、不改进程 PATH，不影响其它工具链。"""
    root = Path.home() / ".nvm" / "versions" / "node"
    if not root.is_dir():
        return []
    return sorted((d / "bin" for d in root.iterdir() if (d / "bin").is_dir()),
                  key=lambda p: p.parent.name, reverse=True)


def extra_path_dirs() -> List[str]:
    """终端子进程 PATH 需要**前置**的目录（目前 = nvm node bin，新版优先 + bun bin）。

    为什么光有 which() 兜底还不够（2026-09-27 实测）：`which` 只解决"hub 自己找
    不找得到这个 CLI"，解决不了"CLI 起来之后自己再找解释器"。`pi` 的 shebang 是
    `#!/usr/bin/env node`，服务 PATH 里没有 nvm ⇒ 内核把它交给**系统 node v20.20.2**，
    而 pi v0.85.1 的 bundle 用了 `node:fs` 的 `globSync`（Node 22+ 才有）⇒ 启动就
    `SyntaxError: ... does not provide an export named 'globSync'`，终端里是一屏 JS
    堆栈。交互 shell 里 PATH 含 nvm（v24.18.0）⇒ 一切正常，所以「本机跑没事、
    hub 里必崩」。前置目录而不是改 node 软链、也不改 systemd 单元配置。

    2026-10-24 补 bun（同族第二例）：omp（oh-my-pi）shebang 是 `#!/usr/bin/env bun`。
    omp 卡当前用 /bin/sh 包装脚本绕过了这层（见 PROFILES 里 omp 卡注释），这里仍补：
    终端里手敲 `bun`/`bunx`、以及将来任何 bun 系 CLI 都受益。
    ⚠ 只加 `~/.bun/bin`（本机 1.3.14，满足 omp `engines.bun>=1.3.14`）；
      `/var/apps/bunjs/target/bin` 那枚 1.3.9 **不加**——它会抢答案。"""
    dirs = [str(d) for d in _nvm_bins()]
    bun = _bun_bin()
    if bun:
        dirs.append(str(bun))
    kimi = _kimi_code_bin()
    if kimi:
        dirs.append(str(kimi))
    return dirs


def cli_env() -> Dict[str, str]:
    """起 CLI 子进程（终端 / 原生界面 / 派发适配器）共用的 env —— **唯一口径**。

    2026-10-29：这段逻辑原在 `api_agents._ui_spawn_env()`，派发侧的 CLI 适配器
    也需要同一份 PATH（否则 hub 进程里找不到 nvm/local 里的 CLI，而交互 shell 里
    一切正常 ⇒ 开发环境假绿）。两处各写一份必然漂移，故收在这里。

    PATH 必须**前置** `extra_path_dirs()`：这些 CLI 的 shebang 是
    `#!/usr/bin/env node|bun`，追加在尾部仍会拿到系统 node。
    """
    env = dict(os.environ)
    extra = extra_path_dirs() + [
        str(Path.home() / ".npm-global" / "bin"),
        str(Path.home() / ".local" / "bin"), "/usr/local/bin"]
    env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    return env


def _kimi_code_bin() -> Optional[Path]:
    """`~/.kimi-code/bin` 存在才返回（Moonshot Kimi CLI，默认 ~/.local/bin 外）。

    与 `_nvm_bins()` / `_bun_bin()` 同构成函数：L0 测试要能 patch 掉它才能钉
    「没有 kimi 的机器上 PATH 原样」这条不变量。只认 `~/.kimi-code/bin`。
    """
    d = Path.home() / ".kimi-code" / "bin"
    return d if d.is_dir() else None


def _bun_bin() -> Optional[Path]:
    """`~/.bun/bin` 存在才返回（2026-10-24：omp 等 bun 系 CLI 的解释器目录）。

    与 `_nvm_bins()` 同构成函数而非内联 `Path.home()`：L0 测试要能 patch 掉它
    才能钉「没有 bun 的机器上 PATH 原样」这条不变量（见 test_term_child_env.py）。
    只认 `~/.bun/bin`（本机 bun 1.3.14，满足 omp `engines.bun>=1.3.14`）——
    `/var/apps/bunjs/target/bin` 的 1.3.9 不满足，故意不收。"""
    bun_bin = Path.home() / ".bun" / "bin"
    return bun_bin if bun_bin.is_dir() else None


#: which 结果 TTL 缓存（2026-11-28，PT-20261128-02 影子画像实测）：
#: 单请求对同一批 CLI 名重复解析 ~27 次（fallback 目录扫描 ~0.2ms/次，1971 次调用
#: 占 0.35s/30s）。TTL 2s：新装/改装 CLI 最迟 2s 可见。
#: **测试契约**：patch 探测目录（_nvm_bins/_bun_bin/Path.home）前必须先
#: `_which_cache_clear()`——test_term_child_env / test_profiles_codebuddy 的 setUp 已接。
_WHICH_TTL_S = 2.0
_which_cache: Dict[str, tuple[float, Optional[str]]] = {}


def _which_cache_clear() -> None:
    """测试/运维钩子：清空 which 结果缓存（改 PATH 或 patch 探测目录后调用）"""
    _which_cache.clear()


def which(name: str) -> Optional[str]:
    """which + 常见用户 bin 目录兜底（服务进程 PATH 可能不含 ~/.local/bin、~/.npm-global/bin、nvm）

    带 2s TTL 缓存（见上方 `_WHICH_TTL_S` 注释）；测试 patch 探测目录前先清缓存。
    """
    now = time.monotonic()
    hit = _which_cache.get(name)
    if hit is not None and now - hit[0] < _WHICH_TTL_S:
        return hit[1]
    p = shutil.which(name)
    if p:
        _which_cache[name] = (now, p)
        return p
    for d in (Path.home() / ".local/bin", Path.home() / ".npm-global/bin",
              Path("/usr/local/bin"), Path.home() / "bin",
              Path.home() / ".kimi-code" / "bin") + tuple(_nvm_bins()):
        f = d / name
        if f.is_file() and os.access(f, os.X_OK):
            _which_cache[name] = (now, str(f))
            return str(f)
    _which_cache[name] = (now, None)
    return None
