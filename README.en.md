# gemini-local-mcp

[中文说明](./README.md) | [English README](./README.en.md)

> **Disclaimer**: This is an independent, unofficial open-source project built on Google's publicly documented **Gemini Connected Apps Model Context Protocol (MCP)** and **OAuth 2.1** specifications. It is not affiliated with or endorsed by Google.

Bring an **Antigravity / Cursor-class local Windows agent workflow** to **Google Gemini Desktop (`Gemini.exe`), Gemini Web, and Gemini Mobile** — keeping your source code, files, and command execution strictly on your own Windows PC, paired with a **real-time Always-on-Top Picture-in-Picture (PiP) Execution HUD** organized by conversation and turn.

---

## Key Features

- **100% Standards-Compliant Integration**: Built on FastMCP (Streamable HTTP) + single-user local Keycloak (OAuth 2.1 + PKCE) + Cloudflare Tunnel HTTPS ingress. Supports both `client_secret_basic` and Google Account Linking form-post token exchange with zero cookie scraping or private API hacks.
- **19 Antigravity-Grade Local Tools**:
  - **9 Read-Only Exploration Tools (`readOnlyHint: true`)**: `directory_tree`, `search_text` (regex/literal content grep), `search_names`, `file_outline` (AST/regex symbol line ranges), `read_text` (1-based line slicing up to 256 KiB), `read_files_batch` (up to 12 slices in 1 call), `list_directory`, `file_info`, and `read_file_chunk`.
  - **8 Surgical & Multi-File Atomic Edit Tools**: `edit_text` (multi-hunk surgical replacement preserving CRLF/LF + unified diff), `apply_edits` (atomic multi-file edit/create up to 15 files with full rollback on validation failure — collapsing N confirmation prompts into 1), `write_text`, `write_file_chunk`, `create_directory`, `copy_path`, `move_path` (including cross-drive moves), and `recycle_path` (Windows Recycle Bin).
  - **2 Local Execution Tools**: `run_local_task` (preset safe checks) + `run_command` (UTF-8 PowerShell / `cmd` with process-tree timeout cleanup).
- **Product-Grade Live Execution Workbench & Always-on-Top PiP HUD (`127.0.0.1:17662`)**:
  - Solves Gemini Desktop's opaque multi-tool spinner by streaming real-time tool progress over SSE strictly on loopback (`127.0.0.1:17662`, never exposed publicly);
  - Full interactive parity inside Chrome/Edge **Document Picture-in-Picture Always-on-Top mini window**;
  - **Conversation-level classification & controls**: automatic separation of system health checks, smart workspace/idle clustering, one-click `+ New Conversation` split, `Lock to Current Conversation`, inline rename, pin, merge, single-turn move, Markdown summary export, and atomic disk persistence.
- **Defense-in-Depth File Scope**:
  - Choose between an isolated starter folder (`./pilot`), explicit multi-folder allowlists, or dynamic `all_drives` mode with automatic denylisting of `GeminiLocalMcp`, `C:\Windows`, `Program Files`, `.ssh`, and browser `User Data`;
  - Blocks NTFS symlinks/junctions (reparse points), UNC paths, and destructive operations on parent folders containing protected directories.
- **Ready-to-Upload Gemini Skill Folder**: Includes [`gemini-skill/`](./gemini-skill) (`SKILL.md` + `TOOLS-CHEATSHEET.md`) ready to drag-and-drop directly into Gemini's **Skills** UI.

---

## Quick Start

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt

# Initialize config.json and safe starter file-scope.json (./pilot)
.\scripts\init-config.ps1 -PublicUrl "https://mcp.yourdomain.com"

# Run full offline unit & integration verification (19 tools + security + multi-conversation HUD)
.\.venv\Scripts\python.exe .\verify_local.py
```

Manage the local stack (compatible with both Windows PowerShell 5.1 and PowerShell 7):

```powershell
.\manage.ps1 start           # Start Keycloak, MCP server, and Cloudflare Tunnel in background
.\manage.ps1 status          # Check PIDs, ports, tunnel connections, and HUD status
.\manage.ps1 monitor         # Launch the compact Live HUD window (click Pin PiP for Always-on-Top)
.\manage.ps1 restart mcp     # Hot-reload MCP server without dropping the tunnel
.\manage.ps1 stop            # Gracefully stop all services
```

See the [Chinese README](./README.md) for detailed Cloudflare Tunnel ingress rules, `.private/` credential setup, Windows logon auto-start registration, and Gemini Connected Apps + Skills setup steps.

## License

Licensed under the [Apache License 2.0](./LICENSE).
