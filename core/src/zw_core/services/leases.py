"""本机租约：防止同一台机器上对一个环境并发 start / sync。

跨机互斥由 hub 的租约负责；这里是本机的第一道闸。
两边都过，才允许动手 —— 因为大部分人踩的坑都是"自己两台机器同时开同一个号"。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
import weakref
from pathlib import Path
from typing import Any

from ..config import get_settings
from .hub import HubClient, HubError
from .proc import run_hidden

logger = logging.getLogger("zw.leases")


_IS_WIN = sys.platform == "win32"


def _pid_alive(pid: int) -> bool:
    """判断进程是否存活。

    Windows 上**不能**用 `os.kill(pid, 0)`：它会被转成 TerminateProcess 调用，
    对任意 pid 直接抛 `OSError: [WinError 87] The parameter is incorrect`。
    以前这个异常没被捕获，`reap_if_stale` 直接崩，租约逻辑在 Windows 上等于坏的。
    """
    if pid <= 0:
        return False
    if _IS_WIN:
        # tasklist 是最稳的（无需权限，输出可解析）；ctypes 更快但要多写一层。
        # 走 run_hidden：这是探活路径，每几秒一次，裸调会让桌面上不停闪黑框。
        try:
            out = run_hidden(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            )
            return out.returncode != 0 or str(pid) in (out.stdout or "")
        except (OSError, subprocess.SubprocessError):
            return True  # 无法确认原进程死亡时，不能沿用它的 Hub owner
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True      # 存在但不属于我，算活着
    except OSError:
        # 其他平台差异也不要崩：保守认为"不知道"，按活着处理（宁可不清租约）
        return True


class LeaseBusy(Exception):
    def __init__(self, owner: str, kind: str, remain: int) -> None:
        super().__init__(f"环境被 {owner} 持有（{kind}，剩余 {remain} 秒）")
        self.owner = owner
        self.kind = kind
        self.remain = remain


# 进程内重入计数：同一个进程可能对同一个环境嵌套加锁
# （例如 sync.pull 持着 sync 锁，内部又调 manager.start 去拿 run 锁）。
# 不做重入的话，后者会把前者判成"别人持有"，从而自己把自己挡在门外。
_INPROC: dict[str, int] = {}
_INPROC_LOCK = threading.Lock()

# 进程级稳定的 owner 标识。
# 坑：以前 owner 是每个 LocalLease 实例随机生成的，导致 stop() 里新建一个实例去 release 时
# "owner 对不上"，租约文件永远删不掉 —— 下次 start 就会被自己的旧租约挡住 90 秒。
# 现在同一进程内所有实例共享同一个 owner，release 才能真正生效。
_PROC_OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def process_owner() -> str:
    return _PROC_OWNER


def owner_pid(owner: str) -> int:
    """从 owner 串里取出 pid（格式 host:pid:rand）。取不到返回 0。"""
    parts = (owner or "").split(":")
    if len(parts) >= 2:
        try:
            return int(parts[-2])
        except ValueError:
            return 0
    return 0


# 同一进程内的不同请求共享 owner，但不能并发操作同一份目录。只允许同一线程重入。
_gates: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
_gate_lock = threading.Lock()


def operation(pid: str) -> threading.RLock:
    with _gate_lock:
        return _gates.setdefault(pid, threading.RLock())


@contextlib.contextmanager
def _file_gate(directory: Path):
    """跨进程串行化 lease.json 的检查和替换。不能直接锁被 rename 的文件。"""
    with (directory / ".lease.lock").open("a+b") as lock:
        if _IS_WIN:
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield  # close 自动释放锁，进程崩溃也不会遗留系统锁


class LocalLease:
    """基于文件 + 心跳的租约，跨进程也有效（同一台机器上跑两个 core 也能互斥）。"""

    def __init__(self, profile_dir: Path, ttl: int = 90) -> None:
        self.path = Path(profile_dir) / "lease.json"
        self.ttl = ttl
        self.owner = _PROC_OWNER
        self._lock = threading.Lock()

    def _read(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    def status(self) -> dict[str, Any] | None:
        data = self._read()
        if not data:
            return None
        remain = int(float(data.get("ttl", 0)) - (time.time() - float(data.get("heartbeat", 0))))
        data["alive"] = remain > 0
        data["remain_seconds"] = max(0, remain)
        data["is_mine"] = data.get("owner") == self.owner
        return data

    def acquire(self, kind: str = "run", *, hub_owner: str = "") -> dict[str, Any]:
        with self._lock, _file_gate(self.path.parent):
            key = str(self.path.parent)
            with _INPROC_LOCK:
                if _INPROC.get(key, 0) > 0:
                    # 本进程已持有 → 重入，直接成功
                    _INPROC[key] += 1
                    cur = self._read() or {}
                    return {"owner": cur.get("owner", self.owner), "kind": cur.get("kind", kind), "reentrant": True}
            cur = self._read()
            if cur and cur.get("owner") == self.owner:
                # 本进程持有 → 重入（不依赖计数器，双保险）
                with _INPROC_LOCK:
                    _INPROC[key] = _INPROC.get(key, 0) + 1
                self._write({**cur, "heartbeat": time.time()})
                return {**cur, "reentrant": True}
            if cur:
                remain = int(float(cur.get("ttl", 0)) - (time.time() - float(cur.get("heartbeat", 0))))
                if remain > 0 and cur.get("owner") != self.owner:
                    raise LeaseBusy(cur.get("owner", "?"), cur.get("kind", "?"), remain)
            payload = {
                "owner": self.owner,
                "kind": kind,
                "ttl": self.ttl,
                "acquired_at": time.time(),
                "heartbeat": time.time(),
            }
            if hub_owner:
                payload["hub_owner"] = hub_owner
            self._write(payload)
            with _INPROC_LOCK:
                _INPROC[key] = _INPROC.get(key, 0) + 1
            return payload

    def heartbeat(self) -> bool:
        with self._lock, _file_gate(self.path.parent):
            cur = self._read()
            if cur and cur.get("owner") == self.owner:
                cur["heartbeat"] = time.time()
                self._write(cur)
                return True
            return False

    def release(self) -> None:
        key = str(self.path.parent)
        with self._lock, _file_gate(self.path.parent):
            with _INPROC_LOCK:
                depth = _INPROC.get(key, 0)
                if depth > 1:
                    _INPROC[key] = depth - 1
                    return                      # 还有外层持有，先不删文件
                _INPROC.pop(key, None)
            cur = self._read()
            if cur and cur.get("owner") == self.owner:
                try:
                    self.path.unlink()
                except OSError:
                    pass

    def force_release(self) -> bool:
        """无条件删除租约文件。给 stop / unlock 这类"明确要释放"的操作用。

        它们本来就该释放，不该因为 owner 不匹配而失败。
        """
        with self._lock, _file_gate(self.path.parent):
            with _INPROC_LOCK:
                _INPROC.pop(str(self.path.parent), None)
            if self.path.exists():
                try:
                    self.path.unlink()
                    return True
                except OSError:
                    return False
            return False

    def reap_if_stale(self) -> bool:
        """如果租约的持有进程已经不在了，就把它清掉。返回是否清理过。"""
        cur = self._read()
        if not cur:
            return False
        if cur.get("owner") == self.owner:
            return False
        pid = owner_pid(cur.get("owner", ""))
        host = (cur.get("owner", "").split(":") or [""])[0]
        if host != socket.gethostname():
            return False          # 别的机器上的租约，这里不管
        if pid and _pid_alive(pid):
            return False          # 进程还活着，尊重它
        # 查进程有延迟，不能删除刚被其他进程替换的新租约。
        with self._lock, _file_gate(self.path.parent):
            if self._read() != cur:
                return False
            self.path.unlink()
            return True

    def _write(self, payload: dict[str, Any]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)


class ProfileLease:
    """一个环境共用一份租约，运行、同步任一用途尚未结束都不能提前释放。

    调用者用 operation(pid) 保护整个业务操作。续租另用一把锁和独立的短超时
    连接，避免大文件上传、等待内核启动或健康巡检退避时饿死心跳。
    """

    _active: dict[Path, ProfileLease] = {}
    TTL = 90
    INTERVAL = 20
    RETRY = 4
    MARGIN = 25  # 留出停止浏览器的时间，不能等到租约刚好过期再开始关闭

    def __init__(self, directory: Path):
        self.directory = directory
        self.pid = directory.name
        self.local = LocalLease(directory, self.TTL)
        self.hub: HubClient | None = None
        self.owner = f"{self.local.owner}-{uuid.uuid4().hex[:8]}"
        self.holds: set[str] = set()
        self._io = threading.Lock()
        self._done = threading.Event()
        self._lost = threading.Event()
        self._deadline = 0.0

    @classmethod
    def current(cls, directory: Path) -> ProfileLease | None:
        return cls._active.get(directory)

    @classmethod
    def acquire(cls, directory: Path, kind: str, *, remote: bool) -> ProfileLease:
        guard = cls.current(directory)
        if guard:
            if remote and guard.hub is None:
                raise HubError("PROFILE_BUSY", "请先停止本地运行的环境，再开启跨机同步", 409)
            guard.check()
            guard.holds.add(kind)
            return guard

        guard = cls(directory)
        directory.mkdir(parents=True, exist_ok=True)
        previous = guard.local.status()
        if previous and guard.local.reap_if_stale() and previous.get("hub_owner"):
            # 已经确认本机原进程死亡，接管它的浏览器时可续上原租约，不用空等 TTL。
            guard.owner = str(previous["hub_owner"])
        guard.local.acquire(kind, hub_owner=guard.owner if remote else "")
        acquired = False
        try:
            sent = time.monotonic()
            if remote:
                s = get_settings()
                guard.hub = HubClient(s.hub_url, s.hub_token, timeout=3.0)
                reply = guard.hub.acquire_lease(guard.pid, guard.owner, kind=kind, ttl=guard.TTL)
                guard._validate(reply)
                acquired = True
            guard._deadline = sent + guard.TTL
            guard.holds.add(kind)
            cls._active[directory] = guard
            threading.Thread(target=guard._watch, daemon=True, name=f"zw-lease-{guard.pid}").start()
            return guard
        except BaseException:
            cls._active.pop(directory, None)
            guard._close(acquired)
            raise

    def _validate(self, reply: dict[str, Any]) -> None:
        if (not isinstance(reply, dict) or reply.get("owner") != self.owner
                or reply.get("profile_id") != self.pid or reply.get("ttl") != self.TTL):
            raise HubError("HUB_BAD_RESPONSE", "同步中心返回的租约无效", 502)

    def check(self) -> None:
        """每次嵌套进入及不可逆步骤前再检查，失联后禁止继续落盘或发布。"""
        with self._io:
            if self._done.is_set() or self._lost.is_set() or (self.hub and time.monotonic() >= self._deadline - self.MARGIN):
                raise HubError("PROFILE_BUSY", "无法确认环境的租约仍有效，已中止操作，请稍后重试", 409)
            if self.hub:
                self._renew_remote()

    def _renew_remote(self) -> None:
        assert self.hub is not None
        sent = time.monotonic()
        self._validate(self.hub.heartbeat_lease(self.pid, self.owner))
        self._deadline = sent + self.TTL

    def _tick(self) -> float:
        """返回下次心跳延迟。明确失去租约时立即停，网络抖动可在安全期内重试。"""
        with self._io:
            if self._done.is_set():
                return 0
            try:
                if self.hub and time.monotonic() >= self._deadline - self.MARGIN:
                    raise HubError("LEASE_NOT_FOUND", "已超过续租安全期限", 404)
                if not self.local.heartbeat():
                    raise HubError("LEASE_NOT_FOUND", "本地租约已失效", 404)
                if self.hub:
                    self._renew_remote()
                else:
                    self._deadline = time.monotonic() + self.TTL
                return self.INTERVAL
            except Exception as exc:
                code = exc.code if isinstance(exc, HubError) else type(exc).__name__
                remaining = self._deadline - self.MARGIN - time.monotonic()
                refused = isinstance(exc, HubError) and exc.status in (401, 403, 404, 409)
                if remaining > 0 and not refused:
                    logger.warning("环境 %s 续租失败（%s），稍后重试", self.pid, code)
                    return min(self.RETRY, remaining)
                logger.error("环境 %s 无法继续持有租约（%s），停止运行", self.pid, code)
                self._lost.set()
                return 0

    def _watch(self) -> None:
        delay = self.INTERVAL
        while not self._done.wait(delay):
            delay = self._tick()
            if delay <= 0:
                break
        if self._lost.is_set():
            from . import manager
            manager.stop_on_lease_loss(self)

    def release(self, kind: str) -> None:
        if kind not in self.holds:
            return
        self.holds.remove(kind)
        if not self.holds:
            self._active.pop(self.directory, None)
            self._close(True)

    def _close(self, acquired: bool) -> None:
        self._done.set()
        with self._io:
            try:
                if self.hub:
                    try:
                        if acquired:
                            self.hub.release_lease(self.pid, self.owner)
                    finally:
                        self.hub.close()
            finally:
                self.local.release()
