import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Literal

from fastmcp.exceptions import ToolError

from drive_files import ScopedFiles


_ORIGIN_SUFFIXES = {".opju", ".opj"}
_ASPEN_SUFFIXES = {".bkp", ".apw"}
_GRAPH_FORMATS = {"png", "pdf", "svg"}


@contextmanager
def _workspace():
    with tempfile.TemporaryDirectory(prefix="gemini-science-") as raw:
        root = Path(raw)
        try:
            yield root
        finally:
            for path in root.rglob("*"):
                with suppress(OSError):
                    mode = stat.S_IREAD | stat.S_IWRITE | (stat.S_IEXEC if path.is_dir() else 0)
                    path.chmod(mode)


def _copy_readonly(source: Path, destination: Path) -> None:
    shutil.copyfile(source, destination)
    destination.chmod(stat.S_IREAD)


def _validate_timeout(value: int, *, default: int = 180) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1800:
        raise ToolError("Timeout must be an integer between 1 and 1800 seconds.")
    return value


def _has_registry_key(name: str) -> bool:
    try:
        import winreg
    except ImportError:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, name):
            return True
    except OSError:
        return False


def has_science_software() -> dict:
    if os.environ.get("GEMINI_MCP_ENABLE_SCIENCE") == "1":
        return {"available": True, "origin": True, "aspen": True}
    origin = _has_registry_key("Origin.ApplicationSI") or _has_registry_key("Origin.Application")
    aspen = _has_registry_key("Apwn.Document")
    return {"available": bool(origin or aspen), "origin": origin, "aspen": aspen}


_SCIENCE_WORKER = r'''
import json
import math
import pathlib
import sys
import time

if sys.stdin.buffer.read(1) != b"1":
    sys.exit(1)

payload = json.loads(sys.argv[1])
app_name = payload["app"]
action = payload["action"]
source = payload["source"]
output_dir = pathlib.Path(payload["output_dir"]) if payload.get("output_dir") else None
graph_format = payload.get("graph_format", "png")
suffix = payload["suffix"]
app = None
initialized = False


def scalar(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    try:
        return str(value)
    except Exception:
        return None


def node_value(path):
    node = app.Tree.FindNode(path)
    return None if node is None else scalar(node.Value)


def node_elements(path):
    node = app.Tree.FindNode(path)
    if node is None:
        return []
    try:
        return list(node.Elements)
    except Exception:
        return []


def element_name(element):
    try:
        return str(element.Name)
    except Exception:
        return ""


def first_value(paths):
    for path in paths:
        value = node_value(path)
        if value is not None:
            return value
    return None


def origin_name(page):
    for attribute in ("Name", "LongName"):
        try:
            value = getattr(page, attribute)
            if value:
                return str(value)
        except Exception:
            pass
    return "Untitled"


def origin_inspect():
    worksheets = []
    for worksheet_page in app.WorksheetPages:
        try:
            layers = worksheet_page.Layers
        except Exception:
            continue
        for worksheet in layers:
            try:
                worksheets.append({
                    "name": origin_name(worksheet),
                    "rows": int(worksheet.Rows),
                    "cols": int(worksheet.Cols),
                })
            except Exception:
                continue
    graphs = [origin_name(page) for page in app.GraphPages]
    return {"worksheets": worksheets, "graph_pages": graphs}


def valid_export(path):
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        with path.open("rb") as stream:
            head = stream.read(4096)
        if graph_format == "pdf":
            return head.startswith(b"%PDF-")
        if graph_format == "png":
            return head.startswith(b"\x89PNG\r\n\x1a\n")
        return b"<svg" in head.lower()
    except OSError:
        return False


def origin_export():
    output_dir.mkdir(parents=True, exist_ok=True)
    output_text = str(output_dir)
    if any(char in output_text for char in ('"', "\r", "\n", "%")):
        raise RuntimeError("Unsafe temporary export path")
    exports = []
    graph_names = []
    for index, graph_page in enumerate(app.GraphPages, 1):
        name = origin_name(graph_page)
        graph_names.append(name)
        stem = f"graph{index:03d}"
        graph_page.Activate()
        # Fixed template only: callers cannot provide LabTalk/VBA source or arbitrary arguments.
        command = (
            f"expGraph -sw type:={graph_format} path:=\"{output_text}\" "
            f"filename:={stem} overwrite:=replace;"
        )
        app.Execute(command)
        destination = output_dir / f"{stem}.{graph_format}"
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not valid_export(destination):
            time.sleep(0.1)
        if not valid_export(destination):
            raise RuntimeError("Graph export did not produce a valid file")
        exports.append({"name": name, "file": destination.name, "bytes": destination.stat().st_size})
    return {"graph_pages": graph_names, "exports": exports}


def aspen_inspect():
    components = []
    for element in node_elements(r"\Data\Components\Specifications\Input\TYPE"):
        try:
            value = scalar(element.Value)
        except Exception:
            value = None
        components.append({"name": element_name(element), "value": value})
    blocks = []
    for element in node_elements(r"\Data\Blocks"):
        name = element_name(element)
        if not name:
            continue
        block_type = first_value([
            rf"\Data\Blocks\{name}\Input\TYPE",
            rf"\Data\Blocks\{name}\Input\BLOCKTYPE",
        ])
        status = first_value([
            rf"\Data\Blocks\{name}\Output\BLKSTAT",
            rf"\Data\Convergence\Convergence{name}\Output\BLCSTAT",
            rf"\Data\Blocks\{name}\Output\STATUS",
        ])
        blocks.append({"name": name, "type": block_type, "status": status if status is not None else "unknown"})
    streams = []
    for element in node_elements(r"\Data\Streams"):
        name = element_name(element)
        if not name:
            continue
        status = first_value([
            rf"\Data\Streams\{name}\Output\STATUS",
            rf"\Data\Streams\{name}\Output\STRSTAT",
        ])
        streams.append({"name": name, "status": status if status is not None else "listed"})
    return {
        "components": components,
        "blocks": blocks,
        "streams": streams,
        "run_status": node_value(r"\Data\Results Summary\Run-Status\Output\RUNSTAT"),
    }


def aspen_summary():
    app.Engine.Run2()
    streams = []
    for element in node_elements(r"\Data\Streams"):
        name = element_name(element)
        if not name:
            continue
        streams.append({
            "name": name,
            "temperature": first_value([
                rf"\Data\Streams\{name}\Output\TEMP_OUT\MIXED",
                rf"\Data\Streams\{name}\Output\TEMP\MIXED",
            ]),
            "pressure": first_value([
                rf"\Data\Streams\{name}\Output\PRES_OUT\MIXED",
                rf"\Data\Streams\{name}\Output\PRES\MIXED",
            ]),
            "mass_flow": first_value([
                rf"\Data\Streams\{name}\Output\MASSFLMX\MIXED",
                rf"\Data\Streams\{name}\Output\MASSFLOW\MIXED",
            ]),
        })
    return {
        "run_status": node_value(r"\Data\Results Summary\Run-Status\Output\RUNSTAT"),
        "streams": streams,
    }


try:
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    initialized = True
    if app_name == "origin":
        app = win32com.client.DispatchEx("Origin.ApplicationSI")
        app.Visible = 0
        loaded = app.Load(source)
        if loaded is False:
            raise RuntimeError("Origin project could not be loaded")
        result = origin_inspect() if action == "inspect" else origin_export()
    else:
        app = win32com.client.DispatchEx("Apwn.Document")
        app.Visible = False
        app.SuppressDialogs = 1
        if suffix == ".bkp":
            app.InitFromArchive2(source)
        else:
            app.InitFromFile2(source)
        result = aspen_inspect() if action == "inspect" else aspen_summary()
    result.update({"ok": True, "app": app_name, "action": action, "format": suffix[1:]})
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
except Exception:
    print(json.dumps({"ok": False, "error": "science_operation_failed"}, separators=(",", ":")))
    sys.exit(2)
finally:
    if app is not None:
        try:
            app.Exit() if app_name == "origin" else app.Quit()
        except Exception:
            pass
    if initialized:
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass
'''


def _run_science_worker(payload: dict, timeout_sec: int) -> dict:
    process = None
    handle = None
    try:
        import win32api
        import win32con
        import win32job

        handle = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation, info)
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", _SCIENCE_WORKER, encoded],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        )
        member = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, process.pid)
        try:
            win32job.AssignProcessToJobObject(handle, member)
        finally:
            member.Close()
        stdout, _ = process.communicate(input=b"1", timeout=timeout_sec)
        if process.returncode != 0:
            raise ToolError("The scientific software operation failed or is unavailable.")
        lines = stdout.decode("utf-8", errors="replace").strip().splitlines()
        result = json.loads(lines[-1]) if lines else {}
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise ToolError("The scientific software operation failed or is unavailable.")
        return result
    except subprocess.TimeoutExpired:
        if handle is not None:
            with suppress(Exception):
                win32job.TerminateJobObject(handle, 1)
        elif process is not None:
            with suppress(OSError):
                process.kill()
        if process is not None:
            with suppress(Exception):
                process.communicate(timeout=5)
        raise ToolError(f"The scientific software operation timed out after {timeout_sec} seconds.") from None
    except ToolError:
        raise
    except Exception:
        raise ToolError("Could not run the isolated scientific software connector.") from None
    finally:
        if process is not None:
            if process.poll() is None:
                with suppress(OSError):
                    process.kill()
                with suppress(Exception):
                    process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                with suppress(Exception):
                    stream.close()
        if handle is not None:
            with suppress(Exception):
                handle.Close()


def _validate_graph_file(filename: str, data: bytes, graph_format: str) -> None:
    if not re.fullmatch(rf"graph\d{{3,}}\.{graph_format}", filename):
        raise ToolError("The scientific software returned an unsafe export filename.")
    if graph_format == "pdf":
        valid = data.startswith(b"%PDF-")
    elif graph_format == "png":
        valid = data.startswith(b"\x89PNG\r\n\x1a\n")
    else:
        valid = b"<svg" in data[:4096].lower()
    if not valid:
        raise ToolError("The scientific software produced an invalid graph export.")


def science_connector(
    files: ScopedFiles,
    app: Literal["origin", "aspen"],
    action: Literal["probe", "inspect", "export_graphs", "run_summary"],
    path: str = "",
    output_dir: str | None = None,
    graph_format: Literal["png", "pdf", "svg"] = "png",
    timeout_sec: int = 180,
) -> dict:
    if app not in {"origin", "aspen"}:
        raise ToolError("Choose origin or aspen.")
    allowed = {"probe", "inspect", "export_graphs"} if app == "origin" else {"probe", "inspect", "run_summary"}
    if action not in allowed:
        raise ToolError(f"The {app} connector does not support {action}.")
    if action == "probe":
        return has_science_software()
    if graph_format not in _GRAPH_FORMATS:
        raise ToolError("Graph format must be png, pdf, or svg.")
    timeout_sec = _validate_timeout(timeout_sec)
    if not path:
        raise ToolError("Provide an authorized scientific project path.")
    source = files.file_path(path)
    suffix = source.suffix.casefold()
    expected = _ORIGIN_SUFFIXES if app == "origin" else _ASPEN_SUFFIXES
    if suffix not in expected:
        expected_text = ".opju/.opj" if app == "origin" else ".bkp/.apw"
        raise ToolError(f"The {app} connector requires a {expected_text} project.")
    software = has_science_software()
    if not software.get(app):
        raise ToolError(f"{app.title()} is not available on this computer.")
    export_root = None
    if action == "export_graphs":
        selected = output_dir if output_dir is not None else str(source.parent)
        export_root = files.resolve(selected)
        files.checked_directory(export_root)
    try:
        with _workspace() as temporary:
            copy_path = temporary / f"project{suffix}"
            _copy_readonly(source, copy_path)
            exports_dir = temporary / "exports"
            exports_dir.mkdir()
            payload = {
                "app": app,
                "action": action,
                "source": str(copy_path),
                "output_dir": str(exports_dir),
                "graph_format": graph_format,
                "suffix": suffix,
            }
            result = _run_science_worker(payload, timeout_sec)
            result.pop("ok", None)
            result["path"] = files.display_path(source)
            if action != "export_graphs":
                return result
            exported = []
            for entry in result.get("exports", []):
                if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
                    raise ToolError("The scientific software returned an invalid export record.")
                filename = entry["file"]
                generated = exports_dir / filename
                data = generated.read_bytes()
                _validate_graph_file(filename, data, graph_format)
                destination = export_root / filename
                checkpoint = {}
                with files.staged_file(str(destination), overwrite=True, checkpoint=checkpoint) as (_, stream):
                    stream.write(data)
                exported.append({
                    "checkpoint": checkpoint,
                    "name": str(entry.get("name", "")),
                    "path": files.display_path(destination),
                    "bytes_written": len(data),
                })
            return {
                "app": app,
                "action": action,
                "path": files.display_path(source),
                "output_dir": files.display_path(export_root),
                "graph_format": graph_format,
                "graphs": exported,
                "count": len(exported),
            }
    except ToolError:
        raise
    except OSError as exc:
        raise ToolError(f"Could not complete the scientific software operation: {exc}") from None
