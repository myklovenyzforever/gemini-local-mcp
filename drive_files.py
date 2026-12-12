import ast
import base64
import binascii
import ctypes
import difflib
import hashlib
import msvcrt
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from ctypes import wintypes
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath
from typing import Callable, Literal, TypedDict

from fastmcp.exceptions import ToolError
from send2trash.win.modern import send2trash
import win32con
import win32file


TEXT_LIMIT = 256 * 1024
_TEXT_LIMIT_OVERRIDE: ContextVar[int | None] = ContextVar("scoped_text_limit", default=None)
READ_SLICE_CHAR_LIMIT = 128 * 1024
BATCH_READ_CHAR_LIMIT = 160 * 1024
MAX_READ_LINES = 800
MAX_OUTLINE_BYTES = 1024 * 1024
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
SEARCH_MAX_BYTES = 32 * 1024 * 1024
SEARCH_MAX_FILES = 2000
SEARCH_TIMEOUT_SEC = 8.0
MAX_DIFF_CHARS = 8 * 1024
CHUNK_LIMIT = 48 * 1024
MUTATION_BYTES_LIMIT = 16 * 1024 * 1024
TREE_CHECKPOINT_MAX_BYTES = 32 * 1024 * 1024
TREE_CHECKPOINT_MAX_FILES = 200
REPARSE = stat.FILE_ATTRIBUTE_REPARSE_POINT
FILE_READ_ATTRIBUTES = 0x0080
FILE_TRAVERSE = 0x0020


class _SearchBudget:
    def __init__(self):
        self.deadline = time.monotonic() + SEARCH_TIMEOUT_SEC
        self.files = 0
        self.remaining = SEARCH_MAX_BYTES
        self.reason = None

    def expired(self):
        if self.reason is None and time.monotonic() >= self.deadline:
            self.reason = "timeout"
        return self.reason is not None

    def charge(self, size):
        if size > self.remaining:
            self.reason = "max_bytes"
            return False
        self.remaining -= size
        return True


@contextmanager
def scoped_text_limit(max_bytes: int):
    token = _TEXT_LIMIT_OVERRIDE.set(max_bytes)
    try:
        yield
    finally:
        _TEXT_LIMIT_OVERRIDE.reset(token)


DEFAULT_IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    "dist",
    "build",
    ".idea",
    ".vs",
    "$recycle.bin",
    "system volume information",
    "recovery",
    "perflogs",
}

_DRIVE_ONLY_RE = re.compile(r"^[A-Za-z]:$")
_JS_TS_SYMBOL_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?"
    r"(?:(class)\s+([A-Za-z_$][\w$]*)|(function)\s+([A-Za-z_$][\w$]*)|"
    r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>)"
)
_PS_SYMBOL_RE = re.compile(r"^\s*(function|filter|class)\s+([A-Za-z_][\w-]*)", re.IGNORECASE)
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
_JSON_KEY_RE = re.compile(r'^\s{1,4}"([^"]+)"\s*:')
_PY_FALLBACK_RE = re.compile(r"^(\s*)(async\s+def|def|class)\s+([A-Za-z_][\w]*)")


class ReadBatchItem(TypedDict, total=False):
    path: str
    start_line: int | None
    end_line: int | None
    with_line_numbers: bool


class EditHunk(TypedDict, total=False):
    target: str
    replacement: str
    replace_all: bool
    start_line: int | None
    end_line: int | None


class FileEditOp(TypedDict, total=False):
    path: str
    edits: list[EditHunk]
    create_text: str
    overwrite: bool
    create_parents: bool
    expected_sha256: str | None


def list_mounted_drives() -> list[Path]:
    drives: list[Path] = []
    if os.name == "nt":
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for idx in range(26):
            if mask & (1 << idx):
                candidate = Path(f"{chr(65 + idx)}:\\")
                try:
                    if os.path.isdir(candidate):
                        drives.append(candidate)
                except OSError:
                    continue
    return drives


def _norm_prefix(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path))).rstrip("\\/")


def _io_path(path: Path) -> Path:
    # Win32 MAX_PATH also applies to generated staging names and to mkdir on
    # machines where long paths have not been enabled system-wide.
    if path.is_absolute() and _DRIVE_ONLY_RE.fullmatch(path.drive) and len(str(path).encode("utf-16-le")) >= 440:
        return Path("\\\\?\\" + str(path))
    return path


def _canonical_path(path: Path, *, strict: bool = False) -> Path:
    name = os.path.realpath(_io_path(path), strict=strict)
    return Path(name.removeprefix("\\\\?\\")) if re.match(r"^\\\\\?\\[A-Za-z]:\\", name) else Path(name)


def _scope_prefixes(path: Path) -> set[str]:
    # NTFS short names can denote the same protected directory as its long name.
    return {_norm_prefix(path), _norm_prefix(_canonical_path(path))}


_CREDENTIAL_DIRS = {".ssh", ".gnupg", ".aws", ".kube"}
_DRIVE_PROTECTIONS = ("Windows", "Program Files", "Program Files (x86)", r"ProgramData\Microsoft\Crypto")
_PROFILE_PROTECTIONS = (
    r"Google\Chrome\User Data", r"Google\Chrome Beta\User Data", r"Google\Chrome Dev\User Data",
    r"Google\Chrome SxS\User Data", r"Microsoft\Edge\User Data", r"Microsoft\Edge Beta\User Data",
    r"Microsoft\Edge Dev\User Data", r"Microsoft\Edge SxS\User Data", r"Chromium\User Data",
    r"BraveSoftware\Brave-Browser\User Data", r"Vivaldi\User Data", r"Mozilla\Firefox\Profiles",
    r"Opera Software\Opera Stable", r"Opera Software\Opera GX Stable", r"Google\Gemini\User Data",
)
_PROTECTED_SUFFIXES = (*_PROFILE_PROTECTIONS, r"AppData\Local\GeminiLocalMcp", r"GeminiLocalMcp\.private")


def _builtin_protected_paths() -> set[Path]:
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
    roaming = Path(os.environ.get("APPDATA") or home / "AppData/Roaming")
    system = Path(os.environ.get("SystemRoot") or "C:/Windows")
    program_data = Path(os.environ.get("ProgramData") or Path(system.anchor) / "ProgramData")
    paths = {system, program_data / "Microsoft/Crypto", local / "GeminiLocalMcp", Path(__file__).resolve().parent / ".private"}
    paths.update(Path(system.anchor) / part for part in _DRIVE_PROTECTIONS)
    paths.update(Path(os.environ[key]) for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432") if os.environ.get(key))
    paths.update(home / name for name in _CREDENTIAL_DIRS)
    paths.update(local / name for name in _PROFILE_PROTECTIONS)
    paths.update(roaming / name for name in _PROFILE_PROTECTIONS if name.startswith(("Mozilla", "Opera")))
    return paths


def _protected_components(path: Path) -> bool:
    parts = {part.casefold() for part in path.parts}
    tail = "\\" + "\\".join(path.parts[1:]).casefold() + "\\"
    return (bool(parts & _CREDENTIAL_DIRS)
            or any(tail.startswith("\\" + name.casefold() + "\\") for name in _DRIVE_PROTECTIONS)
            or any("\\" + name.casefold() + "\\" in tail for name in _PROTECTED_SUFFIXES))


def _protected_path(path: Path, prefixes) -> bool:
    for norm in _scope_prefixes(path):
        if _protected_components(Path(norm)) or any(norm == ex or norm.startswith(ex + "\\") for ex in prefixes):
            return True
    return False


def validate_scope_roots(default: Path, roots: list[Path] | tuple[Path, ...], all_drives: bool,
                         excluded_paths=()) -> None:
    for path in (default, *roots):
        if not path.is_absolute() or not _DRIVE_ONLY_RE.fullmatch(path.drive):
            raise ValueError("default_root and authorized roots must be absolute local drive paths.")
        for part in path.parts[1:]:
            try:
                ScopedFiles._validate_component(part)
            except ToolError as exc:
                raise ValueError(f"Invalid scope path {path}: {exc}") from None
    if not all_drives and not any(
        default.is_relative_to(root) and _canonical_path(default).is_relative_to(_canonical_path(root)) for root in roots
    ):
        raise ValueError(f"default_root {default} is outside the authorized roots.")
    if _io_path(default).exists() and not _io_path(default).is_dir():
        raise ValueError(f"default_root {default} must be a directory.")
    protected = _builtin_protected_paths().union(excluded_paths)
    if _protected_path(default, {prefix for path in protected for prefix in _scope_prefixes(path)}):
        raise ValueError(f"default_root {default} is a protected path.")


class _HandleInfo(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD), ("created", wintypes.FILETIME), ("accessed", wintypes.FILETIME),
        ("written", wintypes.FILETIME), ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD), ("links", wintypes.DWORD), ("index_high", wintypes.DWORD),
        ("index_low", wintypes.DWORD),
    ]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_final_path = _kernel.GetFinalPathNameByHandleW
_final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
_final_path.restype = wintypes.DWORD
_file_information = _kernel.GetFileInformationByHandle
_file_information.argtypes = (wintypes.HANDLE, ctypes.POINTER(_HandleInfo))
_file_information.restype = wintypes.BOOL


def _handle_details(handle: int) -> tuple[Path, _HandleInfo]:
    size = 260
    while True:
        buffer = ctypes.create_unicode_buffer(size)
        length = _final_path(handle, buffer, size, 0)
        if not length:
            raise ctypes.WinError(ctypes.get_last_error())
        if length < size:
            break
        size = length + 1
    name = buffer.value.removeprefix("\\\\?\\")
    path = Path(name)
    if not path.is_absolute() or not _DRIVE_ONLY_RE.fullmatch(path.drive):
        raise ToolError("The opened handle is not on a local drive.")
    info = _HandleInfo()
    if not _file_information(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    return path, info


def _detect_newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _apply_hunks_to_text(original: str, hunks: list[EditHunk]) -> tuple[str, int]:
    if not hunks:
        raise ToolError("Provide at least one edit hunk.")

    newline = _detect_newline(original)
    norm_text = original.replace("\r\n", "\n")
    applied = 0

    for idx, hunk in enumerate(hunks, start=1):
        target = hunk.get("target")
        replacement = hunk.get("replacement")
        if not isinstance(target, str) or not target:
            raise ToolError(f"Hunk #{idx}: target must be a non-empty string.")
        if not isinstance(replacement, str):
            raise ToolError(f"Hunk #{idx}: replacement must be a string.")

        replace_all = bool(hunk.get("replace_all", False))
        start_line = hunk.get("start_line")
        end_line = hunk.get("end_line")
        norm_target = target.replace("\r\n", "\n")
        norm_replacement = replacement.replace("\r\n", "\n")

        if start_line is not None or end_line is not None:
            lines = norm_text.splitlines(keepends=True)
            total = len(lines)
            s_idx = (start_line - 1) if start_line is not None else 0
            e_idx = end_line if end_line is not None else total
            if s_idx < 0 or e_idx < s_idx or s_idx > total:
                raise ToolError(f"Hunk #{idx}: invalid line range ({start_line}..{end_line}) for {total} lines.")
            prefix = "".join(lines[:s_idx])
            segment = "".join(lines[s_idx:e_idx])
            suffix = "".join(lines[e_idx:])
            count = segment.count(norm_target)
            if count == 0:
                raise ToolError(f"Hunk #{idx}: target not found within lines {s_idx + 1}..{min(e_idx, total)}.")
            if count > 1 and not replace_all:
                raise ToolError(
                    f"Hunk #{idx}: target matched {count} times within lines {s_idx + 1}..{min(e_idx, total)}. "
                    "Narrow start_line/end_line, include more context, or set replace_all=True."
                )
            segment = segment.replace(norm_target, norm_replacement) if replace_all else segment.replace(norm_target, norm_replacement, 1)
            norm_text = prefix + segment + suffix
            applied += count if replace_all else 1
        else:
            count = norm_text.count(norm_target)
            if count == 0:
                raise ToolError(f"Hunk #{idx}: target text not found in file.")
            if count > 1 and not replace_all:
                raise ToolError(
                    f"Hunk #{idx}: target matched {count} times. "
                    "Provide more surrounding context, specify start_line/end_line, or set replace_all=True."
                )
            norm_text = norm_text.replace(norm_target, norm_replacement) if replace_all else norm_text.replace(norm_target, norm_replacement, 1)
            applied += count if replace_all else 1

    updated = norm_text.replace("\n", "\r\n") if newline == "\r\n" else norm_text
    return updated, applied


def _unified_diff(display_path: str, before: str, after: str) -> str:
    diff_lines = list(
        difflib.unified_diff(
            before.replace("\r\n", "\n").splitlines(),
            after.replace("\r\n", "\n").splitlines(),
            fromfile=f"a/{display_path}",
            tofile=f"b/{display_path}",
            lineterm="",
            n=2,
        )
    )
    text = "\n".join(diff_lines)
    if len(text) > MAX_DIFF_CHARS:
        return text[:MAX_DIFF_CHARS] + "\n... [diff truncated]"
    return text


class ScopedFiles:
    def __init__(
        self,
        root: Path,
        *,
        all_drives: bool = False,
        roots: list[Path] | None = None,
        excluded_paths: list[Path] | None = None,
    ):
        self.root = root.absolute()
        self.all_drives = all_drives
        self.roots = [r.absolute() for r in roots] if roots is not None else [self.root]
        validate_scope_roots(self.root, self.roots, all_drives, excluded_paths or ())
        self._canonical_roots = tuple(_canonical_path(root) for root in self.roots)
        self.multi_root = self.all_drives or self.roots != [self.root]
        protected = _builtin_protected_paths().union(excluded_paths or ())
        self._excluded_norms = sorted({prefix for path in protected for prefix in _scope_prefixes(path)})
        self._base_default_root = self.root
        self._base_all_drives = bool(self.all_drives)
        self._base_roots = tuple(self.roots)
        self._base_canonical_roots = self._canonical_roots
        self._base_excluded_paths = tuple(Path(path).absolute() for path in (excluded_paths or ()))
        self._base_excluded_norms = tuple(self._excluded_norms)
        self._active_workspace: Path | None = None
        self.lock = threading.RLock()
        self._hook_lock = threading.RLock()
        self._hook_local = threading.local()
        self._mutation_hook: Callable[[dict], dict | None] | None = None
        self._ripgrep_lock = threading.Lock()
        self._ripgrep_checked = False
        self._ripgrep_path: str | None = None
        if _io_path(self.root).is_dir():
            self.checked_directory(self.root)

    def get_active_workspace(self) -> str | None:
        with self.lock:
            return str(self._active_workspace) if self._active_workspace is not None else None

    def set_active_workspace(self, path: str | None) -> dict:
        """Narrow the live scope to one baseline-authorized directory, or restore it."""
        if path is not None and not isinstance(path, str):
            raise ToolError("active_workspace must be a directory path string or null.")
        if path is None or not path.strip():
            with self.lock:
                self._active_workspace = None
                return self.effective_scope()
        base, parts = self._select_base_and_parts(path.strip(), allow_root=True, baseline_only=True)
        target = self._resolve_parts(base, parts, missing_ok=False, enforce_workspace=False)
        self.checked_directory(target)
        self._check_not_excluded(target)
        if any(part.casefold() in {".private", "geminilocalmcp"} for part in target.parts):
            raise ToolError("The active workspace cannot be a protected runtime or private directory.")
        with self.lock:
            self._active_workspace = target
            return self.effective_scope()

    def directory_path(self, path: str = "") -> Path:
        target = self.resolve(path, allow_root=True)
        self.checked_directory(target)
        return target

    def _workspace_snapshot(self) -> Path | None:
        with self.lock:
            return self._active_workspace

    def _check_workspace(self, path: Path, active: Path | None) -> None:
        current = self._workspace_snapshot()
        for workspace in (active, current):
            if workspace is not None and not path.is_relative_to(workspace):
                raise ToolError(f"Path is outside the locked workspace sandbox: {workspace}")

    def _is_excluded(self, path: Path) -> bool:
        return _protected_path(path, self._base_excluded_norms)

    def effective_scope(self) -> dict:
        with self.lock:
            active = self._active_workspace
            base_roots = [str(root) for root in (
                list_mounted_drives() if self._base_all_drives else self._base_roots
            )]
            return {
                "default_root": str(active or self._base_default_root),
                "all_drives": False if active is not None else self._base_all_drives,
                "roots": [str(active)] if active is not None else base_roots,
                "available_roots": [str(active)] if active is not None else [str(root) for root in self._active_roots()],
                "active_workspace": str(active) if active is not None else None,
                "narrowed": active is not None,
                "base_default_root": str(self._base_default_root),
                "base_roots": [str(root) for root in self._base_roots],
                "base_all_drives": self._base_all_drives,
                "protected_paths": list(self._base_excluded_norms),
                "protected_patterns": [*(f"*:\\{name}" for name in _DRIVE_PROTECTIONS),
                                       *(f"**/{name}" for name in sorted(_CREDENTIAL_DIRS)),
                                       *(f"**/{name}" for name in _PROTECTED_SUFFIXES)],
            }

    def _contains_excluded(self, path: Path) -> bool:
        if not self._excluded_norms:
            return False
        return any(ex == norm or ex.startswith(norm + "\\") for norm in _scope_prefixes(path) for ex in self._excluded_norms)

    def _check_not_excluded(self, path: Path) -> None:
        if self._is_excluded(path):
            raise ToolError("Access to this protected system or credential path is blocked.")

    def _check_does_not_contain_excluded(self, path: Path) -> None:
        if self._contains_excluded(path):
            raise ToolError("Operation blocked because this directory contains protected system or credential paths.")

    @staticmethod
    def checked_info(path: Path):
        info = _io_path(path).lstat()
        if info.st_file_attributes & REPARSE:
            raise ToolError("Junctions, symlinks, and other reparse points cannot be followed.")
        if stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
            return info
        raise ToolError("Select a normal directory or a regular single-link file.")

    def checked_directory(self, path: Path):
        self._check_not_excluded(path)
        if not stat.S_ISDIR(self.checked_info(path).st_mode):
            raise ToolError("Select a directory.")

    @staticmethod
    def _validate_component(part: str) -> None:
        if (
            part == ".."
            or part.endswith((" ", "."))
            or any(char in '<>:"|?*' or ord(char) < 32 for char in part)
            or PureWindowsPath(part).is_reserved()
        ):
            raise ToolError("The path contains an unsupported Windows component.")

    def _select_base_and_parts(
        self, path: str, *, allow_root: bool, baseline_only: bool = False,
    ) -> tuple[Path, tuple[str, ...]]:
        if not isinstance(path, str):
            raise ToolError("Use a string path.")
        if path.startswith(("\\\\", "//")):
            raise ToolError("UNC and device paths are not supported. Use a local drive path such as C:\\.")
        normalized = f"{path[0].upper()}:\\" if _DRIVE_ONLY_RE.match(path) else path
        if len(normalized) >= 2 and normalized[1] == ":" and (len(normalized) == 2 or normalized[2] not in ("\\", "/")):
            raise ToolError("Use an absolute drive path with a backslash, such as C:\\folder.")

        requested = Path(normalized)
        active = None if baseline_only else self._workspace_snapshot()
        if not requested.anchor:
            if not requested.parts and not allow_root:
                raise ToolError("Select a file or subdirectory, rather than the drive or root.")
            relative_base = active or self._base_default_root
            if not _io_path(relative_base).is_dir():
                raise ToolError(f"Default root {relative_base} is unavailable. Provide an explicit mounted drive path within scope.")
            requested = relative_base / requested
        if not requested.is_absolute() or not _DRIVE_ONLY_RE.fullmatch(requested.drive):
            raise ToolError("Use an absolute path with an explicit drive letter.")
        if self._base_all_drives:
            base = Path(requested.anchor)
            if not os.path.isdir(base):
                raise self._offline_drive_error(base, requested.relative_to(base).parts)
        else:
            base = next((root for root in self._base_roots if requested.is_relative_to(root)), None)
            if base is None:
                raise ToolError("Use a path within an authorized drive or directory.")
            if not _io_path(base).is_dir():
                raise ToolError(f"Authorized root {base} is unavailable. Provide an explicit mounted drive path within scope.")
        parts = requested.relative_to(base).parts
        if not parts and not allow_root:
            raise ToolError("Select a file or subdirectory, rather than the drive or root.")
        for part in parts:
            self._validate_component(part)
        return base, parts

    def _offline_drive_error(self, drive: Path, parts: tuple[str, ...]) -> ToolError:
        for part in parts:
            self._validate_component(part)
        mounted = list_mounted_drives()
        names = ", ".join(map(str, mounted)) or "none"
        hints = [f"Drive {drive} is not mounted or accessible. Currently mounted drives: {names}."]
        if parts:
            for candidate in mounted:
                if candidate == drive:
                    continue
                try:
                    match = self._resolve_parts(candidate, parts, missing_ok=False)
                except (ToolError, OSError):
                    continue
                hints.append(f"Matching path found on mounted drive: {match}")
        return ToolError("\n".join(hints))

    def resolve(self, path: str, *, missing_ok: bool = False, allow_root: bool = False, missing_parents_ok: bool = False) -> Path:
        base, parts = self._select_base_and_parts(path, allow_root=allow_root)
        return self._resolve_parts(base, parts, missing_ok=missing_ok, missing_parents_ok=missing_parents_ok)

    def _resolve_parts(
        self, base: Path, parts: tuple[str, ...], *, missing_ok: bool, missing_parents_ok: bool = False,
        enforce_workspace: bool = True,
    ) -> Path:
        active = self._workspace_snapshot()
        self.checked_directory(base)
        target = base
        for index, part in enumerate(parts):
            target /= part
            self._check_not_excluded(target)
            if enforce_workspace:
                self._check_workspace(target, active)
            last = index == len(parts) - 1
            try:
                info = self.checked_info(target)
            except FileNotFoundError:
                if missing_ok and (last or missing_parents_ok):
                    target = target.joinpath(*parts[index + 1:])
                    self._check_not_excluded(target)
                    if enforce_workspace:
                        self._check_workspace(target, active)
                    return target
                raise ToolError("The path or its parent directory does not exist.") from None
            if not last and not stat.S_ISDIR(info.st_mode):
                raise ToolError("The parent must be a directory.")
        if enforce_workspace:
            self._check_workspace(target, active)
        return target

    def resolve_with_parents(
        self, path: str, *, create_parents: bool = False, created_dirs: list[Path] | None = None,
    ) -> Path:
        if not create_parents:
            return self.resolve(path, missing_ok=True)
        base, parts = self._select_base_and_parts(path, allow_root=False)
        active = self._workspace_snapshot()
        self.checked_directory(base)
        target = base
        for index, part in enumerate(parts):
            target /= part
            self._check_not_excluded(target)
            self._check_workspace(target, active)
            last = index == len(parts) - 1
            try:
                info = self.checked_info(target)
            except FileNotFoundError:
                if last:
                    return target
                with self.write_parent(target):
                    _io_path(target).mkdir()
                if created_dirs is not None:
                    created_dirs.append(target)
                info = self.checked_info(target)
            if not last and not stat.S_ISDIR(info.st_mode):
                raise ToolError("The parent must be a directory.")
        self._check_workspace(target, active)
        return target

    def file_path(self, path: str) -> Path:
        target = self.resolve(path)
        if not _io_path(target).is_file():
            raise ToolError("Select a regular file.")
        return target

    def _verify_handle(self, handle: int, expected: Path, *, directory: bool) -> tuple[int, int, int]:
        final, info = _handle_details(handle)
        if not self._base_all_drives and not any(final.is_relative_to(root) for root in self._base_canonical_roots):
            raise ToolError("The opened handle is outside the authorized roots.")
        self._check_not_excluded(final)
        self._check_workspace(final, None)
        if final != _canonical_path(expected, strict=True) or info.attributes & REPARSE:
            raise ToolError("The opened path changed or is a reparse point.")
        if bool(info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory or (not directory and info.links != 1):
            raise ToolError("Select a normal directory or a regular single-link file.")
        return info.volume, info.index_high, info.index_low

    @contextmanager
    def open_checked(self, path: Path, mode: str = "rb"):
        if mode not in ("rb", "r+b"):
            raise ValueError("open_checked requires an existing binary file.")
        with _io_path(path).open(mode) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ToolError("Select a regular file.")
            self._verify_handle(msvcrt.get_osfhandle(stream.fileno()), path, directory=False)
            self.resolve(str(path))
            yield stream

    def read_bounded(self, path: Path, limit: int, error: str) -> bytes:
        with self.open_checked(path) as stream:
            if os.fstat(stream.fileno()).st_size > limit:
                raise ToolError(error)
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ToolError(error)
            return data

    def _read_bounded_state(self, path: Path, limit: int, error: str) -> tuple[bytes, tuple]:
        with self.open_checked(path) as stream:
            before = os.fstat(stream.fileno())
            if before.st_size > limit:
                raise ToolError(error)
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            if len(data) > limit or identity != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                raise ToolError(error)
            return data, (True, hashlib.sha256(data).hexdigest(), after.st_size, after.st_mtime_ns, after.st_dev, after.st_ino)

    def _file_state(self, path: Path, *, digest: bool = False) -> tuple:
        try:
            info = self.checked_info(path)
        except FileNotFoundError:
            return (False, None, None, None, None, None)
        if not stat.S_ISREG(info.st_mode):
            raise ToolError("Select a regular file rather than a directory.")
        with self.open_checked(path) as stream:
            before = os.fstat(stream.fileno())
            sha256 = hashlib.file_digest(stream, "sha256").hexdigest() if digest else None
            after = os.fstat(stream.fileno())
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
            ):
                raise ToolError("The file changed while it was being verified.")
            return (True, sha256, after.st_size, after.st_mtime_ns, after.st_dev, after.st_ino)

    def _verify_file_state(self, path: Path, expected: tuple) -> None:
        if self._file_state(path, digest=expected[1] is not None) != expected:
            raise ToolError("The file changed after it was verified; read it again before overwriting.")

    def _copy_checked(self, path: Path, output, size: int, expected_sha: str | None = None) -> None:
        digest = hashlib.sha256() if expected_sha is not None else None
        remaining = size
        with self.open_checked(path) as source:
            while remaining:
                chunk = source.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ToolError("The source file changed during the copy.")
                output.write(chunk)
                if digest is not None:
                    digest.update(chunk)
                remaining -= len(chunk)
            if source.read(1) or digest is not None and digest.hexdigest() != expected_sha:
                raise ToolError("The source file changed during the copy.")

    @contextmanager
    def write_parent(self, destination: Path):
        """Pin the directory against rename/deletion and verify its name and identity before publishing."""
        parent = self.resolve(str(destination.parent), allow_root=True)
        self._check_not_excluded(destination)

        @contextmanager
        def open_directory(path: Path):
            handle = win32file.CreateFile(
                # Metadata-only handles do not participate in Windows delete sharing.
                "\\\\?\\" + str(path), FILE_READ_ATTRIBUTES | FILE_TRAVERSE,
                win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE, None, win32con.OPEN_EXISTING,
                win32con.FILE_FLAG_BACKUP_SEMANTICS | win32file.FILE_FLAG_OPEN_REPARSE_POINT, None,
            )
            try:
                yield int(handle)
            finally:
                handle.Close()

        with ExitStack() as pins:
            for ancestor in reversed(parent.parents):
                handle = pins.enter_context(open_directory(ancestor))
                final, info = _handle_details(handle)
                if info.attributes & REPARSE or final != _canonical_path(ancestor, strict=True):
                    raise ToolError("The destination parent path changed or contains a reparse point.")
            pinned = pins.enter_context(open_directory(parent))
            identity = self._verify_handle(int(pinned), parent, directory=True)

            def recheck():
                with open_directory(parent) as current:
                    if self._verify_handle(int(current), parent, directory=True) != identity:
                        raise ToolError("The destination parent changed while the write was prepared.")
                self.resolve(str(destination), missing_ok=True)

            recheck()
            yield recheck

    def display_path(self, path: Path) -> str:
        if self.multi_root:
            return str(path)
        rel = str(path.relative_to(self.root))
        return "" if rel == "." else rel

    def set_mutation_hook(self, hook: Callable[[dict], dict | None] | None) -> None:
        if hook is not None and not callable(hook):
            raise TypeError("The mutation hook must be callable or None.")
        with self._hook_lock:
            self._mutation_hook = hook

    def _mutation_hook_enabled(self) -> bool:
        if getattr(self._hook_local, "depth", 0):
            return False
        with self._hook_lock:
            return self._mutation_hook is not None

    @contextmanager
    def suppress_mutation_hook(self):
        depth = getattr(self._hook_local, "depth", 0)
        self._hook_local.depth = depth + 1
        try:
            yield
        finally:
            self._hook_local.depth = depth

    def _read_mutation_bytes(self, path: Path) -> tuple[bytes | None, bool]:
        with self.open_checked(path) as stream:
            if os.fstat(stream.fileno()).st_size > MUTATION_BYTES_LIMIT:
                return None, True
            data = stream.read(MUTATION_BYTES_LIMIT + 1)
            if len(data) > MUTATION_BYTES_LIMIT:
                return None, True
            return data, False

    def _mutation_change(self, path: Path, before: bytes | None, before_oversize: bool, status: str,
                         *, written: bytes | None = None) -> dict:
        if status == "deleted":
            after = None
            oversize = before_oversize
        elif written is not None:
            after = written if len(written) <= MUTATION_BYTES_LIMIT else None
            oversize = before_oversize or after is None
        else:
            try:
                after, after_oversize = self._read_mutation_bytes(path)
            except (OSError, ToolError) as exc:
                return {"error": f"Could not capture the saved file: {exc}"}
            oversize = before_oversize or after_oversize
        change = {
            "path": self.display_path(path),
            "abs_path": str(path),
            "status": status,
            "before_bytes": before,
            "after_bytes": after,
        }
        if oversize:
            change["oversize"] = True
        return change

    def _tree_checkpoint_changes(self, root: Path, status: str) -> list[dict]:
        changes = []
        total_bytes = 0
        count = 0
        for path in self._tree_file_paths(root):
            count += 1
            oversize = count > TREE_CHECKPOINT_MAX_FILES or total_bytes >= TREE_CHECKPOINT_MAX_BYTES
            data = None
            if not oversize:
                info = self.checked_info(path)
                remaining = TREE_CHECKPOINT_MAX_BYTES - total_bytes
                if info.st_size > remaining:
                    oversize = True
                    total_bytes = TREE_CHECKPOINT_MAX_BYTES
                else:
                    data, oversize = self._read_mutation_bytes(path)
                    if oversize or data is None or len(data) > remaining:
                        oversize = True
                        total_bytes = TREE_CHECKPOINT_MAX_BYTES
                    else:
                        total_bytes += len(data)
            change = {
                "path": self.display_path(path),
                "abs_path": str(path),
                "status": status,
                "before_bytes": data if status == "deleted" else None,
                "after_bytes": data if status == "created" else None,
            }
            if oversize:
                change["oversize"] = True
            changes.append(change)
        return changes

    def _notify_mutation(self, op: str, changes: list[dict], *, directory_change: bool = False) -> dict:
        summary = {"checkpoint_id": None, "recoverable": "none"}
        with self._hook_lock:
            hook = self._mutation_hook
        if hook is None or getattr(self._hook_local, "depth", 0):
            return {**summary, "reason": "Checkpoint recording is disabled."}
        if not changes:
            return {**summary, "reason": "No file content changed."}
        try:
            for change in changes:
                if "error" in change:
                    raise ToolError(change["error"])
            result = hook({"op": op, "changes": changes, "directory_change": directory_change})
            if not isinstance(result, dict) or not result.get("checkpoint_id"):
                raise ToolError("The mutation hook returned no committed checkpoint.")
            return {**summary, **{key: result[key] for key in (*summary, "reason", "error") if key in result}}
        except Exception as exc:
            return {**summary, "error": str(exc) or type(exc).__name__}

    def _tree_file_paths(self, root: Path):
        try:
            info = self.checked_info(root)
        except (OSError, ToolError):
            return
        if stat.S_ISREG(info.st_mode):
            yield root
            return
        if not stat.S_ISDIR(info.st_mode):
            return
        for directory, folders, files in os.walk(root, followlinks=False):
            parent = Path(directory)
            kept = []
            for folder in folders:
                candidate = parent / folder
                if self._is_excluded(candidate):
                    continue
                try:
                    if candidate.lstat().st_file_attributes & REPARSE:
                        continue
                    kept.append(folder)
                except OSError:
                    continue
            folders[:] = kept
            for filename in files:
                candidate = parent / filename
                if self._is_excluded(candidate):
                    continue
                try:
                    if stat.S_ISREG(self.checked_info(candidate).st_mode):
                        yield candidate
                except (OSError, ToolError):
                    continue

    @staticmethod
    def metadata(path: Path, info) -> dict:
        if info.st_file_attributes & REPARSE or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
            kind = "link"
        elif stat.S_ISDIR(info.st_mode):
            kind = "directory"
        else:
            kind = "file"
        return {
            "name": path.name,
            "kind": kind,
            "size": info.st_size if kind == "file" else None,
            "modified_utc": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
        }

    def _active_roots(self) -> list[Path]:
        roots = list_mounted_drives() if self._base_all_drives else [r for r in self._base_roots if _io_path(r).is_dir()]
        return [root for root in roots if not self._is_excluded(root)]

    def list_directory(self, path: str = "", offset: int = 0, limit: int = 100) -> dict:
        """List files and directories at a path. Omit path in multi-drive mode to list the accessible roots."""
        if offset < 0 or not 1 <= limit <= 200:
            raise ToolError("Use a nonnegative offset and a limit from 1 to 200.")

        if path == "" and self.multi_root and self._workspace_snapshot() is None:
            drives = self._active_roots()
            entries = [{"name": str(d), "kind": "drive", "size": None, "modified_utc": None} for d in drives]
            page = entries[offset : offset + limit]
            end = offset + len(page)
            return {
                "path": "",
                "entries": page,
                "next_offset": end if end < len(entries) else None,
            }

        directory = self.resolve(path, allow_root=True)
        self.checked_directory(directory)
        with os.scandir(directory) as entries:
            ordered = sorted(entries, key=lambda entry: (entry.name.casefold(), entry.name))
        page = []
        for entry in ordered[offset : offset + limit]:
            entry_path = Path(entry.path)
            if self._is_excluded(entry_path):
                page.append({"name": entry.name, "kind": "protected", "size": None, "modified_utc": None})
                continue
            try:
                # Windows DirEntry.stat reports a zero link count even for ordinary files.
                page.append(self.metadata(entry_path, entry_path.lstat()))
            except (FileNotFoundError, PermissionError):
                page.append({"name": entry.name, "kind": "unavailable"})
        end = offset + len(page)
        return {
            "path": self.display_path(directory),
            "entries": page,
            "next_offset": end if end < len(ordered) else None,
        }

    def directory_tree(
        self,
        path: str = "",
        max_depth: int = 3,
        max_entries: int = 200,
        include_ignored: bool = False,
    ) -> dict:
        """Show a compact indented directory tree in one call. Omit path in multi-drive mode to overview all mounted drives. Skips protected and noisy folders unless include_ignored=True."""
        if not 1 <= max_depth <= 8 or not 1 <= max_entries <= 500:
            raise ToolError("Use max_depth from 1 to 8 and max_entries from 1 to 500.")

        lines: list[str] = []
        shown = 0
        truncated = False

        def walk(current: Path, depth: int, depth_limit: int) -> None:
            nonlocal shown, truncated
            if depth > depth_limit or truncated:
                return
            try:
                with os.scandir(current) as entries:
                    items = list(entries)
            except (FileNotFoundError, PermissionError):
                return

            parsed = []
            for entry in items:
                child_path = Path(entry.path)
                if self._is_excluded(child_path):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except (FileNotFoundError, PermissionError):
                    continue
                if info.st_file_attributes & REPARSE:
                    continue
                is_dir = stat.S_ISDIR(info.st_mode)
                if is_dir and not include_ignored and entry.name.casefold() in DEFAULT_IGNORED_DIRS:
                    continue
                parsed.append((0 if is_dir else 1, entry.name.casefold(), entry.name, is_dir, child_path))

            parsed.sort(key=lambda item: (item[0], item[1], item[2]))
            indent = "  " * depth
            for _, _, name, is_dir, child_path in parsed:
                if shown >= max_entries:
                    truncated = True
                    return
                lines.append(f"{indent}{name}/" if is_dir else f"{indent}{name}")
                shown += 1
                if is_dir and depth < depth_limit:
                    walk(child_path, depth + 1, depth_limit)

        if path == "" and self.multi_root and self._workspace_snapshot() is None:
            lines.append("Drives")
            root_depth_limit = min(max_depth, 2)
            for drv in self._active_roots():
                if shown >= max_entries:
                    truncated = True
                    break
                lines.append(f"  {drv}")
                shown += 1
                if root_depth_limit >= 2:
                    walk(drv, 2, root_depth_limit)
            return {
                "path": "",
                "tree": "\n".join(lines),
                "entries_shown": shown,
                "truncated": truncated,
            }

        base = self.resolve(path, allow_root=True)
        self.checked_directory(base)
        lines.append(self.display_path(base) or str(base))
        walk(base, 1, max_depth)
        return {
            "path": self.display_path(base),
            "tree": "\n".join(lines),
            "entries_shown": shown,
            "truncated": truncated,
        }

    def file_info(self, path: str) -> dict:
        """Get the type, size, and modification timestamp of a file or directory."""
        target = self.resolve(path, allow_root=True)
        return {"path": self.display_path(target), **self.metadata(target, self.checked_info(target))}

    @staticmethod
    def _raise_walk_error(error):
        raise error

    def search_names(
        self,
        path: str = "",
        pattern: str = "*",
        limit: int = 100,
        include_ignored: bool = False,
    ) -> dict:
        """Find files and directories by case-insensitive filename glob such as *.py beneath path. Omit path to use the configured default root."""
        if not pattern or not 1 <= limit <= 200 or len(pattern) > 255:
            raise ToolError("Provide a filename pattern and a limit from 1 to 200.")
        base = self.resolve(path, allow_root=True)
        self.checked_directory(base)
        found = []
        inaccessible = []
        for directory, folders, files in os.walk(base, followlinks=False, onerror=inaccessible.append):
            parent = Path(directory)
            kept_folders = []
            for folder in folders:
                candidate = parent / folder
                if self._is_excluded(candidate):
                    continue
                if not include_ignored and folder.casefold() in DEFAULT_IGNORED_DIRS:
                    continue
                try:
                    info = candidate.lstat()
                except (FileNotFoundError, PermissionError) as error:
                    inaccessible.append(error)
                    continue
                if info.st_file_attributes & REPARSE:
                    continue
                kept_folders.append(folder)
                if fnmatchcase(folder.casefold(), pattern.casefold()):
                    found.append(self.display_path(candidate))
                    if len(found) == limit:
                        return {"matches": found, "limit_reached": True, "unavailable": len(inaccessible)}
            folders[:] = kept_folders

            for name in files:
                candidate = parent / name
                if self._is_excluded(candidate):
                    continue
                try:
                    info = candidate.lstat()
                except (FileNotFoundError, PermissionError) as error:
                    inaccessible.append(error)
                    continue
                if info.st_file_attributes & REPARSE:
                    continue
                if fnmatchcase(name.casefold(), pattern.casefold()):
                    found.append(self.display_path(candidate))
                    if len(found) == limit:
                        return {"matches": found, "limit_reached": True, "unavailable": len(inaccessible)}
        return {"matches": found, "limit_reached": False, "unavailable": len(inaccessible)}

    def search_text(
        self,
        query: str,
        path: str = "",
        regex: bool = False,
        case_sensitive: bool = False,
        file_glob: str | None = None,
        context_lines: int = 1,
        max_matches: int = 60,
        include_ignored: bool = False,
    ) -> dict:
        """Search scoped UTF-8 files. Ripgrep accelerates directory enumeration when available."""
        if not query or len(query) > 500:
            raise ToolError("Provide a non-empty search query (max 500 chars).")
        if not 0 <= context_lines <= 5 or not 1 <= max_matches <= 200:
            raise ToolError("Use context_lines from 0 to 5 and max_matches from 1 to 200.")

        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            compiled = re.compile(query if regex else re.escape(query), flags)
        except re.error as err:
            raise ToolError(f"Invalid regular expression: {err}") from None

        base = self.resolve(path, allow_root=True)
        base_info = self.checked_info(base)
        matches = []
        files_searched = 0
        budget = _SearchBudget()

        def scan_file(file_target: Path) -> None:
            nonlocal files_searched
            if budget.expired():
                return
            budget.files += 1
            if self._is_excluded(file_target):
                return
            try:
                info = self.checked_info(file_target)
            except (FileNotFoundError, PermissionError, ToolError):
                return
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SEARCH_FILE_BYTES:
                return
            if file_glob and not fnmatchcase(file_target.name.casefold(), file_glob.casefold()):
                return
            if not budget.charge(info.st_size):
                return
            try:
                raw = self.read_bounded(file_target, info.st_size, "File changed during the search.")
            except (OSError, ToolError):
                return
            if b"\x00" in raw[:8192]:
                return
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                return

            files_searched += 1
            lines = text.splitlines()
            shown_path = self.display_path(file_target)
            for idx, line in enumerate(lines):
                if budget.expired():
                    return
                if compiled.search(line):
                    item = {"file": shown_path, "line": idx + 1, "text": line[:400]}
                    if context_lines > 0:
                        lo = max(0, idx - context_lines)
                        hi = min(len(lines), idx + context_lines + 1)
                        item["context"] = [f"{ln + 1}: {lines[ln][:300]}" for ln in range(lo, hi)]
                    matches.append(item)
                    if len(matches) >= max_matches:
                        budget.reason = "max_matches"
                        return

        def visit(candidate: Path):
            scan_file(candidate)
            if budget.reason is None and budget.files >= SEARCH_MAX_FILES:
                budget.reason = "max_files"
            if budget.reason is None and not budget.remaining:
                budget.reason = "max_bytes"

        used_rg = False
        if stat.S_ISREG(base_info.st_mode):
            visit(base)
        else:
            used_rg = self._ripgrep_files(base, file_glob, include_ignored, visit, budget)
        if stat.S_ISDIR(base_info.st_mode) and not used_rg:
            for directory, folders, files in os.walk(base, followlinks=False):
                if budget.expired():
                    break
                parent = Path(directory)
                pruned = []
                for folder in sorted(folders, key=str.casefold):
                    candidate = parent / folder
                    if self._is_excluded(candidate):
                        continue
                    if not include_ignored and folder.casefold() in DEFAULT_IGNORED_DIRS:
                        continue
                    try:
                        if candidate.lstat().st_file_attributes & REPARSE:
                            continue
                        pruned.append(folder)
                    except OSError:
                        continue
                folders[:] = pruned
                for filename in sorted(files, key=str.casefold):
                    visit(parent / filename)
                    if budget.expired():
                        break

        return {
            "path": self.display_path(base),
            "matches": matches,
            "files_searched": files_searched,
            "limit_reached": budget.reason == "max_matches",
            "truncated": budget.reason is not None,
            "budget_reason": budget.reason,
            "engine": "ripgrep" if used_rg else "python",
        }

    def _find_ripgrep(self) -> str | None:
        with self._ripgrep_lock:
            if self._ripgrep_checked:
                return self._ripgrep_path
            self._ripgrep_checked = True
            found = shutil.which("rg")
            if not found and os.name == "nt":
                local = os.environ.get("LOCALAPPDATA")
                if local:
                    packages = Path(local) / "Microsoft" / "WinGet" / "Packages"
                    try:
                        candidates = sorted(packages.glob("*ripgrep*/**/rg.exe"), key=str)
                    except OSError:
                        candidates = []
                    for candidate in candidates:
                        if candidate.is_file():
                            found = str(candidate)
                            break
            self._ripgrep_path = found
            return found

    def _ripgrep_files(self, base: Path, file_glob: str | None, include_ignored: bool,
                       visit: Callable[[Path], None], budget: _SearchBudget) -> bool:
        executable = self._find_ripgrep()
        if executable is None:
            return False
        # An external content search could read a hard link or a file swapped after
        # enumeration. Let rg enumerate names and scan bytes through our checked handle.
        args = [executable, "--files", "--null", "--no-config", "--no-follow", "--hidden", "--no-ignore"]
        if file_glob:
            args.extend(["--iglob", file_glob])
        ignored = set(_CREDENTIAL_DIRS)
        if not include_ignored:
            ignored.update(DEFAULT_IGNORED_DIRS)
        for name in sorted(ignored):
            args.extend(["--iglob", f"!{name}/"])
        for path in self._excluded_norms:
            protected = Path(path)
            if protected.is_relative_to(base):
                args.extend(["--iglob", "!" + protected.relative_to(base).as_posix() + "/**"])
        args.extend(["--", str(base)])
        try:
            process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError:
            return False

        def stop():
            with suppress(OSError):
                process.kill()

        # Windows pipe reads can block even before the first filename arrives.
        def expire():
            if budget.reason is None:
                budget.reason = "timeout"
            stop()

        timer = threading.Timer(max(0, budget.deadline - time.monotonic()), expire)
        timer.daemon = True
        timer.start()
        try:
            with process.stdout as stream:
                pending = b""
                while not budget.expired():
                    chunk = stream.read1(8192)
                    if not chunk or not budget.charge(len(chunk)):
                        break
                    *names, pending = (pending + chunk).split(b"\0")
                    if len(pending) > 128 * 1024:
                        raise ToolError("Ripgrep returned an invalid filename.")
                    for name in names:
                        candidate = Path(name.decode("utf-8", errors="surrogateescape"))
                        if candidate.is_relative_to(base):
                            visit(candidate)
                        if budget.expired():
                            break
            if not budget.expired() and process.wait() not in (0, 1) and not budget.expired():
                raise ToolError("Ripgrep failed while enumerating the search directory.")
        finally:
            timer.cancel()
            stop()
            process.wait()
            timer.join()
        return True


    def file_outline(self, path: str, max_symbols: int = 120) -> dict:
        """Extract functions, classes, headings, or top-level keys with 1-based line numbers so you can read targeted ranges quickly."""
        if not 1 <= max_symbols <= 400:
            raise ToolError("Use max_symbols between 1 and 400.")
        target = self.file_path(path)
        size = _io_path(target).stat().st_size
        if size > MAX_OUTLINE_BYTES:
            raise ToolError("file_outline supports text files up to 1 MiB.")
        try:
            text = self.read_bounded(target, MAX_OUTLINE_BYTES, "file_outline supports text files up to 1 MiB.").decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError("file_outline requires a UTF-8 text file.") from None

        lines = text.splitlines()
        suffix = target.suffix.lower()
        symbols: list[dict] = []

        if suffix == ".py":
            try:
                tree = ast.parse(text)

                def visit(node, prefix: str = "") -> None:
                    for child in ast.iter_child_nodes(node):
                        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                            kind = "class" if isinstance(child, ast.ClassDef) else ("async_def" if isinstance(child, ast.AsyncFunctionDef) else "def")
                            full_name = f"{prefix}{child.name}"
                            symbols.append({
                                "kind": kind,
                                "name": full_name,
                                "line": child.lineno,
                                "end_line": getattr(child, "end_lineno", None),
                            })
                            visit(child, f"{full_name}.")

                visit(tree)
            except SyntaxError:
                for idx, line in enumerate(lines, start=1):
                    m = _PY_FALLBACK_RE.match(line)
                    if m:
                        symbols.append({"kind": m.group(2), "name": m.group(3), "line": idx, "end_line": None})
        elif suffix in {".md", ".markdown"}:
            for idx, line in enumerate(lines, start=1):
                m = _MD_HEADING_RE.match(line)
                if m:
                    symbols.append({"kind": f"h{len(m.group(1))}", "name": m.group(2), "line": idx, "end_line": None})
        elif suffix in {".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"}:
            for idx, line in enumerate(lines, start=1):
                m = _JS_TS_SYMBOL_RE.match(line)
                if m:
                    kind = m.group(1) or m.group(3) or "arrow_fn"
                    name = m.group(2) or m.group(4) or m.group(5)
                    symbols.append({"kind": kind, "name": name, "line": idx, "end_line": None})
        elif suffix in {".ps1", ".psm1"}:
            for idx, line in enumerate(lines, start=1):
                m = _PS_SYMBOL_RE.match(line)
                if m:
                    symbols.append({"kind": m.group(1).lower(), "name": m.group(2), "line": idx, "end_line": None})
        elif suffix == ".json":
            for idx, line in enumerate(lines, start=1):
                m = _JSON_KEY_RE.match(line)
                if m:
                    symbols.append({"kind": "key", "name": m.group(1), "line": idx, "end_line": None})
        else:
            for idx, line in enumerate(lines, start=1):
                stripped = line.strip()
                if stripped and not stripped.startswith(("#", "//")) and (stripped.endswith(":") or stripped.startswith("[")):
                    symbols.append({"kind": "section", "name": stripped[:100], "line": idx, "end_line": None})

        truncated = len(symbols) > max_symbols
        return {
            "path": self.display_path(target),
            "total_lines": len(lines),
            "symbols": symbols[:max_symbols],
            "truncated": truncated,
        }

    def read_text(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        with_line_numbers: bool = False,
    ) -> dict:
        """Read a UTF-8 text file (up to 256 KiB full, or any line range via 1-based start_line/end_line up to 800 lines / 128 KiB). Returns sha256 and line bounds."""
        target = self.file_path(path)
        size = _io_path(target).stat().st_size
        text_limit = _TEXT_LIMIT_OVERRIDE.get()
        if text_limit is not None and size > text_limit:
            raise ToolError("The file exceeds the allowed text size.")
        if size > MAX_SEARCH_FILE_BYTES:
            raise ToolError("For files over 2 MiB, use read_file_chunk or search_text.")
        limit = min(text_limit, MAX_SEARCH_FILE_BYTES) if text_limit is not None else MAX_SEARCH_FILE_BYTES
        raw = self.read_bounded(target, limit, "The file exceeds the allowed text size.")
        try:
            full_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError("Use read_file_chunk to read a non-UTF-8 file.") from None

        sha = hashlib.sha256(raw).hexdigest()
        lines = full_text.splitlines()
        total_lines = len(lines)

        if start_line is None and end_line is None and not with_line_numbers and len(raw) <= (text_limit or TEXT_LIMIT):
            return {
                "text": full_text,
                "sha256": sha,
                "total_lines": total_lines,
                "start_line": 1 if total_lines else 0,
                "end_line": total_lines,
                "truncated": False,
            }

        s = 1 if start_line is None else start_line
        e = total_lines if end_line is None else min(end_line, total_lines)
        if total_lines == 0:
            return {"text": "", "sha256": sha, "total_lines": 0, "start_line": 0, "end_line": 0, "truncated": False}
        if s < 1 or s > total_lines or e < s:
            raise ToolError(f"Invalid line range {s}..{e} for file with {total_lines} lines.")

        truncated = False
        if e - s + 1 > MAX_READ_LINES:
            e = s + MAX_READ_LINES - 1
            truncated = True

        out_lines = []
        char_count = 0
        actual_end = s - 1
        next_line = None
        next_char_offset = None
        line_offsets = []
        offset = 0
        for line in lines:
            line_offsets.append(offset)
            offset += len(line) + 1
        for lineno in range(s, e + 1):
            prefix = f"{lineno}: " if with_line_numbers else ""
            formatted = prefix + lines[lineno - 1]
            separator = 1 if out_lines else 0
            available = READ_SLICE_CHAR_LIMIT - char_count - separator
            if available <= 0 or len(formatted) > available:
                truncated = True
                if available > 0:
                    clipped = formatted[:available]
                    out_lines.append(clipped)
                    char_count += len(clipped) + separator
                    actual_end = lineno
                    next_char_offset = line_offsets[lineno - 1] + max(0, len(clipped) - len(prefix))
                next_line = lineno if actual_end >= lineno else actual_end + 1
                break
            out_lines.append(formatted)
            char_count += len(formatted) + separator
            actual_end = lineno

        if actual_end < total_lines and end_line is None:
            truncated = True
        if truncated and next_line is None:
            next_line = actual_end + 1
            next_char_offset = line_offsets[actual_end] if actual_end < len(line_offsets) else len(full_text)

        return {
            "text": "\n".join(out_lines),
            "sha256": sha,
            "total_lines": total_lines,
            "start_line": s,
            "end_line": actual_end,
            "truncated": truncated,
            "next_line": next_line,
            "next_char_offset": next_char_offset,
        }

    def read_files_batch(self, requests: list[ReadBatchItem]) -> dict:
        """Read up to 12 files or line ranges in one call to save round-trips. Each item accepts path, optional start_line, end_line, with_line_numbers (default True)."""
        if not requests or len(requests) > 12:
            raise ToolError("Provide between 1 and 12 file requests.")
        results = []
        remaining = BATCH_READ_CHAR_LIMIT
        budget_reached = False
        for req in requests:
            item_path = req.get("path")
            if not isinstance(item_path, str) or not item_path:
                results.append({"path": str(item_path), "error": "Missing path."})
                continue
            if remaining <= 0:
                budget_reached = True
                results.append({"path": item_path, "error": "Batch output size budget reached; read remaining files separately."})
                continue
            try:
                data = self.read_text(
                    item_path,
                    start_line=req.get("start_line"),
                    end_line=req.get("end_line"),
                    with_line_numbers=bool(req.get("with_line_numbers", True)),
                )
                text = data["text"]
                if len(text) > remaining:
                    data["text"] = text[:remaining] + "\n... [batch truncated]"
                    data["truncated"] = True
                    budget_reached = True
                    remaining = 0
                else:
                    remaining -= len(text)
                results.append({"path": item_path, **data})
            except ToolError as err:
                results.append({"path": item_path, "error": str(err)})
        return {"results": results, "budget_reached": budget_reached}

    def read_file_chunk(self, path: str, offset: int = 0, length: int = CHUNK_LIMIT) -> dict:
        """Read bytes of any regular file as Base64. Use next_offset to continue reading."""
        if offset < 0 or not 1 <= length <= CHUNK_LIMIT:
            raise ToolError("Use a nonnegative offset and a length between 1 and 49152 bytes.")
        with self.open_checked(self.file_path(path)) as file:
            file.seek(offset)
            data = file.read(length + 1)
        return {
            "offset": offset,
            "base64": base64.b64encode(data[:length]).decode("ascii"),
            "next_offset": offset + length if len(data) > length else None,
        }

    @staticmethod
    @contextmanager
    def _staged_output(destination: Path):
        with tempfile.NamedTemporaryFile(dir=_io_path(destination.parent), prefix=".mcp-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                yield stream, temporary
            finally:
                try:
                    stream.close()
                finally:
                    temporary.unlink(missing_ok=True)

    def _atomic_write_bytes(self, destination: Path, content: bytes, *, replace_existing: bool,
                            expected_state: tuple | None = None) -> None:
        with self.write_parent(destination) as recheck, self._staged_output(destination) as (stream, temporary):
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            recheck()
            if expected_state is not None:
                self._verify_file_state(destination, expected_state)
            if replace_existing:
                temporary.replace(_io_path(destination))
            else:
                temporary.rename(_io_path(destination))

    @contextmanager
    def staged_file(self, path: str, *, overwrite: bool = False, checkpoint: dict | None = None):
        """Yield a scoped destination and a binary stream, publishing the result on success."""
        def target() -> Path:
            destination = self.resolve(path, missing_ok=True)
            if _io_path(destination).is_dir():
                raise ToolError("Select a regular file rather than a directory.")
            if not overwrite and _io_path(destination).exists():
                raise ToolError("File already exists. Pass overwrite=True to replace it.")
            return destination

        try:
            with self.lock:
                destination = target()
            initial_state = self._file_state(destination)
            with self.write_parent(destination) as recheck, self._staged_output(destination) as (stream, temporary):
                yield destination, stream
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                change = None
                with self.lock:
                    if target() != destination:
                        raise ToolError("The destination changed while the file was prepared.")
                    recheck()
                    if not overwrite:
                        self._verify_file_state(destination, initial_state)
                    existed = _io_path(destination).exists()
                    before, before_oversize = self._read_mutation_bytes(destination) if existed and self._mutation_hook_enabled() else (None, False)
                    if overwrite:
                        temporary.replace(_io_path(destination))
                    else:
                        temporary.rename(_io_path(destination))
                    if self._mutation_hook_enabled():
                        change = self._mutation_change(
                            destination, before, before_oversize, "modified" if existed else "created",
                        )
                    summary = self._notify_mutation("staged_file", [change] if change is not None else [])
                    if checkpoint is not None:
                        checkpoint.update(summary)
                    elif "error" in summary:
                        raise ToolError(f"File saved, but checkpoint recording failed: {summary['error']}")
        except OSError as exc:
            raise ToolError(f"Could not write the file: {exc}") from None

    def replace_file(
        self,
        path: str,
        content: bytes,
        expected_sha256: str | None,
        *,
        overwrite: bool = False,
        create_parents: bool = False,
    ) -> Path:
        destination = self.resolve_with_parents(path, create_parents=create_parents)
        state = self._file_state(destination, digest=expected_sha256 is not None)
        existed = state[0]
        if existed:
            if expected_sha256 is not None:
                if state[1] != expected_sha256.lower():
                    raise ToolError("The file hash has changed. Read it again before overwriting.")
            elif not overwrite:
                raise ToolError("File already exists. Pass overwrite=True, provide expected_sha256, or use edit_text.")
        elif expected_sha256 is not None:
            raise ToolError("The file has disappeared since it was read.")

        self._atomic_write_bytes(destination, content, replace_existing=existed, expected_state=state)
        return destination

    def write_text(
        self,
        path: str,
        text: str,
        overwrite: bool = True,
        expected_sha256: str | None = None,
        create_parents: bool = True,
    ) -> dict:
        """Create or overwrite a UTF-8 file up to 256 KiB. Defaults to overwrite=True and auto-creates parent folders. Optionally pass expected_sha256 for strict conflict checking or overwrite=False to refuse replacing an existing file."""
        content = text.encode("utf-8")
        if len(content) > (_TEXT_LIMIT_OVERRIDE.get() or TEXT_LIMIT):
            raise ToolError("For files over 256 KiB, use write_file_chunk or edit_text.")
        change = None
        with self.lock:
            target = self.resolve_with_parents(path, create_parents=create_parents)
            existed = _io_path(target).exists()
            before, before_oversize = self._read_mutation_bytes(target) if existed and self._mutation_hook_enabled() else (None, False)
            target = self.replace_file(
                path,
                content,
                expected_sha256,
                overwrite=overwrite,
                create_parents=create_parents,
            )
            if self._mutation_hook_enabled():
                change = self._mutation_change(target, before, before_oversize, "modified" if existed else "created",
                                               written=content)
            checkpoint = self._notify_mutation("write_text", [change] if change else [])
        return {
            "checkpoint": checkpoint,
            "path": self.display_path(target),
            "bytes_written": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }

    def edit_text(
        self,
        path: str,
        edits: list[EditHunk],
        expected_sha256: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        """Apply one or more surgical find-and-replace hunks to an existing UTF-8 file without rewriting the whole file. Preserves CRLF/LF line endings and returns a compact diff."""
        with self.lock:
            target = self.file_path(path)
            raw, state = self._read_bounded_state(target, MAX_SEARCH_FILE_BYTES, "edit_text supports files up to 2 MiB.")
            if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256.lower():
                raise ToolError("The file hash has changed. Read it again before editing.")
            try:
                before = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise ToolError("edit_text requires a UTF-8 text file.") from None

            after, hunks_applied = _apply_hunks_to_text(before, edits)
            new_bytes = after.encode("utf-8")
            shown = self.display_path(target)
            change = None
            if not dry_run:
                self._atomic_write_bytes(target, new_bytes, replace_existing=True, expected_state=state)
                if self._mutation_hook_enabled():
                    change = self._mutation_change(target, raw, False, "modified", written=new_bytes)
            checkpoint = self._notify_mutation("edit_text", [change] if change else []) if not dry_run else None

        return {
            "checkpoint": checkpoint,
            "path": shown,
            "applied": not dry_run,
            "hunks_applied": hunks_applied,
            "bytes_written": len(new_bytes),
            "sha256": hashlib.sha256(new_bytes).hexdigest(),
            "diff": _unified_diff(shown, before, after),
        }

    def apply_edits(
        self, files: list[FileEditOp], dry_run: bool = False,
        verify_commands: list[dict] | None = None,
        verify_shell: Literal["powershell", "cmd"] = "powershell",
        verify_timeout_sec: int = 60,
        rollback_on_verify_failure: bool = False,
    ) -> dict:
        """Atomically edit or create up to 15 files in ONE call (minimizes confirmation prompts). Each entry takes path and either edits (list of target/replacement hunks) or create_text."""
        if not files or len(files) > 15:
            raise ToolError("Provide between 1 and 15 file operations.")
        if type(rollback_on_verify_failure) is not bool:
            raise ToolError("rollback_on_verify_failure must be true or false.")
        if verify_commands is not None:
            from power_plans import prepare_checks
            prepare_checks(self, verify_commands, verify_shell, verify_timeout_sec)

        with self.lock:
            seen: set[str] = set()
            staged: list[dict] = []

            for idx, op in enumerate(files, start=1):
                item_path = op.get("path")
                if not isinstance(item_path, str) or not item_path:
                    raise ToolError(f"Operation #{idx}: missing path.")
                has_edits = "edits" in op and op.get("edits") is not None
                has_create = "create_text" in op and op.get("create_text") is not None
                if has_edits == has_create:
                    raise ToolError(f"Operation #{idx} ({item_path}): provide exactly one of 'edits' or 'create_text'.")

                if has_edits:
                    target = self.file_path(item_path)
                    key = _norm_prefix(target)
                    if key in seen:
                        raise ToolError(f"Duplicate file path in apply_edits: {item_path}")
                    seen.add(key)

                    raw, state = self._read_bounded_state(target, MAX_SEARCH_FILE_BYTES, f"{item_path}: file exceeds 2 MiB edit limit.")
                    expected_sha = op.get("expected_sha256")
                    if expected_sha is not None and hashlib.sha256(raw).hexdigest() != expected_sha.lower():
                        raise ToolError(f"{item_path}: file hash has changed.")
                    try:
                        before = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        raise ToolError(f"{item_path}: file is not valid UTF-8.") from None

                    after, hunks_applied = _apply_hunks_to_text(before, op["edits"])
                    new_bytes = after.encode("utf-8")
                    shown = self.display_path(target)
                    staged.append({
                        "target": target,
                        "raw_path": item_path,
                        "shown": shown,
                        "action": "edited",
                        "original": raw,
                        "state": state,
                        "create_parents": False,
                        "bytes": new_bytes,
                        "hunks_applied": hunks_applied,
                        "diff": _unified_diff(shown, before, after),
                    })
                else:
                    create_text = op["create_text"]
                    if not isinstance(create_text, str):
                        raise ToolError(f"Operation #{idx} ({item_path}): create_text must be a string.")
                    new_bytes = create_text.encode("utf-8")
                    if len(new_bytes) > TEXT_LIMIT:
                        raise ToolError(f"{item_path}: create_text exceeds 256 KiB.")
                    create_parents = bool(op.get("create_parents", True))
                    overwrite = bool(op.get("overwrite", False))
                    base, parts = self._select_base_and_parts(item_path, allow_root=False)
                    self.checked_directory(base)
                    probe = base
                    for p_idx, part in enumerate(parts):
                        probe /= part
                        self._check_not_excluded(probe)
                        last = p_idx == len(parts) - 1
                        try:
                            info = self.checked_info(probe)
                            if not last and not stat.S_ISDIR(info.st_mode):
                                raise ToolError(f"{item_path}: parent must be a directory.")
                        except FileNotFoundError:
                            if not last and not create_parents:
                                raise ToolError(f"{item_path}: parent directory does not exist.") from None
                            break
                    target = base.joinpath(*parts)
                    self._check_not_excluded(target)
                    key = _norm_prefix(target)
                    if key in seen:
                        raise ToolError(f"Duplicate file path in apply_edits: {item_path}")
                    seen.add(key)

                    expected_sha = op.get("expected_sha256")
                    state = self._file_state(target, digest=expected_sha is not None)
                    existed = state[0]
                    before = ""
                    original = None
                    before_size = state[2] or 0
                    if existed:
                        if expected_sha is None and not overwrite:
                            raise ToolError(f"{item_path}: file already exists (set overwrite=True to replace).")
                        if before_size <= MUTATION_BYTES_LIMIT:
                            original, state = self._read_bounded_state(target, MUTATION_BYTES_LIMIT, "File changed while preparing edits.")
                            before = original.decode("utf-8", errors="replace")
                        if expected_sha is not None and state[1] != expected_sha.lower():
                            raise ToolError(f"{item_path}: file hash has changed.")
                    shown = self.display_path(target)
                    diff = _unified_diff(shown, before, create_text) if existed else f"+++ b/{shown} ({len(new_bytes)} bytes)"
                    if before_size > MUTATION_BYTES_LIMIT:
                        diff = f"{shown}: earlier content exceeds 16 MiB; diff omitted."
                    staged.append({
                        "target": target,
                        "raw_path": item_path,
                        "shown": shown,
                        "action": "overwritten" if existed else "created",
                        "original": original,
                        "state": state,
                        "before_oversize": before_size > MUTATION_BYTES_LIMIT,
                        "before_size": before_size,
                        "expected_sha": expected_sha.lower() if expected_sha is not None else None,
                        "create_parents": create_parents,
                        "bytes": new_bytes,
                        "hunks_applied": 0,
                        "diff": diff,
                    })

            results = [
                {
                    "path": item["shown"],
                    "action": item["action"],
                    "hunks_applied": item["hunks_applied"],
                    "bytes_written": len(item["bytes"]),
                    "sha256": hashlib.sha256(item["bytes"]).hexdigest(),
                    "diff": item["diff"],
                }
                for item in staged
            ]
            changes = []
            created_dirs: list[Path] = []
            if not dry_run:
                created_dirs = self._commit_edits(staged)
                if self._mutation_hook_enabled():
                    for item in staged:
                        original = item["original"]
                        changes.append(self._mutation_change(
                            item["target"], original, item.get("before_oversize", False),
                            "created" if item["action"] == "created" else "modified", written=item["bytes"],
                        ))
            checkpoint = self._notify_mutation("apply_edits", changes) if not dry_run else None
            verification = None
            if verify_commands is not None:
                if dry_run:
                    verification = {"skipped": True, "reason": "dry_run"}
                else:
                    from power_plans import run_checks
                    verification = run_checks(self, verify_commands, verify_shell, verify_timeout_sec)
            rolled_back = False
            rollback_error = None
            applied = not dry_run
            if verification is not None and not verification.get("skipped") and not verification["all_passed"] \
                    and rollback_on_verify_failure:
                rollback_errors: list[str] = []
                for item in reversed(staged):
                    try:
                        destination = item["target"]
                        self.resolve(str(destination), missing_ok=True)
                        if item["original"] is None:
                            _io_path(destination).unlink(missing_ok=True)
                        else:
                            self._atomic_write_bytes(destination, item["original"], replace_existing=True)
                    except (OSError, ToolError) as error:
                        rollback_errors.append(f"{item['shown']}: {error}")
                for directory in reversed(created_dirs):
                    try:
                        _io_path(directory).rmdir()
                    except FileNotFoundError:
                        pass
                    except OSError as error:
                        rollback_errors.append(f"{directory}: {error}")
                rolled_back = not rollback_errors
                applied = bool(rollback_errors)
                rollback_error = "; ".join(rollback_errors) if rollback_errors else None

        result = {
            "checkpoint": checkpoint,
            "applied": applied,
            "files_count": len(results),
            "results": results,
        }
        if verification is not None:
            result.update({
                "verification": verification,
                "rolled_back": rolled_back,
                "rollback_error": rollback_error,
            })
        return result

    def _commit_edits(self, staged: list[dict]) -> list[Path]:
        with ExitStack() as backups:
            originals: dict[Path, Path] = {}
            for item in staged:
                if item["action"] != "created":
                    destination = self.resolve(item["raw_path"])
                    if destination != item["target"]:
                        raise ToolError("The destination changed while the edit was prepared.")
                    backups.enter_context(self.write_parent(destination))
                    stream, backup = backups.enter_context(self._staged_output(destination))
                    # Keep a ready-to-rename backup in case the write failure leaves no free space.
                    if item["original"] is not None:
                        stream.write(item["original"])
                    else:
                        self._copy_checked(destination, stream, item["before_size"], item["expected_sha"])
                    stream.flush()
                    os.fsync(stream.fileno())
                    stream.close()
                    originals[destination] = backup

            written: list[Path] = []
            created_dirs: list[Path] = []
            try:
                for item in staged:
                    destination = self.resolve_with_parents(
                        item["raw_path"], create_parents=item["create_parents"], created_dirs=created_dirs,
                    )
                    if destination != item["target"]:
                        raise ToolError("The destination changed while the edit was prepared.")
                    self._atomic_write_bytes(
                        destination, item["bytes"], replace_existing=destination in originals,
                        expected_state=item.get("state"),
                    )
                    written.append(destination)
            except BaseException as error:
                for destination in reversed(written):
                    try:
                        self.resolve(str(destination), missing_ok=True)
                        if destination in originals:
                            originals[destination].replace(_io_path(destination))
                        else:
                            _io_path(destination).unlink(missing_ok=True)
                    except (OSError, ToolError) as rollback_error:
                        error.add_note(f"Could not roll back {destination}: {rollback_error}")
                for directory in reversed(created_dirs):
                    try:
                        _io_path(self.resolve(str(directory), missing_ok=True)).rmdir()
                    except FileNotFoundError:
                        pass
                    except (OSError, ToolError) as rollback_error:
                        error.add_note(f"Could not remove {directory}: {rollback_error}")
                raise
            return created_dirs

    def write_file_chunk(
        self,
        path: str,
        base64_data: str,
        offset: int = 0,
        expected_sha256: str | None = None,
        overwrite: bool = True,
    ) -> dict:
        """Create or replace a binary file starting at offset 0. Append later chunks at the returned next_offset."""
        if offset < 0 or len(base64_data) > CHUNK_LIMIT * 4 // 3:
            raise ToolError("Use a nonnegative offset and a chunk of at most 48 KiB.")
        try:
            content = base64.b64decode(base64_data, validate=True)
        except (binascii.Error, ValueError):
            raise ToolError("Provide valid Base64 content.") from None
        change = None
        with self.lock:
            if offset == 0:
                target = self.resolve_with_parents(path, create_parents=True)
                existed = _io_path(target).exists()
                before, before_oversize = self._read_mutation_bytes(target) if existed and self._mutation_hook_enabled() else (None, False)
                target = self.replace_file(path, content, expected_sha256, overwrite=overwrite, create_parents=True)
                if self._mutation_hook_enabled():
                    change = self._mutation_change(target, before, before_oversize, "modified" if existed else "created",
                                                   written=content)
            else:
                if expected_sha256 is not None:
                    raise ToolError("Provide the expected hash only with the first chunk.")
                target = self.file_path(path)
                before, before_oversize = self._read_mutation_bytes(target) if self._mutation_hook_enabled() else (None, False)
                with self.write_parent(target), self.open_checked(target, "r+b") as file:
                    current_size = file.seek(0, os.SEEK_END)
                    if current_size != offset:
                        if current_size == offset + len(content):
                            file.seek(offset)
                            if file.read(len(content) + 1) == content:
                                return {"next_offset": current_size, "checkpoint": None}
                        raise ToolError("The offset does not match the end of the file.")
                    try:
                        file.write(content)
                        file.flush()
                        os.fsync(file.fileno())
                    except OSError:
                        file.truncate(offset)
                        raise
                if self._mutation_hook_enabled():
                    change = self._mutation_change(target, before, before_oversize, "modified")
            checkpoint = self._notify_mutation("write_file_chunk", [change] if change else [])
        return {"next_offset": offset + len(content), "checkpoint": checkpoint}

    def create_directory(self, path: str, parents: bool = True) -> dict:
        """Create a directory. Creates missing intermediate parent folders by default (parents=True)."""
        with self.lock:
            target = self.resolve_with_parents(path, create_parents=parents)
            with self.write_parent(target):
                _io_path(target).mkdir(exist_ok=True)
        return {"path": self.display_path(target), "checkpoint": {"checkpoint_id": None, "recoverable": "none",
                                                                  "reason": "Directory creation has no file checkpoint."}}

    def check_tree(self, path: Path):
        self._check_does_not_contain_excluded(path)
        for directory, folders, files in os.walk(path, followlinks=False, onerror=self._raise_walk_error):
            dir_path = Path(directory)
            self.checked_directory(dir_path)
            for name in [*folders, *files]:
                child = dir_path / name
                self._check_not_excluded(child)
                self.checked_info(child)

    def check_copy_directory(self, directory: str, names: list[str]) -> list[str]:
        path = self.resolve(directory)
        self.checked_directory(path)
        for name in names:
            child = path / name
            self._check_not_excluded(child)
            self.checked_info(child)
        return []

    def _staged_copy(self, original: Path, target: Path) -> None:
        def copy_file(source, destination, *, follow_symlinks=False):
            source = _canonical_path(Path(source)) if str(source).startswith("\\\\?\\") else Path(source)
            info = self.checked_info(source)
            with _io_path(Path(destination)).open("xb") as output:
                self._copy_checked(source, output, info.st_size)
            return shutil.copystat(_io_path(source), destination, follow_symlinks=False)

        with tempfile.TemporaryDirectory(dir=_io_path(target.parent), prefix=".mcp-copy-") as temporary:
            staged = Path(temporary) / "copy"
            if _io_path(original).is_dir():
                shutil.copytree(original, staged, symlinks=True, ignore=self.check_copy_directory, copy_function=copy_file)
                self.check_tree(staged)
            else:
                copy_file(original, staged)
                self.checked_info(staged)
            staged.rename(_io_path(target))

    def copy_path(self, source: str, destination: str) -> dict:
        """Copy a file or directory to a new path on any authorized drive."""
        changes = []
        with self.lock:
            original = self.resolve(source)
            target = self.resolve_with_parents(destination, create_parents=True)
            if target.exists() or target.is_relative_to(original):
                raise ToolError("Use a new destination outside the source.")
            if original.is_dir():
                self._check_does_not_contain_excluded(original)
            with self.write_parent(target):
                self._staged_copy(original, target)
            if self._mutation_hook_enabled():
                changes = self._tree_checkpoint_changes(target, "created")
            checkpoint = self._notify_mutation("copy_path", changes, directory_change=original.is_dir())
        return {"path": self.display_path(target), "checkpoint": checkpoint}

    def move_path(self, source: str, destination: str) -> dict:
        """Move or rename a file or directory within or across authorized drives."""
        changes = []
        with self.lock:
            original = self.resolve(source)
            target = self.resolve_with_parents(destination, create_parents=True)
            if original != target and (target.exists() or target.is_relative_to(original)):
                raise ToolError("Use a new destination outside the source.")
            if original.is_dir():
                self.check_tree(original)
            if str(original) != str(target):
                hook_enabled = self._mutation_hook_enabled()
                if hook_enabled:
                    changes = self._tree_checkpoint_changes(original, "deleted")
                with self.write_parent(original), self.write_parent(target):
                    if original.drive.casefold() == target.drive.casefold():
                        _io_path(original).rename(_io_path(target))
                    else:
                        self._staged_copy(original, target)
                        try:
                            if original.is_dir():
                                shutil.rmtree(_io_path(original))
                            else:
                                _io_path(original).unlink()
                        except BaseException as delete_error:
                            try:
                                if _io_path(target).is_dir():
                                    shutil.rmtree(_io_path(target))
                                else:
                                    _io_path(target).unlink(missing_ok=True)
                            except BaseException as rollback_error:
                                partial_checkpoint = None
                                if hook_enabled:
                                    actual_changes = [
                                        change for change in changes
                                        if not _io_path(Path(change["abs_path"])).exists()
                                    ]
                                    actual_changes.extend(self._tree_checkpoint_changes(target, "created"))
                                    partial_checkpoint = self._notify_mutation(
                                        "move_path", actual_changes, directory_change=target.is_dir(),
                                    )
                                checkpoint_detail = (
                                    f" Checkpoint: {partial_checkpoint.get('checkpoint_id') or 'unavailable'}."
                                    if partial_checkpoint is not None else " Checkpoint recording is disabled."
                                )
                                raise ToolError(
                                    "Cross-drive move partially succeeded: the source could not be removed and the "
                                    f"copied destination could not be rolled back ({rollback_error})."
                                    f"{checkpoint_detail}"
                                ) from delete_error
                            raise ToolError(
                                "Cross-drive move failed while removing the source; the copied destination was rolled back."
                            ) from delete_error
                if hook_enabled:
                    changes.extend(self._tree_checkpoint_changes(target, "created"))
            checkpoint = self._notify_mutation("move_path", changes, directory_change=target.is_dir())
        return {"path": self.display_path(target), "checkpoint": checkpoint}

    def recycle_path(self, path: str) -> dict:
        """Send a file or directory on any authorized drive to the Windows Recycle Bin."""
        changes = []
        with self.lock:
            target = self.resolve(path)
            directory_change = target.is_dir()
            if directory_change:
                self.check_tree(target)
            hook_enabled = self._mutation_hook_enabled()
            if hook_enabled:
                changes = self._tree_checkpoint_changes(target, "deleted")
            with self.write_parent(target):
                send2trash(str(_io_path(target)))
            checkpoint = self._notify_mutation("recycle_path", changes, directory_change=directory_change)
        return {"path": self.display_path(target), "recycled": True, "checkpoint": checkpoint}
