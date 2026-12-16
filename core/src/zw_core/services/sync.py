"""跨机同步：把环境推上 hub，或在另一台机器上还原。

## 三步走（顺序不能变）

```
源机：读 cookie(CDP 明文) → 打包(排除 OS 加密文件) → 加密 → PUT 到 hub
目标机：GET → 校验密钥指纹 → 解密到 staging → 原子换目录 → 用 CDP 写回 cookie
```

## 硬门禁

1. **密钥指纹不一致 → 立刻中止，一个字节都不落盘。**
   理由：Chromium 解不开 cookie 时不会报"密钥不可用"，它当"损坏"处理，
   随后把整个 eTLD+1 组的 cookie 删干净。一次错配 = 一个站点全线掉登录。
2. **落盘必须原子**：先解到 `staging/`，全部校验通过再 `rename` 换目录。
   中途失败绝不留"半新半旧"的环境。
3. **推送用 CAS**：hub 上该版本已存在就 409，绝不静默覆盖别人的版本。

## 0.2.0 的四处实质修正

1. **push 不再"顺手启动浏览器"然后忘掉它。** 以前 `started_by_us` 在
   `finally` 里 stop，但如果 `start()` 抛异常，租约和端口会漏；现在收尾更严。
2. **push 会带上环境设置**（代理、扩展 slug、窗口、指纹参数、分组、标签），
   否则换台机器拉过去是个"裸环境"。
3. **pull 会把远端设置合并回本地**（只覆盖启动相关字段，不动本地 name/note）。
4. **版本冲突时保留两端数据**：禁止自动拉取覆盖本地，也不把旧快照升为新版。
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from ..config import get_settings
from ..db import get_db
from . import bundle, crypto
from . import cookies as cookiefor
from . import manager as mgr
from .hub import HubClient, HubError
from .leases import LeaseBusy, ProfileLease, operation

logger = logging.getLogger("zw.sync")

# 跨机要搬的环境设置由 manager 统一定义，避免两处清单漂移
_portable = mgr.portable_fields


class SyncError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _hub() -> HubClient:
    s = get_settings()
    return HubClient(s.hub_url, s.hub_token)


def _password(password: str | None) -> str:
    s = get_settings()
    pw = password or s.sync_password
    if not pw:
        raise SyncError(
            "PASSWORD_REQUIRED",
            "同步需要主密码。设置环境变量 ZW_SYNC_PASSWORD，或在请求里带 password 字段。"
            "这个密码不会存在任何配置文件里，只用于派生加密密钥。",
            status=400,
        )
    return pw


@contextlib.contextmanager
def _sync_lease(pid: str, *, remote: bool = True):
    """与本进程正在使用该环境的浏览器共享租约，串行化同一环境的请求。"""
    with operation(pid):
        try:
            guard = ProfileLease.acquire(mgr.profile_dir(pid), "sync", remote=remote)
        except LeaseBusy as exc:
            raise SyncError("PROFILE_BUSY", str(exc), status=409) from exc
        except HubError as exc:
            raise SyncError(exc.code, exc.message, status=exc.status or 502) from exc
        try:
            yield guard
        except HubError as exc:
            raise SyncError(exc.code, exc.message, status=exc.status or 502) from exc
        finally:
            guard.release("sync")


# ── 推送 ──────────────────────────────────────────────────
def push(
    ref: str,
    password: str | None = None,
    note: str = "",
    ensure_running: bool = True,
    cross_machine: bool = True,
) -> dict[str, Any]:
    s = get_settings()
    if not s.sync_enabled:
        raise SyncError("SYNC_DISABLED", "同步功能被关闭（ZW_SYNC_ENABLED=false）")
    pw = _password(password)
    p = mgr.get_profile(ref)
    if not p.get("sync_enabled"):
        raise SyncError("PROFILE_SYNC_OFF", f"{p['name']} 关闭了同步（sync_enabled=false）")
    if p.get("ephemeral"):
        raise SyncError("EPHEMERAL_PROTECTED", "临时环境不允许同步（它的定位就是用完即弃）", status=409)

    with _sync_lease(p["id"]) as guard, contextlib.closing(_hub()) as hub:
        return _push_locked(mgr.get_profile(p["id"]), hub, guard, pw, note, ensure_running, cross_machine)


def _push_locked(p: dict[str, Any], hub: HubClient, guard: ProfileLease, pw: str, note: str,
                 ensure_running: bool, cross_machine: bool) -> dict[str, Any]:
    s = get_settings()
    started_by_us = False
    try:
        # 在运行浏览器、读取会话、上传之前检查基线。Hub 不可达不能当成空库。
        local_rev = int(p.get("sync_revision") or 0)
        try:
            latest = hub.latest(p["id"])
        except HubError as exc:
            raise SyncError(exc.code, exc.message, status=exc.status or 502) from exc
        if latest is not None and (not isinstance(latest, dict) or
                                   type(latest.get("revision")) is not int or latest["revision"] < 1):
            raise SyncError("HUB_BAD_RESPONSE", "无法确认远端版本，已停止推送", status=502)
        remote_rev = latest["revision"] if latest else 0
        if latest and remote_rev != local_rev:
            raise SyncError(
                "SYNC_BASE_CHANGED",
                f"本地基于 v{local_rev}，远端已是 v{remote_rev}。请先导出本地改动，再拉取远端并核对。",
                status=409,
            )
        pw_fp = crypto.password_fingerprint(pw)
        if latest and latest.get("key_fp") and latest["key_fp"] != pw_fp:
            raise SyncError("KEY_FINGERPRINT_MISMATCH", "主密码与远端快照不一致，已停止推送", status=412)
        # 上传成功但发布前断线会留下无指针的块。跳过占用的编号，绝不覆盖或直接发布残块。
        occupied = hub.highest_occupied(p["id"])
        revision = max(local_rev, remote_rev, occupied) + 1

        # 1) 保证运行中才能读明文 cookie
        ws = mgr.local_ws(p)
        if ws is None and ensure_running:
            logger.info("推送前先把 %s 拉起来读 cookie", p["name"])
            started_by_us = not mgr.start(p["id"]).get("already_running", False)
            p = mgr.get_profile(p["id"])
            ws = mgr.local_ws(p)

        cookies: list[dict[str, Any]] = []
        storage: dict[str, Any] = {}
        cookie_error = ""
        if ws:
            try:
                cookies = cookiefor.dump_cookies_sync(ws)
                storage = cookiefor.snapshot_storage_sync(ws, cookies)
            except Exception as exc:
                raise SyncError("SYNC_CAPTURE_FAILED", "无法读取浏览器会话，已停止推送，请检查调试连接", status=502) from exc
        elif ensure_running:
            raise SyncError("SYNC_CAPTURE_FAILED", "没有可用的浏览器调试连接，已停止推送", status=502)
        else:
            cookie_error = "环境没有运行，本次未同步 cookie（只同步了目录）"

        # 2) 打包
        blob, manifest = bundle.pack(
            mgr.udd_path(p["id"]),
            profile_id=p["id"],
            name=p["name"],
            revision=revision,
            password=pw,
            fingerprint={
                "seed": p["fp_seed"],
                "platform": p["fp_platform"],
                "platform_version": p.get("fp_platform_version", ""),
                "brand": p["fp_brand"],
                "brand_version": p.get("fp_brand_version", ""),
                "hardware": p["fp_hardware"],
                "tz": p["fp_timezone"],
                "lang": p["fp_lang"],
            },
            cookies=cookies,
            storage=storage,
            engine_version=p.get("engine_version", ""),
            source_node=s.node_id,
            extensions=p.get("extensions") or [],
            cross_machine=cross_machine,
            profile_meta=_portable(p),
        )
        if len(blob) > s.sync_max_bundle_bytes:
            raise SyncError(
                "BUNDLE_TOO_LARGE",
                f"包体 {len(blob) // 1024 // 1024}MB 超过上限 {s.sync_max_bundle_bytes // 1024 // 1024}MB；"
                "先停止环境清理缓存（trim）再推送",
                status=413,
            )
        pack_fp = bundle.inspect_blob(blob)["key_fp"]     # 本包密钥指纹（随 salt 变）

        # 3) 上传 + 发布指针
        try:
            guard.check()
            meta = hub.put_blob(p["id"], revision, blob, key_fp=pw_fp, source_node=s.node_id, note=note)
        except HubError as exc:
            if exc.code == "REVISION_EXISTS" and exc.status == 409:
                raise SyncError(
                    "REVISION_EXISTS",
                    f"hub 上已有 {p['name']} 的 v{revision}（别的机器先推了）。"
                    "请先 pull 一次让版本号对齐，再 push。",
                    status=409,
                ) from exc
            raise SyncError(exc.code, exc.message, status=exc.status or 502) from exc
        try:
            guard.check()
            hub.publish_latest(p["id"], revision, base_revision=remote_rev)
        except HubError as exc:
            raise SyncError(exc.code, exc.message, status=exc.status or 502) from exc

        mgr._update(p["id"], sync_revision=revision, sync_key_fp=pw_fp, sync_state="clean")
        get_db().audit("sync.push", p["id"], detail={"revision": revision, "bytes": len(blob), "cookies": len(cookies), "pw_fp": pw_fp})
        logger.info("推送成功 name=%s rev=%s size=%s cookies=%s", p["name"], revision, len(blob), len(cookies))
        out = {
            "profile_id": p["id"],
            "name": p["name"],
            "revision": revision,
            "bytes": len(blob),
            "files": len(manifest.files),
            "skipped": manifest.skipped,
            "cookies": len(cookies),
            "storage_origins": list(storage),
            "pw_fp": pw_fp,
            "pack_fp": pack_fp,
            "sha256": meta.get("sha256", ""),
            "started_by_us": started_by_us,
        }
        if cookie_error:
            out["cookie_error"] = cookie_error
        return out
    finally:
        if started_by_us:
            try:
                mgr.stop(p["id"])
            except Exception as exc:
                logger.warning("推送后停止临时启动的浏览器失败：%s", exc)


# ── 差异 ──────────────────────────────────────────────────
def diff(ref: str, password: str | None = None) -> dict[str, Any]:
    p = mgr.get_profile(ref)
    s = get_settings()
    out: dict[str, Any] = {
        "profile_id": p["id"],
        "name": p["name"],
        "hub_configured": bool(s.hub_url),
        "local_revision": int(p.get("sync_revision") or 0),
        "remote_revision": None,
        "remote_size": None,
        "remote_pw_fp": None,
        "needs_pull": False,
        "needs_push": False,
        "key_mismatch": False,
        "enabled": bool(p.get("sync_enabled")),
    }
    if not s.hub_url:
        out["hint"] = "没有配置 ZW_HUB_URL，同步不可用"
        return out
    with contextlib.closing(_hub()) as hub:
        latest = hub.latest(p["id"])
    if latest:
        out["remote_revision"] = latest.get("revision")
        out["remote_size"] = latest.get("size")
        out["remote_pw_fp"] = latest.get("key_fp")
        out["needs_pull"] = latest.get("revision") != out["local_revision"]
        out["needs_push"] = not out["needs_pull"] and p.get("sync_state") == "dirty"
        if p.get("sync_key_fp") and latest.get("key_fp") != p.get("sync_key_fp"):
            out["key_mismatch"] = True
    else:
        out["needs_push"] = True
        out["hint"] = "同步中心上还没有这个环境，先 push 一次"
    pw = password or s.sync_password
    if pw:
        out["local_pw_fp"] = crypto.password_fingerprint(pw)
        out["same_password_as_last_push"] = bool(p.get("sync_key_fp")) and p.get("sync_key_fp") == out["local_pw_fp"]
    return out


# ── 拉取 ──────────────────────────────────────────────────
def validate_import_id(pid: str) -> None:
    """先校验目录名，再构建任何本地路径。Windows 设备保留名也不能当作文件夹。"""
    if (not isinstance(pid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", pid)
            or re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])", pid)):
        raise mgr.ProfileError("INVALID_ID", "请使用有效的环境编号。")


def _download(pid: str, pw: str, hub: HubClient, rev: int) -> tuple[bytes, bundle.Manifest]:
    blob, _ = hub.get_blob(pid, rev)
    try:
        key_fp = bundle.inspect_blob(blob)["key_fp"]
        raw, man = bundle.unpack(blob, pw, expected_key_fp=key_fp)
    except bundle.BundleError as exc:
        raise SyncError(exc.code, exc.message, status=412) from exc
    if man.profile_id != pid or man.revision != rev:
        raise SyncError("HUB_BAD_RESPONSE", "快照的环境编号或版本不匹配，未写入本地", status=502)
    return raw, man


def _target_revision(hub: HubClient, pid: str, revision: int | None) -> int:
    latest = hub.latest(pid)
    if latest is None:
        raise SyncError("NO_REMOTE", "同步中心还没有这个环境的快照。", status=404)
    if not isinstance(latest, dict) or type(latest.get("revision")) is not int or latest["revision"] < 1:
        raise SyncError("HUB_BAD_RESPONSE", "无法确认远端版本，已停止拉取", status=502)
    if revision is not None and (type(revision) is not int or revision < 1):
        raise SyncError("INVALID_REVISION", "版本号必须是正整数")
    return revision or latest["revision"]


def _payload_from_manifest(man: bundle.Manifest, ref: str) -> dict[str, Any]:
    """把包内 manifest 还原成 create_profile 能吃的 payload。"""
    fp = man.fingerprint or {}
    payload: dict[str, Any] = {
        "name": man.name or ref,
        "note": f"从同步中心导入（来源 {man.source_node or '未知'}，版本 v{man.revision}）",
        "fp_seed": int(fp.get("seed") or 0),
        "fp_platform": fp.get("platform") or "host",
        "fp_platform_version": fp.get("platform_version") or "",
        "fp_brand": fp.get("brand") or "",
        "fp_brand_version": fp.get("brand_version") or "",
        "fp_hardware": fp.get("hardware"),
        "fp_timezone": fp.get("tz") or "",
        "fp_lang": fp.get("lang") or "",
        "extensions": [e.get("slug") or e.get("path") for e in (man.extensions or []) if isinstance(e, dict)],
    }
    return payload


def pull(
    ref: str,
    password: str | None = None,
    revision: int | None = None,
    write_cookies: bool = True,
    force: bool = False,
    create_if_missing: bool = True,
    apply_settings: bool = True,
) -> dict[str, Any]:
    pw = _password(password)
    with contextlib.closing(_hub()) as hub:
        try:
            pid = mgr.get_profile(ref)["id"]
        except mgr.ProfileError:
            if not create_if_missing:
                raise
            pid = ref
        with operation(pid):
            profile = mgr._profile_by_id(pid)
            prepared = None
            if profile is None:
                if not create_if_missing:
                    raise mgr.ProfileError("PROFILE_NOT_FOUND", "本机没有这个环境。", 404)
                validate_import_id(pid)
                # 首次拉取必须先验密再创建本地租约文件。持锁后再核对版本，避免重复下载大快照。
                prepared = _download(pid, pw, hub, _target_revision(hub, pid, revision))
            with _sync_lease(pid) as guard:
                target = _target_revision(hub, pid, revision)
                if prepared and (target != prepared[1].revision or mgr._profile_by_id(pid) is not None):
                    raise SyncError("SYNC_BASE_CHANGED", "下载期间环境或远端版本发生变化，请重新拉取。", 409)
                if profile and target == profile.get("sync_revision") and not force:
                    return {"profile_id": pid, "name": profile["name"], "revision": target,
                            "noop": True, "reason": "本地已经是这个版本"}
                try:
                    raw, man = prepared or _download(pid, pw, hub, target)
                except SyncError as exc:
                    if profile and exc.code == "KEY_FINGERPRINT_MISMATCH":
                        mgr._update(pid, sync_state="key_mismatch")
                    get_db().audit("sync.pull", pid, result="fail", error=exc.code)
                    raise
                return restore_snapshot(pid, profile, raw, man, guard, password_fp=crypto.password_fingerprint(pw),
                                        write_cookies=write_cookies, apply_settings=apply_settings)


def restore_snapshot(pid: str, existing: dict[str, Any] | None, raw: bytes, manifest: bundle.Manifest,
                     guard: ProfileLease, *, offline: bool = False, password_fp: str = "",
                     write_cookies: bool = True, apply_settings: bool = True) -> dict[str, Any]:
    """本地导入与跨机拉取共用一套恢复事务。调用者已验密并取得本环境的操作锁和租约。"""
    if existing and existing["state"] in ("starting", "stopping"):
        raise mgr.ProfileError("STATE_CONFLICT", "环境正在启停，请等它稳定后重试。", 409)
    if existing and existing["ephemeral"]:
        raise mgr.ProfileError("EPHEMERAL_PROTECTED", "请先将临时环境另存为普通环境。", 409)
    seed = int((manifest.fingerprint or {}).get("seed") or 0)
    if existing and seed and int(existing["fp_seed"]) != seed:
        raise mgr.ProfileError("SEED_IMMUTABLE", "快照与本机环境的指纹种子不同。未覆盖现有环境，请先核对来源。")
    settings = mgr.resolve_snapshot_settings(manifest.profile or {}) if apply_settings else {}
    stage = get_settings().staging_dir / f"{pid}.{uuid.uuid4().hex}"
    udd = mgr.udd_path(pid)
    revision = manifest.revision
    was_running = bool(existing and existing["state"] == "running")
    previous_rev = int((existing or {}).get("sync_revision") or 0)
    backup = mgr.profile_dir(pid) / f"udd.bak.{'import' if offline else previous_rev}.{time.time_ns()}"
    changes = dict(settings)
    if offline:
        changes["sync_state"] = "dirty"
    else:
        changes.update(sync_revision=revision, sync_key_fp=password_fp, sync_state="clean")
    try:
        extracted = bundle.extract_to(raw, stage)
        cookies, storage, meta = bundle.read_side_files(stage)
        if (meta.get("profile_id") != manifest.profile_id or meta.get("revision") != revision
                or len(cookies) != manifest.cookie_count or sorted(storage) != sorted(manifest.storage_origins)):
            raise SyncError("IMPORT_INVALID", "快照清单和会话数据不一致，未覆盖环境。")
        if not existing and udd.exists() and any(udd.iterdir()):
            raise mgr.ProfileError("STATE_CONFLICT", "目标目录有未登记的数据。请先备份并核对，暂不写入。", 409)
        guard.check()
        p = existing
        swapped = False
        updated = False
        temporary_run = False
        report = None
        try:
            if p is None:
                payload = _payload_from_manifest(manifest, pid)
                payload.update(settings)
                if offline:
                    payload["note"] = "从本地备份导入"
                p = mgr.create_profile(payload, profile_id=pid)
            if was_running:
                mgr.stop(pid)
            guard.check()
            if udd.exists():
                if existing:
                    os_rename(udd, backup)
                else:
                    udd.rmdir()  # 仅移除创建时生成的空目录
            os_rename(extracted, udd)
            swapped = True
            mgr._update(pid, **changes)
            updated = True
            if write_cookies and (cookies or storage):
                temporary_run = not was_running
                report = _apply_cookies(p, cookies, storage)
                if (report.get("ok") is False or report.get("fail")
                        or any("error" in row for row in report.get("storage", {}).values())):
                    raise SyncError("SYNC_RESTORE_FAILED", "会话数据未完整写入，已中止恢复。", 502)
            if was_running and mgr.get_profile(pid)["state"] != "running":
                mgr.start(pid)
            elif temporary_run:
                mgr.stop(pid)
            guard.check()
        except Exception:
            if p is not None:
                if swapped and mgr.get_profile(pid)["state"] in ("running", "starting"):
                    mgr.stop(pid)
                if swapped:
                    os_rename(udd, extracted)
                if backup.exists():
                    os_rename(backup, udd)
                if existing:
                    if updated:
                        mgr._update(pid, **{key: existing[key] for key in changes})
                    if was_running and mgr.get_profile(pid)["state"] != "running":
                        with contextlib.suppress(Exception):
                            mgr.start(pid)
                else:
                    # 只能撤回本次刚插入的那行，不递归删除目录，也不触碰之前的同名环境。
                    with get_db().conn() as conn:
                        conn.execute("DELETE FROM profiles WHERE id=? AND created_at=?", (pid, p["created_at"]))
                    with contextlib.suppress(OSError):
                        udd.rmdir()
            raise
        mgr._SIZE_CACHE.pop(pid, None)
        action = "profile.import" if offline else "sync.pull"
        get_db().audit(action, pid, detail={"revision": revision, "files": len(manifest.files), "cookies": len(cookies)})
        if not offline:
            with contextlib.suppress(OSError):
                _prune_backups(mgr.profile_dir(pid))
        logger.info("恢复成功 name=%s rev=%s files=%s cookies=%s", p["name"], revision, len(manifest.files), len(cookies))
        return {
            "profile_id": pid, "name": p["name"], "revision": revision,
            "files": len(manifest.files), "cookies": len(cookies), "cookie_report": report,
            "pw_fp": password_fp, "backup": str(backup) if backup.exists() else None,
            "was_running": was_running, "imported": existing is None,
            "settings_applied": bool(apply_settings and manifest.profile), "skipped": manifest.skipped,
        }
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _apply_cookies(p: dict[str, Any], cookies: list[dict[str, Any]], storage: dict[str, Any]) -> dict[str, Any]:
    """把 cookie 写回浏览器。浏览器必须处于 running 且开了 CDP。"""
    if mgr.get_profile(p["id"])["state"] != "running":
        mgr.start(p["id"])
    fresh = mgr.get_profile(p["id"])
    ws = mgr.local_ws(fresh)
    if ws is None:
        return {"ok": False, "reason": "环境没有可用的调试端口（cdp_enabled=0？），cookie 未写回"}
    try:
        report = cookiefor.load_cookies_sync(ws, cookies, clear=True) if cookies else {"ok": 0, "fail": 0}
        if storage:
            report["storage"] = cookiefor.load_storage_sync(ws, storage)
        logger.info("cookie 已写回 name=%s ok=%s fail=%s", fresh["name"], report.get("ok"), report.get("fail"))
        return report
    except Exception as exc:
        logger.error("会话写回失败 name=%s 类型=%s", fresh["name"], type(exc).__name__)
        return {"ok": False, "reason": "无法写回会话数据"}


def os_rename(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)


def _prune_backups(pdir: Path, keep: int = 2) -> None:
    backups = sorted((p for p in pdir.glob("udd.bak.*") if re.fullmatch(r"udd\.bak\.\d+\.\d+", p.name)
                      and p.is_dir() and not p.is_symlink()), key=lambda x: x.stat().st_mtime_ns, reverse=True)
    for old in backups[keep:]:
        shutil.rmtree(old, ignore_errors=True)


# ── hub 侧查询 ────────────────────────────────────────────
def remote_list() -> list[dict[str, Any]]:
    s = get_settings()
    if not s.hub_url:
        raise SyncError("HUB_NOT_CONFIGURED", "没有配置同步中心地址（ZW_HUB_URL），无法列出远端环境", status=400)
    with contextlib.closing(_hub()) as hub:
        return hub.index()


def remote_history(ref: str) -> dict[str, Any]:
    p = mgr.get_profile(ref)
    with contextlib.closing(_hub()) as hub:
        return {
            "profile_id": p["id"],
            "name": p["name"],
            "local_revision": int(p.get("sync_revision") or 0),
            "remote": hub.list_revisions(p["id"]),
            "latest": hub.latest(p["id"]),
        }




def remote_delete(profile_id: str, revision: int | None = None) -> dict[str, Any]:
    """删掉 hub 上的某个版本（或整个环境的所有版本）。"""
    with contextlib.closing(_hub()) as hub:
        if revision is not None:
            hub.delete_blob(profile_id, revision)
            return {"deleted": True, "profile_id": profile_id, "revision": revision}
        revs = [r["revision"] for r in hub.list_revisions(profile_id)]
        for r in revs:
            hub.delete_blob(profile_id, r)
        return {"deleted": bool(revs), "profile_id": profile_id, "revisions": revs}


def push_all(password: str | None = None) -> dict[str, Any]:
    """把所有开了同步的环境推一遍。

    前置条件（hub 地址 + 主密码）必须在**进入循环之前**校验：
    否则会返回一个"每个环境都失败、错误信息一样"的列表，让调用方以为是个别环境的问题。
    """
    s = get_settings()
    if not s.sync_enabled:
        raise SyncError("SYNC_DISABLED", "同步功能被关闭（ZW_SYNC_ENABLED=false）")
    if not s.hub_url:
        raise SyncError("HUB_NOT_CONFIGURED", "没有配置同步中心地址（ZW_HUB_URL），无法批量推送", status=400)
    _password(password)  # 没密码直接 PASSWORD_REQUIRED，不要逐个环境反复报同一个错
    results = []
    for p in mgr.list_profiles():
        if not p.get("sync_enabled") or p.get("ephemeral"):
            continue
        try:
            results.append({"name": p["name"], "ok": True, **push(p["id"], password=password)})
        except Exception as exc:
            results.append({"name": p["name"], "ok": False, "error": getattr(exc, "message", str(exc))})
    return {"total": len(results), "ok": sum(1 for r in results if r["ok"]), "results": results}
