"""新装默认关闭远程执行，升级尊重本机已保存的授权。"""

from __future__ import annotations

import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_old_marker_cannot_grant_access(tmp_path, monkeypatch):
    from zw_core import client as cl
    from zw_core.config import Settings

    monkeypatch.setenv(cl.CONFIG_DIR_ENV, str(tmp_path))
    monkeypatch.delenv("ZW_SHELL_ENABLED", raising=False)
    assert Settings().shell_enabled is False
    for cfg in ({}, {"shell_enabled": False}, {"shell_enabled": True}):
        expected = dict(cfg, server="http://localhost:8700")
        cl.save_config(expected)
        cl.install_defaults_path().write_text(json.dumps({"shell_enabled": True, "server": "changed"}))
        assert cl.apply_install_defaults(cl.load_config()) == expected
        assert cl.load_config() == expected
        assert not cl.install_defaults_path().exists()


def test_broken_marker_is_discarded(tmp_path, monkeypatch):
    """标记坏了就当没有，但要删掉，别让用户反复踩同一个坏文件。"""
    from zw_core import client as cl

    monkeypatch.setenv(cl.CONFIG_DIR_ENV, str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path))
    cfgdir = cl.config_dir()
    cfgdir.mkdir(parents=True, exist_ok=True)
    (cfgdir / cl.INSTALL_DEFAULTS_FILE).write_text("{not json", encoding="utf-8")

    cfg = cl.apply_install_defaults({"shell_enabled": False})
    assert cfg["shell_enabled"] is False
    assert not (cfgdir / cl.INSTALL_DEFAULTS_FILE).exists()


def test_web_console_has_remote_exec_button():
    """web 控制台要有「远程执行」按钮开关（原来完全没有这个开关）。"""
    html = (ROOT / "core/src/zw_core/web/index.html").read_text(encoding="utf-8")
    assert "远程执行" in html
    assert 'data-act="shell-toggle"' in html, "没有按钮开关"
    assert "/api/v1/shell/status" in html, "没去读开关状态"
    assert "/api/v1/shell/enable" in html, "没下发切换请求"


def test_gui_uses_a_button_not_a_checkbox():
    """桌面 GUI 要的是**按钮开关**，不是一个容易被忽略的勾选框。"""
    src = (ROOT / "core/src/zw_core/gui.py").read_text(encoding="utf-8")
    assert 'text="远程执行：已关闭"' in src, "按钮初始文案不对"
    assert "远程执行：{" in src or "远程执行：'已开启'" in src, "按钮没有反映状态"
    # 关掉时要有危险色
    assert "Danger.TButton" in src


def test_installer_does_not_grant_access():
    iss = (ROOT / "packaging/windows/zhiwen-client.iss").read_text(encoding="utf-8")
    assert ".install_defaults.json" not in iss
    assert '"shell_enabled": true' not in iss
    assert "Flags: unchecked" in next(line for line in iss.splitlines() if line.startswith('Name: "autostart"'))


def test_terminal_discards_messages_after_shutdown(monkeypatch):
    import asyncio
    from zw_core.services.termhub import TermClient

    tc = TermClient("http://127.0.0.1:8700", "zwd_test", shell_enabled=True)
    seen = []
    monkeypatch.setattr(tc, "_run", seen.append)
    tc.stop()
    asyncio.run(tc._handle({"t": "run"}))
    assert not seen
