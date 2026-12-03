# Gemini Local MCP · 19 项工具参数速查表

## 一、只读探索工具（9 项，`readOnlyHint: true`）
- `list_directory(path="", offset=0, limit=100)`：列出目录内容；全盘模式下 `path=""` 返回所有已挂载盘符。
- `directory_tree(path="", max_depth=3, max_entries=200, include_ignored=False)`：紧凑缩进目录树，默认跳过 `.git`、`node_modules`、`.venv`、`__pycache__`。
- `search_names(path="", pattern="*", limit=100, include_ignored=False)`：按文件名通配符（如 `*.py`）递归查找。
- `search_text(query, path="", regex=False, case_sensitive=False, file_glob=None, context_lines=1, max_matches=60, include_ignored=False)`：全文或正则搜索代码与文档内容。
- `file_info(path)`：获取文件或目录的类型、大小和修改时间。
- `file_outline(path, max_symbols=120)`：提取 Python/JS/TS/PS1/Markdown/JSON 的类、函数、标题与行号区间。
- `read_text(path, start_line=None, end_line=None, with_line_numbers=False)`：读取 UTF-8 文件（全文上限 256 KiB；支持 1-based 行号切片，单次最多 800 行 / 128 KiB）。
- `read_files_batch(requests=[{"path": "...", "start_line": 1, "end_line": 120, "with_line_numbers": True}])`：单次并行读取最多 12 个文件或行号片段。
- `read_file_chunk(path, offset=0, length=49152)`：按 Base64 分块读取二进制或超大文件。

## 二、编辑与文件管理工具（8 项）
- `edit_text(path, edits=[{"target": "...", "replacement": "...", "replace_all": False, "start_line": None, "end_line": None}], expected_sha256=None, dry_run=False)`：单文件精准局部替换，自动保留 CRLF/LF 并返回精简 diff。
- `apply_edits(files=[...], dry_run=False)`：单次原子修改或新建最多 15 个文件（任一校验失败全部回滚），大幅减少人工确认弹窗次数。
- `write_text(path, text, overwrite=True, expected_sha256=None, create_parents=True)`：新建或覆盖完整 UTF-8 文本文件（上限 256 KiB）。
- `write_file_chunk(path, base64_data, offset=0, expected_sha256=None, overwrite=True)`：Base64 分块写入二进制文件。
- `create_directory(path, parents=True)`：创建目录（自动补齐父目录）。
- `copy_path(source, destination)`：同盘或跨盘复制文件/目录。
- `move_path(source, destination)`：同盘重命名/移动或跨盘安全迁移文件/目录。
- `recycle_path(path)`：移入 Windows 回收站。

## 三、命令与终端工具（2 项）
- `run_local_task(task="python_version"|"python_syntax"|"file_sha256", path=None)`：只读快速预设检查。
- `run_command(command, cwd="", timeout_sec=60, shell="powershell"|"cmd")`：完整本地 PowerShell/cmd 终端（默认 UTF-8 无乱码，超时自动清理子进程树）。
