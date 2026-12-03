import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx2
from fastmcp.exceptions import ToolError

from activity_monitor import ActivityHub
from drive_files import ScopedFiles, list_mounted_drives
from server import BASE, ScopeConfig


URL = "http://127.0.0.1:17659/mcp"
HEADERS = {"Accept": "application/json, text/event-stream"}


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


def verify_conversation_engine():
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


def main():
    verify_all_drives_policy()
    verify_conversation_engine()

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
            assert {tool["name"] for tool in tools} == expected_tools, [t["name"] for t in tools]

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

            # Verify Live HUD HTTP endpoints & conversation REST APIs
            hud_html = client.get("http://127.0.0.1:17663/").raise_for_status().text
            assert "Gemini MCP 实时工作台" in hud_html and "openPipWindow" in hud_html
            hud_state = client.get("http://127.0.0.1:17663/api/state").raise_for_status().json()
            assert len(hud_state["items"]) >= 10
            assert any(c["id"] == "conv_system_verify" for c in hud_state["conversations"])
            created = client.post("http://127.0.0.1:17663/api/conversations/new", json={"title": "测试新对话", "lock": True}).raise_for_status().json()
            assert created["ok"] and created["conversation"]["title"] == "测试新对话"
            cid = created["conversation"]["id"]
            assert client.post("http://127.0.0.1:17663/api/conversations/rename", json={"conv_id": cid, "title": "改名后对话"}).raise_for_status().json()["ok"]
            assert client.post("http://127.0.0.1:17663/api/conversations/delete", json={"conv_id": cid}).raise_for_status().json()["ok"]

            print(f"All {len(expected_tools)} tools, multi-conversation HUD APIs, UTF-8 PowerShell terminal, and security checks passed.")
    finally:
        server.terminate()
        server.wait(timeout=10)
        file_path.unlink(missing_ok=True)
        shutil.rmtree(subdir_path, ignore_errors=True)


if __name__ == "__main__":
    main()
