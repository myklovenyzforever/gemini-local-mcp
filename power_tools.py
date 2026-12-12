import asyncio
import ctypes
import json
import os
import stat
import tempfile
import threading
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

import pywintypes
import win32con
import win32file
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.transforms import Transform

import power_artifacts
import power_browser
import power_checkpoints
import power_code_intel
import power_desktop
import power_documents
import power_files
import power_http
import power_plans
import power_science
import power_subagents
import power_windows
from drive_files import FILE_READ_ATTRIBUTES, FILE_TRAVERSE, REPARSE, ScopedFiles, _handle_details, _io_path
from power_jobs import BackgroundJobManager


_READ = {"readOnlyHint": True, "openWorldHint": False}
_WRITE = {"destructiveHint": False, "openWorldHint": False}
_DESTRUCTIVE = {"destructiveHint": True, "openWorldHint": False}
_PREVIEW_SUFFIXES = {
    ".html", ".htm", ".md", ".mmd", ".mermaid", ".svg", ".tex", ".pdf",
    ".docx", ".xlsx", ".pptx", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
}
TOOL_PROFILES = ("all", "lean_coding", "coding", "office_research", "automation")
_LEAN_CODING_TOOLS = {
    "list_directory", "search_text", "read_text", "read_files_batch", "code_intel",
    "git_status_diff", "plan_changes", "checkpoint_inspect", "edit_text", "apply_edits",
    "apply_change_plan", "run_checks", "run_command", "checkpoint_revert",
}
_CORE_TOOLS = {
    "list_directory", "directory_tree", "search_names", "search_text", "file_info",
    "read_text", "read_files_batch", "task_progress", "artifact_inspect", "memory_read", "memory_write",
}
_PROFILE_TOOLS = {
    "coding": {
        "file_outline", "read_file_chunk", "edit_text", "apply_edits", "write_text", "write_file_chunk",
        "create_directory", "copy_path", "move_path", "recycle_path", "run_local_task", "run_command",
        "run_checks", "plan_changes", "apply_change_plan", "checkpoint_inspect", "checkpoint_revert",
        "compare_files", "git_status_diff", "inspect_archive", "manage_archive", "query_sqlite",
        "background_job_control", "background_job_status", "system_diagnostics", "inspect_processes_ports",
        "subagent_dispatch", "subagent_status", "code_intel", "browser_inspect", "browser_act", "view_image",
    },
    "office_research": {
        "write_text", "edit_text", "create_directory", "copy_path", "move_path", "recycle_path",
        "read_document", "write_document", "office_export", "view_image", "read_clipboard", "write_clipboard",
        "compare_files", "inspect_archive", "manage_archive", "query_sqlite", "http_fetch", "http_download",
        "checkpoint_inspect", "checkpoint_revert",
    },
    "automation": {
        "write_text", "create_directory", "browser_inspect", "browser_act", "desktop_inspect", "desktop_act",
        "capture_screen", "view_image", "read_clipboard", "write_clipboard", "run_command",
        "background_job_control", "background_job_status", "inspect_processes_ports", "http_fetch", "http_download",
        "checkpoint_inspect", "checkpoint_revert",
    },
}

TOOL_ROUTING_TABLE = """| 任务或结果 | 工具与下一步 |
| --- | --- |
| 定位代码 | `search_text` → `code_intel` 查定义或引用 → `read_files_batch` 读命中行。 |
| 修改与验证 | 单文件用 `edit_text`。跨文件用 `plan_changes` → 核对 diff → `apply_change_plan`；可传 `verify_commands` 写后自动校验，失败时按需 `rollback_on_verify_failure=True` 完整回滚。 |
| 精简编程 lean_coding | 仅暴露 14 个核心工具（8 只读），覆盖定位、审查、批量修改、计划应用、校验与回滚；缺工具时由用户切换其他档位。 |
| 工作区作用域 | 用只读资源 `mcp://workspace/status` 查看 `active_workspace` / `narrowed`；沙箱仅由托盘或工作台 `/api/settings` 切换，0ms 生效且只收窄不扩权。 |
| 审查与回滚 | 核对写入结果的 `checkpoint_id` 和 `recoverable`，用 `checkpoint_inspect` 审查，再对可恢复文件调用 `checkpoint_revert`。 |
| 隔离编码 | `subagent_dispatch` 启动 worktree_code → `subagent_status` → review_worktree → apply_worktree 或 discard_worktree。 |
| 科研办公 office_research | `read_document` 按 next_row / next_page 分页 → `write_document` → 按需 `office_export` → `artifact_inspect(action="preview")` 验收。 |
| 网页与桌面 | 网页用 `browser_inspect` → `browser_act`，本机窗口用 `desktop_inspect` → `desktop_act`。 |
| 当前档缺工具 | 先查当前工具列表，选同档可用工具。需要完整能力时提示切换对应 Profile 并刷新列表。 |
| 计划过期 | 重跑 `plan_changes`，核对新的 diff、plan_id 和 expected_sha256 再应用。 |
| SHA 冲突 | 重读当前原件并对比差异，用最新 SHA 重新预演或审查 worktree。 |
| 检查失败 | 查看失败命令输出或 tool_statuses，修复后重跑该项，记录仍未通过或不可用的检查。 |
| 预览降级 | Office 返回 html_fallback 时用 `read_document` 核对结构。需要版式验收时用 `office_export` 生成 PDF。 |"""


async def tool_inventory_counts(mcp: FastMCP) -> dict[str, int]:
    tools = await mcp.list_tools()
    return {"tools": len(tools), "read_only": sum(1 for t in tools if t.annotations and t.annotations.read_only_hint)}


@dataclass
class PowerRuntime:
    jobs: BackgroundJobManager
    checkpoints: power_checkpoints.CheckpointManager
    plans: power_plans.PlanManager
    progress: power_plans.TaskProgressStore
    artifacts: power_artifacts.ArtifactRegistry
    browser: power_browser.BrowserManager
    desktop: power_desktop.DesktopAutomator
    subagents: power_subagents.SubagentManager
    memory: Any
    science_available: dict[str, Any]
    get_settings: Callable[[], dict[str, Any]]
    apply_settings: Callable[[dict[str, Any]], dict[str, Any]]
    set_event_sink: Callable[[Callable[[str, Any], None] | None], None]
    shutdown: Callable[..., None]

    def start(self, *args, **kwargs):
        return self.jobs.start(*args, **kwargs)

    def stop(self, *args, **kwargs):
        return self.jobs.stop(*args, **kwargs)

    def status(self, *args, **kwargs):
        return self.jobs.status(*args, **kwargs)

    def snapshot(self, *args, **kwargs):
        return self.jobs.snapshot(*args, **kwargs)

    def set_on_change(self, callback):
        return self.jobs.set_on_change(callback)


class _AgentMemory:
    _MAX_BYTES = 32 * 1024 * 1024

    def __init__(self, storage_dir: Path | None):
        self._lock = threading.Lock()
        self._notes: dict[str, dict] = {}
        self._directory = storage_dir.absolute() if storage_dir is not None else None

    @contextmanager
    def _private_path(self, *, create: bool = False):
        # Pin each directory without delete sharing until the read or replacement finishes.
        with ExitStack() as pins:
            for directory in (*reversed(self._directory.parents), self._directory):
                folder = _io_path(directory)
                if create and not os.path.lexists(folder):
                    folder.mkdir(exist_ok=True)
                try:
                    handle = win32file.CreateFile(
                        str(folder), FILE_READ_ATTRIBUTES | FILE_TRAVERSE,
                        win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE, None, win32con.OPEN_EXISTING,
                        win32con.FILE_FLAG_BACKUP_SEMANTICS | win32file.FILE_FLAG_OPEN_REPARSE_POINT, None,
                    )
                except pywintypes.error as exc:
                    raise ctypes.WinError(exc.winerror) from None
                pins.callback(handle.Close)
                _, info = _handle_details(int(handle))
                if info.attributes & REPARSE or not info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY or info.links > 1:
                    raise ToolError("Agent memory storage requires a plain directory.")
            yield _io_path(self._directory / "agent-memory.json")

    @staticmethod
    def _file_info(path: Path) -> os.stat_result:
        info = path.lstat()
        if info.st_file_attributes & REPARSE or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ToolError("Agent memory requires a regular, single-link file.")
        return info

    def _load(self) -> dict[str, dict]:
        if self._directory is None:
            return self._notes.copy()
        try:
            with self._private_path() as path:
                expected = self._file_info(path)
                with path.open("rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if not os.path.samestat(expected, opened) or opened.st_nlink != 1:
                        raise ToolError("The agent memory file changed while opening.")
                    if opened.st_size > self._MAX_BYTES:
                        raise ToolError("The agent-memory.json file exceeds the 32 MiB limit.")
                    source = stream.read(self._MAX_BYTES + 1)
            if len(source) > self._MAX_BYTES:
                raise ToolError("The agent-memory.json file exceeds the 32 MiB limit.")
            notes = json.loads(source)
            if not isinstance(notes, dict) or any(
                not isinstance(note, dict) or not isinstance(note.get("content"), str)
                or not isinstance(note.get("tags"), list) or not all(isinstance(tag, str) for tag in note["tags"])
                for note in notes.values()
            ):
                raise ValueError("Invalid memory note.")
            return notes
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError):
            raise ToolError("The agent-memory.json file could not be read.") from None

    def _save(self, notes: dict[str, dict]) -> None:
        data = json.dumps(notes, ensure_ascii=False, indent=2).encode("utf-8")
        if len(data) > self._MAX_BYTES:
            raise ToolError("The agent-memory.json file exceeds the 32 MiB limit.")
        with self._private_path(create=True) as path:
            fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".agent-memory-")
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                    staged = os.fstat(stream.fileno())
                if not os.path.samestat(staged, self._file_info(Path(temporary))):
                    raise ToolError("The staged agent memory file changed before saving.")
                with suppress(FileNotFoundError):
                    self._file_info(path)
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)

    def read(self, query: str | None, tag: str | None, key: str | None) -> dict:
        query = query.casefold() if query is not None else None
        tag = tag.casefold() if tag is not None else None
        with self._lock:
            entries = [
                note for name, note in self._load().items()
                if (key is None or name == key)
                and (tag is None or any(value.casefold() == tag for value in note["tags"]))
                and (query is None or any(query in value.casefold() for value in (name, note["content"], *note["tags"])))
            ]
        result = {"entries": entries, "total": len(entries)}
        if key is not None:
            result["entry"] = entries[0] if entries else None
        return result

    def write(self, action: str, key: str, content: str, tags: list[str] | None) -> dict:
        if not key.strip() or len(key) > 120:
            raise ToolError("A memory key must contain 1 to 120 characters.")
        if action == "upsert" and len(content) > 16_000:
            raise ToolError("Memory note content must be at most 16,000 characters.")
        labels = list(dict.fromkeys(tags or []))
        if action == "upsert" and (len(labels) > 50 or any(len(label) > 120 for label in labels)):
            raise ToolError("Use at most 50 tags of up to 120 characters each.")
        with self._lock:
            notes = self._load()
            if action == "delete":
                if notes.pop(key, None) is None:
                    return {"ok": True, "action": action, "key": key, "deleted": False}
            else:
                if key not in notes and len(notes) >= 200:
                    raise ToolError("Agent memory holds at most 200 notes.")
                notes[key] = {"key": key, "content": content, "tags": labels,
                              "updated_at": datetime.now(timezone.utc).isoformat()}

            if self._directory is None:
                self._notes = notes
            else:
                try:
                    self._save(notes)
                except (OSError, UnicodeError):
                    raise ToolError("The agent-memory.json file could not be saved.") from None
            return {"ok": True, "action": action, "key": key,
                    **({"deleted": True} if action == "delete" else {"entry": notes[key]})}


def register_power_tools(
    mcp: FastMCP, files: ScopedFiles, *, storage_dir: Path | None = None, jobs: BackgroundJobManager | None = None,
) -> PowerRuntime:
    """Register scoped v2.0 tools and return their shared runtime."""
    if jobs is None:
        jobs = BackgroundJobManager()
    temp_dir = None
    if storage_dir is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="gemini-mcp-runtime-")
        effective_storage = Path(temp_dir.name)
    else:
        effective_storage = Path(storage_dir).absolute()
    effective_storage.mkdir(parents=True, exist_ok=True)

    event_sink: Callable[[str, Any], None] | None = None

    def forward_event(kind: str, payload: dict) -> None:
        callback = event_sink
        if callback is not None:
            with suppress(Exception):
                callback(kind, payload)

    checkpoints = power_checkpoints.CheckpointManager(effective_storage, files, on_event=forward_event)
    plans = power_plans.PlanManager(files, checkpoints, on_event=forward_event)
    progress = power_plans.TaskProgressStore(on_event=forward_event)
    artifacts = power_artifacts.ArtifactRegistry(
        None if storage_dir is None else effective_storage, files, on_event=forward_event,
    )
    browser = power_browser.BrowserManager(effective_storage, on_event=forward_event)
    desktop = power_desktop.DesktopAutomator(effective_storage, on_event=forward_event)
    subagents = power_subagents.SubagentManager(effective_storage, files, on_event=forward_event, checkpoints=checkpoints)
    memory = _AgentMemory(None if storage_dir is None else effective_storage)
    science_available = power_science.has_science_software()

    current_profile = "all"
    settings_path = effective_storage / "hud-settings.json" if storage_dir is not None else None
    if settings_path is not None and settings_path.exists():
        try:
            stored = json.loads(settings_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as error:
            raise ToolError("Could not read hud-settings.json.") from error
        if not isinstance(stored, dict):
            raise ToolError("hud-settings.json must contain an object.")
        if "tool_profile" in stored:
            if stored["tool_profile"] not in TOOL_PROFILES:
                raise ToolError("hud-settings.json contains an invalid tool_profile.")
            current_profile = stored["tool_profile"]
        if "desktop_enabled" in stored:
            if type(stored["desktop_enabled"]) is not bool:
                raise ToolError("hud-settings.json contains an invalid desktop_enabled value.")
            desktop.set_enabled(stored["desktop_enabled"])
        if "active_workspace" in stored:
            try:
                files.set_active_workspace(stored["active_workspace"])
            except ToolError:
                files.set_active_workspace(None)

    settings_lock = threading.RLock()
    allowed_profiles = {name: _CORE_TOOLS | extra for name, extra in _PROFILE_TOOLS.items()}
    allowed_profiles["lean_coding"] = set(_LEAN_CODING_TOOLS)
    if science_available.get("available"):
        allowed_profiles["office_research"].add("science_connector")

    def get_settings() -> dict[str, Any]:
        with settings_lock:
            return {
                "tool_profile": current_profile,
                "desktop_enabled": desktop.is_enabled(),
                "active_workspace": files.get_active_workspace(),
                "science_available": bool(science_available.get("available")),
            }

    class ProfileFilter(Transform):
        async def list_tools(self, tools):
            allowed = allowed_profiles.get(current_profile)
            return tools if allowed is None else [tool for tool in tools if tool.name in allowed]

        async def get_tool(self, name, call_next, *, version=None):
            allowed = allowed_profiles.get(current_profile)
            if allowed is None or name in allowed:
                return await call_next(name, version=version)
            return None

    def persist_settings(settings: dict[str, Any]) -> None:
        if settings_path is None:
            return
        payload = json.dumps(
            {"tool_profile": settings["tool_profile"], "desktop_enabled": settings["desktop_enabled"],
             "active_workspace": settings["active_workspace"]},
            ensure_ascii=False, indent=2,
        ).encode("utf-8")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=effective_storage, prefix=".hud-settings-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, settings_path)
        except OSError as error:
            raise ToolError("Could not save hud-settings.json.") from error
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def apply_settings(updates: dict[str, Any]) -> dict[str, Any]:
        nonlocal current_profile
        if not isinstance(updates, dict):
            raise ToolError("Settings updates must be an object.")
        unknown = set(updates) - {"tool_profile", "desktop_enabled", "active_workspace"}
        if unknown:
            raise ToolError(f"Unknown settings: {', '.join(sorted(unknown))}")
        if "tool_profile" in updates and updates["tool_profile"] not in TOOL_PROFILES:
            raise ToolError(f"tool_profile must be one of: {', '.join(TOOL_PROFILES)}.")
        if "desktop_enabled" in updates and type(updates["desktop_enabled"]) is not bool:
            raise ToolError("desktop_enabled must be true or false.")
        with settings_lock:
            previous = get_settings()
            updated = {**previous, **updates}
            desktop_changed = updated["desktop_enabled"] != previous["desktop_enabled"]
            workspace_changed = updated["active_workspace"] != previous["active_workspace"]
            if workspace_changed:
                files.set_active_workspace(updated["active_workspace"])
                updated["active_workspace"] = files.get_active_workspace()
            if desktop_changed:
                desktop.set_enabled(updated["desktop_enabled"])
            try:
                persist_settings(updated)
            except Exception as error:
                if desktop_changed:
                    try:
                        desktop.set_enabled(previous["desktop_enabled"])
                    except Exception as rollback_error:
                        error.add_note(
                            f"Rollback of desktop_enabled also failed ({rollback_error}); "
                            "disk settings may differ from live state."
                        )
                if workspace_changed:
                    try:
                        files.set_active_workspace(previous["active_workspace"])
                    except Exception as rollback_error:
                        error.add_note(
                            f"Rollback of active_workspace also failed ({rollback_error}); "
                            "disk settings may differ from live state."
                        )
                raise
            # Both listing and dispatch see the same profile in one assignment.
            current_profile = updated["tool_profile"]
            forward_event("settings", {"settings": updated})
            return updated

    def set_event_sink(callback: Callable[[str, Any], None] | None) -> None:
        nonlocal event_sink
        if callback is not None and not callable(callback):
            raise TypeError("The event sink must be callable or None.")
        event_sink = callback

    def register_preview(raw_path: Any) -> None:
        if not isinstance(raw_path, (str, os.PathLike)):
            return
        path = Path(raw_path)
        if path.suffix.casefold() in _PREVIEW_SUFFIXES:
            with suppress(Exception):
                artifacts.register_path(path)

    def on_file_mutation(mutation: dict) -> dict | None:
        checkpoint = checkpoints.record_mutation(mutation)
        for change in mutation.get("changes") or []:
            if not isinstance(change, dict) or change.get("status") not in {"created", "modified"}:
                continue
            register_preview(change.get("abs_path"))
        return checkpoint

    shutdown_lock = threading.Lock()
    closed = False
    jobs_closed = False

    def shutdown(include_jobs: bool = True) -> None:
        nonlocal closed, jobs_closed, event_sink
        with shutdown_lock:
            if not closed:
                closed = True
                with suppress(Exception):
                    browser.shutdown()
                with suppress(Exception):
                    subagents.shutdown()
                if include_jobs and not jobs_closed:
                    jobs_closed = True
                    with suppress(Exception):
                        jobs.shutdown()
                with suppress(Exception):
                    files.set_mutation_hook(None)
                event_sink = None
                if temp_dir is not None:
                    with suppress(Exception):
                        temp_dir.cleanup()
            elif include_jobs and not jobs_closed:
                jobs_closed = True
                with suppress(Exception):
                    jobs.shutdown()

    files.set_mutation_hook(on_file_mutation)

    @mcp.tool(annotations=_READ)
    def read_document(
        path: str, sheet: str | None = None, start_page: int = 1, end_page: int = 15,
        start_row: int = 1, max_rows: int = 100,
    ) -> dict:
        """Read DOCX paragraphs, tables and comments, XLSX/CSV/TSV rows, PPTX slides and notes, or PDF text and metadata from an authorized path."""
        source = files.file_path(path)
        result = power_documents.read_document(source, sheet, start_page, end_page, start_row, max_rows, files=files)
        return {"path": files.display_path(source), **result}

    @mcp.tool(annotations=_DESTRUCTIVE)
    def write_document(
        path: str, title: str = "", blocks: list[dict] | None = None,
        sheets: list[dict] | None = None, slides: list[dict] | None = None, overwrite: bool = False,
    ) -> dict:
        """Write DOCX blocks, XLSX sheets, or native 16:9 PPTX slides with text, bullets, tables, images and notes."""
        return power_documents.write_document(files, path, title, blocks, sheets, slides, overwrite)

    @mcp.tool(annotations=_READ, output_schema=None)
    def view_image(
        path: str, archive_member: str | None = None, max_dimension: int = 2048, crop_box: list[int] | None = None,
    ) -> list:
        """View an authorized image file or archive member. Crop to [x, y, width, height] in original pixels before scaling to max_dimension."""
        return power_windows.view_image(files, path, archive_member, max_dimension, crop_box)

    @mcp.tool(annotations=_READ, output_schema=None)
    def capture_screen(monitor: int = 1, window_title: str | None = None, max_dimension: int = 1920) -> list:
        """Capture a visible Windows desktop, monitor 0 for all screens, or a window matched by title. Monitor 1 is primary."""
        return power_windows.capture_screen(monitor, window_title, max_dimension)

    @mcp.tool(annotations=_READ, output_schema=None)
    def read_clipboard(include_image: bool = True) -> dict | list:
        """Read Windows clipboard text, authorized file-drop paths or an image, if enabled."""
        return power_windows.read_clipboard(files, include_image)

    @mcp.tool(annotations=_WRITE)
    def write_clipboard(text: str) -> dict:
        """Copy text of up to 512 KiB to the Windows clipboard."""
        return power_windows.write_clipboard(text)

    @mcp.tool(annotations=_READ)
    def compare_files(left_path: str, right_path: str, context_lines: int = 3, max_files: int = 5000) -> dict:
        """Compare two authorized files by SHA-256 and UTF-8 diff, or sample up to max_files per directory tree. A truncated comparison reports only verified differences."""
        return power_files.compare_files(files, left_path, right_path, context_lines, max_files)

    @mcp.tool(annotations=_READ)
    def git_status_diff(
        repo_path: str = "", include_diff: bool = True, staged: bool = False, target_path: str | None = None, log_count: int = 8,
    ) -> dict:
        """Review Git status, recent commits, diff statistics and an optional staged or working-tree diff in an authorized checkout."""
        return power_files.git_status_diff(files, repo_path, include_diff, staged, target_path, log_count)

    @mcp.tool(annotations=_READ)
    def inspect_archive(path: str, pattern: str = "*", max_entries: int = 200) -> dict:
        """List matching member names, sizes and timestamps in an authorized ZIP, Office package, WHL or TAR archive."""
        return power_files.inspect_archive(files, path, pattern, max_entries)

    @mcp.tool(annotations=_DESTRUCTIVE)
    def manage_archive(
        action: Literal["create", "extract"], archive_path: str, target_path: str,
        format: Literal["zip", "tar.gz"] = "zip", exclude_dev_dirs: bool = True,
    ) -> dict:
        """Create a ZIP or TAR.GZ from an authorized path, or extract an archive without replacing existing files."""
        return power_files.manage_archive(files, action, archive_path, target_path, format, exclude_dev_dirs)

    @mcp.tool(annotations=_READ)
    def query_sqlite(db_path: str, sql: str | None = None, params: list[Any] | None = None, max_rows: int = 100) -> dict:
        """Inspect an authorized SQLite database schema or execute a single read-only, parameterized query."""
        return power_files.query_sqlite(files, db_path, sql, params, max_rows)

    @mcp.tool(annotations=_DESTRUCTIVE)
    def background_job_control(
        action: Literal["start", "stop"], command: str | None = None, job_id: str | None = None, cwd: str | None = None,
        shell: Literal["powershell", "cmd"] = "powershell",
    ) -> dict:
        """Start a background shell command in an authorized directory or stop a job and its Windows process tree."""
        if action == "stop":
            if not job_id:
                raise ToolError("Provide the job_id to stop.")
            return jobs.stop(job_id)
        path = files.resolve(cwd or "", allow_root=True)
        files.checked_directory(path)
        return jobs.start(command or "", path, shell)

    @mcp.tool(annotations=_READ)
    async def background_job_status(job_id: str | None = None, wait_seconds: float = 0.0, tail_chars: int = 8000) -> dict:
        """List background jobs or read a job's status and UTF-8 output tails, optionally waiting up to 25 seconds."""
        deadline = asyncio.get_running_loop().time() + min(max(wait_seconds, 0.0), 25.0)
        result = jobs.status(job_id, tail_chars)
        while job_id and result["status"] in ("running", "stopping"):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(remaining, 0.1))
            result = jobs.status(job_id, tail_chars)
        return result

    @mcp.tool(annotations=_READ)
    def system_diagnostics() -> dict:
        """Report Windows version, architecture, CPU count, physical memory, authorized drive usage, monitors and CLI versions."""
        return power_windows.system_diagnostics(files)

    @mcp.tool(annotations=_READ)
    def inspect_processes_ports(
        mode: Literal["ports", "processes", "both"] = "both", port: int | None = None,
        name_filter: str | None = None, limit: int = 40,
    ) -> dict:
        """List local listening or bound ports and process names or memory usage without exposing command lines."""
        return power_windows.inspect_processes_ports(mode, port, name_filter, limit)

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    def http_fetch(
        url: str, method: Literal["GET", "HEAD"] = "GET", headers: dict[str, str] | None = None,
        extract_text: bool = True, max_chars: int = 24000, timeout_seconds: int = 20,
    ) -> dict:
        """Fetch a public HTTP or HTTPS URL with bounded output and validated public addresses on each redirect."""
        return power_http.http_fetch(url, method, headers, extract_text, max_chars, timeout_seconds)

    @mcp.tool(annotations={"destructiveHint": False, "openWorldHint": True})
    def http_download(
        url: str, destination_path: str, overwrite: bool = False, max_mb: int = 50,
        timeout_seconds: int = 60, headers: dict[str, str] | None = None,
    ) -> dict:
        """Stream a public HTTP or HTTPS file to an authorized path and return its SHA-256. Each redirect is checked and pinned to a public IP. max_mb accepts 1 to 200 MiB."""
        return power_http.http_download(files, url, destination_path, overwrite, max_mb, timeout_seconds, headers)

    @mcp.tool(annotations=_READ)
    def memory_read(query: str | None = None, tag: str | None = None, key: str | None = None) -> dict:
        """Read saved agent notes by exact key, tag, or case-insensitive substring."""
        return memory.read(query, tag, key)

    @mcp.tool(annotations=_WRITE)
    def memory_write(
        action: Literal["upsert", "delete"], key: str, content: str = "", tags: list[str] | None = None,
    ) -> dict:
        """Save, update or delete a named agent memory note."""
        return memory.write(action, key, content, tags)

    @mcp.tool(annotations=_READ)
    def checkpoint_inspect(
        action: Literal["list", "show"] = "list", checkpoint_id: str | None = None,
        path: str | None = None, limit: int = 30,
    ) -> dict:
        """List automatic file snapshots or show one checkpoint's diff and side-by-side changes."""
        return checkpoints.inspect(action, checkpoint_id, path, limit)

    @mcp.tool(annotations=_DESTRUCTIVE)
    def checkpoint_revert(
        checkpoint_id: str, paths: list[str] | None = None, dry_run: bool = False, force: bool = False,
    ) -> dict:
        """Revert selected files to a checkpoint, optionally previewing or forcing a conflicting restore."""
        return checkpoints.revert(checkpoint_id, paths, dry_run, force)

    @mcp.tool(annotations=_READ)
    def plan_changes(operations: list[dict], title: str = "") -> dict:
        """Preview write, edit, or recycle operations as a hashed multi-file change plan."""
        return plans.plan_changes(operations, title)

    @mcp.tool(annotations=_DESTRUCTIVE)
    def apply_change_plan(
        plan_id: str, expected_sha256: str,
        verify_commands: list[dict] | None = None,
        verify_shell: Literal["powershell", "cmd"] = "powershell",
        verify_timeout_sec: int = 60,
        rollback_on_verify_failure: bool = False,
    ) -> dict:
        """Atomically apply a confirmed change plan, optionally verify it and roll back on failure."""
        result = plans.apply_change_plan(
            plan_id, expected_sha256, verify_commands, verify_shell,
            verify_timeout_sec, rollback_on_verify_failure,
        )
        for item in result.get("results") or []:
            if isinstance(item, dict) and item.get("op") != "recycle":
                register_preview(item.get("abs_path"))
        return result

    @mcp.tool(annotations={"destructiveHint": True, "openWorldHint": True})
    def run_checks(
        commands: list[dict], shell: Literal["powershell", "cmd"] = "powershell", timeout_sec: int = 60,
    ) -> dict:
        """Run up to eight authorized shell checks concurrently and return bounded results."""
        return power_plans.run_checks(files, commands, shell, timeout_sec)

    @mcp.tool(annotations=_READ)
    def task_progress(focus: str = "", steps: list[dict] | None = None) -> dict:
        """Publish a concise task focus and step checklist for the current conversation."""
        conv_id = (power_checkpoints.CURRENT_CALL_CONTEXT.get() or {}).get("conv_id")
        return progress.update(focus=focus, steps=steps, conv_id=conv_id)

    @mcp.tool(annotations=_READ)
    async def artifact_inspect(
        action: Literal["list", "preview"] = "list", path: str | None = None,
        artifact_id: str | None = None, title: str = "",
    ) -> dict:
        """List registered deliverables or focus a path or artifact for live preview."""
        return await asyncio.to_thread(artifacts.inspect, action, path, artifact_id, title)

    @mcp.tool(annotations=_WRITE)
    def office_export(
        source_path: str, destination_path: str, format: Literal["pdf"] = "pdf",
        overwrite: bool = False, timeout_sec: int = 90,
    ) -> dict:
        """Export an authorized DOCX, XLSX, or PPTX file to PDF."""
        return power_artifacts.office_export(files, source_path, destination_path, format, overwrite, timeout_sec)

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True}, output_schema=None)
    def browser_inspect(
        action: Literal["open_snapshot", "snapshot", "console_network", "screenshot", "status"] = "status",
        url: str | None = None, session_id: str = "default", headless: bool = True,
        wait_ms: int = 800, full_page: bool = False,
    ) -> dict | list:
        """Inspect an isolated browser session, page snapshot, console, network, or screenshot."""
        return browser.inspect(action, url, session_id, headless, wait_ms, full_page)

    @mcp.tool(annotations={"destructiveHint": False, "openWorldHint": True})
    def browser_act(
        action: Literal["click", "type", "press", "select", "scroll", "close"], session_id: str = "default",
        ref: str | None = None, selector: str | None = None, text: str | None = None,
        key: str | None = None, submit: bool = False,
    ) -> dict:
        """Interact with an isolated browser session by element reference or CSS selector."""
        result = browser.act(action, session_id, ref, selector, text, key, submit)
        if action == "close":
            forward_event("browser_closed", result)
        return result

    @mcp.tool(annotations={"destructiveHint": True, "openWorldHint": True})
    def subagent_dispatch(
        action: Literal["start", "cancel", "review_worktree", "apply_worktree", "discard_worktree"] = "start",
        agent: Literal["codex", "stepcode"] = "codex", prompt: str = "", cwd: str = "",
        mode: Literal["ask", "review", "worktree_code"] = "ask", subagent_id: str | None = None,
        files_context: list[str] | None = None, model: str | None = None, reasoning_effort: str | None = None,
    ) -> dict:
        """Start or cancel a local subagent, or review, apply or discard its isolated worktree."""
        return subagents.dispatch(
            action, agent, prompt, cwd, mode, subagent_id, files_context, model, reasoning_effort,
        )

    @mcp.tool(annotations=_READ)
    async def subagent_status(
        subagent_id: str | None = None, wait_seconds: float = 0.0, tail_chars: int = 8000,
    ) -> dict:
        """List subagents or poll one without blocking the event loop."""
        return await asyncio.to_thread(subagents.status, subagent_id, wait_seconds, tail_chars)

    @mcp.tool(annotations=_READ)
    def code_intel(
        action: Literal["definition", "references", "diagnostics"], path: str = "",
        symbol: str | None = None, line: int | None = None, repo_path: str = "",
    ) -> dict:
        """Find definitions, references, or static diagnostics in authorized source code."""
        return power_code_intel.code_intel(files, action, path, symbol, line, repo_path)

    def desktop_session() -> str:
        headers = get_http_headers()
        context = power_checkpoints.CURRENT_CALL_CONTEXT.get() or {}
        return (headers.get("mcp-session-id") or headers.get("x-conversation-id")
                or headers.get("x-gemini-conversation-id") or context.get("conv_id") or "local")

    @mcp.tool(annotations=_READ)
    def desktop_inspect(
        action: Literal["windows", "snapshot"] = "windows", window_title: str | None = None,
        hwnd: int | None = None, max_nodes: int = 150,
    ) -> dict:
        """List safe desktop windows or inspect a window's UI Automation controls."""
        return desktop.inspect(action, window_title, hwnd, max_nodes, session_id=desktop_session())

    @mcp.tool(annotations=_DESTRUCTIVE)
    def desktop_act(
        action: Literal["invoke", "click", "set_text", "send_keys", "focus"],
        hwnd: int | None = None, window_title: str | None = None, ref: str | None = None,
        control_name: str | None = None, control_type: str | None = None,
        text: str | None = None, keys: str | None = None,
    ) -> dict:
        """Invoke, click, fill, send keys to, or focus an authorized desktop control."""
        return desktop.act(action, hwnd, window_title, ref, control_name, control_type, text, keys, session_id=desktop_session())

    if science_available.get("available") is True:
        @mcp.tool(annotations=_WRITE)
        def science_connector(
            app: Literal["origin", "aspen"], action: Literal["probe", "inspect", "export_graphs", "run_summary"],
            path: str = "", output_dir: str | None = None, graph_format: Literal["png", "pdf", "svg"] = "png",
            timeout_sec: int = 180,
        ) -> dict:
            """Inspect Origin or Aspen projects, export graphs, or run a summary."""
            return power_science.science_connector(
                files, app, action, path, output_dir, graph_format, timeout_sec,
            )

    @mcp.resource("mcp://workspace/status")
    def workspace_status() -> str:
        """Return a compact JSON snapshot of workspace, settings, jobs, and deliverables."""
        active_jobs = [job for job in jobs.snapshot() if job.get("status") in {"running", "stopping"}]
        payload = {
            **files.effective_scope(),
            "multi_root": bool(files.multi_root),
            "settings": get_settings(),
            "active_jobs": active_jobs,
            "artifacts_count": len(artifacts.snapshot()),
            "checkpoints_count": checkpoints.inspect(limit=100)["count"],
        }
        return json.dumps(payload, ensure_ascii=False)

    @mcp.resource("mcp://memory/notes")
    def memory_notes() -> str:
        """Return all saved agent memory notes as JSON."""
        return json.dumps(memory.read(None, None, None), ensure_ascii=False)

    @mcp.prompt
    def deep_code_review(repo_path: str = "") -> str:
        """Guide a thorough, evidence-based code review."""
        return f"Review {repo_path or 'the default workspace'}. Cite file/line evidence and validation results.\n{TOOL_ROUTING_TABLE}"

    @mcp.prompt
    def autonomous_bugfix(issue: str, repo_path: str = "") -> str:
        """Guide a controlled reproduce, plan, fix, and verify workflow."""
        return f"Fix {issue} in {repo_path or 'the default workspace'}. Verify the change and report checks.\n{TOOL_ROUTING_TABLE}"

    @mcp.prompt
    def deliverable_report(topic: str, output_path: str = "") -> str:
        """Guide creation and preview of a polished deliverable."""
        return f"Create a deliverable about {topic} at {output_path or 'an authorized path'}. Report its preview mode.\n{TOOL_ROUTING_TABLE}"

    runtime = PowerRuntime(
        jobs=jobs,
        checkpoints=checkpoints,
        plans=plans,
        progress=progress,
        artifacts=artifacts,
        browser=browser,
        desktop=desktop,
        subagents=subagents,
        memory=memory,
        science_available=science_available,
        get_settings=get_settings,
        apply_settings=apply_settings,
        set_event_sink=set_event_sink,
        shutdown=shutdown,
    )
    mcp.add_transform(ProfileFilter())
    return runtime
