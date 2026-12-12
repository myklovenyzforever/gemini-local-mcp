# Gemini Local MCP v2.2 · 工具参数速查表

默认 `all` 档提供 53 项工具，其中 31 项标记为只读。检测到 Origin 或 Aspen Plus 时，`all` 与 `office_research` 各增加 `science_connector`。

| 任务或结果 | 工具与下一步 |
| --- | --- |
| 定位代码 | `search_text` → `code_intel` 查定义或引用 → `read_files_batch` 读命中行。 |
| 修改与验证 | 单文件用 `edit_text`。跨文件用 `plan_changes` → 核对 diff → `apply_change_plan`；可传 `verify_commands` 写后自动校验，失败时按需 `rollback_on_verify_failure=True` 完整回滚。 |
| 精简编程 lean_coding | 仅暴露 14 个核心工具（8 只读），覆盖定位、审查、批量修改、计划应用、校验与回滚；缺工具时由用户切换其他档位。 |
| 工作区作用域 | 用只读资源 `mcp://workspace/status` 查看 `active_workspace` / `narrowed`；沙箱仅由托盘或工作台 `/api/settings` 切换，0ms 生效且只收窄不扩权。 |
| 审查与回滚 | 核对写入结果的 `checkpoint_id` 和 `recoverable`，用 `checkpoint_inspect` 审查，再对可恢复文件调用 `checkpoint_revert`。 |
| 隔离编码 | `subagent_dispatch` 启动 worktree_code → `subagent_status` → review_worktree → apply_worktree 或 discard_worktree。 |
| 科研办公 office_research | `read_document` 按 next_row / next_page 分页 → `write_document` → 按需 `office_export` → `artifact_inspect(action="preview")` 验收。 |
| 网页与桌面 | 网页用 `browser_inspect` → `browser_act`，本机窗口用 `desktop_inspect` → `desktop_act`。 |
| 当前档缺工具 | 先查当前工具列表，选同档可用工具。需要完整能力时提示切换对应 Profile 并刷新列表。 |
| 计划过期 | 重跑 `plan_changes`，核对新的 diff、plan_id 和 expected_sha256 再应用。 |
| SHA 冲突 | 重读当前原件并对比差异，用最新 SHA 重新预演或审查 worktree。 |
| 检查失败 | 查看失败命令输出或 tool_statuses，修复后重跑该项，记录仍未通过或不可用的检查。 |
| 预览降级 | Office 返回 html_fallback 时用 `read_document` 核对结构。需要版式验收时用 `office_export` 生成 PDF。 |

## 一、任务进度、时光机快照与预演批改工作台（6 项）
- `task_progress(focus="", steps=None)`（只读）：更新本地主工作台与置顶悬浮窗顶部的实时焦点与步骤清单（`steps=[{"id": "s1", "title": "...", "status": "pending"|"in_progress"|"done"|"skipped"|"failed", "detail": ""}]`，最多 12 步）。
- `checkpoint_inspect(action="list"|"show", checkpoint_id=None, path=None, limit=30)`（只读）：列出自动保存的写前/写后时光机快照，或查看指定快照的统一 Diff 与双栏红绿对比行数据。
- `checkpoint_revert(checkpoint_id, paths=None, dry_run=False, force=False)`：一键整轮或按单文件无损回滚到修改前版本（新建文件自动移入回收站，回滚前自动生成 `pre_revert` 防悔快照，默认开启 SHA-256 外部修改冲突保护）。
- `plan_changes(operations, title="")`（只读）：在内存中预演最多 20 项跨文件新增/局部编辑/回收站删除（`op="write"|"edit"|"recycle"`），返回完整 Diff、`plan_id` 与 `expected_sha256`，零磁盘改动、免确认弹窗。
- `apply_change_plan(plan_id, expected_sha256, verify_commands=None, verify_shell="powershell"|"cmd", verify_timeout_sec=60, rollback_on_verify_failure=False)`：校验全部目标文件未被外部改动后，单次确认原子落盘整个变更计划并生成时光机快照。写后校验命令会先做危险命令与 cwd 预检查；失败且开启回滚时恢复原文件并清理新建文件。
- `run_checks(commands, shell="powershell"|"cmd", timeout_sec=60)`：在 Windows Job Object 沙箱中并行执行最多 8 条检查命令（`commands=[{"name": "syntax", "command": "...", "cwd": "..."}]`），汇总通过率、耗时与输出。

## 二、代码检索、语义分析与文件只读探索（12 项，`readOnlyHint: true`）
- `list_directory(path="", offset=0, limit=100)`：列出目录内容；全盘模式下 `path=""` 返回所有已挂载盘符。
- `directory_tree(path="", max_depth=3, max_entries=200, include_ignored=False)`：紧凑目录树，自动跳过 `.git`、`node_modules`、`.venv`、`__pycache__`。
- `search_names(path="", pattern="*", limit=100, include_ignored=False)`：按文件名通配符递归查找。
- `search_text(query, path="", regex=False, case_sensitive=False, file_glob=None, context_lines=1, max_matches=60, include_ignored=False)`：用 `rg --files` 流式枚举候选文件，通过已核验句柄搜索内容。达到预算时查看 `budget_reason` 并缩小搜索范围。
- `code_intel(action="definition"|"references"|"diagnostics", path="", symbol=None, line=None, repo_path="")`：Python AST 精确符号定义 + 跨语言 `rg` 定义/引用定位 + 本地静态诊断（`py_compile`/`ruff`/`pyright`/`tsc --noEmit`）。
- `file_info(path)`：获取文件或目录属性、大小与修改时间。
- `file_outline(path, max_symbols=120)`：提取代码或 Markdown 的类、函数、章节标题及行号区间。
- `read_text(path, start_line=None, end_line=None, with_line_numbers=False)`：读取 UTF-8 文本或按 1-based 行号切片读取。
- `read_files_batch(requests=[{"path": "...", "start_line": 1, "end_line": 120, "with_line_numbers": True}])`：单次并行读取最多 12 个文件片段。
- `read_file_chunk(path, offset=0, length=49152)`：按 Base64 分块读取二进制或超大文件。
- `compare_files(left_path, right_path, context_lines=3, max_files=5000)`：对比两个文件（SHA-256 + unified diff）或递归对比两个目录差异。
- `git_status_diff(repo_path="", include_diff=True, staged=False, target_path=None, log_count=8)`：免确认弹窗只读查看 Git 分支状态、最近提交与差异。

## 三、交付物实时预览、Office/PDF/PPTX 引擎与科研软件（6 项）
- `artifact_inspect(action="list"|"preview", path=None, artifact_id=None, title="")`（只读）：查看已自动登记的交付物列表，或将指定 `.html/.md/.mmd/.svg/.tex/.pdf/.docx/.xlsx/.pptx`/图片推送至工作台右侧实时预览窗（Office 文档在预览可见或显式请求时生成 PDF，失败时返回结构化 HTML）。
- `read_document(path, sheet=None, start_page=1, end_page=15, start_row=1, max_rows=100)`（只读）：原生解析 `.docx`、`.xlsx/.csv/.tsv`、`.pptx`（含 `title`/`subtitle`/`body`/`table_rows`/`notes`/`embedded_images`）及 `.pdf`。
- `write_document(path, title="", blocks=None, sheets=None, slides=None, overwrite=False)`：零额外依赖原生生成标准 `.docx`、`.xlsx` 或 **16:9 `.pptx`**：
  - 写 `.docx` 传 `title` + `blocks`（`heading` / `paragraph` / `bullet` / `table` / `image`）；
  - 写 `.xlsx` 传 `sheets=[{"name": "Sheet1", "headers": [...], "rows": [[..., "=SUM(B2:B10)"]], "freeze_header": True, "auto_filter": True}]`；
  - 写 `.pptx` 传 `slides=[{"title": "...", "subtitle": "...", "text": "...", "bullets": [...], "table": [[...]], "image_path": "...", "notes": "..."}]`。
- `office_export(source_path, destination_path, format="pdf", overwrite=False, timeout_sec=90)`：在隔离的 Windows Job Object 子进程中调用本机 Word / Excel / PowerPoint COM 将 `.docx/.xlsx/.pptx` 导出为正式排版的 `.pdf` 并返回 SHA-256。
- `query_sqlite(db_path, sql=None, params=None, max_rows=100)`（只读）：严格只读模式查看 SQLite 表结构或执行参数化 `SELECT` 查询。
- `science_connector(app="origin"|"aspen", action="probe"|"inspect"|"export_graphs"|"run_summary", path="", output_dir=None, graph_format="png"|"pdf"|"svg", timeout_sec=180)`（*可选，仅本机装有 Origin 或 Aspen Plus 时自动暴露*）：在隔离进程中探查 Origin 工作表/图形页并批量导出矢量或高清图，或解析 Aspen `.bkp/.apw` 组分/单元/流股收敛结果。

## 四、原生 CDP 浏览器智能体与多模态视觉/剪贴板（6 项）
- `browser_inspect(action="open_snapshot"|"snapshot"|"console_network"|"screenshot"|"status", url=None, session_id="default", headless=True, wait_ms=800, full_page=False)`（只读）：零 Playwright 驱动独立隔离 Profile 的 Edge/Chrome（支持公网 `http/https` 与本机 `localhost/127.0.0.1` 开发服务），返回带 `[e1]` 编号的可交互元素快照、脱敏 Console/Network 错误日志或原生 PNG 网页截图。
- `browser_act(action="click"|"type"|"press"|"select"|"scroll"|"close", session_id="default", ref=None, selector=None, text=None, key=None, submit=False)`：按 `ref="e1"` 或 CSS 选择器操作网页元素，自动返回动作后的新快照与新增报错。
- `view_image(path, archive_member=None, max_dimension=2048, crop_box=None)`（只读）：查看本地图片或 `.docx/.pptx/.zip` 内嵌图片；可选 `crop_box=[x, y, width, height]` 按原图像素局部裁剪放大。
- `capture_screen(monitor=1, window_title=None, max_dimension=1920)`（只读）：截取主屏（`1`）、副屏（`2`）、全桌面（`0`）或按标题匹配指定窗口。
- `read_clipboard(include_image=True)`（只读）：读取剪贴板文本、复制的文件路径列表或 `Win+Shift+S` 截图。
- `write_clipboard(text)`：将文本（上限 512 KiB）写入 Windows 剪贴板。

## 五、多模型子智能体协同与桌面 GUI 无障碍操控（4 项）
- `subagent_dispatch(action="start"|"cancel"|"review_worktree"|"apply_worktree"|"discard_worktree", agent="codex"|"stepcode", prompt="", cwd="", mode="ask"|"review"|"worktree_code", subagent_id=None, files_context=None, model=None, reasoning_effort=None)`：后台非阻塞调度本机 OpenAI Codex CLI 或 StepCode CLI；`worktree_code` 模式自动创建隔离临时 `git worktree` 编码，用 `review_worktree` 核对变更，成功退出后用 `apply_worktree` 整批登记快照，或用 `discard_worktree` 丢弃。
- `subagent_status(subagent_id=None, wait_seconds=0.0, tail_chars=8000)`（只读）：免确认弹窗轮询子智能体运行状态、输出尾部与隔离 `worktree` 的 `git diff`（`wait_seconds` 支持 0～25 秒）。
- `desktop_inspect(action="windows"|"snapshot", window_title=None, hwnd=None, max_nodes=150)`（只读）：通过 `.NET UIAutomation` 列出顶层可见窗口或提取指定窗口的 `[u1]` 无障碍控件树（自动屏蔽密码框与敏感安全窗口）。
- `desktop_act(action="invoke"|"click"|"set_text"|"send_keys"|"focus", hwnd=None, window_title=None, ref=None, control_name=None, control_type=None, text=None, keys=None)`：操控桌面原生应用控件（受系统托盘与工作台顶栏「UIA 紧急暂停开关」实时管控）。

## 六、精准编辑、文件管理与安全归档（10 项）
- `edit_text(path, edits=[...], expected_sha256=None, dry_run=False)`：单文件精准局部替换并返回 diff。
- `apply_edits(files=[...], dry_run=False, verify_commands=None, verify_shell="powershell"|"cmd", verify_timeout_sec=60, rollback_on_verify_failure=False)`：单次原子修改或新建最多 15 个文件（写入失败自动全量回滚）。可选写后自动校验；`dry_run=True` 仅预演不执行检查，校验失败默认保留修改并返回日志，开启回滚时恢复修改/新建文件与新建目录。
- `write_text(path, text, overwrite=True, expected_sha256=None, create_parents=True)`：新建或覆盖 UTF-8 文本文件。
- `write_file_chunk(path, base64_data, offset=0, expected_sha256=None, overwrite=True)`：Base64 分块写入二进制文件。
- `create_directory(path, parents=True)`、`copy_path(source, destination)`、`move_path(source, destination)`、`recycle_path(path)`（移入回收站）。
- `inspect_archive(path, pattern="*", max_entries=200)`（只读）与 `manage_archive(action="create"|"extract", archive_path, target_path, format="zip"|"tar.gz", exclude_dev_dirs=True)`。

## 七、终端、后台长任务、网络与跨对话记忆（10 项）
- `run_local_task(task="python_version"|"python_syntax"|"file_sha256", path=None)`（只读）：快速预设检查。
- `run_command(command, cwd="", timeout_sec=60, shell="powershell"|"cmd")`：同步执行本地 PowerShell / cmd 命令（UTF-8 无乱码）。
- `background_job_control(action="start"|"stop", command=None, job_id=None, cwd=None, shell="powershell"|"cmd")` 与 `background_job_status(job_id=None, wait_seconds=0.0, tail_chars=8000)`（只读）：后台异步长任务管理与日志流轮询。
- `system_diagnostics()`（只读）与 `inspect_processes_ports(mode="ports"|"processes"|"both", port=None, name_filter=None, limit=40)`（只读）。
- `http_fetch(url, ...)`（只读）与 `http_download(url, destination_path, overwrite=False, max_mb=50, ...)`（公网 IP 绑定防 SSRF 抓取与最大 200 MiB 流式下载）。
- `memory_read(query=None, tag=None, key=None)`（只读）与 `memory_write(action="upsert"|"delete", key, content="", tags=None)`：跨对话持久记忆笔记。
