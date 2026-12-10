"""Wave 3 offline regressions. All filesystem fixtures and browser profiles are checkout-local."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
from fastmcp.exceptions import ToolError

import activity_monitor as hud
from drive_files import ScopedFiles
from power_artifacts import ArtifactRegistry
from power_browser import BrowserManager, detect_browser
from power_plans import TaskProgressStore


ROOT = Path(__file__).resolve().parent


class LocalFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT)))
        self.enterContext(patch.object(tempfile, "tempdir", str(self.root)))
        self.enterContext(patch.dict(os.environ, {k: str(self.root) for k in ("TMP", "TEMP", "TMPDIR")}))
        self.work = self.root / "work"
        self.work.mkdir()
        self.files = ScopedFiles(self.work)

    def test_static_assets_and_inline_script(self):
        page = hud.build_monitor_html()
        self.assertEqual(page, hud.MONITOR_HTML)
        self.assertIn('<style id="hudStyles">', page)
        script, = re.findall(r"<script>(.*?)</script>", page, re.S)
        self.assertEqual(script.strip(), (ROOT / "hud_assets/app.js").read_text(encoding="utf-8").strip())
        subprocess.run([shutil.which("node"), "--check", "-"], input=script.encode(), check=True)
        for marker in ("__HUD_TOKEN__", "hudShell", "historyRetention", "idePaging", "toolbarRoute",
                       "clip-handoff", "hudErrors", "promptPreview", "requestAnimationFrame", "state_rev"):
            self.assertIn(marker, page)

    def test_http_auth_health_and_sse(self):
        async def run():
            hub = hud.ActivityHub()
            hub.start_call("run_command", {"command": "private-output", "cwd": "private-project"})
            async with hud.run_monitor_server(hub, 0) as server:
                port = server.sockets[0].getsockname()[1]
                origin = f"http://127.0.0.1:{port}"
                headers = {"X-HUD-Token": hub.hud_token}
                async with httpx2.AsyncClient(base_url=origin, trust_env=False, timeout=4) as client:
                    for route in ("/api/state", "/events"):
                        self.assertEqual((await client.get(route)).status_code, 403)
                        self.assertEqual((await client.get(route, headers={"X-HUD-Token": "invalid"})).status_code, 403)
                    public = (await client.get("/api/health")).raise_for_status().json()
                    self.assertEqual(set(public), {"ok", "online", "active_calls", "active_jobs", "desktop_enabled", "tool_profile", "dock"})
                    self.assertEqual(set(public["dock"]), {"docked", "magnetic_follow", "auto_companion", "follow_paused"})
                    self.assertEqual((public["active_calls"], public["active_jobs"]), (1, 0))
                    self.assertNotRegex(json.dumps(public), "private-|cap=")
                    state = (await client.get("/api/state", headers=headers)).raise_for_status().json()
                    self.assertIn("private-project", json.dumps(state))
                    page = await client.get("/")
                    self.assertRegex(page.headers["set-cookie"], r"HttpOnly; SameSite=Strict; Path=/")
                    self.assertEqual((await client.get("/api/state")).status_code, 200)
                    self.assertEqual((await client.post("/api/clear", json={})).status_code, 403)
                    for route in ("/", "/events", "/api/health", "/api/state"):
                        for bad in ({"Origin": "http://localhost:1"}, {"Host": "127.0.0.1:1"}, {"Host": "localhost"}):
                            self.assertEqual((await client.get(route, headers={**headers, **bad})).status_code, 403)
                    self.assertEqual((await client.get("/api/state", headers={"Sec-Fetch-Site": "same-site"})).status_code, 403)
                    for auth in ({}, headers):
                        if auth:
                            client.cookies.clear()
                        async with client.stream("GET", "/events", headers=auth) as stream:
                            stream.raise_for_status()
                            lines = stream.aiter_lines()
                            first = json.loads((await anext(lines)).removeprefix("data: "))
                            self.assertEqual(first["type"], "state")
                            self.assertEqual(first["state_rev"], first["state"]["state_rev"])
                            hub.start_call("read_text", {"path": "sample.txt"})
                            await anext(lines)
                            delta = json.loads((await anext(lines)).removeprefix("data: "))
                            self.assertGreater(delta["state_rev"], first["state_rev"])
                            self.assertEqual(delta["state_rev"], hub.full_state()["state_rev"])
        asyncio.run(run())

    def test_history_privacy_retention_and_clear(self):
        history = self.root / "history.json"
        hub = hud.ActivityHub(storage_path=history)
        for value in ({"kind": "text", "text": "fixture-clipboard"}, {"kind": "files", "files": ["fixture-clipboard"]},
                      {"kind": "image", "bytes": 345, "source": "fixture-clipboard"}, "fixture-clipboard"):
            call = hub.start_call("read_clipboard", {})
            hub.finish_call(call, data=value)
            self.assertEqual(hub.get_call(call)["preview"], "")
        self.assertIn("345 字节", hub.full_state()["items"][-2]["result_summary"])
        call = hub.start_call("run_command", {"command": "do --password fixture-secret"})
        hub.finish_call(call, data={"stdout": 'API_KEY="fixture-secret"\nAuthorization: Bearer fixture-secret\n'
                                      'Cookie: id=fixture-secret; extra=fixture-secret\n'
                                      'preview?cap=fixture-secret&v=1\n{"refresh_token": "fixture-secret"}'})
        hub.flush_to_disk()
        self.assertNotRegex(history.read_text(encoding="utf-8"), "fixture-secret|fixture-clipboard")
        self.assertIn("[已隐藏]", hub.get_call(call)["preview"])
        legacy = json.loads(history.read_text(encoding="utf-8"))
        legacy["items"][0]["preview"] = "fixture-clipboard"
        legacy["items"][1]["started_at"] = 1
        history.write_text(json.dumps(legacy), encoding="utf-8")
        restored = hud.ActivityHub(storage_path=history)
        self.assertNotIn("fixture-clipboard", history.read_text(encoding="utf-8"))
        asyncio.run(hud._monitor_action(restored, "/api/settings", {"history_retention_days": 1}))
        restored.flush_to_disk()
        loaded = hud.ActivityHub(storage_path=history)
        self.assertEqual(loaded.full_state()["settings"]["history_retention_days"], 1)
        self.assertFalse(any(it["started_at"] == 1 for it in loaded.full_state()["items"]))
        loaded.action_pin_conversation(loaded.full_state()["conversations"][0]["id"], True)
        loaded.action_clear("history")
        self.assertEqual(hud.ActivityHub(storage_path=history).full_state()["items"], [])

    def test_runtime_threads_and_coalesced_history(self):
        async def run():
            history = self.root / "thread-history.json"
            hub = hud.ActivityHub(storage_path=history)
            hub.bind_loop(asyncio.get_running_loop())
            thread_id = threading.get_ident()
            call = hub.start_call("write_text", {"path": "file.txt"})
            updates, writes = [], []
            apply, flush = hub._apply_runtime_event, hub.flush_to_disk

            def apply_event(*args):
                updates.append(threading.get_ident())
                apply(*args)

            def write(*args):
                writes.append(threading.get_ident())
                flush(*args)

            def publish():
                for i in range(30):
                    hub._on_runtime_event("checkpoint", {"call_id": call, "checkpoint_id": str(i)})

            with patch.object(hub, "_apply_runtime_event", apply_event), patch.object(hub, "flush_to_disk", write):
                worker = threading.Thread(target=publish)
                worker.start()
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertNotIn("checkpoint_id", hub.get_call(call))
                self.assertFalse(history.exists())
                await asyncio.sleep(0)
                self.assertEqual(hub.get_call(call)["checkpoint_id"], "29")
                self.assertEqual(set(updates), {thread_id})
                await hub.flush_pending()
                self.assertEqual(len(writes), 1)
                self.assertNotIn(thread_id, writes)
            self.assertEqual(json.loads(history.read_text(encoding="utf-8"))["items"][0]["checkpoint_id"], "29")
        asyncio.run(run())

    def test_progress_scoping_and_explicit_merge(self):
        hub = hud.ActivityHub()
        a = hub.action_new_conversation("A")["id"]
        b = hub.action_new_conversation("B")["id"]
        store = TaskProgressStore(hub._on_runtime_event)
        hub.runtime = SimpleNamespace(progress=store, get_settings=lambda: {}, artifacts=SimpleNamespace(snapshot=list),
                                      browser=SimpleNamespace(snapshot_state=list), subagents=SimpleNamespace(snapshot_state=list))
        store.update("A focus", [{"title": "A task"}], a)
        self.assertEqual(store.update("B focus", conv_id=b)["steps"], [])
        store.update(steps=[{"title": "B task"}], conv_id=b)
        store.update("A next", conv_id=a)
        state = hub.full_state()
        self.assertEqual(state["progress"]["focus"], "B focus")
        self.assertEqual(state["progress_by_conv"][a]["steps"][0]["title"], "A task")
        hub.action_set_routing(mode="locked", target_conv_id=a)
        self.assertEqual(hub.full_state()["progress"]["focus"], "A next")
        self.assertTrue(hub.action_merge_conversation(a, b))
        merged = hub.full_state()
        self.assertEqual(set(merged["progress_by_conv"]), {b})
        self.assertEqual([s["title"] for s in merged["progress"]["steps"]], ["B task", "A task"])
        self.assertEqual(len({s["id"] for s in merged["progress"]["steps"]}), 2)

    def test_scoped_paged_reads_and_writes(self):
        hub = hud.ActivityHub()
        hub.attach_files(self.files)

        def request(action, **body):
            return asyncio.run(hud._monitor_action(hub, "/api/ide/" + action, body))

        for name, count, line in (("lines.txt", 4001, "行"), ("bytes.txt", 1800, "内容"*600)):
            (self.work / name).write_bytes(((line + "\r\n")*count).encode())
            page = request("read", path=name)
            self.assertTrue(page["read_only"])
            self.assertEqual(page["total_lines"], count)
            self.assertTrue(1 <= page["end_line"] <= 400)
            tail = request("read", path=name, start_line=count-1, end_line=count)
            self.assertEqual(tail["text"], (line+"\r\n")*2)
            self.assertIsNone(tail["next_start_line"])
            with self.assertRaises(ToolError):
                request("write", path=name, text="short", expected_sha256=tail["sha256"])
            with self.assertRaises(ToolError):
                request("read", path=name, start_line=count+1)
        long = "a"*(hud.IDE_TEXT_LIMIT+17)
        (self.work / "long.txt").write_text(long, encoding="utf-8")
        first = request("read", path="long.txt")
        rest = request("read", path="long.txt", start_line=first["next_start_line"], start_column=first["next_start_column"])
        self.assertEqual(first["text"] + rest["text"], long)
        small = request("write", path="small.txt", text="one\r\ntwo\r\n")
        self.assertFalse(request("read", path="small.txt")["read_only"])
        request("write", path="small.txt", text="new", expected_sha256=small["sha256"])
        with self.assertRaisesRegex(ToolError, "冲突"):
            request("write", path="small.txt", text="old", expected_sha256=small["sha256"])
        with self.assertRaises(ToolError):
            request("read", path=str(self.root / "outside"), start_line=1)

    def test_static_diagrams_math_and_escaped_source(self):
        registry = ArtifactRegistry(self.root / "artifacts", self.files)
        samples = {
            "flow.mmd": ("flowchart LR\nA[输入] -->|就绪| B{选择}\nB --> C[结束]", ("<svg", "<polygon", "就绪")),
            "seq.mmd": ("sequenceDiagram\nparticipant A as 甲\nA->>B: 请求\nB-->>A: 回应", ("<svg", "stroke-dasharray", "回应")),
            "state.mmd": ("stateDiagram-v2\n[*] --> Idle\nIdle --> Done: 完成\nDone --> [*]", ("<svg", "结束", "完成")),
            "paper.tex": (r"\title{积分}\section{结果}\[\frac{\alpha_1^2}{\beta}\]" +
                          r"\begin{tabular}{cc} a & b \\ 1 & $x_i$ \end{tabular}", ("<h2>", "<math", "<mfrac>", "<msubsup>", "α", "<table>")),
        }
        for name, (source, marks) in samples.items():
            with self.subTest(name=name):
                path = self.work / name
                path.write_text(source+"\n<script>fixture</script>", encoding="utf-8")
                item = registry.register_path(path)
                page, mime, headers = registry.resolve_raw_preview(item["artifact_id"], item["preview_url"].split("cap=")[1])
                text = page.decode()
                self.assertIn("text/html", mime)
                self.assertIn("script-src 'none'", headers["Content-Security-Policy"])
                for marker in (*marks, "<details>", "&lt;script&gt;"):
                    self.assertIn(marker, text)
                self.assertNotIn("<script", text)

    def test_real_chromium_hud(self):
        manager = BrowserManager(self.root)
        self.addCleanup(manager.shutdown)
        self.enterContext(patch("browser_policy._validate_public_url", side_effect=ToolError("offline fixture")))
        browser = detect_browser()
        executable = browser["available"].get("chrome", browser["executable"])
        with patch("power_browser.detect_browser", return_value={**browser, "executable": executable}):
            session = manager._ensure_session("hud-test", headless=True)
        cdp = session.websocket
        driver = (ROOT / "verify_hud_ui.js").read_text(encoding="utf-8")
        init, test = driver.split("// HUD ASSERTIONS", 1)
        markup = hud.MONITOR_HTML.replace("<script>", "<script>" + init + "</script><script>", 1)
        # Blank, isolated documents exercise layout and DOM without any browser network requests.
        for width in (360, 480, 1100):
            with self.subTest(width=width):
                cdp.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": 680, "deviceScaleFactor": 1, "mobile": False})
                frame = cdp.call("Page.navigate", {"url": "about:blank"})["frameId"]
                cdp.call("Page.setDocumentContent", {"frameId": frame, "html": markup})
                result = cdp.call("Runtime.evaluate", {"expression": test, "returnByValue": True, "awaitPromise": True})
                self.assertNotIn("exceptionDetails", result, result.get("result", {}).get("description"))
                self.assertTrue(result["result"]["value"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
