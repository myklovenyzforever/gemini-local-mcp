"""Offline Wave 1 regression checks. All fixtures are temporary and repository-local."""

import asyncio
import base64
import hashlib
import json
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import httpx2
from fastmcp import Client
from fastmcp.exceptions import ToolError

import activity_monitor
import drive_files
import power_browser
import power_checkpoints
import power_desktop
import power_windows
import server
from browser_policy import BrowserPolicy
from drive_files import MUTATION_BYTES_LIMIT, ScopedFiles
from protected_windows import NATIVE_WINDOWS, window_policy_payload
from settings import check_protected_command


@contextmanager
def development_site(protected_url=""):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", protected_url)
                self.end_headers()
                return
            pages = {
                "/js": f"<script>location.replace({json.dumps(protected_url)})</script>",
                "/frame": f'<iframe src="{protected_url}"></iframe>',
                "/link": f'<a href="{protected_url}">Follow</a>',
            }
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(("<title>Local fixture</title>" + pages.get(self.path, "<button>OK</button>")).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as site:
        thread = threading.Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{site.server_port}", hits
        finally:
            site.shutdown()
            thread.join()


class WaveOne(unittest.TestCase):
    def setUp(self):
        repo = Path(__file__).resolve().parent
        tmp = tempfile.TemporaryDirectory(dir="\\\\?\\" + str(repo))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name.removeprefix("\\\\?\\"))
        self.assertEqual(self.root.parent, repo)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.files = ScopedFiles(self.workspace)

    def test_scope(self):
        missing = self.workspace / "offline"
        outside = self.root / "outside"
        outside.mkdir()
        with patch.object(server, "BASE", self.root / "install"):
            server.BASE.mkdir()
            for path in (outside, outside / "offline"):
                config = {"roots": [str(self.workspace)], "default_root": str(path)}
                (server.BASE / "file-scope.json").write_text(json.dumps(config), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "default_root"):
                    server.configured_scope()
            scope = server.ScopeConfig.from_dict({"roots": [str(self.workspace)], "default_root": str(missing)})
            offline = ScopedFiles(scope.default_root, roots=list(scope.roots))
            self.assertEqual(offline.effective_scope()["roots"], [str(self.workspace)])
            with self.assertRaisesRegex(ToolError, "unavailable"):
                offline.resolve("relative")
            self.assertEqual(offline.resolve(str(self.workspace), allow_root=True), self.workspace)
            for invalid in ("relative", r"\\host\share", "Q:relative", "Q:/../outside"):
                with self.assertRaises(ValueError):
                    server.ScopeConfig.from_dict({"mode": "all_drives", "default_root": invalid})
        for relative in (".ssh/key", ".aws/config", ".kube/config", ".gnupg/key", "Google/Chrome/User Data/data",
                         "Microsoft/Edge/User Data/data", "AppData/Local/GeminiLocalMcp/.private/fixture"):
            for name in (relative, str(self.workspace / relative)):
                with self.assertRaisesRegex(ToolError, "protected"):
                    self.files.write_text(name, "fixture")
        info = self.files.effective_scope()
        self.assertTrue(info["protected_paths"] and info["protected_patterns"])
        for part in drive_files._DRIVE_PROTECTIONS:
            self.assertTrue(self.files._is_excluded(Path(self.workspace.anchor) / part / "fixture"))
        all_files = ScopedFiles(Path(self.workspace.anchor), all_drives=True)
        self.assertEqual(all_files.resolve(self.workspace.drive, allow_root=True), Path(self.workspace.anchor))

    def test_handles_and_bounds(self):
        name = ("长目录" * 18 + "/") * 5 + "文本.txt"
        self.files.write_text(name, "你好")
        self.assertEqual(self.files.read_text(name)["text"], "你好")
        self.assertEqual(base64.b64decode(self.files.read_file_chunk(name)["base64"]).decode(), "你好")
        path = self.workspace / "short.txt"
        path.write_bytes(b"ok")
        other = self.root / "outside.txt"
        other.write_bytes(b"out")
        original_open = Path.open
        with patch.object(Path, "open", lambda path, *a, **kw: original_open(other, *a, **kw)):
            for read in (self.files.read_text, self.files.read_file_chunk):
                with self.assertRaisesRegex(ToolError, "outside"):
                    read(path.name)
        os.link(path, self.workspace / "hardlink")
        with patch.object(self.files, "file_path", return_value=path), self.assertRaisesRegex(ToolError, "single-link"):
            self.files.read_file_chunk(path.name)
        (self.workspace / "hardlink").unlink()
        real_stat = os.fstat
        def grow(fd):
            info = real_stat(fd)
            with path.open("ab") as output:
                output.write(b"xx")
            return info
        with patch("drive_files.os.fstat", side_effect=grow), self.assertRaisesRegex(ToolError, "limit"):
            self.files.read_bounded(path, 4, "read limit")
        with self.files.write_parent(path) as recheck:
            with self.assertRaises(OSError):
                self.workspace.rename(self.root / "moved")
            recheck()

    def test_checkpoint_commit_and_failure(self):
        manager = power_checkpoints.CheckpointManager(self.root / "store", self.files)
        self.files.set_mutation_hook(manager.record_mutation)
        path = self.workspace / "a.txt"
        path.write_bytes(b"before")
        first = self.files.write_text("a.txt", "after")["checkpoint"]
        self.assertEqual(first["recoverable"], "full")
        old_index = manager.index_path.read_bytes()
        old_blob = manager._blob_path(hashlib.sha256(b"before").hexdigest())
        with patch.object(power_checkpoints, "MAX_SNAPSHOTS", 1):
            def fail_index(snapshots):
                self.assertTrue(old_blob.exists())
                entry = snapshots[0]["files"][0]
                self.assertEqual(manager._blob_path(entry["after_blob"]).read_bytes(), b"saved")
                raise OSError("fixture index failure")
            with patch.object(manager, "_write_index_unlocked", side_effect=fail_index):
                saved = self.files.write_text("b.txt", "saved")
            self.assertEqual((self.workspace / "b.txt").read_text(), "saved")
            self.assertIsNone(saved["checkpoint"]["checkpoint_id"])
            self.assertIn("index failure", saved["checkpoint"]["error"])
            self.assertEqual(manager.index_path.read_bytes(), old_index)
            self.assertEqual(old_blob.read_bytes(), b"before")
            self.assertTrue(manager.revert(first["checkpoint_id"])["reverted"])
            self.assertEqual(path.read_bytes(), b"before")
            self.files.write_text("c.txt", "final")
            self.assertFalse(old_blob.exists())
            self.assertEqual(set(manager._blob_inventory_unlocked()), manager._referenced_blobs(manager._read_index_unlocked()))

    def test_oversize_and_staged_before(self):
        manager = power_checkpoints.CheckpointManager(self.root / "store", self.files)
        self.files.set_mutation_hook(manager.record_mutation)
        path = self.workspace / "old.bin"
        with path.open("wb") as stream:
            stream.truncate(MUTATION_BYTES_LIMIT + 1)
        cp = self.files.write_file_chunk(path.name, "eA==")["checkpoint"]
        self.assertEqual(cp["recoverable"], "none")
        self.assertIn("16 MiB", cp["reason"])
        self.assertEqual(manager.inspect("show", cp["checkpoint_id"])["files"][0]["recoverable"], "none")
        with self.assertRaisesRegex(ToolError, "unavailable"):
            manager.revert(cp["checkpoint_id"], force=True)
        summary = {}
        with self.files.staged_file(path.name, overwrite=True, checkpoint=summary) as (_, output):
            path.write_bytes(b"intervening save")
            output.write(b"staged save")
        manager.revert(summary["checkpoint_id"])
        self.assertEqual(path.read_bytes(), b"intervening save")
        self.files.set_mutation_hook(Mock(side_effect=RuntimeError("fixture hook failed")))
        result = self.files.edit_text(path.name, [{"target": "save", "replacement": "edit"}])
        self.assertTrue(result["applied"])
        self.assertEqual(result["checkpoint"]["error"], "fixture hook failed")

    def test_revert_http(self):
        async def exercise():
            hub = activity_monitor.ActivityHub()
            revert = Mock(return_value={"dry_run": True})
            hub.runtime = SimpleNamespace(checkpoints=SimpleNamespace(revert=revert))
            async with activity_monitor.run_monitor_server(hub, 0) as listener, httpx2.AsyncClient(trust_env=False) as client:
                url = f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}/api/checkpoints/revert"
                async def post(**body):
                    return await client.post(url, json={"checkpoint_id": "test", **body}, headers={"X-HUD-Token": hub.hud_token})
                for paths in ("one", 1, {}, [], [1], [""], ["  "]):
                    self.assertEqual((await post(paths=paths)).status_code, 400)
                for name in ("dry_run", "force"):
                    for value in ("false", 0, None):
                        self.assertEqual((await post(**{name: value})).status_code, 400)
                revert.assert_not_called()
                for paths in (None, ["one"]):
                    self.assertEqual((await post(paths=paths, dry_run=True)).status_code, 200)
                    revert.assert_called_with("test", paths, True, False)
        asyncio.run(exercise())

    def test_command_entry_points(self):
        blocked = ("Gemini.exe --remote-debugging-port=0", "Stop-Process -Name Gemini", "inject Gemini.exe",
                   "fetch cookies from gemini.google.com", r"type GeminiLocalMcp\.private\fixture")
        for command in blocked:
            with self.assertRaises(ToolError):
                check_protected_command(command)
        for command in ("python --version", "pytest -q", "git diff", "node -v", "rg Gemini.exe", "ruff check", "tsc", "dir"):
            check_protected_command(command)
        async def exercise():
            app = server.create_server(None, self.workspace, storage_dir=self.root / "store")
            async with Client(app) as client:
                for tool, args in (
                    ("run_command", {"command": blocked[0]}),
                    ("background_job_control", {"action": "start", "command": blocked[1]}),
                    ("run_checks", {"commands": [{"name": "guard", "command": blocked[2]}]}),
                    ("subagent_dispatch", {"prompt": blocked[3], "cwd": str(self.workspace)}),
                ):
                    response = await client.call_tool(tool, args, raise_on_error=False)
                    self.assertTrue(response.is_error)
                    self.assertIn("blocked", response.content[0].text)
                saved = await client.call_tool("write_text", {"path": "saved.txt", "text": "yes"})
                self.assertEqual(saved.structured_content["checkpoint"]["recoverable"], "full")
                checks = await client.call_tool("run_checks", {"commands": [{"name": "normal", "command": "dir"}]})
                self.assertTrue(checks.structured_content["passed"])
        asyncio.run(exercise())

    def test_desktop_bindings(self):
        desktop = power_desktop.DesktopAutomator(self.root)
        self.assertFalse(desktop.is_enabled())
        with self.assertRaises(ToolError):
            desktop.inspect("snapshot", hwnd=10)
        desktop.set_enabled(True)
        calls = []
        def helper(script, payload):
            calls.append(payload)
            if script == power_desktop._SNAPSHOT_SCRIPT:
                return {"hwnd": 10, "process_id": 2, "nodes": [{"ref": "u1", "hwnd": 10, "runtime_id": [1, 2]}]}
            return {"ok": True}
        with patch.object(power_desktop, "_run_powershell", side_effect=helper):
            def snapshot():
                return desktop.inspect("snapshot", "fixture", 10, 3, session_id="one")["nodes"][0]["ref"]
            ref = snapshot()
            self.assertEqual([calls[-1][k] for k in ("hwnd", "window_title", "max_nodes")], [10, "fixture", 3])
            self.assertTrue(desktop.act("focus", hwnd=10)["ok"])
            self.assertTrue(desktop.act("invoke", ref=ref, session_id="one")["ok"])
            for kwargs in ({"session_id": "other"}, {"hwnd": 20, "session_id": "one"}):
                with self.assertRaises(ToolError):
                    desktop.act("click", ref=ref, **kwargs)
            newer = snapshot()
            with self.assertRaises(ToolError):
                desktop.act("click", ref=ref, session_id="one")
            with patch("power_desktop.time.monotonic", return_value=float("inf")), self.assertRaises(ToolError):
                desktop.act("click", ref=newer, session_id="one")
            with self.assertRaises(ToolError):
                desktop.act("send_keys", hwnd=10, control_name="fixture", keys="x")

    def test_native_classification_and_mask(self):
        policy = window_policy_payload()
        cases = [("Gemini.exe", "Window", "x"), ("chrome.exe", "Chrome_WidgetWin_1", "Gemini"),
                 (r"Q:\Apps\Google\other.exe", "Window", "Gemini"), ("app.exe", "Credential Dialog", "x"),
                 ("KeePassXC.exe", "Window", "x"), ("app.exe", "Window", "Gemini MCP 实时工作台"),
                 ("", "Window", "x"), ("editor.exe", "Chrome_WidgetWin_1", "Gemini sources")]
        script = NATIVE_WINDOWS + """
@{ flags=@(foreach ($c in $request.cases) {
    [McpWindows]::Blocked(42, $c[0], $c[1], $c[2], 0, [string[]]@())
}) }
"""
        flags = power_windows._powershell(script, {**policy, "cases": cases})["flags"]
        self.assertEqual(flags, [True] * 7 + [False])
        # Substitute a synthetic screen and two native rectangles. The selection,
        # masking, virtual-screen offset, label clipping and PNG encoder are real.
        capture = power_windows._CAPTURE.replace("$virtual = [Windows.Forms.SystemInformation]::VirtualScreen", """
$virtual = [Drawing.Rectangle]::new(-100,0,200,100)
function Get-NativeWindows {
    [pscustomobject]@{ Hwnd=7; Pid=42; Title='secret'; Protected=$true; HasBounds=$true
                      Bounds=[pscustomobject]@{Left=-80;Top=10;Right=-20;Bottom=90} }
}
""").replace("$graphics.CopyFromScreen($bounds.Location, [Drawing.Point]::Empty, $bounds.Size)",
             "$graphics.Clear([Drawing.Color]::Magenta)")
        args = {**policy, "monitor": 0, "maximum": 200, "window_title": ""}
        picture = power_windows._powershell(capture, args)
        self.assertEqual(picture["masked_windows"], 1)
        colors = power_windows._powershell(power_windows._DRAWING + """
$s = [IO.MemoryStream]::new([Convert]::FromBase64String($request.data))
$b = [Drawing.Bitmap]::new($s)
try { @{ inside=$b.GetPixel(40,70).Name; outside=$b.GetPixel(90,70).Name } } finally { $b.Dispose(); $s.Dispose() }
""", {"data": picture["data"]})
        self.assertEqual(colors, {"inside": "ff000000", "outside": "ffff00ff"})
        with self.assertRaisesRegex(ToolError, "protected"):
            power_windows._powershell(capture, {**args, "window_title": "secret"})

    def test_browser(self):
        policy = BrowserPolicy({"monitor_port": 24567, "browser_allowed_origins": ["http://localhost:24567", "https://localhost:34567"]})
        self.assertEqual(policy.validate("https://localhost:34567/x"), "https://localhost:34567/x")
        for host in ("gemini.google.com", "a.gemini.google.com", "accounts.google.com", "myaccount.google.com",
                     "aistudio.google.com", "claude.ai"):
            with self.assertRaisesRegex(ToolError, "protected"):
                policy.validate(f"https://{host}/")
        for port in (17658, 17660, 17661, 17662, 24567):
            with self.assertRaisesRegex(ToolError, "protected"):
                policy.validate(f"http://localhost:{port}/")
        browser = power_browser.BrowserManager(self.root)
        self.addCleanup(browser.shutdown)
        with development_site() as (control, hits), development_site(control) as (dev, _), \
                patch("browser_policy._validate_public_url", side_effect=ToolError("offline fixture")):
            browser.policy.runtime_ports.add(urlsplit(control).port)
            initial = browser.inspect("open_snapshot", dev, wait_ms=0)
            self.assertEqual(initial["title"], "Local fixture")
            self.assertTrue(browser.act("click", ref=initial["elements"][0]["ref"])["ok"])
            for route in ("/redirect", "/js", "/frame"):
                with self.subTest(route=route), self.assertRaises(ToolError):
                    browser.inspect("open_snapshot", dev + route, wait_ms=300)
                for operation in (lambda: browser.inspect("snapshot"), lambda: browser.inspect("screenshot"),
                                  lambda: browser.act("press", key="Tab")):
                    with self.assertRaises(ToolError):
                        operation()
            page = browser.inspect("open_snapshot", dev + "/link", wait_ms=0)
            with self.assertRaises(ToolError):
                browser.act("click", ref=page["elements"][0]["ref"])
            self.assertEqual(hits, [])


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as temp:
        with patch.dict(os.environ, {"TEMP": temp, "TMP": temp, "TMPDIR": temp, "PYTHONDONTWRITEBYTECODE": "1"}), \
                patch.object(tempfile, "tempdir", temp):
            unittest.main(verbosity=2)
