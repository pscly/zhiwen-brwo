"""仅供 GitHub 托管 Windows runner，实装、覆盖升级、成品自检与卸载。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path


def main():
    if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("ZW_SMOKE_RUNNER") != "github-hosted":
        raise SystemExit("只允许在 GitHub 托管 Windows runner 上执行")
    import winreg

    local = Path(os.environ["LOCALAPPDATA"])
    home = local / "zhiwen-client"
    app = Path(os.environ["RUNNER_TEMP"]) / "ZhiwenClient"
    binary = app / "zhiwen-client.exe"
    portable = Path("dist/zhiwen-client.exe")
    setup = Path("dist/zhiwen-client-Windows-x64-setup.exe").resolve()
    version = os.environ["ZW_RELEASE_VERSION"]
    env = dict(os.environ, ZW_CLIENT_HOME=str(home), ZW_ROOT=str(app.parent / "zw-smoke-data"),
               ZW_HOST="127.0.0.1", ZW_ENGINE_AUTO_INSTALL="false")
    flags = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
    if app.exists():
        raise RuntimeError("意外的旧安装目录")
    home.mkdir(parents=True, exist_ok=True)
    config = home / "client.json"
    choice = {"shell_enabled": False, "device_id": "zwd_github_test_fixture", "server": "http://127.0.0.1:8700"}
    assert not config.exists(), "首次安装要求空配置"
    for upgrade, stage in enumerate(("全新安装", "同版本覆盖安装")):
        if upgrade:
            config.write_text(json.dumps(choice), encoding="utf-8")
        subprocess.run([str(setup), *flags, "/CURRENTUSER", "/NOLAUNCH=1", f"/DIR={app}"],
                       check=True, timeout=120, env=env)
        assert binary.is_file(), "安装路径异常"
        assert hashlib.file_digest(binary.open("rb"), "sha256").digest() == hashlib.file_digest(portable.open("rb"), "sha256").digest()
        assert not (home / ".install_defaults.json").exists(), "安装器写入了远程执行授权"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            try:
                winreg.QueryValueEx(key, "ZhiwenClient")
            except FileNotFoundError:
                pass
            else:
                raise RuntimeError("未经选择就写入了开机自启")
        report = home / "selftest.txt"
        report.unlink(missing_ok=True)
        subprocess.run([str(binary), "--selftest"], check=True, timeout=120, env=env)
        lines = report.read_text(encoding="utf-8").splitlines()
        assert f"  OK    zw_core 导入: {version}" in lines and not any("FAIL" in line for line in lines)
        current = json.loads(config.read_text(encoding="utf-8"))
        if upgrade:
            assert all(current.get(k) == v for k, v in choice.items()), "用户配置被覆盖"
        else:
            assert not current.get("shell_enabled"), "首次安装不应启用远程执行"
            for cmd, expected in (("diagnose", "离线诊断"), ("engine", "引擎目录")):
                out = home / f"{cmd}.txt"
                out.unlink(missing_ok=True)
                subprocess.run([str(binary), cmd], check=True, timeout=90, env=env)
                assert expected in out.read_text(encoding="utf-8"), f"{cmd} 未写出报告"
        print(f"{stage}及已安装程序自检通过 {version}")
    marker = app / "user-file.txt"
    marker.write_text("keep")
    subprocess.run([str(app / "unins000.exe"), *flags], check=True, timeout=120)
    assert not binary.exists() and config.exists() and marker.read_text() == "keep"
    print("卸载后保留配置，程序已移除")


if __name__ == "__main__":
    main()
