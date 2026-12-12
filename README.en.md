# gemini-local-mcp

[![Release](https://img.shields.io/github/v/release/myklovenyzforever/gemini-local-mcp?label=Release)](https://github.com/myklovenyzforever/gemini-local-mcp/releases)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011%20(x64)-0078D6)](./README.en.md#supported-systems--clients)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB)](./requirements.txt)
[![Tools](https://img.shields.io/badge/MCP%20Tools-53%20%2F%2054%20(31%20Read--Only)-2ECC71)](./gemini-skill/TOOLS-CHEATSHEET.md)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue)](./LICENSE)

[中文说明](./README.md) | [English README](./README.en.md) | [Changelog](./CHANGELOG.md) | [54-Tool Cheatsheet](./gemini-skill/TOOLS-CHEATSHEET.md)

> **Disclaimer**: This is an independent, unofficial open-source project built on Google's publicly documented **Gemini Connected Apps Model Context Protocol (MCP)** and **OAuth 2.1** specifications. It is not affiliated with or endorsed by Google.

Bring an **Antigravity Desktop-parity local Windows workbench** to **Google Gemini Desktop (`Gemini.exe`), Gemini Web, and Gemini Mobile** — featuring **Win32 automatic `3:1` dual-window magnetic companion docking whenever `Gemini.exe` opens (with a pinned `25%–80%` bounded ratio slider and multi-monitor anchoring), an Antigravity (AGY) Obsidian-Graphite / Alabaster precision IDE workbench (built-in File Explorer & Quick Editor, PowerShell Console, and Per-Conversation Prompt Composer), automatic Shadow Checkpoints & visual Side-by-Side Diff revert, a sandboxed Deliverable & lock-free Office PDF Live Preview drawer, zero-extra-dependency Word/Excel/16:9 PowerPoint `.pptx` generation, `ripgrep`-accelerated streaming search & code intelligence, single-confirmation staged change plans & concurrent checks, a zero-Playwright native Edge/Chrome CDP browser agent with local SOCKS5 account isolation, local `Codex` / `StepCode` multi-model subagents (with hook-isolated `git worktree`), opt-in Win32 UI Automation, dynamic tool profiles, and an auto-detected Origin / Aspen Plus scientific connector**, paired with an **Always-on-Top PiP step checklist and 32-bit transparent supersampled Sparkle System Tray assistant (`tray_host.py`)**.

---

## What's New in v2.2 — Antigravity (AGY) UI Redesign, Deep Security Hardening & Full-Stack Stabilization

- **Antigravity (AGY) Precision IDE Redesign (`hud_assets/`)**: Modular HTML/CSS/JS workbench styled in **AGY Obsidian-Graphite Dark** (`#0D0F14` / `#161A23`) and **AGY Alabaster Light** (`#F6F7FA` / `#FFFFFF`) with mounted top `--aura` glow, sharp `6px/8px` IDE radii, `JetBrains Mono` / `Cascadia Code` tabular metrics, keyed zero-jitter DOM reconciliation (`syncKeyed` + rAF), native DWM Dark/Light titlebar sync, immediate first-open Checkpoint Diff rendering, and self-healing SSE cookie refresh across MCP restarts.
- **Deep Security, Handle & Worktree Isolation (`protected_windows.py`, `browser_policy.py`, `drive_files.py`, `power_subagents.py`)**: Local SOCKS5 browser policy proxy blocking protected account origins and control ports across redirects/iframes; UIA desktop control disabled by default with pre-UIA ownership filtering and protected-window screenshot masking; NTFS ancestor directory handle pinning (`FILE_READ_ATTRIBUTES | FILE_TRAVERSE`) + unified `open_checked()` reads + pre-replace state verification; empty `core.hooksPath` isolation for `worktree_code` subagents; and `32 MiB / 200 files` tree-snapshot memory budgets.
- **Reliable Streaming, Previews & Decoupled Ops (`power_documents.py`, `power_artifacts.py`, `manage.ps1`, `service_logs.py`, `connected_app_oauth.py`)**: Non-stalling CSV/XLSX/PDF pagination cursors, lock-free single-flight Office previews with explicit `force` refresh, safe same-directory HTML asset inlining under strict CSP, decoupled 3-subsystem `manage.ps1` startup with Windows Job Object + lock-safe log rotation (`service_logs.py`), RFC 7009 `/revoke` compatibility, and **65 new specialized regression tests** (`verify_wave1.py`–`verify_wave5_frontend.py` + `verify_hud_ui.js`).

---

## Supported Systems & Clients

### 1. Server Host OS (Windows-Native Only)
| Dimension | Supported Versions | Notes |
| :--- | :--- | :--- |
| **Operating System** | **Windows 10 (21H2 / Build 19044+)**<br>**Windows 11 (22H2 / 23H2 / 24H2+)** | **64-bit (x64) Windows only**. Deeply integrates with Win32 reparse-point & NTFS 8.3 short-path checks, Windows Job Objects (`win32job`), Windows Recycle Bin (`Send2Trash`), Windows Registry (`winreg`), and `.NET` DPI-aware screen/clipboard APIs. **Linux, macOS, and WSL are not supported as the server host.** |
| **Shell** | **Windows PowerShell 5.1** or **PowerShell 7 (`pwsh`)** | PowerShell 5.1 ships built-in with Windows 10/11. All scripts and UTF-8 command runners support both 5.1 and 7+. |

### 2. Supported Clients & Browsers
| Client | Supported | Notes |
| :--- | :--- | :--- |
| **Gemini Clients** | **Gemini Desktop (`Gemini.exe`)**<br>**Gemini Web (`gemini.google.com`)**<br>**Gemini Mobile App (iOS / Android)** | Requires a Google account tier with **Gemini Connected Apps (Custom MCP)** enabled. Once linked, you can control your Windows PC from desktop, web, or mobile. |
| **Live HUD & Always-on-Top PiP** | **Microsoft Edge 116+** (built into Win10/11)<br>**Google Chrome 116+** | Standard loopback web workbench (`http://127.0.0.1:17662`) works in any modern browser; the Always-on-Top floating mini window uses Chromium's `Document Picture-in-Picture API`. |

---

## Dependencies & Prerequisites

### 1. Core External Runtimes
| Dependency | Version | Location / Setup | Purpose |
| :--- | :--- | :--- | :--- |
| **Python** | **`3.12+` (x64)** | System `PATH` | **Minimum Python 3.12** (uses Python 3.12 `Path` & `shutil.rmtree(..., onexc=...)` stdlib APIs). Python 3.12 or 3.13 recommended. |
| **Java Runtime (JRE/JDK)** | **`21+` (x64)** | `bin/jdk-*/` (or `JAVA_HOME` / `PATH`) | Runs the local single-user Keycloak OAuth 2.1 server. |
| **Keycloak** | **`26.x+`** | `bin/keycloak-*/` (`bin/kc.bat`) | Local single-user OAuth 2.1 + PKCE identity provider on `127.0.0.1:17661`. |
| **cloudflared** | Latest stable | `bin/cloudflared.exe` | [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) daemon exposing HTTPS without opening router ports. |
| **Cloudflare Domain** | Any active zone | Cloudflare Dashboard (Free plan works) | Public HTTPS hostname (e.g., `https://mcp.yourdomain.com`) routed to your tunnel. |

### 2. Python Packages ([`requirements.txt`](./requirements.txt))
| Package | Version | Required? | Purpose |
| :--- | :--- | :---: | :--- |
| `fastmcp` | `==4.2.5` | Yes | MCP Streamable HTTP server, tool dispatch, and OAuth proxy framework. |
| `cryptography` | `>=44.0.0` | Yes | Fernet encryption for local OAuth client & token state in `.private/oauth-state`. |
| `httpx2` | `>=2.16.0` | Yes | SSRF-hardened `http_fetch` client and local/public OAuth verification suites. |
| `Send2Trash` | `==2.2.0` | Yes | Moves files safely to the Windows Recycle Bin (`recycle_path`). |
| `pywin32` | `>=311` | Yes (Win32) | Windows Job Object process-tree management (`background_job_control`) & Win32 APIs. |
| `pypdf` | `>=5.0.0` | Recommended | Enables `.pdf` outline & page-text extraction in `read_document` (degrades gracefully if omitted). |

### 3. Optional Host Tools (Auto-Detected with Graceful Fallback)
- **`ripgrep` (`rg.exe`)**: Accelerates `search_text` and `code_intel` ~100× when on `PATH` (falls back automatically to pure Python).
- **Git for Windows (`git.exe`)**: Powers `git_status_diff` and isolated `subagent_dispatch(mode="worktree_code")` worktrees.
- **Microsoft Edge or Google Chrome**: Ships built-in on Windows 10/11 and powers `browser_inspect` / `browser_act` over native CDP without Playwright.
- **Microsoft Office (Word / Excel / PowerPoint)**: Powers high-fidelity `.pdf` export (`office_export`) and HUD Office PDF previews (falls back to offline structural HTML when Office is absent).
- **Codex CLI (`codex.exe`), StepCode CLI (`step.exe`), `ruff`, `pyright`, `tsc`**: Used on demand by `subagent_dispatch` and `code_intel(action="diagnostics")`.
- **OriginLab Origin / Aspen Plus**: Auto-detected via `HKCR` to expose the 54th tool `science_connector` on engineering PCs while staying hidden on generic setups.
- **Built-in Windows Components (No install needed)**: `.NET System.Drawing` / `System.Windows.Forms` / `UIAutomationClient` (screenshots, subfigure cropping, clipboard, and `desktop_inspect`/`desktop_act` UI Automation), `System32\curl.exe`, `netstat.exe`, `tasklist.exe`.

---

## 53 / 54 Full-Stack Local Tools Overview

Registered totals (read-only hints in parentheses) are `all` 53 (31), `lean_coding` 14 (8), `coding` 43 (26), `office_research` 31 (18), and `automation` 29 (19). On supported hosts `science_connector` adds one tool to the all and office profiles.

`lean_coding` exposes exactly 14 core tools (8 read-only) for code discovery, review, batch edits, plan application, checks, and rollback; the other four profile totals are unchanged. Both `apply_edits` and `apply_change_plan` accept `verify_commands`, `verify_shell`, `verify_timeout_sec`, and `rollback_on_verify_failure`: dangerous commands and out-of-scope working directories are rejected before any write, dry runs skip execution, and failed verification can either retain changes with logs or fully restore them.

The HUD top bar, file toolbar, and tray can instantly (0 ms) narrow the live scope to a baseline-authorized directory or clear the lock. `mcp://workspace/status` is read-only and reports `active_workspace` and `narrowed`; no MCP tool allows an LLM to change the workspace sandbox.

| Category | Count | Tools |
| :--- | :---: | :--- |
| **Task Progress, Shadow Checkpoints & Change Plans** | 6 | `task_progress`, `checkpoint_inspect`, `checkpoint_revert`, `plan_changes`, `apply_change_plan`, `run_checks` |
| **Code Search, Code Intelligence & Git (`readOnlyHint: true`)** | 12 | `list_directory`, `directory_tree`, `search_names`, `search_text` (`rg`-accelerated), `code_intel` (`definition` / `references` / `diagnostics`), `file_info`, `file_outline`, `read_text`, `read_files_batch`, `read_file_chunk`, `compare_files`, `git_status_diff` |
| **Live Deliverables, Native Office/PDF/PPTX & Science** | 5 (+1 opt) | `artifact_inspect` (live HUD preview), `read_document` (`.docx`, `.xlsx`, `.csv`, `.tsv`, `.pptx`, `.pdf`), `write_document` (native `.docx`, `.xlsx`, and **16:9 `.pptx`**), `office_export` (COM -> `.pdf`), `query_sqlite`; plus auto-detected `science_connector` (Origin / Aspen Plus) |
| **Native CDP Browser Agent & Multimodal Vision** | 6 | `browser_inspect` (`open_snapshot` / `console_network` / `screenshot`), `browser_act` (`click` / `type` / `press` / `select` / `scroll`), `view_image` (`crop_box` support), `capture_screen`, `read_clipboard`, `write_clipboard` |
| **Multi-Model Subagents & Guarded Win32 UIA** | 4 | `subagent_dispatch` (`codex` / `stepcode` with `ask`, `review`, `worktree_code`, `review_worktree`, `apply_worktree`, `discard_worktree`), `subagent_status`, `desktop_inspect`, `desktop_act` (with Tray/HUD kill-switch) |
| **Surgical Editing & Safe Archives** | 10 | `edit_text`, `apply_edits`, `write_text`, `write_file_chunk`, `create_directory`, `copy_path`, `move_path`, `recycle_path`, `inspect_archive`, `manage_archive` |
| **Terminal, Background Jobs, Network & Memory** | 10 | `run_local_task`, `run_command`, `background_job_control`, `background_job_status`, `system_diagnostics`, `inspect_processes_ports`, `http_fetch`, `http_download`, `memory_read`, `memory_write` |

---

## Quick Start

```powershell
git clone https://github.com/myklovenyzforever/gemini-local-mcp.git
cd gemini-local-mcp

python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt

# Initialize config.json, safe starter file-scope.json (./pilot), and turnkey Keycloak realm/secret files
.\scripts\init-config.ps1 -PublicUrl "https://mcp.yourdomain.com" -BootstrapIdentity

# Run full offline unit & integration verification (all 53/54 tools + checkpoints + browser + security + 3-column HUD)
.\.venv\Scripts\python.exe .\verify_local.py
```

Manage the local stack (compatible with Windows PowerShell 5.1 and PowerShell 7):

```powershell
.\manage.ps1 start               # Start Keycloak, MCP server, Cloudflare Tunnel, and System Tray assistant
.\manage.ps1 tray                # Launch the native Windows System Tray icon standalone
.\manage.ps1 doctor              # Run end-to-end configuration, binary, port, and public health diagnostics
.\manage.ps1 status              # Check PIDs, ports, tunnel connections, HUD, and tray status
.\manage.ps1 monitor             # Open the Live HUD window (click Pin PiP for Always-on-Top)
.\manage.ps1 logs -Tail 80       # Inspect aggregated service logs (-Follow supported)
.\manage.ps1 restart mcp         # Hot-reload MCP server without dropping the tunnel
.\manage.ps1 autostart install   # Register Windows logon auto-start task (status / install / uninstall)
.\manage.ps1 stop                # Gracefully stop all services and tray
```

> **Security note**: Start with the default [`file-scope.example.json`](./file-scope.example.json) (`./pilot` only). `run_command` and `background_job_control` run under your Windows user account; `protected_mode` command pattern checks are a **best-effort anti-accident guardrail**, not an OS-level kernel sandbox. Never share or commit `.private/`.

> **Tip**: Whenever server tools are added or updated, visit [Gemini Developer Mode](https://gemini.google.com/devmode) → **Tool schemas** → click **Sync schema**, and drag the unpacked [`gemini-skill`](./gemini-skill) folder directly into Gemini's **Skills** UI (do not zip it). See the [Chinese README](./README.md) for detailed Cloudflare Tunnel ingress rules, `.private/` credential setup, and Windows logon auto-start registration.

## License

Licensed under the [Apache License 2.0](./LICENSE).
