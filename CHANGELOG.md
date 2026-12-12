# Changelog

All notable changes to `gemini-local-mcp` are documented in this file.

## [v2.3.0] - 2026-12-12

### 版本速览

本版本聚焦更精简的编程工具暴露、写入后的自动校验与可选择的完整回滚，以及只收窄、不扩权的工作区即时锁定能力。所有新增能力均保持现有调用方式兼容，默认行为不强制改变；涉及写后回滚与工作区锁定时，以明确参数和人工操作作为启用前提。

### 极简编程档位 `lean_coding`

- 新增精确 14 个核心工具，其中 8 个只读、6 个用于写入或执行，覆盖代码定位、批量阅读、变更预演、精准编辑、写后校验、检查执行与快照回滚；Schema 体积相对全量工具缩减约 70%。
- 已接入 AGY 工作台「偏好 → 工具场景档位」、系统托盘右键子菜单，以及技能与工具速查表文档。
- 其余 4 档规模保持不变：`all` 53/54、`coding` 43、`office_research` 31/32、`automation` 29；其中斜杠后的数量表示检测到 `science_connector` 时的规模。

### 写后自动校验与可选失败回滚

- `apply_edits` 与 `apply_change_plan` 新增向后兼容的可选参数：`verify_commands`、`verify_shell`、`verify_timeout_sec`、`rollback_on_verify_failure`。
- 写盘前统一预检命令安全性、检查项格式与 `cwd` 作用域；任一项不通过都不会落盘。落盘后复用 Windows Job Object 隔离执行环境并发运行校验，并返回各项退出码、输出、通过率与耗时。
- 校验失败时默认保留现场，便于结合结构化输出排查；设置 `rollback_on_verify_failure=True` 后，自动完整还原已修改文件，并清理本次新建文件与新建目录。`dry_run=True` 仅做预演，自动跳过实际执行。

### 只收窄、不扩权的工作区热切换

- `ScopedFiles` 固化启动基线，并新增线程安全的运行时 `active_workspace` 收窄能力；项目 A 与项目 B 之间切换即时生效，跨项目读取、写入、列目录与命令执行均被阻断。
- 锁定目标必须位于启动基线授权范围内，禁止越出基线、保护目录或重解析点；失效目录在启动时安全回退到原授权范围。
- AGY 顶栏项目下拉菜单与「文件」视图新增一键锁定、解除锁定和独立锁定微标，锁定状态持久化到 `hud-settings.json`。
- 仅允许本机人工通过回环 HUD 或系统托盘切换，不向 LLM 暴露任何扩权工具；`mcp://workspace/status` 仅只读反映当前锁定态。

### 测试与实机验收摘要

- 34 个 Python 文件编译通过，`app.js` 语法校验通过，托盘自检 6/6 通过。
- Wave 1～6 共 72/72 项专项回归通过，包含新增 `verify_wave6.py` 与扩展后的 `verify_hud_ui.js`；真机 Chromium 在 360、480、1100px 宽度下完成工作台交互与溢出检查。
- `verify_local.py` 全量通过，本机 `doctor` 为 0 失败、0 警告。
- 本地与公网 HTTPS OAuth 双链路验证通过，54 个工具正常暴露，令牌吊销验证通过。

## [v2.2.0] - 2026-12-10

### Highlights
**Antigravity (AGY) Workbench UI Redesign, Deep Zero-Risk Security Hardening, Decoupled Operations & Full-Stack Stabilization** — a comprehensive 5-wave reliability, security, and visual overhaul of `gemini-local-mcp`, refactoring the HUD into modular `hud_assets/` with an authentic **Antigravity (AGY) Obsidian-Graphite Dark / Alabaster Light** precision IDE design, hardening browser/desktop/file-handle/worktree isolation boundaries, eliminating restart SSE dropouts and Office/Diff/pagination edge bugs, decoupling local/identity/tunnel operations with Windows Job Object log rotation, and shipping **65 new specialized regression tests** (`verify_wave1.py`–`verify_wave5_frontend.py` + `verify_hud_ui.js`).

### Visual & Frontend Upgrades (Antigravity AGY Style)
- **Antigravity (AGY) Precision IDE Redesign (`hud_assets/index.html`, `hud_assets/theme.css`, `hud_assets/app.js`)**:
  - Extracted the embedded HUD into modular `hud_assets/` (assembled seamlessly into `MONITOR_HTML` for PiP compatibility) and redesigned both **AGY Dark** (`#0D0F14` obsidian canvas, `#161A23` elevated cards, `1px` translucent borders, luminous sky-indigo accents) and **AGY Light** (`#F6F7FA` canvas, `#FFFFFF` crisp cards, subtle mounted `--aura` ambient top glow) with sharp `6px/8px` IDE radii, `JetBrains Mono` / `Cascadia Code` tabular metrics, sleek `2.5px` left status rails, geometric indigo prism favicon, and Win32 DWM titlebar Dark/Light sync.
  - Replaced `innerHTML` full-tree rebuilds with keyed DOM reconciliation (`syncKeyed` + `requestAnimationFrame` coalescing), guaranteeing zero IME composition, caret, or scroll interruption under live SSE bursts.
  - Added single-line collapsed task progress (`当前步骤 · N/M`), per-conversation prompt composers (`引用失败检查` · `引用当前差异` · `一键生成交接摘要`), narrow-rail (`<=520px`) default Unified Diff with explicit reload button (`#ideReloadBtn`), ellipsis-safe `.turn-title` headers that never clip `<select>` at `360px`, immediate first-open Checkpoint Diff rendering, and awaited PiP error reporting.
- **Self-Healing Loopback SSE & Strict HUD Auth (`activity_monitor.py`, `hud_assets/app.js`)**:
  - Hardened loopback `Host` / `Origin` / `Sec-Fetch-Site` enforcement and per-port `HttpOnly; SameSite=Strict` HMAC session cookies (`hud_session_<port>`) on `/api/state` and `/events`, while keeping `/api/health` minimal.
  - `GET /api/state` authenticated with `X-HUD-Token` automatically re-issues a fresh session cookie after MCP restarts, allowing open HUD tabs to clear the offline banner and seamlessly reconnect `/events` without manual reload.
- **3:1 Companion Docking & Offline Deliverable Previews (`power_dock.py`, `power_artifacts.py`, `artifact_renderers.py`)**:
  - Anchors `3:1` docking to `Gemini.exe`'s current monitor (fixing multi-monitor jumps), verifies HUD window identity, pauses magnetic following cleanly upon manual resize/maximize/snap with 1-click resume, and reports honest clamped ratios (`effective_ratio`, `hud_width_px`).
  - Lock-free single-flight Office PDF preview pipeline with explicit `force=True` cache invalidation on "刷新预览", pure-Python offline Mermaid SVG & LaTeX MathML renderers, tiered CSP (`script-src 'none'` on static previews), and safe same-directory `.css`/`.js`/image inlining for multi-file HTML previews without weakening `sandbox allow-scripts; default-src 'none'`.

### Deep Security & Backend Hardening
- **Protected Client, Browser, Desktop & Handle Isolation (`protected_windows.py`, `browser_policy.py`, `power_desktop.py`, `power_windows.py`, `drive_files.py`, `settings.py`)**:
  - Added local SOCKS5 browser policy proxy (`<-loopback>` + remote DNS + TLS/HTTP inspection) blocking protected account origins (`gemini.google.com`, `accounts.google.com`, `aistudio.google.com`, `claude.ai`) and local control ports across redirects, JS navigations, and iframes.
  - Defaulted Win32 UIA desktop control (`desktop_enabled`) to `False`, added Win32 pre-UIA ownership filtering and HWND/PID/TTL-bound refs, and masked protected window rectangles in full-screen captures.
  - Hardened `ScopedFiles` with mandatory protected directories (including `Google\Gemini\User Data` and `GeminiLocalMcp`), ancestor directory pinning (`FILE_READ_ATTRIBUTES | FILE_TRAVERSE`) blocking rename races, unified `open_checked()` / `read_bounded()` across helper modules, and pre-replace file-state re-verification across `drive_files.py`, `power_plans.py`, and `power_checkpoints.py`.
  - Enforced empty `-c core.hooksPath=...` and blocked `core.hooksPath` in `.git/config` for `worktree_code` subagents (`power_subagents.py`), added transactional `apply_settings` rollback notes (`power_tools.py`), extended `check_protected_command()` to block PowerShell `-EncodedCommand` / split `.private` obfuscation, and documented command filtering honestly as an anti-accident guardrail.
- **Streaming Budgets, Checkpoints & Pagination Stability (`drive_files.py`, `power_documents.py`, `power_checkpoints.py`, `power_code_intel.py`, `power_subagents.py`)**:
  - Added cross-process named mutex and durable blob → atomic `index.json` → orphan-GC commit ordering for checkpoints, plus `32 MiB / 200 files` tree-snapshot memory budgets and cross-drive `move_path` rollback on source-delete failure.
  - Fixed non-advancing cursors on oversized CSV/XLSX (`byte_offset` / `next_byte_offset` / `resumable=False`), added PDF `page_char_offset` single-page continuation, bounded first-line reads in `read_text`, propagated `_run_limited_ex` truncation to `code_intel`, and aligned `checkpoint_inspect`/`checkpoint_revert` across all 4 tool profiles (`53/54` tools, `31` read-only).

### Operations, OAuth & System Tray
- **Decoupled 3-Subsystem Operations & Safe Log Rotation (`manage.ps1`, `service_logs.py`, `scripts/init-config.ps1`, `tray_host.py`, `connected_app_oauth.py`)**:
  - Decoupled `本地工作台` (`mcp` + `HUD` + `tray`), `身份服务` (`identity`), and `公网隧道` (`tunnel`) so healthy local services stay up if external tunnel/identity degrades; added corrupted `config.json` fallback discovery by install path, `.private`/Keycloak ACL checks in `doctor`, and granular `-ResetScope` / `-RotateIdentity` flags in `init-config.ps1`.
  - Added `service_logs.py` with Windows `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` tree cleanup and lock-safe `5 MiB × 3` log rotation that never truncates active logs when renamed files are held open by a viewer.
  - Reorganized `tray_host.py` into clean submenus with Explorer-restart `TaskbarCreated` icon recovery and exception-guarded `_drain_notifications()`.
  - Fixed RFC 7009 OAuth `/revoke` compatibility with `mcp` SDK for `none` and `client_secret_basic` clients (`RevocationClientAuthenticator`) and wired upstream Keycloak revocation + end-to-end refresh/revocation checks in `verify_oauth.py`.

## [v2.1.0] - 2026-12-07

### Highlights
**Seamless `3:1` Gemini Companion Workbench, Material-3 Visual Redesign & Built-in Local IDE Suite** — making `Gemini.exe` and the local workbench behave like a single unified desktop IDE through Win32 top-level window positioning and DWM frame measurements. Opening official `Gemini.exe` now automatically launches and snaps the redesigned workbench beside it at **`3 : 1` (`75%` Gemini : `25%` Workbench)**, complete with a **pinned right-aligned `25%–80%` ratio slider**, **built-in File Tree & 512 KiB Quick Editor**, **Integrated PowerShell Terminal**, **1-Click Prompt Context Composer**, and a **32-bit transparent supersampled Gemini Sparkle System Tray icon**.

### Added & Improved
- **Automatic `3:1` Dual-Window Magnetic Companion & Bounded Ratio Slider (`power_dock.py`, `activity_monitor.py`, `tray_host.py`)**:
  - Passive Win32 top-level window watcher (`EnumWindows`, Per-Monitor DPI v2, `DwmGetWindowAttribute` `DWMWA_EXTENDED_FRAME_BOUNDS` invisible border compensation, `SetWindowPos`, `ShowWindow`) automatically opens and snaps the workbench to **`3:1` (`75% / 25%`)** whenever official `Gemini.exe` opens, without nagging if the workbench is manually closed during the same session.
  - Added a **pinned right-aligned horizontal ratio slider** locked to **`25%` (lower bound, `1:3`) – `80%` (upper bound, `4:1`)** with a `360px` minimum pane width guard, jitter-free drag readout (`input` previews ratio, `change` snaps cleanly on release), 1-click `3:1` reset badge, `⇄` left/right swap, and **magnetic sync** (minimizing or restoring either window syncs both; focusing either window raises the pair together while preserving active keyboard focus).
- **Google Gemini Material-3 UI Overhaul & Local IDE Companion Suite (`activity_monitor.py`, `drive_files.py`)**:
  - Redesigned Light (`#FFFFFF` canvas, `#F0F4F9` cool-mist rail, subtle top ambient aura, `#D3E3FD` active pills) and Dark (`#131314` / `#1E1F20`) themes with monoline SVG icons, a single-row decluttered masthead + `偏好` popover, and a segmented pill mode switcher (`动态` · `文件` · `终端` · `审查`) tailored for `25%`-width `3:1` sidebars and wide screens alike.
  - Added loopback CSRF-protected (`X-HUD-Token`) and `ScopedFiles`-enforced **File Explorer & Inline Editor** (`Ctrl+S` SHA-256 optimistic save automatically records a `Shadow Checkpoint` and refreshes live deliverable previews), **Integrated PowerShell Console** (`↑`/`↓` command history & live streaming job output), and **Floating Prompt Context Composer** (1-click packaging of `@path`, `Lstart-Lend` code selections, and terminal outputs to clipboard for manual `Ctrl+V` in `Gemini.exe`).
- **32-Bit Supersampled Transparent Sparkle Tray & Window Icons (`tray_host.py`, `activity_monitor.py`)**:
  - Replaced the legacy GDI circle tray icon with a pure-Python 4×4 supersampled 32-bit RGBA alpha-transparent Gemini gradient 4-point sparkle (`CreateIconFromResourceEx` with monochrome-mask fallback) + green/amber/red status jewel, left-click `3:1` pair snap, auto-companion toggle, and matching SVG window favicon.

## [v2.0.0] - 2026-12-07

### Highlights
Major **Antigravity Desktop Parity Suite** release — upgrading `gemini-local-mcp` from a 38-tool local connector into a **3-Column Live Agent Workbench + 53/54-Tool Full-Stack Suite** with **Automatic Shadow Checkpoints & 1-Click Visual Diff Revert**, a **Right-Hand Sandboxed Deliverable & High-Fidelity Office PDF Preview Drawer**, **Zero-Extra-Dependency Native 16:9 `.pptx` Generation**, **`ripgrep` 100× Accelerated Search + Concurrent `run_checks` + Single-Confirmation `plan_changes`/`apply_change_plan`**, a **Zero-Playwright Native Edge/Chrome CDP Browser Agent**, **Local `Codex` & `StepCode` Multi-Model Subagent Orchestration (with isolated `git worktree`)**, **Guarded Win32 UI Automation Desktop Control**, **Dynamic Scene Tool Profiles**, and an **Auto-Detected Origin / Aspen Plus Scientific Connector**.

### Added
- **Shadow Checkpoints & Visual Side-by-Side Revert (`power_checkpoints.py`, `drive_files.py`)**:
  - Content-addressed SHA-256 blob store (`.private/checkpoints`) hooked automatically into all mutating file operations (`write_text`, `edit_text`, `apply_edits`, `apply_change_plan`, `write_document`, `office_export`, `http_download`, `recycle_path`, etc.) with 100-snapshot / 256 MiB LRU pruning.
  - Added `checkpoint_inspect` (`list` / `show` with unified + side-by-side red-green diff rows) and `checkpoint_revert` (turn-level or per-file atomic rollback, `send2trash` cleanup for created files, automatic `pre_revert` redo snapshot, and SHA-256 external-edit conflict guard).
- **Sandboxed Deliverable Registry, Live Preview Drawer & Native `.pptx` / Office PDF Engine (`power_artifacts.py`, `power_documents.py`)**:
  - Extended pure-Python `write_document(..., slides=[...])` to generate native 16:9 OpenXML PowerPoint `.pptx` decks (title, subtitle, body paragraphs, bullets, styled tables, aspect-fitted PNG/JPEG images, and speaker notes) alongside enhanced `read_document` slide structure extraction.
  - Added `office_export` & `ArtifactRegistry` (`artifact_inspect`): renders `.html`, `.md`, `.mmd`, `.svg`, `.tex`, `.pdf`, images, and isolated Job-Object Word/Excel/PowerPoint COM -> PDF previews inside the HUD's right-hand `<iframe>` with capability tokens and strict `Content-Security-Policy` sandboxing (`connect-src 'none'`, loopback `frame-ancestors`).
- **100× `ripgrep` Search, Staged Change Plans, Concurrent Checks & Live Step Bar (`power_plans.py`, `drive_files.py`)**:
  - Upgraded `search_text` to automatically accelerate via `rg.exe --json` when installed, re-validating every hit against `ScopedFiles` exclusions and NTFS reparse-point checks with seamless Python fallback.
  - Added read-only `plan_changes` + single-confirmation atomic `apply_change_plan` (up to 20 cross-file `write`/`edit`/`recycle` operations), concurrent Job-Object `run_checks` (up to 8 commands), and live `task_progress` step checklists synced across Main HUD and Always-on-Top PiP.
- **Zero-Playwright Native Chromium CDP Browser Agent (`power_browser.py`)**:
  - Added `browser_inspect` and `browser_act` driving system Edge or Chrome over loopback RFC 6455 WebSocket CDP in isolated `.private/browser_profiles` directories (never touching personal `User Data`), with `[e1]` interactive snapshots, token-redacted Console/Network error capture, and PNG screenshots (`localhost` + public HTTP/HTTPS allowed; cloud metadata & LAN RFC1918 blocked).
- **Multi-Model CLI Subagent Bridge & Code Intelligence (`power_subagents.py`, `power_code_intel.py`)**:
  - Added `subagent_dispatch` and async `subagent_status` to run local `codex.exe` and `step.exe` non-interactively inside Windows Job Objects across `ask`, `review`, and isolated temporary `git worktree` `worktree_code` + `apply_worktree` modes.
  - Added `code_intel` (`definition`, `references`, `diagnostics` combining Python `ast`, `rg`, `py_compile`, and optional `ruff` / `pyright` / `tsc --noEmit`).
- **Guarded Win32 UI Automation & Dynamic Tool Profiles (`power_desktop.py`, `power_tools.py`, `tray_host.py`)**:
  - Added `.NET UIAutomationClient` `desktop_inspect` (`windows` / `[u1]` control tree) and `desktop_act` (`invoke`, `click`, `set_text`, `send_keys`, `focus`), guarded by a sensitive-window/password denylist and a live System Tray & HUD UIA kill-switch.
  - Added dynamic FastMCP 4.2.5 Tool Profile switching (`all`, `coding`, `office_research`, `automation`) from both the System Tray submenu and HUD top bar, plus MCP `@mcp.resource` (`mcp://workspace/status`, `mcp://memory/notes`) and `@mcp.prompt` workflow templates.
- **Optional Scientific Software Connector (`power_science.py`)**:
  - Auto-detects Origin (`Origin.ApplicationSI` / `Origin.Application`) and Aspen Plus (`Apwn.Document`) via `HKCR` to register `science_connector` on engineering workstations while keeping generic Windows installations completely clean (53 universal tools; 54 when Origin/Aspen is present).
- **3-Column Live Workbench HUD (`activity_monitor.py`)**:
  - Upgraded the loopback workbench with a collapsible right-hand 4-tab Inspector (**✨ Preview**, **🔀 Diff & Revert**, **🌐 Browser**, **🤖 Subagents**), top `task_progress` step checklist in both Main HUD and PiP, quick `🔀 查看 Diff` / `↩️ 撤回` / `✨ 预览` buttons on timeline cards, and bidirectional SSE sync with `tray_host.py`.

## [v1.1.0] - 2026-12-06

### Highlights
Product-grade UX, stability, and research/office expansion co-engineered for daily heavy workflows — adding a **Native Windows System Tray Resident Assistant (`tray_host.py`)**, a **Live Background Job Console & Path Quick-Actions** inside the HUD/PiP, **Zero-Extra-Dependency Native `.docx` & `.xlsx` Generation (`write_document`)**, **SSRF-Pinned Streaming File Downloads (`http_download`)**, **Full-Resolution Subfigure Cropping (`view_image(crop_box=...)`)**, and **Turnkey Keycloak Realm Bootstrap & One-Command Diagnostics (`manage.ps1 doctor/logs/tray/autostart`)**, expanding the local toolkit from **36 to 38 tools**.

### Added
- **Windows System Tray Resident Assistant (`tray_host.py`, `manage.ps1 tray`)**:
  - Singleton zero-extra-dependency Win32 tray icon (`Shell_NotifyIconW`, `pythonw.exe` windowless launch) with dynamic green/yellow/red status badges.
  - Left-click opens the Live HUD; right-click Chinese menu controls HUD, Auto/Locked conversation routing, MCP hot-reload, full stack start/stop, `doctor` diagnostics, logs folder, balloon notification toggle, logon autostart toggle, and clean exit.
  - Real-time SSE listener (`/events`) pushes Windows desktop notifications when background jobs finish/fail or long/errored tool turns complete.
- **2 New Research & Office Tools + Vision Upgrade (36 → 38 Tools)**:
  - `write_document(path, title="", blocks=None, sheets=None, overwrite=False)`: Pure-Python OpenXML generator producing native Microsoft Word `.docx` (title, Heading 1–3, paragraphs, bullets, bordered tables, and embedded PNG/JPEG figures) and multi-sheet Excel `.xlsx` (styled bold headers, `=SUM/...` formulas with auto-recalc on open, `freeze_header`, `auto_filter`, and East-Asian column auto-width).
  - `http_download(url, destination_path, overwrite=False, max_mb=50, timeout_seconds=60, headers=None)`: System-proxy aware, per-hop public-IP-pinned streaming downloader (up to 200 MiB) returning verified byte count and SHA-256.
  - `view_image(..., crop_box=[x, y, width, height])`: Crops dense scientific charts or multi-panel subfigures in original pixel coordinates before scaling to `max_dimension`.
  - **Smart Removable-Drive Shift Hints (`drive_files.py`)**: Detects unmounted drive letters in `all_drives` mode, scans mounted drives for matching relative paths (e.g., suggesting `E:\...` when `F:\...` moved), and blocks silent relative fallback writes when `default_root` is offline.
- **Interactive Live HUD & PiP Workbench Upgrades (`activity_monitor.py`, `power_jobs.py`)**:
  - **Live Background Job Console**: Streams real-time `stdout`/`stderr`, elapsed timer, exit code, and one-click `⏹ 终止任务` process-tree termination in both the main HUD and Always-on-Top PiP mini window.
  - **Per-Card Local Path Quick Actions**: One-click `📂 定位` (`explorer.exe /select,...`), `📄 打开` (`os.startfile`), and `📋 复制路径` on authorized file paths.
  - **Bidirectional Main ↔ PiP Sync & Alerts**: Synchronizes conversation selection, filters, and search between main window and PiP; adds optional `🔔` WebAudio completion/error chime, dynamic running/error page title count, and distinct red `最近异常：` card styling.
- **Turnkey Keycloak Bootstrap & Ops CLI (`scripts/init-config.ps1`, `manage.ps1`)**:
  - `.\scripts\init-config.ps1 -PublicUrl "https://mcp.yourdomain.com" -BootstrapIdentity` generates `config.json`, `file-scope.json`, cryptographic client secrets, `.private/identity-client.json`, `.private/owner-login.txt`, and ready-to-import `.private/gemini-realm.json` from `scripts/keycloak-realm-gemini.template.json`.
  - Added `.\manage.ps1 doctor`, `.\manage.ps1 logs [-Tail N] [-Follow]`, `.\manage.ps1 tray`, and `.\manage.ps1 autostart status|install|uninstall`.

### Security & Stability Fixes
- **Cancellation & SSE Hardening (`server.py`, `activity_monitor.py`)**: Caught `BaseException` (including `asyncio.CancelledError` on client disconnect/cancel) so HUD cards never stay stuck in `running`; added graceful shutdown (`close()`) and automatic `event: resync` recovery on SSE queue overflow.
- **Loopback HUD CSRF Protection (`activity_monitor.py`)**: Enforced loopback `Host`, `Origin`, and per-instance `X-HUD-Token` (`.private/hud.token`) validation on all `POST /api/*` endpoints so external websites opened in the user's browser cannot forge cross-site requests to `127.0.0.1:17662`.
- **Disk-Full Safe Multi-File Rollback (`power_files.py`)**: Replaced copy-based rollback in `apply_edits` with pre-created sibling staging files + atomic `os.replace` swaps, guaranteeing byte-exact multi-file rollback even under mid-flight errors.
- **Bounded Streaming Output & Log Rotation (`drive_files.py`, `manage.ps1`, `start-identity.ps1`)**: Prevented `run_command` memory spikes on noisy child processes via bounded streaming capture; added `.1`–`.3` startup log rotation, 10 MiB → 2 MiB runtime log truncation, natural version sorting (`jdk-21.0.10` > `jdk-21.0.2`), and graceful termination before `taskkill /F`.

## [v1.0.0] - 2026-12-03

### Highlights
First public open-source release of **gemini-local-mcp** — bringing a full-stack, Antigravity/Cursor-grade local Windows agent workflow and an Always-on-Top Multi-Conversation Execution HUD to **Google Gemini Connected Apps** (`Gemini.exe` Desktop, Web, and Mobile).

### Added
- **Standards-Compliant OAuth 2.1 + MCP Gateway (`server.py`, `connected_app_oauth.py`)**:
  - Streamable HTTP MCP endpoint (`/mcp`) paired with single-user local Keycloak OAuth 2.1 + PKCE authentication and Cloudflare Tunnel ingress.
  - Supports `client_secret_basic`, Google Account Linking `client_secret_post`, Dynamic Client Registration (DCR), encrypted Fernet OAuth state storage, and smooth browser callback handoff.
- **36 Full-Stack Local Windows Tools (`drive_files.py`, `power_*.py`)**:
  - **11 Code, File & Git Read-Only Tools**: `list_directory`, `directory_tree`, `search_names`, `search_text`, `file_info`, `file_outline`, `read_text`, `read_files_batch`, `read_file_chunk`, `compare_files`, `git_status_diff`.
  - **2 Native Office/PDF & SQLite Read-Only Tools**: `read_document` (`.docx`, `.xlsx`, `.csv`, `.tsv`, `.pptx`, `.pdf`) and `query_sqlite` (read-only URI + SQLite authorizer).
  - **4 Multimodal Vision, Screen & Clipboard Tools**: `view_image` (disk images + embedded Office/ZIP media), `capture_screen` (DPI-aware multi-monitor & window-title capture), `read_clipboard` (text, file drops, and `Win+Shift+S` screenshots), `write_clipboard`.
  - **10 Surgical Editing & Safe Archive Tools**: `edit_text`, `apply_edits` (atomic multi-file edits up to 15 files with rollback), `write_text`, `write_file_chunk`, `create_directory`, `copy_path`, `move_path`, `recycle_path`, `inspect_archive`, `manage_archive` (Zip-Slip & link hardened).
  - **6 Terminal, Background Job & Diagnostics Tools**: `run_local_task`, `run_command`, `background_job_control` + `background_job_status` (Windows Job Object process-tree runner), `system_diagnostics`, `inspect_processes_ports`.
  - **3 Safe Web Fetch & Persistent Memory Tools**: `http_fetch` (system-proxy aware, per-hop IP-pinned SSRF protection), `memory_read`, `memory_write`.
- **Product-Grade Live Multi-Conversation Workbench & PiP HUD (`activity_monitor.py`)**:
  - Loopback-only (`127.0.0.1:17662`) real-time SSE dashboard with Chrome/Edge Document Picture-in-Picture Always-on-Top floating window parity.
  - Smart workspace/idle auto-clustering, manual conversation split/lock/rename/pin/merge/turn-move, Markdown report export, and automatic SSE reconnect state sync.
- **Defense-in-Depth Windows Security**:
  - Supports isolated single-folder (`./pilot`), multi-root allowlists, or dynamic `all_drives` mode with system/credential denylists.
  - Blocks NTFS reparse points (symlinks/junctions), NTFS 8.3 short-path alias bypasses, UNC paths, Zip-Slip extraction, malicious `.git/config` `[include]`/`[filter]` hooks, and private/loopback SSRF targets.
- **Turnkey Tooling & Gemini Skill (`manage.ps1`, `scripts/init-config.ps1`, `gemini-skill/`)**:
  - Compatible with both Windows PowerShell 5.1 and PowerShell 7.
  - Ready-to-upload `gemini-skill/` (`SKILL.md` + `TOOLS-CHEATSHEET.md`) for Gemini Skills.
