import asyncio
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

import power_documents
import power_files
import power_http
import power_windows
from drive_files import ScopedFiles
from power_jobs import BackgroundJobManager


_READ = {"readOnlyHint": True, "openWorldHint": False}
_WRITE = {"destructiveHint": False, "openWorldHint": False}
_DESTRUCTIVE = {"destructiveHint": True, "openWorldHint": False}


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
) -> BackgroundJobManager:
    """Register scoped document, desktop, developer, network, and memory tools."""
    if jobs is None:
        jobs = BackgroundJobManager()
    memory = _AgentMemory(storage_dir)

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
        sheets: list[dict] | None = None, overwrite: bool = False,
    ) -> dict:
        """Write a DOCX from a title and heading, paragraph, bullet, table or image blocks, or an XLSX from named sheets with headers, rows, formulas, freeze_header and auto_filter. PNG and JPEG image blocks use an authorized path."""
        return power_documents.write_document(files, path, title, blocks, sheets, overwrite)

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

    return jobs
