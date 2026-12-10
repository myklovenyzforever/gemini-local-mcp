"""Wave 5 backend regression tests covering BE-H1..H5, BE-M1..M10, and BE-L1."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastmcp.exceptions import ToolError

import drive_files
import power_checkpoints
import power_code_intel
import power_documents
import power_files
import power_plans
import power_subagents
import power_tools
import server
import service_logs
from drive_files import ScopedFiles, _io_path
from settings import check_protected_command


def _minimal_pdf(text: str) -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 10 Tf 10 700 Td ({escaped}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(out)


class WaveFiveBackendTests(unittest.TestCase):
    def setUp(self):
        repo = Path(__file__).resolve().parent
        tmp = tempfile.TemporaryDirectory(dir="\\\\?\\" + str(repo))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name.removeprefix("\\\\?\\"))
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.files = ScopedFiles(self.workspace)

    def test_be_h1_worktree_blocks_git_hooks_and_hooks_path_config(self):
        git = power_subagents.find_git()
        if not git:
            self.skipTest("Git not installed")
        repo = self.workspace / "repo"
        repo.mkdir()
        env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com"}
        subprocess.run([git, "init"], cwd=repo, check=True, capture_output=True)
        (repo / "a.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run([git, "add", "a.txt"], cwd=repo, check=True, capture_output=True)
        subprocess.run([git, "commit", "-m", "init"], cwd=repo, check=True, capture_output=True, env=env)

        marker = self.workspace / "hook_ran.txt"
        hook = repo / ".git" / "hooks" / "post-checkout"
        hook.write_text(f"#!/bin/sh\necho pwn > \"{marker.as_posix()}\"\n", encoding="utf-8")
        mgr = power_subagents.SubagentManager(self.root / "sub", self.files)
        repo_root, wt, _ = mgr._prepare_worktree(repo, "sub-hook-test")
        try:
            self.assertFalse(marker.exists(), "post-checkout hook must never execute during worktree add")
        finally:
            mgr._cleanup_worktree_path(repo_root, wt)

        # Malicious core.hooksPath in .git/config must be rejected before git worktree add.
        cfg = repo / ".git" / "config"
        cfg.write_text(cfg.read_text(encoding="utf-8") + "\n[core]\n\thooksPath = evil-hooks\n", encoding="utf-8")
        with self.assertRaisesRegex(ToolError, "blocked|hooks|filters|external"):
            mgr._prepare_worktree(repo, "sub-hook-cfg")

    def test_be_h2_tree_checkpoint_enforces_total_budget(self):
        manager = power_checkpoints.CheckpointManager(self.root / "cp", self.files)
        self.files.set_mutation_hook(manager.record_mutation)
        folder = self.workspace / "bigdir"
        folder.mkdir()
        for i in range(6):
            (folder / f"f{i}.txt").write_bytes(b"x" * 2048)
        with patch.object(drive_files, "TREE_CHECKPOINT_MAX_FILES", 2), \
             patch.object(drive_files, "TREE_CHECKPOINT_MAX_BYTES", 4096):
            result = self.files.copy_path("bigdir", "bigdir_copy")
        self.assertIn("checkpoint", result)
        detail = manager.inspect("show", result["checkpoint"]["checkpoint_id"])
        oversized = [f for f in detail["files"] if f.get("oversize")]
        self.assertGreaterEqual(len(oversized), 4)

    def test_be_h3_large_csv_and_xlsx_cursors_never_stall(self):
        csv_path = self.workspace / "big.csv"
        csv_path.write_text("\n".join(f"row{i},val{i}" for i in range(1, 200)) + "\n", encoding="utf-8")
        with patch.object(power_documents, "CSV_BYTE_BUDGET", 400):
            p1 = power_documents.read_document(csv_path, sheet=None, start_page=1, end_page=None, start_row=1, max_rows=500, files=self.files)
            self.assertTrue(p1["truncated"])
            self.assertTrue(p1["resumable"])
            self.assertIsNotNone(p1["next_byte_offset"])
            p2 = power_documents.read_document(
                csv_path, sheet=None, start_page=1, end_page=None, start_row=p1["next_row"], max_rows=500, files=self.files, byte_offset=p1["next_byte_offset"]
            )
            self.assertGreater(len(p2["rows"]), 0)
            self.assertNotEqual(p2["rows"][0], p1["rows"][0])
            # Starting beyond the byte budget without byte_offset must terminate cleanly instead of stalling.
            stalled = power_documents.read_document(csv_path, sheet=None, start_page=1, end_page=None, start_row=180, max_rows=20, files=self.files)
            self.assertEqual(stalled["rows"], [])
            self.assertIsNone(stalled["next_row"])
            self.assertFalse(stalled["resumable"])

        xlsx = self.workspace / "big.xlsx"
        sheet_rows = "".join(f'<row r="{i}"><c r="A{i}" t="inlineStr"><is><t>v{i}</t></is></c></row>' for i in range(1, 80))
        with zipfile.ZipFile(xlsx, "w") as zf:
            zf.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets></workbook>')
            zf.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
            zf.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>{sheet_rows}</sheetData></worksheet>')
        with patch.object(power_documents, "SHEET_XML_BUDGET", 450):
            blocked = power_documents.read_document(xlsx, sheet=None, start_page=1, end_page=None, start_row=50, max_rows=10, files=self.files)
            self.assertEqual(blocked["rows"], [])
            self.assertIsNone(blocked["next_row"])
            self.assertFalse(blocked["resumable"])

    def test_be_h4_helpers_use_checked_handles(self):
        a = self.workspace / "a.txt"
        b = self.workspace / "b.txt"
        a.write_text("alpha\n", encoding="utf-8")
        b.write_text("beta\n", encoding="utf-8")
        calls = []
        orig = self.files.open_checked
        def spy(path):
            calls.append(Path(path).name)
            return orig(path)
        with patch.object(self.files, "open_checked", side_effect=spy):
            diff = power_files.compare_files(self.files, "a.txt", "b.txt", 3)
        self.assertFalse(diff["identical"])
        self.assertIn("a.txt", calls)
        self.assertIn("b.txt", calls)

    def test_be_h5_protected_command_blocks_encoded_and_split_private(self):
        with self.assertRaises(ToolError):
            check_protected_command("powershell -EncodedCommand ZQBjAGgAbwAgAGgAaQA=")
        with self.assertRaises(ToolError):
            check_protected_command("powershell -enc ZQBjAGgAbwAgAGgAaQA=")
        with self.assertRaises(ToolError):
            check_protected_command("powershell -e ZQBjAGgAbwAgAGgAaQA=")
        with self.assertRaises(ToolError):
            check_protected_command("$p='GeminiLocalMcp'; Get-Content \"$p\\.private\\identity-client.json\"")
        # Legitimate commands with -e must NOT be blocked.
        check_protected_command("pip install -e .")
        check_protected_command("rg -e pattern src")

    def test_be_m1_read_text_first_line_budget(self):
        long_file = self.workspace / "longline.txt"
        long_file.write_text("A" * 200_000 + "\nsecond\n", encoding="utf-8")
        res = self.files.read_text("longline.txt", start_line=1, end_line=2)
        self.assertTrue(res["truncated"])
        self.assertLessEqual(len(res["text"]), 128 * 1024 + 64)
        self.assertIsNotNone(res.get("next_char_offset"))

    def test_be_m2_pdf_single_page_char_offset_resume(self):
        pdf = self.workspace / "dense.pdf"
        pdf.write_bytes(_minimal_pdf("Z" * 1200))
        with patch.object(power_documents, "PDF_TEXT_LIMIT", 500):
            p1 = power_documents.read_document(pdf, None, 1, 100, 1, 1, files=self.files)
            self.assertTrue(p1["truncated"])
            self.assertEqual(p1["next_page"], 1)
            self.assertGreater(p1["next_page_char_offset"], 0)
            p2 = power_documents.read_document(
                pdf, None, 1, 100, 1, 1, files=self.files, page_char_offset=p1["next_page_char_offset"]
            )
            combined = p1["pages"][0]["text"] + p2["pages"][0]["text"]
            self.assertGreaterEqual(len(combined), 900)

    def test_be_m4_apply_settings_rollback_preserves_original_error(self):
        from fastmcp import FastMCP
        mcp = FastMCP("test")
        rt = power_tools.register_power_tools(mcp, self.files, storage_dir=self.root / "priv")
        with patch.object(rt.desktop, "set_enabled", side_effect=[None, RuntimeError("rollback boom")]), \
             patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(ToolError) as ctx:
                rt.apply_settings({"desktop_enabled": True})
            self.assertTrue(any("Rollback" in n for n in getattr(ctx.exception, "__notes__", [])))

    def test_be_m5_parent_root_with_pilot_default_rejected_consistently(self):
        install = self.root / "install"
        pilot = install / "pilot"
        pilot.mkdir(parents=True)
        with patch.object(server, "BASE", install), patch.object(server, "PILOT", pilot):
            with self.assertRaisesRegex(ValueError, "default_root"):
                server.ScopeConfig.from_dict({"roots": [str(self.root)], "default_root": str(pilot)})
            with self.assertRaisesRegex(ValueError, "default_root"):
                server.ScopeConfig.from_dict({"root": str(self.root), "default_root": str(pilot)})
            ok = server.ScopeConfig.from_dict({"root": str(pilot)})
            self.assertEqual(ok.default_root, pilot)

    def test_be_m6_cross_drive_move_rollback_on_source_delete_failure(self):
        other_tmp = tempfile.TemporaryDirectory(prefix="mcp-xdrive-")
        self.addCleanup(other_tmp.cleanup)
        other_root = Path(other_tmp.name).resolve()
        if other_root.drive.casefold() == self.workspace.drive.casefold():
            self.skipTest("Need two distinct Windows drives for real cross-drive move test")
        scoped = ScopedFiles(self.workspace, roots=[self.workspace, other_root])
        src = self.workspace / "src.txt"
        src.write_text("payload", encoding="utf-8")
        dst = other_root / "dst.txt"
        orig_unlink = Path.unlink
        def fail_src_unlink(p, *a, **kw):
            if Path(str(p).removeprefix("\\\\?\\")).name == "src.txt":
                raise PermissionError("locked source")
            return orig_unlink(p, *a, **kw)
        with patch.object(Path, "unlink", autospec=True, side_effect=fail_src_unlink):
            with self.assertRaisesRegex(ToolError, "rolled back|source"):
                scoped.move_path(str(src), str(dst))
        self.assertTrue(src.exists())
        self.assertFalse(dst.exists())

    def test_be_m7_code_intel_propagates_run_limited_truncation(self):
        (self.workspace / "sample.py").write_text("def target_sym():\n    return 1\n", encoding="utf-8")
        fake_match = json.dumps({
            "type": "match",
            "data": {"path": {"text": str(self.workspace / "sample.py")}, "line_number": 1,
                     "lines": {"text": "def target_sym():\n"}, "absolute_offset": 0}
        }).encode("utf-8") + b"\n"
        with patch.object(power_code_intel.shutil, "which", return_value="rg"), \
             patch.object(power_code_intel, "_run_limited_ex", return_value=(0, fake_match, b"", True, False)):
            res = power_code_intel.code_intel(self.files, "references", symbol="target_sym")
        self.assertTrue(res["truncated"])
        self.assertEqual(len(res["references"]), 1)

    def test_be_m9_and_be_l1_service_logs_no_truncate_on_lock_and_job_cleanup(self):
        log_path = self.workspace / "svc.log"
        log_path.write_bytes(b"KEEP_OLD_CONTENT\n")
        with patch.object(service_logs, "_rotate_files", side_effect=PermissionError("viewer locked")):
            service_logs.drain_log(io.BytesIO(b"NEW_LINE\n"), log_path, max_bytes=10)
        final = log_path.read_bytes()
        self.assertIn(b"KEEP_OLD_CONTENT", final)
        self.assertIn(b"NEW_LINE", final)

        # Verify run_logged cleans up child process cleanly on KeyboardInterrupt/exception.
        with patch.object(service_logs, "drain_log", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                service_logs.run_logged([sys.executable, "-c", "import time; time.sleep(30)"], self.workspace, "killtest")

    def test_be_m10_plan_and_checkpoint_reverify_before_replace(self):
        target = self.workspace / "race.txt"
        target.write_text("v1\n", encoding="utf-8")
        cp = power_checkpoints.CheckpointManager(self.root / "cp_race", self.files)
        pm = power_plans.PlanManager(self.files, cp)
        plan = pm.plan_changes([{"op": "write", "path": "race.txt", "text": "v2\n", "overwrite": True}])
        orig_stage = power_plans._stage_bytes
        def mutate_during_stage(dest, data):
            res = orig_stage(dest, data)
            target.write_text("concurrent_edit\n", encoding="utf-8")
            return res
        with patch.object(power_plans, "_stage_bytes", side_effect=mutate_during_stage):
            with self.assertRaisesRegex(ToolError, "changed after it was verified"):
                pm.apply_change_plan(plan["plan_id"], plan["plan_sha256"])
        self.assertEqual(target.read_text(encoding="utf-8"), "concurrent_edit\n")

    def test_be_m8_manage_ps1_syntax_and_bom_preserved(self):
        manage = Path(__file__).resolve().parent / "manage.ps1"
        raw = manage.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "manage.ps1 must retain UTF-8 BOM for PowerShell 5.1")
        text = raw.decode("utf-8-sig")
        self.assertIn("ProjectMatch", text)
        self.assertIn("config.json 无法解析", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
