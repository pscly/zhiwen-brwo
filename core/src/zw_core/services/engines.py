"""引擎层：找到 Chrome、拉起进程、等它就绪、停掉它、清理磁盘。

这一层的每一条都是踩过坑写下来的，`# 坑：` 开头的注释不要删。

## 0.2.0 的三处实质改动

1. **等就绪改为读 `DevToolsActivePort`**，并校验端口与 ws 路径。
   以前只轮询 `http://127.0.0.1:<分配端口>/json/version` 就够了——直到有一次
   进程起来就崩、而同一端口上恰好有另一个 chrome（或上一次没退干净的）在响应，
   于是我们把**别人**的 ws 地址登记进了网关，客户端连过去看到的是别的环境。
   现在必须证明"这个端口是我的进程开出来的"才算就绪。
2. **扩展支持 slug**。环境里存库里 slug，启动时解析成真实路径；老数据里的
   绝对路径继续兼容。
3. **时区 / Accept-Language / 平台版本 / 禁用伪装项** 真正下发到命令行与子进程环境，
   以前 `fp_timezone` 只是躺在数据库里从来没生效过。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import threading
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import psutil

from ..config import Settings, get_settings
from .proc import popen_hidden, run_hidden

IS_WIN = sys.platform == "win32"
logger = logging.getLogger("zw.engines")

# Windows 上常见的安装位置（按优先级）
_WIN_CANDIDATES = [
    r"%LOCALAPPDATA%\Chromium\Application\chrome.exe",
    r"%PROGRAMFILES%\Chromium\Application\chrome.exe",
    r"%PROGRAMFILES(X86)%\Chromium\Application\chrome.exe",
    r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
    r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe",
]
_POSIX_CANDIDATES = [
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/snap/bin/chromium",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]

# 全平台都必须带的基础参数
BASE_ARGS = [
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-features=Translate,OptimizationHints",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    # 坑：不加这个，新版 Chromium 会拒绝跨源 ws 连接，网关永远连不上
    "--remote-allow-origins=*",
    # 别弹"恢复上次会话"，否则每次启动都是一堆旧标签
    "--hide-crash-restore-bubble",
]

# 只在 Linux 上加的参数。/dev/shm 太小是容器/嵌入式 Linux 的问题，
# 放到 BASE_ARGS 里会让 Windows 上的命令行带一堆无意义参数（排查时很误导）。
_POSIX_ONLY_ARGS = [
    "--disable-dev-shm-usage",
]


class EngineError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class LaunchResult:
    pid: int
    port: int
    ws_url: str
    http_url: str
    cmdline: list[str]
    started_at: float


# ── 找引擎 ────────────────────────────────────────────────
def windows_engine_rank(path: Path, engine_dir: Path) -> tuple[int, tuple[int, ...], int, str]:
    """自动安装的同系列内核按版本号降序，不能按路径长度选中旧版。"""
    relative = path.relative_to(engine_dir)
    name = str(relative).lower()
    family = 0 if "ungoogled" in name else 1 if "fingerprint" in name else 2
    match = re.fullmatch(r"ungoogled-v?(\d+\.\d+\.\d+\.\d+(?:[-.]\d+)*)", path.parent.name.lower())
    version = tuple(-int(n) for n in re.split(r"[-.]", match.group(1))) if match else (0,)
    return family, version, len(name), name


def find_chrome(s: Settings) -> Path:
    """按优先级找浏览器可执行文件。

    ## `ZW_ENGINE_POLICY=ungoogled`（默认，2026-11-18 起）

    只认**带 ungoogled 字样**的内核，找不到就报错并告诉用户怎么装，
    **不会静默退回官方 Chrome** —— 官方 Chrome 137 起忽略 `--load-extension`，
    退回去等于悄悄丢掉插件能力，用户不会知情。

    ## `ZW_ENGINE_POLICY=any`

    旧行为：引擎目录 → 系统 Chrome → PATH。
    """
    if s.chrome_bin:
        p = Path(s.chrome_bin).expanduser()
        if p.is_file():
            return p
        raise EngineError("ENGINE_NOT_FOUND", f"ZW_CHROME_BIN 指向的文件不存在：{p}")

    want_ungoogled = str(getattr(s, "engine_policy", "any") or "any").lower() == "ungoogled"

    # 1. 数据目录下的 engines/ 里找（推荐做法，便于版本共存）
    names = ["chrome.exe", "chrome", "chromium.exe", "chromium"] if IS_WIN else ["chrome", "chromium"]
    hits: list[Path] = []
    if Path(s.engine_dir).exists():
        for name in names:
            hits.extend(sorted(Path(s.engine_dir).rglob(name)))
        hits = [h for h in hits if h.is_file() and os.access(h, os.X_OK)] if not IS_WIN else [h for h in hits if h.is_file()]
        # 目录遍历顺序不可靠：ungoogled 优先（能加载扩展），其次 fingerprint，最后才轮到别的
        def _rank(h: Path) -> tuple[int, int]:
            t = str(h).lower()
            if "ungoogled" in t:
                return (0, len(t))
            if "fingerprint" in t:
                return (1, len(t))
            return (2, len(t))
        if IS_WIN:
            hits.sort(key=lambda h: windows_engine_rank(h, Path(s.engine_dir)))
        else:
            hits.sort(key=_rank)
    if hits:
        if not want_ungoogled:
            return hits[0]
        un = [h for h in hits if _is_ungoogled_family(h, Path(s.engine_dir))]
        if un:
            return un[0]
        # policy=ungoogled 但引擎目录里只有"官方内核" → 不用它，往下走给出明确指引

    if not want_ungoogled:
        # 2. 系统常见位置
        for cand in _WIN_CANDIDATES if IS_WIN else _POSIX_CANDIDATES:
            expanded = Path(os.path.expandvars(cand))
            if expanded.exists():
                return expanded

        # 3. PATH
        for name in ("chrome", "chromium", "google-chrome", "chromium-browser", "msedge"):
            found = shutil.which(name)
            if found:
                return Path(found)

    from . import enginesrc

    prog = enginesrc.progress()
    if prog.get("state") in ("resolving", "downloading", "extracting", "verifying"):
        raise EngineError(
            "ENGINE_PREPARING",
            f"正在准备 ungoogled-chromium 内核（{prog.get('message') or ''}"
            f"{'，' + str(prog.get('percent', 0)) + '%' if prog.get('percent') else ''}）。"
            "下载完成后新建/启动环境即可；进度看控制台或 GET /api/v1/engine。",
        )
    raise EngineError(
        "ENGINE_NOT_FOUND",
        "没有找到可用的 ungoogled-chromium 内核（官方 Chrome 137 起不加载命令行扩展，"
        "所以这里不会退回官方内核）。三种解决办法任选其一：\n"
        "  1) 让客户端自动下载：POST /api/v1/engine/install，或命令行 `zw engine install`\n"
        "  2) 把 ungoogled-chromium 解压到 <数据目录>/engines/ 下\n"
        "  3) 设 ZW_ENGINE_URL + ZW_ENGINE_SHA256 指向你自己的压缩包\n"
        f"当前数据目录：{s.root}",
    )


def _is_ungoogled_family(bin_path: Path, engine_dir: Path | None = None) -> bool:
    """这个内核算不算"去谷歌化家族"。

    ## 为什么不能只看路径里有没有 "ungoogled"

    `fingerprint-chromium` **本身就是 ungoogled-chromium 的分支**
    （上游 README 原话：an open source fingerprint browser **based on Ungoogled
    Chromium**），它同样能加载 `--load-extension`。如果只认 "ungoogled"，用户装了
    fingerprint-chromium 反而会被判成"没有可用内核" —— 这是把人往错误方向推。

    所以判据是"**不是官方发行版**"：带 ungoogled 或 fingerprint 字样都接受。
    真正决定能不能加载扩展的是**探针实测**（`extprobe.probe`），名字只用来排序/初筛。
    """
    # **只看引擎目录内的相对路径**，不要拿绝对路径做判断。
    #
    # 真实踩到过：pytest 的 `tmp_path` 里含测试函数名
    # （`.../test_ungoogled_policy_rejects_0/engines/official-chrome-157/chrome`），
    # 路径里有 "ungoogled"，于是"官方内核"被判定成 ungoogled 家族 ——
    # 测试表现成"拒不掉官方内核"，查了半天才发现是被自己的目录名骗了。
    # 同理，用户把引擎放在 `D:\ungoogled测试\` 这种目录下也会误判。
    if engine_dir is not None:
        try:
            rel = str(bin_path.relative_to(engine_dir)).lower()
        except (ValueError, OSError):
            rel = bin_path.name.lower()
        # **还要看 engine_dir 自己的目录名**。
        #
        # 很多人（包括我们的测试）是把 `ZW_ENGINE_DIR` 直接指到内核目录：
        #   ZW_ENGINE_DIR=/opt/xxx/ungoogled-chromium-150.0.7871.186/
        # 此时 `chrome` 的相对路径就只有 `chrome`，不含 ungoogled 字样 ——
        # 只看相对路径会把这个内核判成"官方发行版"然后拒绝掉。
        # （这是改「别拿绝对路径判断」之后引入的回归，被 ui-check 的
        #  "点启动后变成运行中" 超时抓到。）
        # 相对路径里"有信息"（含目录层级）就以它为准；只有相对路径就是裸文件名
        # （`chrome` / `chrome.exe`）时，才允许参考 engine_dir 的目录名。
        #
        # 这条分界很重要，两个方向都踩过：
        #   · `ZW_ENGINE_DIR=/opt/ungoogled-chromium-150/` + `chrome`
        #     → 相对路径无信息，必须看目录名，否则真内核被拒
        #   · `ZW_ENGINE_DIR=.../test_x/engines` + `official-chrome-157/chrome`
        #     → 相对路径明确说了是官方内核，绝不能被上层目录名里的
        #       "ungoogled"（测试名/用户自建目录名）洗白
        has_structure = os.sep in rel or "/" in rel
        t = rel if has_structure else (rel + " " + engine_dir.name.lower())
    else:
        t = bin_path.name.lower()
    return "ungoogled" in t or "fingerprint" in t


def prepare_engine_async(s: Settings | None = None) -> dict[str, Any]:
    """客户端启动时调用：policy=ungoogled 且没有内核就在后台装。

    不阻塞启动（下载 150–200MB 可能要几分钟），进度由 `enginesrc.progress()` 暴露。
    失败不抛：启动阶段抛异常会把整个客户端带下去，而"没内核"是可以稍后重试的状态。
    """
    s = s or get_settings()
    if str(getattr(s, "engine_policy", "any") or "any").lower() != "ungoogled":
        return {"started": False, "reason": "policy 不是 ungoogled"}
    if not bool(getattr(s, "engine_auto_install", False)):
        return {"started": False, "reason": "ZW_ENGINE_AUTO_INSTALL 关闭"}
    if s.chrome_bin:
        # 指定文件的优先级永远最高。另装一个内核也不会被选中。
        return {"started": False, "reason": "已显式指定 ZW_CHROME_BIN"}
    from . import enginesrc

    if enginesrc._existing(Path(s.engine_dir)) is not None:
        return {"started": False, "reason": "已有 ungoogled 内核"}
    logger.info("没有 ungoogled 内核，后台开始下载安装（约 150–200MB）")
    return enginesrc.start_background(force=False)




def _source_of(p: Path, s: Settings) -> str:
    if s.chrome_bin and str(p) == str(Path(s.chrome_bin).expanduser()):
        return "ZW_CHROME_BIN"
    try:
        p.resolve().relative_to(Path(s.engine_dir).resolve())
        return "数据目录 engines/"
    except (ValueError, OSError):
        pass
    return "系统安装"


def _version_from_layout(bin_path: Path) -> str:
    """从安装布局里"看"版本号，不启动进程。

    Chromium 系发行包通常把版本放在路径里
    （`chrome-linux64`、`ungoogled-chromium-150.0.7871.186-1-x86_64`、
    `chromium-1208` 这类），能读到就用，读不到就算了。
    """
    text = str(bin_path)
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", text)
    if m:
        return m.group(1)
    m = re.search(r"chromium[_-]?(\d{3,4})", text, re.IGNORECASE)
    if m:
        return f"build {m.group(1)}"
    return ""



# ── 外部扩展能不能加载（Chrome 137+ 不行）────────────────
# 实测结论（2026-11-17，三种内核 × 有界面/无头 都试过）：
#   google-chrome 149 / ungoogled-chromium 150 / playwright chromium
#   命令行 `--load-extension=<dir>` **完全不生效** —— 期望的扩展 ID
#   从来没出现在 chrome-extension:// 目标里，内容脚本也从不执行。
#   加 `--disable-features=DisableLoadExtensionCommandLineSwitch` 也没用。
#   同时试过往 Default/Preferences 的 extensions.settings 注入
#   （location=4/state=1/manifest 齐全），也被 Secure Preferences 的 MAC 校验挡掉。
# 所以"创建浏览器时自动带上插件"这件事，靠命令行加载在当前内核上做不到。
EXT_LOAD_MIN_BROKEN_MAJOR = 137



def _major_of(ver: str) -> int:
    """从版本字符串里取主版本号。

    ## 为什么不能按分隔符切了再找第一个纯数字

    `engine_version()` 返回的可能是 **带厂商前缀** 的串：Linux 上跑
    `google-chrome --version` 得到的是 `Google Chrome 149.0.7827.53`。
    按 `[.-]` 切出来是 `["Google Chrome 149", "0", "7827", "53"]` ——
    第一个纯数字片段是 `"0"`（版本号里的第二段），于是主版本被认成 0，
    "≥137 不支持扩展"这条判断就永远不会触发（实测踩到：正式版 Chrome
    被报告成"可以加载扩展"）。

    所以先找形如 `x.y.z…` 的版本号整体，再取它的第一段。
    """
    m = re.search(r"(\d+)(?:\.\d+)+", ver or "")
    if m:
        return int(m.group(1))
    m = re.search(r"\b(\d+)\b", ver or "")
    return int(m.group(1)) if m else 0


def extensions_loadable(bin_path: Path, *, background: bool = False) -> tuple[bool | None, str]:
    """这个内核能不能通过命令行加载外部扩展。返回 (能?, 原因)。

    ## 为什么改成**实测**而不是看版本号

    最初我按"版本 ≥137 就不支持"来判断，结果判错了：

    | 内核 | 版本 | 实际 |
    |---|---|---|
    | /usr/bin/google-chrome（正式版） | 149.0.7827.53 | 不加载 |
    | ungoogled-chromium | 150.0.7871.186 | **正常加载** |

    版本都在 137 以上，结论却相反 —— 正式版被挡住了、ungoogled 照常工作。
    所以判据只能是"跑一次探针看看"（`services/extprobe.py`）：
    造一个只改 document.title 的临时扩展，无头启动内核，
    用本地 http 页面 + CDP 读标题，看到标记就算能加载。

    探针本身跑不起来时返回 **None（不知道）** —— 不能报成"不能加载"：
    那会让用户以为插件坏了，而实际只是没能测。
    """
    from . import extprobe

    try:
        if background:
            r = extprobe.peek(bin_path)
            if r is None:
                if bin_path.is_file() and extprobe.probe_async(bin_path):
                    return None, "检测中，请稍后刷新环境详情。"
                return None, "暂时无法确认扩展支持情况，请在「运维」中检查内核。"
        else:
            r = extprobe.probe(bin_path)
    except Exception as exc:  # noqa: BLE001
        if background:
            return None, "检测暂时不可用，请稍后在「运维」中检查内核。"
        return False, (f"判断扩展能否被加载时出错（{type(exc).__name__}: {exc}），"
                       "已按不加载处理")
    # **三态**：True=能 / False=不能 / None=探测没跑成（不知道）。
    #
    # 这里原来写的是 `if r.get("loadable"): ... return False, ...`，
    # 而 `None` 是 falsy → 探测失败被报成"确定不能加载"。
    # 云电脑真机就是：杀软拦了探针（WinError 5），界面显示「不能加载扩展」，
    # 用户以为插件坏了。正确语义是"不知道"。
    loadable = r.get("loadable")
    if loadable is None:
        return None, str(r.get("reason") or "探测没能完成，无法判断这个内核能否加载扩展")
    if loadable:
        return True, ""
    return False, str(r.get("reason") or "无法确认这个内核会不会加载扩展")


def windows_product_version(bin_path: Path) -> str:
    """读取 Windows 文件版本资源。安装验收必须读实际文件，不能从目录名猜。"""
    from . import proc

    try:
        # 路径作为数据单独传递，兼容带空格、单引号、方括号的用户名。
        out = proc.run_hidden(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "(Get-Item -LiteralPath $env:ZW_VERSION_FILE -ErrorAction Stop).VersionInfo.ProductVersion"],
            env={**os.environ, "ZW_VERSION_FILE": str(bin_path.absolute())},
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
        )
        version = (out.stdout or "").strip()
        if not getattr(out, "returncode", 0) and re.fullmatch(r"(?:Chromium )?\d+(?:\.\d+){2,3}", version):
            return version
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def engine_version(bin_path: Path) -> str:
    """取浏览器版本。

    ## Windows 上**绝不能**靠 `--version`

    Linux/macOS 的 Chrome 会把版本打到 stdout 然后退出；
    **Windows 的 chrome.exe 忽略 `--version`**：它照常启动浏览器（开窗口、
    常驻进程），stdout 一直是空的。于是那次带 `timeout=20` 的 run 一路
    等到超时 —— 实测在 Windows 上每次启动都因此**卡满 20 秒**，
    客户端"本机服务"看起来就是起不来。

    所以顺序是：
    1. 先从安装路径里读版本（不启动进程，零成本）；
    2. Windows 上只用 PowerShell 读文件版本信息（很快，不启动浏览器）；
    3. 其它平台才用 `--version`，且超时压到 5 秒。
    """
    from_layout = _version_from_layout(bin_path)
    if from_layout:
        return from_layout

    if sys.platform == "win32":
        return windows_product_version(bin_path) or "unknown"

    try:
        out = run_hidden(
            [str(bin_path), "--version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            stdin=subprocess.DEVNULL,
        )
        text = (out.stdout or out.stderr).strip().splitlines()
        return text[0][:80] if text else "unknown"
    except Exception:
        return "unknown"


def engine_capabilities(bin_path: Path | None, s: Settings) -> dict[str, Any]:
    """名称只作为发行版线索。扩展探针、单次页面体检都不能证明种子生效。"""
    family = ""
    if bin_path is not None:
        # 限定到文件名及其直接目录，用户目录里恰好含有 fingerprint 不能作为证据。
        for part in (bin_path.stem.lower(), bin_path.parent.name.lower()):
            if re.match(r"^fingerprint[-_]chromium(?:$|[-_.])", part):
                family = "fingerprint-chromium"
                break
            if re.match(r"^ungoogled(?:$|[-_.])", part):
                family = "ungoogled-chromium"
                break
    return {
        "engine_source": _source_of(bin_path, s) if bin_path is not None else "",
        "family_hint": family,
        "fingerprint_supported": None,
        "fingerprint_note": (
            "未找到可用内核，无法验证指纹参数。" if bin_path is None else
            "指纹参数未验证。扩展检测仅检查测试扩展能否运行，无法确认指纹种子是否生效。"
        ),
    }


# ── 端口池 ────────────────────────────────────────────────
class PortPool:
    """端口分配。同时做两层检查：内存里是否已分配、系统里是否被占。

    ## 为什么必须有锁（2026-11-22 用户实测）

    > 我同时启动好几个窗口的时候居然会报错，说我端口冲突

    `start_many()` 用线程池真并发（默认 3 路），若 `allocate()` 是"先查再占"
    两步且不加锁，两个线程会**同时**选中同一个空闲端口：

        T1: 21001 不在 _used，_port_free(21001)=True
        T2: 21001 不在 _used，_port_free(21001)=True      ← 两个都通过
        T1: _used[21001]=A，返回 21001
        T2: _used[21001]=B，返回 21001                    ← 撞了

    结果是一个浏览器抢到端口、另一个启动后 `wait_ready` 发现端口被"别的进程"
    占着，报 `PORT_MISMATCH 端口 21001 被别的进程占用`。

    加了锁之后"查 + 占"是原子的，同一端口不可能发给两个环境。
    """

    def __init__(self, start: int, end: int) -> None:
        self.start = start
        self.end = end
        self._used: dict[int, str] = {}
        self._lock = threading.Lock()

    def allocate(self, profile_id: str, exclude: set[int] | None = None) -> int:
        """分配一个端口。

        `exclude` 是"这一轮别再用"的端口集合（调用方刚撞过墙的那些）。

        ## 为什么需要它（2026-11-22 实测）

        "撞了端口 → release → 重新 allocate" 会**拿到同一个端口**：
        `allocate` 从 `start` 往上扫，刚释放的那个正好是最小的空闲端口。
        于是重试等于没重试，日志里看到 `两次用的是同一个端口：[31200, 31200]`。
        """
        bad = exclude or set()
        with self._lock:
            for port in range(self.start, self.end + 1):
                if port in self._used or port in bad:
                    continue
                if _port_free(port):
                    self._used[port] = profile_id
                    return port
        raise EngineError(
            "PORT_EXHAUSTED",
            f"端口池 {self.start}-{self.end} 已用尽，请停掉一些环境或扩大池子",
        )

    def release(self, port: int) -> None:
        with self._lock:
            self._used.pop(port, None)

    def reserve(self, port: int, profile_id: str) -> None:
        if port:
            with self._lock:
                self._used[port] = profile_id

    def used(self) -> dict[int, str]:
        with self._lock:
            return dict(self._used)


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
        sk.settimeout(0.25)
        return sk.connect_ex(("127.0.0.1", port)) != 0


# ── 启动 ──────────────────────────────────────────────────
def _window_label(name: str, profile_id: str = "") -> str:
    """把环境名整理成安全的窗口标识。

    ## 为什么要清洗

    `--window-name` 的值会原样进命令行与窗口标题，所以：
      · 换行/制表/控制字符会把命令行搞坏（Windows 上尤其）
      · 双引号会截断参数
      · 太长的话任务栏显示不下、也挤掉页面标题

    过长时保留前面的可读部分 + 短 id 尾巴（能区分同名环境的那种极端情况，
    虽然环境名本身是唯一的）。
    """
    raw = " ".join(str(name or "").split())          # 折叠所有空白/换行
    raw = raw.replace('"', "'").replace("\\", "/")
    raw = "".join(ch for ch in raw if ch.isprintable())
    if not raw:
        raw = str(profile_id or "")[:12]
    if not raw:
        return ""
    # 上限 24：任务栏放得下、也不会把页面标题挤没。
    # 截断后**总长必须仍 ≤24**（16 + 1 + 6 = 23），第一版写成 20+1+6=27 就超了。
    if len(raw) <= 24:
        return raw
    tail = str(profile_id or "")[:6]
    if tail:
        return raw[: 24 - len(tail) - 1] + "…" + tail
    return raw[:23] + "…"


def build_cmdline(
    chrome: Path,
    udd: Path,
    port: int,
    profile: dict[str, Any],
    extra_args: list[str] | None = None,
) -> list[str]:
    """拼启动参数。顺序与内容都是有意为之，改动前先读注释。"""
    args: list[str] = [
        str(chrome),
        f"--user-data-dir={udd}",
        f"--remote-debugging-port={port}",
        # 明确绑回环。不加的话某些平台会绑 0.0.0.0，等于把 CDP 直接暴露给全内网。
        "--remote-debugging-address=127.0.0.1",
    ]
    remote = bool(profile.get("cdp_enabled", 1))
    if not remote:
        args = [a for a in args if not a.startswith("--remote-debugging")]

    seed = int(profile.get("fp_seed") or 0)
    if seed:
        args.append(f"--fingerprint={seed}")
    platform = (profile.get("fp_platform") or "host").strip()
    if platform and platform != "host":
        args.append(f"--fingerprint-platform={platform}")
    if profile.get("fp_platform_version"):
        args.append(f"--fingerprint-platform-version={profile['fp_platform_version']}")
    if profile.get("fp_brand"):
        args.append(f"--fingerprint-brand={profile['fp_brand']}")
    if profile.get("fp_brand_version"):
        args.append(f"--fingerprint-brand-version={profile['fp_brand_version']}")
    if profile.get("fp_hardware"):
        args.append(f"--fingerprint-hardware-concurrency={int(profile['fp_hardware'])}")
    if profile.get("fp_disable_spoofing"):
        # 144+ 才有；老内核会忽略未知参数，不会炸
        args.append(f"--disable-spoofing={profile['fp_disable_spoofing']}")

    if profile.get("fp_lang"):
        args.append(f"--lang={profile['fp_lang']}")
    if profile.get("fp_accept_lang"):
        args.append(f"--accept-lang={profile['fp_accept_lang']}")
    elif profile.get("fp_lang"):
        # 不给 accept-lang 时 Chromium 会沿用系统语言，导致 navigator.languages 与 UA 不一致
        args.append(f"--accept-lang={profile['fp_lang']}")
    if profile.get("fp_timezone"):
        # fingerprint-chromium 认这个参数；原生 Chrome 会忽略它，
        # 所以真正的时区还要靠 TZ 环境变量 / CDP 兜底（见 manager.start）。
        args.append(f"--timezone={profile['fp_timezone']}")
    if profile.get("fp_ua"):
        args.append(f"--user-agent={profile['fp_ua']}")

    proxy = (profile.get("proxy") or "").strip()
    socks_dns_rules = None
    if proxy:
        # 上游地址里绝不能带凭据：Chromium 会把它当成主机名的一部分而连不上。
        # 带凭据的代理改走本机中继（见 services/proxyrelay.py 顶部：
        # Chrome 149 已忽略 --load-extension，扩展那条路会静默失效）。
        server = _proxy_server_for(profile, proxy)
        args.append(f"--proxy-server={server}")
        if _upstream_of(proxy).startswith(("socks5://", "socks://")):
            from urllib.parse import urlsplit

            # SOCKS5 handles destination names itself. Limit Chromium's
            # independent local DNS lookups to the proxy endpoint.
            proxy_host = urlsplit(server).hostname
            socks_dns_rules = "MAP * ~NOTFOUND"
            if proxy_host and re.fullmatch(r"[a-zA-Z0-9._:-]+", proxy_host):
                socks_dns_rules += f", EXCLUDE {proxy_host}"
        # 把"其实指向本机中继"这件事回填给调用方：界面上那条 warning 要说真话
        # （旧文案说"通过内置认证扩展生效"，而扩展在 137+ 根本没被加载）。
        if server.startswith("http://127.0.0.1:"):
            try:
                profile["_proxy_relay_port"] = int(server.rsplit(":", 1)[1])
            except (ValueError, IndexError):
                pass

    if profile.get("window_w") and profile.get("window_h"):
        args.append(f"--window-size={int(profile['window_w'])},{int(profile['window_h'])}")

    # 无桌面环境下自动降级为 headless，否则 Chromium 会直接报
    # "Missing X server or $DISPLAY" 然后退出（退出码 1）。
    # 注意：headless 的指纹与真人浏览器有差异，正式养号请在有桌面的机器（Windows）上跑。
    if profile.get("headless") or _needs_headless():
        args.append("--headless=new")
        # 无 GPU 的机器上 WebGL 默认是 null，加上这个至少能拿到软件渲染，便于功能自测
        args.append("--enable-unsafe-swiftshader")

    # 扩展：优先用 manager 解析好的绝对路径（含代理认证扩展）
    paths = profile.get("_resolved_extensions")
    if paths is None:
        paths = _paths_from(profile)
    paths = [p for p in paths if p and Path(p).exists()]
    if paths:
        args.append("--load-extension=" + ",".join(paths))

    urls = profile.get("start_urls") or []
    if isinstance(urls, str):
        try:
            urls = json.loads(urls)
        except json.JSONDecodeError:
            urls = []

    # ── 窗口标识：让用户能分清"哪个窗口是哪个环境" ──────────────────────
    #
    # ## 为什么（2026-11-22 用户反馈）
    #
    # > 启动窗口的时候，浏览器上有个标识，而且下面任务栏的时候也有名字作为标识，
    # > 不然我是真分不清哪个是哪个，我平时可能会开好几个
    #
    # 实测（云电脑 Windows，4 个环境同时开）窗口标题是：
    #
    #     5188  | 安装完成 | ScriptCat - Chromium
    #     22852 | 安装完成 | ScriptCat - Chromium      ← 三个一模一样
    #     23528 | 安装完成 | ScriptCat - Chromium
    #     19352 | docs.scriptcat.org - Chromium
    #
    # 三个窗口标题完全相同，任务栏/Alt-Tab 里根本分不清。
    #
    # ## 为什么用 `--window-name`
    #
    # 实测这个开关在 Windows 上**真的设置窗口标题**，而且**导航后不会被页面标题覆盖**：
    #     --window-name=测试标识ZZZ + about:blank  → 标题 "测试标识ZZZ"
    #     --window-name=环境C01-标识 + browserleaks → 标题仍是 "环境C01-标识"
    #
    # 对比其他做法：
    #   · `--app=` 会去掉标签栏和地址栏，指纹浏览器不能用
    #   · 改页面 title 一导航就被覆盖
    #   · `--user-data-dir` 的名字只在任务管理器可见，任务栏看不到
    #
    # 标题用于 Windows 显示标签时的按钮文字，也用于 Alt+Tab。
    settings = get_settings()
    if settings.window_name:
        label = _window_label(profile.get("name") or "", profile.get("id") or "")
        if label:
            args.append(f"--window-name={label}")

    # Chromium 的 Windows AppUserModelID 默认只用数据目录的末级名称。
    # 知纹每个环境的末级名称都是 udd，必须额外提供稳定、独立的后缀。
    # 使用目录路径的哈希，改环境名不会改变分组，不同数据根也各自独立。
    if IS_WIN and settings.taskbar_per_profile:
        identity = os.path.normcase(str(udd.resolve()))
        suffix = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        args.append(f"--register-chrome-browser-suffix=.Zhiwen{suffix}")

    args.extend(BASE_ARGS)
    args.extend(_software_gl_args(settings.software_gl))
    if not IS_WIN:
        args.extend(_POSIX_ONLY_ARGS)
    args.extend(extra_args or [])
    if socks_dns_rules:
        args.append(f"--host-resolver-rules={socks_dns_rules}")
    if not IS_WIN and _is_root():
        # 坑：Linux 上以 root 跑 Chromium **必须**加 --no-sandbox，否则直接退出。
        #
        # `ZW_ALLOW_ROOT` 的语义（修过一次，别改回去）：
        #   - **默认 true = 保持历史行为**（root 下加 --no-sandbox 照常跑）。
        #     容器/CI 里就是 root，把它默认设成 false 会让所有这些部署直接起不来。
        #   - 设成 **false 才是"拒绝以 root 运行"**，并给出明确错误 ——
        #     这是给"我不接受关沙箱"的部署用的显式选择。
        #
        # 为什么不是反过来：这个开关以前只在配置里有定义、**全项目没人读**
        # （设了等于没设）。第一次修的时候我把它默认设成 false，
        # 结果本机（uid=0）21 个测试全红 —— 修一个死开关不能顺手把现有部署搞坏。
        #
        # 注：**不要再在这里 `from ..config import get_settings`** ——
        # 函数体里出现这个导入语句会让 `get_settings` 在整个函数内变成局部名，
        # 于是函数前面（窗口标识那段）用它就 UnboundLocalError。
        # 模块顶部已经导入过了（第 36 行）。
        if not get_settings().allow_root:
            raise EngineError(
                "ENGINE_RUN_AS_ROOT",
                "当前以 root 身份运行，而 ZW_ALLOW_ROOT=false 表示拒绝这种运行方式"
                "（以 root 跑浏览器会强制 --no-sandbox，沙箱被关掉）。"
                "换成普通用户运行，或显式设 ZW_ALLOW_ROOT=true。",
            )
        args.append("--no-sandbox")
    if IS_WIN and profile.get("_extra_no_sandbox"):
        args.append("--no-sandbox")
    targets = [u for u in (urls or []) if u]
    headless = bool(profile.get("headless")) or _needs_headless()
    if headless and len(targets) > 1:
        # 坑：`--headless=new` **不接受命令行传多个网址**，会直接退出
        # （chrome_main.cc: "Multiple targets are not supported in headless mode"），
        # 表现是浏览器启动后立刻退出、错误码 13。
        # 而"恢复上次标签 + 追加检测页"天然是多网址，所以只传第一个，
        # 其余的由 manager.start 在浏览器就绪之后用 CDP 补开（见 open_tabs_sync）。
        args.append(targets[0])
    else:
        args.extend(targets or ["about:blank"])
    return args


def _software_gl_args(mode: str) -> list[str]:
    """无显卡机器上让 WebGL 可用的启动参数（`ZW_SOFTWARE_GL`）。

    为什么需要：没有可用 GPU 时，Chromium 157 不再自动回落到软件渲染，
    `canvas.getContext('webgl')` 直接返回 null。而**桌面版 Chrome 没有 WebGL**
    本身就是强自动化/虚拟化信号（真实用户极少遇到），所以这类机器必须显式开。

    三种取值实测结果（云电脑 Windows，Chrome 157）：

        ""（默认，关闭）  ctx=false
        warp              ANGLE (Microsoft, Microsoft Basic Render Driver ... D3D11)
        swiftshader       ANGLE (Google, Vulkan ... SwiftShader Device ...)

    默认选 `warp` 的理由是"像真的"：微软这个适配器就是**没有任何显卡驱动的
    Windows 原生渲染路径**，云电脑、远程桌面、虚拟机里本来就长这样；而
    字符串里带 SwiftShader 的版本一眼软件渲染，是自动化环境的典型特征。

    有独立显卡的机器**不要开**：强行指定会让真实 GPU 被替换成软件渲染，
    反而更可疑。
    """
    choice = (mode or "").strip().lower()
    if choice in ("", "off", "0", "false", "none"):
        return []
    if choice == "auto":
        choice = "warp" if IS_WIN else "swiftshader"
    if choice == "warp":
        return ["--use-angle=warp"]
    if choice == "swiftshader":
        return ["--use-gl=angle", "--use-angle=swiftshader"]
    logger.warning("ZW_SOFTWARE_GL 取值不认识：%s（可选 warp / swiftshader / auto），按关闭处理", mode)
    return []


def _proxy_server_for(profile: dict[str, Any], proxy: str) -> str:
    """算出真正要写进 `--proxy-server` 的地址。

    - **不带凭据的单跳**：直连上游。少一层转发就少一个故障点，没必要为了统一而绕。
    - **带凭据 + `ZW_PROXY_RELAY` 开着**（默认）：指向 `127.0.0.1:<中继端口>`，
      由中继补 `Proxy-Authorization` / 做 SOCKS5 用户名密码握手。
      为什么不能用扩展：Chrome 149 已经完全忽略 `--load-extension`，
      带认证的代理会静默失效（网页一直转圈，没有任何报错能告诉你原因）。
    - **链式（前置 → 落地）**：**一律**走本机中继，哪怕两跳都不需要认证。
      原因是 `--proxy-server` 只能表达**一层**代理，链式它根本没有语法；
      把落地地址直接交给 Chrome 的结果就是"永远连不上"（落地只能经前置访问）。
    - **中继起不来**：退回直连上游并记一条警告。宁可退化（至少能启动、能看到失败），
      也不要让整个启动直接失败。

    有副作用：必要时会在本进程内起一个监听线程（端口交给系统分配）。
    """
    if not get_settings().proxy_relay:
        return _upstream_of(proxy)  # 老行为：扩展负责认证
    spec = _proxy_spec_of(profile, proxy)
    if spec is None:
        return _upstream_of(proxy)
    if spec.hop is None and not spec.needs_auth:
        return _upstream_of(proxy)
    try:
        from . import proxyrelay

        port = proxyrelay.pool().ensure(spec)
    except Exception as exc:  # noqa: BLE001 —— 中继失败不该拦住浏览器启动
        logger.warning("本地代理中继启动失败，退回直连上游（带认证/链式上游会连不上）：%s", exc)
        return _upstream_of(proxy)
    return f"http://127.0.0.1:{port}"


def _proxy_spec_of(profile: dict[str, Any], proxy: str) -> Any:
    """拿到带凭据的 ProxySpec（链式时带 `hop`）。

    优先用 manager 在 `_prepare_launch` 里塞进来的 `_proxy_spec` ——
    经过 `_prepare_launch` 之后 `profile["proxy"]` 已经被脱敏成 `scheme://host:port`，
    凭据只剩在这个 spec 里。测试里直接传带凭据的字符串也能解析出来。

    **链式要补一次前置**：`manager.proxy_spec_for()` 是从 proxies 表的五列
    （scheme/host/port/username/password）重建代理的，那五列里没有 hop，
    所以从这里拿到的 spec 会把"库里的链式"降级成"直连落地"。补法见
    `proxylib.attach_hop`：按 proxy_id 回库读一次前置。
    """
    spec = profile.get("_proxy_spec")
    if spec is None:
        from .proxy import parse_proxy

        try:
            spec = parse_proxy(proxy)
        except Exception:  # noqa: BLE001 —— 解析不了就当"不需要认证"，走直连
            return None
    if spec is None:
        return None
    if spec.hop is None and profile.get("proxy_id"):
        try:
            from . import proxylib

            spec = proxylib.attach_hop(int(profile["proxy_id"]), spec)
        except Exception:  # noqa: BLE001 —— 读库失败就退回单跳，至少能启动
            logger.debug("补代理前置失败（按单跳处理）", exc_info=True)
    return spec


def _upstream_of(proxy: str) -> str:
    """把 `http://user:pass@h:p` 去掉凭据，只留 Chromium 认的 `http://h:p`。

    链式串（`前置 | 落地`）在这里取**最后一段**：这条函数是"退化路径"，
    而 Chromium 最多只能拿到一层，所以退化成直连落地 —— 通不通是另一回事，
    但至少不能把一个带 `|` 的怪串塞进命令行（Chrome 会把它当主机名）。
    """
    from urllib.parse import urlsplit, urlunsplit

    from .proxy import split_chain

    raw = proxy if "://" in proxy else f"http://{proxy}"
    parts_list = split_chain(raw)
    if len(parts_list) > 1:
        raw = parts_list[-1]
        if "://" not in raw:
            raw = f"http://{raw}"
    parts = urlsplit(raw)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parts.port:
        host = f"{host}:{parts.port}"
    scheme = parts.scheme or "http"
    if scheme == "socks5h":
        scheme = "socks5"
    return urlunsplit((scheme, host, "", "", ""))


def _paths_from(profile: dict[str, Any]) -> list[str]:
    exts = profile.get("extensions") or []
    if isinstance(exts, str):
        try:
            exts = json.loads(exts)
        except json.JSONDecodeError:
            exts = []
    return [e["path"] if isinstance(e, dict) else str(e) for e in exts if e]


def _needs_headless() -> bool:
    """Linux 上没有图形会话时返回 True。Windows/macOS 永远返回 False。"""
    if IS_WIN:
        return False
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return False
    return True


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def child_env(profile: dict[str, Any]) -> dict[str, str]:
    """子进程环境变量。

    时区这一步是必须的：尽管 fingerprint-chromium 认 `--timezone`，
    原生 Chrome 不认，而 `TZ` 是 Chromium 在 POSIX 上真正读取的系统级入口。
    """
    env = dict(os.environ)
    tz = (profile.get("fp_timezone") or "").strip()
    if tz and not IS_WIN:
        env["TZ"] = tz
    lang = (profile.get("fp_lang") or "").strip()
    if lang:
        env["LANG"] = lang.replace("-", "_") + ".UTF-8" if "." not in lang else lang
    return env


def spawn(cmdline: list[str], log_path: Path, env: dict[str, str] | None = None) -> subprocess.Popen[bytes]:
    """启动子进程。stdout/stderr 落到环境专属日志文件，方便排错。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(log_path, "ab", buffering=0)
    kwargs: dict[str, Any] = {
        "stdout": fh,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
        "env": env if env is not None else os.environ.copy(),
        "cwd": str(log_path.parent),
    }
    if IS_WIN:
        # 新建进程组，避免 Ctrl+C 把浏览器一起带走
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        kwargs["start_new_session"] = True
    # gui_child=True：浏览器自己是 GUI 程序、要显示自己的窗口，所以
    # 只让 proc 那层加 CREATE_NO_WINDOW（对 GUI 子系统程序系统会忽略它），
    # 不设 STARTUPINFO 的 SW_HIDE —— 否则 nCmdShow 被 Chrome 当成
    # "首个窗口别显示"，用户会以为浏览器没起来。这里的 creationflags
    # 与 CREATE_NO_WINDOW 由 proc 位或合并，进程组那一位不会被覆盖。
    try:
        proc = popen_hidden(cmdline, gui_child=True, **kwargs)
    finally:
        fh.close()
    return proc


def read_devtools_port(udd: Path) -> tuple[int, str] | None:
    """读 Chromium 写的 `DevToolsActivePort`：第一行端口，第二行 ws 路径。"""
    f = Path(udd) / "DevToolsActivePort"
    try:
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if len(lines) < 2:
        return None
    try:
        port = int(lines[0].strip())
    except ValueError:
        return None
    return port, lines[1].strip()


def port_owner_pid(port: int) -> int:
    """查出监听某端口的进程 pid。查不到返回 0。

    ## 为什么要这个

    `DevToolsActivePort` 文件在 **headless 模式下不会被写入**（实测 Chromium 150），
    所以不能靠它证明"端口是我的进程开的"。而如果只轮询 `/json/version` 就够的话，
    一旦分配到的端口上恰好有别人（上一次没退干净的 chrome、或别的程序）在响应，
    我们就会把**别人浏览器**的 ws 地址登记成自己的路由 —— 客户端连过去看到的是
    另一个环境的 cookie，这是会毁账号的事故。

    所以改用"谁在监听这个端口"来判定归属：
    - Linux：读 `ss -ltnp`（找不到就退回 /proc 扫描，不依赖 iproute2）
    - Windows：`netstat -ano`
    - macOS：`lsof -nP -iTCP:PORT -sTCP:LISTEN`
    """
    if port <= 0:
        return 0
    # 首选结构化结果，避免中文 Windows 的输出编码与进程名空格问题。
    if sys.platform != "darwin":
        try:
            for item in psutil.net_connections(kind="tcp4"):
                if (item.status == psutil.CONN_LISTEN and item.laddr.port == port
                        and item.laddr.ip in ("127.0.0.1", "0.0.0.0") and item.pid):
                    return item.pid
        except (OSError, psutil.Error):
            pass
    if IS_WIN:
        try:
            out = run_hidden(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8)
            for line in (out.stdout or "").splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[3].upper() == "LISTENING":
                    return int(parts[4])
        except Exception:
            return 0
        return 0

    # POSIX：优先 ss（最快、输出稳定）
    for cmd in (["ss", "-ltnp"], ["/usr/sbin/ss", "-ltnp"], ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"]):
        try:
            out = run_hidden(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8)
        except (OSError, subprocess.SubprocessError):
            continue
        text = out.stdout or ""
        if not text:
            continue
        for line in text.splitlines():
            if not re.search(rf":{port}(?:\s|$)", line):
                continue
            import re as _re

            m = _re.search(r"pid=(\d+)", line)
            if m:
                return int(m.group(1))
            # lsof 的格式：COMMAND  PID  USER ...
            parts = line.split()
            if parts and parts[0] != "COMMAND" and len(parts) > 1 and parts[1].isdigit():
                return int(parts[1])
    return 0


def browser_cmdline(pid: int) -> str:
    """取某个进程的完整命令行（拿不到就返回空串）。

    单独抽出来是因为"接管已运行浏览器"要用它做**精确**归属判断：
    `is_our_browser` 只判断"是不是我们的浏览器"（所有环境通用），
    而接管时必须确认"是不是**这一个环境**的"，否则会把 A 的端口记到 B 头上。
    """
    if pid <= 0:
        return ""
    try:
        args = psutil.Process(pid).cmdline()
        if args:
            return subprocess.list2cmdline(args)
    except (psutil.Error, OSError):
        pass
    if IS_WIN:
        try:
            ps = f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; (Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\").CommandLine"
            out = run_hidden(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            )
            return (out.stdout or "").strip()
        except Exception:
            return ""
    if sys.platform == "darwin":
        # 本机回归环境没有 /proc，用系统进程表核实端口归属。
        try:
            out = run_hidden(["ps", "-ww", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True, timeout=5)
            return (out.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return subprocess.list2cmdline(raw.decode("utf-8", "replace").split("\x00"))
    except (OSError, PermissionError):
        return ""


def _profile_path(udd: str | None, profiles_root: Path) -> bool:
    if not udd:
        return False
    try:
        path = Path(udd).resolve()
        return path.name == "udd" and path.parent.parent == Path(profiles_root).resolve()
    except (OSError, ValueError, RuntimeError):
        return False


def is_our_browser(pid: int, profiles_root: Path) -> bool:
    """只识别本应用管理的根浏览器，排除渲染子进程与相似目录名。"""
    cmd = browser_cmdline(pid) if pid > 0 else ""
    return not _is_child_process(cmd) and _profile_path(_extract_udd(cmd), profiles_root)


def browser_identity(pid: int, udd: Path) -> bool | None:
    """True 为本环境，False 为其他进程，None 表示没有足够信息。"""
    cmd = browser_cmdline(pid) if pid > 0 else ""
    if not cmd:
        return None
    value = _extract_udd(cmd)
    if not value or _is_child_process(cmd):
        return False
    try:
        return Path(value).resolve() == Path(udd).resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def owner_for(port: int, udd: Path, expected_pid: int | None = None) -> int:
    """检查正在监听的进程和当前环境的确切用户目录，失败时不返回候选进程。"""
    owner = port_owner_pid(port)
    if owner <= 0 or (expected_pid and owner != expected_pid):
        return 0
    return owner if browser_identity(owner, udd) is True else 0


def local_debug_url(url: str, port: int) -> bool:
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        return (parts.scheme == "ws" and parts.hostname == "127.0.0.1" and parts.port == port
                and parts.username is None and parts.path.startswith("/devtools/browser/"))
    except (ValueError, AttributeError):
        return False


def wait_ready(
    port: int,
    timeout: int = 45,
    proc: subprocess.Popen[bytes] | None = None,
    udd: Path | None = None,
) -> tuple[str, str]:
    """等 CDP 就绪，返回 (ws_url, http_url)。

    给了 `udd` 时会额外校验"监听这个端口的进程确实是我们的浏览器"，
    并在可能的情况下对齐 `DevToolsActivePort` 里的 ws 路径。
    """
    http_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + timeout
    last_err = ""
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            raise EngineError(
                "ENGINE_EXITED",
                f"浏览器启动后立即退出（退出码 {proc.returncode}）。请查看该环境的 browser.log 与 profile.log",
            )
        ready = False
        try:
            r = httpx.get(f"{http_url}/json/version", timeout=2.0, trust_env=False)
            ready = r.status_code == 200 and bool(r.json().get("webSocketDebuggerUrl"))
            ws = r.json().get("webSocketDebuggerUrl", "") if ready else ""
        except Exception as exc:  # 连接拒绝是常态，继续等
            last_err = str(exc)
            ws = ""

        if ready:
            # 端口通了，但要确认"通的是我们的进程"
            if udd is not None:
                if not local_debug_url(ws, port) or not owner_for(port, udd, proc.pid if proc else None):
                    raise EngineError("PORT_MISMATCH", f"无法确认端口 {port} 属于本环境，已停止连接。")
                got = read_devtools_port(udd)
                if got and (got[0] != port or (got[1] and not ws.endswith(got[1]))):
                    raise EngineError("PORT_MISMATCH", "浏览器登记的调试信息与当前端口不一致。")
            return ws, http_url
        time.sleep(0.3)
    raise EngineError("LAUNCH_TIMEOUT", f"等待 CDP 端口 {port} 就绪超时（{timeout}s）。最后一次错误：{last_err}")


# ── 停止 ──────────────────────────────────────────────────
def close_via_cdp(port: int, timeout: float = 4.0) -> bool:
    """优先用 CDP 的 Browser.close 优雅关闭；失败再走信号。"""
    try:
        r = httpx.get(f"http://127.0.0.1:{port}/json/version", timeout=2.0, trust_env=False)
        ws = r.json().get("webSocketDebuggerUrl")
        if not ws or not local_debug_url(ws, port):
            return False
        import asyncio

        import websockets

        async def _close() -> None:
            async with websockets.connect(ws, open_timeout=timeout, close_timeout=2) as sock:
                await sock.send(json.dumps({"id": 1, "method": "Browser.close"}))

        asyncio.run(_close())
        return True
    except Exception:
        return False


def terminate(pid: int, grace: int = 6) -> str:
    """先 SIGTERM / CTRL_BREAK，宽限期后强杀。返回实际使用的方式。"""
    if not pid:
        return "no-pid"
    if IS_WIN:
        try:
            os.kill(pid, signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
        except Exception:
            run_hidden(["taskkill", "/PID", str(pid), "/T"], capture_output=True)
        for _ in range(grace * 4):
            if not pid_alive(pid):
                return "sigbreak"
            time.sleep(0.25)
        run_hidden(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        return "taskkill"
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "already-dead"
    for _ in range(grace * 4):
        if not pid_alive(pid):
            return "sigterm"
        time.sleep(0.25)
    try:
        os.kill(pid, signal.SIGKILL)
        return "sigkill"
    except ProcessLookupError:
        return "already-dead"


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        return psutil.Process(pid).status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError):
        return True  # 暂时查不到状态不能当作已经退出


def probe(port: int) -> bool:
    try:
        return httpx.get(f"http://127.0.0.1:{port}/json/version", timeout=2.0, trust_env=False).status_code == 200
    except Exception:
        return False


TRIM_DIRS = [
    "Default/Cache",
    "Default/Code Cache",
    "Default/GPUCache",
    "Default/ShaderCache",
    "Default/GrShaderCache",
    "Default/DawnCache",
    "Default/DawnGraphiteCache",
    "Default/DawnWebGPUCache",
    "Default/Service Worker/CacheStorage",
    "Default/Service Worker/ScriptCache",
    "GrShaderCache",
    "ShaderCache",
    "Crashpad",
    "component_crx_cache",
    "extensions_crx_cache",
]


def trim(udd: Path) -> dict[str, Any]:
    """清理缓存（不碰 cookie / 扩展 / 书签 / localStorage）。"""
    removed = 0
    freed = 0
    for rel in TRIM_DIRS:
        target = Path(udd) / rel
        if not target.exists():
            continue
        size = sum(f.stat().st_size for f in target.rglob("*") if f.is_file()) if target.is_dir() else target.stat().st_size
        try:
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink()
            removed += 1
            freed += size
        except OSError:
            pass
    return {"removed_dirs": removed, "freed_bytes": freed}


def dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


# ── 孤儿浏览器清理 ────────────────────────────────────────
# 场景：core 被 kill -9 / 数据库被重置 / 手动删了环境目录，
# 但浏览器进程还在跑。它会一直占内存和一个调试端口，而且下次同名环境
# 起来时会撞 SingletonLock。启动时清一遍。
_UDD_RE = None


def _extract_udd(cmdline: str) -> str | None:
    r"""从命令行里取出 --user-data-dir 的值。没有则返回 None。

    不能用 `split()`：Windows 上路径常带空格（`C:\Program Files\...`），
    切完就散了。Chromium 在 Windows 上有三种可能的写法，都要认：

    ```
    --user-data-dir=C:\zd\udd              裸值
    --user-data-dir="C:\Program Files\zd\udd"     值被引号包着
    "--user-data-dir=C:\Program Files\zd\udd"     整个参数被引号包着（最长见）
    ```

    所以先试"整个参数被引号包着"这条，再退回按空白切。
    """
    global _UDD_RE
    if _UDD_RE is None:
        import re as _re

        _UDD_RE = (
            # 整个参数被引号包着：'--user-data-dir=...'
            _re.compile(r'"--user-data-dir=([^"]*)"'),
            # 只有值被引号包着：--user-data-dir="..."
            _re.compile(r'--user-data-dir="([^"]*)"'),
            # 裸值（到空白或引号为止）
            _re.compile(r"--user-data-dir=([^\s\"]+)"),
        )
    text = cmdline.replace("\x00", " ")
    for pattern in _UDD_RE:
        m = pattern.search(text)
        if m:
            value = m.group(1).strip()
            if value:
                return value
    return None


def _is_child_process(cmdline: str) -> bool:
    """Chromium 的子进程（zygote/gpu/renderer）也带 --user-data-dir，但它们不是根进程。"""
    return "--type=" in cmdline


def list_browser_processes(profiles_root: Path) -> list[dict[str, Any]]:
    """列出所有以我们的目录为 user-data-dir 的**根**浏览器进程。"""
    root = Path(profiles_root).resolve()
    found: list[dict[str, Any]] = []

    if IS_WIN:
        try:
            ps = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='chromium.exe'\" "
                "| Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
            )
            out = run_hidden(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            )
            data = json.loads(out.stdout or "[]")
            if isinstance(data, dict):
                data = [data]
            for item in data:
                cmd = item.get("CommandLine") or ""
                if _is_child_process(cmd):
                    continue
                udd = _extract_udd(cmd)
                if _profile_path(udd, root):
                    found.append({"pid": int(item["ProcessId"]), "udd": udd, "cmdline": cmd})
        except Exception:
            return []
        return found

    proc_root = Path("/proc")
    if not proc_root.exists():
        return []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except (OSError, PermissionError):
            continue
        if not raw:
            continue
        cmdline = subprocess.list2cmdline(raw.decode("utf-8", "replace").split("\x00"))
        if _is_child_process(cmdline):
            continue
        udd = _extract_udd(cmdline)
        if _profile_path(udd, root):
            found.append({"pid": int(entry.name), "udd": udd, "cmdline": cmdline})
    return found


def kill_browser_processes(procs: list[dict[str, Any]], grace: int = 3) -> list[int]:
    """按 pid 干掉（含子进程树）。返回实际处理过的 pid。"""
    handled: list[int] = []
    for p in procs:
        pid = int(p["pid"])
        try:
            if browser_identity(pid, Path(p["udd"])) is not True:
                continue
            terminate(pid, grace=grace)
            if not pid_alive(pid):
                handled.append(pid)
        except Exception:
            pass
    return handled
