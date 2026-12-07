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

import power_dock
import power_windows
from drive_files import ScopedFiles, scoped_text_limit
from power_checkpoints import bind_call_context
from power_jobs import BackgroundJobManager


MONITOR_HOST = "127.0.0.1"
MONITOR_PORT = 17662
IDE_TEXT_LIMIT = 512 * 1024
IDE_LINE_LIMIT = 4000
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
    "checkpoint_revert", "apply_change_plan", "office_export", "browser_act", "desktop_act", "science_connector",
}
CMD_TOOLS = {
    "run_command", "run_local_task", "background_job_control", "background_job_status",
    "run_checks", "subagent_dispatch", "subagent_status",
}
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
    "checkpoint_inspect": ("⏪", "查看时光机快照"),
    "checkpoint_revert": ("↩️", "回滚文件快照"),
    "plan_changes": ("🧪", "预演变更计划"),
    "apply_change_plan": ("✅", "执行变更计划"),
    "run_checks": ("🚦", "并发验证检查"),
    "task_progress": ("📋", "更新任务进度"),
    "artifact_inspect": ("✨", "预览交付物"),
    "office_export": ("📄", "导出 Office PDF"),
    "browser_inspect": ("🌐", "检查网页状态"),
    "browser_act": ("🖱️", "操控网页元素"),
    "subagent_dispatch": ("🤖", "派发子智能体"),
    "subagent_status": ("📡", "查询子智能体"),
    "code_intel": ("🧠", "代码语义分析"),
    "desktop_inspect": ("🪟", "扫描桌面窗口"),
    "desktop_act": ("🎯", "操控桌面控件"),
    "science_connector": ("🔬", "连接科研软件"),
}


def _short(val: Any, limit: int = 90) -> str:
    text = str(val or "").strip().replace("\r", " ").replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _primary_path(tool_name: str, values: dict[str, Any], *, workspace: bool = False) -> str:
    shared = ("left_path", "right_path", "db_path", "target_path", "archive_path", "source_path", "destination_path")
    if workspace:
        keys = ("cwd", "repo_path", "path", "source", "source_path", "destination", "destination_path", *shared)
    else:
        keys = ("path", "source_path", "destination_path", "destination", "cwd", "repo_path", "source", *shared)
        if tool_name == "manage_archive" and values.get("action") == "create":
            keys = ("archive_path", *keys)
    for key in keys:
        value = values.get(key)
        if isinstance(value, str) and value.strip():
            return value
    batch_key = {"read_files_batch": "requests", "apply_edits": "files", "plan_changes": "operations"}.get(tool_name)
    if batch_key is not None:
        for field in (batch_key, "results", "files"):
            items = values.get(field)
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                    return item["path"]
    if tool_name == "checkpoint_revert":
        paths = values.get("paths")
        if isinstance(paths, list):
            return next((path for path in paths if isinstance(path, str) and path.strip()), "")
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
        suffix = str(path).casefold()
        subtitle = "幻灯片、表格与备注" if suffix.endswith(".pptx") else "工作表、公式与筛选" if suffix.endswith(".xlsx") else "段落、表格与图片"
    elif name == "checkpoint_inspect":
        path = args.get("path") or args.get("checkpoint_id") or ""
        subtitle = "快照列表" if args.get("action", "list") == "list" else f"快照 {args.get('checkpoint_id', '')}"
    elif name == "checkpoint_revert":
        paths = args.get("paths") if isinstance(args.get("paths"), list) else []
        path = paths[0] if paths else args.get("checkpoint_id") or ""
        subtitle = f"{len(paths) or 1} 个文件 · " + ("预演" if args.get("dry_run") else "强制覆盖" if args.get("force") else "安全撤回")
    elif name == "plan_changes":
        operations = args.get("operations") if isinstance(args.get("operations"), list) else []
        path = next((item.get("path") for item in operations if isinstance(item, dict) and item.get("path")), "")
        subtitle = f"{len(operations)} 个操作 · {args.get('title') or '未命名计划'}"
    elif name == "apply_change_plan":
        path = args.get("plan_id") or ""
        subtitle = f"校验摘要 {_short(args.get('expected_sha256'), 12)}"
    elif name == "run_checks":
        commands = args.get("commands") if isinstance(args.get("commands"), list) else []
        path = next((item.get("cwd") for item in commands if isinstance(item, dict) and item.get("cwd")), "")
        subtitle = f"{len(commands)} 项并发检查 · 超时 {args.get('timeout_sec', 60)}s"
    elif name == "task_progress":
        path = args.get("focus") or ""
        steps = args.get("steps") if isinstance(args.get("steps"), list) else []
        subtitle = f"{len(steps)} 个步骤 · {args.get('conv_id') or '当前对话'}"
    elif name == "artifact_inspect":
        path = args.get("path") or args.get("artifact_id") or ""
        subtitle = args.get("title") or args.get("artifact_id") or "交付物预览"
    elif name == "office_export":
        path = f"{args.get('source_path', '')} → {args.get('destination_path', '')}"
        subtitle = f"{str(args.get('format', 'pdf')).upper()} · {'覆盖' if args.get('overwrite') else '不覆盖'}"
    elif name == "browser_inspect":
        path = args.get("url") or args.get("session_id") or "default"
        subtitle = f"{args.get('action', 'status')} · 会话 {args.get('session_id', 'default')}"
    elif name == "browser_act":
        path = args.get("url") or args.get("session_id") or "default"
        subtitle = f"{args.get('action', '')} · {args.get('ref') or args.get('selector') or args.get('session_id', 'default')}"
    elif name == "subagent_dispatch":
        path = args.get("cwd") or ""
        subtitle = f"{args.get('agent', 'codex')} · {args.get('mode', 'ask')} · {_short(args.get('prompt'), 48)}"
    elif name == "subagent_status":
        path = args.get("subagent_id") or ""
        subtitle = args.get("agent") or "子智能体状态"
    elif name == "code_intel":
        path = args.get("path") or args.get("repo_path") or ""
        subtitle = f"{args.get('action', 'definition')} · {args.get('symbol') or '代码诊断'}"
    elif name == "desktop_inspect":
        path = args.get("window_title") or str(args.get("hwnd") or "")
        subtitle = f"{args.get('action', 'windows')} · 最多 {args.get('max_nodes', 150)} 个控件"
    elif name == "desktop_act":
        path = args.get("window_title") or str(args.get("hwnd") or "")
        subtitle = f"{args.get('action', '')} · {args.get('ref') or args.get('control_name') or '当前控件'}"
    elif name == "science_connector":
        path = args.get("path") or args.get("source_path") or ""
        subtitle = f"{str(args.get('app', '')).upper()} · {args.get('action', 'inspect')}"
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
    if name == "checkpoint_inspect":
        snapshots = data.get("snapshots")
        if isinstance(snapshots, list):
            return f"时光机 · {len(snapshots)} 个最近快照", "\n".join(
                f"{item.get('created_at', '')} · {item.get('tool_name', '')} · "
                f"{item.get('file_count', 0)} 文件 +{item.get('added_lines', 0)}/-{item.get('removed_lines', 0)}"
                for item in snapshots[:30] if isinstance(item, dict)
            )
        checkpoint = data.get("checkpoint") or {}
        return f"快照 · {checkpoint.get('file_count', len(data.get('files') or []))} 个文件", data.get("diff") or "\n".join(
            f"{item.get('path')} · +{item.get('added_lines', 0)}/-{item.get('removed_lines', 0)}"
            for item in data.get("files") or [] if isinstance(item, dict)
        )
    if name == "checkpoint_revert":
        if data.get("dry_run"):
            return f"撤回预演 · {data.get('file_count', 0)} 个文件", "\n".join(
                f"{item.get('action', '')} · {item.get('path', '')}" for item in data.get("files") or [] if isinstance(item, dict)
            )
        return f"已撤回 {data.get('file_count', 0)} 个文件", "\n".join(
            str(item.get("path", "")) for item in data.get("files") or [] if isinstance(item, dict)
        )
    if name == "plan_changes":
        files = data.get("files") or []
        return f"变更预演 · {data.get('file_count', len(files))} 文件 · +{data.get('added_lines', 0)}/-{data.get('removed_lines', 0)}", "\n\n".join(
            f"=== {item.get('path', '')} ({item.get('op', '')}) ===\n{item.get('diff', '')}"
            for item in files[:20] if isinstance(item, dict)
        )
    if name == "apply_change_plan":
        results = data.get("results") or []
        return f"已执行变更计划 · {data.get('file_count', len(results))} 个文件", "\n".join(
            f"{item.get('path', '')} · {item.get('status', '')}" for item in results if isinstance(item, dict)
        )
    if name == "run_checks":
        results = data.get("results") or []
        return f"验证检查 · {data.get('passed_count', 0)}/{data.get('total', len(results))} 通过", "\n\n".join(
            f"{'✓' if item.get('passed') else '✗'} {item.get('name', '')} · {item.get('duration_ms', 0)} ms\n"
            + "\n".join(part for part in (item.get("stdout"), item.get("stderr")) if part)
            for item in results if isinstance(item, dict)
        )
    if name == "task_progress":
        steps = data.get("steps") or []
        labels = {"done": "已完成", "in_progress": "进行中", "pending": "等待", "skipped": "跳过", "failed": "失败"}
        return f"任务进度 · {data.get('focus') or '未设置焦点'}", "\n".join(
            f"{labels.get(item.get('status'), item.get('status', ''))} · {item.get('title', '')}"
            + (f" — {item.get('detail')}" if item.get("detail") else "") for item in steps if isinstance(item, dict)
        )
    if name == "artifact_inspect":
        artifact = data.get("artifact") or data
        if isinstance(artifact, dict) and artifact.get("artifact_id"):
            return f"交付物 · {artifact.get('title', '')} · v{artifact.get('version', 1)}", (
                f"{artifact.get('kind', '')} · {artifact.get('bytes', 0)} 字节\n{artifact.get('path', '')}"
            )
        artifacts = data.get("artifacts") or []
        return f"交付物 · {len(artifacts)} 项", "\n".join(
            f"{item.get('title', '')} · {item.get('kind', '')} · v{item.get('version', 1)}"
            for item in artifacts if isinstance(item, dict)
        )
    if name == "office_export":
        return f"已导出 Office PDF · {data.get('bytes_written', 0)} 字节", data.get("destination_path") or data.get("path") or ""
    if name == "browser_inspect":
        if isinstance(data.get("sessions"), list):
            return f"浏览器 · {len(data['sessions'])} 个活动会话", "\n".join(
                f"{item.get('session_id', '')} · {item.get('status', '')}" for item in data["sessions"] if isinstance(item, dict)
            )
        if "bytes" in data and ("title" in data or "url" in data):
            return f"网页截图 · {data.get('title') or _display_url(data.get('url') or '')} · {data.get('bytes', 0)} 字节", _display_url(data.get("url") or "")
        return f"网页检查 · {data.get('title') or _display_url(data.get('url') or '')}", "\n".join(
            part for part in (
                _display_url(data.get("url") or ""),
                f"元素 {len(data.get('elements') or [])} · Console 错误 {data.get('console_error_count', 0)} · Network 失败 {data.get('network_error_count', 0)}",
                *(str(item) for item in (data.get("recent_errors") or [])[-10:]),
            ) if part
        )
    if name == "browser_act":
        return f"网页操作 · {data.get('action', '')} · {data.get('title') or _display_url(data.get('url') or '')}", "\n".join(
            part for part in (_display_url(data.get("url") or ""), *(str(item) for item in (data.get("new_errors") or [])[-10:])) if part
        )
    if name in ("subagent_dispatch", "subagent_status"):
        record = data.get("subagent") or data.get("record") or data
        states = {"running": "运行中", "completed": "已完成", "failed": "失败", "cancelled": "已终止", "stopping": "终止中"}
        return f"子智能体 · {record.get('agent', '')} · {states.get(record.get('status'), record.get('status', '已返回'))}", "\n".join(
            part for part in (
                record.get("subagent_id"), record.get("cwd"), record.get("stdout_tail") or record.get("stdout"),
                record.get("stderr_tail") or record.get("stderr"), record.get("error"),
            ) if part
        )
    if name == "code_intel":
        action = data.get("action", "definition")
        if action == "diagnostics":
            items = data.get("diagnostics") or []
            return f"代码诊断 · {len(items)} 条", "\n".join(
                f"{item.get('severity', '')} {item.get('path', '')}:{item.get('line', '')} · {item.get('message', '')}"
                for item in items[:50] if isinstance(item, dict)
            )
        items = data.get("definitions") or data.get("references") or []
        return f"代码{action} · {data.get('symbol', '')} · {len(items)} 处", "\n".join(
            f"{item.get('path', '')}:{item.get('line', '')} · {item.get('text') or item.get('context', '')}"
            for item in items[:50] if isinstance(item, dict)
        )
    if name == "desktop_inspect":
        windows = data.get("windows")
        if isinstance(windows, list):
            return f"桌面窗口 · {len(windows)} 个", "\n".join(
                f"{item.get('hwnd', '')} · {item.get('title', '')}" for item in windows[:40] if isinstance(item, dict)
            )
        nodes = data.get("nodes") or data.get("elements") or []
        return f"桌面控件 · {len(nodes)} 个", "\n".join(
            f"{item.get('ref', '')} · {item.get('control_type', item.get('type', ''))} · {item.get('name', item.get('text', ''))}"
            for item in nodes[:60] if isinstance(item, dict)
        )
    if name == "desktop_act":
        return f"桌面操作 · {data.get('action', '')} · {data.get('window_title') or data.get('title') or '当前窗口'}", "\n".join(
            str(item) for item in (data.get("message"), data.get("control_name"), data.get("error")) if item
        )
    if name == "science_connector":
        return f"科研连接 · {str(data.get('app', '')).upper()} · {data.get('action', 'inspect')}", "\n".join(
            part for part in (
                data.get("run_status"), data.get("path") or data.get("destination_path"),
                *(str(item.get("file", item)) for item in (data.get("exports") or []) if isinstance(item, dict)),
            ) if part
        )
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
        self.runtime: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.dock = power_dock.WindowDockManager(
            storage_dir=storage_path.parent if storage_path is not None else None, monitor_port=MONITOR_PORT,
        )
        self.dock.set_on_change(self._on_dock_change)
        self._recent_plans: OrderedDict[str, dict[str, Any]] = OrderedDict()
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

    def attach_runtime(self, runtime: Any, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self.runtime = runtime
        if loop is not None:
            self._loop = loop
        runtime.set_event_sink(self._on_runtime_event)

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def _on_dock_change(self, state: dict[str, Any]) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self._broadcast, {"type": "dock", "dock": state})

    def _current_settings(self) -> dict[str, Any]:
        if self.runtime is not None:
            return self.runtime.get_settings()
        return {"tool_profile": "all", "desktop_enabled": True, "science_available": False}

    def _safe_checkpoints(self) -> list[dict[str, Any]]:
        if self.runtime is None:
            return []
        try:
            result = self.runtime.checkpoints.inspect("list", limit=30)
        except Exception:
            return []
        snapshots = result.get("snapshots", []) if isinstance(result, dict) else []
        return snapshots if isinstance(snapshots, list) else []

    @staticmethod
    def _path_key(value: Any) -> str:
        if not isinstance(value, (str, os.PathLike)):
            return ""
        return os.path.normcase(os.path.normpath(os.fspath(value)))

    def _on_runtime_event(self, kind: str, payload: Any) -> None:
        if kind == "checkpoint" and isinstance(payload, dict):
            raw_call_id = payload.get("call_id")
            entry = self._by_id.get(raw_call_id)
            if entry is None:
                try:
                    entry = self._by_id.get(int(raw_call_id))
                except (TypeError, ValueError):
                    entry = None
            if entry is not None:
                entry["checkpoint_id"] = payload.get("checkpoint_id")
                self._schedule_save()
        elif kind == "artifact" and isinstance(payload, dict):
            artifact_id = payload.get("artifact_id")
            conv_id = payload.get("conv_id")
            path_keys = {self._path_key(payload.get(key)) for key in ("abs_path", "path")}
            path_keys.discard("")
            if artifact_id and path_keys:
                for entry in reversed(self._items[-120:]):
                    if entry.get("status") not in ("running", "done", "error"):
                        continue
                    if conv_id and entry.get("conv_id") != conv_id:
                        continue
                    if self._path_key(entry.get("target_path")) in path_keys:
                        entry["artifact_id"] = artifact_id
                        self._schedule_save()
                        break
        elif kind == "plan" and isinstance(payload, dict) and payload.get("plan_id"):
            plan_id = str(payload["plan_id"])
            self._recent_plans[plan_id] = payload
            self._recent_plans.move_to_end(plan_id)
            while len(self._recent_plans) > 20:
                self._recent_plans.popitem(last=False)

        loop = self._loop
        if loop is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self._broadcast_runtime_event, kind, payload)

    def _broadcast_runtime_event(self, kind: str, payload: Any) -> None:
        if kind == "settings" or (kind == "desktop" and isinstance(payload, dict) and "enabled" in payload):
            settings = payload.get("settings") if isinstance(payload, dict) and isinstance(payload.get("settings"), dict) else self._current_settings()
            self._broadcast({"type": "settings", "settings": settings, "payload": {"settings": settings}})
        elif kind in ("checkpoint", "checkpoint_reverted"):
            event = {
                "type": "checkpoints", "checkpoints": self._safe_checkpoints(),
                "event": kind, "detail": payload,
            }
            if isinstance(payload, dict):
                if payload.get("call_id") is not None:
                    event["call_id"] = payload.get("call_id")
                if payload.get("checkpoint_id") is not None:
                    event["checkpoint_id"] = payload.get("checkpoint_id")
            self._broadcast(event)
        elif kind == "plan":
            self._broadcast({"type": "plans", "plans": list(reversed(list(self._recent_plans.values()))), "plan": payload})
        elif kind == "progress":
            self._broadcast({"type": "progress", "progress": payload})
        elif kind in ("artifact", "artifact_focus"):
            self._broadcast({
                "type": kind, "artifact": payload,
                "artifacts": self.runtime.artifacts.snapshot() if self.runtime is not None else [],
            })
        elif kind in ("browser", "browser_closed"):
            self._broadcast({
                "type": "browser", "browser": self.runtime.browser.snapshot_state() if self.runtime is not None else [],
                "detail": payload,
            })
        elif kind == "subagent":
            self._broadcast({
                "type": "subagents", "subagents": self.runtime.subagents.snapshot_state() if self.runtime is not None else [],
                "subagent": payload,
            })

    def get_call(self, call_id: int) -> dict[str, Any] | None:
        return self._by_id.get(call_id)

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
            "settings": self._current_settings(),
            "dock": self.dock.snapshot(),
            "progress": self.runtime.progress.snapshot() if self.runtime is not None else {
                "focus": "", "steps": [], "conv_id": None, "updated_at": None,
            },
            "checkpoints": self._safe_checkpoints(),
            "artifacts": self.runtime.artifacts.snapshot() if self.runtime is not None else [],
            "plans": list(reversed(list(self._recent_plans.values()))),
            "browser": self.runtime.browser.snapshot_state() if self.runtime is not None else [],
            "subagents": self.runtime.subagents.snapshot_state() if self.runtime is not None else [],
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
        entry = self.hub.get_call(call_id) or {}
        try:
            with bind_call_context(
                call_id=call_id,
                conv_id=entry.get("conv_id"),
                turn_index=entry.get("turn_index"),
                tool_name=tool_name,
            ):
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
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%2024%2024'%3E%3Cdefs%3E%3ClinearGradient%20id='a'%20x2='1'%20y2='1'%3E%3Cstop%20stop-color='%233B82F6'/%3E%3Cstop%20offset='.5'%20stop-color='%237C5CFA'/%3E%3Cstop%20offset='1'%20stop-color='%23E06377'/%3E%3C/linearGradient%3E%3C/defs%3E%3Cpath%20fill='url(%23a)'%20d='M12%201.5C13.2%207.5%2016.5%2010.6%2022.5%2012c-6%201-9.2%204.3-10.5%2010.5C10.7%2016.3%207.3%2013%201.5%2012%207.4%2010.6%2010.6%207.2%2012%201.5Z'/%3E%3C/svg%3E">
<style id="hudStyles">
  :root {
    color-scheme: light;
    --bg: #FFFFFF; --panel: #F0F4F9; --card: #F8FAFD; --surface: #FFFFFF; --card-hover: #E9EEF6;
    --border: rgba(31,31,31,.08); --fg: #1F1F1F; --muted: #5F6368; --accent: #0B57D0;
    --accent-soft: #D3E3FD; --accent-ink: #041E49; --on-accent: #FFFFFF; --code-bg: #F4F7FC;
    --ok: #137333; --run: #995700; --err: #B3261E; --shadow: 0 6px 24px rgba(15,23,42,.12);
    --aura: radial-gradient(120% 220px at 50% -50px, rgba(211,227,253,.50), rgba(243,232,253,.22) 52%, transparent 80%);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      color-scheme: dark;
      --bg: #131314; --panel: #1E1F20; --card: #1E1F20; --surface: #252729; --card-hover: #282A2C;
      --border: rgba(255,255,255,.08); --fg: #E3E3E3; --muted: #8E918F; --accent: #A8C7FA;
      --accent-soft: rgba(168,199,250,.16); --accent-ink: #D3E3FD; --on-accent: #09254C; --code-bg: #0E0F11;
      --ok: #91D5A7; --run: #F7BD73; --err: #FFB4AB; --shadow: 0 6px 24px rgba(0,0,0,.28);
      --aura: radial-gradient(120% 210px at 50% -45px, rgba(66,133,244,.14), rgba(155,114,203,.08) 50%, transparent 82%);
    }
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  html, body { height: 100%; margin: 0; background: var(--bg); color: var(--fg); font-family: "Google Sans", "Segoe UI Variable Text", "PingFang SC", "Microsoft YaHei UI", sans-serif; font-size: 13px; line-height: 1.5; font-variant-numeric: tabular-nums; }
  button, input, select, textarea {
    font: inherit; color: var(--fg); background: var(--card); border: 1px solid var(--border);
    border-radius: 6px; padding: 4px 8px; outline: none;
  }
  :is(button, input, select, textarea, summary):focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  button:disabled { opacity: .52; cursor: default; }
  button { cursor: pointer; display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; transition: border-color .12s, background .12s; }
  button:hover { border-color: var(--accent); background: var(--card-hover); }
  button.primary { background: var(--accent); color: var(--on-accent); border-color: var(--accent); font-weight: 600; }
  button.primary:hover { opacity: 0.92; }
  button.active-lock { background: rgba(245,166,35,0.18); border-color: var(--run); color: var(--run); font-weight: 600; }
  button.danger { border-color: var(--err); color: var(--err); }
  button.ghost { background: transparent; border-color: transparent; color: var(--muted); padding: 3px 6px; }
  button.ghost:hover { color: var(--fg); border-color: var(--border); background: var(--card); }

  .app-shell { display: flex; flex-direction: column; height: 100vh; overflow: hidden; background: var(--aura), var(--bg); }
  .topbar {
    padding: 12px 14px 8px; display: flex; flex-direction: column; gap: 9px; flex-shrink: 0;
  }
  .top-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; min-height: 34px; }
  .brand { font-weight: 650; font-size: 15px; display: flex; align-items: center; gap: 5px; white-space: nowrap; }
  .brand-sparkle { width: 20px; height: 20px; flex: none; }
  .mono-icon { width: 14px; height: 14px; flex: none; vertical-align: middle; }
  .dot { width: 5px; height: 5px; border-radius: 50%; background: var(--ok); display: inline-block; flex-shrink: 0; }
  .dot.offline { background: var(--err); }
  .topbar .top-actions { display: flex; flex-wrap: nowrap; gap: 4px; }
  .masthead-btn, .prefs-popover > summary, .dock-strip button { border-radius: 999px; }
  .masthead-btn, .prefs-popover > summary { padding: 5px 8px; background: var(--surface); }
  .prefs-popover { position: relative; }
  .prefs-popover > summary { display: flex; align-items: center; gap: 4px; cursor: pointer; white-space: nowrap; border: 1px solid var(--border); }
  .prefs-popover > summary::-webkit-details-marker { display: none; }
  .prefs-panel { position: absolute; z-index: 50; inset: calc(100% + 8px) 0 auto auto; width: 218px; padding: 8px; display: grid; gap: 3px; border: 1px solid var(--border); border-radius: 16px; background: var(--surface); box-shadow: var(--shadow); }
  .prefs-panel button { justify-content: flex-start; padding: 6px 8px; }
  .prefs-panel button.active-lock { background: var(--accent-soft); color: var(--accent-ink); }
  .prefs-panel label { display: grid; gap: 4px; margin: 3px 5px 5px; color: var(--muted); font-size: 12px; }
  .prefs-panel select { width: 100%; }
  .dock-strip { display: flex; align-items: center; justify-content: flex-end; flex-wrap: wrap; gap: 6px; padding: 6px 10px; border-radius: 14px; background: var(--panel); border: 1px solid var(--border); }
  .dock-controls, .dock-ratio { display: flex; align-items: center; gap: 5px; }
  .dock-controls { margin-right: auto; }
  .dock-ratio { margin-left: auto; max-width: 100%; }
  .dock-strip button { border-color: transparent; background: var(--surface); padding: 3px 7px; }
  .dock-strip button.active-lock { background: var(--accent-soft); color: var(--accent-ink); }
  .bound-tag { color: var(--muted); font-size: 10.5px; }
  #dockRatioSlider { appearance: none; accent-color: var(--accent); width: 108px; min-width: 45px; cursor: ew-resize; padding: 0; border: 0; background: transparent; }
  #dockRatioSlider::-webkit-slider-runnable-track { height: 5px; border-radius: 999px; background: var(--accent-soft); }
  #dockRatioSlider::-webkit-slider-thumb { appearance: none; width: 13px; height: 13px; border-radius: 50%; margin-top: -4px; background: var(--accent); }
  #dockRatioSlider::-moz-range-track { height: 5px; border-radius: 999px; background: var(--accent-soft); }
  #dockRatioSlider::-moz-range-thumb { width: 13px; height: 13px; border-radius: 50%; border: 0; background: var(--accent); }
  #dockRatioBadge { color: var(--accent-ink); font-size: 11px; min-width: 90px; justify-content: center; }
  @media (max-width: 490px) {
    .dock-controls, .dock-ratio { gap: 4px; }
    #dockRatioSlider { width: 82px; }
    #dockRatioBadge { min-width: 82px; }
  }
  .focus-banner {
    padding: 6px 10px; border-radius: 11px; background: var(--card); border: 1px solid var(--border);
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

  .workspace { display: flex; flex: 1; min-height: 0; overflow: hidden; position: relative; }
  .sidebar {
    width: 225px; border-right: 1px solid var(--border); background: var(--panel);
    display: none; flex-direction: column; flex-shrink: 0;
  }
  @media (min-width: 700px) {
    .sidebar { display: flex; }
    .conv-strip-wrap { display: none; }
  }
  .side-head { padding: 10px; display: flex; gap: 5px; }
  .side-head button { border-radius: 999px; background: var(--surface); }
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
  .mode-tabs { margin: 4px 14px 8px; display: grid; grid-template-columns: repeat(4, minmax(0,1fr)); align-self: flex-start; width: min(380px, calc(100% - 28px)); border-radius: 999px; background: var(--panel); padding: 3px; flex: none; }
  .mode-tabs button { justify-content: center; border: 0; border-radius: 999px; padding: 6px 4px; background: transparent; color: var(--muted); }
  .mode-tabs button[aria-pressed="true"] { background: var(--surface); color: var(--fg); font-weight: 600; box-shadow: 0 1px 4px rgba(0,0,0,.08); }
  .app-shell:not([data-mode="feed"]) #progressPanel { display: none; }
  .ide-view { display: flex; flex-direction: column; flex: 1; min-height: 0; padding: 0 14px 10px; gap: 8px; overflow: auto; }
  .ide-card { padding: 10px; border: 1px solid var(--border); border-radius: 16px; background: var(--card); }
  .ide-row, .prompt-head, .prompt-input-row { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
  .ide-row input, #promptNoteInput { min-width: 0; flex: 1; background: var(--surface); }
  .ide-toolbar, .prompt-input-row { flex-wrap: nowrap; }
  .ide-toolbar button, .panel-chip { border-radius: 999px; }
  .ide-list-card { flex: 1; min-height: 72px; overflow: auto; }
  .ide-list-card, #ideEditorArea, #terminalJobsHost { scrollbar-width: thin; }
  #filesView.editor-open .ide-list-card { flex: 0 1 auto; max-height: 230px; }
  .ide-entry { display: flex; align-items: center; min-width: 0; gap: 5px; border-radius: 10px; }
  .ide-entry:hover { background: var(--card-hover); }
  .ide-entry .ide-name { min-width: 0; flex: 1; justify-content: flex-start; text-align: left; }
  .ide-entry .ide-name span, .ide-file-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .ide-meta, .ide-empty { color: var(--muted); font-size: 11.5px; }
  .ide-empty { padding: 10px 4px; }
  .ide-editor { flex: 1; min-height: 170px; display: flex; flex-direction: column; gap: 6px; }
  .ide-file-name { flex: 1 1 110px; }
  #ideEditorArea { width: 100%; flex: 1; min-height: 110px; resize: none; padding: 10px; border-radius: 10px; background: var(--code-bg); font: 12px/1.55 Consolas, monospace; tab-size: 4; }
  .term-quick { margin-top: 6px; }
  #terminalJobsHost { flex: 1; min-height: 0; overflow: auto; }
  #terminalJobsHost .job-section { margin: 0; }
  #terminalJobsHost .job-section > summary { display: none; }
  #terminalJobsHost .job-card { padding: 10px; border-radius: 16px; }
  #terminalJobsHost .job-console pre { white-space: pre-wrap; overflow-wrap: anywhere; }
  #promptBasket { flex: none; margin: 6px 14px 12px; padding: 9px 11px; border: 1px solid var(--border); border-radius: 20px; background: var(--surface); box-shadow: 0 6px 24px rgba(15,23,42,.08); }
  .prompt-head { justify-content: space-between; }
  .prompt-chips { display: flex; flex-wrap: wrap; gap: 4px; max-height: 68px; overflow: auto; margin: 4px 0 6px; }
  .prompt-chips button { max-width: 100%; overflow: hidden; text-overflow: ellipsis; display: block; border-radius: 999px; background: var(--accent-soft); color: var(--accent-ink); }
  .prompt-input-row input, .prompt-input-row button { border-radius: 999px; }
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
  button:focus-visible, select:focus-visible, input:focus-visible, summary:focus-visible {
    outline: 2px solid var(--accent); outline-offset: 2px;
  }
  button:disabled { opacity: .5; cursor: not-allowed; }
  button.warning { border-color: var(--run); color: var(--run); background: rgba(245,166,35,.14); font-weight: 600; }
  select { max-width: 100%; }
  .top-actions { display: flex; gap: 5px; align-items: center; flex-wrap: wrap; }
  .top-actions select { padding: 3px 6px; font-size: 11.5px; }

  .progress-panel {
    border: 1px solid var(--border); border-radius: 8px; background: var(--card); padding: 7px 9px;
    display: flex; flex-direction: column; gap: 6px;
  }
  .progress-head { display: flex; align-items: center; gap: 8px; min-width: 0; }
  .progress-focus { flex: 1; min-width: 0; font-weight: 650; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .progress-count { color: var(--muted); font-size: 11px; white-space: nowrap; font-variant-numeric: tabular-nums; }
  .progress-track { height: 3px; border-radius: 99px; background: var(--code-bg); overflow: hidden; }
  .progress-fill { height: 100%; background: var(--accent); border-radius: inherit; transition: width .2s ease-out; }
  .progress-steps { display: grid; grid-template-columns: repeat(auto-fit, minmax(132px, 1fr)); gap: 4px; }
  .progress-step {
    display: flex; align-items: center; gap: 5px; min-width: 0; padding: 3px 7px; border-radius: 6px;
    border: 1px solid var(--border); background: var(--bg); font-size: 11px;
  }
  .progress-step span:last-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .progress-step.in_progress { border-color: var(--run); color: var(--run); background: rgba(245,166,35,.10); }
  .progress-step.done { color: var(--ok); }
  .progress-step.failed { color: var(--err); border-color: var(--err); }
  .progress-step.skipped { color: var(--muted); opacity: .75; }
  .progress-step .pulse { margin-right: 0; flex-shrink: 0; }

  .inspector {
    width: 430px; flex-shrink: 0; min-width: 0; border-left: 1px solid var(--border); background: var(--panel);
    display: flex; flex-direction: column; overflow: hidden;
  }
  .workspace.inspector-closed .inspector { display: none; }
  .inspector-tabs { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); padding: 4px; gap: 2px; flex-shrink: 0; }
  .inspector-tab {
    border: 0; border-radius: 999px; background: transparent; color: var(--muted);
    justify-content: center; padding: 6px 3px; font-size: 11.5px;
  }
  .inspector-tab:hover { background: var(--card-hover); }
  .inspector-tab.active { color: var(--accent-ink); background: var(--accent-soft); font-weight: 650; }
  .inspector-tab .tab-count { font-size: 10px; opacity: .8; }
  .inspector-body { flex: 1; min-height: 0; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 8px; }
  .inspector-section { border: 1px solid var(--border); border-radius: 14px; background: var(--surface); overflow: hidden; }
  .section-head {
    display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 6px 8px;
    background: var(--card); border-bottom: 1px solid var(--border); font-weight: 650;
  }
  .section-body { padding: 7px; display: flex; flex-direction: column; gap: 6px; }
  .inspector-empty { color: var(--muted); text-align: center; padding: 28px 12px; line-height: 1.7; }
  .artifact-toolbar { display: flex; gap: 4px; flex-wrap: wrap; align-items: center; }
  .artifact-toolbar select { flex: 1; min-width: 150px; }
  .preview-frame { width: 100%; flex: 1; min-height: 0; border: 1px solid var(--border); background: #fff; }
  .artifact-preview { display: flex; flex-direction: column; gap: 6px; min-height: 0; flex: 1; }
  .artifact-preview .section-body { flex: 1; min-height: 0; }
  .checkpoint-list, .plan-list { display: flex; flex-direction: column; gap: 4px; max-height: 210px; overflow-y: auto; }
  .checkpoint-item, .plan-item {
    width: 100%; text-align: left; justify-content: space-between; gap: 8px; padding: 6px 7px;
    background: var(--bg); border: 1px solid var(--border); border-radius: 6px;
  }
  .checkpoint-item:hover, .plan-item:hover { border-color: var(--accent); background: var(--card-hover); }
  .checkpoint-item.selected, .plan-item.selected { border-color: var(--accent); background: var(--accent-soft); }
  .checkpoint-main, .plan-main { min-width: 0; display: flex; flex-direction: column; gap: 2px; }
  .checkpoint-title, .plan-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 600; }
  .checkpoint-meta, .plan-meta { color: var(--muted); font-size: 10.5px; }
  .diff-stat { white-space: nowrap; font-size: 10.5px; }
  .diff-stat .added { color: var(--ok); }
  .diff-stat .removed { color: var(--err); }
  .diff-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 5px; flex-wrap: wrap; }
  .segmented { display: inline-flex; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }
  .segmented button { border: 0; border-radius: 0; background: transparent; color: var(--muted); padding: 3px 7px; }
  .segmented button + button { border-left: 1px solid var(--border); }
  .segmented button.active { background: var(--accent-soft); color: var(--accent); font-weight: 650; }
  .diff-file { border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }
  .diff-file-head { padding: 5px 7px; background: var(--card); display: flex; justify-content: space-between; gap: 6px; font-size: 11px; }
  .diff-file-path { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: Consolas, "Cascadia Mono", monospace; }
  .diff-side-head, .diff-row { display: grid; grid-template-columns: minmax(0,1fr) minmax(0,1fr); }
  .diff-side-head { background: var(--panel); color: var(--muted); font-size: 10.5px; }
  .diff-side-head span { padding: 3px 7px; }
  .diff-side-head span + span { border-left: 1px solid var(--border); }
  .diff-row { min-height: 20px; }
  .diff-cell {
    display: flex; min-width: 0; border-top: 1px solid color-mix(in srgb, var(--border) 55%, transparent);
    font: 11px/1.45 Consolas, "Cascadia Mono", monospace; white-space: pre-wrap; word-break: break-word;
  }
  .diff-cell + .diff-cell { border-left: 1px solid var(--border); }
  .diff-cell.removed, .diff-cell.modified-left { background: rgba(255,92,108,.12); }
  .diff-cell.added, .diff-cell.modified-right { background: rgba(46,204,113,.12); }
  .diff-line-no { flex: 0 0 34px; padding: 1px 5px; color: var(--muted); text-align: right; user-select: none; border-right: 1px solid color-mix(in srgb, var(--border) 55%, transparent); }
  .diff-code { padding: 1px 5px; min-width: 0; }
  .unified-diff { max-height: 520px; font-size: 11px; }
  .revert-confirm {
    border: 1px solid var(--err); background: rgba(255,92,108,.10); border-radius: 7px; padding: 7px;
    display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
  }
  .revert-confirm span { flex: 1; min-width: 140px; }
  .revert-confirm label { display: inline-flex; align-items: center; gap: 4px; color: var(--muted); }
  .browser-card, .subagent-card { border: 1px solid var(--border); border-radius: 7px; background: var(--bg); padding: 7px; display: flex; flex-direction: column; gap: 5px; }
  .card-head { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .card-title { flex: 1; min-width: 100px; font-weight: 650; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .card-meta { color: var(--muted); font-size: 10.8px; display: flex; gap: 8px; flex-wrap: wrap; }
  .card-url { color: var(--accent); font-size: 11px; word-break: break-all; }
  .error-list { margin: 0; padding-left: 16px; color: var(--err); font-size: 11px; max-height: 120px; overflow: auto; }
  .subagent-output { max-height: 210px; min-height: 70px; font-size: 10.8px; }
  .toast.success { color: var(--ok); }
  .toast.error { color: var(--err); }

  @media (max-width: 1079px) {
    .inspector {
      position: absolute; top: 46px; right: 0; bottom: 0; width: min(430px, 100%); z-index: 30;
      box-shadow: -12px 0 32px rgba(0,0,0,.32);
    }
  }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { animation-duration: .001ms !important; animation-iteration-count: 1 !important; transition-duration: .001ms !important; }
  }

  /* Turn Group Card */
  .turn-card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 16px; overflow: hidden;
  }
  .turn-card.running { border-color: var(--run); }
  .turn-head {
    padding: 9px 12px; background: var(--card); border-bottom: 1px solid var(--border);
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
    position: fixed; bottom: 12px; right: 12px; background: var(--surface); color: var(--fg);
    padding: 6px 12px; border: 1px solid var(--border); border-radius: 12px; font-size: 12px; font-weight: 600; box-shadow: var(--shadow);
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
  settings: { tool_profile: 'all', desktop_enabled: true, science_available: false },
  dock: { docked: false, magnetic_follow: false, auto_companion: true, preset: 'left_75', ratio: .75, gemini_side: 'left' },
  dockBusy: false,
  promptClips: [],
  promptNote: '',
  progress: { focus: '', steps: [], conv_id: null, updated_at: null },
  checkpoints: [],
  artifacts: [],
  plans: [],
  browser: [],
  subagents: [],
  inspectorOpen: window.innerWidth >= 1080,
  inspectorTab: 'artifacts',
  selectedArtifactId: null,
  selectedCheckpointId: null,
  checkpointDetail: null,
  diffMode: 'side',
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

const UI_ICONS = {
  plus: '<path d="M12 5v14M5 12h14"/>',
  pip: '<rect x="3" y="5" width="18" height="14" rx="2"/><rect x="11" y="11" width="7" height="5" rx="1"/>',
  prefs: '<path d="M4 7h16M4 17h16"/><circle cx="9" cy="7" r="2.5" fill="var(--surface)"/><circle cx="15" cy="17" r="2.5" fill="var(--surface)"/>',
  split: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M15 5v14"/>',
  link: '<path d="m10 14 4-4m-6 7-1 1a3 3 0 0 1-4-4l4-4a3 3 0 0 1 4 0m2 4a3 3 0 0 0 4 0l4-4a3 3 0 0 0-4-4l-1 1"/>',
  swap: '<path d="M4 8h15m-4-4 4 4-4 4M20 16H5m4-4-4 4 4 4"/>',
  feed: '<path d="m13 2-8 12h6l-1 8 9-12h-6l1-8Z"/>',
  files: '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>',
  terminal: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m7 9 3 3-3 3m6 0h4"/>',
  inspect: '<path d="M5 4h14v16H5zM9 8h6m-6 4h6m-6 4h4"/>',
  route: '<path d="M6 18h3a3 3 0 0 0 3-3V6m-3 3 3-3 3 3m-3 6a3 3 0 0 0 3 3h3"/>',
  shield: '<path d="M12 3 5 6v5c0 4 3 7 7 10 4-3 7-6 7-10V6Z"/>',
  bell: '<path d="M5 17h14l-2-3v-3a5 5 0 0 0-10 0v3Zm5 3h4"/>',
  check: '<path d="M5 12l4 4L19 6"/>',
  browser: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 9h18m-13 5h5"/>',
  agents: '<circle cx="12" cy="7" r="3"/><path d="M6 19v-2a6 6 0 0 1 12 0v2M3 16h2m14 0h2"/>',
};

function uiIcon(name) {
  return `<svg class="mono-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">${UI_ICONS[name]}</svg>`;
}

function formatRatioLabel(pct, side) {
  const left = side === 'right' ? 100 - pct : pct;
  const right = 100 - left;
  const ratios = { 20: '1:4', 25: '1:3', 33: '1:2', 34: '1:2', 50: '1:1', 66: '2:1', 67: '2:1', 75: '3:1', 80: '4:1' };
  return ratios[left] ? `${ratios[left]} · ${left}/${right}` : `左${left}:右${right}`;
}

async function apiPost(path, body = {}) {
  const r = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-HUD-Token': hudToken },
    body: JSON.stringify(body),
  });
  return r.json();
}

function safeUrl(value) {
  if (!value) return '';
  try {
    const parsed = new URL(value);
    return `${parsed.origin}${parsed.pathname}`;
  } catch {
    return '无效网址';
  }
}

function pathKey(value) {
  return String(value || '').replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
}

function artifactForStep(step) {
  if (step.artifact_id) {
    const direct = store.artifacts.find(item => item.artifact_id === step.artifact_id);
    if (direct) return direct;
  }
  const key = pathKey(step.target_path);
  return key ? store.artifacts.find(item => pathKey(item.abs_path) === key || pathKey(item.path) === key) : null;
}

function checkpointForStep(step) {
  if (step.checkpoint_id) {
    const direct = store.checkpoints.find(item => item.checkpoint_id === step.checkpoint_id);
    if (direct) return direct;
  }
  const byCall = store.checkpoints.find(item => String(item.call_id) === String(step.id));
  if (byCall) return byCall;
  return store.checkpoints.find(item => item.conv_id === step.conv_id
    && Number(item.turn_index) === Number(step.turn_index)
    && item.tool_name === step.tool
    && (step.category === 'write' || step.category === 'cmd')) || null;
}

function upsertArtifact(artifact) {
  if (!artifact?.artifact_id) return;
  const index = store.artifacts.findIndex(item => item.artifact_id === artifact.artifact_id);
  if (index < 0) store.artifacts.push(artifact);
  else store.artifacts[index] = { ...store.artifacts[index], ...artifact };
}

function applyRuntimeEvent(msg) {
  if (msg.type === 'settings') {
    store.settings = msg.settings || msg.payload?.settings || store.settings;
  } else if (msg.type === 'dock') {
    store.dock = msg.dock || store.dock;
  } else if (msg.type === 'progress') {
    store.progress = msg.progress || store.progress;
  } else if (msg.type === 'checkpoints') {
    store.checkpoints = msg.checkpoints || [];
    if (msg.call_id != null) {
      const item = store.items.find(entry => String(entry.id) === String(msg.call_id));
      if (item && msg.checkpoint_id) item.checkpoint_id = msg.checkpoint_id;
    }
  } else if (msg.type === 'plans') {
    store.plans = msg.plans || [];
  } else if (msg.type === 'artifact' || msg.type === 'artifact_focus') {
    const first = store.artifacts.length === 0;
    if (msg.artifacts) store.artifacts = msg.artifacts;
    upsertArtifact(msg.artifact);
    if (msg.type === 'artifact_focus' || first || !store.selectedArtifactId) {
      const artifact = msg.artifact || store.artifacts[0];
      if (artifact?.artifact_id) {
        store.selectedArtifactId = artifact.artifact_id;
        if (msg.type === 'artifact_focus' || window.innerWidth >= 1080) store.inspectorOpen = true;
        store.inspectorTab = 'artifacts';
      }
    }
  } else if (msg.type === 'browser') {
    store.browser = msg.browser || [];
  } else if (msg.type === 'subagents') {
    store.subagents = msg.subagents || [];
    if (msg.subagent?.subagent_id) {
      const index = store.subagents.findIndex(item => item.subagent_id === msg.subagent.subagent_id);
      if (index < 0) store.subagents.push(msg.subagent);
      else store.subagents[index] = { ...store.subagents[index], ...msg.subagent };
    }
  }
}

async function refreshState() {
  const response = await fetch('/api/state');
  if (!response.ok) throw new Error('state refresh failed');
  applyState(await response.json());
  renderAllViews();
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
    this.progressCollapsed = false;
    this.preparingArtifacts = new Set();
    this.artifactPreviewAttempts = new Set();
    this.revertConfirm = null;
    this.inspectorSignature = '';
    this.mode = 'feed';
    this.narrow = doc.defaultView.innerWidth < 1080;
    this.draggingRatio = null;
    this.ideCurrentDir = null;
    this.termHistory = [];
    this.termHistoryIndex = 0;
    this.mountShell();
    this.doc.defaultView.addEventListener('focus', clearNotifications);
    this.doc.defaultView.addEventListener('resize', () => {
      const narrow = this.doc.defaultView.innerWidth < 1080;
      if (!this.isPip && narrow !== this.narrow) {
        this.narrow = narrow;
        if (narrow) store.inspectorOpen = false;
        this.render();
      }
    });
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

  toast(msg, type = '') {
    const el = this.doc.getElementById('hudToast');
    if (!el) return;
    el.textContent = msg;
    el.className = 'toast show' + (type ? ' ' + type : '');
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => el.classList.remove('show'), 2200);
  }

  mountShell() {
    const root = this.doc.getElementById('appRoot');
    root.innerHTML = `
      <div class="app-shell" data-mode="feed">
        <div class="topbar">
          <div class="top-row">
            <div class="brand" title="Gemini MCP 实时工作台">
              <svg class="brand-sparkle" viewBox="0 0 24 24" aria-hidden="true">
                <defs><linearGradient id="brandGradient" x2="1" y2="1"><stop stop-color="#3B82F6"/><stop offset=".5" stop-color="#7C5CFA"/><stop offset="1" stop-color="#E06377"/></linearGradient></defs>
                <path fill="url(#brandGradient)" d="M12 1.5C13.2 7.5 16.5 10.6 22.5 12c-6 1-9.2 4.3-10.5 10.5C10.7 16.3 7.3 13 1.5 12 7.4 10.6 10.6 7.2 12 1.5Z"/>
              </svg>
              <span>工作台</span><span id="connDot" class="dot" title="工作台连接状态"></span>
            </div>
            <div class="top-actions">
              <button class="masthead-btn" data-act="new-conv" title="新建对话分组">${uiIcon('plus')}新对话</button>
              ${this.isPip ? '' : `<button class="masthead-btn" data-act="open-pip" title="弹出置顶悬浮小窗">${uiIcon('pip')}置顶小窗</button>`}
              <details class="prefs-popover">
                <summary>${uiIcon('prefs')}偏好</summary>
                <div class="prefs-panel">
                  <label>工具场景档位<select id="profileSelect" data-act="set-profile">
                    <option value="all">全能模式</option><option value="coding">极速编程</option>
                    <option value="office_research">科研办公</option><option value="automation">网页与桌面自动化</option>
                  </select></label>
                  <button class="ghost" id="lockModeBtn" data-act="toggle-lock">${uiIcon('route')}智能自动分流</button>
                  <button class="ghost" id="desktopToggleBtn" data-act="toggle-desktop">${uiIcon('shield')}桌面控制</button>
                  <button class="ghost" id="notifyBtn" data-act="toggle-notify" aria-pressed="false">${uiIcon('bell')}完成提醒</button>
                  <button class="ghost" id="autoCompanionBtn" data-act="toggle-auto-companion" aria-pressed="true">${uiIcon('split')}随 Gemini 自动弹出 (3:1)</button>
                  ${this.isPip ? '' : `<button class="ghost" id="inspectorToggleBtn" data-act="toggle-inspector" aria-pressed="false">${uiIcon('inspect')}审查栏</button>`}
                  <button class="ghost" id="toggleVerifyBtn" data-act="toggle-verify" title="显示或隐藏系统连接自检记录" hidden>${uiIcon('check')}连接自检</button>
                </div>
              </details>
            </div>
          </div>
          ${this.isPip ? '' : `<div class="dock-strip" role="group" aria-label="双窗贴靠">
            <div class="dock-controls">
              <button id="dockFollowBtn" data-act="dock-follow" aria-pressed="false" title="同步双窗最小化与恢复">${uiIcon('link')}联动</button>
              <button id="dockSwapBtn" data-act="dock-swap" aria-label="左右互换" title="左右互换 Gemini 与工作台位置">${uiIcon('swap')}</button>
            </div>
            <div class="dock-ratio">
              <span class="bound-tag" title="Gemini 宽度比例下限 25% (1:3)">25%</span>
              <input id="dockRatioSlider" data-act="dock-ratio" type="range" min="25" max="80" step="1" value="75" aria-label="双窗分屏比例滑块（下限25% 上限80%）">
              <span class="bound-tag" title="Gemini 宽度比例上限 80% (4:1)">80%</span>
              <button id="dockRatioBadge" data-act="dock-reset-31" title="当前左:右比例（点击复位 3:1）">3:1 · 75/25</button>
            </div>
          </div>`}
          <div id="focusBanner" class="focus-banner">
            <div id="focusText" class="focus-main">空闲待命 · 等待 Gemini Desktop 调用工具…</div>
            <div id="focusTimer" style="font-size:11.5px;color:var(--muted);white-space:nowrap;"></div>
          </div>
          <div id="progressPanel"></div>
          <div id="convStrip" class="conv-strip-wrap"></div>
        </div>

        <div class="workspace">
          <aside class="sidebar">
            <div class="side-head">
              <button data-act="select-conv" data-cid="__all__" style="flex:1;justify-content:center;">${uiIcon('files')}全部对话</button>
              <button data-act="new-conv" title="新建对话分组" aria-label="新建对话分组">${uiIcon('plus')}</button>
            </div>
            <div id="sideConvList" class="conv-list"></div>
          </aside>

          <section class="main-pane">
            ${this.isPip ? '' : `<nav class="mode-tabs" aria-label="工作区视图">
              ${[['feed','feed','动态'], ['files','files','文件'], ['terminal','terminal','终端'], ['inspector','inspect','审查']]
                .map(([mode, icon, label]) => `<button data-act="ide-mode" data-mode="${mode}" aria-pressed="false">${uiIcon(icon)}${label}</button>`).join('')}
            </nav>`}
            <div id="convToolbar" class="conv-toolbar"></div>
            <div id="activityView" class="feed">
              <details id="jobSection" class="job-section" open hidden>
                <summary id="jobTitle">⚙️ 后台长任务</summary>
                <div id="jobList" class="job-list"></div>
              </details>
              <div id="feedPane" class="activity-feed"></div>
            </div>
            ${this.isPip ? '' : `
            <section id="filesView" class="ide-view" hidden aria-label="文件浏览与编辑">
              <div class="ide-card">
                <div class="ide-row ide-toolbar">
                  <button id="ideParentBtn" data-act="ide-parent" title="上一级目录" aria-label="上一级目录">↑</button>
                  <input id="idePathInput" list="ideRoots" placeholder="输入本地目录路径…" aria-label="本地目录" spellcheck="false">
                  <datalist id="ideRoots"></datalist>
                  <button data-act="ide-go">跳转</button>
                  <button data-act="ide-refresh" title="刷新目录" aria-label="刷新目录">↻</button>
                </div>
                <button class="ghost" data-act="ide-use-conv-ws">当前对话目录</button>
              </div>
              <div class="ide-card ide-list-card"><div id="ideEntries"></div></div>
              <div id="ideEditor" class="ide-card ide-editor" hidden>
                <div class="ide-row">
                  <strong id="ideFileName" class="ide-file-name"></strong>
                  <button id="ideSaveBtn" data-act="ide-save" title="保存 (Ctrl+S)">保存</button>
                  <button data-act="ide-clip-selection" title="引用选中行或全文">引用内容</button>
                  <button class="ghost" data-act="ide-close-file" title="关闭编辑器" aria-label="关闭编辑器">✕</button>
                </div>
                <textarea id="ideEditorArea" aria-label="文件文本" spellcheck="false"></textarea>
              </div>
            </section>
            <section id="terminalView" class="ide-view" hidden aria-label="PowerShell 终端">
              <div class="ide-card">
                <label class="ide-row ide-meta">工作目录 <input id="termCwdInput" placeholder="本地工作目录" spellcheck="false"></label>
                <div class="ide-row ide-toolbar term-quick">
                  <input id="termCmdInput" placeholder="输入 PowerShell 命令后回车运行…" aria-label="PowerShell 命令" spellcheck="false">
                  <button id="termRunBtn" class="primary" data-act="ide-run-cmd">▶ 运行</button>
                </div>
                <div class="ide-row term-quick">
                  ${['git status --short', 'Get-ChildItem', 'python --version'].map(command => `<button class="ghost panel-chip" data-act="ide-quick-cmd" data-command="${command}">${command}</button>`).join('')}
                </div>
              </div>
              <div id="terminalJobsHost"><div id="terminalEmpty" class="ide-empty">命令输出将显示在这里</div></div>
            </section>`}
            <section id="promptBasket" hidden aria-label="提示词组装栏">
              <div class="prompt-head"><strong id="clipCount"></strong><button class="ghost" data-act="clip-clear">清空</button></div>
              <div id="promptChips" class="prompt-chips"></div>
              <div class="prompt-input-row">
                <input id="promptNoteInput" placeholder="补一句给 Gemini 的要求（可留空）…" aria-label="给 Gemini 的要求">
                <button class="primary" data-act="clip-copy" title="复制指令，然后到 Gemini 手动粘贴">复制指令</button>
              </div>
            </section>
          </section>
          ${this.isPip ? '' : `
          <aside id="inspectorPanel" class="inspector" aria-label="审查面板">
            <div class="inspector-tabs" role="tablist">
              <button class="inspector-tab" data-act="inspector-tab" data-tab="artifacts" role="tab">${uiIcon('inspect')}预览 <span class="tab-count" id="artifactTabCount">0</span></button>
              <button class="inspector-tab" data-act="inspector-tab" data-tab="checkpoints" role="tab">${uiIcon('route')}变更 <span class="tab-count" id="checkpointTabCount">0</span></button>
              <button class="inspector-tab" data-act="inspector-tab" data-tab="browser" role="tab">${uiIcon('browser')}浏览器 <span class="tab-count" id="browserTabCount">0</span></button>
              <button class="inspector-tab" data-act="inspector-tab" data-tab="subagents" role="tab">${uiIcon('agents')}子智能体 <span class="tab-count" id="subagentTabCount">0</span></button>
            </div>
            <div id="inspectorBody" class="inspector-body"></div>
          </aside>`}
        </div>
      </div>
      <div id="hudToast" class="toast"></div>
    `;

    root.addEventListener('click', ev => {
      if (!ev.target.closest('.prefs-popover')) root.querySelector('.prefs-popover').open = false;
      this.handleClick(ev);
    });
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
      } else if (ev.target.id === 'dockRatioSlider') {
        this.draggingRatio = Number(ev.target.value);
        this.renderDockRatio();
      } else if (ev.target.id === 'ideEditorArea') {
        this.renderEditor();
      } else if (ev.target.id === 'promptNoteInput') {
        store.promptNote = ev.target.value;
      }
    });
    root.addEventListener('keydown', ev => {
      if (ev.target.id === 'renameInput' && ev.key === 'Enter') {
        this.submitRename();
      } else if (ev.target.id === 'renameInput' && ev.key === 'Escape') {
        this.inlineMode = null;
        this.render();
      } else if (ev.target.id === 'idePathInput' && ev.key === 'Enter') {
        ev.preventDefault();
        this.runWorkbenchAction('ide-go');
      } else if (ev.target.id === 'ideEditorArea' && ev.ctrlKey && ev.key.toLowerCase() === 's') {
        ev.preventDefault();
        this.runWorkbenchAction('ide-save');
      } else if (ev.target.id === 'termCmdInput' && !ev.isComposing) {
        this.handleTerminalKey(ev);
      } else if (ev.key === 'Escape' && root.querySelector('.prefs-popover').open) {
        root.querySelector('.prefs-popover').open = false;
        root.querySelector('.prefs-popover summary').focus();
      }
    });
    root.addEventListener('change', async ev => {
      if (ev.target.id === 'dockRatioSlider') {
        const ratio = Number(ev.target.value) / 100;
        this.draggingRatio = null;
        await this.applyDockRatio(ratio);
        return;
      }
      const profile = ev.target.closest('select[data-act="set-profile"]');
      if (profile) {
        try {
          const res = await apiPost('/api/settings', { tool_profile: profile.value });
          if (res.ok) store.settings = res.settings || store.settings;
          this.toast(res.ok ? '场景档位已切换；可在 Gemini 点击 Sync schema 或下次列表刷新生效' : (res.error || '切换失败'), res.ok ? 'success' : 'error');
        } catch {
          this.toast('场景档位切换失败', 'error');
        }
        return;
      }
      const artifact = ev.target.closest('select[data-act="select-artifact"]');
      if (artifact) {
        store.selectedArtifactId = artifact.value || null;
        this.renderInspector();
        this.prepareSelectedArtifact();
        return;
      }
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

  renderDockRatio() {
    const slider = this.doc.getElementById('dockRatioSlider');
    if (!slider) return;
    const pct = this.draggingRatio ?? Math.round(100 * (this.pendingRatio ?? store.dock.ratio));
    const side = this.pendingSide ?? store.dock.gemini_side;
    slider.disabled = store.dockBusy;
    if (this.draggingRatio == null) slider.value = pct;
    const label = formatRatioLabel(pct, side);
    slider.setAttribute('aria-valuetext', label);
    this.doc.getElementById('dockRatioBadge').textContent = label;
  }

  applyDockRatio(ratio, geminiSide) {
    return this.updateDock({
      action: store.dock.docked ? 'snap' : 'set_ratio', ratio, gemini_side: geminiSide, auto_launch: false,
      magnetic_follow: store.dock.magnetic_follow,
    });
  }

  async updateDock(body) {
    if (store.dockBusy) return;
    store.dockBusy = true;
    this.pendingRatio = body.ratio;
    this.pendingSide = body.gemini_side;
    renderAllViews();
    try {
      const res = await apiPost('/api/dock', body);
      if (!res.ok) {
        this.toast(res.error || '双窗贴靠操作失败', 'error');
        return;
      }
      store.dock = res.dock;
      const messages = {
        snap: body.ratio != null ? '双窗比例已调整' : 'Gemini 与工作台已并排',
        set_ratio: store.dock.docked ? '双窗比例已调整' : '双窗比例已保存',
        swap_side: '已互换 Gemini 与工作台位置',
        set_auto_companion: store.dock.auto_companion ? '已开启随 Gemini 自动弹出' : '已关闭随 Gemini 自动弹出',
        set_follow: store.dock.docked ? '已开启双窗磁吸联动' : '磁吸联动已启用，打开两扇窗口后可并排合体',
        undock: '已解除双窗磁吸联动',
      };
      this.toast(messages[body.action], 'success');
    } catch {
      this.toast('无法连接工作台，双窗贴靠操作失败', 'error');
    } finally {
      store.dockBusy = false;
      this.pendingRatio = this.pendingSide = null;
      renderAllViews();
    }
  }

  currentConversation() {
    const id = this.effectiveConvId(this.getVisibleConvs());
    return store.conversations.find(conv => conv.id === id);
  }

  async ideRequest(action, body = {}) {
    const result = await apiPost('/api/ide/' + action, { conv_id: this.currentConversation()?.id, ...body });
    if (!result.ok) throw new Error(result.error || '本地工作台操作失败');
    return result;
  }

  async changeMode(mode) {
    if (mode === 'inspector') {
      store.inspectorOpen = this.narrow || !store.inspectorOpen;
      this.render();
      return;
    }
    this.mode = mode;
    if (this.narrow) store.inspectorOpen = false;
    this.render();
    if (mode === 'files' && this.ideCurrentDir == null) {
      const roots = await this.ideRequest('roots');
      this.doc.getElementById('ideRoots').innerHTML = roots.roots.map(path => `<option value="${esc(path)}"></option>`).join('');
      if (this.mode === 'files' && this.ideCurrentDir == null) {
        await this.loadIdeDirectory(roots.workspace_hint || roots.default_path);
      }
    } else if (mode === 'terminal') {
      const input = this.doc.getElementById('termCwdInput');
      if (input.value && input.value !== this.termDefaultCwd) return;
      const roots = this.ideCurrentDir ? null : await this.ideRequest('roots');
      if (input.value && input.value !== this.termDefaultCwd) return;
      this.termDefaultCwd = this.ideCurrentDir || roots?.workspace_hint || roots?.default_path || '';
      input.value = this.termDefaultCwd;
    }
  }

  async loadIdeDirectory(path, offset = 0) {
    const entries = this.doc.getElementById('ideEntries');
    const request = (this.ideListRequest || 0) + 1;
    this.ideListRequest = request;
    entries.setAttribute('aria-busy', 'true');
    try {
      const data = await this.ideRequest('list', { path, offset });
      if (this.ideListRequest !== request) return;
      this.ideEntries = offset ? [...this.ideEntries, ...data.entries] : data.entries;
      this.ideCurrentDir = data.absolute_path;
      this.ideParent = data.parent;
      this.ideNextOffset = data.next_offset;
      this.doc.getElementById('idePathInput').value = data.absolute_path;
      this.renderIdeEntries();
    } catch (error) {
      if (this.ideListRequest === request) throw error;
    } finally {
      if (this.ideListRequest === request) entries.removeAttribute('aria-busy');
    }
  }

  renderIdeEntries() {
    this.doc.getElementById('ideParentBtn').disabled = this.ideParent == null;
    const entries = [...this.ideEntries].sort((a, b) =>
      Number(!['directory', 'drive'].includes(a.kind)) - Number(!['directory', 'drive'].includes(b.kind))
      || a.name.localeCompare(b.name, 'zh-CN', { sensitivity: 'base', numeric: true }));
    const rows = entries.map(entry => {
      if (!entry.path) return `<div class="ide-entry ide-meta">${esc(entry.name)} · 不可访问</div>`;
      const isFile = entry.kind === 'file';
      const selected = this.ideFile?.path === entry.path;
      const size = entry.size < 1024 ? `${entry.size} B` : entry.size < 1048576
        ? `${(entry.size / 1024).toFixed(1)} KB` : `${(entry.size / 1048576).toFixed(1)} MB`;
      return `<div class="ide-entry">
        <button class="ghost ide-name${selected ? ' active-lock' : ''}" data-act="${isFile ? 'ide-open-file' : 'ide-open-dir'}"
          data-path="${esc(entry.path)}" title="${esc(entry.name)}">${isFile ? '📄' : '📁'} <span>${esc(entry.name)}</span></button>
        ${isFile ? `<span class="ide-meta">${size}</span>` : ''}
        <button class="ghost" data-act="clip-path" data-path="${esc(entry.path)}" title="加入提示词">引用</button>
      </div>`;
    }).join('');
    this.doc.getElementById('ideEntries').innerHTML = (rows || '<div class="ide-empty">此目录没有可显示的条目</div>')
      + (this.ideNextOffset == null ? '' : '<button class="ghost" data-act="ide-more">加载更多</button>');
  }

  canReplaceEditor() {
    if (this.ideSaving || this.ideReading) return false;
    return !this.ideFile || this.doc.getElementById('ideEditorArea').value === this.ideFile.baseline
      || this.doc.defaultView.confirm('此文件有未保存的改动。放弃改动？');
  }

  async openIdeFile(path) {
    if (this.ideFile?.path === path || !this.canReplaceEditor()) return;
    const editor = this.doc.getElementById('ideEditorArea');
    this.ideReading = true;
    editor.disabled = true;
    this.renderEditor();
    try {
      const data = await this.ideRequest('read', { path });
      const newline = data.text.includes('\r\n') && !data.text.replaceAll('\r\n', '').includes('\n') ? '\r\n' : '\n';
      editor.value = data.text;
      this.ideFile = { ...data, baseline: editor.value, newline };
      this.renderIdeEntries();
      if (data.truncated) this.toast('仅显示文件前部。此预览为只读。');
    } finally {
      this.ideReading = false;
      editor.disabled = false;
      this.renderEditor();
    }
    if (this.mode === 'files') editor.focus();
  }

  renderEditor() {
    const file = this.ideFile;
    const editor = this.doc.getElementById('ideEditorArea');
    this.doc.getElementById('ideEditor').hidden = !file;
    this.doc.getElementById('filesView').classList.toggle('editor-open', Boolean(file));
    if (!file) return;
    const dirty = editor.value !== file.baseline;
    const name = this.doc.getElementById('ideFileName');
    name.textContent = (file.path.split(/[\\/]/).pop() || file.path) + (dirty ? ' *' : '') + (file.truncated ? ' · 只读' : '');
    name.title = file.path;
    editor.readOnly = file.truncated;
    this.doc.getElementById('ideSaveBtn').disabled = !dirty || file.truncated || Boolean(this.ideReading || this.ideSaving);
  }

  async saveIdeFile() {
    const file = this.ideFile;
    const value = this.doc.getElementById('ideEditorArea').value;
    if (!file || file.truncated || value === file.baseline || this.ideSaving || this.ideReading) return;
    this.ideSaving = true;
    this.renderEditor();
    try {
      const saved = await this.ideRequest('write', {
        path: file.path, text: value.replaceAll('\n', file.newline), expected_sha256: file.sha256,
      });
      file.sha256 = saved.sha256;
      file.baseline = value;
      this.toast('文件已保存', 'success');
    } finally {
      this.ideSaving = false;
      this.renderEditor();
    }
  }

  handleTerminalKey(ev) {
    if (ev.key === 'Enter') {
      ev.preventDefault();
      this.runWorkbenchAction('ide-run-cmd');
    } else if ((ev.key === 'ArrowUp' || ev.key === 'ArrowDown') && this.termHistory.length) {
      ev.preventDefault();
      if (this.termHistoryIndex === this.termHistory.length && ev.key === 'ArrowUp') this.termDraft = ev.target.value;
      const delta = ev.key === 'ArrowUp' ? -1 : 1;
      this.termHistoryIndex = Math.max(0, Math.min(this.termHistory.length, this.termHistoryIndex + delta));
      ev.target.value = this.termHistory[this.termHistoryIndex] ?? this.termDraft ?? '';
    }
  }

  async runTerminal() {
    const input = this.doc.getElementById('termCmdInput');
    const cwd = this.doc.getElementById('termCwdInput');
    const run = this.doc.getElementById('termRunBtn');
    const command = input.value.trim();
    if (run.disabled) return;
    if (!command) throw new Error('请输入要执行的命令。');
    run.disabled = true;
    try {
      const result = await this.ideRequest('terminal', { command, cwd: cwd.value.trim() });
      applyJob(result.job);
      if (this.termHistory.at(-1) !== command) this.termHistory = [...this.termHistory, command].slice(-100);
      this.termHistoryIndex = this.termHistory.length;
      this.termDraft = '';
      if (!cwd.value) cwd.value = result.cwd;
      if (input.value.trim() === command) input.value = '';
    } finally {
      run.disabled = false;
    }
  }

  addPromptClip(label, detail = '', text = '') {
    if (!store.promptClips.some(clip => clip.label === label && clip.detail === detail && clip.text === text)) {
      store.promptClips.push({ label, detail, text });
    }
    for (const view of store.views) view.renderPromptBasket();
  }

  renderPromptBasket() {
    const basket = this.doc.getElementById('promptBasket');
    basket.hidden = !store.promptClips.length;
    this.doc.getElementById('clipCount').textContent = `已选上下文 (${store.promptClips.length})`;
    const chips = this.doc.getElementById('promptChips');
    const html = store.promptClips.map((clip, index) => `<button data-act="clip-remove" data-index="${index}"
      title="移除 ${esc(clip.label)}">${esc(clip.label)} ×</button>`).join('');
    if (chips.innerHTML !== html) chips.innerHTML = html;
    const note = this.doc.getElementById('promptNoteInput');
    if (note.value !== store.promptNote) note.value = store.promptNote;
  }

  async runWorkbenchAction(action, button, stepEl) {
    try {
      switch (action) {
        case 'ide-mode': await this.changeMode(button.dataset.mode); break;
        case 'ide-go': await this.loadIdeDirectory(this.doc.getElementById('idePathInput').value.trim()); break;
        case 'ide-parent': if (this.ideParent != null) await this.loadIdeDirectory(this.ideParent); break;
        case 'ide-refresh': await this.loadIdeDirectory(this.ideCurrentDir ?? ''); break;
        case 'ide-more': if (this.ideNextOffset != null) await this.loadIdeDirectory(this.ideCurrentDir, this.ideNextOffset); break;
        case 'ide-use-conv-ws': {
          const path = this.currentConversation()?.workspace_hint;
          if (!path) throw new Error('当前对话暂无工作目录。');
          await this.loadIdeDirectory(path);
          break;
        }
        case 'ide-open-dir': await this.loadIdeDirectory(button.dataset.path); break;
        case 'ide-open-file': await this.openIdeFile(button.dataset.path); break;
        case 'ide-save': await this.saveIdeFile(); break;
        case 'ide-close-file':
          if (this.canReplaceEditor()) {
            this.ideFile = null;
            this.doc.getElementById('ideEditorArea').value = '';
            this.renderEditor();
            this.renderIdeEntries();
          }
          break;
        case 'ide-clip-selection': {
          const editor = this.doc.getElementById('ideEditorArea');
          const path = this.ideFile.path;
          const hasSelection = editor.selectionStart !== editor.selectionEnd;
          const start = hasSelection ? editor.selectionStart : 0;
          const end = hasSelection ? editor.selectionEnd : editor.value.length;
          const text = editor.value.slice(start, end);
          const first = editor.value.slice(0, start).split('\n').length;
          const last = Math.max(first, editor.value.slice(0, Math.max(start, end - 1)).split('\n').length);
          const range = `L${first}-L${last}`;
          this.addPromptClip(`${path.split(/[\\/]/).pop()} ${range}`, `${path} (${range})`, text);
          break;
        }
        case 'ide-quick-cmd': {
          const input = this.doc.getElementById('termCmdInput');
          input.value = button.dataset.command;
          input.focus();
          break;
        }
        case 'ide-run-cmd': await this.runTerminal(); break;
        case 'clip-path': {
          const path = button.dataset.path;
          const step = stepEl && store.items.find(item => item.id === Number(stepEl.dataset.id));
          this.addPromptClip(path.split(/[\\/]/).filter(Boolean).pop() || path, path, step?.preview || '');
          break;
        }
        case 'clip-job': {
          const job = store.jobs.find(item => item.job_id === button.dataset.job);
          if (job) this.addPromptClip(job.command, `目录：${job.cwd}`, this.jobOutput(job));
          break;
        }
        case 'clip-remove':
          store.promptClips.splice(Number(button.dataset.index), 1);
          for (const view of store.views) view.renderPromptBasket();
          break;
        case 'clip-clear':
          store.promptClips = [];
          store.promptNote = '';
          for (const view of store.views) view.renderPromptBasket();
          break;
        case 'clip-copy': {
          const snippets = store.promptClips.map(({ label, detail, text }) => [
            `### ${label.replace(/[\r\n]+/g, ' ')}`, detail,
            text && text.split('\n').map(line => '    ' + line).join('\n'),
          ].filter(Boolean).join('\n\n'));
          const prompt = [store.promptNote.trim() || '请参考以下工作区上下文。', ...snippets].join('\n\n');
          await this.doc.defaultView.navigator.clipboard.writeText(prompt);
          this.toast('指令已复制，可在 Gemini 中按 Ctrl+V 粘贴', 'success');
          break;
        }
      }
    } catch (error) {
      this.toast(error.message || '本地工作台操作失败', 'error');
    }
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
    if (stepEl && btn) ev.preventDefault();
    if (act.startsWith('ide-') || act.startsWith('clip-')) {
      await this.runWorkbenchAction(act, btn, stepEl);
      return;
    }
    if (act === 'open-pip') {
      openPipWindow();
    } else if (act === 'toggle-notify') {
      toggleNotifications();
    } else if (act === 'toggle-auto-companion') {
      await this.updateDock({ action: 'set_auto_companion', auto_companion: store.dock.auto_companion === false });
    } else if (act === 'dock-swap') {
      await this.updateDock({ action: 'swap_side', auto_launch: false });
    } else if (act === 'dock-reset-31') {
      await this.applyDockRatio(.75, 'left');
    } else if (act === 'dock-follow') {
      await this.updateDock(store.dock.magnetic_follow
        ? { action: 'undock' }
        : { action: 'set_follow', magnetic_follow: true });
    } else if (act === 'toggle-desktop') {
      try {
        const enabled = !store.settings.desktop_enabled;
        const res = await apiPost('/api/settings', { desktop_enabled: enabled });
        if (res.ok) store.settings = res.settings || store.settings;
        this.toast(res.ok ? (enabled ? '已恢复桌面无障碍操控' : '已暂停桌面无障碍操控') : (res.error || '切换失败'), res.ok ? 'success' : 'error');
        renderAllViews();
      } catch {
        this.toast('UIA 状态切换失败', 'error');
      }
    } else if (act === 'toggle-inspector') {
      store.inspectorOpen = !store.inspectorOpen;
      renderAllViews();
    } else if (act === 'inspector-tab') {
      store.inspectorTab = btn.dataset.tab || 'artifacts';
      store.inspectorOpen = true;
      renderAllViews();
    } else if (act === 'toggle-progress') {
      this.progressCollapsed = !this.progressCollapsed;
      this.renderProgressPanel();
    } else if (act === 'refresh-artifact') {
      await this.prepareSelectedArtifact(true);
    } else if (act === 'artifact-path') {
      try {
        const res = await apiPost('/api/path/action', { path: btn.dataset.path, action: btn.dataset.action });
        this.toast(res.ok ? (btn.dataset.action === 'reveal' ? '已定位交付物' : '已用系统应用打开') : (res.error || '路径操作失败'), res.ok ? 'success' : 'error');
      } catch {
        this.toast('交付物路径操作失败', 'error');
      }
    } else if (act === 'show-checkpoint') {
      await this.loadCheckpoint(btn.dataset.cid);
    } else if (act === 'diff-mode') {
      store.diffMode = btn.dataset.mode === 'unified' ? 'unified' : 'side';
      this.renderInspector();
    } else if (act === 'ask-revert') {
      this.revertConfirm = { checkpoint_id: btn.dataset.cid, path: btn.dataset.path || '' };
      this.renderInspector();
    } else if (act === 'cancel-revert') {
      this.revertConfirm = null;
      this.renderInspector();
    } else if (act === 'confirm-revert') {
      btn.disabled = true;
      try {
        const force = !!this.doc.getElementById('revertForce')?.checked;
        const res = await apiPost('/api/checkpoints/revert', {
          checkpoint_id: btn.dataset.cid,
          paths: btn.dataset.path ? [btn.dataset.path] : undefined,
          force,
        });
        if (res.ok) {
          this.revertConfirm = null;
          this.toast(force ? '已强制撤回快照' : '已安全撤回快照', 'success');
          await refreshState();
          await this.loadCheckpoint(btn.dataset.cid);
        } else {
          this.toast(res.error || '撤回失败', 'error');
        }
      } catch {
        this.toast('撤回失败', 'error');
      } finally {
        btn.disabled = false;
      }
    } else if (act === 'close-browser') {
      try {
        const res = await apiPost('/api/browser/close', { session_id: btn.dataset.session });
        if (res.ok) {
          store.browser = store.browser.filter(item => item.session_id !== btn.dataset.session);
          this.toast('浏览器会话已关闭', 'success');
          renderAllViews();
        } else {
          this.toast(res.error || '关闭会话失败', 'error');
        }
      } catch {
        this.toast('关闭浏览器会话失败', 'error');
      }
    } else if (act === 'cancel-subagent') {
      try {
        const res = await apiPost('/api/subagents/cancel', { subagent_id: btn.dataset.agent });
        if (res.ok) {
          const index = store.subagents.findIndex(item => item.subagent_id === btn.dataset.agent);
          if (index >= 0) store.subagents[index] = { ...store.subagents[index], ...res.subagent };
          this.toast('已请求终止子智能体', 'success');
          renderAllViews();
        } else {
          this.toast(res.error || '终止失败', 'error');
        }
      } catch {
        this.toast('终止子智能体失败', 'error');
      }
    } else if (act === 'step-diff') {
      store.inspectorOpen = true;
      store.inspectorTab = 'checkpoints';
      store.diffMode = 'side';
      renderAllViews();
      await this.loadCheckpoint(btn.dataset.cid);
    } else if (act === 'step-revert') {
      store.inspectorOpen = true;
      store.inspectorTab = 'checkpoints';
      store.diffMode = 'side';
      renderAllViews();
      await this.loadCheckpoint(btn.dataset.cid);
      this.revertConfirm = { checkpoint_id: btn.dataset.cid, path: btn.dataset.path || '' };
      this.renderInspector();
    } else if (act === 'step-preview') {
      store.inspectorOpen = true;
      store.inspectorTab = 'artifacts';
      store.selectedArtifactId = btn.dataset.artifact || null;
      renderAllViews();
      this.prepareSelectedArtifact();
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
      lockBtn.classList.toggle('active-lock', Boolean(locked));
      lockBtn.innerHTML = uiIcon('route') + (locked ? '已锁定当前对话' : '智能自动分流');
    }
    const vBtn = this.doc.getElementById('toggleVerifyBtn');
    if (vBtn) {
      const verifyCount = store.conversations.find(c => c.id === 'conv_system_verify')?.stats?.total || 0;
      vBtn.innerHTML = uiIcon('check') + (verifyCount > 0 ? `连接自检 ${verifyCount}` : '连接自检');
      vBtn.hidden = verifyCount === 0 && store.routing.hide_verify;
      vBtn.style.opacity = store.routing.hide_verify ? '0.45' : '1';
      vBtn.title = store.routing.hide_verify ? '当前已隐藏系统自检（点击显示）' : '正在显示系统自检（点击隐藏）';
    }
    const notify = this.doc.getElementById('notifyBtn');
    notify.setAttribute('aria-pressed', String(store.notifications));
    notify.title = store.notifications ? '关闭声音与标题提醒' : '开启声音与标题提醒';
    notify.style.opacity = store.notifications ? '1' : '0.55';
    const profile = this.doc.getElementById('profileSelect');
    if (profile) profile.value = store.settings.tool_profile || 'all';
    const desktop = this.doc.getElementById('desktopToggleBtn');
    if (desktop) {
      const enabled = store.settings.desktop_enabled !== false;
      desktop.innerHTML = uiIcon('shield') + (enabled ? '桌面控制已开启' : '桌面控制已暂停');
      desktop.classList.toggle('warning', !enabled);
      desktop.setAttribute('aria-pressed', String(enabled));
    }
    for (const [id, pressed] of [['autoCompanionBtn', store.dock.auto_companion !== false], ['dockFollowBtn', store.dock.magnetic_follow]]) {
      const button = this.doc.getElementById(id);
      if (button) {
        button.disabled = store.dockBusy;
        button.classList.toggle('active-lock', pressed);
        button.setAttribute('aria-pressed', String(pressed));
      }
    }
    for (const id of ['dockSwapBtn', 'dockRatioBadge']) {
      const button = this.doc.getElementById(id);
      if (button) button.disabled = store.dockBusy;
    }
    this.renderDockRatio();
    const inspectorToggle = this.doc.getElementById('inspectorToggleBtn');
    if (inspectorToggle) {
      inspectorToggle.classList.toggle('active-lock', store.inspectorOpen);
      inspectorToggle.setAttribute('aria-pressed', String(store.inspectorOpen));
    }
    const workspace = this.doc.querySelector('.workspace');
    if (workspace) workspace.classList.toggle('inspector-closed', !store.inspectorOpen);

    this.renderModes();
    this.renderFocusBanner();
    this.renderProgressPanel();
    this.renderConvStrip(visibleConvs, curId);
    this.renderSidebar(visibleConvs, curId);
    if (this.mode === 'feed') {
      this.renderConvToolbar(visibleConvs, curId);
      this.renderFeedOnly(visibleConvs, curId);
    }
    this.renderJobs();
    this.renderInspector();
    this.renderPromptBasket();
  }

  renderModes() {
    if (this.isPip) return;
    this.doc.querySelector('.app-shell').dataset.mode = this.mode;
    for (const button of this.doc.querySelectorAll('.mode-tabs button')) {
      const mode = button.dataset.mode;
      const active = mode === 'inspector' ? store.inspectorOpen
        : mode === this.mode && !(this.narrow && store.inspectorOpen);
      button.setAttribute('aria-pressed', String(active));
    }
    const activity = this.doc.getElementById('activityView');
    const terminal = this.doc.getElementById('terminalView');
    activity.hidden = this.doc.getElementById('convToolbar').hidden = this.mode !== 'feed';
    this.doc.getElementById('filesView').hidden = this.mode !== 'files';
    terminal.hidden = this.mode !== 'terminal';
    const host = terminal.hidden ? activity : this.doc.getElementById('terminalJobsHost');
    const jobSection = this.doc.getElementById('jobSection');
    if (jobSection.parentNode !== host) host.prepend(jobSection);
  }

  jobOutput(job) {
    return [job.stdout && 'stdout\n' + job.stdout, job.stderr && 'stderr\n' + job.stderr]
      .filter(Boolean).join('\n\n') || '暂无输出';
  }

  renderJobs() {
    const section = this.doc.getElementById('jobSection');
    const list = this.doc.getElementById('jobList');
    section.hidden = store.jobs.length === 0;
    const terminal = this.mode === 'terminal';
    const terminalEmpty = this.doc.getElementById('terminalEmpty');
    if (terminalEmpty) terminalEmpty.hidden = !section.hidden;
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
    const jobs = store.jobs.slice().sort(terminal ? (a, b) => b.started_at - a.started_at : sortJobs);
    for (const [index, job] of jobs.entries()) {
      let card = this.jobCards.get(job.job_id);
      if (!card) {
        card = this.doc.createElement('article');
        card.className = 'job-card';
        card.innerHTML = `
          <div class="job-head">
            <span class="job-command"></span><span class="badge"></span><span class="job-time"></span>
            <button class="ghost danger" data-act="stop-job">⏹ 终止任务</button>
            <button class="ghost" data-act="clip-job" hidden>引用输出</button>
          </div>
          <details class="job-console"><summary>stdout / stderr</summary><pre></pre></details>
        `;
        for (const button of card.querySelectorAll('button')) button.dataset.job = job.job_id;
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
      card.querySelector('[data-act="clip-job"]').hidden = !terminal;
      if (terminal) card.querySelector('.job-console').open = true;
      const consoleOutput = card.querySelector('pre');
      const output = this.jobOutput(job);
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

  renderProgressPanel() {
    const panel = this.doc.getElementById('progressPanel');
    if (!panel) return;
    const progress = store.progress || {};
    const steps = Array.isArray(progress.steps) ? progress.steps : [];
    if (!progress.focus && steps.length === 0) {
      panel.innerHTML = '';
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    const done = steps.filter(step => step.status === 'done').length;
    const resolved = steps.filter(step => step.status === 'done' || step.status === 'skipped').length;
    const percent = steps.length ? Math.round(resolved / steps.length * 100) : 0;
    const icons = { done: '✅', in_progress: '🔄', pending: '⏳', skipped: '⏭️', failed: '❌' };
    const stepHtml = steps.map(step => `
      <div class="progress-step ${esc(step.status)}" title="${esc(step.detail || step.title)}">
        ${step.status === 'in_progress' ? '<span class="pulse"></span>' : ''}
        <span>${icons[step.status] || '•'} ${esc(step.title)}</span>
      </div>`).join('');
    panel.innerHTML = `
      <div class="progress-panel">
        <div class="progress-head">
          <span class="progress-focus" title="${esc(progress.focus || '当前任务')}">${esc(progress.focus || '当前任务')}</span>
          <span class="progress-count">${done}/${steps.length} 已完成</span>
          <button class="ghost" data-act="toggle-progress" title="${this.progressCollapsed ? '展开任务步骤' : '收起任务步骤'}">${this.progressCollapsed ? '▸ 展开' : '✕ 收起'}</button>
        </div>
        <div class="progress-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}">
          <div class="progress-fill" style="width:${percent}%"></div>
        </div>
        ${this.progressCollapsed ? '' : `<div class="progress-steps">${stepHtml}</div>`}
      </div>`;
  }

  renderInspector() {
    if (this.isPip) return;
    const panel = this.doc.getElementById('inspectorPanel');
    const body = this.doc.getElementById('inspectorBody');
    if (!panel || !body) return;
    const counts = {
      artifacts: store.artifacts.length,
      checkpoints: store.checkpoints.length,
      browser: store.browser.length,
      subagents: store.subagents.filter(item => item.status === 'running').length,
    };
    for (const button of panel.querySelectorAll('[data-act="inspector-tab"]')) {
      const tab = button.dataset.tab;
      button.classList.toggle('active', store.inspectorTab === tab);
      button.setAttribute('aria-selected', String(store.inspectorTab === tab));
    }
    this.doc.getElementById('artifactTabCount').textContent = counts.artifacts;
    this.doc.getElementById('checkpointTabCount').textContent = counts.checkpoints;
    this.doc.getElementById('browserTabCount').textContent = counts.browser;
    this.doc.getElementById('subagentTabCount').textContent = counts.subagents;
    const selectedArtifact = store.artifacts.find(item => item.artifact_id === store.selectedArtifactId) || store.artifacts[0];
    const signature = JSON.stringify([
      store.inspectorTab, store.inspectorOpen, store.diffMode, this.revertConfirm,
      selectedArtifact && [selectedArtifact.artifact_id, selectedArtifact.version, selectedArtifact.render_mode, selectedArtifact.preview_url],
      store.artifacts.map(item => [item.artifact_id, item.title, item.version]),
      store.inspectorTab === 'checkpoints' && [store.checkpoints, store.plans, store.checkpointDetail],
      store.inspectorTab === 'browser' && store.browser,
      store.inspectorTab === 'subagents' && store.subagents,
    ]);
    if (signature === this.inspectorSignature) return;
    this.inspectorSignature = signature;
    if (store.inspectorTab === 'artifacts') body.innerHTML = this.renderArtifactsInspector();
    else if (store.inspectorTab === 'checkpoints') body.innerHTML = this.renderCheckpointsInspector();
    else if (store.inspectorTab === 'browser') body.innerHTML = this.renderBrowserInspector();
    else body.innerHTML = this.renderSubagentsInspector();
    if (store.inspectorTab === 'artifacts') queueMicrotask(() => this.prepareSelectedArtifact());
    if (store.inspectorTab === 'subagents') {
      queueMicrotask(() => {
        for (const output of body.querySelectorAll('.subagent-output')) output.scrollTop = output.scrollHeight;
      });
    }
  }

  renderArtifactsInspector() {
    if (!store.artifacts.length) return '<div class="inspector-empty">Gemini 生成文档、图片、PDF 或网页后，交付物会在这里实时出现。</div>';
    const selected = store.artifacts.find(item => item.artifact_id === store.selectedArtifactId) || store.artifacts[0];
    store.selectedArtifactId = selected.artifact_id;
    const path = selected.abs_path || selected.path || '';
    return `
      <div class="inspector-section artifact-preview">
        <div class="section-head"><span>✨ ${esc(selected.title || '交付物预览')}</span><span class="badge">${esc(selected.kind)} · v${esc(selected.version)}</span></div>
        <div class="section-body">
          <div class="artifact-toolbar">
            <select data-act="select-artifact" aria-label="选择交付物">
              ${store.artifacts.map(item => `<option value="${esc(item.artifact_id)}" ${item.artifact_id === selected.artifact_id ? 'selected' : ''}>${esc(item.title || item.path)} · ${esc(item.kind)} · v${esc(item.version)}</option>`).join('')}
            </select>
            <button data-act="refresh-artifact" title="刷新或生成高保真预览">🔄 刷新预览</button>
            <button data-act="artifact-path" data-action="reveal" data-path="${esc(path)}" title="在资源管理器中定位">📂 定位</button>
            <button data-act="artifact-path" data-action="open" data-path="${esc(path)}" title="用系统默认应用打开">📄 系统打开</button>
          </div>
          <div class="card-meta"><span>${esc(selected.bytes || 0)} 字节</span><span>${esc(selected.render_mode || 'raw')}</span><span>${esc(selected.updated_at || '')}</span></div>
          ${selected.preview_url ? `<iframe class="preview-frame" src="${esc(selected.preview_url)}" title="${esc(selected.title || '交付物预览')}" referrerpolicy="no-referrer"></iframe>` : '<div class="inspector-empty">此交付物暂不支持内嵌预览。</div>'}
        </div>
      </div>`;
  }

  async prepareSelectedArtifact(force = false) {
    const selected = store.artifacts.find(item => item.artifact_id === store.selectedArtifactId) || store.artifacts[0];
    if (!selected) return;
    if (!force && !(selected.kind === 'office' && selected.render_mode === 'pending')) return;
    const key = `${selected.artifact_id}:${selected.version}`;
    if (!force && this.artifactPreviewAttempts.has(key)) return;
    if (this.preparingArtifacts.has(key)) return;
    if (!force) this.artifactPreviewAttempts.add(key);
    this.preparingArtifacts.add(key);
    try {
      const res = await apiPost('/api/artifacts/preview', { artifact_id: selected.artifact_id });
      if (res.ok && res.artifact) {
        upsertArtifact(res.artifact);
        store.selectedArtifactId = res.artifact.artifact_id;
        this.inspectorSignature = '';
        this.renderInspector();
        if (force) this.toast('预览已刷新', 'success');
      } else if (force) {
        this.toast(res.error || '预览生成失败', 'error');
      }
    } catch {
      if (force) this.toast('预览生成失败', 'error');
    } finally {
      this.preparingArtifacts.delete(key);
    }
  }

  renderCheckpointsInspector() {
    const detail = store.checkpointDetail;
    const checkpoint = detail?.checkpoint;
    const snapshots = store.checkpoints || [];
    const plans = store.plans || [];
    const snapshotHtml = snapshots.length ? snapshots.map(item => `
      <button class="checkpoint-item ${checkpoint?.checkpoint_id === item.checkpoint_id ? 'selected' : ''}" data-act="show-checkpoint" data-cid="${esc(item.checkpoint_id)}">
        <span class="checkpoint-main">
          <span class="checkpoint-title">${esc(item.tool_name || '文件变更')} · ${esc(item.file_count || 0)} 个文件</span>
          <span class="checkpoint-meta">${esc(item.created_at || '')} · ${esc(item.conv_id || '')}</span>
        </span>
        <span class="diff-stat"><span class="added">+${esc(item.added_lines || 0)}</span> / <span class="removed">-${esc(item.removed_lines || 0)}</span></span>
      </button>`).join('') : '<div class="inspector-empty">尚无时光机快照。</div>';
    const planHtml = plans.length ? plans.map(item => `
      <div class="plan-item">
        <span class="plan-main">
          <span class="plan-title">${esc(item.title || item.plan_id || '变更计划')}</span>
          <span class="plan-meta">${esc(item.file_count || 0)} 文件 · ${esc(item.operations_count || 0)} 操作 · ${esc(item.plan_id || '')}</span>
        </span>
        <span class="diff-stat"><span class="added">+${esc(item.added_lines || 0)}</span> / <span class="removed">-${esc(item.removed_lines || 0)}</span></span>
      </div>`).join('') : '<div class="inspector-empty">尚无变更预演。</div>';
    let detailHtml = '<div class="inspector-empty">点击上方快照查看双栏红绿 Diff 或统一 Diff。</div>';
    if (detail && checkpoint) {
      const files = detail.files || [];
      const confirm = this.revertConfirm;
      const confirmHtml = confirm && confirm.checkpoint_id === checkpoint.checkpoint_id ? `
        <div class="revert-confirm">
          <span>${confirm.path ? `确认撤回「${esc(confirm.path)}」？` : '确认撤回此快照中的全部文件？'}</span>
          <label><input id="revertForce" type="checkbox"> 强制覆盖冲突</label>
          <button class="danger" data-act="confirm-revert" data-cid="${esc(checkpoint.checkpoint_id)}" data-path="${esc(confirm.path || '')}">确认撤回</button>
          <button data-act="cancel-revert">取消</button>
        </div>` : '';
      const filesHtml = files.map(file => {
        const sideRows = Array.isArray(file.side_by_side) ? file.side_by_side : [];
        const sideHtml = sideRows.length ? `
          <div class="diff-side-head"><span>原文件</span><span>变更后</span></div>
          ${sideRows.map(row => {
            const leftClass = row.kind === 'removed' ? 'removed' : row.kind === 'modified' ? 'modified-left' : '';
            const rightClass = row.kind === 'added' ? 'added' : row.kind === 'modified' ? 'modified-right' : '';
            return `<div class="diff-row">
              <div class="diff-cell ${leftClass}"><span class="diff-line-no">${esc(row.left_line ?? '')}</span><span class="diff-code">${esc(row.left ?? '')}</span></div>
              <div class="diff-cell ${rightClass}"><span class="diff-line-no">${esc(row.right_line ?? '')}</span><span class="diff-code">${esc(row.right ?? '')}</span></div>
            </div>`;
          }).join('')}` : `<div class="inspector-empty">${file.binary ? '二进制文件不展示文本 Diff。' : '没有可展示的文本行。'}</div>`;
        return `
          <div class="diff-file">
            <div class="diff-file-head">
              <span class="diff-file-path" title="${esc(file.abs_path || file.path)}">${esc(file.path)}</span>
              <span class="diff-stat"><span class="added">+${esc(file.added_lines || 0)}</span> / <span class="removed">-${esc(file.removed_lines || 0)}</span></span>
              <button class="ghost danger" data-act="ask-revert" data-cid="${esc(checkpoint.checkpoint_id)}" data-path="${esc(file.path)}">↩️ 单文件撤回</button>
            </div>
            ${store.diffMode === 'unified' ? `<pre class="unified-diff">${esc(file.diff || detail.diff || '')}</pre>` : sideHtml}
          </div>`;
      }).join('');
      detailHtml = `
        <div class="inspector-section">
          <div class="section-head"><span>🔀 ${esc(checkpoint.checkpoint_id)}</span><span class="badge">${esc(checkpoint.tool_name || '')}</span></div>
          <div class="section-body">
            <div class="diff-toolbar">
              <div class="segmented">
                <button class="${store.diffMode === 'side' ? 'active' : ''}" data-act="diff-mode" data-mode="side">双栏红绿对比</button>
                <button class="${store.diffMode === 'unified' ? 'active' : ''}" data-act="diff-mode" data-mode="unified">统一 Diff</button>
              </div>
              <button class="danger" data-act="ask-revert" data-cid="${esc(checkpoint.checkpoint_id)}">↩️ 一键撤回此快照</button>
            </div>
            ${confirmHtml}
            ${detail.diff_truncated ? '<div class="card-meta">Diff 已截断以避免界面过大。</div>' : ''}
            ${filesHtml || '<div class="inspector-empty">此快照没有文件详情。</div>'}
          </div>
        </div>`;
    }
    return `
      <div class="inspector-section">
        <div class="section-head"><span>⏪ 时光机快照</span><span class="badge">${snapshots.length}</span></div>
        <div class="section-body"><div class="checkpoint-list">${snapshotHtml}</div></div>
      </div>
      <div class="inspector-section">
        <div class="section-head"><span>🧪 最近变更预演</span><span class="badge">${plans.length}</span></div>
        <div class="section-body"><div class="plan-list">${planHtml}</div></div>
      </div>
      ${detailHtml}`;
  }

  async loadCheckpoint(checkpointId) {
    if (!checkpointId) return;
    try {
      const res = await apiPost('/api/checkpoints/show', { checkpoint_id: checkpointId });
      if (!res.ok) {
        this.toast(res.error || '快照加载失败', 'error');
        return;
      }
      store.checkpointDetail = res;
      store.selectedCheckpointId = checkpointId;
      store.inspectorOpen = true;
      store.inspectorTab = 'checkpoints';
      this.inspectorSignature = '';
      renderAllViews();
    } catch {
      this.toast('快照加载失败', 'error');
    }
  }

  renderBrowserInspector() {
    if (!store.browser.length) return '<div class="inspector-empty">当前没有活动 CDP 浏览器会话。</div>';
    return store.browser.map(item => {
      const errors = item.recent_errors || item.errors || [];
      const elementCount = item.element_count ?? (Array.isArray(item.elements) ? item.elements.length : 0);
      return `
        <div class="browser-card">
          <div class="card-head">
            <span class="card-title">${esc(item.title || item.session_id || '浏览器会话')}</span>
            <span class="badge ${item.status === 'running' ? 'running' : item.status === 'exited' ? 'error' : ''}">${esc(item.status || 'unknown')}</span>
            <button class="ghost danger" data-act="close-browser" data-session="${esc(item.session_id)}">⏹ 关闭会话</button>
          </div>
          <div class="card-meta"><span>会话 ${esc(item.session_id || 'default')}</span><span>元素 ${esc(elementCount)}</span><span>Console ${esc(item.console_error_count || 0)}</span><span>Network ${esc(item.network_error_count || 0)}</span></div>
          ${item.url ? `<div class="card-url">${esc(safeUrl(item.url))}</div>` : ''}
          ${errors.length ? `<ul class="error-list">${errors.slice(-10).map(error => `<li>${esc(typeof error === 'string' ? error : JSON.stringify(error))}</li>`).join('')}</ul>` : ''}
        </div>`;
    }).join('');
  }

  renderSubagentsInspector() {
    if (!store.subagents.length) return '<div class="inspector-empty">派发 Codex 或 StepCode 子智能体后，可在这里查看实时输出。</div>';
    const labels = { running: '运行中', completed: '已完成', failed: '失败', cancelled: '已终止', stopping: '终止中' };
    const colors = { running: 'running', completed: 'done', failed: 'error', cancelled: '', stopping: 'running' };
    return store.subagents.map(item => {
      const output = [item.stdout_tail && `stdout\n${item.stdout_tail}`, item.stderr_tail && `stderr\n${item.stderr_tail}`].filter(Boolean).join('\n\n') || '暂无输出';
      return `
        <div class="subagent-card">
          <div class="card-head">
            <span class="card-title">${esc(item.agent || 'subagent')} · ${esc(item.mode || 'ask')}</span>
            <span class="badge ${colors[item.status] || ''}">${esc(labels[item.status] || item.status || 'unknown')}</span>
            <span class="job-time">${fmtMs(Number(item.elapsed_seconds || 0) * 1000)}</span>
            ${item.status === 'running' ? `<button class="ghost danger" data-act="cancel-subagent" data-agent="${esc(item.subagent_id)}">⏹ 终止</button>` : ''}
          </div>
          <div class="card-meta"><span>${esc(item.subagent_id || '')}</span>${item.exit_code != null ? `<span>exit ${esc(item.exit_code)}</span>` : ''}${item.error ? `<span style="color:var(--err)">${esc(item.error)}</span>` : ''}</div>
          <pre class="subagent-output">${esc(output)}</pre>
        </div>`;
    }).join('');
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
        const checkpoint = checkpointForStep(s);
        const artifact = artifactForStep(s);
        const checkpointId = s.checkpoint_id || checkpoint?.checkpoint_id || '';
        const artifactId = s.artifact_id || artifact?.artifact_id || '';
        const reviewActions = [
          checkpointId ? `<button class="ghost" data-act="step-diff" data-cid="${esc(checkpointId)}">🔀 查看 Diff</button>
            <button class="ghost danger" data-act="step-revert" data-cid="${esc(checkpointId)}">↩️ 撤回</button>` : '',
          artifactId ? `<button class="ghost" data-act="step-preview" data-artifact="${esc(artifactId)}">✨ 预览</button>` : '',
        ].join('');
        const pathActions = s.target_path ? `
          <button class="ghost" data-act="path-action" data-action="reveal">📂 定位</button>
          <button class="ghost" data-act="path-action" data-action="open">📄 打开</button>
          <button class="ghost" data-act="path-action" data-action="copy">📋 复制路径</button>
          <button class="ghost" data-act="clip-path" data-path="${esc(s.target_path)}" title="引用路径与执行预览">📎 引用</button>` : '';
        const actionBar = reviewActions || pathActions ? `<div class="path-actions">${reviewActions}${pathActions}</div>` : '';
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
              ${actionBar}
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
  store.settings = state.settings || store.settings;
  if (state.dock) store.dock = state.dock;
  store.progress = state.progress || { focus: '', steps: [], conv_id: null, updated_at: null };
  store.checkpoints = state.checkpoints || [];
  store.artifacts = state.artifacts || [];
  store.plans = state.plans || [];
  store.browser = state.browser || [];
  store.subagents = state.subagents || [];
  if (!store.artifacts.some(item => item.artifact_id === store.selectedArtifactId)) {
    store.selectedArtifactId = store.artifacts[0]?.artifact_id || null;
  }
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
      } else {
        applyRuntimeEvent(msg);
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


def _ide_directory(files: ScopedFiles, path: str) -> Path:
    directory = files.resolve(path, allow_root=True)
    files.checked_directory(directory)
    return directory


def _ide_roots(files: ScopedFiles) -> tuple[list[str], str]:
    roots = ([entry["name"] for entry in files.list_directory("")["entries"]]
             if files.all_drives else [str(root) for root in files.roots])
    for path in dict.fromkeys([str(files.root), *roots]):
        with suppress(ToolError, OSError):
            return roots, str(_ide_directory(files, path))
    return roots, ""


def _ide_listing(files: ScopedFiles, path: str, offset: int) -> dict[str, Any]:
    listing = files.list_directory(path, offset=offset)
    directory = None if not path and files.multi_root else _ide_directory(files, path)
    parent = None
    if directory is not None:
        if directory == directory.parent and files.all_drives:
            parent = ""
        elif directory != directory.parent:
            with suppress(ToolError, OSError):
                parent = str(_ide_directory(files, str(directory.parent)))
    entries = sorted(listing["entries"], key=lambda entry: (entry["kind"] not in ("directory", "drive"), entry["name"].casefold()))
    for entry in entries:
        if entry["kind"] in ("directory", "drive", "file"):
            entry["path"] = str(directory / entry["name"]) if directory is not None else entry["name"]
    return {**listing, "entries": entries, "absolute_path": str(directory) if directory is not None else "", "parent": parent}


def _ide_read(files: ScopedFiles, target: str) -> dict[str, Any]:
    info = files.file_info(target)
    if info["kind"] != "file":
        raise ToolError("请选择一个普通文本文件。")
    if info["size"] > IDE_TEXT_LIMIT:
        raise ToolError("文件超过 512 KB，请让 Gemini 分段读取或用外部编辑器打开。")
    # Read the complete UTF-8 text first to preserve line endings and trailing newlines.
    with scoped_text_limit(IDE_TEXT_LIMIT):
        data = files.read_text(target)
    if data["total_lines"] > IDE_LINE_LIMIT:
        data["text"] = "".join(data["text"].splitlines(keepends=True)[:IDE_LINE_LIMIT])
        data["end_line"] = min(data["end_line"], IDE_LINE_LIMIT)
        data["truncated"] = True
    return {**data, "path": str(files.file_path(target)), "size_bytes": info["size"]}


async def _ide_action(hub: ActivityHub, action: str, body: dict[str, Any]) -> dict[str, Any] | None:
    files = hub.files
    if files is None:
        raise ToolError("本地文件作用域未挂载。")
    target = str(body.get("path") or "").strip()
    conv_id = str(body.get("conv_id") or hub._routing.get("target_conv_id") or "")
    conv = hub._conversations.get(conv_id, {})
    if action == "roots":
        roots, default = await asyncio.to_thread(_ide_roots, files)
        hint = conv.get("workspace_hint") or default
        if hint and hint != default:
            try:
                hint = str(await asyncio.to_thread(_ide_directory, files, hint))
            except (ToolError, OSError):
                hint = default
        return {"ok": True, "roots": roots, "default_path": default, "workspace_hint": hint}
    if action == "list":
        return {"ok": True, **await asyncio.to_thread(_ide_listing, files, target, int(body.get("offset", 0)))}
    if action == "read":
        return {"ok": True, **await asyncio.to_thread(_ide_read, files, target)}
    if action == "write":
        content = body.get("text")
        if not isinstance(content, str) or len(content.encode("utf-8")) > IDE_TEXT_LIMIT:
            raise ToolError("请输入 UTF-8 文本，文件大小上限为 512 KB。")
        expected = body.get("expected_sha256")
        if expected is not None and (not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected)):
            raise ToolError("文件版本无效，请重新打开文件。")
        with bind_call_context(None, conv_id=conv.get("id"), tool_name="write_text"), scoped_text_limit(IDE_TEXT_LIMIT):
            saved = await asyncio.to_thread(files.write_text, target, content, expected_sha256=expected)
        # The scoped write hook records the checkpoint and refreshes and emits supported previews.
        return {"ok": True, **saved}
    if action == "terminal":
        if hub.jobs is None:
            raise ToolError("本地终端尚未就绪。")
        command = str(body.get("command") or "").strip()
        if not command:
            raise ToolError("请输入要执行的命令。")
        raw_cwd = str(body.get("cwd") or "").strip()
        if not raw_cwd:
            _, raw_cwd = await asyncio.to_thread(_ide_roots, files)
            if not raw_cwd:
                raise ToolError("没有可用的本地工作目录。")
        cwd = await asyncio.to_thread(_ide_directory, files, raw_cwd)
        job = await asyncio.to_thread(hub.jobs.start, command, cwd, "powershell")
        return {"ok": True, "job": job, "cwd": str(cwd)}
    return None


async def _monitor_action(hub: ActivityHub, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
    if path == "/api/dock":
        follow = body.get("magnetic_follow")
        companion = body.get("auto_companion")
        state = await asyncio.to_thread(
            hub.dock.act, str(body.get("action") or "snap"), preset=body.get("preset"),
            ratio=body.get("ratio"), gemini_side=body.get("gemini_side"),
            magnetic_follow=follow if isinstance(follow, bool) else None,
            auto_companion=companion if isinstance(companion, bool) else None,
            auto_launch=bool(body.get("auto_launch", True)), resnap=bool(body.get("resnap", True)),
        )
        return {"ok": True, "dock": state}
    if path.startswith("/api/ide/"):
        try:
            return await _ide_action(hub, path.removeprefix("/api/ide/"), body)
        except OSError as exc:
            raise ToolError(f"本地工作台操作失败。{exc.strerror or exc}") from None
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
    if path == "/api/settings":
        if hub.runtime is None:
            raise ToolError("运行时尚未就绪。")
        updated = await asyncio.to_thread(hub.runtime.apply_settings, body)
        hub._on_runtime_event("settings", {"settings": updated})
        return {"ok": True, "settings": updated}
    if path == "/api/checkpoints/show":
        if hub.runtime is None:
            raise ToolError("运行时尚未就绪。")
        detail = await asyncio.to_thread(
            hub.runtime.checkpoints.inspect, "show", str(body.get("checkpoint_id", "")), body.get("path"),
        )
        return {"ok": True, **detail}
    if path == "/api/checkpoints/revert":
        if hub.runtime is None:
            raise ToolError("运行时尚未就绪。")
        paths = body.get("paths") if isinstance(body.get("paths"), list) else None
        result = await asyncio.to_thread(
            hub.runtime.checkpoints.revert, str(body.get("checkpoint_id", "")), paths,
            bool(body.get("dry_run", False)), bool(body.get("force", False)),
        )
        return {"ok": True, **result}
    if path == "/api/artifacts/preview":
        if hub.runtime is None:
            raise ToolError("运行时尚未就绪。")
        artifact = await asyncio.to_thread(
            hub.runtime.artifacts.inspect, "preview", body.get("path"), body.get("artifact_id"), str(body.get("title") or ""),
        )
        return {"ok": True, "artifact": artifact}
    if path == "/api/subagents/cancel":
        if hub.runtime is None:
            raise ToolError("运行时尚未就绪。")
        subagent = await asyncio.to_thread(hub.runtime.subagents.cancel, str(body.get("subagent_id", "")))
        return {"ok": True, "subagent": subagent}
    if path == "/api/browser/close":
        if hub.runtime is None:
            raise ToolError("运行时尚未就绪。")
        result = await asyncio.to_thread(hub.runtime.browser.act, "close", str(body.get("session_id") or "default"))
        hub._on_runtime_event("browser_closed", result)
        return {"ok": True, **result}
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
            parsed_url = urllib.parse.urlsplit(raw_target)
            path = parsed_url.path
            query = urllib.parse.parse_qs(parsed_url.query)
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
                # JSON may expand a single UTF-8 control byte into a six-byte escape.
                max_body = 6 * IDE_TEXT_LIMIT + 65536 if path == "/api/ide/write" else 65536
                if not 0 < size <= max_body or "content-length" in duplicates or "transfer-encoding" in headers:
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
        elif method == "GET" and (artifact_match := re.fullmatch(r"/artifact/([A-Za-z0-9_-]{8,64})/raw", path)):
            if hub.runtime is None:
                _json_response(writer, {"ok": False, "error": "交付物预览不可用。"}, "404 Not Found")
            else:
                cap = (query.get("cap") or [""])[0]
                try:
                    data, mime, extra_headers = await asyncio.to_thread(
                        hub.runtime.artifacts.resolve_raw_preview, artifact_match.group(1), cap,
                    )
                except ToolError:
                    _json_response(writer, {"ok": False, "error": "交付物预览令牌无效或已过期。"}, "403 Forbidden")
                else:
                    header_lines = [
                        "HTTP/1.1 200 OK", f"Content-Type: {mime}", "Cache-Control: no-store",
                        "Connection: close", "Referrer-Policy: no-referrer",
                    ]
                    for name, value in extra_headers.items():
                        if name.casefold() in {"content-length", "connection", "x-frame-options"}:
                            continue
                        header_lines.append(f"{name}: {value}")
                    header_lines.append(f"Content-Length: {len(data)}")
                    writer.write("\r\n".join(header_lines).encode("latin-1") + b"\r\n\r\n" + data)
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
    hub.bind_loop(asyncio.get_running_loop())
    hub.dock.set_monitor_port(port)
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
    if port == 0:
        hub.dock.set_monitor_port(server.sockets[0].getsockname()[1])
    try:
        if hub.storage_path is not None:
            hub.dock.enable_companion_monitor(True)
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
            hub.dock.close()
            await hub.flush_pending()
