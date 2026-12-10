import base64
import hashlib
import html
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import unquote, urlsplit

from fastmcp.exceptions import ToolError

import power_documents
from drive_files import ScopedFiles
from power_checkpoints import CURRENT_CALL_CONTEXT


from artifact_renderers import latex_html, mermaid_html


logger = logging.getLogger(__name__)

CACHE_LIMIT_BYTES = 256 * 1024 * 1024
CACHE_LIMIT_ITEMS = 80
OFFICE_TIMEOUT_SEC = 45
RAW_PREVIEW_LIMIT = 16 * 1024 * 1024
TEXT_PREVIEW_LIMIT = 1024 * 1024
HTML_INLINE_LIMIT = 2 * 1024 * 1024
HTML_INLINE_ITEM_LIMIT = 512 * 1024

_OFFICE_SUFFIXES = {".docx", ".xlsx", ".pptx"}
_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
_KIND_BY_SUFFIX = {
    ".html": "html",
    ".htm": "html",
    ".md": "markdown",
    ".mmd": "mermaid",
    ".mermaid": "mermaid",
    ".svg": "svg",
    ".tex": "latex",
    ".pdf": "pdf",
    ".docx": "office",
    ".xlsx": "office",
    ".pptx": "office",
    **{suffix: "image" for suffix in _IMAGE_MIME},
}
_KINDS = {"html", "markdown", "mermaid", "svg", "latex", "pdf", "office", "image", "text"}
_PUBLIC_FIELDS = (
    "artifact_id", "path", "abs_path", "title", "kind", "version", "sha256", "bytes",
    "updated_at", "conv_id", "turn_index", "preview_url", "render_mode",
)
_FRAME_POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
    "connect-src 'none'; form-action 'none'; frame-ancestors 'self' http://127.0.0.1:* http://localhost:*; "
    "base-uri 'none'"
)
_STATIC_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; script-src 'none'; " + _FRAME_POLICY,
}
_HTML_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox allow-scripts; script-src 'unsafe-inline'; " + _FRAME_POLICY,
}
_PDF_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "frame-ancestors 'self' http://127.0.0.1:* http://localhost:*",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_preview_bytes(path: Path) -> bytes:
    with path.open("rb") as stream:
        if os.fstat(stream.fileno()).st_size > RAW_PREVIEW_LIMIT:
            raise ToolError("The generated preview exceeds the raw preview size limit.")
        data = stream.read(RAW_PREVIEW_LIMIT + 1)
    if len(data) > RAW_PREVIEW_LIMIT:
        raise ToolError("The generated preview exceeds the raw preview size limit.")
    return data


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".artifact-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
        finally:
            with suppress(OSError):
                stream.close()
            temporary.unlink(missing_ok=True)


@contextmanager
def _workspace():
    with tempfile.TemporaryDirectory(prefix="gemini-artifact-") as raw:
        root = Path(raw)
        try:
            yield root
        finally:
            for path in root.rglob("*"):
                with suppress(OSError):
                    mode = stat.S_IREAD | stat.S_IWRITE | (stat.S_IEXEC if path.is_dir() else 0)
                    path.chmod(mode)


def _copy_readonly(source: Path, destination: Path) -> None:
    shutil.copyfile(source, destination)
    destination.chmod(stat.S_IREAD)


def _validate_timeout(value: int, *, default: int, maximum: int = 300) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ToolError(f"Timeout must be an integer between 1 and {maximum} seconds.")
    return value


_OFFICE_WORKER = r'''
import json
import pathlib
import sys

if sys.stdin.buffer.read(1) != b"1":
    sys.exit(1)

payload = json.loads(sys.argv[1])
source = str(payload["source"])
output = str(payload["output"])
suffix = payload["suffix"]
app = None
document = None
try:
    import win32com.client

    if suffix == ".docx":
        app = win32com.client.DispatchEx("Word.Application")
        app.AutomationSecurity = 3
        app.Visible = False
        app.DisplayAlerts = 0
        document = app.Documents.Open(source, ReadOnly=True, AddToRecentFiles=False)
        document.ExportAsFixedFormat(output, 17)
    elif suffix == ".xlsx":
        app = win32com.client.DispatchEx("Excel.Application")
        app.AutomationSecurity = 3
        app.Visible = False
        app.DisplayAlerts = False
        document = app.Workbooks.Open(source, ReadOnly=True, UpdateLinks=0, AddToMru=False)
        document.ExportAsFixedFormat(0, output)
    elif suffix == ".pptx":
        app = win32com.client.DispatchEx("PowerPoint.Application")
        app.DisplayAlerts = 1
        document = app.Presentations.Open(
            source, ReadOnly=True, Untitled=False, WithWindow=False,
        )
        document.SaveAs(output, 32)
    else:
        raise RuntimeError("Unsupported Office document")

    data = pathlib.Path(output).read_bytes()
    if len(data) < 5 or not data.startswith(b"%PDF-"):
        raise RuntimeError("Office did not produce a PDF")
    print(json.dumps({"ok": True, "bytes": len(data)}, separators=(",", ":")))
except Exception:
    print(json.dumps({"ok": False, "error": "office_export_failed"}, separators=(",", ":")))
    sys.exit(2)
finally:
    if document is not None:
        try:
            if suffix == ".docx":
                document.Close(0)
            elif suffix == ".xlsx":
                document.Close(SaveChanges=False)
            else:
                document.Close()
        except Exception:
            pass
    if app is not None:
        try:
            app.Quit()
        except Exception:
            pass
'''


def _run_office_worker(source: Path, output: Path, timeout_sec: int) -> None:
    process = None
    handle = None
    try:
        import win32api
        import win32con
        import win32job

        handle = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation, info)
        payload = json.dumps(
            {"source": str(source), "output": str(output), "suffix": source.suffix.casefold()},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", _OFFICE_WORKER, payload],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        )
        member = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, process.pid)
        try:
            win32job.AssignProcessToJobObject(handle, member)
        finally:
            member.Close()
        stdout, _ = process.communicate(input=b"1", timeout=timeout_sec)
        if process.returncode != 0:
            raise ToolError("Office PDF export failed or Office is unavailable.")
        lines = stdout.decode("utf-8", errors="replace").strip().splitlines()
        result = json.loads(lines[-1]) if lines else {}
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise ToolError("Office PDF export failed or Office is unavailable.")
        try:
            with output.open("rb") as stream:
                valid_pdf = stream.read(5) == b"%PDF-"
        except OSError:
            valid_pdf = False
        if not output.is_file() or output.stat().st_size < 5 or not valid_pdf:
            raise ToolError("Office PDF export did not produce a valid PDF.")
    except subprocess.TimeoutExpired:
        if handle is not None:
            with suppress(Exception):
                win32job.TerminateJobObject(handle, 1)
        elif process is not None:
            with suppress(OSError):
                process.kill()
        if process is not None:
            with suppress(Exception):
                process.communicate(timeout=5)
        raise ToolError(f"Office PDF export timed out after {timeout_sec} seconds.") from None
    except ToolError:
        raise
    except Exception:
        raise ToolError("Could not run the isolated Office PDF exporter.") from None
    finally:
        if process is not None:
            if process.poll() is None:
                with suppress(OSError):
                    process.kill()
                with suppress(Exception):
                    process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                with suppress(Exception):
                    stream.close()
        if handle is not None:
            with suppress(Exception):
                handle.Close()


def _html_document(title: str, body: str, *, notice: str = "") -> bytes:
    title_html = html.escape(title or "Artifact preview")
    notice_html = f'<div class="notice">{html.escape(notice)}</div>' if notice else ""
    document = f'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title_html}</title>
<style>
:root {{ color-scheme: light dark; --bg:#f6f7f9; --panel:#ffffff; --text:#172033; --muted:#5d687a; --line:#d9dee7; --code:#eef1f5; --accent:#2457d6; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#11151c; --panel:#181e27; --text:#e7ecf5; --muted:#a5afc0; --line:#303948; --code:#222b38; --accent:#8cabff; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text); font:16px/1.7 system-ui,-apple-system,"Segoe UI",sans-serif; }}
main {{ max-width:980px; margin:32px auto; padding:32px; background:var(--panel); border:1px solid var(--line); border-radius:16px; }}
h1 {{ margin:0 0 20px; font-size:1.7rem; line-height:1.3; overflow-wrap:anywhere; }}
h2 {{ margin-top:2rem; font-size:1.25rem; }}
p {{ margin:.85em 0; overflow-wrap:anywhere; }}
a {{ color:var(--accent); }}
pre {{ margin:16px 0; padding:16px; overflow:auto; background:var(--code); border:1px solid var(--line); border-radius:10px; white-space:pre-wrap; overflow-wrap:anywhere; }}
code {{ font-family:ui-monospace,"Cascadia Code",Consolas,monospace; font-size:.92em; }}
:not(pre)>code {{ padding:.12em .35em; background:var(--code); border-radius:5px; }}
blockquote {{ margin:16px 0; padding:.2em 1em; border-left:3px solid var(--accent); color:var(--muted); }}
table {{ width:100%; margin:16px 0; border-collapse:collapse; font-size:.92rem; }}
th,td {{ padding:8px 10px; border:1px solid var(--line); text-align:left; vertical-align:top; white-space:pre-wrap; }}
th {{ background:var(--code); }}
.notice {{ margin-bottom:20px; padding:12px 14px; border:1px solid var(--line); border-left:4px solid var(--accent); border-radius:8px; color:var(--muted); }}
.meta {{ color:var(--muted); font-size:.9rem; }}
.diagram {{ overflow-x:auto; color:var(--text); }}
.diagram svg {{ vertical-align:middle; font:14px system-ui,sans-serif; }}
.diagram rect,.diagram polygon {{ fill:var(--code); stroke:var(--accent); }}
.diagram text {{ fill:currentColor; }}
.latex-document {{ white-space:pre-line; overflow-wrap:anywhere; }}
math[display="block"] {{ margin:1em 0; overflow-x:auto; }}
details {{ margin-top:1.4em; }}
summary {{ cursor:pointer; color:var(--accent); }}
.slide {{ margin:24px 0; padding:20px; border:1px solid var(--line); border-radius:12px; }}
@media (max-width:640px) {{ main {{ margin:0; padding:20px; border:0; border-radius:0; }} }}
</style>
</head>
<body><main><h1>{title_html}</h1>{notice_html}{body}</main></body>
</html>'''
    return document.encode("utf-8")


_HTML_LINK_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_HTML_SCRIPT_RE = re.compile(
    r"<script\b([^>]*\bsrc\s*=\s*)([\"'])(.*?)\2([^>]*)>\s*</script\s*>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_IMAGE_RE = re.compile(
    r"(<img\b[^>]*\bsrc\s*=\s*)([\"'])(.*?)\2([^>]*>)",
    re.IGNORECASE | re.DOTALL,
)
_CSS_URL_RE = re.compile(r"url\(\s*([\"']?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)


def _inject_html_preview_notice(document: str, warnings: list[str]) -> str:
    if not warnings:
        return document
    items = "".join(f"<li>{html.escape(item)}</li>" for item in warnings)
    notice = (
        '<div class="agy-preview-notice" role="note" style="margin:16px;padding:12px 14px;'
        'border:1px solid #cbd5e1;border-left:3px solid #2563eb;border-radius:8px;'
        'background:#f8fafc;color:#334155;font:13px/1.6 system-ui,sans-serif">'
        '<strong>预览资源提示</strong><div>部分资源未内联，严格 CSP 已阻止外链或越界访问。</div>'
        f'<ul style="margin:8px 0 0;padding-left:20px">{items}</ul></div>'
    )
    if re.search(r"<body\b[^>]*>", document, re.IGNORECASE):
        return re.sub(r"<body\b[^>]*>", lambda match: match.group(0) + notice, document, count=1, flags=re.IGNORECASE)
    if re.search(r"</head\s*>", document, re.IGNORECASE):
        return re.sub(r"</head\s*>", lambda match: notice + match.group(0), document, count=1, flags=re.IGNORECASE)
    return notice + document


def _inline_html_assets(files: ScopedFiles, source: Path, data: bytes) -> bytes:
    text = data.decode("utf-8-sig", errors="replace")
    remaining = HTML_INLINE_LIMIT
    warnings: list[str] = []
    warned: set[tuple[str, str]] = set()
    changed = False

    def warn(reference: str, reason: str) -> None:
        key = (reference, reason)
        if key not in warned:
            warned.add(key)
            warnings.append(f"{reference}：{reason}")

    def read_asset(reference: str, suffixes: set[str]) -> tuple[bytes | None, str | None, str | None]:
        nonlocal remaining
        raw = html.unescape(reference.strip())
        if not raw or raw.startswith(("#", "data:", "blob:")):
            return None, None, None
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return None, None, "网址格式无效"
        if parsed.scheme or parsed.netloc:
            return None, None, "外部资源已被严格 CSP 阻止"
        name = unquote(parsed.path)
        if not name or name in {".", ".."} or name.startswith(("/", "\\")) or "/" in name or "\\" in name:
            return None, None, "仅允许同目录相对资源，已阻止绝对路径或越界访问"
        suffix = Path(name).suffix.casefold()
        if suffix not in suffixes:
            return None, None, None
        if remaining <= 0:
            return None, None, "内联资源总大小已达上限"
        try:
            asset = files.read_bounded(
                source.parent / name, min(HTML_INLINE_ITEM_LIMIT, remaining),
                "HTML 内联资源缺失、不可读或超过大小上限。",
            )
        except ToolError:
            return None, None, "资源缺失、不可读或超过大小上限"
        remaining -= len(asset)
        return asset, _IMAGE_MIME.get(suffix), None

    def inline_css(css: str) -> str:
        nonlocal changed

        def replace_url(match: re.Match) -> str:
            nonlocal changed
            reference = match.group(2)
            asset, mime, reason = read_asset(reference, set(_IMAGE_MIME))
            if reason:
                warn(reference, reason)
            if asset is None or mime is None:
                return match.group(0)
            changed = True
            encoded = base64.b64encode(asset).decode("ascii")
            return f'url("data:{mime};base64,{encoded}")'

        return _CSS_URL_RE.sub(replace_url, css)

    def replace_link(match: re.Match) -> str:
        nonlocal changed
        tag = match.group(0)
        if not re.search(r"\brel\s*=\s*[\"'][^\"']*stylesheet", tag, re.IGNORECASE):
            return tag
        href = re.search(r"\bhref\s*=\s*([\"'])(.*?)\1", tag, re.IGNORECASE | re.DOTALL)
        if not href:
            return tag
        reference = href.group(2)
        asset, _, reason = read_asset(reference, {".css"})
        if reason:
            warn(reference, reason)
        if asset is None:
            return tag
        css = inline_css(asset.decode("utf-8-sig", errors="replace"))
        css = re.sub(r"</style", lambda _: r"<\/style", css, flags=re.IGNORECASE)
        changed = True
        return f'<style data-inline-source="{html.escape(reference, quote=True)}">{css}</style>'

    def replace_script(match: re.Match) -> str:
        nonlocal changed
        reference = match.group(3)
        asset, _, reason = read_asset(reference, {".js"})
        if reason:
            warn(reference, reason)
        if asset is None:
            return match.group(0)
        script = asset.decode("utf-8-sig", errors="replace")
        script = re.sub(r"</script", lambda _: r"<\/script", script, flags=re.IGNORECASE)
        attrs = match.group(1) + match.group(4)
        script_type = re.search(r"\btype\s*=\s*([\"'])(.*?)\1", attrs, re.IGNORECASE | re.DOTALL)
        type_attr = f' type="{html.escape(script_type.group(2), quote=True)}"' if script_type else ""
        changed = True
        return f"<script{type_attr}>{script}</script>"

    def replace_image(match: re.Match) -> str:
        nonlocal changed
        reference = match.group(3)
        asset, mime, reason = read_asset(reference, set(_IMAGE_MIME))
        if reason:
            warn(reference, reason)
        if asset is None or mime is None:
            return match.group(0)
        changed = True
        encoded = base64.b64encode(asset).decode("ascii")
        return match.group(1) + match.group(2) + f"data:{mime};base64,{encoded}" + match.group(2) + match.group(4)

    text = _HTML_LINK_RE.sub(replace_link, text)
    text = _HTML_SCRIPT_RE.sub(replace_script, text)
    text = _HTML_IMAGE_RE.sub(replace_image, text)
    if warnings:
        changed = True
        text = _inject_html_preview_notice(text, warnings)
    return text.encode("utf-8") if changed else data


def _markdown_inline(value: str) -> str:
    value = html.escape(value, quote=False)
    value = re.sub(r"`([^`]+)`", r"<code>\1</code>", value)
    value = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", value)
    value = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", value)

    def link(match: re.Match) -> str:
        label, target = match.group(1), html.unescape(match.group(2))
        if not re.match(r"^(?:https?://|mailto:)", target, re.IGNORECASE):
            return label
        return f'<a href="{html.escape(target, quote=True)}" rel="noopener noreferrer">{label}</a>'

    return re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, value)


def _markdown_html(value: str) -> str:
    lines = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    output: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        fence = re.match(r"^\s*```([^`]*)$", line)
        if fence:
            index += 1
            code: list[str] = []
            while index < len(lines) and not re.match(r"^\s*```\s*$", lines[index]):
                code.append(lines[index])
                index += 1
            if index < len(lines):
                index += 1
            language = html.escape(fence.group(1).strip(), quote=True)
            class_name = f' class="language-{language}"' if language else ""
            output.append(f"<pre><code{class_name}>{html.escape(chr(10).join(code))}</code></pre>")
            continue
        heading = re.match(r"^\s*(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if heading:
            level = len(heading.group(1))
            output.append(f"<h{level}>{_markdown_inline(heading.group(2))}</h{level}>")
            index += 1
            continue
        if re.match(r"^\s*(?:---+|\*\*\*+)\s*$", line):
            output.append("<hr>")
            index += 1
            continue
        unordered = bool(re.match(r"^\s*[-*+]\s+", line))
        ordered = bool(re.match(r"^\s*\d+[.)]\s+", line))
        if unordered or ordered:
            tag = "ul" if unordered else "ol"
            pattern = r"^\s*[-*+]\s+" if unordered else r"^\s*\d+[.)]\s+"
            items: list[str] = []
            while index < len(lines) and re.match(pattern, lines[index]):
                items.append(f"<li>{_markdown_inline(re.sub(pattern, '', lines[index], count=1))}</li>")
                index += 1
            output.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue
        if re.match(r"^\s*>\s?", line):
            quote: list[str] = []
            while index < len(lines) and re.match(r"^\s*>\s?", lines[index]):
                quote.append(re.sub(r"^\s*>\s?", "", lines[index], count=1))
                index += 1
            output.append(f"<blockquote>{_markdown_inline(' '.join(quote))}</blockquote>")
            continue
        paragraph = [line.strip()]
        index += 1
        while index < len(lines) and lines[index].strip():
            candidate = lines[index]
            if re.match(r"^\s*(?:```|#{1,6}\s|[-*+]\s|\d+[.)]\s|>\s?)", candidate):
                break
            paragraph.append(candidate.strip())
            index += 1
        output.append(f"<p>{_markdown_inline(' '.join(paragraph))}</p>")
    return "\n".join(output)


def _wrapped_text_preview(title: str, kind: str, data: bytes) -> bytes:
    text = data.decode("utf-8-sig", errors="replace")
    if kind == "markdown":
        body = _markdown_html(text)
    elif kind in ("mermaid", "latex"):
        rendered = mermaid_html(text) if kind == "mermaid" else latex_html(text)
        body = (rendered or '<p class="notice">此图的语法暂无静态视图，可展开源码。</p>')
        body += f'<details><summary>查看源码</summary><pre>{html.escape(text)}</pre></details>'
    else:
        body = f'<pre>{html.escape(text)}</pre>'
    return _html_document(title, body)


def _fallback_table(rows: list[list]) -> str:
    if not rows:
        return '<p class="meta">No tabular data.</p>'
    head = "".join(f"<th>{html.escape(str(value if value is not None else ''))}</th>" for value in rows[0])
    body = "".join(
        "<tr>" + "".join(f"<td>{html.escape(str(value if value is not None else ''))}</td>" for value in row) + "</tr>"
        for row in rows[1:]
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _office_fallback_html(source: Path, title: str) -> bytes:
    suffix = source.suffix.casefold()
    if suffix == ".docx":
        document = power_documents.read_document(source, None, 1, 15, 1, 100)
        parts = [f'<p class="meta">DOCX · {len(document.get("paragraphs", []))} paragraphs</p>']
        parts.extend(f"<p>{html.escape(str(value))}</p>" for value in document.get("paragraphs", []))
        parts.extend(f'<pre class="table">{html.escape(str(value))}</pre>' for value in document.get("tables", []))
        comments = document.get("comments", [])
        if comments:
            parts.append("<h2>Comments</h2>")
            parts.extend(
                f'<p><strong>{html.escape(str(item.get("author", "")))}</strong><br>{html.escape(str(item.get("text", "")))}</p>'
                for item in comments
            )
    elif suffix == ".xlsx":
        initial = power_documents.read_document(source, None, 1, 15, 1, 100)
        parts: list[str] = []
        for sheet_name in initial.get("sheets", [])[:50]:
            sheet = power_documents.read_document(source, str(sheet_name), 1, 15, 1, 300)
            parts.append(f"<h2>{html.escape(str(sheet_name))}</h2>")
            parts.append(_fallback_table(sheet.get("rows", [])))
            total = int(sheet.get("total_rows", 0) or 0)
            if total > 300:
                parts.append(f'<p class="meta">Showing the first 300 of {total} rows.</p>')
    else:
        document = power_documents.read_document(source, None, 1, 10000, 1, 100)
        parts = [f'<p class="meta">PPTX · {document.get("total_slides", 0)} slides</p>']
        for slide in document.get("slides", []):
            parts.append('<section class="slide">')
            parts.append(f"<h2>Slide {html.escape(str(slide.get('number', '')))}</h2>")
            if slide.get("title"):
                parts.append(f"<h3>{html.escape(str(slide['title']))}</h3>")
            if slide.get("subtitle"):
                parts.append(f'<p class="meta">{html.escape(str(slide["subtitle"]))}</p>')
            if slide.get("body"):
                parts.append(f'<p>{html.escape(str(slide["body"])).replace(chr(10), "<br>")}</p>')
            parts.extend(_fallback_table(rows) for rows in slide.get("table_rows", []))
            if slide.get("notes"):
                parts.append(f'<p class="meta"><strong>Notes</strong><br>{html.escape(str(slide["notes"]))}</p>')
            parts.append("</section>")
    notice = "Office 高保真导出当前不可用；以下为安全、离线、只读的结构预览。"
    return _html_document(title, "\n".join(parts), notice=notice)


def _path_key(path: Path) -> str:
    return os.path.normcase(str(path.absolute()))


def _detect_kind(path: Path, requested: str) -> str:
    if requested == "auto":
        return _KIND_BY_SUFFIX.get(path.suffix.casefold(), "text")
    if requested not in _KINDS:
        raise ToolError("Unsupported artifact kind.")
    return requested


def _initial_render_mode(kind: str) -> str:
    if kind in {"markdown", "mermaid", "latex", "text"}:
        return "html"
    if kind == "office":
        return "pending"
    return "raw"


class ArtifactRegistry:
    def __init__(
        self,
        storage_dir: Path | None,
        files: ScopedFiles,
        on_event: Callable[[str, dict], None] | None = None,
    ):
        self.storage_dir = Path(storage_dir).absolute() if storage_dir is not None else None
        self.root = self.storage_dir / "artifacts" if self.storage_dir is not None else None
        self.cache_dir = self.root / "cache" if self.root is not None else None
        self.index_path = self.root / "index.json" if self.root is not None else None
        self.files = files
        self.on_event = on_event
        self._lock = threading.RLock()
        self._renders: dict[tuple[str, int], Future] = {}
        self._office_slots = threading.BoundedSemaphore(2)
        self._items: dict[str, dict] = {}
        self._memory_cache: dict[str, tuple[bytes, int]] = {}
        if self.root is not None:
            self.root.mkdir(parents=True, exist_ok=True)
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            if self.index_path.exists():
                self._load_index_unlocked()
            else:
                self._write_index_unlocked()

    def _load_index_unlocked(self) -> None:
        try:
            payload = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError) as exc:
            raise ToolError(f"Could not read the artifact index: {exc}") from None
        if not isinstance(payload, dict) or payload.get("version") != 1 or not isinstance(payload.get("artifacts"), list):
            raise ToolError("The artifact index is invalid.")
        loaded: dict[str, dict] = {}
        artifact_ids: set[str] = set()
        for raw in payload["artifacts"]:
            if not isinstance(raw, dict):
                raise ToolError("The artifact index contains an invalid record.")
            item = {field: raw.get(field) for field in _PUBLIC_FIELDS}
            capability = raw.get("capability")
            cache_file = raw.get("cache_file")
            if (
                not isinstance(item["artifact_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", item["artifact_id"])
                or item["artifact_id"] in artifact_ids
                or not isinstance(item["abs_path"], str)
                or not Path(item["abs_path"]).is_absolute()
                or not isinstance(item["path"], str)
                or not isinstance(item["title"], str)
                or item["kind"] not in _KINDS
                or not isinstance(item["version"], int)
                or isinstance(item["version"], bool)
                or item["version"] < 1
                or not isinstance(item["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
                or not isinstance(item["bytes"], int)
                or isinstance(item["bytes"], bool)
                or item["bytes"] < 0
                or not isinstance(item["updated_at"], str)
                or not isinstance(capability, str)
                or len(capability) < 32
            ):
                raise ToolError("The artifact index contains an invalid record.")
            if item["conv_id"] is not None and not isinstance(item["conv_id"], str):
                raise ToolError("The artifact index contains an invalid conversation ID.")
            if item["turn_index"] is not None and (not isinstance(item["turn_index"], int) or isinstance(item["turn_index"], bool)):
                raise ToolError("The artifact index contains an invalid turn index.")
            cache_bytes = raw.get("cache_bytes", 0)
            cache_mtime_ns = raw.get("cache_mtime_ns", 0)
            if not isinstance(cache_bytes, int) or isinstance(cache_bytes, bool) or cache_bytes < 0:
                raise ToolError("The artifact index contains invalid cache metadata.")
            if not isinstance(cache_mtime_ns, int) or isinstance(cache_mtime_ns, bool) or cache_mtime_ns < 0:
                raise ToolError("The artifact index contains invalid cache metadata.")
            if cache_file is not None and (
                not isinstance(cache_file, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]+_v\d+\.(?:pdf|html)", cache_file)
            ):
                raise ToolError("The artifact index contains an invalid cache name.")
            item["capability"] = capability
            item["cache_file"] = cache_file
            item["cache_bytes"] = cache_bytes
            item["cache_mtime_ns"] = cache_mtime_ns
            item["preview_url"] = f"/artifact/{item['artifact_id']}/raw?cap={capability}"
            if item["render_mode"] not in {"raw", "html", "pending", "pdf", "html_fallback"}:
                raise ToolError("The artifact index contains an invalid render mode.")
            key = _path_key(Path(item["abs_path"]))
            if key in loaded:
                raise ToolError("The artifact index contains duplicate paths.")
            loaded[key] = item
            artifact_ids.add(item["artifact_id"])
        self._items = loaded
        for item in list(self._items.values()):
            if item["cache_file"] is not None:
                cache_path = self.cache_dir / item["cache_file"]
                try:
                    info = cache_path.stat()
                except OSError:
                    self._clear_cache_unlocked(item)
                    continue
                if not cache_path.is_file() or info.st_size != item["cache_bytes"]:
                    self._clear_cache_unlocked(item)
        self._enforce_cache_limits_unlocked()
        self._write_index_unlocked()

    def _write_index_unlocked(self) -> None:
        if self.index_path is None:
            return
        payload = {
            "version": 1,
            "artifacts": sorted(self._items.values(), key=lambda item: (item["updated_at"], item["artifact_id"])),
        }
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        try:
            _atomic_write(self.index_path, data)
        except OSError as exc:
            raise ToolError(f"Could not save the artifact index: {exc}") from None

    def _public_item_unlocked(self, item: dict) -> dict:
        return {field: item[field] for field in _PUBLIC_FIELDS}

    def _emit(self, event: str, item: dict) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(event, dict(item))
        except Exception:
            logger.exception("Artifact event callback failed")

    def _clear_cache_unlocked(self, item: dict) -> None:
        cache_file = item.get("cache_file")
        if cache_file:
            if self.cache_dir is not None:
                with suppress(OSError):
                    (self.cache_dir / cache_file).unlink(missing_ok=True)
            self._memory_cache.pop(cache_file, None)
        item["cache_file"] = None
        item["cache_bytes"] = 0
        item["cache_mtime_ns"] = 0
        if item["kind"] == "office":
            item["render_mode"] = "pending"

    def _has_cache_unlocked(self, item: dict) -> bool:
        cache_file = item.get("cache_file")
        if not cache_file:
            return False
        if self.cache_dir is None:
            return cache_file in self._memory_cache
        try:
            cache_path = self.cache_dir / cache_file
            return cache_path.is_file() and cache_path.stat().st_size == item["cache_bytes"]
        except OSError:
            return False

    def _read_cache(self, item: dict) -> bytes:
        cache_file = item.get("cache_file")
        if not cache_file:
            raise ToolError("The artifact preview cache is unavailable.")
        try:
            if self.cache_dir is None:
                with self._lock:
                    data, _ = self._memory_cache[cache_file]
                    self._memory_cache[cache_file] = (data, time.time_ns())
                if len(data) > RAW_PREVIEW_LIMIT:
                    raise ToolError("The cached preview exceeds the raw preview size limit.")
                return data
            cache_path = self.cache_dir / cache_file
            data = _read_preview_bytes(cache_path)
            now = time.time_ns()
            os.utime(cache_path, ns=(now, now))
            item["cache_mtime_ns"] = now
            return data
        except (OSError, KeyError):
            raise ToolError("The artifact preview cache is unavailable.") from None

    def _store_cache_unlocked(self, item: dict, data: bytes, mime: str, staged: Path | None) -> None:
        self._clear_cache_unlocked(item)
        extension = ".pdf" if mime == "application/pdf" else ".html"
        cache_file = f"{item['artifact_id']}_v{item['version']}{extension}"
        if self.cache_dir is None:
            self._memory_cache[cache_file] = (data, time.time_ns())
            touched = self._memory_cache[cache_file][1]
        else:
            cache_path = self.cache_dir / cache_file
            try:
                os.replace(staged, cache_path)
                touched = cache_path.stat().st_mtime_ns
            except OSError as exc:
                raise ToolError(f"Could not cache the artifact preview: {exc}") from None
        item["cache_file"] = cache_file
        item["cache_bytes"] = len(data)
        item["cache_mtime_ns"] = touched
        item["render_mode"] = "pdf" if mime == "application/pdf" else "html_fallback"
        self._enforce_cache_limits_unlocked()
        if not self._has_cache_unlocked(item):
            raise ToolError("The generated preview was evicted from the cache.")
        self._write_index_unlocked()

    def _enforce_cache_limits_unlocked(self) -> None:
        entries: list[dict] = []
        referenced: set[str] = set()
        for item in self._items.values():
            cache_file = item.get("cache_file")
            if not cache_file:
                continue
            referenced.add(cache_file)
            if self.cache_dir is None:
                cached = self._memory_cache.get(cache_file)
                if cached is None:
                    self._clear_cache_unlocked(item)
                    continue
                entries.append({"name": cache_file, "size": len(cached[0]), "mtime": cached[1], "item": item})
                continue
            try:
                cache_path = self.cache_dir / cache_file
                info = cache_path.stat()
                if not cache_path.is_file():
                    raise OSError("not a file")
            except OSError:
                self._clear_cache_unlocked(item)
                continue
            entries.append({"name": cache_file, "size": info.st_size, "mtime": info.st_mtime_ns, "item": item})
        if self.cache_dir is not None:
            for cache_path in self.cache_dir.iterdir():
                if cache_path.name.startswith(".") or cache_path.name in referenced or not cache_path.is_file():
                    continue
                try:
                    info = cache_path.stat()
                except OSError:
                    continue
                entries.append({"name": cache_path.name, "size": info.st_size, "mtime": info.st_mtime_ns, "item": None})
        entries.sort(key=lambda entry: (entry["mtime"], entry["name"]))
        total = sum(entry["size"] for entry in entries)
        excess = 0
        while entries and (len(entries) - excess > CACHE_LIMIT_ITEMS or total > CACHE_LIMIT_BYTES):
            entry = entries[excess]
            excess += 1
            total -= entry["size"]
            item = entry["item"]
            if item is not None:
                self._clear_cache_unlocked(item)
            elif self.cache_dir is not None:
                with suppress(OSError):
                    (self.cache_dir / entry["name"]).unlink(missing_ok=True)
            if self.cache_dir is None:
                self._memory_cache.pop(entry["name"], None)

    def register_path(
        self,
        resolved_path: Path,
        title: str = "",
        kind: str = "auto",
        conv_id: str | None = None,
        turn_index: int | None = None,
    ) -> dict:
        try:
            source = self.files.file_path(str(resolved_path))
        except ToolError:
            raise
        except (OSError, ValueError):
            raise ToolError("Select a regular file within the authorized scope.") from None
        source = source.absolute()
        detected_kind = _detect_kind(source, kind)
        context = dict(CURRENT_CALL_CONTEXT.get() or {})
        if conv_id is None:
            conv_id = context.get("conv_id")
        if turn_index is None:
            turn_index = context.get("turn_index")
        try:
            with self.files.open_checked(source) as stream:
                size = os.fstat(stream.fileno()).st_size
                sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError as exc:
            raise ToolError(f"Could not read the artifact: {exc}") from None
        key = _path_key(source)
        with self._lock:
            previous = self._items.get(key)
            if (previous and previous["sha256"] == sha256
                    and (kind == "auto" or detected_kind == previous["kind"])):
                metadata = {k: v for k, v in (("title", title.strip()), ("conv_id", conv_id),
                                               ("turn_index", turn_index)) if v is not None and v != ""}
                if any(previous[k] != v for k, v in metadata.items()):
                    previous.update(metadata, updated_at=_utc_now())
                    self._write_index_unlocked()
                return self._public_item_unlocked(previous)
            version = int(previous["version"]) + 1 if previous is not None else 1
            artifact_id = previous["artifact_id"] if previous is not None else secrets.token_hex(16)
            capability = secrets.token_urlsafe(32)
            if previous is not None:
                self._clear_cache_unlocked(previous)
            item = {
                "artifact_id": artifact_id,
                "path": self.files.display_path(source),
                "abs_path": str(source),
                "title": title.strip() if isinstance(title, str) and title.strip() else source.stem,
                "kind": detected_kind,
                "version": version,
                "sha256": sha256,
                "bytes": size,
                "updated_at": _utc_now(),
                "conv_id": conv_id,
                "turn_index": turn_index,
                "preview_url": f"/artifact/{artifact_id}/raw?cap={capability}",
                "render_mode": _initial_render_mode(detected_kind),
                "capability": capability,
                "cache_file": None,
                "cache_bytes": 0,
                "cache_mtime_ns": 0,
            }
            self._items[key] = item
            self._write_index_unlocked()
            public = self._public_item_unlocked(item)
        self._emit("artifact", public)
        return public

    def snapshot(self) -> list[dict]:
        with self._lock:
            items = sorted(
                self._items.values(),
                key=lambda item: (item["updated_at"], item["version"], item["artifact_id"]),
                reverse=True,
            )
            return [self._public_item_unlocked(item) for item in items]

    def _find_unlocked(self, artifact_id: str) -> dict:
        for item in self._items.values():
            if item["artifact_id"] == artifact_id:
                return item
        raise ToolError("The artifact ID is unknown or has expired.")

    def _source(self, item: dict) -> Path:
        try:
            source = self.files.file_path(item["abs_path"])
        except ToolError:
            raise ToolError("The artifact source is no longer available in the authorized scope.") from None
        if _path_key(source) != _path_key(Path(item["abs_path"])):
            raise ToolError("The artifact source path changed unexpectedly.")
        return source

    def _render_office(self, item: dict) -> dict:
        source = self._source(item)
        try:
            with _workspace() as temporary:
                copy_path = temporary / f"source{source.suffix.casefold()}"
                with copy_path.open("xb") as output:
                    self.files._copy_checked(source, output, item["bytes"], item["sha256"])
                copy_path.chmod(stat.S_IREAD)
                output_path = temporary / "preview.pdf"
                try:
                    _run_office_worker(copy_path, output_path, OFFICE_TIMEOUT_SEC)
                    data = _read_preview_bytes(output_path)
                    mime = "application/pdf"
                except ToolError:
                    logger.warning("Office PDF export failed; using an offline structural preview")
                    data = _office_fallback_html(copy_path, item["title"])
                    mime = "text/html; charset=utf-8"
                if len(data) > min(RAW_PREVIEW_LIMIT, CACHE_LIMIT_BYTES):
                    raise ToolError("The generated preview exceeds the preview size limit.")
                staged = None
                try:
                    if self.cache_dir is not None:
                        with tempfile.NamedTemporaryFile(dir=self.cache_dir, prefix=".render-", delete=False) as stream:
                            staged = Path(stream.name)
                            stream.write(data)
                    with self._lock:
                        current = self._find_unlocked(item["artifact_id"])
                        if current["version"] != item["version"]:
                            raise ToolError("The artifact was updated while its preview was rendering; retry.")
                        self._store_cache_unlocked(current, data, mime, staged)
                        return dict(current)
                finally:
                    if staged is not None:
                        staged.unlink(missing_ok=True)
        except ToolError:
            raise
        except OSError as exc:
            raise ToolError(f"Could not prepare the Office preview: {exc}") from None

    def _prepare_office(self, artifact_id: str, version: int, *, force: bool = False) -> dict:
        key = (artifact_id, version)
        with self._lock:
            current = self._find_unlocked(artifact_id)
            if current["version"] != version:
                raise ToolError("The artifact changed while its preview was being prepared; retry.")
            pending = self._renders.get(key)
            if force and pending is None:
                self._clear_cache_unlocked(current)
                self._write_index_unlocked()
            item = dict(current)
            if not force and self._has_cache_unlocked(item):
                return item
            owner = pending is None
            if owner:
                pending = self._renders[key] = Future()
        if not owner:
            return pending.result()
        try:
            with self._office_slots:
                ready = self._render_office(item)
            pending.set_result(ready)
            self._emit("artifact_ready", self._public_item_unlocked(ready))
            return ready
        except BaseException as error:
            pending.set_exception(error)
            raise
        finally:
            with self._lock:
                self._renders.pop(key, None)

    def inspect(
        self,
        action: Literal["list", "preview"] = "list",
        path: str | None = None,
        artifact_id: str | None = None,
        title: str = "",
        *, focus: bool = True, force: bool = False,
    ) -> dict:
        if action == "list":
            artifacts = self.snapshot()
            for item in artifacts:
                item.pop("preview_url")
            return {"artifacts": artifacts, "count": len(artifacts)}
        if action != "preview":
            raise ToolError("Choose list or preview.")
        if path is not None:
            source = self.files.file_path(path)
            registered = self.register_path(source, title=title)
            artifact_id = registered["artifact_id"]
            version = registered["version"]
        elif artifact_id:
            with self._lock:
                version = self._find_unlocked(artifact_id)["version"]
        else:
            raise ToolError("Provide an authorized path or an artifact ID.")
        with self._lock:
            item = dict(self._find_unlocked(artifact_id))
        if item["version"] != version:
            raise ToolError("The artifact changed; request its current preview.")
        if item["kind"] != "office":
            self._raw_bytes(item)
        if focus:
            self._emit("artifact_focus", self._public_item_unlocked(item))
        if item["kind"] == "office":
            item = self._prepare_office(artifact_id, version, force=force)
        return self._public_item_unlocked(item)

    def _raw_bytes(self, item: dict) -> bytes:
        limit = TEXT_PREVIEW_LIMIT if item["kind"] in {"markdown", "text", "latex", "mermaid"} else RAW_PREVIEW_LIMIT
        data = self.files.read_bounded(self._source(item), limit, "The artifact exceeds the raw preview size limit.")
        if len(data) != item["bytes"] or _sha256_bytes(data) != item["sha256"]:
            raise ToolError("The artifact source has changed; register it again by path.")
        return data

    def resolve_raw_preview(self, artifact_id: str, capability: str) -> tuple[bytes, str, dict[str, str]]:
        with self._lock:
            try:
                item = self._find_unlocked(artifact_id)
            except ToolError:
                raise ToolError("交付物预览令牌无效或已过期。") from None
            try:
                valid = secrets.compare_digest(capability, item["capability"])
            except TypeError:
                valid = False
            if not valid:
                raise ToolError("交付物预览令牌无效或已过期。")
            version = item["version"]
            kind = item["kind"]
        if kind == "office":
            item = self._prepare_office(artifact_id, version)
            data = self._read_cache(item)
            if item["render_mode"] == "html_fallback":
                return data, "text/html; charset=utf-8", dict(_STATIC_HEADERS)
            return data, "application/pdf", dict(_PDF_HEADERS)
        try:
            data = self._raw_bytes(item)
            if kind == "html":
                data = _inline_html_assets(self.files, self._source(item), data)
            elif kind not in {"pdf", "image", "svg"}:
                data = _wrapped_text_preview(item["title"], kind, data)
        except OSError as exc:
            raise ToolError(f"Could not read the artifact preview: {exc}") from None
        if kind == "pdf":
            return data, "application/pdf", dict(_PDF_HEADERS)
        if kind == "image":
            mime = _IMAGE_MIME.get(Path(item["abs_path"]).suffix.casefold())
            if mime is None:
                raise ToolError("The image format does not have a supported preview MIME type.")
            return data, mime, dict(_PDF_HEADERS)
        if kind == "svg":
            return data, "image/svg+xml", dict(_STATIC_HEADERS)
        return data, "text/html; charset=utf-8", dict(_HTML_HEADERS if kind == "html" else _STATIC_HEADERS)


def office_export(
    files: ScopedFiles,
    source_path: str,
    destination_path: str,
    format: Literal["pdf"] = "pdf",
    overwrite: bool = False,
    timeout_sec: int = 90,
) -> dict:
    if format != "pdf":
        raise ToolError("Only PDF Office export is supported.")
    timeout_sec = _validate_timeout(timeout_sec, default=90)
    source = files.file_path(source_path)
    if source.suffix.casefold() not in _OFFICE_SUFFIXES:
        raise ToolError("Choose a .docx, .xlsx, or .pptx source file.")
    try:
        destination = files.resolve(destination_path, missing_ok=True)
    except ToolError:
        raise
    except (OSError, ValueError):
        raise ToolError("The destination path is invalid.") from None
    if _path_key(source) == _path_key(destination):
        raise ToolError("The PDF destination must differ from the Office source file.")
    try:
        with _workspace() as temporary:
            copy_path = temporary / f"source{source.suffix.casefold()}"
            _copy_readonly(source, copy_path)
            output_path = temporary / "export.pdf"
            _run_office_worker(copy_path, output_path, timeout_sec)
            data = output_path.read_bytes()
            if len(data) < 5 or data[:5] != b"%PDF-":
                raise ToolError("Office PDF export did not produce a valid PDF.")
            digest = _sha256_bytes(data)
            checkpoint = {}
            with files.staged_file(destination_path, overwrite=overwrite, checkpoint=checkpoint) as (_, stream):
                stream.write(data)
            return {
                "checkpoint": checkpoint,
                "path": files.display_path(destination),
                "bytes_written": len(data),
                "sha256": digest,
            }
    except ToolError:
        raise
    except OSError as exc:
        raise ToolError(f"Could not export the Office document: {exc}") from None
