from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import winreg
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pywintypes
import win32api
import win32con
import win32job
from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import Image

from browser_policy import BrowserPolicy, BrowserTransport, ProtectedDestination
from settings import load_config


_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WS_MESSAGE = 64 * 1024 * 1024
_JOB_LAUNCHER = (
    "import subprocess, sys\n"
    "if sys.stdin.buffer.read(1) != b'1':\n"
    "    sys.exit(1)\n"
    "sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL))\n"
)
_SENSITIVE_KEYS = {
    "authorization", "cookie", "set-cookie", "token", "access_token", "refresh_token",
    "id_token", "api_key", "apikey", "password", "secret", "client_secret",
}
_SECRET_QUERY_RE = re.compile(
    r"(?i)(authorization|cookie|token|access_token|refresh_token|id_token|api_key|apikey|password|secret)=([^&\s#]*)"
)


def _session_id(value: str) -> str:
    if not isinstance(value, str) or not _SESSION_RE.fullmatch(value) or value.endswith((".", " ")):
        raise ToolError("Use a browser session ID containing only letters, digits, dots, underscores, or hyphens.")
    return value


def _checked_directory(path: Path) -> None:
    info = path.lstat()
    if getattr(info, "st_file_attributes", 0) & 0x400:
        raise ToolError("Browser storage cannot be placed in a junction or symbolic link.")


def _storage_root(storage_dir: Path) -> Path:
    root = Path(storage_dir).absolute()
    root.mkdir(parents=True, exist_ok=True)
    _checked_directory(root)
    return root


def _redact_text(value: str) -> str:
    value = _SECRET_QUERY_RE.sub(lambda match: f"{match.group(1)}=***", value)
    return re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer ***", value)


def _sanitize(value: Any, key: str = "") -> Any:
    lowered = key.casefold().replace("-", "_")
    if lowered in _SENSITIVE_KEYS or "token" in lowered or "password" in lowered or "secret" in lowered:
        return "***"
    if isinstance(value, dict):
        return {str(name): _sanitize(item, str(name)) for name, item in value.items()}
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _sanitize_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        query = urlencode([(key, "***" if key.casefold().replace("-", "_") in _SENSITIVE_KEYS or "token" in key.casefold() else item)
                           for key, item in parse_qsl(parts.query, keep_blank_values=True)])
        return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
    except ValueError:
        return _redact_text(value)


def _validate_browser_url(url: str) -> str:
    return BrowserPolicy(load_config()).validate(url)


def _browser_candidates() -> list[tuple[str, Path]]:
    candidates: list[tuple[str, Path]] = []
    for name, executable in (("edge", "msedge.exe"), ("chrome", "chrome.exe")):
        found = shutil.which(executable)
        if found:
            candidates.append((name, Path(found)))
        if os.name == "nt":
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{executable}") as key:
                        value = str(winreg.QueryValueEx(key, "")[0]).strip('"')
                    if value:
                        candidates.append((name, Path(value)))
                except OSError:
                    pass
        roots = []
        if name == "edge":
            for variable in ("ProgramFiles", "ProgramFiles(x86)"):
                if os.environ.get(variable):
                    roots.append(Path(os.environ[variable]) / "Microsoft/Edge/Application")
        else:
            for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
                if os.environ.get(variable):
                    roots.append(Path(os.environ[variable]) / "Google/Chrome/Application")
        candidates.extend((name, root / executable) for root in roots)
    return candidates


def detect_browser() -> dict:
    found: dict[str, str] = {}
    for name, path in _browser_candidates():
        if name in found:
            continue
        try:
            if path.is_file() and path.resolve().name.casefold() == {"edge": "msedge.exe", "chrome": "chrome.exe"}[name]:
                found[name] = str(path.absolute())
        except OSError:
            continue
    if not found:
        raise ToolError("Microsoft Edge or Google Chrome was not found on this computer.")
    preferred = "edge" if "edge" in found else "chrome"
    return {"available": found, "selected": preferred, "executable": found[preferred]}


def _launch_isolated(argv: list[str], cwd: Path) -> tuple[subprocess.Popen, Any]:
    handle = win32job.CreateJobObject(None, "")
    process = None
    try:
        info = win32job.QueryInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation, info)
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _JOB_LAUNCHER, *argv], cwd=cwd,
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        member = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, process.pid)
        try:
            win32job.AssignProcessToJobObject(handle, member)
        finally:
            member.Close()
        process.stdin.write(b"1")
        process.stdin.close()
        return process, handle
    except BaseException:
        handle.Close()
        if process is not None:
            with suppress(OSError):
                process.kill()
            with suppress(OSError):
                process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                with suppress(OSError):
                    stream.close()
        raise


class WebSocketClient:
    """Small RFC 6455 client for loopback-only Chromium DevTools sockets."""

    def __init__(self, url: str, on_message: Callable[[dict], None]) -> None:
        try:
            parsed = urlsplit(url)
            host = parsed.hostname
            port = parsed.port
        except ValueError:
            raise ToolError("Chromium returned an invalid DevTools WebSocket URL.") from None
        if parsed.scheme != "ws" or host not in {"127.0.0.1", "localhost", "::1"} or not port or parsed.username or parsed.password:
            raise ToolError("Refusing to connect to a non-loopback DevTools WebSocket.")
        self.url = url
        self._on_message = on_message
        self._socket = socket.create_connection((host, port), timeout=5)
        self._socket.settimeout(0.5)
        self._send_lock = threading.Lock()
        self._call_lock = threading.Lock()
        self._pending: dict[int, dict] = {}
        self._next_id = 0
        self._stop = threading.Event()
        self._buffer = bytearray()
        self._fragments = bytearray()
        self._fragment_opcode: int | None = None
        self._thread = threading.Thread(target=self._read_loop, name="browser-cdp", daemon=True)
        self._read_error: BaseException | None = None
        try:
            self._handshake(parsed)
        except BaseException:
            self._socket.close()
            raise
        self._thread.start()

    def _handshake(self, parsed) -> None:
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        host = f"[{parsed.hostname}]" if parsed.hostname == "::1" else parsed.hostname
        request = (
            f"GET {parsed.path or '/'}{'?' + parsed.query if parsed.query else ''} HTTP/1.1\r\n"
            f"Host: {host}:{parsed.port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self._socket.sendall(request.encode("ascii"))
        data = bytearray()
        while b"\r\n\r\n" not in data:
            chunk = self._socket.recv(4096)
            if not chunk:
                raise ToolError("Chromium closed the DevTools WebSocket during the handshake.")
            data.extend(chunk)
            if len(data) > 65536:
                raise ToolError("Chromium returned an oversized DevTools handshake.")
        header, remainder = bytes(data).split(b"\r\n\r\n", 1)
        self._buffer.extend(remainder)
        lines = header.decode("iso-8859-1").split("\r\n")
        if len(lines) < 1 or " 101 " not in f"{lines[0]} ":
            raise ToolError("Chromium rejected the DevTools WebSocket handshake.")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, separator, value = line.partition(":")
            if separator:
                headers[name.strip().casefold()] = value.strip()
        expected = base64.b64encode(hashlib.sha1((key + _GUID).encode("ascii")).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise ToolError("Chromium returned an invalid DevTools WebSocket accept key.")

    def _send_frame(self, opcode: int, payload: bytes = b"") -> None:
        if self._stop.is_set():
            raise ToolError("The DevTools WebSocket is closed.")
        first = 0x80 | opcode
        length = len(payload)
        if length < 126:
            header = struct.pack("!BB", first, 0x80 | length)
        elif length <= 0xFFFF:
            header = struct.pack("!BBH", first, 0x80 | 126, length)
        else:
            header = struct.pack("!BBQ", first, 0x80 | 127, length)
        mask = secrets.token_bytes(4)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        with self._send_lock:
            self._socket.sendall(header + mask + masked)

    def send_json(self, payload: dict) -> None:
        self._send_frame(0x1, json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def call(self, method: str, params: dict | None = None, timeout: float = 10) -> dict:
        with self._call_lock:
            self._next_id += 1
            request_id = self._next_id
            waiter = {"event": threading.Event(), "result": None, "error": None}
            self._pending[request_id] = waiter
            try:
                self.send_json({"id": request_id, "method": method, "params": params or {}})
            except BaseException:
                self._pending.pop(request_id, None)
                raise
        if not waiter["event"].wait(timeout):
            with self._call_lock:
                self._pending.pop(request_id, None)
            raise ToolError(f"Chromium did not answer {method} within {timeout:g} seconds" +
                            (f": {self._read_error}" if self._read_error else "."))
        if waiter["error"]:
            raise ToolError(f"Chromium {method} failed: {waiter['error'].get('message', 'unknown CDP error')}")
        return waiter["result"] or {}

    def _read_exact(self, size: int) -> bytes | None:
        while len(self._buffer) < size:
            if self._stop.is_set():
                return None
            try:
                chunk = self._socket.recv(min(65536, max(4096, size - len(self._buffer))))
            except socket.timeout:
                continue
            except OSError:
                return None
            if not chunk:
                return None
            self._buffer.extend(chunk)
        result = bytes(self._buffer[:size])
        del self._buffer[:size]
        return result

    def _read_loop(self) -> None:
        try:
            while not self._stop.is_set():
                header = self._read_exact(2)
                if header is None:
                    break
                first, second = header
                fin = bool(first & 0x80)
                opcode = first & 0x0F
                if first & 0x70 or (opcode >= 0x8 and (not fin or (second & 0x7F) > 125)):
                    raise ToolError("Chromium sent an invalid WebSocket frame.")
                masked = bool(second & 0x80)
                length = second & 0x7F
                if length == 126:
                    extended = self._read_exact(2)
                    if extended is None:
                        break
                    length = struct.unpack("!H", extended)[0]
                elif length == 127:
                    extended = self._read_exact(8)
                    if extended is None:
                        break
                    length = struct.unpack("!Q", extended)[0]
                if length > _MAX_WS_MESSAGE or masked:
                    raise ToolError("Chromium sent an oversized or masked WebSocket frame.")
                mask = self._read_exact(4) if masked else None
                payload = self._read_exact(length) if length else b""
                if payload is None:
                    break
                if mask:
                    payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
                if opcode == 0x8:
                    with suppress(OSError):
                        self._send_frame(0x8, payload[:125])
                    break
                if opcode == 0x9:
                    self._send_frame(0xA, payload[:125])
                    continue
                if opcode == 0xA:
                    continue
                if opcode in {0x1, 0x2}:
                    if self._fragment_opcode is not None:
                        raise ToolError("Chromium interleaved WebSocket fragments.")
                    self._fragment_opcode = opcode
                    self._fragments.clear()
                elif opcode != 0x0 or self._fragment_opcode is None:
                    raise ToolError("Chromium sent an unexpected WebSocket continuation frame.")
                self._fragments.extend(payload)
                if len(self._fragments) > _MAX_WS_MESSAGE:
                    raise ToolError("Chromium exceeded the WebSocket message limit.")
                if fin:
                    message_opcode = self._fragment_opcode
                    self._fragment_opcode = None
                    if message_opcode == 0x1:
                        self._dispatch(bytes(self._fragments))
                    self._fragments.clear()
        except (OSError, ValueError, ToolError) as error:
            self._read_error = error
        finally:
            self._stop.set()
            for waiter in list(self._pending.values()):
                waiter["error"] = {"message": "DevTools WebSocket closed"}
                waiter["event"].set()
            self._pending.clear()
            with suppress(OSError):
                self._socket.close()

    def _dispatch(self, payload: bytes) -> None:
        try:
            message = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(message, dict):
            return
        request_id = message.get("id")
        if isinstance(request_id, int):
            waiter = self._pending.get(request_id)
            if waiter is not None:
                waiter["result"] = message.get("result")
                waiter["error"] = message.get("error")
                waiter["event"].set()
                return
        try:
            self._on_message(message)
        except Exception:
            pass

    def close(self) -> None:
        with suppress(OSError, ToolError):
            self._send_frame(0x8, struct.pack("!H", 1000))
        self._stop.set()
        with suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)
        with suppress(OSError):
            self._socket.close()
        if self._thread.is_alive():
            self._thread.join(timeout=2)


_SNAPSHOT_SCRIPT = r"""
(() => {
  const visible = (element) => {
    const style = getComputedStyle(element);
    const rect = element.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none' && style.opacity !== '0';
  };
  const cssPath = (element) => {
    if (element.id) return '#' + CSS.escape(element.id);
    const parts = [];
    let current = element;
    while (current && current.nodeType === 1 && parts.length < 12) {
      let part = current.tagName.toLowerCase();
      if (current.id) { parts.unshift('#' + CSS.escape(current.id)); break; }
      const parent = current.parentElement;
      if (parent) {
        const same = Array.from(parent.children).filter(child => child.tagName === current.tagName);
        if (same.length > 1) part += ':nth-of-type(' + (same.indexOf(current) + 1) + ')';
      }
      parts.unshift(part);
      current = parent;
    }
    return parts.join(' > ');
  };
  const roleFor = (element) => {
    if (element.getAttribute('role')) return element.getAttribute('role');
    const tag = element.tagName.toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'button') return 'button';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'select') return 'combobox';
    if (tag === 'input') return ({checkbox: 'checkbox', radio: 'radio', submit: 'button', button: 'button'})[element.type] || 'textbox';
    return element.isContentEditable ? 'textbox' : tag;
  };
  const textFor = (element) => {
    if (element.type === 'password') return '***';
    return (element.innerText || element.value || element.getAttribute('aria-label') ||
      element.getAttribute('placeholder') || element.getAttribute('title') || element.getAttribute('alt') || '').trim().slice(0, 240);
  };
  const nodes = Array.from(document.querySelectorAll(
    'a[href],button,input:not([type=hidden]),textarea,select,[role=button],[role=link],[role=textbox],[role=combobox],[onclick],[contenteditable=true],[tabindex]'
  )).filter(visible).slice(0, 250);
  return {
    url: location.href,
    title: document.title,
    elements: nodes.map(element => {
      const rect = element.getBoundingClientRect();
      return {
        tag: element.tagName.toLowerCase(), role: roleFor(element), text: textFor(element),
        selector: cssPath(element), disabled: !!element.disabled,
        rect: [Math.round(rect.left + (window.screenX || 0)), Math.round(rect.top + (window.screenY || 0)),
               Math.round(rect.width), Math.round(rect.height)]
      };
    })
  };
})()
"""


@dataclass
class _BrowserSession:
    session_id: str
    profile: Path
    process: subprocess.Popen
    handle: Any
    websocket: WebSocketClient
    transport: BrowserTransport | None = None
    devtools_port: int = 0
    console: deque = field(default_factory=lambda: deque(maxlen=200))
    network: deque = field(default_factory=lambda: deque(maxlen=200))
    requests: dict[str, dict] = field(default_factory=dict)
    events: deque = field(default_factory=lambda: deque(maxlen=200))
    errors: deque = field(default_factory=lambda: deque(maxlen=50))
    refs: dict[str, dict] = field(default_factory=dict)
    ref_counter: int = 0
    closed: bool = False

    def summary(self) -> dict:
        return {
            "session_id": self.session_id, "pid": self.process.pid,
            "status": "closed" if self.closed else ("running" if self.process.poll() is None else "exited"),
            "console_error_count": sum(1 for item in self.console if item.get("level") == "error"),
            "network_error_count": sum(1 for item in self.network if item.get("error") or item.get("status", 0) >= 400),
            "profile": str(self.profile),
        }


class BrowserManager:
    def __init__(self, storage_dir: Path, on_event: Callable[[str, dict], None] | None = None) -> None:
        self.storage_dir = _storage_root(Path(storage_dir))
        self._on_event = on_event
        self._lock = threading.RLock()
        self._sessions: dict[str, _BrowserSession] = {}
        self.policy = BrowserPolicy(load_config())

    def _emit(self, state: dict) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event("browser", state)
        except Exception:
            pass

    def _new_session(self, session_id: str, headless: bool) -> _BrowserSession:
        browser = detect_browser()
        profiles = self.storage_dir / "browser_profiles"
        profiles.mkdir(exist_ok=True)
        _checked_directory(profiles)
        profile = profiles / session_id
        if profile.exists() or profile.is_symlink():
            _checked_directory(profile)
            shutil.rmtree(profile)
        profile.mkdir()
        argv = [
            browser["executable"], "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "--disable-extensions",
            "--disable-sync", "--disable-background-networking",
        ]
        transport = BrowserTransport(self.policy) if self.policy.enabled else None
        if transport:
            argv.extend([
                f"--proxy-server=socks5://127.0.0.1:{transport.port}", "--proxy-bypass-list=<-loopback>",
                "--disable-quic", "--disable-http2", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            ])
        if headless:
            argv.extend(["--headless=new", "--window-size=1280,800"])
        argv.append("about:blank")
        process = None
        handle = None
        websocket = None
        port = 0
        try:
            process, handle = _launch_isolated(argv, profile)
            for stream in (process.stdout, process.stderr):
                threading.Thread(target=self._read_browser_log, args=(stream,), daemon=True).start()
            port, page_url = self._wait_devtools(profile, process)
            self.policy.runtime_ports.add(port)
            if page_url is None:
                targets = self._targets(port)
                page = next((item for item in targets if item.get("type") == "page"), None)
                if page is None:
                    raise ToolError("Chromium did not expose a page target.")
                page_url = page["webSocketDebuggerUrl"]
            websocket = WebSocketClient(page_url, lambda message: self._on_cdp(session_id, message))
            session = _BrowserSession(session_id, profile, process, handle, websocket, transport, port)
            websocket.call("Page.enable")
            websocket.call("Runtime.enable")
            websocket.call("Log.enable")
            websocket.call("Network.enable")
            return session
        except BaseException:
            if websocket is not None:
                websocket.close()
            if handle is not None:
                with suppress(pywintypes.error, OSError):
                    win32job.TerminateJobObject(handle, 1)
                with suppress(pywintypes.error, OSError):
                    handle.Close()
            if process is not None:
                with suppress(OSError):
                    process.wait(timeout=5)
            with suppress(OSError):
                shutil.rmtree(profile)
            if transport:
                transport.close()
            self.policy.runtime_ports.discard(port)
            raise

    @staticmethod
    def _read_browser_log(stream) -> None:
        with stream:
            while chunk := stream.read1(8192):
                del chunk

    @staticmethod
    def _targets(port: int) -> list[dict]:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            connection.request("GET", "/json/list")
            response = connection.getresponse()
            if response.status != 200:
                return []
            data = json.loads(response.read(2 * 1024 * 1024))
            return data if isinstance(data, list) else []
        except (OSError, ValueError, http.client.HTTPException):
            return []
        finally:
            connection.close()

    def _wait_devtools(self, profile: Path, process: subprocess.Popen) -> tuple[int, str | None]:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise ToolError("The isolated browser exited before DevTools became ready.")
            active_port = profile / "DevToolsActivePort"
            try:
                lines = active_port.read_text(encoding="ascii").splitlines()
                port = int(lines[0])
                if 1 <= port <= 65535:
                    targets = self._targets(port)
                    page = next((item for item in targets if item.get("type") == "page" and item.get("webSocketDebuggerUrl")), None)
                    return port, page.get("webSocketDebuggerUrl") if page else None
            except (OSError, ValueError, IndexError):
                pass
            time.sleep(0.1)
        raise ToolError("Timed out waiting for the isolated browser DevTools endpoint.")

    def _on_cdp(self, session_id: str, message: dict) -> None:
        if not self._lock.acquire(blocking=False):
            return
        try:
            session = self._sessions.get(session_id)
        finally:
            self._lock.release()
        if session is None:
            return
        method = message.get("method", "")
        params = message.get("params") or {}
        item: dict | None = None
        if method == "Runtime.consoleAPICalled":
            values = []
            for argument in params.get("args", []):
                value = argument.get("value", argument.get("description", argument.get("type", "")))
                values.append(str(value)[:1000])
            item = {"kind": "console", "level": params.get("type", "log"), "text": _redact_text(" ".join(values))}
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            exception = details.get("exception") or {}
            item = {"kind": "exception", "level": "error", "text": _redact_text(str(exception.get("description") or details.get("text", "Exception"))[:2000]),
                    "url": _sanitize_url(str(details.get("url", ""))), "line": details.get("lineNumber", -1) + 1}
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            level = "error" if entry.get("level") in {"error", "assert"} else str(entry.get("level", "log"))
            item = {"kind": "log-error" if level == "error" else "log", "level": level,
                    "text": _redact_text(str(entry.get("text", ""))[:2000]), "url": _sanitize_url(str(entry.get("url", "")))}
        elif method == "Network.requestWillBeSent":
            request = params.get("request") or {}
            with self._lock:
                session.requests[str(params.get("requestId", ""))] = {
                    "url": _sanitize_url(str(request.get("url", ""))),
                    "method": request.get("method", "GET"), "timestamp": params.get("timestamp"),
                }
                if len(session.requests) > 1000:
                    session.requests.pop(next(iter(session.requests)))
            return
        elif method == "Network.responseReceived":
            response = params.get("response") or {}
            status = response.get("status", 0)
            request = session.requests.get(str(params.get("requestId", "")), {})
            item = {"kind": "network", "request_id": params.get("requestId"),
                    "url": _sanitize_url(str(response.get("url") or request.get("url", ""))),
                    "method": request.get("method", "GET"), "started": request.get("timestamp"),
                    "status": status, "mime_type": response.get("mimeType", ""), "error": status >= 400,
                    "headers": _sanitize(response.get("headers", {}))}
        elif method == "Network.loadingFailed":
            request = session.requests.get(str(params.get("requestId", "")), {})
            item = {"kind": "network", "request_id": params.get("requestId"), "url": request.get("url", ""),
                    "method": request.get("method", "GET"), "started": request.get("timestamp"), "error": True,
                    "error_text": _redact_text(str(params.get("errorText", "Loading failed"))),
                    "blocked_reason": params.get("blockedReason")}
        elif method == "Network.loadingFinished":
            with self._lock:
                request = session.requests.get(str(params.get("requestId", "")), {})
                for previous in reversed(session.network):
                    if previous.get("request_id") == params.get("requestId"):
                        previous["finished"] = True
                        if request.get("timestamp") and params.get("timestamp"):
                            previous["duration_seconds"] = round(max(0, params["timestamp"] - request["timestamp"]), 3)
                        break
            return
        if item is None:
            return
        safe = _sanitize(item)
        with self._lock:
            session.events.append({"cdp_method": method, **safe})
            if item.get("kind") in {"console", "exception", "log", "log-error"}:
                session.console.append(safe)
            if item.get("kind") == "network":
                session.network.append(safe)
            if safe.get("level") == "error" or safe.get("error"):
                session.errors.append(safe)

    def _ensure_session(self, session_id: str, headless: bool) -> _BrowserSession:
        session_id = _session_id(session_id)
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None and session.process.poll() is None and not session.closed:
                return session
            if session is not None:
                self._sessions.pop(session_id, None)
                self._stop_session(session, remove_profile=True)
            session = self._new_session(session_id, headless)
            self._sessions[session_id] = session
            self._emit(session.summary())
            return session

    def _guard_frames(self, session: _BrowserSession) -> None:
        if not self.policy.enabled:
            return
        if session.transport is None or session.transport.blocked.is_set():
            raise ProtectedDestination("This browser session attempted to reach a protected destination.")
        tree = session.websocket.call("Page.getFrameTree").get("frameTree")
        if not tree:
            raise ToolError("Could not verify the active browser frames.")
        pending = [tree]
        while pending:
            node = pending.pop()
            frame = node["frame"]
            url = frame.get("unreachableUrl") or frame.get("url", "")
            if url not in ("about:blank", "about:srcdoc"):
                if url.startswith("blob:"):
                    url = url[5:]
                self.policy.validate(url, resolve=False)
            pending.extend(node.get("childFrames", []))

    def _navigate(self, session: _BrowserSession, url: str | None, wait_ms: int) -> None:
        if url is None:
            return
        self.policy.validate(url)
        if session.transport:
            session.transport.blocked.clear()
        result = session.websocket.call("Page.navigate", {"url": url})
        if result.get("errorText"):
            raise ToolError(f"Browser navigation failed: {result['errorText']}")
        wait_ms = min(max(int(wait_ms), 0), 10000)
        deadline = time.monotonic() + max(5.0, wait_ms / 1000 + 2.0)
        while time.monotonic() < deadline:
            self._guard_frames(session)
            try:
                ready = session.websocket.call("Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True}, timeout=2)
                if ready.get("result", {}).get("value") == "complete":
                    break
            except ToolError:
                pass
            time.sleep(0.05)
        if wait_ms:
            time.sleep(wait_ms / 1000)

    def _raw_snapshot(self, session: _BrowserSession) -> dict:
        self._guard_frames(session)
        response = session.websocket.call("Runtime.evaluate", {"expression": _SNAPSHOT_SCRIPT, "returnByValue": True, "awaitPromise": True})
        self._guard_frames(session)
        if "exceptionDetails" in response:
            raise ToolError("The page rejected the read-only browser snapshot script.")
        value = response.get("result", {}).get("value")
        if not isinstance(value, dict):
            raise ToolError("The browser returned an invalid page snapshot.")
        return value

    def _snapshot(self, session: _BrowserSession) -> dict:
        raw = self._raw_snapshot(session)
        by_selector = {entry["selector"]: ref for ref, entry in session.refs.items()}
        elements = []
        active_refs: set[str] = set()
        for item in raw.get("elements", []):
            selector = item.get("selector")
            if not selector:
                continue
            ref = by_selector.get(selector)
            if ref is None:
                session.ref_counter += 1
                ref = f"e{session.ref_counter}"
            active_refs.add(ref)
            session.refs[ref] = {"selector": selector, "tag": item.get("tag"), "role": item.get("role"), "rect": item.get("rect")}
            elements.append({"ref": ref, "tag": item.get("tag"), "role": item.get("role"),
                             "text": item.get("text", ""), "rect": item.get("rect"), "disabled": item.get("disabled", False)})
        session.refs = {ref: value for ref, value in session.refs.items() if ref in active_refs}
        console_errors = [item for item in session.console if item.get("level") == "error"]
        console_errors.extend(item for item in session.events if item.get("kind") in {"exception", "log-error"})
        network_errors = [item for item in session.network if item.get("error") or item.get("status", 0) >= 400]
        state = {
            "session_id": session.session_id, "url": _sanitize_url(str(raw.get("url", ""))),
            "title": str(raw.get("title", ""))[:500], "elements": elements,
            "console_error_count": len(console_errors), "network_error_count": len(network_errors),
            "recent_errors": list(session.errors)[-20:],
        }
        self._emit(state)
        return state

    @staticmethod
    def _selector(session: _BrowserSession, ref: str | None, selector: str | None) -> str | None:
        if ref and selector:
            raise ToolError("Provide either ref or selector, not both.")
        if ref:
            entry = session.refs.get(ref)
            if entry is None:
                raise ToolError(f"Browser element reference {ref!r} is stale; take a new snapshot.")
            return entry["selector"]
        if selector is not None and (not isinstance(selector, str) or len(selector) > 2000):
            raise ToolError("Provide a valid CSS selector.")
        return selector

    def _evaluate(self, session: _BrowserSession, expression: str, argument: Any = None) -> Any:
        self._guard_frames(session)
        params: dict[str, Any] = {"expression": expression, "returnByValue": True, "awaitPromise": True}
        if argument is not None:
            params["expression"] = f"({expression})({json.dumps(argument, ensure_ascii=False, separators=(',', ':'))})"
        response = session.websocket.call("Runtime.evaluate", params)
        self._guard_frames(session)
        if "exceptionDetails" in response:
            details = response["exceptionDetails"]
            raise ToolError(f"Browser action failed: {details.get('text', 'JavaScript exception')}")
        return response.get("result", {}).get("value")

    def _press(self, session: _BrowserSession, key: str) -> None:
        if not isinstance(key, str) or not key or len(key) > 32:
            raise ToolError("Provide a key name such as Enter, Tab, Escape, or a single character.")
        named = {
            "Enter": (13, "Enter"), "Tab": (9, "Tab"), "Escape": (27, "Escape"),
            "Backspace": (8, "Backspace"), "Delete": (46, "Delete"), "ArrowUp": (38, "ArrowUp"),
            "ArrowDown": (40, "ArrowDown"), "ArrowLeft": (37, "ArrowLeft"), "ArrowRight": (39, "ArrowRight"),
            "Home": (36, "Home"), "End": (35, "End"), "PageUp": (33, "PageUp"), "PageDown": (34, "PageDown"),
        }
        if key in named:
            virtual, code = named[key]
            text = "\r" if key == "Enter" else ""
        elif len(key) == 1 and key.isprintable():
            virtual = ord(key.upper())
            code = f"Key{key.upper()}" if key.isalpha() else f"Digit{key}" if key.isdigit() else key
            text = key
        else:
            raise ToolError("Unsupported key name.")
        base = {"key": key, "code": code, "windowsVirtualKeyCode": virtual, "nativeVirtualKeyCode": virtual}
        self._guard_frames(session)
        session.websocket.call("Input.dispatchKeyEvent", {**base, "type": "rawKeyDown" if not text else "keyDown", **({"text": text} if text else {})})
        if text:
            session.websocket.call("Input.dispatchKeyEvent", {**base, "type": "char", "text": text})
        session.websocket.call("Input.dispatchKeyEvent", {**base, "type": "keyUp"})

    def inspect(
        self, action: Literal["open_snapshot", "snapshot", "console_network", "screenshot", "status"] = "status",
        url: str | None = None, session_id: str = "default", headless: bool = True,
        wait_ms: int = 800, full_page: bool = False,
    ) -> dict | list:
        if action == "status":
            with self._lock:
                sessions = list(self._sessions.values())
            return {"sessions": [session.summary() for session in sessions], "count": len(sessions)}
        if action not in {"open_snapshot", "snapshot", "console_network", "screenshot"}:
            raise ToolError("Unsupported browser inspection action.")
        if url is not None:
            self.policy.validate(url)
        session = self._ensure_session(session_id, headless)
        self._navigate(session, url, wait_ms)
        self._guard_frames(session)
        if action == "console_network":
            with self._lock:
                console = list(session.console)
                network = list(session.network)
                errors = list(session.errors)
            failed = [item for item in network if item.get("error") or item.get("status", 0) >= 400]
            slow = [item for item in network if item.get("duration_seconds", 0) >= 1.0]
            return {"session_id": session.session_id, "console": console, "network": failed + slow,
                    "network_failures": failed, "network_slow": slow, "recent_errors": errors[-50:],
                    "console_error_count": sum(1 for item in console if item.get("level") == "error"),
                    "network_error_count": len(failed)}
        if action == "screenshot":
            params: dict[str, Any] = {"format": "png", "fromSurface": True, "captureBeyondViewport": bool(full_page)}
            if full_page:
                metrics = session.websocket.call("Page.getLayoutMetrics")
                size = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
                params["clip"] = {"x": 0, "y": 0, "width": size.get("width", 1280), "height": size.get("height", 800), "scale": 1}
            result = session.websocket.call("Page.captureScreenshot", params)
            try:
                data = base64.b64decode(result["data"], validate=True)
            except (KeyError, ValueError):
                raise ToolError("Chromium returned an invalid screenshot.") from None
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ToolError("Chromium returned a non-PNG screenshot.")
            state = self._snapshot(session)
            return [Image(data=data, format="png"), {"session_id": session.session_id, "url": state["url"],
                    "title": state["title"], "full_page": bool(full_page), "bytes": len(data)}]
        return self._snapshot(session)

    def act(
        self, action: Literal["click", "type", "press", "select", "scroll", "close"], session_id: str = "default",
        ref: str | None = None, selector: str | None = None, text: str | None = None,
        key: str | None = None, submit: bool = False,
    ) -> dict:
        session_id = _session_id(session_id)
        if action == "close":
            with self._lock:
                session = self._sessions.pop(session_id, None)
            if session is None:
                return {"session_id": session_id, "closed": True, "status": "already_closed"}
            self._stop_session(session, remove_profile=True)
            return {"session_id": session_id, "closed": True, "status": "closed"}
        if action not in {"click", "type", "press", "select", "scroll"}:
            raise ToolError("Unsupported browser action.")
        session = self._ensure_session(session_id, True)
        self._guard_frames(session)
        target = self._selector(session, ref, selector)
        with self._lock:
            previous_errors = len(session.errors)
        if action == "click":
            if target is None:
                raise ToolError("click requires ref or selector.")
            self._evaluate(session, """({selector}) => { const element = document.querySelector(selector); if (!element) throw new Error('Element not found'); element.scrollIntoView({block:'center'}); element.click(); return true; }""",
                           {"selector": target})
        elif action == "type":
            if target is None or text is None:
                raise ToolError("type requires ref or selector and text.")
            if len(text) > 100000:
                raise ToolError("Browser text input is too large.")
            self._evaluate(session, """({selector, value, submit}) => {
                const element = document.querySelector(selector);
                if (!element) throw new Error('Element not found');
                element.focus();
                const prototype = element.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                const setter = Object.getOwnPropertyDescriptor(prototype, 'value')?.set;
                if (setter) setter.call(element, value); else element.value = value;
                element.dispatchEvent(new Event('input', {bubbles:true}));
                element.dispatchEvent(new Event('change', {bubbles:true}));
                if (submit) {
                    const form = element.form || element.closest('form');
                    if (form) form.requestSubmit ? form.requestSubmit() : form.submit();
                    else element.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', code:'Enter', bubbles:true}));
                }
                return true;
            }""", {"selector": target, "value": text, "submit": bool(submit)})
        elif action == "press":
            if target is not None:
                self._evaluate(session, "({selector}) => { const element = document.querySelector(selector); if (!element) throw new Error('Element not found'); element.focus(); return true; }", {"selector": target})
            self._press(session, key or "")
        elif action == "select":
            if target is None or text is None:
                raise ToolError("select requires ref or selector and an option value.")
            selected = self._evaluate(session, """({selector, value}) => {
                const element = document.querySelector(selector);
                if (!element) throw new Error('Element not found');
                if (!element.options || !Array.from(element.options).some(option => option.value === value)) return false;
                element.value = value;
                element.dispatchEvent(new Event('input', {bubbles:true}));
                element.dispatchEvent(new Event('change', {bubbles:true}));
                return true;
            }""", {"selector": target, "value": text})
            if not selected:
                raise ToolError("The selected option does not exist.")
        elif action == "scroll":
            try:
                amount = int(text) if text not in {None, ""} else 600
            except ValueError:
                raise ToolError("scroll text must be an integer pixel delta.") from None
            if target is None:
                self._evaluate(session, "(amount) => window.scrollBy(0, amount)", amount)
            else:
                self._evaluate(session, "({selector}) => { const element = document.querySelector(selector); if (!element) throw new Error('Element not found'); element.scrollIntoView({block:'center'}); return true; }", {"selector": target})
        time.sleep(0.15)
        state = self._snapshot(session)
        with self._lock:
            new_errors = list(session.errors)[previous_errors:]
        return {"action": action, "ok": True, **state, "new_errors": new_errors}

    def _stop_session(self, session: _BrowserSession, *, remove_profile: bool) -> None:
        if session.closed:
            return
        session.closed = True
        with suppress(Exception):
            session.websocket.close()
        with suppress(pywintypes.error, OSError):
            win32job.TerminateJobObject(session.handle, 0)
        with suppress(OSError):
            session.process.wait(timeout=5)
        with suppress(pywintypes.error, OSError):
            session.handle.Close()
        if session.transport:
            session.transport.close()
        self.policy.runtime_ports.discard(session.devtools_port)
        if remove_profile:
            with suppress(OSError):
                shutil.rmtree(session.profile)

    def snapshot_state(self) -> list[dict]:
        with self._lock:
            return [session.summary() for session in self._sessions.values()]

    def shutdown(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            self._stop_session(session, remove_profile=True)
        profiles = self.storage_dir / "browser_profiles"
        if profiles.is_dir():
            for profile in profiles.iterdir():
                if profile.is_dir() and not profile.is_symlink():
                    with suppress(OSError):
                        shutil.rmtree(profile)
