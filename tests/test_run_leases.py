"""运行租约：本机模拟浏览器进程，Hub 是临时目录起的真实 HTTP 服务。"""

import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from test_sync_integration import hub_url
from zw_core import config, db
from zw_core.services import engines, launcher, manager as mgr, sync
from zw_core.services.hub import HubClient, HubError
from zw_core.services.leases import ProfileLease
from zw_hub.store import HubError as StoreError, Store


@pytest.fixture
def scene(hub_url, tmp_path, monkeypatch):
    base, token = hub_url
    monkeypatch.setenv("ZW_ROOT", str(tmp_path / "root"))
    monkeypatch.setenv("ZW_HUB_URL", base)
    monkeypatch.setenv("ZW_HUB_TOKEN", token)
    monkeypatch.setenv("ZW_DEVICE_ID", "")
    config.reset_settings()
    db.reset_db()
    hub = HubClient(base, token)
    calls = []
    monkeypatch.setattr(mgr, "_POOL", None)
    monkeypatch.setattr(engines, "find_chrome", lambda settings: tmp_path / "chrome.exe")
    monkeypatch.setattr(engines, "build_cmdline", lambda *a, **kw: ["chrome.exe"])
    monkeypatch.setattr(engines, "spawn", lambda *a, **kw: calls.append("spawn") or SimpleNamespace(pid=123456))
    monkeypatch.setattr(engines, "wait_ready", lambda *a, **kw: ("ws://example.invalid", "http://example.invalid"))
    monkeypatch.setattr(engines, "terminate", lambda *a, **kw: calls.append("stop") or "fake")
    monkeypatch.setattr(engines, "close_via_cdp", lambda port: False)
    monkeypatch.setattr(launcher, "remember_open_tabs", lambda p: {})
    monkeypatch.setattr(mgr, "local_ws", lambda p: None)
    p = mgr.create_profile({"name": "租约测试", "with_default_packs": False})
    monkeypatch.setattr(engines, "browser_cmdline", lambda pid: f'chrome "--user-data-dir={mgr.udd_path(p["id"])}"')
    monkeypatch.setattr(engines, "port_owner_pid", lambda port: 123456)
    monkeypatch.setattr(engines, "pid_alive", lambda pid: pid == 123456 and calls.count("spawn") > calls.count("stop"))
    try:
        yield p["id"], hub, calls
    finally:
        for row in mgr.list_profiles():
            mgr.stop(row["id"], force=True)
        hub.close()
        db.reset_db()
        config.reset_settings()


def test_one_process_one_window_and_lease_across_push(scene):
    pid, hub, calls = scene
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(mgr.start, [pid, "租约测试", pid, "租约测试", pid]))
    assert sum(not result["already_running"] for result in results) == 1
    assert calls == ["spawn"]
    lease = hub.get_lease(pid)
    assert lease["kind"] == "run"
    assert sync.push(pid, password="test-run-lease", ensure_running=False)["revision"] == 1
    assert hub.get_lease(pid)["owner"] == lease["owner"]
    with pytest.raises(HubError) as exc:
        hub.acquire_lease(pid, "other-host:4:aaa", "run")
    assert exc.value.code == "PROFILE_BUSY"
    mgr.stop_leased_browsers()
    assert calls == ["spawn", "stop"]
    assert hub.get_lease(pid) is None
    assert not (mgr.profile_dir(pid) / "lease.json").exists()


def test_start_rejected_before_launch_and_before_adoption(scene, monkeypatch):
    pid, hub, calls = scene
    hub.acquire_lease(pid, "other-host:4:aaa", "run")
    monkeypatch.setattr(mgr, "_adopt_if_running", lambda p: pytest.fail("拿到租约前禁止接管"))
    with pytest.raises(mgr.ProfileError) as err:
        mgr.start(pid)
    assert err.value.code == "PROFILE_BUSY" and err.value.status == 409
    assert not (mgr.profile_dir(pid) / "lease.json").exists()
    assert calls == []
    assert hub.get_lease(pid)["owner"] == "other-host:4:aaa"


def test_failed_launch_releases_both_leases(scene, monkeypatch):
    pid, hub, calls = scene

    def fail(*args, **kwargs):
        raise engines.EngineError("ENGINE_EXITED", "模拟内核退出")

    monkeypatch.setattr(engines, "wait_ready", fail)
    with pytest.raises(mgr.ProfileError) as err:
        mgr.start(pid)
    assert err.value.code == "ENGINE_EXITED"
    assert calls == ["spawn", "stop"]
    assert hub.get_lease(pid) is None
    assert not (mgr.profile_dir(pid) / "lease.json").exists()


def test_sync_holds_until_after_nested_browser_close(scene):
    pid, hub, _ = scene
    with sync._sync_lease(pid):
        mgr.start(pid)
        mgr.stop(pid)
        assert hub.get_lease(pid)["kind"] == "sync"
        assert (mgr.profile_dir(pid) / "lease.json").exists()
        mgr.start(pid)
    assert hub.get_lease(pid)["alive"]
    mgr.stop(pid)
    assert hub.get_lease(pid) is None


def test_heartbeat_and_lease_loss_stops_only_old_local_window(scene, monkeypatch):
    pid, hub, calls = scene
    monkeypatch.setattr(ProfileLease, "INTERVAL", 0.1)
    mgr.start(pid)
    initial = hub.get_lease(pid)
    deadline = time.monotonic() + 5
    while hub.get_lease(pid)["heartbeat"] <= initial["heartbeat"]:
        assert time.monotonic() < deadline, "没有收到后台续租"
        time.sleep(0.05)
    hub.release_lease(pid, initial["owner"])
    hub.acquire_lease(pid, "other-host:4:bbb", "run")
    while mgr.get_profile(pid)["state"] != "stopped":
        assert time.monotonic() < deadline, "丢失租约后未停止本机环境"
        time.sleep(0.05)
    assert calls == ["spawn", "stop"]
    assert hub.get_lease(pid)["owner"] == "other-host:4:bbb"


def test_outage_retries_but_never_beyond_safe_deadline(scene, monkeypatch):
    pid, hub, calls = scene
    mgr.start(pid)
    guard = ProfileLease.current(mgr.profile_dir(pid))

    def unavailable(*a, **kw):
        raise HubError("HUB_UNREACHABLE", "模拟断线")

    monkeypatch.setattr(guard.hub, "heartbeat_lease", unavailable)
    assert guard._tick() == guard.RETRY
    guard._deadline = time.monotonic() + guard.MARGIN
    assert guard._tick() == 0
    with pytest.raises(HubError):
        guard.check()
    mgr.stop_on_lease_loss(guard)
    assert calls == ["spawn", "stop"]
    assert hub.get_lease(pid) is None


def test_core_restarts_recover_dead_local_owners_lease(scene, monkeypatch):
    pid, hub, _ = scene
    old = f"{socket.gethostname()}:999999999:aaa"
    hub.acquire_lease(pid, old, kind="run")
    (mgr.profile_dir(pid) / "lease.json").write_text(json.dumps({
        "owner": old, "hub_owner": old, "kind": "run", "ttl": 90, "heartbeat": time.time()
    }), encoding="utf-8")
    mgr._update(pid, state="running", cdp_port=31022)
    monkeypatch.setattr(engines, "probe", lambda port: True)
    monkeypatch.setattr(mgr, "reap_orphan_browsers", lambda: {"killed": []})
    assert mgr.rebuild_gateway_routes()["restored"] == ["租约测试"]
    assert hub.get_lease(pid)["owner"] == old
    mgr.stop(pid)
    assert hub.get_lease(pid) is None


def test_unreachable_hub_blocks_only_synchronized_windows(scene, monkeypatch):
    pid, hub, calls = scene

    def unavailable(*a, **kw):
        raise HubError("HUB_UNREACHABLE", "模拟断线")

    monkeypatch.setattr(HubClient, "acquire_lease", unavailable)
    with pytest.raises(mgr.ProfileError) as err:
        mgr.start(pid)
    assert err.value.code == "HUB_UNREACHABLE"
    assert calls == []
    mgr.update_profile(pid, {"sync_enabled": False})
    mgr.start(pid)
    mgr.stop_leased_browsers()
    assert mgr.get_profile(pid)["state"] == "running"
    with pytest.raises(mgr.ProfileError):
        mgr.update_profile(pid, {"sync_enabled": True})
    mgr.stop(pid)
    mgr.update_profile(pid, {"sync_enabled": True})
    monkeypatch.setattr(config.get_settings(), "hub_url", "")
    mgr.start(pid)
    assert calls == ["spawn", "stop", "spawn"]


def test_hub_concurrent_acquire_grants_exactly_one_lease(tmp_path):
    stores = [Store(tmp_path) for _ in range(8)]
    start = threading.Barrier(len(stores))

    def contender(i):
        start.wait(timeout=10)
        try:
            stores[i].acquire_lease("same", f"owner-{i}", "run", ttl=90)
            return True
        except StoreError as exc:
            assert exc.code == "PROFILE_BUSY"
            return False

    with ThreadPoolExecutor(max_workers=len(stores)) as pool:
        assert sum(pool.map(contender, range(len(stores)))) == 1


def test_expired_lease_cannot_be_revived_by_heartbeat(tmp_path):
    store = Store(tmp_path)
    store.acquire_lease("same", "expired", "run", ttl=0)
    with pytest.raises(StoreError) as exc:
        store.heartbeat_lease("same", "expired")
    assert exc.value.code == "LEASE_NOT_FOUND"


def test_private_hub_is_direct_but_external_hub_keeps_proxy_settings():
    from zw_core.services.hub import _direct_hub

    assert _direct_hub("http://192.168.3.5:8700")
    assert _direct_hub("http://127.0.0.1:8700")
    assert _direct_hub("http://[::1]:8700")
    assert not _direct_hub("https://hub.example.org")


def test_crash_without_restart_releases_lease(scene, monkeypatch):
    pid, hub, _ = scene
    mgr.start(pid)
    mgr._update(pid, restart_policy="never")
    monkeypatch.setattr(engines, "probe", lambda port: False)
    monkeypatch.setattr(engines, "browser_cmdline", lambda pid: "")
    monkeypatch.setattr(engines, "pid_alive", lambda pid: False)
    assert mgr.health_tick()[0]["restart_skipped"]
    assert hub.get_lease(pid) is None
    assert not (mgr.profile_dir(pid) / "lease.json").exists()


def test_reused_port_other_environment_cannot_be_closed_or_saved(scene, monkeypatch):
    pid, hub, calls = scene
    mgr.start(pid)
    monkeypatch.setattr(engines, "browser_cmdline", lambda pid: "chrome --user-data-dir=/other/udd")
    monkeypatch.setattr(launcher, "remember_open_tabs", lambda p: calls.append("remember") or {})
    monkeypatch.setattr(engines, "close_via_cdp", lambda port: calls.append("close"))
    mgr.stop(pid)
    assert calls == ["spawn"]
    assert not hub.get_lease(pid)


def test_failed_stop_does_not_release_live_window(scene, monkeypatch):
    pid, hub, calls = scene
    mgr.start(pid)
    with monkeypatch.context() as stalled:
        stalled.setattr(engines, "terminate", lambda *_a, **_kw: "still-running")
        with pytest.raises(mgr.ProfileError) as exc:
            mgr.stop(pid)
        assert exc.value.code == "STATE_CONFLICT"
        assert hub.get_lease(pid) and "run" in ProfileLease.current(mgr.profile_dir(pid)).holds
        assert mgr.get_profile(pid)["pid"] == 123456
    mgr.stop(pid)
    assert not hub.get_lease(pid)


def test_rebuild_rejects_sibling_or_renamed_directory(scene, monkeypatch):
    from zw_core import gateway

    pid, _, calls = scene
    mgr._update(pid, state="running", pid=123456, cdp_port=31022)
    monkeypatch.setattr(engines, "probe", lambda port: True)
    monkeypatch.setattr(engines, "browser_cmdline",
                        lambda ignored: f'chrome "--user-data-dir={mgr.udd_path(pid)}-copy"')
    monkeypatch.setattr(mgr, "reap_orphan_browsers", lambda: {"killed": []})
    assert mgr.rebuild_gateway_routes()["restored"] == []
    assert gateway.ROUTER.get(pid) is None
    assert not calls


def test_desktop_stays_available_if_leased_window_will_not_stop(scene, monkeypatch):
    from types import SimpleNamespace
    from zw_core.client import LocalCore

    pid, hub, _ = scene
    mgr.start(pid)
    core = LocalCore()
    server = core.server = SimpleNamespace(should_exit=False)
    with monkeypatch.context() as stalled:
        stalled.setattr(engines, "terminate", lambda *_a, **_kw: "still-running")
        core.stop()
        assert core.server is server and not server.should_exit
        assert "关闭" in core.error
        assert hub.get_lease(pid)
    core.stop()
    assert server.should_exit and core.server is None
    assert not hub.get_lease(pid)
