"""仅供 GitHub 托管 Windows runner，实装、覆盖升级、成品自检与卸载。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import re
import secrets
import socket
import time

from pathlib import Path

import httpx


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_until(check, reason, timeout=75):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            if result := check():
                return result
        except (httpx.TransportError, OSError):
            pass
        time.sleep(0.3)
    raise AssertionError(reason)


def check_e2e_report(report):
    """只展示检查项和代码位置。CI 不能照抄调用参数、服务响应或异常内容。"""
    summary = re.search(r"^通过 (\d+) 项，失败 (\d+) 项，跳过 (\d+) 项$", report.stdout, re.M)
    for line in report.stdout.splitlines():
        if line.lstrip().startswith(("❌", "⚠")):
            print(line.partition(" — ")[0])
    if summary:
        print(summary[0])
    if report.returncode or not summary or int(summary[1]) < 70 or int(summary[2]):
        def last(pattern, output):
            matches = re.findall(pattern, output, re.M)
            return matches[-1] if matches else "?"

        phase = last(r"^== (\d+(?:\.\d+)*)\. ", report.stdout)
        frame = last(r'File "[^"\r\n]*e2e-check\.py", line (\d+)', report.stderr)
        kind = last(r"^([a-zA-Z_]\w{0,48}(?:Error|Exception)):", report.stderr)
        raise AssertionError(f"安装版端到端验收未通过，退出码 {report.returncode}，"
                             f"阶段 {phase}，e2e-check.py 第 {frame} 行，异常类型 {kind}")
    assert "✅ 推送" in report.stdout and "✅ 错主密码" in report.stdout, "成品未实测同步"


def live_desktop(binary, portable, env, config, version):
    """实装后的桌面入口连接临时 Hub。仅操作本次启动的测试窗口。"""
    import ctypes
    from ctypes import wintypes

    user = ctypes.WinDLL("user32", use_last_error=True)
    user.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user.FindWindowW.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

    def owner(hwnd):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    hub_port = available_port()
    root = config.parent.parent / "zw-runner-local-hub"
    base = f"http://127.0.0.1:{hub_port}"
    server = subprocess.Popen(
        [sys.executable, "-m", "zw_hub.main"],
        env=dict(env, ZW_DATA_DIR=str(root), ZW_HUB_HOST="127.0.0.1", ZW_HUB_PORT=str(hub_port),
                 ZW_DEVICE_AUTO_APPROVE="true", ZW_PANEL_PASSWORD=secrets.token_hex(20)))
    app = None
    try:
        with httpx.Client(timeout=4, trust_env=False) as http:
            wait_until(lambda: http.get(base + "/readyz").is_success, "临时 Hub 未就绪")
            port = available_port()
            local = f"http://127.0.0.1:{port}"
            fixture = json.loads(config.read_text(encoding="utf-8"))
            fixture.update(server=base, minimize_on_close=False, open_console_on_start=False)
            config.write_text(json.dumps(fixture), encoding="utf-8")
            chrome = next((path for folder in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
                           if (path := Path(os.environ[folder]) / "Google/Chrome/Application/chrome.exe").is_file()), None)
            assert chrome, "测试机缺少 Chrome"
            client_env = dict(env, ZW_PORT=str(port), ZW_CORE=local, ZW_CHROME_BIN=str(chrome),
                              ZW_ENGINE_POLICY="any", ZW_OPEN_DETECT_ON_START="false",
                              ZW_CHROME_EXTRA_ARGS="--headless=new --disable-background-networking --no-proxy-server",
                              ZW_SYNC_PASSWORD=secrets.token_hex(24), ZW_ADMIN_TOKEN=secrets.token_hex(24))
            app = subprocess.Popen([str(binary)], env=client_env)
            hwnd = wait_until(lambda: user.FindWindowW(None, "知纹 · 客户端"), "安装版工作台未出现")
            wait_until(lambda: http.get(local + "/healthz").is_success, "安装版未连接并启动本机服务")
            assert http.get(local + "/api/v1/meta").json()["data"]["version"] == version
            assert http.get(local + "/api/v1/stats").json()["data"]["shell_enabled"] is False
            response = http.post(local + "/api/v1/profiles", json={"name": "新装验收", "sync_enabled": False})
            assert response.json()["ok"], "成品不能新建环境"
            assert len(http.get(local + "/api/v1/profiles").json()["data"]["profiles"]) == 1
            assert "知纹" in http.get(local + "/").text
            print("成品工作台、临时 Hub 注册、本机页面和创建环境通过")
            # 第二份客户端只应唤回已有窗口。运行中自检不改配置或重启本机服务。
            before = config.read_bytes()
            subprocess.run([str(portable)], check=True, timeout=60, env=env)
            subprocess.run([str(binary), "--selftest"], check=True, timeout=120, env=env)
            assert config.read_bytes() == before
            assert app.poll() is None and http.get(local + "/healthz").is_success
            assert user.FindWindowW(None, "知纹 · 客户端") == hwnd
            assert len(http.get(local + "/api/v1/profiles").json()["data"]["profiles"]) == 1
            print("重复启动与运行中独立自检通过")
            # 只针对刚安装到临时目录的程序和独立 Hub。不要把测试请求、密钥或会话内容输出到 CI 日志。
            if not Path(os.environ.get("TMPDIR", "/tmp")).is_dir():
                print("无预设 TMPDIR 或 /tmp，使用系统临时目录实测扩展安装")
            report = subprocess.run(
                [sys.executable, "scripts/e2e-check.py"], env=client_env, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=360)
            check_e2e_report(report)
            assert http.get(local + "/api/v1/stats").json()["data"]["running"] == 0
            assert len(http.get(local + "/api/v1/profiles").json()["data"]["profiles"]) == 1
            print("Windows 成品已实测真实浏览器、开关窗口、数据导入导出和跨机推送")
            # PyInstaller 单文件有引导进程，确认窗口和确认框归属同一个子进程。
            window_pid = owner(hwnd)
            assert window_pid and user.PostMessageW(hwnd, 0x0010, 0, 0)
            prompt = wait_until(lambda: user.FindWindowW("#32770", "退出客户端"), "缺少退出确认", timeout=15)
            assert owner(prompt) == window_pid
            assert user.PostMessageW(prompt, 0x0111, 6, 0)
            assert app.wait(timeout=40) == 0
            print("工作台通过用户确认正常退出")
    finally:
        if app and app.poll() is None:
            # 仅限本次 GitHub 测试创建且仍存活的子进程树。
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(app.pid)], check=False, timeout=15)
        server.terminate()
        server.wait(timeout=20)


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
    baseline = Path(os.environ["RUNNER_TEMP"]) / "baseline-0842.exe"
    assert digest(baseline) == "0aa4fbd33d1bc6d5ea9e3ba1cf7c7164f30fc0511659514992ebaeaa409ab985"
    choice = {"shell_enabled": False, "device_id": "zwd_github_test_fixture", "server": "http://127.0.0.1:8700",
              "open_console_on_start": False, "unknown_setting": "保留用户选择"}
    assert not config.exists(), "首次安装要求空配置"
    registry = r"Software\Microsoft\Windows\CurrentVersion\Run"
    launch = f'"{binary}"'
    legacy = local / "Programs" / "知纹客户端"
    marker = app / "user-file.txt"

    def install(path):
        subprocess.run([str(path), *flags, "/CURRENTUSER", "/NOLAUNCH=1", f"/DIR={app}"],
                       check=True, timeout=120, env=env)

    # 覆盖安装可以分配另一个 uninsNNN 文件名。以 Windows「已安装的应用」中的入口为准。
    uninstall_key = (r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
                     r"\{8A4F2C31-7D5E-4B62-9E08-1B5A6F3D2C74}_is1")

    def registered_uninstaller():
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, uninstall_key, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            target = winreg.QueryValueEx(key, "UninstallString")[0]
            installed_version = winreg.QueryValueEx(key, "DisplayVersion")[0]
        uninstaller = Path(target.strip().strip('"'))
        assert installed_version == version, f"卸载项版本不匹配 {installed_version}"
        assert uninstaller.resolve().parent == app.resolve(), "卸载项不指向本轮测试目录"
        assert re.fullmatch(r"unins[0-9]+\.exe", uninstaller.name, re.I), "卸载入口文件名异常"
        assert uninstaller.is_file() and uninstaller.with_suffix(".dat").is_file(), (
            "卸载项缺失", uninstaller.name, [path.name for path in app.glob("unins*")])
        return uninstaller

    def uninstall():
        target = registered_uninstaller()
        print(f"从 Windows 登记项卸载 {target.name}", flush=True)
        subprocess.run([str(target), *flags], check=True, timeout=120)
        wait_until(lambda: not binary.exists() and not target.exists(), "卸载后程序仍存在")
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, uninstall_key, 0,
                                winreg.KEY_READ | winreg.KEY_WOW64_64KEY):
                raise AssertionError("卸载后仍保留已安装的应用登记项")
        except FileNotFoundError:
            pass

    def check_install(upgrade, autostart):
        print(f"应用卸载项已登记 {registered_uninstaller().name}", flush=True)
        assert binary.is_file() and digest(binary) == digest(portable), "实际落盘的程序与发行文件不一致"
        assert not (home / ".install_defaults.json").exists(), "安装器写入了远程执行授权"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry) as key:
            try:
                run_value = winreg.QueryValueEx(key, "ZhiwenClient")[0]
            except FileNotFoundError:
                run_value = None
            assert run_value == (launch if autostart else None), "开机自启被错误修改"
        report = home / "selftest.txt"
        report.unlink(missing_ok=True)
        subprocess.run([str(binary), "--selftest"], check=True, timeout=120, env=env)
        lines = report.read_text(encoding="utf-8").splitlines()
        assert f"  OK    zw_core 导入: {version}" in lines and not any("FAIL" in line for line in lines)
        if upgrade:
            assert config.read_bytes() == json.dumps(choice).encode(), "用户配置被覆盖"
        else:
            assert not config.exists(), "自检不得提前创建设备身份或远程执行设置"
            for cmd, expected in (("diagnose", "离线诊断"), ("engine", "引擎目录")):
                out = home / f"{cmd}.txt"
                out.unlink(missing_ok=True)
                subprocess.run([str(binary), cmd], check=True, timeout=90, env=env)
                assert expected in out.read_text(encoding="utf-8"), f"{cmd} 未写出报告"

    install(setup)
    check_install(False, False)
    print(f"全新安装通过 {version}")
    uninstall()
    install(baseline)
    assert digest(binary) == "07bbd94022cd917416cadae08d7a5c13465b1d05b46275c3db4f7a4ad1bb2b9f"
    config.write_text(json.dumps(choice), encoding="utf-8")
    legacy.mkdir(exist_ok=True, parents=True)
    previous = legacy / "keep.txt"
    previous.write_text("keep")
    marker.write_text("keep")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry) as key:
        winreg.SetValueEx(key, "ZhiwenClient", 0, winreg.REG_SZ, launch)
    install(setup)
    check_install(True, True)
    assert previous.read_text() == marker.read_text() == "keep"
    print(f"0.8.42 → {version} 升级通过，保留旧目录中的个人文件、机器码和开机自启选择")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry) as key:
        winreg.DeleteValue(key, "ZhiwenClient")
    install(setup)
    check_install(True, False)
    print(f"{version} 同版本覆盖安装通过，保留已关闭的自启选择")
    live_desktop(binary, portable.resolve(), env, config, version)
    before = config.read_bytes()
    uninstall()
    assert config.read_bytes() == before and marker.read_text() == previous.read_text() == "keep"
    print("卸载后保留配置及个人文件，程序已移除")


if __name__ == "__main__":
    main()
