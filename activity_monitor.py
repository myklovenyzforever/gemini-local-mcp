import asyncio
import codecs
import copy
import hashlib
import hmac
import html
import io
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
from power_checkpoints import bind_call_context, validate_revert_options
from power_jobs import BackgroundJobManager
from power_plans import TaskProgressStore


MONITOR_HOST = "127.0.0.1"
MONITOR_PORT = 17662
IDE_TEXT_LIMIT = 512 * 1024
IDE_LINE_LIMIT = 4000
IDE_PAGE_LINES = 400
HISTORY_RETENTION_DAYS = (0, 1, 7, 30, 90)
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

# The server and the offline client use the same patterns for history and exports.
# Group one retains the field name or header. Values never enter the replacement.
_PRIVATE_FIELD = (
    r"(?:[\w-]*(?:api[_-]?key|access[_-]?key|token|secret|password|passwd|private[_-]?key)"
    r"|pwd|cap|session(?:id|[_-]id)?|authorization|(?:set-)?cookie)"
)
_REDACTION_PATTERNS = (
    r"((?:^|[\s'{\x22,])(?:set-cookie|cookie)\s*:\s*)[^\r\n]*",
    r"((?:^|[\s'{\x22,])(?:proxy-)?authorization\s*:\s*)[^\r\n]*",
    r"(\b(?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]+",
    r"""(\b""" + _PRIVATE_FIELD + r"""['"]?\s*[:=]\s*|--?""" + _PRIVATE_FIELD + r"""\s+)(?:"(?:\\.|[^"\\\r\n])*"?|'(?:\\.|[^'\\\r\n])*'?|[^\s&,;\x22'<>}]+)""",
    r"()(?:\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[\w]+|"
    r"AIza[\w-]{20,}|AKIA[A-Z0-9]{16}|xox[baprs]-[\w-]{10,}|eyJ[\w-]+\.eyJ[\w-]+\.[\w-]+))",
    r"()(?:-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$))",
)
_REDACTION_RULES = [re.compile(pattern, re.I | re.M) for pattern in _REDACTION_PATTERNS]


def redact_text(value: str) -> str:
    for pattern in _REDACTION_RULES:
        value = pattern.sub(r"\g<1>[已隐藏]", value)
    return value


def _clipboard_summary(data: Any) -> str:
    if not isinstance(data, dict):
        return f"剪贴板 · 文本 · {len(data)} 字符" if isinstance(data, str) else "剪贴板 · 未知类型"
    kind = data.get("kind")
    if kind == "text":
        return f"剪贴板 · 文本 · {len(data.get('text') or '')} 字符"
    if kind == "files":
        return f"剪贴板 · 文件列表 · {sum(len(str(path)) for path in data.get('files') or [])} 字符"
    if kind == "image":
        size = data.get("bytes")
        return f"剪贴板 · 图像 · {size if isinstance(size, int) else 0} 字节"
    return "剪贴板 · 空" if kind == "empty" else "剪贴板 · 未知类型"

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
    text = redact_text(str(val or "")).strip().replace("\r", " ").replace("\n", " ")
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
    if name in ("view_image", "capture_screen"):
        if "width" in data and "height" in data:
            source = data.get("archive_member") or data.get("path") or data.get("source") or "剪贴板"
            prefix = "裁剪图像" if data.get("crop_box") else "图像"
            return f"{prefix} {data['width']} × {data['height']} · {data.get('bytes', 0)} 字节", str(source)
        return "已返回图像", ""
    if name == "read_clipboard":
        return _clipboard_summary(data), ""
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
    if name == "read_clipboard":
        return _clipboard_summary(data), ""
    summary, preview = _result_preview(name, data)
    return redact_text(summary), redact_text(preview)


def _result_preview(name: str, data: Any) -> tuple[str, str]:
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
        self.instance_id = uuid.uuid4().hex
        self.jobs: BackgroundJobManager | None = None
        self.files: ScopedFiles | None = None
        self.runtime: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.dock = power_dock.WindowDockManager(
            storage_dir=storage_path.parent if storage_path is not None else None, monitor_port=MONITOR_PORT,
        )
        self.dock.set_on_change(self._on_dock_change)
        self._recent_plans: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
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
        self.state_rev = 0
        self.history_retention_days = 0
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
        settings = self.runtime.get_settings() if self.runtime is not None else {
            "tool_profile": "all", "desktop_enabled": False, "active_workspace": None, "science_available": False,
        }
        return {**settings, "history_retention_days": self.history_retention_days}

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
        if self._loop is not None:
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._apply_runtime_event, kind, copy.deepcopy(payload))
            return
        self._apply_runtime_event(kind, payload)

    def _apply_runtime_event(self, kind: str, payload: Any) -> None:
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
            plan_id = (payload.get("conv_id"), str(payload["plan_id"]))
            self._recent_plans[plan_id] = payload
            self._recent_plans.move_to_end(plan_id)
            while len(self._recent_plans) > 20:
                self._recent_plans.popitem(last=False)

        self._broadcast_runtime_event(kind, payload)

    def _broadcast_runtime_event(self, kind: str, payload: Any) -> None:
        if kind == "settings" or (kind == "desktop" and isinstance(payload, dict) and "enabled" in payload):
            settings = self._current_settings()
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
            self._broadcast({"type": "progress", **self._progress_state()})
        elif kind in ("artifact", "artifact_focus", "artifact_ready"):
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
            days = raw.get("history_retention_days", 0)
            if type(days) is int and days in HISTORY_RETENTION_DAYS:
                self.history_retention_days = days
            sanitized = False
            saved_routing = raw.get("routing")
            if isinstance(saved_routing, dict):
                self._routing["mode"] = saved_routing.get("mode", "auto") if saved_routing.get("mode") in ("auto", "locked") else "auto"
                self._routing["target_conv_id"] = saved_routing.get("target_conv_id")
                self._routing["hide_verify"] = bool(saved_routing.get("hide_verify", True))
            for conv in raw.get("conversations") or []:
                if isinstance(conv, dict) and conv.get("id"):
                    for key in ("title", "workspace_hint"):
                        if isinstance(conv.get(key), str):
                            clean = redact_text(conv[key])
                            sanitized |= clean != conv[key]
                            conv[key] = clean
                    self._conversations[conv["id"]] = conv
            for item in raw.get("items") or []:
                if isinstance(item, dict) and isinstance(item.get("id"), int):
                    if item.get("tool") == "read_clipboard" and item.get("preview"):
                        item["result_summary"] = "剪贴板 · 旧记录"
                        item["preview"] = ""
                        item.pop("target_path", None)
                        sanitized = True
                    for key in ("title", "subtitle", "result_summary", "preview", "target_path"):
                        if isinstance(item.get(key), str):
                            clean = redact_text(item[key])
                            sanitized |= clean != item[key]
                            item[key] = clean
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
            removed_items, removed_convs = self._prune_if_needed()
            if migrate_history or sanitized or removed_items or removed_convs:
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
            "history_retention_days": self.history_retention_days,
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
        self.state_rev += 1
        payload["state_rev"] = self.state_rev
        if payload.get("type") == "state":
            payload["state"]["state_rev"] = self.state_rev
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
            "title": redact_text(title.strip()) if (title and title.strip()) else f"Gemini 对话 #{self._conv_seq}",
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
        cutoff = time.time() - self.history_retention_days * 86400 if self.history_retention_days else 0
        if cutoff:
            active = {it["conv_id"] for it in self._items if it.get("status") == "running"}
            removed_convs = [c["id"] for c in self._conversations.values()
                             if not c.get("pinned") and c["id"] not in active and c.get("updated_at", 0) < cutoff]
            eligible = [c for c in eligible if c["id"] not in removed_convs]
        if len(eligible) > MAX_CONVERSATIONS:
            active = {it["conv_id"] for it in self._items if it.get("status") == "running"}
            active.add(self._routing.get("target_conv_id"))
            eligible.sort(key=lambda c: c.get("updated_at", 0))
            excess = len(eligible) - MAX_CONVERSATIONS
            candidates = [c["id"] for c in eligible if c["id"] not in active]
            removed_convs.extend(candidates[:excess])
        if removed_convs:
            for cid in removed_convs:
                del self._conversations[cid]
                self._discard_progress(cid)
            if self._routing.get("target_conv_id") in removed_convs:
                self._routing.update(target_conv_id=None, mode="auto")
            self._prune_session_headers()

        removed_items = []
        if cutoff or removed_convs or len(self._items) > MAX_ITEMS:
            dropped_convs = set(removed_convs)
            dropped_count = sum(item["conv_id"] in dropped_convs for item in self._items) if dropped_convs else 0
            excess = max(0, len(self._items) - dropped_count - MAX_ITEMS)
            kept = []
            for item in self._items:
                expired = cutoff and item["started_at"] < cutoff and not self._conversations.get(item["conv_id"], {}).get("pinned")
                if item.get("status") != "running" and (expired or excess > 0 or item["conv_id"] in dropped_convs):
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

        ws_hint = redact_text(extract_workspace_hint(tool_name, args))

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
            "title": redact_text(title),
            "subtitle": redact_text(subtitle),
            "status": "running",
            "started_at": now,
            "time_str": datetime.fromtimestamp(now).strftime("%H:%M:%S"),
            "duration_ms": None,
            "result_summary": "正在执行…",
            "preview": "",
        }
        if target_path := _primary_path(tool_name, args):
            entry["target_path"] = redact_text(target_path)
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
            entry["result_summary"] = "剪贴板 · 读取失败" if entry["tool"] == "read_clipboard" else f"失败：{_short(error, 80)}"
            entry["preview"] = "" if entry["tool"] == "read_clipboard" else redact_text(str(error))[:MAX_PREVIEW_CHARS]
        else:
            entry["status"] = "done"
            summary, preview = summarize_result(entry["tool"], data)
            entry["result_summary"] = summary
            entry["preview"] = preview
            if entry["tool"] != "read_clipboard" and isinstance(data, dict) and (target_path := _primary_path(entry["tool"], data)):
                entry["target_path"] = redact_text(target_path)
            if entry["tool"] == "run_checks" and isinstance(data, dict):
                entry["failed_checks"] = [
                    {"name": _short(row.get("name"), 80), "exit_code": row.get("exit_code"),
                     "output": redact_text(str(row.get("stderr") or row.get("stdout") or ""))[:600]}
                    for row in (data.get("results") or [])[:8] if isinstance(row, dict) and not row.get("passed")
                ]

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
            "state_rev": self.state_rev,
            "instance_id": self.instance_id,
            "conversations": convs,
            "items": self._items,
            "routing": dict(self._routing),
            "jobs": self.jobs.snapshot() if self.jobs is not None else [],
            "settings": self._current_settings(),
            "dock": self.dock.snapshot(),
            **self._progress_state(),
            "checkpoints": self._safe_checkpoints(),
            "artifacts": self.runtime.artifacts.snapshot() if self.runtime is not None else [],
            "plans": list(reversed(list(self._recent_plans.values()))),
            "browser": self.runtime.browser.snapshot_state() if self.runtime is not None else [],
            "subagents": self.runtime.subagents.snapshot_state() if self.runtime is not None else [],
        }

    def _progress_state(self) -> dict:
        active = self._routing.get("target_conv_id")
        progress = getattr(self.runtime, "progress", None)
        by_conv = progress.snapshot_by_conv() if progress is not None else {}
        current = (by_conv.get(active, TaskProgressStore.empty(active)) if active else
                   progress.snapshot() if progress is not None else TaskProgressStore.empty())
        return {"progress_by_conv": by_conv, "progress": current}

    def _discard_progress(self, conv_id: str) -> None:
        if self.runtime is not None:
            self.runtime.progress.discard(conv_id)
        for key in [key for key in self._recent_plans if key[0] == conv_id]:
            del self._recent_plans[key]

    def health(self) -> dict:
        settings = self._current_settings()
        dock = self.dock.snapshot()
        return {
            "ok": True, "online": True,
            "active_calls": sum(it["status"] == "running" for it in self._items),
            "active_jobs": sum(job["status"] in ("running", "stopping") for job in self.jobs.status()["jobs"]) if self.jobs else 0,
            "tool_profile": settings["tool_profile"], "desktop_enabled": settings["desktop_enabled"],
            "dock": {key: dock[key] for key in ("docked", "magnetic_follow", "auto_companion", "follow_paused")},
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
        self._discard_progress(conv_id)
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
        if self.runtime is not None:
            self.runtime.progress.merge(source_conv_id, target_conv_id)
        for key, plan in list(self._recent_plans.items()):
            if key[0] == source_conv_id:
                del self._recent_plans[key]
                self._recent_plans[target_conv_id, key[1]] = {**plan, "conv_id": target_conv_id}
        for key, conv_id in self._session_header_map.items():
            if conv_id == source_conv_id:
                self._session_header_map[key] = target_conv_id
        if self._routing.get("target_conv_id") == source_conv_id:
            self._routing["target_conv_id"] = target_conv_id
        self._broadcast_state()
        return True

    def action_move_turn(self, conv_id: str, turn_index: int, target_conv_id: str) -> bool:
        if not any(it["conv_id"] == conv_id and it.get("turn_index", 1) == turn_index for it in self._items):
            return False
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
        if scope in ("all", "history"):
            pinned_ids = {cid for cid, c in self._conversations.items() if c.get("pinned") and scope == "all"}
            for cid in self._conversations.keys() - pinned_ids:
                self._discard_progress(cid)
            self._conversations = {cid: c for cid, c in self._conversations.items() if cid in pinned_ids}
            self._prune_session_headers()
            self._items = [it for it in self._items if it.get("conv_id") in pinned_ids]
            self._by_id = {it["id"]: it for it in self._items}
            if self._routing.get("target_conv_id") not in self._conversations:
                self._routing["target_conv_id"] = None
                self._routing["mode"] = "auto"
        elif scope in self._conversations:
            self._discard_progress(scope)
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


def build_monitor_html() -> str:
    assets = Path(__file__).with_name("hud_assets")
    template = (assets / "index.html").read_text(encoding="utf-8")
    return (template.replace("__HUD_REDACTION__", html.escape(json.dumps(_REDACTION_PATTERNS), quote=True))
            .replace("__HUD_CSS__", (assets / "theme.css").read_text(encoding="utf-8"))
            .replace("__HUD_JS__", (assets / "app.js").read_text(encoding="utf-8")))


MONITOR_HTML = build_monitor_html()


def _json_response(
    writer: asyncio.StreamWriter, data: dict[str, Any], status: str = "200 OK",
    extra_headers: dict[str, str] | None = None,
) -> None:
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    headers = [
        f"HTTP/1.1 {status}",
        "Content-Type: application/json; charset=utf-8",
        "Cache-Control: no-store",
        "Connection: close",
    ]
    if extra_headers:
        headers.extend(f"{name}: {value}" for name, value in extra_headers.items())
    headers.append(f"Content-Length: {len(body)}")
    writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + body)


def _loopback_host(authority: str, port: int = MONITOR_PORT) -> bool:
    match = re.fullmatch(r"(127\.0\.0\.1|localhost)(?::([0-9]{1,5}))?", authority, re.IGNORECASE | re.ASCII)
    return bool(match and int(match[2] or 80) == port)


def _loopback_origin(origin: str, port: int = MONITOR_PORT) -> bool:
    try:
        parsed = urllib.parse.urlsplit(origin)
        return (
            parsed.scheme == "http" and _loopback_host(parsed.netloc, port)
            and not any((parsed.path, parsed.query, parsed.fragment))
            and not any(ord(char) <= 32 for char in origin)
        )
    except ValueError:
        return False


def _session_cookie(hub: ActivityHub, port: int) -> tuple[str, str]:
    value = hmac.new(hub.hud_token.encode(), f"{hub.instance_id}/{port}".encode(), "sha256").hexdigest()
    return f"hud_session_{port}", value


def _read_authorized(hub: ActivityHub, port: int, headers: dict, duplicates: set) -> bool:
    if duplicates & {"x-hud-token", "cookie"}:
        return False
    token = headers.get("x-hud-token", "")
    if token and secrets.compare_digest(token.encode(), hub.hud_token.encode()):
        return True
    if headers.get("sec-fetch-site") in ("cross-site", "same-site"):
        return False
    name, expected = _session_cookie(hub, port)
    values = [part.strip().partition("=")[2] for part in headers.get("cookie", "").split(";")
              if part.strip().partition("=")[0] == name]
    return len(values) == 1 and secrets.compare_digest(values[0].encode(), expected.encode())


def _ide_directory(files: ScopedFiles, path: str) -> Path:
    directory = files.resolve(path, allow_root=True)
    files.checked_directory(directory)
    return directory


def _ide_roots(files: ScopedFiles) -> tuple[list[str], str]:
    active = files.get_active_workspace()
    roots = ([active] if active else [entry["name"] for entry in files.list_directory("")["entries"]]
             if files.all_drives else [str(root) for root in files.roots])
    for path in dict.fromkeys([active or str(files.root), *roots]):
        with suppress(ToolError, OSError):
            return roots, str(_ide_directory(files, path))
    return roots, ""


def _ide_listing(files: ScopedFiles, path: str, offset: int) -> dict[str, Any]:
    listing = files.list_directory(path, offset=offset)
    directory = None if not path and files.multi_root and files.get_active_workspace() is None else _ide_directory(files, path)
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


def _ide_page(stream, first: int, last: int, column: int) -> dict:
    # Chunked decoding bounds memory even for a multi-megabyte, single-line file.
    decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")(), translate=False)
    digest = hashlib.sha256()
    parts = []
    line, offset, remaining, total, end = 1, 0, IDE_TEXT_LIMIT, 0, 0
    continuation = None
    while True:
        chunk = stream.read(64 * 1024)
        digest.update(chunk)
        text = decoder.decode(chunk, final=not chunk)
        if "\0" in text:
            raise ToolError("请选择 UTF-8 文本文件。")
        for piece in text.splitlines(keepends=True):
            total = line
            if first <= line <= last and remaining:
                skip = max(0, column - offset) if line == first else 0
                fragment = piece[skip:skip + remaining]
                if fragment:
                    parts.append(fragment)
                    remaining -= len(fragment)
                    end = line
                if skip + len(fragment) < len(piece):
                    continuation = (line, offset + skip + len(fragment))
            elif line >= first and continuation is None:
                continuation = (line, offset)
            offset += len(piece)
            if piece.endswith(("\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")):
                line, offset = line + 1, 0
        if not chunk:
            break
    if first > max(total, 1) or (column and not parts):
        raise ToolError("行号或片段起点超出文件范围。")
    return {"text": "".join(parts), "total_lines": total, "sha256": digest.hexdigest(),
            "start_line": first if total else 0, "end_line": end, "start_column": column,
            "next_start_line": continuation[0] if continuation else None,
            "next_start_column": continuation[1] if continuation else 0, "read_only": True, "truncated": True}


def _ide_read(files: ScopedFiles, target: str, start_line: int | None = None,
              end_line: int | None = None, start_column: int = 0) -> dict[str, Any]:
    first = 1 if start_line is None else start_line
    if type(first) is not int or first < 1 or type(start_column) is not int or start_column < 0:
        raise ToolError("起始行必须为正整数。")
    if end_line is not None and (type(end_line) is not int or end_line < first):
        raise ToolError("结束行不能小于起始行。")
    last = min(end_line or first + IDE_PAGE_LINES - 1, first + IDE_PAGE_LINES - 1)
    path = files.file_path(target)
    with files.open_checked(path) as stream:
        size = os.fstat(stream.fileno()).st_size
        try:
            if size <= IDE_TEXT_LIMIT and start_line is None and end_line is None and not start_column:
                raw = stream.read(IDE_TEXT_LIMIT + 1)
                if len(raw) <= IDE_TEXT_LIMIT:
                    text = raw.decode("utf-8")
                    if "\0" in text:
                        raise ToolError("请选择 UTF-8 文本文件。")
                    count = len(text.splitlines())
                    if count <= IDE_LINE_LIMIT:
                        return {"text": text, "sha256": hashlib.sha256(raw).hexdigest(), "path": str(path),
                                "size_bytes": len(raw), "total_lines": count, "start_line": int(bool(count)),
                                "end_line": count, "read_only": False, "truncated": False}
                stream.seek(0)
            return {**_ide_page(stream, first, last, start_column), "path": str(path), "size_bytes": size}
        except UnicodeDecodeError:
            raise ToolError("请选择 UTF-8 文本文件。") from None


def _ide_write(files: ScopedFiles, target: str, content: str, expected: str | None) -> dict:
    with scoped_text_limit(IDE_TEXT_LIMIT):
        path = files.resolve(target, missing_ok=True)
        existed = path.exists()
        if existed:
            raw = files.read_bounded(path, IDE_TEXT_LIMIT, "大文件仅支持只读分段浏览。")
            if len(raw.decode("utf-8").splitlines()) > IDE_LINE_LIMIT:
                raise ToolError("大文件仅支持只读分段浏览。")
            digest = hashlib.sha256(raw).hexdigest()
            if expected is not None and expected != digest:
                raise ToolError("文件版本冲突，磁盘内容已更新。请保留草稿并重新打开文件。")
            expected = digest
        return files.write_text(target, content, overwrite=existed, expected_sha256=expected)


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
        return {"ok": True, **await asyncio.to_thread(
            _ide_read, files, target, body.get("start_line"), body.get("end_line"), body.get("start_column", 0),
        )}
    if action == "write":
        content = body.get("text")
        if not isinstance(content, str) or len(content.encode("utf-8")) > IDE_TEXT_LIMIT:
            raise ToolError("请输入 UTF-8 文本，文件大小上限为 512 KB。")
        expected = body.get("expected_sha256")
        if expected is not None and (not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected)):
            raise ToolError("文件版本无效，请重新打开文件。")
        with bind_call_context(None, conv_id=conv.get("id"), tool_name="write_text"):
            saved = await asyncio.to_thread(_ide_write, files, target, content, expected)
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
            dark=body.get("dark"),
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
        days = body.get("history_retention_days", hub.history_retention_days)
        if type(days) is not int or days not in HISTORY_RETENTION_DAYS:
            raise ToolError("请选择有效的历史保留期限。")
        updates = {key: value for key, value in body.items() if key != "history_retention_days"}
        if updates:
            if hub.runtime is None:
                raise ToolError("运行时尚未就绪。")
            await asyncio.to_thread(hub.runtime.apply_settings, updates)
        if days != hub.history_retention_days:
            hub.history_retention_days = days
            hub._prune_if_needed()
            hub._broadcast_state()
        settings = hub._current_settings()
        hub._on_runtime_event("settings", {"settings": settings})
        return {"ok": True, "settings": settings}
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
        paths = body.get("paths")
        dry_run, force = body.get("dry_run", False), body.get("force", False)
        validate_revert_options(paths, dry_run, force)
        result = await asyncio.to_thread(
            hub.runtime.checkpoints.revert, str(body.get("checkpoint_id", "")), paths, dry_run, force,
        )
        return {"ok": True, **result}
    if path == "/api/artifacts/preview":
        if hub.runtime is None:
            raise ToolError("运行时尚未就绪。")
        force = body.get("force", False)
        if type(force) is not bool:
            raise ToolError("force 必须是布尔值。")
        artifact = await asyncio.to_thread(
            hub.runtime.artifacts.inspect, "preview", body.get("path"), body.get("artifact_id"), str(body.get("title") or ""),
            focus=False, force=force,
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
        initial = {"type": "state", "state_rev": hub.state_rev, "state": hub.full_state()}
        snapshot = f"data: {json.dumps(initial, ensure_ascii=False)}\n\n"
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

        port = writer.get_extra_info("sockname")[1]
        if ("host" in duplicates or not _loopback_host(headers.get("host", ""), port)
                or ("origin" in headers and ("origin" in duplicates or not _loopback_origin(headers["origin"], port)))):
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
            name, value = _session_cookie(hub, port)
            body = (MONITOR_HTML.replace("__HUD_TOKEN__", html.escape(hub.hud_token, quote=True))
                    .replace("__HUD_TITLE__", html.escape(hub.dock.hud_title)).encode("utf-8"))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                b"Cache-Control: no-store\r\nConnection: close\r\nX-Frame-Options: DENY\r\n"
                b"X-Content-Type-Options: nosniff\r\nReferrer-Policy: no-referrer\r\n"
                + f"Set-Cookie: {name}={value}; HttpOnly; SameSite=Strict; Path=/\r\n".encode("ascii")
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
            )
        elif method == "GET" and path == "/api/health":
            _json_response(writer, hub.health())
        elif method == "GET" and path in ("/api/state", "/events") and not _read_authorized(hub, port, headers, duplicates):
            _json_response(writer, {"ok": False, "error": "请从本实例的工作台重新连接。"}, "403 Forbidden")
        elif method == "GET" and path == "/api/state":
            name, value = _session_cookie(hub, port)
            _json_response(
                writer, hub.full_state(),
                extra_headers={"Set-Cookie": f"{name}={value}; HttpOnly; SameSite=Strict; Path=/"},
            )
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

    server = await asyncio.start_server(accept, host=MONITOR_HOST, port=port, start_serving=False)
    bound_port = server.sockets[0].getsockname()[1]
    browser = getattr(hub.runtime, "browser", None)
    if browser is not None:
        browser.policy.runtime_ports.add(bound_port)
    if port == 0:
        hub.dock.set_monitor_port(server.sockets[0].getsockname()[1])
    try:
        await server.start_serving()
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
            if browser is not None:
                browser.policy.runtime_ports.discard(bound_port)
            hub.dock.close()
            await hub.flush_pending()
