import base64
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable

import pywintypes
import win32api
import win32con
import win32job

from fastmcp.exceptions import ToolError

from settings import check_protected_command


ACTIVE_LIMIT = 15
FINISHED_LIMIT = 30
OUTPUT_LIMIT = 128 * 1024
HUD_TAIL_CHARS = 6000
CHANGE_INTERVAL = 0.25
logger = logging.getLogger(__name__)
POWERSHELL_UTF8 = (
    "[Console]::InputEncoding = [Text.UTF8Encoding]::new($false); "
    "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
    "$OutputEncoding = [Text.UTF8Encoding]::new($false);\n"
)

# The isolated launcher waits for assignment to the Windows job before it starts the shell.
_JOB_LAUNCHER = (
    "import subprocess, sys\n"
    "if sys.stdin.buffer.raw.read(1) != b'1':\n"
    "    sys.exit(1)\n"
    "sys.exit(subprocess.call(sys.argv[1:], stdin=sys.stdin))\n"
)


def shell_command(command: str, shell: str) -> list[str]:
    if shell == "powershell":
        executable = shutil.which("pwsh") or shutil.which("powershell.exe") or "powershell.exe"
        encoded = base64.b64encode((POWERSHELL_UTF8 + command).encode("utf-16le")).decode("ascii")
        return [executable, "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]
    return ["cmd.exe", "/d", "/c", command]


@dataclass
class _Job:
    id: str
    command: str
    cwd: Path
    process: subprocess.Popen
    handle: Any
    started: float = field(default_factory=time.monotonic)
    started_at: float = field(default_factory=time.time)
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)
    finished: threading.Event = field(default_factory=threading.Event)
    stopped: bool = False
    finished_at: float | None = None
    exit_code: int | None = None
    last_change: float = 0.0
    change_timer: threading.Timer | None = None


def launch_shell(command: str, cwd: Path, shell: str, *, pipe_input: bool = False) -> tuple[subprocess.Popen, Any]:
    handle = win32job.CreateJobObject(None, "")
    process = None
    try:
        info = win32job.QueryInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation, info)
        args = shell_command(command, shell)
        if shell == "cmd":
            args[-1] = "chcp 65001 >NUL & " + args[-1]
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _JOB_LAUNCHER, *args],
            cwd=cwd, env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        member = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, process.pid)
        try:
            win32job.AssignProcessToJobObject(handle, member)
        finally:
            member.Close()
        process.stdin.write(b"1")
        process.stdin.flush()
        if not pipe_input:
            process.stdin.close()
            process.stdin = None
        return process, handle
    except BaseException:
        handle.Close()
        if process is not None:
            with suppress(OSError):
                process.kill()
            process.wait()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        raise


class BackgroundJobManager:
    def __init__(self, on_change: Callable[[dict], None] | None = None) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, _Job] = {}
        self._closed = False
        self._on_change = on_change

    def set_on_change(self, callback: Callable[[dict], None] | None) -> None:
        with self._lock:
            self._on_change = callback

    def _notify(self, job: _Job, *, immediate: bool = False) -> None:
        if self._on_change is None:
            return
        now = time.monotonic()
        remaining = CHANGE_INTERVAL - (now - job.last_change)
        if not immediate and remaining > 0:
            if job.change_timer is None:
                job.change_timer = threading.Timer(remaining, self._flush_notification, args=(job,))
                job.change_timer.daemon = True
                job.change_timer.start()
            return
        if job.change_timer is not None:
            job.change_timer.cancel()
            job.change_timer = None
        job.last_change = now
        try:
            self._on_change(self._with_output(job, HUD_TAIL_CHARS))
        except Exception:
            logger.exception("Background job change callback failed")

    def _flush_notification(self, job: _Job) -> None:
        with self._lock:
            if job.change_timer is threading.current_thread():
                job.change_timer = None
                self._notify(job, immediate=True)

    def start(self, command: str, cwd: Path, shell: str) -> dict:
        if not command.strip():
            raise ToolError("Provide a non-empty command to start a job.")
        check_protected_command(command)
        with self._lock:
            if self._closed:
                raise ToolError("The background job manager is shutting down.")
            if sum(job.finished_at is None for job in self._jobs.values()) >= ACTIVE_LIMIT:
                raise ToolError("At most 15 background jobs may run at once.")
            try:
                process, handle = launch_shell(command, cwd, shell)
            except (OSError, pywintypes.error) as exc:
                raise ToolError(f"Could not start the Windows job: {exc}") from None
            job = _Job(uuid.uuid4().hex, command, cwd, process, handle)
            self._jobs[job.id] = job
            self._notify(job, immediate=True)

            readers = [
                threading.Thread(target=self._read, args=(job, process.stdout, job.stdout), daemon=True),
                threading.Thread(target=self._read, args=(job, process.stderr, job.stderr), daemon=True),
            ]
            for reader in readers:
                reader.start()
            threading.Thread(target=self._watch, args=(job, readers), daemon=True).start()
            return self._summary(job)

    def _read(self, job: _Job, stream: BinaryIO, output: bytearray) -> None:
        with stream:
            while chunk := stream.read1(8192):
                with self._lock:
                    output.extend(chunk)
                    if len(output) > OUTPUT_LIMIT:
                        del output[: len(output) - OUTPUT_LIMIT]
                    self._notify(job)

    def _watch(self, job: _Job, readers: list[threading.Thread]) -> None:
        code = job.process.wait()
        finished = time.monotonic()
        with self._lock:
            if job.handle is not None:
                job.handle.Close()
                job.handle = None
        for reader in readers:
            reader.join()
        with self._lock:
            job.exit_code = code
            job.finished_at = finished
            job.finished.set()
            finished_jobs = sorted(
                (entry for entry in self._jobs.values() if entry.finished_at is not None),
                key=lambda entry: entry.finished_at,
            )
            for entry in finished_jobs[:-FINISHED_LIMIT]:
                del self._jobs[entry.id]
            self._notify(job, immediate=True)

    @staticmethod
    def _summary(job: _Job) -> dict:
        if job.finished_at is None:
            status = "stopping" if job.stopped else "running"
        elif job.stopped:
            status = "stopped"
        else:
            status = "completed" if job.exit_code == 0 else "failed"
        return {
            "job_id": job.id, "status": status, "pid": job.process.pid, "command": job.command,
            "cwd": str(job.cwd), "elapsed_seconds": round((job.finished_at or time.monotonic()) - job.started, 3),
            "exit_code": job.exit_code, "started_at": job.started_at,
            "finished_at": job.started_at + job.finished_at - job.started if job.finished_at is not None else None,
        }

    @classmethod
    def _with_output(cls, job: _Job, tail_chars: int) -> dict:
        result = cls._summary(job)
        for name, output in (("stdout", job.stdout), ("stderr", job.stderr)):
            result[name] = output[-4 * tail_chars:].decode("utf-8", errors="replace")[-tail_chars:] if tail_chars else ""
        return result

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [self._with_output(job, HUD_TAIL_CHARS) for job in reversed(self._jobs.values())]

    def status(self, job_id: str | None = None, tail_chars: int = 8000) -> dict:
        with self._lock:
            if job_id is None:
                return {"jobs": [self._summary(job) for job in reversed(self._jobs.values())]}
            job = self._jobs.get(job_id)
            if job is None:
                raise ToolError("The background job ID is unknown or has expired.")
            return self._with_output(job, min(max(tail_chars, 0), OUTPUT_LIMIT))

    @staticmethod
    def _terminate(job: _Job) -> None:
        if not job.stopped and job.handle is not None and job.process.poll() is None:
            win32job.TerminateJobObject(job.handle, 1)
            job.stopped = True

    def stop(self, job_id: str) -> dict:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ToolError("The background job ID is unknown or has expired.")
            try:
                self._terminate(job)
            except pywintypes.error as exc:
                raise ToolError(f"Could not stop the Windows job: {exc}") from None
            self._notify(job, immediate=True)
        if not job.finished.wait(5):
            raise ToolError("The Windows job did not stop within 5 seconds.")
        with self._lock:
            return self._with_output(job, HUD_TAIL_CHARS)

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            active = [job for job in self._jobs.values() if job.finished_at is None]
            for job in active:
                try:
                    self._terminate(job)
                except pywintypes.error:
                    job.handle.Close()
                    job.handle = None
        deadline = time.monotonic() + 5
        for job in active:
            job.finished.wait(max(0, deadline - time.monotonic()))
