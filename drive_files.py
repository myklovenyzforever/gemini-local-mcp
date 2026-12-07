import ast
import base64
import binascii
import ctypes
import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath
from typing import Callable, TypedDict

from fastmcp.exceptions import ToolError
from send2trash.win.modern import send2trash


TEXT_LIMIT = 256 * 1024
_TEXT_LIMIT_OVERRIDE: ContextVar[int | None] = ContextVar("scoped_text_limit", default=None)
READ_SLICE_CHAR_LIMIT = 128 * 1024
BATCH_READ_CHAR_LIMIT = 160 * 1024
MAX_READ_LINES = 800
MAX_OUTLINE_BYTES = 1024 * 1024
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_DIFF_CHARS = 8 * 1024
CHUNK_LIMIT = 48 * 1024
MUTATION_BYTES_LIMIT = 16 * 1024 * 1024
REPARSE = stat.FILE_ATTRIBUTE_REPARSE_POINT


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


def _scope_prefixes(path: Path) -> set[str]:
    # NTFS short names can denote the same protected directory as its long name.
    return {_norm_prefix(path), _norm_prefix(Path(os.path.realpath(path)))}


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
        self.roots = [r.absolute() for r in roots] if roots else [self.root]
        self.multi_root = self.all_drives or len(self.roots) > 1 or (bool(roots) and self.root not in self.roots and not self.root.is_dir())
        self._excluded_norms = sorted({prefix for path in (excluded_paths or []) for prefix in _scope_prefixes(path)})
        self.lock = threading.Lock()
        self._hook_lock = threading.RLock()
        self._hook_local = threading.local()
        self._mutation_hook: Callable[[dict], None] | None = None
        self._ripgrep_lock = threading.Lock()
        self._ripgrep_checked = False
        self._ripgrep_path: str | None = None
        if self.root.is_dir() or not self.multi_root:
            self.checked_directory(self.root)

    def _is_excluded(self, path: Path) -> bool:
        if not self._excluded_norms:
            return False
        return any(norm == ex or norm.startswith(ex + "\\") for norm in _scope_prefixes(path) for ex in self._excluded_norms)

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
        info = path.lstat()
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

    def _select_base_and_parts(self, path: str, *, allow_root: bool) -> tuple[Path, tuple[str, ...]]:
        if path.startswith(("\\\\", "//")):
            raise ToolError("UNC and device paths are not supported. Use a local drive path such as C:\\.")
        normalized = f"{path[0].upper()}:\\" if _DRIVE_ONLY_RE.match(path) else path
        if len(normalized) >= 2 and normalized[1] == ":" and (len(normalized) == 2 or normalized[2] not in ("\\", "/")):
            raise ToolError("Use an absolute drive path with a backslash, such as C:\\folder.")

        requested = Path(normalized)
        if requested.anchor:
            if self.all_drives:
                if not requested.is_absolute() or not requested.drive:
                    raise ToolError("Use an absolute path with an explicit drive letter.")
                drive_root = Path(requested.drive.upper() + "\\")
                if not os.path.isdir(drive_root):
                    raise self._offline_drive_error(drive_root, requested.relative_to(drive_root).parts)
                base = drive_root
                rel = requested.relative_to(drive_root)
            else:
                base = None
                rel = None
                for candidate in self.roots:
                    try:
                        rel = requested.relative_to(candidate)
                        base = candidate
                        break
                    except ValueError:
                        continue
                if base is None or rel is None:
                    raise ToolError("Use a path within an authorized drive or directory.")
        else:
            base = self.root
            if self.multi_root and not base.is_dir():
                raise ToolError(f"Default root {base} is unavailable. Provide an explicit mounted drive path within scope.")
            rel = requested

        parts = rel.parts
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

    def resolve(self, path: str, *, missing_ok: bool = False, allow_root: bool = False) -> Path:
        base, parts = self._select_base_and_parts(path, allow_root=allow_root)
        return self._resolve_parts(base, parts, missing_ok=missing_ok)

    def _resolve_parts(self, base: Path, parts: tuple[str, ...], *, missing_ok: bool) -> Path:
        self.checked_directory(base)
        target = base
        for index, part in enumerate(parts):
            target /= part
            self._check_not_excluded(target)
            last = index == len(parts) - 1
            try:
                info = self.checked_info(target)
            except FileNotFoundError:
                if last and missing_ok:
                    return target
                raise ToolError("The path or its parent directory does not exist.") from None
            if not last and not stat.S_ISDIR(info.st_mode):
                raise ToolError("The parent must be a directory.")
        return target

    def resolve_with_parents(
        self, path: str, *, create_parents: bool = False, created_dirs: list[Path] | None = None,
    ) -> Path:
        if not create_parents:
            return self.resolve(path, missing_ok=True)
        base, parts = self._select_base_and_parts(path, allow_root=False)
        self.checked_directory(base)
        target = base
        for index, part in enumerate(parts):
            target /= part
            self._check_not_excluded(target)
            last = index == len(parts) - 1
            try:
                info = self.checked_info(target)
            except FileNotFoundError:
                if last:
                    return target
                target.mkdir()
                if created_dirs is not None:
                    created_dirs.append(target)
                info = self.checked_info(target)
            if not last and not stat.S_ISDIR(info.st_mode):
                raise ToolError("The parent must be a directory.")
        return target

    def file_path(self, path: str) -> Path:
        target = self.resolve(path)
        if not target.is_file():
            raise ToolError("Select a regular file.")
        return target

    def display_path(self, path: Path) -> str:
        if self.multi_root:
            return str(path)
        rel = str(path.relative_to(self.root))
        return "" if rel == "." else rel

    def set_mutation_hook(self, hook: Callable[[dict], None] | None) -> None:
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
        try:
            info = self.checked_info(path)
            if not stat.S_ISREG(info.st_mode):
                return None, False
            if info.st_size > MUTATION_BYTES_LIMIT:
                return None, True
            with path.open("rb") as stream:
                data = stream.read(MUTATION_BYTES_LIMIT + 1)
            if len(data) > MUTATION_BYTES_LIMIT:
                return None, True
            return data, False
        except (OSError, ToolError):
            return None, False

    def _mutation_change(self, path: Path, before: bytes | None, before_oversize: bool, status: str) -> dict:
        if status == "deleted":
            after = None
            oversize = before_oversize
        else:
            after, after_oversize = self._read_mutation_bytes(path)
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

    def _notify_mutation(self, op: str, changes: list[dict]) -> None:
        if getattr(self._hook_local, "depth", 0):
            return
        with self._hook_lock:
            hook = self._mutation_hook
        if hook is None:
            return
        with suppress(Exception):
            hook({"op": op, "changes": changes})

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
        roots = list_mounted_drives() if self.all_drives else [r for r in self.roots if r.is_dir()]
        return [root for root in roots if not self._is_excluded(root)]

    def list_directory(self, path: str = "", offset: int = 0, limit: int = 100) -> dict:
        """List files and directories at a path. Omit path in multi-drive mode to list the accessible roots."""
        if offset < 0 or not 1 <= limit <= 200:
            raise ToolError("Use a nonnegative offset and a limit from 1 to 200.")

        if path == "" and self.multi_root:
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

        if path == "" and self.multi_root:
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
        """Search UTF-8 text files beneath an authorized path, using ripgrep for directories when available."""
        if not query or len(query) > 500:
            raise ToolError("Provide a non-empty search query (max 500 chars).")
        if not 0 <= context_lines <= 5 or not 1 <= max_matches <= 200:
            raise ToolError("Use context_lines from 0 to 5 and max_matches from 1 to 200.")
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            re.compile(query if regex else re.escape(query), flags)
        except re.error as err:
            raise ToolError(f"Invalid regular expression: {err}") from None
        base = self.resolve(path, allow_root=True)
        base_info = self.checked_info(base)
        if stat.S_ISREG(base_info.st_mode) or self._find_ripgrep() is None:
            result = self._search_text_python(
                query, path, regex, case_sensitive, file_glob, context_lines, max_matches, include_ignored,
            )
            result["engine"] = "python"
            result["truncated"] = result["limit_reached"]
            return result
        result = self._search_text_ripgrep(
            query, base, regex, case_sensitive, file_glob, context_lines, max_matches, include_ignored,
        )
        if result is None:
            result = self._search_text_python(
                query, path, regex, case_sensitive, file_glob, context_lines, max_matches, include_ignored,
            )
            result["engine"] = "python"
            result["truncated"] = result["limit_reached"]
        return result

    def _search_text_python(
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
        """Search UTF-8 text files for a literal string or regex beneath an authorized path. Omit path to use the configured default root. Skips binary files and protected or noisy folders."""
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
        limit_reached = False

        def scan_file(file_target: Path) -> None:
            nonlocal files_searched, limit_reached
            if limit_reached or self._is_excluded(file_target):
                return
            try:
                info = self.checked_info(file_target)
            except (FileNotFoundError, PermissionError, ToolError):
                return
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SEARCH_FILE_BYTES:
                return
            if file_glob and not fnmatchcase(file_target.name.casefold(), file_glob.casefold()):
                return
            try:
                raw = file_target.read_bytes()
            except OSError:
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
                if compiled.search(line):
                    item = {"file": shown_path, "line": idx + 1, "text": line[:400]}
                    if context_lines > 0:
                        lo = max(0, idx - context_lines)
                        hi = min(len(lines), idx + context_lines + 1)
                        item["context"] = [f"{ln + 1}: {lines[ln][:300]}" for ln in range(lo, hi)]
                    matches.append(item)
                    if len(matches) >= max_matches:
                        limit_reached = True
                        return

        if stat.S_ISREG(base_info.st_mode):
            scan_file(base)
        else:
            for directory, folders, files in os.walk(base, followlinks=False):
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
                    scan_file(parent / filename)
                    if limit_reached:
                        break
                if limit_reached:
                    break

        return {
            "path": self.display_path(base),
            "matches": matches,
            "files_searched": files_searched,
            "limit_reached": limit_reached,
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

    def _validated_ripgrep_path(
        self, value: str, file_glob: str | None, include_ignored: bool,
    ) -> Path | None:
        try:
            candidate = Path(value)
            if not candidate.is_absolute():
                return None
            target = self.resolve(str(candidate), missing_ok=False)
            if self._is_excluded(target):
                return None
            info = self.checked_info(target)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SEARCH_FILE_BYTES:
                return None
            if file_glob and not fnmatchcase(target.name.casefold(), file_glob.casefold()):
                return None
            if not include_ignored and any(
                part.casefold() in DEFAULT_IGNORED_DIRS for part in target.parts[:-1]
            ):
                return None
            return target
        except (OSError, ToolError, ValueError):
            return None

    def _search_text_ripgrep(
        self,
        query: str,
        base: Path,
        regex: bool,
        case_sensitive: bool,
        file_glob: str | None,
        context_lines: int,
        max_matches: int,
        include_ignored: bool,
    ) -> dict | None:
        executable = self._find_ripgrep()
        if executable is None:
            return None
        arguments = [
            executable, "--json", "--stats", "--no-config", "--no-follow", "--hidden", "--no-ignore",
            "--max-columns", "500", "--max-filesize", "2M", "--max-count", str(max_matches),
            "--case-sensitive" if case_sensitive else "--ignore-case",
        ]
        if not regex:
            arguments.append("--fixed-strings")
        if context_lines:
            arguments.extend(["--context", str(context_lines)])
        if file_glob:
            arguments.extend(["--glob", file_glob])
        if not include_ignored:
            for folder in sorted(DEFAULT_IGNORED_DIRS):
                arguments.extend(["--glob", f"!{folder}/"])
        arguments.extend(["--", query, str(base)])
        try:
            completed = subprocess.run(
                arguments,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if completed.returncode not in (0, 1):
            return None

        matches: list[dict] = []
        contexts: dict[str, dict[int, str]] = {}
        matched_paths: set[str] = set()
        files_searched = 0
        try:
            events = (json.loads(line) for line in completed.stdout.splitlines() if line.strip())
            for event in events:
                kind = event.get("type")
                data = event.get("data") or {}
                if kind == "summary":
                    stats = data.get("stats") or {}
                    files_searched = int(stats.get("searches") or 0)
                    continue
                if kind not in ("match", "context"):
                    continue
                path_data = data.get("path") or {}
                path_text = path_data.get("text")
                lines_data = data.get("lines") or {}
                line_text = lines_data.get("text")
                line_number = data.get("line_number")
                if not isinstance(path_text, str) or not isinstance(line_text, str) or not isinstance(line_number, int):
                    return None
                target = self._validated_ripgrep_path(path_text, file_glob, include_ignored)
                if target is None:
                    continue
                key = str(target)
                first_line = line_text.splitlines()[0] if line_text.splitlines() else ""
                if kind == "context":
                    if key in matched_paths or len(matches) < max_matches:
                        contexts.setdefault(key, {})[line_number] = first_line[:300]
                    continue
                if len(matches) >= max_matches:
                    continue
                matched_paths.add(key)
                matches.append({
                    "file": self.display_path(target),
                    "line": line_number,
                    "text": first_line[:400],
                    "_target": key,
                })
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

        if not files_searched:
            files_searched = len(matched_paths)
        for item in matches:
            key = item.pop("_target")
            if context_lines:
                line_number = item["line"]
                nearby = contexts.get(key, {})
                item["context"] = [
                    f"{number}: {nearby[number]}"
                    for number in range(max(1, line_number - context_lines), line_number + context_lines + 1)
                    if number in nearby
                ]
        limit_reached = len(matches) >= max_matches
        return {
            "path": self.display_path(base),
            "matches": matches,
            "files_searched": files_searched,
            "limit_reached": limit_reached,
            "truncated": limit_reached,
            "engine": "ripgrep",
        }

    def file_outline(self, path: str, max_symbols: int = 120) -> dict:
        """Extract functions, classes, headings, or top-level keys with 1-based line numbers so you can read targeted ranges quickly."""
        if not 1 <= max_symbols <= 400:
            raise ToolError("Use max_symbols between 1 and 400.")
        target = self.file_path(path)
        size = target.stat().st_size
        if size > MAX_OUTLINE_BYTES:
            raise ToolError("file_outline supports text files up to 1 MiB.")
        try:
            text = target.read_bytes().decode("utf-8")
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
        size = target.stat().st_size
        text_limit = _TEXT_LIMIT_OVERRIDE.get()
        if text_limit is not None and size > text_limit:
            raise ToolError("The file exceeds the allowed text size.")
        if size > MAX_SEARCH_FILE_BYTES:
            raise ToolError("For files over 2 MiB, use read_file_chunk or search_text.")
        raw = target.read_bytes()
        if text_limit is not None and len(raw) > text_limit:
            raise ToolError("The file exceeds the allowed text size.")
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
        for lineno in range(s, e + 1):
            formatted = f"{lineno}: {lines[lineno - 1]}" if with_line_numbers else lines[lineno - 1]
            if out_lines and char_count + len(formatted) + 1 > READ_SLICE_CHAR_LIMIT:
                truncated = True
                break
            out_lines.append(formatted)
            char_count += len(formatted) + 1
            actual_end = lineno

        if actual_end < total_lines and end_line is None:
            truncated = True

        return {
            "text": "\n".join(out_lines),
            "sha256": sha,
            "total_lines": total_lines,
            "start_line": s,
            "end_line": actual_end,
            "truncated": truncated,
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
        with self.file_path(path).open("rb") as file:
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
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".mcp-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                yield stream, temporary
            finally:
                try:
                    stream.close()
                finally:
                    temporary.unlink(missing_ok=True)

    def _atomic_write_bytes(self, destination: Path, content: bytes, *, replace_existing: bool) -> None:
        with self._staged_output(destination) as (stream, temporary):
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if replace_existing:
                temporary.replace(destination)
            else:
                temporary.rename(destination)

    @contextmanager
    def staged_file(self, path: str, *, overwrite: bool = False):
        """Yield a scoped destination and a binary stream, publishing the result on success."""
        def target() -> Path:
            destination = self.resolve(path, missing_ok=True)
            if destination.is_dir():
                raise ToolError("Select a regular file rather than a directory.")
            if not overwrite and destination.exists():
                raise ToolError("File already exists. Pass overwrite=True to replace it.")
            return destination

        try:
            with self.lock:
                destination = target()
                existed = destination.exists()
                before, before_oversize = self._read_mutation_bytes(destination) if self._mutation_hook_enabled() else (None, False)
            with self._staged_output(destination) as (stream, temporary):
                yield destination, stream
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                change = None
                with self.lock:
                    if target() != destination:
                        raise ToolError("The destination changed while the file was prepared.")
                    if overwrite:
                        temporary.replace(destination)
                    else:
                        temporary.rename(destination)
                    if self._mutation_hook_enabled():
                        change = self._mutation_change(
                            destination, before, before_oversize, "modified" if existed else "created",
                        )
            if change is not None:
                self._notify_mutation("staged_file", [change])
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
        existed = destination.exists()
        if existed:
            if not destination.is_file():
                raise ToolError("Select a regular file rather than a directory.")
            if expected_sha256 is not None:
                with destination.open("rb") as current:
                    if hashlib.file_digest(current, "sha256").hexdigest() != expected_sha256.lower():
                        raise ToolError("The file hash has changed. Read it again before overwriting.")
            elif not overwrite:
                raise ToolError("File already exists. Pass overwrite=True, provide expected_sha256, or use edit_text.")
        elif expected_sha256 is not None:
            raise ToolError("The file has disappeared since it was read.")

        self._atomic_write_bytes(destination, content, replace_existing=existed)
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
            existed = target.exists()
            before, before_oversize = self._read_mutation_bytes(target) if self._mutation_hook_enabled() else (None, False)
            target = self.replace_file(
                path,
                content,
                expected_sha256,
                overwrite=overwrite,
                create_parents=create_parents,
            )
            if self._mutation_hook_enabled():
                change = self._mutation_change(target, before, before_oversize, "modified" if existed else "created")
        if change is not None:
            self._notify_mutation("write_text", [change])
        return {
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
            raw = target.read_bytes()
            if len(raw) > MAX_SEARCH_FILE_BYTES:
                raise ToolError("edit_text supports files up to 2 MiB.")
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
                self._atomic_write_bytes(target, new_bytes, replace_existing=True)
                if self._mutation_hook_enabled():
                    change = self._mutation_change(target, raw, False, "modified")
        if change is not None:
            self._notify_mutation("edit_text", [change])

        return {
            "path": shown,
            "applied": not dry_run,
            "hunks_applied": hunks_applied,
            "bytes_written": len(new_bytes),
            "sha256": hashlib.sha256(new_bytes).hexdigest(),
            "diff": _unified_diff(shown, before, after),
        }

    def apply_edits(self, files: list[FileEditOp], dry_run: bool = False) -> dict:
        """Atomically edit or create up to 15 files in ONE call (minimizes confirmation prompts). Each entry takes path and either edits (list of target/replacement hunks) or create_text."""
        if not files or len(files) > 15:
            raise ToolError("Provide between 1 and 15 file operations.")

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

                    raw = target.read_bytes()
                    if len(raw) > MAX_SEARCH_FILE_BYTES:
                        raise ToolError(f"{item_path}: file exceeds 2 MiB edit limit.")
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

                    existed = target.exists()
                    before = ""
                    original = None
                    if existed:
                        if not stat.S_ISREG(self.checked_info(target).st_mode):
                            raise ToolError(f"{item_path}: target exists and is not a regular file.")
                        expected_sha = op.get("expected_sha256")
                        if expected_sha is None and not overwrite:
                            raise ToolError(f"{item_path}: file already exists (set overwrite=True to replace).")
                        original = target.read_bytes()
                        if expected_sha is not None:
                            if hashlib.sha256(original).hexdigest() != expected_sha.lower():
                                raise ToolError(f"{item_path}: file hash has changed.")
                        before = original.decode("utf-8", errors="replace")
                    shown = self.display_path(target)
                    staged.append({
                        "target": target,
                        "raw_path": item_path,
                        "shown": shown,
                        "action": "overwritten" if existed else "created",
                        "original": original,
                        "create_parents": create_parents,
                        "bytes": new_bytes,
                        "hunks_applied": 0,
                        "diff": _unified_diff(shown, before, create_text) if existed else f"+++ b/{shown} ({len(new_bytes)} bytes)",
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
            if not dry_run:
                self._commit_edits(staged)
                if self._mutation_hook_enabled():
                    for item in staged:
                        original = item["original"]
                        before_oversize = original is not None and len(original) > MUTATION_BYTES_LIMIT
                        before = original if original is not None and not before_oversize else None
                        changes.append(self._mutation_change(
                            item["target"], before, before_oversize,
                            "created" if item["action"] == "created" else "modified",
                        ))
        if changes:
            self._notify_mutation("apply_edits", changes)

        return {
            "applied": not dry_run,
            "files_count": len(results),
            "results": results,
        }

    def _commit_edits(self, staged: list[dict]) -> None:
        with ExitStack() as backups:
            originals: dict[Path, Path] = {}
            for item in staged:
                if item["original"] is not None:
                    destination = self.resolve(item["raw_path"])
                    if destination != item["target"]:
                        raise ToolError("The destination changed while the edit was prepared.")
                    stream, backup = backups.enter_context(self._staged_output(destination))
                    # Keep a ready-to-rename backup in case the write failure leaves no free space.
                    stream.write(item["original"])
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
                    self._atomic_write_bytes(destination, item["bytes"], replace_existing=destination in originals)
                    written.append(destination)
            except BaseException as error:
                for destination in reversed(written):
                    try:
                        self.resolve(str(destination), missing_ok=True)
                        if destination in originals:
                            originals[destination].replace(destination)
                        else:
                            destination.unlink(missing_ok=True)
                    except (OSError, ToolError) as rollback_error:
                        error.add_note(f"Could not roll back {destination}: {rollback_error}")
                for directory in reversed(created_dirs):
                    try:
                        self.resolve(str(directory), missing_ok=True).rmdir()
                    except FileNotFoundError:
                        pass
                    except (OSError, ToolError) as rollback_error:
                        error.add_note(f"Could not remove {directory}: {rollback_error}")
                raise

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
                existed = target.exists()
                before, before_oversize = self._read_mutation_bytes(target) if self._mutation_hook_enabled() else (None, False)
                target = self.replace_file(path, content, expected_sha256, overwrite=overwrite, create_parents=True)
                if self._mutation_hook_enabled():
                    change = self._mutation_change(target, before, before_oversize, "modified" if existed else "created")
            else:
                if expected_sha256 is not None:
                    raise ToolError("Provide the expected hash only with the first chunk.")
                target = self.file_path(path)
                before, before_oversize = self._read_mutation_bytes(target) if self._mutation_hook_enabled() else (None, False)
                with target.open("r+b") as file:
                    current_size = file.seek(0, os.SEEK_END)
                    if current_size != offset:
                        if current_size == offset + len(content):
                            file.seek(offset)
                            if file.read() == content:
                                return {"next_offset": current_size}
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
        if change is not None:
            self._notify_mutation("write_file_chunk", [change])
        return {"next_offset": offset + len(content)}

    def create_directory(self, path: str, parents: bool = True) -> dict:
        """Create a directory. Creates missing intermediate parent folders by default (parents=True)."""
        with self.lock:
            target = self.resolve_with_parents(path, create_parents=parents)
            target.mkdir(exist_ok=True)
        return {"path": self.display_path(target)}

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
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".mcp-copy-") as temporary:
            staged = Path(temporary) / "copy"
            if original.is_dir():
                shutil.copytree(original, staged, symlinks=True, ignore=self.check_copy_directory)
                self.check_tree(staged)
            else:
                shutil.copy2(original, staged, follow_symlinks=False)
                self.checked_info(staged)
            staged.rename(target)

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
            self._staged_copy(original, target)
            if self._mutation_hook_enabled():
                changes = [self._mutation_change(path, None, False, "created") for path in self._tree_file_paths(target)]
        self._notify_mutation("copy_path", changes)
        return {"path": self.display_path(target)}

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
                    for path in self._tree_file_paths(original):
                        before, oversize = self._read_mutation_bytes(path)
                        changes.append(self._mutation_change(path, before, oversize, "deleted"))
                if original.drive.casefold() == target.drive.casefold():
                    original.rename(target)
                else:
                    self._staged_copy(original, target)
                    if original.is_dir():
                        shutil.rmtree(original)
                    else:
                        original.unlink()
                if hook_enabled:
                    changes.extend(
                        self._mutation_change(path, None, False, "created")
                        for path in self._tree_file_paths(target)
                    )
        if str(original) != str(target):
            self._notify_mutation("move_path", changes)
        return {"path": self.display_path(target)}

    def recycle_path(self, path: str) -> dict:
        """Send a file or directory on any authorized drive to the Windows Recycle Bin."""
        changes = []
        with self.lock:
            target = self.resolve(path)
            if target.is_dir():
                self.check_tree(target)
            hook_enabled = self._mutation_hook_enabled()
            if hook_enabled:
                for file_target in self._tree_file_paths(target):
                    before, oversize = self._read_mutation_bytes(file_target)
                    changes.append(self._mutation_change(file_target, before, oversize, "deleted"))
            send2trash(str(target))
        self._notify_mutation("recycle_path", changes)
        return {"path": self.display_path(target), "recycled": True}
