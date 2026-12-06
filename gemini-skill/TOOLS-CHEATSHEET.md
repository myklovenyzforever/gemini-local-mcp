# Gemini Local MCP · 38 项全栈工具参数速查表

## 一、代码、文件与 Git 只读探索（11 项，`readOnlyHint: true`）
- `list_directory(path="", offset=0, limit=100)`：列出目录内容；全盘模式下 `path=""` 返回所有已挂载盘符。
- `directory_tree(path="", max_depth=3, max_entries=200, include_ignored=False)`：紧凑目录树，自动跳过 `.git`、`node_modules`、`.venv`、`__pycache__`。
- `search_names(path="", pattern="*", limit=100, include_ignored=False)`：按文件名通配符递归查找。
- `search_text(query, path="", regex=False, case_sensitive=False, file_glob=None, context_lines=1, max_matches=60, include_ignored=False)`：全文或正则搜索文本内容。
- `file_info(path)`：获取文件或目录属性、大小与修改时间。
- `file_outline(path, max_symbols=120)`：提取代码或 Markdown 的类、函数、章节标题及行号区间。
- `read_text(path, start_line=None, end_line=None, with_line_numbers=False)`：读取 UTF-8 文本或按 1-based 行号切片读取。
- `read_files_batch(requests=[{"path": "...", "start_line": 1, "end_line": 120, "with_line_numbers": True}])`：单次并行读取最多 12 个文件片段。
- `read_file_chunk(path, offset=0, length=49152)`：按 Base64 分块读取二进制或超大文件。
- `compare_files(left_path, right_path, context_lines=3, max_files=5000)`：对比两个文件（SHA-256 + unified diff）或递归对比两个目录差异。
- `git_status_diff(repo_path="", include_diff=True, staged=False, target_path=None, log_count=8)`：免确认弹窗只读查看 Git 分支状态、最近提交与差异。

## 二、Office / PDF 原生读写与只读数据库（3 项）
- `read_document(path, sheet=None, start_page=1, end_page=15, start_row=1, max_rows=100)`（只读）：原生解析 `.docx`（段落/标题/Markdown 表格/批注/`word/media/*` 插图清单）、`.xlsx/.csv/.tsv`（工作表列表与表格切片）、`.pptx`（幻灯片正文/表格/备注/`ppt/media/*`）及 `.pdf`（书签与分页正文）。
- `write_document(path, title="", blocks=None, sheets=None, overwrite=False)`：零额外依赖直接生成标准 `.docx` 或 `.xlsx`：
  - 写 `.docx` 时传 `title` 与 `blocks`（支持 `{"type": "heading", "level": 1..3, "text": "..."}`、`{"type": "paragraph"|"bullet", "text": "..."}`、`{"type": "table", "rows": [[...], ...]}`、`{"type": "image", "path": "...", "width_inches": 5.5, "caption": "..."}`）；
  - 写 `.xlsx` 时传 `sheets=[{"name": "Sheet1", "headers": [...], "rows": [[..., "=SUM(B2:B10)"]], "freeze_header": True, "auto_filter": True}]`。
- `query_sqlite(db_path, sql=None, params=None, max_rows=100)`（只读）：严格只读模式查看 SQLite 表结构（省略 `sql` 时）或执行参数化 `SELECT` 查询。

## 三、多模态视觉看图、屏幕截图与剪贴板（4 项）
- `view_image(path, archive_member=None, max_dimension=2048, crop_box=None)`（只读）：直接把本地图片（`.png/.jpg/.webp/.gif/.bmp`）或 `.docx/.pptx/.zip` 内嵌图片（如 `archive_member="word/media/image1.png"`）作为原生视觉图像传给 Gemini 查看；可选 `crop_box=[x, y, width, height]` 先按原图像素裁剪局部子图再缩放。
- `capture_screen(monitor=1, window_title=None, max_dimension=1920)`（只读）：截取主屏（`1`）、副屏（`2`）、全桌面（`0`）或按标题匹配指定软件窗口并直接回传图像。
- `read_clipboard(include_image=True)`（只读）：读取系统剪贴板中的文本、复制的文件路径列表或刚截好的截图（`Win+Shift+S`）。
- `write_clipboard(text)`：将文本（上限 512 KiB）直接写入 Windows 剪贴板。

## 四、精准编辑、文件管理与安全归档（10 项）
- `edit_text(path, edits=[{"target": "...", "replacement": "...", "replace_all": False, "start_line": None, "end_line": None}], expected_sha256=None, dry_run=False)`：单文件精准局部替换并返回 diff。
- `apply_edits(files=[...], dry_run=False)`：单次原子修改或新建最多 15 个文件（任一失败自动全量回滚）。
- `write_text(path, text, overwrite=True, expected_sha256=None, create_parents=True)`：新建或覆盖完整 UTF-8 文本文件。
- `write_file_chunk(path, base64_data, offset=0, expected_sha256=None, overwrite=True)`：Base64 分块写入二进制文件。
- `create_directory(path, parents=True)`：创建文件夹。
- `copy_path(source, destination)`：同盘或跨盘复制文件/目录。
- `move_path(source, destination)`：同盘移动/重命名或跨盘安全迁移。
- `recycle_path(path)`：移入 Windows 回收站。
- `inspect_archive(path, pattern="*", max_entries=200)`（只读）：列出 `.zip/.whl/.docx/.xlsx/.pptx/.tar.gz` 内部成员、大小与时间。
- `manage_archive(action="create"|"extract", archive_path, target_path, format="zip"|"tar.gz", exclude_dev_dirs=True)`：创建压缩包或安全解压（内置防覆盖与防路径穿越保护）。

## 五、终端、后台长任务与系统诊断（6 项）
- `run_local_task(task="python_version"|"python_syntax"|"file_sha256", path=None)`（只读）：快速预设检查。
- `run_command(command, cwd="", timeout_sec=60, shell="powershell"|"cmd")`：同步执行本地 PowerShell / cmd 命令（UTF-8 无乱码）。
- `background_job_control(action="start"|"stop", command=None, job_id=None, cwd=None, shell="powershell"|"cmd")`：后台异步启动长耗时命令或整棵进程树安全停止。
- `background_job_status(job_id=None, wait_seconds=0.0, tail_chars=8000)`（只读）：列出所有后台任务，或非阻塞等待并读取指定任务的最新输出尾部。
- `system_diagnostics()`（只读）：查看 Windows 版本、CPU、内存占用、各盘剩余空间、显示器分辨率与本地开发工具版本。
- `inspect_processes_ports(mode="ports"|"processes"|"both", port=None, name_filter=None, limit=40)`（只读）：排查本地监听端口占用与高内存进程。

## 六、安全网页抓取、流式下载与跨对话持久记忆（4 项）
- `http_fetch(url, method="GET"|"HEAD", headers=None, extract_text=True, max_chars=24000, timeout_seconds=20)`（只读）：自动走系统代理抓取公网网页正文或 JSON 接口（严格拦截本机与内网地址）。
- `http_download(url, destination_path, overwrite=False, max_mb=50, timeout_seconds=60, headers=None)`：自动走系统代理、逐跳校验公网 IP 流式下载公开文件（1～200 MiB，如论文 PDF、补充材料或数据集）到授权目录并返回 SHA-256。
- `memory_read(query=None, tag=None, key=None)`（只读）：按关键词、标签或键名检索跨对话持久保存的本机记忆笔记。
- `memory_write(action="upsert"|"delete", key, content="", tags=None)`：新增、更新或删除跨对话本机记忆笔记。
