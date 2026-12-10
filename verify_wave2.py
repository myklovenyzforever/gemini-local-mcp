"""Offline Wave 2 regression suite. All fixtures live inside this checkout."""

import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastmcp.exceptions import ToolError

import activity_monitor as hud
import drive_files
import power_artifacts as artifacts
import power_checkpoints
import power_code_intel as intel
import power_dock as dock
import power_documents as documents
import power_subagents as agents
import power_tools
import server
from verify_local import _document_fixtures, _pdf_fixture, _png_fixture


ROOT = Path(__file__).resolve().parent


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT)))
        self.enterContext(patch.object(tempfile, "tempdir", str(self.root)))
        self.enterContext(patch.dict(os.environ, {key: str(self.root) for key in ("TMP", "TEMP", "TMPDIR")}))
        self.work = self.root / "workspace"
        self.work.mkdir()
        self.files = drive_files.ScopedFiles(self.work)


class DockTests(Fixture):
    def setUp(self):
        super().setUp()
        self.manager = dock.WindowDockManager()
        self.addCleanup(self.manager.close)
        self.gemini = 10
        self.zoomed = set()
        self.windows = {10: ("Gemini", "gemini.exe"), 20: (self.manager.hud_title, "chrome.exe")}
        self.rects = {10: (-950, 0, -50, 700), 20: (0, 0, 1000, 800)}
        self.moves = []

        def move(hwnd, _, x, y, w, h, flags):
            if not flags & dock.win32con.SWP_NOMOVE:
                self.rects[hwnd] = (x, y, x + w, y + h)
                self.moves.append(hwnd)

        api = SimpleNamespace(IsIconic=lambda _: False, GetWindowText=lambda hwnd: self.windows[hwnd][0],
                              GetWindowRect=self.rects.__getitem__, SetWindowPos=move, GetForegroundWindow=lambda: 10,
                              ShowWindow=lambda hwnd, _: self.zoomed.discard(hwnd))
        self.area = Mock(side_effect=lambda hwnd: (-1000, 20, 0, 820) if hwnd == 10 else (0, 0, 1920, 1080))
        self.enterContext(patch.multiple(dock, find_gemini_window=lambda: self.gemini, find_gemini_executable=lambda: None,
                                         _top_level_windows=lambda: list(self.windows), win32gui=api, _work_area=self.area,
                                         _available_window=self.windows.__contains__, _is_zoomed=self.zoomed.__contains__,
                                         _window_exe=lambda hwnd: self.windows[hwnd][1], _visible_window_rect=lambda _, r: r))
        self.enterContext(patch.object(self.manager, "_ensure_watcher_locked"))

    def test_secondary_monitor_clamp_pause_and_resume(self):
        self.manager.enable_companion_monitor()
        with patch.object(self.manager._closed, "wait", return_value=False):
            self.manager._watch_companion()
        state = self.manager.snapshot()
        self.assertEqual((state["ratio"], state["effective_ratio"], state["hud_width_px"], state["clamped"]),
                         (.75, .64, 360, True))
        self.assertEqual(self.rects, {10: (-1000, 20, -360, 820), 20: (-360, 20, 0, 820)})
        self.assertTrue(all(c.args == (10,) for c in self.area.call_args_list))
        for reason in ("maximized", "geometry_changed"):
            if reason == "maximized":
                self.zoomed.add(10)
            else:
                self.rects[20] = (0, 0, 500, 500)
            self.moves.clear()
            self.manager._watch_pair((10, 20), .75, "left")
            self.manager._watch_pair((10, 20), .75, "left")
            state = self.manager.snapshot()
            self.assertTrue(state["follow_paused"])
            self.assertEqual(state["follow_paused_reason"], reason)
            self.assertEqual(self.moves, [])
            self.assertFalse(self.manager.act("resume_follow")["follow_paused"])
            self.assertEqual(self.moves, [10, 20])
        self.gemini = None
        self.assertEqual(self.manager.snapshot()["hud_width_px"], 480)

    def test_titlebar_identity_and_ambiguity(self):
        title = self.manager.hud_title
        self.windows.update({10: (title, "gemini.exe"), 21: (title, "code.exe"),
                             22: (dock.HUD_TITLE, "chrome.exe"), 20: ("(3) " + title + " - Edge", "msedge.exe")})
        with patch.object(dock, "_set_dwm_attribute", side_effect=lambda _, attr, value: attr != 20) as dwm:
            reply = asyncio.run(hud._monitor_action(SimpleNamespace(dock=self.manager), "/api/dock",
                                                    {"action": "set_theme", "dark": True}))
            self.assertTrue(reply["dock"]["theme_applied"])
            self.assertEqual([c.args for c in dwm.call_args_list], [(20, 20, 1), (20, 19, 1), (20, 35, 0x141313)])
            self.manager.apply_hud_titlebar_theme(False)
            self.assertEqual(dwm.call_args.args, (20, 35, 0xffffff))
            self.windows[23] = (title, "chrome.exe")
            dwm.reset_mock()
            with self.assertRaises(ToolError):
                self.manager.apply_hud_titlebar_theme(True)
            with self.assertRaises(ToolError):
                self.manager.snap()
            dwm.assert_not_called()
            self.assertFalse(self.moves)
            del self.windows[20], self.windows[23]
            self.assertFalse(self.manager.apply_hud_titlebar_theme(True))
            dwm.assert_not_called()

    def test_cold_launch_backoff_single_flight_late_hud_and_close(self):
        del self.windows[20]
        self.manager.enable_companion_monitor()
        proc = Mock()
        proc.poll.return_value = None
        elapsed = [0.0]
        with patch.object(dock.time, "monotonic", side_effect=lambda: elapsed[0]), \
                patch.object(dock, "_find_hud_browser", return_value=Path("browser.exe")), \
                patch.object(self.manager._closed, "wait", return_value=False), \
                patch.object(self.manager, "_wait_for_window", return_value=None), \
                patch.object(self.manager, "_launch", return_value=proc) as launch:
            self.manager._watch_companion()
            elapsed[0] += 60
            self.manager._watch_companion()
            self.assertEqual(launch.call_count, 1)  # Prior launch is still in flight.
            proc.poll.return_value = 1
            self.manager._watch_companion()
            self.manager._watch_companion()
            self.assertEqual(launch.call_count, 2)
            for _ in range(5):
                elapsed[0] += 60
                self.manager._watch_companion()
            self.assertEqual(launch.call_count, len(dock.COMPANION_BACKOFF))
            self.windows[20] = (self.manager.hud_title, "chrome.exe")
            self.manager._watch_companion()
            self.assertTrue(self.manager.snapshot()["docked"])
            del self.windows[20]
            self.manager._watch_pair((10, 20), .75, "left")
            self.manager._watch_companion()
            self.assertEqual(launch.call_count, len(dock.COMPANION_BACKOFF))


class ArtifactTests(Fixture):
    def setUp(self):
        super().setUp()
        self.events = []
        self.registry = artifacts.ArtifactRegistry(self.root / "state", self.files,
                                                  lambda kind, item: self.events.append(kind))

    def test_same_content_links_static_and_interactive_sandbox(self):
        for suffix in (".md", ".svg", ".txt", ".mmd", ".tex", ".html"):
            with self.subTest(suffix=suffix):
                path = self.work / ("sample" + suffix)
                path.write_text("preview", encoding="utf-8")
                first = self.registry.register_path(path)
                again = self.registry.inspect("preview", str(path))
                self.assertEqual((first["version"], first["preview_url"]), (again["version"], again["preview_url"]))
                cap = first["preview_url"].split("cap=")[1]
                _, _, headers = self.registry.resolve_raw_preview(first["artifact_id"], cap)
                csp = headers["Content-Security-Policy"]
                self.assertIn("sandbox allow-scripts" if suffix == ".html" else "script-src 'none'", csp)
                self.assertNotIn("allow-same-origin", csp)
                path.write_text("updated", encoding="utf-8")
                new = self.registry.register_path(path)
                self.assertEqual(new["version"], first["version"] + 1)
                with self.assertRaises(ToolError):
                    self.registry.resolve_raw_preview(first["artifact_id"], cap)
                with patch.multiple(artifacts, TEXT_PREVIEW_LIMIT=2, RAW_PREVIEW_LIMIT=2), self.assertRaises(ToolError):
                    self.registry.resolve_raw_preview(new["artifact_id"], new["preview_url"].split("cap=")[1])
        self.assertNotIn("cap=", json.dumps(self.registry.inspect("list")))
        self.assertTrue(all("preview_url" in item for item in self.registry.snapshot()))

    def test_slow_conversion_outside_lock_and_single_flight(self):
        entered, release = threading.Event(), threading.Event()
        path = self.work / "report.docx"
        path.write_bytes(b"document")

        def slow(source, output, timeout):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Registry state retrieval blocked on Office")
            output.write_bytes(b"%PDF-fixture")

        with patch.object(artifacts, "_run_office_worker", side_effect=slow) as worker, ThreadPoolExecutor(5) as pool:
            item = self.registry.register_path(path)
            worker.assert_not_called()
            hub = SimpleNamespace(runtime=SimpleNamespace(artifacts=self.registry))
            future = pool.submit(self.registry.inspect, "preview", str(path))
            self.assertTrue(entered.wait(2))
            visible = pool.submit(asyncio.run, hud._monitor_action(hub, "/api/artifacts/preview", {"artifact_id": item["artifact_id"]}))
            try:
                state = pool.submit(self.registry.inspect, "list").result(timeout=1)
                self.assertEqual(state["artifacts"][0]["render_mode"], "pending")
                self.assertEqual(self.events, ["artifact", "artifact_focus"])
            finally:
                release.set()
            self.assertEqual(future.result()["render_mode"], "pdf")
            self.assertEqual(visible.result()["artifact"]["render_mode"], "pdf")
            self.assertEqual(self.events, ["artifact", "artifact_focus", "artifact_ready"])
            worker.assert_called_once()

    def test_stale_office_version_and_fallback(self):
        entered, release = threading.Event(), threading.Event()
        _document_fixtures(self.work, _png_fixture())
        path = self.work / "report.docx"
        def old_worker(source, output, _):
            entered.set()
            release.wait(3)
            output.write_bytes(b"%PDF-old")
        with patch.object(artifacts, "_run_office_worker", side_effect=old_worker), ThreadPoolExecutor(2) as pool:
            old = pool.submit(self.registry.inspect, "preview", str(path))
            self.assertTrue(entered.wait(2))
            with path.open("ab") as stream:
                stream.write(b" ")
            new = self.registry.register_path(path)
            release.set()
            with self.assertRaisesRegex(ToolError, "updated"):
                old.result()
        self.assertNotIn("artifact_ready", self.events)
        with patch.object(artifacts, "_run_office_worker", side_effect=ToolError("Office unavailable")):
            result = self.registry.inspect("preview", artifact_id=new["artifact_id"], focus=False)
            data, _, headers = self.registry.resolve_raw_preview(new["artifact_id"], new["preview_url"].split("cap=")[1])
        self.assertEqual(result["render_mode"], "html_fallback")
        self.assertIn(b"<!doctype html>", data)
        self.assertIn("script-src 'none'", headers["Content-Security-Policy"])

    def test_drawer_events_and_hidden_preview_in_hud_script(self):
        script = hud.MONITOR_HTML.split("<script>", 1)[1].split("</script>", 1)[0]
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node is required for the offline HUD script check")
        subprocess.run([node, "--check", "-"], input=script.encode(), check=True)
        script = script.split("const mainView = new HudView", 1)[0]
        driver = """
const assert = require('node:assert/strict');
const a = {artifact_id: 'sample', version: 1, kind: 'office', render_mode: 'pending'};
store.inspectorOpen = false;
applyRuntimeEvent({type: 'artifact', artifact: a});
assert.equal(store.inspectorOpen, false);
applyRuntimeEvent({type: 'artifact_focus', artifact: a});
assert.equal(store.inspectorOpen, true);
store.inspectorOpen = false;
applyRuntimeEvent({type: 'artifact_ready', artifact: {...a, render_mode: 'pdf'}});
assert.equal(store.inspectorOpen, false);
store.artifacts = [a];
HudView.prototype.prepareSelectedArtifact.call({}).catch(e => { console.error(e); process.exitCode=1; });
"""
        prelude = "const window={innerWidth:1280}; const document={title:'HUD',querySelector:()=>({content:''})};"
        subprocess.run([node, "-"], input=(prelude + script + driver).encode(), check=True)


class SearchAndDocumentTests(Fixture):
    def test_stream_search_budgets_and_child_reaping(self):
        a = self.work / "a.txt"
        a.write_bytes(b"selected\n" * 100)
        popen = subprocess.Popen
        children = []
        child_code = "import os,sys,time;sys.stdout.buffer.write(os.fsencode(sys.argv[1])+bytes([0]));sys.stdout.flush();time.sleep(20)"

        def start(_, **options):
            child = popen([sys.executable, "-I", "-B", "-c", child_code, str(a)], **options)
            children.append(child)
            return child

        for reason, limits, query in (
            ("max_matches", {}, "selected"), ("max_files", {"SEARCH_MAX_FILES": 1}, "absent"),
            ("max_bytes", {"SEARCH_MAX_BYTES": 250}, "absent"), ("timeout", {"SEARCH_TIMEOUT_SEC": .3}, "absent"),
        ):
            with self.subTest(reason=reason), patch.multiple(drive_files, **limits) if limits else patch.object(
                    drive_files, "SEARCH_MAX_FILES", 100), patch.object(self.files, "_find_ripgrep", return_value="rg"), \
                    patch.object(drive_files.subprocess, "Popen", side_effect=start), \
                    patch.object(drive_files.os, "walk", side_effect=AssertionError("rescanned the directory")):
                result = self.files.search_text(query, max_matches=1)
                self.assertEqual(result["engine"], "ripgrep")
                self.assertTrue(result["truncated"])
                self.assertEqual(result["budget_reason"], reason)
                self.assertIsNotNone(children[-1].poll())
        with patch.object(self.files, "_find_ripgrep", return_value=None):
            self.assertEqual(self.files.search_text("selected", max_matches=1)["matches"][0]["line"], 1)

    def test_local_reference_context(self):
        path = self.work / "source.py"
        prefix = b"# previous\n" * 250_000
        path.write_bytes(prefix + b"symbol = 1\n# next\n" + b"# later\n" * 250_000)
        class Measured(io.BytesIO):
            consumed = 0
            def read(self, size=-1):
                data = super().read(size)
                self.consumed += len(data)
                return data
            def readline(self, size=-1):
                data = super().readline(size)
                self.consumed += len(data)
                return data
        stream = Measured(path.read_bytes())
        @contextmanager
        def opened(_):
            yield stream
        hits = [{"_target": path, "_offset": len(prefix), "line": 250001}]
        with patch.object(self.files, "open_checked", opened), patch.object(intel, "_search", return_value=hits):
            result = intel.code_intel(self.files, "references", symbol="symbol")
        self.assertEqual(result["references"][0]["context"], ["250000: # previous", "250001: symbol = 1", "250002: # next"])
        self.assertLess(stream.consumed, 9000)

    def test_diagnostic_statuses(self):
        (self.work / "a.ts").touch()
        ruff = b'[{"filename":"a.ts","location":{"row":1,"column":2},"message":"unused"}]'
        pyright = b'{"generalDiagnostics":[{"file":"a.ts","message":"type","severity":"error"}]}'
        for (code, ruff_out, right_out, tsc_out), statuses in (
            ((0, b"[]", b'{"generalDiagnostics":[]}', b""), ["passed"] * 3),
            ((1, ruff, pyright, b"a.ts(1,2): error TS1234: type\n"), ["findings"] * 3),
            ((2, b"[]", b"{}", b""), ["tool_failed"] * 3),
            ((0, b"{", b'{"generalDiagnostics":{}}', b"garbled"), ["tool_failed"] * 3),
            ((2, b"[]", b"{}", b"a.ts(1,2): error TS1234: type\n"), ["tool_failed", "tool_failed", "findings"]),
        ):
            with self.subTest(code=code, statuses=statuses), patch.object(intel.shutil, "which", side_effect=lambda name: name), \
                    patch.object(intel, "_tsc_executable", return_value=["tsc"]), \
                    patch.object(intel, "_run_limited", side_effect=[(code, output, b"") for output in (ruff_out, right_out, tsc_out)]):
                result = intel.code_intel(self.files, "diagnostics", path="a.ts")
                self.assertEqual(list(result["tool_statuses"].values()), statuses)
                self.assertEqual(len(result["tool_errors"]), statuses.count("tool_failed"))
        with patch.object(intel.shutil, "which", return_value=None), patch.object(intel, "_tsc_executable", return_value=None):
            self.assertEqual(set(intel.code_intel(self.files, "diagnostics", path="a.ts")["tool_statuses"].values()), {"unavailable"})

    def test_delimited_streaming_and_cursors(self):
        for suffix, delimiter, encoding in (("csv", ",", "utf-8-sig"), ("tsv", "\t", "gb18030")):
            path = self.work / ("data." + suffix)
            path.write_text((f'中文{delimiter}"two\nlines"\n' * 30000), encoding=encoding, newline="\n")
            with patch.object(documents, "CSV_BYTE_BUDGET", 16384):
                first = documents.read_document(path, None, 1, 1, 15, 3)
                second = documents.read_document(path, None, 1, 1, first["next_row"], 2)
            self.assertEqual(first["rows"], [["中文", "two\nlines"]] * 3)
            self.assertEqual((first["next_row"], second["next_row"], second["truncated"]), (18, 20, True))
            last = documents.read_document(path, None, 1, 1, 30000, 1)
            self.assertEqual((last["next_row"], last["total_rows"]), (None, 30000))
            with patch.object(documents, "CSV_BYTE_BUDGET", 128):
                limited = documents.read_document(path, None, 1, 1, 1, 300)
            self.assertEqual(limited["budget_reason"], "csv_bytes")
            self.assertGreater(limited["next_row"], 1)

    def test_xlsx_streaming_shared_strings_and_sheet_budgets(self):
        _document_fixtures(self.work, _png_fixture())
        path = self.work / "large.xlsx"
        with zipfile.ZipFile(self.work / "data.xlsx") as template, zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as out:
            for name in template.namelist():
                if name.endswith("data.xml"):
                    out.writestr(name, "<worksheet><sheetData>" + "".join(
                        f'<row r="{i}"><c t="s"><v>{int(i > 8)}</v></c></row>' for i in range(1, 30001)
                    ) + "</sheetData></worksheet>")
                elif name.endswith("sharedStrings.xml"):
                    out.writestr(name, "<sst><si><t>A</t></si><si><t>" + "B" * 30000 + "</t></si></sst>")
                else:
                    out.writestr(name, template.read(name))
        with patch.multiple(documents, SHEET_XML_BUDGET=4096, SHARED_XML_BUDGET=1024):
            first = documents.read_document(path, None, 1, 1, 3, 4)
            self.assertEqual((first["rows"], first["next_row"]), ([["A"]] * 4, 7))
            second = documents.read_document(path, None, 1, 1, first["next_row"], 5)
            self.assertEqual((second["rows"], second["next_row"], second["budget_reason"]), ([["A"]] * 2, 9, "shared_string_bytes"))
        with patch.object(documents, "SHEET_XML_BUDGET", 256):
            limited = documents.read_document(path, None, 1, 1, 1, 300)
            self.assertEqual(limited["budget_reason"], "sheet_bytes")
            self.assertGreater(limited["next_row"], 1)
        tail = documents.read_document(path, None, 1, 1, 30000, 1)
        self.assertIsNone(tail["next_row"])
        self.assertEqual(tail["total_rows"], 30000)

    def test_pdf_page_and_character_cursors(self):
        from pypdf import PdfReader, PdfWriter
        fixture = self.work / "two.pdf"
        _pdf_fixture(fixture)
        large = self.work / "many.pdf"
        with fixture.open("rb") as source, PdfWriter() as writer:
            pages = PdfReader(source).pages
            for i in range(84):
                writer.add_page(pages[i % 2])
            writer.write(large)
        first = documents.read_document(large, None, 1, 84, 1, 1)
        self.assertEqual((len(first["pages"]), first["next_page"]), (40, 41))
        with patch.object(documents, "PDF_TEXT_LIMIT", 16):
            page = documents.read_document(large, None, 41, 84, 1, 1)
            self.assertEqual((page["pages"][0]["text"], page["next_page"]), ("First page", 42))
            last = documents.read_document(large, None, 84, 84, 1, 1)
            self.assertFalse(last["truncated"])
            self.assertIsNone(last["next_page"])


class WorktreeTests(Fixture):
    def setUp(self):
        super().setUp()
        # Copy existing local history into an isolated fixture. No commits or network operations.
        subprocess.run(["git", "-c", "core.autocrlf=true", "clone", "-q", "--local", "--no-hardlinks",
                        "--single-branch", "--no-tags", str(ROOT), str(self.work)], check=True,
                       env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        self.manager = agents.SubagentManager(self.root / "state", self.files)
        self.addCleanup(self.manager.shutdown)
        self.source = self.work / "pilot/hello.py"
        self.deleted = self.work / "requirements.txt"
        self.original = self.source.read_bytes()
        self.deletion_original = self.deleted.read_bytes()

    def finish_job(self, exit_code=0):
        program = ("from pathlib import Path\n"
                   "Path('pilot/hello.py').write_text('updated', encoding='utf-8')\n"
                   "Path('requirements.txt').unlink()\n"
                   "Path('from-agent.txt').write_bytes(b'new')\n"
                   f"raise SystemExit({exit_code})")
        with patch.object(agents, "build_command", return_value=[sys.executable, "-I", "-B", "-c", program]):
            job = self.manager.dispatch(prompt="fixture", cwd=str(self.work), mode="worktree_code")
        key = job["subagent_id"]
        self.assertEqual(self.manager.status(key, wait_seconds=15)["exit_code"], exit_code)
        return key

    def test_review_apply_single_checkpoint_and_restore(self):
        key = self.finish_job()
        review = self.manager.dispatch("review_worktree", subagent_id=key)
        self.assertEqual({f["status"] for f in review["files"]}, {"created", "modified", "deleted"})
        self.assertTrue(all(f["diff"] for f in review["files"]))
        self.assertEqual(self.source.read_bytes(), self.original)
        entered, release = threading.Event(), threading.Event()
        commit = self.manager._commit_worktree
        def slow(staged):
            entered.set()
            self.assertTrue(release.wait(4))
            return commit(staged)
        with patch.object(self.manager, "_commit_worktree", side_effect=slow), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(self.manager.dispatch, "apply_worktree", subagent_id=key)
            try:
                self.assertTrue(entered.wait(3))
                for action in ("apply_worktree", "discard_worktree"):
                    with self.assertRaisesRegex(ToolError, "already"):
                        self.manager.dispatch(action, subagent_id=key)
            finally:
                release.set()
            result = pending.result()
        self.assertTrue(result["worktree_cleaned"])
        self.assertEqual(result["checkpoint"]["recoverable"], "full")
        self.assertTrue(self.manager.apply_worktree(key)["already_applied"])
        checkpoints = self.manager.checkpoints
        self.assertEqual(checkpoints.inspect()["count"], 1)
        self.assertEqual(checkpoints.inspect()["snapshots"][0]["file_count"], 3)
        self.assertEqual(self.source.read_bytes(), b"updated")
        self.assertFalse(self.deleted.exists())
        with patch.object(power_checkpoints, "send2trash", side_effect=lambda p: Path(p).unlink()):
            checkpoints.revert(result["checkpoint_id"])
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.deleted.read_bytes(), self.deletion_original)
        self.assertFalse((self.work / "from-agent.txt").exists())

    def test_failed_exit_finished_cancel_owner_only_discard(self):
        key = self.finish_job(3)
        record = self.manager._agents[key]
        tree = record.worktree
        self.assertEqual(self.manager.review_worktree(key)["status"], "failed")
        with self.assertRaisesRegex(ToolError, "exit code 0"):
            self.manager.apply_worktree(key)
        self.assertTrue(self.manager.cancel(key)["already_finished"])
        self.assertFalse(record.cancelled)
        self.assertTrue(tree.exists())
        marker = tree.parent / ".owner"
        owner = marker.read_text(encoding="ascii")
        marker.write_text("other instance", encoding="ascii")
        with self.assertRaisesRegex(ToolError, "ownership"):
            self.manager.discard_worktree(key)
        self.assertFalse(self.manager._cleanup_worktree_path(self.work, self.work))
        self.assertTrue(tree.is_dir())
        marker.write_text(owner, encoding="ascii")
        self.assertTrue(self.manager.dispatch("discard_worktree", subagent_id=key)["discarded"])
        self.assertTrue(self.manager.discard_worktree(key)["worktree_cleaned"])
        self.assertFalse(tree.parent.exists())
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_sha_recheck_memory_budget_and_snapshot_failure_rollback(self):
        key = self.finish_job()
        with patch.object(agents, "_MAX_WORKTREE_BYTES", len(self.original) - 1), self.assertRaisesRegex(ToolError, "budget"):
            self.manager.apply_worktree(key)
        self.manager.review_worktree(key)
        tree_file = self.manager._agents[key].worktree / "pilot/hello.py"
        tree_file.write_bytes(b"later")
        with self.assertRaisesRegex(ToolError, "SHA-256"):
            self.manager.apply_worktree(key)
        self.manager.review_worktree(key)
        stage = self.manager._stage_worktree
        def edit_after_staging(record):
            staged = stage(record)
            self.source.write_bytes(b"external editor")
            return staged
        with patch.object(self.manager, "_stage_worktree", side_effect=edit_after_staging), self.assertRaisesRegex(ToolError, "SHA-256"):
            self.manager.apply_worktree(key)
        self.assertEqual(self.source.read_bytes(), b"external editor")
        self.source.write_bytes(self.original)
        with patch.object(self.manager.checkpoints, "record_mutation", side_effect=ToolError("fixture storage full")), \
                self.assertRaisesRegex(ToolError, "storage full"):
            self.manager.apply_worktree(key)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.deleted.read_bytes(), self.deletion_original)
        self.assertFalse((self.work / "from-agent.txt").exists())
        self.assertFalse(self.manager.status(key)["applied"])
        self.assertEqual(self.manager.checkpoints.inspect()["count"], 0)


class ProfileTests(Fixture):
    def create_server(self, science=False):
        with patch("power_science.has_science_software", return_value={"available": science}):
            app = server.create_server(None, self.work, storage_dir=self.root / "state")
        self.addCleanup(app._power_runtime.shutdown)
        return app

    def test_four_registries_science_and_routes(self):
        for science in (False, True):
            app = self.create_server(science)
            for profile, (total, reads) in {"all": (53, 31), "coding": (43, 26),
                                            "office_research": (31, 18), "automation": (29, 19)}.items():
                app._power_runtime.apply_settings({"tool_profile": profile})
                extra = science and profile in {"office_research", "all"}
                self.assertEqual(asyncio.run(power_tools.tool_inventory_counts(app)), {"tools": total + extra, "read_only": reads})
                names = {t.name for t in asyncio.run(app.list_tools())}
                self.assertTrue({"checkpoint_inspect", "checkpoint_revert"}.issubset(names))
                self.assertEqual("science_connector" in names, extra)
                if profile == "automation":
                    self.assertIsNone(asyncio.run(app.get_tool("apply_change_plan")))
        table = power_tools.TOOL_ROUTING_TABLE
        self.assertIn(table, app.instructions)
        for name, args in (("deep_code_review", {}), ("autonomous_bugfix", {"issue": "fixture"}),
                           ("deliverable_report", {"topic": "fixture"})):
            rendered = asyncio.run(app.render_prompt(name, args))
            self.assertIn(table, rendered.messages[0].content.text)
        for filename in ("SKILL.md", "TOOLS-CHEATSHEET.md"):
            self.assertIn(table, (ROOT / "gemini-skill" / filename).read_text(encoding="utf-8"))

    def test_failed_preference_commit_during_parallel_read_and_restart(self):
        app = self.create_server()
        runtime = app._power_runtime
        runtime.apply_settings({"tool_profile": "coding"})
        settings = self.root / "state/hud-settings.json"
        before = settings.read_bytes()
        entered, release = threading.Event(), threading.Event()
        replace = os.replace
        def fail_settings(source, destination):
            if Path(destination) == settings:
                entered.set()
                self.assertTrue(release.wait(3))
                raise OSError("fixture write failed")
            return replace(source, destination)
        with patch.object(power_tools.os, "replace", side_effect=fail_settings), ThreadPoolExecutor(2) as pool:
            updating = pool.submit(runtime.apply_settings, {"tool_profile": "automation", "desktop_enabled": True})
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(asyncio.run(power_tools.tool_inventory_counts(app))["tools"], 43)
            finally:
                release.set()
            with self.assertRaisesRegex(ToolError, "save"):
                updating.result()
        self.assertEqual(settings.read_bytes(), before)
        self.assertEqual(runtime.get_settings()["tool_profile"], "coding")
        self.assertFalse(runtime.get_settings()["desktop_enabled"])
        restarted = self.create_server()
        self.assertEqual(asyncio.run(power_tools.tool_inventory_counts(restarted))["tools"], 43)


if __name__ == "__main__":
    unittest.main(verbosity=2)
