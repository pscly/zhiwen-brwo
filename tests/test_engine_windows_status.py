"""Windows 内核安装、回滚和 GUI/API 检测状态的回归。"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from zw_core import api, config, db, gui, mcp_server
from zw_core.services import engines, enginesrc, extprobe, proc


@pytest.fixture
def win(tmp_path, monkeypatch):
    monkeypatch.setattr(enginesrc, "IS_WIN", True)
    monkeypatch.setattr(enginesrc, "_progress", enginesrc.Progress())
    monkeypatch.setattr(engines, "IS_WIN", True)
    monkeypatch.setenv("ZW_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("ZW_HUB_URL", "")
    monkeypatch.setenv("ZW_ADMIN_TOKEN", "test")
    monkeypatch.setenv("ZW_CHROME_BIN", "")
    monkeypatch.setenv("ZW_ENGINE_DIR", str(tmp_path / "engines"))
    monkeypatch.setenv("ZW_ENGINE_POLICY", "ungoogled")
    monkeypatch.setenv("ZW_ENGINE_AUTO_INSTALL", "true")
    config.reset_settings()
    db.reset_db()
    try:
        yield config.get_settings()
    finally:
        config.reset_settings()
        db.reset_db()


def test_windows_never_executes_download_to_read_version(win, monkeypatch):
    path = win.engine_dir / "张 三's [test]" / "ungoogled-150.0.1.1" / "chrome.exe"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"test")
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        assert cmd[0] == "powershell" and "--version" not in cmd
        assert kwargs["env"]["ZW_VERSION_FILE"] == str(path)
        assert str(path) not in " ".join(cmd)
        return SimpleNamespace(stdout="157.0.2.1\n", returncode=0)

    monkeypatch.setattr(proc, "run_hidden", run)
    assert enginesrc._engine_version(path) == "157.0.2.1"
    assert len(calls) == 1
    # 目录名里的版本号不能掩盖 PE 文件读取失败
    monkeypatch.setattr(proc, "run_hidden", lambda *a, **k: SimpleNamespace(stdout="", returncode=1))
    assert not enginesrc._engine_version(path)


@pytest.mark.skipif(sys.platform != "win32", reason="真实 Windows 文件版本资源由 GitHub Windows runner 读取")
def test_windows_real_version_resource(win):
    assert enginesrc._engine_version(Path(sys.executable))


@pytest.mark.parametrize("failure", ["none", "broken", "in_use", "publish", "restore"])
def test_rename_after_validation_preserves_previous(win, monkeypatch, failure):
    root = win.engine_dir
    tag = "ungoogled-150.0.1.1"
    target = root / tag
    target.mkdir()
    (target / "chrome.exe").write_bytes(b"previous")
    arc = root.parent / "test.zip"
    with zipfile.ZipFile(arc, "w") as zf:
        zf.writestr("release/chrome.exe", b"new")
        zf.writestr("release/chrome.dll", b"companion")

    def version(path):
        assert (target / "chrome.exe").read_bytes() == b"previous"
        assert path.read_bytes() == b"new"
        return "" if failure == "broken" else "150.0.1.1"

    real_rename = Path.rename

    def rename(src, dst):
        if failure == "in_use" and src == target:
            raise PermissionError("locked")
        if failure in ("publish", "restore") and src.name == "release":
            raise PermissionError("publish")
        if failure == "restore" and src.name == "previous":
            raise PermissionError("restore")
        return real_rename(src, dst)

    monkeypatch.setattr(enginesrc, "_engine_version", version)
    monkeypatch.setattr(Path, "rename", rename)
    kwargs = dict(kind="zip", binary="chrome.exe", engine_dir=root, version_tag=tag)
    if failure == "none":
        path = enginesrc.install_archive(arc, **kwargs)
        assert path == target / "chrome.exe"
        assert path.read_bytes() == b"new"
        assert (path.parent / "chrome.dll").is_file()
        assert engines.find_chrome(win) == path
    else:
        with pytest.raises(enginesrc.EngineSourceError) as err:
            enginesrc.install_archive(arc, **kwargs)
        if failure == "restore":
            backups = list(root.parent.glob(".zw-engine-*/previous"))
            assert len(backups) == 1 and str(backups[0]) in str(err.value)
            assert (backups[0] / "chrome.exe").read_bytes() == b"previous"
            assert enginesrc._existing(root) is None
            return
        assert (target / "chrome.exe").read_bytes() == b"previous"
    assert not list(root.parent.glob(".zw-engine-*"))


def test_nonmatching_chrome_does_not_block_install(win, monkeypatch):
    chrome = win.engine_dir / "official" / "chrome.exe"
    chrome.parent.mkdir()
    chrome.touch()
    monkeypatch.setattr(enginesrc, "start_background", lambda **kw: {"started": True})
    assert engines.prepare_engine_async(win)["started"]
    win.chrome_bin = str(chrome)
    assert not engines.prepare_engine_async(win)["started"]


@pytest.mark.parametrize("folder,expected", [
    ("fingerprint-chromium-155.2.3.4", "fingerprint-chromium"),
    ("ungoogled-155.2.3.4", "ungoogled-chromium"),
    ("my-fingerprint-tests", ""),
])
def test_engine_name_does_not_confirm_support(win, folder, expected, monkeypatch):
    path = win.engine_dir / "fingerprint-chromium" / folder / "chrome.exe"
    path.parent.mkdir(parents=True)
    path.touch()
    win.chrome_bin = str(path)
    monkeypatch.setattr(engines, "engine_version", lambda _: "155.2.3.4")
    monkeypatch.setattr(extprobe, "peek", lambda _: {"loadable": True})
    with TestClient(api.build_app(), headers={"Authorization": "Bearer test"}) as client:
        eng = client.get("/api/v1/engine").json()["data"]
        assert eng["family_hint"] == expected and eng["engine_source"] == "ZW_CHROME_BIN"
        assert eng["fingerprint_supported"] is None
        assert eng["extensions_loadable"] is True and not eng["probe_pending"]
        primary, note = gui._engine_labels(eng)
        assert primary == "可加载扩展" and "未验证" in note
        assert (expected or "未知") in note
        assert client.get("/readyz").json()["data"]["engine"]["fingerprint_supported"] is None
        for doc in (client.post("/api/v1/maintenance/doctor").json()["data"], mcp_server._doctor({})):
            fp = next(c for c in doc["checks"] if c["项"] == "指纹内核")
            assert fp["ok"] is None and "未验证" in fp["详情"]
            assert doc["all_ok"] == all(c["ok"] is not False for c in doc["checks"])


def test_engine_status_unknown_and_pending(win, monkeypatch):
    path = win.engine_dir / "ungoogled-155.0.1.1" / "chrome.exe"
    path.parent.mkdir()
    path.touch()
    monkeypatch.setattr(extprobe, "peek", lambda _: {"loadable": None})
    with TestClient(api.build_app(), headers={"Authorization": "Bearer test"}) as client:
        eng = client.get("/api/v1/engine").json()["data"]
        assert eng["extensions_loadable"] is None and not eng["probe_pending"]
        assert gui._engine_labels(eng)[0] == "未检测"
        monkeypatch.setattr(extprobe, "peek", lambda _: None)
        monkeypatch.setattr(extprobe, "probe_async", lambda _: True)
        eng = client.get("/api/v1/engine").json()["data"]
        assert eng["extensions_loadable"] is None and eng["probe_pending"]
        assert gui._engine_labels(eng)[0] == "检测中"
        path.unlink()
        eng = client.get("/api/v1/engine").json()["data"]
        assert not eng["path"] and not eng["probe_pending"]
        assert gui._engine_labels(eng)[0] == "缺失"


def test_background_probe_coalesces_polls_and_retries_later(win, monkeypatch):
    pending = []
    b = win.engine_dir / "chrome.exe"
    b.touch()
    monkeypatch.setattr(extprobe, "_retry_after", {})
    monkeypatch.setattr(extprobe, "_probing", set())
    monkeypatch.setattr(extprobe, "probe", lambda *a, **k: {"loadable": None})
    monkeypatch.setattr(extprobe.threading, "Thread",
                        lambda target, **k: SimpleNamespace(start=lambda: pending.append(target)))
    assert extprobe.probe_async(b) and extprobe.probe_async(b)
    assert len(pending) == 1
    pending.pop()()
    assert not extprobe.probe_async(b) and not pending
    # 二进制变化后，旧版本的失败不应继续阻止检测
    b.write_bytes(b"new version")
    assert extprobe.probe_async(b) and len(pending) == 1
    pending.pop()()


def test_redownload_uses_newest_managed_windows_engine(win):
    paths = []
    for tag in ("155.0.99.1-1", "155.0.100.1-1", "155.0.100.1-10"):
        path = win.engine_dir / f"ungoogled-{tag}" / "chrome.exe"
        path.parent.mkdir()
        path.touch()
        paths.append(path)
    assert enginesrc._existing(win.engine_dir) == engines.find_chrome(win) == paths[-1]
    win.chrome_bin = str(paths[0])
    assert engines.find_chrome(win) == paths[0]


def test_local_cdp_checks_ignore_system_proxy(monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: (
            {"webSocketDebuggerUrl": "ws://127.0.0.1:23456/fake"} if len(calls) == 1 else {}
        ))

    monkeypatch.setattr(engines.httpx, "get", get)
    assert engines.wait_ready(23456, timeout=1)[0].endswith("/fake")
    assert engines.probe(23456)
    assert not engines.close_via_cdp(23456)
    assert len(calls) == 3
    assert all(url == "http://127.0.0.1:23456/json/version" and kw["trust_env"] is False
               for url, kw in calls)


@pytest.mark.parametrize("version_response", [None, {"Browser": "test"}])
def test_incomplete_probe_does_not_record_false(win, monkeypatch, version_response):
    path = win.engine_dir / "chrome.exe"
    path.touch()
    monkeypatch.setattr(extprobe, "_start_page_server", lambda: (None, 12345))
    monkeypatch.setattr(proc, "popen_hidden", lambda *a, **kw: None)
    monkeypatch.setattr(extprobe, "_wait_json",
                        lambda url, timeout: version_response if url.endswith("/version") else [])
    assert extprobe.probe(path, use_cache=False)["loadable"] is None
    assert extprobe.peek(path) is None
