import asyncio
import html
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any, Callable

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token, get_http_headers
from fastmcp.server.middleware import Middleware

import power_windows
from drive_files import ScopedFiles
from power_jobs import BackgroundJobManager


MONITOR_HOST = "127.0.0.1"
MONITOR_PORT = 17662
MAX_CONVERSATIONS = 60
MAX_ITEMS = 800
MAX_PREVIEW_CHARS = 3600
MAX_SESSION_HEADERS = 256

TURN_GAP_SECONDS = 45.0
CONV_IDLE_SPLIT_SECONDS = 25 * 60.0
WORKSPACE_SWITCH_GAP_SECONDS = 90.0
WORKSPACE_RESUME_WINDOW_SECONDS = 2 * 3600.0

SYSTEM_VERIFY_CONV_ID = "conv_system_verify"
VERIFY_FILE_PREFIXES = ("oauth-check-", "mcp-local-check-")
HISTORY_VERSION = 3

WRITE_TOOLS = {
    "edit_text", "apply_edits", "write_text", "write_file_chunk", "create_directory", "copy_path",
    "move_path", "recycle_path", "write_clipboard", "manage_archive", "memory_write", "write_document", "http_download",
}
CMD_TOOLS = {"run_command", "run_local_task", "background_job_control", "background_job_status"}
POWER_TOOL_LABELS = {
    "read_document": ("📑", "读取文档"),
    "write_document": ("📝", "生成文档"),
    "view_image": ("🖼️", "查看图片"),
    "capture_screen": ("📸", "截取屏幕"),
    "read_clipboard": ("📋", "读取剪贴板"),
    "write_clipboard": ("📋", "写入剪贴板"),
    "compare_files": ("↔️", "对比文件"),
    "git_status_diff": ("🔀", "查看 Git 变更"),
    "inspect_archive": ("📦", "查看压缩包"),
    "manage_archive": ("📦", "管理压缩包"),
    "query_sqlite": ("🗃️", "查询 SQLite"),
    "background_job_control": ("⚙️", "控制后台任务"),
    "background_job_status": ("⏱️", "查看后台任务"),
    "system_diagnostics": ("🖥️", "系统诊断"),
    "inspect_processes_ports": ("🔌", "查看进程与端口"),
    "http_fetch": ("🌐", "获取网页"),
    "http_download": ("⬇️", "下载文件"),
    "memory_read": ("📓", "读取备忘"),
    "memory_write": ("📝", "更新备忘"),
}


def _short(val: Any, limit: int = 90) -> str:
    text = str(val or "").strip().replace("\r", " ").replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _primary_path(tool_name: str, values: dict[str, Any], *, workspace: bool = False) -> str:
    shared = ("left_path", "right_path", "db_path", "target_path", "archive_path", "destination_path")
    if workspace:
        keys = ("cwd", "repo_path", "path", "source", "destination", *shared)
    else:
        keys = ("path", "destination_path", "destination", "cwd", "repo_path", *shared[:-1], "source")
        if tool_name == "manage_archive" and values.get("action") == "create":
            keys = ("archive_path", *keys)
    for key in keys:
        value = values.get(key)
        if isinstance(value, str) and value.strip():
            return value
    batch_key = {"read_files_batch": "requests", "apply_edits": "files"}.get(tool_name)
    if batch_key is not None:
        for field in (batch_key, "results"):
            items = values.get(field)
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                    return item["path"]
    return ""


def extract_workspace_hint(tool_name: str, args: dict[str, Any]) -> str:
    target = _primary_path(tool_name, args, workspace=True)
    if not target:
        return ""

    raw = target.replace("/", "\\").strip()
    parts = [part for part in raw.split("\\") if part and part != "."]
    if not parts:
        return ""
    has_drive = len(parts[0]) == 2 and parts[0][1] == ":"
    if tool_name not in ("run_command", "background_job_control", "git_status_diff") and not raw.endswith("\\") and PureWindowsPath(parts[-1]).suffix:
        parts.pop()
    if has_drive:
        parts[0] = parts[0].upper()
        if len(parts) == 1:
            return parts[0] + "\\"
    return "\\".join(parts[:3 if has_drive else 2])


def _has_folder_hint(hint: str) -> bool:
    cleaned = hint.strip().rstrip("\\/")
    return bool(cleaned) and not (len(cleaned) == 2 and cleaned[1] == ":")


def _workspaces_compatible(ws_a: str, ws_b: str) -> bool:
    if not _has_folder_hint(ws_a) or not _has_folder_hint(ws_b):
        return True

    a = ws_a.strip().replace("/", "\\").rstrip("\\").casefold()
    b = ws_b.strip().replace("/", "\\").rstrip("\\").casefold()
    a_has_drive = a[1:3] == ":\\"
    b_has_drive = b[1:3] == ":\\"
    if a_has_drive and not b_has_drive:
        a = a[3:]
    elif b_has_drive and not a_has_drive:
        b = b[3:]
    return a == b or a.startswith(b + "\\") or b.startswith(a + "\\")


def _is_synthetic_verify_call(tool_name: str, args: dict[str, Any]) -> bool:
    return any(
        isinstance(path, str) and PureWindowsPath(path).name.casefold().startswith(VERIFY_FILE_PREFIXES)
        for path in (args.get("path"), args.get("source"), args.get("destination"))
    )


def workspace_short_label(hint: str) -> str:
    if not hint:
        return ""
    cleaned = hint.rstrip("\\/")
    if len(cleaned) == 2 and cleaned[1] == ":":
        return f"{cleaned.upper()} 盘"
    leaf = cleaned.split("\\")[-1]
    return _short(leaf, 22)


def infer_auto_title(tool_name: str, args: dict[str, Any], workspace_hint: str) -> str:
    ws_label = workspace_short_label(workspace_hint)
    action_map = {
        "directory_tree": "目录探索",
        "list_directory": "目录浏览",
        "search_names": "文件查找",
        "search_text": f"搜索「{_short(args.get('query', ''), 12)}」" if args.get("query") else "代码搜索",
        "file_outline": "代码大纲",
        "read_text": "文件阅读",
        "read_files_batch": "批量阅读",
        "edit_text": "代码修改",
        "apply_edits": "批量修改",
        "write_text": "新建/写入文件",
        "recycle_path": "文件清理",
        "run_command": "终端命令执行",
        "run_local_task": "语法与哈希检查",
    }
    act = action_map.get(tool_name) or POWER_TOOL_LABELS.get(tool_name, ("", "本地操作"))[1]
    return f"{ws_label} · {act}" if ws_label else act


def describe_tool_call(name: str, args: dict[str, Any]) -> tuple[str, str, str, str]:
    """Returns (icon, title, subtitle, category)."""
    path = args.get("path") or ""
    if name == "directory_tree":
        target = path or "全部已挂载磁盘"
        return "📂", f"查看目录树：{target}", f"最大深度 {args.get('max_depth', 3)}", "read"
    if name == "list_directory":
        target = path or "电脑全部盘符"
        return "📁", f"列出目录：{target}", f"offset={args.get('offset', 0)}, limit={args.get('limit', 100)}", "read"
    if name == "search_names":
        return "🔎", f"按文件名搜索：{args.get('pattern', '*')}", f"范围：{path or '默认盘'}", "read"
    if name == "search_text":
        extra = f" ({args['file_glob']})" if args.get("file_glob") else ""
        return "🔍", f"全文搜索：「{_short(args.get('query', ''), 48)}」", f"范围：{path or '默认盘'}{extra}", "read"
    if name == "file_info":
        return "ℹ️", f"查看文件属性：{path}", "", "read"
    if name == "file_outline":
        return "🧭", f"提取代码大纲：{path}", "", "read"
    if name == "read_text":
        s, e = args.get("start_line"), args.get("end_line")
        rng = f"第 {s or 1}–{e or '末'} 行" if (s or e) else "全文"
        return "📖", f"读取文件：{path}", rng, "read"
    if name == "read_files_batch":
        reqs = args.get("requests") or []
        names = ", ".join(_short(r.get("path", ""), 28) for r in reqs[:3] if isinstance(r, dict))
        extra = f"共 {len(reqs)} 项"
        return "📚", f"批量读取文件（{extra}）", names, "read"
    if name == "read_file_chunk":
        return "🧩", f"分块读取：{path}", f"offset={args.get('offset', 0)}", "read"
    if name == "edit_text":
        edits = args.get("edits") or []
        return "✏️", f"局部修改文件：{path}", f"{len(edits)} 处替换" + (" (预演)" if args.get("dry_run") else ""), "write"
    if name == "apply_edits":
        files = args.get("files") or []
        names = ", ".join(_short(f.get("path", ""), 28) for f in files[:3] if isinstance(f, dict))
        return "📦", f"跨文件批量编辑（共 {len(files)} 个文件）", names, "write"
    if name == "write_text":
        txt = args.get("text") or ""
        return "📝", f"写入文件：{path}", f"{len(txt)} 字符", "write"
    if name == "write_file_chunk":
        return "💾", f"分块写入文件：{path}", f"offset={args.get('offset', 0)}", "write"
    if name == "create_directory":
        return "📁", f"新建文件夹：{path}", "", "write"
    if name == "copy_path":
        return "📋", f"复制：{args.get('source', '')} → {args.get('destination', '')}", "", "write"
    if name == "move_path":
        return "🚚", f"移动/重命名：{args.get('source', '')} → {args.get('destination', '')}", "", "write"
    if name == "recycle_path":
        return "🗑️", f"移入回收站：{path}", "", "write"
    if name == "run_local_task":
        return "🛠️", f"运行预设任务：{args.get('task', '')}", _short(path, 70), "cmd"
    if name == "run_command":
        cmd = _short(args.get("command", ""), 72)
        cwd = args.get("cwd") or "默认目录"
        return "⚡", f"执行终端命令：{cmd}", f"目录：{cwd} · {args.get('shell', 'powershell')}", "cmd"
    if name in POWER_TOOL_LABELS:
        return _describe_power_call(name, args)
    return "🔧", f"调用工具：{name}", _short(json.dumps(args, ensure_ascii=False), 80), "read"


def _display_url(value: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(value)
        return _short(urllib.parse.urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", "")), 120)
    except ValueError:
        return "无效网址"


def _describe_power_call(name: str, args: dict[str, Any]) -> tuple[str, str, str, str]:
    icon, title = POWER_TOOL_LABELS[name]
    category = "write" if name in WRITE_TOOLS else "cmd" if name in CMD_TOOLS else "read"
    path = args.get("path") or ""
    subtitle = ""
    if name == "read_document":
        subtitle = f"工作表：{args['sheet']}" if args.get("sheet") else "文档文本与表格"
    elif name == "write_document":
        subtitle = "工作表、公式与筛选" if str(path).casefold().endswith(".xlsx") else "段落、表格与图片"
    elif name == "view_image":
        subtitle = args.get("archive_member") or "原始图片文件"
        if args.get("crop_box"):
            subtitle = f"{subtitle} · 裁剪 {args['crop_box']}"
    elif name == "capture_screen":
        subtitle = "按窗口标题截取" if args.get("window_title") else f"显示器 {args.get('monitor', 1)}"
    elif name == "read_clipboard":
        subtitle = "含图片" if args.get("include_image", True) else "仅文本与文件列表"
    elif name == "write_clipboard":
        subtitle = f"{len(args.get('text') or '')} 字符"
    elif name == "compare_files":
        path = f"{args.get('left_path', '')} ↔ {args.get('right_path', '')}"
    elif name == "git_status_diff":
        path = args.get("repo_path") or "默认目录"
        subtitle = "暂存区" if args.get("staged") else "工作区"
    elif name == "inspect_archive":
        subtitle = f"筛选：{args.get('pattern', '*')}"
    elif name == "manage_archive":
        title = "打包归档" if args.get("action") == "create" else "解压归档"
        path = args.get("archive_path") or ""
        subtitle = f"目标：{args.get('target_path', '')}"
    elif name == "query_sqlite":
        path = args.get("db_path") or ""
        subtitle = "只读 SQL" if args.get("sql") else "表和视图结构"
    elif name == "background_job_control":
        title = "停止后台任务" if args.get("action") == "stop" else "启动后台任务"
        subtitle = args.get("job_id") or args.get("command") or ""
    elif name == "background_job_status":
        subtitle = args.get("job_id") or "列出任务"
    elif name == "system_diagnostics":
        subtitle = "系统、内存、授权磁盘和工具版本"
    elif name == "inspect_processes_ports":
        modes = {"both": "进程和端口", "ports": "监听端口", "processes": "进程"}
        subtitle = f"端口 {args['port']}" if args.get("port") else modes.get(args.get("mode", "both"), "")
    elif name == "http_fetch":
        path = _display_url(args.get("url") or "")
        subtitle = args.get("method") or "GET"
    elif name == "http_download":
        path = args.get("destination_path") or ""
        subtitle = _display_url(args.get("url") or "")
    elif name == "memory_read":
        subtitle = args.get("key") or args.get("tag") or args.get("query") or "列出备忘"
    elif name == "memory_write":
        title = "删除备忘" if args.get("action") == "delete" else "保存备忘"
        subtitle = args.get("key") or ""
    return icon, f"{title}：{_short(path, 120)}" if path else title, _short(subtitle), category


def _summarize_power_result(name: str, data: dict) -> tuple[str, str]:
    if name == "read_document":
        kind = data.get("format", "").upper()
        if "slides" in data:
            slides = data["slides"]
            return f"读取 {len(slides)} / {data.get('total_slides')} 页幻灯片", "\n\n".join(
                f"第 {slide.get('number')} 页\n{slide.get('text') or ''}\n" + "\n".join(slide.get("tables") or [])
                + (f"\n演讲者备注：{slide['notes']}" if slide.get("notes") else "") for slide in slides
            )
        if "pages" in data:
            pages = data["pages"]
            return f"读取 {len(pages)} / {data.get('total_pages')} 页 PDF", "\n\n".join(
                f"第 {page.get('page')} 页\n{page.get('text')}" for page in pages
            )
        if "rows" in data:
            return f"{kind} · 读取 {len(data['rows'])} / {data.get('total_rows')} 行", data.get("markdown") or ""
        comments = "\n".join(f"批注：{comment.get('text')}" for comment in data.get("comments", []))
        return f"{kind} · {len(data.get('paragraphs', []))} 段 · {len(data.get('tables', []))} 张表", "\n".join(
            part for part in (data.get("text"), comments) if part
        )
    if name in ("view_image", "capture_screen") or (name == "read_clipboard" and data.get("kind") == "image"):
        if "width" in data and "height" in data:
            source = data.get("archive_member") or data.get("path") or data.get("source") or "剪贴板"
            prefix = "裁剪图像" if data.get("crop_box") else "图像"
            return f"{prefix} {data['width']} × {data['height']} · {data.get('bytes', 0)} 字节", str(source)
        return "已返回图像", ""
    if name == "read_clipboard":
        if data.get("kind") == "files":
            paths = data.get("files") or []
            return f"剪贴板 · {len(paths)} 个路径", "\n".join(paths[:30])
        if data.get("kind") == "text":
            value = data.get("text") or ""
            return f"剪贴板 · {len(value)} 字符", value
        return "剪贴板为空", ""
    if name == "write_clipboard":
        return f"已复制 {data.get('chars', 0)} 字符", ""
    if name == "compare_files":
        if data.get("kind") == "directory":
            labels = (("仅左侧", "only_in_left"), ("仅右侧", "only_in_right"), ("内容变更", "modified"))
            report = "\n".join(f"{label}：{path}" for label, field in labels for path in (data.get(field) or [])[:20])
            truncated = " · 已达扫描上限" if data.get("truncated") else ""
            return f"目录对比 · {data.get('identical_count', 0)} 个文件相同{truncated}", report
        return ("文件相同" if data.get("identical") else "文件不同"), data.get("diff") or "\n".join(
            f"{label}：{data[side].get('bytes')} 字节 · SHA-256 {data[side].get('sha256')}"
            for label, side in (("左侧", "left"), ("右侧", "right")) if side in data
        )
    if name == "git_status_diff":
        return "已获取 Git 状态与差异", "\n".join(data.get(key) or "" for key in ("status", "stat", "diff", "log")).strip()
    if name == "inspect_archive":
        entries = data.get("entries") or []
        return f"压缩包 · {len(entries)} 项", "\n".join(f"{item.get('name')} · {item.get('size', 0)} 字节" for item in entries[:35])
    if name == "manage_archive":
        label = "打包" if data.get("action") == "create" else "解压"
        return f"{label} {data.get('files', 0)} 个文件", data.get("path") or data.get("archive_path") or ""
    if name == "query_sqlite":
        if "tables" in data:
            tables = data["tables"]
            return f"SQLite · {len(tables)} 个表或视图", "\n".join(
                f"{table.get('name')} · " + (f"{table['row_count']} 行" if table.get("row_count") is not None else "未统计行数")
                for table in tables[:35]
            )
        rows = data.get("rows") or []
        return f"SQLite · 返回 {len(rows)} 行", "\n".join(
            " | ".join(_short(value, 120) for value in row) for row in [data.get("columns", []), *rows[:20]]
        )
    if name in ("background_job_control", "background_job_status"):
        states = {"running": "运行中", "stopping": "正在终止", "stopped": "已停止", "completed": "已完成", "failed": "执行失败"}
        if "jobs" in data:
            jobs = data["jobs"]
            return f"{len(jobs)} 个后台任务", "\n".join(
                f"{job.get('job_id')} · {states.get(job.get('status'), '未知状态')}" for job in jobs
            )
        return states.get(data.get("status"), "后台任务"), "\n".join(
            part for part in (data.get("job_id"), data.get("stdout"), data.get("stderr")) if part
        )
    if name == "system_diagnostics":
        memory = data.get("memory") or {}
        tools = data.get("cli_versions") or {}
        return "已获取系统诊断", "\n".join([
            f"{data.get('os')} {data.get('release')} · {data.get('architecture')} · {data.get('cpu_count')} 核",
            f"内存：{memory.get('available_gb')} / {memory.get('total_gb')} GiB 可用",
            *(f"{drive.get('drive')} {drive.get('free_gb')} GiB 可用" for drive in data.get("drives", [])),
            " · ".join(f"{tool} {version}" for tool, version in tools.items() if version),
        ])
    if name == "inspect_processes_ports":
        ports, processes = data.get("ports", []), data.get("processes", [])
        return f"{len(ports)} 个端口 · {len(processes)} 个进程", "\n".join([
            *(f"{item.get('protocol')} {item.get('port')} · {item.get('name') or item.get('pid')}" for item in ports[:20]),
            *(f"{item.get('name')} · {item.get('memory_kb')} KiB" for item in processes[:15]),
        ])
    if name == "http_fetch":
        title = data.get("title") or _display_url(data.get("final_url") or "")
        return f"HTTP {data.get('status_code')} · {title}", data.get("content") or ""
    if name == "http_download":
        return f"已下载 {data.get('bytes_written', 0)} 字节", f"{data.get('path')}\nSHA-256 {data.get('sha256')}"
    if name == "write_document":
        kind = data.get("format", "").upper()
        return f"已生成 {kind} · {data.get('bytes_written', 0)} 字节", data.get("path") or ""
    if name == "memory_read":
        entries = data.get("entries") or []
        return f"读取 {len(entries)} 条备忘", "\n".join(
            f"{entry.get('key')} · {_short(entry.get('content'), 200)}" for entry in entries[:20]
        )
    label = "已删除备忘" if data.get("deleted") else "未找到备忘" if data.get("action") == "delete" else "已保存备忘"
    return label, data.get("key") or ""


def summarize_result(name: str, data: Any) -> tuple[str, str]:
    if not isinstance(data, dict):
        return "已完成", _short(data, MAX_PREVIEW_CHARS)
    if name in POWER_TOOL_LABELS:
        summary, preview = _summarize_power_result(name, data)
        return _short(summary, 120), preview[:MAX_PREVIEW_CHARS]

    if name == "list_directory":
        entries = data.get("entries") or []
        preview = "\n".join(f"[{e.get('kind')}] {e.get('name')}" for e in entries[:35] if isinstance(e, dict))
        return f"共返回 {len(entries)} 项", preview[:MAX_PREVIEW_CHARS]
    if name == "directory_tree":
        return f"展示 {data.get('entries_shown', 0)} 个节点", str(data.get("tree", ""))[:MAX_PREVIEW_CHARS]
    if name in ("search_names", "search_text"):
        matches = data.get("matches") or []
        if name == "search_text":
            preview = "\n".join(f"{m.get('file')}:{m.get('line')}  {m.get('text')}" for m in matches[:30] if isinstance(m, dict))
        else:
            preview = "\n".join(str(m) for m in matches[:35])
        return f"命中 {len(matches)} 处", preview[:MAX_PREVIEW_CHARS]
    if name == "file_outline":
        syms = data.get("symbols") or []
        preview = "\n".join(f"L{s.get('line')}: [{s.get('kind')}] {s.get('name')}" for s in syms[:40] if isinstance(s, dict))
        return f"共 {data.get('total_lines', 0)} 行 · {len(syms)} 个符号", preview[:MAX_PREVIEW_CHARS]
    if name == "read_text":
        s, e, total = data.get("start_line"), data.get("end_line"), data.get("total_lines")
        return f"已读第 {s}–{e} 行（总 {total} 行）", str(data.get("text", ""))[:MAX_PREVIEW_CHARS]
    if name == "read_files_batch":
        res = data.get("results") or []
        ok = sum(1 for r in res if isinstance(r, dict) and "error" not in r)
        preview = "\n".join(
            f"✓ {r.get('path')} (L{r.get('start_line')}–{r.get('end_line')})" if "error" not in r else f"✗ {r.get('path')}: {r.get('error')}"
            for r in res if isinstance(r, dict)
        )
        return f"成功读取 {ok}/{len(res)} 项", preview[:MAX_PREVIEW_CHARS]
    if name == "edit_text":
        return f"已替换 {data.get('hunks_applied', 0)} 处（{data.get('bytes_written', 0)} B）", str(data.get("diff", ""))[:MAX_PREVIEW_CHARS]
    if name == "apply_edits":
        res = data.get("results") or []
        diffs = "\n\n".join(f"=== {r.get('path')} ({r.get('action')}) ===\n{r.get('diff', '')}" for r in res if isinstance(r, dict))
        return f"已原子更新 {data.get('files_count', 0)} 个文件", diffs[:MAX_PREVIEW_CHARS]
    if name == "write_text":
        return f"已写入 {data.get('bytes_written', 0)} 字节", f"path: {data.get('path')}\nsha256: {data.get('sha256')}"
    if name in ("run_command", "run_local_task"):
        code = data.get("exit_code", 0)
        timed_out = data.get("timed_out", False)
        status = "超时中止" if timed_out else f"退出码 {code}"
        out = str(data.get("stdout") or "")
        err = str(data.get("stderr") or "")
        combined = (out + ("\n[stderr]\n" + err if err else "")).strip()
        return status, combined[:MAX_PREVIEW_CHARS]
    return "执行成功", json.dumps(data, ensure_ascii=False, indent=2)[:MAX_PREVIEW_CHARS]


def _legacy_tool_args(item: dict[str, Any]) -> dict[str, Any]:
    # V2 stored display text for tool calls. Recover the hints from the formats used above.
    tool_name = item.get("tool")
    title_path = (item.get("title") or "").partition("：")[2]
    subtitle = item.get("subtitle") or ""
    if tool_name == "run_command":
        cwd = subtitle.removeprefix("目录：").rsplit(" · ", 1)[0]
        return {"cwd": "" if cwd == "默认目录" else cwd}
    if tool_name in ("search_names", "search_text"):
        path = subtitle.removeprefix("范围：")
        if tool_name == "search_text" and path.endswith(")"):
            path = path.rsplit(" (", 1)[0]
        return {"path": "" if path == "默认盘" else path, "query": title_path.strip("「」")}
    if tool_name == "run_local_task":
        return {"path": subtitle}
    if tool_name in ("copy_path", "move_path"):
        source, _, destination = title_path.partition(" → ")
        return {"source": source, "destination": destination}
    if tool_name in ("read_files_batch", "apply_edits"):
        first_line = (item.get("preview") or "").partition("\n")[0]
        if tool_name == "read_files_batch":
            if first_line.startswith("✓ "):
                return {"path": first_line[2:].rsplit(" (L", 1)[0]}
            first_path = subtitle.partition(", ")[0]
            return {"path": "" if first_path.endswith("…") else first_path}
        if first_line.startswith("=== ") and first_line.endswith(" ==="):
            return {"path": first_line[4:-4].rsplit(" (", 1)[0]}
    if tool_name in (
        "directory_tree", "list_directory", "file_info", "file_outline", "read_text", "read_file_chunk",
        "edit_text", "write_text", "write_file_chunk", "create_directory", "recycle_path",
    ):
        return {"path": "" if title_path in ("全部已挂载磁盘", "电脑全部盘符") else title_path}
    return {}


class ActivityHub:
    def __init__(
        self,
        *,
        storage_path: Path | None = None,
        gemini_client_id: str | None = None,
        hud_token: str | None = None,
    ) -> None:
        self.storage_path = storage_path
        self.gemini_client_id = gemini_client_id
        self.hud_token = secrets.token_urlsafe(24) if hud_token is None else hud_token
        self.jobs: BackgroundJobManager | None = None
        self.files: ScopedFiles | None = None
        self._seq = 0
        self._conv_seq = 0
        self._conversations: dict[str, dict[str, Any]] = {}
        self._session_header_map: OrderedDict[str, str] = OrderedDict()
        self._items: list[dict[str, Any]] = []
        self._by_id: dict[int, dict[str, Any]] = {}
        self._routing: dict[str, Any] = {
            "mode": "auto",          # "auto" | "locked"
            "target_conv_id": None,  # active/locked target conversation id
            "force_next_new": False, # split very next Gemini call into a fresh conversation
            "hide_verify": True,     # hide system verification bucket by default
        }
        self._subscribers: dict[asyncio.Queue[str | None], Callable[[], None] | None] = {}
        self._save_handle: asyncio.TimerHandle | None = None
        self._save_task: asyncio.Task | None = None
        self._save_dirty = False
        self._history_revision = 0
        self._saved_revision = -1
        self._disk_lock = threading.Lock()
        self._load_from_disk()

    def attach_job_manager(self, jobs: BackgroundJobManager, loop: asyncio.AbstractEventLoop) -> None:
        self.jobs = jobs

        def on_change(job: dict) -> None:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self._broadcast, {"type": "job", "job": job})

        jobs.set_on_change(on_change)

    def attach_files(self, files: ScopedFiles) -> None:
        self.files = files

    def path_action(self, path: str, action: str) -> str:
        if self.files is None:
            raise ToolError("本地路径操作不可用。")
        if not isinstance(path, str) or not path or action not in ("open", "reveal", "copy"):
            raise ToolError("请提供要操作的路径与有效的操作。")
        resolved = self.files.resolve(path, allow_root=True)
        if action == "copy":
            power_windows.write_clipboard(str(resolved))
        elif action == "open":
            os.startfile(str(resolved))
        else:
            argument = str(resolved) if resolved.is_dir() else f"/select,{resolved}"
            subprocess.Popen(["explorer.exe", argument])
        return str(resolved)

    def _load_from_disk(self) -> None:
        if not self.storage_path or not self.storage_path.is_file():
            return
        try:
            raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
            self._seq = int(raw.get("seq", 0))
            self._conv_seq = int(raw.get("conv_seq", 0))
            saved_routing = raw.get("routing")
            if isinstance(saved_routing, dict):
                self._routing["mode"] = saved_routing.get("mode", "auto") if saved_routing.get("mode") in ("auto", "locked") else "auto"
                self._routing["target_conv_id"] = saved_routing.get("target_conv_id")
                self._routing["hide_verify"] = bool(saved_routing.get("hide_verify", True))
            for conv in raw.get("conversations") or []:
                if isinstance(conv, dict) and conv.get("id"):
                    self._conversations[conv["id"]] = conv
            for item in raw.get("items") or []:
                if isinstance(item, dict) and isinstance(item.get("id"), int):
                    if item.get("status") == "running":
                        item["status"] = "error"
                        item["result_summary"] = "服务重启导致中断"
                    self._items.append(item)
                    self._by_id[item["id"]] = item
            migrate_history = int(raw.get("version", 1)) < HISTORY_VERSION and SYSTEM_VERIFY_CONV_ID in self._conversations
            if migrate_history:
                self._migrate_verify_history()
            if self._routing["target_conv_id"] not in self._conversations:
                self._routing["target_conv_id"] = None
                self._routing["mode"] = "auto"
            self._prune_if_needed()
            if migrate_history:
                self._schedule_save()
        except (OSError, ValueError, TypeError):
            pass

    def _migrate_verify_history(self) -> None:
        verify_items = []
        rescued_items = []
        for item in self._items:
            if item.get("conv_id") != SYSTEM_VERIFY_CONV_ID:
                continue
            display_text = f"{item.get('title', '')}\n{item.get('preview', '')}".casefold()
            bucket = verify_items if any(prefix in display_text for prefix in VERIFY_FILE_PREFIXES) else rescued_items
            bucket.append((float(item.get("started_at") or 0.0), item))
        if not rescued_items:
            return

        if verify_items:
            verify_conv = self._conversations[SYSTEM_VERIFY_CONV_ID]
            verify_conv.update(turn_counter=0, last_call_at=0.0)
            for started_at, item in sorted(verify_items, key=lambda call: call[0]):
                self._restore_history_call(verify_conv, item, started_at)
        else:
            del self._conversations[SYSTEM_VERIFY_CONV_ID]

        occupied = {item.get("conv_id") for item in self._items}
        locked_id = self._routing["target_conv_id"] if self._routing["mode"] == "locked" else None
        empty_convs = sorted(
            (c for c in self._conversations.values() if c.get("kind") == "gemini" and c["id"] not in occupied),
            key=lambda c: (c["id"] == locked_id, float(c.get("created_at", 0.0))),
            reverse=True,
        )
        restored_convs = []
        for started_at, item in sorted(rescued_items, key=lambda call: call[0]):
            tool_name = item.get("tool") or "unknown"
            args = _legacy_tool_args(item)
            workspace = extract_workspace_hint(tool_name, args)
            conv = self._select_auto_conversation(restored_convs, workspace, started_at)

            # Prefer a manually opened conversation at its point in the recovered timeline.
            empty = next((
                c for c in empty_convs
                if started_at >= float(c.get("created_at", 0.0)) - 60
                and (conv is None or float(c.get("created_at", 0.0)) > float(conv.get("created_at", 0.0)))
            ), None)
            if empty is not None:
                conv = empty
                empty_convs.remove(conv)
                conv.update(turn_counter=0, last_call_at=0.0)
                restored_convs.append(conv)
            elif conv is None:
                conv = self._create_conversation(
                    title=infer_auto_title(tool_name, args, workspace),
                    workspace_hint=workspace,
                    now=started_at,
                )
                restored_convs.append(conv)

            self._update_workspace_hint(conv, tool_name, args, workspace)
            self._restore_history_call(conv, item, started_at)

    def _restore_history_call(self, conv: dict[str, Any], item: dict[str, Any], started_at: float) -> None:
        previous_end = float(conv.get("last_call_at") or 0.0)
        item["conv_id"] = conv["id"]
        item["turn_index"] = self._record_call_start(conv, started_at)
        duration = max(0.0, float(item.get("duration_ms") or 0.0)) / 1000
        completed_at = max(previous_end, started_at + duration)
        conv["last_call_at"] = completed_at
        conv["updated_at"] = max(completed_at, float(conv.get("created_at") or 0.0))

    def _history_snapshot(self) -> tuple[int, dict[str, Any]]:
        return self._history_revision, {
            "version": HISTORY_VERSION,
            "seq": self._seq,
            "conv_seq": self._conv_seq,
            "routing": {key: self._routing[key] for key in ("mode", "target_conv_id", "hide_verify")},
            "conversations": [dict(conv) for conv in self._conversations.values()],
            "items": [dict(item) for item in self._items],
        }

    def flush_to_disk(self, snapshot: tuple[int, dict[str, Any]] | None = None) -> None:
        if not self.storage_path:
            return
        revision, payload = snapshot if snapshot is not None else self._history_snapshot()
        with self._disk_lock:
            if revision < self._saved_revision:
                return
            tmp_path = None
            try:
                self.storage_path.parent.mkdir(parents=True, exist_ok=True)
                data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                with tempfile.NamedTemporaryFile(dir=self.storage_path.parent, prefix=".hud-", delete=False) as tf:
                    tmp_path = Path(tf.name)
                    tf.write(data)
                    tf.flush()
                    os.fsync(tf.fileno())
                tmp_path.replace(self.storage_path)
                self._saved_revision = revision
                tmp_path = None
            except OSError:
                pass
            finally:
                if tmp_path is not None:
                    with suppress(OSError):
                        tmp_path.unlink(missing_ok=True)

    async def flush_pending(self) -> None:
        if self._save_handle is not None:
            self._save_handle.cancel()
            self._save_handle = None
        self._save_dirty = False
        await asyncio.to_thread(self.flush_to_disk, self._history_snapshot() if self.storage_path else None)

    def _begin_save(self) -> None:
        self._save_handle = None
        self._save_task = asyncio.create_task(self._save_in_background())

    async def _save_in_background(self) -> None:
        try:
            while self._save_dirty:
                self._save_dirty = False
                await asyncio.to_thread(self.flush_to_disk, self._history_snapshot())
                if self._save_dirty:
                    await asyncio.sleep(0.6)
        finally:
            self._save_task = None

    def _schedule_save(self) -> None:
        if not self.storage_path:
            return
        self._history_revision += 1
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.flush_to_disk()
            return
        self._save_dirty = True
        if self._save_handle is None and self._save_task is None:
            self._save_handle = loop.call_later(0.6, self._begin_save)

    def _broadcast(self, payload: dict[str, Any]) -> None:
        if not self._subscribers:
            return
        msg = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        stale = []
        for q in self._subscribers:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                stale.append(q)
        for q in stale:
            on_overflow = self._subscribers.pop(q, None)
            while not q.empty():
                q.get_nowait()
            q.put_nowait(None)
            if on_overflow is not None:
                on_overflow()

    def _broadcast_state(self) -> None:
        self._broadcast({"type": "state", "state": self.full_state()})
        self._schedule_save()

    def _ensure_verify_conversation(self, now: float) -> dict[str, Any]:
        conv = self._conversations.get(SYSTEM_VERIFY_CONV_ID)
        if not conv:
            conv = {
                "id": SYSTEM_VERIFY_CONV_ID,
                "title": "系统连接自检",
                "custom_title": True,
                "kind": "verify",
                "pinned": False,
                "workspace_hint": "",
                "created_at": now,
                "updated_at": now,
                "turn_counter": 0,
                "last_call_at": 0.0,
            }
            self._conversations[SYSTEM_VERIFY_CONV_ID] = conv
        return conv

    def _create_conversation(
        self,
        *,
        title: str | None = None,
        custom_title: bool = False,
        workspace_hint: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        self._conv_seq += 1
        cid = f"conv_{datetime.fromtimestamp(ts).strftime('%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        conv = {
            "id": cid,
            "title": title.strip() if (title and title.strip()) else f"Gemini 对话 #{self._conv_seq}",
            "custom_title": bool(custom_title and title and title.strip()),
            "kind": "gemini",
            "pinned": False,
            "workspace_hint": workspace_hint,
            "created_at": ts,
            "updated_at": ts,
            "turn_counter": 0,
            "last_call_at": 0.0,
        }
        self._conversations[cid] = conv
        return conv

    def _prune_session_headers(self) -> None:
        for key, conv_id in list(self._session_header_map.items()):
            if conv_id not in self._conversations:
                del self._session_header_map[key]

    def _prune_if_needed(self) -> tuple[list[int], list[str]]:
        removed_convs = []
        eligible = [c for c in self._conversations.values() if c.get("kind") != "verify" and not c.get("pinned")]
        if len(eligible) > MAX_CONVERSATIONS:
            active = {it["conv_id"] for it in self._items if it.get("status") == "running"}
            active.add(self._routing.get("target_conv_id"))
            eligible.sort(key=lambda c: c.get("updated_at", 0))
            excess = len(eligible) - MAX_CONVERSATIONS
            removed_convs = [c["id"] for c in eligible if c["id"] not in active][:excess]
            for cid in removed_convs:
                del self._conversations[cid]
            self._prune_session_headers()

        removed_items = []
        if removed_convs or len(self._items) > MAX_ITEMS:
            dropped_convs = set(removed_convs)
            dropped_count = sum(item["conv_id"] in dropped_convs for item in self._items) if dropped_convs else 0
            excess = max(0, len(self._items) - dropped_count - MAX_ITEMS)
            kept = []
            for item in self._items:
                if item.get("status") != "running" and (excess > 0 or item["conv_id"] in dropped_convs):
                    if item["conv_id"] not in dropped_convs:
                        excess -= 1
                    removed_items.append(item["id"])
                    del self._by_id[item["id"]]
                else:
                    kept.append(item)
            self._items = kept
        return removed_items, removed_convs

    @staticmethod
    def _select_auto_conversation(
        candidates: list[dict[str, Any]], workspace: str, now: float
    ) -> dict[str, Any] | None:
        if not candidates:
            return None
        recent = sorted(candidates, key=lambda c: c.get("updated_at", 0.0), reverse=True)
        latest = recent[0]
        if not latest.get("turn_counter"):
            return latest

        gap = now - float(latest.get("last_call_at") or latest.get("updated_at") or 0.0)
        latest_workspace = latest.get("workspace_hint") or ""
        if gap <= CONV_IDLE_SPLIT_SECONDS and (
            gap <= WORKSPACE_SWITCH_GAP_SECONDS or _workspaces_compatible(latest_workspace, workspace)
        ):
            return latest

        if _has_folder_hint(workspace):
            for conv in recent:
                hint = conv.get("workspace_hint") or ""
                if (_has_folder_hint(hint) and _workspaces_compatible(hint, workspace)
                        and now - float(conv.get("updated_at") or 0.0) <= WORKSPACE_RESUME_WINDOW_SECONDS):
                    return conv
        return None

    @staticmethod
    def _update_workspace_hint(
        conv: dict[str, Any], tool_name: str, args: dict[str, Any], workspace: str
    ) -> None:
        previous = conv.get("workspace_hint") or ""
        upgraded = _has_folder_hint(workspace) and not _has_folder_hint(previous)
        if upgraded or (workspace and not previous):
            conv["workspace_hint"] = workspace
        if not conv.get("custom_title") and (
            upgraded or not conv.get("turn_counter") or ("·" not in conv.get("title", "") and workspace)
        ):
            conv["title"] = infer_auto_title(tool_name, args, conv.get("workspace_hint") or workspace)

    @staticmethod
    def _record_call_start(conv: dict[str, Any], now: float) -> int:
        turn = int(conv.get("turn_counter") or 0)
        if turn == 0 or (now - float(conv.get("last_call_at") or 0.0)) > TURN_GAP_SECONDS:
            turn += 1
        conv["turn_counter"] = turn
        conv["last_call_at"] = now
        conv["updated_at"] = now
        return turn

    def _resolve_conversation(
        self,
        *,
        tool_name: str,
        args: dict[str, Any],
        is_verify: bool,
        session_header: str,
        now: float,
    ) -> tuple[dict[str, Any], int]:
        if is_verify:
            conv = self._ensure_verify_conversation(now)
            return conv, self._record_call_start(conv, now)

        ws_hint = extract_workspace_hint(tool_name, args)

        if self._routing["mode"] == "locked" and self._routing.get("target_conv_id") in self._conversations:
            conv = self._conversations[self._routing["target_conv_id"]]
        elif session_header:
            mapped_id = self._session_header_map.get(session_header)
            if mapped_id and mapped_id in self._conversations:
                conv = self._conversations[mapped_id]
            else:
                auto_title = infer_auto_title(tool_name, args, ws_hint)
                conv = self._create_conversation(title=auto_title, custom_title=False, workspace_hint=ws_hint, now=now)
                self._session_header_map[session_header] = conv["id"]
            self._session_header_map.move_to_end(session_header)
            if len(self._session_header_map) > MAX_SESSION_HEADERS:
                self._session_header_map.popitem(last=False)
        elif self._routing.get("force_next_new"):
            self._routing["force_next_new"] = False
            target_id = self._routing.get("target_conv_id")
            target_conv = self._conversations.get(target_id) if target_id else None
            if target_conv and target_conv.get("turn_counter", 0) == 0:
                conv = target_conv
            else:
                auto_title = infer_auto_title(tool_name, args, ws_hint)
                conv = self._create_conversation(title=auto_title, custom_title=False, workspace_hint=ws_hint, now=now)
                self._routing["target_conv_id"] = conv["id"]
        else:
            gemini_convs = [c for c in self._conversations.values() if c.get("kind") == "gemini"]
            conv = self._select_auto_conversation(gemini_convs, ws_hint, now)
            if conv is None:
                auto_title = infer_auto_title(tool_name, args, ws_hint)
                conv = self._create_conversation(title=auto_title, custom_title=False, workspace_hint=ws_hint, now=now)

        self._update_workspace_hint(conv, tool_name, args, ws_hint)
        self._routing["target_conv_id"] = conv["id"]
        return conv, self._record_call_start(conv, now)

    def start_call(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        is_verify: bool = False,
        session_header: str = "",
    ) -> int:
        self._seq += 1
        call_id = self._seq
        now = time.time()
        conv, turn_index = self._resolve_conversation(
            tool_name=tool_name,
            args=args,
            is_verify=is_verify,
            session_header=session_header,
            now=now,
        )
        icon, title, subtitle, category = describe_tool_call(tool_name, args)
        entry = {
            "id": call_id,
            "conv_id": conv["id"],
            "turn_index": turn_index,
            "tool": tool_name,
            "category": category,
            "icon": icon,
            "title": title,
            "subtitle": subtitle,
            "status": "running",
            "started_at": now,
            "time_str": datetime.fromtimestamp(now).strftime("%H:%M:%S"),
            "duration_ms": None,
            "result_summary": "正在执行…",
            "preview": "",
        }
        if target_path := _primary_path(tool_name, args):
            entry["target_path"] = target_path
        self._items.append(entry)
        self._by_id[call_id] = entry
        self._broadcast_call(entry)
        return call_id

    def finish_call(self, call_id: int, *, data: Any = None, error: str | None = None) -> None:
        entry = self._by_id.get(call_id)
        if not entry:
            return
        now = time.time()
        entry["duration_ms"] = int((now - entry["started_at"]) * 1000)
        if error is not None:
            entry["status"] = "error"
            entry["result_summary"] = f"失败：{_short(error, 80)}"
            entry["preview"] = str(error)[:MAX_PREVIEW_CHARS]
        else:
            entry["status"] = "done"
            summary, preview = summarize_result(entry["tool"], data)
            entry["result_summary"] = summary
            entry["preview"] = preview
            if isinstance(data, dict) and (target_path := _primary_path(entry["tool"], data)):
                entry["target_path"] = target_path

        conv = self._conversations.get(entry["conv_id"])
        if conv:
            conv["updated_at"] = now
            conv["last_call_at"] = now

        self._broadcast_call(entry)

    def _broadcast_call(self, entry: dict[str, Any]) -> None:
        removed_items, removed_convs = self._prune_if_needed()
        conv = self._conversations.get(entry["conv_id"])
        self._broadcast({
            "type": "upsert",
            "item": entry,
            "conversation": self._serialize_conv(conv) if conv else None,
            "routing": self._routing,
            "removed_item_ids": removed_items,
            "removed_conv_ids": removed_convs,
        })
        self._schedule_save()

    def _serialize_conv(self, conv: dict[str, Any]) -> dict[str, Any]:
        cid = conv["id"]
        c_items = [it for it in self._items if it.get("conv_id") == cid]
        return {
            **conv,
            "stats": {
                "total": len(c_items),
                "writes": sum(1 for it in c_items if it.get("category") == "write"),
                "cmds": sum(1 for it in c_items if it.get("category") == "cmd"),
                "errors": sum(1 for it in c_items if it.get("status") == "error"),
                "running": sum(1 for it in c_items if it.get("status") == "running"),
            },
        }

    def full_state(self) -> dict[str, Any]:
        convs = [self._serialize_conv(c) for c in self._conversations.values()]
        convs.sort(key=lambda c: (0 if c.get("pinned") else 1, 1 if c.get("kind") == "verify" else 0, -float(c.get("updated_at", 0))))
        return {
            "conversations": convs,
            "items": self._items,
            "routing": dict(self._routing),
            "jobs": self.jobs.snapshot() if self.jobs is not None else [],
        }

    # --- Conversation Management Operations ---

    def action_new_conversation(self, title: str | None = None, lock: bool = False) -> dict[str, Any]:
        conv = self._create_conversation(title=title, custom_title=bool(title and title.strip()))
        self._routing["target_conv_id"] = conv["id"]
        if lock:
            self._routing["mode"] = "locked"
            self._routing["force_next_new"] = False
        else:
            self._routing["force_next_new"] = True
        self._prune_if_needed()
        self._broadcast_state()
        return self._serialize_conv(conv)

    def action_set_routing(self, *, mode: str | None = None, target_conv_id: str | None = "__keep__", hide_verify: bool | None = None) -> None:
        if mode in ("auto", "locked"):
            self._routing["mode"] = mode
        if target_conv_id != "__keep__":
            if target_conv_id is None or target_conv_id in self._conversations:
                self._routing["target_conv_id"] = target_conv_id
                self._routing["force_next_new"] = False
        if self._routing["mode"] == "locked" and not self._routing.get("target_conv_id"):
            self._routing["mode"] = "auto"
        if hide_verify is not None:
            self._routing["hide_verify"] = bool(hide_verify)
        self._broadcast_state()

    def action_rename_conversation(self, conv_id: str, title: str) -> bool:
        conv = self._conversations.get(conv_id)
        if not conv or not title.strip():
            return False
        conv["title"] = _short(title.strip(), 48)
        conv["custom_title"] = True
        conv["updated_at"] = time.time()
        self._broadcast_state()
        return True

    def action_pin_conversation(self, conv_id: str, pinned: bool) -> bool:
        conv = self._conversations.get(conv_id)
        if not conv:
            return False
        conv["pinned"] = bool(pinned)
        self._broadcast_state()
        return True

    def action_delete_conversation(self, conv_id: str) -> bool:
        if conv_id not in self._conversations:
            return False
        self._conversations.pop(conv_id, None)
        self._prune_session_headers()
        self._items = [it for it in self._items if it.get("conv_id") != conv_id]
        self._by_id = {it["id"]: it for it in self._items}
        if self._routing.get("target_conv_id") == conv_id:
            self._routing["target_conv_id"] = None
            self._routing["mode"] = "auto"
        self._broadcast_state()
        return True

    def action_merge_conversation(self, source_conv_id: str, target_conv_id: str) -> bool:
        if source_conv_id == target_conv_id:
            return False
        src = self._conversations.get(source_conv_id)
        dst = self._conversations.get(target_conv_id)
        if not src or not dst:
            return False
        offset_turn = int(dst.get("turn_counter", 0))
        max_turn = offset_turn
        for it in self._items:
            if it.get("conv_id") == source_conv_id:
                it["conv_id"] = target_conv_id
                it["turn_index"] = offset_turn + int(it.get("turn_index", 1))
                if it["turn_index"] > max_turn:
                    max_turn = it["turn_index"]
        dst["turn_counter"] = max_turn
        dst["updated_at"] = max(float(dst.get("updated_at", 0)), float(src.get("updated_at", 0)))
        self._conversations.pop(source_conv_id, None)
        for key, conv_id in self._session_header_map.items():
            if conv_id == source_conv_id:
                self._session_header_map[key] = target_conv_id
        if self._routing.get("target_conv_id") == source_conv_id:
            self._routing["target_conv_id"] = target_conv_id
        self._broadcast_state()
        return True

    def action_move_turn(self, conv_id: str, turn_index: int, target_conv_id: str) -> bool:
        if target_conv_id == "__new__":
            dst = self._create_conversation(title=f"拆分对话 #{self._conv_seq + 1}", custom_title=False)
            target_conv_id = dst["id"]
        dst = self._conversations.get(target_conv_id)
        if not dst or conv_id == target_conv_id:
            return False
        new_turn = int(dst.get("turn_counter", 0)) + 1
        moved = 0
        for it in self._items:
            if it.get("conv_id") == conv_id and int(it.get("turn_index", 1)) == int(turn_index):
                it["conv_id"] = target_conv_id
                it["turn_index"] = new_turn
                moved += 1
        if not moved:
            return False
        dst["turn_counter"] = new_turn
        dst["updated_at"] = time.time()
        self._prune_if_needed()
        self._broadcast_state()
        return True

    def action_clear(self, scope: str = "all") -> None:
        if scope == "all":
            pinned_ids = {cid for cid, c in self._conversations.items() if c.get("pinned")}
            self._conversations = {cid: c for cid, c in self._conversations.items() if cid in pinned_ids}
            self._prune_session_headers()
            self._items = [it for it in self._items if it.get("conv_id") in pinned_ids]
            self._by_id = {it["id"]: it for it in self._items}
            if self._routing.get("target_conv_id") not in self._conversations:
                self._routing["target_conv_id"] = None
                self._routing["mode"] = "auto"
        elif scope in self._conversations:
            self._items = [it for it in self._items if it.get("conv_id") != scope]
            self._by_id = {it["id"]: it for it in self._items}
            self._conversations[scope]["turn_counter"] = 0
        self._broadcast_state()

    @asynccontextmanager
    async def subscribe(self, on_overflow: Callable[[], None] | None = None):
        q: asyncio.Queue[str | None] = asyncio.Queue(maxsize=256)
        self._subscribers[q] = on_overflow
        try:
            yield q
        finally:
            self._subscribers.pop(q, None)


class ActivityMonitorMiddleware(Middleware):
    def __init__(self, hub: ActivityHub) -> None:
        self.hub = hub

    async def on_call_tool(self, context, call_next):
        msg = getattr(context, "message", None)
        tool_name = getattr(msg, "name", "unknown")
        raw_args = getattr(msg, "arguments", None)
        args = raw_args if isinstance(raw_args, dict) else {}

        is_verify = _is_synthetic_verify_call(tool_name, args)
        session_hdr = ""
        try:
            if getattr(get_access_token(), "client_id", None) == "loopback-test":
                is_verify = True
        except Exception:
            pass

        try:
            headers = {name.casefold(): value for name, value in (get_http_headers() or {}).items()}
            if headers.get("x-mcp-system-verify", "").strip().casefold() in ("1", "true"):
                is_verify = True
            session_hdr = (
                headers.get("mcp-session-id")
                or headers.get("x-conversation-id")
                or headers.get("x-gemini-conversation-id")
                or ""
            ).strip()
        except Exception:
            pass

        call_id = self.hub.start_call(
            tool_name,
            args,
            is_verify=is_verify,
            session_header=session_hdr,
        )
        try:
            result = await call_next(context)
        except asyncio.CancelledError:
            self.hub.finish_call(call_id, error="调用已取消")
            raise
        except Exception as exc:
            self.hub.finish_call(call_id, error=str(exc))
            raise

        is_err = bool(getattr(result, "is_error", False))
        structured = getattr(result, "structured_content", None)
        if is_err:
            err_text = ""
            for block in getattr(result, "content", None) or []:
                if getattr(block, "text", None):
                    err_text = block.text
                    break
            self.hub.finish_call(call_id, error=err_text or "Tool returned error")
        else:
            if structured is None:
                fallback = None
                for block in getattr(result, "content", None) or []:
                    text = getattr(block, "text", None)
                    if not isinstance(text, str):
                        continue
                    if fallback is None and text.strip():
                        fallback = text
                    try:
                        parsed = json.loads(text)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(parsed, dict):
                        structured = parsed
                        break
                if structured is None:
                    structured = fallback
            self.hub.finish_call(call_id, data=structured)
        return result


MONITOR_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="hud-token" content="__HUD_TOKEN__">
<title>Gemini MCP 实时工作台</title>
<style id="hudStyles">
  :root {
    color-scheme: dark light;
    --bg: #0d1017; --panel: #141923; --card: #181e2c; --card-hover: #1f2738;
    --border: #273047; --fg: #e7ecf6; --muted: #8b98b4; --accent: #4f8cff;
    --accent-soft: rgba(79,140,255,0.16); --ok: #2ecc71; --run: #f5a623;
    --err: #ff5c6c; --code-bg: #090c12; --shadow: 0 6px 22px rgba(0,0,0,0.35);
  }
  @media (prefers-color-scheme: light) {
    :root {
      --bg: #f3f6fb; --panel: #ffffff; --card: #ffffff; --card-hover: #f0f5ff;
      --border: #d9e1f0; --fg: #172033; --muted: #5c6b86; --accent: #2563eb;
      --accent-soft: rgba(37,99,235,0.12); --ok: #15803d; --run: #d97706;
      --err: #dc2626; --code-bg: #f1f5f9; --shadow: 0 6px 20px rgba(15,23,42,0.08);
    }
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  html, body { height: 100%; margin: 0; background: var(--bg); color: var(--fg); font-family: "Segoe UI", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif; font-size: 12.5px; line-height: 1.45; }
  button, input, select {
    font: inherit; color: var(--fg); background: var(--card); border: 1px solid var(--border);
    border-radius: 6px; padding: 4px 8px; outline: none;
  }
  button { cursor: pointer; display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; transition: border-color .12s, background .12s; }
  button:hover { border-color: var(--accent); background: var(--card-hover); }
  button.primary { background: var(--accent); color: #fff; border-color: var(--accent); font-weight: 600; }
  button.primary:hover { opacity: 0.92; }
  button.active-lock { background: rgba(245,166,35,0.18); border-color: var(--run); color: var(--run); font-weight: 600; }
  button.danger { border-color: var(--err); color: var(--err); }
  button.ghost { background: transparent; border-color: transparent; color: var(--muted); padding: 3px 6px; }
  button.ghost:hover { color: var(--fg); border-color: var(--border); background: var(--card); }

  .app-shell { display: flex; flex-direction: column; height: 100vh; overflow: hidden; }
  .topbar {
    background: var(--panel); border-bottom: 1px solid var(--border); padding: 8px 10px;
    display: flex; flex-direction: column; gap: 7px; flex-shrink: 0;
  }
  .top-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; flex-wrap: wrap; }
  .brand { font-weight: 700; font-size: 13px; display: flex; align-items: center; gap: 6px; }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--ok); display: inline-block; flex-shrink: 0; }
  .dot.offline { background: var(--err); }
  .focus-banner {
    padding: 6px 9px; border-radius: 7px; background: var(--code-bg); border: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }
  .focus-banner.running { border-color: var(--run); }
  .focus-banner.error { border-color: var(--err); color: var(--err); }
  .focus-main { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .pulse { display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: var(--run); margin-right: 6px; animation: blink 1s infinite; }
  @keyframes blink { 0%,100%{opacity:1;} 50%{opacity:.25;} }

  /* Compact conversation strip (always visible in floating / narrow windows, hidden on wide desktop layout) */
  .conv-strip-wrap { display: flex; align-items: center; gap: 5px; overflow-x: auto; padding-bottom: 2px; scrollbar-width: thin; }
  .conv-pill {
    padding: 4px 9px; border-radius: 999px; border: 1px solid var(--border); background: var(--card);
    font-size: 12px; cursor: pointer; display: inline-flex; align-items: center; gap: 5px; flex-shrink: 0; max-width: 190px;
  }
  .conv-pill:hover { border-color: var(--accent); }
  .conv-pill.selected { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); font-weight: 600; }
  .conv-pill .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .conv-pill .cnt { font-size: 10.5px; opacity: 0.78; padding: 0 5px; border-radius: 99px; background: var(--code-bg); }

  .workspace { display: flex; flex: 1; min-height: 0; overflow: hidden; }
  .sidebar {
    width: 225px; border-right: 1px solid var(--border); background: var(--panel);
    display: none; flex-direction: column; flex-shrink: 0;
  }
  @media (min-width: 700px) {
    .sidebar { display: flex; }
    .conv-strip-wrap { display: none; }
  }
  .side-head { padding: 8px; border-bottom: 1px solid var(--border); display: flex; gap: 5px; }
  .conv-list { flex: 1; overflow-y: auto; padding: 6px; display: flex; flex-direction: column; gap: 4px; }
  .conv-item {
    padding: 7px 8px; border-radius: 7px; border: 1px solid transparent; cursor: pointer;
    display: flex; flex-direction: column; gap: 3px;
  }
  .conv-item:hover { background: var(--card-hover); }
  .conv-item.selected { background: var(--accent-soft); border-color: var(--accent); }
  .conv-item-top { display: flex; align-items: center; justify-content: space-between; gap: 5px; font-weight: 600; }
  .conv-item-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .conv-item-sub { display: flex; justify-content: space-between; font-size: 11px; color: var(--muted); }

  .main-pane { flex: 1; display: flex; flex-direction: column; min-width: 0; overflow: hidden; }
  .conv-toolbar {
    padding: 7px 10px; background: var(--panel); border-bottom: 1px solid var(--border);
    display: flex; flex-direction: column; gap: 6px; flex-shrink: 0;
  }
  .conv-bar-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; flex-wrap: wrap; }
  .conv-heading { font-weight: 700; font-size: 13px; display: flex; align-items: center; gap: 6px; min-width: 0; }
  .conv-ws-tag { font-size: 11px; font-weight: 400; color: var(--muted); background: var(--code-bg); padding: 1px 6px; border-radius: 4px; border: 1px solid var(--border); }
  .inline-panel {
    display: flex; align-items: center; gap: 6px; padding: 5px 8px; border-radius: 6px;
    background: var(--code-bg); border: 1px solid var(--accent);
  }
  .filter-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; flex-wrap: wrap; }
  .chips { display: flex; gap: 4px; flex-wrap: wrap; }
  .chip {
    padding: 2px 8px; border-radius: 999px; font-size: 11.5px; border: 1px solid var(--border);
    background: var(--card); color: var(--muted); cursor: pointer;
  }
  .chip.active { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); font-weight: 600; }
  .search-input { width: 135px; padding: 3px 7px; font-size: 11.5px; }

  .feed { flex: 1; overflow-y: auto; padding: 9px 10px 24px; display: flex; flex-direction: column; gap: 9px; }
  .activity-feed { display: flex; flex-direction: column; gap: 9px; flex-shrink: 0; }
  .empty { text-align: center; color: var(--muted); padding: 34px 12px; }
  .job-section { background: var(--panel); border: 1px solid var(--border); border-radius: 9px; flex-shrink: 0; }
  .job-section > summary { cursor: pointer; font-weight: 700; padding: 6px 9px; }
  .job-list { display: grid; gap: 5px; max-height: min(34vh, 280px); overflow: auto; padding: 0 6px 6px; }
  .job-card { border: 1px solid var(--border); background: var(--bg); border-radius: 7px; min-width: 0; }
  .job-head { padding: 5px 7px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .job-command { flex: 1; min-width: 95px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 600; }
  .job-time { color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
  .job-console summary { cursor: pointer; padding: 2px 7px 4px; color: var(--muted); }
  .job-console pre { max-height: 130px; }
  .path-actions { display: flex; flex-wrap: wrap; gap: 3px; }
  .path-actions button { font-size: 11px; }

  /* Turn Group Card */
  .turn-card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 9px; overflow: hidden;
  }
  .turn-card.running { border-color: var(--run); }
  .turn-head {
    padding: 7px 10px; background: var(--card); border-bottom: 1px solid var(--border);
    display: flex; flex-direction: column; gap: 3px; cursor: pointer;
  }
  .turn-head:hover { background: var(--card-hover); }
  .turn-row1 { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .turn-title { font-weight: 700; font-size: 12.5px; display: flex; align-items: center; gap: 6px; }
  .turn-summary { font-size: 11.8px; color: var(--fg); opacity: 0.92; }
  .turn-meta { font-size: 11px; color: var(--muted); display: flex; align-items: center; gap: 6px; }
  .turn-steps { padding: 6px 8px; display: flex; flex-direction: column; gap: 5px; }
  .turn-card.collapsed .turn-steps { display: none; }
  .turn-card.collapsed .turn-head { border-bottom: none; }

  details.step {
    background: var(--bg); border: 1px solid var(--border); border-radius: 7px; overflow: hidden;
  }
  details.step[data-status="running"] { border-color: var(--run); }
  details.step[data-status="error"] { border-color: var(--err); }
  details.step > summary {
    list-style: none; cursor: pointer; padding: 6px 8px; display: flex; flex-direction: column; gap: 2px;
  }
  details.step > summary::-webkit-details-marker { display: none; }
  details.step > summary:hover { background: var(--card-hover); }
  .s-row1 { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .s-title { font-weight: 600; word-break: break-all; }
  .badge { font-size: 10.5px; padding: 0 6px; border-radius: 999px; border: 1px solid var(--border); color: var(--muted); white-space: nowrap; }
  .badge.running { color: var(--run); border-color: var(--run); font-weight: 600; }
  .badge.done { color: var(--ok); }
  .badge.error { color: var(--err); border-color: var(--err); }
  .s-row2 { display: flex; justify-content: space-between; gap: 6px; font-size: 11px; color: var(--muted); }
  pre {
    margin: 0; padding: 7px 9px; background: var(--code-bg); border-top: 1px solid var(--border);
    font-size: 11px; white-space: pre-wrap; word-break: break-word; max-height: 220px; overflow: auto;
    font-family: Consolas, "Cascadia Mono", monospace;
  }
  .toast {
    position: fixed; bottom: 12px; right: 12px; background: var(--accent); color: #fff;
    padding: 6px 12px; border-radius: 7px; font-size: 12px; font-weight: 600; box-shadow: var(--shadow);
    opacity: 0; pointer-events: none; transition: opacity .18s; z-index: 99;
  }
  .toast.show { opacity: 1; }
</style>
</head>
<body>
<div id="appRoot"></div>
<script>
const hudTitle = document.title;
const hudToken = document.querySelector('meta[name="hud-token"]').content;
const store = {
  conversations: [],
  items: [],
  jobs: [],
  selectedConvId: '__auto_follow__',
  filter: 'all',
  notifications: false,
  badgeCount: 0,
  routing: { mode: 'auto', target_conv_id: null, force_next_new: false, hide_verify: true },
  online: true,
  views: new Set(),
};

function fmtMs(ms) {
  if (ms == null) return '';
  return ms < 1000 ? `${ms}ms` : `${(ms / 1000).toFixed(1)}s`;
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function apiPost(path, body = {}) {
  const r = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-HUD-Token': hudToken },
    body: JSON.stringify(body),
  });
  return r.json();
}

function selectConversation(id) {
  if (id !== store.selectedConvId) {
    for (const view of store.views) view.inlineMode = null;
    store.selectedConvId = id;
  }
}

function jobIsActive(job) {
  return job.status === 'running' || job.status === 'stopping';
}

function sortJobs(a, b) {
  return Number(jobIsActive(b)) - Number(jobIsActive(a))
    || (b.finished_at ?? b.started_at) - (a.finished_at ?? a.started_at);
}

let audioContext;
function updateTitles() {
  const title = store.badgeCount ? '(' + store.badgeCount + ') ' + hudTitle : hudTitle;
  for (const view of store.views) view.doc.title = title;
}

function clearNotifications() {
  if (!store.badgeCount) return;
  store.badgeCount = 0;
  updateTitles();
}

function toggleNotifications() {
  store.notifications = !store.notifications;
  if (!store.notifications) {
    clearNotifications();
    for (const timeout of turnAlerts.values()) clearTimeout(timeout);
    turnAlerts.clear();
  } else if (window.AudioContext) {
    try {
      audioContext ??= new AudioContext();
      audioContext.resume().catch(() => {});
    } catch {}
  }
  renderAllViews();
}

function signalCompletion(error) {
  if (!store.notifications) return;
  store.badgeCount++;
  updateTitles();
  if (audioContext?.state !== 'running') return;
  const tone = audioContext.createOscillator();
  const volume = audioContext.createGain();
  const now = audioContext.currentTime;
  tone.frequency.setValueAtTime(error ? 440 : 660, now);
  tone.frequency.setValueAtTime(error ? 280 : 880, now + 0.10);
  volume.gain.setValueAtTime(0.10, now);
  volume.gain.exponentialRampToValueAtTime(0.001, now + 0.24);
  tone.connect(volume).connect(audioContext.destination);
  tone.start(now);
  tone.stop(now + 0.24);
}

const turnAlerts = new Map();
function trackTurn(item, previous) {
  if (!store.notifications || (store.routing.hide_verify && item.conv_id === 'conv_system_verify')) return;
  const key = item.conv_id + ':' + item.turn_index;
  clearTimeout(turnAlerts.get(key));
  turnAlerts.delete(key);
  if (item.status === 'running' || previous?.status !== 'running') return;
  const steps = store.items.filter(step => step.conv_id === item.conv_id && step.turn_index === item.turn_index);
  if (steps.length < 2) return;
  if (item.status === 'error') {
    signalCompletion(true);
  } else if (!steps.some(step => step.status === 'running' || step.status === 'error')) {
    turnAlerts.set(key, setTimeout(() => {
      turnAlerts.delete(key);
      if (store.conversations.some(conv => conv.id === item.conv_id)) signalCompletion(false);
    }, 2000));
  }
}

function summarizeTurn(steps) {
  const reads = steps.filter(s => s.category === 'read').length;
  const writes = steps.filter(s => s.category === 'write');
  const cmds = steps.filter(s => s.category === 'cmd');
  const errs = steps.filter(s => s.status === 'error').length;
  const running = steps.find(s => s.status === 'running');
  if (running) {
    return `正在执行第 ${steps.length} 步：${running.icon} ${running.title}`;
  }
  const parts = [`共 ${steps.length} 步`];
  if (reads) parts.push(`探索/读取 ${reads} 次`);
  if (writes.length) parts.push(`修改/文件操作 ${writes.length} 次`);
  if (cmds.length) {
    const lastCmd = cmds[cmds.length - 1];
    parts.push(`终端 ${cmds.length} 次 (${lastCmd.result_summary})`);
  }
  if (errs) parts.push(`异常 ${errs} 处`);
  return parts.join(' · ');
}

function buildMarkdownReport(conv, items) {
  const lines = [`# 执行摘要：${conv ? conv.title : '全部对话'}`, ''];
  if (conv?.workspace_hint) lines.push(`- 工作目录：\`${conv.workspace_hint}\``);
  lines.push(`- 导出时间：${new Date().toLocaleString('zh-CN')}`, '');
  const byTurn = new Map();
  items.slice().sort((a, b) => a.id - b.id).forEach(it => {
    const k = `${it.conv_id}#${it.turn_index || 1}`;
    if (!byTurn.has(k)) byTurn.set(k, []);
    byTurn.get(k).push(it);
  });
  let idx = 1;
  for (const steps of byTurn.values()) {
    lines.push(`## 第 ${idx++} 轮（${summarizeTurn(steps)}）`);
    for (const s of steps) {
      lines.push(`- ${s.icon} **${s.title}** — ${s.result_summary} (${fmtMs(s.duration_ms)})`);
    }
    lines.push('');
  }
  return lines.join('\n');
}

class HudView {
  constructor(doc, isPip = false) {
    this.doc = doc;
    this.isPip = isPip;
    this.search = '';
    this.inlineMode = null; // null | 'rename' | 'merge' | 'confirm_delete'
    this.collapsedTurns = new Set();
    this.openSteps = new Set();
    this.jobCards = new Map();
    this.mountShell();
    this.doc.defaultView.addEventListener('focus', clearNotifications);
  }

  effectiveConvId(visibleConvs) {
    if (store.selectedConvId === '__all__') return '__all__';
    if (store.selectedConvId === '__auto_follow__') {
      const visibleIds = new Set(visibleConvs.map(conv => conv.id));
      const runningItem = store.items.findLast(x => x.status === 'running' && visibleIds.has(x.conv_id));
      if (runningItem) return runningItem.conv_id;
      if (visibleIds.has(store.routing.target_conv_id)) {
        return store.routing.target_conv_id;
      }
      return visibleConvs[0]?.id || '__all__';
    }
    if (visibleConvs.some(c => c.id === store.selectedConvId)) return store.selectedConvId;
    return visibleConvs[0]?.id || '__all__';
  }

  toast(msg) {
    const el = this.doc.getElementById('hudToast');
    if (!el) return;
    el.textContent = msg;
    el.classList.add('show');
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => el.classList.remove('show'), 1800);
  }

  mountShell() {
    const root = this.doc.getElementById('appRoot');
    root.innerHTML = `
      <div class="app-shell">
        <div class="topbar">
          <div class="top-row">
            <div class="brand">
              <span id="connDot" class="dot"></span>
              <span>Gemini MCP 实时工作台</span>
            </div>
            <div style="display:flex;gap:5px;align-items:center;flex-wrap:wrap;">
              <button data-act="new-conv" title="切分一个新对话（在 Gemini 新开聊天时点一下）">➕ 新对话</button>
              <button id="lockModeBtn" data-act="toggle-lock" title="把后续所有 Gemini 工具调用固定归入当前选中对话">🎯 自动分流</button>
              <button id="toggleVerifyBtn" class="ghost" data-act="toggle-verify" title="显示或隐藏系统连接自检记录" style="display:none">🧪</button>
              <button id="notifyBtn" class="ghost" data-act="toggle-notify" aria-pressed="false" title="任务和多步骤操作完成提醒">🔔</button>
              ${this.isPip ? '' : '<button data-act="open-pip" class="primary" title="弹出置顶悬浮小窗（支持完整按对话分类操作）">📌 置顶悬浮窗</button>'}
            </div>
          </div>
          <div id="focusBanner" class="focus-banner">
            <div id="focusText" class="focus-main">空闲待命 · 等待 Gemini Desktop 调用工具…</div>
            <div id="focusTimer" style="font-size:11.5px;color:var(--muted);white-space:nowrap;"></div>
          </div>
          <div id="convStrip" class="conv-strip-wrap"></div>
        </div>

        <div class="workspace">
          <aside class="sidebar">
            <div class="side-head">
              <button data-act="select-conv" data-cid="__all__" style="flex:1;justify-content:center;">🗂️ 全部对话汇总</button>
              <button data-act="new-conv" title="新建对话分组">➕</button>
            </div>
            <div id="sideConvList" class="conv-list"></div>
          </aside>

          <section class="main-pane">
            <div id="convToolbar" class="conv-toolbar"></div>
            <div class="feed">
              <details id="jobSection" class="job-section" open hidden>
                <summary id="jobTitle">⚙️ 后台长任务</summary>
                <div id="jobList" class="job-list"></div>
              </details>
              <div id="feedPane" class="activity-feed"></div>
            </div>
          </section>
        </div>
      </div>
      <div id="hudToast" class="toast"></div>
    `;

    root.addEventListener('click', ev => this.handleClick(ev));
    root.addEventListener('toggle', ev => {
      if (!ev.target.matches('details.step')) return;
      const id = Number(ev.target.dataset.id);
      if (ev.target.open) this.openSteps.add(id);
      else this.openSteps.delete(id);
    }, true);
    root.addEventListener('input', ev => {
      if (ev.target.id === 'searchBox') {
        this.search = ev.target.value;
        this.renderFeedOnly();
      }
    });
    root.addEventListener('keydown', ev => {
      if (ev.target.id === 'renameInput' && ev.key === 'Enter') {
        this.submitRename();
      } else if (ev.target.id === 'renameInput' && ev.key === 'Escape') {
        this.inlineMode = null;
        this.render();
      }
    });
    root.addEventListener('change', ev => {
      const sel = ev.target.closest('select[data-act="move-turn"]');
      if (sel && sel.value) {
        const cid = sel.dataset.cid;
        const tidx = Number(sel.dataset.tidx);
        const dst = sel.value;
        sel.value = '';
        apiPost('/api/turns/move', { conv_id: cid, turn_index: tidx, target_conv_id: dst })
          .then(() => this.toast('已移动该轮操作'));
      }
    });
  }

  async submitRename() {
    const inp = this.doc.getElementById('renameInput');
    const cid = inp?.dataset.cid;
    const val = inp?.value?.trim();
    if (cid && val) {
      await apiPost('/api/conversations/rename', { conv_id: cid, title: val });
      this.inlineMode = null;
      this.toast('已重命名对话');
    }
  }

  async handleClick(ev) {
    clearNotifications();
    const btn = ev.target.closest('[data-act]');
    const stepEl = ev.target.closest('details.step');

    if (!btn) {
      const turnHead = ev.target.closest('.turn-head');
      if (turnHead && !ev.target.closest('select')) {
        const key = turnHead.dataset.tkey;
        if (this.collapsedTurns.has(key)) this.collapsedTurns.delete(key);
        else this.collapsedTurns.add(key);
        this.renderFeedOnly();
      }
      return;
    }

    const act = btn.dataset.act;
    if (act === 'open-pip') {
      openPipWindow();
    } else if (act === 'toggle-notify') {
      toggleNotifications();
    } else if (act === 'path-action') {
      ev.preventDefault();
      try {
        const action = btn.dataset.action;
        const res = await apiPost('/api/path/action', { path: stepEl.dataset.path, action });
        this.toast(res.ok ? { open: '已打开', reveal: '已定位', copy: '已复制路径' }[action] : (res.error || '路径操作失败'));
      } catch {
        this.toast('路径操作失败');
      }
    } else if (act === 'stop-job') {
      btn.disabled = true;
      try {
        const res = await apiPost('/api/jobs/stop', { job_id: btn.dataset.job });
        if (res.ok) applyJob(res.job);
        else this.toast(res.error || '终止任务失败');
      } catch {
        this.toast('终止任务失败');
      } finally {
        btn.disabled = false;
      }
    } else if (act === 'select-conv') {
      selectConversation(btn.dataset.cid);
      renderAllViews();
      if (store.selectedConvId !== '__all__') {
        await apiPost('/api/conversations/routing', { target_conv_id: store.selectedConvId });
      }
    } else if (act === 'new-conv') {
      const res = await apiPost('/api/conversations/new', { lock: store.routing.mode === 'locked' });
      if (res.conversation?.id) {
        selectConversation(res.conversation.id);
        this.inlineMode = 'rename';
      }
      this.toast('已新建对话分组，后续调用将归入此处');
      renderAllViews();
    } else if (act === 'toggle-lock') {
      const visible = this.getVisibleConvs();
      const curId = this.effectiveConvId(visible);
      if (store.routing.mode === 'locked') {
        await apiPost('/api/conversations/routing', { mode: 'auto' });
        this.toast('已切换为：智能按项目/时间自动分流');
      } else {
        let targetId = curId !== '__all__' ? curId : (visible[0]?.id || null);
        if (!targetId) {
          const created = await apiPost('/api/conversations/new', { lock: true });
          targetId = created.conversation?.id;
        } else {
          await apiPost('/api/conversations/routing', { mode: 'locked', target_conv_id: targetId });
        }
        selectConversation(targetId || '__auto_follow__');
        this.toast('已锁定：后续所有调用固定归入当前对话');
      }
      renderAllViews();
    } else if (act === 'toggle-verify') {
      await apiPost('/api/conversations/routing', { hide_verify: !store.routing.hide_verify });
      this.toast(store.routing.hide_verify ? '已显示系统自检记录' : '已隐藏系统自检记录');
    } else if (act === 'filter') {
      store.filter = btn.dataset.val;
      renderAllViews();
    } else if (act === 'pin-conv') {
      const cid = btn.dataset.cid;
      const conv = store.conversations.find(c => c.id === cid);
      if (conv) {
        await apiPost('/api/conversations/pin', { conv_id: cid, pinned: !conv.pinned });
      }
    } else if (act === 'start-rename') {
      this.inlineMode = this.inlineMode === 'rename' ? null : 'rename';
      this.render();
      const inp = this.doc.getElementById('renameInput');
      if (inp) { inp.focus(); inp.select(); }
    } else if (act === 'save-rename') {
      await this.submitRename();
    } else if (act === 'start-merge') {
      this.inlineMode = this.inlineMode === 'merge' ? null : 'merge';
      this.render();
    } else if (act === 'confirm-merge') {
      const sel = this.doc.getElementById('mergeTargetSelect');
      const src = btn.dataset.cid;
      const dst = sel?.value;
      if (src && dst) {
        await apiPost('/api/conversations/merge', { source_conv_id: src, target_conv_id: dst });
        selectConversation(dst);
        this.inlineMode = null;
        this.toast('已合并对话记录');
        renderAllViews();
      }
    } else if (act === 'ask-delete') {
      this.inlineMode = this.inlineMode === 'confirm_delete' ? null : 'confirm_delete';
      this.render();
    } else if (act === 'do-delete') {
      const cid = btn.dataset.cid;
      this.inlineMode = null;
      if (cid === '__all__') {
        await apiPost('/api/clear', { scope: 'all' });
        selectConversation('__auto_follow__');
        this.toast('已清空未置顶历史');
      } else if (cid) {
        await apiPost('/api/conversations/delete', { conv_id: cid });
        selectConversation('__auto_follow__');
        this.toast('已删除该对话');
      }
      renderAllViews();
    } else if (act === 'cancel-inline') {
      this.inlineMode = null;
      this.render();
    } else if (act === 'copy-md') {
      const cid = btn.dataset.cid;
      const conv = store.conversations.find(c => c.id === cid) || null;
      const list = cid === '__all__' ? store.items : store.items.filter(i => i.conv_id === cid);
      const md = buildMarkdownReport(conv, list);
      try {
        await this.doc.defaultView.navigator.clipboard.writeText(md);
        this.toast('已复制 Markdown 执行摘要');
      } catch {
        this.toast('复制失败，请聚焦窗口后重试');
      }
    }
  }

  getVisibleConvs() {
    return store.conversations.filter(c => !(store.routing.hide_verify && c.kind === 'verify'));
  }

  render() {
    const dot = this.doc.getElementById('connDot');
    if (dot) dot.classList.toggle('offline', !store.online);

    const visibleConvs = this.getVisibleConvs();
    const curId = this.effectiveConvId(visibleConvs);

    // Lock button & Verify button state
    const lockBtn = this.doc.getElementById('lockModeBtn');
    if (lockBtn) {
      const locked = store.routing.mode === 'locked' && store.routing.target_conv_id;
      lockBtn.className = locked ? 'active-lock' : '';
      lockBtn.textContent = locked ? '🔒 已锁定当前对话' : '🎯 智能自动分流';
    }
    const vBtn = this.doc.getElementById('toggleVerifyBtn');
    if (vBtn) {
      const verifyCount = store.conversations.find(c => c.id === 'conv_system_verify')?.stats?.total || 0;
      vBtn.textContent = verifyCount > 0 ? `🧪 自检 ${verifyCount}` : '🧪';
      vBtn.style.display = verifyCount === 0 && store.routing.hide_verify ? 'none' : '';
      vBtn.style.opacity = store.routing.hide_verify ? '0.45' : '1';
      vBtn.title = store.routing.hide_verify ? '当前已隐藏系统自检（点击显示）' : '正在显示系统自检（点击隐藏）';
    }
    const notify = this.doc.getElementById('notifyBtn');
    notify.setAttribute('aria-pressed', String(store.notifications));
    notify.title = store.notifications ? '关闭声音与标题提醒' : '开启声音与标题提醒';
    notify.style.opacity = store.notifications ? '1' : '0.55';

    this.renderFocusBanner();
    this.renderConvStrip(visibleConvs, curId);
    this.renderSidebar(visibleConvs, curId);
    this.renderConvToolbar(visibleConvs, curId);
    this.renderFeedOnly(visibleConvs, curId);
    this.renderJobs();
  }

  renderJobs() {
    const section = this.doc.getElementById('jobSection');
    const list = this.doc.getElementById('jobList');
    section.hidden = store.jobs.length === 0;
    const activeCount = store.jobs.filter(jobIsActive).length;
    this.doc.getElementById('jobTitle').textContent = activeCount ? '⚙️ 后台长任务 · ' + activeCount + ' 个运行中' : '⚙️ 后台长任务';
    const retained = new Set(store.jobs.map(job => job.job_id));
    for (const [id, card] of this.jobCards) {
      if (!retained.has(id)) {
        card.remove();
        this.jobCards.delete(id);
      }
    }
    const labels = { running: '运行中', stopping: '正在终止', completed: '已完成', failed: '失败', stopped: '已停止' };
    const colors = { running: 'running', stopping: 'running', completed: 'done', failed: 'error' };
    const jobs = store.jobs.slice().sort(sortJobs);
    for (const [index, job] of jobs.entries()) {
      let card = this.jobCards.get(job.job_id);
      if (!card) {
        card = this.doc.createElement('article');
        card.className = 'job-card';
        card.innerHTML = `
          <div class="job-head">
            <span class="job-command"></span><span class="badge"></span><span class="job-time"></span>
            <button class="ghost danger" data-act="stop-job">⏹ 终止任务</button>
          </div>
          <details class="job-console"><summary>stdout / stderr</summary><pre></pre></details>
        `;
        card.querySelector('button').dataset.job = job.job_id;
        this.jobCards.set(job.job_id, card);
      }
      if (list.children[index] !== card) list.insertBefore(card, list.children[index] || null);
      const command = card.querySelector('.job-command');
      command.textContent = job.command;
      command.title = (job.cwd || '') + '\n' + job.command;
      const badge = card.querySelector('.badge');
      badge.textContent = labels[job.status] || job.status;
      badge.className = 'badge ' + (colors[job.status] || '');
      card.querySelector('button').hidden = job.status !== 'running';
      const consoleOutput = card.querySelector('pre');
      const output = [job.stdout && 'stdout\n' + job.stdout, job.stderr && 'stderr\n' + job.stderr]
        .filter(Boolean).join('\n\n') || '暂无输出';
      if (consoleOutput.textContent !== output) {
        const follow = consoleOutput.scrollHeight - consoleOutput.scrollTop - consoleOutput.clientHeight < 8;
        consoleOutput.textContent = output;
        if (follow) consoleOutput.scrollTop = consoleOutput.scrollHeight;
      }
      if (!jobIsActive(job)) card.querySelector('.job-time').textContent = fmtMs(1000 * job.elapsed_seconds);
    }
    this.renderJobTimers();
  }

  renderJobTimers() {
    for (const job of store.jobs) {
      if (!jobIsActive(job)) continue;
      const timer = this.jobCards.get(job.job_id)?.querySelector('.job-time');
      if (timer) timer.textContent = fmtMs(Math.max(0, Date.now() - job.started_at * 1000));
    }
  }

  renderFocusBanner() {
    const banner = this.doc.getElementById('focusBanner');
    const textEl = this.doc.getElementById('focusText');
    const timerEl = this.doc.getElementById('focusTimer');
    if (!banner) return;

    const visibleItems = store.routing.hide_verify
      ? store.items.filter(x => x.conv_id !== 'conv_system_verify')
      : store.items;
    const running = visibleItems.slice().reverse().find(x => x.status === 'running');
    const last = visibleItems[visibleItems.length - 1];
    banner.classList.toggle('error', !running && last?.status === 'error');
    if (running) {
      const conv = store.conversations.find(c => c.id === running.conv_id);
      const prefix = conv ? `[${conv.title}] ` : '';
      banner.classList.add('running');
      textEl.innerHTML = `<span class="pulse"></span>${esc(prefix + running.icon + ' ' + running.title)}`;
      timerEl.textContent = fmtMs(Math.max(0, Date.now() - Math.round(running.started_at * 1000)));
    } else {
      banner.classList.remove('running');
      if (last) {
        const conv = store.conversations.find(c => c.id === last.conv_id);
        const prefix = conv ? `[${conv.title}] ` : '';
        const label = last.status === 'error' ? '最近异常：' : '最近完成：';
        textEl.textContent = `${label}${prefix}${last.icon} ${last.title}`;
        timerEl.textContent = fmtMs(last.duration_ms);
      } else {
        textEl.textContent = '空闲待命 · 等待 Gemini Desktop 调用工具…';
        timerEl.textContent = '';
      }
    }
  }

  renderConvStrip(visibleConvs, curId) {
    const strip = this.doc.getElementById('convStrip');
    if (!strip) return;
    const totalCalls = visibleConvs.reduce((s, c) => s + (c.stats?.total || 0), 0);
    const pills = [
      `<div class="conv-pill ${curId === '__all__' ? 'selected' : ''}" data-act="select-conv" data-cid="__all__">
        <span class="name">🗂️ 全部</span><span class="cnt">${totalCalls}</span>
      </div>`
    ];
    for (const c of visibleConvs) {
      const isRun = (c.stats?.running || 0) > 0;
      const pinIcon = c.pinned ? '📌 ' : (c.kind === 'verify' ? '🧪 ' : '');
      pills.push(`
        <div class="conv-pill ${curId === c.id ? 'selected' : ''}" data-act="select-conv" data-cid="${esc(c.id)}" title="${esc(c.title)}">
          ${isRun ? '<span class="pulse" style="margin-right:2px;"></span>' : ''}
          <span class="name">${esc(pinIcon + c.title)}</span>
          <span class="cnt">${c.stats?.total || 0}</span>
        </div>
      `);
    }
    strip.innerHTML = pills.join('');
  }

  renderSidebar(visibleConvs, curId) {
    const listEl = this.doc.getElementById('sideConvList');
    if (!listEl) return;
    if (visibleConvs.length === 0) {
      listEl.innerHTML = '<div class="empty" style="padding:18px 6px;">暂无对话分组</div>';
      return;
    }
    listEl.innerHTML = visibleConvs.map(c => {
      const isRun = (c.stats?.running || 0) > 0;
      const t = new Date((c.updated_at || c.created_at) * 1000).toLocaleTimeString('zh-CN', { hour12: false });
      const ws = c.workspace_hint ? esc(c.workspace_hint.split('\\').pop() || c.workspace_hint) : '未限定目录';
      return `
        <div class="conv-item ${curId === c.id ? 'selected' : ''}" data-act="select-conv" data-cid="${esc(c.id)}">
          <div class="conv-item-top">
            <span class="conv-item-title">${isRun ? '<span class="pulse"></span>' : ''}${c.pinned ? '📌 ' : ''}${esc(c.title)}</span>
            <span class="badge">${c.stats?.total || 0}</span>
          </div>
          <div class="conv-item-sub">
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${ws}</span>
            <span>${esc(t)}</span>
          </div>
        </div>
      `;
    }).join('');
  }

  renderConvToolbar(visibleConvs, curId) {
    const bar = this.doc.getElementById('convToolbar');
    if (!bar) return;
    const activeSearch = this.doc.activeElement?.id === 'searchBox';
    const conv = curId === '__all__' ? null : visibleConvs.find(c => c.id === curId);

    let actionRow = '';
    if (conv) {
      const otherConvs = visibleConvs.filter(c => c.id !== conv.id && c.kind !== 'verify');
      actionRow = `
        <div class="conv-bar-row">
          <div class="conv-heading">
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${conv.pinned ? '📌 ' : '💬 '}${esc(conv.title)}</span>
            ${conv.workspace_hint ? `<span class="conv-ws-tag" title="自动识别的项目路径">${esc(conv.workspace_hint)}</span>` : ''}
          </div>
          <div style="display:flex;gap:4px;flex-wrap:wrap;">
            <button class="ghost" data-act="pin-conv" data-cid="${esc(conv.id)}" title="${conv.pinned ? '取消置顶' : '置顶该对话'}">${conv.pinned ? '📌 已置顶' : '📍 置顶'}</button>
            <button class="ghost" data-act="start-rename" title="重命名此对话">✏️ 改名</button>
            ${otherConvs.length ? `<button class="ghost" data-act="start-merge" title="将此对话的操作合并到另一个对话">🔀 合并</button>` : ''}
            <button class="ghost" data-act="copy-md" data-cid="${esc(conv.id)}" title="复制本对话 Markdown 执行摘要">📋 摘要</button>
            <button class="ghost" data-act="ask-delete" title="删除此对话全部记录">🗑️</button>
          </div>
        </div>
      `;
    } else {
      actionRow = `
        <div class="conv-bar-row">
          <div class="conv-heading"><span>🗂️ 全部对话操作汇总（${visibleConvs.length} 个对话）</span></div>
          <div style="display:flex;gap:4px;">
            <button class="ghost" data-act="copy-md" data-cid="__all__">📋 复制全部摘要</button>
            <button class="ghost" data-act="ask-delete">🗑️ 清空历史</button>
          </div>
        </div>
      `;
    }

    let inlineHtml = '';
    if (this.inlineMode === 'rename' && conv) {
      inlineHtml = `
        <div class="inline-panel">
          <input id="renameInput" data-cid="${esc(conv.id)}" value="${esc(conv.title)}" style="flex:1;min-width:0;" placeholder="输入对话名称（回车保存）">
          <button class="primary" data-act="save-rename">保存</button>
          <button data-act="cancel-inline">取消</button>
        </div>
      `;
    } else if (this.inlineMode === 'merge' && conv) {
      const otherConvs = visibleConvs.filter(c => c.id !== conv.id && c.kind !== 'verify');
      inlineHtml = `
        <div class="inline-panel">
          <span>合并到：</span>
          <select id="mergeTargetSelect" style="flex:1;min-width:0;">
            ${otherConvs.map(o => `<option value="${esc(o.id)}">${esc(o.title)}</option>`).join('')}
          </select>
          <button class="primary" data-act="confirm-merge" data-cid="${esc(conv.id)}">确认合并</button>
          <button data-act="cancel-inline">取消</button>
        </div>
      `;
    } else if (this.inlineMode === 'confirm_delete') {
      const targetId = conv ? conv.id : '__all__';
      const label = conv ? `确定删除「${conv.title}」吗？` : '确定清空全部未置顶对话记录吗？';
      inlineHtml = `
        <div class="inline-panel" style="border-color:var(--err);">
          <span style="flex:1;">${esc(label)}</span>
          <button class="danger" data-act="do-delete" data-cid="${esc(targetId)}">确认删除</button>
          <button data-act="cancel-inline">取消</button>
        </div>
      `;
    }

    const filters = [
      ['all', '全部'],
      ['write', '✏️ 改动'],
      ['cmd', '⚡ 终端'],
      ['error', '❌ 报错'],
    ];
    const filterRow = `
      <div class="filter-row">
        <div class="chips">
          ${filters.map(([k, lbl]) => `<span class="chip ${store.filter === k ? 'active' : ''}" data-act="filter" data-val="${k}">${lbl}</span>`).join('')}
        </div>
        ${activeSearch ? '' : `<input id="searchBox" class="search-input" value="${esc(this.search)}" placeholder="过滤路径/命令…">`}
      </div>
    `;

    if (activeSearch) {
      // Preserve focused search input while updating header rows
      const oldInput = this.doc.getElementById('searchBox');
      bar.innerHTML = actionRow + inlineHtml + `<div class="filter-row"><div class="chips">${filters.map(([k, lbl]) => `<span class="chip ${store.filter === k ? 'active' : ''}" data-act="filter" data-val="${k}">${lbl}</span>`).join('')}</div><span id="searchSlot"></span></div>`;
      this.doc.getElementById('searchSlot').replaceWith(oldInput);
      oldInput.focus();
    } else {
      bar.innerHTML = actionRow + inlineHtml + filterRow;
    }
  }

  renderFeedOnly(visibleConvsArg, curIdArg) {
    const feed = this.doc.getElementById('feedPane');
    if (!feed) return;
    const visibleConvs = visibleConvsArg || this.getVisibleConvs();
    const curId = curIdArg || this.effectiveConvId(visibleConvs);
    const visibleConvSet = new Set(visibleConvs.map(c => c.id));
    const q = this.search.trim().toLowerCase();

    const filtered = store.items.filter(it => {
      if (!visibleConvSet.has(it.conv_id)) return false;
      if (curId !== '__all__' && it.conv_id !== curId) return false;
      if (store.filter === 'write' && it.category !== 'write') return false;
      if (store.filter === 'cmd' && it.category !== 'cmd') return false;
      if (store.filter === 'error' && it.status !== 'error') return false;
      if (q) {
        const hay = `${it.title} ${it.subtitle} ${it.result_summary} ${it.tool} ${it.preview} ${it.target_path || ''}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (filtered.length === 0) {
      feed.innerHTML = `<div class="empty">${
        visibleConvs.length === 0
          ? '当 Gemini Desktop 开始读取、搜索、编辑文件或执行终端命令时，会自动按对话归类并实时生成轮次执行摘要。'
          : '当前筛选条件下没有操作记录（可在上方切换对话或点「➕ 新对话」预建分组）。'
      }</div>`;
      return;
    }

    // Group into Turns (conv_id + turn_index), newest turn first
    const turnMap = new Map();
    for (const it of filtered) {
      const tkey = `${it.conv_id}::${it.turn_index || 1}`;
      if (!turnMap.has(tkey)) {
        turnMap.set(tkey, {
          key: tkey,
          conv_id: it.conv_id,
          turn_index: it.turn_index || 1,
          steps: [],
          latest_id: it.id,
        });
      }
      const g = turnMap.get(tkey);
      g.steps.push(it);
      if (it.id > g.latest_id) g.latest_id = it.id;
    }

    const turns = Array.from(turnMap.values()).sort((a, b) => b.latest_id - a.latest_id);
    const otherTargets = visibleConvs.filter(c => c.kind !== 'verify');

    feed.innerHTML = turns.map(t => {
      const stepsAsc = t.steps.slice().sort((a, b) => a.id - b.id);
      const isRun = stepsAsc.some(s => s.status === 'running');
      const totalDur = stepsAsc.reduce((acc, s) => acc + (s.duration_ms || 0), 0);
      const convObj = store.conversations.find(c => c.id === t.conv_id);
      const convBadge = curId === '__all__' && convObj ? `<span class="badge" style="color:var(--accent);border-color:var(--accent);">${esc(convObj.title)}</span>` : '';
      const collapsed = this.collapsedTurns.has(t.key) && !isRun ? 'collapsed' : '';
      const firstTime = stepsAsc[0]?.time_str || '';

      const moveOptions = otherTargets
        .filter(c => c.id !== t.conv_id)
        .map(c => `<option value="${esc(c.id)}">移入：${esc(c.title)}</option>`)
        .join('');

      const stepsHtml = stepsAsc.slice().reverse().map(s => {
        const dur = s.status === 'running' ? '执行中…' : fmtMs(s.duration_ms);
        const sub = [s.subtitle, s.result_summary].filter(Boolean).join(' · ');
        const openAttr = this.openSteps.has(s.id) ? ' open' : '';
        const pathActions = s.target_path ? `<div class="path-actions">
          <button class="ghost" data-act="path-action" data-action="reveal">📂 定位</button>
          <button class="ghost" data-act="path-action" data-action="open">📄 打开</button>
          <button class="ghost" data-act="path-action" data-action="copy">📋 复制路径</button>
        </div>` : '';
        const pre = s.preview ? `<pre>${esc(s.preview)}</pre>` : '';
        return `
          <details class="step" data-id="${s.id}" data-status="${s.status}" data-path="${esc(s.target_path)}"${openAttr}>
            <summary>
              <div class="s-row1">
                <span class="s-title">${esc(s.icon + ' ' + s.title)}</span>
                <span class="badge ${s.status}">${esc(dur)}</span>
              </div>
              <div class="s-row2">
                <span>${esc(sub)}</span>
                <span>${esc(s.time_str)} · ${esc(s.tool)}</span>
              </div>
              ${pathActions}
            </summary>${pre}
          </details>
        `;
      }).join('');

      return `
        <div class="turn-card ${isRun ? 'running' : ''} ${collapsed}">
          <div class="turn-head" data-tkey="${esc(t.key)}">
            <div class="turn-row1">
              <div class="turn-title">
                <span>${collapsed ? '▶' : '▼'} 第 ${t.turn_index} 轮执行摘要</span>
                ${convBadge}
              </div>
              <div class="turn-meta">
                <span>${esc(firstTime)}</span>
                <span>· ${isRun ? '运行中' : fmtMs(totalDur)}</span>
                <select data-act="move-turn" data-cid="${esc(t.conv_id)}" data-tidx="${t.turn_index}" style="padding:1px 4px;font-size:10.5px;" title="把这一轮归类到其他对话">
                  <option value="">⇄ 归类</option>
                  <option value="__new__">➕ 拆分为新对话</option>
                  ${moveOptions}
                </select>
              </div>
            </div>
            <div class="turn-summary">${esc(summarizeTurn(stepsAsc))}</div>
          </div>
          <div class="turn-steps">${stepsHtml}</div>
        </div>
      `;
    }).join('');
  }
}

let pipWin = null;
function renderAllViews() {
  for (const v of Array.from(store.views)) {
    if (v.isPip && (!pipWin || pipWin.closed)) {
      store.views.delete(v);
      continue;
    }
    v.render();
  }
}

function applyJob(job) {
  const previous = store.jobs.find(entry => entry.job_id === job.job_id);
  if (previous && jobIsActive(job) && (
    !jobIsActive(previous) || (previous.status === 'stopping' && job.status === 'running')
    || (previous.status === job.status && previous.elapsed_seconds > job.elapsed_seconds)
  )) return;
  const ordered = [...store.jobs.filter(entry => entry.job_id !== job.job_id), job].sort(sortJobs);
  store.jobs = [...ordered.filter(jobIsActive), ...ordered.filter(entry => !jobIsActive(entry)).slice(0, 30)];
  if (previous && jobIsActive(previous) && !jobIsActive(job)) signalCompletion(job.status === 'failed');
  for (const view of store.views) view.renderJobs();
}

function applyState(state) {
  const previousJobs = new Map(store.jobs.map(job => [job.job_id, job]));
  store.jobs = state.jobs || [];
  for (const job of store.jobs) {
    const prior = previousJobs.get(job.job_id);
    if (prior && jobIsActive(prior) && !jobIsActive(job)) signalCompletion(job.status === 'failed');
  }
  store.conversations = state.conversations || [];
  store.items = state.items || [];
  store.routing = state.routing || store.routing;
}

function applyCall(msg) {
  const previous = store.items.find(x => x.id === msg.item.id);
  if (previous) store.items[store.items.indexOf(previous)] = msg.item;
  else store.items.push(msg.item);
  if (msg.conversation) {
    const index = store.conversations.findIndex(conv => conv.id === msg.conversation.id);
    if (index < 0) store.conversations.push(msg.conversation);
    else store.conversations[index] = msg.conversation;
  }
  if (msg.removed_conv_ids?.length) {
    const removed = new Set(msg.removed_conv_ids);
    store.conversations = store.conversations.filter(conv => !removed.has(conv.id));
  }
  if (msg.routing) store.routing = msg.routing;
  trackTurn(msg.item, previous);
  if (msg.removed_item_ids?.length) {
    const removed = new Set(msg.removed_item_ids);
    store.items = store.items.filter(item => {
      if (!removed.has(item.id)) return true;
      if (item.conv_id !== msg.conversation?.id) {
        const stats = store.conversations.find(conv => conv.id === item.conv_id)?.stats;
        if (stats) {
          stats.total--;
          if (item.category === 'write') stats.writes--;
          if (item.category === 'cmd') stats.cmds--;
          if (item.status === 'error') stats.errors--;
        }
      }
      return false;
    });
  }
  store.conversations.sort((a, b) => Number(b.pinned) - Number(a.pinned)
    || ((a.kind === 'verify') - (b.kind === 'verify')) || (b.updated_at - a.updated_at));
}

async function openPipWindow() {
  if (!('documentPictureInPicture' in window)) {
    alert('当前浏览器不支持置顶悬浮窗，请使用 Edge 或 Chrome 打开。');
    return;
  }
  if (pipWin && !pipWin.closed) {
    pipWin.focus();
    return;
  }
  pipWin = await window.documentPictureInPicture.requestWindow({ width: 450, height: 560 });
  const styleClone = pipWin.document.createElement('style');
  styleClone.textContent = document.getElementById('hudStyles').textContent;
  pipWin.document.head.appendChild(styleClone);
  pipWin.document.head.appendChild(document.querySelector('meta[name="hud-token"]').cloneNode());
  pipWin.document.body.innerHTML = '<div id="appRoot"></div>';
  const pipView = new HudView(pipWin.document, true);
  store.views.add(pipView);
  pipView.render();
  updateTitles();
  pipWin.addEventListener('pagehide', () => store.views.delete(pipView));
}

const mainView = new HudView(document, false);
store.views.add(mainView);

setInterval(() => {
  const running = store.items.some(x => x.status === 'running');
  const activeJobs = store.jobs.some(jobIsActive);
  for (const view of store.views) {
    if (running) view.renderFocusBanner();
    if (activeJobs) view.renderJobTimers();
  }
}, 200);

async function bootstrap() {
  try {
    const r = await fetch('/api/state');
    applyState(await r.json());
    renderAllViews();
  } catch {}

  const es = new EventSource('/events');
  es.onopen = () => { store.online = true; renderAllViews(); };
  es.onerror = () => { store.online = false; renderAllViews(); };
  es.onmessage = ev => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === 'state' && msg.state) {
        applyState(msg.state);
      } else if (msg.type === 'upsert' && msg.item) {
        applyCall(msg);
      } else if (msg.type === 'job' && msg.job) {
        applyJob(msg.job);
        return;
      }
      renderAllViews();
    } catch {}
  };
}

bootstrap();
</script>
</body>
</html>
"""


def _json_response(writer: asyncio.StreamWriter, data: dict[str, Any], status: str = "200 OK") -> None:
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    writer.write(
        f"HTTP/1.1 {status}\r\nContent-Type: application/json; charset=utf-8\r\n"
        f"Cache-Control: no-store\r\nConnection: close\r\nContent-Length: {len(body)}\r\n\r\n".encode("ascii")
        + body
    )


def _loopback_host(authority: str) -> bool:
    match = re.fullmatch(r"(127\.0\.0\.1|localhost)(?::([0-9]{1,5}))?", authority, re.IGNORECASE | re.ASCII)
    return bool(match and (match[2] is None or 0 < int(match[2]) <= 65535))


def _loopback_origin(origin: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(origin)
        return (
            parsed.scheme in ("http", "https") and _loopback_host(parsed.netloc)
            and not any((parsed.path, parsed.query, parsed.fragment))
            and not any(ord(char) <= 32 for char in origin)
        )
    except ValueError:
        return False


async def _monitor_action(hub: ActivityHub, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
    conv_id = str(body.get("conv_id", ""))
    if path == "/api/conversations/new":
        title = body.get("title")
        if title is not None and not isinstance(title, str):
            raise ToolError("对话名称必须为文本。")
        return {"ok": True, "conversation": hub.action_new_conversation(title=title, lock=bool(body.get("lock")))}
    if path == "/api/conversations/routing":
        hub.action_set_routing(
            mode=body.get("mode"), target_conv_id=body.get("target_conv_id", "__keep__"),
            hide_verify=body.get("hide_verify"),
        )
        return {"ok": True, "routing": dict(hub._routing)}
    if path == "/api/conversations/rename":
        return {"ok": hub.action_rename_conversation(conv_id, str(body.get("title", "")))}
    if path == "/api/conversations/pin":
        return {"ok": hub.action_pin_conversation(conv_id, bool(body.get("pinned", False)))}
    if path == "/api/conversations/delete":
        return {"ok": hub.action_delete_conversation(conv_id)}
    if path == "/api/conversations/merge":
        return {"ok": hub.action_merge_conversation(str(body.get("source_conv_id", "")), str(body.get("target_conv_id", "")))}
    if path == "/api/turns/move":
        return {"ok": hub.action_move_turn(conv_id, int(body.get("turn_index", 1)), str(body.get("target_conv_id", "")))}
    if path == "/api/clear":
        hub.action_clear(str(body.get("scope", "all")))
        return {"ok": True}
    if path == "/api/jobs/stop":
        job_id = body.get("job_id")
        if hub.jobs is None or not isinstance(job_id, str) or not job_id:
            raise ToolError("请提供有效的后台任务 ID。")
        return {"ok": True, "job": await asyncio.to_thread(hub.jobs.stop, job_id)}
    if path == "/api/path/action":
        try:
            resolved = await asyncio.to_thread(hub.path_action, body.get("path"), body.get("action"))
        except OSError as exc:
            raise ToolError(f"无法操作此路径。{exc}") from None
        return {"ok": True, "path": resolved}
    return None


async def _stream_monitor_events(hub: ActivityHub, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    async def send(queue: asyncio.Queue[str | None], snapshot: str) -> None:
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\n"
            b"Cache-Control: no-cache\r\nConnection: keep-alive\r\n\r\n"
        )
        writer.write(snapshot.encode("utf-8"))
        await writer.drain()
        while True:
            try:
                chunk = await asyncio.wait_for(queue.get(), timeout=15)
            except TimeoutError:
                chunk = ": keepalive\n\n"
            if chunk is None:
                return
            writer.write(chunk.encode("utf-8"))
            await writer.drain()

    async with hub.subscribe(writer.transport.abort) as queue:
        snapshot = f"data: {json.dumps({'type': 'state', 'state': hub.full_state()}, ensure_ascii=False)}\n\n"
        sending = asyncio.create_task(send(queue, snapshot))
        disconnect = asyncio.create_task(reader.read(1))
        try:
            done, _ = await asyncio.wait((sending, disconnect), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            sending.cancel()
            disconnect.cancel()
            await asyncio.gather(sending, disconnect, return_exceptions=True)


async def _handle_monitor_http(hub: ActivityHub, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        headers: dict[str, str] = {}
        duplicates: set[str] = set()
        async with asyncio.timeout(5):
            request_line = await reader.readline()
            if not request_line:
                return
            method, raw_target, _version = request_line.decode("latin-1").split()
            if not raw_target.startswith("/") or raw_target.startswith("//"):
                raise ValueError("Invalid request target")
            path = urllib.parse.urlsplit(raw_target).path
            size = len(request_line)
            while True:
                line = await reader.readline()
                if not line or line in (b"\r\n", b"\n"):
                    break
                size += len(line)
                if size > 16 * 1024:
                    raise ValueError("Request headers are too large")
                name, value = line.decode("latin-1").rstrip("\r\n").split(":", 1)
                name = name.casefold()
                if name in headers:
                    duplicates.add(name)
                headers[name] = value.strip(" \t")

        if ("host" in duplicates or not _loopback_host(headers.get("host", ""))
                or ("origin" in headers and ("origin" in duplicates or not _loopback_origin(headers["origin"])))):
            _json_response(writer, {"ok": False, "error": "仅允许本机 HUD 访问。"}, "403 Forbidden")
        elif method == "POST" and path.startswith("/api/"):
            token = headers.get("x-hud-token", "")
            if (duplicates & {"x-hud-token", "content-type"} or not headers.get("content-type", "").lower().startswith("application/json")
                    or not token or not secrets.compare_digest(token.encode("utf-8"), hub.hud_token.encode("utf-8"))):
                _json_response(writer, {"ok": False, "error": "HUD 请求的令牌或内容类型无效。"}, "403 Forbidden")
            else:
                size = int(headers.get("content-length", "0"))
                if not 0 < size <= 65536 or "content-length" in duplicates or "transfer-encoding" in headers:
                    raise ValueError("Invalid JSON request length")
                raw_body = await asyncio.wait_for(reader.readexactly(size), timeout=5)
                body = json.loads(raw_body.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("The request body must be a JSON object")
                result = await _monitor_action(hub, path, body)
                if result is None:
                    _json_response(writer, {"ok": False, "error": "未知的 HUD 请求。"}, "404 Not Found")
                else:
                    _json_response(writer, result)
        elif method == "GET" and path == "/":
            body = MONITOR_HTML.replace("__HUD_TOKEN__", html.escape(hub.hud_token, quote=True)).encode("utf-8")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                b"Cache-Control: no-store\r\nConnection: close\r\nX-Frame-Options: DENY\r\n"
                b"X-Content-Type-Options: nosniff\r\nReferrer-Policy: no-referrer\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
            )
        elif method == "GET" and path == "/api/state":
            _json_response(writer, hub.full_state())
        elif method == "GET" and path == "/events":
            await _stream_monitor_events(hub, reader, writer)
        else:
            _json_response(writer, {"ok": False, "error": "未知的 HUD 请求。"}, "404 Not Found")
        await writer.drain()
    except (ToolError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        _json_response(writer, {"ok": False, "error": str(exc)}, "400 Bad Request")
        with suppress(OSError):
            await writer.drain()
    except (TimeoutError, OSError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=1)
        except TimeoutError:
            writer.transport.abort()
        except OSError:
            pass


@asynccontextmanager
async def run_monitor_server(hub: ActivityHub, port: int = MONITOR_PORT):
    clients: dict[asyncio.StreamWriter, asyncio.Task] = {}
    closing = False

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if closing:
            writer.transport.abort()
            return
        task = asyncio.create_task(_handle_monitor_http(hub, reader, writer))
        clients[writer] = task
        task.add_done_callback(lambda _: clients.pop(writer, None))

    server = await asyncio.start_server(accept, host=MONITOR_HOST, port=port)
    try:
        yield server
    finally:
        closing = True
        server.close()
        try:
            active = list(clients.items())
            for writer, task in active:
                task.cancel()
                writer.close()
            await asyncio.gather(*(task for _, task in active), return_exceptions=True)
            await server.wait_closed()
        finally:
            await hub.flush_pending()
