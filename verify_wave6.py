"""Wave 6 regressions: lean coding, verified writes, and live workspace narrowing."""

import asyncio
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx2
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

import activity_monitor as hud
import power_plans
import power_tools
import server
from drive_files import ScopedFiles


PASS_CHECK = [{"name": "pass", "command": "exit 0", "cwd": ""}]
FAIL_CHECK = [{"name": "fail", "command": "exit 7", "cwd": ""}]


class WaveSixTests(unittest.TestCase):
    def setUp(self):
        repo = Path(__file__).resolve().parent
        tmp = tempfile.TemporaryDirectory(dir="\\\\?\\" + str(repo))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name.removeprefix("\\\\?\\"))
        self.base = self.root / "base"
        self.a = self.base / "project-a"
        self.b = self.base / "project-b"
        self.a.mkdir(parents=True)
        self.b.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.files = ScopedFiles(self.a, roots=[self.a, self.b])

    def edit(self, path="a.txt", text="after\n", **kwargs):
        return self.files.apply_edits(
            [{"path": path, "edits": [{"target": "before\n", "replacement": text}]}], **kwargs,
        )

    def test_profiles_exact_counts_read_only_and_mcp_forwarding(self):
        async def exercise():
            with patch("power_science.has_science_software", return_value={"available": False}):
                mcp = server.create_server(None, self.base, storage_dir=self.root / "private")
            async with Client(mcp) as client:
                expected = {"all": (53, 31), "lean_coding": (14, 8), "coding": (43, 26),
                            "office_research": (31, 18), "automation": (29, 19)}
                for profile, (count, readonly) in expected.items():
                    mcp._power_runtime.apply_settings({"tool_profile": profile})
                    tools = await client.list_tools()
                    self.assertEqual(len(tools), count, profile)
                    self.assertEqual(sum(tool.annotations.read_only_hint is True for tool in tools), readonly, profile)
                    if profile == "lean_coding":
                        self.assertEqual({tool.name for tool in tools}, power_tools._LEAN_CODING_TOOLS)
                mcp._power_runtime.apply_settings({"tool_profile": "lean_coding"})
                tool = next(tool for tool in await client.list_tools() if tool.name == "apply_edits")
                self.assertTrue({"verify_commands", "verify_shell", "verify_timeout_sec",
                                 "rollback_on_verify_failure"} <= set(tool.input_schema["properties"]))
                (self.a / "mcp.txt").write_text("before\n", encoding="utf-8")
                result = await client.call_tool("apply_edits", {
                    "files": [{"path": str(self.a / "mcp.txt"), "edits": [{"target": "before\n", "replacement": "after\n"}]}],
                    "verify_commands": PASS_CHECK, "verify_shell": "powershell", "verify_timeout_sec": 10,
                    "rollback_on_verify_failure": True,
                })
                data = result.structured_content
                self.assertTrue(data["verification"]["all_passed"])
                self.assertEqual((self.a / "mcp.txt").read_text(encoding="utf-8"), "after\n")
        asyncio.run(exercise())

    def test_apply_edits_preflight_dry_run_and_verification_outcomes(self):
        target = self.a / "a.txt"
        target.write_text("before\n", encoding="utf-8")
        dangerous = [{"name": "bad", "command": "Get-Content GeminiLocalMcp\\.private\\identity-client.json", "cwd": ""}]
        escaped = [{"name": "bad-cwd", "command": "exit 0", "cwd": str(self.outside)}]
        for checks in (dangerous, escaped):
            with self.assertRaises(ToolError):
                self.edit(verify_commands=checks)
            self.assertEqual(target.read_text(encoding="utf-8"), "before\n")
        marker = self.a / "executed.txt"
        dry = self.edit(dry_run=True, verify_commands=[{"name": "marker", "command":
                       f"Set-Content -LiteralPath '{marker}' -Value ran", "cwd": ""}])
        self.assertTrue(dry["verification"]["skipped"])
        self.assertFalse(marker.exists())
        self.assertEqual(target.read_text(encoding="utf-8"), "before\n")
        passed = self.edit(verify_commands=PASS_CHECK)
        self.assertTrue(passed["applied"] and passed["verification"]["all_passed"])
        target.write_text("before\n", encoding="utf-8")
        kept = self.edit(text="kept\n", verify_commands=FAIL_CHECK, rollback_on_verify_failure=False)
        self.assertFalse(kept["verification"]["all_passed"])
        self.assertFalse(kept["rolled_back"] and kept["applied"] is False)
        self.assertEqual(target.read_text(encoding="utf-8"), "kept\n")
        self.assertEqual(kept["verification"]["results"][0]["exit_code"], 7)
        target.write_text("before\n", encoding="utf-8")
        nested = self.a / "new" / "deep" / "created.txt"
        restored = self.files.apply_edits([
            {"path": "a.txt", "edits": [{"target": "before\n", "replacement": "changed\n"}]},
            {"path": str(nested), "create_text": "new\n"},
        ], verify_commands=FAIL_CHECK, rollback_on_verify_failure=True)
        self.assertTrue(restored["rolled_back"])
        self.assertFalse(restored["applied"])
        self.assertIsNone(restored["rollback_error"])
        self.assertEqual(target.read_text(encoding="utf-8"), "before\n")
        self.assertFalse(nested.exists() and not (self.a / "new").exists())

    def test_change_plan_verification_keep_restore_and_delete_restore(self):
        plans = power_plans.PlanManager(self.files, None)
        target = self.a / "a.txt"
        target.write_text("before\n", encoding="utf-8")
        plan = plans.plan_changes([{"op": "edit", "path": "a.txt",
                                    "edits": [{"target": "before\n", "replacement": "after\n"}]}])
        for checks in ([{"name": "bad", "command": "Get-Content GeminiLocalMcp\\.private\\identity-client.json"}],
                       [{"name": "bad-cwd", "command": "exit 0", "cwd": str(self.outside)}]):
            with self.assertRaises(ToolError):
                plans.apply_change_plan(plan["plan_id"], plan["plan_sha256"], verify_commands=checks)
            self.assertEqual(target.read_text(encoding="utf-8"), "before\n")
        passed = plans.apply_change_plan(plan["plan_id"], plan["plan_sha256"], verify_commands=PASS_CHECK)
        self.assertTrue(passed["verification"]["all_passed"])
        target.write_text("before\n", encoding="utf-8")
        plan = plans.plan_changes([{"op": "write", "path": "a.txt", "text": "kept\n", "overwrite": True},
                                   {"op": "write", "path": "new.txt", "text": "created\n"}])
        kept = plans.apply_change_plan(plan["plan_id"], plan["plan_sha256"],
                                       verify_commands=FAIL_CHECK, rollback_on_verify_failure=False)
        self.assertFalse(kept["verification"]["all_passed"])
        self.assertEqual(target.read_text(encoding="utf-8"), "kept\n")
        self.assertTrue((self.a / "new.txt").exists())
        target.write_text("before\n", encoding="utf-8")
        (self.a / "new.txt").unlink()
        plan = plans.plan_changes([{"op": "write", "path": "a.txt", "text": "changed\n", "overwrite": True},
                                   {"op": "write", "path": "new.txt", "text": "created\n"}])
        restored = plans.apply_change_plan(plan["plan_id"], plan["plan_sha256"],
                                           verify_commands=FAIL_CHECK, rollback_on_verify_failure=True)
        self.assertTrue(restored["rolled_back"] and not restored["applied"])
        self.assertEqual(target.read_text(encoding="utf-8"), "before\n")
        self.assertFalse((self.a / "new.txt").exists())
        plan = plans.plan_changes([{"op": "recycle", "path": "a.txt"}])
        deleted = plans.apply_change_plan(plan["plan_id"], plan["plan_sha256"],
                                          verify_commands=FAIL_CHECK, rollback_on_verify_failure=True)
        self.assertTrue(deleted["rolled_back"])
        self.assertEqual(target.read_text(encoding="utf-8"), "before\n")

    def test_workspace_hot_switch_scope_and_guardrails(self):
        (self.a / "a.txt").write_text("A\n", encoding="utf-8")
        (self.b / "b.txt").write_text("B\n", encoding="utf-8")
        started = time.monotonic()
        self.assertEqual(self.files.set_active_workspace(str(self.a))["active_workspace"], str(self.a))
        self.assertLess(time.monotonic() - started, .25)
        self.assertEqual(self.files.read_text("a.txt")["text"].splitlines(), ["A"])
        with self.assertRaises(ToolError):
            self.files.read_text(str(self.b / "b.txt"))
        with self.assertRaises(ToolError):
            self.files.list_directory(str(self.b))
        with self.assertRaises(ToolError):
            self.files.write_text(str(self.b / "blocked.txt"), "x")
        with self.assertRaises(ToolError):
            power_plans.prepare_checks(self.files, [{"name": "cross", "command": "exit 0", "cwd": str(self.b)}])
        self.files.set_active_workspace(str(self.b))
        self.assertEqual(self.files.read_text("b.txt")["text"].splitlines(), ["B"])
        with self.assertRaises(ToolError):
            self.files.read_text(str(self.a / "a.txt"))
        self.files.set_active_workspace(str(self.a))
        for invalid in (str(self.outside), str(self.a / ".private"), str(self.root / "gemini-local-mcp")):
            with self.assertRaises(ToolError):
                self.files.set_active_workspace(invalid)
        with self.assertRaises(ToolError):
            self.files.set_active_workspace(str(self.a / "missing"))
        link = self.base / "junction"
        subprocess.run(f'cmd /c mklink /J "{link}" "{self.b}"', check=True,
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(lambda: os.rmdir(link) if link.exists() else None)
        with self.assertRaises(ToolError):
            self.files.set_active_workspace(str(link))
        scope = self.files.set_active_workspace(None)
        self.assertFalse(scope["narrowed"] and scope["active_workspace"] is None)
        self.assertEqual(self.files.read_text(str(self.b / "b.txt"))["text"].splitlines(), ["B"])

    def test_workspace_status_is_read_only_and_no_mcp_mutator(self):
        async def exercise():
            with patch("power_science.has_science_software", return_value={"available": False}):
                mcp = server.create_server(None, self.base, storage_dir=self.root / "private")
            async with Client(mcp) as client:
                mcp._power_runtime.apply_settings({"active_workspace": str(self.a)})
                resources = await client.read_resource("mcp://workspace/status")
                payload = json.loads(resources[0].text)
                self.assertEqual(payload["active_workspace"], str(self.a))
                self.assertTrue(payload["narrowed"])
                self.assertEqual(payload["roots"], [str(self.a)])
                self.assertFalse(payload["all_drives"])
                tools = await client.list_tools()
                self.assertFalse(any("active_workspace" in json.dumps(tool.input_schema) for tool in tools))
                self.assertFalse(any("workspace" in tool.name and "status" not in tool.name for tool in tools))
                with self.assertRaises(Exception):
                    await client.call_tool("set_active_workspace", {"path": str(self.b)})
                mcp._power_runtime.apply_settings({"active_workspace": None})
                payload = json.loads((await client.read_resource("mcp://workspace/status"))[0].text)
                self.assertIsNone(payload["active_workspace"])
                self.assertFalse(payload["narrowed"])
        asyncio.run(exercise())

    def test_invalid_persisted_workspace_falls_back_to_baseline(self):
        storage = self.root / "persisted"
        storage.mkdir()
        (storage / "hud-settings.json").write_text(json.dumps({
            "tool_profile": "lean_coding", "desktop_enabled": False,
            "active_workspace": str(self.root / "deleted-workspace"),
        }), encoding="utf-8")
        mcp = FastMCP("persisted")
        with patch("power_science.has_science_software", return_value={"available": False}):
            runtime = power_tools.register_power_tools(mcp, self.files, storage_dir=storage)
        self.addCleanup(runtime.shutdown)
        self.assertIsNone(self.files.get_active_workspace())
        self.assertEqual(runtime.get_settings()["tool_profile"], "lean_coding")
        self.assertTrue(self.files.effective_scope()["roots"])

    def test_hud_settings_profile_and_workspace_round_trip(self):
        async def exercise():
            with patch("power_science.has_science_software", return_value={"available": False}):
                runtime = power_tools.register_power_tools(FastMCP("hud"), self.files,
                                                          storage_dir=self.root / "hud-private")
            hub = hud.ActivityHub(hud_token="wave6-fixture-token")
            hub.attach_runtime(runtime)
            try:
                async with hud.run_monitor_server(hub, 0) as listener:
                    port = listener.sockets[0].getsockname()[1]
                    url = f"http://127.0.0.1:{port}/api/settings"
                    headers = {"X-HUD-Token": hub.hud_token}
                    async with httpx2.AsyncClient(trust_env=False) as client:
                        response = await client.post(url, headers=headers, json={
                            "tool_profile": "lean_coding", "active_workspace": str(self.b),
                        })
                        self.assertEqual(response.status_code, 200)
                        settings = response.json()["settings"]
                        self.assertEqual(settings["tool_profile"], "lean_coding")
                        self.assertEqual(settings["active_workspace"], str(self.b))
                        self.assertEqual(self.files.get_active_workspace(), str(self.b))
                        state = (await client.get(f"http://127.0.0.1:{port}/api/state",
                                                  headers=headers)).json()
                        self.assertEqual(state["settings"]["active_workspace"], str(self.b))
                        response = await client.post(url, headers=headers, json={"active_workspace": None})
                        self.assertIsNone(response.json()["settings"]["active_workspace"])
                        self.assertIsNone(self.files.get_active_workspace())
            finally:
                runtime.shutdown()
        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main(verbosity=2)
