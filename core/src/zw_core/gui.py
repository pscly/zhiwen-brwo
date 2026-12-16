"""知纹 Windows 工作台。连接和服务生命周期在后台串行处理，界面只接收当前会话的结果。"""

from __future__ import annotations

import sys
from pathlib import Path
import threading
import time
import webbrowser
from typing import Any

from zw_core import __version__
from zw_core.client import (
    APP_NAME,
    DEFAULT_SERVER,
    MONO_FAMILY,
    cjk_font_missing,
    Heartbeat,
    LocalCore,
    _resolve_core_port,
    apply_install_defaults,
    autostart_enabled,
    enroll,
    enrollment_state,
    mask_device_id,
    ensure_device_id,
    load_config,
    normalize_server,
    pick_mono_font,
    pick_ui_font,
    probe_server,
    update_config,
    save_connection,
    selftest,
    set_autostart,
)

# Windows 成品带托盘支持；源码版未安装可选组件时保留任务栏最小化。
_TRAY_AVAILABLE: bool | None = None


def _engine_labels(eng: dict[str, Any]) -> tuple[str, str]:
    """主卡显示扩展实测，第二行说明选择策略、名称线索与验证边界。"""
    if not eng:
        return "—", ""
    d = eng.get("download") or {}
    if d.get("state") in ("resolving", "downloading", "extracting", "verifying"):
        return f"下载 {d.get('percent', 0)}%", "内核正在准备，完成后会自动刷新。"
    if not eng.get("path"):
        if d.get("state") == "error":
            return "安装失败", "请在控制台的「运维」页查看内核安装错误。"
        return "缺失", "可在控制台的「运维」页下载安装内核。"
    loadable = eng.get("extensions_loadable")
    status = ("可加载扩展" if loadable is True else "不加载扩展" if loadable is False else
              "检测中" if eng.get("probe_pending") else "未检测")
    return status, (f"内核策略 {eng.get('policy') or '—'}    "
                    f"按名称识别 {eng.get('family_hint') or '未知'}    指纹参数未验证")


def _tray_available() -> bool:
    global _TRAY_AVAILABLE
    if _TRAY_AVAILABLE is None:
        try:
            import pystray  # noqa: F401
            from PIL import Image  # noqa: F401

            _TRAY_AVAILABLE = True
        except Exception:
            _TRAY_AVAILABLE = False
    return _TRAY_AVAILABLE


def _make_icon_image(size: int = 64) -> Any:
    """生成托盘图标（不依赖外部图片文件）。

    画一个圆角方块 + "知"字的简化图形。没有 PIL 时返回 None（调用方会降级）。
    """
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = max(2, size // 16)
    d.rounded_rectangle([pad, pad, size - pad, size - pad], radius=size // 5, fill=(68, 100, 220, 255))
    # 两条折线组成的 "Z" 形（和网页 favicon 一致，比画中文字体可靠）
    w = max(2, size // 10)
    left, right = size * 0.3, size * 0.7
    top, bottom = size * 0.3, size * 0.7
    d.line([(left, top), (right, top)], fill="white", width=w)
    d.line([(right, top), (left, bottom)], fill="white", width=w)
    d.line([(left, bottom), (right, bottom)], fill="white", width=w)
    d.rectangle([right-w/2, bottom-w/2, right+w/2, bottom+w/2], fill="#53e1bf")
    return img


# ── 颜色与字体 ────────────────────────────────────────────
BG = "#0c1221"
CARD = "#151f33"
CARD2 = "#21304a"
INK = "#f2f6ff"
DIM = "#b9c8e1"
FAINT = "#98adc9"
ACC = "#4464dc"
OK = "#53e1bf"
WARN = "#ffd087"
BAD = "#ff999e"
LINE = "#324460"


def _build_style(tk: Any, ttk: Any) -> dict[str, Any]:
    """配置 ttk 样式，返回字体字典。"""
    body = pick_ui_font(tk._default_root, 10)
    small = pick_ui_font(tk._default_root, 9)
    tiny = pick_ui_font(tk._default_root, 9)
    title = pick_ui_font(tk._default_root, 14, bold=True)
    bold = pick_ui_font(tk._default_root, 10, bold=True)
    big = pick_ui_font(tk._default_root, 15, bold=True)

    style = ttk.Style(tk._default_root)
    try:
        style.theme_use("clam")
    except Exception:
        pass

    style.configure("TFrame", background=BG)
    style.configure("Card.TFrame", background=CARD)
    style.configure("TLabel", background=BG, foreground=INK, font=body, padding=(0, 2))
    style.configure("Dim.TLabel", background=BG, foreground=DIM, font=small, padding=(0, 1))
    style.configure("Faint.TLabel", background=BG, foreground=FAINT, font=tiny, padding=(0, 1))
    style.configure("H.TLabel", background=BG, foreground=INK, font=title, padding=(0, 3))
    style.configure("Big.TLabel", background=CARD, foreground=INK, font=big, padding=(0, 1))
    style.configure("CardDim.TLabel", background=CARD, foreground=DIM, font=small, padding=(0, 1))
    style.configure("CardInk.TLabel", background=CARD, foreground=INK, font=body, padding=(0, 1))
    style.configure("TSeparator", background=LINE)
    style.configure("TEntry", fieldbackground="#0c1629", foreground=INK, insertcolor=INK,
                    lightcolor=LINE, darkcolor=LINE, bordercolor=LINE, padding=(8, 3), font=body)
    style.map("TEntry", bordercolor=[("focus", "#8ea6ff")],
              fieldbackground=[("disabled", CARD2)], foreground=[("disabled", DIM)])
    style.configure("Accent.TButton", background=ACC, foreground="#ffffff", borderwidth=0,
                    font=bold, padding=(14, 8))
    style.map("Accent.TButton",
              background=[("active", "#3657c9"), ("disabled", "#2b323e")],
              foreground=[("disabled", "#707a89")])
    style.configure("TButton", background=CARD2, foreground=INK, borderwidth=0,
                    font=body, padding=(11, 7))
    style.map("TButton", background=[("active", "#252b36")])
    style.configure("Ghost.TButton", background=BG, foreground=DIM, borderwidth=0,
                    font=small, padding=(8, 5))
    style.map("Ghost.TButton", background=[("active", CARD)], foreground=[("active", INK)])
    style.configure("TCheckbutton", background=BG, foreground=DIM, font=small,
                    indicatorbackground=CARD2, indicatorforeground=OK)
    style.map("TCheckbutton", background=[("active", BG)], foreground=[("active", INK)])

    # ── 环境 / 日志面板用的样式 ──
    # 这两块塞在 640 宽的 tab 里，默认按钮的 padding（11,7）太占地，
    # 一行里放"名称 + 徽章 + 分组 + 启动 + 删除"会挤爆；所以单独一套小号样式。
    style.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(0, 2, 0, 0))
    style.configure("TNotebook.Tab", background=BG, foreground=DIM, borderwidth=0,
                    font=small, padding=(14, 5))
    style.map("TNotebook.Tab",
              background=[("selected", CARD)],
              foreground=[("selected", INK), ("active", INK)])
    style.configure("Tiny.TButton", background=CARD2, foreground=INK, borderwidth=0,
                    font=tiny, padding=(9, 4))
    style.map("Tiny.TButton",
              background=[("active", "#31456b"), ("disabled", "#1a1f27")],
              foreground=[("disabled", "#5d6675")])
    style.configure("TinyAccent.TButton", background=ACC, foreground="#ffffff", borderwidth=0,
                    font=tiny, padding=(10, 4))
    style.map("TinyAccent.TButton",
              background=[("active", "#3657c9"), ("disabled", "#2b323e")],
              foreground=[("disabled", "#707a89")])
    style.configure("Danger.TButton", background="#3a1f24", foreground=BAD, borderwidth=0,
                    font=tiny, padding=(9, 4))
    style.map("Danger.TButton", background=[("active", "#4a262c")],
              foreground=[("active", "#ff9a9a")])
    # 日志面板里的勾选框落在卡片底色上，不能沿用 BG 底色的 TCheckbutton
    style.configure("Card.TCheckbutton", background=CARD, foreground=DIM, font=small,
                    indicatorbackground="#0c1629", indicatorforeground=ACC)
    style.map("Card.TCheckbutton", background=[("active", CARD)], foreground=[("active", INK)])
    return {"body": body, "small": small, "tiny": tiny, "title": title, "bold": bold,
            "big": big, "mono": MONO_FAMILY}


def _watchdog_decision(*, core_on: bool, healing: bool, alive: bool,
                       misses: int) -> tuple[str, int]:
    """core 看护的判定（纯函数，好测）。

    返回 `(动作, 新的连续失败次数)`，动作是：

    - `"skip"`：还没连过服务器，或正在重启中 → 什么都不做
    - `"ok"`：core 活着 → 清零计数
    - `"wait"`：这次不通，但还没到"连续两次" → 再等一轮
    - `"heal"`：连续两次不通 → 该重启了

    ## 为什么单独抽出来

    原来这段判定写在 `run_gui()` 的闭包里，**只能靠读源码字符串来"测试"**——
    那种测试只能防手滑删除，证明不了"连续两次才重启"这个关键约束真的成立。

    抽成纯函数后，可以直接喂各种状态组合去验行为。
    """
    if not core_on or healing:
        return "skip", misses
    if alive:
        return "ok", 0
    misses = int(misses) + 1
    if misses < 2:
        return "wait", misses
    return "heal", misses


# 与安装器 AppMutex 一致。只约束桌面入口，自检、诊断和命令行仍可单独运行。
_WINDOWS_MUTEX = "ZhiwenClient.Desktop.8A4F2C31"
_DESKTOP_HANDLE = None


def _already_open() -> bool:
    """在同一 Windows 会话中，双击第二次只唤回已有工作台。"""
    global _DESKTOP_HANDLE
    if sys.platform != "win32" or _DESKTOP_HANDLE is not None:
        return False
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel.CreateMutexW(None, False, _WINDOWS_MUTEX)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
        _DESKTOP_HANDLE = handle
        return False
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user.FindWindowW.restype = wintypes.HWND
    user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user.SetForegroundWindow.argtypes = [wintypes.HWND]
    window = user.FindWindowW(None, f"{APP_NAME} · 客户端")
    if window:
        user.ShowWindow(window, 9)  # SW_RESTORE
        user.SetForegroundWindow(window)
    return True


def run_gui() -> int:  # noqa: C901  界面装配本来就长，硬拆反而更难读
    """启动图形界面。没有 tkinter 时退回命令行引导，而不是直接崩。"""
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except Exception as exc:  # noqa: BLE001
        print(f"这台机器上的 Python 没有 tkinter（{exc}），改用命令行模式。")
        return run_cli()

    # 环境列表与日志面板在 gui_profiles 里。它自己也会 import tkinter，
    # 所以只能放在"确认 tkinter 可用"之后再导入 —— 否则没装 tkinter 的机器
    # 连命令行兜底模式都进不去（导入期就炸了）。
    from zw_core.gui_profiles import CoreApi, LogPanel, ProfilePanel, Theme

    if _already_open():
        return 0
    root = tk.Tk()
    try:
        cfg = apply_install_defaults(load_config())
    except OSError:
        messagebox.showerror(APP_NAME, "暂时不能读取本机配置，已保留原机器码。请检查配置目录权限，稍后重试。")
        root.destroy()
        return 1
    core = LocalCore(port=_resolve_core_port(cfg))
    core.desktop_heartbeat = True
    service_lock = threading.Lock()
    tk._default_root = root
    root.title(f"{APP_NAME} · 客户端")
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        icon_path = Path(sys._MEIPASS) / "zhiwen.ico"
        if icon_path.is_file():
            root.iconbitmap(default=str(icon_path))
    # 高度按屏幕算：1366×768 的笔记本上 720 再加标题栏，底部按钮会被任务栏吃掉，
    # 所以封顶在"屏幕高 - 110"。下限 600 保证环境列表至少能看到几行。
    screen_h, screen_w = root.winfo_screenheight(), root.winfo_screenwidth()
    win_h = max(480, min(790, screen_h - 88))
    win_w = max(600, min(940, screen_w - 64))
    root.geometry(f"{win_w}x{win_h}")
    root.minsize(min(720, win_w), min(580, win_h))
    root.configure(bg=BG)

    global MONO_FAMILY
    MONO_FAMILY = pick_mono_font(root)
    fonts = _build_style(tk, ttk)

    if cjk_font_missing():
        # 没有中文字体时界面会一片空白。必须在 stderr 与界面两处都说清楚，
        # 否则用户只会觉得"程序坏了"。
        msg = ("这台机器上找不到任何能显示中文的字体，界面文字会是空白。\n"
               "请安装一个中文字体后重启客户端：\n"
               "  Ubuntu/Debian: sudo apt install fonts-wqy-zenhei fonts-noto-cjk\n"
               "  CentOS/Fedora: sudo dnf install wqy-zenhei-fonts google-noto-sans-cjk-fonts\n"
               "  Arch:          sudo pacman -S wqy-zenhei noto-fonts-cjk")
        print(msg, file=sys.stderr)
        try:
            from tkinter import messagebox as _mb

            root.after(200, lambda: _mb.showwarning("缺少中文字体", msg))
        except Exception:
            pass

    # ── 状态 ────────────────────────────────────────────
    state: dict[str, Any] = {
        "phase": "idle",          # idle | connecting | connected | revoked | error
        "base": cfg.get("server") or "",
        "device_id": "",
        "connect_seq": 0,
        "cancel": threading.Event(),
        "auto": True,
        "stopping": False,
        "shell_seq": 0,
        "heartbeat": None,        # Heartbeat 实例
        "core_on": False,
        "events": [],             # [(ts, text, level)]
    }
    # 默认填 3.5：装好双击就能连，不用先填地址。
    # 用户明确要求"默认打开直接就尝试连接 3.5，连不上再提醒是否修改"。
    server_var = tk.StringVar(value=cfg.get("server") or DEFAULT_SERVER)
    token_var = tk.StringVar(value=cfg.get("token") or "")
    addr_hint = tk.StringVar(value="")
    status_text = tk.StringVar(value="未连接")
    env_total = tk.StringVar(value="—")
    env_running = tk.StringVar(value="—")
    port_used = tk.StringVar(value="—")
    disk_used = tk.StringVar(value="—")
    # 内核：能不能加载扩展直接决定"插件是否会生效"，必须让用户在客户端里就看到。
    # 以前 `engine` 这个值从本机取到了却没展示（收集了没人用）。
    engine_text = tk.StringVar(value="—")
    engine_note = tk.StringVar(value="")

    def log(text: str, level: str = "info") -> None:
        stamp = time.strftime("%H:%M:%S")
        state["events"].append((stamp, text, level))
        del state["events"][:-200]          # 只留最近 200 条
        render_events()
        # 同时写一份到 stdout：GUI 程序在 Windows 上没有控制台，这里不会打扰用户，
        # 但从命令行启动、或排障时（`zw client > log.txt`）能看到完整时间线。
        try:
            if sys.stdout is not None:
                print(f"[{stamp}] {text}", flush=True)
        except (AttributeError, ValueError, OSError):
            pass

    # ── 顶部栏 ──────────────────────────────────────────
    header = ttk.Frame(root, padding=(20, 14, 20, 8))
    header.pack(fill="x")
    mark = tk.Canvas(header, width=34, height=34, bg=BG, bd=0, highlightthickness=0)
    mark.pack(side="left", padx=(0, 10))
    mark.create_polygon(1, 9, 9, 1, 33, 1, 33, 25, 25, 33, 1, 33, fill=ACC)
    mark.create_line(9, 10, 24, 10, 10, 24, 25, 24, fill=INK, width=3, joinstyle="round")
    mark.create_rectangle(23, 20, 28, 25, fill=OK, outline="")
    ttk.Label(header, text=f"{APP_NAME}  浏览器工作台", style="H.TLabel").pack(side="left")
    ttk.Label(header, text=f"v{__version__}", style="Faint.TLabel").pack(side="left", padx=(8, 0))
    hb_text = tk.StringVar(value="")
    hb_label = tk.Label(header, textvariable=hb_text, bg=BG, fg=FAINT, font=fonts["tiny"])
    hb_label.pack(side="right", padx=(12, 0))
    badge = tk.Label(header, textvariable=status_text, bg=CARD2, fg=FAINT, font=fonts["bold"], padx=12, pady=4)
    badge.pack(side="right")

    ttk.Separator(root, orient="horizontal").pack(fill="x", padx=20)

    # ── 主体（两种形态：首次配置 / 已连接）───────────────
    body = ttk.Frame(root, padding=(20, 14))
    body.pack(fill="both", expand=True)

    # ① 首次配置区
    setup = ttk.Frame(body)
    ttk.Label(setup, text="连接同步中心", style="H.TLabel").pack(anchor="w", pady=(0, 4))
    ttk.Label(setup, text="启动时会自动连接上次使用的地址。新电脑需要先在服务器面板允许接入。",
              style="Dim.TLabel").pack(anchor="w", pady=(0, 12))

    srv_card = ttk.Frame(setup, style="Card.TFrame", padding=(14, 8))
    srv_card.pack(fill="x")
    ttk.Label(srv_card, text="服务器地址", style="CardDim.TLabel").pack(anchor="w")
    srv_entry = ttk.Entry(srv_card, textvariable=server_var, font=(MONO_FAMILY, 11))
    srv_entry.pack(fill="x", pady=(5, 0), ipady=3)
    hint_label = tk.Label(srv_card, textvariable=addr_hint, bg=CARD, fg=DIM, font=fonts["small"],
                          anchor="w", justify="left", wraplength=620)
    hint_label.pack(anchor="w", fill="x", pady=(7, 0))
    srv_card.bind("<Configure>", lambda e: hint_label.configure(wraplength=max(260, e.width - 36)))
    addr_hint.set("正在读取本机配置…")

    tok_card = ttk.Frame(setup, style="Card.TFrame", padding=(14, 8))
    ttk.Label(tok_card, text="对接码（这台服务器要求时填写）", style="CardDim.TLabel").pack(anchor="w")
    tok_entry = ttk.Entry(tok_card, textvariable=token_var, show="•", font=(MONO_FAMILY, 11))
    tok_entry.pack(fill="x", pady=(5, 0), ipady=4)

    # 这台电脑的标识：让用户能一眼把"本机"和服务器面板里的记录对上
    id_card = ttk.Frame(setup, style="Card.TFrame", padding=(14, 8))
    id_card.pack(fill="x", pady=(10, 0))
    id_row = ttk.Frame(id_card, style="Card.TFrame")
    id_row.pack(fill="x")
    ttk.Label(id_row, text="这台电脑的机器码", style="CardDim.TLabel").pack(side="left")
    ttk.Button(id_row, text="复制", style="Ghost.TButton",
               command=lambda: copy_from_setup()).pack(side="right")
    id_label = tk.Label(id_row, text="准备中…", bg=CARD, fg=INK, font=(MONO_FAMILY, 10))
    id_label.pack(side="left", padx=12)
    ttk.Label(id_card, text="只显示末六位。完整机器码可用于访问本机服务，请勿公开分享。",
              style="CardDim.TLabel").pack(anchor="w")

    def copy_from_setup() -> None:
        if not state.get("device_id"):
            return
        try:
            root.clipboard_clear()
            root.clipboard_append(state["device_id"])
            addr_hint.set("机器码已复制到剪贴板")
        except Exception:
            addr_hint.set("无法访问剪贴板，请稍后再试")

    setup_btns = ttk.Frame(setup)
    setup_btns.pack(fill="x", pady=(10, 0), before=id_card)
    connect_btn = ttk.Button(setup_btns, text="连接并开始", style="Accent.TButton")
    connect_btn.pack(side="right")
    connect_btn.state(["disabled"])
    cancel_btn = ttk.Button(setup_btns, text="取消连接", command=lambda: cancel_connect())
    defaults_btn = ttk.Button(setup_btns, text="恢复默认地址", style="Ghost.TButton",
                              command=lambda: server_var.set(DEFAULT_SERVER))
    defaults_btn.pack(side="left")

    # ② 已连接区
    main = ttk.Frame(body)

    # 连接信息卡
    conn_card = ttk.Frame(main, style="Card.TFrame", padding=(14, 8))
    conn_card.pack(fill="x")
    row1 = ttk.Frame(conn_card, style="Card.TFrame")
    row1.pack(fill="x")
    ttk.Label(row1, text="服务器", style="CardDim.TLabel").pack(side="left")
    conn_server = tk.Label(row1, text="—", bg=CARD, fg=INK, font=(MONO_FAMILY, 10))
    conn_server.configure(width=1, anchor="w")
    conn_server.pack(side="left", fill="x", expand=True, padx=(8, 0))
    disconnect_btn = ttk.Button(row1, text="断开", style="Tiny.TButton", command=lambda: disconnect())
    disconnect_btn.pack(side="right")
    reconnect_btn = ttk.Button(row1, text="重连", style="Tiny.TButton", command=lambda: reconnect())
    reconnect_btn.pack(side="right", padx=(0, 6))
    ttk.Button(row1, text="复制机器码", style="Tiny.TButton",
               command=lambda: copy_device()).pack(side="right", padx=(0, 6))
    conn_dev = tk.Label(row1, text="—", bg=CARD, fg=DIM, font=(MONO_FAMILY, 9))
    conn_dev.pack(side="right", padx=(0, 8))
    banner = tk.Label(conn_card, text="", bg=CARD, fg=WARN, font=fonts["small"], anchor="w",
                      justify="left", wraplength=640)

    stat_card = ttk.Frame(main, style="Card.TFrame", padding=(14, 9))
    stat_card.pack(fill="x", pady=(10, 0))
    grid = ttk.Frame(stat_card, style="Card.TFrame")
    grid.pack(fill="x")
    for i, (label, var) in enumerate((("环境", env_total), ("运行中", env_running),
                                      ("端口占用", port_used), ("磁盘", disk_used),
                                      ("内核", engine_text))):
        cell = ttk.Frame(grid, style="Card.TFrame")
        grid.columnconfigure(i, weight=1)
        cell.grid(row=0, column=i, sticky="w", padx=(0, 6))
        ttk.Label(cell, textvariable=var, style="Big.TLabel").pack(anchor="w")
        ttk.Label(cell, text=label, style="CardDim.TLabel").pack(anchor="w")
    ttk.Label(stat_card, textvariable=engine_note, style="CardDim.TLabel").pack(anchor="w", pady=(5, 0))

    # ── 环境 / 日志（两块本地面板）───────────────────────
    # 为什么用 Notebook 而不是继续往下堆：640 宽的单栏里，环境列表与日志
    # 都是"要多行才看得清"的东西，硬堆会让两块都只剩一条缝。
    # 分 tab 之后每一块都能拿到完整的剩余高度。
    tabs = ttk.Notebook(main)
    tabs.pack(fill="both", expand=True, pady=(10, 0))

    api = CoreApi(port=core.live_port)
    theme = Theme(bg=BG, card=CARD, card2=CARD2, ink=INK, dim=DIM, faint=FAINT,
                  acc=ACC, ok=OK, warn=WARN, bad=BAD, line=LINE)

    def diag_context() -> dict[str, Any]:
        """「复制诊断信息」要的那几个值（版本/设备号/服务地址/端口）。"""
        return {
            "version": __version__,
            "device_id": mask_device_id(state.get("device_id") or ""),
            "server": state.get("base") or "",
            "core_port": core.live_port,
        }

    def core_ready() -> bool:
        """自动刷新前的门槛：本机服务没起来就别去打接口。

        本机 core 是"连上服务器之后才起"的，而 tick 从第 1.2 秒就开始跑；
        没有这道判断，每次启动都会先记一条"连不上本机服务"，看着像故障。
        用户手动点刷新/切 tab 时**不走**这个判断（那是他的明确意图）。
        """
        return bool(state.get("core_on"))

    profiles_panel = ProfilePanel(tabs, api=api, theme=theme, fonts=fonts,
                                  on_log=log, on_changed=lambda: refresh_stats(),
                                  enabled=core_ready)
    log_panel = LogPanel(tabs, api=api, theme=theme, fonts=fonts, on_log=log,
                         context=diag_context, enabled=core_ready)
    tabs.add(profiles_panel, text="环境")
    tabs.add(log_panel, text="日志")

    def on_tab_changed(_event: Any = None) -> None:
        """切到哪个 tab 就刷哪个。

        日志面板不必在后台每 5 秒拉一次事件 —— 用户看着「环境」时那一屏
        事件拉回来也没人看，白占本机 CPU 与 core 的那条 SQL。
        """
        # 本机服务没起来就别刷：Notebook 第一次显示时 Tk 也会发这个事件，
        # 而那时 core 还在启动中，刷了只会记一条假的"连不上本机服务"。
        if not state.get("core_on"):
            return
        try:
            current = tabs.index(tabs.select())
        except Exception:
            return
        if current == tabs.index(profiles_panel):
            profiles_panel.refresh(force=True)
        elif current == tabs.index(log_panel):
            log_panel.refresh(force=True)

    tabs.bind("<<NotebookTabChanged>>", on_tab_changed)

    def find_profile(_event: Any) -> None:
        if state.get("core_on") and not profiles_panel._typing():
            tabs.select(profiles_panel)
            profiles_panel.focus_search()

    root.bind("<Control-f>", find_profile)

    # 客户端自己事件流（连没连上、注册失败、环境操作的原因都在这里）。
    # 高度固定 5 行：它是常驻的"最近发生了什么"，不该把列表区挤掉。
    ev_card = ttk.Frame(tabs, style="Card.TFrame", padding=(14, 10))
    tabs.add(ev_card, text="连接记录")
    ttk.Label(ev_card, text="最近事件", style="CardDim.TLabel").pack(anchor="w", pady=(0, 6))
    ev_wrap = tk.Frame(ev_card, bg=CARD)
    ev_wrap.pack(fill="both", expand=True)
    ev_text = tk.Text(ev_wrap, bg="#0c1629", fg=DIM, bd=0, highlightthickness=0,
                      font=(MONO_FAMILY, 9), wrap="word", state="disabled", height=5)
    ev_scroll = tk.Scrollbar(ev_wrap, command=ev_text.yview, bd=0, width=8)
    ev_text.configure(yscrollcommand=ev_scroll.set)
    ev_scroll.pack(side="right", fill="y")
    ev_text.pack(side="left", fill="both", expand=True)
    for tag, color in (("info", DIM), ("ok", OK), ("warn", WARN), ("bad", BAD)):
        ev_text.tag_configure(tag, foreground=color)

    def render_events() -> None:
        try:
            if state["events"]:
                _, event, kind = state["events"][-1]
                event_line.configure(text=event.splitlines()[0][:110], fg={"ok": OK, "warn": WARN, "bad": BAD}.get(kind, DIM))
            ev_text.configure(state="normal")
            ev_text.delete("1.0", "end")
            for stamp, text, level in state["events"][-120:]:
                ev_text.insert("end", f"{stamp}  ", "info")
                ev_text.insert("end", text + "\n", level)
            ev_text.see("end")
            ev_text.configure(state="disabled")
        except Exception:
            pass

    # ── 底部按钮 ────────────────────────────────────────
    # 拆成两行：640 宽放不下「打开控制台 + 自检 + 服务器面板 + 两个开关 + 退出」，
    # 原来「退出」会被挤到窗口外（截图里根本看不到），用户只能去关窗口。
    # 第一行放动作按钮，第二行放两个开关；「退出」先 pack(side="right")，
    # pack 是按顺序分配空间的，先要的永远拿得到位置。
    footer = ttk.Frame(root, padding=(20, 0, 20, 12))
    footer.pack(fill="x", side="bottom")
    quit_btn = ttk.Button(footer, text="退出", command=lambda: do_quit())
    quit_btn.pack(side="right")

    action_row = ttk.Frame(footer)
    action_row.pack(fill="x")
    open_btn = ttk.Button(action_row, text="打开控制台", style="Accent.TButton",
                          command=lambda: open_console())
    open_btn.pack(side="left")
    # 没连上时控制台根本不存在，开启这个按钮等于给用户一个必然失败的入口
    open_btn.state(["disabled"])
    self_btn = ttk.Button(action_row, text="自检", command=lambda: run_selftest())
    self_btn.pack(side="left", padx=(8, 0))
    panel_btn = ttk.Button(action_row, text="服务器面板", command=lambda: open_panel())
    panel_btn.pack(side="left", padx=(8, 0))
    panel_btn.state(["!disabled"])

    event_line = tk.Label(action_row, font=fonts["tiny"], anchor="w", bg=BG, fg=DIM, width=1)
    event_line.pack(side="left", fill="x", expand=True, padx=12)
    toggle_row = ttk.Frame(footer)
    toggle_row.pack(fill="x", pady=(6, 0))

    # 开机自启开关：用户要求"需要，但必须能在界面里关掉"。
    # 勾选状态从真实系统状态读（不是从配置读），
    # 这样从别处改过（安装程序/系统设置）也不会显示错。
    autostart_var = tk.BooleanVar(value=autostart_enabled())

    def toggle_autostart() -> None:
        want = bool(autostart_var.get())
        ok, msg = set_autostart(want)
        if not ok:
            autostart_var.set(autostart_enabled())
            log(msg, "bad")
            messagebox.showerror("开机自启", msg)
            return
        log(msg, "ok")

    auto_chk = ttk.Checkbutton(toggle_row, text="开机自启", variable=autostart_var,
                               command=toggle_autostart)
    auto_chk.pack(side="left")

    state["shell_var"] = tk.BooleanVar(value=(cfg.get("shell_enabled") is True))

    def render_shell_btn() -> None:
        on = bool(state["shell_var"].get())
        shell_btn.configure(text=f"远程执行：{'已开启' if on else '已关闭'}")
        shell_btn.configure(style="Danger.TButton" if on else "Tiny.TButton")
        enabled = state.get("core_on") and not state.get("shell_busy") and (on or state.get("approved"))
        shell_btn.state(["!disabled" if enabled else "disabled"])

    def toggle_shell(want: bool) -> None:
        """只通过已连接的本机服务切换，收到实况和保存结果后再更新界面。"""
        if not state.get("core_on") or state.get("shell_busy") or (want and not state.get("approved")):
            return
        state["shell_busy"] = True
        state["shell_seq"] += 1
        seq = state["shell_seq"]
        service = CoreApi(port=core.live_port)
        shell_btn.state(["disabled"])
        shell_btn.configure(text="正在确认设置…")

        def work() -> dict[str, Any]:
            ok, data, _ = service.call("POST", "/api/v1/shell/enable", json_body={"enabled": want}, timeout=12)
            return data if ok and isinstance(data, dict) else {}

        def done(data: dict[str, Any]) -> None:
            if seq != state["shell_seq"]:
                return
            state["shell_busy"] = False
            state["shell_seq"] += 1
            if data.get("enabled") is want:
                state["shell_var"].set(want)
                if state.get("heartbeat"):
                    state["heartbeat"].send_now()
                if data.get("persisted") is True:
                    cfg["shell_enabled"] = want
                    log("远程执行已开启" if want else "远程执行已关闭", "warn" if want else "ok")
                else:
                    log("本次设置已生效，但未保存。请检查配置目录权限。", "warn")
                    messagebox.showwarning(APP_NAME, "本次设置已生效，但未能保存。重启后可能恢复之前的设置。")
            else:
                log("无法确认远程执行状态，正在重新读取。", "bad")
                messagebox.showwarning(APP_NAME, "本机服务没有确认设置，请检查状态后再试。")
            render_shell_btn()
            refresh_stats()

        run_bg(work, done)

    def on_shell_btn() -> None:
        want = not bool(state["shell_var"].get())
        if want and not messagebox.askyesno("开启远程执行", "这会允许已连接的服务器在本机执行命令。"
                                              "请确认你信任这台服务器。\n\n是否开启？", default="no"):
            return
        toggle_shell(want)

    shell_btn = ttk.Button(toggle_row, text="远程执行：已关闭", command=on_shell_btn)
    shell_btn.pack(side="left", padx=(14, 0))
    render_shell_btn()

    auto_console = tk.BooleanVar(value=cfg.get("open_console_on_start", True))

    def change_console_preference() -> None:
        checked = auto_console.get()
        console_chk.state(["disabled"])

        def done(res: dict[str, Any]) -> None:
            console_chk.state(["!disabled"])
            if res.get("open_console_on_start") is checked:
                cfg["open_console_on_start"] = checked
            else:
                auto_console.set(not checked)
                log("无法保存自动打开控制台的选择，请检查配置目录权限。", "bad")

        run_bg(lambda: update_config({"open_console_on_start": checked}), done)

    console_chk = ttk.Checkbutton(toggle_row, text="连接后打开控制台", variable=auto_console,
                                  command=change_console_preference)
    console_chk.pack(side="left", padx=(14, 0))

    # pack 是**按顺序**分配空间的：body 带 expand=True，先 pack 就会把剩余空间
    # 全吃光，底部栏被排到窗口下沿之外 —— 640×720 下整行按钮（含「退出」）
    # 直接看不见。把 footer 提到 body 之前 pack，它才永远拿得到自己那一行。
    footer.pack_configure(before=body)

    # ── 状态切换 ────────────────────────────────────────
    def set_phase(phase: str, text: str) -> None:
        state["phase"] = phase
        status_text.set(text)
        color = {"connected": OK, "revoked": BAD, "error": BAD,
                 "connecting": WARN, "pending": WARN}.get(phase, FAINT)
        try:
            badge.configure(fg=color)
        except Exception:
            pass

    def show_setup(show: bool) -> None:
        if show:
            main.pack_forget()
            setup.pack(fill="both", expand=True)
        else:
            setup.pack_forget()
            main.pack(fill="both", expand=True)

    # ── 动作 ────────────────────────────────────────────
    def open_url(url: str) -> None:
        def done(result: Any) -> None:
            if result is not True:
                messagebox.showinfo(APP_NAME, f"未能自动打开，请在浏览器中访问\n\n{url}")
        run_bg(lambda: webbrowser.open(url), done)

    def open_console() -> None:
        if state.get("core_on"):
            open_url(f"http://127.0.0.1:{core.live_port}")

    def open_panel() -> None:
        base = state.get("base") if state.get("core_on") else normalize_server(server_var.get())
        if not base:
            addr_hint.set("请先填写有效的服务器地址。")
            srv_entry.focus_set()
            return
        open_url(base.rstrip("/") + "/")

    def copy_device() -> None:
        try:
            root.clipboard_clear()
            root.clipboard_append(state["device_id"])
            log("机器码已复制到剪贴板", "ok")
        except Exception as exc:
            log(f"复制失败：{exc}", "warn")

    def run_selftest() -> None:
        if state.get("testing"):
            return
        state["testing"] = True
        self_btn.state(["disabled"])
        self_btn.configure(text="自检中…")
        log("正在独立检查本机服务和依赖…")

        def work() -> dict[str, Any]:
            lines: list[str] = []
            code = selftest(show_dialog=False, report_lines=lines)
            return {"code": code, "report": "\n".join(lines)}

        def done(result: dict[str, Any]) -> None:
            state["testing"] = False
            self_btn.state(["!disabled"])
            self_btn.configure(text="自检")
            ok = result.get("code") == 0
            log("自检通过" if ok else "自检未通过，请查看报告", "ok" if ok else "bad")
            alert = messagebox.showinfo if ok else messagebox.showerror
            alert("自检结果", result.get("report") or "自检未能完成，请检查临时目录权限。")

        run_bg(work, done)

    def refresh_stats() -> None:
        """刷本机统计与心跳健康度。取不到就显示 —。

        **这里不再自己 after(5000, 自己)**：定时统一由下面的 `tick()` 驱动。
        原来每加一块要刷新的东西就多挂一个定时器，三个互不同步的节拍
        既费心又难收拾；一个循环按顺序刷，谁慢谁快都只影响自己。
        """
        # 心跳指标：让用户一眼看出"和服务器还连着吗"，而不是等出问题才发现
        hb = state.get("heartbeat")
        if hb is None:
            hb_text.set("")
        else:
            st_hb = hb.status()
            if st_hb["revoked"]:
                hb_text.set("心跳 · 已被移除")
                hb_label.configure(fg=BAD)
            elif st_hb["healthy"]:
                age = st_hb["age"] or 0
                hb_text.set(f"心跳 · {age}s 前")
                hb_label.configure(fg=OK)
            elif st_hb["last_ok"]:
                hb_text.set(f"心跳 · {st_hb['age']}s 未成功" if st_hb["age"] else "心跳 · 失败")
                hb_label.configure(fg=WARN)
            else:
                hb_text.set("心跳 · 等待首次" if not st_hb["error"] else "心跳 · 失败")
                hb_label.configure(fg=WARN)
        if state.get("stats_loading"):
            return
        port = core.live_port
        seq, toggle_seq = state["connect_seq"], state["shell_seq"]
        service = CoreApi(port=port)

        def read_stats() -> dict[str, Any]:
            # LocalCore 只有 stats()，没有 engine()。用现有 CoreApi 访问真实端口，
            # 并在后台读内核状态，避免 Windows 版本资源读取阻塞 Tk 主线程。
            _, st, _ = service.stats()
            _, eng, _ = service.call("GET", "/api/v1/engine", timeout=10)
            return {"stats": st, "engine": eng}

        def show_stats(data: dict[str, Any]) -> None:
            state["stats_loading"] = False
            if port != core.live_port or seq != state["connect_seq"]:
                return
            st = data.get("stats") if state["core_on"] else None
            eng = data.get("engine") if state["core_on"] else None
            status, note = _engine_labels(eng or {})
            engine_text.set(status)
            engine_note.set(note)
            if not st:
                env_total.set("—")
                env_running.set("—")
                port_used.set("—")
                disk_used.set("—")
                return
            if (isinstance(st.get("shell_enabled"), bool) and not state.get("shell_busy")
                    and toggle_seq == state["shell_seq"]):
                state["shell_var"].set(st["shell_enabled"])
                render_shell_btn()
            env_total.set(str(st.get("profiles", "—")))
            env_running.set(f"{st.get('running', 0)} / {st.get('max_running', '—')}")
            pp = st.get("port_pool") or {}
            port_used.set(f"{pp.get('used', '—')}")
            disk_used.set(str(st.get("disk_human", "—")))

        if state["core_on"]:
            api.port = port
            state["stats_loading"] = True
            run_bg(read_stats, show_stats)
        else:
            show_stats({})

    # ── core 看护：本机服务掉了就自己拉起来 ──────────────────
    #
    # ## 为什么必须做（2026-11-19 云电脑真机，把自己锁在外面）
    #
    # 心跳由**GUI 进程**发（`Heartbeat`），而 core 是 `LocalCore` 起的子服务。
    # 两者独立：core 挂了之后心跳照发，服务器上显示"在线"，但
    #
    #   · 远程命令走 core 的 HTTP 队列 → 拉不到
    #   · 实时终端走 core 的 WS 隧道 → 连不上
    #
    # 于是**整台机器对外完全够不着**，只能跑到机器前点一下。我这次就是这么失去
    # 通道的（清旧进程时顺手把 core 也带走）。用户也反复遇到过。
    #
    # 做法：每 5 秒的 tick 里核一次 `/healthz`。连续两次不通才重启（一次抖动不算），
    # 重启成功后立刻重连（含心跳、面板）。
    state["core_miss"] = 0
    state["core_healing"] = False

    def watch_core() -> None:
        """探活也会等待 TCP 超时。一个会话至多有一个检查或恢复任务。"""
        if (not state.get("core_on") or state.get("core_healing") or state.get("checking")
                or state.get("phase") in ("connecting", "revoked") or state.get("stopping")):
            return
        state["checking"] = True
        seq, cancel = state["connect_seq"], state["cancel"]
        base, token = state["base"], token_var.get().strip()

        def checked(alive: Any) -> None:
            if seq != state.get("connect_seq"):
                return
            state["checking"] = False
            action, misses = _watchdog_decision(
                core_on=bool(state.get("core_on")),
                healing=bool(state.get("core_healing")),
                alive=alive is True, misses=int(state.get("core_miss") or 0))
            state["core_miss"] = misses
            if action in ("skip", "ok", "wait"):
                if action == "ok" and state.pop("service_failed", False):
                    show_access()
                return
            state["core_healing"] = True
            log("本机服务连续两次没有响应，正在恢复…", "warn")
            run_bg(work, done)

        def work() -> dict[str, Any]:
            with service_lock:
                if cancel.is_set():
                    return {}
                ok = core.start(device_id=state["device_id"], hub_url=base, hub_token=token)
                return {"ok": ok, "err": core.error}

        def done(res: dict[str, Any]) -> None:
            if seq != state.get("connect_seq"):
                return
            state["core_healing"] = False
            state["core_miss"] = 0
            state["service_failed"] = not res.get("ok")
            if res.get("ok"):
                api.port = core.live_port
                log(f"本机服务已恢复（端口 {core.live_port}）", "ok")
                start_heartbeat(base, token, int(state.get("hb_interval") or 60))
                show_access()
                refresh_stats()
                profiles_panel.refresh(force=True)
            else:
                log(f"暂时未能恢复：{res.get('err') or '请检查本机服务'}", "bad")
                set_phase("error", "本机服务无响应")

        run_bg(core.is_running, checked)

    def tick() -> None:
        """统一的 5 秒刷新节拍：统计 + 环境列表 + 事件。

        两块面板各自决定"这一轮要不要真的发请求"：
        面板没显示、用户正在输入浮层里打字、或上一个操作还在飞 → 整轮跳过。
        所以"自动刷新"永远不会打断用户输入，也不会在启动浏览器那几十秒里
        半路把列表重排一遍（用户会以为点空了）。
        """
        watch_core()
        for job in (refresh_stats, profiles_panel.autorefresh, log_panel.autorefresh):
            try:
                job()
            except Exception:
                # 单个刷新失败不该拖垮整个节拍（否则一次异常就再也不刷新了）
                pass
        try:
            root.after(5000, tick)
        except Exception:
            pass

    def local_summary() -> dict[str, Any]:
        """给服务器看的本机概况。

        ## core 不在时**也必须上报**

        原来这里 `if not st: return {}` —— 心跳本身照常成功，于是服务器上
        一直显示"在线"，而后台的 core 已经死了（远程命令、远程控制台全废）。
        2026-11-17 在云电脑上真踩到：看着在线，实则什么都连不上，只能跑到机器前处理。

        所以现在无论 core 在不在，都返回一份带 `core_alive` 的字典，
        让主控台能把"进程活着但服务死了"这个状态显示出来。
        """
        st = core.stats() if state.get("core_on") else None
        if not st:
            return {
                "core_alive": False,
                "core_error": str(getattr(core, "error", "") or "")[:500],
                "core_port": int(getattr(core, "live_port", 0) or 0),
                "shell_enabled": False,
            }
        # 告诉服务器"从哪能连到我这台机器"。
        # core 在首选端口被占时会自动回退（client.LocalCore），
        # 所以这里必须用**实际端口**拼，否则服务器会一直按 8730 去连、永远连不上。
        base = str(st.get("gateway_public_base") or "")
        # **降级原因必须报到服务器**（2026-11-20）。
        #
        # 云电脑上 core 的 `gateway_public_base` 是 `http://127.0.0.1:8730`
        # 而不是 LAN IP —— 这只在"没有 ZW_DEVICE_ID 也没有 ZW_ADMIN_TOKEN"
        # 触发降级时才会发生。降级之后：
        #   · 外部再也连不上 8730（端口探测不通、core_reachable=False）
        #   · 心跳却照发（走 hub_url，与 core 监听无关）
        # 于是服务器看到"在线但够不着"，而**没有任何地方说明原因** ——
        # 我在这台机器上猜了好几轮。
        #
        # 把 `host_notice` 带上去，主控台就能直接说清"这台机器的 device_id 丢了"。
        if not base:
            port = core.live_port
            host = state.get("lan_ip") or "127.0.0.1"
            base = f"http://{host}:{port}"
        inv = []
        try:
            from zw_core.services import manager as mgr

            from zw_core.services import proxylib as _plib

            for pr in mgr.list_profiles():
                pid = str(pr.get("id") or "")
                _spec = None
                _raw_px = str(pr.get("proxy") or "").strip()
                _px_problem = ""
                try:
                    _spec = mgr.proxy_spec_for(pr)
                except Exception as _exc:
                    _px_problem = str(getattr(_exc, "message", "") or _exc)
                inv.append({
                    "id": pid,
                    "name": str(pr.get("name") or ""),
                    "state": str(pr.get("state") or ""),
                    "group": str(pr.get("group_name") or ""),
                    "cdp_path": f"/cdp/{pid}" if pid else "",
                    "proxy": _plib.display_summary(_spec, raw=_raw_px, problem=_px_problem),
                })
        except Exception:
            inv = []
        try:
            from zw_core.config import get_settings

            core_base = get_settings().gateway_public_base.rstrip("/")
        except Exception:
            core_base = ""
        return {
            "core_alive": True,
            "autostart": autostart_enabled(),
            "core_error": "",
            "core_port": int(core.live_port),
            "core_base": core_base or base,
            "inventory": inv,
            "profiles": int(st.get("profiles") or 0),
            "running": int(st.get("running") or 0),
            "max_running": int(st.get("max_running") or 0),
            "disk_human": str(st.get("disk_human") or ""),
            "engine": str((st.get("engine") or {}).get("version") or ""),
            "host_notice": str(st.get("host_notice") or ""),
            # 面板据此在设备行显示"命令行：开/关"，并决定终端输入框是否可写
            "shell_enabled": bool(st.get("shell_enabled", False)),
        }

    def start_heartbeat(base: str, token: str, interval: int) -> None:
        old = state.get("heartbeat")
        if old is not None:
            old.stop()
        # 记下间隔：core 自动重启后要用同一个值重建心跳，不能退回写死的 60
        state["hb_interval"] = int(interval or 60)
        hb = Heartbeat(base, state["device_id"], token, interval=state["hb_interval"],
                       stats_provider=local_summary)
        hb.on_revoked = lambda: root.after(0, lambda: on_revoked() if state.get("heartbeat") is hb else None)
        state["heartbeat"] = hb
        hb.start()

    def on_revoked() -> None:
        state["approved"] = False
        state["cancel"].set()
        hb = state.pop("heartbeat", None)
        if hb is not None:
            hb.stop()
        set_phase("revoked", "设备未获授权")
        notify("请在服务器面板重新允许这台电脑，然后点击「重连」。同步已暂停。", BAD)
        log("服务器拒绝或移除了这台电脑。", "bad")
        render_shell_btn()

    def notify(message: str = "", color: str = WARN) -> None:
        if message:
            banner.configure(text=message, fg=color)
            banner.pack(fill="x", pady=(6, 0))
        else:
            banner.pack_forget()

    def show_access() -> None:
        if state.get("approved"):
            set_phase("connected", "已连接")
            notify()
        else:
            set_phase("pending", "等待服务器授权")
            notify("新设备待审核。请打开「服务器面板」，在设备列表中允许这台电脑。授权后这里会自动更新。")
        render_shell_btn()

    def run_bg(fn, done) -> None:
        """后台线程跑 `fn()`，结果回 Tk 主线程交给 `done()`。

        为什么必须有这一层：Tk 控件只能在创建它的线程里动，后台线程直接
        `configure()` 在 Windows 上会崩或随机卡死。所以统一 `after(0, ...)` 回主线程。
        窗口已销毁时静默丢弃。
        """

        def work() -> None:
            try:
                out = fn()
            except Exception as exc:  # noqa: BLE001 —— 后台异常不能静默，也不能杀进程
                out = {"phase": "crash", "error": f"{type(exc).__name__}: {exc}"}

            def finish() -> None:
                try:
                    if not root.winfo_exists():
                        return
                except Exception:
                    return
                done(out)

            try:
                root.after(0, finish)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def new_attempt() -> tuple[int, threading.Event]:
        state["cancel"].set()
        state["cancel"] = threading.Event()
        state["connect_seq"] += 1
        state.update(checking=False, core_healing=False, core_miss=0, service_failed=False)
        return state["connect_seq"], state["cancel"]

    def connecting(busy: bool) -> None:
        mode = ["disabled"] if busy else ["!disabled"]
        for control in (connect_btn, reconnect_btn, srv_entry, tok_entry, defaults_btn):
            control.state(mode)
        if busy:
            cancel_btn.pack(side="right", padx=8)
        else:
            cancel_btn.pack_forget()

    def cancel_connect() -> None:
        if state.get("phase") != "connecting":
            return
        new_attempt()
        connecting(False)
        set_phase("idle", "已取消连接")
        addr_hint.set("可修改地址后重新连接。")
        log("已取消连接。")

    def connect() -> None:
        """同一时刻只处理一次连接。重连同一服务器时保留现有浏览器和本机服务。"""
        if (state.get("phase") == "connecting" or state["stopping"]
                or state.get("shell_busy") or not state["device_id"]):
            return
        state["auto"] = False
        base = normalize_server(server_var.get())
        if not base:
            hint_label.configure(fg=BAD)
            addr_hint.set("请填写有效的 IP 或域名，例如 192.168.3.5:8700。地址中请勿包含密码或参数。")
            srv_entry.focus_set()
            return
        reuse = bool(state.get("core_on"))
        if reuse and base != state["base"]:
            return
        seq, cancel = new_attempt()
        token = token_var.get().strip()
        connecting(True)
        set_phase("connecting", "连接中…")
        hint_label.configure(fg=DIM)
        addr_hint.set(f"正在检查 {base}，可随时取消。")
        log(f"正在连接 {base}")

        def _watchdog(seq: int) -> None:
            if state.get("connect_seq") != seq:
                return
            if state.get("phase") == "connecting":
                new_attempt()
                set_phase("error", "连接超时")
                msg = "连接超时，请检查服务器地址和本机端口后重试。"
                addr_hint.set(msg)
                if reuse:
                    notify(msg)
                log(msg, "bad")
                connect_btn.state(["!disabled"])
                connecting(False)

        root.after(120_000, lambda: _watchdog(seq))

        def work() -> dict[str, Any]:
            info = probe_server(base)
            if cancel.is_set():
                return {}
            if not info.get("ok"):
                return {"phase": "probe_failed", "info": info}
            if info.get("token_required") and not token:
                return {"phase": "need_token", "info": info}
            res = enroll(base, state["device_id"], token, app_version=__version__)
            access = enrollment_state(res)
            if cancel.is_set():
                return {}
            if access not in ("active", "pending"):
                return {"phase": "enroll_failed", "res": res, "info": info}
            with service_lock:
                if cancel.is_set():
                    return {}
                keep = reuse and core.is_running()
                ok = keep or core.start(device_id=state["device_id"], hub_url=base, hub_token=token)
                saved = True
                if ok and not cancel.is_set():
                    try:
                        save_connection(base, token, bool(info.get("token_required")))
                    except OSError:
                        saved = False
                if cancel.is_set():
                    if not reuse:
                        core.stop()
                    return {}
            return {"phase": "started" if ok else "core_failed",
                    "res": res, "info": info, "saved": saved}

        def finish(out: dict[str, Any]) -> None:
            if seq != state.get("connect_seq") or cancel.is_set():
                return
            connecting(False)
            on_connect_done(base, token, out)

        run_bg(work, finish)

    def on_connect_done(base: str, token: str, out: dict[str, Any]) -> None:
        phase = out.get("phase")
        info = out.get("info") or {}
        res = out.get("res") or {}
        reuse = bool(state.get("core_on"))

        def failed(title: str, detail: str, *, needs_token: bool = False) -> None:
            set_phase("error", title)
            log(detail, "bad")
            if reuse:
                notify(detail + (" 请先断开再编辑对接码。" if needs_token else " 本机窗口已保留。"), BAD)
                if not state.get("approved"):
                    start_approval_watch(base, token)
                return
            show_setup(True)
            addr_hint.set(detail)
            hint_label.configure(fg=BAD)
            if needs_token:
                tok_card.pack(fill="x", pady=(8, 0), after=srv_card)
                tok_entry.focus_set()
                tok_entry.selection_range(0, "end")
            else:
                srv_entry.focus_set()

        if phase == "probe_failed":
            hint = f"默认连的是 {DEFAULT_SERVER}。" if base == normalize_server(DEFAULT_SERVER) else ""
            detail = hint + "请检查服务器网络，或修改上方地址后重试。"
            if not reuse:
                command = Path(sys.executable).name if getattr(sys, "frozen", False) else "zw"
                detail += f"\n想先在本机用（不连服务器）？退出后在程序目录运行 {command} serve。"
            failed("服务器未连接", detail)
            return
        if phase == "need_token":
            failed("需要对接码", "这台服务器需要对接码，请在下方填写后重试。", needs_token=True)
            return
        if phase == "enroll_failed":
            access = enrollment_state(res)
            if access in ("rejected", "revoked"):
                if reuse:
                    on_revoked()
                else:
                    failed("设备未获授权", "请打开「服务器面板」，在设备列表中允许这台电脑后重试。")
            elif res.get("code") == "UNAUTHENTICATED":
                failed("对接码未通过", "请检查对接码后重试。", needs_token=True)
            else:
                failed("设备注册失败", "请检查网络、服务器地址和授权状态，然后重新连接。")
            return
        if phase == "core_failed":
            failed("本机服务启动失败", (core.error or "请检查本机端口和配置目录。").splitlines()[0])
            return
        if phase != "started":
            failed("连接出错", "连接未完成，请自检并检查本机配置。")
            return

        tok_card.pack_forget()
        if normalize_server(cfg.get("server", "")) != base:
            cfg["shell_enabled"] = False
            state["shell_var"].set(False)
        cfg.update({"server": base, "token": token, "token_required": bool(info.get("token_required"))})
        state.update(approved=enrollment_state(res) == "active", core_on=True, base=base)
        api.port = core.live_port
        show_setup(False)
        conn_server.configure(text=base[:46] + ("…" if len(base) > 46 else ""))
        conn_dev.configure(text=mask_device_id(state["device_id"]))
        open_btn.state(["!disabled"])
        panel_btn.state(["!disabled"])
        show_access()
        try:
            interval = int(res.get("heartbeat_seconds") or 60)
        except (ValueError, TypeError):
            interval = 60
        start_heartbeat(base, token, interval)
        if not state["approved"]:
            log("等待服务器授权，批准后会自动刷新。", "warn")
            start_approval_watch(base, token)
        else:
            log(f"本机控制台已就绪  ·  127.0.0.1:{core.live_port}", "ok")
        if not out.get("saved"):
            log("本次连接有效，但未能保存地址。请检查配置目录权限。", "warn")
        if core.attached and cfg.get("shell_enabled") is not True:
            toggle_shell(False)
        refresh_stats()
        profiles_panel.refresh(force=True)
        if not reuse and auto_console.get():
            open_console()

        old_ver = str(getattr(core, "attached_version", "") or "")
        if old_ver:
            log(f"本机服务仍为 {old_ver}，升级还没生效。", "warn")
            if messagebox.askyesno(APP_NAME + " · 版本不一致",
                                   f"检测到仍在运行的知纹服务 {old_ver}，当前客户端为 {__version__}。\n"
                                   "请先保存浏览器中的工作。关闭旧实例并使用当前版本？", default="no"):
                seq = state["connect_seq"]
                def take_over() -> tuple[bool, str]:
                    with service_lock:
                        if seq != state["connect_seq"]:
                            return False, "已取消"
                        return core.take_over()
                def taken(result: Any) -> None:
                    if seq != state["connect_seq"]:
                        return
                    ok, msg = result if isinstance(result, tuple) else (False, "切换版本失败")
                    log(msg, "ok" if ok else "bad")
                    if ok:
                        api.port = core.live_port
                        refresh_stats()
                        profiles_panel.refresh(force=True)
                    else:
                        set_phase("error", "切换版本失败")
                run_bg(take_over, taken)

    def start_approval_watch(base: str, token: str) -> None:
        """状态回调只属于发起它的连接。切换地址后，不再轮询旧服务器。"""
        seq, cancel = state["connect_seq"], state["cancel"]

        def poll() -> None:
            if cancel.is_set() or seq != state["connect_seq"] or state.get("approved"):
                return
            run_bg(lambda: enroll(base, state["device_id"], token, app_version=__version__), received)

        def received(result: dict[str, Any]) -> None:
            if cancel.is_set() or seq != state["connect_seq"]:
                return
            access = enrollment_state(result)
            if access == "active":
                state["approved"] = True
                show_access()
                log("服务器已授权，可以启动同步环境。", "ok")
            elif access in ("rejected", "revoked"):
                on_revoked()
            else:
                if access == "pending":
                    show_access()
                else:
                    notify("暂时无法查询授权，稍后自动重试。也可以点击「重连」。")
                root.after(3000 if access == "pending" else 10000, poll)

        root.after(3000, poll)

    def stop_service(*, quit_after: bool) -> None:
        if state.get("stopping"):
            return
        if state.get("core_on") and not core.attached:
            action = "退出" if quit_after else "断开"
            if not messagebox.askyesno(f"{action}客户端",
                                       f"{action}将停止本机服务并关闭正在跨机同步的浏览器窗口。"
                                       f"其他窗口会保留。请先保存工作。\n\n确认{action}？", default="no"):
                return
        state["stopping"] = True
        state["auto"] = False
        new_attempt()
        state["shell_busy"] = False
        state["shell_seq"] += 1
        hb = state.pop("heartbeat", None)
        if hb is not None:
            hb.stop()
        state["core_on"] = False
        set_phase("idle", "正在安全退出…" if quit_after else "正在断开…")
        open_btn.state(["disabled"])
        disconnect_btn.state(["disabled"])
        quit_btn.state(["disabled"])
        connect_btn.state(["disabled"])
        render_shell_btn()
        show_setup(True)
        cancel_btn.pack_forget()
        addr_hint.set("正在等待本机服务完成退出，请稍候。")

        def work() -> dict[str, Any]:
            with service_lock:
                core.stop()
                return {"ok": core.server is None}

        def stopped(result: dict[str, Any]) -> None:
            if result.get("ok") and quit_after:
                _stop_tray(root)
                root.destroy()
                return
            state["stopping"] = False
            disconnect_btn.state(["!disabled"])
            quit_btn.state(["!disabled"])
            connecting(False)
            hb_text.set("")
            if not result.get("ok"):
                message = core.error or "本机服务尚未退出，请保存工作后重试。"
                if (core.server is not None and not core.server.should_exit and state.get("base")):
                    state["core_on"] = True
                    show_setup(False)
                    open_btn.state(["!disabled"])
                    show_access()
                    base = state["base"]
                    token = token_var.get().strip()
                    start_heartbeat(base, token, int(state.get("hb_interval") or 60))
                    if not state.get("approved"):
                        start_approval_watch(base, token)
                    notify(message)
                    refresh_stats()
                    profiles_panel.refresh(force=True)
                else:
                    set_phase("error", "尚未退出")
                    addr_hint.set(message)
                log(message, "warn")
                return
            set_phase("idle", "未连接")
            hint_label.configure(fg=DIM)
            addr_hint.set("请确认地址后连接，未指定端口时默认使用 8700。")
            srv_entry.focus_set()
            log("已断开。")

        run_bg(work, stopped)

    def disconnect() -> None:
        stop_service(quit_after=False)

    def reconnect() -> None:
        connect()

    def do_quit() -> None:
        stop_service(quit_after=True)

    def on_window_close() -> None:
        """点右上角 × ：最小化（不杀服务）。"""
        if state.get("core_on") and cfg.get("minimize_on_close", True):
            try:
                root.iconify()
                log("窗口已最小化；本机服务继续运行。要真正退出请点「退出」。", "info")
            except Exception:
                pass
            return
        do_quit()

    # ── 托盘（可选）─────────────────────────────────────

    def start_tray() -> None:
        if not _tray_available():
            return
        try:
            import pystray

            image = _make_icon_image()

            def show_window(*_a: Any) -> None:
                try:
                    root.after(0, root.deiconify)
                except Exception:
                    pass

            def tray_quit(*_a: Any) -> None:
                try:
                    root.after(0, do_quit)
                except Exception:
                    pass

            menu = pystray.Menu(
                pystray.MenuItem("打开控制台", lambda *_: root.after(0, open_console)),
                pystray.MenuItem("显示窗口", show_window, default=True),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出", tray_quit),
            )
            icon = pystray.Icon("zhiwen", image, f"{APP_NAME} 客户端", menu)
            root.zw_tray = icon
            threading.Thread(target=icon.run, name="zw-tray", daemon=True).start()
            log("已启用托盘图标（右键可操作）", "info")
        except Exception as exc:
            log(f"托盘不可用：{exc}（不影响使用）", "info")

    # ── 装配与启动 ──────────────────────────────────────
    def address_edited(*_args: Any) -> None:
        state["auto"] = False
        if normalize_server(server_var.get()) != normalize_server(cfg.get("server", "")):
            token_var.set("")
            tok_card.pack_forget()
        hint_label.configure(fg=DIM)
        addr_hint.set("未指定端口时使用 8700。修改地址后，请点击「连接并开始」。")

    def identity_ready(result: Any) -> None:
        if state["stopping"]:
            return
        if not isinstance(result, str) or not result:
            set_phase("error", "无法保存机器码")
            hint_label.configure(fg=BAD)
            addr_hint.set("请检查配置目录是否可写，再重新启动客户端。")
            return
        state["device_id"] = result
        id_label.configure(text=mask_device_id(result))
        connect_btn.state(["!disabled"])
        if state["auto"]:
            root.after(300, lambda: connect() if state["auto"] else None)

    connect_btn.configure(command=connect)
    srv_entry.bind("<Return>", lambda _e: connect())
    tok_entry.bind("<Return>", lambda _e: connect())
    root.protocol("WM_DELETE_WINDOW", on_window_close)
    show_setup(True)
    server_var.trace_add("write", address_edited)
    if cfg.get("token_required"):
        tok_card.pack(fill="x", pady=(8, 0), after=srv_card)
    root.after(0, lambda: run_bg(ensure_device_id, identity_ready))
    if cfg.get("minimize_on_close", True):
        root.after(1200, start_tray)

    render_events()
    # 统一的刷新节拍从这一刻开始跑（1.2 秒先让窗口画出来，别和首帧抢时间）。
    # 它同时负责：本机统计、环境列表、事件面板。
    root.after(1200, tick)
    try:
        root.mainloop()
    finally:
        hb = state.get("heartbeat")
        if hb is not None:
            hb.stop()
        _stop_tray(root)
    return 0


def _stop_tray(root: Any) -> None:
    icon = getattr(root, "zw_tray", None)
    if icon is not None:
        root.zw_tray = None
        try:
            icon.stop()
        except Exception:
            pass


def run_cli() -> int:
    from zw_core.client import run_cli as client_cli

    return client_cli()
