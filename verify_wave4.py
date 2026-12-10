"""Wave 4 regressions using checkout-local fixtures, native Win32 and isolated services."""

import _winapi
import asyncio
import hashlib
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx2
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.server.auth.provider import RefreshToken
from mcp.shared.auth import OAuthClientInformationFull
from starlette.applications import Starlette

import server
import service_logs
import tray_host as tray
import verify_oauth
from drive_files import ScopedFiles
from power_tools import _AgentMemory
from verify_oauth import verify_refresh_and_revocation


ROOT = Path(__file__).resolve().parent
ORIGIN = "https://fixture.example"


class WaveFour(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT)))
        self.env = {**os.environ, **dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(self.root)),
                    "PYTHONDONTWRITEBYTECODE": "1", "WAVE4_PYTHON": sys.executable}

    def installation(self):
        for name in ("manage.ps1", "service_logs.py", "config.example.json", "file-scope.example.json",
                     "file-scope.all-drives.example.json"):
            shutil.copy2(ROOT / name, self.root)
        shutil.copytree(ROOT / "scripts", self.root / "scripts")

    def powershell(self, script, *, cwd=None, success=True):
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
             "$ErrorActionPreference='Stop'\n[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)\n" + script],
            cwd=cwd or self.root, env=self.env, capture_output=True, encoding="utf-8", errors="replace", timeout=40,
        )
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result.stdout

    def test_native_menu_icons_and_explorer_recovery(self):
        self.assertEqual(tray.run_selftest(self.root), 0)

    def test_agent_memory_in_protected_installation(self):
        root = self.root / "AppData" / "Local"
        private = root / "GeminiLocalMcp" / ".private"
        private.parent.mkdir(parents=True)
        path = private / "agent-memory.json"
        memory = _AgentMemory(private)
        self.assertIsNone(memory.read(None, None, "note")["entry"])
        memory.write("upsert", "note", "first", ["fixture"])

        async def round_trip():
            async with Client(server.create_server(None, self.root, storage_dir=private)) as client:
                loaded = await client.call_tool("memory_read", {"key": "note"})
                self.assertEqual(loaded.structured_content["entry"]["content"], "first")
                saved = await client.call_tool("memory_write", {"action": "upsert", "key": "note", "content": "第二版"})
            async with Client(server.create_server(None, self.root, storage_dir=private)) as restarted:
                loaded = await restarted.call_tool("memory_read", {"key": "note"})
                self.assertEqual(loaded.structured_content["entry"], saved.structured_content["entry"])
            return saved.structured_content["entry"]

        updated = asyncio.run(round_trip())
        self.assertEqual(updated["content"], "第二版")
        self.assertEqual(json.loads(path.read_bytes())["note"], updated)
        self.assertEqual(_AgentMemory(private).read(None, None, "note")["entry"], updated)
        files = ScopedFiles(self.root)
        with self.assertRaisesRegex(ToolError, "protected"):
            files.read_text(str(path))
        with self.assertRaisesRegex(ToolError, "protected"):
            files.write_text(str(private / "other.json"), "{}")

        before = set(private.iterdir())
        with patch("power_tools.os.replace", side_effect=OSError("fixture")), self.assertRaises(ToolError):
            memory.write("delete", "note", "", None)
        self.assertEqual(set(private.iterdir()), before)
        self.assertEqual(memory.read(None, None, "note")["entry"], updated)
        linked = self.root / "linked.json"
        os.link(path, linked)
        with self.assertRaises(ToolError):
            memory.read(None, None, "note")
        with self.assertRaises(ToolError):
            memory.write("upsert", "note", "rejected", None)
        linked.unlink()
        junction = self.root / "linked-store"
        _winapi.CreateJunction(str(private), str(junction))
        try:
            with self.assertRaisesRegex(ToolError, "directory"):
                _AgentMemory(junction).read(None, None, "note")
        finally:
            junction.rmdir()
        with path.open("r+b") as stream:
            stream.truncate(32 * 1024 * 1024 + 1)
        with self.assertRaisesRegex(ToolError, "32 MiB"):
            memory.read(None, None, "note")

    def test_snapshot_and_live_history(self):
        app = tray.TrayApp(self.root)
        active = range(120)
        finished = range(120, 380)
        calls = [{"id": i, "status": "running" if i in active else "done"} for i in range(380)]
        jobs = [{"job_id": i, "status": "stopping" if i in active else "completed"} for i in reversed(range(380))]
        app._apply_state({"items": calls, "jobs": jobs})
        for records in (app.items, app.jobs):
            self.assertEqual(set(records.active), set(active))
            self.assertEqual(list(records.finished), list(finished)[-tray.TERMINAL_LIMIT:])
        for i in active:
            app._handle_event({"type": "upsert", "item": {"id": i, "status": "done"}})
            app._handle_event({"type": "job", "job": {"job_id": i, "status": "stopped"}})
        for records in (app.items, app.jobs):
            self.assertFalse(records.active)
            self.assertEqual(list(records.finished), list(active)[-tray.TERMINAL_LIMIT:])

    def test_cached_popup_and_authenticated_health(self):
        app = tray.TrayApp(self.root)
        app.autostart_installed = True
        with patch.object(app, "is_autostart_installed", side_effect=AssertionError), \
                patch.object(app.opener, "open", side_effect=AssertionError), \
                patch.object(tray.win32gui, "SetForegroundWindow"), patch.object(tray.win32gui, "GetCursorPos", return_value=(0, 0)), \
                patch.object(tray.win32gui, "TrackPopupMenu", return_value=0):
            app._show_menu()

        seen = []
        def probe(url, timeout):
            seen.append(urlsplit(url).path)
            if seen[-1] == "/ready":
                raise OSError("offline")
            response = io.BytesIO(b'{"ok":true,"online":true,"active_jobs":1}')
            response.status, response.geturl = 200, lambda: url
            return response

        with patch.object(app.opener, "open", side_effect=probe):
            app._refresh_health()
        self.assertIn("/ready", seen)
        self.assertIn("/api/health", seen)
        self.assertIn("/identity/realms/gemini/.well-known/openid-configuration", seen)
        self.assertTrue(app.summary.startswith("任务运行中") and "公网离线" in app.summary)
        app.health_busy = False
        app._recompute_status()
        self.assertEqual(app.current_status, "blue")
        secret = secrets.token_urlsafe()
        def stream(request, timeout):
            self.assertEqual(request.full_url, app.base_url + "/events")
            self.assertEqual(request.get_header("X-hud-token"), secret)
            response = io.BytesIO(b'data: {"type":"state","state":{}}\n\n')
            response.headers = Message()
            response.headers["Content-Type"] = "text/event-stream"
            return response

        with patch.object(Path, "read_text", return_value=secret), patch.object(app.opener, "open", side_effect=stream), \
                patch.object(app.stop_event, "wait", side_effect=lambda delay: app.stop_event.set()), \
                patch.object(app, "_post", side_effect=lambda msg: seen.append(app.sse_connected)):
            app._sse_loop()
        self.assertIn(True, seen)
        self.assertFalse(app.sse_connected)

    def test_managed_start_degrades_independently(self):
        self.installation()
        self.powershell(r"""
. .\manage.ps1 logs | Out-Null
$publicOrigin = 'https://fixture.example'
function Get-LogHost { return $null }
function Find-ServiceProcess($svc) {
    if ($svc.Name -in $script:started) { [pscustomobject]@{OwnerPid=1; ProcessId=1} }
}
function Start-LoggedProcess($name) { $script:started += $name; [pscustomobject]@{HasExited=$false} }
function Start-Tray { $script:started += 'tray' }
function Test-TrayRunning { 'tray' -in $script:started }
function Stop-ProcessTree { $script:stops++ }
function Start-Sleep([int]$Milliseconds) { $script:delays += $Milliseconds }
function Get-LocalHttpCode($url) {
    if ($url -eq $script:unavailableProbe.Check) { return '503' }
    if ($url -eq "$monitorUrl/api/health" -and $script:hudTries++ -lt 2) { return '503' }
    return '200'
}
foreach ($external in 'identity','tunnel') {
    $script:started = @(); $script:delays = @(); $script:stops = $script:hudTries = 0
    $script:unavailableProbe = $services | Where-Object Name -eq $external
    $script:unavailableProbe.Timeout = 0
    $rows = [Collections.ArrayList]::new()
    try { Start-SelectedServices | ForEach-Object { [void]$rows.Add($_) }; throw 'missing failed subsystem' }
    catch { if ($_.Exception.Message -notmatch $external) { throw } }
    if (($script:started -join ',') -ne 'mcp,tray,identity,tunnel' -or $script:stops) { throw 'startup isolation' }
    if (($script:delays[0..1] -join ',') -ne '350,700') { throw 'backoff' }
    if (($rows | Where-Object Service -eq $external).Repair -eq $null) { throw 'missing repair guidance' }
    if (($rows | Where-Object Service -eq 'mcp').Status -ne 'Ready' -or
        ($rows | Where-Object Service -eq 'tray').Status -ne 'Ready' -or
        ($rows | Where-Object Service -eq 'HUD').Status -ne 'HTTP 200') { throw 'local readiness' }
}
""")

    def test_doctor_effective_scope_acl_and_task_target(self):
        self.installation()
        self.env["WAVE4_SERVER"] = str(ROOT / "server.py")
        self.powershell(r"""
. .\manage.ps1 logs | Out-Null
$mcpPython=$env:WAVE4_PYTHON; $mcpScript=$env:WAVE4_SERVER
$scopeRows=@{}
function Write-Check($level,$label,$detail) { $scopeRows[$label]=$detail; if ($level -eq 'FAIL') { throw 'scope error' } }
Show-EffectiveScope
if (-not $scopeRows['实际默认根目录'] -or $scopeRows['硬保护路径规则'] -notmatch '\.ssh' -or
    $scopeRows['硬保护目录（含配置排除项）'] -notmatch '\.private') { throw 'missing effective policy' }
$userSid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
function Get-Acl { $a=[Security.AccessControl.DirectorySecurity]::new(); $a.SetSecurityDescriptorSddlForm($script:sddl); $a }
$script:sddl="O:$userSid" + "D:P(A;;FA;;;$userSid)"
if (-not (Test-PrivateDirectoryAcl .)) { throw 'trusted ACL' }
$script:sddl += '(A;;FR;;;WD)'
if (Test-PrivateDirectoryAcl .) { throw 'broad read ACL' }
[xml]$xml='<Task><Triggers><LogonTrigger/></Triggers><Actions><Exec><Command>powershell.exe</Command><Arguments/></Exec></Actions></Task>'
$xml.Task.Actions.Exec.Arguments='-NoProfile -File "' + $managePath + '" start'
if (-not (Test-AutostartTarget $xml)) { throw 'current install' }
$xml.Task.Actions.Exec.Arguments='-File "' + $managePath + '.old" start'
if (Test-AutostartTarget $xml) { throw 'stale install' }
""")

    def test_powershell_syntax_and_log_pipes(self):
        self.powershell(r"""
foreach ($f in @(Get-ChildItem *.ps1) + @(Get-ChildItem scripts\*.ps1)) {
    $e=$null; [void][Management.Automation.Language.Parser]::ParseFile($f.FullName,[ref]$null,[ref]$e)
    if ($e) { throw $e[0] }
}
""", cwd=ROOT)
        self.installation()
        (self.root / "emit.py").write_text(
            "import sys\nfor stream in (sys.stdout.buffer, sys.stderr.buffer):\n"
            f"    for _ in range(6): stream.write(b'x' * {service_logs.MAX_BYTES})\n"
            "    stream.write(b'end')\n", encoding="utf-8")
        self.powershell(r"""
. .\manage.ps1 logs | Out-Null
$mcpPython=$env:WAVE4_PYTHON
$p=Start-LoggedProcess tray $mcpPython '-B emit.py'
if (-not $p.WaitForExit(20000) -or $p.ExitCode -ne 0) { throw 'log capture failed' }
""")
        for name in ("tray.log", "tray.error.log"):
            logs = sorted((self.root / ".private").glob(name + "*"))
            self.assertEqual([p.name for p in logs], [name, *(f"{name}.{i}" for i in (1, 2, 3))])
            self.assertTrue(all(0 < p.stat().st_size <= service_logs.MAX_BYTES for p in logs))
            self.assertTrue(logs[0].read_bytes().endswith(b"end"))

    def test_granular_config_and_force_summary(self):
        self.installation()
        scope, config = self.root / "file-scope.json", self.root / "config.json"
        kc = self.root / "bin/keycloak-test/bin/kc.bat"
        kc.parent.mkdir(parents=True)
        kc.touch()
        init = r".\scripts\init-config.ps1 "
        self.powershell(init + "-ResetScope")
        self.assertTrue(scope.exists() and not config.exists() and not (self.root / ".private").exists())
        self.powershell(init + f"-PublicUrl {ORIGIN} -OwnerUsername fixture")
        imported = kc.parents[1] / "data/import/gemini-realm.json"
        realm = self.root / ".private/gemini-realm.json"
        def identity_hashes():
            return [hashlib.sha256(p.read_bytes()).digest() for p in sorted((self.root / ".private").iterdir())]

        old_identity, original_config = identity_hashes(), config.read_bytes()
        self.powershell(init + "-ResetScope -AllDrives")
        self.assertEqual(identity_hashes(), old_identity)
        self.assertEqual(json.loads(scope.read_bytes())["mode"], "all_drives")
        scope.unlink()
        self.powershell(init + "-RotateIdentity")
        self.assertFalse(scope.exists())
        self.assertTrue(all(a != b for a, b in zip(old_identity, identity_hashes(), strict=True)))
        self.assertTrue(imported.read_bytes() == realm.read_bytes())
        self.assertEqual(json.loads(realm.read_bytes())["users"][0]["username"], "fixture")
        self.assertEqual(config.read_bytes(), original_config)
        output = self.powershell(init + f"-Force -BootstrapIdentity -PublicUrl {ORIGIN}")
        first = output.splitlines()[0]
        for target in ("-Force", "config.json", "file-scope.json", "identity-client.json", "owner-login.txt", "data\\import"):
            self.assertIn(target, first)
        self.assertTrue(scope.exists())

        async def discovery():
            with patch.object(server, "PRIVATE", self.root / ".private"):
                provider = server.production_auth(ORIGIN, identity_port=1)
                app = Starlette(routes=provider.get_routes("/mcp"))
                async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url=ORIGIN) as client:
                    metadata = (await client.get("/.well-known/oauth-authorization-server")).raise_for_status().json()
                    self.assertEqual(metadata["revocation_endpoint"], ORIGIN + "/revoke")
                    self.assertIn("/revoke", [route.path for route in app.routes])
        asyncio.run(discovery())

    def test_revocation_client_authentication(self):
        self.installation()
        self.powershell(r".\scripts\init-config.ps1 -PublicUrl " + ORIGIN)
        with patch.object(server, "PRIVATE", self.root / ".private"):
            proxy = server.production_auth(ORIGIN, identity_port=1)
        app = Starlette(routes=proxy.get_routes("/mcp"))
        secret, wrong = secrets.token_urlsafe(), secrets.token_urlsafe()
        clients = {method: OAuthClientInformationFull(client_id=method, token_endpoint_auth_method=method,
                                                      client_secret=None if method == "none" else secret)
                   for method in ("none", "client_secret_basic", "client_secret_post")}

        async def run():
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url=ORIGIN) as client:
                for method, supplied, expected in (("none", None, 200), ("client_secret_basic", secret, 200),
                                                    ("client_secret_basic", wrong, 401), ("client_secret_post", None, 401),
                                                    ("client_secret_post", wrong, 401), ("client_secret_post", secret, 200)):
                    token = RefreshToken(token=secrets.token_urlsafe(), client_id=method, scopes=[])
                    form = {"token": token.token, "token_type_hint": "refresh_token"}
                    auth = None
                    if method == "client_secret_basic":
                        auth = (method, supplied)
                    else:
                        form["client_id"] = method
                        if supplied is not None:
                            form["client_secret"] = supplied
                    with self.subTest(method=method, expected=expected, has_secret=supplied is not None), \
                            patch.object(proxy, "load_refresh_token", return_value=token) as load, \
                            patch.object(proxy, "revoke_token") as revoke:
                        response = await client.post("/revoke", data=form, auth=auth)
                        self.assertEqual(response.status_code, expected)
                        if expected == 200:
                            load.assert_awaited_once_with(clients[method], token.token)
                            revoke.assert_awaited_once_with(token)
                        else:
                            load.assert_not_awaited()
                            revoke.assert_not_awaited()
        with patch.object(proxy, "get_client", side_effect=clients.get):
            asyncio.run(run())

    def test_oauth_test_directory_selection(self):
        install, work = self.root / "install", self.root / "work"
        pilot = install / "pilot"
        pilot.mkdir(parents=True)
        work.mkdir()
        config = install / "file-scope.json"
        with patch.multiple(server, BASE=install, PILOT=pilot, PRIVATE=install / ".private"), \
                patch.object(verify_oauth, "BASE", install):
            config.write_text(json.dumps({"roots": [str(work), str(pilot)], "default_root": str(work)}), encoding="utf-8")
            self.assertEqual(verify_oauth.resolve_test_directory(None), pilot)
            config.write_text(json.dumps({"mode": "all_drives", "default_root": str(work)}), encoding="utf-8")
            self.assertEqual(verify_oauth.resolve_test_directory(None), work)
            self.assertEqual(verify_oauth.resolve_test_directory(self.root), self.root)

    def test_refreshed_mcp_and_revocation_replay(self):
        metadata = {name + "_endpoint": ORIGIN + "/" + path for name, path in (("token", "token"), ("revocation", "revoke"))}
        for rotated, denial in ((True, 400), (False, 401), (True, 200), (False, 503)):
            with self.subTest(rotated=rotated, denial=denial):
                initial, renewed, access = (secrets.token_urlsafe() for _ in range(3))
                current = renewed if rotated else initial
                calls = []
                def endpoint(request):
                    path = request.url.path
                    calls.append(path)
                    form = parse_qs(request.content.decode())
                    if path == "/mcp":
                        self.assertTrue(request.headers["authorization"] == f"Bearer {access}")
                        self.assertEqual(json.loads(request.content)["method"], "tools/list")
                        return httpx2.Response(200, json={"result": {"tools": [{"name": "read_text"}]}})
                    if path == "/revoke":
                        self.assertTrue(form["token"] == [current] and form["token_type_hint"] == ["refresh_token"])
                        return httpx2.Response(200)
                    self.assertEqual(form["resource"], [ORIGIN + "/mcp"])
                    if len(calls) == 1:
                        self.assertTrue(form["refresh_token"] == [initial])
                        token = {"access_token": access}
                        if rotated:
                            token["refresh_token"] = renewed
                        return httpx2.Response(200, json=token)
                    self.assertTrue(form["refresh_token"] == [current])
                    return httpx2.Response(denial)

                with httpx2.Client(transport=httpx2.MockTransport(endpoint)) as client:
                    args = (client, metadata, lambda data: {"data": data}, initial, ORIGIN + "/mcp",
                            {"resource": ORIGIN + "/mcp"}, {})
                    if denial in (400, 401):
                        verify_refresh_and_revocation(*args)
                    else:
                        with self.assertRaisesRegex(AssertionError, "Revoked refresh token"):
                            verify_refresh_and_revocation(*args)
                self.assertEqual(calls, ["/token", "/mcp", "/revoke", "/token"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
