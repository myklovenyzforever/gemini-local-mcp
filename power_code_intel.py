from __future__ import annotations

import ast
import json
import keyword
import os
import re
import shutil
import stat
from collections import defaultdict
from itertools import islice
from pathlib import Path
from typing import Literal

from fastmcp.exceptions import ToolError

from drive_files import DEFAULT_IGNORED_DIRS, REPARSE, ScopedFiles
from power_subagents import _run_limited, _run_limited_ex


_CODE_SUFFIXES = {".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".cs"}
_TEXT_SUFFIXES = _CODE_SUFFIXES | {".vue", ".svelte"}
_KEYWORDS = set(keyword.kwlist) | {
    "const", "let", "var", "function", "class", "interface", "type", "struct", "enum", "fn", "func",
    "return", "if", "else", "for", "while", "switch", "case", "break", "continue", "new", "import",
    "export", "from", "async", "await", "public", "private", "protected", "static", "void", "int", "string",
    "boolean", "package", "namespace", "using", "def", "async_def", "and", "or", "not", "in", "is",
}


def _validate_symbol(symbol: str) -> str:
    if not isinstance(symbol, str) or not symbol or len(symbol) > 200 or "\0" in symbol:
        raise ToolError("Provide a valid code symbol.")
    if not (symbol[0].isalpha() or symbol[0] in "_$") or not all(character.isalnum() or character in "_$" for character in symbol[1:]):
        raise ToolError("symbol must be an identifier such as my_function, MyClass, or $value.")
    return symbol


def _line_symbol(text: str, suffix: str) -> str:
    assignment = re.match(r"^\s*([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=", text, re.UNICODE)
    if assignment:
        return assignment.group(1)
    declaration = re.search(r"\b(?:def|class|function|interface|type|struct|fn|func)\s+([A-Za-z_$][\w$]*)", text, re.UNICODE)
    if declaration:
        return declaration.group(1)
    candidates: list[str] = []
    if suffix == ".py":
        import io
        import tokenize
        try:
            tokens = tokenize.generate_tokens(io.StringIO(text).readline)
            candidates = [token.string for token in tokens if token.type == tokenize.NAME and not keyword.iskeyword(token.string)]
        except (tokenize.TokenError, IndentationError):
            candidates = []
    if not candidates:
        candidates = [match.group(0) for match in re.finditer(r"[A-Za-z_$][\w$]*", text, re.UNICODE)]
    candidates = [item for item in candidates if item not in _KEYWORDS]
    if not candidates:
        raise ToolError("Could not extract an identifier from that line.")
    return candidates[-1]


def _symbol_from_line(files: ScopedFiles, path: str, line: int) -> str:
    target = files.file_path(path)
    if type(line) is not int or line < 1:
        raise ToolError("line must identify an existing 1-based source line.")
    try:
        with files.open_checked(target) as stream:
            selected = next(islice(stream, line - 1, line), None)
            if selected is None:
                raise ToolError("line must identify an existing 1-based source line.")
            text = selected.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ToolError("Cursor symbol extraction requires a UTF-8 file.") from None
    return _validate_symbol(_line_symbol(text, target.suffix.lower()))


def _find_git_root(files: ScopedFiles, start: Path) -> Path | None:
    for directory in (start, *start.parents):
        try:
            resolved = files.resolve(str(directory), allow_root=True)
            marker = files.resolve(str(resolved / ".git"), missing_ok=True)
            if marker.exists():
                return resolved
        except (ToolError, OSError):
            break
    return None


def _repo_root(files: ScopedFiles, path: str, repo_path: str) -> tuple[Path, Path | None]:
    target = files.file_path(path) if path else None
    if repo_path:
        root = files.resolve(repo_path, allow_root=True)
        files.checked_directory(root)
        return root, target
    if target is not None:
        return _find_git_root(files, target.parent) or target.parent, target
    return files.resolve("", allow_root=True), None


def _rg_globs(files: ScopedFiles, root: Path) -> list[str]:
    globs: list[str] = []
    for suffix in sorted(_TEXT_SUFFIXES):
        globs.extend(["-g", f"*{suffix}"])
    for directory in sorted(DEFAULT_IGNORED_DIRS):
        globs.extend(["-g", f"!**/{directory}/**", "-g", f"!{directory}/**"])
    normalized_root = os.path.normcase(os.path.abspath(str(root))).rstrip("\\/")
    for excluded in getattr(files, "_excluded_norms", []):
        if excluded.startswith(normalized_root + "\\"):
            relative = excluded[len(normalized_root) + 1:].replace("\\", "/")
            if relative:
                globs.extend(["-g", f"!{relative}", "-g", f"!{relative}/**"])
    return globs


def _safe_match_path(files: ScopedFiles, root: Path, raw_path: str) -> Path:
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = files.resolve(str(candidate), missing_ok=True)
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ToolError("Code search returned a path outside the authorized repository.")
    return resolved


def _definition_pattern(symbol: str) -> str:
    escaped = re.escape(symbol)
    return (
        rf"(?:^|[^A-Za-z0-9_$])(?:(?:async\s+def|def|class|function|interface|type|struct|enum|fn|func)\s+{escaped}"
        rf"|{escaped}\s*=)(?:$|[^A-Za-z0-9_$])"
    )


def _parse_rg_matches(files: ScopedFiles, root: Path, output: bytes, symbol: str, *, references: bool) -> list[dict]:
    matches: list[dict] = []
    pattern = re.compile(_definition_pattern(symbol)) if not references else None
    for raw_line in output.decode("utf-8", errors="replace").splitlines():
        try:
            event = json.loads(raw_line)
        except ValueError:
            continue
        if event.get("type") != "match":
            continue
        data = event.get("data") or {}
        try:
            target = _safe_match_path(files, root, str((data.get("path") or {}).get("text", "")))
        except ToolError:
            continue
        text = str((data.get("lines") or {}).get("text", "")).rstrip("\r\n")
        if references:
            position = text.find(symbol)
        else:
            found = pattern.search(text) if pattern else None
            position = found.start() if found else -1
        if position < 0:
            continue
        matches.append({
            "path": files.display_path(target), "line": int(data.get("line_number", 1)),
            "column": position + 1, "text": text[:500], "_target": target,
            "_offset": data.get("absolute_offset"),
        })
        if len(matches) >= 200:
            break
    return matches


def _python_fallback(files: ScopedFiles, root: Path, symbol: str, *, references: bool) -> list[dict]:
    matches: list[dict] = []
    pattern = re.compile(rf"(?<![\w$]){re.escape(symbol)}(?![\w$])" if references else _definition_pattern(symbol))
    for directory, folders, filenames in os.walk(root, followlinks=False):
        parent = Path(directory)
        kept = []
        for folder in sorted(folders, key=str.casefold):
            candidate = parent / folder
            if folder.casefold() in DEFAULT_IGNORED_DIRS or files._is_excluded(candidate):
                continue
            try:
                if candidate.lstat().st_file_attributes & REPARSE:
                    continue
            except OSError:
                continue
            kept.append(folder)
        folders[:] = kept
        for filename in sorted(filenames, key=str.casefold):
            candidate = parent / filename
            if candidate.suffix.lower() not in _TEXT_SUFFIXES or files._is_excluded(candidate):
                continue
            try:
                info = files.checked_info(candidate)
                if not stat.S_ISREG(info.st_mode) or info.st_size > 2 * 1024 * 1024:
                    continue
                with files.open_checked(candidate) as stream:
                    for index, raw in enumerate(stream, 1):
                        line = raw.decode("utf-8").rstrip("\r\n")
                        for found in pattern.finditer(line):
                            matches.append({
                                "path": files.display_path(candidate), "line": index, "column": found.start() + 1,
                                "text": line[:500], "_target": candidate, "_offset": stream.tell() - len(raw),
                            })
                            if len(matches) >= 200:
                                return matches
            except (OSError, UnicodeDecodeError, ToolError):
                continue
    return matches


def _search_with_status(files: ScopedFiles, root: Path, symbol: str, *, references: bool) -> tuple[list[dict], bool]:
    rg = shutil.which("rg")
    truncated = False
    if rg:
        arguments = [rg, "--json", "--case-sensitive", "--no-messages", *_rg_globs(files, root)]
        if references:
            arguments.extend(["--fixed-strings", "--word-regexp", "-e", symbol])
        else:
            arguments.extend(["-e", _definition_pattern(symbol)])
        arguments.extend(["--", str(root)])
        code, stdout, _, stdout_truncated, _ = _run_limited_ex(arguments, root, timeout=15)
        if code not in {0, 1}:
            matches = _python_fallback(files, root, symbol, references=references)
        else:
            matches = _parse_rg_matches(files, root, stdout, symbol, references=references)
            truncated = stdout_truncated
    else:
        matches = _python_fallback(files, root, symbol, references=references)
    return matches, truncated or len(matches) >= 200


def _search(files: ScopedFiles, root: Path, symbol: str, *, references: bool) -> list[dict]:
    matches, _ = _search_with_status(files, root, symbol, references=references)
    return matches


def _context_lines(stream):
    while chunk := stream.readline(4096):
        prefix = chunk[:1200].decode("utf-8", errors="replace").rstrip("\r\n")[:300]
        while chunk and not chunk.endswith(b"\n"):
            chunk = stream.readline(65536)
        yield prefix


def _context_start(stream, offset: int, previous_lines: int) -> int:
    # The newline directly before the match terminates the previous line.
    end = max(0, offset - 1)
    while end and previous_lines:
        begin = max(0, end - 4096)
        stream.seek(begin)
        block = stream.read(end - begin)
        for match in reversed(list(re.finditer(b"\n", block))):
            previous_lines -= 1
            if not previous_lines:
                return begin + match.start() + 1
        end = begin
    return 0 if previous_lines else offset


def _attach_context(files: ScopedFiles, matches: list[dict], radius: int = 1) -> list[dict]:
    by_target = defaultdict(list)
    for item in matches:
        by_target[item.pop("_target")].append(item)
    for target, items in by_target.items():
        try:
            with files.open_checked(target) as stream:
                for item in items:
                    line = item["line"]
                    first = max(1, line - radius)
                    offset = item.get("_offset")
                    if isinstance(offset, int) and offset >= 0:
                        stream.seek(_context_start(stream, offset, line - first))
                        lines = islice(_context_lines(stream), line + radius - first + 1)
                    else:
                        stream.seek(0)
                        lines = islice(_context_lines(stream), first - 1, line + radius)
                    item["context"] = [f"{n}: {s}" for n, s in enumerate(lines, first)]
        except (OSError, ToolError):
            pass
        for item in items:
            item.setdefault("context", [])
            item.pop("_offset", None)
    return matches


def _assignment_names(node: ast.AST) -> list[ast.Name]:
    if isinstance(node, ast.Name):
        return [node]
    if isinstance(node, (ast.Tuple, ast.List)):
        return [name for element in node.elts for name in _assignment_names(element)]
    if isinstance(node, ast.Starred):
        return _assignment_names(node.value)
    return []


def _python_definitions(files: ScopedFiles, target: Path, symbol: str) -> tuple[list[dict], str | None]:
    try:
        with files.open_checked(target) as stream:
            if os.fstat(stream.fileno()).st_size > 10 * 1024 * 1024:
                return [], "Python definition parsing accepts files up to 10 MiB."
            raw = stream.read(10 * 1024 * 1024 + 1)
        if len(raw) > 10 * 1024 * 1024:
            return [], "Python definition parsing accepts files up to 10 MiB."
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return [], "Python definition parsing requires UTF-8 source."
    try:
        tree = ast.parse(text, filename=str(target))
        compile(tree, str(target), "exec")
    except (SyntaxError, ValueError) as error:
        line = getattr(error, "lineno", 1) or 1
        column = getattr(error, "offset", 1) or 1
        message = getattr(error, "msg", str(error))
        return [], f"{message} (line {line}, column {column})"
    definitions: list[dict] = []
    for node in ast.walk(tree):
        names: list[tuple[str, str, ast.Name | None]] = []
        if isinstance(node, ast.ClassDef):
            names.append(("class", node.name, None))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.append(("async_function" if isinstance(node, ast.AsyncFunctionDef) else "function", node.name, None))
        elif isinstance(node, ast.Assign):
            for assignment in node.targets:
                names.extend(("assignment", name.id, name) for name in _assignment_names(assignment))
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            names.extend(("assignment", name.id, name) for name in _assignment_names(node.target))
        for kind, name, name_node in names:
            if name != symbol:
                continue
            location = name_node or node
            definitions.append({
                "path": files.display_path(target), "line": location.lineno,
                "column": location.col_offset + 1, "end_line": getattr(node, "end_lineno", None),
                "kind": kind, "name": name, "source": "python-ast", "_target": target,
            })
    return definitions, None


def _regex_python_definitions(files: ScopedFiles, target: Path, symbol: str) -> list[dict]:
    try:
        with files.open_checked(target) as stream:
            lines = stream.read(10 * 1024 * 1024 + 1).decode("utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError, ToolError):
        return []
    escaped = re.escape(symbol)
    declaration = re.compile(rf"^\s*(?:async\s+def|def|class)\s+{escaped}\b")
    assignment = re.compile(rf"^\s*{escaped}\s*(?::[^=]+)?=")
    result = []
    for number, line in enumerate(lines, start=1):
        declared = declaration.search(line)
        assigned = assignment.search(line)
        match = declared or assigned
        if match:
            result.append({
                "path": files.display_path(target), "line": number, "column": match.start() + 1,
                "end_line": None, "kind": "declaration" if declared else "assignment",
                "name": symbol, "source": "python-fallback", "_target": target,
            })
    return result


def _diagnostic_path(files: ScopedFiles, root: Path, raw_path: str) -> Path | None:
    if not raw_path:
        return None
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = files.resolve(str(candidate), missing_ok=True)
    except ToolError:
        return None
    return resolved if resolved.is_relative_to(root) else None


def _python_syntax_diagnostic(files: ScopedFiles, target: Path) -> dict | None:
    try:
        with files.open_checked(target) as stream:
            if os.fstat(stream.fileno()).st_size > 10 * 1024 * 1024:
                return {"path": files.display_path(target), "line": 1, "column": 1, "severity": "error",
                        "message": "Python syntax checking accepts files up to 10 MiB.", "source": "python-syntax"}
            raw = stream.read(10 * 1024 * 1024 + 1)
        if len(raw) > 10 * 1024 * 1024:
            return {"path": files.display_path(target), "line": 1, "column": 1, "severity": "error",
                    "message": "Python syntax checking accepts files up to 10 MiB.", "source": "python-syntax"}
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {"path": files.display_path(target), "line": 1, "column": 1, "severity": "error",
                "message": "Source is not valid UTF-8.", "source": "python-syntax"}
    try:
        tree = ast.parse(text, filename=str(target))
        compile(tree, str(target), "exec")
    except (SyntaxError, ValueError) as error:
        return {
            "path": files.display_path(target), "line": max(1, getattr(error, "lineno", 1) or 1),
            "column": max(1, getattr(error, "offset", 1) or 1), "severity": "error",
            "message": getattr(error, "msg", str(error)), "source": "python-syntax",
        }
    return None


def _ruff_diagnostics(files: ScopedFiles, root: Path, output: bytes) -> list[dict]:
    payload = json.loads(output.decode("utf-8-sig"))
    if not isinstance(payload, list):
        raise ValueError("Expected a Ruff JSON array.")
    result = []
    for item in payload:
        if not isinstance(item, dict) or not item.get("filename") or "message" not in item:
            raise ValueError("Invalid Ruff diagnostic.")
        target = _diagnostic_path(files, root, str(item.get("filename", "")))
        location = item.get("location") or {}
        if target is None:
            continue
        result.append({
            "path": files.display_path(target), "line": max(1, int(location.get("row", 1) or 1)),
            "column": max(1, int(location.get("column", 1) or 1)), "severity": "error",
            "message": str(item.get("message", "Ruff diagnostic"))[:2000],
            "source": "ruff", "code": item.get("code"),
        })
    return result


def _pyright_diagnostics(files: ScopedFiles, root: Path, output: bytes) -> list[dict]:
    payload = json.loads(output.decode("utf-8-sig"))
    if not isinstance(payload, dict) or not isinstance(payload.get("generalDiagnostics"), list):
        raise ValueError("Expected a Pyright generalDiagnostics array.")
    result = []
    for item in payload.get("generalDiagnostics", []):
        if not isinstance(item, dict) or not item.get("file") or "message" not in item:
            raise ValueError("Invalid Pyright diagnostic.")
        target = _diagnostic_path(files, root, str(item.get("file", "")))
        start = (item.get("range") or {}).get("start") or {}
        if target is None:
            continue
        severity = {"error": "error", "warning": "warning", "information": "info"}.get(str(item.get("severity", "error")).lower(), "error")
        result.append({
            "path": files.display_path(target), "line": int(start.get("line", 0)) + 1,
            "column": int(start.get("character", 0)) + 1, "severity": severity,
            "message": str(item.get("message", "Pyright diagnostic"))[:2000],
            "source": "pyright", "code": item.get("rule"),
        })
    return result


def _find_tsconfig(files: ScopedFiles, root: Path) -> Path | None:
    candidate = files.resolve(str(root / "tsconfig.json"), missing_ok=True)
    return candidate if candidate.is_file() else None


def _tsc_executable(files: ScopedFiles, root: Path) -> list[str] | None:
    candidates = [root / "node_modules/typescript/bin/tsc", root / "node_modules/.bin/tsc.cmd"]
    for candidate in candidates:
        try:
            resolved = files.resolve(str(candidate), missing_ok=True)
        except ToolError:
            continue
        if resolved.is_file():
            if resolved.suffix.lower() != ".cmd":
                node = shutil.which("node")
                if node:
                    return [node, str(resolved)]
            return [str(resolved)]
    found = shutil.which("tsc")
    return [found] if found else None


def _tsc_diagnostics(files: ScopedFiles, root: Path, output: bytes) -> list[dict]:
    result = []
    pattern = re.compile(r"^(.*?)\((\d+),(\d+)\):\s+(error|warning)\s+TS\d+:\s*(.*)$")
    for line in output.decode("utf-8", errors="replace").splitlines():
        global_error = re.fullmatch(r"(error|warning) (TS\d+): (.*)", line)
        if global_error:
            result.append({"path": files.display_path(root), "line": 1, "column": 1,
                           "severity": global_error[1], "code": global_error[2],
                           "message": global_error[3][:2000], "source": "tsc"})
            continue
        match = pattern.match(line)
        if not match:
            continue
        target = _diagnostic_path(files, root, match.group(1))
        if target is None:
            continue
        result.append({
            "path": files.display_path(target), "line": int(match.group(2)), "column": int(match.group(3)),
            "severity": match.group(4), "message": match.group(5)[:2000], "source": "tsc",
        })
    return result


def _deduplicate_diagnostics(items: list[dict]) -> list[dict]:
    seen = set()
    result = []
    for item in items:
        key = (item.get("path"), item.get("line"), item.get("column"), item.get("message"), item.get("source"))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    result.sort(key=lambda item: (item["path"], item["line"], item["column"], item["source"]))
    return result[:200]


def code_intel(
    files: ScopedFiles, action: Literal["definition", "references", "diagnostics"], path: str = "",
    symbol: str | None = None, line: int | None = None, repo_path: str = "",
) -> dict:
    if action not in {"definition", "references", "diagnostics"}:
        raise ToolError("action must be definition, references, or diagnostics.")
    if action in {"definition", "references"}:
        if symbol is None:
            if line is None or not path:
                raise ToolError("Provide symbol, or provide both path and line to extract the cursor identifier.")
            symbol = _symbol_from_line(files, path, line)
        symbol = _validate_symbol(symbol)
        root, target = _repo_root(files, path, repo_path)
        if action == "references":
            raw_matches, search_truncated = _search_with_status(files, root, symbol, references=True)
            matches = _attach_context(files, raw_matches)
            return {
                "action": action, "symbol": symbol, "path": files.display_path(target) if target else "",
                "repo_path": files.display_path(root), "references": matches,
                "truncated": search_truncated or len(matches) >= 200,
            }
        definitions: list[dict] = []
        parse_error = None
        if target is not None and target.suffix.lower() == ".py":
            definitions, parse_error = _python_definitions(files, target, symbol)
            if parse_error:
                definitions = _regex_python_definitions(files, target, symbol)
        cross_language, search_truncated = _search_with_status(files, root, symbol, references=False)
        for item in cross_language:
            item.setdefault("kind", "definition")
            item.setdefault("end_line", None)
            item.setdefault("source", "cross-language-search")
        merged: dict[tuple[str, int, int], dict] = {}
        for item in [*cross_language, *definitions]:
            key = (item["path"], item["line"], item["column"])
            current = merged.get(key)
            if current is None or item.get("source") == "python-ast":
                merged[key] = item
        ordered = sorted(merged.values(), key=lambda item: (item["path"], item["line"], item["column"]))
        for item in ordered:
            item.pop("_target", None)
            item.pop("_offset", None)
        result = {
            "action": action, "symbol": symbol, "path": files.display_path(target) if target else "",
            "repo_path": files.display_path(root), "definitions": ordered[:200],
            "truncated": search_truncated or len(ordered) >= 200,
        }
        if parse_error:
            result["parse_error"] = parse_error
        return result
    root, target = _repo_root(files, path, repo_path)
    diagnostics: list[dict] = []
    tools: dict[str, dict] = {}
    tool_errors: list[str] = []
    if target is not None and target.suffix.lower() == ".py":
        syntax = _python_syntax_diagnostic(files, target)
        if syntax:
            diagnostics.append(syntax)
    ruff = shutil.which("ruff")
    pyright = shutil.which("pyright")
    tsc = _tsc_executable(files, root)
    tsconfig = _find_tsconfig(files, root)
    ts_target = tsconfig or (target if target and target.suffix.lower() in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"} else None)
    for name, command, arguments, parser in (
        ("ruff", [ruff] if ruff else [], ["check", "--output-format", "json", "--no-cache", str(target or root)], _ruff_diagnostics),
        ("pyright", [pyright] if pyright else [], ["--outputjson", str(target or root)], _pyright_diagnostics),
        ("tsc", tsc, ["--noEmit", "--pretty", "false", *(["--project"] if tsconfig else []), str(ts_target)], _tsc_diagnostics),
    ):
        tool = tools[name] = {"available": bool(command), "path": command[-1] if command else None,
                              "status": "unavailable", "exit_code": None}
        if not command or name == "tsc" and ts_target is None:
            tool["detail"] = "Executable unavailable." if not command else "No TypeScript project or source selected."
            continue
        try:
            code, output, stderr = _run_limited([*command, *arguments], root, timeout=25)
            tool["exit_code"] = code
            if code not in ((0, 1, 2) if name == "tsc" else (0, 1)):
                raise ValueError(stderr.decode(errors="replace").strip()[:400] or f"Exit code {code}.")
            findings = parser(files, root, output)
            if not findings and (code or name == "tsc" and output.strip()):
                raise ValueError(f"Exit code {code} without recognizable diagnostics.")
            diagnostics.extend(findings)
            tool["status"] = "findings" if findings else "passed"
        except (OSError, ToolError, ValueError, TypeError, AttributeError) as error:
            tool.update(status="tool_failed", detail=str(error)[:400])
            tool_errors.append(f"{name}: {tool['detail']}")
    diagnostics = _deduplicate_diagnostics(diagnostics)
    return {
        "action": action, "path": files.display_path(target) if target else "",
        "repo_path": files.display_path(root), "diagnostics": diagnostics,
        "tools": tools, "tool_statuses": {name: tool["status"] for name, tool in tools.items()},
        "tool_errors": tool_errors, "truncated": len(diagnostics) >= 200,
    }
