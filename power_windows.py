import base64
import csv
import ctypes
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath

from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import Image

from drive_files import ScopedFiles
from power_files import find_git, archive_member_parts, zip_member_is_directory


IMAGE_OUTPUT_LIMIT = 4 * 1024 * 1024
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
_JPEG_FRAME_MARKERS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}

_DRAWING = """
Add-Type -AssemblyName System.Drawing
function ConvertTo-Png([System.Drawing.Image]$bitmap, [int]$maximum) {
    $scale = [Math]::Min(1.0, $maximum / [double][Math]::Max($bitmap.Width, $bitmap.Height))
    do {
        $width = [Math]::Max(1, [int][Math]::Floor($bitmap.Width * $scale))
        $height = [Math]::Max(1, [int][Math]::Floor($bitmap.Height * $scale))
        $scaled = [Drawing.Bitmap]::new($width, $height)
        $graphics = [Drawing.Graphics]::FromImage($scaled)
        $memory = [IO.MemoryStream]::new()
        try {
            $graphics.InterpolationMode = [Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
            $graphics.DrawImage($bitmap, 0, 0, $width, $height)
            $scaled.Save($memory, [Drawing.Imaging.ImageFormat]::Png)
            if ($memory.Length -le 4194304) {
                return @{width=$width; height=$height; data=[Convert]::ToBase64String($memory.ToArray())}
            }
        } finally {
            $memory.Dispose()
            $graphics.Dispose()
            $scaled.Dispose()
        }
        $scale *= 0.75
    } while ($width -gt 1 -or $height -gt 1)
    throw 'Could not encode the image within 4 MiB.'
}
"""

_RESIZE = _DRAWING + """
$source = [IO.MemoryStream]::new([Convert]::FromBase64String($request.data))
$converted = $null
$crop = $request.crop
try {
    try {
        $bitmap = [Drawing.Image]::FromStream($source)
    } catch {
        Add-Type -AssemblyName PresentationCore
        $source.Position = 0
        $decoder = [Windows.Media.Imaging.BitmapDecoder]::Create(
            $source, [Windows.Media.Imaging.BitmapCreateOptions]::PreservePixelFormat,
            [Windows.Media.Imaging.BitmapCacheOption]::OnLoad)
        $frame = $decoder.Frames[0]
        if ($crop) {
            Add-Type -AssemblyName WindowsBase
            $rect = [Windows.Int32Rect]::new($crop[0], $crop[1], $crop[2], $crop[3])
            $frame = [Windows.Media.Imaging.CroppedBitmap]::new($frame, $rect)
            $crop = $null
        }
        $scale = [Math]::Min(1.0, $request.maximum / [double][Math]::Max($frame.PixelWidth, $frame.PixelHeight))
        $transform = [Windows.Media.ScaleTransform]::new($scale, $scale)
        $scaled = [Windows.Media.Imaging.TransformedBitmap]::new($frame, $transform)
        $encoder = [Windows.Media.Imaging.PngBitmapEncoder]::new()
        $encoder.Frames.Add([Windows.Media.Imaging.BitmapFrame]::Create($scaled))
        $converted = [IO.MemoryStream]::new()
        $encoder.Save($converted)
        $converted.Position = 0
        $bitmap = [Drawing.Image]::FromStream($converted)
    }
    try {
        if ($crop) {
            $rect = [Drawing.Rectangle]::new($crop[0], $crop[1], $crop[2], $crop[3])
            $region = $bitmap.Clone($rect, [Drawing.Imaging.PixelFormat]::Format32bppArgb)
            try { ConvertTo-Png $region $request.maximum } finally { $region.Dispose() }
        } else {
            ConvertTo-Png $bitmap $request.maximum
        }
    } finally { $bitmap.Dispose() }
} finally {
    if ($converted) { $converted.Dispose() }
    $source.Dispose()
}
"""

_SCREENS = """
Add-Type -AssemblyName System.Windows.Forms
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class McpDesktop {
    [StructLayout(LayoutKind.Sequential)]
    public struct Rect { public int Left, Top, Right, Bottom; }
    private delegate bool WindowCallback(IntPtr window, IntPtr unused);
    [DllImport("user32.dll")] private static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] private static extern bool SetProcessDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")] private static extern bool EnumWindows(WindowCallback callback, IntPtr unused);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr window, StringBuilder text, int count);
    [DllImport("user32.dll")] private static extern bool GetWindowRect(IntPtr window, out Rect rect);
    public static void EnableDpi() {
        try { if (SetProcessDpiAwarenessContext(new IntPtr(-4))) return; }
        catch (EntryPointNotFoundException) {}
        SetProcessDPIAware();
    }
    public static Rect FindWindow(string search) {
        Rect result = new Rect();
        EnumWindows(delegate(IntPtr handle, IntPtr ignored) {
            if (!IsWindowVisible(handle)) return true;
            StringBuilder title = new StringBuilder(1024);
            if (GetWindowText(handle, title, title.Capacity) <= 0 ||
                title.ToString().IndexOf(search, StringComparison.OrdinalIgnoreCase) < 0) return true;
            if (!GetWindowRect(handle, out result) || result.Right <= result.Left || result.Bottom <= result.Top)
                return true;
            return false;
        }, IntPtr.Zero);
        return result;
    }
}
'@
[McpDesktop]::EnableDpi()
$screens = @([Windows.Forms.Screen]::AllScreens | Sort-Object -Property Primary -Descending)
"""

_CAPTURE = _DRAWING + _SCREENS + """
$virtual = [Windows.Forms.SystemInformation]::VirtualScreen
if ($request.title) {
    $window = [McpDesktop]::FindWindow($request.title)
    if ($window.Right -le $window.Left -or $window.Bottom -le $window.Top) {
        throw 'No visible window matches that title.'
    }
    $bounds = [Drawing.Rectangle]::FromLTRB($window.Left, $window.Top, $window.Right, $window.Bottom)
    $bounds = [Drawing.Rectangle]::Intersect($bounds, $virtual)
    $source = 'window'
} elseif ($request.monitor -eq 0) {
    $bounds = $virtual
    $source = 'all-monitors'
} else {
    if ($request.monitor -gt $screens.Count) { throw 'The requested monitor is unavailable.' }
    $bounds = $screens[$request.monitor - 1].Bounds
    $source = 'monitor:' + $request.monitor
}
if ($bounds.Width -le 0 -or $bounds.Height -le 0) { throw 'The requested screen area is unavailable.' }
$bitmap = [Drawing.Bitmap]::new($bounds.Width, $bounds.Height)
$graphics = [Drawing.Graphics]::FromImage($bitmap)
try {
    $graphics.CopyFromScreen($bounds.Location, [Drawing.Point]::Empty, $bounds.Size)
    $result = ConvertTo-Png $bitmap $request.maximum
    $result.source = $source
    $result.monitors_available = $screens.Count
    $result
} finally {
    $graphics.Dispose()
    $bitmap.Dispose()
}
"""

_MONITOR_BOUNDS = _SCREENS + """
@{monitors=@(
    for ($i = 0; $i -lt $screens.Count; $i++) {
        $bounds = $screens[$i].Bounds
        @{monitor=$i + 1; primary=$screens[$i].Primary; x=$bounds.X; y=$bounds.Y; width=$bounds.Width; height=$bounds.Height}
    }
)}
"""

_CLIPBOARD_READ = _DRAWING + """
Add-Type -AssemblyName System.Windows.Forms
if ($request.include_image -and [Windows.Forms.Clipboard]::ContainsImage()) {
    $image = [Windows.Forms.Clipboard]::GetImage()
    try {
        $result = ConvertTo-Png $image 2048
        $result.kind = 'image'
        $result
    } finally { $image.Dispose() }
} elseif ([Windows.Forms.Clipboard]::ContainsFileDropList()) {
    @{kind='files'; files=@([Windows.Forms.Clipboard]::GetFileDropList() | ForEach-Object { $_ })}
} elseif ([Windows.Forms.Clipboard]::ContainsText()) {
    $text = [Windows.Forms.Clipboard]::GetText()
    $truncated = $text.Length -gt 131072
    if ($truncated) { $text = $text.Substring(0, 131072) }
    @{kind='text'; text=$text; truncated=$truncated}
} else {
    @{kind='empty'}
}
"""

_CLIPBOARD_WRITE = """
Add-Type -AssemblyName System.Windows.Forms
if ($request.text.Length -eq 0) {
    [Windows.Forms.Clipboard]::Clear()
} else {
    [Windows.Forms.Clipboard]::SetText($request.text)
}
@{ok=$true}
"""


def _powershell(script: str, payload: dict, *, timeout: int = 15) -> dict:
    source = (
        "$ErrorActionPreference = 'Stop'\n"
        "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
        "$request = [Console]::In.ReadToEnd() | ConvertFrom-Json\n"
        "try {\n"
        "$result = & {\n" + script + "\n}\n"
        "[Console]::Out.WriteLine(($result | ConvertTo-Json -Compress -Depth 8))\n"
        "} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }\n"
    )
    encoded = base64.b64encode(source.encode("utf-16le")).decode("ascii")
    try:
        process = subprocess.run(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-EncodedCommand", encoded],
            input=json.dumps(payload, ensure_ascii=True).encode("ascii"), capture_output=True,
            timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ToolError(f"The Windows desktop helper did not complete: {type(exc).__name__}.") from None
    if process.returncode:
        message = process.stderr.decode("utf-8", errors="replace").strip()[:512]
        raise ToolError(f"Windows desktop operation failed: {message or 'desktop unavailable'}")
    try:
        result = json.loads(process.stdout)
    except ValueError:
        raise ToolError("The Windows desktop helper returned an invalid response.") from None
    if not isinstance(result, dict):
        raise ToolError("The Windows desktop helper returned an invalid response.")
    return result


def image_dimensions(data: bytes) -> tuple[str, int, int]:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24 and data[12:16] == b"IHDR":
        return "png", *struct.unpack_from(">II", data, 16)
    if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 10:
        return "gif", *struct.unpack_from("<HH", data, 6)
    if data.startswith(b"BM") and len(data) >= 26:
        if struct.unpack_from("<I", data, 14)[0] == 12:
            return "bmp", *struct.unpack_from("<HH", data, 18)
        width, height = struct.unpack_from("<ii", data, 18)
        return "bmp", width, abs(height)
    if data.startswith(b"\xff\xd8"):
        offset = 2
        while offset + 4 <= len(data) and data[offset] == 0xFF:
            offset += 1
            if data[offset] == 0xFF:
                continue
            marker = data[offset]
            offset += 1
            if marker in (0xD9, 0xDA):
                break
            if marker in (0x01, *range(0xD0, 0xD8)):
                continue
            size = int.from_bytes(data[offset : offset + 2], "big")
            if size < 2 or offset + size > len(data):
                break
            if marker in _JPEG_FRAME_MARKERS and size >= 7:
                height, width = struct.unpack_from(">HH", data, offset + 3)
                return "jpeg", width, height
            offset += size
    if len(data) >= 20 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            return "webp", int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
        if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            return "webp", (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            width, height = struct.unpack_from("<HH", data, 26)
            return "webp", width & 0x3FFF, height & 0x3FFF
    raise ToolError("The image has an unsupported or invalid header.")


def _image_payload(result: dict, metadata: dict) -> list:
    try:
        data = base64.b64decode(result["data"], validate=True)
        fmt, width, height = image_dimensions(data)
    except (KeyError, ValueError):
        raise ToolError("The Windows desktop helper did not return a valid image.") from None
    return [Image(data=data, format=fmt), {**metadata, "width": width, "height": height, "bytes": len(data)}]


def view_image(
    files: ScopedFiles, path: str, archive_member: str | None, max_dimension: int,
    crop_box: list[int] | None = None,
) -> list:
    if not 1 <= max_dimension <= 8192:
        raise ToolError("max_dimension must be between 1 and 8192.")
    source = files.file_path(path)
    try:
        if archive_member is None:
            if source.suffix.casefold() not in IMAGE_SUFFIXES:
                raise ToolError("Choose a PNG, JPEG, WebP, GIF, or BMP image.")
            with source.open("rb") as stream:
                data = stream.read(64 * 1024 * 1024 + 1)
            if len(data) > 64 * 1024 * 1024:
                raise ToolError("Image files must be at most 64 MiB.")
        else:
            parts = archive_member_parts(archive_member)
            if not parts or PureWindowsPath(parts[-1]).suffix.casefold() not in IMAGE_SUFFIXES:
                raise ToolError("Choose an image member inside the archive.")
            if source.suffix.casefold() not in (".zip", ".docx", ".pptx", ".xlsx"):
                raise ToolError("Image members are supported in .zip, .docx, .pptx, and .xlsx archives.")
            with zipfile.ZipFile(source) as package:
                member = package.getinfo(archive_member)
                archive_member_parts(member.orig_filename)
                if zip_member_is_directory(member) or member.file_size > 16 * 1024 * 1024:
                    raise ToolError("An archive image must be a regular file of at most 16 MiB.")
                with package.open(member) as stream:
                    data = stream.read(16 * 1024 * 1024 + 1)
                if len(data) > 16 * 1024 * 1024:
                    raise ToolError("An archive image must be at most 16 MiB.")
    except (OSError, KeyError, RuntimeError, zipfile.BadZipFile) as exc:
        if isinstance(exc, ToolError):
            raise
        raise ToolError(f"Could not read the image: {exc}") from None

    fmt, width, height = image_dimensions(data)
    if not (width > 0 and height > 0 and width * height <= 100_000_000):
        raise ToolError("Image dimensions are invalid or exceed the 100-megapixel decoding limit.")
    if crop_box is not None:
        if len(crop_box) != 4 or any(type(value) is not int for value in crop_box):
            raise ToolError("crop_box must contain four integers: [x, y, width, height].")
        x, y, crop_width, crop_height = crop_box
        if x < 0 or y < 0 or crop_width < 1 or crop_height < 1 or x + crop_width > width or y + crop_height > height:
            raise ToolError(f"crop_box must fit within the original {width} × {height} image.")
    metadata = {
        "path": files.display_path(source), "archive_member": archive_member,
        "original_width": width, "original_height": height, "crop_box": crop_box,
    }
    if crop_box is not None or fmt == "bmp" or max(width, height) > max_dimension or len(data) > IMAGE_OUTPUT_LIMIT:
        result = _powershell(_RESIZE, {
            "data": base64.b64encode(data).decode("ascii"), "maximum": max_dimension, "crop": crop_box,
        })
        return _image_payload(result, {**metadata, "format": "png"})
    return [Image(data=data, format=fmt), {**metadata, "format": fmt, "width": width, "height": height, "bytes": len(data)}]


def capture_screen(monitor: int, window_title: str | None, max_dimension: int) -> list:
    if monitor < 0 or not 1 <= max_dimension <= 8192:
        raise ToolError("Choose a nonnegative monitor and max_dimension between 1 and 8192.")
    result = _powershell(_CAPTURE, {"monitor": monitor, "title": (window_title or "").strip(), "maximum": max_dimension})
    return _image_payload(result, {"source": result["source"], "monitors_available": result["monitors_available"]})


def read_clipboard(files: ScopedFiles, include_image: bool) -> dict | list:
    result = _powershell(_CLIPBOARD_READ, {"include_image": include_image})
    kind = result.get("kind")
    if kind == "image":
        return _image_payload(result, {"kind": "image"})
    if kind == "files":
        paths = []
        for path in result.get("files", []):
            try:
                paths.append(str(files.resolve(path, allow_root=True)))
            except (ToolError, OSError, ValueError):
                continue
        return {"kind": "files", "files": paths}
    if kind == "text":
        text = result.get("text", "")
        return {"kind": "text", "text": text[:65_536], "truncated": result.get("truncated", False) or len(text) > 65_536}
    return {"kind": "empty"}


def write_clipboard(text: str) -> dict:
    if len(text.encode("utf-8")) > 512 * 1024:
        raise ToolError("Clipboard text must be at most 512 KiB.")
    if "\0" in text:
        raise ToolError("Clipboard text cannot contain a NUL character.")
    try:
        import pyperclip
    except ImportError:
        pyperclip = None
    if pyperclip is not None and text:
        try:
            pyperclip.copy(text)
            return {"ok": True, "chars": len(text)}
        except (pyperclip.PyperclipException, OSError):
            pass
    _powershell(_CLIPBOARD_WRITE, {"text": text})
    return {"ok": True, "chars": len(text)}


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32), ("load", ctypes.c_uint32), ("total", ctypes.c_uint64),
        ("available", ctypes.c_uint64), ("total_page", ctypes.c_uint64), ("available_page", ctypes.c_uint64),
        ("total_virtual", ctypes.c_uint64), ("available_virtual", ctypes.c_uint64),
        ("available_extended", ctypes.c_uint64),
    ]


def _gb(value: int) -> float:
    return round(value / (1024 ** 3), 2)


def _local_command(args: list[str], timeout: float) -> str:
    output = subprocess.run(args, capture_output=True, stdin=subprocess.DEVNULL, check=True,
                            timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW).stdout
    try:
        return output.decode("utf-8-sig")
    except UnicodeDecodeError:
        return output.decode("oem", errors="replace")


def system_diagnostics(files: ScopedFiles) -> dict:
    memory = _MemoryStatus(length=ctypes.sizeof(_MemoryStatus))
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
        raise ToolError("Windows could not provide physical memory statistics.")

    drives = {}
    for root in files._active_roots():
        try:
            directory = files.resolve(str(root), allow_root=True)
            if directory.drive in drives:
                continue
            usage = shutil.disk_usage(directory)
        except (OSError, ToolError):
            continue
        drives[directory.drive] = {
            "drive": directory.drive, "total_gb": _gb(usage.total), "used_gb": _gb(usage.used),
            "free_gb": _gb(usage.free), "percent": round(100 * usage.used / usage.total, 1) if usage.total else 0,
        }

    tools = {"python": sys.executable, "git": find_git(), **{name: shutil.which(name) for name in ("node", "uv", "rg")}}

    def version(executable: str | None) -> str | None:
        if not executable:
            return None
        try:
            first_line = _local_command([executable, "--version"], 3).splitlines()[0]
        except (OSError, subprocess.SubprocessError, IndexError):
            return None
        match = re.search(r"\b\d+\.\d+(?:\.\d+)?(?:[-+][a-zA-Z0-9.-]+)?", first_line)
        return match[0] if match else None

    with ThreadPoolExecutor(max_workers=len(tools)) as pool:
        cli_versions = dict(zip(tools, pool.map(version, tools.values())))
    try:
        monitors = _powershell(_MONITOR_BOUNDS, {}, timeout=6).get("monitors", [])
    except ToolError:
        monitors = []
    return {
        "os": platform.system(), "release": platform.release(), "version": platform.version(),
        "cpu_count": os.cpu_count(), "architecture": platform.machine(),
        "memory": {"total_gb": _gb(memory.total), "available_gb": _gb(memory.available), "used_percent": memory.load},
        "drives": list(drives.values()), "monitors": monitors, "cli_versions": cli_versions,
    }


def _tasks() -> dict[int, dict]:
    tasks = {}
    for row in csv.reader(_local_command(["tasklist.exe", "/FO", "CSV", "/NH"], 7).splitlines()):
        if len(row) >= 5 and row[1].strip().isdigit():
            pid = int(row[1])
            size = "".join(character for character in row[4] if character in "0123456789")
            tasks[pid] = {"pid": pid, "name": PureWindowsPath(row[0]).name, "memory_kb": int(size or "0")}
    return tasks


def inspect_processes_ports(mode: str, port: int | None, name_filter: str | None, limit: int) -> dict:
    if port is not None and not 1 <= port <= 65_535:
        raise ToolError("port must be between 1 and 65535.")
    if limit < 1:
        raise ToolError("limit must be positive.")
    limit = min(limit, 500)
    needle = (name_filter or "").casefold()
    try:
        tasks = _tasks()
        result = {}
        if mode in ("processes", "both"):
            processes = [task for task in tasks.values() if needle in task["name"].casefold()]
            result["processes"] = sorted(processes, key=lambda task: (-task["memory_kb"], task["pid"]))[:limit]
        if mode in ("ports", "both"):
            ports = []
            for row in _local_command(["netstat.exe", "-ano"], 7).splitlines():
                parts = row.split()
                if len(parts) < 4 or parts[0] not in ("TCP", "UDP") or not parts[-1].isdigit():
                    continue
                protocol, local, remote = parts[:3]
                if protocol == "TCP" and (len(parts) < 5 or remote.rsplit(":", 1)[-1] != "0"):
                    continue
                address, separator, local_port = local.rpartition(":")
                if not separator or not local_port.isdigit():
                    continue
                number = int(local_port)
                pid = int(parts[-1])
                name = tasks.get(pid, {}).get("name", "")
                if (port is None or number == port) and needle in name.casefold():
                    ports.append({"protocol": protocol, "address": address.strip("[]"), "port": number, "pid": pid, "name": name})
            result["ports"] = sorted(ports, key=lambda entry: (entry["port"], entry["protocol"], entry["pid"]))[:limit]
        return result
    except (OSError, subprocess.SubprocessError) as exc:
        raise ToolError(f"Windows process inspection failed: {type(exc).__name__}.") from None
