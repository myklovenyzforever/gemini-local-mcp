# gemini-local-mcp

[![Release](https://img.shields.io/github/v/release/myklovenyzforever/gemini-local-mcp?label=Release)](https://github.com/myklovenyzforever/gemini-local-mcp/releases)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011%20(x64)-0078D6)](./README.md#支持的系统与客户端)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB)](./requirements.txt)
[![Tools](https://img.shields.io/badge/MCP%20Tools-38%20(23%20Read--Only)-2ECC71)](./gemini-skill/TOOLS-CHEATSHEET.md)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue)](./LICENSE)

[中文说明](./README.md) | [English README](./README.en.md) | [更新日志 (CHANGELOG)](./CHANGELOG.md) | [38 项工具速查表](./gemini-skill/TOOLS-CHEATSHEET.md)

> **非官方开源项目声明（Disclaimer）**：本项目为社区独立开源工具，基于 Google 官方公开的 **Gemini Connected Apps Model Context Protocol (MCP)** 与 **OAuth 2.1** 标准构建，与 Google 官方无隶属或背书关系。

让 **Google Gemini 桌面端（`Gemini.exe`）/ 网页版 / 手机 App** 拥有媲美 **Antigravity / Cursor** 的全栈本地 Windows 工程与科研办公体验——**代码读写、Word/Excel 原生生成与 PDF/PPT 解析、本地图片与论文子图局部裁剪视觉核查、双屏截屏、剪贴板截图读取、公开文件流式下载、后台长耗时任务、Git/SQLite/压缩包管理**全部留在你自己的 Windows 电脑本地完成，并配备**支持一键置顶画中画（PiP）、多对话归类、后台流式控制台与 Windows 右下角系统托盘管家的本地实时中文执行工作台**。

---

## 目录
- [核心特性](#核心特性)
- [支持的系统与客户端](#支持的系统与客户端)
- [环境与依赖说明（必选与可选）](#环境与依赖说明必选与可选)
- [架构概览](#架构概览)
- [38 项内置工具一览](#38-项内置工具一览)
- [快速开始](#快速开始)
- [本地自检与端到端验证](#本地自检与端到端验证)
- [常见问题与安全提示](#常见问题与安全提示)

---

## 核心特性

- **100% 官方标准合规接入**：基于 FastMCP（Streamable HTTP）+ 本机单用户 Keycloak（OAuth 2.1 + PKCE）+ Cloudflare Tunnel HTTPS 转发，同时兼容动态客户端注册（DCR）、`client_secret_basic` 与 Google Account Linking 表单鉴权，零抓包、零逆向、零封号风险。
- **38 项全栈 Windows 原生工具（其中 23 项为免打扰只读工具）**：覆盖代码探索、跨文件原子修改、Word/Excel 原生读写与 PPT/PDF 直读、支持原图局部裁剪的多模态看图与双屏截屏、剪贴板交互、免弹窗 Git 与 SQLite、Windows 作业级后台任务、端口排查、防 SSRF 网页抓取与流式文件下载及跨对话持久记忆。
- **产品级本地实时工作台、置顶悬浮窗 & Windows 系统托盘管家（`127.0.0.1:17662`）**：
  - 彻底解决 Gemini Desktop 多步调用工具期间“黑盒转圈看不见进度”的痛点；
  - 物理绑定 `127.0.0.1` 本地回环并内置 `Origin`/`Host`/`X-HUD-Token` 防跨站请求保护，绝不通过公网隧道暴露；
  - 支持 Edge / Chrome **Document Picture-in-Picture 一键置顶悬浮小窗**，主窗口与悬浮窗视图双向同步，内置**后台长任务实时流式日志与一键终止面板**、文件路径快捷定位/打开按钮及可选完成提示音；
  - 配备原生零依赖 **Windows 系统托盘常驻助手（`tray_host.py`）**，支持绿/黄/红动态状态图标、右键中文快捷运维菜单与后台任务完成/报错桌面气泡通知；
  - 支持**按对话自动/手动归类**（自动隔离系统自检、按项目目录与时间自动分流、`➕ 新对话`、`🔒 锁定当前对话`、重命名、置顶、合并对话、单轮迁移、一键复制 Markdown 摘要）。
- **纵深防御本地安全模型**：
  - 支持最小单目录沙箱（默认 `./pilot`）、多目录白名单，或动态全盘模式（`all_drives` + 系统/密钥目录黑名单）；
  - 强制屏蔽 MCP 自身运行与 `.private` 凭据目录，拦截 NTFS 重解析点（符号链接/目录联接）、NTFS 8.3 短路径别名绕过、UNC 路径、压缩包 Zip-Slip 路径穿越、恶意 `.git/config` 外部钩子及本机/内网 SSRF 请求。

---

## 支持的系统与客户端

### 1. 服务端运行系统（仅限 Windows 原生环境）
| 环境维度 | 支持范围 | 说明 |
| :--- | :--- | :--- |
| **操作系统** | **Windows 10（21H2 / Build 19044+）**<br>**Windows 11（22H2 / 23H2 / 24H2+）** | 仅支持 **64 位（x64）Windows**。服务端深度依赖 Win32 API、NTFS 重解析点与短路径校验、Windows Job Object 内核进程树管理、Windows 回收站及 `.NET` 桌面截图/剪贴板接口，**不支持在 Linux / macOS / WSL 内直接运行服务端**。 |
| **系统终端** | **Windows PowerShell 5.1** 或 **PowerShell 7 (`pwsh`)** | Windows 10/11 开箱自带 PowerShell 5.1，`manage.ps1` 与内置终端工具已针对双版本做完整兼容与 UTF-8 防乱码处理。 |

### 2. 支持连接的客户端与浏览器
| 客户端类型 | 支持情况 | 说明 |
| :--- | :--- | :--- |
| **Gemini 客户端** | **Gemini Desktop（`Gemini.exe`）**<br>**Gemini 网页版（`gemini.google.com`）**<br>**Gemini 手机 App（iOS / Android）** | 只要客户端登录的 Google 账号支持 **Connected Apps（关联应用 / 自定义 MCP）**，任意设备（含手机、Mac、平板）均可安全远程调用你这台 Windows 电脑上的本地工具。 |
| **实时看板置顶悬浮窗** | **Microsoft Edge 116+**（Win10/11 自带）<br>**Google Chrome 116+** | 普通网页工作台支持所有现代浏览器；右上角 **「📌 置顶悬浮窗」** 依赖 Chromium `Document Picture-in-Picture API`，推荐使用系统自带 Edge 或 Chrome。 |

---

## 环境与依赖说明（必选与可选）

### 1. 必选运行组件（Core Requirements）
| 组件名称 | 版本要求 | 放置位置 / 安装方式 | 作用说明 |
| :--- | :--- | :--- | :--- |
| **Python** | **`3.12+`（64 位）** | 系统安装并加入 `PATH` | **最低要求 Python 3.12**（使用了 3.12 标准库路径与异常处理特性），推荐 Python 3.12 或 3.13。 |
| **Java 运行时 (JRE/JDK)** | **`21+`（64 位）** | 解压至 `bin/jdk-*/`（或配置 `JAVA_HOME` / `PATH`） | 供本地单用户身份认证服务 Keycloak 运行（如 Eclipse Temurin JRE 21/25）。 |
| **Keycloak** | **`26.x+`** | 解压至 `bin/keycloak-*/`（含 `bin/kc.bat`） | 在本机 `127.0.0.1:17661` 提供标准 OAuth 2.1 + PKCE 登录授权，账号密码完全保存在本机。 |
| **cloudflared** | 最新稳定版 | 放入 `bin/cloudflared.exe` | [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) 客户端，免公网 IP、免开路由器端口建立加密 HTTPS 入口。 |
| **Cloudflare 域名** | 任意已托管域名 | Cloudflare 控制台（免费版即可） | 用于绑定一个自定义 HTTPS 子域名（如 `https://mcp.yourdomain.com`）供 Gemini 回调与连接。 |

### 2. Python 依赖包（已在 [`requirements.txt`](./requirements.txt) 中声明，一键自动安装）
| Python 包 | 版本约束 | 是否必选 | 作用说明 |
| :--- | :--- | :--- | :--- |
| `fastmcp` | `==4.2.5` | 必选 | MCP Streamable HTTP 协议服务端、工具调度与 OAuth 代理核心框架。 |
| `cryptography` | `>=44.0.0` | 必选 | 对 `.private/oauth-state` 中的本地客户端凭据与令牌状态进行 Fernet 对称加密。 |
| `httpx2` | `>=2.16.0` | 必选 | 支撑 `http_fetch` / `http_download` 安全抓取与流式下载，以及 `verify_local.py` / `verify_oauth.py` 联调自检。 |
| `Send2Trash` | `==2.2.0` | 必选 | 支撑 `recycle_path` 将文件安全移入 Windows 回收站而非直接物理抹除。 |
| `pywin32` | `>=311` | 必选（Windows） | 支撑 `background_job_control` 创建 Windows Job Object 托管后台子进程树及 Win32 路径检查。 |
| `pypdf` | `>=5.0.0` | 推荐（可选降级） | 支撑 `read_document` 提取 `.pdf` 目录书签与分页文本；若未安装，其余 37 项工具与 `.docx/.xlsx/.pptx` 读写仍可正常使用。 |

### 3. 按需可选系统工具（Optional Host Tools）
- **Git for Windows（`git.exe`）**：仅在调用 `git_status_diff` 工具时需要（自动从 `PATH`、`C:\Program Files\Git` 或 `D:\Program Files\Git` 探测）。
- **Windows 系统自带组件（无需单独安装）**：`.NET System.Drawing` / `System.Windows.Forms`（支撑 `capture_screen`、`view_image` 缩放与剪贴板图像读取）、`System32\curl.exe`、`netstat.exe`、`tasklist.exe`。

---

## 架构概览

```text
Gemini Desktop / Web / Mobile
        │  HTTPS + OAuth 2.1 (PKCE)
        ▼
Cloudflare Tunnel (bin/cloudflared.exe)
        │  仅转发至本机 127.0.0.1 回环端口
        ├──► 127.0.0.1:17661  Keycloak (单用户本地身份认证)
        └──► 127.0.0.1:17658  FastMCP Server (server.py + drive_files.py + power_*.py)
                                   │
                                   └──► 127.0.0.1:17662  Live Activity HUD (仅本机可见，支持置顶悬浮窗)
```

---

## 38 项内置工具一览

完整参数签名请查阅 [`gemini-skill/TOOLS-CHEATSHEET.md`](./gemini-skill/TOOLS-CHEATSHEET.md)：

| 能力分类 | 数量 | 包含工具 |
| :--- | :---: | :--- |
| **代码、文件与 Git 只读探索** | 11 | `list_directory`、`directory_tree`、`search_names`、`search_text`、`file_info`、`file_outline`、`read_text`、`read_files_batch`、`read_file_chunk`、`compare_files`、`git_status_diff` |
| **Office / PDF 原生读写与只读数据库** | 3 | `read_document`（`.docx` / `.xlsx` / `.csv` / `.tsv` / `.pptx` / `.pdf` 直读）、`write_document`（零额外依赖原生生成带表格/插图的 `.docx` 与带公式/筛选的 `.xlsx`）、`query_sqlite`（强制只读 SQLite） |
| **多模态看图、双屏截屏与剪贴板** | 4 | `view_image`（本地图片 + Word/PPT/ZIP 内嵌图 + `crop_box` 局部原图裁剪）、`capture_screen`（多屏/指定窗口截图）、`read_clipboard`（文字/文件/`Win+Shift+S` 截图）、`write_clipboard` |
| **精准编辑、文件管理与安全归档** | 10 | `edit_text`、`apply_edits`（最多 15 文件原子修改回滚）、`write_text`、`write_file_chunk`、`create_directory`、`copy_path`、`move_path`、`recycle_path`、`inspect_archive`、`manage_archive` |
| **终端、后台长任务与系统/端口诊断** | 6 | `run_local_task`、`run_command`、`background_job_control`、`background_job_status`、`system_diagnostics`、`inspect_processes_ports` |
| **安全网页抓取、流式下载与跨对话记忆** | 4 | `http_fetch`（自动识别系统代理 + 防 SSRF）、`http_download`（最大 200 MiB 公网文件流式下载 + SHA-256 校验）、`memory_read`、`memory_write` |

---

## 快速开始

### 1. 克隆仓库并安装 Python 依赖

```powershell
git clone https://github.com/myklovenyzforever/gemini-local-mcp.git
cd gemini-local-mcp

python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
```

> 若本机使用 `uv`，也可执行：`uv venv .venv --python 3.12` 后运行 `uv pip install --python .\.venv\Scripts\python.exe -r requirements.txt`。

### 2. 初始化本地配置与一键生成 Keycloak 身份模板

```powershell
# 一键生成 config.json、最小权限沙箱 file-scope.json（./pilot）以及随机强口令 Keycloak 导入模板
.\scripts\init-config.ps1 -PublicUrl "https://mcp.yourdomain.com" -BootstrapIdentity
```

> - 执行 `-BootstrapIdentity` 会自动在 `.private/` 下生成随机强密钥的 `identity-client.json`、`owner-login.txt` 与 `gemini-realm.json`（首次执行 `.\manage.ps1 start` 时，`start-identity.ps1` 会自动将该 Realm 导入 Keycloak，免去手动进后台配置）。
> - 如需开放本机所有磁盘（自动屏蔽 `C:\Windows`、`Program Files`、`.ssh`、浏览器 `User Data` 与 MCP 自身目录），可追加 `-AllDrives` 参数，或参考 [`file-scope.all-drives.example.json`](./file-scope.all-drives.example.json) 自定义 `file-scope.json`。

### 3. 放置运行组件与本地凭据
1. 在 `bin/` 目录下放置 `jdk-*`（或配置系统 `JAVA_HOME`）、`keycloak-*` 和 `cloudflared.exe`（`manage.ps1` 会自动扫描匹配最新目录版本，无需写死版本号）。
2. 在 Cloudflare Zero Trust 控制台创建一条 Tunnel，为你的子域名（如 `mcp.yourdomain.com`）配置两条 Public Hostname 路由（注意顺序，身份认证路径在前）：
   - **路径 1（正则或前缀匹配）**：`^/identity/(realms/gemini/(protocol/openid-connect/auth/?$|login-actions/)|resources/)` → 转发至 `http://127.0.0.1:17661`
   - **路径 2（默认兜底）**：其余全部请求 → 转发至 `http://127.0.0.1:17658`
3. 在 `.private/` 目录（已被 `.gitignore` 严格排除）放置本地私密凭据：
   - `tunnel.token`：Cloudflare Tunnel 令牌字符串
   - `identity-client.json`：Keycloak `gemini` Realm 客户端配置（含 `client_id`、`client_secret`、`owner_subject`、`redirect_uri: "https://mcp.yourdomain.com/auth/callback"`）
   - `owner-login.txt`（供本地 OAuth 自动化回归脚本读取）：Keycloak 单用户账号密码
   - `gemini-oauth-client.txt`（可选推荐）：为 Gemini 预注册的 `Client ID: <uuid>` 与 `Client Secret: ...`

### 4. 一键启动服务、托盘常驻助手与全链路体检

```powershell
.\manage.ps1 start               # 后台静默启动 Keycloak、MCP 服务、Cloudflare 隧道与系统托盘图标（加 -NoTray 可不启托盘）
.\manage.ps1 tray                # 单独启动右下角 Windows 系统托盘常驻管家
.\manage.ps1 doctor              # 一键全链路体检（配置、运行组件、凭据、端口、公网连通性与自启动状态）
.\manage.ps1 status              # 查看各服务进程 PID、端口、隧道连接数、HUD 与托盘状态
.\manage.ps1 monitor             # 弹出本地实时工作台（点右上角「📌 置顶悬浮窗」即可钉在屏幕任意角落）
.\manage.ps1 logs -Tail 80       # 聚合查看各服务最新标准输出/错误日志（支持 -Follow 实时追踪）
.\manage.ps1 restart mcp         # 更新代码或权限范围后秒级热重载 MCP（不断开公网隧道）
.\manage.ps1 autostart install   # 一键注册 Windows 登录后台自动启动任务（支持 status / uninstall）
.\manage.ps1 stop                # 安全优雅停止全部服务与托盘
```

### 5. 在 Gemini 中关联应用并导入专属 Skill
1. 打开 `https://gemini.google.com` → **设置 → 关联应用（Connected Apps）→ 添加自定义应用**，填入 `https://mcp.yourdomain.com/mcp`（如配置了预注册客户端，在「其他设置」填入 Client ID 与 Secret），按提示完成一次本机登录授权。
2. **同步新工具架构**：每次服务端新增或修改工具后，访问 [Gemini Developer Mode](https://gemini.google.com/devmode) → **Tool schemas** → 点击 **Sync schema**。
3. **导入配套技能包**：打开 Gemini **技能（Skills）** 页面，直接将本仓库下的 **[`gemini-skill`](./gemini-skill)** 文件夹拖入上传框（注意直接拖文件夹或内部 `.md` 文件，不要压缩成 `.zip`），即可激活分段播报与 38 工具最佳组合策略。

---

## 本地自检与端到端验证

无需配置公网域名或 Keycloak，克隆安装依赖后即可直接运行完整离线自检（覆盖全部 38 项工具、原生 Office 读写、局部看图裁剪、全盘保护与 NTFS 短路径拦截、压缩包穿越拦截、只读 SQLite、防 SSRF 下载、后台进程树清理及多对话看板 CSRF 防护）：

```powershell
.\.venv\Scripts\python.exe .\verify_local.py
```

公网服务启动后，可运行完整 OAuth 2.1 + PKCE + 令牌刷新 + 38 工具端到端联调（若本机开启了系统代理，可通过 `--proxy http://127.0.0.1:7890` 指定）：

```powershell
.\.venv\Scripts\python.exe .\verify_oauth.py --public --client-auth client_secret_post --browser-handoff
```

---

## 常见问题与安全提示

- **为什么新增工具后 Gemini 里没看到？**  
  Gemini 会缓存 MCP 工具 Schema。请前往 `https://gemini.google.com/devmode` 点击一次 **Sync schema** 并新开一个对话即可。
- **为什么上传 `gemini-skill` 时提示“不支持此文件类型”？**  
  Gemini Skills 上传框仅支持直接拖入**文件夹**或 `.md / .txt / .py / .pdf / .csv` 文件，不支持 `.zip` 压缩包，请直接拖入解压后的 `gemini-skill` 文件夹。
- **为什么实时看板在切换不同 Gemini 聊天时都进了同一个对话分组？**  
  请检查看板右上角是否开启了橙色的 **「🔒 已锁定当前对话」**；点击切换回 **「🎯 智能自动分流」**（或手动点 **「➕ 新对话」**）即可按项目目录与时间自动归类。
- **安全边界提醒**：初次使用建议先用默认 [`file-scope.example.json`](./file-scope.example.json)（仅开放 `./pilot`）；`run_command` 与 `background_job_control` 以当前 Windows 登录用户权限运行 PowerShell/cmd 命令，在 Gemini 弹出写文件或执行命令确认框时请核对参数后再放行；切勿将 `.private/` 目录上传或分享给他人。

## 开源协议

本项目基于 [Apache License 2.0](./LICENSE) 开源。
