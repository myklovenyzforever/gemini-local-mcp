import copy
import hashlib
import json
import os
import stat
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal

import win32job
from fastmcp.exceptions import ToolError
from send2trash.win.modern import send2trash

from drive_files import TEXT_LIMIT, ScopedFiles, _apply_hunks_to_text, _io_path, _norm_prefix
from power_checkpoints import CURRENT_CALL_CONTEXT, CheckpointManager, _line_stats, build_side_by_side, build_unified_diff
from power_jobs import launch_shell
from settings import check_protected_command


MAX_PLAN_OPERATIONS = 20
MAX_PLAN_FILE_BYTES = 16 * 1024 * 1024
MAX_PLAN_CACHE_COUNT = 20
MAX_PLAN_CACHE_BYTES = 128 * 1024 * 1024
CHECK_OUTPUT_LIMIT = 128 * 1024
CHECK_CLEANUP_SECONDS = 5
PROGRESS_STATUSES = {"pending", "in_progress", "done", "skipped", "failed"}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stage_bytes(destination: Path, data: bytes) -> Path:
    with tempfile.NamedTemporaryFile(dir=str(_io_path(destination.parent)), prefix=".mcp-plan-", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            return temporary
        except BaseException:
            output.close()
            _io_path(temporary).unlink(missing_ok=True)
            raise


def _atomic_restore_bytes(destination: Path, data: bytes) -> None:
    temporary = _stage_bytes(destination, data)
    try:
        os.replace(_io_path(temporary), _io_path(destination))
    finally:
        _io_path(temporary).unlink(missing_ok=True)


class PlanManager:
    def __init__(
        self,
        files: ScopedFiles,
        checkpoints: CheckpointManager | None = None,
        on_event: Callable[[str, dict], None] | None = None,
    ):
        self.files = files
        self.checkpoints = checkpoints
        self.on_event = on_event
        self._lock = threading.RLock()
        self._plans: OrderedDict[str, dict] = OrderedDict()
        self._plan_bytes = 0

    def _emit(self, event: str, payload: dict) -> None:
        if self.on_event is None:
            return
        with suppress(Exception):
            self.on_event(event, copy.deepcopy(payload))

    def _cache_plan_unlocked(self, plan: dict) -> None:
        plan_id = plan["plan_id"]
        previous = self._plans.pop(plan_id, None)
        if previous is not None:
            self._plan_bytes -= previous["cache_bytes"]
        self._plans[plan_id] = plan
        self._plan_bytes += plan["cache_bytes"]
        while self._plans and (
            len(self._plans) > MAX_PLAN_CACHE_COUNT or self._plan_bytes > MAX_PLAN_CACHE_BYTES
        ):
            _, expired = self._plans.popitem(last=False)
            self._plan_bytes -= expired["cache_bytes"]

    @staticmethod
    def _public_file(entry: dict) -> dict:
        return {
            "path": entry["path"],
            "abs_path": entry["abs_path"],
            "op": entry["op"],
            "status": entry["status"],
            "before_bytes": entry["before_bytes"],
            "after_bytes": entry["after_bytes"],
            "before_sha256": entry["before_sha256"],
            "after_sha256": entry["after_sha256"],
            "original_sha256": entry["original_sha256"],
            "added_lines": entry["added_lines"],
            "removed_lines": entry["removed_lines"],
            "binary": entry["binary"],
            "diff": entry["diff"],
            "side_by_side": entry["side_by_side"],
            "diff_truncated": entry["diff_truncated"],
            "side_by_side_truncated": entry["side_by_side_truncated"],
        }

    def _public_plan(self, plan: dict) -> dict:
        return {
            "plan_id": plan["plan_id"],
            "plan_sha256": plan["plan_sha256"],
            "expected_sha256": plan["plan_sha256"],
            "title": plan["title"],
            "created_at": plan["created_at"],
            "file_count": plan["file_count"],
            "operations_count": plan["operations_count"],
            "added_lines": plan["added_lines"],
            "removed_lines": plan["removed_lines"],
            "applied": False,
            "files": [self._public_file(entry) for entry in plan["files"]],
        }

    def plan_changes(self, operations: list[dict], title: str = "") -> dict:
        if not isinstance(operations, list) or not 1 <= len(operations) <= MAX_PLAN_OPERATIONS:
            raise ToolError("Provide between 1 and 20 change operations.")
        if not isinstance(title, str) or len(title) > 200:
            raise ToolError("title must be a string of at most 200 characters.")
        normalized_operations = copy.deepcopy(operations)
        entries: list[dict] = []
        seen: set[str] = set()
        for index, operation in enumerate(normalized_operations, start=1):
            if not isinstance(operation, dict):
                raise ToolError(f"Operation #{index} must be an object.")
            op = operation.get("op")
            raw_path = operation.get("path")
            if op not in ("write", "edit", "recycle"):
                raise ToolError(f"Operation #{index}: op must be write, edit, or recycle.")
            if not isinstance(raw_path, str) or not raw_path:
                raise ToolError(f"Operation #{index}: missing path.")
            target = self.files.resolve(raw_path, missing_ok=True)
            key = _norm_prefix(target)
            if key in seen:
                raise ToolError(f"Duplicate file path in change plan: {raw_path}")
            seen.add(key)
            existed = target.exists()
            if existed:
                info = self.files.checked_info(target)
                if not stat.S_ISREG(info.st_mode):
                    raise ToolError(f"Operation #{index}: select a regular file.")
                original = self.files.read_bounded(target, MAX_PLAN_FILE_BYTES, "Change plans support files up to 16 MiB.")
            else:
                original = None
            original_sha = hashlib.sha256(original).hexdigest() if original is not None else None
            after = None
            if op == "write":
                text = operation.get("text")
                if not isinstance(text, str):
                    raise ToolError(f"Operation #{index}: text must be a string.")
                after = text.encode("utf-8")
                if len(after) > TEXT_LIMIT:
                    raise ToolError(f"Operation #{index}: write text exceeds 256 KiB.")
                if existed and not bool(operation.get("overwrite", False)):
                    raise ToolError(f"Operation #{index}: file already exists (set overwrite=True).")
            elif op == "edit":
                if not existed:
                    raise ToolError(f"Operation #{index}: edit requires an existing file.")
                try:
                    before_text = original.decode("utf-8")
                except UnicodeDecodeError:
                    raise ToolError(f"Operation #{index}: edit requires a UTF-8 file.") from None
                edits = operation.get("edits")
                if not isinstance(edits, list):
                    raise ToolError(f"Operation #{index}: edits must be a list.")
                after_text, _ = _apply_hunks_to_text(before_text, edits)
                after = after_text.encode("utf-8")
                if len(after) > MAX_PLAN_FILE_BYTES:
                    raise ToolError(f"Operation #{index}: edited file exceeds 16 MiB.")
            else:
                if not existed:
                    raise ToolError(f"Operation #{index}: recycle requires an existing file.")
            status = "created" if original is None else "deleted" if after is None else "modified"
            added, removed, binary = _line_stats(original, after)
            diff, diff_truncated = build_unified_diff(self.files.display_path(target), original, after)
            rows, rows_truncated = build_side_by_side(original, after)
            entries.append({
                "target": target,
                "path": self.files.display_path(target),
                "abs_path": str(target),
                "op": op,
                "status": status,
                "original": original,
                "after": after,
                "original_sha256": original_sha,
                "before_sha256": original_sha,
                "after_sha256": hashlib.sha256(after).hexdigest() if after is not None else None,
                "before_bytes": len(original) if original is not None else None,
                "after_bytes": len(after) if after is not None else None,
                "added_lines": added,
                "removed_lines": removed,
                "binary": binary,
                "diff": diff,
                "side_by_side": rows,
                "diff_truncated": diff_truncated,
                "side_by_side_truncated": rows_truncated,
            })
        canonical = {
            "title": title,
            "operations": normalized_operations,
            "files": [
                {
                    "path": entry["path"], "op": entry["op"], "status": entry["status"],
                    "before_sha256": entry["before_sha256"], "after_sha256": entry["after_sha256"],
                    "before_bytes": entry["before_bytes"], "after_bytes": entry["after_bytes"],
                }
                for entry in entries
            ],
        }
        plan_sha = hashlib.sha256(
            json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        cache_bytes = sum(len(entry["original"] or b"") + len(entry["after"] or b"") for entry in entries)
        if cache_bytes > MAX_PLAN_CACHE_BYTES:
            raise ToolError("This change plan is too large to cache safely (128 MiB limit).")
        plan = {
            "plan_id": f"plan_{plan_sha[:24]}",
            "conv_id": (CURRENT_CALL_CONTEXT.get() or {}).get("conv_id"),
            "plan_sha256": plan_sha,
            "title": title,
            "created_at": _utc_now(),
            "operations": normalized_operations,
            "files": entries,
            "file_count": len(entries),
            "operations_count": len(normalized_operations),
            "added_lines": sum(entry["added_lines"] for entry in entries),
            "removed_lines": sum(entry["removed_lines"] for entry in entries),
            "cache_bytes": cache_bytes,
        }
        with self._lock:
            self._cache_plan_unlocked(plan)
        public = self._public_plan(plan)
        self._emit_plan(plan, applied=False)
        return public

    def _emit_plan(self, plan: dict, *, applied: bool) -> None:
        fields = ("plan_id", "plan_sha256", "title", "file_count", "operations_count", "added_lines", "removed_lines")
        self._emit("plan", {**{key: plan[key] for key in fields},
                            "conv_id": (CURRENT_CALL_CONTEXT.get() or {}).get("conv_id") or plan["conv_id"],
                            "applied": applied})

    def _verify_plan_target(self, entry: dict) -> None:
        target = entry["target"]
        if entry["original"] is None:
            if _io_path(target).exists():
                raise ToolError(f"Plan conflict for {entry['path']}: a file appeared after the preview.")
            return
        try:
            with self.files.open_checked(target) as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
        except FileNotFoundError:
            raise ToolError(f"Plan conflict for {entry['path']}: the file disappeared after the preview.") from None
        if actual != entry["original_sha256"]:
            raise ToolError(
                f"Plan conflict for {entry['path']}: the file changed after the preview. "
                "Run plan_changes again before applying."
            )

    def apply_change_plan(
        self, plan_id: str, expected_sha256: str,
        verify_commands: list[dict] | None = None,
        verify_shell: Literal["powershell", "cmd"] = "powershell",
        verify_timeout_sec: int = 60,
        rollback_on_verify_failure: bool = False,
    ) -> dict:
        if not isinstance(plan_id, str) or not plan_id or not isinstance(expected_sha256, str):
            raise ToolError("Provide plan_id and expected_sha256.")
        if type(rollback_on_verify_failure) is not bool:
            raise ToolError("rollback_on_verify_failure must be true or false.")
        if verify_commands is not None:
            prepare_checks(self.files, verify_commands, verify_shell, verify_timeout_sec)
        with self._lock:
            plan = self._plans.get(plan_id)
        if plan is None:
            raise ToolError("The change plan ID is unknown or has expired.")
        if plan["plan_sha256"] != expected_sha256.lower():
            raise ToolError("The plan hash does not match; run plan_changes again and confirm the new preview.")

        with self.files.lock, ExitStack() as pins:
            rechecks = {}
            verified_states = {}
            for entry in plan["files"]:
                target = self.files.resolve(entry["abs_path"], missing_ok=True)
                rechecks[target] = pins.enter_context(self.files.write_parent(target))
                if target != entry["target"]:
                    raise ToolError(f"The destination changed while the plan was waiting: {entry['path']}")
                if entry["original"] is None:
                    if _io_path(target).exists():
                        raise ToolError(f"Plan conflict for {entry['path']}: a file appeared after the preview.")
                    verified_states[target] = self.files._file_state(target, digest=False)
                    continue
                if not _io_path(target).exists():
                    raise ToolError(f"Plan conflict for {entry['path']}: the file disappeared after the preview.")
                state = self.files._file_state(target, digest=True)
                if state[1] != entry["original_sha256"]:
                    raise ToolError(
                        f"Plan conflict for {entry['path']}: the file changed after the preview. "
                        "Run plan_changes again before applying."
                    )
                verified_states[target] = state

            staged: dict[str, Path] = {}
            committed: list[dict] = []
            try:
                for entry in plan["files"]:
                    if entry["after"] is not None:
                        staged[_norm_prefix(entry["target"])] = _stage_bytes(entry["target"], entry["after"])
                checkpoint = None
                try:
                    with self.files.suppress_mutation_hook():
                        for entry in plan["files"]:
                            target = entry["target"]
                            rechecks[target]()
                            self.files._verify_file_state(target, verified_states[target])
                            if entry["after"] is None:
                                send2trash(str(_io_path(target)))
                            else:
                                temporary = staged[_norm_prefix(target)]
                                os.replace(_io_path(temporary), _io_path(target))
                            committed.append(entry)
                        if self.checkpoints is not None:
                            mutation = {
                                "op": "apply_change_plan",
                                "changes": [
                                    {
                                        "path": entry["path"],
                                        "abs_path": entry["abs_path"],
                                        "status": entry["status"],
                                        "before_bytes": entry["original"],
                                        "after_bytes": entry["after"],
                                    }
                                    for entry in plan["files"]
                                ],
                            }
                            checkpoint = self.checkpoints.record_mutation(mutation)
                            if checkpoint is None:
                                raise ToolError("The change plan checkpoint could not be recorded.")
                except BaseException as error:
                    rollback_errors: list[str] = []
                    for entry in reversed(committed):
                        target = entry["target"]
                        try:
                            if entry["original"] is None:
                                _io_path(target).unlink(missing_ok=True)
                            else:
                                _atomic_restore_bytes(target, entry["original"])
                        except OSError as exc:
                            rollback_errors.append(f"Could not roll back {entry['path']}: {exc}")
                    for message in rollback_errors:
                        error.add_note(message)
                    raise
            finally:
                for temporary in staged.values():
                    _io_path(temporary).unlink(missing_ok=True)

            results = [
                {
                    "path": entry["path"],
                    "abs_path": entry["abs_path"],
                    "op": entry["op"],
                    "status": entry["status"],
                    "before_sha256": entry["before_sha256"],
                    "after_sha256": entry["after_sha256"],
                    "bytes_written": entry["after_bytes"],
                }
                for entry in plan["files"]
            ]
            verification = None
            rolled_back = False
            rollback_error = None
            applied = True
            if verify_commands is not None:
                verification = run_checks(self.files, verify_commands, verify_shell, verify_timeout_sec)
                if not verification["all_passed"] and rollback_on_verify_failure:
                    rollback_errors: list[str] = []
                    for entry in reversed(committed):
                        try:
                            if entry["original"] is None:
                                _io_path(entry["target"]).unlink(missing_ok=True)
                            else:
                                _atomic_restore_bytes(entry["target"], entry["original"])
                        except (OSError, ToolError) as error:
                            rollback_errors.append(f"{entry['path']}: {error}")
                    rolled_back = not rollback_errors
                    applied = bool(rollback_errors)
                    rollback_error = "; ".join(rollback_errors) if rollback_errors else None
            self._emit_plan(plan, applied=applied)
            result = {
                "plan_id": plan["plan_id"],
                "plan_sha256": plan["plan_sha256"],
                "applied": applied,
                "file_count": len(results),
                "results": results,
                "checkpoint_id": checkpoint["checkpoint_id"] if checkpoint is not None else None,
            }
            if verification is not None:
                result.update({
                    "verification": verification,
                    "rolled_back": rolled_back,
                    "rollback_error": rollback_error,
                })
            return result


class _BoundedOutput:
    def __init__(self, limit: int = CHECK_OUTPUT_LIMIT):
        self.limit = limit
        self._data = bytearray()
        self._lock = threading.Lock()
        self.truncated = False

    def drain(self, stream) -> None:
        with stream:
            while True:
                chunk = stream.read1(8192) if hasattr(stream, "read1") else stream.read(8192)
                if not chunk:
                    break
                with self._lock:
                    if len(chunk) >= self.limit:
                        self._data[:] = chunk[-self.limit:]
                        self.truncated = True
                        continue
                    overflow = len(self._data) + len(chunk) - self.limit
                    if overflow > 0:
                        del self._data[:overflow]
                        self.truncated = True
                    self._data.extend(chunk)

    def text(self) -> str:
        with self._lock:
            return self._data.decode("utf-8", errors="replace").strip()

    def append_error(self, message: str) -> None:
        data = message.encode("utf-8", errors="replace")
        with self._lock:
            if len(data) >= self.limit:
                self._data[:] = data[-self.limit:]
            else:
                overflow = len(self._data) + len(data) - self.limit
                if overflow > 0:
                    del self._data[:overflow]
                self._data.extend(data)
            self.truncated = True


def _run_one_check(item: dict, work_dir: Path, shell: str, timeout_sec: int) -> dict:
    started = time.monotonic()
    stdout = _BoundedOutput()
    stderr = _BoundedOutput()
    process = None
    handle = None
    readers: list[threading.Thread] = []
    timed_out = False
    cleanup_error = None
    exit_code = None
    try:
        process, handle = launch_shell(item["command"], work_dir, shell)
        for output, stream in ((stdout, process.stdout), (stderr, process.stderr)):
            reader = threading.Thread(target=output.drain, args=(stream,), daemon=True)
            reader.start()
            readers.append(reader)
        try:
            exit_code = process.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            timed_out = True
            with suppress(Exception):
                win32job.TerminateJobObject(handle, 1)
            exit_code = -1
    except Exception as exc:
        stderr.append_error(f"Could not start check: {exc}")
        exit_code = None
    finally:
        if handle is not None:
            with suppress(Exception):
                handle.Close()
        if process is not None:
            with suppress(Exception):
                process.wait(timeout=CHECK_CLEANUP_SECONDS)
            for reader in readers:
                reader.join(CHECK_CLEANUP_SECONDS)
            if any(reader.is_alive() for reader in readers):
                cleanup_error = "The Windows check output pipes did not close."
                stderr.append_error("\n" + cleanup_error)
    duration_ms = int((time.monotonic() - started) * 1000)
    passed = exit_code == 0 and not timed_out and cleanup_error is None
    return {
        "name": item["name"],
        "command": item["command"],
        "cwd": str(work_dir),
        "passed": passed,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "timed_out": timed_out,
        "stdout": stdout.text(),
        "stderr": stderr.text(),
        "stdout_truncated": stdout.truncated,
        "stderr_truncated": stderr.truncated,
    }


def prepare_checks(
    files: ScopedFiles,
    commands: list[dict],
    shell: Literal["powershell", "cmd"] = "powershell",
    timeout_sec: int = 60,
) -> list[tuple[dict, Path]]:
    """Validate every check before a mutation is allowed to touch disk."""
    if not isinstance(commands, list) or not 1 <= len(commands) <= 8:
        raise ToolError("Provide between 1 and 8 check commands.")
    if shell not in ("powershell", "cmd"):
        raise ToolError("shell must be 'powershell' or 'cmd'.")
    if type(timeout_sec) is not int or not 1 <= timeout_sec <= 180:
        raise ToolError("Use timeout_sec between 1 and 180 seconds.")
    prepared: list[tuple[dict, Path]] = []
    for index, item in enumerate(commands, start=1):
        if not isinstance(item, dict):
            raise ToolError(f"Check #{index} must be an object.")
        name = item.get("name")
        command = item.get("command")
        cwd = item.get("cwd", "")
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ToolError(f"Check #{index}: name must be a non-empty string of at most 80 characters.")
        if not isinstance(command, str) or not command.strip() or len(command) > 8000:
            raise ToolError(f"Check #{index}: command must be a non-empty string of at most 8000 characters.")
        if not isinstance(cwd, str):
            raise ToolError(f"Check #{index}: cwd must be a string.")
        check_protected_command(command)
        work_dir = files.directory_path(cwd)
        prepared.append(({"name": name.strip(), "command": command}, work_dir))
    return prepared


def run_checks(
    files: ScopedFiles,
    commands: list[dict],
    shell: Literal["powershell", "cmd"] = "powershell",
    timeout_sec: int = 60,
) -> dict:
    prepared = prepare_checks(files, commands, shell, timeout_sec)
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=len(prepared)) as executor:
        futures = [executor.submit(_run_one_check, item, work_dir, shell, timeout_sec) for item, work_dir in prepared]
        results = [future.result() for future in futures]
    passed_count = sum(1 for result in results if result["passed"])
    return {
        "passed": passed_count,
        "passed_count": passed_count,
        "all_passed": passed_count == len(results),
        "total": len(results),
        "duration_ms": int((time.monotonic() - started) * 1000),
        "results": results,
    }


class TaskProgressStore:
    def __init__(self, on_event: Callable[[str, dict], None] | None = None):
        self._on_event = on_event
        self._lock = threading.RLock()
        self._by_conv: dict[str | None, dict] = {}
        self._last_conv: str | None = None

    @staticmethod
    def empty(conv_id=None) -> dict:
        return {"focus": "", "steps": [], "conv_id": conv_id, "updated_at": None}

    def update(
        self,
        focus: str = "",
        steps: list[dict] | None = None,
        conv_id: str | None = None,
    ) -> dict:
        if not isinstance(focus, str) or len(focus) > 300:
            raise ToolError("focus must be a string of at most 300 characters.")
        if conv_id is not None and (not isinstance(conv_id, str) or len(conv_id) > 128):
            raise ToolError("conv_id must be a string of at most 128 characters.")
        normalized_steps = None
        if steps is not None:
            if not isinstance(steps, list) or len(steps) > 12:
                raise ToolError("steps must be a list containing at most 12 items.")
            normalized_steps = []
            for index, step in enumerate(steps, start=1):
                if not isinstance(step, dict):
                    raise ToolError(f"Step #{index} must be an object.")
                title = step.get("title", step.get("label", step.get("name", "")))
                status = step.get("status", "pending")
                detail = step.get("detail", step.get("description", ""))
                step_id = step.get("id", step.get("step_id", f"step-{index}"))
                if not isinstance(title, str) or not title.strip() or len(title) > 200:
                    raise ToolError(f"Step #{index}: title must be a non-empty string of at most 200 characters.")
                if status not in PROGRESS_STATUSES:
                    raise ToolError(f"Step #{index}: invalid status.")
                if not isinstance(detail, str) or len(detail) > 500:
                    raise ToolError(f"Step #{index}: detail must be a string of at most 500 characters.")
                if not isinstance(step_id, str) or not step_id or len(step_id) > 64:
                    raise ToolError(f"Step #{index}: id must be a non-empty string of at most 64 characters.")
                normalized_steps.append({
                    "id": step_id,
                    "title": title.strip(),
                    "status": status,
                    "detail": detail,
                })
        with self._lock:
            state = self._by_conv.setdefault(conv_id, self.empty(conv_id))
            self._last_conv = conv_id
            if focus:
                state["focus"] = focus.strip()
            if normalized_steps is not None:
                state["steps"] = normalized_steps
            state["updated_at"] = _utc_now()
            snapshot = copy.deepcopy(state)
        if self._on_event is not None:
            with suppress(Exception):
                self._on_event("progress", copy.deepcopy(snapshot))
        return snapshot

    def snapshot(self, conv_id: str | None = None) -> dict:
        with self._lock:
            key = self._last_conv if conv_id is None else conv_id
            return copy.deepcopy(self._by_conv.get(key, self.empty(key)))

    def snapshot_by_conv(self) -> dict:
        with self._lock:
            return copy.deepcopy({key: state for key, state in self._by_conv.items() if key is not None})

    def discard(self, conv_id: str) -> None:
        with self._lock:
            self._by_conv.pop(conv_id, None)
            if self._last_conv == conv_id:
                self._last_conv = None

    def merge(self, source: str, target: str) -> None:
        with self._lock:
            old = self._by_conv.pop(source, None)
            if old is None:
                return
            state = self._by_conv.setdefault(target, self.empty(target))
            state["focus"] = state["focus"] or old["focus"]
            ids = {step["id"] for step in state["steps"]}
            for step in old["steps"]:
                if step in state["steps"]:
                    continue
                step = dict(step)
                suffix = 2
                base = step["id"]
                while step["id"] in ids:
                    step["id"] = f"{base[:54]}-{suffix}"
                    suffix += 1
                ids.add(step["id"])
                state["steps"].append(step)
            state["updated_at"] = _utc_now()
            if self._last_conv == source:
                self._last_conv = target
