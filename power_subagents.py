from __future__ import annotations

import hashlib
import json
import msvcrt
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Literal

import pywintypes
import win32api
import win32con
import win32job
from fastmcp.exceptions import ToolError

from settings import check_protected_command

from drive_files import MUTATION_BYTES_LIMIT, REPARSE, ScopedFiles, _handle_details, _io_path
from power_checkpoints import CheckpointManager, build_unified_diff
from power_files import find_git


ACTIVE_LIMIT = 8
FINISHED_LIMIT = 30
OUTPUT_LIMIT = 128 * 1024
DIFF_LIMIT = 64 * 1024
_MAX_WORKTREE_FILES = 500
_MAX_WORKTREE_BYTES = 64 * 1024 * 1024
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,100}$")
_JOB_LAUNCHER = (
    "import subprocess, sys, threading\n"
    "if sys.stdin.buffer.read(1) != b'1':\n"
    "    sys.exit(1)\n"
    "prompt = sys.stdin.buffer.read()\n"
    "process = subprocess.Popen(sys.argv[1:], stdin=subprocess.PIPE)\n"
    "def feed():\n"
    "    try:\n"
    "        if prompt:\n"
    "            process.stdin.write(prompt)\n"
    "    finally:\n"
    "        process.stdin.close()\n"
    "threading.Thread(target=feed, daemon=True).start()\n"
    "code = process.wait()\n"
    "sys.exit(code)\n"
)


def _safe_id(value: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value) or value.endswith((".", " ")):
        raise ToolError("Use a subagent ID containing only letters, digits, dots, underscores, or hyphens.")
    return value


def _storage_root(storage_dir: Path) -> Path:
    root = Path(storage_dir).absolute()
    root.mkdir(parents=True, exist_ok=True)
    info = root.lstat()
    if getattr(info, "st_file_attributes", 0) & 0x400:
        raise ToolError("Subagent storage cannot be a junction or symbolic link.")
    return root


def _find_codex() -> str | None:
    found = shutil.which("codex")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidate = Path(local) / "Programs/OpenAI/Codex/bin/codex.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _find_stepcode() -> str | None:
    found = shutil.which("step")
    if found:
        return found
    profile = os.environ.get("USERPROFILE")
    if profile:
        candidate = Path(profile) / ".stepcode/bin/step.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def detect_agents() -> dict:
    codex = _find_codex()
    stepcode = _find_stepcode()
    git = find_git()
    return {
        "codex": {"available": bool(codex), "path": codex},
        "stepcode": {"available": bool(stepcode), "path": stepcode},
        "git": {"available": bool(git), "path": git},
    }


def _model_args(agent: str, model: str | None, reasoning_effort: str | None) -> list[str]:
    arguments: list[str] = []
    if model is not None:
        if not isinstance(model, str) or not _MODEL_RE.fullmatch(model):
            raise ToolError("model must be a compact model identifier without whitespace.")
        arguments.extend(["--model", model])
    if reasoning_effort is not None:
        allowed = {"minimal", "low", "medium", "high", "xhigh"} if agent == "codex" else {"off", "minimal", "low", "medium", "high", "xhigh", "max"}
        if reasoning_effort not in allowed:
            raise ToolError(f"reasoning_effort must be one of: {', '.join(sorted(allowed))}.")
        if agent == "codex":
            arguments.extend(["-c", f"model_reasoning_effort={json.dumps(reasoning_effort)}"])
        else:
            arguments.extend(["--thinking", reasoning_effort])
    return arguments


def build_command(
    agent: Literal["codex", "stepcode"], cwd: str | Path, mode: Literal["ask", "review", "worktree_code"],
    prompt: str, model: str | None = None, reasoning_effort: str | None = None,
    executable: str | None = None,
) -> list[str]:
    if agent not in {"codex", "stepcode"}:
        raise ToolError("agent must be codex or stepcode.")
    if mode not in {"ask", "review", "worktree_code"}:
        raise ToolError("mode must be ask, review, or worktree_code.")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ToolError("Provide a non-empty subagent prompt.")
    if "\0" in prompt:
        raise ToolError("The subagent prompt cannot contain NUL characters.")
    run_cwd = Path(cwd).absolute()
    if agent == "codex":
        codex = executable or _find_codex()
        if not codex:
            raise ToolError("Codex CLI was not found on this computer.")
        return [
            codex, "exec", "--ephemeral", "--skip-git-repo-check", "--color", "never",
            "-s", "workspace-write" if mode == "worktree_code" else "read-only", "-C", str(run_cwd),
            *_model_args(agent, model, reasoning_effort), "-",
        ]
    stepcode = executable or _find_stepcode()
    if not stepcode:
        raise ToolError("StepCode CLI was not found on this computer.")
    approval = ["--non-interactive-approval", "allow"] if mode == "worktree_code" else [
        "--exclude-tools", "write,edit,bash", "--non-interactive-approval", "deny",
    ]
    return [
        stepcode, "-p", "--no-session", "--no-update-check", "--cwd", str(run_cwd),
        "--approval-mode", "auto", *approval, *_model_args(agent, model, reasoning_effort), "--", prompt,
    ]


def _launch_job(argv: list[str], cwd: Path, prompt: bytes = b"", env: dict[str, str] | None = None) -> tuple[subprocess.Popen, Any]:
    handle = win32job.CreateJobObject(None, "")
    process = None
    try:
        info = win32job.QueryInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation, info)
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _JOB_LAUNCHER, *argv], cwd=cwd,
            env={**(env or os.environ), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        member = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, process.pid)
        try:
            win32job.AssignProcessToJobObject(handle, member)
        finally:
            member.Close()

        def send_prompt() -> None:
            try:
                process.stdin.write(b"1" + prompt)
                process.stdin.close()
            except OSError:
                pass

        threading.Thread(target=send_prompt, daemon=True).start()
        return process, handle
    except BaseException:
        with suppress(pywintypes.error, OSError):
            handle.Close()
        if process is not None:
            with suppress(OSError):
                process.kill()
            with suppress(OSError):
                process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                with suppress(OSError):
                    stream.close()
        raise


def _run_limited_ex(argv: list[str], cwd: Path, *, timeout: float = 10, input_data: bytes | None = None,
                    env: dict[str, str] | None = None) -> tuple[int, bytes, bytes, bool, bool]:
    try:
        process, handle = _launch_job(argv, cwd, input_data or b"", env=env)
    except (OSError, pywintypes.error) as error:
        raise ToolError(f"Could not start a managed process: {error}") from None
    stdout = bytearray()
    stderr = bytearray()
    truncated = [False, False]

    def read(stream, target: bytearray, idx: int) -> None:
        with stream:
            while chunk := stream.read1(8192):
                target.extend(chunk)
                if len(target) > OUTPUT_LIMIT:
                    truncated[idx] = True
                    del target[:-OUTPUT_LIMIT]

    readers = [threading.Thread(target=read, args=(process.stdout, stdout, 0), daemon=True),
               threading.Thread(target=read, args=(process.stderr, stderr, 1), daemon=True)]
    for reader in readers:
        reader.start()
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with suppress(pywintypes.error, OSError):
            win32job.TerminateJobObject(handle, 1)
        with suppress(OSError):
            process.wait(timeout=5)
        for reader in readers:
            reader.join(timeout=2)
        with suppress(pywintypes.error, OSError):
            handle.Close()
        raise ToolError("The managed process exceeded its time limit.") from None
    finally:
        for reader in readers:
            reader.join(timeout=2)
        with suppress(pywintypes.error, OSError):
            handle.Close()
    return code, bytes(stdout), bytes(stderr), truncated[0], truncated[1]


def _run_limited(argv: list[str], cwd: Path, *, timeout: float = 10, input_data: bytes | None = None,
                 env: dict[str, str] | None = None) -> tuple[int, bytes, bytes]:
    code, stdout, stderr, _, _ = _run_limited_ex(argv, cwd, timeout=timeout, input_data=input_data, env=env)
    return code, stdout, stderr


def _git_environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "", "LC_ALL": "C",
    })
    return env


@dataclass
class _Subagent:
    id: str
    agent: str
    prompt: str
    cwd: Path
    run_cwd: Path
    mode: str
    argv: list[str]
    process: subprocess.Popen
    handle: Any
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)
    started: float = field(default_factory=time.monotonic)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    exit_code: int | None = None
    cancelled: bool = False
    applied: bool = False
    discarded: bool = False
    worktree_lock: threading.Lock = field(default_factory=threading.Lock)
    reviewed_hashes: dict | None = None
    checkpoint_id: str | None = None
    error: str | None = None
    worktree: Path | None = None
    repo_root: Path | None = None
    base_commit: str | None = None
    status_short: str = ""
    diff: str = ""
    finished_event: threading.Event = field(default_factory=threading.Event)
    last_notify: float = 0.0


class SubagentManager:
    def __init__(self, storage_dir: Path, files: ScopedFiles, on_event: Callable[[str, dict], None] | None = None,
                 *, checkpoints: CheckpointManager | None = None) -> None:
        self.storage_dir = _storage_root(Path(storage_dir))
        self.files = files
        self._on_event = on_event
        self._lock = threading.RLock()
        self._agents: dict[str, _Subagent] = {}
        self._closed = False
        self._owner = uuid.uuid4().hex
        self.checkpoints = checkpoints or CheckpointManager(self.storage_dir, files, on_event=on_event)

    def probe(self) -> dict:
        return detect_agents()

    def build_command(
        self, agent: Literal["codex", "stepcode"] = "codex", cwd: str = "",
        mode: Literal["ask", "review", "worktree_code"] = "ask", prompt: str = "",
        model: str | None = None, reasoning_effort: str | None = None,
    ) -> list[str]:
        if not cwd:
            raise ToolError("Provide cwd to construct the subagent command.")
        return build_command(agent, cwd, mode, prompt, model, reasoning_effort)

    def _emit(self, record: _Subagent, *, immediate: bool = False) -> None:
        if self._on_event is None:
            return
        now = time.monotonic()
        with self._lock:
            if not immediate and now - record.last_notify < 0.25:
                return
            record.last_notify = now
            summary = self._summary_locked(record)
            summary["stdout_tail"] = bytes(record.stdout[-2000:]).decode("utf-8", errors="replace")
            summary["stderr_tail"] = bytes(record.stderr[-2000:]).decode("utf-8", errors="replace")
        try:
            self._on_event("subagent", summary)
        except Exception:
            pass

    @staticmethod
    def _status_locked(record: _Subagent) -> str:
        if record.finished_at is None:
            return "running"
        if record.cancelled:
            return "cancelled"
        return "completed" if record.exit_code == 0 else "failed"

    def _summary_locked(self, record: _Subagent) -> dict:
        return {
            "subagent_id": record.id, "agent": record.agent, "mode": record.mode,
            "status": self._status_locked(record), "pid": record.process.pid,
            "cwd": str(record.cwd), "run_cwd": str(record.run_cwd),
            "elapsed_seconds": round((record.finished_at or time.monotonic()) - record.started, 3),
            "exit_code": record.exit_code, "cancelled": record.cancelled, "applied": record.applied,
            "discarded": record.discarded, "checkpoint_id": record.checkpoint_id,
            "worktree": str(record.worktree) if record.worktree else None,
            "status_short": record.status_short, "error": record.error,
        }

    def _with_output_locked(self, record: _Subagent, tail_chars: int) -> dict:
        result = self._summary_locked(record)
        result["stdout"] = bytes(record.stdout[-4 * tail_chars:]).decode("utf-8", errors="replace")[-tail_chars:] if tail_chars else ""
        result["stderr"] = bytes(record.stderr[-4 * tail_chars:]).decode("utf-8", errors="replace")[-tail_chars:] if tail_chars else ""
        if record.diff:
            result["diff"] = record.diff
        return result

    def _prompt_with_context(self, prompt: str, files_context: list[str] | None) -> str:
        if not files_context:
            return prompt
        if not isinstance(files_context, list) or len(files_context) > 50:
            raise ToolError("files_context must be a list of at most 50 scoped paths.")
        sections = [prompt, "\n\nScoped file context:"]
        remaining = 16000
        for raw_path in files_context:
            if not isinstance(raw_path, str) or not raw_path:
                raise ToolError("files_context entries must be non-empty scoped paths.")
            target = self.files.resolve(raw_path, allow_root=True)
            shown = self.files.display_path(target) or "."
            if target.is_dir():
                sections.append(f"\n--- {shown}/ (directory) ---")
                continue
            self.files.checked_info(target)
            if target.stat().st_size > 2 * 1024 * 1024:
                sections.append(f"\n--- {shown} (omitted: over 2 MiB) ---")
                continue
            try:
                raw = self.files.read_bounded(target, 2 * 1024 * 1024, "The file context exceeds 2 MiB.")
                text = raw.decode("utf-8", errors="replace")
            except OSError as error:
                raise ToolError(f"Could not read files_context entry {shown}: {error}") from None
            allowance = min(4000, remaining)
            if allowance <= 0:
                sections.append("\n[additional context omitted]")
                break
            excerpt = text[:allowance]
            if len(text) > allowance:
                excerpt += "\n[truncated]"
            remaining -= len(excerpt)
            sections.append(f"\n--- {shown} ---\n{excerpt}")
        return "\n".join(sections)

    def _empty_hooks_dir(self) -> Path:
        hooks = self.storage_dir / "empty-hooks"
        hooks.mkdir(exist_ok=True)
        info = hooks.lstat()
        if getattr(info, "st_file_attributes", 0) & 0x400 or not stat.S_ISDIR(info.st_mode):
            raise ToolError("The controlled Git hooks directory cannot be a junction or symbolic link.")
        if any(hooks.iterdir()):
            raise ToolError("The controlled Git hooks directory must remain empty.")
        return hooks

    def _git_prefix(self, git: str, cwd: Path) -> list[str]:
        return [
            git, "--no-pager", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false",
            "-c", "core.autocrlf=true", "-c", f"core.hooksPath={_io_path(self._empty_hooks_dir())}",
            "-c", f"core.attributesFile={os.devnull}", "-c", f"core.excludesFile={os.devnull}",
            "-C", str(_io_path(cwd)),
        ]

    def _run_git(self, git: str, cwd: Path, arguments: list[str], *, timeout: float = 15) -> bytes:
        code, stdout, stderr = _run_limited(self._git_prefix(git, cwd) + arguments, cwd, timeout=timeout, env=_git_environment())
        if code:
            message = stderr.decode("utf-8", errors="replace").strip()[:600]
            raise ToolError(f"Git {arguments[0]} failed: {message or 'unknown error'}")
        return stdout

    def _check_git_config(self, git_dir: Path) -> None:
        config = self.files.resolve(str(git_dir / "config"), missing_ok=True)
        if not config.exists():
            return
        with self.files.open_checked(config) as stream:
            content = stream.read(1024 * 1024 + 1)
        content = re.sub(rb"\\\r?\n", b"", content).removeprefix(b"\xef\xbb\xbf")
        blocked = rb"(?im)^[ \t]*(?:\[[ \t]*(?:include(?:if)?|filter)(?=[ \t.\]])|[ \t]*hooksPath[ \t]*=)"
        if len(content) > 1024 * 1024 or re.search(blocked, content):
            raise ToolError("Git configuration that loads external files, filters, or custom hooks is blocked for subagent worktrees.")

    def _prepare_worktree(self, cwd: Path, subagent_id: str) -> tuple[Path, Path, str]:
        git = find_git()
        if not git:
            raise ToolError("Git for Windows was not found on PATH.")
        raw_root = self._run_git(git, cwd, ["rev-parse", "--show-toplevel"]).decode("utf-8", errors="replace").strip()
        if not raw_root:
            raise ToolError("worktree_code requires a valid Git repository.")
        repo_root = self.files.resolve(raw_root, allow_root=True)
        self.files.checked_directory(repo_root)
        git_marker = self.files.resolve(str(repo_root / ".git"), missing_ok=True)
        if not git_marker.is_dir():
            raise ToolError("worktree_code requires a main Git checkout with local .git metadata.")
        self.files.checked_directory(git_marker)
        self._check_git_config(git_marker)
        if self._run_git(git, repo_root, ["status", "--porcelain=v1", "--untracked-files=all"]).strip():
            raise ToolError("worktree_code requires a clean Git working tree before isolation.")
        base_commit = self._run_git(git, repo_root, ["rev-parse", "HEAD"]).decode("ascii", errors="replace").strip()
        if not base_commit:
            raise ToolError("The Git repository has no HEAD commit.")
        worktrees = self.storage_dir / "worktrees"
        worktrees.mkdir(exist_ok=True)
        info = worktrees.lstat()
        if getattr(info, "st_file_attributes", 0) & 0x400:
            raise ToolError("Subagent worktree storage cannot be a junction or symbolic link.")
        container = worktrees / subagent_id
        try:
            container.mkdir()
        except FileExistsError:
            raise ToolError("A worktree with that subagent ID already exists.") from None
        (container / ".owner").write_text(self._owner, encoding="ascii")
        worktree = container / "checkout"
        try:
            self._run_git(git, repo_root, ["worktree", "add", "--detach", str(worktree), "HEAD"], timeout=30)
        except BaseException:
            self._cleanup_worktree_path(repo_root, worktree)
            raise
        return repo_root, worktree, base_commit

    def dispatch(
        self, action: Literal["start", "cancel", "review_worktree", "apply_worktree", "discard_worktree"] = "start",
        agent: Literal["codex", "stepcode"] = "codex", prompt: str = "", cwd: str = "",
        mode: Literal["ask", "review", "worktree_code"] = "ask", subagent_id: str | None = None,
        files_context: list[str] | None = None, model: str | None = None, reasoning_effort: str | None = None,
    ) -> dict:
        if action == "cancel":
            if not subagent_id:
                raise ToolError("cancel requires subagent_id.")
            return self.cancel(subagent_id)
        if action in ("review_worktree", "apply_worktree", "discard_worktree"):
            if not subagent_id:
                raise ToolError(f"{action} requires subagent_id.")
            return getattr(self, action)(subagent_id)
        if action != "start":
            raise ToolError("Unsupported subagent action.")
        if agent not in {"codex", "stepcode"}:
            raise ToolError("agent must be codex or stepcode.")
        if mode not in {"ask", "review", "worktree_code"}:
            raise ToolError("mode must be ask, review, or worktree_code.")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 200000:
            raise ToolError("Provide a non-empty prompt of at most 200,000 characters.")
        check_protected_command(prompt)
        if not cwd:
            raise ToolError("Provide cwd for the subagent.")
        run_cwd = self.files.resolve(cwd, allow_root=True)
        self.files.checked_directory(run_cwd)
        record_id = _safe_id(subagent_id or uuid.uuid4().hex)
        with self._lock:
            if self._closed:
                raise ToolError("The subagent manager is shutting down.")
            if record_id in self._agents:
                raise ToolError("That subagent ID already exists.")
            if sum(agent.finished_at is None for agent in self._agents.values()) >= ACTIVE_LIMIT:
                raise ToolError(f"At most {ACTIVE_LIMIT} subagents may run at once.")
        full_prompt = self._prompt_with_context(prompt, files_context)
        if agent == "stepcode" and len(full_prompt) > 24000:
            raise ToolError("StepCode prompt plus context must fit within 24,000 characters.")
        repo_root = worktree = base_commit = None
        if mode == "worktree_code":
            repo_root, worktree, base_commit = self._prepare_worktree(run_cwd, record_id)
            run_cwd = worktree
        process = handle = None
        try:
            with self._lock:
                if self._closed:
                    raise ToolError("The subagent manager is shutting down.")
                if sum(agent.finished_at is None for agent in self._agents.values()) >= ACTIVE_LIMIT:
                    raise ToolError(f"At most {ACTIVE_LIMIT} subagents may run at once.")
            argv = build_command(agent, run_cwd, mode, full_prompt, model, reasoning_effort)
            process, handle = _launch_job(argv, run_cwd, full_prompt.encode("utf-8") if agent == "codex" else b"")
            record = _Subagent(
                record_id, agent, full_prompt, self.files.resolve(cwd, allow_root=True), run_cwd, mode,
                argv, process, handle, worktree=worktree, repo_root=repo_root, base_commit=base_commit,
            )
            with self._lock:
                if self._closed:
                    raise ToolError("The subagent manager is shutting down.")
                if record_id in self._agents:
                    raise ToolError("That subagent ID already exists.")
                self._agents[record_id] = record
            readers = [
                threading.Thread(target=self._read_stream, args=(record, process.stdout, record.stdout), daemon=True),
                threading.Thread(target=self._read_stream, args=(record, process.stderr, record.stderr), daemon=True),
            ]
            for reader in readers:
                reader.start()
            threading.Thread(target=self._watch, args=(record, readers), daemon=True).start()
            self._emit(record, immediate=True)
            with self._lock:
                return self._with_output_locked(record, 2000)
        except BaseException:
            if process is not None and handle is not None:
                with suppress(pywintypes.error, OSError):
                    win32job.TerminateJobObject(handle, 1)
                with suppress(OSError):
                    process.wait(timeout=5)
                with suppress(pywintypes.error, OSError):
                    handle.Close()
            if worktree is not None and repo_root is not None:
                self._cleanup_worktree_path(repo_root, worktree)
            raise

    def _read_stream(self, record: _Subagent, stream, target: bytearray) -> None:
        with stream:
            while chunk := stream.read1(8192):
                with self._lock:
                    target.extend(chunk)
                    if len(target) > OUTPUT_LIMIT:
                        del target[:-OUTPUT_LIMIT]
                self._emit(record)

    def _watch(self, record: _Subagent, readers: list[threading.Thread]) -> None:
        code = record.process.wait()
        for reader in readers:
            reader.join(timeout=3)
        with suppress(pywintypes.error, OSError):
            record.handle.Close()
        finished = time.monotonic()
        if record.worktree is not None and not record.cancelled:
            try:
                self._collect_worktree(record)
            except ToolError as error:
                record.error = str(error)
        with self._lock:
            record.exit_code = code
            record.finished_at = finished
            record.finished_event.set()
            finished = sorted((item for item in self._agents.values() if item.finished_at is not None and item.worktree is None),
                              key=lambda item: item.finished_at or 0)
            for old in finished[:-FINISHED_LIMIT]:
                self._agents.pop(old.id, None)
        self._emit(record, immediate=True)

    def _collect_worktree(self, record: _Subagent) -> None:
        if record.worktree is None or record.repo_root is None:
            return
        git = find_git()
        if not git:
            raise ToolError("Git for Windows was not found on PATH.")
        record.status_short = self._run_git(git, record.worktree, ["status", "--short"]).decode("utf-8", errors="replace")[:4000]
        record.diff = self._run_git(git, record.worktree, [
            "diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all", record.base_commit, "--",
        ]).decode("utf-8", errors="replace")[:DIFF_LIMIT]

    def cancel(self, subagent_id: str) -> dict:
        record_id = _safe_id(subagent_id)
        with self._lock:
            record = self._agents.get(record_id)
            if record is None:
                raise ToolError("The subagent ID is unknown or has expired.")
            if record.finished_at is not None:
                return {**self._with_output_locked(record, 8000), "already_finished": True}
            exited = record.process.poll() is not None
            if not exited:
                record.cancelled = True
                with suppress(pywintypes.error, OSError):
                    win32job.TerminateJobObject(record.handle, 1)
        if not record.finished_event.wait(8):
            raise ToolError("The subagent is still finalizing. Poll subagent_status for its result.")
        if exited:
            with self._lock:
                return {**self._with_output_locked(record, 8000), "already_finished": True}
        with record.worktree_lock:
            cleaned = self._cleanup_worktree(record)
        self._emit(record, immediate=True)
        with self._lock:
            result = self._with_output_locked(record, 8000)
        result["worktree_cleaned"] = cleaned
        return result

    def status(self, subagent_id: str | None = None, wait_seconds: float = 0.0, tail_chars: int = 8000) -> dict:
        try:
            wait_seconds = float(wait_seconds)
        except (TypeError, ValueError):
            raise ToolError("wait_seconds must be a number between 0 and 25.") from None
        if not 0 <= wait_seconds <= 25 or wait_seconds != wait_seconds:
            raise ToolError("wait_seconds must be between 0 and 25.")
        if type(tail_chars) is not int or not 0 <= tail_chars <= OUTPUT_LIMIT:
            raise ToolError(f"tail_chars must be between 0 and {OUTPUT_LIMIT}.")
        if subagent_id is None:
            with self._lock:
                return {"subagents": [self._summary_locked(record) for record in reversed(list(self._agents.values()))]}
        record_id = _safe_id(subagent_id)
        with self._lock:
            record = self._agents.get(record_id)
            if record is None:
                raise ToolError("The subagent ID is unknown or has expired.")
        if wait_seconds:
            record.finished_event.wait(wait_seconds)
        with self._lock:
            return self._with_output_locked(record, tail_chars)

    def snapshot_state(self) -> list[dict]:
        with self._lock:
            return [self._summary_locked(record) for record in reversed(list(self._agents.values()))]

    def _worktree_changes(self, record: _Subagent) -> list[tuple[str, str]]:
        if record.worktree is None:
            raise ToolError("The subagent has no isolated worktree.")
        git = find_git()
        if not git:
            raise ToolError("Git for Windows was not found on PATH.")
        raw = self._run_git(git, record.worktree, ["diff", "--name-status", "-z", "--no-renames", record.base_commit, "--"])
        if len(raw) >= OUTPUT_LIMIT:
            raise ToolError("The Git change list exceeds the output budget.")
        parts = raw.split(b"\0")
        if parts and parts[-1] == b"":
            parts.pop()
        if len(parts) % 2:
            raise ToolError("Git returned an invalid worktree change list.")
        changes: list[tuple[str, str]] = []
        for index in range(0, len(parts), 2):
            status = parts[index].decode("ascii", errors="replace")[:1]
            relative = os.fsdecode(parts[index + 1])
            changes.append((status, relative))
        untracked = self._run_git(git, record.worktree, ["ls-files", "--others", "--exclude-standard", "-z"])
        if len(untracked) >= OUTPUT_LIMIT:
            raise ToolError("The Git change list exceeds the output budget.")
        changes.extend(("A", os.fsdecode(item)) for item in untracked.split(b"\0") if item)
        return changes

    @staticmethod
    def _validate_relative(relative: str) -> PurePosixPath:
        if not relative or "\\" in relative or "\0" in relative:
            raise ToolError("Git returned an unsafe worktree path.")
        path = PurePosixPath(relative)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise ToolError("Git returned a path outside the worktree.")
        if any(part.casefold() == ".git" for part in path.parts):
            raise ToolError("Git metadata cannot be synchronized into the working tree.")
        return path

    def _scoped_target(self, repo_root: Path, relative: str) -> Path:
        path = self._validate_relative(relative)
        for part in path.parts:
            self.files._validate_component(part)
        target = repo_root.joinpath(*path.parts)
        if not target.is_relative_to(repo_root):
            raise ToolError("The worktree path escapes the original repository.")
        self.files._check_not_excluded(target)
        probe = target
        while not probe.exists() and probe != repo_root.parent:
            probe = probe.parent
        self.files.resolve(str(probe), allow_root=True)
        if target.exists() or target.is_symlink():
            resolved = self.files.resolve(str(target), missing_ok=True)
            if resolved != target:
                raise ToolError("The worktree destination changed or is linked.")
        return target

    @contextmanager
    def _claim_worktree(self, subagent_id: str):
        with self._lock:
            record = self._agents.get(_safe_id(subagent_id))
            if record is None or record.mode != "worktree_code":
                raise ToolError("No isolated worktree exists for this subagent.")
            if record.finished_at is None:
                raise ToolError("Wait for the subagent to finish before reviewing its worktree.")
            if not record.worktree_lock.acquire(blocking=False):
                raise ToolError("Another operation is already reviewing or updating this worktree.")
        try:
            if record.worktree and not self._owns_worktree(record.worktree):
                raise ToolError("The worktree ownership marker is missing or invalid.")
            yield record
        finally:
            record.worktree_lock.release()

    def _stage_worktree(self, record: _Subagent) -> list[dict]:
        changes = self._worktree_changes(record)
        if len(changes) > _MAX_WORKTREE_FILES:
            raise ToolError(f"A worktree may apply at most {_MAX_WORKTREE_FILES} changed files.")
        staged = []
        remaining = _MAX_WORKTREE_BYTES
        seen = set()
        for status, relative in changes:
            target = self._scoped_target(record.repo_root, relative)
            if status not in {"A", "M", "D"} or target in seen:
                raise ToolError(f"Unsupported or duplicate worktree change: {relative}")
            seen.add(target)
            original = content = None
            exists = _io_path(target).exists()
            if exists == (status == "A"):
                raise ToolError(f"Worktree original conflicts with the change: {relative}")
            if exists:
                original = self.files.read_bounded(target, min(remaining, MUTATION_BYTES_LIMIT),
                                                   "Original content exceeds the worktree apply budget.")
                remaining -= len(original)
            if status != "D":
                source = record.worktree.joinpath(*PurePosixPath(relative).parts)
                with _io_path(source).open("rb") as stream:
                    final, info = _handle_details(msvcrt.get_osfhandle(stream.fileno()))
                    if (final != source or info.attributes & REPARSE or info.links != 1
                            or not stat.S_ISREG(os.fstat(stream.fileno()).st_mode)):
                        raise ToolError(f"Worktree source is not a safe regular file: {relative}")
                    size = os.fstat(stream.fileno()).st_size
                    if size > min(remaining, MUTATION_BYTES_LIMIT):
                        raise ToolError("New content exceeds the worktree apply budget.")
                    content = stream.read(size + 1)
                    if len(content) != size:
                        raise ToolError(f"Worktree source changed during review: {relative}")
                    remaining -= size
            staged.append({
                "target": target, "path": relative, "original": original, "content": content,
                "before_sha256": hashlib.sha256(original).hexdigest() if original is not None else None,
                "after_sha256": hashlib.sha256(content).hexdigest() if content is not None else None,
                "status": {"A": "created", "M": "modified", "D": "deleted"}[status],
            })
        return staged

    @staticmethod
    def _hashes(staged: list[dict]) -> dict:
        return {item["path"]: (item["before_sha256"], item["after_sha256"]) for item in staged}

    def review_worktree(self, subagent_id: str) -> dict:
        with self._claim_worktree(subagent_id) as record:
            if record.applied or record.discarded or not record.worktree:
                raise ToolError("The worktree has already been applied or discarded.")
            staged = self._stage_worktree(record)
            record.reviewed_hashes = self._hashes(staged)
            remaining = DIFF_LIMIT
            files = []
            for item in staged:
                before, after = item["original"], item["content"]
                diff, clipped = build_unified_diff(item["path"], before[:DIFF_LIMIT] if before else before,
                                                   after[:DIFF_LIMIT] if after else after, remaining)
                files.append({**{k: item[k] for k in ("path", "status", "before_sha256", "after_sha256")},
                              "diff": diff[:remaining], "truncated": clipped or len(diff) > remaining
                              or max(len(before or b""), len(after or b"")) > DIFF_LIMIT})
                remaining = max(0, remaining - len(diff))
            return {"action": "review_worktree", "subagent_id": record.id, "status": self._status_locked(record),
                    "exit_code": record.exit_code, "base_commit": record.base_commit, "files": files}

    def _verify_original(self, target: Path, expected: str | None) -> None:
        target = self.files.resolve(str(target), missing_ok=True, missing_parents_ok=True)
        actual = None
        if _io_path(target).exists():
            with self.files.open_checked(target) as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != expected:
            raise ToolError(f"Worktree SHA-256 conflict: {self.files.display_path(target)}")

    def _write_version(self, target: Path, data: bytes | None, expected: str | None) -> None:
        if data is None:
            with self.files.write_parent(target) as recheck:
                recheck()
                self._verify_original(target, expected)
                _io_path(target).unlink()
        else:
            self.files.replace_file(str(target), data, expected, overwrite=False)

    def _commit_worktree(self, staged: list[dict]) -> dict | None:
        if not staged:
            return None
        written, created_dirs = [], []
        for item in staged:
            self._verify_original(item["target"], item["before_sha256"])
        try:
            for item in staged:
                target = self.files.resolve_with_parents(str(item["target"]), create_parents=True, created_dirs=created_dirs)
                self._write_version(target, item["content"], item["before_sha256"])
                written.append(item)
            checkpoint = self.checkpoints.record_mutation({
                "op": "apply_worktree", "changes": [
                    {"abs_path": str(item["target"]), "status": item["status"],
                     "before_bytes": item["original"], "after_bytes": item["content"]} for item in staged
                ],
            })
            if not checkpoint:
                raise ToolError("The worktree checkpoint could not be recorded.")
            return checkpoint
        except BaseException as error:
            for item in reversed(written):
                try:
                    self._write_version(item["target"], item["original"], item["after_sha256"])
                except (ToolError, OSError) as rollback_error:
                    error.add_note(f"Could not restore {item['path']}: {rollback_error}")
            for directory in reversed(created_dirs):
                with suppress(OSError):
                    _io_path(directory).rmdir()
            raise

    def apply_worktree(self, subagent_id: str) -> dict:
        with self._claim_worktree(subagent_id) as record:
            if record.applied:
                return {**self._summary_locked(record), "already_applied": True}
            if self._status_locked(record) != "completed" or record.exit_code != 0 or record.discarded:
                raise ToolError("Apply requires a completed subagent with exit code 0 and a retained worktree.")
            git = find_git()
            if not git:
                raise ToolError("Git for Windows was not found on PATH.")
            with self.files.lock:
                head = self._run_git(git, record.repo_root, ["rev-parse", "HEAD"]).decode("ascii").strip()
                if head != record.base_commit:
                    raise ToolError("The original repository HEAD changed; review the changes again.")
                if self._run_git(git, record.repo_root, ["status", "--porcelain=v1", "--untracked-files=all"]).strip():
                    raise ToolError("The original repository now has uncommitted changes.")
                staged = self._stage_worktree(record)
                if record.reviewed_hashes is not None and record.reviewed_hashes != self._hashes(staged):
                    raise ToolError("Worktree SHA-256 conflict since review; review the current diff.")
                checkpoint = self._commit_worktree(staged)
            with self._lock:
                record.applied = True
                record.checkpoint_id = checkpoint["checkpoint_id"] if checkpoint else None
            cleaned = self._cleanup_worktree(record)
            self._emit(record, immediate=True)
            return {"action": "apply_worktree", "subagent_id": record.id, "applied": True,
                    "files": [i["path"] for i in staged if i["content"] is not None],
                    "deleted": [i["path"] for i in staged if i["content"] is None],
                    "checkpoint_id": record.checkpoint_id,
                    "checkpoint": {k: checkpoint[k] for k in ("checkpoint_id", "recoverable")} if checkpoint else None,
                    "worktree_cleaned": cleaned}

    def discard_worktree(self, subagent_id: str) -> dict:
        with self._claim_worktree(subagent_id) as record:
            cleaned = self._cleanup_worktree(record)
            if not cleaned:
                raise ToolError("The owned worktree could not be removed.")
            with self._lock:
                record.discarded = not record.applied
            self._emit(record, immediate=True)
            return {**self._summary_locked(record), "action": "discard_worktree", "worktree_cleaned": True}

    def _owns_worktree(self, worktree: Path) -> bool:
        container = worktree.parent
        if worktree.name != "checkout" or container.parent != self.storage_dir / "worktrees":
            return False
        marker = container / ".owner"
        try:
            if (marker.resolve(strict=True) != marker or marker.stat().st_nlink != 1
                    or marker.stat().st_size != len(self._owner)):
                return False
            if worktree.is_symlink() or worktree.exists() and worktree.resolve(strict=True) != worktree:
                return False
            return marker.read_text(encoding="ascii") == self._owner
        except (OSError, UnicodeError):
            return False

    def _cleanup_worktree_path(self, repo_root: Path, worktree: Path) -> bool:
        if not self._owns_worktree(worktree):
            return False
        try:
            if (worktree / ".git").exists():
                git = find_git()
                if not git:
                    return False
                self._run_git(git, repo_root, ["worktree", "remove", "--force", "--", str(worktree)], timeout=20)
            elif worktree.exists():
                shutil.rmtree(worktree)
            container = worktree.parent
            if set(container.iterdir()) != {container / ".owner"}:
                return False
            (container / ".owner").unlink()
            container.rmdir()
            return True
        except (OSError, ToolError):
            return False

    def _cleanup_worktree(self, record: _Subagent) -> bool:
        if record.worktree is None or record.repo_root is None:
            return True
        if not self._cleanup_worktree_path(record.repo_root, record.worktree):
            return False
        with self._lock:
            record.worktree = None
        return True

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            active = [record for record in self._agents.values() if record.finished_at is None]
            for record in active:
                record.cancelled = True
                with suppress(pywintypes.error, OSError):
                    win32job.TerminateJobObject(record.handle, 1)
        deadline = time.monotonic() + 8
        for record in active:
            record.finished_event.wait(max(0, deadline - time.monotonic()))
        with self._lock:
            records = list(self._agents.values())
        for record in records:
            if record.finished_event.is_set():
                with record.worktree_lock:
                    self._cleanup_worktree(record)
