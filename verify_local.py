import asyncio
import base64
import hashlib
import json
import os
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
import time
import zipfile
import zlib
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
import win32api
import win32con
import win32event
from fastmcp import Client
from fastmcp.exceptions import ToolError

import power_documents
import power_http
import power_windows
from activity_monitor import SYSTEM_VERIFY_CONV_ID, ActivityHub, ActivityMonitorMiddleware
from drive_files import REPARSE, ScopedFiles, list_mounted_drives
from power_files import archive_member_parts, find_git
from power_jobs import BackgroundJobManager
from power_tools import _AgentMemory
from server import BASE, ScopeConfig, create_server


URL = "http://127.0.0.1:17659/mcp"
HEADERS = {"Accept": "application/json, text/event-stream"}
POWER_TOOLS = {
    "read_document", "view_image", "capture_screen", "read_clipboard", "write_clipboard", "compare_files",
    "git_status_diff", "inspect_archive", "manage_archive", "query_sqlite", "background_job_control",
    "background_job_status", "system_diagnostics", "inspect_processes_ports", "http_fetch", "memory_read", "memory_write",
}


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
    assert ActivityHub(storage_path=store_file).full_state() == state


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


def _png_fixture() -> bytes:
    def chunk(name, value):
        return struct.pack(">I", len(value)) + name + value + struct.pack(">I", zlib.crc32(name + value))

    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 3, 2, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\0" + b"\x40\x80\xc0" * 3) * 2)) + chunk(b"IEND", b"")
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


def _verify_http_validation():
    real_client = httpx2.Client

    def resolve(host, port, **_kwargs):
        ip = {"first.example": "93.184.216.34", "second.example": "1.1.1.1"}.get(host, "127.0.0.1")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    sent = []
    redirects = {"93.184.216.34": "https://second.example/page"}

    def respond(request):
        sent.append(request)
        if (location := redirects.get(request.url.host)):
            return httpx2.Response(302, headers={"Location": location})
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


def verify_power_tools_integration(call, root: Path):
    root.mkdir()
    png = _png_fixture()
    (root / "chart.png").write_bytes(png)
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
    assert workbook["sheets"] == ["Data", "Other"] and workbook["total_rows"] == 3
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

    git = find_git()
    assert git, "Git for Windows is required by the Git integration test."
    checkout = root / "checkout"
    checkout.mkdir()

    def git_run(*args):
        subprocess.run([git, "-C", str(checkout), *args], check=True, capture_output=True, timeout=10,
                       env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})

    git_run("init", "-q")
    tracked = checkout / "tracked.txt"
    tracked.write_text("original\n", encoding="utf-8")
    git_run("add", "tracked.txt")
    git_run("-c", "user.name=Fixture Author", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture commit")
    tracked.write_text("updated\n", encoding="utf-8")
    changes = structured("git_status_diff", repo_path=path("checkout"), target_path="tracked.txt")
    assert " M tracked.txt" in changes["status"] and "Fixture commit" in changes["log"] and "+updated" in changes["diff"], changes
    git_run("add", "tracked.txt")
    assert "+updated" in structured("git_status_diff", repo_path=path("checkout"), staged=True)["diff"]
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


def main():
    verify_all_drives_policy()
    verify_conversation_engine()
    verify_power_tools_units()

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
        with httpx2.Client(trust_env=False, timeout=20) as client:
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
            assert initialized.get("instructions") and "Antigravity" in initialized["instructions"]
            print(f"Authentication, MCP handshake ({version}), and server instructions passed.")

            tools = rpc(client, "tools/list", {}, token=token, version=version).raise_for_status().json()["result"]["tools"]
            expected_tools = {
                "list_directory",
                "directory_tree",
                "search_names",
                "search_text",
                "file_info",
                "file_outline",
                "read_text",
                "read_files_batch",
                "read_file_chunk",
                "create_directory",
                "copy_path",
                "edit_text",
                "apply_edits",
                "write_text",
                "write_file_chunk",
                "move_path",
                "recycle_path",
                "run_local_task",
                "run_command",
            }
            expected_tools |= POWER_TOOLS
            assert len(tools) == 36 and {tool["name"] for tool in tools} == expected_tools, [t["name"] for t in tools]
            for tool in tools:
                if tool["name"] in POWER_TOOLS:
                    assert tool["annotations"]["openWorldHint"] == (tool["name"] == "http_fetch"), tool

            def call(tool, **arguments):
                result = rpc(client, "tools/call", {"name": tool, "arguments": arguments}, token=token, version=version)
                return result.raise_for_status().json()["result"]

            content = "def demo():\n    return 'MCP pilot'\n\nprint(demo())\n"
            sha256 = hashlib.sha256(content.encode()).hexdigest()
            assert call("write_text", path=name, text=content)["structuredContent"]["sha256"] == sha256
            assert file_path.read_bytes() == content.encode()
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
            timeout_res = call("run_command", command="Start-Sleep -Seconds 5", timeout_sec=1)["structuredContent"]
            assert timeout_res["timed_out"] is True and timeout_res["exit_code"] == -1

            assert not call("write_text", path=name, text="value = 2\n", expected_sha256=new_sha).get("isError")
            assert file_path.read_text(encoding="utf-8") == "value = 2\n"

            verify_power_tools_integration(call, subdir_path / "power-tools")

            # Verify Live HUD HTTP endpoints & conversation REST APIs
            hud_html = client.get("http://127.0.0.1:17663/").raise_for_status().text
            assert "Gemini MCP 实时工作台" in hud_html and "openPipWindow" in hud_html
            hud_state = client.get("http://127.0.0.1:17663/api/state").raise_for_status().json()
            assert len(hud_state["items"]) >= 10
            assert any(c["id"] == SYSTEM_VERIFY_CONV_ID for c in hud_state["conversations"])
            image_calls = [item for item in hud_state["items"] if item["tool"] == "view_image" and item["status"] == "done"]
            assert len(image_calls) == 3 and any(item["result_summary"].startswith("图像 3 × 2") for item in image_calls)
            assert any("word/media/chart.png" in item["preview"] for item in image_calls)

            def read_event_state():
                with client.stream("GET", "http://127.0.0.1:17663/events", timeout=5) as stream:
                    first_line = next(stream.raise_for_status().iter_lines())
                    assert first_line.startswith("data: "), first_line
                    event = json.loads(first_line[6:])
                    assert event["type"] == "state"
                    return event["state"]

            assert read_event_state() == hud_state
            created = client.post("http://127.0.0.1:17663/api/conversations/new", json={"title": "测试新对话", "lock": True}).raise_for_status().json()
            assert created["ok"] and created["conversation"]["title"] == "测试新对话"
            cid = created["conversation"]["id"]
            reconnected = read_event_state()
            assert reconnected["routing"]["target_conv_id"] == cid
            assert any(c["id"] == cid for c in reconnected["conversations"])
            assert client.post("http://127.0.0.1:17663/api/conversations/rename", json={"conv_id": cid, "title": "改名后对话"}).raise_for_status().json()["ok"]
            assert client.post("http://127.0.0.1:17663/api/conversations/delete", json={"conv_id": cid}).raise_for_status().json()["ok"]

            print(f"All {len(expected_tools)} tools, multi-conversation HUD APIs, UTF-8 PowerShell terminal, and security checks passed.")
    finally:
        server.terminate()
        server.wait(timeout=10)
        file_path.unlink(missing_ok=True)
        _remove_fixture_tree(subdir_path)


if __name__ == "__main__":
    main()
