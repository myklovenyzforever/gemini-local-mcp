import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
import zlib
from contextlib import closing, suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET

import httpx2
import win32api
import win32con
import win32event
from fastmcp import Client
from fastmcp.exceptions import ToolError

import power_browser
import power_dock
import power_documents
import power_http
import power_science
import power_windows
import server as local_mcp
import tray_host
from activity_monitor import SYSTEM_VERIFY_CONV_ID, ActivityHub, ActivityMonitorMiddleware, run_monitor_server
from drive_files import REPARSE, ScopedFiles, list_mounted_drives
from power_files import archive_member_parts, find_git
from power_jobs import BackgroundJobManager
from power_tools import _AgentMemory
from server import BASE, MAX_CMD_STDERR_BYTES, MAX_CMD_STDOUT_BYTES, ScopeConfig, _load_hud_token, create_server
from verify_wave1 import development_site


URL = "http://127.0.0.1:17659/mcp"
HEADERS = {"Accept": "application/json, text/event-stream"}
CORE_TOOLS = {
    "list_directory", "directory_tree", "search_names", "search_text", "file_info", "file_outline",
    "read_text", "read_files_batch", "read_file_chunk", "create_directory", "copy_path", "edit_text",
    "apply_edits", "write_text", "write_file_chunk", "move_path", "recycle_path", "run_local_task", "run_command",
}
POWER_TOOLS = {
    "read_document", "write_document", "view_image", "capture_screen", "read_clipboard", "write_clipboard", "compare_files",
    "git_status_diff", "inspect_archive", "manage_archive", "query_sqlite", "background_job_control",
    "background_job_status", "system_diagnostics", "inspect_processes_ports", "http_fetch", "http_download", "memory_read", "memory_write",
    "checkpoint_inspect", "checkpoint_revert", "plan_changes", "apply_change_plan", "run_checks", "task_progress",
    "artifact_inspect", "office_export", "browser_inspect", "browser_act", "subagent_dispatch", "subagent_status",
    "code_intel", "desktop_inspect", "desktop_act",
}
OPEN_WORLD_TOOLS = {"http_fetch", "http_download", "run_checks", "browser_inspect", "browser_act", "subagent_dispatch"}


def rpc(client, method, params, *, token=None, version=None):
    headers = HEADERS.copy()
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if version is not None:
        headers["MCP-Protocol-Version"] = version
    return client.post(URL, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


def verify_all_drives_policy():
    template = BASE / "file-scope.all-drives.example.json"
    scope = ScopeConfig.from_dict(json.loads(template.read_text(encoding="utf-8-sig")))
    assert scope.all_drives is True, scope
    files = ScopedFiles(
        scope.default_root,
        all_drives=scope.all_drives,
        roots=list(scope.roots) if scope.roots else None,
        excluded_paths=list(scope.excluded_paths) if scope.excluded_paths else None,
    )

    mounted = list_mounted_drives()
    entries = files.list_directory("")["entries"]
    drive_names = {entry["name"].upper() for entry in entries if entry["kind"] == "drive"}
    assert mounted and drive_names == {str(drive).upper() for drive in mounted}, entries
    for drive in mounted:
        assert files.resolve(drive.drive, allow_root=True) == drive

    home = Path(os.environ["USERPROFILE"])
    local_appdata = Path(os.environ["LOCALAPPDATA"])
    expanded_exclusions = {
        home / ".ssh", home / ".aws", home / ".gnupg",
        local_appdata / "GeminiLocalMcp",
        local_appdata / "Google" / "Chrome" / "User Data",
        local_appdata / "Microsoft" / "Edge" / "User Data",
    }
    assert expanded_exclusions <= set(scope.excluded_paths), scope
    windows = Path("C:/Windows")
    for target in (*scope.excluded_paths, BASE / "server.py", BASE / ".private" / "owner-login.txt", windows / "win.ini"):
        assert files._is_excluded(target), f"Protected path was not blocked: {target}"

    blocked_resolutions = [r"\\localhost\c$", str(BASE)]
    if windows.is_dir():
        blocked_resolutions.append(str(windows / "win.ini"))
    for target in blocked_resolutions:
        try:
            files.resolve(target, allow_root=True)
        except ToolError:
            pass
        else:
            raise AssertionError(f"Protected path was NOT blocked: {target}")

    for ancestor in (home, local_appdata, local_appdata.parent):
        try:
            files._check_does_not_contain_excluded(ancestor)
        except ToolError:
            pass
        else:
            raise AssertionError(f"Ancestor of excluded path was NOT blocked: {ancestor}")

    print(f"All-drives policy passed ({sorted(drive_names)}; protected paths & ancestors strictly blocked).")


async def verify_monitor_classification():
    hub = ActivityHub(gemini_client_id="gemini-client")
    middleware = ActivityMonitorMiddleware(hub)
    upstream_id = "identity-backend-client"
    registered_id = "01234567-89ab-4def-8123-0123456789ab"
    cases = (
        ("run_command", {"cwd": "E:\\"}, upstream_id, {}, False),
        ("read_text", {"path": r"E:\Projects\Reports\report.md"}, registered_id, {"x-mcp-system-verify": "false"}, False),
        ("read_text", {"path": r"E:\Projects\Reports\oauth-check-folder\report.md"}, upstream_id, {}, False),
        ("list_directory", {}, "loopback-test", {}, True),
        ("run_command", {}, upstream_id, {"X-MCP-System-Verify": "1"}, True),
        ("run_command", {}, registered_id, {"X-McP-System-Verify": "TrUe"}, True),
        ("read_text", {"path": r"E:\Projects\oauth-check-example.py"}, upstream_id, {}, True),
        ("copy_path", {"source": "pilot/mcp-local-check-example.py", "destination": "pilot/file.py"}, upstream_id, {}, True),
        ("move_path", {"source": "pilot/file.py", "destination": r"pilot\oauth-check-example.py"}, upstream_id, {}, True),
    )
    result = SimpleNamespace(is_error=False, structured_content={})

    async def call_next(context):
        return result

    for tool, args, client_id, headers, expected_verify in cases:
        context = SimpleNamespace(message=SimpleNamespace(name=tool, arguments=args))
        with patch("activity_monitor.get_access_token", return_value=SimpleNamespace(client_id=client_id)), \
                patch("activity_monitor.get_http_headers", return_value=headers):
            assert await middleware.on_call_tool(context, call_next) is result
        recorded = hub.full_state()["items"][-1]
        assert (recorded["conv_id"] == SYSTEM_VERIFY_CONV_ID) == expected_verify, recorded

    gemini, = [c for c in hub.full_state()["conversations"] if c["kind"] == "gemini"]
    assert gemini["stats"]["total"] == 3
    assert gemini["workspace_hint"] == r"E:\Projects\Reports"
    assert gemini["title"].startswith("Reports · "), gemini


def verify_legacy_activity_history(store_file: Path, *, use_locked: bool):
    hub = ActivityHub()
    epoch = 1_700_000_000
    locked = None
    if use_locked:
        with patch("activity_monitor.time.time", return_value=epoch + 150):
            locked = hub.action_new_conversation("Gemini 对话 #1", lock=True)

    project = "课程-化学工程与技术学科前沿讲座"
    relative = f"研1上学期/{project}"
    absolute = f"E:\\研1上学期\\{project}\\report.md"
    calls = [
        (0, "list_directory", {"path": r"F:\财务"}),
        (120, "search_text", {"path": relative, "query": "技术", "file_glob": "*.md"}),
        (240, "run_command", {"cwd": "E:\\", "command": 'python -c "print(1)"'}),
        (360, "read_text", {"path": absolute}),
    ]
    if not use_locked:
        calls.append((480, "read_text", {"path": r"E:\Projects\oauth-check-xxx.py"}))
    ids = []
    for offset, tool, args in calls:
        with patch("activity_monitor.time.time", side_effect=[epoch + offset, epoch + offset + 1]):
            call_id = hub.start_call(tool, args, is_verify=True)
            hub.finish_call(call_id, data={})
        ids.append(call_id)

    hub.storage_path = store_file
    hub.flush_to_disk()
    old_state = json.loads(store_file.read_text(encoding="utf-8"))
    old_state["version"] = 2
    old_state["items"].reverse()
    store_file.write_text(json.dumps(old_state, ensure_ascii=False), encoding="utf-8")

    state = ActivityHub(storage_path=store_file).full_state()
    conversations = {c["id"]: c for c in state["conversations"]}
    items = {item["id"]: item for item in state["items"]}
    assert set(items) == set(ids)
    assert len([c for c in conversations.values() if c["kind"] == "gemini"]) == 2, state
    finance = conversations[items[ids[0]]["conv_id"]]
    course = conversations[items[ids[1]]["conv_id"]]
    assert finance["workspace_hint"] == r"F:\财务" and finance["title"].startswith("财务 · "), finance
    assert finance["created_at"] == epoch and finance["stats"]["total"] == 1
    assert course["workspace_hint"] == relative.replace("/", "\\") and course["stats"]["total"] == 3, course
    assert {items[item_id]["conv_id"] for item_id in ids[1:4]} == {course["id"]}
    assert [items[item_id]["turn_index"] for item_id in ids[1:4]] == [1, 2, 3]
    assert course["turn_counter"] == 3 and course["last_call_at"] == course["updated_at"] == epoch + 361
    if locked:
        assert course["id"] == locked["id"] and course["title"] == locked["title"]
        assert course["created_at"] == locked["created_at"]
        assert state["routing"]["mode"] == "locked" and state["routing"]["target_conv_id"] == locked["id"]
        assert SYSTEM_VERIFY_CONV_ID not in conversations
    else:
        assert course["title"].startswith(f"{project} · ") and course["created_at"] == epoch + 120
        genuine, = [item for item in items.values() if item["conv_id"] == SYSTEM_VERIFY_CONV_ID]
        assert genuine["id"] == ids[-1] and genuine["title"].endswith("oauth-check-xxx.py")
        verify_conv = conversations[SYSTEM_VERIFY_CONV_ID]
        assert genuine["turn_index"] == verify_conv["turn_counter"] == verify_conv["stats"]["total"] == 1
        assert verify_conv["last_call_at"] == verify_conv["updated_at"] == epoch + 481
    persisted = json.loads(store_file.read_text(encoding="utf-8"))
    assert persisted["version"] == 3
    restored = ActivityHub(storage_path=store_file).full_state()
    assert restored["instance_id"] != state["instance_id"]
    assert {key: value for key, value in restored.items() if key not in ("state_rev", "instance_id")} == {
        key: value for key, value in state.items() if key not in ("state_rev", "instance_id")
    }


def verify_conversation_engine():
    asyncio.run(verify_monitor_classification())
    print("Middleware classification passed for upstream and registered clients, verification headers, and synthetic filenames.")
    with tempfile.TemporaryDirectory(dir=BASE) as tmp:
        store_file = Path(tmp) / "activity-history.json"
        hub = ActivityHub(storage_path=store_file, gemini_client_id="gemini-client")

        # 1. Auto-clustering by session header and workspace affinity
        workspace = Path(BASE.anchor) / "Projects"
        c1 = hub.start_call("search_text", {"query": "router", "path": str(workspace / "ProjectA")}, session_header="s1")
        hub.finish_call(c1, data={"matches": [{"file": "a.py", "line": 10, "text": "router"}]})
        c2 = hub.start_call("edit_text", {"path": str(workspace / "ProjectB" / "main.py"), "edits": [{"target": "a", "replacement": "b"}]}, session_header="s2")
        hub.finish_call(c2, data={"hunks_applied": 1, "bytes_written": 12, "diff": "+b"})
        c3 = hub.start_call("read_text", {"path": "test.py"}, is_verify=True)
        hub.finish_call(c3, data={"start_line": 1, "end_line": 5, "total_lines": 5, "text": "ok"})

        st = hub.full_state()
        gemini_convs = [c for c in st["conversations"] if c["kind"] == "gemini"]
        verify_convs = [c for c in st["conversations"] if c["kind"] == "verify"]
        assert len(gemini_convs) == 2 and len(verify_convs) == 1
        assert any("ProjectA" in c["title"] for c in gemini_convs)
        assert any("ProjectB" in c["title"] for c in gemini_convs)

        # 2. Rename, Pin, Move Turn, Merge, Persist & Reload
        id_a, id_b = gemini_convs[0]["id"], gemini_convs[1]["id"]
        assert hub.action_rename_conversation(id_a, "对话一：前端修复")
        assert hub.action_pin_conversation(id_a, True)
        assert hub.action_merge_conversation(id_b, id_a)
        hub.flush_to_disk()

        reloaded = ActivityHub(storage_path=store_file, gemini_client_id="gemini-client")
        rst = reloaded.full_state()
        merged = [c for c in rst["conversations"] if c["id"] == id_a][0]
        assert merged["title"] == "对话一：前端修复" and merged["pinned"] is True and merged["stats"]["total"] == 2
        assert reloaded.action_delete_conversation(id_a)
        print("Conversation classification, turn summaries, merge/rename/pin/delete, and disk persistence passed.")
        verify_legacy_activity_history(store_file, use_locked=False)
        verify_legacy_activity_history(store_file, use_locked=True)
        print("V2 history migration passed for workspace grouping, turn counts, locked conversation recovery, and v3 persistence.")


def _png_fixture(rows: tuple[bytes, ...] = (b"\x40\x80\xc0" * 3,) * 2) -> bytes:
    def chunk(name, value):
        return struct.pack(">I", len(value)) + name + value + struct.pack(">I", zlib.crc32(name + value))

    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", len(rows[0]) // 3, len(rows), 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + row for row in rows))) + chunk(b"IEND", b"")
    )


def _pdf_fixture(path: Path):
    def stream(text: bytes) -> bytes:
        body = b"BT /F1 12 Tf 20 200 Td (" + text + b") Tj ET"
        return f"<< /Length {len(body)} >>\nstream\n".encode("ascii") + body + b"\nendstream"

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R /Outlines 8 0 R >>",
        b"<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 5 0 R >> >> /Contents 7 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        stream(b"First page"), stream(b"Second page"),
        b"<< /Type /Outlines /First 9 0 R /Last 9 0 R /Count 1 >>",
        b"<< /Title (Fixture outline) /Parent 8 0 R /Dest [3 0 R /Fit] >>",
        b"<< /Title (PDF fixture) >>",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{index} 0 obj\n".encode("ascii") + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets:
        data.extend(f"{offset:010} 00000 n \n".encode("ascii"))
    data.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info 10 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    path.write_bytes(data)


def _document_fixtures(root: Path, png: bytes):
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    with zipfile.ZipFile(root / "report.docx", "w") as package:
        package.writestr("word/document.xml", f"""
            <w:document xmlns:w="{w}"><w:body>
            <w:p><w:pPr><w:pStyle w:val="LocalizedHeading"/></w:pPr><w:r><w:t>报告标题</w:t></w:r></w:p>
            <w:p><w:r><w:t>Document body</w:t></w:r></w:p>
            <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Item</w:t></w:r></w:p></w:tc></w:tr>
            <w:tr><w:tc><w:p><w:r><w:t>A|B</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
            </w:body></w:document>""")
        package.writestr("word/styles.xml", f'<w:styles xmlns:w="{w}"><w:style w:styleId="LocalizedHeading"><w:name w:val="Heading 2"/></w:style></w:styles>')
        package.writestr("word/comments.xml", f'<w:comments xmlns:w="{w}"><w:comment w:id="1"><w:p><w:r><w:t>Review note</w:t></w:r></w:p></w:comment></w:comments>')
        package.writestr("word/media/chart.png", png)

    s = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    p = "http://schemas.openxmlformats.org/package/2006/relationships"
    with zipfile.ZipFile(root / "data.xlsx", "w") as package:
        package.writestr("xl/workbook.xml", f'<workbook xmlns="{s}" xmlns:r="{r}"><sheets><sheet name="Data" r:id="rId1"/><sheet name="Other" r:id="rId2"/></sheets></workbook>')
        package.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{p}"><Relationship Id="rId1" Target="worksheets/data.xml"/><Relationship Id="rId2" Target="/xl/worksheets/other.xml"/></Relationships>')
        package.writestr("xl/sharedStrings.xml", f'<sst xmlns="{s}"><si><r><t>共享</t></r><r><t>文本</t></r></si></sst>')
        package.writestr("xl/worksheets/data.xml", f"""
            <worksheet xmlns="{s}"><sheetData>
            <row r="1"><c r="C1"><v>25</v></c><c r="A1" t="s"><v>0</v></c></row>
            <row r="3"><c r="A3" t="inlineStr"><is><t>Inline</t></is></c><c r="B3" t="b"><v>0</v></c></row>
            </sheetData></worksheet>""")
        package.writestr("xl/worksheets/other.xml", f'<worksheet xmlns="{s}"><sheetData><row r="1"><c r="B1"><v>99</v></c></row></sheetData></worksheet>')

    drawing = "http://schemas.openxmlformats.org/drawingml/2006/main"
    presentation = "http://schemas.openxmlformats.org/presentationml/2006/main"
    with zipfile.ZipFile(root / "slides.pptx", "w") as package:
        package.writestr("ppt/slides/slide10.xml", f'<p:sld xmlns:p="{presentation}" xmlns:a="{drawing}"><a:p><a:r><a:t>Second slide</a:t></a:r></a:p></p:sld>')
        package.writestr("ppt/slides/slide2.xml", f'<p:sld xmlns:p="{presentation}" xmlns:a="{drawing}"><a:p><a:r><a:t>First slide</a:t></a:r></a:p><a:tbl><a:tr><a:tc><a:p><a:r><a:t>Table item</a:t></a:r></a:p></a:tc></a:tr></a:tbl></p:sld>')
        package.writestr("ppt/slides/_rels/slide2.xml.rels", f'<Relationships xmlns="{p}"><Relationship Id="rId1" Type="{r}/notesSlide" Target="../notesSlides/notesSlide7.xml"/></Relationships>')
        package.writestr("ppt/notesSlides/notesSlide7.xml", f'<p:notes xmlns:p="{presentation}" xmlns:a="{drawing}"><a:p><a:r><a:t>Speaker notes</a:t></a:r></a:p></p:notes>')
        package.writestr("ppt/media/image.png", png)

    (root / "data.csv").write_text("名字,数量\n样例,3\n", encoding="utf-8-sig")
    (root / "data.tsv").write_bytes("名称\t值\n温度\t25\n".encode("gb18030"))
    _pdf_fixture(root / "pages.pdf")


def _expect_tool_error(function, message: str):
    try:
        function()
    except ToolError as error:
        assert message.casefold() in str(error).casefold(), error
    else:
        raise AssertionError("Expected a ToolError.")


async def _verify_desktop_tools(root: Path):
    (root / "allowed.png").write_bytes(_png_fixture())
    server = create_server(None, root)
    image = base64.b64encode(_png_fixture()).decode("ascii")
    responses = [
        {"data": image, "source": "monitor:1", "monitors_available": 1},
        {"data": image, "kind": "image"},
        {"kind": "files", "files": [str(root / "allowed.png"), str(BASE / "server.py")]},
        {"kind": "text", "text": "剪" * 65_537},
        {"ok": True},
    ]
    with patch.object(power_windows, "_powershell", side_effect=responses) as desktop, patch.dict(sys.modules, {"pyperclip": None}):
        async with Client(server) as client:
            screenshot = await client.call_tool("capture_screen", {"monitor": 1})
            clipboard = await client.call_tool("read_clipboard", {})
            for result in (screenshot, clipboard):
                assert result.content[0].type == "image" and result.content[0].mime_type == "image/png"
                metadata = json.loads(result.content[1].text)
                assert metadata["width"] == 3 and metadata["height"] == 2
            dropped = await client.call_tool("read_clipboard", {"include_image": False})
            assert dropped.structured_content == {"kind": "files", "files": [str(root / "allowed.png")]}
            text = await client.call_tool("read_clipboard", {})
            assert len(text.structured_content["text"]) == 65_536 and text.structured_content["truncated"]
            written = await client.call_tool("write_clipboard", {"text": "本地测试"})
            assert written.structured_content == {"ok": True, "chars": 4}
            assert desktop.call_args.args[1] == {"text": "本地测试"}
            cleanup = root / "recycle.txt"
            cleanup.touch()
            with patch("drive_files.send2trash", side_effect=lambda path: Path(path).unlink()) as recycle:
                result = await client.call_tool("recycle_path", {"path": cleanup.name})
                saved = dict(result.structured_content)
                assert saved.pop("checkpoint")["recoverable"] == "full"
                assert saved == {"path": cleanup.name, "recycled": True}
                recycle.assert_called_once_with(str(cleanup))
                assert not cleanup.exists()


def _verify_http_validation():
    real_client = httpx2.Client

    def resolve(host, port, **_kwargs):
        ip = {"first.example": "93.184.216.34", "second.example": "1.1.1.1"}.get(host, "127.0.0.1")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    sent = []
    redirects = {"93.184.216.34": "https://second.example/page"}
    payload = b"\x00\xffdownload fixture" * 5000

    class FixtureStream(httpx2.SyncByteStream):
        def __iter__(self):
            yield b"a" * 65536
            raise httpx2.ReadError("interrupted fixture stream")

    def respond(request):
        sent.append(request)
        if (location := redirects.get(request.url.host)):
            return httpx2.Response(302, headers={"Location": location})
        if request.url.path == "/broken":
            return httpx2.Response(200, stream=FixtureStream())
        if request.url.path == "/oversized":
            return httpx2.Response(200, stream=httpx2.ByteStream(b"a" * (1024 * 1024 + 1)))
        if request.url.path == "/download":
            return httpx2.Response(200, headers={"Content-Type": "application/octet-stream"}, stream=httpx2.ByteStream(payload))
        if request.url.path == "/missing":
            return httpx2.Response(404, stream=httpx2.ByteStream(b"not found"))
        body = b"<html><head><title>Fixture page</title><style>secret-css</style></head><body><p>Public text</p><script>secret-js</script></body></html>"
        return httpx2.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, stream=httpx2.ByteStream(body))

    def open_mock_client(**kwargs):
        assert kwargs["proxy"] == "http://127.0.0.1:9191"
        return real_client(transport=httpx2.MockTransport(respond), trust_env=False)

    with patch.object(power_http.socket, "getaddrinfo", side_effect=resolve), \
            patch.object(power_http, "_windows_proxy", return_value="http://127.0.0.1:9191"), \
            patch.object(httpx2, "Client", side_effect=open_mock_client):
        result = power_http.http_fetch("https://first.example", "GET", {"Authorization": "Bearer fixture"}, True, 200, 5)
        assert result["final_url"] == "https://second.example/page"
        assert result["title"] == "Fixture page" and result["content"] == "Public text"
        assert [request.url.host for request in sent] == ["93.184.216.34", "1.1.1.1"]
        assert sent[0].extensions["sni_hostname"] == "first.example" and sent[0].headers["Host"] == "first.example"
        assert sent[1].headers["Host"] == "second.example" and "Authorization" not in sent[1].headers

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = ScopedFiles(root, excluded_paths=[root / "protected.bin"])
            redirects["93.184.216.34"] = "https://second.example/download"

            async def download_tool():
                async with Client(create_server(None, root)) as client:
                    fetched = await client.call_tool("http_fetch", {"url": "https://second.example/page"})
                    assert fetched.structured_content["content"] == "Public text"
                    sent.clear()
                    result = await client.call_tool("http_download", {
                        "url": "https://first.example", "destination_path": "payload.bin",
                        "max_mb": 1, "headers": {"Authorization": "Bearer fixture"},
                    })
                    return result.structured_content

            sent.clear()
            downloaded = asyncio.run(download_tool())
            assert downloaded.pop("checkpoint")["recoverable"] == "full"
            assert downloaded == {
                "path": "payload.bin", "bytes_written": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
                "content_type": "application/octet-stream", "final_url": "https://second.example/download",
            }
            assert (root / "payload.bin").read_bytes() == payload
            assert [request.url.host for request in sent] == ["93.184.216.34", "1.1.1.1"]
            assert sent[0].headers["Authorization"] == "Bearer fixture" and "Authorization" not in sent[1].headers
            for endpoint, message in (("broken", "ReadError"), ("oversized", "1 MiB"), ("missing", "HTTP 404")):
                _expect_tool_error(
                    lambda: power_http.http_download(files, f"https://second.example/{endpoint}", "payload.bin", overwrite=True, max_mb=1),
                    message,
                )
                assert (root / "payload.bin").read_bytes() == payload
                assert not list(root.glob(".mcp-*"))

            for destination, message in (("payload.bin", "exists"), ("../payload.bin", "component"), ("protected.bin", "protected")):
                count = len(sent)
                _expect_tool_error(lambda: power_http.http_download(files, "https://second.example/download", destination), message)
                assert len(sent) == count
            _expect_tool_error(lambda: power_http.http_download(files, "https://second.example", "other.bin", max_mb=201), "200")
            redirects["93.184.216.34"] = "http://127.0.0.1:17662"
            _expect_tool_error(
                lambda: power_http.http_download(files, "https://first.example", "redirect.bin"), "public",
            )
            assert not (root / "redirect.bin").exists() and not list(root.glob(".mcp-*"))

        redirects["93.184.216.34"] = "http://127.0.0.1:17662"
        sent.clear()
        _expect_tool_error(lambda: power_http.http_fetch("https://first.example", "GET", None, True, 200, 5), "public")
        assert len(sent) == 1

    for url in ("http://localhost.", "http://host.internal/", "file:///report.txt"):
        _expect_tool_error(lambda: power_http._validate_public_url(url), "public")
    mixed = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 80, 0, 0)),
    ]
    with patch.object(power_http.socket, "getaddrinfo", return_value=mixed):
        _expect_tool_error(lambda: power_http._validate_public_url("http://mixed.example/"), "public")


def _verify_windows_paths(root: Path):
    protected = root / "Protected Folder With A Long Name"
    protected.mkdir()
    (protected / "sample.txt").write_text("fixture", encoding="utf-8")
    link = root / "junction"
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "New-Item -ItemType Junction -Path $env:GEMINI_TEST_LINK -Target $env:GEMINI_TEST_TARGET | Out-Null"],
        env={**os.environ, "GEMINI_TEST_LINK": str(link), "GEMINI_TEST_TARGET": str(protected)},
        check=True, capture_output=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        scoped = ScopedFiles(root)
        _expect_tool_error(lambda: scoped.file_path("junction/sample.txt"), "reparse")
        scoped = ScopedFiles(root, excluded_paths=[protected])
        _expect_tool_error(lambda: scoped.file_path(str(protected / "sample.txt")), "protected")
        alias = Path(win32api.GetShortPathName(str(protected)))
        if alias != protected:
            _expect_tool_error(lambda: scoped.file_path(str(alias / "sample.txt")), "protected")
    finally:
        link.rmdir()


def verify_power_tools_units():
    _verify_http_validation()
    for member in ("../leak", r"C:\leak", r"subdir\..\leak", "/leak", "file:stream", "NUL.txt"):
        _expect_tool_error(lambda: archive_member_parts(member), "path")

    with tempfile.TemporaryDirectory(dir=BASE) as temp:
        root = Path(temp)
        _verify_windows_paths(root)
        _pdf_fixture(root / "optional.pdf")
        with patch.dict(sys.modules, {"pypdf": None}):
            _expect_tool_error(lambda: power_documents.read_document(root / "optional.pdf", None, 1, 2, 1, 100), "pypdf")
        assert power_windows.image_dimensions(_png_fixture()) == ("png", 3, 2)
        asyncio.run(_verify_desktop_tools(root))
        memory = _AgentMemory(root / "memory")
        memory.write("upsert", "release-notes", "Persistent fixture", ["Release"])
        reloaded = _AgentMemory(root / "memory")
        assert reloaded.read("fixture", "release", "release-notes")["entry"]["content"] == "Persistent fixture"
        assert reloaded.write("delete", "release-notes", "", None)["deleted"]
        assert memory.read(None, None, "release-notes")["entry"] is None
        _expect_tool_error(lambda: memory.write("upsert", "k" * 121, "", None), "120")

        jobs = BackgroundJobManager()
        child = None
        try:
            command = (
                '$child = Start-Process -FilePath (Get-Process -Id $PID).Path '
                "-ArgumentList '-NoProfile -Command \"Start-Sleep -Seconds 30\"' -WindowStyle Hidden -PassThru; "
                "[Console]::WriteLine($child.Id); Start-Sleep -Seconds 30"
            )
            job = jobs.start(command, root, "powershell")
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                output = jobs.status(job["job_id"])["stdout"].strip()
                if output.isdigit():
                    child = win32api.OpenProcess(win32con.SYNCHRONIZE, False, int(output))
                    break
                time.sleep(0.05)
            assert child is not None, jobs.status(job["job_id"])
        finally:
            jobs.shutdown()
            if child is not None:
                try:
                    assert win32event.WaitForSingleObject(child, 3000) == win32event.WAIT_OBJECT_0
                finally:
                    child.Close()
        assert jobs.status(job["job_id"])["status"] == "stopped"
    print("Power tool units passed for Windows paths, desktop/clipboard dispatch, PDF fallback, SSRF pinning and redirects, memory persistence, and job-tree shutdown.")


def _verify_edit_rollback(root: Path):
    files = ScopedFiles(root)
    (root / "edit.txt").write_bytes(b"old\r\nuntouched\r\n")
    (root / "replace.txt").write_bytes(b"\xff\x00\r\n")
    (root / "existing").mkdir()
    edits = [
        {"path": "edit.txt", "edits": [{"target": "old", "replacement": "new"}]},
        {"path": "existing/new/deep/created.txt", "create_text": "first new file"},
        {"path": "replace.txt", "create_text": "replacement", "overwrite": True},
        {"path": "missing/parent/fail.txt", "create_text": "injected failure here"},
    ]
    assert not files.apply_edits(edits, dry_run=True)["applied"]
    write = files._atomic_write_bytes
    disk_failed = False

    def fail_last(destination, content, *, replace_existing, **kwargs):
        nonlocal disk_failed
        if disk_failed or destination.name == "fail.txt":
            disk_failed = True
            raise OSError("injected write failure")
        write(destination, content, replace_existing=replace_existing, **kwargs)

    with patch.object(files, "_atomic_write_bytes", side_effect=fail_last):
        try:
            files.apply_edits(edits)
        except OSError as error:
            assert str(error) == "injected write failure" and not getattr(error, "__notes__", None)
        else:
            raise AssertionError("The injected write should fail.")
    assert (root / "edit.txt").read_bytes() == b"old\r\nuntouched\r\n"
    assert (root / "replace.txt").read_bytes() == b"\xff\x00\r\n"
    assert list((root / "existing").iterdir()) == [] and not (root / "missing").exists()
    assert not list(root.rglob(".mcp-*"))
    assert files.apply_edits(edits)["files_count"] == 4
    assert (root / "edit.txt").read_bytes() == b"new\r\nuntouched\r\n"


async def _verify_offline_roots(root: Path):
    mounted = list_mounted_drives()
    actual_drive = Path(root.anchor)
    offline = next(Path(f"{letter}:/") for letter in "ZYXWVUTSRQPONMLKJIHGFEDCBA" if Path(f"{letter}:/") not in mounted)
    scoped_path = root / "reports" / "预算.txt"
    scoped_path.parent.mkdir()
    scoped_path.write_text("test", encoding="utf-8")
    shifted_path = offline / scoped_path.relative_to(actual_drive)
    with patch("drive_files.list_mounted_drives", return_value=[actual_drive]):
        for default in (offline, root / "missing-default"):
            scope = ScopeConfig.from_dict({"mode": "all_drives", "default_root": str(default)})
            assert scope.default_root == default
            files = ScopedFiles(scope.default_root, all_drives=True)
            assert [entry["name"] for entry in files.list_directory("")["entries"]] == [str(actual_drive)]
            for operation in (lambda: files.write_text("unsafe.txt", "blocked"), lambda: files.resolve("", allow_root=True)):
                _expect_tool_error(operation, "explicit mounted drive path")
            assert files.read_text(str(scoped_path))["text"] == "test"
            _expect_tool_error(lambda: files.file_path(str(shifted_path)), f"Matching path found on mounted drive: {scoped_path}")
            _expect_tool_error(lambda: files.file_path(str(shifted_path)), f"Currently mounted drives: {actual_drive}")

        protected = ScopedFiles(actual_drive, all_drives=True, excluded_paths=[scoped_path.parent])
        try:
            protected.file_path(str(shifted_path))
        except ToolError as error:
            assert "Matching path" not in str(error) and "mounted drives" in str(error)
        else:
            raise AssertionError("The offline path should be inaccessible.")

        async with Client(create_server(None, scope)) as client:
            for action in (
                ("run_command", {"command": "Write-Output fixture"}),
                ("background_job_control", {"action": "start", "command": "Write-Output fixture"}),
            ):
                result = await client.call_tool(*action, raise_on_error=False)
                assert result.is_error and "explicit mounted drive path" in result.content[0].text

    # Keep the authorized fixture separate from the simulated installation, even with a workspace-local TEMP.
    with patch.object(local_mcp, "BASE", root.with_name(f"{root.name}-mcp-installation")):
        multi = ScopeConfig.from_dict({"roots": [str(offline), str(root)]})
    assert multi.default_root == root
    async with Client(create_server(None, multi)) as client:
        listing = await client.call_tool("list_directory", {})
        assert [entry["name"] for entry in listing.structured_content["entries"]] == [str(root)]
        text = await client.call_tool("read_text", {"path": str(scoped_path)})
        assert text.structured_content["text"] == "test"


def _verify_session_headers():
    hub = ActivityHub()
    first = hub.start_call("read_text", {"path": "source.txt"}, session_header="session-a")
    hub.finish_call(first, data={"path": "source.txt"})
    source = hub.full_state()["items"][-1]["conv_id"]
    locked = hub.action_new_conversation("Locked", lock=True)["id"]
    running = hub.start_call("write_document", {"path": "draft.xlsx"}, session_header="session-a")
    item = hub.full_state()["items"][-1]
    assert item["conv_id"] == locked and item["target_path"] == "draft.xlsx"
    hub.finish_call(running, data={"path": "folder/draft.xlsx", "format": "xlsx"})
    assert item["target_path"] == "folder/draft.xlsx"
    assert hub.action_merge_conversation(source, locked) and hub._session_header_map["session-a"] == locked
    assert hub.action_delete_conversation(locked) and not hub._session_header_map

    with patch("activity_monitor.MAX_SESSION_HEADERS", 2):
        for header in ("first", "second", "first", "third"):
            call_id = hub.start_call("list_directory", {}, session_header=header)
            hub.finish_call(call_id)
        assert list(hub._session_header_map) == ["first", "third"]

    hub = ActivityHub()
    with patch("activity_monitor.MAX_ITEMS", 2), patch("activity_monitor.MAX_CONVERSATIONS", 2):
        first = hub.start_call("list_directory", {}, session_header="first")
        second = hub.start_call("list_directory", {}, session_header="second")
        third = hub.start_call("list_directory", {}, session_header="third")
        assert {item["id"] for item in hub.full_state()["items"]} == {first, second, third}
        hub.finish_call(second)
        assert set(hub._session_header_map) == {"first", "third"}
        assert {item["id"] for item in hub.full_state()["items"]} == {first, third}
        hub.finish_call(first, error="still tracked")
        assert hub.full_state()["items"][0]["status"] == "error"
        hub.finish_call(third)


async def _verify_monitor_cancellation_and_save(root: Path):
    history = root / "activity-history.json"
    hub = ActivityHub(storage_path=history)
    middleware = ActivityMonitorMiddleware(hub)
    entered = asyncio.Event()

    async def call_next(_context):
        entered.set()
        await asyncio.Future()

    context = SimpleNamespace(message=SimpleNamespace(name="read_text", arguments={"path": "cancelled.txt"}))
    task = asyncio.create_task(middleware.on_call_tool(context, call_next))
    await entered.wait()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("Middleware must re-raise cancellation.")
    assert hub.full_state()["items"][-1]["preview"] == "调用已取消"
    assert hub.full_state()["items"][-1]["status"] == "error"

    fsync = os.fsync
    began = threading.Event()
    release = threading.Event()
    event_thread = threading.get_ident()
    calls = []

    def delayed_sync(fd):
        calls.append(threading.get_ident())
        began.set()
        release.wait(5)
        fsync(fd)

    with patch("activity_monitor.os.fsync", side_effect=delayed_sync):
        try:
            assert await asyncio.to_thread(began.wait, 3), "Timed out waiting for the background history save."
            assert len(calls) == 1 and calls[0] != event_thread
            for index in range(12):
                call_id = hub.start_call("read_text", {"path": f"after-{index}.txt"})
                hub.finish_call(call_id, data={"text": "saved"})
            await asyncio.sleep(0)
            assert len(calls) == 1
        finally:
            release.set()
        await hub.flush_pending()
    assert ActivityHub(storage_path=history).full_state()["items"] == hub.full_state()["items"]


async def _sse_client(port: int, hud_headers: dict):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-HUD-Token: {hud_headers['X-HUD-Token']}\r\n\r\n".encode("ascii"))
    await writer.drain()
    assert b"200 OK" in await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
    headers = await asyncio.wait_for(reader.readuntil(b"\n\n"), 2)
    event = json.loads(headers.decode("utf-8").removeprefix("data: "))
    assert event["type"] == "state"
    return reader, writer, event["state"]


async def _verify_sse_lifecycle():
    hub = ActivityHub()
    async with hub.subscribe() as queue:
        for index in range(queue.maxsize + 1):
            hub._broadcast({"index": index})
        assert queue.get_nowait() is None

    async with asyncio.timeout(5):
        async with run_monitor_server(hub, 0) as monitor:
            port = monitor.sockets[0].getsockname()[1]
            reader, writer, state = await _sse_client(port, {"X-HUD-Token": hub.hud_token})
            assert state["items"] == []
            hub.start_call("read_text", {"path": "live.txt"})
            for index in range(260):
                hub._broadcast({"index": index})
            with suppress(ConnectionError):
                assert await reader.read() == b""
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            reader, writer, state = await _sse_client(port, {"X-HUD-Token": hub.hud_token})
            assert state["items"][0]["target_path"] == "live.txt"
            assert hub._subscribers
        assert not hub._subscribers
        assert await reader.read() == b""
        writer.close()
        await writer.wait_closed()


async def _verify_hud_security(root: Path):
    target = root / "visible file.txt"
    target.write_text("fixture", encoding="utf-8")
    protected = root / "protected file.txt"
    protected.touch()
    directory = root / "visible directory"
    directory.mkdir()
    junction = root / "visible junction"
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "New-Item -ItemType Junction -Path $env:GEMINI_TEST_LINK -Target $env:GEMINI_TEST_TARGET | Out-Null"],
        env={**os.environ, "GEMINI_TEST_LINK": str(junction), "GEMINI_TEST_TARGET": str(directory)},
        check=True, capture_output=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    hub = ActivityHub()
    hub.attach_files(ScopedFiles(root, excluded_paths=[protected]))
    try:
        async with run_monitor_server(hub, 0) as monitor:
            port = monitor.sockets[0].getsockname()[1]
            async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
                for protected_path in ("/api/state", "/events"):
                    assert (await client.get(protected_path)).status_code == 403
                assert (await client.get("/api/health")).raise_for_status().json()["online"]
                page = await client.get("/")
                assert f'<meta name="hud-token" content="{hub.hud_token}">' in page.text
                assert page.headers["X-Frame-Options"] == "DENY"
                assert (await client.get("/api/state", headers={"Host": f"LoCaLhOsT:{port}", "X-HUD-Token": hub.hud_token})).status_code == 200
                for headers in (
                    {"Host": "external.invalid"}, {"Host": "localhost.external.invalid"},
                    {"Host": ""}, {"Host": "localhost"}, {"Origin": f"http://localhost:{port % 65535 + 1}"}, {"Host": "127.0.0.1:65536"}, {"Origin": "null"},
                    {"Origin": "https://external.invalid"}, {"Origin": "http://127.0.0.1.external.invalid"},
                ):
                    assert (await client.get("/api/state", headers=headers)).status_code == 403, headers
                assert (await client.get("/events", headers={"Origin": "https://external.invalid"})).status_code == 403

                auth = {"X-HUD-Token": hub.hud_token, "Origin": f"http://localhost:{port}"}
                for endpoint in ("/api/conversations/new", "/api/clear", "/api/path/action", "/api/jobs/stop", "/api/unknown"):
                    assert (await client.post(endpoint, json={})).status_code == 403
                for headers in (
                    {**auth, "X-HUD-Token": "incorrect"},
                    {**auth, "Content-Type": "text/plain"},
                    {**auth, "Origin": "http://external.invalid"},
                    {**auth, "Host": "127.0.0.1.external.invalid"},
                ):
                    assert (await client.post("/api/conversations/new", json={}, headers=headers)).status_code == 403, headers
                assert not hub.full_state()["conversations"]
                accepted = await client.post("/api/conversations/new", json={"title": "授权操作"}, headers={
                    **auth, "Content-Type": "application/json; charset=utf-8",
                })
                assert accepted.json()["ok"]

                with patch("activity_monitor.os.startfile") as launch, \
                        patch("activity_monitor.subprocess.Popen") as explorer, \
                        patch.object(power_windows, "write_clipboard") as clipboard:
                    actions = [("copy", target), ("open", target), ("reveal", target), ("reveal", directory), ("open", root)]
                    for action, path in actions:
                        result = await client.post("/api/path/action", json={"action": action, "path": str(path)}, headers=auth)
                        assert result.raise_for_status().json() == {"ok": True, "path": str(path)}
                    assert clipboard.call_args.args == (str(target),)
                    assert [call.args for call in launch.call_args_list] == [(str(target),), (str(root),)]
                    assert [call.args[0] for call in explorer.call_args_list] == [
                        ["explorer.exe", f"/select,{target}"], ["explorer.exe", str(directory)],
                    ]
                    for path, message in ((junction, "reparse"), (protected, "protected"), (root.parent, "authorized")):
                        result = await client.post("/api/path/action", json={"action": "open", "path": str(path)}, headers=auth)
                        assert result.status_code == 400 and message in result.json()["error"], result.text
                    assert launch.call_count == 2
    finally:
        junction.rmdir()


def _verify_serve_shutdown():
    for interruption in (KeyboardInterrupt, asyncio.CancelledError):
        jobs = BackgroundJobManager()
        with patch.object(sys, "argv", ["server.py", "--local-test"]), \
                patch.dict(os.environ, {"GEMINI_MCP_PILOT_TEST_TOKEN": secrets.token_urlsafe(32)}), \
                patch.object(local_mcp, "BackgroundJobManager", return_value=jobs), \
                patch.object(local_mcp.FastMCP, "run_http_async", side_effect=interruption), \
                patch.object(jobs, "shutdown", wraps=jobs.shutdown) as shutdown, \
                patch.object(ActivityHub, "flush_to_disk", autospec=True) as flushed:
            local_mcp.main()
            shutdown.assert_called_once()
            flushed.assert_called_once()


def verify_v11_units():
    _verify_session_headers()
    asyncio.run(_verify_sse_lifecycle())
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        _verify_edit_rollback(root)
        with patch.object(local_mcp, "BASE", root / "simulated-installation"):
            asyncio.run(_verify_offline_roots(root))
        asyncio.run(_verify_monitor_cancellation_and_save(root))
        asyncio.run(_verify_hud_security(root))
        with patch("server.PRIVATE", root / "private"):
            token = _load_hud_token()
            assert re.fullmatch(r"[A-Za-z0-9_-]{32}", token)
            assert _load_hud_token() == token
            assert ActivityHub().hud_token != token
    _verify_serve_shutdown()
    print("v1.1 stability checks passed for rollback, offline paths, routing, cancellation, background saves, HUD security and SSE reconnection/shutdown.")


def _verify_auto_companion():
    gemini = hud = None
    iconic = set()
    browser_calls = []

    def open_browser(args, _name):
        nonlocal hud
        browser_calls.append(args)
        hud = 20

    with tempfile.TemporaryDirectory(dir=BASE) as temp, patch.multiple(
        power_dock, find_gemini_window=lambda: gemini, find_hud_window=lambda *_: hud,
        find_gemini_executable=lambda: None, _available_window=lambda hwnd: hwnd in (gemini, hud),
        _find_hud_browser=lambda: Path(temp) / "chrome.exe",
        win32gui=SimpleNamespace(IsIconic=iconic.__contains__, GetForegroundWindow=lambda: gemini),
    ):
        dock = power_dock.WindowDockManager(storage_dir=Path(temp), monitor_port=12345)
        try:
            assert dock.snapshot()["auto_companion"] and dock._watcher is None
            with patch.object(dock, "_watch_loop"), patch.object(dock._closed, "wait", return_value=False) as delay, \
                    patch.object(dock, "_launch", side_effect=open_browser), patch.object(dock, "_place_pair") as place:
                gemini = 10
                dock._watch_companion()
                place.assert_not_called()

                gemini = None
                dock.enable_companion_monitor()
                assert dock._watcher is not None
                dock._watch_companion()
                gemini = 10
                dock._watch_companion()
                place.assert_called_once_with((10, 20), 0.75, "left")
                delay.assert_called_once_with(0.3)
                assert dock.snapshot()["docked"] and dock.snapshot()["magnetic_follow"]

                hud = None
                dock._watch_pair((10, 20), 0.75, "left")
                dock._watch_companion()
                assert not dock.snapshot()["docked"] and len(browser_calls) == 1

                gemini = None
                dock._watch_companion()
                assert dock._companion_seen_gemini is None
                gemini = 11
                iconic.add(gemini)
                dock._watch_companion()
                assert len(browser_calls) == 1
                iconic.clear()
                dock._watch_companion()
                place.assert_called_with((11, 20), 0.75, "left")
                assert place.call_count == 2 and len(browser_calls) == 2

                hud = None
                dock._watch_pair((11, 20), 0.75, "left")
                gemini = None
                dock._watch_companion()
                gemini = 12

                def close_during_browser_launch(args, name):
                    nonlocal gemini
                    open_browser(args, name)
                    gemini = None

                with patch.object(dock, "_launch", side_effect=close_during_browser_launch):
                    dock._watch_companion()
                assert place.call_count == 2 and dock._companion_seen_gemini is None

                assert dock.act("set_auto_companion", auto_companion=False)["auto_companion"] is False
                gemini, hud = 13, None
                dock._watch_companion()
                assert place.call_count == 2 and len(browser_calls) == 3
                assert browser_calls == [[
                    str(Path(temp) / "chrome.exe"), "--app=http://127.0.0.1:12345/", "--window-size=1280,820",
                ]] * 3

            reloaded = power_dock.WindowDockManager(storage_dir=Path(temp))
            try:
                assert reloaded.snapshot()["auto_companion"] is False and reloaded._watcher is None
            finally:
                reloaded.close()
        finally:
            dock.close()


def verify_v20_units():
    for status, jewel in (("green", (34, 197, 94)), ("yellow", (245, 158, 11)), ("red", (239, 68, 68))):
        png = tray_host.render_status_icon_png(status)
        assert png.startswith(b"\x89PNG\r\n\x1a\n") and png[12:16] == b"IHDR"
        assert struct.unpack_from(">IIBBBBB", png, 16) == (64, 64, 8, 6, 0, 0, 0)
        size, kind = struct.unpack_from(">I4s", png, 33)
        assert kind == b"IDAT" and png is tray_host.render_status_icon_png(status)
        rgba = zlib.decompress(png[41:41 + size])

        def pixel(x, y):
            begin = y * 257 + 1 + x * 4
            return tuple(rgba[begin:begin + 4])

        assert pixel(0, 0) == (0, 0, 0, 0) and pixel(63, 63) == (0, 0, 0, 0)
        red, green, blue, alpha = pixel(30, 30)
        assert alpha == 255 and blue > red > green
        assert pixel(49, 49) == (*jewel, 255) and pixel(38, 49)[3] == 0
        assert any(0 < pixel(x, y)[3] < 255 for y in range(64) for x in range(64))
    _verify_auto_companion()
    print("Tray PNG alpha, companion session transitions, and passive browser-only launch passed.")

    assert power_dock.DEFAULT_RATIO == 0.75 and power_dock.DEFAULT_PRESET == "left_75"
    assert power_dock.MIN_RATIO == 0.25 and power_dock.MAX_RATIO == 0.80
    assert power_dock.MIN_PANE_WIDTH == 360
    work_area = (-1921, 40, 0, 1040)
    gemini, hud = power_dock.compute_split_rects(work_area)
    assert gemini == (-1921, 40, 1441, 1000) and hud == (-480, 40, 480, 1000)
    gemini, hud = power_dock.compute_split_rects(work_area, ratio=0.36, gemini_side="right")
    assert hud == (-1921, 40, 1229, 1000) and gemini == (-692, 40, 692, 1000)
    assert power_dock.compute_split_rects((0, 0, 100, 100), ratio=-1)[0][2] == 25
    assert power_dock.compute_split_rects((0, 0, 100, 100), ratio=2)[0][2] == 80
    assert power_dock.compute_split_rects((0, 0, 760, 100), ratio=.25)[0][2] == 360
    assert power_dock.compute_split_rects((0, 0, 760, 100), ratio=.80)[1][2] == 360
    assert power_dock.compute_split_rects((0, 0, 720, 100), ratio=.80)[0][2] == 360
    assert power_dock.compensate_invisible_frame(
        (100, 200, 600, 700), (0, 0, 800, 900), (7, 0, 793, 893),
    ) == (93, 200, 614, 707)
    assert power_dock.compensate_invisible_frame(
        (-700, 40, 699, 1000), (0, 0, 800, 900), (-5, 30, 750, 910),
    ) == (-700, 16, 723, 1024)

    gemini_hwnd, hud_hwnd = 10, 20
    iconic, zoomed, calls, events = {gemini_hwnd}, {hud_hwnd}, [], []
    foreground = 99

    def show(hwnd, action):
        calls.append((hwnd, action))
        if action == win32con.SW_MINIMIZE:
            iconic.add(hwnd)
        elif action == win32con.SW_RESTORE:
            iconic.discard(hwnd)
            zoomed.discard(hwnd)

    window_api = SimpleNamespace(
        IsIconic=iconic.__contains__, ShowWindow=show,
        GetForegroundWindow=lambda: foreground, SetWindowPos=lambda *args: calls.append(args),
        GetWindowRect=lambda hwnd: gemini if hwnd == gemini_hwnd else hud,
    )
    with tempfile.TemporaryDirectory(dir=BASE) as temp, patch.multiple(
        power_dock, win32gui=window_api, _work_area=lambda hwnd: work_area,
        find_gemini_window=lambda: gemini_hwnd, find_hud_window=lambda *_: hud_hwnd,
        find_gemini_executable=lambda: None, _available_window=lambda hwnd: True,
        _is_zoomed=zoomed.__contains__, _visible_window_rect=lambda hwnd, target: target,
    ):
        prefs = Path(temp) / "dock-prefs.json"
        prefs.write_text('{"version": 1, "preset": "right_36", "ratio": 0.36, "gemini_side": "right"}', encoding="utf-8")
        dock = power_dock.WindowDockManager(storage_dir=Path(temp))
        dock.set_on_change(events.append)
        try:
            state = dock.snapshot()
            assert (state["preset"], state["ratio"], state["gemini_side"]) == ("left_75", 0.75, "left")
            with patch.object(dock, "_watch_loop"):
                state = dock.snap(preset="right_36", auto_launch=False)
            assert state["docked"] and state["magnetic_follow"] and state == events[-1]
            assert calls[0] == (gemini_hwnd, win32con.SW_RESTORE)
            assert calls[2] == (hud_hwnd, win32con.SW_RESTORE)
            assert calls[1][2:6] == gemini and calls[3][2:6] == hud

            calls.clear()
            iconic.add(gemini_hwnd)
            dock._watch_pair((gemini_hwnd, hud_hwnd), 0.36, "right")
            assert calls == [(hud_hwnd, win32con.SW_MINIMIZE)] and iconic == {gemini_hwnd, hud_hwnd}
            calls.clear()
            iconic.remove(hud_hwnd)
            dock._watch_pair((gemini_hwnd, hud_hwnd), 0.36, "right")
            assert not iconic and calls[0] == (gemini_hwnd, win32con.SW_RESTORE)

            calls.clear()
            foreground = gemini_hwnd
            dock._watch_pair((gemini_hwnd, hud_hwnd), 0.36, "right")
            flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
            assert calls == [
                (hwnd, order, 0, 0, 0, 0, flags)
                for hwnd in (hud_hwnd, gemini_hwnd)
                for order in (win32con.HWND_TOPMOST, win32con.HWND_NOTOPMOST)
            ]

            with patch.object(power_dock, "_available_window", side_effect=lambda hwnd: hwnd != hud_hwnd), \
                    patch.object(power_dock, "find_hud_window", return_value=None):
                dock._watch_pair((gemini_hwnd, hud_hwnd), 0.36, "right")
            assert not events[-1]["docked"] and not events[-1]["hud_found"] and not events[-1]["last_error"]
            assert dock.set_follow(True)["docked"]
            assert dock.undock()["magnetic_follow"] is False
            state = dock.act("set_ratio", ratio=76, auto_launch=False, resnap=False)
            assert (state["preset"], state["ratio"], state["gemini_side"]) == ("custom", 0.76, "right")
            _expect_tool_error(lambda: dock.act("set_ratio", ratio=float("nan")), "有效的双窗宽度比例")
            assert json.loads(prefs.read_text(encoding="utf-8")) == {
                "version": 2, "ratio": 0.76, "gemini_side": "right", "preset": "custom", "magnetic_follow": False,
                "auto_companion": True,
            }
            reloaded = power_dock.WindowDockManager(storage_dir=Path(temp))
            try:
                state = reloaded.snapshot()
                assert (state["preset"], state["ratio"], state["gemini_side"]) == ("custom", 0.76, "right")
                assert not state["magnetic_follow"] and not state["docked"]
            finally:
                reloaded.close()

            gemini_exe, browser_exe = Path(temp) / "Gemini.exe", Path(temp) / "chrome.exe"
            dock.set_monitor_port(12345)
            with patch.multiple(
                power_dock, find_gemini_window=lambda: None, find_hud_window=lambda *_: None,
                find_gemini_executable=lambda: gemini_exe, _find_hud_browser=lambda: browser_exe,
            ), patch.object(dock, "_wait_for_window", side_effect=[hud_hwnd, gemini_hwnd]) as wait, \
                    patch("power_dock.subprocess.Popen") as launch:
                _expect_tool_error(lambda: dock.snap(auto_launch=False), "请先打开 Gemini")
                launch.assert_not_called()
                assert dock._resolve_pair(auto_launch=True) == (gemini_hwnd, hud_hwnd)
                assert [args.args[0] for args in launch.call_args_list] == [
                    [str(browser_exe), "--app=http://127.0.0.1:12345/", "--window-size=1280,820"],
                    [str(gemini_exe)],
                ]
                assert all(args.kwargs == {"creationflags": subprocess.DETACHED_PROCESS, "close_fds": True}
                           for args in launch.call_args_list)
                assert [args.args[1:] for args in wait.call_args_list] == [(6.0, 0.2), (8.0, 0.25)]
        finally:
            dock.close()
    print("Dual-window geometry, magnetic follow, focus order, and preference persistence passed.")

    async def verify_without_science():
        with tempfile.TemporaryDirectory(dir=BASE) as temp, patch(
            "power_science.has_science_software",
            return_value={"available": False, "origin": False, "aspen": False},
        ):
            async with Client(create_server(None, Path(temp))) as client:
                tools = await client.list_tools()
                expected = CORE_TOOLS | POWER_TOOLS
                assert len(tools) == 53 and {tool.name for tool in tools} == expected

    asyncio.run(verify_without_science())
    print("v2.0 tool registration passed with exactly 53 tools when scientific software is unavailable.")


def verify_power_tools_integration(call, root: Path):
    root.mkdir()
    png = _png_fixture()
    (root / "chart.png").write_bytes(png)
    (root / "crop.png").write_bytes(_png_fixture((b"\0\0\xff" * 2 + b"\xff\0\0",) * 2))
    _document_fixtures(root, png)

    def path(name=""):
        return str((root / name).relative_to(BASE / "pilot"))

    def structured(tool, **arguments):
        response = call(tool, **arguments)
        assert not response.get("isError"), (tool, response)
        return response["structuredContent"]

    def rejected(tool, **arguments):
        response = call(tool, **arguments)
        assert response.get("isError"), (tool, response)

    word = structured("read_document", path=path("report.docx"))
    assert "## 报告标题" in word["text"] and r"A\|B" in word["tables"][0]
    assert word["comments"][0]["text"] == "Review note" and word["embedded_images"][0]["member"] == "word/media/chart.png"
    workbook = structured("read_document", path=path("data.xlsx"), max_rows=2)
    assert workbook["sheets"] == ["Data", "Other"] and workbook["next_row"] == 3 and workbook["truncated"]
    assert workbook["rows"] == [["共享文本", None, 25], []] and "共享文本" in workbook["markdown"]
    assert structured("read_document", path=path("data.xlsx"), start_row=3)["rows"] == [["Inline", False]]
    assert structured("read_document", path=path("data.xlsx"), sheet="Other")["rows"] == [[None, 99]]
    assert structured("read_document", path=path("data.csv"), start_row=2)["rows"] == [["样例", "3"]]
    assert structured("read_document", path=path("data.tsv"), start_row=2)["rows"] == [["温度", "25"]]
    slides = structured("read_document", path=path("slides.pptx"))
    assert [slide["number"] for slide in slides["slides"]] == [2, 10]
    assert slides["slides"][0]["text"] == "First slide" and slides["slides"][0]["notes"] == "Speaker notes"
    assert "Table item" in slides["slides"][0]["tables"][0] and slides["embedded_images"][0]["bytes"] == len(png)
    assert structured("read_document", path=path("slides.pptx"), start_page=2, end_page=2)["slides"][0]["number"] == 10
    pdf = structured("read_document", path=path("pages.pdf"), start_page=2)
    assert pdf["total_pages"] == 2 and pdf["metadata"]["/Title"] == "PDF fixture"
    assert pdf["outline_titles"] == ["Fixture outline"] and "Second page" in pdf["pages"][0]["text"]
    rejected("read_document", path="../server.py")

    sheets = [
        {"name": "统计", "headers": ["地区", "数量", "已确认", "公式", "备注"],
         "rows": [["深圳", 2, True, "=SUM(B2:B3)", "  中文字段  "], ["杭州", -3.25, False, None, "第二行"]],
         "freeze_header": True, "auto_filter": True},
        {"name": "Other", "rows": [[1, None, "=1+1"]]},
    ]
    result = structured("write_document", path=path("generated.xlsx"), sheets=sheets)
    assert result["sheets"] == ["统计", "Other"] and result["bytes_written"] == (root / "generated.xlsx").stat().st_size
    generated = structured("read_document", path=path("generated.xlsx"), sheet="统计")
    assert generated["rows"] == [sheets[0]["headers"], *sheets[0]["rows"]]
    assert structured("read_document", path=path("generated.xlsx"), sheet="Other")["rows"] == [[1, None, "=1+1"]]
    with zipfile.ZipFile(root / "generated.xlsx") as package:
        worksheet = ET.fromstring(package.read("xl/worksheets/sheet1.xml"))
        assert worksheet.find(".//{*}pane").attrib["ySplit"] == "1"
        assert worksheet.find("{*}autoFilter").attrib["ref"] == "A1:E3"
        assert worksheet.find(".//{*}c[@r='A1']").get("s") == "1"
        assert worksheet.find(".//{*}c[@r='C2']").get("t") == "b"
        assert worksheet.find(".//{*}c[@r='D2']/{*}f").text == "SUM(B2:B3)"
        assert len(worksheet.findall("{*}cols/{*}col")) == 5
        styles = ET.fromstring(package.read("xl/styles.xml"))
        assert styles.findall("{*}fonts/{*}font")[1].find("{*}b") is not None
    rejected("write_document", path=path("generated.xlsx"), sheets=sheets)
    rejected("write_document", path=path("invalid.xlsx"), sheets=[{"name": "dup"}, {"name": "DUP"}])
    assert not (root / "invalid.xlsx").exists()

    blocks = [
        {"type": "heading", "level": 2, "text": "工程小结"},
        {"type": "paragraph", "text": "第一行\n第二行\t结尾 & 工况"},
        {"type": "bullet", "text": "检查项"},
        {"type": "table", "rows": [["名称", "结果"], ["产量", "A|B"]]},
        {"type": "image", "path": path("chart.png"), "width_inches": 2.5, "caption": "图一"},
    ]
    result = structured("write_document", path=path("generated.docx"), title="验证报告", blocks=blocks)
    assert result["block_count"] == len(blocks) and result["images"] == 1
    generated = structured("read_document", path=path("generated.docx"))
    assert generated["paragraphs"] == ["验证报告", "## 工程小结", "第一行\n第二行\t结尾 & 工况", "- 检查项", "图一"]
    assert "A\\|B" in generated["tables"][0] and generated["embedded_images"][0]["bytes"] == len(png)
    with zipfile.ZipFile(root / "generated.docx") as package:
        doc = ET.fromstring(package.read("word/document.xml"))
        assert doc.find(".//{*}tblBorders/{*}bottom") is not None
        assert doc.find(".//{*}inline/{*}extent").get("cx") == str(round(2.5 * 914400))
        assert package.read("word/media/image1.png") == png
        assert package.testzip() is None
    original = (root / "generated.docx").read_bytes()
    rejected("write_document", path=path("generated.docx"), overwrite=True, blocks=[{"type": "image", "path": "../server.py"}])
    assert (root / "generated.docx").read_bytes() == original and not list(root.glob(".mcp-*"))
    rejected("write_document", path="../outside.xlsx", sheets=sheets)
    replaced = structured("write_document", path=path("generated.docx"), title="更新报告", overwrite=True)
    assert replaced["format"] == "docx" and structured("read_document", path=path("generated.docx"))["text"] == "更新报告"

    for options in (
        {"path": path("chart.png")},
        {"path": path("report.docx"), "archive_member": "word/media/chart.png"},
        {"path": path("chart.png"), "max_dimension": 2},
    ):
        result = call("view_image", **options)
        assert not result.get("isError"), result
        image = next(block for block in result["content"] if block["type"] == "image")
        metadata = json.loads(next(block["text"] for block in result["content"] if block["type"] == "text"))
        assert image["mimeType"] == "image/png" and base64.b64decode(image["data"]).startswith(png[:8])
        assert metadata["width"] == options.get("max_dimension", 3) and metadata["archive_member"] == options.get("archive_member")
        assert (metadata["original_width"], metadata["original_height"], metadata["crop_box"]) == (3, 2, None)
    crop = [2, 0, 1, 2]
    cropped = call("view_image", path=path("crop.png"), crop_box=crop, max_dimension=1)
    assert not cropped.get("isError"), cropped
    metadata = json.loads(next(block["text"] for block in cropped["content"] if block["type"] == "text"))
    assert (metadata["width"], metadata["height"], metadata["original_width"], metadata["original_height"]) == (1, 1, 3, 2)
    assert metadata["crop_box"] == crop
    pixel = power_windows._powershell("""
        Add-Type -AssemblyName System.Drawing
        $stream = [IO.MemoryStream]::new([Convert]::FromBase64String($request.data))
        $bitmap = [Drawing.Bitmap]::new($stream)
        try {
            $pixel = $bitmap.GetPixel(0, 0)
            return @{ red=$pixel.R; green=$pixel.G; blue=$pixel.B }
        } finally { $bitmap.Dispose(); $stream.Dispose() }
        """, {"data": next(block["data"] for block in cropped["content"] if block["type"] == "image")})
    assert pixel["red"] > 200 and pixel["green"] < 5 and pixel["blue"] < 5, pixel
    archived_crop = call("view_image", path=path("report.docx"), archive_member="word/media/chart.png", crop_box=[1, 0, 2, 1])
    assert not archived_crop.get("isError"), archived_crop
    metadata = json.loads(next(block["text"] for block in archived_crop["content"] if block["type"] == "text"))
    assert (metadata["width"], metadata["height"], metadata["crop_box"]) == (2, 1, [1, 0, 2, 1])
    for out_of_bounds in ([2, 0, 2, 2], [-1, 0, 1, 1], [0, 0, 0, 1], [0, 0, 1]):
        rejected("view_image", path=path("crop.png"), crop_box=out_of_bounds)
    rejected("view_image", path=path("report.docx"), archive_member="../word/media/chart.png")

    for directory, content in (("left", "before"), ("right", "after")):
        folder = root / directory
        (folder / "node_modules").mkdir(parents=True)
        (folder / "node_modules" / "ignored.txt").write_text(directory, encoding="utf-8")
        (folder / "change.txt").write_text(content + "\n", encoding="utf-8")
        (folder / "same.txt").write_text("common", encoding="utf-8")
        (folder / f"{directory}-only.txt").write_text(directory, encoding="utf-8")
    diff = structured("compare_files", left_path=path("left/change.txt"), right_path=path("right/change.txt"))
    assert "-before" in diff["diff"] and "+after" in diff["diff"] and diff["left"]["sha256"] != diff["right"]["sha256"]
    trees = structured("compare_files", left_path=path("left"), right_path=path("right"))
    assert trees["modified"] == ["change.txt"] and trees["identical_count"] == 1
    assert trees["only_in_left"] == ["left-only.txt"] and trees["only_in_right"] == ["right-only.txt"]
    assert not trees["truncated"]
    limited_tree = structured("compare_files", left_path=path("left"), right_path=path("right"), max_files=1)
    assert limited_tree["truncated"] and limited_tree["only_in_left"] == limited_tree["only_in_right"] == []

    git = find_git()
    assert git, "Git for Windows is required by the Git integration test."
    checkout = root / "checkout"
    checkout.mkdir()

    def git_run(*args):
        return subprocess.run(
            [git, "-C", str(checkout), *args], check=True, capture_output=True, timeout=10,
            env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        ).stdout

    # Reuse existing history to exercise log and diffs without creating a commit.
    git_run("clone", "-q", "--local", "--no-hardlinks", "--single-branch", "--no-tags", str(BASE), ".")
    head = git_run("rev-parse", "--short", "HEAD").decode("ascii").strip()
    tracked_name = "pilot/hello.py"
    with (checkout / tracked_name).open("a", encoding="utf-8") as tracked:
        tracked.write("\n# fixture updated\n")
    changes = structured("git_status_diff", repo_path=path("checkout"), target_path=tracked_name)
    assert f" M {tracked_name}" in changes["status"] and changes["log"].startswith(head)
    assert "+# fixture updated" in changes["diff"], changes
    git_run("add", tracked_name)
    assert "+# fixture updated" in structured("git_status_diff", repo_path=path("checkout"), staged=True)["diff"]
    assert structured("git_status_diff", repo_path=path("checkout"), include_diff=False)["diff"] == ""
    git_run("config", "--local", "--add", "include.path", "missing-fixture.gitconfig")
    rejected("git_status_diff", repo_path=path("checkout"))
    git_run("config", "--local", "--unset", "include.path")

    for extension in ("zip", "tar.gz"):
        archive_name = f"bundle.{extension}"
        bundle = structured("manage_archive", action="create", archive_path=path(archive_name), target_path=path("left"), format=extension)
        assert bundle["files"] == 3
        members = structured("inspect_archive", path=path(archive_name), pattern="*.txt")
        assert {entry["name"] for entry in members["entries"]} == {"change.txt", "same.txt", "left-only.txt"}
        destination = root / f"expanded-{extension}"
        destination.mkdir()
        (destination / "retained.txt").write_text("keep", encoding="utf-8")
        assert structured("manage_archive", action="extract", archive_path=path(archive_name), target_path=path(destination.name))["files"] == 3
        assert (destination / "change.txt").read_text(encoding="utf-8") == "before\n"
        assert (destination / "retained.txt").read_text(encoding="utf-8") == "keep"

    with zipfile.ZipFile(root / "slip.zip", "w") as package:
        package.writestr("safe.txt", "should stay staged")
        package.writestr("../escape.txt", "blocked")
    rejected("manage_archive", action="extract", archive_path=path("slip.zip"), target_path=path("unsafe/nested/output"))
    assert not (root / "unsafe").exists() and not (root / "escape.txt").exists()
    with zipfile.ZipFile(root / "link.zip", "w") as package:
        link = zipfile.ZipInfo("link.txt")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        package.writestr(link, "target.txt")
    rejected("manage_archive", action="extract", archive_path=path("link.zip"), target_path=path("zip-links"))
    with tarfile.open(root / "link.tar.gz", "w:gz") as package:
        link = tarfile.TarInfo("hardlink.txt")
        link.type = tarfile.LNKTYPE
        link.linkname = "file.txt"
        package.addfile(link)
    rejected("manage_archive", action="extract", archive_path=path("link.tar.gz"), target_path=path("tar-links"))

    with closing(sqlite3.connect(root / "sample.sqlite")) as database, database:
        database.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, name TEXT)")
        database.executemany("INSERT INTO notes (name) VALUES (?)", [("alpha",), ("beta",)])
        database.execute("CREATE VIEW names AS SELECT name FROM notes")
    db_path = path("sample.sqlite")
    schema = {entry["name"]: entry for entry in structured("query_sqlite", db_path=db_path)["tables"]}
    assert schema["notes"]["row_count"] == 2 and schema["names"]["type"] == "view"
    with closing(sqlite3.connect(root / "large.sqlite")) as database, database:
        database.execute("CREATE TABLE bulky(data BLOB)")
        database.execute("INSERT INTO bulky VALUES (zeroblob(?))", (17 * 1024 * 1024,))
    large = structured("query_sqlite", db_path=path("large.sqlite"))["tables"][0]
    assert large["row_count"] is None and large["columns"][0]["name"] == "data"
    limited = structured("query_sqlite", db_path=db_path, sql="SELECT name FROM notes WHERE id > ? ORDER BY id", params=[0], max_rows=1)
    assert limited == {"columns": ["name"], "rows": [["alpha"]], "truncated": True}
    assert structured("query_sqlite", db_path=db_path, sql="PRAGMA table_info(notes)")["rows"][1][1] == "name"
    for sql in ("DELETE FROM notes", "CREATE TABLE blocked(id)", "PRAGMA query_only=off",
                "ATTACH DATABASE ':memory:' AS other", "SELECT 1; SELECT 2"):
        rejected("query_sqlite", db_path=db_path, sql=sql)
    assert structured("query_sqlite", db_path=db_path, sql="SELECT count(*) FROM notes")["rows"] == [[2]]

    job = structured("background_job_control", action="start", cwd=path(),
                     command="Write-Output '后台输出'; [Console]::Error.WriteLine('fixture stderr')")
    job_state = structured("background_job_status", job_id=job["job_id"], wait_seconds=6)
    assert job_state["exit_code"] == 0 and "后台输出" in job_state["stdout"] and "fixture stderr" in job_state["stderr"], job_state
    running = structured("background_job_control", action="start", cwd=path(), command="Start-Sleep -Seconds 30")
    assert any(entry["job_id"] == running["job_id"] for entry in structured("background_job_status")["jobs"])
    assert structured("background_job_control", action="stop", job_id=running["job_id"])["status"] == "stopped"
    rejected("background_job_control", action="start", cwd="..", command="Write-Output blocked")

    diagnostics = structured("system_diagnostics")
    assert diagnostics["os"] == "Windows" and diagnostics["memory"]["total_gb"] > 0
    assert diagnostics["drives"] and diagnostics["cli_versions"]["python"]
    processes = structured("inspect_processes_ports", mode="both", port=17659, limit=20)
    assert processes["processes"] and any(entry["port"] == 17659 for entry in processes["ports"])
    for url in ("http://127.0.0.1:17662", "http://localhost"):
        rejected("http_fetch", url=url)
        rejected("http_download", url=url, destination_path=path("blocked-download.bin"))
    assert not (root / "blocked-download.bin").exists()

    note = structured("memory_write", action="upsert", key="fixture", content="Project check", tags=["Release"])
    assert note["entry"]["updated_at"] and structured("memory_read", query="CHECK", tag="release")["total"] == 1
    assert structured("memory_read", key="fixture")["entry"]["content"] == "Project check"
    assert structured("memory_write", action="delete", key="fixture")["deleted"]
    assert structured("memory_read", key="fixture")["entry"] is None
    print("Power tools passed through MCP for Office/PDF, multimodal images, diffs, archives, SQLite, jobs, diagnostics, SSRF, and memory.")


def _remove_fixture_tree(path: Path):
    if not path.exists():
        return
    fixture = path.resolve()
    if fixture.parent != (BASE / "pilot").resolve() or not fixture.name.startswith("mcp-batch-"):
        raise ValueError("The test cleanup path is outside the pilot fixture directory.")

    def retry_read_only(function, filename, error):
        current = Path(filename)
        if not isinstance(error, PermissionError) or not current.is_relative_to(fixture) or current.lstat().st_file_attributes & REPARSE:
            raise error
        current.chmod(stat.S_IREAD | stat.S_IWRITE)
        function(filename)

    shutil.rmtree(fixture, onexc=retry_read_only)


def _verify_streamed_command(call, cwd: str):
    script = (
        "$out = [Console]::OpenStandardOutput(); $err = [Console]::OpenStandardError(); "
        "$encoding = [Text.Encoding]::ASCII; "
        f"$out.Write($encoding.GetBytes('A' * {MAX_CMD_STDOUT_BYTES}), 0, {MAX_CMD_STDOUT_BYTES}); "
        f"$err.Write($encoding.GetBytes('B' * {MAX_CMD_STDERR_BYTES}), 0, {MAX_CMD_STDERR_BYTES}); "
    )
    for extra in ("", "$flood = $encoding.GetBytes('Z' * 65536); for ($i=0; $i -lt 32; $i++) { "
                      "$out.Write($flood, 0, $flood.Length); $err.Write($flood, 0, $flood.Length) }"):
        result = call("run_command", command=script + extra, cwd=cwd)["structuredContent"]
        assert result["exit_code"] == 0 and not result["timed_out"], result
        assert result["stdout"] == "A" * MAX_CMD_STDOUT_BYTES and result["stderr"] == "B" * MAX_CMD_STDERR_BYTES
        assert result["stdout_truncated"] == result["stderr_truncated"] == bool(extra)


def _verify_job_hud(client, call, cwd: str, hud_url: str, hud_headers: dict):
    with client.stream("GET", hud_url + "/events", headers=hud_headers, timeout=10) as stream:
        lines = stream.raise_for_status().iter_lines()
        assert json.loads(next(lines)[6:])["type"] == "state"
        started = call("background_job_control", action="start", cwd=cwd, command=(
            "$ProgressPreference = 'SilentlyContinue'; $encoding = [Text.Encoding]::ASCII; "
            "[Console]::OpenStandardOutput().Write($encoding.GetBytes('o' * 6500), 0, 6500); "
            "[Console]::OpenStandardError().Write($encoding.GetBytes('e' * 6500), 0, 6500); "
            "[Console]::Out.Flush(); [Console]::Error.Flush(); [Threading.Thread]::Sleep(25000)"
        ))["structuredContent"]
        assert started["status"] == "running"
        job_id = started["job_id"]

        def wait_for_job(predicate):
            for line in lines:
                if not line.startswith("data: "):
                    continue
                event = json.loads(line[6:])
                if event["type"] == "job" and event["job"]["job_id"] == job_id and predicate(event["job"]):
                    return event["job"]
            raise AssertionError("The job SSE stream closed before delivering the expected state.")

        first = wait_for_job(lambda job: job["status"] == "running")
        assert first["stdout"] == first["stderr"] == ""
        live = wait_for_job(lambda job: len(job["stdout"]) == len(job["stderr"]) == 6000)
        assert live["status"] == "running" and live["started_at"] > 0
        snapshot = client.get(hud_url + "/api/state", headers=hud_headers).raise_for_status().json()
        observed = next(job for job in snapshot["jobs"] if job["job_id"] == job_id)
        assert observed["stdout"] == "o" * 6000 and observed["stderr"] == "e" * 6000, {
            name: (len(observed[name]), repr(observed[name][-32:]), len(live[name]), repr(live[name][-32:]))
            for name in ("stdout", "stderr")
        }
        stopped = client.post(hud_url + "/api/jobs/stop", json={"job_id": job_id}, headers=hud_headers).raise_for_status().json()
        assert stopped["ok"] and stopped["job"]["status"] == "stopped"
        assert wait_for_job(lambda job: job["status"] == "stopping")["job_id"] == job_id
        finished = wait_for_job(lambda job: job["status"] == "stopped")
        assert finished["finished_at"] >= finished["started_at"] and finished["stdout"] == live["stdout"]


def verify_v20_suite(call, client, hud_url, hud_headers, token, version, subdir_rel, subdir_path):
    hud_html = client.get(hud_url + "/").raise_for_status().text

    def structured(tool, **arguments):
        result = call(tool, **arguments)
        assert not result.get("isError"), result
        return result["structuredContent"]

    scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", hud_html, re.IGNORECASE | re.DOTALL)
    assert scripts, "The HUD did not contain an inline script."
    node = shutil.which("node")
    if node:
        with tempfile.TemporaryDirectory(dir=BASE, prefix="mcp-hud-js-") as temp:
            for index, script in enumerate(scripts):
                script_path = Path(temp) / f"hud-{index}.js"
                script_path.write_text(script, encoding="utf-8")
                checked = subprocess.run(
                    [node, "--check", str(script_path)], capture_output=True, text=True, timeout=30,
                )
                assert checked.returncode == 0, checked.stderr or checked.stdout
    for marker in (
        "inspector", "set-profile", "toggle-desktop", "checkpoints", "artifacts", "autoCompanionBtn", "dockRatioSlider", "dockFollowBtn",
        'min="25" max="80" step="1" value="75"', "dock-reset-31", "prefs-popover", "mode-tabs", "filesView", "terminalView", "promptBasket",
        '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,', "toggle-auto-companion",
    ):
        assert marker in hud_html, marker
    assert "dockPresetSelect" not in hud_html and "dockSnapBtn" not in hud_html

    dock = client.get(hud_url + "/api/state", headers=hud_headers).raise_for_status().json()["dock"]
    assert dock["preset"] == "left_75" and dock["gemini_side"] == "left" and not dock["docked"] and not dock["magnetic_follow"]
    assert dock["auto_companion"] is True
    assert (dock["ratio"], dock["default_ratio"], dock["min_ratio"], dock["max_ratio"]) == (0.75, 0.75, 0.25, 0.80)
    assert {item["id"] for item in dock["presets"]} == set(power_dock.LAYOUT_PRESETS)

    def dock_action(action, **options):
        response = client.post(
            hud_url + "/api/dock", headers=hud_headers, json={"action": action, "auto_launch": False, **options},
        ).raise_for_status().json()
        assert response["ok"], response
        return response["dock"]

    assert dock_action("status")["preset"] == dock["preset"]
    assert client.post(hud_url + "/api/dock", json={"action": "status", "auto_launch": False}).status_code == 403
    with client.stream("GET", hud_url + "/events", headers=hud_headers, timeout=10) as stream:
        lines = stream.raise_for_status().iter_lines()
        initial = json.loads(next(lines).removeprefix("data: "))
        assert initial["type"] == "state" and initial["state"]["dock"]["preset"] == "left_75"

        def dock_event():
            for line in lines:
                if line.startswith("data: "):
                    event = json.loads(line[6:])
                    if event["type"] == "dock":
                        return event["dock"]
            raise AssertionError("The SSE stream closed before publishing a dock event.")

        changed = dock_action("set_preset", preset="right_36", resnap=False)
        assert changed["preset"] == "right_36" and changed["ratio"] == 0.36 and changed["gemini_side"] == "right"
        assert dock_event() == changed and not changed["docked"]
        for raw, expected in ((0.10, 0.25), (0.95, 0.80), (0.75, 0.75)):
            ratio_state = dock_action("set_ratio", ratio=raw, resnap=False)
            assert ratio_state["ratio"] == expected and ratio_state["gemini_side"] == "right"
            assert dock_event() == ratio_state and not ratio_state["docked"]
        swapped = dock_action("swap_side", resnap=False)
        assert (swapped["preset"], swapped["ratio"], swapped["gemini_side"]) == ("left_75", 0.75, "left")
        assert dock_event() == swapped
        followed = dock_action("set_follow", magnetic_follow=False)
        assert dock_event() == followed and followed["magnetic_follow"] is False
        undocked = dock_action("undock")
        assert dock_event() == undocked and not undocked["docked"] and not undocked["magnetic_follow"]
        for enabled in (False, True):
            companion = dock_action("set_auto_companion", auto_companion=enabled)
            assert dock_event() == companion and companion["auto_companion"] is enabled and not companion["docked"]
    assert client.get(hud_url + "/api/state", headers=hud_headers).raise_for_status().json()["dock"]["preset"] == "left_75"
    rejected_dock = client.post(
        hud_url + "/api/dock", headers=hud_headers,
        json={"action": "set_preset", "preset": "unknown", "auto_launch": False},
    )
    assert rejected_dock.status_code == 400 and rejected_dock.json()["ok"] is False
    print("HUD docking state, authenticated actions, and SSE passed without launching or moving windows.")

    def ide_post(action, **body):
        return client.post(hud_url + "/api/ide/" + action, headers=hud_headers, json=body)

    def ide(action, **body):
        result = ide_post(action, **body).raise_for_status().json()
        assert result["ok"], result
        return result

    assert client.post(hud_url + "/api/ide/roots", json={}).status_code == 403
    roots = ide("roots")
    assert roots["roots"] == [str(BASE / "pilot")] and roots["default_path"] == str(BASE / "pilot")
    assert ide("list", path=roots["default_path"])["parent"] is None

    ide_dir = subdir_path / "ide"
    ide_dir.mkdir()
    (ide_dir / "Z-folder").mkdir()
    (ide_dir / "a-folder").mkdir()
    ide_file = ide_dir / "a-note.md"
    ide_file.write_bytes(b"# Before\r\n\r\n")
    listing = ide("list", path=str(ide_dir))
    assert listing["absolute_path"] == str(ide_dir) and listing["parent"] == str(subdir_path)
    assert [entry["name"] for entry in listing["entries"]] == ["a-folder", "Z-folder", "a-note.md"]
    assert listing["entries"][-1]["path"] == str(ide_file)
    linked = ide_dir / "linked.md"
    os.link(ide_file, linked)
    try:
        entry = next(item for item in ide("list", path=str(ide_dir))["entries"] if item["name"] == linked.name)
        assert entry["kind"] == "link" and "path" not in entry
        assert ide_post("read", path=str(linked)).status_code == 400
    finally:
        linked.unlink()
    opened = ide("read", path=str(ide_file))
    assert opened["text"] == "# Before\r\n\r\n" and opened["size_bytes"] == len(ide_file.read_bytes())
    checkpoint_count = structured("checkpoint_inspect", action="list")["count"]
    updated_text = "# 工作台笔记\r\n\r\n"
    with client.stream("GET", hud_url + "/events", headers=hud_headers, timeout=10) as stream:
        lines = stream.raise_for_status().iter_lines()
        assert json.loads(next(lines).removeprefix("data: "))["type"] == "state"
        saved = ide("write", path=str(ide_file), text=updated_text, expected_sha256=opened["sha256"])
        saved_events = set()
        for line in lines:
            if line.startswith("data: "):
                event = json.loads(line[6:])
                if event["type"] in {"artifact", "checkpoints"}:
                    saved_events.add(event["type"])
                if saved_events == {"artifact", "checkpoints"}:
                    break
        assert saved_events == {"artifact", "checkpoints"}
    assert ide_file.read_bytes() == updated_text.encode("utf-8") and saved["sha256"] != opened["sha256"]
    assert ide_post("write", path=str(ide_file), text="stale", expected_sha256=opened["sha256"]).status_code == 400
    checkpoints = structured("checkpoint_inspect", action="list")
    assert checkpoints["count"] == checkpoint_count + 1
    assert any(
        any(change.get("path") == saved["path"] for change in snapshot["files"])
        for snapshot in checkpoints["snapshots"]
    )
    artifact = next(item for item in structured("artifact_inspect", action="list")["artifacts"] if item["path"] == saved["path"])
    assert "preview_url" not in artifact
    artifact = structured("artifact_inspect", action="preview", artifact_id=artifact["artifact_id"])
    assert "<h1>工作台笔记</h1>" in client.get(hud_url + artifact["preview_url"]).raise_for_status().text

    large = str(ide_dir / "large.txt")
    large_text = "#" * (512 * 1024 - 2) + "\r\n"
    assert ide("write", path=large, text=large_text)["bytes_written"] == 512 * 1024
    assert ide("read", path=large)["text"] == large_text
    assert ide_post("write", path=large, text=large_text + "x").status_code == 400
    (ide_dir / "many-lines.txt").write_text("x\n" * 4001, encoding="utf-8", newline="\n")
    truncated = ide("read", path=str(ide_dir / "many-lines.txt"))
    assert truncated["truncated"] and truncated["read_only"] and truncated["end_line"] == 400

    protected = str(BASE / "server.py")
    assert ide_post("read", path=protected).status_code == 400
    assert ide_post("write", path=protected, text="blocked").status_code == 400
    assert ide_post("list", path=str(BASE)).status_code == 400
    assert ide_post("terminal", cwd=str(BASE), command="Write-Output 'blocked'").status_code == 400
    started = ide("terminal", cwd=str(ide_dir), command="Write-Output 'ide-term-ok'")
    assert started["cwd"] == str(ide_dir)
    for _ in range(80):
        jobs = client.get(hud_url + "/api/state", headers=hud_headers).raise_for_status().json()["jobs"]
        job = next((item for item in jobs if item["job_id"] == started["job"]["job_id"]), None)
        if job and job["status"] not in ("running", "stopping"):
            break
        time.sleep(0.1)
    assert job and job["status"] == "completed" and job["stdout"].strip() == "ide-term-ok", job
    print("HUD IDE root navigation, scoped read/write, checkpoints, artifact refresh, and PowerShell passed.")

    progress = structured(
        "task_progress", focus="v2.0 验收",
        steps=[{"title": "步骤一", "status": "done"}, {"title": "步骤二", "status": "in_progress"}],
    )
    assert progress["focus"] == "v2.0 验收" and len(progress["steps"]) == 2
    state = client.get(hud_url + "/api/state", headers=hud_headers).raise_for_status().json()
    assert state["progress"]["focus"] == "v2.0 验收" and len(state["progress"]["steps"]) == 2

    widget_path = f"{subdir_rel}/widget.html"
    widget_content = "<!doctype html><meta charset='utf-8'><title>v2.0 artifact</title><h1>Sandbox OK</h1>\n"
    checkpoints_before = structured("checkpoint_inspect", action="list")["count"]
    structured("write_text", path=widget_path, text=widget_content)
    checkpoints_after = structured("checkpoint_inspect", action="list")
    assert checkpoints_after["count"] > checkpoints_before
    assert any(
        any(Path(change.get("path", "")).name == "widget.html" for change in snapshot.get("files", []))
        for snapshot in checkpoints_after["snapshots"]
    )

    artifacts = structured("artifact_inspect", action="list")["artifacts"]
    artifact = next(
        (item for item in artifacts if Path(item.get("abs_path", "")).name == "widget.html"), None,
    )
    assert artifact is not None and all("preview_url" not in item for item in artifacts)
    artifact = structured("artifact_inspect", action="preview", artifact_id=artifact["artifact_id"])
    preview = client.get(hud_url + artifact["preview_url"])
    assert preview.status_code == 200 and preview.content == widget_content.encode("utf-8")
    csp = preview.headers.get("Content-Security-Policy", "")
    assert "sandbox allow-scripts" in csp and "frame-ancestors" in csp
    assert "X-Frame-Options" not in preview.headers
    tampered_url, replacements = re.subn(r"([?&]cap=)[^&]+", r"\g<1>tampered", artifact["preview_url"])
    assert replacements == 1 and client.get(hud_url + tampered_url).status_code == 403

    plan_originals = {
        f"{subdir_rel}/plan-a.txt": "alpha\n",
        f"{subdir_rel}/plan-b.txt": "beta\n",
    }
    for path, text in plan_originals.items():
        structured("write_text", path=path, text=text)
    plan = structured(
        "plan_changes", title="v2.0 atomic plan",
        operations=[
            {"op": "edit", "path": path, "edits": [{"target": text.strip(), "replacement": text.strip() + " updated"}]}
            for path, text in plan_originals.items()
        ],
    )
    assert plan["file_count"] == 2 and plan["operations_count"] == 2
    assert all((subdir_path / Path(path).name).read_text(encoding="utf-8") == text for path, text in plan_originals.items())
    applied = structured("apply_change_plan", plan_id=plan["plan_id"], expected_sha256=plan["expected_sha256"])
    assert applied["applied"] and applied["file_count"] == 2 and applied["checkpoint_id"]
    try:
        assert (subdir_path / "plan-a.txt").read_text(encoding="utf-8") == "alpha updated\n"
        assert (subdir_path / "plan-b.txt").read_text(encoding="utf-8") == "beta updated\n"
        detail = client.post(
            hud_url + "/api/checkpoints/show", json={"checkpoint_id": applied["checkpoint_id"]}, headers=hud_headers,
        ).raise_for_status().json()
        assert detail["ok"] and detail["side_by_side"] and all(
            {"left", "right"}.issubset(row) for row in detail["side_by_side"]
        )
    finally:
        reverted = structured("checkpoint_revert", checkpoint_id=applied["checkpoint_id"])
    assert reverted["reverted"] and all(
        (subdir_path / Path(path).name).read_text(encoding="utf-8") == text for path, text in plan_originals.items()
    )

    deck_path = f"{subdir_rel}/deck.pptx"
    deck_spec = [{
        "title": "汇报", "subtitle": "v2.0", "bullets": ["要点A"],
        "table": [["K", "V"], ["1", "2"]], "notes": "备注",
    }]
    written_deck = structured("write_document", path=deck_path, slides=deck_spec)
    assert written_deck["slide_count"] == 1
    deck = structured("read_document", path=deck_path)
    assert deck["total_slides"] == 1 and deck["slides"][0]["title"] == "汇报"
    assert deck["slides"][0]["table_rows"] == [deck_spec[0]["table"]]
    assert deck["slides"][0]["notes"] == "备注"

    source_name = "v20_sample.py"
    source_rel = f"{subdir_rel}/{source_name}"
    source_content = (
        "def v20_add(left, right):\n"
        "    return left + right\n\n"
        "V20_RESULT = v20_add(1, 2)\n"
        "print(V20_RESULT)\n"
    )
    structured("write_text", path=source_rel, text=source_content)
    matches = structured("search_text", query="v20_add", file_glob="*.py")["matches"]
    assert any(Path(item["file"]).name == source_name for item in matches)
    definitions = structured("code_intel", action="definition", path=source_rel, symbol="v20_add")
    assert definitions["definitions"] and any(
        Path(item["path"]).name == source_name for item in definitions["definitions"]
    )
    references = structured("code_intel", action="references", path=source_rel, symbol="v20_add")
    assert len(references["references"]) >= 2
    diagnostics = structured("code_intel", action="diagnostics", path=source_rel)
    assert not [item for item in diagnostics["diagnostics"] if item["severity"] == "error"], diagnostics
    checks = structured(
        "run_checks", shell="powershell", timeout_sec=30,
        commands=[
            {
                "name": "python-syntax", "cwd": subdir_rel,
                "command": f'& "{sys.executable}" -c "import pathlib; compile(pathlib.Path(\'{source_name}\').read_text(encoding=\'utf-8\'), \'{source_name}\', \'exec\'); print(\'syntax-ok\')"',
            },
            {"name": "shell-output", "cwd": subdir_rel, "command": "Write-Output 'checks-ok'"},
        ],
    )
    assert checks["passed_count"] == checks["total"] == 2, checks

    try:
        power_browser.detect_browser()
    except ToolError:
        browser_available = False
    else:
        browser_available = True
    if browser_available:
        session_id = f"v20-{secrets.token_hex(6)}"
        try:
            denied = call("browser_inspect", action="open_snapshot", url=hud_url + "/", session_id=session_id)
            assert denied.get("isError") and "protected" in denied["content"][0]["text"].casefold()
            with development_site() as (origin, _):
                snapshot = structured("browser_inspect", action="open_snapshot", url=origin,
                                      session_id=session_id, headless=True)
            assert snapshot["title"] and snapshot["elements"]
        finally:
            closed = structured("browser_act", action="close", session_id=session_id)
        assert closed["closed"] and closed["status"] == "closed"
        browser_status = structured("browser_inspect", action="status")
        assert browser_status["count"] == 0 and not any(
            session.get("session_id") == session_id for session in browser_status["sessions"]
        )

    windows = structured("desktop_inspect", action="windows")
    assert isinstance(windows.get("windows"), list)
    disabled = client.post(
        hud_url + "/api/settings", json={"desktop_enabled": False}, headers=hud_headers,
    ).raise_for_status().json()
    assert disabled["ok"] and disabled["settings"]["desktop_enabled"] is False
    try:
        blocked = call("desktop_act", action="focus", window_title="Notepad")
        assert blocked.get("isError") is True, blocked
    finally:
        restored_desktop = client.post(
            hud_url + "/api/settings", json={"desktop_enabled": True}, headers=hud_headers,
        ).raise_for_status().json()
    assert restored_desktop["ok"] and restored_desktop["settings"]["desktop_enabled"] is True

    subagents = structured("subagent_status")
    assert isinstance(subagents.get("subagents"), list)

    def tool_names():
        response = rpc(client, "tools/list", {}, token=token, version=version).raise_for_status().json()
        return {tool["name"] for tool in response["result"]["tools"]}

    full_names = tool_names()
    if "science_connector" in full_names:
        science = structured("science_connector", app="origin", action="probe")
        assert science["available"] is True

    with client.stream("GET", hud_url + "/events", headers=hud_headers, timeout=10) as stream:
        lines = stream.raise_for_status().iter_lines()
        initial_line = next(lines)
        assert initial_line.startswith("data: ") and json.loads(initial_line[6:])["type"] == "state"

        def wait_for_settings(profile):
            for line in lines:
                if not line.startswith("data: "):
                    continue
                event = json.loads(line[6:])
                settings = event.get("settings") or {}
                payload_settings = (event.get("payload") or {}).get("settings") or {}
                if (
                    event.get("type") == "settings" and settings.get("tool_profile") == profile
                    and payload_settings.get("tool_profile") == profile
                ):
                    return event
            raise AssertionError(f"The SSE stream closed before publishing the {profile} settings event.")

        try:
            changed = client.post(
                hud_url + "/api/settings", json={"tool_profile": "coding"}, headers=hud_headers,
            ).raise_for_status().json()
            assert changed["ok"] and changed["settings"]["tool_profile"] == "coding"
            settings_event = wait_for_settings("coding")
            assert settings_event["settings"] == settings_event["payload"]["settings"]
            coding_names = tool_names()
            assert len(coding_names) == 43 and "desktop_act" not in coding_names
            assert coding_names < full_names
        finally:
            restored = client.post(
                hud_url + "/api/settings", json={"tool_profile": "all"}, headers=hud_headers,
            ).raise_for_status().json()
            assert restored["ok"] and restored["settings"]["tool_profile"] == "all"
    assert tool_names() == full_names
    print("v2.0 suite passed for HUD syntax, progress, checkpoints, artifacts/CSP, atomic plans, PPTX, code intel, checks, browser, desktop safety, subagents, science, and dynamic profiles/SSE.")


def main():
    verify_all_drives_policy()
    verify_conversation_engine()
    verify_power_tools_units()
    verify_v11_units()
    verify_v20_units()

    token = secrets.token_urlsafe(32)
    suffix = secrets.token_hex(6)
    name = f"mcp-local-check-{suffix}.py"
    subdir = f"mcp-batch-{suffix}"
    file_path = BASE / "pilot" / name
    subdir_path = BASE / "pilot" / subdir
    server = subprocess.Popen(
        [sys.executable, str(BASE / "server.py"), "--local-test", "--monitor-port", "17663"],
        env={**os.environ, "GEMINI_MCP_PILOT_TEST_TOKEN": token},
    )
    try:
        with httpx2.Client(trust_env=False, timeout=90) as client:
            init = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "local-check", "version": "2"}}
            for _ in range(50):
                if server.poll() is not None:
                    raise RuntimeError("The loopback test server exited before accepting requests.")
                try:
                    reply = rpc(client, "initialize", init)
                    break
                except httpx2.ConnectError:
                    time.sleep(0.2)
            else:
                raise RuntimeError("The loopback test server did not start.")

            assert reply.status_code == 401, reply.text
            assert rpc(client, "initialize", init, token="incorrect").status_code == 401
            initialized = rpc(client, "initialize", init, token=token).raise_for_status().json()["result"]
            version = initialized["protocolVersion"]
            for term in ("Antigravity", "write_document", "http_download", "crop_box"):
                assert term in initialized["instructions"]
            print(f"Authentication, MCP handshake ({version}), and server instructions passed.")

            tools = rpc(client, "tools/list", {}, token=token, version=version).raise_for_status().json()["result"]["tools"]
            expected_tools = CORE_TOOLS | POWER_TOOLS
            if power_science.has_science_software().get("available") is True:
                expected_tools.add("science_connector")
            assert len(tools) == len(expected_tools) and {tool["name"] for tool in tools} == expected_tools, [t["name"] for t in tools]
            for tool in tools:
                if tool["name"] in POWER_TOOLS:
                    assert tool["annotations"]["openWorldHint"] == (tool["name"] in OPEN_WORLD_TOOLS), tool
                if tool["name"] in {"write_document", "http_download"}:
                    assert tool["annotations"]["destructiveHint"] == (tool["name"] == "write_document"), tool

            def call(tool, **arguments):
                result = rpc(client, "tools/call", {"name": tool, "arguments": arguments}, token=token, version=version)
                return result.raise_for_status().json()["result"]

            content = "def demo():\n    return 'MCP pilot'\n\nprint(demo())\n"
            sha256 = hashlib.sha256(content.encode()).hexdigest()
            assert call("write_text", path=name, text=content)["structuredContent"]["sha256"] == sha256
            assert file_path.read_bytes() == content.encode()
            listed = call("list_directory")["structuredContent"]
            assert any(entry["name"] == name for entry in listed["entries"])
            assert call("file_info", path=name)["structuredContent"]["size"] == len(content.encode())
            assert name in call("search_names", pattern=name)["structuredContent"]["matches"]
            chunk = call("read_file_chunk", path=name, offset=4, length=4)["structuredContent"]
            assert base64.b64decode(chunk["base64"]) == content.encode()[4:8] and chunk["next_offset"] == 8
            read_full = call("read_text", path=name)["structuredContent"]
            assert read_full["text"] == content and read_full["sha256"] == sha256 and read_full["total_lines"] == 4
            read_slice = call("read_text", path=name, start_line=1, end_line=2, with_line_numbers=True)["structuredContent"]
            assert read_slice["text"] == "1: def demo():\n2:     return 'MCP pilot'"
            assert call("write_text", path=name, text="blocked", overwrite=False)["isError"]
            assert call("write_text", path=name, text="bad-sha", expected_sha256="0" * 64)["isError"]

            tree = call("directory_tree", max_depth=2)["structuredContent"]
            assert name in tree["tree"]
            grep = call("search_text", query="MCP pilot", file_glob="*.py")["structuredContent"]
            assert any(m["file"] == name and m["line"] == 2 for m in grep["matches"])
            outline = call("file_outline", path=name)["structuredContent"]
            assert any(sym["name"] == "demo" and sym["line"] == 1 for sym in outline["symbols"])
            batch = call("read_files_batch", requests=[{"path": name, "start_line": 1, "end_line": 2}])["structuredContent"]
            assert len(batch["results"]) == 1 and "1: def demo():" in batch["results"][0]["text"]

            edited = call(
                "edit_text",
                path=name,
                edits=[{"target": "return 'MCP pilot'", "replacement": "return 'MCP v2'"}],
            )["structuredContent"]
            assert edited["hunks_applied"] == 1 and "MCP v2" in edited["diff"]
            assert "MCP v2" in file_path.read_text(encoding="utf-8")

            failed_batch = call(
                "apply_edits",
                files=[
                    {"path": f"{subdir}/a.txt", "create_text": "alpha\n"},
                    {"path": name, "edits": [{"target": "DOES_NOT_EXIST", "replacement": "nope"}]},
                ],
            )
            assert failed_batch["isError"]
            assert not (subdir_path / "a.txt").exists()

            ok_batch = call(
                "apply_edits",
                files=[
                    {"path": f"{subdir}/nested/a.txt", "create_text": "alpha\n"},
                    {"path": name, "edits": [{"target": "MCP v2", "replacement": "MCP v2 OK"}]},
                ],
            )["structuredContent"]
            assert ok_batch["files_count"] == 2 and (subdir_path / "nested" / "a.txt").read_text(encoding="utf-8") == "alpha\n"
            assert "MCP v2 OK" in file_path.read_text(encoding="utf-8")
            assert not call("create_directory", path=f"{subdir}/binary").get("isError")
            binary_path = f"{subdir}/binary/data.bin"
            written = call("write_file_chunk", path=binary_path, base64_data="AP8=")["structuredContent"]
            assert written["next_offset"] == 2
            assert call("write_file_chunk", path=binary_path, offset=2, base64_data="gA==")["structuredContent"]["next_offset"] == 3
            copied = f"{subdir}/binary/copied.bin"
            moved = f"{subdir}/binary/moved.bin"
            assert not call("copy_path", source=binary_path, destination=copied).get("isError")
            assert not call("move_path", source=copied, destination=moved).get("isError")
            assert (subdir_path / "binary" / "moved.bin").read_bytes() == b"\0\xff\x80"
            assert not (subdir_path / "binary" / "copied.bin").exists()

            assert call("read_text", path="../server.py")["isError"]
            assert call("write_text", path=f"{name}:alternate", text="unexpected")["isError"]
            assert call("run_local_task", task="cmd.exe")["isError"]
            assert call("run_command", command="Write-Output hi", cwd="..")["isError"]

            assert call("run_local_task", task="python_version")["structuredContent"]["stdout"] == f"Python {sys.version.split()[0]}"
            assert call("run_local_task", task="python_syntax", path=name)["structuredContent"] == {
                "stdout": "Syntax OK",
                "stderr": "",
                "exit_code": 0,
            }
            new_sha = hashlib.sha256(file_path.read_bytes()).hexdigest()
            assert call("run_local_task", task="file_sha256", path=name)["structuredContent"]["stdout"] == new_sha

            cmd_res = call("run_command", command="Write-Output '中文输出-OK'", cwd=subdir)["structuredContent"]
            assert cmd_res["exit_code"] == 0 and cmd_res["stdout"] == "中文输出-OK" and not cmd_res["timed_out"]
            timeout_res = call("run_command", command="Write-Output 'before timeout'; Start-Sleep -Seconds 5",
                               timeout_sec=2)["structuredContent"]
            assert timeout_res["timed_out"] is True and timeout_res["exit_code"] == -1 and timeout_res["stdout"] == "before timeout"
            _verify_streamed_command(call, subdir)

            assert not call("write_text", path=name, text="value = 2\n", expected_sha256=new_sha).get("isError")
            assert file_path.read_text(encoding="utf-8") == "value = 2\n"

            verify_power_tools_integration(call, subdir_path / "power-tools")

            # Verify Live HUD HTTP endpoints & conversation REST APIs
            hud_url = "http://127.0.0.1:17663"
            hud_html = client.get(hud_url + "/").raise_for_status().text
            for label in ("Gemini MCP 实时工作台", "openPipWindow", "后台长任务", "最近异常", "复制路径", "X-HUD-Token"):
                assert label in hud_html
            hud_token = re.search(r'<meta name="hud-token" content="([A-Za-z0-9_-]+)">', hud_html)[1]
            hud_headers = {"X-HUD-Token": hud_token}
            _verify_job_hud(client, call, subdir, hud_url, hud_headers)
            hud_state = client.get(hud_url + "/api/state", headers=hud_headers).raise_for_status().json()
            assert len(hud_state["items"]) >= 10
            assert any(c["id"] == SYSTEM_VERIFY_CONV_ID for c in hud_state["conversations"])
            image_calls = [item for item in hud_state["items"] if item["tool"] == "view_image" and item["status"] == "done"]
            assert len(image_calls) == 5 and any(item["result_summary"].startswith("图像 3 × 2") for item in image_calls)
            assert any("word/media/chart.png" in item["preview"] for item in image_calls)
            assert any(item["result_summary"].startswith("裁剪图像 1 × 1") and item["target_path"].endswith("crop.png") for item in image_calls)

            def read_event_state():
                with client.stream("GET", hud_url + "/events", headers=hud_headers, timeout=5) as stream:
                    first_line = next(stream.raise_for_status().iter_lines())
                    assert first_line.startswith("data: "), first_line
                    event = json.loads(first_line[6:])
                    assert event["type"] == "state"
                    return event["state"]

            assert read_event_state() == hud_state
            created = client.post(hud_url + "/api/conversations/new", json={"title": "测试新对话", "lock": True},
                                  headers=hud_headers).raise_for_status().json()
            assert created["ok"] and created["conversation"]["title"] == "测试新对话"
            cid = created["conversation"]["id"]
            reconnected = read_event_state()
            assert reconnected["routing"]["target_conv_id"] == cid
            assert any(c["id"] == cid for c in reconnected["conversations"])
            assert client.post(hud_url + "/api/conversations/rename", json={"conv_id": cid, "title": "改名后对话"},
                               headers=hud_headers).raise_for_status().json()["ok"]
            assert client.post(hud_url + "/api/conversations/delete", json={"conv_id": cid},
                               headers=hud_headers).raise_for_status().json()["ok"]

            verify_v20_suite(call, client, hud_url, hud_headers, token, version, subdir, subdir_path)

            print(f"All {len(expected_tools)} tools, multi-conversation HUD APIs, UTF-8 PowerShell terminal, v2.0 regression suite, and security checks passed.")
    finally:
        server.terminate()
        server.wait(timeout=10)
        file_path.unlink(missing_ok=True)
        _remove_fixture_tree(subdir_path)


if __name__ == "__main__":
    main()
