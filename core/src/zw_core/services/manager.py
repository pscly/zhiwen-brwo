"""环境生命周期管理器：这是 core 的心脏。

一次 `start` 做的事情（顺序不能乱）：
1. 查租约（本机 + hub），有别人持有就 409
2. 检查并发上限
3. 从端口池取端口；**确保 UDD 里没有残留的 SingletonLock / DevToolsActivePort**
4. 拼命令行（指纹 / 代理 / 扩展 / 窗口）与子进程环境（时区、语言）
5. 拉起进程
6. 等 CDP 就绪，并用 `DevToolsActivePort` 证明端口归属（防串号）
7. 写回 pid/port/state，登记到网关
8. 返回网关地址（含短期令牌）

一次 `stop`：CDP 优雅关 → SIGTERM → SIGKILL → 释放端口 → 撤销网关路由 → 可选 trim。

## 0.2.0 修掉的真实缺陷

- `restart` 以前先 `stop` 再 `start`，中间靠 `_port_free` 猜端口是否释放；
  现在 `stop` 会等到进程真的消失，且 `start` 会清掉残留锁文件，不再撞 SingletonLock。
- 崩溃自动重启以前没有次数上限，一个坏内核能把 CPU 打满；现在有退避与上限。
- `stats()` 以前每次请求都全盘遍历所有 UDD 算体积，几百个环境时会卡住控制台；
  现在体积结果缓存 60 秒。
- 扩展字段以前只认绝对路径；现在认库里的 slug，并在启动前解析、校验缺失。
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import secrets
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ..config import get_settings
from ..db import get_db
from . import engines, proxy as proxysvc
from .hub import HubError
from .leases import LeaseBusy, LocalLease, ProfileLease, operation

logger = logging.getLogger("zw.lifecycle")

# 进程内的端口池（重启后从数据库里的 cdp_port 重建）
_POOL: engines.PortPool | None = None
_POOL_LOCK = threading.Lock()

# UDD 里的锁文件：进程异常退出后会留下，下次启动会撞 SingletonLock 直接退出
_STALE_LOCK_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort", "lockfile")

# 体积缓存：{profile_id: (ts, bytes)}
_SIZE_CACHE: dict[str, tuple[float, int]] = {}
_SIZE_TTL = 60.0


def pool() -> engines.PortPool:
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            s = get_settings()
            _POOL = engines.PortPool(s.port_pool_start, s.port_pool_end)
            # 用数据库里仍在 running 的环境占位，避免重启后撞端口
            for p in list_profiles(state="running"):
                if p.get("cdp_port"):
                    _POOL.reserve(int(p["cdp_port"]), p["id"])
        return _POOL


class ProfileError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ── 行 ↔ 字典 ─────────────────────────────────────────────
_JSON_FIELDS = ("tags", "start_urls", "extensions")
_BOOL_FIELDS = ("cdp_enabled", "headless", "ephemeral", "trim_on_stop", "sync_enabled")


def row_to_dict(row: Any, *, fill_proxy: bool = True) -> dict[str, Any]:
    """数据库行 → 对外的 dict。

    `fill_proxy=True` 时，如果环境绑的是**代理库**（`proxy_id`）而 `proxy` 字段为空，
    会补一个 `proxy` 展示值。

    ## 为什么必须补

    实测（2026-11-19）：环境绑定库里的 `socks5://66.80.12.66:20000` 之后，
    `GET /profiles` 返回 `proxy: ''`、`proxy_id: 1`。
    而控制台的「代理」列渲染的是 `p.proxy || '直连'` —— 于是**实际在用代理，
    界面显示「直连」**，与实际相反。用户会以为代理没绑上。

    补进来的是**打码后**的上游（`***@host:port`），不是带密码的原始串 ——
    响应里不能出现密码原文（硬约束第 7 条）。
    """
    d = dict(row)
    for f in _JSON_FIELDS:
        raw = d.get(f) or "[]"
        try:
            d[f] = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            d[f] = []
    for f in _BOOL_FIELDS:
        if f in d and d[f] is not None:
            d[f] = bool(d[f])
    if fill_proxy:
        # 绑的是**代理库**（`proxy_id`）时，`profiles.proxy` 是空的（`assign_to_profile`
        # 就是这么设计的：库是唯一真相，字段只留给"手填地址"那种）。展示必须走
        # `proxylib.describe_profile_proxy()`。
        #
        # 之前这个函数**写好了却没有任何地方调用** —— 于是控制台的「代理」列
        # 渲染 `p.proxy || '直连'`，把"在用代理"显示成"直连"，和事实相反。
        # 这里统一接线，details 放 `proxy_info`，`proxy` 补一个人能读的展示串。
        try:
            from . import proxylib as _pl

            info = _pl.describe_profile_proxy(d)
            if info.get("source") in ("library", "missing"):
                # **不动 `proxy` 字段**。它按设计只表示"手填地址"，
                # `assign_to_profile()` 之所以把它置空、只留 `proxy_id`，
                # 就是为了让"库"成为唯一真相（有两条既有测试盯着这点：
                # `test_assign_library_proxy_keeps_credentials_effective` 与
                # `test_proxy_spec_for_quotes_credentials` 都断言 `proxy == ""`）。
                #
                # 展示交给 `proxy_info`：界面读它来显示"这环境用哪个代理"。
                # 之前 `describe_profile_proxy()` **写好了却没人调用**，
                # 界面只能读空的 `proxy` → 显示成「直连」。
                d["proxy_info"] = info
        except Exception:  # noqa: BLE001 —— 展示值失败不能影响"读环境"
            pass
    return d


def profile_dir(profile_id: str) -> Path:
    return get_settings().profiles_dir / profile_id


def udd_path(profile_id: str) -> Path:
    return profile_dir(profile_id) / "udd"


# ── 查询 ──────────────────────────────────────────────────
def list_profiles(state: str | None = None, group: str | None = None, q: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM profiles WHERE 1=1"
    args: list[Any] = []
    if state:
        sql += " AND state=?"
        args.append(state)
    if group:
        sql += " AND group_name=?"
        args.append(group)
    if q:
        sql += " AND (name LIKE ? OR note LIKE ? OR tags LIKE ?)"
        args += [f"%{q}%", f"%{q}%", f"%{q}%"]
    sql += " ORDER BY created_at DESC"
    with get_db().conn() as c:
        return [row_to_dict(r) for r in c.execute(sql, args).fetchall()]


def get_profile(ref: str) -> dict[str, Any]:
    if not ref:
        raise ProfileError("PROFILE_NOT_FOUND", "没有指定环境（id 或名字）", status=404)
    with get_db().conn() as c:
        # 内部操作总是传 ID。另一个环境恰好用这个 ID 当名称时，不能选错行。
        row = c.execute("SELECT * FROM profiles WHERE id=?", (ref,)).fetchone()
        if row is None:
            row = c.execute("SELECT * FROM profiles WHERE name=?", (ref,)).fetchone()
    if row is None:
        raise ProfileError("PROFILE_NOT_FOUND", f"找不到环境：{ref}", status=404)
    out = row_to_dict(row)
    # 环境绑了扩展时，顺带给出"这些扩展在当前内核上**能不能真的被加载**"。
    #
    # 以前这个判断只在 `POST /packs/apply` 的响应里出现，而 `GET /profiles/{id}`
    # （用户点开环境时看的就是它）是 None —— 于是"插件到底加载没"只能在
    # 点过「应用扩展包」的那一刻看到，之后再看就没有了。
    # 实机验证过：官方 Chrome 157 判 False（忽略 --load-extension），
    # 用户需要能随时看到这个结论，而不是靠记忆。
    #
    # 用探针结果（`engines.extensions_loadable` 有缓存，未知内核才真跑一次），
    # **不启动浏览器**，所以给列表/详情加这个字段没有额外开销。
    if out.get("extensions"):
        try:
            # **`engine_path` 经常是空串**（环境没记具体内核，靠全局策略找），
            # 直接拿空路径去探测必然失败 → 报 None（不知道），用户看到
            # 「检测中/未检测」永远出不来结论。
            # 云电脑真机就是这样：profile.engine_path='' 而内核明明装着。
            # 空时回退到全局 `find_chrome()` —— `packs.py` 里早就是这么写的，
            # 这里漏了同一步。
            _bin = Path(str(out.get("engine_path") or ""))
            if not str(out.get("engine_path") or "").strip():
                _bin = engines.find_chrome(get_settings())
            ok, note = engines.extensions_loadable(_bin)
            # **`ok` 为 None 表示"探测没跑成"，必须原样传出，不能 `bool(None)→False`。**
            # 压成 False 会让界面把"不知道"显示成"不能加载"，用户据此以为插件坏了
            # （本次云电脑真机就是这个现象：WinError 5 → 显示不加载）。
            out["extensions_active"] = None if ok is None else bool(ok)
            out["extensions_note"] = note
        except Exception as exc:  # noqa: BLE001 —— 判断失败不能拖垮"看详情"
            out["extensions_active"] = None
            out["extensions_note"] = f"判断扩展能否被加载时出错：{type(exc).__name__}: {exc}"
    return out


def groups() -> list[dict[str, Any]]:
    """按分组聚合。

    坑：`GROUP BY name` 里的 `name` 会被 SQLite 解析成 **profiles.name 列**
    （每个环境都不同），而不是上面那个 `AS name` 别名 —— 结果每个分组计数都是 1。
    所以这里显式 group by 表达式本身，不靠别名。
    """
    with get_db().conn() as c:
        rows = c.execute(
            "SELECT COALESCE(NULLIF(group_name,''),'未分组') AS gname, COUNT(*) AS n, "
            "SUM(CASE WHEN state='running' THEN 1 ELSE 0 END) AS running "
            "FROM profiles GROUP BY COALESCE(NULLIF(group_name,''),'未分组') ORDER BY n DESC"
        ).fetchall()
    return [{"name": r["gname"], "count": r["n"], "running": r["running"] or 0} for r in rows]


def _update(profile_id: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = time.time()
    for key in _JSON_FIELDS:
        if key in fields and not isinstance(fields[key], str):
            fields[key] = json.dumps(fields[key], ensure_ascii=False)
    for key in _BOOL_FIELDS:
        if key in fields and isinstance(fields[key], bool):
            fields[key] = int(fields[key])
    cols = ", ".join(f"{k}=?" for k in fields)
    with get_db().conn() as c:
        c.execute(f"UPDATE profiles SET {cols} WHERE id=?", (*fields.values(), profile_id))


# ── 扩展解析 ──────────────────────────────────────────────
def resolve_extensions(profile: dict[str, Any]) -> tuple[list[str], list[str]]:
    """把环境里的扩展引用解析成绝对路径。返回 (路径列表, 警告列表)。

    兼容两种写法：
    - 库里 slug：`"ublock-origin"` → 查 extensions 表拿最新版本的 path
    - 老数据里的绝对路径：存在就用，不存在给警告
    """
    refs = profile.get("extensions") or []
    if isinstance(refs, str):
        try:
            refs = json.loads(refs)
        except json.JSONDecodeError:
            refs = []
    paths: list[str] = []
    warnings: list[str] = []
    with get_db().conn() as c:
        for ref in refs:
            if isinstance(ref, dict):
                ref = ref.get("slug") or ref.get("path") or ""
            ref = str(ref).strip()
            if not ref:
                continue
            row = c.execute(
                "SELECT path FROM extensions WHERE slug=? ORDER BY added_at DESC LIMIT 1", (ref,)
            ).fetchone()
            if row:
                paths.append(row["path"])
                continue
            if Path(ref).exists():
                paths.append(ref)
                continue
            warnings.append(f"扩展 {ref} 在库里找不到，已跳过")
    return paths, warnings


def proxy_spec_for(profile: dict[str, Any]) -> proxysvc.ProxySpec | None:
    """环境生效的代理：优先 `proxy` 字段，其次 `proxy_id` 指向的库条目。"""
    raw = (profile.get("proxy") or "").strip()
    if not raw and profile.get("proxy_id"):
        with get_db().conn() as c:
            row = c.execute("SELECT * FROM proxies WHERE id=?", (int(profile["proxy_id"]),)).fetchone()
        if row:
            # 凭据必须百分号编码：密码里出现 `/`、`#`、`@` 时直接拼串会被
            # urlsplit 当成路径/锚点/主机名的一部分，结果就是"代理静默连不上"。
            # 这是启动路径，出错时没有任何提示，所以宁可在源头转义。
            from urllib.parse import quote

            auth = ""
            if row["username"]:
                auth = f"{quote(str(row['username']), safe='')}:{quote(str(row['password']), safe='')}@"
            raw = f"{row['scheme']}://{auth}{row['host']}:{row['port']}"
    return proxysvc.parse_proxy(raw)


# ── 创建 / 修改 ───────────────────────────────────────────
def allocate_seed() -> int:
    """分配一个全局唯一的指纹种子。同一个种子 = 同一个指纹 = 账号可关联，所以必须唯一。"""
    with get_db().conn() as c:
        for _ in range(50):
            seed = secrets.randbelow(2**32 - 2) + 1
            if not c.execute("SELECT 1 FROM profiles WHERE fp_seed=?", (seed,)).fetchone():
                return seed
    raise ProfileError("SEED_ALLOC_FAILED", "连续 50 次都没找到空闲的指纹种子，环境数量可能太多了")


_WRITABLE = {
    "name", "group_name", "tags", "note", "fp_platform", "fp_platform_version", "fp_brand",
    "fp_brand_version", "fp_hardware", "fp_timezone", "fp_lang", "fp_accept_lang",
    "fp_disable_spoofing", "fp_ua", "proxy", "proxy_id", "start_urls", "window_w", "window_h",
    "extensions", "restart_policy", "headless", "ephemeral", "trim_on_stop", "sync_enabled",
    "cdp_enabled",
}

_RESTART_POLICIES = ("never", "on-failure", "always")

# 跨机/跨机搬家的环境设置字段：不含 name/note/state/pid 这些"本地身份"与运行时字段。
# 定义放这里，因为 manager 与 sync 都要用；重复定义两遍迟早会漂移。
PORTABLE_FIELDS = (
    "group_name", "tags", "fp_platform", "fp_platform_version", "fp_brand", "fp_brand_version",
    "fp_hardware", "fp_timezone", "fp_lang", "fp_accept_lang", "fp_disable_spoofing", "fp_ua",
    "proxy", "proxy_id", "start_urls", "window_w", "window_h", "extensions",
    "restart_policy", "headless", "trim_on_stop",
)


def _proxy_reference(row: Any) -> str:
    """使用代理库自身的去重规则。只放在加密快照内，不记录地址、账号或口令。"""
    from . import proxylib

    key = json.dumps(proxylib._row_key(row), separators=(",", ":")).encode()
    return hashlib.sha256(key).hexdigest()


def portable_fields(profile: dict[str, Any]) -> dict[str, Any]:
    """不同机器上的自增编号没有关联。库代理用加密清单中的匹配值关联。"""
    from . import proxylib

    fields = {f: profile[f] for f in PORTABLE_FIELDS if f in profile}
    if fields.get("proxy_id"):
        row = proxylib._load(fields["proxy_id"])
        if row is None:
            raise ProfileError("PROXY_NOT_FOUND", "绑定的代理已不存在，请先重新选择代理。", 404)
        fields["proxy_ref"] = _proxy_reference(row)
        fields.pop("proxy_id")
    return fields


def resolve_snapshot_settings(meta: dict[str, Any]) -> dict[str, Any]:
    """明确传空表示清除，仅缺少字段时保留原设置。不得把外机的数字 ID 当作本机 ID。"""
    fields = {k: meta[k] for k in PORTABLE_FIELDS if k in meta}
    ref = meta.get("proxy_ref")
    if ref:
        from . import proxylib

        proxylib._ensure_hop_column()
        with get_db().conn() as conn:
            row = next((r for r in conn.execute("SELECT * FROM proxies") if _proxy_reference(r) == ref), None)
        if row is None:
            raise ProfileError("PROXY_NOT_FOUND", "本机缺少快照绑定的代理，请先同步代理库再重试。", 404)
        fields.update(proxy="", proxy_id=int(row["id"]))
    elif fields.get("proxy_id"):
        raise ProfileError("PROXY_NOT_FOUND", "旧快照只有其他电脑上的代理编号。请从新版源客户端重新导出或推送。", 404)
    elif "proxy" in fields:
        fields.update(proxy=_clean_proxy_for_store(fields), proxy_id=None)
    for key in _JSON_FIELDS:
        if key in fields and not isinstance(fields[key], list):
            raise ProfileError("IMPORT_INVALID", "快照中的列表设置格式错误。")
    _validate(fields)
    return fields


def _profile_by_id(pid: str) -> dict[str, Any] | None:
    with get_db().conn() as conn:
        row = conn.execute("SELECT * FROM profiles WHERE id=?", (pid,)).fetchone()
    return row_to_dict(row, fill_proxy=False) if row else None


def _validate(payload: dict[str, Any]) -> None:
    """把明显错误的输入挡在入库前——它们不该等到启动时才炸。"""
    if "window_w" in payload or "window_h" in payload:
        w = int(payload.get("window_w") or 1280)
        h = int(payload.get("window_h") or 800)
        if not (320 <= w <= 8192 and 240 <= h <= 8192):
            raise ProfileError("INVALID_WINDOW", "窗口尺寸要在 320×240 到 8192×8192 之间")
    if payload.get("fp_platform") and payload["fp_platform"] not in ("host", "windows", "linux", "macos"):
        raise ProfileError("INVALID_PLATFORM", "fp_platform 只能是 host / windows / linux / macos")
    if payload.get("restart_policy") and payload["restart_policy"] not in _RESTART_POLICIES:
        raise ProfileError("INVALID_RESTART_POLICY", f"restart_policy 只能是 {'/'.join(_RESTART_POLICIES)}")
    if payload.get("proxy"):
        proxysvc.parse_proxy(str(payload["proxy"]))  # 非法就抛 PROXY_*
    if payload.get("fp_timezone"):
        tz = str(payload["fp_timezone"])
        if not _tz_valid(tz):
            raise ProfileError("INVALID_TIMEZONE", f"不认识的时区：{tz}（例如 Asia/Shanghai）")
    urls = payload.get("start_urls")
    if isinstance(urls, list):
        for u in urls:
            if not str(u).startswith(("http://", "https://", "about:", "file://", "chrome://")):
                raise ProfileError("INVALID_URL", f"起始网址只接受 http/https/about/file/chrome，收到 {u}")


# 时区数据库是否可用，探一次就够（Windows 上不装 tzdata 时 ZoneInfo 会全挂）
_TZ_AVAILABLE: bool | None = None
# 已知的常见时区：数据库不可用时不至于把所有输入都拒掉
_COMMON_TZ = {
    "UTC", "Asia/Shanghai", "Asia/Hong_Kong", "Asia/Taipei", "Asia/Tokyo",
    "Asia/Seoul", "Asia/Singapore", "Asia/Bangkok", "Asia/Kolkata", "Asia/Dubai",
    "Europe/London", "Europe/Paris", "Europe/Berlin", "Europe/Moscow",
    "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
    "America/Sao_Paulo", "Australia/Sydney", "Pacific/Auckland",
}


def _tz_available() -> bool:
    global _TZ_AVAILABLE
    if _TZ_AVAILABLE is None:
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo("Asia/Shanghai")
            _TZ_AVAILABLE = True
        except Exception:
            # 典型场景：Windows 上没装 tzdata。这时不该把所有时区输入都拒掉，
            # 而是退回"常见时区白名单"（见 _tz_valid）。
            _TZ_AVAILABLE = False
    return _TZ_AVAILABLE


def _tz_valid(tz: str) -> bool:
    """校验时区。

    两层：有 tzdata 就查真实数据库；没有（Windows 默认没装）就只认常见列表。
    后者宽松，但比"整个功能不可用"好——而且启动时 `--timezone` 参数
    仍然会由内核自己判断，填错了浏览器会忽略，不会导致环境起不来。
    """
    if not tz or not tz.strip():
        return True
    tz = tz.strip()
    if _tz_available():
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(tz)
            return True
        except Exception:
            return False
    return tz in _COMMON_TZ


#: 建环境时"默认扩展包没带上"的告警，按 profile_id 暂存。
#:
#: ## 为什么要这个（2026-11-20 对抗审查）
#:
#: 原来的写法是：`apply_default_packs` 整段 `except Exception: logger.warning(...)`。
#: 环境建成功了，但**返回体里没有任何字段**说明"包没带上"。用户建完环境、启动、
#: 发现插件不在，只能翻日志才知道。
#:
#: 同一个函数里 `apply_to_profile` 明明有 `warnings` 字段，这里却丢了 ——
#: 典型的"看起来成功实际没做"。现在补上，`get_profile` 会把它合并进 warnings。
_DEFAULT_PACK_WARNINGS: dict[str, list[str]] = {}


def create_profile(payload: dict[str, Any], profile_id: str | None = None) -> dict[str, Any]:
    """创建环境。`profile_id` 只在"从同步中心导入"时由外部指定（必须与远端一致）。"""
    s = get_settings()
    name = (payload.get("name") or "").strip()
    if not name:
        raise ProfileError("INVALID_NAME", "环境名不能为空")
    if len(name) > 64:
        raise ProfileError("INVALID_NAME", "环境名不要超过 64 个字符")
    _validate(payload)
    pid = profile_id or uuid.uuid4().hex[:20]
    now = time.time()
    seed = int(payload.get("fp_seed") or 0) or allocate_seed()

    engine_path = ""
    engine_version = ""
    try:
        chrome = engines.find_chrome(s)
        engine_path = str(chrome)
        engine_version = engines.engine_version(chrome)
    except engines.EngineError:
        pass  # 环境可以先建，启动时再要求引擎

    with get_db().conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM profiles WHERE id=?", (pid,)).fetchone():
            raise ProfileError("STATE_CONFLICT", "同编号环境已存在，请刷新后重试。", status=409)
        if c.execute("SELECT 1 FROM profiles WHERE name=? AND id<>?", (name, profile_id or "")).fetchone():
            if profile_id:
                # 同 id 原地导入保持原名；其它环境即使占了候选后缀，也不能被 REPLACE。
                base = name
                index = 1
                while True:
                    suffix = f"-{profile_id[:6]}" + (f"-{index}" if index > 1 else "")
                    name = base[:64 - len(suffix)] + suffix
                    if not c.execute("SELECT 1 FROM profiles WHERE name=? AND id<>?", (name, profile_id)).fetchone():
                        break
                    index += 1
            else:
                raise ProfileError("NAME_TAKEN", f"环境名已存在：{name}", status=409)
        c.execute(
            """INSERT INTO profiles (
                id,name,group_name,tags,note,engine_path,engine_version,
                fp_seed,fp_platform,fp_platform_version,fp_brand,fp_brand_version,fp_hardware,
                fp_timezone,fp_lang,fp_accept_lang,fp_disable_spoofing,fp_ua,
                proxy,proxy_id,start_urls,window_w,window_h,extensions,state,cdp_enabled,node_id,
                restart_policy,headless,ephemeral,trim_on_stop,sync_enabled,created_at,updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                pid, name, payload.get("group_name", ""), json.dumps(payload.get("tags") or [], ensure_ascii=False),
                payload.get("note", ""), engine_path, engine_version,
                seed, payload.get("fp_platform", "host"), payload.get("fp_platform_version", ""),
                payload.get("fp_brand", ""), payload.get("fp_brand_version", ""), payload.get("fp_hardware"),
                payload.get("fp_timezone", ""), payload.get("fp_lang", ""), payload.get("fp_accept_lang", ""),
                payload.get("fp_disable_spoofing", ""), payload.get("fp_ua", ""),
                _clean_proxy_for_store(payload),
                int(payload["proxy_id"]) if payload.get("proxy_id") else None,
                json.dumps(payload.get("start_urls") or [], ensure_ascii=False),
                int(payload.get("window_w") or 1280), int(payload.get("window_h") or 800),
                json.dumps(payload.get("extensions") or [], ensure_ascii=False),
                "stopped", 1 if payload.get("cdp_enabled", True) else 0, s.node_id,
                payload.get("restart_policy", "on-failure"),
                1 if payload.get("headless") else 0,
                1 if payload.get("ephemeral") else 0,
                1 if payload.get("trim_on_stop") else 0,
                1 if payload.get("sync_enabled", True) else 0,
                now, now,
            ),
        )
        try:
            udd_path(pid).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ProfileError("STATE_CONFLICT", "创建环境目录失败，请检查磁盘空间和文件夹权限。", 409) from exc
    get_db().audit("profile.create", pid, detail={"name": name, "seed": seed})
    logger.info("创建环境 name=%s id=%s seed=%s", name, pid, seed)

    # ── 建完环境的收尾钩子（本函数里**唯一**一处跨模块调用，别再加第二处）──
    # 为什么必须放在最末尾：这两件事都要 udd 已存在——packs 要往
    # `udd/Default/Local Extension Settings/` 写数据，launcher 只是读写数据库行。
    # 为什么要在建环境时就把检测页写进 start_urls（而不是等 start 时拼）：
    #   本函数是"新环境长什么样"的唯一入口，写在这里的 start_urls 会被
    #   engines.build_cmdline 原样当成初始标签；start() 里没有钩子（改动范围受限），
    #   所以"新建即带检测页"必须在这里落。
    #   要"每次启动都恢复+补检测页"的完整语义，调用方（api/cli/gui）在 start 时把
    #   `launcher.compose_start_urls(profile)` 当 urls 传进去即可，函数已备好。
    # 为什么只在 profile_id 为空时做：带 profile_id 说明这次是"从同步包/导出包导入"，
    #   那个环境自带它原本的扩展集合与标签，被本地默认值污染会让两台机器的环境
    #   悄悄不一致（而用户以为导入的就是原来的样子）。
    # 为什么整体吞异常：带包/带检测页是增值项，失败不该让"建环境"这个主流程失败。
    # `with_default_packs=false` 可以**明确不要**默认扩展包。
    #
    # 用户的要求是"以后创建浏览器时，可以默认就把这些插件的数据都带上
    # （**当然也可以选择关闭**）" —— 只做"默认带上"不够，必须能关。
    # 关闭的用途很具体：临时环境、要干净指纹对照的环境、出问题时排查
    # "是不是插件导致的"。
    #
    # 默认值 true：不带这个字段时行为不变（老调用方/老客户端照旧带上）。
    want_defaults = payload.get("with_default_packs")
    want_defaults = True if want_defaults is None else bool(want_defaults)

    # **用户显式点选的插件优先**（2026-11-20 用户反馈）。
    #
    # 以前这里只有"全带"或"全不带"两个选项，没法"只要 Bitwarden 和脚本猫"。
    # 用户的原话：「新建浏览器的时候，我希望是可以直接继承插件的」——
    # 他要的是**能选**，不是"要么全有要么全无"。
    #
    # 语义约定（三者互斥，优先级从高到低）：
    #   1. `pack_ids`：只带这几个包（显式选择）
    #   2. `with_default_packs=false`：一个都不带（干净环境）
    #   3. 都不给：带所有 is_default 的包（老行为，保持兼容）
    want_pack_ids = payload.get("pack_ids")
    if not profile_id:
        try:
            from . import packs as packsvc

            # **`pack_ids` 存在就以它为准，哪怕是空列表**（2026-11-20 审查指出）。
            #
            # 以前写 `if want_pack_ids:` —— 空列表是 falsy，于是"用户一个都不勾"
            # 会掉到 elif 分支带默认包。而界面文案明写「一个都不勾 = 干净环境」，
            # **行为和文案是相反的**：用户以为建了干净环境，实际被插件污染，
            # 而且没有任何提示。干净的对照环境因此永远做不出来。
            if want_pack_ids is not None:
                res = packsvc.apply_to_profile(pid, [str(x) for x in (want_pack_ids or [])])
            elif want_defaults:
                res = packsvc.apply_default_packs(pid)
            else:
                res = None
            # 把"哪些包被跳过了"直接挂到环境上，**建完就能看到**。
            # 以前只进 _DEFAULT_PACK_WARNINGS，而它要到 start() 才被读出来 ——
            # 用户建完环境看返回体是干净的，以为一切正常。
            for w in ((res or {}).get("warnings") or []):
                _DEFAULT_PACK_WARNINGS.setdefault(pid, []).append(str(w))
        except Exception as exc:  # noqa: BLE001 —— 环境已建好，失败不该让它回滚
            msg = f"扩展包没能带上：{type(exc).__name__}: {exc}（环境已创建，可稍后手动应用）"
            logger.warning("%s", msg)
            _DEFAULT_PACK_WARNINGS.setdefault(pid, []).append(msg)
        try:
            from . import launcher as launcher_svc

            # 别叫 seed：上面刚用过这个变量名指指纹种子，重名会让后来读代码的人误解
            seed_urls = [str(u) for u in (payload.get("start_urls") or []) if str(u).strip()]
            urls = launcher_svc.compose_start_urls({"start_urls": seed_urls})
            if urls:
                _update(pid, start_urls=urls)
                logger.info("环境 %s 的初始标签页：%s", name, urls)
        except Exception as exc:  # noqa: BLE001 —— 见上
            logger.warning("写入初始检测页失败（环境已创建）：%s", exc)

    prof = get_profile(pid)
    # **建完就把"包没带上"的告警带回去**（2026-11-20 审查两次点名）。
    #
    # 以前这些告警只进 `_DEFAULT_PACK_WARNINGS`，而它要到 `start()` 才被 pop 出来 ——
    # 用户建完环境看到的是干净的响应体，以为一切正常，直到第一次启动才发现
    # 插件根本没带上。现在响应里就有 `warnings` 字段。
    #
    # 这里用 pop 而不是 peek：同一条告警不该在启动时再重复报一次。
    pending = _DEFAULT_PACK_WARNINGS.pop(str(prof.get("id") or ""), [])
    if pending:
        prof = dict(prof)
        prof["warnings"] = list(pending)
    return prof


def _clean_proxy_for_store(payload: dict[str, Any]) -> str:
    """入库前把凭据从 `proxy` 字段里剥掉，只留上游地址。

    凭据单独存在 proxies 表（带 password 列）或由 proxy_id 引用；
    这样 `GET /profiles` 的响应里永远不会出现密码（0.1.0 会把整串带密码的
    代理地址原样返回给前端，是个真实的凭据泄漏）。
    """
    raw = (payload.get("proxy") or "").strip()
    if not raw:
        return ""
    spec = proxysvc.parse_proxy(raw)
    return spec.upstream if spec else ""


def _serialized(method):
    """别名和 ID 必须落在同一把锁上。先锁再重新读取环境，避免使用等待前的旧状态。"""
    @functools.wraps(method)
    def guarded(ref: str, *args, **kwargs):
        pid = get_profile(ref)["id"]
        with operation(pid):
            return method(pid, *args, **kwargs)
    return guarded


@_serialized
def update_profile(ref: str, payload: dict[str, Any]) -> dict[str, Any]:
    p = get_profile(ref)
    if "fp_seed" in payload:
        raise ProfileError(
            "SEED_IMMUTABLE",
            "指纹种子不可直接修改。改动它等于换一台设备，会让已有登录态全部失效。"
            "如果确定要换，请调用 POST /api/v1/profiles/{id}/fingerprint/reset。",
        )
    bad = set(payload) - _WRITABLE
    if bad:
        raise ProfileError("UNKNOWN_FIELDS", f"不认识的字段：{'、'.join(sorted(bad))}")
    if p["state"] in ("starting", "stopping"):
        raise ProfileError("STATE_CONFLICT", f"环境正在 {p['state']}，等它稳定后再改", status=409)
    if p["state"] == "running" and any(
        key in payload and bool(payload[key]) != p.get(key) for key in ("sync_enabled", "ephemeral")
    ):
        raise ProfileError("STATE_CONFLICT", "请先停止环境，再修改同步或临时模式", status=409)
    _validate(payload)

    clean = dict(payload)
    if "name" in clean:
        new_name = str(clean["name"]).strip()
        if not new_name:
            raise ProfileError("INVALID_NAME", "环境名不能为空")
        with get_db().conn() as c:
            row = c.execute("SELECT id FROM profiles WHERE name=? AND id<>?", (new_name, p["id"])).fetchone()
        if row:
            raise ProfileError("NAME_TAKEN", f"环境名已存在：{new_name}", status=409)
        clean["name"] = new_name

    if "proxy" in clean:
        # 换成"凭据已剥离"的上游地址；同时清掉 proxy_id，避免两个来源打架
        clean["proxy"] = _clean_proxy_for_store(clean)
        if "proxy_id" not in clean:
            clean["proxy_id"] = None
    if "proxy_id" in clean and clean["proxy_id"]:
        with get_db().conn() as c:
            row = c.execute("SELECT 1 FROM proxies WHERE id=?", (int(clean["proxy_id"]),)).fetchone()
        if not row:
            raise ProfileError("PROXY_NOT_FOUND", f"代理库里没有 id={clean['proxy_id']}", status=404)

    _update(p["id"], **clean)
    get_db().audit("profile.update", p["id"], detail={"fields": sorted(clean)})

    fresh = get_profile(p["id"])
    # 正在跑的环境改了关键启动参数，提示需要重启才生效（不擅自替用户重启）
    hot = {"proxy", "proxy_id", "extensions", "headless", "fp_platform", "fp_platform_version",
           "fp_brand", "fp_brand_version", "fp_hardware", "fp_timezone", "fp_lang",
           "fp_accept_lang", "fp_disable_spoofing", "fp_ua", "window_w", "window_h", "cdp_enabled"}
    needs_restart = sorted(set(clean) & hot) if fresh["state"] == "running" else []
    fresh["needs_restart"] = needs_restart
    if needs_restart:
        fresh["restart_hint"] = "这些字段要重启环境才生效：" + "、".join(needs_restart)
    return fresh


@_serialized
def reset_fingerprint(ref: str, confirm: str) -> dict[str, Any]:
    p = get_profile(ref)
    if confirm != p["name"]:
        raise ProfileError("CONFIRM_REQUIRED", f"这是危险操作：会换掉指纹并清空该环境的 cookie。请把 confirm 写成环境名「{p['name']}」")
    if p["state"] == "running":
        raise ProfileError("STATE_CONFLICT", "请先停止环境再重置指纹", status=409)
    new_seed = allocate_seed()
    _update(p["id"], fp_seed=new_seed, sync_state="dirty")
    udd = udd_path(p["id"])
    if udd.exists():
        shutil.rmtree(udd, ignore_errors=True)
    udd.mkdir(parents=True, exist_ok=True)
    get_db().audit("profile.fingerprint_reset", p["id"], detail={"old": p["fp_seed"], "new": new_seed})
    logger.warning("重置指纹 name=%s 旧种子=%s 新种子=%s", p["name"], p["fp_seed"], new_seed)
    return get_profile(p["id"])


@_serialized
def delete_profile(ref: str, purge: bool = False) -> dict[str, Any]:
    p = get_profile(ref)
    if p["state"] in ("running", "starting"):
        stop(p["id"], force=True)
    with get_db().conn() as c:
        c.execute("DELETE FROM profiles WHERE id=?", (p["id"],))
        c.execute("DELETE FROM cdp_tokens WHERE profile_id=?", (p["id"],))
    if purge:
        shutil.rmtree(profile_dir(p["id"]), ignore_errors=True)
    _SIZE_CACHE.pop(p["id"], None)
    get_db().audit("profile.delete", p["id"], detail={"name": p["name"], "purge": purge})
    logger.warning("删除环境 name=%s purge=%s", p["name"], purge)
    return {"deleted": True, "id": p["id"], "purged": purge}


# ── 启停 ──────────────────────────────────────────────────
def _clear_stale_locks(udd: Path) -> list[str]:
    """删掉上次异常退出留下的锁文件。返回删掉的名单（进日志用）。"""
    removed: list[str] = []
    for name in _STALE_LOCK_FILES:
        f = udd / name
        if f.exists() or f.is_symlink():
            try:
                f.unlink()
                removed.append(name)
            except OSError:
                pass
    return removed


def _prepare_launch(profile: dict[str, Any]) -> dict[str, Any]:
    """把数据库行加工成可以直接喂给 build_cmdline 的字典（解析扩展、注入代理扩展）。"""
    row = dict(profile)
    paths, warnings = resolve_extensions(row)
    if warnings:
        row["_extension_warnings"] = warnings
        logger.warning("环境 %s 的扩展有问题：%s", row.get("name"), warnings)
    spec = proxy_spec_for(row)
    if spec:
        row["proxy"] = spec.upstream
        # 凭据只活在这个 spec 里：upstream 是脱敏后的地址，而带认证的代理需要
        # 本机中继拿到用户名密码（见 engines._proxy_server_for）。
        row["_proxy_spec"] = spec
        if spec.needs_auth:
            # 老方案的扩展仍然准备着（ZW_PROXY_RELAY=false 时才真正依赖它）。
            # 默认路径改走本地中继，因为 Chrome 149 已忽略 --load-extension。
            ext = proxysvc.ensure_auth_extension(spec)
            paths = [str(ext)] + paths
            row["_proxy_auth"] = True
    row["_resolved_extensions"] = paths
    return row


def _adopt_if_running(p: dict[str, Any]) -> dict[str, Any] | None:
    """这个环境的浏览器其实还活着？那就**接管**，别再拉一个新的。

    ## 为什么（2026-11-22 云电脑实机）

    用户开着好几个环境，客户端/核心重启后，数据库里它们是 `failed`（或 `stopped`），
    但 chrome 进程仍在跑、仍占着 CDP 端口。于是再点「启动」会撞上：

        PORT_MISMATCH 端口 21002 被别的进程（pid=8992）占用，不是刚启动的浏览器

    实测三个环境全变成 failed，而它们的浏览器好端端跑着。
    用户看到的是"全是失败"，实际上什么都没坏 —— 只是 core 丢了账本。

    ## 判据（三重，宁可不接管也不能串号）

    1. 我们自己的 `udd/DevToolsActivePort` 写着端口 —— 这是**本环境**启动时写的
    2. 那个端口真的能用 CDP 应答
    3. 占着端口的进程，命令行里的 `--user-data-dir` **指向本环境的 udd**

    第 3 条是关键：只看"是我们的浏览器"不够（那是所有环境通用的），
    必须确认是**这一个**环境的，否则会把 A 的端口记到 B 头上。
    """
    from . import engines as engines_svc

    udd = udd_path(p["id"])

    # 端口来源按可靠性排序（2026-11-22 实测）：
    #   ① 数据库里记的 `cdp_port` —— 启动时写进去的，最稳
    #   ② `udd/DevToolsActivePort` —— **不可靠**：Chromium 正常退出时会删掉它，
    #      异常的场合也可能没有，实测这里拿到 None 导致接管判断整个落空
    candidates: list[int] = []
    try:
        booked = int(p.get("cdp_port") or 0)
        if booked > 0:
            candidates.append(booked)
    except (TypeError, ValueError):
        pass
    got = engines_svc.read_devtools_port(udd)
    if got and int(got[0] or 0) > 0:
        candidates.append(int(got[0]))
    # 去重保序
    for port in dict.fromkeys(candidates):
        owner = engines_svc.owner_for(port, udd)
        if not owner:
            continue
        try:
            import httpx

            r = httpx.get(f"http://127.0.0.1:{port}/json/version", timeout=2.0, trust_env=False)
            ws = str((r.json() or {}).get("webSocketDebuggerUrl") or "")
            if r.status_code != 200 or not engines_svc.local_debug_url(ws, port):
                continue
        except Exception:
            continue
        logger.info("接管已在运行的浏览器 环境=%s port=%s pid=%s", p.get("name"), port, owner)
        _update(p["id"], state="running", pid=owner, cdp_port=port)
        return {"port": port, "ws": ws, "adopted": True}
    return None


def _acquire_run(p: dict[str, Any]) -> ProfileLease:
    s = get_settings()
    remote = bool(s.hub_url and s.sync_enabled and p.get("sync_enabled") and not p.get("ephemeral"))
    try:
        return ProfileLease.acquire(profile_dir(p["id"]), "run", remote=remote)
    except LeaseBusy as exc:
        raise ProfileError("PROFILE_BUSY", f"{p['name']} 正被本机其他进程持有，{exc}", 409) from exc
    except HubError as exc:
        raise ProfileError(exc.code, f"未取得跨机运行租约：{exc.message}", exc.status or 502) from exc


def _release_run(pid: str) -> None:
    guard = ProfileLease.current(profile_dir(pid))
    if guard:
        guard.release("run")


@_serialized
def start(ref: str, urls: list[str] | None = None, wait: bool = True) -> dict[str, Any]:
    p = get_profile(ref)
    guard = _acquire_run(p)
    try:
        return _start_locked(p, urls, guard)
    except BaseException:
        # 端口池耗尽、目录不可写、参数构造失败等都必须释放。若浏览器已启动，
        # 后续返回信息构建失败也不可提前放开跨机租约。
        if get_profile(ref)["state"] != "running":
            guard.release("run")
        raise


def _start_locked(p: dict[str, Any], urls: list[str] | None, guard: ProfileLease) -> dict[str, Any]:
    ref = p["id"]
    s = get_settings()
    if p["state"] in ("running", "starting"):
        return {"profile": p, "already_running": True, "cdp": cdp_info(p)}

    # 状态是 stopped/failed，但浏览器可能还活着（核心重启过、上次启动中途失败）。
    # 先试接管，成功了就别再拉第二个。
    adopted = _adopt_if_running(p)
    if adopted:
        from .. import gateway

        p = get_profile(ref)
        pool().reserve(adopted["port"], ref)
        gateway.ROUTER.register(ref, adopted["port"], p["name"], process_id=p["pid"])
        return {
            "profile": p,
            "already_running": True,
            "adopted": True,
            "cdp": cdp_info(p),
            "notice": "这个环境的浏览器本来就在运行，已重新接管（没有重复启动）",
        }

    running = len(list_profiles(state="running"))
    if running >= s.max_running:
        raise ProfileError("MAX_RUNNING", f"已达到并发上限 {s.max_running}（ZW_MAX_RUNNING），先停掉一些环境", status=409)

    # 人主动启动 = "我处理过了，再试一次"，把崩溃退避计数清零。
    # 不清的话，崩溃 3 次后的环境即使你修好了问题，也永远不会再被自动重启。
    # 注意：健康巡检内部的自动重启走的是 restart_count+1 的那条路径，不会被这里重置。
    if int(p.get("restart_count") or 0):
        _update(p["id"], restart_count=0)
        p = get_profile(p["id"])

    # **先校验代理，再找内核**。
    #
    # 顺序有讲究：代理串写错（`socks5://66.80.12 0.66:20000` 中间多空格）是
    # 用户当场能改的参数问题，而"这台机器还没下好内核"是环境问题。
    # 以前内核检查在前，于是 policy=ungoogled 之后，坏代理会被
    # 「没有找到 ungoogled 内核」盖掉 —— 用户去查内核，其实改代理就好。
    # （CI 上 `test_bad_proxy_blocks_start_with_readable_error` 抓到的就是这个。）
    try:
        pre_row = _prepare_launch(p)
    except proxysvc.ProxyError as exc:
        raise ProfileError(exc.code, exc.message, status=422) from exc

    try:
        chrome = engines.find_chrome(s)
    except engines.EngineError as exc:
        raise ProfileError(exc.code, exc.message, status=422) from exc

    udd = udd_path(p["id"])
    udd.mkdir(parents=True, exist_ok=True)
    locks = _clear_stale_locks(udd)
    if locks:
        logger.info("清理 %s 的残留锁文件：%s", p["name"], locks)

    # 上面已经校验过一遍代理（为了报错顺序），这里复用结果，避免重复解析。
    row = pre_row
    if urls:
        row["start_urls"] = urls

    # ── 端口：被占就换一个，别把"端口冲突"当失败甩给用户 ─────────────────
    #
    # ## 为什么（2026-11-22 用户反馈）
    #
    # > 我同时启动好几个窗口的时候居然会报错，说我端口冲突什么的
    # > 端口这个如果被占用就换个端口就行，反正到时候服务端可以知道就行
    #
    # 两件事一起做：
    #   · `PortPool.allocate` 加锁（已改）—— 消除并发选到同一端口的竞态
    #   · 这里再加一层**重试**：即使分配到的端口在别处被抢（系统保留段、
    #     用户自己的程序、上一轮还没退干净的 chrome），也自动换下一个再试，
    #     而不是让用户看到 PORT_MISMATCH。
    #
    # 对外接口不用变：`/profiles/{ref}` 和 `/start` 返回的 `cdp` 里带的就是
    # **最终真正连得上**的那个端口，服务端/AI 照着连即可。
    max_tries = 4
    tried_ports: set[int] = set()
    port = 0
    proc = None
    ws_url = ""
    http_url = ""
    last_exc: Exception | None = None
    for attempt in range(1, max_tries + 1):
        port = pool().allocate(p["id"], exclude=tried_ports)
        try:
            cmdline = engines.build_cmdline(chrome, udd, port, row, extra_args=s.chrome_extra_args)
            _update(p["id"], state="starting", cdp_port=port, last_error="")
        except BaseException:
            pool().release(port)
            raise
        logger.info("启动环境 name=%s port=%s（第 %d 次尝试）", p["name"], port, attempt)
        try:
            proc = engines.spawn(cmdline, profile_dir(p["id"]) / "browser.log",
                                 env=engines.child_env(p))
        except OSError as exc:
            pool().release(port)
            _update(p["id"], state="failed", last_error=str(exc))
            raise ProfileError("SPAWN_FAILED", f"拉起浏览器失败：{exc}", status=500) from exc

        try:
            _update(p["id"], pid=proc.pid)
            ws_url, http_url = engines.wait_ready(port, timeout=s.launch_timeout, proc=proc, udd=udd)
            guard.check()
            last_exc = None
            break
        except engines.EngineError as exc:
            last_exc = exc
            engines.terminate(proc.pid, grace=2)
            pool().release(port)
            tried_ports.add(port)      # 这一轮别再用它，否则重试会拿到同一个
            # 只有"端口相关"的错才值得换端口重试；其它（内核崩、权限）重试也没用
            if exc.code not in ("PORT_MISMATCH", "PORT_EXHAUSTED") or attempt >= max_tries:
                _update(p["id"], state="failed", pid=None, cdp_port=None, last_error=exc.message)
                get_db().audit("profile.start", p["id"], result="fail", error=exc.message)
                raise ProfileError(exc.code, exc.message, status=500) from exc
            logger.warning("端口 %s 不可用（%s），换一个端口重试（第 %d/%d 次）",
                           port, exc.code, attempt, max_tries)
        except BaseException as exc:
            engines.terminate(proc.pid, grace=2)
            pool().release(port)
            _update(ref, state="failed", pid=None, cdp_port=None, last_error="启动未完成，已停止浏览器")
            if isinstance(exc, HubError):
                raise ProfileError(exc.code, f"启动期间无法确认跨机租约：{exc.message}", exc.status or 502) from exc
            raise

    if last_exc is not None:
        # 已经把 `tried_ports` 里的端口都换过一遍还是不行 —— 告诉用户这一点，
        # 否则他会以为程序"连换个端口都不会"。
        msg = last_exc.message
        if tried_ports:
            msg += (f"（已自动换过 {len(tried_ports)} 个端口："
                    f"{'、'.join(str(x) for x in sorted(tried_ports))}，都不行）")
        _update(p["id"], state="failed", pid=None, cdp_port=None, last_error=msg)
        raise ProfileError(last_exc.code, msg, status=500) from last_exc

    from .. import gateway

    gateway.ROUTER.register(p["id"], port, p["name"], process_id=proc.pid)
    _update(p["id"], state="running", last_start_at=time.time(), last_active_at=time.time(), last_error="")

    # 无头模式：命令行只能带一个网址，剩下的（恢复的标签页 + 检测页）
    # 在这里用 CDP 补开。失败只记日志，不影响"已经启动成功"这个事实。
    try:
        headless = bool(row.get("headless")) or engines._needs_headless()
        wanted = [u for u in (urls or []) if u]
        if headless and len(wanted) > 1:
            from . import cookies as ck

            res = ck.open_tabs_sync(ws_url, wanted[1:])
            if res.get("failed"):
                logger.warning("补开标签页部分失败：%s", res["failed"][:2])
            logger.info("无头模式补开 %d 个标签页", len(res.get("opened") or []))
    except Exception as exc:  # noqa: BLE001
        logger.warning("补开标签页失败（不影响使用）：%s", exc)
    get_db().audit("profile.start", p["id"], detail={"port": port, "pid": proc.pid})
    logger.info("环境已就绪 name=%s pid=%s", p["name"], proc.pid)

    fresh = get_profile(p["id"])
    out: dict[str, Any] = {
        "profile": fresh,
        "already_running": False,
        "cdp": cdp_info(fresh),
        "local": {"pid": proc.pid, "port": port, "ws_url": ws_url, "http_url": http_url},
        "cmdline": proc.args if hasattr(proc, "args") else cmdline,
    }
    if row.get("_extension_warnings"):
        out["warnings"] = row["_extension_warnings"]
    # 建环境时"默认包没带上"的告警（见 _DEFAULT_PACK_WARNINGS 的注释）
    pending = _DEFAULT_PACK_WARNINGS.pop(str(row.get("id") or ""), [])
    if pending:
        out.setdefault("warnings", []).extend(pending)
    if row.get("_proxy_relay_port"):
        # 这条文案必须是"实际发生了什么"，不能沿用旧说法。
        # 旧文案说"通过内置认证扩展生效" —— Chrome 137+ 已忽略 --load-extension
        # （149/150/157 三种内核实测），那个扩展根本没被加载；
        # 真正替浏览器补凭据的是**本机中继**。说错会让人误以为出问题时要去看扩展。
        out.setdefault("warnings", []).append(
            f"该环境的代理带用户名密码：浏览器连的是本机中继 127.0.0.1:{row['_proxy_relay_port']}，"
            "由中继代填凭据后转发到真实代理（不是命令行参数，也不依赖浏览器扩展）"
        )
    return out


@_serialized
def stop(ref: str, force: bool = False) -> dict[str, Any]:
    p = get_profile(ref)
    if p["state"] not in ("running", "starting", "crashed", "failed", "stopping"):
        _release_run(p["id"])
        # 本来就没在跑：没有标签可抓，但也要**说明**这一点，
        # 而不是让调用方从"没有 remembered 字段"去猜。
        return {"profile": p, "already_stopped": True,
                "remembered": {"saved": 0, "reason": "环境没在运行，没有标签页可记"}}

    # ── 记住当前标签页（本函数里唯一一处跨模块调用，别再加第二处）────────
    # 必须在**关浏览器之前**抓：关掉之后 CDP 就没了，页面列表也就读不到了。
    # 为什么不用 Chromium 的 Default/Sessions/*.bin：那是二进制私有格式，
    # 解析它等于赌内核内部存储（详见 launcher.py 顶部注释）；走 CDP 拿到的是同一份
    # 事实，而且是运行时真值。抓到的列表写进 profiles.start_urls，
    # 下次启动由 build_cmdline 原样作为初始标签。
    # 记住标签页的结果要**带出去**，不能只记一条 warning。
    # `remember_open_tabs()` 有几种"没记"的分支（没调试端口、CDP 不可达、
    # 当前只有 about:blank…），它们都返回 reason 而不是抛异常；如果这里把
    # 返回值丢掉，用户只会看到"下次启动标签没恢复"，却查不到为什么 ——
    # 和之前 `CDP.close()` 那个静默失败是同一类问题。
    from .. import gateway
    from . import launcher as launcher_svc

    port = int(p.get("cdp_port") or 0)
    pid = int(p.get("pid") or 0)
    udd = udd_path(p["id"])
    owner = engines.owner_for(port, udd) if port else 0
    if owner:
        pid = owner
    identity = engines.browser_identity(pid, udd) if pid else False
    if identity is None and engines.pid_alive(pid):
        raise ProfileError("STATE_CONFLICT", "暂时无法确认浏览器进程归属，已保留运行记录与租约。", 409)
    remembered: dict[str, Any] = {}
    if owner and identity:
        try:
            remembered = launcher_svc.remember_open_tabs(p) or {}
        except Exception as exc:
            remembered = {"saved": 0, "reason": "未能读取当前的标签页"}
            logger.warning("记住标签页失败（%s）", type(exc).__name__)
    method = "none"
    previous_state = p["state"]
    _update(p["id"], state="stopping")
    try:
        if owner and not force and engines.owner_for(port, udd, pid) and engines.close_via_cdp(port):
            method = "cdp-browser.close"
            for _ in range(40):
                if not engines.pid_alive(pid):
                    break
                time.sleep(0.2)
        if identity and engines.pid_alive(pid):
            if engines.browser_identity(pid, udd) is True:
                how = engines.terminate(pid, grace=get_settings().stop_grace)
                method = f"{method}+{how}" if method != "none" else how
                for _ in range(15):
                    if not engines.pid_alive(pid):
                        break
                    time.sleep(0.1)
            if engines.pid_alive(pid) and engines.browser_identity(pid, udd) is not False:
                raise ProfileError("STATE_CONFLICT", "浏览器尚未退出，已保留租约。请保存工作并关闭窗口后重试。", 409)
    except BaseException:
        _update(p["id"], state=previous_state, last_error="浏览器尚未确认退出，请重试。")
        raise
    if port:
        pool().release(port)
    gateway.ROUTER.unregister(p["id"])
    freed = None
    if identity and p.get("trim_on_stop"):
        freed = engines.trim(udd_path(p["id"]))

    # cdp_port 必须清掉：它是"这一次运行"的临时事实，留着会让控制台/CLI 显示一个
    # 属于别人的端口（端口很快会被下一个环境拿走），排错时极易被误导。
    _update(p["id"], state="stopped", pid=None, cdp_port=None, last_stop_at=time.time(), restart_count=0, last_error="")
    # 释放该环境独占的本地代理中继端口：不清理的话，每开关一次环境就多留一个
    # 监听端口，一天下来能积出几十个（端口是运行期资源，环境停了就该还回去）。
    try:
        from . import proxyrelay

        keep = {s.key for p2 in list_profiles(state="running") if (s := proxy_spec_for(p2))}
        proxyrelay.pool().cleanup(keep)
    except Exception as exc:  # noqa: BLE001 —— 清理失败不该让"停止"失败
        logger.warning("清理本地代理中继失败（不影响停止）：%s", exc)
    # pull 持有 sync 时会先停再启动，不能把外层同步租约也释放掉。
    _release_run(p["id"])
    if p.get("ephemeral"):
        # 临时环境：stop 即销毁数据（这是"用完就扔"环境的定义）
        shutil.rmtree(udd_path(p["id"]), ignore_errors=True)
        udd_path(p["id"]).mkdir(parents=True, exist_ok=True)
        logger.info("临时环境 %s 已清空数据目录", p["name"])
    get_db().audit("profile.stop", p["id"], detail={"method": method, "freed": freed})
    logger.info("停止环境 name=%s 方式=%s", p["name"], method)
    return {"profile": get_profile(p["id"]), "method": method, "trim": freed,
            # saved/reason：这次有没有记住标签、没记住是为什么。
            # 排错时不用去翻日志（打包后日志文件不一定在手边）。
            "remembered": remembered}


@_serialized
def restart(ref: str, urls: list[str] | None = None) -> dict[str, Any]:
    p = get_profile(ref)
    old_port = p.get("cdp_port") or 0
    old_pid = p.get("pid") or 0
    stop(p["id"])
    # 等到"进程真的没了 + 端口真的空了"，否则新进程会撞 SingletonLock 或占到脏端口
    deadline = time.time() + 20
    while time.time() < deadline:
        if old_pid and engines.pid_alive(int(old_pid)):
            time.sleep(0.2)
            continue
        if old_port and not engines._port_free(int(old_port)):
            time.sleep(0.2)
            continue
        break
    return start(p["id"], urls=urls)


def start_many(refs: list[str], concurrency: int = 3) -> dict[str, Any]:
    """批量启动。真并发（线程池），但每个环境仍受租约与并发上限约束。"""
    import concurrent.futures

    def one(rid: str) -> dict[str, Any]:
        try:
            start(rid)
            return {"ref": rid, "ok": True}
        except Exception as exc:  # 单个失败不影响其它
            return {"ref": rid, "ok": False, "error": getattr(exc, "message", str(exc))}

    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(concurrency, 8))) as poolx:
        for r in poolx.map(one, refs):
            results.append(r)
    return {"total": len(results), "ok": sum(1 for r in results if r["ok"]), "results": results}


# ── CDP 令牌与地址 ────────────────────────────────────────
def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# 每个环境最多同时保留多少个有效令牌。
# 令牌是"一次连接凭证"，正常情况下客户端拿到就用；封顶是为了防止
# 某个 UI 反复点"取 CDP"把表撑大。
MAX_LIVE_TOKENS_PER_PROFILE = 20


def issue_cdp_token(profile_id: str, ttl: int | None = None, issued_to: str = "") -> str:
    s = get_settings()
    ttl = min(max(ttl or s.cdp_token_ttl, 60), 7200)
    raw = "zwc_" + secrets.token_urlsafe(32)
    now = time.time()
    with get_db().conn() as c:
        # 先清掉这个环境的过期令牌
        c.execute("DELETE FROM cdp_tokens WHERE profile_id=? AND expires_at < ?", (profile_id, now))
        # 再按数量封顶：这次插入之后总数不能超过 MAX，所以先裁到 MAX-1
        keep = max(0, MAX_LIVE_TOKENS_PER_PROFILE - 1)
        live = c.execute(
            "SELECT token_hash FROM cdp_tokens WHERE profile_id=? ORDER BY issued_at DESC", (profile_id,)
        ).fetchall()
        for row in live[keep:]:
            c.execute("DELETE FROM cdp_tokens WHERE token_hash=?", (row["token_hash"],))
        c.execute(
            "INSERT INTO cdp_tokens(token_hash,profile_id,issued_to,issued_at,expires_at) VALUES(?,?,?,?,?)",
            (_token_hash(raw), profile_id, issued_to, now, now + ttl),
        )
    return raw


def purge_expired_tokens() -> int:
    """清理全库过期令牌。由健康巡检周期调用，返回删除行数。

    先 COUNT 再 DELETE：SQLite 的 `cursor.rowcount` 对 DELETE 并不总是准
    （驱动/平台的 sqlite3 版本差异会导致返回 0，CI 在 Windows 上就是这样），
    而调用方需要这个数字来打日志，所以显式数一遍。
    """
    now = time.time()
    with get_db().conn() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM cdp_tokens WHERE expires_at < ?", (now,)).fetchone()["n"]
        if n:
            c.execute("DELETE FROM cdp_tokens WHERE expires_at < ?", (now,))
        return int(n or 0)


def token_stats() -> dict[str, Any]:
    now = time.time()
    with get_db().conn() as c:
        total = c.execute("SELECT COUNT(*) AS n FROM cdp_tokens").fetchone()["n"]
        live = c.execute("SELECT COUNT(*) AS n FROM cdp_tokens WHERE expires_at > ?", (now,)).fetchone()["n"]
    return {"total": total, "live": live, "expired": total - live}


def verify_cdp_token(profile_id: str, token: str) -> bool:
    if not token:
        return False
    with get_db().conn() as c:
        row = c.execute(
            "SELECT 1 FROM cdp_tokens WHERE token_hash=? AND profile_id=? AND expires_at>?",
            (_token_hash(token), profile_id, time.time()),
        ).fetchone()
    return row is not None


def cdp_info(p: dict[str, Any], ttl: int | None = None) -> dict[str, Any] | None:
    """返回给客户端的连接信息。

    关键点：Playwright 的 `connectOverCDP` 只接受两种形状 ——
    `http://host:port`（它会自己去取 `/json/version`）或完整的
    `ws://host:port/devtools/browser/<GUID>`。
    因为网关的路径里带令牌查询串，直接拼 http 形状会被 Playwright 拼坏，
    所以这里**主动解析一次**发现接口，把重写后的完整 ws 地址返回给调用方。
    """
    s = get_settings()
    if p.get("state") != "running" or not p.get("cdp_port"):
        return None
    ttl_eff = min(max(ttl or s.cdp_token_ttl, 60), 7200)
    token = issue_cdp_token(p["id"], ttl=ttl_eff)
    base = s.gateway_public_base
    ws_base = base.replace("http://", "ws://").replace("https://", "wss://")
    raw_json = f"{base}/cdp/{p['id']}/json/version?token={token}"
    full_ws = ""
    resolve_error = ""
    try:
        import httpx

        # 自己的发现请求始终走本机网关，返回内容仍由网关按公开地址重写。
        # 不向系统代理或外部地址发送短期令牌。
        bind_host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(s.host, s.host)
        if ":" in bind_host and not bind_host.startswith("["):
            bind_host = f"[{bind_host}]"
        discovery = f"http://{bind_host}:{s.port}/cdp/{p['id']}/json/version?token={token}"
        resp = httpx.get(discovery, timeout=6, trust_env=False)
        resp.raise_for_status()
        full_ws = resp.json().get("webSocketDebuggerUrl", "")
    except Exception as exc:
        resolve_error = type(exc).__name__

    info: dict[str, Any] = {
        "token": token,
        "token_ttl": ttl_eff,
        "local_port": p["cdp_port"],
        "gateway_http_endpoint": f"{base}/cdp/{p['id']}",
        "raw_cdp_json": raw_json,
        "gateway_ws_url": full_ws or f"{ws_base}/cdp/{p['id']}?token={token}",
    }
    if full_ws:
        info["playwright"] = f"await chromium.connectOverCDP('{full_ws}')"
        info["puppeteer"] = f"await puppeteer.connect({{ browserWSEndpoint: '{full_ws}' }})"
        info["hint"] = "直接用 playwright / puppeteer 字段里的地址即可；令牌过期后重新取一次。"
    else:
        info["playwright"] = f"// 暂时取不到完整地址（{resolve_error}），先 GET raw_cdp_json 手动取 webSocketDebuggerUrl"
        info["hint"] = f"发现接口暂时不可用：{resolve_error}"
    return info




def local_ws(profile: dict[str, Any]) -> str | None:
    """本机直连的 ws 地址（cookie/页面操作用，走网关反而绕远）。"""
    if profile.get("state") != "running" or not profile.get("cdp_port"):
        return None
    if not profile.get("cdp_enabled", True):
        return None
    try:
        import httpx

        port = int(profile["cdp_port"])
        if not engines.owner_for(port, udd_path(profile["id"]), profile.get("pid")):
            return None
        r = httpx.get(f"http://127.0.0.1:{port}/json/version", timeout=4, trust_env=False)
        url = r.json().get("webSocketDebuggerUrl")
        return url if engines.local_debug_url(url, port) else None
    except Exception:
        return None


def touch(profile_id: str) -> None:
    """记一次"有人在用这个环境"，空闲回收据此判断。"""
    _update(profile_id, last_active_at=time.time())


# ── 指纹体检 ──────────────────────────────────────────────
def probe_fingerprint(ref: str, start_if_needed: bool = True) -> dict[str, Any]:
    """读真机指纹，并给出"看起来自洽吗"的警告。

    这些警告只是启发式：真机指纹是否合格要靠 browserscan / creepjs 实测，
    本地能判断的只有"内部是否自相矛盾"（UA 说 Windows 但 platform 是 Linux 之类）。
    """
    from . import cookies as ck

    p = get_profile(ref)
    if p["state"] != "running":
        if not start_if_needed:
            raise ProfileError("STATE_CONFLICT", f"{p['name']} 没有在运行", status=409)
        start(p["id"])
        p = get_profile(p["id"])
    ws = local_ws(p)
    if ws is None:
        raise ProfileError("CDP_UNAVAILABLE", f"{p['name']} 没有可用的调试端口（cdp_enabled=false？）", status=409)
    data = ck.probe_fingerprint_sync(ws)
    data["profile_id"] = p["id"]
    data["name"] = p["name"]
    data["state"] = p["state"]
    data["warnings"] = _fingerprint_warnings(p, data)
    return data


def _fingerprint_warnings(p: dict[str, Any], d: dict[str, Any]) -> list[str]:
    out: list[str] = []
    ua = str(d.get("ua") or "")
    platform = str(d.get("platform") or "")
    ua_data = d.get("ua_data") or {}
    tz = str(d.get("timezone") or "")

    if d.get("webdriver") is True:
        out.append("navigator.webdriver = true，任何风控都会一眼认出这是自动化")
    if not d.get("webgl_renderer"):
        out.append("WebGL 渲染器为空：这台机器没有 GPU，指纹明显异常（真人机器不会这样）")
    elif "SwiftShader" in str(d.get("webgl_renderer")):
        out.append("WebGL 走的是 SwiftShader 软件渲染，属于典型无显卡/无头特征")

    headless_hint = d.get("outer") or {}
    if headless_hint.get("w") == 0 and headless_hint.get("h") == 0:
        out.append("outerWidth/outerHeight 为 0，是 headless 的典型特征")

    want = (p.get("fp_platform") or "host").lower()
    if want in ("windows", "linux", "macos"):
        expect = {"windows": ("Win", "Windows"), "linux": ("Linux", "Linux"), "macos": ("Mac", "macOS")}[want]
        if expect[0].lower() not in platform.lower():
            out.append(f"环境声明平台是 {want}，但 navigator.platform 是 {platform!r}（说明内核没生效）")
        if ua_data.get("platform") and expect[1].lower() not in str(ua_data.get("platform")).lower():
            out.append(f"UA-CH 里的平台是 {ua_data.get('platform')!r}，与环境声明的 {want} 不一致")
        if expect[0].lower() not in ua.lower():
            out.append(f"UA 里没有 {expect[0]}，与声明的平台不一致")

    if p.get("fp_timezone") and tz and p["fp_timezone"] != tz:
        out.append(f"环境设定时区 {p['fp_timezone']}，但浏览器报告 {tz}（内核未应用该参数）")
    if not tz:
        out.append("读不到时区（Intl 被破坏？）")

    if p.get("fp_lang") and d.get("lang") and not str(d["lang"]).lower().startswith(str(p["fp_lang"]).lower()[:2]):
        out.append(f"环境设定语言 {p['fp_lang']}，但 navigator.language 是 {d['lang']}")

    if d.get("hardware_concurrency") and p.get("fp_hardware") and int(p["fp_hardware"]) != int(d["hardware_concurrency"]):
        out.append(f"环境设定 CPU 核数 {p['fp_hardware']}，实际 {d['hardware_concurrency']}")
    return out


# ── 导出 / 导入（单机离线搬家，不走 hub）──────────────────
def export_profile(ref: str, password: str | None = None, cross_machine: bool = True) -> tuple[bytes, str]:
    """把一个环境打成加密单文件，返回 (字节, 建议文件名)。"""
    from . import bundle
    from . import sync as syncsvc

    s = get_settings()
    pw = syncsvc._password(password)  # 复用同步的主密码策略（含 PASSWORD_REQUIRED）
    p = get_profile(ref)
    if p["state"] in ("starting", "stopping"):
        raise ProfileError("EXPORT_DISABLED", f"{p['name']} 正在 {p['state']}，等它稳定再导出", status=409)
    if p.get("ephemeral"):
        raise ProfileError("EPHEMERAL_PROTECTED", "临时环境不允许导出（它的定位就是用完即弃）", status=409)

    was_running = p["state"] == "running"
    cookies: list[dict[str, Any]] = []
    storage: dict[str, Any] = {}
    ws = local_ws(p)
    if was_running and not ws:
        raise ProfileError("SYNC_CAPTURE_FAILED", "没有可用的浏览器调试连接，已停止导出", status=502)
    if ws:
        try:
            from . import cookies as ck

            cookies = ck.dump_cookies_sync(ws)
            storage = ck.snapshot_storage_sync(ws, cookies)
        except Exception as exc:
            raise ProfileError("SYNC_CAPTURE_FAILED", "无法完整读取浏览器会话，已停止导出", status=502) from exc

    blob, man = bundle.pack(
        udd_path(p["id"]),
        profile_id=p["id"],
        name=p["name"],
        revision=max(1, int(p.get("sync_revision") or 0)),
        password=pw,
        fingerprint={
            "seed": p["fp_seed"], "platform": p["fp_platform"],
            "platform_version": p.get("fp_platform_version", ""),
            "brand": p["fp_brand"], "hardware": p["fp_hardware"],
            "tz": p["fp_timezone"], "lang": p["fp_lang"],
        },
        cookies=cookies,
        storage=storage,
        engine_version=p.get("engine_version", ""),
        source_node=s.node_id,
        extensions=p.get("extensions") or [],
        cross_machine=cross_machine,
        profile_meta=portable_fields(p),
    )
    if len(blob) > s.sync_max_bundle_bytes:
        raise ProfileError(
            "BUNDLE_TOO_LARGE",
            f"导出包 {len(blob) // 1024 // 1024}MB 超过上限 {s.sync_max_bundle_bytes // 1024 // 1024}MB；"
            "可以先停掉环境清理缓存（trim）再导出",
            status=413,
        )
    stamp = time.strftime("%Y%m%d-%H%M")
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in p["name"])[:32]
    get_db().audit("profile.export", p["id"], detail={"bytes": len(blob), "cookies": len(cookies)})
    logger.info("导出环境 name=%s bytes=%s cookies=%s was_running=%s", p["name"], len(blob), len(cookies), was_running)
    return blob, f"zhiwen-{safe}-v{man.revision}-{stamp}.zwp"


def import_profile(blob: bytes, password: str | None = None) -> dict[str, Any]:
    """从导出包恢复成一个环境（本地没有同名同 id 时新建，有则原地替换数据）。"""
    from . import bundle
    from . import sync as syncsvc

    if not blob:
        raise ProfileError("IMPORT_INVALID", "上传内容为空", status=400)
    # 先验包结构，再要密码：上传了一个根本不是知纹包的文件时，
    # 用户应该看到"这不是知纹的包"，而不是"请提供主密码"。
    try:
        head = bundle.inspect_blob(blob)
    except bundle.BundleError as exc:
        raise ProfileError("IMPORT_INVALID", f"不是知纹的导出包：{exc.message}", status=400) from exc
    pw = syncsvc._password(password)
    try:
        raw, man = bundle.unpack(blob, pw, expected_key_fp=head["key_fp"])
    except bundle.BundleError as exc:
        status = 412 if exc.code == "KEY_FINGERPRINT_MISMATCH" else 400
        raise ProfileError(exc.code, exc.message, status=status) from exc

    pid = man.profile_id or uuid.uuid4().hex[:20]
    syncsvc.validate_import_id(pid)
    with operation(pid):
        existing = _profile_by_id(pid)
        s = get_settings()
        remote = bool(s.hub_url and s.sync_enabled and
                      (existing is None or (existing["sync_enabled"] and not existing["ephemeral"])))
        try:
            with syncsvc._sync_lease(pid, remote=remote) as guard:
                result = syncsvc.restore_snapshot(pid, existing, raw, man, guard, offline=True)
                return {"profile": get_profile(pid), "revision": man.revision, "cookies": result["cookies"],
                        "cookie_report": result["cookie_report"] or {}, "backup": result["backup"]}
        except (syncsvc.SyncError, bundle.BundleError) as exc:
            raise ProfileError(exc.code, exc.message, status=getattr(exc, "status", 400)) from exc


def _stop_verified_process(p: dict[str, Any]) -> None:
    """仅在能从命令行核实本环境的用户目录时才按 PID 停止，防止 PID 复用。"""
    pid = p.get("pid")
    if pid and engines.browser_identity(pid, udd_path(p["id"])) is True:
        engines.terminate(pid, grace=2)


def stop_on_lease_loss(guard: ProfileLease) -> None:
    """由独立心跳线程调用。不要让旧环境的迟到事件停掉同名的新进程。"""
    from .. import gateway

    pid = guard.pid
    if ProfileLease.current(profile_dir(pid)) is not guard or "run" not in guard.holds:
        return
    gateway.ROUTER.unregister(pid)
    # 长同步可能正在等待网络或 CDP，不能一直等业务锁导致窗口越过租约期限。
    gate = operation(pid)
    if gate.acquire(blocking=False):
        gate.release()
    else:
        active = get_profile(pid)
        if ProfileLease.current(profile_dir(pid)) is guard and "run" in guard.holds:
            _stop_verified_process(active)
    with gate:
        if ProfileLease.current(profile_dir(pid)) is not guard or "run" not in guard.holds:
            return
        try:
            stop(pid, force=True)
            _update(pid, last_error="跨机租约失效，已停止浏览器。请检查同步中心连接后再启动。")
            get_db().audit("profile.lease_lost", pid)
        except Exception:
            logger.exception("跨机租约失效后停止环境失败 id=%s", pid)
            _stop_verified_process(get_profile(pid))


def stop_leased_browsers() -> list[str]:
    """Core 退出时，已启用跨机互斥的环境需要先停浏览器再交还租约。"""
    failed = []
    for p in list_profiles():
        with operation(p["id"]):
            guard = ProfileLease.current(profile_dir(p["id"]))
            if guard and guard.hub and "run" in guard.holds:
                try:
                    stop(p["id"])
                except Exception:
                    failed.append(p["id"])
                    logger.exception("退出时停止跨机环境失败 id=%s", p["id"])
    return failed


def rebuild_gateway_routes() -> dict[str, Any]:
    """core 重启后重建网关路由表（浏览器进程是独立于 core 的，可能还活着）。

    返回 {恢复: [...], 判定崩溃: [...]}。这是"控制面重启不影响正在跑的浏览器"的落地。
    """
    from .. import gateway

    restored: list[str] = []
    crashed: list[str] = []
    reaped: list[str] = []

    # 先清理"持有者进程已经死了"的本地租约，否则它会挡住下一次启动 90 秒。
    #
    # running 环境的死租约也要处理，但必须保留原 Hub owner 以便续租。
    for p in list_profiles():
        if p["state"] == "running":
            continue  # 运行中的环境由 _acquire_run 确认旧进程死亡，接管原租约
        try:
            if LocalLease(profile_dir(p["id"])).reap_if_stale():
                reaped.append(p["name"])
        except Exception:
            pass

    for p in list_profiles(state="running"):
        port = p.get("cdp_port") or 0
        owner = engines.owner_for(port, udd_path(p["id"])) if port else 0
        if owner and engines.probe(port):
            try:
                with operation(p["id"]):
                    _acquire_run(p)
                    if p.get("pid") != owner:
                        _update(p["id"], pid=owner)
            except ProfileError as exc:
                logger.warning("无法恢复环境 %s 的租约：%s", p["name"], exc.code)
                if isinstance(exc.__cause__, LeaseBusy):
                    # 同一台机器的另一个 core 正在管理这个窗口，不能替它关掉。
                    continue
                _stop_verified_process(p)
                _update(p["id"], state="crashed", pid=None, cdp_port=None, last_error=exc.message)
                crashed.append(p["name"])
                continue
            pool().reserve(port, p["id"])
            gateway.ROUTER.register(p["id"], port, p["name"], process_id=owner)
            restored.append(p["name"])
        else:
            gateway.ROUTER.unregister(p["id"])
            _release_run(p["id"])
            LocalLease(profile_dir(p["id"])).reap_if_stale()
            _update(p["id"], state="crashed", last_error="重启时无法确认调试端口归属或服务已退出")
            crashed.append(p["name"])
    # 最后清一遍孤儿浏览器（数据库重置、手删目录、core 被 kill 都会留下）
    orphans: dict[str, Any] = {"orphans": 0, "killed": []}
    try:
        orphans = reap_orphan_browsers()
    except Exception as exc:
        logger.error("清理孤儿浏览器失败：%s", exc)

    if restored or crashed or reaped or orphans["killed"]:
        logger.info(
            "启动重建：恢复 %s，崩溃 %s，清死租约 %s，清孤儿浏览器 %s 个",
            restored, crashed, reaped, len(orphans["killed"]),
        )
    return {"restored": restored, "crashed": crashed, "reaped_leases": reaped, "orphans": orphans}


def decide_orphans(procs: list[dict[str, Any]], known: dict[str, str]) -> list[dict[str, Any]]:
    """判断哪些浏览器进程是"孤儿"。

    `known` 是 {环境id: state}。规则：
    - 环境在库里且 state == running → **不是孤儿**（控制面重启不该杀正在用的浏览器）
    - 环境在库里但 state 不是 running → 孤儿（崩了/被手动改成 stopped 但进程还在）
    - 环境根本不在库里（数据库被重置/目录被手删）→ 孤儿
    """
    profiles_root = Path(get_settings().profiles_dir).resolve()
    out: list[dict[str, Any]] = []
    for proc in procs:
        try:
            rel = Path(proc["udd"]).resolve().relative_to(profiles_root)
            if len(rel.parts) != 2 or rel.parts[1] != "udd":
                continue
            pid_id = rel.parts[0]
        except (ValueError, KeyError, OSError):
            continue
        state = known.get(pid_id)
        if state in ("running", "starting", "stopping"):
            continue
        out.append({**proc, "profile_id": pid_id, "reason": "环境不在库里" if state is None else f"环境状态是 {state}"})
    return out


def reap_orphan_browsers() -> dict[str, Any]:
    """清理孤儿浏览器进程。启动时自动跑，也可以手动 POST /maintenance/reap-orphans。"""
    known = {p["id"]: p["state"] for p in list_profiles()}
    procs = engines.list_browser_processes(get_settings().profiles_dir)
    orphans = decide_orphans(procs, known)
    killed = []
    for candidate in orphans:
        pid = candidate["profile_id"]
        with operation(pid):
            current = _profile_by_id(pid)
            if current and current["state"] in ("running", "starting", "stopping"):
                continue
            if LocalLease(profile_dir(pid)).status() is not None:
                continue
            killed.extend(engines.kill_browser_processes([candidate]))
    # 进程参数可能含有网站地址，不出现在维护报告和审计里。
    orphans = [{k: v for k, v in row.items() if k != "cmdline"} for row in orphans]
    if killed:
        logger.warning("清理孤儿浏览器 %s 个：%s", len(killed), [o["pid"] for o in orphans])
        get_db().audit("maintenance.reap_orphans", detail={"killed": killed, "details": orphans})
    return {"scanned": len(procs), "orphans": len(orphans), "killed": killed, "details": orphans}


def health_tick() -> list[dict[str, Any]]:
    """由后台任务周期调用：发现崩溃的环境并按策略处理，回收空闲环境。"""
    s = get_settings()
    events: list[dict[str, Any]] = []

    # 1) 崩溃检测与按策略重启
    for p in list_profiles(state="running"):
        port = p.get("cdp_port") or 0
        if not port:
            continue
        process_id = int(p.get("pid") or 0)
        if engines.probe(port) and engines.owner_for(port, udd_path(p["id"]), process_id):
            continue
        if process_id and engines.pid_alive(process_id) and engines.browser_identity(
                process_id, udd_path(p["id"])) is not False:
            # 短暂卡顿或进程权限不足，保留窗口与租约，网关每次请求也会重新核验。
            continue
        from .. import gateway

        # 探测期间可能有人刚停止/重启或同步了环境，旧探测结果不能干预新进程。
        with operation(p["id"]):
            fresh = get_profile(p["id"])
            if (fresh["state"] != "running" or fresh.get("cdp_port") != port
                    or fresh.get("last_start_at") != p.get("last_start_at")):
                continue
            gateway.ROUTER.unregister(p["id"])
            pool().release(port)
            attempts = int(p.get("restart_count") or 0)
            policy = p.get("restart_policy") or "on-failure"
            retry = policy in ("on-failure", "always") and attempts < s.restart_max_attempts
            _stop_verified_process(p)
            _update(p["id"], state="crashed", pid=None, cdp_port=None,
                    last_error="健康检查发现调试端口不可达", restart_count=attempts + int(retry))
            _release_run(p["id"])
            events.append({"type": "profile.crashed", "id": p["id"], "name": p["name"],
                           "restart_skipped": not retry})
        if retry:
            logger.warning("环境疑似崩溃 name=%s port=%s 第 %s 次尝试重启", p["name"], port, attempts + 1)
            time.sleep(min(s.restart_backoff * (attempts + 1), 30))
            try:
                with operation(p["id"]):
                    fresh = get_profile(p["id"])
                    if fresh["state"] != "crashed" or fresh.get("last_start_at") != p.get("last_start_at"):
                        continue
                    start(p["id"])
                    _update(p["id"], restart_count=attempts + 1)
                    events.append({"type": "profile.restarted", "id": p["id"], "name": p["name"]})
            except Exception as exc:  # 重启失败不要影响巡检
                logger.error("自动重启失败 name=%s: %s", p["name"], exc)

    # 2) 空闲回收：没人连、也没人操作过的环境自动停掉
    if s.idle_timeout > 0:
        from .. import gateway

        now = time.time()
        for p in list_profiles(state="running"):
            # 有活着的 CDP 连接 = 正在被使用，绝不能回收
            if gateway.ROUTER.connections(p["id"]) > 0:
                continue
            last = float(p.get("last_active_at") or p.get("last_start_at") or 0)
            if not last or now - last < s.idle_timeout:
                continue
            logger.info("空闲回收 name=%s（%s 秒无活动）", p["name"], int(now - last))
            try:
                stop(p["id"])
                events.append({"type": "profile.idle_stopped", "id": p["id"], "name": p["name"]})
            except Exception as exc:
                logger.error("空闲回收失败 name=%s: %s", p["name"], exc)
    return events


def _cached_size(profile_id: str) -> int:
    now = time.time()
    hit = _SIZE_CACHE.get(profile_id)
    if hit and now - hit[0] < _SIZE_TTL:
        return hit[1]
    size = engines.dir_size(udd_path(profile_id))
    _SIZE_CACHE[profile_id] = (now, size)
    return size


def stats(refresh_size: bool = False) -> dict[str, Any]:
    rows = list_profiles()
    by_state: dict[str, int] = {}
    for r in rows:
        by_state[r["state"]] = by_state.get(r["state"], 0) + 1
    s = get_settings()
    total = 0
    for r in rows:
        if refresh_size:
            _SIZE_CACHE.pop(r["id"], None)
        total += _cached_size(r["id"])
    return {
        "profiles": len(rows),
        "shell_enabled": bool(s.shell_enabled),
        "by_state": by_state,
        "running": by_state.get("running", 0),
        "max_running": s.max_running,
        "port_pool": {"start": s.port_pool_start, "end": s.port_pool_end, "used": len(pool().used())},
        "disk_bytes": total,
        "disk_human": human_size(total),
        "root": str(s.root),
        "engine": _engine_summary(),
        "node_id": s.node_id,
        "cdp_tokens": token_stats(),
        "groups": groups(),
        # 端口要报出去：客户端在首选端口被占时会自动回退（见 client.LocalCore），
        # 服务器用它拼 core_base（远程控制台/CDP 地址）。不报的话，
        # 回退之后服务器还按 8730 去连，就永远是"连不上"。
        "port": s.port,
        "host": s.host,
        "gateway_public_base": s.gateway_public_base,
    }


def _engine_summary() -> dict[str, Any]:
    settings = get_settings()
    try:
        chrome = engines.find_chrome(settings)
        return {
            "path": str(chrome),
            "version": engines.engine_version(chrome),
            **engines.engine_capabilities(chrome, settings),
            "ok": True,
        }
    except engines.EngineError as exc:
        return {"path": "", "version": "", **engines.engine_capabilities(None, settings),
                "ok": False, "error": exc.message}


def human_size(n: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    size = float(n)
    for u in units:
        if size < 1024 or u == units[-1]:
            return f"{size:.1f}{u}"
        size /= 1024
    return f"{n}B"
