from __future__ import annotations

import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import yaml

try:
    from .config import get_target_uids, load_config
    from .main import _ask_ai_reply
    from .storage import StateStore
except ImportError:
    # Support running as a script: `python src/gui.py`.
    # In this mode, relative imports are unavailable, so add project root to sys.path
    # and import via the package name.
    _THIS_FILE = Path(__file__).resolve()
    _PROJECT_ROOT = _THIS_FILE.parent.parent
    if str(_PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(_PROJECT_ROOT))
    from src.config import get_target_uids, load_config
    from src.main import _ask_ai_reply
    from src.storage import StateStore


class HoverTip:
    def __init__(self, widget: tk.Widget, text: str, delay_ms: int = 400) -> None:
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self._after_id: str | None = None
        self._tip_win: tk.Toplevel | None = None

        self.widget.bind("<Enter>", self._on_enter, add="+")
        self.widget.bind("<Leave>", self._on_leave, add="+")
        self.widget.bind("<ButtonPress>", self._on_leave, add="+")

    def _on_enter(self, _: tk.Event) -> None:
        self._schedule()

    def _on_leave(self, _: tk.Event) -> None:
        self._cancel()
        self._hide()

    def _schedule(self) -> None:
        self._cancel()
        self._after_id = self.widget.after(self.delay_ms, self._show)

    def _cancel(self) -> None:
        if self._after_id is not None:
            self.widget.after_cancel(self._after_id)
            self._after_id = None

    def _show(self) -> None:
        if self._tip_win is not None:
            return

        x = self.widget.winfo_rootx() + 16
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 8

        self._tip_win = tk.Toplevel(self.widget)
        self._tip_win.wm_overrideredirect(True)
        self._tip_win.wm_geometry(f"+{x}+{y}")

        label = tk.Label(
            self._tip_win,
            text=self.text,
            justify="left",
            background="#fffbe6",
            relief="solid",
            borderwidth=1,
            padx=8,
            pady=4,
        )
        label.pack()

    def _hide(self) -> None:
        if self._tip_win is not None:
            self._tip_win.destroy()
            self._tip_win = None


class BotGui:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("动态机器人控制台")
        self.root.geometry("1060x740")
        self.root.minsize(980, 680)
        self.project_root = Path(__file__).resolve().parent.parent


        self.config_path_var = tk.StringVar(value=str(Path("config.yaml").resolve()))
        self.interval_var = tk.StringVar(value="5")
        self.smoke_message_var = tk.StringVar(value="GUI 连通测试")
        self.ai_api_key_var = tk.StringVar(value="")
        self.ai_key_preset_var = tk.StringVar(value="")
        self.bili_cookie_var = tk.StringVar(value="")
        self.ai_prompt_var = tk.StringVar(value="")
        self.delivery_platform_var = tk.StringVar(value="qq_onebot")
        self.qq_onebot_url_var = tk.StringVar(value="")
        self.qq_group_id_var = tk.StringVar(value="")
        self.qq_user_id_var = tk.StringVar(value="")
        self.show_key_var = tk.BooleanVar(value=False)
        self.enable_dynamic_polling_var = tk.BooleanVar(value=True)
        self.enable_dynamic_startup_baseline_var = tk.BooleanVar(value=True)
        self.enable_ai_reply_var = tk.BooleanVar(value=False)
        self.enable_send_interval_var = tk.BooleanVar(value=False)
        self.send_interval_sec_var = tk.StringVar(value="0")
        self.enable_chat_record_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="空闲")

        self._log_queue: queue.Queue[str] = queue.Queue()
        self._daemon_proc: subprocess.Popen[str] | None = None
        self._chat_record_proc: subprocess.Popen[str] | None = None
        self._oneshot_running = False
        self._adb_fix_running = False
        self._net_fix_running = False
        self._controls_layout_mode = ""
        self._resize_after_id: str | None = None
        self._ai_chat_busy = False
        self._ai_chat_history: deque[dict[str, str]] = deque(maxlen=20)
        self._ai_chat_visible = False
        self.ai_chat_window: tk.Toplevel | None = None
        self._ai_key_preset_map: dict[str, str] = {}

        self._setup_styles()
        self._build_ui()
        self._load_ai_key_from_config(silent=True)
        self._load_ai_key_presets_from_config(silent=True)
        self._load_bili_cookie_from_config(silent=True)
        self._load_ai_prompt_from_config(silent=True)
        self._load_runtime_switches_from_config(silent=True)
        self._load_delivery_settings_from_config(silent=True)
        self._apply_delivery_mode_ui()
        self.root.bind("<Configure>", self._on_root_resize, add="+")
        self._poll_log_queue()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        self.root.configure(background="#F4F6FB")

        base_font = ("Microsoft YaHei UI", 10)
        title_font = ("Microsoft YaHei UI", 10, "bold")

        style.configure(".", font=base_font)
        style.configure("App.TFrame", background="#F4F6FB")
        style.configure("Card.TFrame", background="#FFFFFF")
        style.configure("Section.TLabelframe", background="#FFFFFF", bordercolor="#D9E1F2")
        style.configure("Section.TLabelframe.Label", background="#FFFFFF", foreground="#2D3A5A", font=title_font)

        style.configure("TLabel", background="#F4F6FB", foreground="#2D3A5A")
        style.configure("Card.TLabel", background="#FFFFFF", foreground="#2D3A5A")

        style.configure(
            "Primary.TButton",
            background="#1E5EFF",
            foreground="#FFFFFF",
            borderwidth=0,
            focusthickness=0,
            padding=(12, 7),
            font=title_font,
        )
        style.map(
            "Primary.TButton",
            background=[("active", "#184FD8"), ("disabled", "#9FB7FF")],
            foreground=[("disabled", "#EEF3FF")],
        )

        style.configure(
            "Secondary.TButton",
            background="#E8EEFF",
            foreground="#2B4DB3",
            bordercolor="#CCD8FF",
            padding=(10, 6),
        )
        style.map("Secondary.TButton", background=[("active", "#D8E4FF")])

        style.configure("Status.TLabel", background="#F4F6FB", foreground="#5A6B92", font=("Microsoft YaHei UI", 9))

    def _build_ui(self) -> None:
        self.root.configure(padx=10, pady=10)
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=3)
        self.root.rowconfigure(3, weight=1)
        self.root.rowconfigure(4, weight=2)

        top = ttk.LabelFrame(self.root, text="配置与参数", style="Section.TLabelframe", padding=12)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)

        ttk.Label(top, text="配置文件", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.entry_config = ttk.Entry(top, textvariable=self.config_path_var)
        self.entry_config.grid(row=0, column=1, sticky="ew")
        self.btn_browse = ttk.Button(top, text="浏览", command=self._browse_config, style="Secondary.TButton")
        self.btn_browse.grid(row=0, column=2, padx=(8, 0))

        ttk.Label(top, text="轮询间隔(秒)", style="Card.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=(10, 0))
        self.spin_interval = ttk.Spinbox(top, from_=5, to=600, textvariable=self.interval_var, width=10)
        self.spin_interval.grid(
            row=1, column=1, sticky="w", pady=(10, 0)
        )

        send_gap_frame = ttk.Frame(top)
        send_gap_frame.grid(row=1, column=2, padx=(8, 0), pady=(10, 0), sticky="e")
        self.chk_send_interval = ttk.Checkbutton(
            send_gap_frame,
            text="启用发送间隔",
            variable=self.enable_send_interval_var,
            command=self._save_runtime_switches_to_config,
        )
        self.chk_send_interval.pack(side="left")
        self.entry_send_interval = ttk.Entry(send_gap_frame, textvariable=self.send_interval_sec_var, width=6)
        self.entry_send_interval.pack(side="left", padx=(6, 0))
        self.btn_save_send_interval = ttk.Button(
            send_gap_frame,
            text="保存",
            command=self._save_runtime_switches_to_config,
            style="Secondary.TButton",
        )
        self.btn_save_send_interval.pack(side="left", padx=(6, 0))

        ttk.Label(top, text="测试消息", style="Card.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=(10, 0))
        self.entry_smoke = ttk.Entry(top, textvariable=self.smoke_message_var)
        self.entry_smoke.grid(row=2, column=1, sticky="ew", pady=(10, 0))


        ttk.Label(top, text="AI API Key", style="Card.TLabel").grid(row=3, column=0, sticky="w", padx=(0, 8), pady=(10, 0))
        self.entry_ai_key = ttk.Entry(top, textvariable=self.ai_api_key_var, show="*")
        self.entry_ai_key.grid(row=3, column=1, sticky="ew", pady=(10, 0))

        key_actions = ttk.Frame(top)
        key_actions.grid(row=3, column=2, padx=(8, 0), pady=(10, 0), sticky="e")
        self.btn_save_key = ttk.Button(key_actions, text="保存Key", command=self._save_ai_key_to_config, style="Secondary.TButton")
        self.btn_save_key.pack(side="left")
        self.chk_show_key = ttk.Checkbutton(
            key_actions,
            text="显示",
            variable=self.show_key_var,
            command=self._toggle_key_visibility,
        )
        self.chk_show_key.pack(side="left", padx=(6, 0))

        ttk.Label(top, text="Key快速切换", style="Card.TLabel").grid(row=6, column=0, sticky="w", padx=(0, 8), pady=(10, 0))
        key_switch_frame = ttk.Frame(top)
        key_switch_frame.grid(row=6, column=1, sticky="ew", pady=(10, 0))
        key_switch_frame.columnconfigure(0, weight=1)
        self.cmb_ai_key_presets = ttk.Combobox(
            key_switch_frame,
            textvariable=self.ai_key_preset_var,
            state="readonly",
            height=8,
        )
        self.cmb_ai_key_presets.grid(row=0, column=0, sticky="ew")
        self.btn_apply_key_preset = ttk.Button(
            key_switch_frame,
            text="应用",
            command=self._apply_selected_ai_key_preset,
            style="Secondary.TButton",
        )
        self.btn_apply_key_preset.grid(row=0, column=1, padx=(8, 0), sticky="e")

        ttk.Label(top, text="QQ 配置", style="Card.TLabel").grid(row=7, column=0, sticky="w", padx=(0, 8), pady=(10, 0))
        qq_frame = ttk.Frame(top)
        qq_frame.grid(row=7, column=1, sticky="ew", pady=(10, 0))
        qq_frame.columnconfigure(1, weight=1)

        ttk.Label(qq_frame, text="平台", style="Card.TLabel").grid(row=0, column=0, sticky="w")
        self.cmb_delivery_platform = ttk.Combobox(
            qq_frame,
            textvariable=self.delivery_platform_var,
            state="readonly",
            values=["qq_onebot", "tieba"],
            width=12,
        )
        self.cmb_delivery_platform.grid(row=0, column=1, sticky="w", padx=(6, 10))
        self.cmb_delivery_platform.bind("<<ComboboxSelected>>", lambda _e: self._apply_delivery_mode_ui())

        ttk.Label(qq_frame, text="OneBot URL", style="Card.TLabel").grid(row=0, column=2, sticky="w")
        self.entry_qq_url = ttk.Entry(qq_frame, textvariable=self.qq_onebot_url_var, width=28)
        self.entry_qq_url.grid(row=0, column=3, sticky="ew", padx=(6, 10))

        ttk.Label(qq_frame, text="群号", style="Card.TLabel").grid(row=0, column=4, sticky="w")
        self.entry_qq_group = ttk.Entry(qq_frame, textvariable=self.qq_group_id_var, width=14)
        self.entry_qq_group.grid(row=0, column=5, sticky="w", padx=(6, 10))

        ttk.Label(qq_frame, text="账号", style="Card.TLabel").grid(row=0, column=6, sticky="w")
        self.entry_qq_user = ttk.Entry(qq_frame, textvariable=self.qq_user_id_var, width=14)
        self.entry_qq_user.grid(row=0, column=7, sticky="w", padx=(6, 0))

        self.btn_save_qq = ttk.Button(top, text="保存QQ配置", command=self._save_delivery_settings_to_config, style="Secondary.TButton")
        self.btn_save_qq.grid(row=7, column=2, padx=(8, 0), pady=(10, 0), sticky="e")

        # AI 提示词输入框
        ttk.Label(top, text="AI 提示词", style="Card.TLabel").grid(row=5, column=0, sticky="w", padx=(0, 8), pady=(10, 0))
        prompt_input_frame = ttk.Frame(top)
        prompt_input_frame.grid(row=5, column=1, sticky="ew", pady=(10, 0))
        prompt_input_frame.columnconfigure(0, weight=1)
        self.text_ai_prompt = tk.Text(
            prompt_input_frame,
            height=6,
            wrap="word",
            relief="solid",
            borderwidth=1,
            font=("Microsoft YaHei UI", 10),
        )
        self.text_ai_prompt.grid(row=0, column=0, sticky="ew")
        prompt_scroll = ttk.Scrollbar(prompt_input_frame, orient="vertical", command=self.text_ai_prompt.yview)
        prompt_scroll.grid(row=0, column=1, sticky="ns")
        self.text_ai_prompt.configure(yscrollcommand=prompt_scroll.set)
        prompt_actions = ttk.Frame(top)
        prompt_actions.grid(row=5, column=2, padx=(8, 0), pady=(10, 0), sticky="e")
        self.btn_save_prompt = ttk.Button(prompt_actions, text="保存提示词", command=self._save_ai_prompt_to_config, style="Secondary.TButton")
        self.btn_save_prompt.pack(side="left")

        ttk.Label(top, text="B站 Cookie", style="Card.TLabel").grid(row=4, column=0, sticky="w", padx=(0, 8), pady=(10, 0))
        self.entry_bili_cookie = ttk.Entry(top, textvariable=self.bili_cookie_var)
        self.entry_bili_cookie.grid(row=4, column=1, sticky="ew", pady=(10, 0))

        cookie_actions = ttk.Frame(top)
        cookie_actions.grid(row=4, column=2, padx=(8, 0), pady=(10, 0), sticky="e")
        self.btn_save_cookie = ttk.Button(cookie_actions, text="保存Cookie", command=self._save_bili_cookie_to_config, style="Secondary.TButton")
        self.btn_save_cookie.pack(side="left")

        self.controls = ttk.LabelFrame(self.root, text="运行控制", style="Section.TLabelframe", padding=(12, 8, 12, 10))
        self.controls.grid(row=1, column=0, sticky="ew")
        self.controls.columnconfigure(0, weight=1)

        self.controls_actions = ttk.Frame(self.controls)
        self.controls_actions.grid(row=0, column=0, sticky="ew")

        self.lbl_status = ttk.Label(self.controls, textvariable=self.status_var, style="Status.TLabel")
        self.lbl_status.grid(row=0, column=1, sticky="e", padx=(12, 0))

        self.btn_run_once = ttk.Button(self.controls_actions, text="抓取一次", command=self.run_once, style="Secondary.TButton")

        self.btn_start = ttk.Button(self.controls_actions, text="开始监视", command=self.start_daemon, style="Primary.TButton")

        self.btn_stop = ttk.Button(self.controls_actions, text="停止监视", command=self.stop_daemon, state="disabled", style="Secondary.TButton")

        self.btn_smoke = ttk.Button(self.controls_actions, text="聊天连通测试", command=self.chat_smoke, style="Secondary.TButton")

        self.btn_adb_fix = ttk.Button(self.controls_actions, text="ADB一键重连", command=self.repair_adb, style="Secondary.TButton")

        self.btn_net_fix = ttk.Button(self.controls_actions, text="联网一键修复", command=self.repair_network, style="Secondary.TButton")

        self.btn_fans_curve = ttk.Button(self.controls_actions, text="粉丝曲线", command=self.show_fans_curve, style="Secondary.TButton")

        self.chk_polling = ttk.Checkbutton(
            self.controls_actions,
            text="启用动态轮询",
            variable=self.enable_dynamic_polling_var,
            command=self._save_runtime_switches_to_config,
        )

        self.chk_startup_baseline = ttk.Checkbutton(
            self.controls_actions,
            text="仅推送启动后动态",
            variable=self.enable_dynamic_startup_baseline_var,
            command=self._save_runtime_switches_to_config,
        )

        self.chk_ai = ttk.Checkbutton(
            self.controls_actions,
            text="启用AI回复",
            variable=self.enable_ai_reply_var,
            command=self._save_runtime_switches_to_config,
        )

        self.chk_chat_record = ttk.Checkbutton(
            self.controls_actions,
            text="持续记录聊天",
            variable=self.enable_chat_record_var,
        )

        self.btn_clear = ttk.Button(self.controls_actions, text="清空日志", command=self.clear_log, style="Secondary.TButton")
        self.btn_toggle_ai_chat = ttk.Button(
            self.controls_actions,
            text="打开AI直聊",
            command=self.toggle_ai_chat_panel,
            style="Secondary.TButton",
        )

        self._control_widgets = [
            self.btn_run_once,
            self.btn_start,
            self.btn_stop,
            self.btn_smoke,
            self.btn_adb_fix,
            self.btn_net_fix,
            self.btn_fans_curve,
            self.chk_polling,
            self.chk_startup_baseline,
            self.chk_ai,
            self.chk_chat_record,
            self.btn_clear,
            self.btn_toggle_ai_chat,
        ]
        self._apply_controls_layout(force=True)

        log_frame = ttk.LabelFrame(self.root, text="运行日志", style="Section.TLabelframe", padding=(10, 8, 10, 10))
        log_frame.grid(row=2, column=0, sticky="nsew")
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)

        self.log_text = tk.Text(
            log_frame,
            wrap="word",
            state="disabled",
            background="#0F172A",
            foreground="#E2E8F0",
            insertbackground="#E2E8F0",
            relief="flat",
            borderwidth=0,
            padx=10,
            pady=8,
            font=("Consolas", 10),
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")

        scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scrollbar.set)

        qm_frame = ttk.LabelFrame(self.root, text="QM识别区", style="Section.TLabelframe", padding=(10, 6, 10, 10))
        qm_frame.grid(row=3, column=0, sticky="nsew", padx=10, pady=(0, 10))
        qm_frame.rowconfigure(0, weight=1)
        qm_frame.columnconfigure(0, weight=1)

        self.qm_text = tk.Text(
            qm_frame,
            wrap="word",
            state="disabled",
            height=8,
            background="#FFF9E8",
            foreground="#4A3B00",
            relief="flat",
            borderwidth=0,
            padx=10,
            pady=8,
            font=("Microsoft YaHei UI", 10),
        )
        self.qm_text.grid(row=0, column=0, sticky="nsew")

        qm_scrollbar = ttk.Scrollbar(qm_frame, orient="vertical", command=self.qm_text.yview)
        qm_scrollbar.grid(row=0, column=1, sticky="ns")
        self.qm_text.configure(yscrollcommand=qm_scrollbar.set)

        self._build_ai_chat_window()

        self._setup_tooltips()

    def _on_root_resize(self, event: tk.Event) -> None:
        if event.widget is not self.root:
            return
        if self._resize_after_id is not None:
            self.root.after_cancel(self._resize_after_id)
        self._resize_after_id = self.root.after(80, self._apply_controls_layout)

    def _apply_controls_layout(self, force: bool = False) -> None:
        width = self.root.winfo_width()
        if width <= 0:
            return

        if width >= 1380:
            mode = "wide"
        elif width >= 1120:
            mode = "medium"
        else:
            mode = "compact"

        if (not force) and (mode == self._controls_layout_mode):
            return
        self._controls_layout_mode = mode

        if self._resize_after_id is not None:
            try:
                self.root.after_cancel(self._resize_after_id)
            except Exception:
                pass
            self._resize_after_id = None

        for w in self._control_widgets:
            w.grid_forget()

        for i in range(12):
            self.controls_actions.columnconfigure(i, weight=0)

        if mode == "wide":
            self.controls_actions.grid(row=0, column=0, sticky="w")
            self.lbl_status.grid(row=0, column=1, sticky="e", padx=(12, 0))
            for idx, w in enumerate(self._control_widgets):
                w.grid(row=0, column=idx, padx=(0, 8), pady=(2, 2), sticky="w")
            return

        if mode == "medium":
            self.controls_actions.grid(row=0, column=0, sticky="w")
            self.lbl_status.grid(row=0, column=1, sticky="e", padx=(12, 0))
            row0 = self._control_widgets[:7]
            row1 = self._control_widgets[7:]
            for idx, w in enumerate(row0):
                w.grid(row=0, column=idx, padx=(0, 8), pady=(2, 2), sticky="w")
            for idx, w in enumerate(row1):
                w.grid(row=1, column=idx, padx=(0, 8), pady=(2, 2), sticky="w")
            return

        self.controls_actions.grid(row=0, column=0, columnspan=2, sticky="w")
        self.lbl_status.grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        row0 = self._control_widgets[:4]
        row1 = self._control_widgets[4:8]
        row2 = self._control_widgets[8:]
        for idx, w in enumerate(row0):
            w.grid(row=0, column=idx, padx=(0, 8), pady=(2, 2), sticky="w")
        for idx, w in enumerate(row1):
            w.grid(row=1, column=idx, padx=(0, 8), pady=(2, 2), sticky="w")
        for idx, w in enumerate(row2):
            w.grid(row=2, column=idx, padx=(0, 8), pady=(2, 2), sticky="w")

    def _setup_tooltips(self) -> None:
        HoverTip(self.entry_config, "选择或输入 config.yaml 的完整路径")
        HoverTip(self.btn_browse, "打开文件选择器，快速选择配置文件")
        HoverTip(self.spin_interval, "监视循环间隔，单位秒，最小 5 秒")
        HoverTip(self.chk_send_interval, "开启后限制机器人消息发送频率")
        HoverTip(self.entry_send_interval, "发送间隔秒数，例如 0.5；关闭开关或填 0 表示不额外等待")
        HoverTip(self.btn_save_send_interval, "保存发送间隔配置到 config.yaml")
        HoverTip(self.entry_smoke, "聊天连通测试时发送的测试文本")
        HoverTip(self.entry_ai_key, "填写 AI API Key（仅本地写入 config.yaml）")
        HoverTip(self.btn_save_key, "将上方 API Key 保存到当前配置文件")
        HoverTip(self.chk_show_key, "切换 API Key 明文/隐藏显示")
        HoverTip(self.entry_bili_cookie, "填写 B 站 Cookie（建议至少包含 SESSDATA）")
        HoverTip(self.btn_save_cookie, "将上方 Cookie 保存到当前配置文件")
        HoverTip(self.text_ai_prompt, "AI 回复的系统提示词（如人设/风格/角色等，写入 ai_system_prompt）")
        HoverTip(self.btn_save_prompt, "将上方提示词写入配置文件（ai_system_prompt）")
        HoverTip(self.btn_run_once, "立即抓取并尝试同步一次最新动态")
        HoverTip(self.btn_start, "按设定间隔持续轮询监视")
        HoverTip(self.btn_stop, "停止后台轮询监视")
        HoverTip(self.btn_smoke, "向聊天频道发送一条测试消息")
        HoverTip(self.btn_adb_fix, "自动执行 ADB 重连与设备探测，修复 offline/no device")
        HoverTip(self.btn_net_fix, "自动检测网络可达性并修复代理配置（ai_web_search_proxy/ai_schedule_proxy）")
        HoverTip(self.btn_fans_curve, "绘制从开始统计到现在的粉丝数曲线")
        HoverTip(self.chk_polling, "关闭后仅保留直播检测与 AI 回复，不抓取新动态")
        HoverTip(self.chk_startup_baseline, "开启后首次运行建立基线，避免补发旧动态")
        HoverTip(self.chk_ai, "开启后，QM 前缀消息会触发 AI 自动回复")
        HoverTip(self.chk_chat_record, "勾选后每30秒导出一次当前屏幕可见文本到 txt")
        HoverTip(self.btn_clear, "清空下方日志显示，不影响数据库")
        HoverTip(self.btn_toggle_ai_chat, "打开或关闭独立 AI 直聊窗口")
        HoverTip(self.log_text, "这里会实时显示命令输出与错误信息")
        HoverTip(self.qm_text, "这里显示识别到的 QM 触发消息")
        HoverTip(self.ai_chat_text, "这里显示与 AI 的直接对话记录")
        HoverTip(self.ai_chat_input, "输入要发给 AI 的内容；Ctrl+Enter 发送，Shift+Enter 换行")
        HoverTip(self.btn_ai_send, "使用当前配置中的 AI 接口发起对话")
        HoverTip(self.btn_ai_clear, "清空当前直聊记录（不影响后台运行）")
        HoverTip(self.cmb_ai_key_presets, "从配置中的 ai_api_key_presets 一键切换到指定 Key")
        HoverTip(self.btn_apply_key_preset, "应用下拉框中的 Key 到 ai_api_key 并保存")
        HoverTip(self.cmb_delivery_platform, "选择消息投递平台：qq_onebot 或 tieba")
        HoverTip(self.entry_qq_url, "OneBot HTTP 地址，例如 http://127.0.0.1:3000")
        HoverTip(self.entry_qq_group, "目标 QQ 群号；留空则不走群发")
        HoverTip(self.entry_qq_user, "QQ 账号（机器人账号或私聊目标）")
        HoverTip(self.btn_save_qq, "保存 delivery_platform/qq_onebot_url/qq_group_id/qq_user_id")

    def _build_ai_chat_window(self) -> None:
        self.ai_chat_window = tk.Toplevel(self.root)
        self.ai_chat_window.title("AI 直聊")
        self.ai_chat_window.geometry("920x620")
        self.ai_chat_window.minsize(760, 500)
        self.ai_chat_window.configure(background="#F4F6FB")
        self.ai_chat_window.withdraw()
        self.ai_chat_window.protocol("WM_DELETE_WINDOW", self._hide_ai_chat_window)
        self.ai_chat_window.columnconfigure(0, weight=1)
        self.ai_chat_window.rowconfigure(0, weight=1)

        self.ai_chat_frame = ttk.LabelFrame(self.ai_chat_window, text="AI 直聊", style="Section.TLabelframe", padding=(10, 6, 10, 10))
        self.ai_chat_frame.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)
        self.ai_chat_frame.rowconfigure(0, weight=1)
        self.ai_chat_frame.rowconfigure(1, weight=0)
        self.ai_chat_frame.columnconfigure(0, weight=1)

        self.ai_chat_text = tk.Text(
            self.ai_chat_frame,
            wrap="word",
            state="disabled",
            height=10,
            background="#F8FAFF",
            foreground="#1F2937",
            relief="flat",
            borderwidth=0,
            padx=10,
            pady=8,
            font=("Microsoft YaHei UI", 10),
        )
        self.ai_chat_text.grid(row=0, column=0, sticky="nsew")

        ai_chat_scroll = ttk.Scrollbar(self.ai_chat_frame, orient="vertical", command=self.ai_chat_text.yview)
        ai_chat_scroll.grid(row=0, column=1, sticky="ns")
        self.ai_chat_text.configure(yscrollcommand=ai_chat_scroll.set)

        ai_input_row = ttk.Frame(self.ai_chat_frame)
        ai_input_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ai_input_row.columnconfigure(0, weight=1)

        self.ai_chat_input = tk.Text(
            ai_input_row,
            wrap="word",
            height=3,
            relief="solid",
            borderwidth=1,
            font=("Microsoft YaHei UI", 10),
        )
        self.ai_chat_input.grid(row=0, column=0, sticky="ew")

        ai_action_col = ttk.Frame(ai_input_row)
        ai_action_col.grid(row=0, column=1, padx=(8, 0), sticky="ns")
        self.btn_ai_send = ttk.Button(ai_action_col, text="发送到AI", command=self.send_ai_chat, style="Primary.TButton")
        self.btn_ai_send.pack(fill="x")
        self.btn_ai_clear = ttk.Button(ai_action_col, text="清空对话", command=self.clear_ai_chat, style="Secondary.TButton")
        self.btn_ai_clear.pack(fill="x", pady=(6, 0))

        self.ai_chat_input.bind("<Control-Return>", self._on_ai_chat_send_shortcut)
        self.ai_chat_input.bind("<Shift-Return>", self._on_ai_chat_newline_shortcut)

    def _hide_ai_chat_window(self) -> None:
        if self.ai_chat_window is None:
            return
        if self.ai_chat_window.winfo_exists():
            self.ai_chat_window.withdraw()
        self._ai_chat_visible = False
        self.btn_toggle_ai_chat.configure(text="打开AI直聊")
        self.status_var.set("AI 直聊已关闭")

    def _mask_key_for_display(self, key: str) -> str:
        s = (key or "").strip()
        if len(s) <= 14:
            return s
        return f"{s[:6]}...{s[-4:]}"

    def _load_ai_key_presets_from_config(self, silent: bool = False) -> None:
        cfg = self._validate_config_path()
        if cfg is None:
            return
        try:
            text = cfg.read_text(encoding="utf-8")
            data = yaml.safe_load(text) or {}
            curr = str(data.get("ai_api_key") or "").strip()
            presets_raw = data.get("ai_api_key_presets") or []
            presets: list[str] = []
            for item in presets_raw if isinstance(presets_raw, list) else []:
                val = str(item or "").strip()
                if val and (val not in presets):
                    presets.append(val)
            if curr and (curr not in presets):
                presets.insert(0, curr)

            self._ai_key_preset_map.clear()
            labels: list[str] = []
            for idx, key in enumerate(presets, start=1):
                label = f"{idx}. {self._mask_key_for_display(key)}"
                self._ai_key_preset_map[label] = key
                labels.append(label)

            self.cmb_ai_key_presets.configure(values=labels)
            if labels:
                self.ai_key_preset_var.set(labels[0])
            else:
                self.ai_key_preset_var.set("")
        except Exception as e:
            if not silent:
                messagebox.showerror("读取失败", f"读取 Key 预设失败：\n{e}")

    def _apply_selected_ai_key_preset(self) -> None:
        label = self.ai_key_preset_var.get().strip()
        if not label:
            return
        key = self._ai_key_preset_map.get(label, "").strip()
        if not key:
            return
        self.ai_api_key_var.set(key)
        self._save_ai_key_to_config()
        self.status_var.set("已切换 AI Key")

    def toggle_ai_chat_panel(self) -> None:
        if self.ai_chat_window is None or (not self.ai_chat_window.winfo_exists()):
            self._build_ai_chat_window()

        if self._ai_chat_visible:
            self._hide_ai_chat_window()
            return

        assert self.ai_chat_window is not None
        self.ai_chat_window.deiconify()
        self.ai_chat_window.lift()
        self.ai_chat_window.focus_force()
        self._ai_chat_visible = True
        self.btn_toggle_ai_chat.configure(text="关闭AI直聊")
        self.status_var.set("AI 直聊已打开")

    def _on_ai_chat_send_shortcut(self, _: tk.Event) -> str:
        self.send_ai_chat()
        return "break"

    def _on_ai_chat_newline_shortcut(self, _: tk.Event) -> None:
        # Keep default newline behavior for Shift+Enter.
        return None

    def _append_ai_chat(self, role: str, text: str) -> None:
        ts = time.strftime("%H:%M:%S")
        prefix = "你" if role == "user" else "AI"
        self.ai_chat_text.configure(state="normal")
        self.ai_chat_text.insert("end", f"[{ts}] {prefix}:\n{text.strip()}\n\n")
        self.ai_chat_text.see("end")
        self.ai_chat_text.configure(state="disabled")

    def clear_ai_chat(self) -> None:
        self.ai_chat_text.configure(state="normal")
        self.ai_chat_text.delete("1.0", "end")
        self.ai_chat_text.configure(state="disabled")
        self._ai_chat_history.clear()
        self.status_var.set("AI 直聊已清空")

    def send_ai_chat(self) -> None:
        if self._ai_chat_busy:
            return

        cfg_path = self._validate_config_path()
        if cfg_path is None:
            return

        prompt = self.ai_chat_input.get("1.0", "end").strip()
        if not prompt:
            return

        self._ai_chat_busy = True
        self.btn_ai_send.configure(state="disabled")
        self.status_var.set("AI 直聊请求中...")
        self._append_ai_chat("user", prompt)
        self.ai_chat_input.delete("1.0", "end")

        def worker() -> None:
            try:
                cfg = load_config(cfg_path)
                recent_messages = list(self._ai_chat_history)
                reply = _ask_ai_reply(cfg, prompt, recent_messages=recent_messages)
                self._ai_chat_history.append({"role": "user", "content": prompt})
                self._ai_chat_history.append({"role": "assistant", "content": reply})

                def on_ok() -> None:
                    self._append_ai_chat("assistant", reply)
                    self.status_var.set("AI 直聊完成")
                    self._ai_chat_busy = False
                    self.btn_ai_send.configure(state="normal")

                self.root.after(0, on_ok)
            except Exception as e:
                msg = str(e).strip() or repr(e)

                def on_err() -> None:
                    self._append_ai_chat("assistant", f"请求失败：{msg}")
                    self._append_log(f"[gui][ai-chat] 失败：{msg}\n")
                    self.status_var.set("AI 直聊失败")
                    self._ai_chat_busy = False
                    self.btn_ai_send.configure(state="normal")

                self.root.after(0, on_err)

        threading.Thread(target=worker, daemon=True).start()

    def _load_ai_prompt_from_config(self, silent: bool = False) -> None:
        cfg = self._validate_config_path()
        if cfg is None:
            return
        try:
            text = cfg.read_text(encoding="utf-8")
            prompt = ""
            try:
                data = yaml.safe_load(text) or {}
                prompt = str(data.get("ai_system_prompt") or "")
            except Exception:
                # YAML 解析失败时回退到正则，至少保证 GUI 可继续编辑修复。
                m = re.search(r"^\s*ai_system_prompt\s*:\s*(.*)$", text, flags=re.MULTILINE)
                if m:
                    prompt = (m.group(1) or "").strip()

            if not prompt:
                self.text_ai_prompt.delete("1.0", "end")
                return

            if (prompt.startswith('"') and prompt.endswith('"')) or (prompt.startswith("'") and prompt.endswith("'")):
                prompt = prompt[1:-1]
            self.text_ai_prompt.delete("1.0", "end")
            self.text_ai_prompt.insert("1.0", prompt)
        except Exception as e:
            if not silent:
                messagebox.showerror("读取失败", f"读取配置中的 AI 提示词失败：\n{e}")

    def _save_ai_prompt_to_config(self) -> None:
        cfg = self._validate_config_path()
        if cfg is None:
            return

        prompt = self.text_ai_prompt.get("1.0", "end").strip()

        try:
            text = cfg.read_text(encoding="utf-8")
            text = self._upsert_multiline_key(text, "ai_system_prompt", prompt)

            cfg.write_text(text, encoding="utf-8")
            self._append_log("[gui] 已保存 AI 提示词到配置文件\n")
            self.status_var.set("AI 提示词已保存")
        except Exception as e:
            messagebox.showerror("保存失败", f"写入提示词失败：\n{e}")

    def _browse_config(self) -> None:
        selected = filedialog.askopenfilename(
            title="选择配置文件",
            filetypes=[("YAML 文件", "*.yaml *.yml"), ("所有文件", "*.*")],
        )
        if selected:
            self.config_path_var.set(selected)
            self._load_ai_key_from_config(silent=True)
            self._load_ai_key_presets_from_config(silent=True)
            self._load_bili_cookie_from_config(silent=True)
            self._load_ai_prompt_from_config(silent=True)
            self._load_runtime_switches_from_config(silent=True)
            self._load_delivery_settings_from_config(silent=True)
            self._apply_delivery_mode_ui()

    def _toggle_key_visibility(self) -> None:
        self.entry_ai_key.configure(show="" if self.show_key_var.get() else "*")

    def _load_ai_key_from_config(self, silent: bool = False) -> None:
        cfg = self._validate_config_path()
        if cfg is None:
            return
        try:
            text = cfg.read_text(encoding="utf-8")
            m = re.search(r"^\s*ai_api_key\s*:\s*(.*)$", text, flags=re.MULTILINE)
            if not m:
                self.ai_api_key_var.set("")
                return
            raw = (m.group(1) or "").strip()
            if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
                raw = raw[1:-1]
            self.ai_api_key_var.set(raw)
        except Exception as e:
            if not silent:
                messagebox.showerror("读取失败", f"读取配置中的 AI Key 失败：\n{e}")

    def _save_ai_key_to_config(self) -> None:
        cfg = self._validate_config_path()
        if cfg is None:
            return

        key = self.ai_api_key_var.get().strip()
        escaped = key.replace("\\", "\\\\").replace('"', '\\"')
        replacement = f'ai_api_key: "{escaped}"'

        try:
            text = cfg.read_text(encoding="utf-8")
            if re.search(r"^\s*ai_api_key\s*:\s*.*$", text, flags=re.MULTILINE):
                text = re.sub(
                    r"^\s*ai_api_key\s*:\s*.*$",
                    replacement,
                    text,
                    count=1,
                    flags=re.MULTILINE,
                )
            else:
                if not text.endswith("\n"):
                    text += "\n"
                text += replacement + "\n"

            cfg.write_text(text, encoding="utf-8")
            self._append_log("[gui] 已保存 AI API Key 到配置文件\n")
            self._load_ai_key_presets_from_config(silent=True)
            self.status_var.set("AI Key 已保存")
        except Exception as e:
            messagebox.showerror("保存失败", f"写入配置失败：\n{e}")

    def _load_bili_cookie_from_config(self, silent: bool = False) -> None:
        cfg = self._validate_config_path()
        if cfg is None:
            return
        try:
            text = cfg.read_text(encoding="utf-8")
            m = re.search(r"^\s*bilibili_cookie\s*:\s*(.*)$", text, flags=re.MULTILINE)
            if not m:
                self.bili_cookie_var.set("")
                return
            raw = (m.group(1) or "").strip()
            if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
                raw = raw[1:-1]
            self.bili_cookie_var.set(raw)
        except Exception as e:
            if not silent:
                messagebox.showerror("读取失败", f"读取配置中的 Cookie 失败：\n{e}")

    def _save_bili_cookie_to_config(self) -> None:
        cfg = self._validate_config_path()
        if cfg is None:
            return

        cookie = self.bili_cookie_var.get().strip()
        escaped = cookie.replace("\\", "\\\\").replace('"', '\\"')
        replacement = f'bilibili_cookie: "{escaped}"'

        try:
            text = cfg.read_text(encoding="utf-8")
            if re.search(r"^\s*bilibili_cookie\s*:\s*.*$", text, flags=re.MULTILINE):
                text = re.sub(
                    r"^\s*bilibili_cookie\s*:\s*.*$",
                    replacement,
                    text,
                    count=1,
                    flags=re.MULTILINE,
                )
            else:
                if not text.endswith("\n"):
                    text += "\n"
                text += replacement + "\n"

            cfg.write_text(text, encoding="utf-8")
            self._append_log("[gui] 已保存 B站 Cookie 到配置文件\n")
            self.status_var.set("Cookie 已保存")
        except Exception as e:
            messagebox.showerror("保存失败", f"写入 Cookie 失败：\n{e}")

    def _load_runtime_switches_from_config(self, silent: bool = False) -> None:
        cfg = self._validate_config_path()
        if cfg is None:
            return
        try:
            text = cfg.read_text(encoding="utf-8")
            self.enable_dynamic_polling_var.set(
                self._extract_bool_value(text, "enable_dynamic_polling", default=True)
            )
            self.enable_dynamic_startup_baseline_var.set(
                self._extract_bool_value(text, "enable_dynamic_startup_baseline", default=True)
            )
            self.enable_ai_reply_var.set(
                self._extract_bool_value(text, "enable_ai_reply", default=False)
            )
            self.enable_send_interval_var.set(
                self._extract_bool_value(text, "ai_send_interval_enabled", default=False)
            )
            self.send_interval_sec_var.set(
                f"{self._extract_float_value(text, 'ai_send_interval_sec', default=0.0):g}"
            )
        except Exception as e:
            if not silent:
                messagebox.showerror("读取失败", f"读取开关配置失败：\n{e}")

    def _is_qq_platform(self) -> bool:
        p = (self.delivery_platform_var.get() or "").strip().lower()
        return p in {"qq", "onebot", "qq_onebot", "napcat", "gocq", "go-cqhttp"}

    def _apply_delivery_mode_ui(self) -> None:
        if self._is_qq_platform():
            self.btn_adb_fix.configure(state="disabled")
        else:
            self.btn_adb_fix.configure(state=("disabled" if self._adb_fix_running else "normal"))

    def _load_delivery_settings_from_config(self, silent: bool = False) -> None:
        cfg = self._validate_config_path()
        if cfg is None:
            return
        try:
            text = cfg.read_text(encoding="utf-8")
            platform = self._extract_text_value(text, "delivery_platform", default="qq_onebot").strip() or "qq_onebot"
            qq_url = self._extract_text_value(text, "qq_onebot_url", default="http://127.0.0.1:3000").strip() or "http://127.0.0.1:3000"
            qq_gid = self._extract_text_value(text, "qq_group_id", default="").strip()
            qq_uid = self._extract_text_value(text, "qq_user_id", default="").strip()
            self.delivery_platform_var.set(platform)
            self.qq_onebot_url_var.set(qq_url)
            self.qq_group_id_var.set(qq_gid)
            self.qq_user_id_var.set(qq_uid)
        except Exception as e:
            if not silent:
                messagebox.showerror("读取失败", f"读取 QQ 配置失败：\n{e}")

    def _save_delivery_settings_to_config(self) -> None:
        cfg = self._validate_config_path()
        if cfg is None:
            return

        platform = (self.delivery_platform_var.get() or "qq_onebot").strip() or "qq_onebot"
        qq_url = (self.qq_onebot_url_var.get() or "").strip() or "http://127.0.0.1:3000"
        qq_gid_raw = (self.qq_group_id_var.get() or "").strip()
        qq_uid_raw = (self.qq_user_id_var.get() or "").strip()

        def _normalize_id(raw: str, label: str) -> str:
            if not raw:
                return "null"
            try:
                n = int(raw)
            except Exception as e:
                raise ValueError(f"{label} 必须是整数") from e
            if n <= 0:
                raise ValueError(f"{label} 必须 > 0")
            return str(n)

        try:
            gid_val = _normalize_id(qq_gid_raw, "群号")
            uid_val = _normalize_id(qq_uid_raw, "账号")

            text = cfg.read_text(encoding="utf-8")
            text = self._upsert_text_key(text, "delivery_platform", platform)
            text = self._upsert_text_key(text, "qq_onebot_url", qq_url)

            gid_pattern = r"^\s*qq_group_id\s*:\s*.*$"
            gid_repl = f"qq_group_id: {gid_val}"
            if re.search(gid_pattern, text, flags=re.MULTILINE):
                text = re.sub(gid_pattern, gid_repl, text, count=1, flags=re.MULTILINE)
            else:
                text = text.rstrip("\n") + "\n" + gid_repl + "\n"

            uid_pattern = r"^\s*qq_user_id\s*:\s*.*$"
            uid_repl = f"qq_user_id: {uid_val}"
            if re.search(uid_pattern, text, flags=re.MULTILINE):
                text = re.sub(uid_pattern, uid_repl, text, count=1, flags=re.MULTILINE)
            else:
                text = text.rstrip("\n") + "\n" + uid_repl + "\n"

            cfg.write_text(text, encoding="utf-8")
            self._append_log(
                f"[gui] 已保存 QQ 配置：platform={platform} url={qq_url} group={gid_val} user={uid_val}\n"
            )
            self.status_var.set("QQ 配置已保存")
            self._apply_delivery_mode_ui()
        except Exception as e:
            messagebox.showerror("保存失败", f"写入 QQ 配置失败：\n{e}")

    def _extract_bool_value(self, text: str, key: str, default: bool) -> bool:
        m = re.search(rf"^\s*{re.escape(key)}\s*:\s*(.*)$", text, flags=re.MULTILINE)
        if not m:
            return default
        raw = (m.group(1) or "").strip().strip('"').strip("'").lower()
        if raw in {"true", "yes", "on", "1"}:
            return True
        if raw in {"false", "no", "off", "0"}:
            return False
        return default

    def _extract_text_value(self, text: str, key: str, default: str = "") -> str:
        m = re.search(rf"^\s*{re.escape(key)}\s*:\s*(.*)$", text, flags=re.MULTILINE)
        if not m:
            return default
        raw = (m.group(1) or "").strip()
        if raw.lower() in {"null", "none", "~"}:
            return ""
        if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
            raw = raw[1:-1]
        return raw

    def _extract_float_value(self, text: str, key: str, default: float = 0.0) -> float:
        raw = self._extract_text_value(text, key, default=str(default)).strip()
        try:
            return float(raw)
        except Exception:
            return float(default)

    def _upsert_bool_key(self, text: str, key: str, value: bool) -> str:
        replacement = f"{key}: {'true' if value else 'false'}"
        pattern = rf"^\s*{re.escape(key)}\s*:\s*.*$"
        if re.search(pattern, text, flags=re.MULTILINE):
            return re.sub(pattern, replacement, text, count=1, flags=re.MULTILINE)
        if not text.endswith("\n"):
            text += "\n"
        return text + replacement + "\n"

    def _upsert_text_key(self, text: str, key: str, value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        replacement = f'{key}: "{escaped}"'
        pattern = rf"^\s*{re.escape(key)}\s*:\s*.*$"
        if re.search(pattern, text, flags=re.MULTILINE):
            return re.sub(pattern, replacement, text, count=1, flags=re.MULTILINE)
        if not text.endswith("\n"):
            text += "\n"
        return text + replacement + "\n"

    def _upsert_number_key(self, text: str, key: str, value: float) -> str:
        replacement = f"{key}: {value:g}"
        pattern = rf"^\s*{re.escape(key)}\s*:\s*.*$"
        if re.search(pattern, text, flags=re.MULTILINE):
            return re.sub(pattern, replacement, text, count=1, flags=re.MULTILINE)
        if not text.endswith("\n"):
            text += "\n"
        return text + replacement + "\n"

    def _upsert_multiline_key(self, text: str, key: str, value: str) -> str:
        lines = text.splitlines()
        out: list[str] = []
        i = 0
        inserted = False
        key_re = re.compile(rf"^\s*{re.escape(key)}\s*:")
        top_key_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*:")

        def append_block() -> None:
            out.append(f"{key}: |-")
            if value:
                for ln in value.splitlines():
                    out.append(f"  {ln}")

        while i < len(lines):
            line = lines[i]
            if key_re.match(line):
                append_block()
                inserted = True
                i += 1
                while i < len(lines):
                    cur = lines[i]
                    if top_key_re.match(cur):
                        break
                    i += 1
                continue
            out.append(line)
            i += 1

        if not inserted:
            if out and out[-1].strip() != "":
                out.append("")
            append_block()

        return "\n".join(out).rstrip("\n") + "\n"

    def _save_runtime_switches_to_config(self) -> None:
        cfg = self._validate_config_path()
        if cfg is None:
            return

        try:
            text = cfg.read_text(encoding="utf-8")
            text = self._upsert_bool_key(
                text,
                "enable_dynamic_polling",
                bool(self.enable_dynamic_polling_var.get()),
            )
            text = self._upsert_bool_key(
                text,
                "enable_dynamic_startup_baseline",
                bool(self.enable_dynamic_startup_baseline_var.get()),
            )
            text = self._upsert_bool_key(
                text,
                "enable_ai_reply",
                bool(self.enable_ai_reply_var.get()),
            )
            send_interval_enabled = bool(self.enable_send_interval_var.get())
            send_interval_sec = 0.0
            try:
                send_interval_sec = max(0.0, float((self.send_interval_sec_var.get() or "0").strip()))
            except Exception:
                send_interval_sec = 0.0
                self.send_interval_sec_var.set("0")
            text = self._upsert_bool_key(text, "ai_send_interval_enabled", send_interval_enabled)
            text = self._upsert_number_key(text, "ai_send_interval_sec", send_interval_sec)
            cfg.write_text(text, encoding="utf-8")
            self._append_log(
                f"[gui] 已保存开关：轮询={'开' if self.enable_dynamic_polling_var.get() else '关'}，"
                f"启动基线={'开' if self.enable_dynamic_startup_baseline_var.get() else '关'}，"
                f"AI={'开' if self.enable_ai_reply_var.get() else '关'}，"
                f"发送间隔={'开' if send_interval_enabled else '关'}({send_interval_sec:g}s)\n"
            )
        except Exception as e:
            messagebox.showerror("保存失败", f"写入开关失败：\n{e}")

    def _validate_config_path(self) -> Path | None:
        path = Path(self.config_path_var.get().strip())
        if not path.exists():
            messagebox.showerror("配置错误", f"配置文件不存在：\n{path}")
            return None
        return path

    def _resolve_sqlite_path(self, cfg_path: Path) -> Path:
        cfg = load_config(cfg_path)
        db_path = Path(cfg.sqlite_path)
        if not db_path.is_absolute():
            db_path = cfg_path.parent / db_path
        return db_path

    def show_fans_curve(self) -> None:
        cfg_path = self._validate_config_path()
        if cfg_path is None:
            return

        try:
            cfg = load_config(cfg_path)
            db_path = self._resolve_sqlite_path(cfg_path)
            store = StateStore(db_path)
            uids = get_target_uids(cfg)
            if not uids:
                messagebox.showwarning("无目标账号", "配置中没有 bilibili_uid/bilibili_uids，无法绘制粉丝曲线。")
                return
            exclude_uids = {int(x) for x in list(getattr(cfg, "ai_fans_exclude_uids", []) or []) if int(x) > 0}
            series_map: dict[int, list[tuple[int, int, str]]] = {}
            for uid in uids:
                if uid in exclude_uids:
                    continue
                rows = store.get_fan_stat_series(uid)
                if rows:
                    series_map[uid] = rows
            if not series_map:
                messagebox.showwarning("暂无数据", "数据库中尚无粉丝统计快照，请先运行一段时间后再查看。")
                return
            self._open_fans_curve_window(series_map)
        except Exception as e:
            messagebox.showerror("绘图失败", f"生成粉丝曲线失败：\n{e}")

    def _open_fans_curve_window(self, series_map: dict[int, list[tuple[int, int, str]]]) -> None:
        win = tk.Toplevel(self.root)
        win.title("粉丝数曲线")
        win.geometry("1080x700")
        win.minsize(860, 520)

        header = ttk.Label(win, text="粉丝数趋势（分账号独立绘制）", style="Card.TLabel")
        header.pack(anchor="w", padx=10, pady=(8, 2))

        sub = ttk.Label(win, text="每个账号单独一张子图，节点已标注粉丝数", style="Status.TLabel")
        sub.pack(anchor="w", padx=10, pady=(0, 6))

        chart_frame = ttk.Frame(win)
        chart_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        chart_frame.columnconfigure(0, weight=1)
        chart_frame.rowconfigure(0, weight=1)

        canvas = tk.Canvas(chart_frame, background="#FFFFFF", highlightthickness=0)
        x_scroll = ttk.Scrollbar(chart_frame, orient="horizontal", command=canvas.xview)
        y_scroll = ttk.Scrollbar(chart_frame, orient="vertical", command=canvas.yview)
        canvas.configure(xscrollcommand=x_scroll.set, yscrollcommand=y_scroll.set)

        canvas.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")

        def _wheel_units(event: tk.Event) -> int:
            # Windows/macOS 使用 delta，Linux 常见 Button-4/5。
            if hasattr(event, "delta") and int(getattr(event, "delta", 0) or 0) != 0:
                return -3 if int(event.delta) > 0 else 3
            num = int(getattr(event, "num", 0) or 0)
            if num == 4:
                return -3
            if num == 5:
                return 3
            return 0

        def _on_mousewheel(event: tk.Event) -> None:
            step = _wheel_units(event)
            if step:
                canvas.yview_scroll(step, "units")

        def _on_shift_mousewheel(event: tk.Event) -> None:
            step = _wheel_units(event)
            if step:
                canvas.xview_scroll(step, "units")

        # 滚轮支持：普通滚轮上下滚，Shift+滚轮左右滚。
        canvas.bind("<MouseWheel>", _on_mousewheel)
        canvas.bind("<Shift-MouseWheel>", _on_shift_mousewheel)
        canvas.bind("<Button-4>", _on_mousewheel)
        canvas.bind("<Button-5>", _on_mousewheel)
        canvas.bind("<Shift-Button-4>", _on_shift_mousewheel)
        canvas.bind("<Shift-Button-5>", _on_shift_mousewheel)
        canvas.bind("<Enter>", lambda _e: canvas.focus_set())

        palette = [
            "#1E88E5",
            "#E53935",
            "#43A047",
            "#FB8C00",
            "#8E24AA",
            "#00897B",
            "#3949AB",
            "#6D4C41",
        ]

        def redraw(_: tk.Event | None = None) -> None:
            viewport_w = max(420, canvas.winfo_width())
            viewport_h = max(260, canvas.winfo_height())
            canvas.delete("all")

            all_points = [pt for rows in series_map.values() for pt in rows]
            min_x = min(pt[0] for pt in all_points)
            max_x = max(pt[0] for pt in all_points)
            if max_x == min_x:
                max_x += 3600

            keys = sorted(series_map.keys())
            count = len(keys)
            outer_left, outer_right = 86, 22
            outer_top, outer_bottom = 14, 22
            gap = 16
            max_points = max(len(v) for v in series_map.values()) if series_map else 1

            # 让分析视图可滚动：点越多横向越宽，账号越多纵向越高。
            pane_h = 170
            min_step_x = 74
            content_w = outer_left + outer_right + max(280, (max_points - 1) * min_step_x)
            content_h = outer_top + outer_bottom + count * pane_h + max(0, count - 1) * gap
            virtual_w = max(viewport_w, content_w)
            virtual_h = max(viewport_h, content_h)
            pane_w = max(280, virtual_w - outer_left - outer_right)

            canvas.configure(scrollregion=(0, 0, virtual_w, virtual_h))

            def sx(ts: int) -> float:
                return outer_left + (ts - min_x) * pane_w / (max_x - min_x)

            for idx, uid in enumerate(keys):
                rows = series_map[uid]
                color = palette[idx % len(palette)]

                pane_top = outer_top + idx * (pane_h + gap)
                pane_bottom = pane_top + pane_h
                plot_top = pane_top + 22
                plot_bottom = pane_bottom - 30
                plot_h = max(60, plot_bottom - plot_top)

                min_y = min(item[1] for item in rows)
                max_y = max(item[1] for item in rows)
                pad_y = max(2, int((max_y - min_y) * 0.12))
                y0 = min_y - pad_y
                y1 = max_y + pad_y
                if y1 <= y0:
                    y1 = y0 + 1

                def sy(val: int) -> float:
                    return plot_top + (y1 - val) * plot_h / (y1 - y0)

                canvas.create_rectangle(outer_left, pane_top, outer_left + pane_w, pane_bottom, outline="#CBD5E1")

                latest = rows[-1]
                uname = latest[2] or str(uid)
                title = f"{uname} ({uid})  最新: {latest[1]}"
                canvas.create_text(outer_left + 8, pane_top + 11, text=title, anchor="w", fill="#1F2937", font=("Microsoft YaHei UI", 9, "bold"))

                ticks = 4
                for i in range(ticks + 1):
                    yv = y0 + (y1 - y0) * i / ticks
                    yy = sy(int(yv))
                    canvas.create_line(outer_left, yy, outer_left + pane_w, yy, fill="#EEF2FF")
                    canvas.create_text(outer_left - 8, yy, text=str(int(yv)), anchor="e", fill="#475569", font=("Consolas", 8))

                pts: list[float] = []
                for ts, val, _ in rows:
                    pts.extend([sx(ts), sy(val)])
                if len(pts) >= 4:
                    canvas.create_line(*pts, fill=color, width=2.2, smooth=True)

                # 先画所有节点，再对关键点和抽样点标数，避免密集重叠。
                point_pos: list[tuple[float, float, int]] = []
                for ts, val, _ in rows:
                    px = sx(ts)
                    py = sy(val)
                    canvas.create_oval(px - 2.6, py - 2.6, px + 2.6, py + 2.6, fill=color, outline=color)
                    point_pos.append((px, py, val))

                idx_min = min(range(len(rows)), key=lambda i: rows[i][1])
                idx_max = max(range(len(rows)), key=lambda i: rows[i][1])
                max_labels = max(5, int(pane_w // 95))
                step = max(1, (len(rows) + max_labels - 1) // max_labels)
                label_indices = {0, len(rows) - 1, idx_min, idx_max}
                for i in range(0, len(rows), step):
                    label_indices.add(i)

                occupied: list[tuple[float, float, float, float]] = []

                def _overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
                    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])

                for p_i in sorted(label_indices):
                    px, py, val = point_pos[p_i]
                    text = str(val)
                    tw = max(16.0, len(text) * 6.6)
                    th = 11.0
                    base_offset = -12 if (p_i % 2 == 0) else 14
                    ty = py + base_offset
                    ty = max(plot_top + 8, min(plot_bottom - 8, ty))
                    tx = px + 4

                    box = (tx - 1, ty - th + 1, tx + tw + 1, ty + 2)
                    tries = 0
                    while any(_overlap(box, ex) for ex in occupied) and tries < 8:
                        shift = 10 + tries * 2
                        ty = py - shift if (tries % 2 == 0) else py + shift
                        ty = max(plot_top + 8, min(plot_bottom - 8, ty))
                        box = (tx - 1, ty - th + 1, tx + tw + 1, ty + 2)
                        tries += 1

                    occupied.append(box)
                    canvas.create_rectangle(box[0], box[1], box[2], box[3], fill="#FFFFFF", outline="")
                    canvas.create_text(tx, ty, text=text, anchor="sw", fill="#334155", font=("Consolas", 8))

                x_ticks = min(6, max(2, len(rows) - 1))
                for i in range(x_ticks + 1):
                    xv = int(min_x + (max_x - min_x) * i / x_ticks)
                    xx = sx(xv)
                    canvas.create_line(xx, plot_bottom, xx, plot_bottom + 4, fill="#64748B")
                    label = time.strftime("%m-%d %H:%M", time.localtime(xv))
                    canvas.create_text(xx, plot_bottom + 7, text=label, anchor="n", fill="#475569", font=("Consolas", 8))

        canvas.bind("<Configure>", redraw)
        redraw()

    def _load_adb_settings(self, cfg: Path) -> tuple[str, str]:
        adb_cmd = "adb"
        udid = ""
        try:
            text = cfg.read_text(encoding="utf-8")
            adb_cmd = self._extract_text_value(text, "android_adb_path", default="adb") or "adb"
            udid = self._extract_text_value(text, "android_udid", default="")
        except Exception:
            pass
        return adb_cmd, udid

    def _run_adb_command(self, adb_cmd: str, args: list[str], timeout_sec: int = 12) -> tuple[int, str]:
        try:
            p = subprocess.run(
                [adb_cmd, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                cwd=str(self.project_root),
            )
        except Exception as e:
            return (1, str(e))
        out = (p.stdout or "") + (p.stderr or "")
        return (int(p.returncode), out.strip())

    def _probe_url(self, url: str, proxy_url: str | None, timeout_sec: int = 8) -> tuple[bool, str]:
        handlers: list[urllib.request.BaseHandler] = []
        if proxy_url:
            handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                code = getattr(resp, "status", 200)
                return (200 <= int(code) < 400, f"HTTP {code}")
        except urllib.error.HTTPError as e:
            return (False, f"HTTPError {e.code}")
        except Exception as e:
            return (False, f"{type(e).__name__}: {e}")

    def _score_proxy(self, proxy_url: str | None) -> tuple[int, list[str]]:
        tests = [
            ("schedule", "https://asoulcalendar.com/api/lives"),
            ("search", "https://duckduckgo.com/?q=asoul"),
            ("bilibili", "https://www.bilibili.com"),
        ]
        score = 0
        details: list[str] = []
        for name, url in tests:
            ok, msg = self._probe_url(url, proxy_url=proxy_url)
            if ok:
                score += 1
            details.append(f"{name}={'ok' if ok else 'fail'}({msg})")
        return score, details

    def _parse_online_devices(self, adb_devices_output: str) -> list[str]:
        out: list[str] = []
        for line in (adb_devices_output or "").splitlines():
            s = line.strip()
            if (not s) or s.lower().startswith("list of devices attached"):
                continue
            parts = s.split()
            if len(parts) >= 2 and parts[1] == "device":
                out.append(parts[0])
        return out

    def _parse_device_states(self, adb_devices_output: str) -> dict[str, str]:
        states: dict[str, str] = {}
        for line in (adb_devices_output or "").splitlines():
            s = line.strip()
            if (not s) or s.lower().startswith("list of devices attached"):
                continue
            parts = s.split()
            if len(parts) >= 2:
                states[parts[0]] = parts[1]
        return states

    def repair_adb(self) -> None:
        if self._adb_fix_running:
            return
        cfg = self._validate_config_path()
        if cfg is None:
            return

        self._adb_fix_running = True
        self.btn_adb_fix.configure(state="disabled")
        self.status_var.set("正在执行 ADB 一键重连...")
        self._append_log("[gui][adb] 开始一键重连流程...\n")

        def worker() -> None:
            adb_cmd, udid = self._load_adb_settings(cfg)
            self._log_queue.put(f"[gui][adb] 使用 adb: {adb_cmd}\n")
            self._log_queue.put(f"[gui][adb] 配置 udid: {udid or '未设置'}\n")

            steps: list[tuple[str, list[str], int]] = [
                ("kill-server", ["kill-server"], 10),
                ("start-server", ["start-server"], 10),
                ("reconnect offline", ["reconnect", "offline"], 12),
            ]
            for label, cmd_args, timeout_sec in steps:
                rc, out = self._run_adb_command(adb_cmd, cmd_args, timeout_sec=timeout_sec)
                self._log_queue.put(f"[gui][adb] > {label} (rc={rc})\n")
                if out:
                    self._log_queue.put(out + "\n")

            candidates: list[str] = []
            if udid and (":" in udid):
                candidates.append(udid)
            candidates.extend(["127.0.0.1:5555", "127.0.0.1:7555", "127.0.0.1:62001"])
            dedup: list[str] = []
            for item in candidates:
                if item not in dedup:
                    dedup.append(item)

            for target in dedup:
                rc, out = self._run_adb_command(adb_cmd, ["connect", target], timeout_sec=20)
                self._log_queue.put(f"[gui][adb] > connect {target} (rc={rc})\n")
                if out:
                    self._log_queue.put(out + "\n")

            rc, out = self._run_adb_command(adb_cmd, ["devices", "-l"], timeout_sec=10)
            self._log_queue.put(f"[gui][adb] > devices -l (rc={rc})\n")
            if out:
                self._log_queue.put(out + "\n")
            states = self._parse_device_states(out)
            online = [k for k, v in states.items() if v == "device"]

            # offline 常见于模拟器重连后的僵尸连接：主动断开再重连一次。
            offline_targets = [k for k, v in states.items() if v == "offline"]
            if offline_targets:
                self._log_queue.put(
                    f"[gui][adb] 检测到 offline 设备：{', '.join(offline_targets)}，尝试断开重连...\n"
                )
                for target in offline_targets:
                    rc, out = self._run_adb_command(adb_cmd, ["disconnect", target], timeout_sec=10)
                    self._log_queue.put(f"[gui][adb] > disconnect {target} (rc={rc})\n")
                    if out:
                        self._log_queue.put(out + "\n")

                for target in dedup:
                    rc, out = self._run_adb_command(adb_cmd, ["connect", target], timeout_sec=20)
                    self._log_queue.put(f"[gui][adb] > reconnect {target} (rc={rc})\n")
                    if out:
                        self._log_queue.put(out + "\n")

                # 给设备注册一些时间，再轮询状态。
                for i in range(3):
                    time.sleep(1.2)
                    rc2, out2 = self._run_adb_command(adb_cmd, ["devices", "-l"], timeout_sec=10)
                    self._log_queue.put(f"[gui][adb] > devices -l poll#{i + 1} (rc={rc2})\n")
                    if out2:
                        self._log_queue.put(out2 + "\n")
                    states = self._parse_device_states(out2)
                    online = [k for k, v in states.items() if v == "device"]
                    if online:
                        break

            ok = bool(online)

            if ok and udid and (udid not in online) and len(online) == 1:
                new_udid = online[0]
                try:
                    cfg_text = cfg.read_text(encoding="utf-8")
                    cfg_text = self._upsert_text_key(cfg_text, "android_udid", new_udid)
                    cfg.write_text(cfg_text, encoding="utf-8")
                    self._log_queue.put(
                        f"[gui][adb] 已自动修正配置 android_udid: {udid} -> {new_udid}\n"
                    )
                    udid = new_udid
                except Exception as e:
                    self._log_queue.put(f"[gui][adb] 自动修正 android_udid 失败：{e}\n")

            def finish() -> None:
                self._adb_fix_running = False
                self.btn_adb_fix.configure(state="normal")
                if ok:
                    self.status_var.set("ADB 已就绪")
                    self._append_log(f"[gui][adb] 一键重连完成，在线设备：{', '.join(online)}\n")
                else:
                    self.status_var.set("ADB 重连失败")
                    self._append_log("[gui][adb] 一键重连完成，但未检测到在线设备（device）。\n")

            self.root.after(0, finish)

        threading.Thread(target=worker, daemon=True).start()

    def repair_network(self) -> None:
        if self._net_fix_running:
            return
        cfg = self._validate_config_path()
        if cfg is None:
            return

        self._net_fix_running = True
        self.btn_net_fix.configure(state="disabled")
        self.status_var.set("正在执行联网一键修复...")
        self._append_log("[gui][net] 开始联网一键修复流程...\n")

        result_ok = False
        result_title = "联网修复结果"
        result_lines: list[str] = []

        def worker() -> None:
            current_web_proxy = ""
            current_schedule_proxy = ""
            try:
                text = cfg.read_text(encoding="utf-8")
                current_web_proxy = self._extract_text_value(text, "ai_web_search_proxy", default="").strip()
                current_schedule_proxy = self._extract_text_value(text, "ai_schedule_proxy", default="").strip()
            except Exception as e:
                self._log_queue.put(f"[gui][net] 读取配置失败：{e}\n")

            self._log_queue.put(
                f"[gui][net] 当前代理：web={current_web_proxy or '空'}，schedule={current_schedule_proxy or '空'}\n"
            )

            direct_score, direct_details = self._score_proxy(proxy_url=None)
            self._log_queue.put(f"[gui][net] 直连检测 score={direct_score}/3 -> {'; '.join(direct_details)}\n")

            candidates: list[str] = []
            for p in [
                current_web_proxy,
                current_schedule_proxy,
                "http://127.0.0.1:7890",
                "http://127.0.0.1:7897",
                "http://127.0.0.1:10809",
            ]:
                p = (p or "").strip()
                if p and (p not in candidates):
                    candidates.append(p)

            best_proxy = ""
            best_score = -1
            best_details: list[str] = []
            for proxy in candidates:
                score, details = self._score_proxy(proxy_url=proxy)
                self._log_queue.put(
                    f"[gui][net] 代理检测 {proxy} score={score}/3 -> {'; '.join(details)}\n"
                )
                if score > best_score:
                    best_score = score
                    best_proxy = proxy
                    best_details = details

            chosen_proxy = ""
            reason = ""
            if best_score >= max(2, direct_score + 1):
                chosen_proxy = best_proxy
                reason = f"选择可用性更高的代理 {best_proxy}（{best_score}/3）"
            elif direct_score >= 2:
                chosen_proxy = ""
                reason = "直连可用，清空代理配置以避免错误代理导致联网异常"
            elif best_score >= 1:
                chosen_proxy = best_proxy
                reason = f"直连较差，回退到最优代理 {best_proxy}（{best_score}/3）"
            else:
                chosen_proxy = ""
                reason = "未找到可用代理，保留直连并建议检查本机代理软件状态"

            try:
                text = cfg.read_text(encoding="utf-8")
                text = self._upsert_text_key(text, "ai_web_search_proxy", chosen_proxy)
                text = self._upsert_text_key(text, "ai_schedule_proxy", chosen_proxy)
                cfg.write_text(text, encoding="utf-8")
                self._log_queue.put(
                    f"[gui][net] 已写入代理：ai_web_search_proxy={chosen_proxy or '空'}，"
                    f"ai_schedule_proxy={chosen_proxy or '空'}\n"
                )
                if best_details:
                    self._log_queue.put(f"[gui][net] 最优代理详情：{'; '.join(best_details)}\n")
                self._log_queue.put(f"[gui][net] 修复结论：{reason}\n")
                final_score, final_details = self._score_proxy(proxy_url=chosen_proxy or None)
                self._log_queue.put(
                    f"[gui][net] 修复后自检 score={final_score}/3 -> {'; '.join(final_details)}\n"
                )
                result_ok = final_score >= 2
                result_title = "联网修复成功" if result_ok else "联网修复完成（仍异常）"
                result_lines = [
                    f"采用代理：{chosen_proxy or '直连'}",
                    f"修复结论：{reason}",
                    f"修复后自检：{final_score}/3",
                    *[f"- {item}" for item in final_details],
                ]
                ok = True
            except Exception as e:
                self._log_queue.put(f"[gui][net] 写入配置失败：{e}\n")
                result_ok = False
                result_title = "联网修复失败"
                result_lines = [f"写入配置失败：{e}"]
                ok = False

            def finish() -> None:
                self._net_fix_running = False
                self.btn_net_fix.configure(state="normal")
                if ok:
                    self.status_var.set("联网修复完成")
                    self._append_log("[gui][net] 联网一键修复完成\n")
                    msg = "\n".join(result_lines).strip() or "已完成修复。"
                    if result_ok:
                        messagebox.showinfo(result_title, msg)
                    else:
                        messagebox.showwarning(result_title, msg)
                else:
                    self.status_var.set("联网修复失败")
                    msg = "\n".join(result_lines).strip() or "未知错误。"
                    messagebox.showerror(result_title, msg)

            self.root.after(0, finish)

        threading.Thread(target=worker, daemon=True).start()

    def _python_cmd(self) -> str:
        # 优先使用项目虚拟环境，避免落到缺少依赖的系统/conda 解释器。
        venv_python = self.project_root / ".venv" / "Scripts" / "python.exe"
        if os.name == "nt" and venv_python.exists():
            return str(venv_python)
        return sys.executable

    def _run_subprocess_stream(self, args: list[str], on_done: callable | None = None) -> None:
        try:
            create_no_window = 0x08000000 if os.name == "nt" else 0
            env = os.environ.copy()
            # 强制子进程标准输出走 UTF-8，避免 Windows 默认代码页导致中文乱码。
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=str(self.project_root),
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=create_no_window,
            )
        except Exception as e:
            self._append_log(f"[gui] 启动进程失败：{e}\n")
            if on_done:
                on_done(1)
            return

        def worker() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                self._log_queue.put(line)
            rc = proc.wait()
            self._log_queue.put(f"[gui] 进程结束，退出码：{rc}\n")
            if on_done:
                self.root.after(0, lambda: on_done(rc))

        threading.Thread(target=worker, daemon=True).start()

    def run_once(self) -> None:
        if self._oneshot_running:
            return
        cfg = self._validate_config_path()
        if cfg is None:
            return

        self._oneshot_running = True
        self.btn_run_once.configure(state="disabled")
        self.btn_smoke.configure(state="disabled")
        self.status_var.set("正在执行抓取一次...")

        args = [
            self._python_cmd(),
            "-u",
            "-m",
            "src.main",
            "--config",
            str(cfg),
            "run-once",
        ]

        def done(_: int) -> None:
            self._oneshot_running = False
            self.btn_run_once.configure(state="normal")
            self.btn_smoke.configure(state="normal")
            self.status_var.set("空闲")

        self._append_log(f"[gui] 启动命令：{' '.join(args)}\n")
        self._run_subprocess_stream(args, on_done=done)

    def chat_smoke(self) -> None:
        if self._oneshot_running:
            return
        cfg = self._validate_config_path()
        if cfg is None:
            return

        self._oneshot_running = True
        self.btn_run_once.configure(state="disabled")
        self.btn_smoke.configure(state="disabled")
        self.status_var.set("正在执行聊天连通测试...")

        msg = self.smoke_message_var.get().strip() or "GUI 连通测试"
        args = [
            self._python_cmd(),
            "-u",
            "-m",
            "src.main",
            "--config",
            str(cfg),
            "chat-smoke",
            "--message",
            msg,
        ]

        def done(_: int) -> None:
            self._oneshot_running = False
            self.btn_run_once.configure(state="normal")
            self.btn_smoke.configure(state="normal")
            self.status_var.set("空闲")

        self._append_log(f"[gui] 启动命令：{' '.join(args)}\n")
        self._run_subprocess_stream(args, on_done=done)

    def start_daemon(self) -> None:
        if self._daemon_proc and self._daemon_proc.poll() is None:
            messagebox.showinfo("监视状态", "监视已在运行中。")
            return

        cfg = self._validate_config_path()
        if cfg is None:
            return

        # 启动前先将 GUI 开关写回配置，保证本次守护进程读取到最新状态。
        self._save_runtime_switches_to_config()

        try:
            interval = int(self.interval_var.get().strip())
        except ValueError:
            messagebox.showerror("间隔错误", "轮询间隔必须是整数。")
            return

        args = [
            self._python_cmd(),
            "-u",
            "-m",
            "src.main",
            "--config",
            str(cfg),
            "run-daemon",
            "--interval",
            str(interval),
        ]

        if self.enable_chat_record_var.get():
            output_path = self.project_root / f"chat_record_{time.strftime('%Y%m%d')}.txt"
            args.extend(
                [
                    "--chat-record-output",
                    str(output_path),
                    "--chat-record-interval",
                    "30",
                ]
            )

        try:
            create_no_window = 0x08000000 if os.name == "nt" else 0
            env = os.environ.copy()
            # 强制子进程标准输出走 UTF-8，避免 Windows 默认代码页导致中文乱码。
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            self._daemon_proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=str(self.project_root),
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=create_no_window,
            )
        except Exception as e:
            self._append_log(f"[gui] 启动监视失败：{e}\n")
            self.status_var.set("启动失败")
            return

        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.status_var.set(f"监视中：每 {interval} 秒轮询")
        self._append_log(f"[gui] 启动监视：{' '.join(args)}\n")

        def worker() -> None:
            assert self._daemon_proc is not None
            assert self._daemon_proc.stdout is not None
            for line in self._daemon_proc.stdout:
                self._log_queue.put(line)
            rc = self._daemon_proc.wait()
            self._log_queue.put(f"[gui] 监视进程结束，退出码：{rc}\n")
            self.root.after(0, self._on_daemon_exit)

        threading.Thread(target=worker, daemon=True).start()

    def _on_daemon_exit(self) -> None:
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        if not self._oneshot_running:
            self.status_var.set("空闲")

    def stop_daemon(self) -> None:
        if not self._daemon_proc or self._daemon_proc.poll() is not None:
            self._on_daemon_exit()
            return

        self.status_var.set("正在停止监视...")
        try:
            self._daemon_proc.terminate()
            self._daemon_proc.wait(timeout=5)
        except Exception:
            try:
                self._daemon_proc.kill()
            except Exception:
                pass
        self._append_log("[gui] 监视已停止\n")
        self._on_daemon_exit()

    def _start_chat_record_process(self, cfg: Path) -> None:
        if self._chat_record_proc and self._chat_record_proc.poll() is None:
            return

        output_path = self.project_root / f"chat_record_{time.strftime('%Y%m%d')}.txt"
        args = [
            self._python_cmd(),
            "-u",
            "-m",
            "src.main",
            "--config",
            str(cfg),
            "chat-record-daemon",
            "--output",
            str(output_path),
            "--interval",
            "30",
        ]

        try:
            create_no_window = 0x08000000 if os.name == "nt" else 0
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            self._chat_record_proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=str(self.project_root),
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=create_no_window,
            )
            self._append_log(f"[gui] 聊天持续记录已启动：{' '.join(args)}\n")
        except Exception as e:
            self._append_log(f"[gui] 启动聊天持续记录失败：{e}\n")
            self._chat_record_proc = None
            return

        def worker() -> None:
            assert self._chat_record_proc is not None
            assert self._chat_record_proc.stdout is not None
            for line in self._chat_record_proc.stdout:
                self._log_queue.put(line)
            rc = self._chat_record_proc.wait()
            self._log_queue.put(f"[gui] 聊天持续记录进程结束，退出码：{rc}\n")

        threading.Thread(target=worker, daemon=True).start()

    def _stop_chat_record_process(self) -> None:
        if not self._chat_record_proc or self._chat_record_proc.poll() is not None:
            return

        try:
            self._chat_record_proc.terminate()
            self._chat_record_proc.wait(timeout=5)
        except Exception:
            try:
                self._chat_record_proc.kill()
            except Exception:
                pass
        self._append_log("[gui] 聊天持续记录已停止\n")

    def clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self.qm_text.configure(state="normal")
        self.qm_text.delete("1.0", "end")
        self.qm_text.configure(state="disabled")

    def _append_log(self, msg: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _append_qm_log(self, msg: str) -> None:
        self.qm_text.configure(state="normal")
        self.qm_text.insert("end", msg)
        self.qm_text.see("end")
        self.qm_text.configure(state="disabled")

    def _append_detected_qm_content(self, line: str) -> None:
        marker = "[ai-reply][detected]"
        idx = line.find(marker)
        if idx < 0:
            return

        content = line[idx + len(marker) :].strip()
        if not content:
            return

        ts = time.strftime("%H:%M:%S")
        self._append_qm_log(f"[{ts}] {content}\n")

    def _poll_log_queue(self) -> None:
        try:
            while True:
                line = self._log_queue.get_nowait()
                self._append_log(line)
                if "[ai-reply][detected]" in line:
                    self._append_detected_qm_content(line)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_log_queue)

    def _on_close(self) -> None:
        if self._daemon_proc and self._daemon_proc.poll() is None:
            if not messagebox.askyesno("退出确认", "监视仍在运行，是否停止并退出？"):
                return
            self.stop_daemon()
        if self.ai_chat_window is not None and self.ai_chat_window.winfo_exists():
            self.ai_chat_window.destroy()
        self.root.destroy()


def main() -> int:
    root = tk.Tk()
    BotGui(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
