# gemini-local-mcp

[![Release](https://img.shields.io/github/v/release/myklovenyzforever/gemini-local-mcp?label=Release)](https://github.com/myklovenyzforever/gemini-local-mcp/releases)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011%20(x64)-0078D6)](./README.en.md#supported-systems--clients)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB)](./requirements.txt)
[![Tools](https://img.shields.io/badge/MCP%20Tools-38%20(23%20Read--Only)-2ECC71)](./gemini-skill/TOOLS-CHEATSHEET.md)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue)](./LICENSE)

[中文说明](./README.md) | [English README](./README.en.md) | [Changelog](./CHANGELOG.md) | [38-Tool Cheatsheet](./gemini-skill/TOOLS-CHEATSHEET.md)

> **Disclaimer**: This is an independent, unofficial open-source project built on Google's publicly documented **Gemini Connected Apps Model Context Protocol (MCP)** and **OAuth 2.1** specifications. It is not affiliated with or endorsed by Google.

Bring a full-stack **Antigravity / Cursor-class local Windows agent workflow** to **Google Gemini Desktop (`Gemini.exe`), Gemini Web, and Gemini Mobile** — keeping your source code, native Word/Excel generation & Office/PDF reading, local & subfigure-cropped figure vision, dual-monitor screenshots, clipboard, SSRF-safe downloads, background jobs, and terminal execution strictly on your own Windows PC, paired with a **real-time Always-on-Top Picture-in-Picture (PiP) Execution HUD** and a **native Windows System Tray Resident Assistant (`tray_host.py`)**.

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

### 3. Optional Host Tools
- **Git for Windows (`git.exe`)**: Required only when using `git_status_diff` (auto-detected from `PATH` or `Program Files\Git`).
- **Built-in Windows Components (No install needed)**: `.NET System.Drawing` / `System.Windows.Forms` (screenshots, image scaling & clipboard), `System32\curl.exe`, `netstat.exe`, `tasklist.exe`.

---

## 38 Full-Stack Local Tools Overview

| Category | Count | Tools |
| :--- | :---: | :--- |
| **Code, File & Git Exploration (`readOnlyHint: true`)** | 11 | `list_directory`, `directory_tree`, `search_names`, `search_text`, `file_info`, `file_outline`, `read_text`, `read_files_batch`, `read_file_chunk`, `compare_files`, `git_status_diff` |
| **Native Office/PDF Read-Write & SQLite** | 3 | `read_document` (`.docx`, `.xlsx`, `.csv`, `.tsv`, `.pptx`, `.pdf`), `write_document` (zero-extra-dep `.docx` with tables/images & `.xlsx` with formulas/freeze/filter), `query_sqlite` (strictly read-only URI + SQLite authorizer) |
| **Multimodal Vision, Screen & Clipboard** | 4 | `view_image` (local images + embedded `.docx/.pptx/.zip` media + `crop_box` subfigure zoom), `capture_screen` (multi-monitor or window title), `read_clipboard` (text, files, or `Win+Shift+S` image), `write_clipboard` |
| **Surgical Editing & Safe Archives** | 10 | `edit_text`, `apply_edits` (atomic up to 15 files with disk-full-safe rollback), `write_text`, `write_file_chunk`, `create_directory`, `copy_path`, `move_path`, `recycle_path`, `inspect_archive`, `manage_archive` |
| **Terminal, Background Jobs & System Diagnostics** | 6 | `run_local_task`, `run_command`, `background_job_control`, `background_job_status`, `system_diagnostics`, `inspect_processes_ports` |
| **Safe Web Fetch, Streaming Download & Memory** | 4 | `http_fetch`, `http_download` (system-proxy aware, per-hop IP-pinned SSRF protection up to 200 MiB + SHA-256), `memory_read`, `memory_write` |

---

## Quick Start

```powershell
git clone https://github.com/myklovenyzforever/gemini-local-mcp.git
cd gemini-local-mcp

python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt

# Initialize config.json, safe starter file-scope.json (./pilot), and turnkey Keycloak realm/secret files
.\scripts\init-config.ps1 -PublicUrl "https://mcp.yourdomain.com" -BootstrapIdentity

# Run full offline unit & integration verification (all 38 tools + security + HUD)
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

> **Tip**: Whenever server tools are added or updated, visit [Gemini Developer Mode](https://gemini.google.com/devmode) → **Tool schemas** → click **Sync schema**, and drag the unpacked [`gemini-skill`](./gemini-skill) folder directly into Gemini's **Skills** UI (do not zip it). See the [Chinese README](./README.md) for detailed Cloudflare Tunnel ingress rules, `.private/` credential setup, and Windows logon auto-start registration.

## License

Licensed under the [Apache License 2.0](./LICENSE).
