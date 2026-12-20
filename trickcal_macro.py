import json
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
import traceback
import cv2
import mss
import numpy as np
import pyautogui

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.05

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

COIN_IMG = os.path.join(BASE_DIR, "coin.png")
PAUSE_IMG = os.path.join(BASE_DIR, "pause.png")
RETRY_IMG = os.path.join(BASE_DIR, "retry.png")
DEBUG_RETRY_IMG = os.path.join(BASE_DIR, "debug_retry.png")
SETTINGS_FILE = os.path.join(BASE_DIR, "macro_settings.json")
SHORTCUT_FLAG_FILE = os.path.join(BASE_DIR, ".shortcut_prompted")

# 초기 기본값
DEFAULT_COIN_THRESHOLD = 0.45    # 코인 버튼 민감도 -> coin.png
DEFAULT_PAUSE_THRESHOLD = 0.70   # 일시정지 버튼 민감도 -> pause.png
DEFAULT_RETRY_THRESHOLD = 0.58   # 다시하기 버튼 민감도 -> retry.png
DEFAULT_WATCH_SECONDS = 11.0     # 일시정지 대기 시간 (retry.png 클릭 후 대기 시간, 기본 11초)
DEFAULT_RETRY_WAIT = 0.0         # 다시하기 대기 시간 (pause.png 클릭 후 retry 대기 시간, 기본 0초)

INITIAL_PAUSE_POLL_INTERVAL = 1.5  # 최초 실행/재개 후 pause 인식 전까지 폴링 간격(초)
INITIAL_PAUSE_MAX_ATTEMPTS = 5     # 초기 pause 인식 실패 경고 기준 횟수 (1.5초 x 5회)
POST_PAUSE_FIXED_WAIT = 0.5        # pause 클릭 후 무조건 기다리는 기본 시간(초)
WATCH_BELOW_CLICK_DELAY = 3.0      # 다시 시작 후 pause 아래 클릭 시작 대기 시간(초)
POST_COIN_PAUSE_INTERVAL = 1.0     # 3코인 후 pause.png 인식 전까지 pause 아래 클릭 간격
WATCH_BELOW_CLICK_INTERVAL = 1.0   # 일시정지 대기 시간 동안 pause 아래 클릭 간격
PAUSE_BELOW_OFFSET_PX = 75         # pause 좌표 조금 아래 오프셋(px)
RETRY_TIMEOUT = 5.0                # 다시하기(retry) 확인 시간(5초)
RETRY_POLL_INTERVAL = 0.08         # 다시하기(retry) 인식 폴링 간격(초)
DETECT_RETRY_DELAY = 1.0           # 비초기 pause/retry 재인식 대기 간격(1초 x 3회)
DETECT_FAIL_LIMIT = 3              # 비초기 버튼 인식 실패 기준 횟수 (1초 x 3회)
SAVE_DEBUG_RETRY = True
RETRY_SCALES = (0.90, 0.95, 1.0, 1.05, 1.10)

RECOVERY_WARN_THRESHOLD = 5        # 복구 사이클 누적 경고 기준 횟수
RECOVERY_CYCLE_WARNING_MSG = (
    "현재 대기 시간이 부족하여 복구 사이클이 가동되고 있습니다. "
    "복구 사이클이 가동 중엔 3코인 획득 시에도 인식되지 않습니다. "
    "일시정지 대기 시간 또는 다시하기 대기 시간을 늘려주시면 좀 더 원활하게 진행하실 수 있습니다."
)

SLOW_PC_WARNING_TIP = (
    "컴퓨터가 느려서 매크로가 먹히지 않는 경우, 일시정지 대기 시간과 다시하기 대기 시간을 늘려 "
    "컴퓨터가 버튼을 인식할 수 있는 시간을 늘려주시기 바랍니다."
)


def _ps_quote(value: str) -> str:
    return value.replace("'", "''")


def prompt_desktop_shortcut_once(
    parent,
    shortcut_name: str = "트릭컬 리세 매크로",
    target_exe_name: str = "trickcal_macro.exe",
) -> None:
    if not getattr(sys, "frozen", False):
        return
    if os.path.exists(SHORTCUT_FLAG_FILE):
        return

    confirmed = messagebox.askyesno(
        "바로가기 생성",
        "바탕화면에 바로가기를 생성하시겠습니까?",
        parent=parent,
    )

    try:
        with open(SHORTCUT_FLAG_FILE, "w", encoding="utf-8") as f:
            f.write("1")
    except OSError:
        pass

    if not confirmed:
        return

    target_path = os.path.join(BASE_DIR, target_exe_name)
    icon_source = target_path if os.path.exists(target_path) else sys.executable

    ps_script = (
        "$shell = New-Object -ComObject WScript.Shell; "
        "$desktop = [Environment]::GetFolderPath('Desktop'); "
        f"$lnk = $shell.CreateShortcut((Join-Path $desktop '{_ps_quote(shortcut_name)}.lnk')); "
        f"$lnk.TargetPath = '{_ps_quote(target_path)}'; "
        f"$lnk.WorkingDirectory = '{_ps_quote(BASE_DIR)}'; "
        f"$lnk.IconLocation = '{_ps_quote(icon_source)},0'; "
        "$lnk.Save()"
    )

    try:
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                ps_script,
            ],
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        messagebox.showinfo("완료", "바탕화면에 바로가기를 생성했습니다.", parent=parent)
    except Exception as e:
        messagebox.showerror("오류", f"바로가기 생성에 실패했습니다.\n{e}", parent=parent)


class MacroStopped(Exception):
    """오버레이 X 닫기 또는 종료로 매크로가 중단되었음을 알리는 예외."""


class MacroController:
    def __init__(self):
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.running = False
        self.thread = None
        self.overlay = None
        self.settings_root = None
        self.get_live_config = None
        self.on_state_change = None
        self.on_open_settings = None
        self.on_resume_lower_settings = None
        self.last_pause_pos = None
        self.initial_wait_event = threading.Event()
        self.stopwatch_elapsed = 0.0
        self._stopwatch_start = None
        self._stopwatch_lock = threading.Lock()
        self.retry_count = 0
        self._retry_lock = threading.Lock()
        self.recovery_cycle_count = 0
        self.recovery_warn_shown = False
        self._recovery_lock = threading.Lock()
        self.coin_pause_active = False
        self._cfg_lock = threading.Lock()
        self._toggle_lock = threading.Lock()
        self.active_cfg = None
        self.fail_counts = {
            "코인 버튼 민감도": 0,
            "일시정지 버튼 민감도": 0,
            "다시하기 버튼 민감도": 0,
        }

    def set_live_config(self, cfg):
        clean = normalize_settings(cfg)
        with self._cfg_lock:
            self.active_cfg = clean

    def get_live_cfg(self):
        if callable(self.get_live_config):
            try:
                clean = normalize_settings(self.get_live_config())
                with self._cfg_lock:
                    self.active_cfg = clean
                return clean
            except Exception:
                pass
        with self._cfg_lock:
            if self.active_cfg is not None:
                return dict(self.active_cfg)
        return normalize_settings({})

    def reset_fail_counts(self):
        for k in self.fail_counts:
            self.fail_counts[k] = 0

    def record_fail(self, setting_name):
        if setting_name == "코인 버튼 민감도":
            return 0
        self.fail_counts[setting_name] = self.fail_counts.get(setting_name, 0) + 1
        return self.fail_counts[setting_name]

    def reset_fail(self, setting_name):
        self.fail_counts[setting_name] = 0

    def is_stopped(self):
        return self.stop_event.is_set()

    def reset_stopwatch(self, start_running=True):
        with self._stopwatch_lock:
            self.stopwatch_elapsed = 0.0
            self._stopwatch_start = time.time() if start_running else None

    def pause_stopwatch(self):
        with self._stopwatch_lock:
            if self._stopwatch_start is not None:
                self.stopwatch_elapsed += max(0.0, time.time() - self._stopwatch_start)
                self._stopwatch_start = None

    def resume_stopwatch(self):
        with self._stopwatch_lock:
            if self._stopwatch_start is None:
                self._stopwatch_start = time.time()

    def get_stopwatch_seconds(self):
        with self._stopwatch_lock:
            total = self.stopwatch_elapsed
            if self._stopwatch_start is not None:
                total += max(0.0, time.time() - self._stopwatch_start)
            return total

    def increment_retry_count(self):
        with self._retry_lock:
            self.retry_count += 1
            return self.retry_count

    def reset_retry_count(self):
        with self._retry_lock:
            self.retry_count = 0

    def get_retry_count(self):
        with self._retry_lock:
            return self.retry_count

    def reset_recovery_warning(self):
        with self._recovery_lock:
            self.recovery_cycle_count = 0
            self.recovery_warn_shown = False

    def record_recovery_cycle(self):
        should_warn = False
        with self._recovery_lock:
            self.recovery_cycle_count += 1
            count = self.recovery_cycle_count
            if count >= RECOVERY_WARN_THRESHOLD and not self.recovery_warn_shown:
                self.recovery_warn_shown = True
                should_warn = True
        print(f"[복구누적] 복구 사이클 누적 가동 {count}회")
        if should_warn:
            _show_topmost_warning(
                self,
                "모험리세매크로 - 대기 시간 안내",
                RECOVERY_CYCLE_WARNING_MSG,
                log_prefix="[안내]",
            )

    def check_control(self):
        if self.stop_event.is_set():
            raise MacroStopped()
        while self.pause_event.is_set():
            if self.stop_event.is_set():
                raise MacroStopped()
            time.sleep(0.1)

    def sleep_interruptible(self, seconds):
        end_t = time.time() + max(0.0, float(seconds))
        while True:
            self.check_control()
            remaining = end_t - time.time()
            if remaining <= 0:
                break
            time.sleep(min(0.1, remaining))

    def toggle_pause(self):
        if not self.running:
            return
        with self._toggle_lock:
            resumed = False
            if self.pause_event.is_set():
                was_coin_pause = bool(self.coin_pause_active)
                self.pause_event.clear()
                self.coin_pause_active = False
                self.initial_wait_event.set()
                if was_coin_pause:
                    self.reset_stopwatch(start_running=True)
                    self.reset_retry_count()
                else:
                    self.resume_stopwatch()
                self.reset_recovery_warning()
                resumed = True
                live = self.get_live_cfg()
                print(
                    f"[상태] 매크로 재개 (적용 설정: 코인={live['coin_threshold']:.2f}, "
                    f"일시정지={live['pause_threshold']:.2f}, 다시하기={live['retry_threshold']:.2f}, "
                    f"일시정지대기={live['watch_seconds']:.2f}s, 다시하기대기={live['retry_wait']:.2f}s)"
                )
            else:
                self.pause_event.set()
                self.pause_stopwatch()
                print("[상태] 매크로 일시정지")

        if resumed and callable(self.on_resume_lower_settings):
            self.on_resume_lower_settings()

        if self.overlay is not None:
            self.overlay.refresh_ui()
        if self.on_state_change is not None:
            self.on_state_change()

    def pause_macro(self, reason="매크로 일시정지"):
        """매크로를 일시정지(재개/3코인획득 버튼 표시) 상태로 전환."""
        if not self.running:
            return
        self.coin_pause_active = "3코인" in str(reason)
        self.pause_event.set()
        self.pause_stopwatch()
        print(f"[상태] {reason} -> 오버레이에서 '재개'를 눌러 제어하세요.")
        if self.overlay is not None:
            self.overlay.refresh_ui()
        if self.on_state_change is not None:
            self.on_state_change()

    def stop_macro(self, close_overlay=True):
        self.stop_event.set()
        self.pause_event.clear()
        self.coin_pause_active = False
        self.pause_stopwatch()
        self.running = False
        if self.overlay is not None:
            if close_overlay:
                self.overlay.close()
            else:
                self.overlay.hide()
        if self.on_state_change is not None:
            self.on_state_change()

    def open_settings_topmost(self):
        if callable(self.on_open_settings):
            self.on_open_settings()

    def start_macro(self, cfg, settings_root):
        if self.running:
            return
        self.settings_root = settings_root
        self.set_live_config(cfg)
        self.reset_fail_counts()
        self.last_pause_pos = None
        self.stop_event.clear()
        self.pause_event.clear()
        self.coin_pause_active = False
        self.initial_wait_event.clear()
        self.reset_stopwatch(start_running=True)
        self.reset_retry_count()
        self.reset_recovery_warning()
        self.running = True

        if self.overlay is None:
            self.overlay = TopmostOverlay(settings_root, self)
        self.overlay.show()

        if callable(self.on_resume_lower_settings):
            self.on_resume_lower_settings()

        if self.on_state_change is not None:
            self.on_state_change()

        def runner():
            try:
                run_macro_loop(cfg, self)
            except MacroStopped:
                print("[중단] 매크로가 중단되었습니다.")
            except SystemExit:
                pass
            except Exception:
                print("\n[치명적 오류 발생]")
                traceback.print_exc()
            finally:
                self.running = False
                if self.overlay is not None:
                    self.overlay.refresh_ui()
                if self.on_state_change is not None:
                    self.on_state_change()

        self.thread = threading.Thread(target=runner, daemon=True)
        self.thread.start()


class TopmostOverlay:
    """화면 가로 중앙 최상단 살짝 아래에 떠 있는 [⚙][일시정지/재개][✕] 오버레이."""

    def __init__(self, parent, controller):
        self.parent = parent
        self.controller = controller
        self.win = None
        self.btn = None
        self.stopwatch_win = None
        self.stopwatch_label = None
        self._stopwatch_after_id = None
        self._drag_x = 0
        self._drag_y = 0

    def show(self):
        if self.win is not None and self.win.winfo_exists():
            self.win.deiconify()
            if self.stopwatch_win is not None and self.stopwatch_win.winfo_exists():
                self.stopwatch_win.deiconify()
                x = self.win.winfo_x()
                y = self.win.winfo_y()
                h = self.win.winfo_height()
                w = self.win.winfo_width()
                self.stopwatch_win.geometry(f"{w}x34+{x}+{y + h}")
                self.stopwatch_win.lift()
            self.refresh_ui()
            self.win.lift()
            return

        win = tk.Toplevel(self.parent)
        self.win = win
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg="#2b2b2b")

        width, height = 196, 46
        sw = win.winfo_screenwidth()
        x = (sw - width) // 2
        y = 18
        win.geometry(f"{width}x{height}+{x}+{y}")

        outer = tk.Frame(win, bg="#2b2b2b", bd=1, relief="solid")
        outer.pack(fill="both", expand=True)

        gear_btn = tk.Button(
            outer,
            text="⚙",
            bg="#3b3b3b",
            activebackground="#555555",
            fg="#ffffff",
            activeforeground="#ffffff",
            font=("Malgun Gothic", 10, "bold"),
            relief="flat",
            bd=0,
            width=3,
            takefocus=0,
            cursor="hand2",
            command=self._on_gear_btn,
        )
        gear_btn.pack(side="left", fill="y", padx=(4, 2), pady=4)

        self.btn = tk.Button(
            outer,
            text="일시정지",
            bg="#d92b2b",
            activebackground="#b31f1f",
            fg="#ffffff",
            activeforeground="#ffffff",
            font=("Malgun Gothic", 10, "bold"),
            relief="flat",
            bd=0,
            takefocus=0,
            cursor="hand2",
            command=self._on_main_btn,
        )
        self.btn.pack(side="left", fill="both", expand=True, padx=(2, 2), pady=4)

        close_btn = tk.Button(
            outer,
            text="✕",
            bg="#444444",
            activebackground="#666666",
            fg="#ffffff",
            activeforeground="#ffffff",
            font=("Malgun Gothic", 9, "bold"),
            relief="flat",
            bd=0,
            width=3,
            takefocus=0,
            cursor="hand2",
            command=self._on_close_btn,
        )
        close_btn.pack(side="right", fill="y", padx=(2, 4), pady=4)

        for widget in (win, outer):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._on_drag)

        self._show_stopwatch(x, y + height, width)
        self.refresh_ui()
        self._keep_topmost()

    def _on_gear_btn(self):
        self.controller.open_settings_topmost()

    def _on_main_btn(self):
        if self.controller.running:
            self.controller.toggle_pause()

    def _on_close_btn(self):
        self.controller.stop_macro(close_overlay=False)

    def _start_drag(self, event):
        self._drag_x = event.x_root - self.win.winfo_x()
        self._drag_y = event.y_root - self.win.winfo_y()

    def _on_drag(self, event):
        x = event.x_root - self._drag_x
        y = event.y_root - self._drag_y
        self.win.geometry(f"+{x}+{y}")
        if self.stopwatch_win is not None and self.stopwatch_win.winfo_exists():
            self.stopwatch_win.geometry(f"+{x}+{y + self.win.winfo_height()}")

    def _show_stopwatch(self, x, y, width=196):
        sw_h = 34
        if self.stopwatch_win is not None and self.stopwatch_win.winfo_exists():
            self.stopwatch_win.deiconify()
            self.stopwatch_win.geometry(f"{width}x{sw_h}+{x}+{y}")
            self.stopwatch_win.lift()
            return
        sw_win = tk.Toplevel(self.parent)
        self.stopwatch_win = sw_win
        sw_win.overrideredirect(True)
        sw_win.attributes("-topmost", True)
        sw_win.configure(bg="#444444")
        sw_win.geometry(f"{width}x{sw_h}+{x}+{y}")

        frame = tk.Frame(sw_win, bg="#444444", bd=1, relief="solid")
        frame.pack(fill="both", expand=True)
        frame.grid_columnconfigure(0, weight=0, minsize=44, uniform="sw")
        frame.grid_columnconfigure(1, weight=1)
        frame.grid_columnconfigure(2, weight=0, minsize=44, uniform="sw")
        frame.grid_rowconfigure(0, weight=1)

        tk.Label(
            frame,
            text="리트",
            bg="#444444",
            fg="#e6e6e6",
            font=("Malgun Gothic", 10, "bold"),
            anchor="center",
            justify="center",
            padx=0,
            pady=0,
        ).grid(row=0, column=0, sticky="nsew")

        self.stopwatch_label = tk.Label(
            frame,
            text="00:00",
            bg="#444444",
            fg="#ffffff",
            font=("Malgun Gothic", 13, "bold"),
            anchor="center",
            justify="center",
            padx=0,
            pady=0,
        )
        self.stopwatch_label.grid(row=0, column=1, sticky="nsew")

        self.retry_count_label = tk.Label(
            frame,
            text="0",
            bg="#444444",
            fg="#e6e6e6",
            font=("Malgun Gothic", 10, "bold"),
            anchor="center",
            justify="center",
            padx=0,
            pady=0,
        )
        self.retry_count_label.grid(row=0, column=2, sticky="nsew")
        self._tick_stopwatch()

    def _tick_stopwatch(self):
        if self.stopwatch_win is None or not self.stopwatch_win.winfo_exists():
            return
        try:
            sec = int(max(0.0, self.controller.get_stopwatch_seconds()))
            mins = sec // 60
            rem = sec % 60
            if self.stopwatch_label is not None and self.stopwatch_label.winfo_exists():
                self.stopwatch_label.config(text=f"{mins:02d}:{rem:02d}")
            if hasattr(self, "retry_count_label") and self.retry_count_label is not None and self.retry_count_label.winfo_exists():
                self.retry_count_label.config(text=str(self.controller.get_retry_count()))
            self.stopwatch_win.attributes("-topmost", True)
        except Exception:
            pass
        self._stopwatch_after_id = self.stopwatch_win.after(200, self._tick_stopwatch)

    def hide(self):
        if self.stopwatch_win is not None and self.stopwatch_win.winfo_exists():
            try:
                self.stopwatch_win.withdraw()
            except Exception:
                pass
        if self.win is not None and self.win.winfo_exists():
            try:
                self.win.withdraw()
            except Exception:
                pass

    def _keep_topmost(self):
        if self.win is not None and self.win.winfo_exists():
            try:
                self.win.attributes("-topmost", True)
                self.win.lift()
            except Exception:
                pass
            self.win.after(1000, self._keep_topmost)

    def refresh_ui(self):
        if self.parent is None or not self.parent.winfo_exists():
            return

        def _apply():
            if self.btn is None or self.win is None or not self.win.winfo_exists():
                return
            if self.controller.pause_event.is_set():
                if getattr(self.controller, "coin_pause_active", False):
                    self.btn.config(
                        text="3코인획득",
                        bg="#1e8e3e",
                        activebackground="#15652c",
                        fg="#ffffff",
                        activeforeground="#ffffff",
                    )
                else:
                    self.btn.config(
                        text="재개",
                        bg="#c97a16",
                        activebackground="#a3600d",
                        fg="#ffffff",
                        activeforeground="#ffffff",
                    )
            else:
                self.btn.config(
                    text="일시정지",
                    bg="#d92b2b",
                    activebackground="#b31f1f",
                    fg="#ffffff",
                    activeforeground="#ffffff",
                )

        try:
            self.parent.after(0, _apply)
        except Exception:
            pass

    def close(self):
        if self.stopwatch_win is not None and self.stopwatch_win.winfo_exists():
            try:
                if self._stopwatch_after_id is not None:
                    self.stopwatch_win.after_cancel(self._stopwatch_after_id)
                self.stopwatch_win.destroy()
            except Exception:
                pass
        self.stopwatch_win = None
        self.stopwatch_label = None
        self._stopwatch_after_id = None
        if self.win is not None and self.win.winfo_exists():
            try:
                self.win.destroy()
            except Exception:
                pass
        self.win = None
        self.btn = None


def clamp_threshold(val):
    return round(max(0.20, min(0.95, float(val))), 2)


def normalize_settings(data):
    if not isinstance(data, dict):
        data = {}
    coin_th = clamp_threshold(data.get("coin_threshold", DEFAULT_COIN_THRESHOLD))
    pause_th = clamp_threshold(data.get("pause_threshold", DEFAULT_PAUSE_THRESHOLD))
    retry_th = clamp_threshold(data.get("retry_threshold", DEFAULT_RETRY_THRESHOLD))

    watch_sec = round(
        max(1.0, min(30.0, float(data.get("watch_seconds", data.get("coin_window_end", DEFAULT_WATCH_SECONDS))))),
        2,
    )
    retry_wait = round(
        max(0.0, min(15.0, float(data.get("retry_wait", DEFAULT_RETRY_WAIT)))),
        2,
    )

    return {
        "coin_threshold": coin_th,
        "pause_threshold": pause_th,
        "retry_threshold": retry_th,
        "watch_seconds": watch_sec,
        "retry_wait": retry_wait,
    }


def load_saved_settings():
    base = normalize_settings({})
    if not os.path.exists(SETTINGS_FILE):
        return base
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return normalize_settings(raw)
    except Exception:
        return base


def save_settings_file(cfg):
    clean = normalize_settings(cfg)
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, indent=2)


def load_image(path):
    if not os.path.exists(path):
        print(f"[오류] 파일이 없습니다: {os.path.basename(path)}")
        return None
    data = np.fromfile(path, dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        print(f"[오류] 이미지 디코딩 실패: {os.path.basename(path)}")
    return img


def count_coins(screen, template, threshold):
    if screen is None or template is None or screen.size == 0 or template.size == 0:
        return 0, 0.0
    h, w = template.shape[:2]
    if screen.shape[0] < h or screen.shape[1] < w:
        return 0, 0.0

    res = cv2.matchTemplate(screen, template, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, _ = cv2.minMaxLoc(res)
    loc = np.where(res >= threshold)
    pts = list(zip(*loc[::-1]))
    if not pts:
        return 0, float(max_val)

    min_dist = min(w, h) * 0.6
    pts.sort(key=lambda p: res[p[1], p[0]], reverse=True)
    selected = []
    for x, y in pts:
        if all(((x - sx) ** 2 + (y - sy) ** 2) ** 0.5 > min_dist for sx, sy in selected):
            selected.append((x, y))
    return len(selected), float(max_val)


def save_debug_frame(frame, out_path):
    try:
        ok, enc = cv2.imencode(".png", frame)
        if ok:
            enc.tofile(out_path)
            print(f"[디버그] 화면 저장 완료: {os.path.basename(out_path)}")
    except Exception as e:
        print(f"[디버그] 화면 저장 실패: {e}")


def grab_bgr(sct, monitor):
    return np.array(sct.grab(monitor))[:, :, :3]


def click_pause_if_found(sct, monitor, pause_tpl, threshold, controller, label="pause"):
    frame = grab_bgr(sct, monitor)
    pos, score, _ = match_template(frame, pause_tpl, threshold)
    if pos is None:
        return False, score
    px = monitor["left"] + pos[0]
    py = monitor["top"] + pos[1]
    controller.last_pause_pos = (px, py)
    reliable_click(px, py)
    controller.reset_fail("일시정지 버튼 민감도")
    print(f"[클릭] {label} 완료 (점수 {score:.2f})")
    return True, score


def match_template(frame, template, threshold, scales=(1.0,)):
    if frame is None or template is None or frame.size == 0 or template.size == 0:
        return None, 0.0, 1.0

    best_pos = None
    best_val = 0.0
    best_scale = 1.0
    fh, fw = frame.shape[:2]
    th, tw = template.shape[:2]

    for scale in scales:
        nw = max(1, int(round(tw * scale)))
        nh = max(1, int(round(th * scale)))
        if fh < nh or fw < nw:
            continue
        tpl = (
            template
            if scale == 1.0
            else cv2.resize(
                template,
                (nw, nh),
                interpolation=cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR,
            )
        )
        res = cv2.matchTemplate(frame, tpl, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        if float(max_val) > best_val:
            best_val = float(max_val)
            best_scale = scale
            if float(max_val) >= threshold:
                best_pos = (max_loc[0] + nw // 2, max_loc[1] + nh // 2)

    return best_pos, best_val, best_scale


def reliable_click(x, y):
    pyautogui.moveTo(x, y, duration=0.05)
    pyautogui.mouseDown()
    time.sleep(0.06)
    pyautogui.mouseUp()


def wait_after_pause_click(controller, retry_wait, label="retry"):
    total_wait = POST_PAUSE_FIXED_WAIT + max(0.0, float(retry_wait))
    print(
        f"[대기] pause 클릭 후 {POST_PAUSE_FIXED_WAIT:.1f}초 + 다시하기 대기 {retry_wait:.2f}초 "
        f"(총 {total_wait:.2f}초) -> {label}"
    )
    controller.sleep_interruptible(total_wait)


def get_below_pause_coords(monitor, controller, offset_px=PAUSE_BELOW_OFFSET_PX):
    if controller.last_pause_pos is not None:
        px, py = controller.last_pause_pos
    else:
        px = monitor["left"] + int(monitor["width"] * 0.95)
        py = monitor["top"] + int(monitor["height"] * 0.08)
    max_y = monitor["top"] + monitor["height"] - 1
    return px, min(max_y, py + offset_px)


def build_sensitivity_warning_message(setting_name, fail_count, include_slow_pc_tip=True):
    base = (
        f"'{setting_name}' 인식에 {fail_count}회 실패하여 매크로를 일시정지합니다.\n\n"
        f"버튼이 인식되지 않을 경우 민감도를 낮추고, 다른 버튼이 인식될 경우 민감도를 높여주시기 바랍니다.\n\n"
        f"이 매크로는 Google Play Games PC 전체화면에서만 작동합니다. 민감도 수정에도 경고문이 반복될 경우 이를 다시 확인하여 주시기 바랍니다."
    )
    if include_slow_pc_tip:
        base += f"\n\n{SLOW_PC_WARNING_TIP}"
    return base


def _show_topmost_warning(controller, title, msg, log_prefix="[경고]"):
    print(f"\n{log_prefix}\n" + msg)

    def _popup():
        try:
            top = tk.Toplevel(controller.settings_root)
            top.withdraw()
            top.attributes("-topmost", True)
            messagebox.showwarning(title, msg, parent=top)
            top.destroy()
        except Exception:
            pass

    if controller.settings_root is not None and controller.settings_root.winfo_exists():
        try:
            controller.settings_root.after(0, _popup)
        except Exception:
            pass
    controller.check_control()


def show_sensitivity_warning_and_stop(setting_name, fail_count, controller):
    msg = build_sensitivity_warning_message(setting_name, fail_count, include_slow_pc_tip=True)
    controller.pause_macro(f"'{setting_name}' 인식 {fail_count}회 실패")
    _show_topmost_warning(controller, "모험리세매크로 - 민감도 경고", msg)


def show_initial_pause_warning_and_pause(attempt_count, controller):
    count_for_msg = INITIAL_PAUSE_MAX_ATTEMPTS if attempt_count >= INITIAL_PAUSE_MAX_ATTEMPTS else attempt_count
    msg = build_sensitivity_warning_message("일시정지 버튼 민감도", count_for_msg, include_slow_pc_tip=False)
    controller.pause_macro(f"'일시정지 버튼 민감도' 인식 {count_for_msg}회 실패")
    _show_topmost_warning(controller, "모험리세매크로 - 민감도 경고", msg)


def show_post_run_pause_warning_and_stop(fail_count, controller):
    msg = build_sensitivity_warning_message("일시정지 버튼 민감도", fail_count, include_slow_pc_tip=True)
    controller.pause_macro(f"'일시정지 버튼 민감도' 인식 {fail_count}회 실패")
    _show_topmost_warning(controller, "모험리세매크로 - 민감도 경고", msg)


def handle_detection_failure(setting_name, controller):
    if setting_name == "코인 버튼 민감도":
        return
    cnt = controller.record_fail(setting_name)
    print(f"[경고누적] '{setting_name}' 인식 실패 ({cnt}/{DETECT_FAIL_LIMIT}회)")
    if cnt >= DETECT_FAIL_LIMIT:
        show_sensitivity_warning_and_stop(setting_name, cnt, controller)


def wait_for_pause_forever(
    sct,
    monitor,
    template,
    get_threshold,
    controller,
    poll_interval=INITIAL_PAUSE_POLL_INTERVAL,
    max_attempts_before_warn=INITIAL_PAUSE_MAX_ATTEMPTS,
):
    """최초 실행/재개 후 pause.png를 인식할 때까지 poll_interval(1.5초)마다 무한 대기.
    연속 max_attempts_before_warn(5)회 미인식 시 경고문을 띄우고 일시정지 상태로 전환한 뒤 대기."""
    last_log = 0.0
    best_score = 0.0
    attempt = 0
    warned = False

    while True:
        controller.check_control()
        if controller.initial_wait_event.is_set():
            controller.initial_wait_event.clear()
            attempt = 0
            warned = False
            best_score = 0.0
        attempt += 1
        threshold = float(get_threshold() if callable(get_threshold) else get_threshold)
        frame = grab_bgr(sct, monitor)
        pos, score, _ = match_template(frame, template, threshold)
        if score > best_score:
            best_score = score
        if pos is not None:
            cx = monitor["left"] + pos[0]
            cy = monitor["top"] + pos[1]
            controller.last_pause_pos = (cx, cy)
            reliable_click(cx, cy)
            controller.reset_fail("일시정지 버튼 민감도")
            print(f"[클릭] 초기 pause 완료 (점수 {score:.2f}, 시도 {attempt}회)")
            return

        if (not warned) and attempt >= max_attempts_before_warn:
            warned = True
            show_initial_pause_warning_and_pause(attempt, controller)
            continue

        now = time.time()
        if now - last_log >= 6.0:
            print(
                f"[초기대기] pause 탐색 중... ({poll_interval:.1f}초 간격, 시도 {attempt}회, "
                f"현재 최고점수 {best_score:.2f}, 기준 {threshold:.2f})"
            )
            last_log = now
        controller.sleep_interruptible(poll_interval)


def wait_and_click_forever(
    sct,
    monitor,
    template,
    get_threshold,
    label,
    controller,
    setting_name="일시정지 버튼 민감도",
    attempt_timeout=RETRY_TIMEOUT,
    record_pause_pos=False,
    count_failures=True,
):
    last_log = 0.0
    best_score = 0.0
    attempt_start = time.time()

    while True:
        controller.check_control()
        threshold = float(get_threshold() if callable(get_threshold) else get_threshold)
        frame = grab_bgr(sct, monitor)
        pos, score, _ = match_template(frame, template, threshold)
        if score > best_score:
            best_score = score
        if pos is not None:
            cx = monitor["left"] + pos[0]
            cy = monitor["top"] + pos[1]
            if record_pause_pos:
                controller.last_pause_pos = (cx, cy)
            reliable_click(cx, cy)
            if count_failures:
                controller.reset_fail(setting_name)
            print(f"[클릭] {label} 완료 (점수 {score:.2f})")
            return

        now = time.time()
        if count_failures and (now - attempt_start >= attempt_timeout):
            handle_detection_failure(setting_name, controller)
            attempt_start = time.time()

        if now - last_log >= 5.0:
            print(f"[대기] {label} 탐색 중... (현재 최고점수 {best_score:.2f}, 기준 {threshold:.2f})")
            last_log = now
        controller.sleep_interruptible(0.25)


def check_template_once(
    sct,
    monitor,
    template,
    get_threshold,
    timeout,
    label,
    controller,
    click_on_match=True,
    save_debug_on_fail=False,
    scales=(1.0,),
    setting_name="다시하기 버튼 민감도",
    record_pause_pos=False,
    poll_interval=0.2,
):
    start_t = time.time()
    best_score = 0.0
    best_scale = 1.0
    last_frame = None
    last_threshold = DEFAULT_RETRY_THRESHOLD

    while time.time() - start_t < timeout:
        controller.check_control()
        threshold = float(get_threshold() if callable(get_threshold) else get_threshold)
        last_threshold = threshold
        frame = grab_bgr(sct, monitor)
        last_frame = frame
        pos, score, scale = match_template(frame, template, threshold, scales=scales)
        if score > best_score:
            best_score = score
            best_scale = scale
        if pos is not None:
            cx = monitor["left"] + pos[0]
            cy = monitor["top"] + pos[1]
            if record_pause_pos:
                controller.last_pause_pos = (cx, cy)
            if click_on_match:
                reliable_click(cx, cy)
                if "retry" in str(label).lower():
                    cnt_r = controller.increment_retry_count()
                    print(f"[클릭] {label} 완료 (점수 {score:.2f}, 배율 {scale:.2f}, 누적 리트 {cnt_r}회)")
                else:
                    print(f"[클릭] {label} 완료 (점수 {score:.2f}, 배율 {scale:.2f})")
            else:
                print(f"[확인] {label} 목격됨 (점수 {score:.2f}, 배율 {scale:.2f})")
            controller.reset_fail(setting_name)
            return True
        controller.sleep_interruptible(0.2)

    print(
        f"[실패] {label} 미발견 (최고점수 {best_score:.2f} @ {best_scale:.2f}x, 기준 {last_threshold:.2f})"
    )
    if save_debug_on_fail and last_frame is not None:
        save_debug_frame(last_frame, DEBUG_RETRY_IMG)
    return False


def check_template_with_timeout(
    sct,
    monitor,
    template,
    get_threshold,
    timeout,
    label,
    controller,
    click_on_match=True,
    save_debug_on_fail=False,
    scales=(1.0,),
    setting_name="다시하기 버튼 민감도",
    record_pause_pos=False,
    retry_on_fail=True,
):
    ok = check_template_once(
        sct,
        monitor,
        template,
        get_threshold,
        timeout,
        label,
        controller,
        click_on_match=click_on_match,
        save_debug_on_fail=save_debug_on_fail,
        scales=scales,
        setting_name=setting_name,
        record_pause_pos=record_pause_pos,
    )
    if ok or not retry_on_fail:
        return ok
    handle_detection_failure(setting_name, controller)
    return False


def recover_retry_with_extra_cycles(
    sct,
    monitor,
    pause_tpl,
    retry_tpl,
    controller,
    label="retry",
    click_on_match=True,
    extra_cycles=2,
):
    pause_seen_any = False
    for cycle in range(1, extra_cycles + 1):
        controller.record_recovery_cycle()
        print(f"[복구사이클 {cycle}/{extra_cycles}] retry 실패 -> pause 인식 시도")
        p_ok = False
        for _ in range(DETECT_FAIL_LIMIT):
            p_ok = check_template_once(
                sct,
                monitor,
                pause_tpl,
                lambda: controller.get_live_cfg()["pause_threshold"],
                timeout=DETECT_RETRY_DELAY,
                label=f"복구용 pause #{cycle}",
                controller=controller,
                click_on_match=True,
                save_debug_on_fail=False,
                scales=(1.0,),
                setting_name="일시정지 버튼 민감도",
                record_pause_pos=True,
            )
            if p_ok:
                break
        if p_ok:
            pause_seen_any = True
            wait_sec = controller.get_live_cfg()["retry_wait"]
            wait_after_pause_click(controller, wait_sec, label=f"복구용 {label} #{cycle}")

        r_ok = False
        for _ in range(DETECT_FAIL_LIMIT):
            r_ok = check_template_once(
                sct,
                monitor,
                retry_tpl,
                lambda: controller.get_live_cfg()["retry_threshold"],
                timeout=RETRY_TIMEOUT,
                label=f"{label} (복구 #{cycle})",
                controller=controller,
                click_on_match=click_on_match,
                save_debug_on_fail=SAVE_DEBUG_RETRY,
                scales=RETRY_SCALES,
                setting_name="다시하기 버튼 민감도",
                poll_interval=RETRY_POLL_INTERVAL,
            )
            if r_ok:
                return True

    for _ in range(DETECT_FAIL_LIMIT):
        r_final = check_template_once(
            sct,
            monitor,
            retry_tpl,
            lambda: controller.get_live_cfg()["retry_threshold"],
            timeout=RETRY_TIMEOUT,
            label=f"{label} (최종)",
            controller=controller,
            click_on_match=click_on_match,
            save_debug_on_fail=SAVE_DEBUG_RETRY,
            scales=RETRY_SCALES,
            setting_name="다시하기 버튼 민감도",
            poll_interval=RETRY_POLL_INTERVAL,
        )
        if r_final:
            return True

    if not pause_seen_any:
        show_post_run_pause_warning_and_stop(DETECT_FAIL_LIMIT, controller)
    else:
        show_sensitivity_warning_and_stop("다시하기 버튼 민감도", DETECT_FAIL_LIMIT, controller)
    return False


def recover_pause_with_extra_cycles(
    sct,
    monitor,
    pause_tpl,
    retry_tpl,
    controller,
    label="pause",
    click_on_match=True,
    extra_cycles=2,
):
    retry_seen_any = False
    for cycle in range(1, extra_cycles + 1):
        controller.record_recovery_cycle()
        print(f"[복구사이클 {cycle}/{extra_cycles}] pause 실패 -> retry 인식 시도")
        r_ok = check_template_once(
            sct,
            monitor,
            retry_tpl,
            lambda: controller.get_live_cfg()["retry_threshold"],
            timeout=RETRY_TIMEOUT,
            label=f"복구용 retry #{cycle}",
            controller=controller,
            click_on_match=False,
            save_debug_on_fail=SAVE_DEBUG_RETRY,
            scales=RETRY_SCALES,
            setting_name="다시하기 버튼 민감도",
        )
        if r_ok:
            retry_seen_any = True

        p_ok = check_template_once(
            sct,
            monitor,
            pause_tpl,
            lambda: controller.get_live_cfg()["pause_threshold"],
            timeout=RETRY_TIMEOUT,
            label=f"{label} (복구 #{cycle})",
            controller=controller,
            click_on_match=click_on_match,
            save_debug_on_fail=False,
            scales=(1.0,),
            setting_name="일시정지 버튼 민감도",
            record_pause_pos=True,
        )
        if p_ok:
            return True

    if retry_seen_any:
        show_post_run_pause_warning_and_stop(DETECT_FAIL_LIMIT, controller)
    else:
        show_initial_pause_warning_and_pause(DETECT_FAIL_LIMIT, controller)
    return False


def run_macro_loop(cfg, controller):
    controller.set_live_config(cfg)

    coin_tpl = load_image(COIN_IMG)
    pause_tpl = load_image(PAUSE_IMG)
    retry_tpl = load_image(RETRY_IMG)

    if coin_tpl is None or pause_tpl is None or retry_tpl is None:
        controller.pause_macro("이미지 파일 누락")
        return

    init_cfg = controller.get_live_cfg()
    print(
        f"[시작] 최초 pause 발견까지 {INITIAL_PAUSE_POLL_INTERVAL:.1f}초마다 무한 대기 "
        "(상단 오버레이 ⚙/일시정지/재개/✕)"
    )
    print(
        f"[설정] 코인(coin.png)={init_cfg['coin_threshold']:.2f}, "
        f"일시정지(pause.png)={init_cfg['pause_threshold']:.2f}, "
        f"다시하기(retry.png)={init_cfg['retry_threshold']:.2f}, "
        f"일시정지대기(retry클릭후)={init_cfg['watch_seconds']:.1f}s (3초 후부터 1초마다 클릭), "
        f"다시하기대기(pause클릭후)={init_cfg['retry_wait']:.1f}s"
    )

    with mss.MSS() as sct:
        monitor = sct.monitors[1]

        def perform_initial_pause_and_retry():
            wait_for_pause_forever(
                sct,
                monitor,
                pause_tpl,
                lambda: controller.get_live_cfg()["pause_threshold"],
                controller=controller,
                poll_interval=INITIAL_PAUSE_POLL_INTERVAL,
            )
            c_cfg = controller.get_live_cfg()
            wait_after_pause_click(controller, c_cfg["retry_wait"], label="초기 retry 클릭")
            clicked = check_template_once(
                sct,
                monitor,
                retry_tpl,
                lambda: controller.get_live_cfg()["retry_threshold"],
                timeout=RETRY_TIMEOUT,
                label="초기 retry",
                controller=controller,
                click_on_match=True,
                save_debug_on_fail=SAVE_DEBUG_RETRY,
                scales=RETRY_SCALES,
                setting_name="다시하기 버튼 민감도",
                poll_interval=RETRY_POLL_INTERVAL,
            )
            if not clicked:
                clicked = recover_retry_with_extra_cycles(
                    sct,
                    monitor,
                    pause_tpl,
                    retry_tpl,
                    controller,
                    label="초기 retry",
                    click_on_match=True,
                )
            return bool(clicked), time.time()

        pause_warn_enabled, t_retry = perform_initial_pause_and_retry()

        round_num = 1
        while True:
            controller.check_control()
            if controller.initial_wait_event.is_set():
                controller.initial_wait_event.clear()
                print(
                    f"[재시작 대기] 재개 버튼 클릭 -> 최초 실행과 동일하게 "
                    f"{INITIAL_PAUSE_POLL_INTERVAL:.1f}초마다 pause 무한 대기"
                )
                clicked_after_resume, t_retry = perform_initial_pause_and_retry()
                if clicked_after_resume:
                    pause_warn_enabled = True
                round_num = 1
            cur_cfg = controller.get_live_cfg()
            watch_seconds = cur_cfg["watch_seconds"]
            window_end = t_retry + watch_seconds

            print(
                f"\n[{round_num}회차] retry 클릭 후 {watch_seconds:.1f}초 동안 3코인 감시 중 "
                f"({WATCH_BELOW_CLICK_DELAY:.0f}초 후부터 1초마다 pause 아래 클릭)..."
            )
            seen_three = False
            last_cnt = 0
            last_score = 0.0
            next_below_click = t_retry + WATCH_BELOW_CLICK_DELAY

            while time.time() < window_end:
                controller.check_control()
                cur_cfg = controller.get_live_cfg()
                coin_threshold = cur_cfg["coin_threshold"]
                now = time.time()
                if now >= next_below_click:
                    bx, by = get_below_pause_coords(monitor, controller)
                    reliable_click(bx, by)
                    print(f"[대기클릭] pause 아래 클릭 ({bx}, {by})")
                    next_below_click = now + WATCH_BELOW_CLICK_INTERVAL

                frame = grab_bgr(sct, monitor)
                cnt, score = count_coins(frame, coin_tpl, coin_threshold)
                last_cnt, last_score = cnt, score
                if cnt >= 3:
                    seen_three = True
                    print(f"[목격] 3코인 확인 ({cnt}개, 점수 {score:.2f})")
                    break
                controller.sleep_interruptible(0.2)

            if seen_three:
                print("[일시정지 대기] 3코인 확인 -> 대기 없이 pause.png 인식될 때까지 1초마다 pause 아래 클릭")
                attempt = 1
                while True:
                    controller.check_control()
                    cur_cfg = controller.get_live_cfg()
                    pause_threshold = cur_cfg["pause_threshold"]
                    retry_wait = cur_cfg["retry_wait"]

                    frame = np.array(sct.grab(monitor))[:, :, :3]
                    p_pos, p_score, _ = match_template(frame, pause_tpl, pause_threshold)
                    if p_pos is not None:
                        px = monitor["left"] + p_pos[0]
                        py = monitor["top"] + p_pos[1]
                        controller.last_pause_pos = (px, py)
                        reliable_click(px, py)
                        controller.reset_fail("일시정지 버튼 민감도")
                        print(f"[클릭] pause 완료 (점수 {p_score:.2f})")
                        wait_after_pause_click(controller, retry_wait, label="retry 확인")

                        retry_seen = check_template_once(
                            sct,
                            monitor,
                            retry_tpl,
                            lambda: controller.get_live_cfg()["retry_threshold"],
                            timeout=RETRY_TIMEOUT,
                            label="종료 확인용 retry",
                            controller=controller,
                            click_on_match=False,
                            save_debug_on_fail=SAVE_DEBUG_RETRY,
                            scales=RETRY_SCALES,
                            setting_name="다시하기 버튼 민감도",
                            poll_interval=RETRY_POLL_INTERVAL,
                        )
                        if not retry_seen:
                            retry_seen = recover_retry_with_extra_cycles(
                                sct,
                                monitor,
                                pause_tpl,
                                retry_tpl,
                                controller,
                                label="종료 확인용 retry",
                                click_on_match=False,
                            )
                        if retry_seen:
                            controller.pause_macro("3코인 달성 및 retry 버튼 확인 완료")
                            controller.check_control()
                            print("[재개] 사용자가 재개를 눌렀습니다. 다음 회차를 계속합니다.")
                            t_retry = time.time()
                            round_num += 1
                            break

                        print("[재시도] retry 미인식 -> 감시 루프로 복귀")
                        t_retry = time.time()
                        round_num += 1
                        break

                    bx, by = get_below_pause_coords(monitor, controller)
                    reliable_click(bx, by)
                    print(f"[종료용 pause 아래 클릭 #{attempt}] ({bx}, {by})")

                    if attempt >= DETECT_FAIL_LIMIT:
                        print(
                            f"[경고누적] '일시정지 버튼 민감도' 인식 실패 ({attempt}/{DETECT_FAIL_LIMIT}회) "
                            f"-> {DETECT_RETRY_DELAY:.0f}초씩 {DETECT_FAIL_LIMIT}회 재인식"
                        )
                        p_ok2 = False
                        for _ in range(DETECT_FAIL_LIMIT):
                            controller.sleep_interruptible(DETECT_RETRY_DELAY)
                            p_ok2, _ = click_pause_if_found(
                                sct, monitor, pause_tpl, pause_threshold, controller, label="재인식 pause"
                            )
                            if p_ok2:
                                break
                        if not p_ok2:
                            p_recovered = recover_pause_with_extra_cycles(
                                sct,
                                monitor,
                                pause_tpl,
                                retry_tpl,
                                controller,
                                label="종료용 pause",
                                click_on_match=True,
                            )
                            if not p_recovered:
                                t_retry = time.time()
                                round_num += 1
                                break
                            wait_after_pause_click(controller, retry_wait, label="retry 확인")
                            retry_seen = check_template_with_timeout(
                                sct,
                                monitor,
                                retry_tpl,
                                lambda: controller.get_live_cfg()["retry_threshold"],
                                timeout=RETRY_TIMEOUT,
                                label="종료 확인용 retry",
                                controller=controller,
                                click_on_match=False,
                                save_debug_on_fail=SAVE_DEBUG_RETRY,
                                scales=RETRY_SCALES,
                                setting_name="다시하기 버튼 민감도",
                            )
                            if retry_seen:
                                controller.pause_macro("3코인 달성 및 retry 버튼 확인 완료")
                                controller.check_control()
                            t_retry = time.time()
                            round_num += 1
                            break

                    attempt += 1
                    controller.sleep_interruptible(POST_COIN_PAUSE_INTERVAL)
                continue

            cur_cfg = controller.get_live_cfg()
            retry_wait = cur_cfg["retry_wait"]
            effective_wait = POST_PAUSE_FIXED_WAIT + max(0.0, float(retry_wait))
            print(f"[미목격] {watch_seconds:.1f}초 구간 종료 (마지막 {last_cnt}개, 점수 {last_score:.2f})")
            print(f"[재시도] pause 클릭 -> {effective_wait:.1f}초 대기 (다시하기 대기 시간) -> retry")
            pause_ok = check_template_once(
                sct,
                monitor,
                pause_tpl,
                lambda: controller.get_live_cfg()["pause_threshold"],
                timeout=RETRY_TIMEOUT,
                label="pause",
                controller=controller,
                click_on_match=True,
                save_debug_on_fail=False,
                scales=(1.0,),
                setting_name="일시정지 버튼 민감도",
                record_pause_pos=True,
            )
            if not pause_ok:
                if pause_warn_enabled:
                    pause_ok = recover_pause_with_extra_cycles(
                        sct,
                        monitor,
                        pause_tpl,
                        retry_tpl,
                        controller,
                        label="pause",
                        click_on_match=True,
                    )
                if not pause_ok:
                    wait_for_pause_forever(
                        sct,
                        monitor,
                        pause_tpl,
                        lambda: controller.get_live_cfg()["pause_threshold"],
                        controller=controller,
                        poll_interval=INITIAL_PAUSE_POLL_INTERVAL,
                    )
            cur_cfg = controller.get_live_cfg()
            wait_after_pause_click(controller, cur_cfg["retry_wait"], label="retry")
            retry_clicked = False
            for _ in range(DETECT_FAIL_LIMIT):
                retry_clicked = check_template_once(
                    sct,
                    monitor,
                    retry_tpl,
                    lambda: controller.get_live_cfg()["retry_threshold"],
                    timeout=RETRY_TIMEOUT,
                    label="retry",
                    controller=controller,
                    click_on_match=True,
                    save_debug_on_fail=SAVE_DEBUG_RETRY,
                    scales=RETRY_SCALES,
                    setting_name="다시하기 버튼 민감도",
                    poll_interval=RETRY_POLL_INTERVAL,
                )
                if retry_clicked:
                    break
            if not retry_clicked:
                retry_clicked = recover_retry_with_extra_cycles(
                    sct,
                    monitor,
                    pause_tpl,
                    retry_tpl,
                    controller,
                    label="retry",
                    click_on_match=True,
                )
            if retry_clicked:
                pause_warn_enabled = True
            t_retry = time.time()
            round_num += 1


def main():
    cfg = load_saved_settings()
    controller = MacroController()

    root = tk.Tk()
    root.title("모험리세매크로 - 실행설정")
    root.resizable(False, False)

    coin_th_var = tk.DoubleVar(value=cfg["coin_threshold"])
    pause_th_var = tk.DoubleVar(value=cfg["pause_threshold"])
    retry_th_var = tk.DoubleVar(value=cfg["retry_threshold"])
    watch_sec_var = tk.DoubleVar(value=cfg["watch_seconds"])
    retry_wait_var = tk.DoubleVar(value=cfg["retry_wait"])
    status_var = tk.StringVar(value="대기 중")

    outer = ttk.Frame(root, padding=18)
    outer.grid(row=0, column=0, sticky="nsew")

    ttk.Label(outer, text="모험리세매크로 - 실행설정", font=("Malgun Gothic", 12, "bold")).grid(
        row=0, column=0, columnspan=4, sticky="w", pady=(0, 12)
    )

    def add_slider_row(row, label, var, from_, to_, fmt, step):
        ttk.Label(outer, text=label, width=26).grid(row=row, column=0, sticky="w", pady=6, padx=(0, 10))
        text_var = tk.StringVar()
        ttk.Label(outer, textvariable=text_var, width=10, anchor="e").grid(
            row=row, column=2, sticky="e", padx=(8, 0)
        )

        def snap():
            val = float(var.get())
            snapped = round(max(from_, min(to_, val)), 2) if step <= 0.01 else round(round(val / step) * step, 2)
            snapped = max(from_, min(to_, snapped))
            text_var.set(fmt.format(snapped))
            return snapped

        def on_change(_=None):
            snap()
            controller.set_live_config(collect_config())

        def on_release(_event=None):
            var.set(snap())
            controller.set_live_config(collect_config())

        scale = ttk.Scale(
            outer,
            from_=from_,
            to=to_,
            variable=var,
            length=240,
            takefocus=0,
            command=on_change,
        )
        scale.grid(row=row, column=1, sticky="ew", pady=6)
        scale.bind("<ButtonRelease-1>", on_release)
        snap()
        return on_release

    sync_coin = add_slider_row(1, "코인 버튼 민감도", coin_th_var, 0.20, 0.95, "{:.2f}", 0.01)
    sync_pause = add_slider_row(2, "일시정지 버튼 민감도", pause_th_var, 0.20, 0.95, "{:.2f}", 0.01)
    sync_retry = add_slider_row(3, "다시하기 버튼 민감도", retry_th_var, 0.20, 0.95, "{:.2f}", 0.01)
    sync_watch = add_slider_row(4, "일시정지 대기 시간", watch_sec_var, 1.0, 30.0, "{:.2f}s", 0.01)
    sync_wait = add_slider_row(5, "다시하기 대기 시간", retry_wait_var, 0.0, 15.0, "{:.2f}s", 0.01)

    def collect_config():
        return normalize_settings(
            {
                "coin_threshold": coin_th_var.get(),
                "pause_threshold": pause_th_var.get(),
                "retry_threshold": retry_th_var.get(),
                "watch_seconds": watch_sec_var.get(),
                "retry_wait": retry_wait_var.get(),
            }
        )

    controller.get_live_config = collect_config
    controller.set_live_config(collect_config())

    def bring_settings_topmost():
        if not root.winfo_exists():
            return

        def _show():
            if not root.winfo_exists():
                return
            root.deiconify()
            root.attributes("-topmost", True)
            root.update_idletasks()
            w = root.winfo_width()
            h = root.winfo_height()
            sw = root.winfo_screenwidth()
            sh = root.winfo_screenheight()
            x = max(0, (sw - w) // 2)
            y = max(0, (sh - h) // 2)
            root.geometry(f"+{x}+{y}")
            root.lift()
            root.focus_force()

        try:
            root.after(0, _show)
        except Exception:
            pass

    def lower_settings_to_bottom():
        if not root.winfo_exists():
            return

        def _lower():
            if not root.winfo_exists():
                return
            try:
                root.attributes("-topmost", False)
                root.update_idletasks()
                sw = root.winfo_screenwidth()
                sh = root.winfo_screenheight()
                w = root.winfo_width()
                h = root.winfo_height()
                x = max(0, (sw - w) // 2)
                y = max(0, (sh - h) // 2)
                root.geometry(f"+{x}+{y}")
                root.lower()
            except Exception:
                pass

        try:
            root.after(0, _lower)
        except Exception:
            pass

    controller.on_open_settings = bring_settings_topmost
    controller.on_resume_lower_settings = lower_settings_to_bottom

    def open_manual_number_dialog():
        dlg = tk.Toplevel(root)
        dlg.title("민감도 숫자 직접 조정")
        dlg.resizable(False, False)
        dlg.attributes("-topmost", True)
        dlg.grab_set()

        pad = {"padx": 14, "pady": 6}
        ttk.Label(
            dlg,
            text="민감도(0.20~0.95) 및 대기 시간(0.01 단위)을 직접 입력하세요.",
            font=("Malgun Gothic", 9),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=14, pady=(12, 6))

        entries = {}
        fields = [
            ("코인 버튼 민감도", coin_th_var, 0.20, 0.95, "{:.2f}"),
            ("일시정지 버튼 민감도", pause_th_var, 0.20, 0.95, "{:.2f}"),
            ("다시하기 버튼 민감도", retry_th_var, 0.20, 0.95, "{:.2f}"),
            ("일시정지 대기 시간(s)", watch_sec_var, 1.00, 30.00, "{:.2f}"),
            ("다시하기 대기 시간(s)", retry_wait_var, 0.00, 15.00, "{:.2f}"),
        ]
        for idx, (lbl, var, min_v, max_v, fmt) in enumerate(fields, start=1):
            ttk.Label(dlg, text=lbl, width=24).grid(row=idx, column=0, sticky="w", **pad)
            ent = ttk.Entry(dlg, width=10)
            clamped = max(min_v, min(max_v, round(float(var.get()), 2)))
            ent.insert(0, fmt.format(clamped))
            ent.grid(row=idx, column=1, sticky="e", **pad)
            entries[lbl] = (ent, var, min_v, max_v)

        err_var = tk.StringVar(value="")
        ttk.Label(dlg, textvariable=err_var, foreground="#b00020").grid(
            row=len(fields) + 1, column=0, columnspan=2, sticky="w", padx=14
        )

        def apply_numbers():
            parsed = {}
            for lbl, (ent, var, min_v, max_v) in entries.items():
                try:
                    num = float(ent.get().strip())
                except ValueError:
                    err_var.set(f"{lbl}: 숫자를 올바르게 입력하세요.")
                    return
                if not (min_v <= num <= max_v):
                    err_var.set(f"{lbl}: {min_v:.2f} ~ {max_v:.2f} 범위로 입력하세요.")
                    return
                parsed[lbl] = (round(num, 2), var)

            for _, (val, var) in parsed.items():
                var.set(val)
            sync_coin()
            sync_pause()
            sync_retry()
            sync_watch()
            sync_wait()
            controller.set_live_config(collect_config())
            status_var.set("숫자 직접 조정 값이 반영되었습니다.")
            dlg.destroy()

        btn_f = ttk.Frame(dlg)
        btn_f.grid(row=len(fields) + 2, column=0, columnspan=2, sticky="e", padx=14, pady=(6, 12))
        ttk.Button(btn_f, text="취소", command=dlg.destroy, width=10).pack(side="right")
        ttk.Button(btn_f, text="적용", command=apply_numbers, width=10).pack(side="right", padx=(0, 6))

    def save_as_default():
        try:
            clean = collect_config()
            save_settings_file(clean)
            controller.set_live_config(clean)
            status_var.set("현재 값이 기본값으로 저장되었습니다.")
        except Exception as e:
            status_var.set(f"저장 실패: {e}")

    def restore_initial_defaults():
        coin_th_var.set(DEFAULT_COIN_THRESHOLD)
        pause_th_var.set(DEFAULT_PAUSE_THRESHOLD)
        retry_th_var.set(DEFAULT_RETRY_THRESHOLD)
        watch_sec_var.set(DEFAULT_WATCH_SECONDS)
        retry_wait_var.set(DEFAULT_RETRY_WAIT)
        sync_coin()
        sync_pause()
        sync_retry()
        sync_watch()
        sync_wait()
        controller.set_live_config(collect_config())
        status_var.set("초기 기본값으로 복원했습니다.")

    def update_buttons():
        if not root.winfo_exists():
            return
        if controller.running:
            start_btn.config(state="disabled")
            pause_btn.config(
                state="normal",
                text=(
                    "3코인획득"
                    if (controller.pause_event.is_set() and getattr(controller, "coin_pause_active", False))
                    else ("재개" if controller.pause_event.is_set() else "일시정지")
                ),
            )
            status_var.set("일시정지 중" if controller.pause_event.is_set() else "매크로 실행 중")
        else:
            start_btn.config(state="normal")
            pause_btn.config(state="disabled", text="일시정지")
            status_var.set("대기 중")

    def on_state_change():
        if root.winfo_exists():
            try:
                root.after(0, update_buttons)
            except Exception:
                pass

    controller.on_state_change = on_state_change

    def on_start():
        clean = collect_config()
        controller.set_live_config(clean)
        controller.start_macro(clean, root)
        lower_settings_to_bottom()
        update_buttons()

    def on_pause_or_resume():
        was_paused = controller.pause_event.is_set()
        if controller.overlay is not None:
            controller.overlay.show()
        controller.toggle_pause()
        if was_paused:
            lower_settings_to_bottom()

    def on_exit():
        controller.stop_macro(close_overlay=True)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_exit)

    side_f = ttk.Frame(outer)
    side_f.grid(row=1, column=3, rowspan=3, sticky="ns", padx=(16, 0), pady=6)
    ttk.Button(side_f, text="숫자 직접 조정", command=open_manual_number_dialog, width=16, takefocus=0).pack(
        fill="x", pady=(0, 8)
    )
    ttk.Button(side_f, text="기본값으로 저장", command=save_as_default, width=16, takefocus=0).pack(fill="x")

    ttk.Label(outer, textvariable=status_var, foreground="#444444").grid(
        row=6, column=0, columnspan=4, sticky="w", pady=(6, 4)
    )

    btn_row = ttk.Frame(outer)
    btn_row.grid(row=7, column=0, columnspan=4, sticky="ew", pady=(8, 0))
    ttk.Button(
        btn_row, text="초기 기본값 복원", command=restore_initial_defaults, width=18, takefocus=0
    ).pack(side="left")
    ttk.Button(btn_row, text="종료", command=on_exit, width=12, takefocus=0).pack(side="right")
    pause_btn = ttk.Button(
        btn_row, text="일시정지", command=on_pause_or_resume, width=12, state="disabled", takefocus=0
    )
    pause_btn.pack(side="right", padx=(0, 8))
    start_btn = ttk.Button(btn_row, text="매크로 시작", command=on_start, width=14, takefocus=0)
    start_btn.pack(side="right", padx=(0, 8))

    root.update_idletasks()
    w = root.winfo_width()
    h = root.winfo_height()
    sw = root.winfo_screenwidth()
    sh = root.winfo_screenheight()
    root.geometry(f"+{(sw - w) // 2}+{(sh - h) // 2}")

    root.after(100, lambda: prompt_desktop_shortcut_once(root))
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("\n[치명적 오류 발생]")
        traceback.print_exc()
        input("\n엔터 키를 누르면 닫힙니다...")
