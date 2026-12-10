import copy
import difflib
import hashlib
import json
import os
import shutil
import stat
import tempfile
import time
import uuid
import win32event
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal

from fastmcp.exceptions import ToolError
from send2trash.win.modern import send2trash

from drive_files import MUTATION_BYTES_LIMIT, ScopedFiles, _canonical_path, _io_path, _norm_prefix


MAX_SNAPSHOTS = 100
MAX_BLOB_BYTES = 256 * 1024 * 1024
MAX_DIFF_CHARS = 128 * 1024
MAX_DIFF_READ_BYTES = 1024 * 1024
MAX_SIDE_BY_SIDE_ROWS = 4000

CURRENT_CALL_CONTEXT: ContextVar[dict | None] = ContextVar("gemini_mcp_call_context", default=None)


@contextmanager
def bind_call_context(call_id, conv_id=None, turn_index=None, tool_name=""):
    context = {
        "call_id": str(call_id) if call_id is not None else "",
        "conv_id": str(conv_id) if conv_id is not None else None,
        "turn_index": turn_index,
        "tool_name": str(tool_name or ""),
    }
    token = CURRENT_CALL_CONTEXT.set(context)
    try:
        yield dict(context)
    finally:
        CURRENT_CALL_CONTEXT.reset(token)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_revert_options(paths, dry_run, force) -> None:
    if paths is not None and (not isinstance(paths, list) or not paths or
                              any(not isinstance(path, str) or not path.strip() for path in paths)):
        raise ToolError("paths must be null or a non-empty list of non-empty path strings.")
    if type(dry_run) is not bool or type(force) is not bool:
        raise ToolError("dry_run and force must be JSON booleans.")


def _recovery(entry: dict) -> tuple[str, str | None]:
    if entry.get("status") != "created" and not entry.get("before_blob"):
        if entry.get("missing_before_blob"):
            return "none", "The indexed earlier-content blob is missing."
        reason = "Earlier content exceeds 16 MiB." if entry.get("oversize") else "Earlier content is unavailable."
        return "none", reason
    if entry.get("status") != "deleted" and not entry.get("after_sha256"):
        return "partial", "The saved content hash is unavailable for conflict checking."
    return "full", None


def _snapshot_recovery(entries: list[dict], directory_change: bool = False) -> dict:
    recovery = [_recovery(entry) for entry in entries]
    states = {state for state, _ in recovery}
    reasons = dict.fromkeys(reason for _, reason in recovery if reason)
    if directory_change:
        states.add("none")
        reasons["Only file contents are recorded; directory layout is not restored."] = None
    return {"recoverable": "partial" if len(states) > 1 else next(iter(states), "none"),
            "reason": " ".join(reasons) or None}


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".checkpoint-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


def _read_prefix(path: Path, limit: int) -> tuple[bytes, bool]:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    return data[:limit], len(data) > limit


def _text_or_none(data: bytes | None) -> str | None:
    if data is None:
        return None
    if b"\x00" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _line_stats(before: bytes | None, after: bytes | None) -> tuple[int, int, bool]:
    before_text = _text_or_none(before)
    after_text = _text_or_none(after)
    if before is not None and before_text is None:
        return 0, 0, True
    if after is not None and after_text is None:
        return 0, 0, True
    left = before_text.splitlines() if before_text is not None else []
    right = after_text.splitlines() if after_text is not None else []
    if before is None:
        return len(right), 0, False
    if after is None:
        return 0, len(left), False
    added = removed = 0
    matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    return added, removed, False


def build_unified_diff(
    display_path: str, before: bytes | None, after: bytes | None, limit: int = MAX_DIFF_CHARS,
) -> tuple[str, bool]:
    before_text = _text_or_none(before)
    after_text = _text_or_none(after)
    if (before is not None and before_text is None) or (after is not None and after_text is None):
        return "Binary files differ\n", False
    left = before_text.splitlines() if before_text is not None else []
    right = after_text.splitlines() if after_text is not None else []
    output: list[str] = []
    size = 0
    truncated = False
    for line in difflib.unified_diff(
        left, right, fromfile=f"a/{display_path}", tofile=f"b/{display_path}", lineterm="", n=2,
    ):
        chunk = line + "\n"
        if size + len(chunk) > limit:
            output.append("\n... [diff truncated]\n")
            truncated = True
            break
        output.append(chunk)
        size += len(chunk)
    return "".join(output), truncated


def build_side_by_side(
    before: bytes | None, after: bytes | None, max_rows: int = MAX_SIDE_BY_SIDE_ROWS,
) -> tuple[list[dict], bool]:
    before_text = _text_or_none(before)
    after_text = _text_or_none(after)
    if (before is not None and before_text is None) or (after is not None and after_text is None):
        return [], False
    left = before_text.splitlines() if before_text is not None else []
    right = after_text.splitlines() if after_text is not None else []
    rows: list[dict] = []
    truncated = False
    matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        pairs = max(i2 - i1, j2 - j1)
        for offset in range(pairs):
            if len(rows) >= max_rows:
                truncated = True
                break
            li = i1 + offset if offset < i2 - i1 else None
            rj = j1 + offset if offset < j2 - j1 else None
            kind = "equal" if tag == "equal" else "added" if li is None else "removed" if rj is None else "modified"
            rows.append({
                "kind": kind,
                "left": left[li] if li is not None else None,
                "right": right[rj] if rj is not None else None,
                "left_line": li + 1 if li is not None else None,
                "right_line": rj + 1 if rj is not None else None,
            })
        if truncated:
            break
    return rows, truncated


class CheckpointManager:
    def __init__(
        self,
        storage_dir: Path,
        files: ScopedFiles,
        on_event: Callable[[str, dict], None] | None = None,
    ):
        self.storage_dir = Path(storage_dir).absolute()
        self.root = self.storage_dir / "checkpoints"
        self.blobs_dir = self.root / "blobs"
        self.index_path = self.root / "index.json"
        self.files = files
        self.on_event = on_event
        # A second server using the same index must not collect another writer's new blobs.
        key = hashlib.sha256(_norm_prefix(self.index_path).encode("utf-8")).hexdigest()
        self._mutex = win32event.CreateMutex(None, False, "Local\\GeminiLocalMcp-checkpoints-" + key)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        with self._transaction():
            if not self.index_path.exists():
                self._write_index_unlocked([])

    @contextmanager
    def _transaction(self):
        win32event.WaitForSingleObject(self._mutex, win32event.INFINITE)
        try:
            yield
        finally:
            win32event.ReleaseMutex(self._mutex)

    def _read_index_unlocked(self) -> list[dict]:
        try:
            payload = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ToolError(f"Could not read checkpoint index: {exc}") from None
        snapshots = payload.get("snapshots") if isinstance(payload, dict) else None
        if not isinstance(snapshots, list):
            raise ToolError("The checkpoint index is invalid.")
        # Earlier releases could leave an index pointing at a blob already evicted.
        missing = {sha for sha in self._referenced_blobs(snapshots) if not self._blob_path(sha).is_file()}
        for snapshot in snapshots:
            for entry in snapshot["files"]:
                for side in ("before", "after"):
                    if entry.get(side + "_blob") in missing:
                        entry[side + "_blob"] = None
                        entry[side + "_available"] = False
                        entry["missing_" + side + "_blob"] = True
                entry["recoverable"], entry["reason"] = _recovery(entry)
            snapshot.update(_snapshot_recovery(snapshot["files"], snapshot.get("directory_change", False)))
        return snapshots

    def _write_index_unlocked(self, snapshots: list[dict]) -> None:
        payload = json.dumps(
            {"version": 1, "snapshots": snapshots}, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        _atomic_write(self.index_path, payload)

    def _blob_path(self, sha256: str) -> Path:
        if len(sha256) != 64 or any(char not in "0123456789abcdef" for char in sha256):
            raise ToolError("Invalid checkpoint blob identifier.")
        return self.blobs_dir / sha256[:2] / sha256

    def _store_blob_bytes_unlocked(self, data: bytes) -> str:
        sha256 = _sha256_bytes(data)
        destination = self._blob_path(sha256)
        if not destination.exists():
            _atomic_write(destination, data)
        return sha256

    def _store_blob_file_unlocked(self, source: Path) -> tuple[str, int]:
        destination_dir = self.blobs_dir
        destination_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        size = 0
        with tempfile.NamedTemporaryFile(dir=destination_dir, prefix=".blob-", delete=False) as output:
            temporary = Path(output.name)
            try:
                with self.files.open_checked(source) as stream:
                    while chunk := stream.read(1024 * 1024):
                        digest.update(chunk)
                        size += len(chunk)
                        if size > MAX_BLOB_BYTES:
                            raise ToolError("The checkpoint exceeds the blob storage quota.")
                        output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
                output.close()
                sha256 = digest.hexdigest()
                destination = self._blob_path(sha256)
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    temporary.unlink(missing_ok=True)
                else:
                    os.replace(temporary, destination)
                return sha256, size
            finally:
                with suppress(OSError):
                    output.close()
                temporary.unlink(missing_ok=True)

    def _blob_inventory_unlocked(self) -> dict[str, tuple[int, int, Path]]:
        inventory: dict[str, tuple[int, int, Path]] = {}
        for path in self.blobs_dir.glob("*/*"):
            if not path.is_file() or len(path.name) != 64:
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            inventory[path.name] = (info.st_size, info.st_mtime_ns, path)
        return inventory

    @staticmethod
    def _referenced_blobs(snapshots: list[dict]) -> set[str]:
        referenced: set[str] = set()
        for snapshot in snapshots:
            for entry in snapshot.get("files", []):
                for key in ("before_blob", "after_blob"):
                    sha256 = entry.get(key)
                    if isinstance(sha256, str):
                        referenced.add(sha256)
        return referenced

    def _commit_index_unlocked(self, snapshots: list[dict]) -> None:
        snapshots = snapshots[:MAX_SNAPSHOTS]
        inventory = self._blob_inventory_unlocked()
        while snapshots:
            referenced = self._referenced_blobs(snapshots)
            total = sum(inventory[sha][0] for sha in referenced if sha in inventory)
            if total <= MAX_BLOB_BYTES:
                break
            snapshots.pop()
        self._write_index_unlocked(snapshots)
        # A failed replace leaves the entire previous generation usable. Any new
        # orphan is collected here after the next successful commit.
        referenced = self._referenced_blobs(snapshots)
        for sha256, (_, _, path) in sorted(inventory.items(), key=lambda item: item[1][1]):
            if sha256 not in referenced:
                with suppress(OSError):
                    path.unlink()

    def _discard_checkpoint_unlocked(self, checkpoint_id: str) -> None:
        snapshots = [item for item in self._read_index_unlocked() if item.get("checkpoint_id") != checkpoint_id]
        self._commit_index_unlocked(snapshots)

    def _emit(self, event: str, payload: dict) -> None:
        if self.on_event is None:
            return
        with suppress(Exception):
            self.on_event(event, copy.deepcopy(payload))

    @staticmethod
    def _file_summary(entry: dict) -> dict:
        recoverable, reason = _recovery(entry)
        return {
            "recoverable": recoverable, "reason": reason,
            "path": entry.get("path"),
            "status": entry.get("status"),
            "before_bytes": entry.get("before_bytes"),
            "after_bytes": entry.get("after_bytes"),
            "before_sha256": entry.get("before_sha256"),
            "after_sha256": entry.get("after_sha256"),
            "added_lines": entry.get("added_lines", 0),
            "removed_lines": entry.get("removed_lines", 0),
            "oversize": bool(entry.get("oversize")),
            "binary": bool(entry.get("binary")),
        }

    @classmethod
    def _summary(cls, snapshot: dict) -> dict:
        return {
            **_snapshot_recovery(snapshot.get("files", []), snapshot.get("directory_change", False)),
            "checkpoint_id": snapshot.get("checkpoint_id"),
            "created_at": snapshot.get("created_at"),
            "tool_name": snapshot.get("tool_name"),
            "conv_id": snapshot.get("conv_id"),
            "turn_index": snapshot.get("turn_index"),
            "call_id": snapshot.get("call_id"),
            "op": snapshot.get("op"),
            "file_count": snapshot.get("file_count", 0),
            "added_lines": snapshot.get("added_lines", 0),
            "removed_lines": snapshot.get("removed_lines", 0),
            "files": [cls._file_summary(entry) for entry in snapshot.get("files", [])],
        }

    def _prepare_mutation_change(self, change: dict) -> dict | None:
        if not isinstance(change, dict):
            return None
        raw_path = change.get("abs_path") or change.get("path")
        if not isinstance(raw_path, (str, os.PathLike)):
            return None
        try:
            target = self.files.resolve(os.fspath(raw_path), missing_ok=True, missing_parents_ok=change.get("status") == "deleted")
            if self.files._is_excluded(target):
                return None
            if _io_path(target).exists():
                self.files.checked_info(target)
        except (OSError, ToolError):
            return None
        status = change.get("status")
        if status not in ("created", "modified", "deleted"):
            return None
        before = change.get("before_bytes")
        after = change.get("after_bytes")
        before = before if isinstance(before, bytes) else None
        after = after if isinstance(after, bytes) else None
        before_source = None
        after_source = None
        if status == "created":
            before = None
        if status == "deleted":
            after = None
        elif after is None:
            try:
                info = self.files.checked_info(target)
                if not stat.S_ISREG(info.st_mode):
                    return None
                after_source = target
            except (OSError, ToolError):
                return None
        return {
            "target": target,
            "path": self.files.display_path(target),
            "abs_path": str(target),
            "status": status,
            "before_data": before,
            "after_data": after,
            "before_source": before_source,
            "after_source": after_source,
            "before_size": len(before) if before is not None else None,
            "after_size": len(after) if after is not None else None,
            "before_sha256": _sha256_bytes(before) if before is not None else change.get("before_sha256"),
            "after_sha256": _sha256_bytes(after) if after is not None else change.get("after_sha256"),
            "oversize": bool(change.get("oversize")),
        }

    def _persist_snapshot(self, prepared: list[dict], op: str, context: dict | None, *, directory_change: bool = False) -> dict:
        if not prepared:
            raise ToolError("No valid file changes were supplied for the checkpoint.")
        with self._transaction():
            old_snapshots = self._read_index_unlocked()
            entries = []
            for item in prepared:
                before_data = item.get("before_data")
                after_data = item.get("after_data")
                before_source = item.get("before_source")
                after_source = item.get("after_source")
                before_blob = after_blob = None
                before_size = item.get("before_size")
                after_size = item.get("after_size")
                if before_data is not None:
                    before_blob = self._store_blob_bytes_unlocked(before_data)
                    before_size = len(before_data)
                elif before_source is not None:
                    before_blob, before_size = self._store_blob_file_unlocked(before_source)
                if after_data is not None:
                    after_blob = self._store_blob_bytes_unlocked(after_data)
                    after_size = len(after_data)
                elif after_source is not None:
                    after_blob, after_size = self._store_blob_file_unlocked(after_source)

                before_preview = before_data
                after_preview = after_data
                if before_preview is None and before_blob:
                    before_preview, _ = _read_prefix(self._blob_path(before_blob), MAX_DIFF_READ_BYTES)
                if after_preview is None and after_blob:
                    after_preview, _ = _read_prefix(self._blob_path(after_blob), MAX_DIFF_READ_BYTES)
                added, removed, binary = _line_stats(before_preview, after_preview)
                entries.append({
                    "path": item["path"],
                    "abs_path": item["abs_path"],
                    "status": item["status"],
                    "before_blob": before_blob,
                    "after_blob": after_blob,
                    "before_sha256": before_blob or item.get("before_sha256"),
                    "after_sha256": after_blob or item.get("after_sha256"),
                    "before_bytes": before_size,
                    "after_bytes": after_size,
                    "before_available": before_blob is not None,
                    "after_available": after_blob is not None,
                    "oversize": bool(item.get("oversize")) or max(before_size or 0, after_size or 0) > MUTATION_BYTES_LIMIT,
                    "binary": binary,
                    "added_lines": added,
                    "removed_lines": removed,
                })
                entries[-1]["recoverable"], entries[-1]["reason"] = _recovery(entries[-1])
            context = context or {}
            snapshot = {
                **_snapshot_recovery(entries, directory_change),
                "directory_change": directory_change,
                "checkpoint_id": uuid.uuid4().hex,
                "created_at": _utc_now(),
                "created_ns": time.time_ns(),
                "tool_name": context.get("tool_name") or op,
                "conv_id": context.get("conv_id"),
                "turn_index": context.get("turn_index"),
                "call_id": context.get("call_id"),
                "op": op,
                "file_count": len(entries),
                "added_lines": sum(entry["added_lines"] for entry in entries),
                "removed_lines": sum(entry["removed_lines"] for entry in entries),
                "files": entries,
            }
            inventory = self._blob_inventory_unlocked()
            referenced = self._referenced_blobs([snapshot])
            if sum(inventory[sha][0] for sha in referenced if sha in inventory) > MAX_BLOB_BYTES:
                raise ToolError("The checkpoint exceeds the 256 MiB blob storage quota.")
            self._commit_index_unlocked([snapshot, *old_snapshots])
            return snapshot

    def record_mutation(self, mutation: dict) -> dict | None:
        if not isinstance(mutation, dict) or not isinstance(mutation.get("changes"), list):
            return None
        prepared = []
        for change in mutation["changes"]:
            item = self._prepare_mutation_change(change)
            if item is None:
                raise ToolError("A changed file could not be verified for the checkpoint.")
            prepared.append(item)
        if not prepared:
            return None
        op = str(mutation.get("op") or "mutation")
        snapshot = self._persist_snapshot(prepared, op, CURRENT_CALL_CONTEXT.get(),
                                          directory_change=bool(mutation.get("directory_change")))
        self._emit("checkpoint", self._summary(snapshot))
        return snapshot

    def inspect(
        self,
        action: Literal["list", "show"] = "list",
        checkpoint_id: str | None = None,
        path: str | None = None,
        limit: int = 30,
    ) -> dict:
        if action not in ("list", "show"):
            raise ToolError("Use action='list' or action='show'.")
        if not 1 <= limit <= 100:
            raise ToolError("Use a limit between 1 and 100.")
        with self._transaction():
            snapshots = sorted(self._read_index_unlocked(), key=lambda item: item.get("created_ns", 0), reverse=True)
            if action == "list":
                selected = snapshots
                if path:
                    target = self.files.resolve(path, missing_ok=True, missing_parents_ok=True)
                    key = _norm_prefix(target)
                    selected = [
                        snapshot for snapshot in selected
                        if any(_norm_prefix(Path(entry.get("abs_path", ""))) == key for entry in snapshot.get("files", []))
                    ]
                selected = selected[:limit]
                return {"action": "list", "snapshots": [self._summary(item) for item in selected], "count": len(selected)}
            if not checkpoint_id:
                raise ToolError("Provide checkpoint_id for action='show'.")
            snapshot = next((item for item in snapshots if item.get("checkpoint_id") == checkpoint_id), None)
            if snapshot is None:
                raise ToolError("The checkpoint ID is unknown or has expired.")
            entries = list(snapshot.get("files", []))
            if path:
                target = self.files.resolve(path, missing_ok=True, missing_parents_ok=True)
                key = _norm_prefix(target)
                entries = [entry for entry in entries if _norm_prefix(Path(entry.get("abs_path", ""))) == key]
                if not entries:
                    raise ToolError("The selected path is not part of this checkpoint.")
            details = []
            combined_diff = []
            combined_rows = []
            diff_budget = 512 * 1024
            row_budget = 12000
            for entry in entries:
                before = after = None
                before_truncated = after_truncated = False
                if entry.get("before_blob"):
                    before, before_truncated = _read_prefix(self._blob_path(entry["before_blob"]), MAX_DIFF_READ_BYTES)
                if entry.get("after_blob"):
                    after, after_truncated = _read_prefix(self._blob_path(entry["after_blob"]), MAX_DIFF_READ_BYTES)
                diff, diff_truncated = build_unified_diff(entry["path"], before, after, min(MAX_DIFF_CHARS, diff_budget))
                rows, rows_truncated = build_side_by_side(before, after, min(MAX_SIDE_BY_SIDE_ROWS, row_budget))
                diff_budget -= len(diff)
                row_budget -= len(rows)
                detail = {
                    **self._file_summary(entry),
                    "abs_path": entry.get("abs_path"),
                    "diff": diff,
                    "side_by_side": rows,
                    "diff_truncated": diff_truncated or before_truncated or after_truncated,
                    "side_by_side_truncated": rows_truncated or before_truncated or after_truncated,
                }
                details.append(detail)
                combined_diff.append(diff)
                combined_rows.extend({"path": entry["path"], **row} for row in rows)
            return {
                "action": "show",
                "checkpoint": self._summary(snapshot),
                "files": details,
                "diff": "".join(combined_diff),
                "side_by_side": combined_rows,
                "diff_truncated": any(item["diff_truncated"] for item in details),
            }

    def _current_file_state(self, target: Path) -> tuple[bool, str | None, int | None]:
        if not _io_path(target).exists():
            return False, None, None
        info = self.files.checked_info(target)
        if not stat.S_ISREG(info.st_mode):
            raise ToolError(f"Select a regular file for revert: {self.files.display_path(target)}")
        with self.files.open_checked(target) as stream:
            return True, hashlib.file_digest(stream, "sha256").hexdigest(), os.fstat(stream.fileno()).st_size

    @staticmethod
    def _stage_blob(blob_path: Path, destination: Path) -> Path:
        with tempfile.NamedTemporaryFile(dir=_io_path(destination.parent), prefix=".mcp-revert-", delete=False) as output:
            temporary = Path(output.name)
            try:
                with blob_path.open("rb") as source:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
                output.close()
                return temporary
            except BaseException:
                output.close()
                temporary.unlink(missing_ok=True)
                raise

    @staticmethod
    def _entry_for_path(snapshot: dict, target: Path) -> dict:
        key = _norm_prefix(target)
        for entry in snapshot.get("files", []):
            if _norm_prefix(Path(entry.get("abs_path", ""))) == key:
                return entry
        raise ToolError("The selected path is not part of this checkpoint.")

    def _rollback_revert(
        self, snapshot: dict, committed: list[Path], created_dirs: list[Path],
    ) -> tuple[bool, list[str]]:
        errors: list[str] = []
        for target in reversed(committed):
            try:
                destination = self.files.resolve_with_parents(str(target), create_parents=True)
                entry = self._entry_for_path(snapshot, destination)
                if entry.get("before_blob"):
                    temporary = self._stage_blob(self._blob_path(entry["before_blob"]), destination)
                    try:
                        os.replace(temporary, _io_path(destination))
                    finally:
                        temporary.unlink(missing_ok=True)
                else:
                    _io_path(destination).unlink(missing_ok=True)
            except (OSError, ToolError) as exc:
                errors.append(f"Could not roll back revert for {target}: {exc}")
        for directory in reversed(created_dirs):
            try:
                self.files.resolve(str(directory), missing_ok=True).rmdir()
            except FileNotFoundError:
                pass
            except (OSError, ToolError) as exc:
                errors.append(f"Could not remove revert directory {directory}: {exc}")
        return not errors, errors

    def revert(
        self,
        checkpoint_id: str,
        paths: list[str] | None = None,
        dry_run: bool = False,
        force: bool = False,
    ) -> dict:
        if not checkpoint_id:
            raise ToolError("Provide checkpoint_id.")
        validate_revert_options(paths, dry_run, force)
        with self.files.lock, ExitStack() as pins:
            with self._transaction():
                snapshots = self._read_index_unlocked()
                snapshot = next((item for item in snapshots if item.get("checkpoint_id") == checkpoint_id), None)
                if snapshot is None:
                    raise ToolError("The checkpoint ID is unknown or has expired.")
                selected: list[dict] = []
                seen: set[str] = set()
                if paths is None:
                    selected = list(snapshot.get("files", []))
                else:
                    if not paths:
                        raise ToolError("Select at least one path to revert.")
                    for raw_path in paths:
                        requested = self.files.resolve(raw_path, missing_ok=True, missing_parents_ok=True)
                        entry = self._entry_for_path(snapshot, requested)
                        key = _norm_prefix(requested)
                        if key not in seen:
                            seen.add(key)
                            selected.append(entry)
                if not selected:
                    raise ToolError("The checkpoint contains no files to revert.")

                targets: list[tuple[dict, Path]] = []
                states: dict[str, tuple[bool, str | None, int | None]] = {}
                verified_states: dict[str, tuple] = {}
                for entry in selected:
                    target = self.files.resolve(entry.get("abs_path", ""), missing_ok=True, missing_parents_ok=True)
                    if self.files._is_excluded(target):
                        raise ToolError("Access to this protected system or credential path is blocked.")
                    state = self._current_file_state(target)
                    states[_norm_prefix(target)] = state
                    expected = None if entry.get("status") == "deleted" else entry.get("after_sha256")
                    if not force:
                        matches = not state[0] if expected is None else state[0] and state[1] == expected
                        if not matches:
                            raise ToolError(
                                f"Checkpoint conflict for {entry.get('path')}: the file changed after this snapshot. "
                                "Read the current version and create a new plan, or pass force=True to overwrite it."
                            )
                        verified_states[_norm_prefix(target)] = self.files._file_state(target, digest=True)
                    if entry.get("status") != "created":
                        if not entry.get("before_blob") or not self._blob_path(entry["before_blob"]).is_file():
                            raise ToolError(f"The earlier content for {entry.get('path')} is unavailable; cannot revert it.")
                    targets.append((entry, target))

                if dry_run:
                    files = [
                        {
                            "path": entry.get("path"),
                            "abs_path": str(target),
                            "status": entry.get("status"),
                            "action": "delete" if entry.get("status") == "created" else "restore",
                            "before_sha256": entry.get("before_sha256"),
                            "after_sha256": entry.get("after_sha256"),
                        }
                        for entry, target in targets
                    ]
                    return {
                        "checkpoint_id": checkpoint_id,
                        "dry_run": True,
                        "reverted": False,
                        "file_count": len(files),
                        "files": files,
                    }

                created_dirs: list[Path] = []
                staged: dict[str, Path] = {}
                rechecks = {}
                pre_snapshot = None
                try:
                    for entry, target in targets:
                        if entry.get("status") == "created":
                            if _io_path(target).exists():
                                rechecks[target] = pins.enter_context(self.files.write_parent(target))
                            continue
                        destination = self.files.resolve_with_parents(
                            str(target), create_parents=True, created_dirs=created_dirs,
                        )
                        if destination != target:
                            raise ToolError("The destination changed while the revert was prepared.")
                        rechecks[target] = pins.enter_context(self.files.write_parent(destination))
                        staged[_norm_prefix(target)] = self._stage_blob(
                            self._blob_path(entry["before_blob"]), destination,
                        )

                    pre_entries = []
                    for entry, target in targets:
                        exists, _, size = states[_norm_prefix(target)]
                        current_data = None
                        current_source = None
                        if exists:
                            if size is not None and size <= MUTATION_BYTES_LIMIT:
                                current_data = self.files.read_bounded(target, MUTATION_BYTES_LIMIT, "The file changed before revert.")
                            else:
                                current_source = target
                        if entry.get("status") == "created":
                            old_data = None
                            old_source = None
                            inverse_status = "deleted"
                        else:
                            old_path = staged[_norm_prefix(target)]
                            old_size = entry.get("before_bytes") or 0
                            if old_size <= MUTATION_BYTES_LIMIT:
                                old_data = old_path.read_bytes()
                                old_source = None
                            else:
                                old_data = None
                                old_source = _canonical_path(old_path)
                            inverse_status = "modified" if exists else "created"
                        pre_entries.append({
                            "target": target,
                            "path": entry.get("path"),
                            "abs_path": str(target),
                            "status": inverse_status,
                            "before_data": current_data,
                            "after_data": old_data,
                            "before_source": current_source,
                            "after_source": old_source,
                            "before_size": size if current_data is None else len(current_data),
                            "after_size": entry.get("before_bytes") if old_data is None else len(old_data),
                            "before_sha256": states[_norm_prefix(target)][1],
                            "after_sha256": entry.get("before_sha256"),
                            "oversize": bool(entry.get("oversize")),
                        })
                    context = dict(CURRENT_CALL_CONTEXT.get() or {})
                    context.setdefault("tool_name", "revert")
                    pre_snapshot = self._persist_snapshot(pre_entries, "pre_revert", context)
                    self._emit("checkpoint", self._summary(pre_snapshot))

                    committed: list[Path] = []
                    try:
                        with self.files.suppress_mutation_hook():
                            for entry, target in targets:
                                if target in rechecks:
                                    rechecks[target]()
                                if not force:
                                    self.files._verify_file_state(target, verified_states[_norm_prefix(target)])
                                if entry.get("status") == "created":
                                    if _io_path(target).exists():
                                        send2trash(str(_io_path(target)))
                                else:
                                    temporary = staged[_norm_prefix(target)]
                                    os.replace(temporary, _io_path(target))
                                committed.append(target)
                    except BaseException as error:
                        rollback_ok, rollback_errors = self._rollback_revert(pre_snapshot, committed, created_dirs)
                        if rollback_ok:
                            self._discard_checkpoint_unlocked(pre_snapshot["checkpoint_id"])
                        else:
                            for message in rollback_errors:
                                error.add_note(message)
                        raise
                except BaseException:
                    if pre_snapshot is None:
                        for directory in reversed(created_dirs):
                            try:
                                self.files.resolve(str(directory), missing_ok=True).rmdir()
                            except (OSError, ToolError):
                                pass
                    raise
                finally:
                    for temporary in staged.values():
                        temporary.unlink(missing_ok=True)

                result_files = [
                    {
                        "path": entry.get("path"),
                        "abs_path": str(target),
                        "status": entry.get("status"),
                        "action": "deleted" if entry.get("status") == "created" else "restored",
                    }
                    for entry, target in targets
                ]
                result = {
                    "checkpoint_id": checkpoint_id,
                    "protection_checkpoint_id": pre_snapshot["checkpoint_id"],
                    "dry_run": False,
                    "reverted": True,
                    "file_count": len(result_files),
                    "files": result_files,
                }
                self._emit("checkpoint_reverted", result)
                return result
