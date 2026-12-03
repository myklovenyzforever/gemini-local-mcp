import base64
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
from typing import Any, BinaryIO

import pywintypes
import win32api
import win32con
import win32job

from fastmcp.exceptions import ToolError


ACTIVE_LIMIT = 15
FINISHED_LIMIT = 30
OUTPUT_LIMIT = 128 * 1024
POWERSHELL_UTF8 = (
    "[Console]::InputEncoding = [Text.UTF8Encoding]::new($false); "
    "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
    "$OutputEncoding = [Text.UTF8Encoding]::new($false);\n"
)

# The isolated launcher waits for assignment to the Windows job before it starts the shell.
_JOB_LAUNCHER = (
    "import subprocess, sys\n"
    "if sys.stdin.buffer.read(1) != b'1':\n"
    "    sys.exit(1)\n"
    "sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL))\n"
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
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)
    finished: threading.Event = field(default_factory=threading.Event)
    stopped: bool = False
    finished_at: float | None = None
    exit_code: int | None = None


def _launch(command: str, cwd: Path, shell: str) -> tuple[subprocess.Popen, Any]:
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
        with process.stdin:
            process.stdin.write(b"1")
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
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, _Job] = {}
        self._closed = False

    def start(self, command: str, cwd: Path, shell: str) -> dict:
        if not command.strip():
            raise ToolError("Provide a non-empty command to start a job.")
        with self._lock:
            if self._closed:
                raise ToolError("The background job manager is shutting down.")
            if sum(job.finished_at is None for job in self._jobs.values()) >= ACTIVE_LIMIT:
                raise ToolError("At most 15 background jobs may run at once.")
            try:
                process, handle = _launch(command, cwd, shell)
            except (OSError, pywintypes.error) as exc:
                raise ToolError(f"Could not start the Windows job: {exc}") from None
            job = _Job(uuid.uuid4().hex, command, cwd, process, handle)
            self._jobs[job.id] = job

            readers = [
                threading.Thread(target=self._read, args=(process.stdout, job.stdout), daemon=True),
                threading.Thread(target=self._read, args=(process.stderr, job.stderr), daemon=True),
            ]
            for reader in readers:
                reader.start()
            threading.Thread(target=self._watch, args=(job, readers), daemon=True).start()
            return self._summary(job)

    def _read(self, stream: BinaryIO, output: bytearray) -> None:
        with stream:
            while chunk := stream.read1(8192):
                with self._lock:
                    output.extend(chunk)
                    if len(output) > OUTPUT_LIMIT:
                        del output[: len(output) - OUTPUT_LIMIT]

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

    @staticmethod
    def _summary(job: _Job) -> dict:
        if job.finished_at is None:
            status = "running"
        elif job.stopped:
            status = "stopped"
        else:
            status = "completed" if job.exit_code == 0 else "failed"
        return {
            "job_id": job.id, "status": status, "pid": job.process.pid, "command": job.command,
            "cwd": str(job.cwd), "elapsed_seconds": round((job.finished_at or time.monotonic()) - job.started, 3),
            "exit_code": job.exit_code,
        }

    def status(self, job_id: str | None = None, tail_chars: int = 8000) -> dict:
        with self._lock:
            if job_id is None:
                return {"jobs": [self._summary(job) for job in reversed(self._jobs.values())]}
            job = self._jobs.get(job_id)
            if job is None:
                raise ToolError("The background job ID is unknown or has expired.")
            result = self._summary(job)
            tail_chars = min(max(tail_chars, 0), OUTPUT_LIMIT)
            for name, output in (("stdout", job.stdout), ("stderr", job.stderr)):
                result[name] = output.decode("utf-8", errors="replace")[-tail_chars:] if tail_chars else ""
            return result

    @staticmethod
    def _terminate(job: _Job) -> None:
        if job.handle is not None and job.process.poll() is None:
            job.stopped = True
            win32job.TerminateJobObject(job.handle, 1)

    def stop(self, job_id: str) -> dict:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ToolError("The background job ID is unknown or has expired.")
            try:
                self._terminate(job)
            except pywintypes.error as exc:
                raise ToolError(f"Could not stop the Windows job: {exc}") from None
        if not job.finished.wait(5):
            raise ToolError("The Windows job did not stop within 5 seconds.")
        with self._lock:
            return self._summary(job)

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
