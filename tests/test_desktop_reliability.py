"""Windows 桌面端必须保护正在使用的服务与配置。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os

import pytest

from zw_core import client, config, db


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("ZW_CLIENT_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ZW_ROOT", str(tmp_path / "live"))
    monkeypatch.setenv("ZW_HOST", "127.0.0.1")
    monkeypatch.setenv("ZW_PORT", "18473")
    monkeypatch.setenv("ZW_ENGINE_AUTO_INSTALL", "false")
    monkeypatch.setenv("ZW_SHELL_ENABLED", "false")
    config.reset_settings()
    db.reset_db()
    yield tmp_path
    db.reset_db()
    config.reset_settings()


def test_database_published_only_after_ready_and_matches_directory(desktop, monkeypatch):
    import threading

    initial = db.Database.init_schema
    started = threading.Event()
    release = threading.Event()

    def blocked(database):
        started.set()
        assert release.wait(5)
        initial(database)

    monkeypatch.setattr(db.Database, "init_schema", blocked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(db.get_db)
        try:
            assert started.wait(5)
            second = pool.submit(db.get_db)
            assert db._db is None
        finally:
            release.set()
        current = first.result()
        assert current is second.result()
        assert current.get_setting("schema_version") == str(db.SCHEMA_VERSION)

    monkeypatch.setenv("ZW_ROOT", str(desktop / "separate"))
    config.reset_settings()
    assert db.get_db().path == config.get_settings().db_path != current.path


def test_selftest_does_not_touch_live_database_identity_or_port(desktop, monkeypatch):
    import subprocess
    from zw_core.services import manager, proc

    run = proc.run_hidden
    probes = []

    def isolated_probe(cmd, **kwargs):
        # 这个入口也调用 Windows 的 icacls 来保护配置文件。只核对自检子进程。
        if "--selftest-probe" in cmd:
            probes.append(cmd)
            assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["capture_output"]
        return run(cmd, **kwargs)

    monkeypatch.setattr(proc, "run_hidden", isolated_probe)
    client.save_config({"device_id": "zwd_regression_test", "custom": "keep"})
    contents = client.config_path().read_bytes()
    settings = config.get_settings()
    database = db.get_db()
    original = {k: v for k, v in os.environ.items() if k.startswith("ZW_")}
    stopped = []
    monkeypatch.setattr(manager, "stop_leased_browsers", lambda: stopped.append(True))
    assert client.selftest(show_dialog=False) == 0
    assert len(probes) == 1 and not stopped
    assert config.get_settings() is settings and db.get_db() is database
    assert {k: v for k, v in os.environ.items() if k.startswith("ZW_")} == original
    assert client.config_path().read_bytes() == contents
    report = (client.config_dir() / "selftest.txt").read_text(encoding="utf-8")
    assert "全部" in report and "zwd_regression" not in report


def test_selftest_before_first_launch_does_not_enroll(desktop):
    assert client.selftest(show_dialog=False) == 0
    assert not client.config_path().exists()
    assert not (desktop / "live").exists()


def test_simultaneous_config_updates_preserve_first_identity(desktop):
    with ThreadPoolExecutor(max_workers=5) as workers:
        ids = list(workers.map(lambda _: client.ensure_device_id(), range(8)))
        list(workers.map(lambda i: client.update_config({f"setting_{i}": i}), range(8)))
    current = json.loads(client.config_path().read_text(encoding="utf-8"))
    assert len(set(ids)) == 1 and current["device_id"] == ids[0]
    assert all(current[f"setting_{i}"] == i for i in range(8))


def test_unreadable_config_is_not_replaced_by_new_identity(desktop, monkeypatch):
    client.save_config({"device_id": "zwd_keep_inaccessible"})
    original = client.config_path()
    read = type(original).read_text

    def block(path, *args, **kwargs):
        if path == original:
            raise PermissionError("busy")
        return read(path, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(type(original), "read_text", block)
        with pytest.raises(PermissionError):
            client.ensure_device_id()
    assert client.ensure_device_id() == "zwd_keep_inaccessible"


@pytest.mark.parametrize("address", ["https://", "file://host", "box:0", "host name", "x:y@host",
                                     "localhost:8700?token=private", "999.0.0.1", "bad:99999"])
def test_invalid_server_address_rejected(address):
    assert not client.normalize_server(address)


def test_bracketed_ipv6_and_panel_paste():
    assert client.normalize_server("[::1]:8700") == "http://[::1]:8700"
    assert client.normalize_server("http://host:8700/panel/") == "http://host:8700"


@pytest.mark.parametrize("response, expected", [
    ({"ok": True, "device": {"status": "pending"}}, "pending"),
    ({"ok": True, "device": {"status": "rejected"}}, "rejected"),
    ({"ok": False, "code": "DEVICE_REVOKED"}, "revoked"),
    ({"ok": True, "device": {"status": "active"}}, "active"),
    ({"ok": True, "device": {"status": "unknown"}}, "error"),
    ({"ok": True}, "error"),
])
def test_enrollment_is_not_approved_by_http_status(response, expected):
    assert client.enrollment_state(response) == expected


def test_profile_pagination_keeps_order_and_does_not_search_credentials():
    pytest.importorskip("tkinter")
    from zw_core.gui_profiles import profile_page

    profiles = [{"id": str(i), "name": f"演示 {i}", "note": "Order Fulfilment",
                 "state": "running" if i % 2 else "stopped", "group_name": "测试",
                 "proxy": "private-proxy"} for i in range(184)]
    rows, count, index, pages = profile_page(profiles, "ORDER 测试", True, 10)
    assert count == 92 and index == 4 and pages == 5
    assert rows == profiles[161::2]
    assert profile_page(profiles, "private", False, 0) == ([], 0, 0, 1)
    assert profile_page(profiles[:20], "", False, 1)[2:] == (0, 1)
    assert "zwd_my_secret" not in client.mask_device_id("zwd_my_secret")


def test_desktop_permissions_do_not_follow_a_changed_server(desktop):
    client.save_config({"server": "example.test", "shell_enabled": True, "other": True})
    assert client.saved_shell_access("http://example.test:8700")
    assert not client.saved_shell_access("https://example.test:8700")
    assert not client.saved_shell_access("another.test")
    client.save_connection("http://another.test:8700", "", False)
    assert not client.saved_shell_access("another.test")
    assert client.load_config()["other"]
