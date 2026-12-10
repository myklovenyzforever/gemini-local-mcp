from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

import pywintypes
import win32job
from fastmcp.exceptions import ToolError

from power_jobs import launch_shell
from protected_windows import NATIVE_WINDOWS, window_policy_payload
from settings import load_config, protected_mode


_BLACKLIST = ("1password", "bitwarden", "keepass", "consent", "credential", "lsass", "regedit")
_ACTION_TYPES = {"invoke", "click", "set_text", "send_keys", "focus"}
_SNAPSHOT_TTL = 120


def _storage_root(storage_dir: Path) -> Path:
    root = Path(storage_dir).absolute()
    root.mkdir(parents=True, exist_ok=True)
    info = root.lstat()
    if getattr(info, "st_file_attributes", 0) & 0x400:
        raise ToolError("Desktop preference storage cannot be a junction or symbolic link.")
    return root


def _run_powershell(script: str, payload: dict, *, timeout: float = 15) -> dict:
    source = (
        "$ErrorActionPreference = 'Stop'\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
        "$inputData = [Console]::In.ReadToEnd() | ConvertFrom-Json\n"
        "$request = $inputData.request\n"
        "try {\n"
        "  $result = & ([ScriptBlock]::Create($inputData.script))\n"
        "  [Console]::Out.WriteLine(($result | ConvertTo-Json -Compress -Depth 12))\n"
        "} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }\n"
    )
    process = None
    handle = None
    try:
        process, handle = launch_shell(source, Path.cwd(), "powershell", pipe_input=True)
        stdout, stderr = process.communicate(json.dumps({"script": script, "request": payload}).encode("ascii"), timeout=timeout)
    except (OSError, pywintypes.error) as error:
        raise ToolError(f"Could not start the controlled UIAutomation helper: {error}") from None
    except Exception as error:
        if error.__class__.__name__ == "TimeoutExpired":
            if handle is not None:
                with suppress_win32():
                    win32job.TerminateJobObject(handle, 1)
            if process is not None:
                with suppress_win32():
                    process.communicate(timeout=5)
            raise ToolError("The UIAutomation helper exceeded its time limit.") from None
        raise
    finally:
        if handle is not None:
            with suppress_win32():
                handle.Close()
    if process is None:
        raise ToolError("The UIAutomation helper did not start.")
    if process.returncode:
        message = stderr.decode("utf-8", errors="replace").strip()[:600]
        raise ToolError(f"Desktop UIA operation failed: {message or 'helper exited unexpectedly'}")
    try:
        result = json.loads(stdout.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise ToolError("The UIAutomation helper returned invalid UTF-8 JSON.") from None
    if not isinstance(result, dict):
        raise ToolError("The UIAutomation helper returned an invalid response.")
    return result


class suppress_win32:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return isinstance(exc, (OSError, pywintypes.error))


_UIA_PRELUDE = NATIVE_WINDOWS + r"""
$native = Find-NativeWindow
$request.hwnd = $native.Hwnd
if ($request.expected_pid -and $native.Pid -ne $request.expected_pid) { throw 'Stale window owner; take a new snapshot.' }
function Assert-WindowBinding {
    if ($request.expires_ms -and [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() -ge $request.expires_ms) {
        throw 'Desktop snapshot expired; take a new snapshot.'
    }
    $current = Find-NativeWindow
    if ($current.Pid -ne $native.Pid -or $current.Image -ne $native.Image -or $current.ClassName -ne $native.ClassName) {
        throw 'The requested window changed; take a new snapshot.'
    }
}
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$window = [Windows.Automation.AutomationElement]::FromHandle([IntPtr]$native.Hwnd)
if ($null -eq $window -or $window.Current.NativeWindowHandle -ne $native.Hwnd -or $window.Current.ProcessId -ne $native.Pid) {
    throw 'The UI Automation window no longer matches the selected native window.'
}
function Get-Bounds($element) {
    try {
        $rect = $element.Current.BoundingRectangle
        if ($rect.Width -le 0 -or $rect.Height -le 0) { return $null }
        return @([int]$rect.Left, [int]$rect.Top, [int]$rect.Width, [int]$rect.Height)
    } catch { return $null }
}
"""


_WINDOWS_SCRIPT = NATIVE_WINDOWS + r"""
$native = @(Get-NativeWindows)
$windows = @(foreach ($w in $native) {
    if ($w.Protected -or -not $w.Title) { continue }
    $r = $w.Bounds
    @{ hwnd=$w.Hwnd; title=$w.Title; process_id=$w.Pid; process_name=[IO.Path]::GetFileNameWithoutExtension($w.Image)
       bounds=@($r.Left, $r.Top, ($r.Right - $r.Left), ($r.Bottom - $r.Top)) }
})
@{ windows=@($windows | Sort-Object { $_.title }); count=$windows.Count; blocked_windows=@($native | Where-Object Protected).Count }
"""


_SNAPSHOT_SCRIPT = _UIA_PRELUDE + r"""
$maxNodes = [Math]::Max(1, [Math]::Min(500, [int]$request.max_nodes))
$queue = New-Object 'System.Collections.Generic.Queue[object]'
$queue.Enqueue(@{ element = $window; depth = 0 })
$nodes = @()
$ref = 0
$interactiveTypes = @(
    'ControlType.Button', 'ControlType.CheckBox', 'ControlType.ComboBox', 'ControlType.Edit',
    'ControlType.Hyperlink', 'ControlType.ListItem', 'ControlType.MenuItem', 'ControlType.RadioButton',
    'ControlType.Slider', 'ControlType.TabItem', 'ControlType.TreeItem'
)
while ($queue.Count -gt 0 -and $nodes.Count -lt $maxNodes) {
    $current = $queue.Dequeue()
    $children = @()
    try { $children = @($current.element.FindAll([Windows.Automation.TreeScope]::Children, [Windows.Automation.Condition]::TrueCondition)) } catch {}
    foreach ($child in $children) {
        if ($nodes.Count -ge $maxNodes) { break }
        try {
            if ($child.Current.IsOffscreen -or $child.Current.ProcessId -ne $native.Pid) { continue }
            $controlType = [string]$child.Current.ControlType.ProgrammaticName
            $isPassword = [bool]$child.Current.IsPassword
            $name = [string]$child.Current.Name
            $automationId = [string]$child.Current.AutomationId
            $value = ''
            $invoke = $null; $valuePattern = $null; $selection = $null; $toggle = $null; $expand = $null
            try { $invoke = $child.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern) } catch {}
            try { $valuePattern = $child.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern) } catch {}
            try { $selection = $child.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern) } catch {}
            try { $toggle = $child.GetCurrentPattern([Windows.Automation.TogglePattern]::Pattern) } catch {}
            try { $expand = $child.GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern) } catch {}
            if ($isPassword) {
                $value = '***'
            } elseif ($null -ne $valuePattern) {
                try { $value = [string]$valuePattern.Current.Value } catch {}
                if ($value.Length -gt 1000) { $value = $value.Substring(0, 1000) }
            }
            $interactive = $interactiveTypes -contains $controlType -or $null -ne $invoke -or $null -ne $valuePattern -or $null -ne $selection -or $null -ne $toggle
            if ($interactive) { $ref++ }
            $nodes += @{
                ref = $(if ($interactive) { "u$ref" } else { $null })
                hwnd = [int64]$window.Current.NativeWindowHandle
                runtime_id = @($child.GetRuntimeId())
                control_type = $controlType
                name = $name
                automation_id = $automationId
                bounds = (Get-Bounds $child)
                enabled = [bool]$child.Current.IsEnabled
                is_password = $isPassword
                value = $value
                interactive = $interactive
            }
            if ($current.depth -lt 12) { $queue.Enqueue(@{ element = $child; depth = $current.depth + 1 }) }
        } catch {}
    }
}
Assert-WindowBinding
@{
    hwnd = [int64]$window.Current.NativeWindowHandle
    title = [string]$window.Current.Name
    process_id = $native.Pid
    process_name = [IO.Path]::GetFileNameWithoutExtension($native.Image)
    nodes = @($nodes)
    truncated = $queue.Count -gt 0
}
"""


_ACT_SCRIPT = _UIA_PRELUDE + r"""
Add-Type -AssemblyName System.Windows.Forms
$target = $null
if ($request.ref) {
    try {
        $ids = [int[]]@($request.runtime_id)
        $condition = New-Object -TypeName Windows.Automation.PropertyCondition -ArgumentList ([Windows.Automation.AutomationElement]::RuntimeIdProperty, $ids)
        $target = $window.FindFirst([Windows.Automation.TreeScope]::Subtree, $condition)
    } catch {}
    if ($null -eq $target) {
        $id = $request.runtime_id -join ','
        $target = $window.FindAll([Windows.Automation.TreeScope]::Descendants, [Windows.Automation.Condition]::TrueCondition) |
            Where-Object { $_.Current.ProcessId -eq $native.Pid -and ($_.GetRuntimeId() -join ',') -eq $id } |
            Select-Object -First 1
    }
    if ($null -eq $target) { throw 'The control reference is stale; take a new snapshot.' }
} elseif ($request.control_name -or $request.control_type) {
    $all = @($window.FindAll([Windows.Automation.TreeScope]::Subtree, [Windows.Automation.Condition]::TrueCondition))
    $matches = @($all | Where-Object {
        $_.Current.ProcessId -eq $native.Pid -and
        (-not $request.control_name -or $_.Current.Name.Equals([string]$request.control_name, [StringComparison]::OrdinalIgnoreCase)) -and
        (-not $request.control_type -or $_.Current.ControlType.ProgrammaticName -eq [string]$request.control_type)
    })
    if ($matches.Count -eq 1) { $target = $matches[0] }
    elseif ($matches.Count -gt 1) { throw 'More than one control matches; take a snapshot and use its ref.' }
}
if ($null -eq $target -and $request.action -eq 'focus' -and -not ($request.control_type -or $request.control_name)) { $target = $window }
if ($null -eq $target -or $target.Current.ProcessId -ne $native.Pid) { throw 'The requested control was not found or is ambiguous; take a new snapshot.' }
Assert-WindowBinding
$action = [string]$request.action
$method = ''
switch ($action) {
    'focus' {
        $target.SetFocus()
        $method = 'SetFocus'
    }
    'set_text' {
        $pattern = $null
        try { $pattern = $target.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern) } catch {}
        if ($null -eq $pattern) { throw 'This control does not support the UIAutomation ValuePattern.' }
        $pattern.SetValue([string]$request.text)
        $method = 'ValuePattern.SetValue'
    }
    'send_keys' {
        if ($request.protected_mode) { throw 'Global SendKeys is unavailable in protected mode.' }
        $target.SetFocus()
        [Windows.Forms.SendKeys]::SendWait([string]$request.keys)
        $method = 'SendKeys'
    }
    { $_ -eq 'invoke' -or $_ -eq 'click' } {
        $invoke = $null; $toggle = $null; $selection = $null; $expand = $null
        try { $invoke = $target.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern) } catch {}
        try { $toggle = $target.GetCurrentPattern([Windows.Automation.TogglePattern]::Pattern) } catch {}
        try { $selection = $target.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern) } catch {}
        try { $expand = $target.GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern) } catch {}
        if ($null -ne $invoke) { $invoke.Invoke(); $method = 'InvokePattern.Invoke' }
        elseif ($null -ne $selection) { $selection.Select(); $method = 'SelectionItemPattern.Select' }
        elseif ($null -ne $toggle) { $toggle.Toggle(); $method = 'TogglePattern.Toggle' }
        elseif ($null -ne $expand) {
            $state = $expand.Current.ExpandCollapseState
            if ($state -eq [Windows.Automation.ExpandCollapseState]::Collapsed) { $expand.Expand() } else { $expand.Collapse() }
            $method = 'ExpandCollapsePattern'
        } else {
            if ($request.protected_mode) { throw 'This control has no bound UI Automation click pattern.' }
            Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class McpUiaMouse {
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int command);
    [DllImport("user32.dll")] public static extern void mouse_event(uint flags, uint dx, uint dy, uint data, UIntPtr extra);
}
'@
            $rect = $target.Current.BoundingRectangle
            if ($rect.Width -le 0 -or $rect.Height -le 0) { throw 'The control has no clickable bounds.' }
            $hwnd = [IntPtr][int64]$window.Current.NativeWindowHandle
            [McpUiaMouse]::ShowWindow($hwnd, 9) | Out-Null
            [McpUiaMouse]::SetForegroundWindow($hwnd) | Out-Null
            Start-Sleep -Milliseconds 120
            $x = [int]($rect.Left + $rect.Width / 2)
            $y = [int]($rect.Top + $rect.Height / 2)
            [Windows.Forms.Cursor]::Position = New-Object -TypeName System.Drawing.Point -ArgumentList ($x, $y)
            [McpUiaMouse]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
            [McpUiaMouse]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
            $method = 'SetForegroundWindow + mouse click'
        }
    }
    default { throw 'Unsupported desktop action.' }
}
@{
    ok = $true
    action = $action
    method = $method
    hwnd = [int64]$window.Current.NativeWindowHandle
    control_type = [string]$target.Current.ControlType.ProgrammaticName
    name = [string]$target.Current.Name
    is_password = [bool]$target.Current.IsPassword
}
"""


class DesktopAutomator:
    def __init__(self, storage_dir: Path, on_event: Callable[[str, dict], None] | None = None) -> None:
        self.storage_dir = _storage_root(Path(storage_dir))
        self._prefs_path = self.storage_dir / "desktop-prefs.json"
        self._on_event = on_event
        self._lock = threading.RLock()
        self._snapshots: dict[str, dict] = {}
        self._protected_mode = protected_mode(load_config())

    def _emit(self, state: dict) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event("desktop", state)
        except Exception:
            pass

    def is_enabled(self) -> bool:
        try:
            data = json.loads(self._prefs_path.read_text(encoding="utf-8-sig"))
            return data.get("enabled") is True if isinstance(data, dict) else False
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return False

    def set_enabled(self, enabled: bool) -> dict:
        if type(enabled) is not bool:
            raise ToolError("enabled must be true or false.")
        payload = {"enabled": enabled, "updated_at": datetime.now(timezone.utc).isoformat()}
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.storage_dir, prefix=".desktop-prefs-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            with self._lock:
                os.replace(temporary, self._prefs_path)
                if not enabled:
                    self._snapshots.clear()
        except OSError as error:
            raise ToolError(f"Could not persist the desktop automation emergency switch: {error}") from None
        finally:
            if temporary is not None:
                with suppress_win32():
                    temporary.unlink(missing_ok=True)
        result = {"enabled": enabled, "persisted": True}
        self._emit(result)
        return result

    def _payload(self, **values: Any) -> dict:
        return {
            "hwnd": 0,
            "window_title": "",
            "max_nodes": 150,
            **values,
            **window_policy_payload(),
            "protected_mode": self._protected_mode,
        }

    @staticmethod
    def _guard_title(window_title: str | None) -> None:
        if window_title:
            lowered = window_title.casefold()
            if any(token in lowered for token in _BLACKLIST):
                raise ToolError("This sensitive window is blocked from desktop automation.")

    def inspect(
        self, action: Literal["windows", "snapshot"] = "windows", window_title: str | None = None,
        hwnd: int | None = None, max_nodes: int = 150, *, session_id: str = "local",
    ) -> dict:
        if action not in {"windows", "snapshot"}:
            raise ToolError("Unsupported desktop inspection action.")
        if type(max_nodes) is not int or not 1 <= max_nodes <= 500:
            raise ToolError("max_nodes must be between 1 and 500.")
        self._guard_title(window_title)
        if hwnd is not None and (type(hwnd) is not int or hwnd <= 0):
            raise ToolError("hwnd must be a positive integer window handle.")
        if action == "windows":
            return _run_powershell(_WINDOWS_SCRIPT, self._payload())
        if hwnd is None and not window_title:
            raise ToolError("snapshot requires hwnd or window_title.")
        with self._lock:
            if not self.is_enabled():
                raise ToolError("桌面自动化当前已在托盘/工作台暂停")
            result = _run_powershell(_SNAPSHOT_SCRIPT, self._payload(hwnd=hwnd, window_title=window_title, max_nodes=max_nodes))
            if not result.get("hwnd") or (hwnd and result["hwnd"] != hwnd) or not result.get("process_id"):
                raise ToolError("The requested window changed; take a new snapshot.")
            snapshot_id = secrets.token_hex(16)
            refs = {}
            for node in result.get("nodes", []):
                if node.get("ref"):
                    if node.get("hwnd") != result["hwnd"] or not node.get("runtime_id"):
                        raise ToolError("The control does not belong to this window snapshot.")
                    node["ref"] = f"u{snapshot_id}-{node['ref']}"
                    refs[node["ref"]] = node["runtime_id"]
            self._snapshots = {key: value for key, value in self._snapshots.items() if value["until"] > time.monotonic()}
            self._snapshots[session_id] = {
                "snapshot_id": snapshot_id, "hwnd": result["hwnd"], "pid": result["process_id"], "refs": refs,
                "until": time.monotonic() + _SNAPSHOT_TTL, "expires_ms": int((time.time() + _SNAPSHOT_TTL) * 1000),
            }
            result.update(session_id=session_id, snapshot_id=snapshot_id)
        return result

    def act(
        self, action: Literal["invoke", "click", "set_text", "send_keys", "focus"],
        hwnd: int | None = None, window_title: str | None = None, ref: str | None = None,
        control_name: str | None = None, control_type: str | None = None,
        text: str | None = None, keys: str | None = None, *, session_id: str = "local",
    ) -> dict:
        if not self.is_enabled():
            raise ToolError("桌面自动化当前已在托盘/工作台暂停")
        if action not in _ACTION_TYPES:
            raise ToolError("Unsupported desktop action.")
        self._guard_title(window_title)
        if hwnd is not None and (type(hwnd) is not int or hwnd <= 0):
            raise ToolError("hwnd must be a positive integer window handle.")
        if action == "send_keys" and self._protected_mode:
            raise ToolError("Global SendKeys is unavailable in protected mode. Use set_text on a bound control.")
        if action != "focus" and not ref and not control_name and not control_type:
            raise ToolError("Provide ref, control_name, or control_type for this action.")
        if action == "set_text" and text is None:
            raise ToolError("set_text requires text.")
        if text is not None and len(text) > 100000:
            raise ToolError("Desktop text input is too large.")
        if action == "send_keys" and not keys:
            raise ToolError("send_keys requires keys.")
        if keys is not None and len(keys) > 256:
            raise ToolError("Desktop key input is too long.")
        with self._lock:
            if not self.is_enabled():
                raise ToolError("桌面自动化当前已在托盘/工作台暂停")
            binding = {}
            if ref:
                snapshot = self._snapshots.get(session_id)
                if (not snapshot or snapshot["until"] <= time.monotonic() or ref not in snapshot["refs"]
                        or hwnd is not None and hwnd != snapshot["hwnd"]):
                    raise ToolError("Desktop control reference is stale or belongs to another window or session.")
                hwnd = snapshot["hwnd"]
                binding = {"runtime_id": snapshot["refs"][ref], "expected_pid": snapshot["pid"],
                           "expires_ms": snapshot["expires_ms"]}
            payload = self._payload(action=action, hwnd=hwnd, window_title=window_title, ref=ref,
                                    control_name=control_name, control_type=control_type, text=text, keys=keys, **binding)
            result = _run_powershell(_ACT_SCRIPT, payload)
        self._emit(result)
        return result
