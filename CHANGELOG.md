# Changelog

All notable changes to `gemini-local-mcp` are documented in this file.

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
