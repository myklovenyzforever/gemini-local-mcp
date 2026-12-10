"""Capture a managed service's two pipes without leaving Windows log files locked by the child."""

import argparse
from contextlib import suppress
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import BinaryIO


MAX_BYTES = 5 * 1024 * 1024
BACKUPS = 3
ROTATION_RETRY_STEP = 1024 * 1024


def _rotate_files(path: Path, backups: int = BACKUPS) -> bool:
    """Rotate path -> path.1 -> ... -> path.N only if active path can be moved safely."""
    for index in range(backups, 0, -1):
        previous = Path(f"{path}.{index - 1}") if index > 1 else path
        if previous.exists():
            previous.replace(f"{path}.{index}")
    return True


def drain_log(source: BinaryIO, path: Path, max_bytes: int = MAX_BYTES) -> None:
    warned_locked = False
    next_limit = max_bytes
    with source:
        output = path.open("ab", buffering=0)
        try:
            size = output.tell()
            while chunk := source.read1(min(65536, max_bytes)):
                if size + len(chunk) > next_limit:
                    output.close()
                    rotated = False
                    try:
                        rotated = _rotate_files(path)
                    except (PermissionError, OSError) as exc:
                        if not warned_locked:
                            warned_locked = True
                            with suppress(OSError):
                                sys.stderr.write(
                                    f"[service_logs] rotation deferred for {path.name}: {exc}\n"
                                )
                                sys.stderr.flush()
                    if rotated:
                        output = path.open("wb", buffering=0)
                        size = 0
                        next_limit = max_bytes
                        warned_locked = False
                    else:
                        # Never truncate active log contents when rename is denied; keep appending.
                        output = path.open("ab", buffering=0)
                        size = output.tell()
                        next_limit = size + max(len(chunk), min(max_bytes, ROTATION_RETRY_STEP))
                output.write(chunk)
                size += len(chunk)
        finally:
            output.close()


def _attach_kill_on_close_job(pid: int):
    if sys.platform != "win32":
        return None
    try:
        import win32api
        import win32con
        import win32job

        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        proc = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
        try:
            win32job.AssignProcessToJobObject(job, proc)
        finally:
            proc.Close()
        return job
    except Exception:
        return None


def _terminate_tree(child: subprocess.Popen, job) -> None:
    if job is not None:
        with suppress(Exception):
            import win32job

            win32job.TerminateJobObject(job, 1)
    if child.poll() is None:
        with suppress(OSError):
            child.terminate()
        with suppress(subprocess.TimeoutExpired, OSError):
            child.wait(timeout=3)
    if child.poll() is None:
        with suppress(OSError):
            child.kill()
        with suppress(subprocess.TimeoutExpired, OSError):
            child.wait(timeout=3)


def run_logged(command: list[str], directory: Path, name: str) -> int:
    directory.mkdir(parents=True, exist_ok=True)
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    child = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=creationflags,
    )
    job = _attach_kill_on_close_job(child.pid)
    try:
        with ThreadPoolExecutor(2) as readers:
            stdout = readers.submit(drain_log, child.stdout, directory / f"{name}.log")
            stderr = readers.submit(drain_log, child.stderr, directory / f"{name}.error.log")
            try:
                stdout.result()
                stderr.result()
            except BaseException:
                _terminate_tree(child, job)
                raise
        return child.wait()
    finally:
        if child.poll() is None:
            _terminate_tree(child, job)
        if job is not None:
            with suppress(Exception):
                job.Close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=("mcp", "tray", "identity", "tunnel"))
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not args.command:
        parser.error("a service command is required")
    raise SystemExit(run_logged(args.command, Path(__file__).resolve().parent / ".private", args.service))
