"""真实 Tk 窗口、临时 Core 和模拟的 Hub 响应。禁止连接真实服务器或使用个人配置。"""
from __future__ import annotations

import contextlib
import logging
import os
import secrets
import socket
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from unittest.mock import patch

import httpx


def walk(w):
    for child in w.winfo_children():
        yield child
        yield from walk(child)


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("通过   " + message, flush=True)


def hold_preferred_port(held, span):
    """留住首选端口模拟占用，先确认同组回退端口空闲。"""
    # 端口 0 通常分配到动态端口区。相邻端口会被其他测试的出站连接消耗，
    # 甚至来不及交给本机服务。测试只在回环上尝试绑定，不连接其他服务。
    for _ in range(32):
        base = 25000 + secrets.randbelow(6000 // span) * span
        try:
            with contextlib.ExitStack() as checks:
                for port in range(base + 1, base + span):
                    sock = checks.enter_context(socket.socket())
                    sock.bind(("127.0.0.1", port))
                held.bind(("127.0.0.1", base))
        except OSError:
            continue
        return base
    raise RuntimeError("桌面测试找不到空闲的连续回环端口")


def main():
    # 脚本通常从工作目录执行。切走可避免用户自定义 .env 覆盖临时服务。
    for key in list(os.environ):
        if key.startswith("ZW_"):
            del os.environ[key]
    with tempfile.TemporaryDirectory(prefix="zw-desktop-") as tmp, contextlib.chdir(tmp), socket.socket() as held:
        os.environ.update(ZW_CLIENT_HOME=str(Path(tmp) / "client"), ZW_ROOT=str(Path(tmp) / "data"),
                          ZW_HOST="127.0.0.1", ZW_SHELL_ENABLED="false",
                          ZW_ENGINE_AUTO_INSTALL="false", ZW_OPEN_DETECT_ON_START="false")
        from zw_core import gui, client, gui_profiles as gp

        port = hold_preferred_port(held, client.LocalCore.PORT_SCAN)
        os.environ["ZW_PORT"] = str(port)
        real_mainloop = tk.Tk.mainloop
        started, enrollments, opened, dialogs, errors, clocks = [], [], [], [], [], []
        release = threading.Event()
        modal = lambda title, detail, **kw: dialogs.append(title)
        profiles = [{"name": f"测试环境 {i:03d}", "id": f"test-{i}", "state": "running" if i % 2 else "stopped",
                     "note": f"备注 {i}", "group_name": f"小组 {i % 3}"} for i in range(184)]

        def probe(base):
            started.append(base)
            if len(started) == 1:
                return {"ok": False}
            if len(started) == 2:
                release.wait(15)
            return {"ok": True, "token_required": len(started) == 3}

        def enroll(base, device_id, token, **kwargs):
            enrollments.append((base, token))
            status = ["rejected", "pending", "active"][min(2, len(enrollments) - 1)]
            return {"ok": True, "device": {"status": status}, "heartbeat_seconds": 60}

        def drive(root):
            def visible():
                return [w for w in walk(root) if w.winfo_ismapped()]

            def text_of(w):
                return str(w.cget("text")) if "text" in w.keys() else ""

            def button(name):
                for w in visible():
                    if isinstance(w, ttk.Button) and text_of(w) == name:
                        return w
                raise AssertionError(f"找不到按钮 {name}（窗口 {root.winfo_geometry()}）")

            def shown(text):
                return any(text_of(w) == text for w in visible())

            def click(text):
                widget = button(text)
                assert not widget.instate(["disabled"]), f"{text} 不可点"
                widget.invoke()

            def flow():
                yield "首次打开", lambda: shown("服务器未连接")
                check(started == ["http://192.168.3.5:8700"], "首次自动尝试默认地址，失败时可编辑")
                entry = next(w for w in visible() if isinstance(w, ttk.Entry))
                entry.delete(0, "end")
                entry.insert(0, "127.0.0.1:1")
                click("连接并开始")
                yield "旧地址", lambda: shown("取消连接") and len(started) == 2
                click("取消连接")
                click("连接并开始")
                # Windows 上状态文本会比 pack 布局先更新，等输入框真正可编辑。
                def token_ready():
                    return shown("需要对接码") and any(
                        isinstance(w, ttk.Entry) and w is not entry and w.winfo_height() > 10
                        and not w.instate(["disabled"]) for w in visible()
                    )

                yield "显示对接码输入框", token_ready
                check(len(enrollments) == 0, "未填对接码前不提交机器码")
                token = next(w for w in visible() if isinstance(w, ttk.Entry) and w != entry)
                root.geometry("760x585")
                root.update_idletasks()
                check(button("连接并开始").winfo_height() > 15, "较小窗口的连接按钮完整可点")
                token.insert(0, "fixture")
                click("连接并开始")
                yield "拒绝", lambda: shown("设备未获授权")
                check(not opened, "HTTP 成功但设备被拒时保持在连接页")
                entry.delete(0, "end")
                entry.insert(0, "127.0.0.1:2")
                release.set()
                click("连接并开始")
                yield "等待审核", lambda: shown("等待服务器授权") and bool(opened)
                check(len(enrollments) == 2 and enrollments[-1][1] == "", "取消后的旧请求失效，换地址不带旧对接码")
                check(button("远程执行：已关闭").instate(["disabled"]), "待授权时不能启用远程执行")
                yield "自动授权", lambda: shown("已连接")
                check(len(opened) == 1, "授权后不重复打开控制台")
                target = opened[0]
                check(target != f"http://127.0.0.1:{port}" and target.startswith("http://127.0.0.1:"),
                      "端口回退后使用实际端口")
                check(httpx.get(target + "/healthz", trust_env=False).json()["ok"], "本机服务真实可用")
                panel = next(w for w in visible() if isinstance(w, gp.ProfilePanel))
                yield "加载列表", lambda: len(panel.inner.winfo_children()) == 20
                check(panel.canvas.winfo_height() > 65, "小屏幕可见环境列表")
                click("下一页")
                root.update_idletasks()
                check(panel.page == 1 and shown("测试环境 020"), "184 个环境分批显示")
                panel.search.insert(0, "备注 183")
                yield "查找", lambda: shown("测试环境 183")
                check(len(panel.inner.winfo_children()) == 1, "可按备注搜索并返回第一页")
                panel.clear_search()
                yield "重置", lambda: len(panel.inner.winfo_children()) == 20
                first = client.config_path().read_bytes()
                click("自检")
                yield "独立自检", lambda: "自检结果" in dialogs
                check(client.config_path().read_bytes() == first, "自检期间配置原样保留")
                check(httpx.get(target + "/healthz", trust_env=False).json()["ok"], "自检不影响在线服务")
                click("重连")
                yield "重连", lambda: shown("已连接") and len(enrollments) == 4
                check(len(opened) == 1 and client.config_path().read_bytes() == first,
                      "重连保留本机服务，不打开重复页面")
                click("断开")
                yield "断开", lambda: shown("未连接")
                check(not client.LocalCore(port=int(target.rsplit(":", 1)[1])).is_running(),
                      "主动断开后本机服务正常退出")
                check(not any(client.load_config()["device_id"] in text_of(w) for w in visible()),
                      "界面未暴露完整机器码")
                check(not [d for d in dialogs if d not in ("自检结果", "缺少中文字体")], "没有意外弹窗")
                click("退出")
                yield "退出", lambda: False

            generator = flow()
            pending = None

            def handle_error(_kind, value, _tb):
                errors.append(value.with_traceback(_tb))
                root.destroy()

            def tick():
                nonlocal pending
                clocks.append(time.monotonic())
                # 先完成 Tk 的待处理布局，再核对新页的控件及尺寸。
                root.update_idletasks()
                if pending is None or pending[1]():
                    name, predicate = next(generator)
                    pending = name, predicate, time.monotonic() + (95 if name == "独立自检" else 28)
                elif time.monotonic() > pending[2]:
                    sizes = [(type(w).__name__, w.winfo_ismapped(), w.winfo_geometry())
                             for w in walk(root) if isinstance(w, (ttk.Entry, gp.ProfilePanel))]
                    states = ("连接中…", "设备未获授权", "等待服务器授权", "已连接",
                              "本机服务启动失败", "连接出错", "连接超时", "服务器未连接")
                    phase = next((label for label in states if shown(label)), "未知")
                    raise RuntimeError(f"界面等待超时 {pending[0]}，状态 {phase}，注册 {len(enrollments)} 次，"
                                       f"打开控制台 {len(opened)} 次，窗口 {root.winfo_geometry()}，布局 {sizes}")
                root.after(75, tick)

            root.report_callback_exception = handle_error
            root.after(80, tick)
            real_mainloop(root)

        with (patch.object(tk.Tk, "mainloop", drive), patch.object(gui, "probe_server", probe),
              patch.object(gui, "enroll", enroll), patch.object(gui, "_tray_available", lambda: False),
              patch.object(client, "heartbeat", lambda *a, **k: {"ok": True}),
              patch.object(gui.webbrowser, "open", lambda url: opened.append(url) or True),
              patch.object(messagebox, "askyesno", lambda *args, **kw: True),
              patch.object(messagebox, "showwarning", modal), patch.object(messagebox, "showerror", modal),
              patch.object(messagebox, "showinfo", modal),
              patch.object(gp.CoreApi, "list_profiles", lambda self: (True, {"profiles": profiles}, None))):
            try:
                rc = gui.run_gui()
            finally:
                release.set()
                # 独立脚本在解释器退出前清理临时目录，Windows 不允许清理打开的日志。
                logging.shutdown()
        if errors:
            raise errors[0]
        check(rc == 0 and len(clocks) > 4, "工作台完整退出")
        gaps = [b - a for a, b in zip(clocks, clocks[1:])]
        print(f"界面轮询样本 {len(clocks)}，最大间隔 {max(gaps):.2f} 秒")


if __name__ == "__main__":
    main()
