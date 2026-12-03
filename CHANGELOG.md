# Changelog

All notable changes to `gemini-local-mcp` are documented in this file.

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
