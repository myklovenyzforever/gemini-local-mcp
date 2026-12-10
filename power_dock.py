"""Pair the Gemini and HUD top-level windows through Windows geometry APIs."""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from fastmcp.exceptions import ToolError

if os.name == "nt":
    import pywintypes
    import win32con
    import win32gui
    import win32process

    WINDOW_ERRORS = (OSError, pywintypes.error)
else:
    WINDOW_ERRORS = (OSError,)


MIN_RATIO = 0.25
MAX_RATIO = 0.80
DEFAULT_RATIO = 0.75
MIN_PANE_WIDTH = 360
LAYOUT_PRESETS = {
    "left_75": {"gemini_side": "left", "ratio": DEFAULT_RATIO, "label": "左Gemini 75% · 右工作台 25% (3:1)"},
    "left_34": {"gemini_side": "left", "ratio": 0.34, "label": "左Gemini 34% · 右工作台 66%"},
    "left_42": {"gemini_side": "left", "ratio": 0.42, "label": "左Gemini 42% · 右工作台 58%"},
    "left_50": {"gemini_side": "left", "ratio": 0.50, "label": "左Gemini 50% · 右工作台 50%"},
    "right_36": {"gemini_side": "right", "ratio": 0.36, "label": "左工作台 64% · 右Gemini 36%"},
}
DEFAULT_PRESET = "left_75"
HUD_TITLE = "Gemini MCP 实时工作台"
HUD_BROWSERS = {"msedge.exe", "chrome.exe", "brave.exe", "vivaldi.exe", "firefox.exe"}
COMPANION_BACKOFF = (2.0, 5.0, 12.0)
GEOMETRY_TOLERANCE = 8
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

Rect = tuple[int, int, int, int]
WindowPair = tuple[int, int]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("monitor", wintypes.RECT),
        ("work", wintypes.RECT), ("flags", wintypes.DWORD),
    ]


def _coerce_ratio(raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ToolError("请输入有效的双窗宽度比例。")
    try:
        ratio = float(raw)
    except OverflowError:
        raise ToolError("请输入有效的双窗宽度比例。") from None
    if not math.isfinite(ratio):
        raise ToolError("请输入有效的双窗宽度比例。")
    if ratio > 1.0:
        ratio /= 100.0
    return round(max(MIN_RATIO, min(ratio, MAX_RATIO)), 2)


def _preset_for(ratio: float, side: str) -> str:
    return next((name for name, layout in LAYOUT_PRESETS.items()
                 if layout["ratio"] == ratio and layout["gemini_side"] == side), "custom")


def compute_split_rects(
    work_rect: Rect, *, ratio: float = DEFAULT_RATIO, gemini_side: str = "left",
) -> tuple[Rect, Rect]:
    left, top, right, bottom = work_rect
    width, height = right - left, bottom - top
    ratio = max(MIN_RATIO, min(float(ratio), MAX_RATIO))
    gemini_width = round(width * ratio)
    if width >= MIN_PANE_WIDTH * 2:
        gemini_width = max(MIN_PANE_WIDTH, min(gemini_width, width - MIN_PANE_WIDTH))
    hud_width = width - gemini_width
    if gemini_side == "right":
        return (left + hud_width, top, gemini_width, height), (left, top, hud_width, height)
    return (left, top, gemini_width, height), (left + gemini_width, top, hud_width, height)


def compensate_invisible_frame(target_rect: Rect, outer_rect: Rect, visible_rect: Rect) -> Rect:
    x, y, width, height = target_rect
    out_l, out_t, out_r, out_b = outer_rect
    vis_l, vis_t, vis_r, vis_b = visible_rect
    left, top, right, bottom = (
        max(0, min(24, margin))
        for margin in (vis_l - out_l, vis_t - out_t, out_r - vis_r, out_b - vis_b)
    )
    return x - left, y - top, width + left + right, height + top + bottom


@lru_cache(maxsize=1)
def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    with suppress(AttributeError, OSError):
        set_context = ctypes.windll.user32.SetProcessDpiAwarenessContext
        set_context.argtypes = (ctypes.c_void_p,)
        set_context.restype = wintypes.BOOL
        if not set_context(ctypes.c_void_p(-4)):
            # Older Windows builds may only support the original per-monitor mode.
            set_context(ctypes.c_void_p(-3))


@lru_cache(maxsize=1)
def _dwm_get_attribute() -> Any:
    with suppress(AttributeError, OSError):
        query = ctypes.windll.dwmapi.DwmGetWindowAttribute
        query.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
        query.restype = ctypes.c_long
        return query
    return None


def _dwm_attribute(hwnd: int, attribute: int, result: Any) -> bool:
    query = _dwm_get_attribute()
    return query is not None and query(hwnd, attribute, ctypes.byref(result), ctypes.sizeof(result)) == 0


@lru_cache(maxsize=1)
def _process_queries() -> tuple[Any, Any, Any]:
    kernel = ctypes.windll.kernel32
    open_process = kernel.OpenProcess
    open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_process.restype = wintypes.HANDLE
    query_name = kernel.QueryFullProcessImageNameW
    query_name.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    query_name.restype = wintypes.BOOL
    close_handle = kernel.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    return open_process, query_name, close_handle


def _window_exe(hwnd: int) -> str:
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    open_process, query_name, close_handle = _process_queries()
    process = open_process(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return ""
    try:
        path = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(path))
        if query_name(process, 0, path, ctypes.byref(size)):
            return os.path.basename(path.value).casefold()
        return ""
    finally:
        close_handle(process)


def _top_level_windows() -> list[int]:
    windows: list[int] = []
    if os.name != "nt":
        return windows

    def collect(hwnd: int, _: Any) -> bool:
        windows.append(hwnd)
        return True

    with suppress(*WINDOW_ERRORS):
        win32gui.EnumWindows(collect, None)
    return windows


def _available_window(hwnd: int) -> bool:
    if not win32gui.IsWindow(hwnd):
        return False
    if not (win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd)):
        return False
    cloaked = wintypes.DWORD()
    return not (_dwm_attribute(hwnd, DWMWA_CLOAKED, cloaked) and cloaked.value)


def find_gemini_window() -> int | None:
    fallback = None
    for hwnd in _top_level_windows():
        with suppress(*WINDOW_ERRORS):
            if not _available_window(hwnd):
                continue
            title = win32gui.GetWindowText(hwnd).strip()
            if not title:
                continue
            if not win32gui.IsIconic(hwnd):
                left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                if right - left < 220 or bottom - top < 160:
                    continue
            if _window_exe(hwnd) == "gemini.exe":
                if title.startswith("Gemini"):
                    return hwnd
                if win32gui.GetClassName(hwnd) == "Chrome_WidgetWin_1" and fallback is None:
                    fallback = hwnd
    return fallback


def find_hud_window(instance_title: str, gemini_hwnd: int | None) -> int | None:
    matches = []
    for hwnd in _top_level_windows():
        with suppress(*WINDOW_ERRORS):
            if hwnd == gemini_hwnd or not _available_window(hwnd):
                continue
            title = re.sub(r"^\(\d+\)\s*", "", win32gui.GetWindowText(hwnd))
            if title.startswith(instance_title) and _window_exe(hwnd) in HUD_BROWSERS:
                matches.append(hwnd)
    if len(matches) > 1:
        raise ToolError("找到多个本实例工作台窗口，请选择并保留一个窗口后重试。")
    return next(iter(matches), None)


def _set_dwm_attribute(hwnd: int, attribute: int, value: int) -> bool:
    with suppress(AttributeError, OSError):
        setter = ctypes.windll.dwmapi.DwmSetWindowAttribute
        setter.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
        setter.restype = ctypes.c_long
        data = wintypes.DWORD(value)
        return setter(hwnd, attribute, ctypes.byref(data), ctypes.sizeof(data)) == 0
    return False


def find_gemini_executable() -> Path | None:
    local_appdata = os.environ.get("LOCALAPPDATA")
    if not local_appdata:
        return None
    root = Path(local_appdata) / "Google" / "Gemini"
    with suppress(OSError):
        direct = root / "Gemini.exe"
        if direct.is_file():
            return direct
        return next((path for path in sorted(root.glob("app-*/Gemini.exe"), reverse=True) if path.is_file()), None)
    return None


def _find_hud_browser() -> Path | None:
    for env, relative in (
        ("ProgramFiles", "Google/Chrome/Application/chrome.exe"),
        ("ProgramFiles(x86)", "Microsoft/Edge/Application/msedge.exe"),
        ("ProgramFiles", "Microsoft/Edge/Application/msedge.exe"),
    ):
        root = os.environ.get(env)
        if root:
            browser = Path(root) / relative
            if browser.is_file():
                return browser
    return None


def _visible_window_rect(hwnd: int, target: Rect) -> Rect:
    outer = win32gui.GetWindowRect(hwnd)
    visible = wintypes.RECT()
    if (_dwm_attribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, visible)
            and visible.right > visible.left and visible.bottom > visible.top):
        bounds = (visible.left, visible.top, visible.right, visible.bottom)
        return compensate_invisible_frame(target, outer, bounds)
    return target


@lru_cache(maxsize=1)
def _monitor_queries() -> tuple[Any, Any, Any]:
    user32 = ctypes.windll.user32
    from_window = user32.MonitorFromWindow
    from_window.argtypes = (wintypes.HWND, wintypes.DWORD)
    from_window.restype = wintypes.HMONITOR
    from_point = user32.MonitorFromPoint
    from_point.argtypes = (wintypes.POINT, wintypes.DWORD)
    from_point.restype = wintypes.HMONITOR
    get_info = user32.GetMonitorInfoW
    get_info.argtypes = (wintypes.HMONITOR, ctypes.POINTER(_MonitorInfo))
    get_info.restype = wintypes.BOOL
    return from_window, from_point, get_info


def _work_area(hwnd: int | None) -> Rect:
    from_window, from_point, get_info = _monitor_queries()
    if hwnd:
        monitor = from_window(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
    else:
        monitor = from_point(wintypes.POINT(0, 0), win32con.MONITOR_DEFAULTTOPRIMARY)
    info = _MonitorInfo(size=ctypes.sizeof(_MonitorInfo))
    if not monitor or not get_info(monitor, ctypes.byref(info)):
        raise OSError("Monitor work area unavailable")
    return info.work.left, info.work.top, info.work.right, info.work.bottom


def _raise_window(hwnd: int, *, show: bool = False) -> None:
    flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
    win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags | (win32con.SWP_SHOWWINDOW if show else 0))
    win32gui.SetWindowPos(hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)


def _is_zoomed(hwnd: int) -> bool:
    is_zoomed = ctypes.windll.user32.IsZoomed
    is_zoomed.argtypes = (wintypes.HWND,)
    is_zoomed.restype = wintypes.BOOL
    return bool(is_zoomed(hwnd))


class WindowDockManager:
    def __init__(self, *, storage_dir: Path | None = None, monitor_port: int = 17662) -> None:
        _enable_dpi_awareness()
        self._prefs_path = storage_dir / "dock-prefs.json" if storage_dir is not None else None
        self._monitor_port = monitor_port
        self.hud_title = f"{HUD_TITLE} [{secrets.token_hex(6)}]"
        self._lock = threading.Lock()
        self._actions = threading.RLock()
        self._closed = threading.Event()
        self._wake = threading.Event()
        self._watcher: threading.Thread | None = None
        self._on_change: Callable[[dict[str, Any]], None] | None = None
        self._preset = DEFAULT_PRESET
        self._ratio = DEFAULT_RATIO
        self._gemini_side = "left"
        self._magnetic_follow = False
        self._auto_companion = True
        self._companion_monitor_enabled = False
        self._companion_seen_gemini: int | None = None
        self._launch_gemini: int | None = None
        self._launch_attempts = 0
        self._retry_after = 0.0
        self._launch_process: subprocess.Popen | None = None
        self._follow_paused_reason = ""
        self._placed_rects: tuple[Rect, ...] = ()
        self._theme_dark: bool | None = None
        self._docked = False
        self._pair: WindowPair | None = None
        self._last_iconic = (False, False)
        self._last_fg = 0
        self._last_minimize = float("-inf")
        self._last_error = ""
        self._load_prefs()

    def _load_prefs(self) -> None:
        if self._prefs_path is None:
            return
        with suppress(OSError, ValueError):
            prefs = json.loads(self._prefs_path.read_text(encoding="utf-8"))
            if isinstance(prefs, dict):
                if prefs.get("version") == 2:
                    preset = prefs.get("preset")
                    if isinstance(preset, str) and preset in LAYOUT_PRESETS:
                        self._ratio = LAYOUT_PRESETS[preset]["ratio"]
                        self._gemini_side = LAYOUT_PRESETS[preset]["gemini_side"]
                    with suppress(ToolError):
                        self._ratio = _coerce_ratio(prefs.get("ratio"))
                    side = prefs.get("gemini_side")
                    if side in ("left", "right"):
                        self._gemini_side = side
                    self._preset = _preset_for(self._ratio, self._gemini_side)
                    auto_companion = prefs.get("auto_companion")
                    if isinstance(auto_companion, bool):
                        self._auto_companion = auto_companion
                follow = prefs.get("magnetic_follow")
                if isinstance(follow, bool):
                    self._magnetic_follow = follow

    def _save_prefs(self, ratio: float, side: str, follow: bool, auto_companion: bool) -> None:
        path = self._prefs_path
        if path is None:
            return
        pending = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".dock-", delete=False) as file:
                pending = Path(file.name)
                json.dump({
                    "version": 2, "ratio": round(ratio, 2), "gemini_side": side,
                    "preset": _preset_for(ratio, side), "magnetic_follow": follow,
                    "auto_companion": auto_companion,
                }, file)
            pending.replace(path)
        except OSError:
            raise ToolError("无法保存双窗贴靠设置。") from None
        finally:
            if pending is not None:
                with suppress(OSError):
                    pending.unlink(missing_ok=True)

    def set_monitor_port(self, port: int) -> None:
        with self._lock:
            self._monitor_port = port

    def set_on_change(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        with self._lock:
            self._on_change = callback

    def _ensure_watcher_locked(self) -> None:
        active = (self._companion_monitor_enabled and self._auto_companion) or (self._magnetic_follow and self._docked)
        if active and self._watcher is None and not self._closed.is_set():
            self._watcher = threading.Thread(target=self._watch_loop, name="window-dock", daemon=True)
            self._watcher.start()

    def enable_companion_monitor(self, enabled: bool = True) -> None:
        with self._lock:
            self._companion_monitor_enabled = enabled
            self._ensure_watcher_locked()
        self._wake.set()

    def snapshot(self) -> dict[str, Any]:
        gemini = find_gemini_window()
        hud = None
        identity_error = ""
        try:
            hud = find_hud_window(self.hud_title, gemini)
        except ToolError as error:
            identity_error = str(error)
        installed = find_gemini_executable() is not None
        with self._lock:
            effective_ratio = hud_width = None
            clamped = False
            if gemini or hud:
                with suppress(*WINDOW_ERRORS):
                    work = _work_area(gemini or hud)
                    width = work[2] - work[0]
                    if width > 0:
                        left, right = compute_split_rects(work, ratio=self._ratio)
                        effective_ratio, hud_width = left[2] / width, right[2]
                        clamped = left[2] != round(width * self._ratio)
            return {
                "docked": self._docked and gemini is not None and hud is not None,
                "magnetic_follow": self._magnetic_follow,
                "auto_companion": self._auto_companion,
                "preset": self._preset,
                "ratio": round(self._ratio, 2),
                "effective_ratio": effective_ratio, "clamped": clamped, "hud_width_px": hud_width,
                "follow_paused": bool(self._follow_paused_reason),
                "follow_paused_reason": self._follow_paused_reason or None,
                "min_ratio": MIN_RATIO,
                "max_ratio": MAX_RATIO,
                "default_ratio": DEFAULT_RATIO,
                "gemini_side": self._gemini_side,
                "gemini_found": gemini is not None,
                "hud_found": hud is not None,
                "gemini_installed": installed,
                "presets": [{"id": key, "label": value["label"]} for key, value in LAYOUT_PRESETS.items()],
                "last_error": identity_error or self._last_error,
            }

    def _publish(self) -> dict[str, Any]:
        state = self.snapshot()
        with self._lock:
            callback = self._on_change
        if callback is not None and not self._closed.is_set():
            callback(state)
        return state

    def _wait_for_window(self, find: Callable[[], int | None], timeout: float, interval: float) -> int | None:
        deadline = time.monotonic() + timeout
        while not self._closed.is_set():
            hwnd = find()
            if hwnd:
                return hwnd
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._closed.wait(min(interval, remaining))
        return None

    def _launch(self, args: list[str], name: str) -> subprocess.Popen:
        if self._closed.is_set():
            raise ToolError("双窗贴靠服务已关闭。")
        try:
            return subprocess.Popen(args, creationflags=subprocess.DETACHED_PROCESS, close_fds=True)
        except OSError:
            raise ToolError(f"无法打开{name}，请手动打开后重试。") from None

    def _resolve_pair(self, auto_launch: bool, companion_gemini: int | None = None) -> WindowPair | None:
        gemini = find_gemini_window()
        def find_hud():
            return find_hud_window(self.hud_title, gemini)
        hud = find_hud()
        if companion_gemini is not None and (gemini != companion_gemini or win32gui.IsIconic(gemini)):
            self._companion_seen_gemini = None
            return None
        # Check Gemini availability before opening a browser for an incomplete pair.
        if gemini is None:
            executable = find_gemini_executable()
            if executable is None:
                raise ToolError("找不到官方 Gemini.exe，请先安装或打开 Gemini 桌面版。")
            if not auto_launch:
                raise ToolError("请先打开 Gemini 桌面版，再进行双窗贴靠。")
        if hud is None:
            if not auto_launch:
                raise ToolError("请先打开 Gemini MCP 实时工作台，再进行双窗贴靠。")
            browser = _find_hud_browser()
            if browser is None:
                raise ToolError("找不到 Chrome 或 Edge，请手动打开 Gemini MCP 实时工作台。")
            with self._lock:
                port = self._monitor_port
            if self._launch_gemini != gemini:
                self._reset_launch(gemini)
            if self._launch_process is None or self._launch_process.poll() is not None:
                if companion_gemini is not None and not self._can_retry_launch():
                    return None
                self._launch_attempts += 1
                try:
                    self._launch_process = self._launch(
                        [str(browser), f"--app=http://127.0.0.1:{port}/", "--window-size=1280,820"], "实时工作台")
                    hud = self._wait_for_window(find_hud, 6.0, 0.2)
                finally:
                    delay = COMPANION_BACKOFF[min(self._launch_attempts, len(COMPANION_BACKOFF)) - 1]
                    self._retry_after = time.monotonic() + delay
            elif companion_gemini is None:
                hud = self._wait_for_window(find_hud, 6.0, 0.2)
            if hud is None:
                raise ToolError("等待实时工作台窗口超时，请打开工作台后重试。")
        if companion_gemini is not None:
            # The automatic path can launch the HUD, but its Gemini window must already exist.
            with self._lock:
                monitoring = self._companion_monitor_enabled and self._auto_companion
            if not monitoring or find_gemini_window() != companion_gemini or win32gui.IsIconic(companion_gemini):
                self._companion_seen_gemini = None
                return None
            return companion_gemini, hud
        if gemini is None:
            gemini = find_gemini_window()
            if gemini is None:
                self._launch([str(executable)], " Gemini 桌面版")
                gemini = self._wait_for_window(find_gemini_window, 8.0, 0.25)
                if gemini is None:
                    raise ToolError("等待 Gemini 桌面窗口超时，请打开 Gemini 后重试。")
        return gemini, hud

    def _reset_launch(self, gemini: int | None) -> None:
        self._launch_gemini = gemini
        self._launch_attempts = 0
        self._retry_after = 0.0
        self._launch_process = None

    def _can_retry_launch(self) -> bool:
        return (self._launch_attempts < len(COMPANION_BACKOFF) and time.monotonic() >= self._retry_after
                and (self._launch_process is None or self._launch_process.poll() is not None))

    def apply_hud_titlebar_theme(self, dark: bool) -> bool:
        if type(dark) is not bool:
            raise ToolError("dark 必须是布尔值。")
        with self._actions:
            self._theme_dark = dark
            gemini = find_gemini_window()
            hud = find_hud_window(self.hud_title, gemini)
            if not hud or hud == gemini:
                return False
            immersive = _set_dwm_attribute(hud, 20, int(dark)) or _set_dwm_attribute(hud, 19, int(dark))
            caption = _set_dwm_attribute(hud, 35, 0x141313 if dark else 0xFFFFFF)
            return immersive or caption

    def _place_pair(self, pair: WindowPair, ratio: float, side: str) -> None:
        if self._closed.is_set():
            raise ToolError("双窗贴靠服务已关闭。")
        gemini, hud = pair
        if find_gemini_window() != gemini or find_hud_window(self.hud_title, gemini) != hud:
            raise ToolError("双窗身份已改变，请重新并排合体。")
        targets = compute_split_rects(_work_area(gemini or hud), ratio=ratio, gemini_side=side)
        flags = win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
        for hwnd, target in zip(pair, targets):
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            if _is_zoomed(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            rect = _visible_window_rect(hwnd, target)
            win32gui.SetWindowPos(hwnd, 0, *rect, flags)
            # A move to a different-DPI monitor can change the invisible margins.
            adjusted = _visible_window_rect(hwnd, target)
            if adjusted != rect:
                win32gui.SetWindowPos(hwnd, 0, *adjusted, flags)
        for hwnd in (pair[::-1] if win32gui.GetForegroundWindow() == gemini else pair):
            _raise_window(hwnd, show=True)
        self._placed_rects = tuple(win32gui.GetWindowRect(hwnd) for hwnd in pair)
        if self._theme_dark is not None:
            self.apply_hud_titlebar_theme(self._theme_dark)

    def _set_pair(self, pair: WindowPair | None, ratio: float, side: str, follow: bool) -> None:
        if pair is not None and follow:
            self._last_iconic = tuple(bool(win32gui.IsIconic(hwnd)) for hwnd in pair)
            self._last_fg = win32gui.GetForegroundWindow()
            self._last_minimize = float("-inf")
        with self._lock:
            self._pair = pair
            self._docked = pair is not None
            self._ratio, self._gemini_side = ratio, side
            self._preset = _preset_for(ratio, side)
            self._magnetic_follow = follow
            self._follow_paused_reason = ""
            self._last_error = ""
            if pair is not None:
                self._companion_seen_gemini = pair[0]
            self._ensure_watcher_locked()
        self._wake.set()

    def snap(
        self, *, preset: str | None = None, ratio: float | None = None, gemini_side: str | None = None,
        magnetic_follow: bool | None = None, auto_launch: bool = True,
    ) -> dict[str, Any]:
        return self.act("snap", preset=preset, ratio=ratio, gemini_side=gemini_side,
                        magnetic_follow=magnetic_follow, auto_launch=auto_launch)

    def set_follow(self, magnetic_follow: bool) -> dict[str, Any]:
        return self.act("set_follow", magnetic_follow=magnetic_follow)

    def undock(self) -> dict[str, Any]:
        return self.act("undock")

    def act(
        self, action: str, *, preset: str | None = None, ratio: float | None = None,
        gemini_side: str | None = None, magnetic_follow: bool | None = None,
        auto_launch: bool = True, resnap: bool = True, auto_companion: bool | None = None,
        dark: bool | None = None, _companion_gemini: int | None = None,
    ) -> dict[str, Any]:
        if action == "status":
            return self.snapshot()
        if action == "set_theme":
            applied = self.apply_hud_titlebar_theme(dark)
            return {**self.snapshot(), "theme_applied": applied}
        with self._actions:
            try:
                if self._closed.is_set():
                    raise ToolError("双窗贴靠服务已关闭。")
                with self._lock:
                    width_ratio, side = self._ratio, self._gemini_side
                    follow, pair = self._magnetic_follow, self._pair
                    companion = self._auto_companion
                if action == "set_auto_companion":
                    companion = bool(auto_companion)
                    self._save_prefs(width_ratio, side, follow, companion)
                    with self._lock:
                        self._auto_companion = companion
                        self._last_error = ""
                        self._ensure_watcher_locked()
                    self._wake.set()
                    return self._publish()
                if action in ("snap", "set_preset") and (preset is not None or action == "set_preset"):
                    if not isinstance(preset, str) or preset not in LAYOUT_PRESETS:
                        raise ToolError("请选择有效的双窗并排比例。")
                    layout = LAYOUT_PRESETS[preset]
                    width_ratio, side = layout["ratio"], layout["gemini_side"]

                if action == "set_ratio" or (action == "snap" and ratio is not None):
                    width_ratio = _coerce_ratio(ratio)
                if action in ("snap", "set_ratio") and gemini_side in ("left", "right"):
                    side = gemini_side
                if action == "swap_side":
                    side = "right" if side == "left" else "left"

                layout_change = action in ("set_preset", "set_ratio", "swap_side")
                if action == "snap":
                    pair = self._resolve_pair(auto_launch, _companion_gemini)
                    if pair is None:
                        return self.snapshot()
                    follow = True if magnetic_follow is None else bool(magnetic_follow)
                    self._place_pair(pair, width_ratio, side)
                elif layout_change:
                    self._save_prefs(width_ratio, side, follow, companion)
                    with self._lock:
                        self._ratio, self._gemini_side = width_ratio, side
                        self._preset = _preset_for(width_ratio, side)
                    gemini = find_gemini_window()
                    hud = find_hud_window(self.hud_title, gemini)
                    if gemini is None or hud is None:
                        pair = None
                    elif pair is not None or resnap:
                        pair = (gemini, hud)
                        self._place_pair(pair, width_ratio, side)
                elif action in ("set_follow", "resume_follow"):
                    follow = action == "resume_follow" or bool(magnetic_follow)
                    if follow:
                        gemini = find_gemini_window()
                        hud = find_hud_window(self.hud_title, gemini)
                        pair = (gemini, hud) if gemini is not None and hud is not None else None
                        if pair:
                            self._place_pair(pair, width_ratio, side)
                elif action == "undock":
                    pair, follow = None, False
                else:
                    raise ToolError("未知的双窗贴靠操作。")

                if not layout_change:
                    self._save_prefs(width_ratio, side, follow, companion)
                self._set_pair(pair, width_ratio, side, follow)
            except ToolError as exc:
                with self._lock:
                    self._last_error = str(exc)
                self._publish()
                raise
            except WINDOW_ERRORS:
                message = "Windows 无法调整双窗位置，请确认两个窗口已打开后重试。"
                self._lose_pair(message)
                raise ToolError(message) from None
            return self._publish()

    def _lose_pair(self, error: str = "") -> None:
        with self._lock:
            self._pair = None
            self._docked = False
            self._follow_paused_reason = ""
            self._last_error = error
        self._publish()

    def _watch_pair(self, pair: WindowPair, ratio: float, side: str) -> None:
        if (find_gemini_window() != pair[0] or find_hud_window(self.hud_title, pair[0]) != pair[1]
                or not all(_available_window(hwnd) for hwnd in pair)):
            self._lose_pair()
            return

        iconic = tuple(bool(win32gui.IsIconic(hwnd)) for hwnd in pair)
        if self._follow_paused_reason:
            return
        reason = ""
        if any(not minimized and _is_zoomed(hwnd) for hwnd, minimized in zip(pair, iconic)):
            reason = "maximized"
        elif not any(iconic) and not any(self._last_iconic):
            for hwnd, expected in zip(pair, self._placed_rects):
                if any(abs(a - b) > GEOMETRY_TOLERANCE for a, b in zip(win32gui.GetWindowRect(hwnd), expected)):
                    reason = "geometry_changed"
                    break
        if reason:
            with self._lock:
                self._follow_paused_reason = reason
            self._publish()
            return
        if self._last_iconic == (True, True) and iconic != (True, True):
            # Placement restores any still-minimized partner before measuring its frame.
            self._place_pair(pair, ratio, side)
            iconic = tuple(bool(win32gui.IsIconic(hwnd)) for hwnd in pair)
        elif iconic.count(True) == 1:
            minimized = iconic.index(True)
            if not self._last_iconic[minimized]:
                now = time.monotonic()
                if now - self._last_minimize < 0.8:
                    return
                win32gui.ShowWindow(pair[1 - minimized], win32con.SW_MINIMIZE)
                self._last_minimize = now
                iconic = tuple(bool(win32gui.IsIconic(hwnd)) for hwnd in pair)

        fg = win32gui.GetForegroundWindow()
        if self._last_fg not in pair and fg in pair and not any(iconic):
            _raise_window(pair[1 - pair.index(fg)])
            _raise_window(fg)
        self._last_fg, self._last_iconic = fg, iconic

    def _watch_companion(self) -> None:
        with self._lock:
            if not (self._companion_monitor_enabled and self._auto_companion):
                return
        gemini = find_gemini_window()
        if gemini is None:
            self._companion_seen_gemini = None
            self._reset_launch(None)
            return
        if gemini == self._companion_seen_gemini or win32gui.IsIconic(gemini):
            return
        if self._launch_gemini != gemini:
            self._reset_launch(gemini)
            if self._closed.wait(0.3):
                return
        if not find_hud_window(self.hud_title, gemini) and not self._can_retry_launch():
            return
        if find_gemini_window() != gemini or win32gui.IsIconic(gemini):
            self._companion_seen_gemini = None
            return
        with self._lock:
            if not (self._companion_monitor_enabled and self._auto_companion):
                self._companion_seen_gemini = None
                return
        with suppress(ToolError):
            self.act("snap", auto_launch=True, _companion_gemini=gemini)

    def _watch_loop(self) -> None:
        while not self._closed.is_set():
            with self._lock:
                active = self._magnetic_follow and self._docked
                companion = self._companion_monitor_enabled and self._auto_companion
            self._wake.wait(0.35 if active else 0.65 if companion else None)
            self._wake.clear()
            if self._closed.is_set():
                return
            if not self._actions.acquire(blocking=False):
                continue
            try:
                with self._lock:
                    pair = self._pair if self._magnetic_follow and self._docked else None
                    ratio, side = self._ratio, self._gemini_side
                if pair is not None:
                    self._watch_pair(pair, ratio, side)
                self._watch_companion()
            except (*WINDOW_ERRORS, ToolError):
                self._lose_pair("双窗联动已停止，请重新并排合体。")
            finally:
                self._actions.release()

    def close(self) -> None:
        self._closed.set()
        self._wake.set()
        with self._lock:
            watcher = self._watcher
        if watcher is not None and watcher is not threading.current_thread():
            watcher.join(timeout=1.0)
