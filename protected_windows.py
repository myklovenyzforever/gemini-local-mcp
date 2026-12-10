"""Native window classification shared by UI Automation and masked screen capture."""

import os
import sys
from pathlib import Path


def window_policy_payload() -> dict:
    directories = {Path(__file__).resolve().parent, Path(sys.executable).resolve().parent}
    if os.environ.get("LOCALAPPDATA"):
        directories.add(Path(os.environ["LOCALAPPDATA"]) / "GeminiLocalMcp")
    return {"self_pid": os.getpid(), "self_directories": [str(path) for path in directories]}


NATIVE_WINDOWS = r"""
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

public static class McpWindows {
    [StructLayout(LayoutKind.Sequential)]
    public struct Rect { public int Left, Top, Right, Bottom; }
    public class Window {
        public long Hwnd;
        public int Pid;
        public string Title, ClassName, Image;
        public Rect Bounds;
        public bool Protected, HasBounds;
    }
    delegate bool Callback(IntPtr hwnd, IntPtr unused);
    [DllImport("user32.dll")] static extern bool EnumWindows(Callback cb, IntPtr unused);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hwnd);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hwnd, out Rect rect);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hwnd, out int pid);
    [DllImport("user32.dll")] static extern IntPtr GetWindow(IntPtr hwnd, uint command);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern int GetWindowText(IntPtr hwnd, StringBuilder text, int count);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern int GetClassName(IntPtr hwnd, StringBuilder text, int count);
    [DllImport("kernel32.dll")] static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern bool QueryFullProcessImageName(IntPtr process, uint flags, StringBuilder text, ref int count);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    [DllImport("dwmapi.dll")] static extern int DwmGetWindowAttribute(IntPtr hwnd, int attr, out int value, int size);
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    public static void EnableDpi() {
        try { if (SetThreadDpiAwarenessContext(new IntPtr(-4)) != IntPtr.Zero) return; }
        catch (EntryPointNotFoundException) {}
        SetProcessDPIAware();
    }
    static string ImageName(int pid) {
        IntPtr process = OpenProcess(0x1000, false, pid);
        if (process == IntPtr.Zero) return "";
        try {
            var name = new StringBuilder(32768);
            int size = name.Capacity;
            return QueryFullProcessImageName(process, 0, name, ref size) ? name.ToString() : "";
        } finally { CloseHandle(process); }
    }
    public static bool Blocked(int pid, string image, string cls, string title, int self, string[] directories) {
        if (pid <= 0 || pid == self || String.IsNullOrEmpty(image) || String.IsNullOrEmpty(cls)) return true;
        string exe = Path.GetFileName(image).ToLowerInvariant();
        string text = (title + " " + cls + " " + image).ToLowerInvariant();
        if (exe == "gemini.exe" || cls.Equals("GeminiLocalMcpTrayWnd", StringComparison.OrdinalIgnoreCase) ||
            text.Contains("gemini mcp 实时工作台") || text.Contains("gemini local mcp tray")) return true;
        foreach (string token in new[]{"1password","bitwarden","keepass","lastpass","dashlane","credential","credui","consent","lsass","regedit","windows security","windows 安全","凭据","密码管理器","password manager"})
            if (text.Contains(token)) return true;
        if (title.IndexOf("gemini", StringComparison.OrdinalIgnoreCase) >= 0 &&
            (Array.IndexOf(new[]{"chrome.exe","chromium.exe","msedge.exe","brave.exe","firefox.exe","vivaldi.exe","opera.exe","msedgewebview2.exe"}, exe) >= 0 ||
             image.IndexOf(@"\Google\", StringComparison.OrdinalIgnoreCase) >= 0)) return true;
        foreach (string dir in directories)
            if (image.StartsWith(dir.TrimEnd('\\') + "\\", StringComparison.OrdinalIgnoreCase)) return true;
        return false;
    }
    static Window Read(IntPtr hwnd, int self, string[] dirs) {
        var w = new Window { Hwnd = hwnd.ToInt64() };
        var title = new StringBuilder(32768);
        var cls = new StringBuilder(256);
        GetWindowText(hwnd, title, title.Capacity);
        GetClassName(hwnd, cls, cls.Capacity);
        GetWindowThreadProcessId(hwnd, out w.Pid);
        w.Title = title.ToString(); w.ClassName = cls.ToString(); w.Image = ImageName(w.Pid);
        w.Protected = Blocked(w.Pid, w.Image, w.ClassName, w.Title, self, dirs);
        w.HasBounds = GetWindowRect(hwnd, out w.Bounds);
        return w;
    }
    public static Window[] Visible(int self, string[] dirs) {
        var result = new List<Window>();
        if (!EnumWindows(delegate(IntPtr hwnd, IntPtr unused) {
            int cloaked;
            if (!IsWindowVisible(hwnd) || IsIconic(hwnd) ||
                (DwmGetWindowAttribute(hwnd, 14, out cloaked, 4) == 0 && cloaked != 0)) return true;
            var w = Read(hwnd, self, dirs);
            var seen = new HashSet<IntPtr>();
            for (IntPtr owner = GetWindow(hwnd, 4); !w.Protected && owner != IntPtr.Zero; owner = GetWindow(owner, 4))
                w.Protected = !seen.Add(owner) || Read(owner, self, dirs).Protected;
            result.Add(w);
            return true;
        }, IntPtr.Zero)) throw new InvalidOperationException("Could not enumerate visible windows.");
        return result.ToArray();
    }
}
'@
[McpWindows]::EnableDpi()
function Get-NativeWindows { [McpWindows]::Visible([int]$request.self_pid, [string[]]$request.self_directories) }
function Find-NativeWindow {
    $title = [string]$request.window_title
    $windows = @(Get-NativeWindows)
    if ([long]$request.hwnd -gt 0) {
        $matches = @($windows | Where-Object { $_.Hwnd -eq [long]$request.hwnd })
        if ($title -and $matches.Count -eq 1 -and $matches[0].Title.IndexOf($title, [StringComparison]::OrdinalIgnoreCase) -lt 0) {
            throw 'The title no longer matches the requested HWND.'
        }
    } else {
        if (-not $title) { throw 'Provide hwnd or window_title.' }
        $matches = @($windows | Where-Object { $_.Title.IndexOf($title, [StringComparison]::OrdinalIgnoreCase) -ge 0 })
        if (@($matches | Where-Object Protected).Count) { throw 'The matching window is protected.' }
        $exact = @($matches | Where-Object { $_.Title -eq $title })
        if ($exact.Count) { $matches = $exact }
    }
    if ($matches.Count -ne 1) { throw 'No unique visible window matches the target; check hwnd.' }
    if ($matches[0].Protected) { throw 'The requested window is protected.' }
    return $matches[0]
}
"""
