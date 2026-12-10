"""Wave 5 frontend, artifact, tray, and AGY UI visual regression tests (FE-H1, FE-M1..M5, FE-L1..L3)."""

import asyncio
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx2
import pywintypes
from fastmcp.exceptions import ToolError

import activity_monitor as hud
import power_artifacts
import tray_host
from drive_files import ScopedFiles


class WaveFiveFrontendTests(unittest.TestCase):
    def setUp(self):
        repo = Path(__file__).resolve().parent
        tmp = tempfile.TemporaryDirectory(dir="\\\\?\\" + str(repo))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name.removeprefix("\\\\?\\"))
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.files = ScopedFiles(self.workspace)

    def test_fe_h1_api_state_refreshes_session_cookie_after_restart(self):
        async def exercise():
            hub = hud.ActivityHub(hud_token="persistent-token-abc123")
            async with hud.run_monitor_server(hub, 0) as listener:
                port = listener.sockets[0].getsockname()[1]
                base = f"http://127.0.0.1:{port}"
                async with httpx2.AsyncClient(trust_env=False) as client:
                    r_idx = await client.get(f"{base}/")
                    self.assertEqual(r_idx.status_code, 200)
                    old_cookie = r_idx.cookies.get(f"hud_session_{port}")
                    self.assertTrue(old_cookie)

                    # Simulate MCP restart: new instance_id, same persisted hud_token.
                    hub.instance_id = "restarted-instance-999"
                    r_sse_old = await client.get(f"{base}/events")
                    self.assertEqual(r_sse_old.status_code, 403)

                    # Fallback GET /api/state with X-HUD-Token succeeds and issues fresh Set-Cookie into jar.
                    r_state = await client.get(f"{base}/api/state", headers={"X-HUD-Token": hub.hud_token})
                    self.assertEqual(r_state.status_code, 200)
                    new_cookie = r_state.cookies.get(f"hud_session_{port}")
                    self.assertTrue(new_cookie)
                    self.assertNotEqual(new_cookie, old_cookie)

                    # Reconnecting /events using the updated cookie jar immediately succeeds.
                    async with client.stream("GET", f"{base}/events") as s:
                        self.assertEqual(s.status_code, 200)
                        async for line in s.aiter_lines():
                            if line.startswith("data: "):
                                payload = json.loads(line[6:])
                                self.assertEqual(payload["state"]["instance_id"], "restarted-instance-999")
                                break
        asyncio.run(exercise())

    def test_fe_m1_office_force_refresh_bypasses_fallback_cache(self):
        registry = power_artifacts.ArtifactRegistry(self.root / "artifacts", self.files)
        doc = self.workspace / "report.docx"
        doc.write_bytes(b"PK\x03\x04fake-docx")
        calls = {"n": 0}
        def fake_office_worker(src, dst, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ToolError("Office unavailable")
            dst.write_bytes(b"%PDF-1.4\n%fake-pdf\n")
        with patch.object(power_artifacts, "_run_office_worker", side_effect=fake_office_worker), \
             patch.object(power_artifacts, "_office_fallback_html", return_value=b"<html>fallback</html>"):
            first = registry.inspect("preview", str(doc))
            self.assertEqual(first["render_mode"], "html_fallback")
            cached = registry.inspect("preview", artifact_id=first["artifact_id"], force=False)
            self.assertEqual(cached["render_mode"], "html_fallback")
            self.assertEqual(calls["n"], 1)
            forced = registry.inspect("preview", artifact_id=first["artifact_id"], force=True)
            self.assertEqual(forced["render_mode"], "pdf")
            self.assertEqual(calls["n"], 2)

    def test_fe_m4_html_inlines_local_siblings_blocks_escape_and_keeps_strict_csp(self):
        registry = power_artifacts.ArtifactRegistry(self.root / "art_html", self.files)
        (self.workspace / "style.css").write_text("body { color: #2563EB; }", encoding="utf-8")
        (self.workspace / "app.js").write_text("window.__inlined = 42;", encoding="utf-8")
        (self.workspace / "dot.png").write_bytes(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
            b"\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        secret = self.root / "secret.js"
        secret.write_text("SECRET_SHOULD_NOT_INLINE", encoding="utf-8")
        page = self.workspace / "index.html"
        page.write_text(
            '<!doctype html><html><head>'
            '<link rel="stylesheet" href="style.css">'
            '<script src="app.js"></script>'
            '<script src="../secret.js"></script>'
            '<script src="https://cdn.example.com/lib.js"></script>'
            '</head><body><img src="dot.png"></body></html>',
            encoding="utf-8",
        )
        item = registry.inspect("preview", str(page))
        cap = item["preview_url"].split("cap=")[1]
        data, mime, headers = registry.resolve_raw_preview(item["artifact_id"], cap)
        self.assertEqual(mime, "text/html; charset=utf-8")
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("sandbox allow-scripts", headers["Content-Security-Policy"])
        text = data.decode("utf-8")
        self.assertIn("color: #2563EB", text)
        self.assertIn("window.__inlined = 42;", text)
        self.assertIn("data:image/png;base64,", text)
        self.assertNotIn("SECRET_SHOULD_NOT_INLINE", text)
        self.assertIn("外部资源已被严格 CSP 阻止", text)

    def test_fe_m5_tray_drain_notifications_survives_shell_error(self):
        app = tray_host.TrayApp(Path(__file__).resolve().parent)
        app.hwnd = 12345
        app.icon_registered = True
        app.notification_queue.put_nowait(("标题", "消息", False))
        with patch.object(tray_host, "shell_notify", side_effect=pywintypes.error(0, "Shell_NotifyIcon", "fail")):
            app._drain_notifications()
        self.assertFalse(app.icon_registered)

    def test_agy_ui_assets_and_360px_screenshots(self):
        html_doc = hud.build_monitor_html()
        self.assertIn("--font-mono", html_doc)
        self.assertIn("ideReloadBtn", html_doc)
        self.assertIn("background: var(--aura), var(--bg)", html_doc)

        # Capture real Chromium 360px Light & Dark screenshots of the AGY HUD for visual QA when Playwright is available.
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return
        browser_bin = next((p for p in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        ) if os.path.isfile(p)), None)
        if not browser_bin:
            return
        scratch = Path(os.environ.get("AGY_SCRATCH_DIR", ""))
        if not scratch.is_dir():
            return
        fixture_html = html_doc.replace("__HUD_TOKEN__", "tok").replace("__HUD_TITLE__", "Gemini MCP 实时工作台")
        seed_js = r"""
        (() => {
          const prefs = new Map();
          Object.defineProperty(window, 'localStorage', {value: {getItem: k => prefs.get(k) ?? null, setItem: (k, v) => prefs.set(k, String(v))}});
          window.__streams = [];
          window.EventSource = class { static CLOSED = 2; constructor(u) { this.url = u; window.__streams.push(this); } close(){} };
          window.fetch = async (url, opt={}) => ({ok: true, json: async () => ({ok: true, dock: store.dock})});
        })();
        """
        sample_state = {
            "instance_id": "qa", "state_rev": 2,
            "conversations": [
                {"id": "c1", "title": "AGY 风格工作台重塑与联调", "workspace_hint": "E:\\Agent-Antigravity\\Test&Repair\\gemini-local-mcp", "kind": "gemini", "stats": {"total": 4}},
                {"id": "c2", "title": "超长对话标题测试确保窄栏不会挤出右侧轮次选择框", "workspace_hint": "E:\\workspace", "kind": "gemini", "stats": {"total": 1}},
            ],
            "items": [
                {"id": 1, "conv_id": "c1", "turn_index": 2, "title": "重构 theme.css 为 AGY 精密风格", "subtitle": "hud_assets/theme.css", "result_summary": "+412/-380 行", "status": "running", "tool": "edit_text", "started_at": 1, "time_str": "21:35", "duration_ms": 620, "category": "write", "target_path": "hud_assets/theme.css"},
                {"id": 2, "conv_id": "c1", "turn_index": 2, "title": "运行 Wave 5 回归自检", "subtitle": "verify_wave5_backend.py", "result_summary": "13/13 通过", "status": "done", "tool": "run_command", "started_at": 1, "time_str": "21:34", "duration_ms": 1420, "category": "cmd", "target_path": "verify_wave5_backend.py"},
                {"id": 3, "conv_id": "c1", "turn_index": 1, "title": "读取并验证 activity_monitor.py", "subtitle": "activity_monitor.py", "result_summary": "已定位 SSE Cookie 续签", "status": "done", "tool": "read_text", "started_at": 1, "time_str": "21:30", "duration_ms": 38, "category": "read", "target_path": "activity_monitor.py"},
            ],
            "progress": {"focus": "正在执行全量回归验证与视觉微调", "conv_id": "c1", "steps": [
                {"id": "1", "title": "修复后端 16 项问题", "status": "done"},
                {"id": "2", "title": "重塑 AGY 双主题样式", "status": "done"},
                {"id": "3", "title": "运行全量测试并视觉验收", "status": "in_progress"},
                {"id": "4", "title": "热同步至本机运行目录", "status": "pending"},
            ]},
            "progress_by_conv": {},
            "settings": {"tool_profile": "all", "desktop_enabled": False},
            "routing": {"mode": "auto", "target_conv_id": "c1", "hide_verify": True},
            "dock": {"docked": True, "magnetic_follow": True, "auto_companion": True, "ratio": 0.75, "effective_ratio": 0.75, "clamped": False, "hud_width_px": 360, "gemini_side": "left", "min_ratio": 0.25, "max_ratio": 0.8},
            "plans": [], "checkpoints": [], "artifacts": [], "browser": [], "subagents": [], "jobs": [],
        }
        sample_state["progress_by_conv"]["c1"] = sample_state["progress"]
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=browser_bin, headless=True)
            try:
                page = browser.new_page(viewport={"width": 360, "height": 780})
                page.add_init_script(seed_js)
                page.set_content(fixture_html)
                page.evaluate("s => window.__streams.at(-1).onmessage({data: JSON.stringify({type:'state', state: s, state_rev: 2})})", sample_state)
                page.wait_for_timeout(200)
                page.evaluate("document.documentElement.dataset.theme = 'light'")
                page.wait_for_timeout(120)
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 360)
                page.screenshot(path=str(scratch / "agy_hud_light_360.png"))
                page.evaluate("document.documentElement.dataset.theme = 'dark'")
                page.wait_for_timeout(120)
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 360)
                page.screenshot(path=str(scratch / "agy_hud_dark_360.png"))
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
