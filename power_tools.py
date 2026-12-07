import asyncio
import json
import os
import tempfile
import threading
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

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
from drive_files import ScopedFiles
from power_jobs import BackgroundJobManager


_READ = {"readOnlyHint": True, "openWorldHint": False}
_WRITE = {"destructiveHint": False, "openWorldHint": False}
_DESTRUCTIVE = {"destructiveHint": True, "openWorldHint": False}
_PREVIEW_SUFFIXES = {
    ".html", ".htm", ".md", ".mmd", ".mermaid", ".svg", ".tex", ".pdf",
    ".docx", ".xlsx", ".pptx", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
}
TOOL_PROFILES = ("all", "coding", "office_research", "automation")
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
    },
}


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
    def __init__(self, storage_dir: Path | None):
        self._lock = threading.Lock()
        self._notes: dict[str, dict] = {}
        self._directory = storage_dir.absolute() if storage_dir is not None else None
        # The service chooses this directory. Tool arguments can only select note keys and tags.
        self._storage = ScopedFiles(self._directory.parent) if self._directory is not None else None

    def _path(self, *, create: bool = False) -> Path | None:
        if self._storage is None:
            return None
        directory = self._storage.resolve_with_parents(str(self._directory))
        if not directory.exists():
            if not create:
                return None
            directory.mkdir()
        self._storage.checked_directory(directory)
        return self._storage.resolve_with_parents(str(directory / "agent-memory.json"))

    def _load(self) -> dict[str, dict]:
        if self._storage is None:
            return self._notes.copy()
        path = self._path()
        if path is None or not path.exists():
            return {}
        try:
            stored = self._storage.file_path(str(path))
            with stored.open("rb") as stream:
                source = stream.read(32 * 1024 * 1024 + 1)
            if len(source) > 32 * 1024 * 1024:
                raise ValueError("Memory file exceeds its size limit.")
            notes = json.loads(source)
            if not isinstance(notes, dict) or any(
                not isinstance(note, dict) or not isinstance(note.get("content"), str)
                or not isinstance(note.get("tags"), list) or not all(isinstance(tag, str) for tag in note["tags"])
                for note in notes.values()
            ):
                raise ValueError("Invalid memory note.")
            return notes
        except (OSError, ValueError, RecursionError):
            raise ToolError("The agent-memory.json file could not be read.") from None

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

            if self._storage is None:
                self._notes = notes
            else:
                try:
                    destination = self._path(create=True)
                    content_bytes = json.dumps(notes, ensure_ascii=False, indent=2).encode("utf-8")
                    self._storage._atomic_write_bytes(destination, content_bytes, replace_existing=True)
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
    subagents = power_subagents.SubagentManager(effective_storage, files, on_event=forward_event)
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

    def get_settings() -> dict[str, Any]:
        return {
            "tool_profile": current_profile,
            "desktop_enabled": desktop.is_enabled(),
            "science_available": bool(science_available.get("available")),
        }

    def apply_tool_profile(profile: str) -> None:
        if profile == "all":
            mcp.disable(components={"tool"})
            mcp.enable(components={"tool"})
            return
        allowed = set(_CORE_TOOLS) | set(_PROFILE_TOOLS[profile])
        if profile == "office_research" and science_available.get("available") is True:
            allowed.add("science_connector")
        mcp.disable(components={"tool"})
        mcp.enable(names=allowed, components={"tool"})

    def persist_settings(settings: dict[str, Any]) -> None:
        if settings_path is None:
            return
        payload = json.dumps(
            {"tool_profile": settings["tool_profile"], "desktop_enabled": settings["desktop_enabled"]},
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
        unknown = set(updates) - {"tool_profile", "desktop_enabled"}
        if unknown:
            raise ToolError(f"Unknown settings: {', '.join(sorted(unknown))}")
        if "tool_profile" in updates and updates["tool_profile"] not in TOOL_PROFILES:
            raise ToolError(f"tool_profile must be one of: {', '.join(TOOL_PROFILES)}.")
        if "desktop_enabled" in updates and type(updates["desktop_enabled"]) is not bool:
            raise ToolError("desktop_enabled must be true or false.")
        updated = get_settings()
        if "tool_profile" in updates:
            current_profile = updates["tool_profile"]
            updated["tool_profile"] = current_profile
        if "desktop_enabled" in updates:
            desktop.set_enabled(updates["desktop_enabled"])
            updated["desktop_enabled"] = updates["desktop_enabled"]
        apply_tool_profile(current_profile)
        persist_settings(updated)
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

    def on_file_mutation(mutation: dict) -> None:
        checkpoints.record_mutation(mutation)
        for change in mutation.get("changes") or []:
            if not isinstance(change, dict) or change.get("status") not in {"created", "modified"}:
                continue
            register_preview(change.get("abs_path"))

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
        result = power_documents.read_document(source, sheet, start_page, end_page, start_row, max_rows)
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
    def apply_change_plan(plan_id: str, expected_sha256: str) -> dict:
        """Atomically apply a confirmed change plan and refresh previews for its deliverables."""
        result = plans.apply_change_plan(plan_id, expected_sha256)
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
    def artifact_inspect(
        action: Literal["list", "preview"] = "list", path: str | None = None,
        artifact_id: str | None = None, title: str = "",
    ) -> dict:
        """List registered deliverables or focus a path or artifact for live preview."""
        return artifacts.inspect(action, path, artifact_id, title)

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
        action: Literal["start", "cancel", "apply_worktree"] = "start",
        agent: Literal["codex", "stepcode"] = "codex", prompt: str = "", cwd: str = "",
        mode: Literal["ask", "review", "worktree_code"] = "ask", subagent_id: str | None = None,
        files_context: list[str] | None = None, model: str | None = None, reasoning_effort: str | None = None,
    ) -> dict:
        """Start, cancel, or apply an isolated local Codex or StepCode subagent."""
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

    @mcp.tool(annotations=_READ)
    def desktop_inspect(
        action: Literal["windows", "snapshot"] = "windows", window_title: str | None = None,
        hwnd: int | None = None, max_nodes: int = 150,
    ) -> dict:
        """List safe desktop windows or inspect a window's UI Automation controls."""
        return desktop.inspect(action, window_title, hwnd, max_nodes)

    @mcp.tool(annotations=_DESTRUCTIVE)
    def desktop_act(
        action: Literal["invoke", "click", "set_text", "send_keys", "focus"],
        hwnd: int | None = None, window_title: str | None = None, ref: str | None = None,
        control_name: str | None = None, control_type: str | None = None,
        text: str | None = None, keys: str | None = None,
    ) -> dict:
        """Invoke, click, fill, send keys to, or focus an authorized desktop control."""
        return desktop.act(action, hwnd, window_title, ref, control_name, control_type, text, keys)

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
            "default_root": str(files.root),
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
        return (
            f"Review the repository at {repo_path or 'the default workspace'}. "
            "Use task_progress to track the review, search_text and code_intel to map definitions and references, "
            "then inspect relevant files. Report concrete correctness, security, regression, and test gaps with file/line evidence. "
            "Use run_checks for focused validation and plan_changes before proposing multi-file fixes."
        )

    @mcp.prompt
    def autonomous_bugfix(issue: str, repo_path: str = "") -> str:
        """Guide a controlled reproduce, plan, fix, and verify workflow."""
        return (
            f"Fix this issue in {repo_path or 'the default workspace'}: {issue}\n"
            "Track steps with task_progress. Reproduce and locate code with search_text and code_intel. "
            "Use plan_changes to preview the smallest multi-file fix, then apply_change_plan once with its expected_sha256. "
            "Validate with run_checks; use browser_inspect/browser_act for UI bugs. "
            "Use checkpoint_inspect/checkpoint_revert if rollback is needed, and summarize verified results."
        )

    @mcp.prompt
    def deliverable_report(topic: str, output_path: str = "") -> str:
        """Guide creation and preview of a polished deliverable."""
        return (
            f"Create a deliverable about {topic} at {output_path or 'an appropriate authorized path'}. "
            "Use task_progress for milestones. Create DOCX, XLSX, or PPTX with write_document and optionally office_export; "
            "HTML, Markdown, SVG, and Mermaid files are also supported. "
            "Use artifact_inspect(action='preview') to verify the final rendering, then report the path and validation outcome."
        )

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
    apply_tool_profile(current_profile)
    return runtime
