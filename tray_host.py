#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ctypes
import hashlib
import http.client
import json
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path
from typing import Any

import win32api
import win32con
import win32event
import win32gui
import pywintypes
import winerror


WINDOW_CLASS = "GeminiLocalMcpTrayWnd"
WM_TRAY = win32con.WM_USER + 1
WM_TRAY_UPDATE = 0x8001
WM_TRAY_NOTIFY = 0x8002
TRAY_ID = 1
AUTOSTART_TASK = "GeminiLocalMcpAutoStart"
SYSTEM_VERIFY_CONV_ID = "conv_system_verify"
NIM_ADD = 0x0000
NIM_MODIFY = 0x0001
NIM_DELETE = 0x0002
NIF_MESSAGE = 0x0001
NIF_ICON = 0x0002
NIF_TIP = 0x0004
NIF_INFO = 0x0010
NIIF_INFO = 0x0001
NIIF_WARNING = 0x0002
NIIF_ERROR = 0x0003

ID_OPEN_HUD = 1001
ID_TOGGLE_ROUTING = 1002
ID_RESTART_MCP = 1003
ID_START_ALL = 1004
ID_STOP_ALL = 1005
ID_DOCTOR = 1006
ID_OPEN_LOGS = 1007
ID_TOGGLE_NOTIFICATIONS = 1008
ID_TOGGLE_AUTOSTART = 1009
ID_EXIT = 1010
ID_TOOL_PROFILE_ALL = 1011
ID_TOOL_PROFILE_CODING = 1012
ID_TOOL_PROFILE_OFFICE_RESEARCH = 1013
ID_TOOL_PROFILE_AUTOMATION = 1014
ID_TOGGLE_DESKTOP_CONTROL = 1015
ID_TOGGLE_DOCK_FOLLOW = 1017
ID_TOGGLE_AUTO_COMPANION = 1018

TOOL_PROFILES = (
    ("all", ID_TOOL_PROFILE_ALL, "全能模式（全部工具）", "全能"),
    ("coding", ID_TOOL_PROFILE_CODING, "极速编程（代码/Git/终端/子智能体）", "编程"),
    ("office_research", ID_TOOL_PROFILE_OFFICE_RESEARCH, "科研与办公（文档/看图/下载/科研软件）", "科研"),
    ("automation", ID_TOOL_PROFILE_AUTOMATION, "网页与桌面自动化（浏览器/UIA/截屏）", "自动化"),
)
TOOL_PROFILE_IDS = {command_id: profile for profile, command_id, _, _ in TOOL_PROFILES}
TOOL_PROFILE_LABELS = {profile: label for profile, _, _, label in TOOL_PROFILES}

STATUS_COLORS = {
    "green": ((34, 197, 94), (74, 222, 128)),
    "yellow": ((245, 158, 11), (251, 191, 36)),
    "red": ((239, 68, 68), (248, 113, 113)),
}
SPARKLE_COLORS = ((59, 130, 246), (124, 92, 250), (224, 99, 119))
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def load_config(project: Path) -> dict[str, Any]:
    config: dict[str, Any] = {}
    defaults_path = project / "config.example.json"
    if defaults_path.is_file():
        config.update(json.loads(defaults_path.read_text(encoding="utf-8-sig")))
    config_path = project / "config.json"
    if config_path.is_file():
        overrides = json.loads(config_path.read_text(encoding="utf-8-sig"))
        if isinstance(overrides, dict):
            config.update(overrides)
    for name, default in (
        ("identity_port", 17661),
        ("mcp_port", 17658),
        ("tunnel_metrics_port", 17660),
        ("monitor_port", 17662),
    ):
        value = config.get(name, default)
        try:
            port = int(value)
        except (TypeError, ValueError):
            port = default
        if not 1 <= port <= 65535:
            port = default
        config[name] = port
    return config


def load_prefs(project: Path) -> dict[str, Any]:
    path = project / ".private" / "tray-prefs.json"
    try:
        prefs = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(prefs, dict):
            return {"notifications_enabled": bool(prefs.get("notifications_enabled", True))}
    except (OSError, ValueError, TypeError):
        pass
    return {"notifications_enabled": True}


def save_prefs(project: Path, prefs: dict[str, Any]) -> None:
    private = project / ".private"
    private.mkdir(parents=True, exist_ok=True)
    path = private / "tray-prefs.json"
    temporary = private / "tray-prefs.json.tmp"
    temporary.write_text(json.dumps(prefs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def mutex_name(project: Path) -> str:
    digest = hashlib.sha256(os.path.normcase(str(project.resolve())).encode("utf-8")).hexdigest()[:16]
    return f"Local\\GeminiLocalMcpTray_{digest}"


def acquire_mutex(project: Path) -> tuple[int, bool]:
    handle = win32event.CreateMutex(None, False, mutex_name(project))
    return handle, win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS


def shell_notify(action: int, data: tuple[Any, ...]) -> None:
    notify = getattr(win32gui, "Shell_NotifyIconW", None) or win32gui.Shell_NotifyIcon
    notify(action, data)


def _mix_rgb(start: tuple[int, ...], end: tuple[int, ...], amount: float) -> tuple[float, ...]:
    return tuple(a + (b - a) * amount for a, b in zip(start, end))


@lru_cache(maxsize=12)
def _render_status_icon_rgba(status: str, size: int) -> bytes:
    if size <= 0:
        raise ValueError("Status icon size must be positive.")
    base, highlight = STATUS_COLORS.get(status, STATUS_COLORS["red"])
    samples = [(index + 0.5) * 16 / size for index in range(size * 4)]
    # Soften the astroid near each axis to round the four tips.
    smoothing = 1.1 ** 0.6
    normalizer = (26 ** 2 + 1.1 ** 2) ** 0.3 - smoothing
    star = [(((point - 30) ** 2 + 1.1 ** 2) ** 0.3 - smoothing) / normalizer for point in samples]
    jewel = [(point - 49) ** 2 for point in samples]
    jewel_colors = [_mix_rgb(base, highlight, max(0.0, min(1.0, (49 - point) / 9.5)) * 0.8) for point in samples]
    gradients = []
    for offset in range(len(samples) * 2 - 1):
        t = max(0.0, min((samples[0] * 2 + offset * 16 / size - 34) / 52, 1.0))
        first_stop = int(t > 0.5)
        gradients.append(_mix_rgb(SPARKLE_COLORS[first_stop], SPARKLE_COLORS[first_stop + 1], t * 2 - first_stop))

    pixels = bytearray(size * size * 4)
    for y in range(size):
        for x in range(size):
            red = green = blue = coverage = 0
            for sy in range(y * 4, y * 4 + 4):
                for sx in range(x * 4, x * 4 + 4):
                    distance = jewel[sx] + jewel[sy]
                    if distance <= 9.5 ** 2:
                        r, g, b = jewel_colors[sy]
                    elif distance >= 12.5 ** 2 and star[sx] + star[sy] <= 1:
                        r, g, b = gradients[sx + sy]
                    else:
                        continue
                    red += r
                    green += g
                    blue += b
                    coverage += 1
            if coverage:
                index = (y * size + x) * 4
                pixels[index:index + 4] = bytes((
                    round(red / coverage), round(green / coverage), round(blue / coverage), round(255 * coverage / 16),
                ))
    return bytes(pixels)


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


@lru_cache(maxsize=12)
def render_status_icon_png(status: str, size: int = 64) -> bytes:
    pixels = _render_status_icon_rgba(status, size)
    stride = size * 4
    scanlines = b"".join(b"\0" + pixels[offset:offset + stride] for offset in range(0, len(pixels), stride))
    return (PNG_SIGNATURE + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(scanlines)) + _png_chunk(b"IEND", b""))


def _create_bitmap_icon(status: str, size: int) -> int:
    rgba = _render_status_icon_rgba(status, size)
    mask_stride = (size + 15) // 16 * 2
    bgra = bytearray(len(rgba))
    mask_bits = bytearray(size * mask_stride)
    for y in range(size):
        for x in range(size):
            source = ((size - 1 - y) * size + x) * 4
            r, g, b, alpha = rgba[source:source + 4]
            target = (y * size + x) * 4
            bgra[target:target + 4] = bytes(((b * alpha + 127) // 255, (g * alpha + 127) // 255, (r * alpha + 127) // 255, alpha))
            if alpha == 0:
                mask_bits[y * mask_stride + x // 8] |= 0x80 >> (x % 8)

    gdi = ctypes.windll.gdi32
    create_dib = gdi.CreateDIBSection
    create_dib.argtypes = (wintypes.HDC, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD)
    create_dib.restype = wintypes.HBITMAP
    create_mask = gdi.CreateBitmap
    create_mask.argtypes = (ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p)
    create_mask.restype = wintypes.HBITMAP
    header = ctypes.create_string_buffer(struct.pack("<IiiHHIIiiII", 40, size, size, 1, 32, 0, len(bgra), 0, 0, 0, 0))
    bits = ctypes.c_void_p()
    color = create_dib(None, header, 0, ctypes.byref(bits), None, 0)
    if not color:
        raise ctypes.WinError()
    mask = None
    try:
        ctypes.memmove(bits, bytes(bgra), len(bgra))
        mask = create_mask(size, size, 1, 1, ctypes.create_string_buffer(bytes(mask_bits)))
        if not mask:
            raise ctypes.WinError()
        return win32gui.CreateIconIndirect((True, 0, 0, mask, color))
    finally:
        if mask:
            win32gui.DeleteObject(mask)
        win32gui.DeleteObject(color)


def create_status_icon(status: str) -> int:
    user32 = ctypes.windll.user32
    icon_px = max(32, min(64, user32.GetSystemMetrics(win32con.SM_CXSMICON) * 2))
    png = render_status_icon_png(status)
    create_icon = user32.CreateIconFromResourceEx
    create_icon.argtypes = (ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD, ctypes.c_int, ctypes.c_int, wintypes.UINT)
    create_icon.restype = wintypes.HICON
    icon = create_icon(ctypes.create_string_buffer(png), len(png), True, 0x00030000, icon_px, icon_px, 0)
    return icon or _create_bitmap_icon(status, icon_px)


def append_menu(menu: int, text: str, command_id: int, checked: bool = False, separator: bool = False) -> None:
    flags = win32con.MF_STRING
    if checked:
        flags |= win32con.MF_CHECKED
    if separator:
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
        return
    win32gui.AppendMenu(menu, flags, command_id, text)


def build_menu(
    routing_mode: str,
    notifications_enabled: bool,
    autostart_installed: bool,
    tool_profile: str = "all",
    desktop_enabled: bool = True,
    dock_follow: bool = False,
    auto_companion: bool = True,
) -> int:
    menu = win32gui.CreatePopupMenu()
    routing_label = "已锁定" if routing_mode == "locked" else "智能自动"
    selected_profile = tool_profile if isinstance(tool_profile, str) and tool_profile in TOOL_PROFILE_LABELS else "all"
    profile_label = TOOL_PROFILE_LABELS[selected_profile]
    append_menu(menu, "打开实时工作台 (HUD)", ID_OPEN_HUD)
    append_menu(menu, "双窗磁吸同步最小化/唤醒", ID_TOGGLE_DOCK_FOLLOW, checked=dock_follow)
    append_menu(menu, "打开 Gemini 时自动弹出 3:1 工作台", ID_TOGGLE_AUTO_COMPANION, checked=auto_companion)
    append_menu(menu, f"切换对话分流：当前 [{routing_label}]", ID_TOGGLE_ROUTING)
    append_menu(menu, "热重启 MCP 服务", ID_RESTART_MCP)
    append_menu(menu, "", 0, separator=True)
    append_menu(menu, "启动全部服务", ID_START_ALL)
    append_menu(menu, "停止全部服务", ID_STOP_ALL)
    append_menu(menu, "", 0, separator=True)
    append_menu(menu, "运行健康体检 (Doctor)", ID_DOCTOR)
    append_menu(menu, "打开日志目录 (.private)", ID_OPEN_LOGS)
    append_menu(menu, "桌面完成/报错提醒", ID_TOGGLE_NOTIFICATIONS, checked=notifications_enabled)
    autostart_label = "开机自动启动（已启用）" if autostart_installed else "开机自动启动（未启用）"
    append_menu(menu, autostart_label, ID_TOGGLE_AUTOSTART, checked=autostart_installed)
    append_menu(menu, "", 0, separator=True)
    profile_menu = win32gui.CreatePopupMenu()
    try:
        for profile, command_id, label, _ in TOOL_PROFILES:
            append_menu(profile_menu, label, command_id, checked=profile == selected_profile)
        win32gui.AppendMenu(menu, win32con.MF_POPUP, profile_menu, f"工具场景档位：当前 [{profile_label}]")
    except Exception:
        win32gui.DestroyMenu(profile_menu)
        win32gui.DestroyMenu(menu)
        raise
    append_menu(menu, "允许桌面无障碍操控 (UIA)", ID_TOGGLE_DESKTOP_CONTROL, checked=desktop_enabled)
    append_menu(menu, "", 0, separator=True)
    append_menu(menu, "退出托盘管家", ID_EXIT)
    return menu


def shorten(text: Any, limit: int = 100) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def safe_command_summary(job: dict[str, Any]) -> str:
    command = shorten(job.get("command") or job.get("job_id") or "后台任务", 110)
    command = re.sub(r"(?i)(token|password|secret|api[_-]?key)=([^\s]+)", r"\1=***", command)
    return command


class TrayApp:
    def __init__(self, project: Path) -> None:
        self.project = project
        self.private = project / ".private"
        self.manage = project / "manage.ps1"
        self.config = load_config(project)
        self.prefs = load_prefs(project)
        self.base_url = f"http://127.0.0.1:{self.config['monitor_port']}"
        self.ports = (
            int(self.config["identity_port"]),
            int(self.config["mcp_port"]),
            int(self.config["tunnel_metrics_port"]),
            int(self.config["monitor_port"]),
        )
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.stop_event = threading.Event()
        self.notification_queue: queue.Queue[tuple[str, str, bool]] = queue.Queue()
        self.lock = threading.RLock()
        self.items: dict[Any, dict[str, Any]] = {}
        self.jobs: dict[Any, dict[str, Any]] = {}
        self.routing_mode = "auto"
        self.tool_profile = "all"
        self.desktop_enabled = True
        self.dock_follow = False
        self.auto_companion = True
        self.dock_snap_pending = False
        self.last_dock_snap_at = float("-inf")
        self.services_ready = False
        self.sse_connected = False
        self.current_status = "red"
        self.last_notification_at = 0.0
        self.last_hud_open_at = 0.0
        self.hwnd: int | None = None
        self.hicon: int | None = None
        self.threads: list[threading.Thread] = []

    def _post(self, message: int) -> None:
        if self.hwnd:
            try:
                win32gui.PostMessage(self.hwnd, message, 0, 0)
            except pywintypes.error:
                pass

    def _is_running_locked(self) -> bool:
        return any(item.get("status") == "running" for item in self.items.values()) or any(
            job.get("status") == "running" for job in self.jobs.values()
        )

    def _recompute_status(self) -> None:
        with self.lock:
            running = self._is_running_locked()
            ready = self.services_ready
        status = "red" if not ready else "yellow" if running else "green"
        if status != self.current_status:
            self.current_status = status
            self._post(WM_TRAY_UPDATE)

    def _apply_icon(self) -> None:
        if not self.hwnd:
            return
        new_icon = create_status_icon(self.current_status)
        old_icon = self.hicon
        self.hicon = new_icon
        shell_notify(
            NIM_MODIFY,
            (self.hwnd, TRAY_ID, NIF_ICON, WM_TRAY, new_icon, "Gemini Local MCP"),
        )
        if old_icon:
            win32gui.DestroyIcon(old_icon)

    def _add_icon(self) -> None:
        self.hicon = create_status_icon(self.current_status)
        shell_notify(
            NIM_ADD,
            (
                self.hwnd,
                TRAY_ID,
                NIF_MESSAGE | NIF_ICON | NIF_TIP,
                WM_TRAY,
                self.hicon,
                "Gemini Local MCP",
            ),
        )

    def _remove_icon(self) -> None:
        if self.hwnd:
            try:
                shell_notify(NIM_DELETE, (self.hwnd, TRAY_ID, 0, WM_TRAY, 0, ""))
            except pywintypes.error:
                pass
        if self.hicon:
            win32gui.DestroyIcon(self.hicon)
            self.hicon = None

    def _notify(self, title: str, message: str, is_error: bool = False, *, force: bool = False) -> None:
        with self.lock:
            now = time.monotonic()
            if not force:
                if not self.prefs.get("notifications_enabled", True) or now - self.last_notification_at < 8.0:
                    return
                self.last_notification_at = now
        self.notification_queue.put((title, shorten(message, 240), is_error))
        self._post(WM_TRAY_NOTIFY)

    def _drain_notifications(self) -> None:
        while True:
            try:
                title, message, is_error = self.notification_queue.get_nowait()
            except queue.Empty:
                return
            flags = NIIF_ERROR if is_error else NIIF_INFO
            shell_notify(
                NIM_MODIFY,
                (
                    self.hwnd,
                    TRAY_ID,
                    NIF_INFO,
                    WM_TRAY,
                    self.hicon or 0,
                    "Gemini Local MCP",
                    flags,
                    message,
                    title[:63],
                ),
            )

    def _apply_settings(self, settings: Any) -> None:
        if not isinstance(settings, dict):
            return
        with self.lock:
            tool_profile = settings.get("tool_profile")
            if isinstance(tool_profile, str) and tool_profile in TOOL_PROFILE_LABELS:
                self.tool_profile = tool_profile
            desktop_enabled = settings.get("desktop_enabled")
            if isinstance(desktop_enabled, bool):
                self.desktop_enabled = desktop_enabled

    def _apply_state(self, state: dict[str, Any]) -> None:
        with self.lock:
            settings = state.get("settings") or {}
            self._apply_settings(settings)
            self._apply_dock(state.get("dock"))
            self.items = {
                item.get("id"): item
                for item in (state.get("items") or [])
                if isinstance(item, dict) and item.get("id") is not None
            }
            self.jobs = {
                job.get("job_id"): job
                for job in (state.get("jobs") or [])
                if isinstance(job, dict) and job.get("job_id") is not None
            }
            routing = state.get("routing") or {}
            if routing.get("mode") in ("auto", "locked"):
                self.routing_mode = routing["mode"]
        self._recompute_status()

    def _apply_dock(self, dock: Any) -> None:
        if isinstance(dock, dict):
            with self.lock:
                if isinstance(dock.get("magnetic_follow"), bool):
                    self.dock_follow = dock["magnetic_follow"]
                if isinstance(dock.get("auto_companion"), bool):
                    self.auto_companion = dock["auto_companion"]

    def _handle_upsert(self, item: dict[str, Any]) -> None:
        item_id = item.get("id")
        if item_id is None:
            return
        with self.lock:
            previous = self.items.get(item_id)
            old_status = previous.get("status") if previous else None
            self.items[item_id] = item
        status = item.get("status")
        if status in ("done", "error"):
            if item.get("conv_id") == SYSTEM_VERIFY_CONV_ID:
                self._recompute_status()
                return
            title = shorten(item.get("title") or item.get("tool") or "工具调用", 70)
            if status == "error" and old_status != "error":
                self._notify("工具执行报错", title, is_error=True)
            elif old_status == "running" and status == "done":
                try:
                    duration = int(item.get("duration_ms") or 0)
                except (TypeError, ValueError):
                    duration = 0
                if duration >= 12000:
                    self._notify("长耗时工具调用已完成", f"{title}（{duration / 1000:.1f} 秒）")
        self._recompute_status()

    def _handle_job(self, job: dict[str, Any]) -> None:
        job_id = job.get("job_id")
        if job_id is None:
            return
        with self.lock:
            previous = self.jobs.get(job_id)
            old_status = previous.get("status") if previous else None
            self.jobs[job_id] = job
        status = job.get("status")
        if old_status == "running" and status in ("completed", "failed"):
            summary = safe_command_summary(job)
            if status == "completed":
                self._notify("后台任务已完成", summary)
            else:
                self._notify("后台任务执行失败", summary, is_error=True)
        self._recompute_status()

    def _handle_event(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "state":
            state = event.get("state")
            if isinstance(state, dict):
                self._apply_state(state)
        elif event_type == "settings":
            payload = event.get("payload")
            if isinstance(payload, dict):
                self._apply_settings(payload.get("settings"))
        elif event_type == "dock":
            self._apply_dock(event.get("dock"))
        elif event_type == "upsert" and isinstance(event.get("item"), dict):
            self._handle_upsert(event["item"])
            routing = event.get("routing")
            if isinstance(routing, dict) and routing.get("mode") in ("auto", "locked"):
                with self.lock:
                    self.routing_mode = routing["mode"]
        elif event_type == "job" and isinstance(event.get("job"), dict):
            self._handle_job(event["job"])

    def _fetch_state(self) -> dict[str, Any] | None:
        try:
            with self.opener.open(self.base_url + "/api/state", timeout=2) as response:
                payload = json.loads(response.read().decode("utf-8"))
                return payload if isinstance(payload, dict) else None
        except (OSError, ValueError):
            return None

    def _sse_loop(self) -> None:
        backoff = 1.0
        while not self.stop_event.is_set():
            try:
                with self.opener.open(self.base_url + "/events", timeout=20) as response:
                    with self.lock:
                        self.sse_connected = True
                    backoff = 1.0
                    while not self.stop_event.is_set():
                        line = response.readline()
                        if not line:
                            break
                        if not line.startswith(b"data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw:
                            continue
                        try:
                            event = json.loads(raw.decode("utf-8"))
                        except (UnicodeDecodeError, ValueError):
                            continue
                        if isinstance(event, dict):
                            self._handle_event(event)
            except (OSError, ValueError, http.client.HTTPException):
                pass
            finally:
                with self.lock:
                    self.sse_connected = False
            self.stop_event.wait(backoff)
            backoff = min(15.0, backoff * 2.0)

    @staticmethod
    def _port_open(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                return True
        except OSError:
            return False

    def _health_loop(self) -> None:
        while not self.stop_event.is_set():
            ready = all(self._port_open(port) for port in self.ports)
            with self.lock:
                self.services_ready = ready
            self._recompute_status()
            if not self.sse_connected and self._port_open(int(self.config["monitor_port"])):
                state = self._fetch_state()
                if state:
                    self._apply_state(state)
            self.stop_event.wait(10.0)

    def _post_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        token = (self.private / "hud.token").read_text(encoding="utf-8-sig").strip()
        if not token:
            raise ValueError("missing HUD token")
        body = json.dumps(settings).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + "/api/settings",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Origin": self.base_url,
                "X-HUD-Token": token,
            },
            method="POST",
        )
        with self.opener.open(request, timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("invalid HUD settings response")
        self._apply_settings(payload.get("settings") or {})
        return payload

    def _set_tool_profile(self, tool_profile: str) -> None:
        try:
            self._post_settings({"tool_profile": tool_profile})
            with self.lock:
                self.tool_profile = tool_profile
            self._notify("工具场景档位已切换", f"当前：{TOOL_PROFILE_LABELS[tool_profile]}")
        except (OSError, ValueError):
            self._notify("无法切换工具场景档位", "请确认 MCP 与 HUD 已启动，且 HUD 令牌存在。", is_error=True)

    def _post_dock(self, payload: dict[str, Any]) -> dict[str, Any]:
        token = (self.private / "hud.token").read_text(encoding="utf-8-sig").strip()
        if not token:
            raise OSError("missing HUD token")
        request = urllib.request.Request(
            self.base_url + "/api/dock",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": self.base_url, "X-HUD-Token": token},
            method="POST",
        )
        try:
            response = self.opener.open(request, timeout=15)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            result = json.load(response)
        if not isinstance(result, dict) or not result.get("ok") or not isinstance(result.get("dock"), dict):
            message = result.get("error") if isinstance(result, dict) else None
            raise ValueError(message or "工作台返回了无效的双窗贴靠结果。")
        dock = result["dock"]
        self._apply_dock(dock)
        return dock

    def _dock_snap(self) -> None:
        with self.lock:
            now = time.monotonic()
            if self.dock_snap_pending or now - self.last_dock_snap_at < 0.6:
                return
            self.dock_snap_pending = True
            self.last_dock_snap_at = now
        try:
            self._post_dock({"action": "snap", "auto_launch": True})
        except (OSError, ValueError):
            try:
                self._open_hud()
            except OSError:
                self._notify("无法打开工作台", "请确认 MCP 服务和浏览器可用。", is_error=True, force=True)
        finally:
            with self.lock:
                self.dock_snap_pending = False

    def _toggle_dock(self, command_id: int) -> None:
        with self.lock:
            if command_id == ID_TOGGLE_AUTO_COMPANION:
                payload = {"action": "set_auto_companion", "auto_companion": not self.auto_companion}
            elif self.dock_follow:
                payload = {"action": "undock"}
            else:
                payload = {"action": "set_follow", "magnetic_follow": True}
        try:
            dock = self._post_dock(payload)
        except OSError:
            self._notify("双窗贴靠不可用", "无法连接实时工作台，请启动 MCP 服务后重试。", is_error=True, force=True)
        except ValueError as exc:
            self._notify("双窗贴靠操作失败", str(exc), is_error=True, force=True)
        else:
            if command_id == ID_TOGGLE_AUTO_COMPANION:
                message = "打开 Gemini 时将自动打开工作台。" if dock.get("auto_companion") else "已关闭工作台自动弹出。"
            elif dock.get("magnetic_follow"):
                message = "已开启双窗磁吸联动。"
            else:
                message = "已解除双窗磁吸联动。"
            self._notify("双窗贴靠", message)

    def _toggle_desktop_control(self) -> None:
        enabled = not self.desktop_enabled
        try:
            self._post_settings({"desktop_enabled": enabled})
            with self.lock:
                self.desktop_enabled = enabled
            message = "已恢复桌面无障碍操控" if enabled else "已暂停桌面无障碍操控"
            self._notify("桌面无障碍操控", message)
        except (OSError, ValueError):
            self._notify("无法切换桌面无障碍操控", "请确认 MCP 与 HUD 已启动，且 HUD 令牌存在。", is_error=True)

    def _toggle_routing(self) -> None:
        try:
            token = (self.private / "hud.token").read_text(encoding="utf-8-sig").strip()
            if not token:
                raise ValueError("missing HUD token")
            state = self._fetch_state()
            if not state:
                raise ValueError("HUD unavailable")
            current = (state.get("routing") or {}).get("mode", "auto")
            new_mode = "locked" if current != "locked" else "auto"
            body = json.dumps({"mode": new_mode}).encode("utf-8")
            request = urllib.request.Request(
                self.base_url + "/api/conversations/routing",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Origin": self.base_url,
                    "X-HUD-Token": token,
                },
                method="POST",
            )
            with self.opener.open(request, timeout=3) as response:
                payload = json.loads(response.read().decode("utf-8"))
            routing = payload.get("routing") or {}
            with self.lock:
                self.routing_mode = routing.get("mode", new_mode)
            label = "已锁定" if self.routing_mode == "locked" else "智能自动"
            self._notify("对话分流已切换", f"当前模式：{label}")
        except (OSError, ValueError):
            self._notify("无法切换对话分流", "请确认 MCP 与 HUD 已启动，且 HUD 令牌存在。", is_error=True)

    @staticmethod
    def is_autostart_installed() -> bool:
        try:
            result = subprocess.run(
                ["schtasks.exe", "/Query", "/TN", AUTOSTART_TASK],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=False,
            )
            return result.returncode == 0
        except OSError:
            return False

    def _run_manage(self, action: str, service: str | None = None, autostart_mode: str | None = None) -> None:
        powershell = shutil.which("powershell.exe") or "powershell.exe"
        arguments = [powershell, "-NoProfile", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-File", str(self.manage), "-Action", action]
        if service:
            arguments.extend(["-Service", service])
        if autostart_mode:
            arguments.extend(["-AutostartMode", autostart_mode])
        subprocess.Popen(
            arguments,
            cwd=str(self.project),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def _open_hud(self) -> None:
        with self.lock:
            now = time.monotonic()
            if now - self.last_hud_open_at < 0.6:
                return
            self.last_hud_open_at = now
        self._run_manage("monitor")

    def _open_doctor(self) -> None:
        powershell = shutil.which("powershell.exe") or "powershell.exe"
        quoted_path = str(self.manage).replace("'", "''")
        command = (
            f"& '{quoted_path}' -Action doctor; "
            "if ($Host.Name -eq 'ConsoleHost') { Read-Host '按 Enter 关闭' | Out-Null }"
        )
        subprocess.Popen(
            [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            cwd=str(self.project),
        )

    def _open_logs(self) -> None:
        self.private.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(["explorer.exe", str(self.private)], cwd=str(self.project))

    def _toggle_autostart(self) -> None:
        mode = "uninstall" if self.is_autostart_installed() else "install"
        self._run_manage("autostart", autostart_mode=mode)

    def _dispatch(self, command_id: int) -> None:
        if command_id == ID_OPEN_HUD:
            self._open_hud()
        elif command_id in (ID_TOGGLE_DOCK_FOLLOW, ID_TOGGLE_AUTO_COMPANION):
            threading.Thread(target=self._toggle_dock, args=(command_id,), daemon=True).start()
        elif command_id == ID_TOGGLE_ROUTING:
            threading.Thread(target=self._toggle_routing, daemon=True).start()
        elif command_id == ID_RESTART_MCP:
            self._run_manage("restart", service="mcp")
        elif command_id == ID_START_ALL:
            self._run_manage("start")
        elif command_id == ID_STOP_ALL:
            self._run_manage("stop")
        elif command_id == ID_DOCTOR:
            self._open_doctor()
        elif command_id == ID_OPEN_LOGS:
            self._open_logs()
        elif command_id == ID_TOGGLE_NOTIFICATIONS:
            with self.lock:
                self.prefs["notifications_enabled"] = not self.prefs.get("notifications_enabled", True)
                save_prefs(self.project, self.prefs)
        elif command_id == ID_TOGGLE_AUTOSTART:
            threading.Thread(target=self._toggle_autostart, daemon=True).start()
        elif command_id in TOOL_PROFILE_IDS:
            threading.Thread(target=self._set_tool_profile, args=(TOOL_PROFILE_IDS[command_id],), daemon=True).start()
        elif command_id == ID_TOGGLE_DESKTOP_CONTROL:
            threading.Thread(target=self._toggle_desktop_control, daemon=True).start()
        elif command_id == ID_EXIT:
            win32gui.PostMessage(self.hwnd, win32con.WM_CLOSE, 0, 0)

    def _show_menu(self) -> None:
        with self.lock:
            menu = build_menu(
                self.routing_mode,
                bool(self.prefs.get("notifications_enabled", True)),
                self.is_autostart_installed(),
                self.tool_profile,
                self.desktop_enabled,
                self.dock_follow,
                self.auto_companion,
            )
        try:
            x, y = win32gui.GetCursorPos()
            win32gui.SetForegroundWindow(self.hwnd)
            command_id = win32gui.TrackPopupMenu(
                menu,
                win32con.TPM_RETURNCMD | win32con.TPM_RIGHTBUTTON,
                x,
                y,
                0,
                self.hwnd,
                None,
            )
            if command_id:
                self._dispatch(command_id)
        finally:
            win32gui.DestroyMenu(menu)

    def wnd_proc(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == WM_TRAY:
            event = int(lparam)
            if event in (win32con.WM_LBUTTONUP, win32con.WM_LBUTTONDBLCLK):
                threading.Thread(target=self._dock_snap, daemon=True).start()
            elif event in (win32con.WM_RBUTTONUP, win32con.WM_CONTEXTMENU):
                self._show_menu()
            return 0
        if message == WM_TRAY_UPDATE:
            self._apply_icon()
            return 0
        if message == WM_TRAY_NOTIFY:
            self._drain_notifications()
            return 0
        if message == win32con.WM_CLOSE:
            self.stop_event.set()
            self._remove_icon()
            win32gui.DestroyWindow(hwnd)
            win32gui.PostQuitMessage(0)
            return 0
        if message == win32con.WM_DESTROY:
            self._remove_icon()
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    def run(self) -> None:
        hinstance = win32api.GetModuleHandle(None)

        def wnd_proc(hwnd: int, message: int, wparam: int, lparam: int) -> int:
            return self.wnd_proc(hwnd, message, wparam, lparam)

        window_class = win32gui.WNDCLASS()
        window_class.hInstance = hinstance
        window_class.lpszClassName = WINDOW_CLASS
        window_class.lpfnWndProc = wnd_proc
        window_class.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
        win32gui.RegisterClass(window_class)
        self.hwnd = win32gui.CreateWindowEx(
            0,
            WINDOW_CLASS,
            "Gemini Local MCP Tray",
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            hinstance,
            None,
        )
        try:
            self._add_icon()
            self.threads = [
                threading.Thread(target=self._sse_loop, daemon=True),
                threading.Thread(target=self._health_loop, daemon=True),
            ]
            for thread in self.threads:
                thread.start()
            win32gui.PumpMessages()
        finally:
            self.stop_event.set()
            self._remove_icon()
            if self.hwnd and win32gui.IsWindow(self.hwnd):
                win32gui.DestroyWindow(self.hwnd)
            for thread in self.threads:
                thread.join(timeout=1.0)
            try:
                win32gui.UnregisterClass(WINDOW_CLASS, hinstance)
            except pywintypes.error:
                pass


def run_selftest(project: Path) -> int:
    config = load_config(project)
    prefs = load_prefs(project)
    print(f"[OK] config monitor_port={config['monitor_port']}")
    print(f"[OK] preferences notifications_enabled={prefs['notifications_enabled']}")
    handle, already_exists = acquire_mutex(project)
    try:
        print(f"[OK] mutex {mutex_name(project)} ({'held' if already_exists else 'acquired'})")
        for status in ("green", "yellow", "red"):
            png = render_status_icon_png(status)
            if not png.startswith(PNG_SIGNATURE) or struct.unpack_from(">IIBB", png, 16) != (64, 64, 8, 6):
                raise RuntimeError(f"invalid {status} RGBA PNG header")
            compressed_size, kind = struct.unpack_from(">I4s", png, 33)
            raw = zlib.decompress(png[41:41 + compressed_size])
            alphas = [raw[y * 257 + 1 + x * 4 + 3] for x, y in ((0, 0), (30, 30), (49, 49), (38, 49))]
            if kind != b"IDAT" or alphas != [0, 255, 255, 0]:
                raise RuntimeError(f"incorrect transparency in {status} icon")
            icon = create_status_icon(status)
            if not icon:
                raise RuntimeError(f"failed to create {status} icon")
            win32gui.DestroyIcon(icon)
        fallback_icon = _create_bitmap_icon("red", 32)
        if not fallback_icon:
            raise RuntimeError("failed to create the alpha bitmap fallback icon")
        win32gui.DestroyIcon(fallback_icon)
        print("[OK] supersampled RGBA sparkle icons and monochrome-mask fallback")
        for selected_profile, desktop_enabled, dock_follow in (("coding", False, True), ("automation", True, False)):
            menu = build_menu(
                "auto",
                prefs["notifications_enabled"],
                False,
                selected_profile,
                desktop_enabled,
                dock_follow,
                auto_companion=not dock_follow,
            )
            try:
                count = win32gui.GetMenuItemCount(menu)
                if count < 13:
                    raise RuntimeError("tray menu is incomplete")
                dock_commands = [win32gui.GetMenuItemID(menu, index) for index in range(3)]
                if dock_commands != [ID_OPEN_HUD, ID_TOGGLE_DOCK_FOLLOW, ID_TOGGLE_AUTO_COMPANION]:
                    raise RuntimeError("dock commands are missing below Open HUD")
                dock_state = win32gui.GetMenuState(menu, ID_TOGGLE_DOCK_FOLLOW, win32con.MF_BYCOMMAND)
                if bool(dock_state & win32con.MF_CHECKED) != dock_follow:
                    raise RuntimeError("dock follow check state mismatch")
                auto_state = win32gui.GetMenuState(menu, ID_TOGGLE_AUTO_COMPANION, win32con.MF_BYCOMMAND)
                if bool(auto_state & win32con.MF_CHECKED) != (not dock_follow):
                    raise RuntimeError("auto companion check state mismatch")
                profile_menu = 0
                desktop_item_found = False
                for index in range(count):
                    submenu = win32gui.GetSubMenu(menu, index)
                    if submenu:
                        profile_menu = submenu
                        break
                if not profile_menu:
                    raise RuntimeError("tool profile submenu is missing")
                if win32gui.GetMenuItemCount(profile_menu) != len(TOOL_PROFILES):
                    raise RuntimeError("tool profile submenu is incomplete")
                for index, (profile, command_id, label, _) in enumerate(TOOL_PROFILES):
                    if win32gui.GetMenuItemID(profile_menu, index) != command_id:
                        raise RuntimeError(f"tool profile command mismatch: {profile}")
                    checked = bool(win32gui.GetMenuState(profile_menu, command_id, win32con.MF_BYCOMMAND) & win32con.MF_CHECKED)
                    if checked != (profile == selected_profile):
                        raise RuntimeError(f"tool profile check state mismatch: {profile}")
                for index in range(count):
                    if win32gui.GetMenuItemID(menu, index) == ID_TOGGLE_DESKTOP_CONTROL:
                        desktop_item_found = True
                        break
                if not desktop_item_found:
                    raise RuntimeError("desktop control menu item is missing")
                desktop_state = win32gui.GetMenuState(menu, ID_TOGGLE_DESKTOP_CONTROL, win32con.MF_BYCOMMAND)
                if bool(desktop_state & win32con.MF_CHECKED) != desktop_enabled:
                    raise RuntimeError("desktop control check state mismatch")
                print(f"[OK] native tray menu ({count} items, profile submenu, UIA toggle, dock commands)")
            finally:
                win32gui.DestroyMenu(menu)
        print("[OK] window class and message contract")
        return 0
    finally:
        win32api.CloseHandle(handle)


def stop_existing() -> int:
    try:
        hwnd = win32gui.FindWindow(WINDOW_CLASS, None)
    except pywintypes.error:
        hwnd = 0
    if not hwnd:
        print("Tray host is not running.")
        return 0
    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        if not win32gui.FindWindow(WINDOW_CLASS, None):
            print("Tray host stop signal sent.")
            return 0
        time.sleep(0.1)
    print("Tray host is still shutting down.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gemini Local MCP Windows tray host")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--selftest", action="store_true", help="validate tray components without showing UI")
    mode.add_argument("--stop", action="store_true", help="ask the running tray host to exit")
    args = parser.parse_args(argv)
    project = Path(__file__).resolve().parent
    if args.selftest:
        return run_selftest(project)
    if args.stop:
        return stop_existing()

    handle, already_exists = acquire_mutex(project)
    if already_exists:
        win32api.CloseHandle(handle)
        return 0
    try:
        TrayApp(project).run()
        return 0
    except Exception as exc:
        print(f"Tray host failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        win32api.CloseHandle(handle)


if __name__ == "__main__":
    raise SystemExit(main())
