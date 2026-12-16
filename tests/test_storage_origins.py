"""站点来源、离线导入及独立 Chromium 存储回归。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from zw_core import config, db
from zw_core.services import cookies as ck
from zw_core.services import manager as mgr


def test_origins_prioritize_pages_and_handle_cdp_enums():
    pages = [
        {"url": "https://Shop.example.test:443/cart?key=test#hash"},
        {"url": "https://shop.example.test/login"},
        {"url": "http://localhost:9876/"},
        {"url": "https://no-cookies.test/"},
        {"url": "chrome-extension://id/settings"},
        {"url": "about:blank"},
        {"url": "https://bad.test:no-port"},
        {"url": "https://name:pw@bad.test/"},
    ]
    cookies = [
        {"domain": ".Example.Test", "sourceScheme": "Secure", "sourcePort": 443},
        {"domain": "example.test", "sourceScheme": "NonSecure", "sourcePort": 80},
        {"domain": "example.test", "sourceScheme": "Secure", "sourcePort": 8443},
        {"domain": "old.test", "sourceScheme": "Unset", "sourcePort": -1},
        {"domain": ".old.test"},
        {"domain": "old.test", "sourceScheme": "http", "sourcePort": 99999},
        {"domain": "::1", "sourceScheme": "NonSecure", "sourcePort": 8080},
        {"domain": "bad.test/path"},
        {"domain": ""},
    ]
    assert ck._storage_origins(pages, cookies) == [
        "https://shop.example.test", "http://localhost:9876", "https://no-cookies.test",
        "https://example.test", "http://example.test", "https://example.test:8443",
        "https://old.test", "http://old.test", "http://[::1]:8080",
    ]


def test_limit_applies_after_dedup_and_validation():
    pages = [{"url": "about:blank"}] * 40 + [{"url": "https://first.test/path"}] * 40
    origins = ck._storage_origins(pages, [{"domain": f"{n}.test"} for n in range(60)])
    assert len(origins) == 30
    assert origins[0] == "https://first.test"
    assert origins[-1] == "https://28.test"


def test_redirect_cannot_receive_storage_and_page_is_closed():
    cdp = Mock()
    cdp.attach = AsyncMock()
    replies = {
        "Target.createTarget": {"targetId": "temp"},
        "Page.navigate": {"loaderId": "L"},
        "Page.getFrameTree": {"frameTree": {"frame": {
            "loaderId": "L", "securityOrigin": "https://other.test",
        }}},
    }
    cdp.call = AsyncMock(side_effect=lambda method, *a, **kw: replies.get(method, {}))
    result = ck.run(ck._load_storage(cdp, {
        "http://example.test": {"abc": "123"}, "https://legacy.test": {"__error__": "旧快照读取失败"},
    }))
    assert all("error" in item for item in result.values())
    calls = [c.args[0] for c in cdp.call.await_args_list]
    assert calls.index("Fetch.enable") < calls.index("Page.navigate")
    assert calls.count("Page.navigate") == 1
    assert "DOMStorage.setDOMStorageItem" not in calls
    assert calls[-1] == "Target.closeTarget"
    assert cdp.call.await_args.args[1] == {"targetId": "temp"}


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.setenv("ZW_ROOT", str(tmp_path))
    monkeypatch.setenv("ZW_ENGINE_AUTO_INSTALL", "false")
    monkeypatch.setenv("ZW_OPEN_DETECT_ON_START", "false")
    config.reset_settings()
    db.reset_db()
    try:
        yield mgr.create_profile({"name": "站点测试"})
    finally:
        config.reset_settings()
        db.reset_db()


def test_empty_cookie_export_import_and_start_stop(profile, monkeypatch):
    pid = profile["id"]
    payload = {"https://only.test": {"文字": "值"}}
    monkeypatch.setattr(mgr, "local_ws", lambda p: "ws://local")
    monkeypatch.setattr(ck, "dump_cookies_sync", lambda ws: [])
    monkeypatch.setattr(ck, "list_targets", AsyncMock(return_value=[{"url": "https://only.test/a"}]))
    dump = Mock(return_value=payload)
    monkeypatch.setattr(ck, "dump_storage_sync", dump)
    blob, _ = mgr.export_profile(pid, password="fixture-only")
    dump.assert_called_once_with("ws://local", ["https://only.test"])
    start, stop = Mock(), Mock()
    monkeypatch.setattr(mgr, "start", start)
    monkeypatch.setattr(mgr, "stop", stop)
    monkeypatch.setattr(ck, "load_cookies_sync", Mock(side_effect=AssertionError("不应清空 Cookie")))
    load = Mock(return_value={"https://only.test": {"written": 1}})
    monkeypatch.setattr(ck, "load_storage_sync", load)
    out = mgr.import_profile(blob, password="fixture-only")
    assert out["profile"]["name"] == profile["name"]
    assert out["cookie_report"]["storage"] == load.return_value
    start.assert_called_once_with(pid)
    stop.assert_called_once_with(pid)
    load.assert_called_once_with("ws://local", payload)


def test_import_does_not_replace_profile_with_same_suffix(profile):
    base = profile["name"]
    other = mgr.create_profile({"name": base + "-123456"})
    incoming = mgr.create_profile({"name": base}, profile_id="123456789abcdef")
    assert incoming["name"] == base + "-123456-2"
    assert mgr.get_profile(other["id"])["name"] == other["name"]


def test_incomplete_capture_stops_export(profile, monkeypatch):
    monkeypatch.setattr(mgr, "local_ws", lambda p: "ws://local")
    monkeypatch.setattr(ck, "dump_cookies_sync", lambda ws: [{"domain": "bad.test"}])
    monkeypatch.setattr(ck, "list_targets", AsyncMock(return_value=[{"url": "https://good.test"}]))
    monkeypatch.setattr(ck, "dump_storage_sync", lambda ws, origins: {
        "https://good.test": {"k": "v"}, "https://bad.test": {"__error__": "raw-error"},
    })
    with pytest.raises(mgr.ProfileError) as exc:
        mgr.export_profile(profile["id"], password="fixture-only")
    assert exc.value.code == "SYNC_CAPTURE_FAILED"
    assert "raw-error" not in str(exc.value)


def test_offline_storage_in_isolated_chrome(tmp_path):
    """Windows CI 直接使用预装 Chrome。独立目录和虚构域名，无需外网。"""
    chrome = os.environ.get("ZW_STORAGE_TEST_CHROME")
    if not chrome and sys.platform == "win32":
        for base in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            path = Path(os.environ.get(base, "")) / "Google/Chrome/Application/chrome.exe"
            if path.is_file():
                chrome = str(path)
                break
    if not chrome:
        pytest.skip("没有可用的测试 Chrome")
    # macOS 的临时目录也会触发系统钥匙串的初始化，无界面模式可能在首个导航前一直等待。
    # 仅隔离测试用的临时进程使用模拟钥匙串，不改变真实用户或 Windows 的存储方式。
    test_flags = ["--use-mock-keychain"] if sys.platform == "darwin" else []
    proc = subprocess.Popen([
        chrome, *test_flags, "--headless=new", f"--user-data-dir={tmp_path}", "--remote-debugging-address=127.0.0.1",
        "--remote-debugging-port=0", "--disable-extensions", "--no-first-run", "--no-default-browser-check",
        "--disable-background-networking", "--disable-sync", "--host-resolver-rules=MAP * ~NOTFOUND",
        "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = tmp_path / "DevToolsActivePort"
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and proc.poll() is None:
            if port_file.is_file() and len(port_file.read_text().splitlines()) == 2:
                break
            time.sleep(.1)
        port, path = port_file.read_text().splitlines()
        ws = f"ws://127.0.0.1:{port}{path}"
        original = ck.run(ck.list_targets(ws))
        data = {
            "https://example.test": {"中文": "甲", "__proto__": "值"},
            "http://example.test": {"中文": "乙"},
            "https://other.test:8443": {"中文": "丙"},
        }
        result = ck.load_storage_sync(ws, data)
        assert result == {o: {"written": len(kv)} for o, kv in data.items()}
        assert ck.snapshot_storage_sync(ws, [
            {"domain": "example.test", "sourceScheme": "Secure"},
            {"domain": "example.test", "sourceScheme": "NonSecure"},
            {"domain": "other.test", "sourceScheme": "Secure", "sourcePort": 8443},
        ]) == data
        assert {(t["targetId"], t["url"]) for t in ck.run(ck.list_targets(ws))} == {
            (t["targetId"], t["url"]) for t in original
        }
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=10)


def test_same_name_concurrent_creates_never_replace(profile, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from zw_core.services import engines

    gate = threading.Barrier(2)

    def delayed(settings):
        gate.wait(timeout=8)
        raise engines.EngineError("ENGINE_NOT_FOUND", "无内核")

    monkeypatch.setattr(engines, "find_chrome", delayed)

    def create(_):
        try:
            return mgr.create_profile({"name": "并发同名"})["id"]
        except mgr.ProfileError as exc:
            assert exc.code == "NAME_TAKEN"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pid for pid in pool.map(create, range(2)) if pid]
    assert results == [mgr.get_profile("并发同名")["id"]]
