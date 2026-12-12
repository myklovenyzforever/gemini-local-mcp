# gemini-local-mcp

[![Release](https://img.shields.io/github/v/release/myklovenyzforever/gemini-local-mcp?label=Release)](https://github.com/myklovenyzforever/gemini-local-mcp/releases)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011%20(x64)-0078D6)](./README.md#支持的系统与客户端)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB)](./requirements.txt)
[![Tools](https://img.shields.io/badge/MCP%20Tools-53%20%2F%2054%20(31%20Read--Only)-2ECC71)](./gemini-skill/TOOLS-CHEATSHEET.md)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue)](./LICENSE)

[中文说明](./README.md) | [English README](./README.en.md) | [更新日志 (CHANGELOG)](./CHANGELOG.md) | [54 项工具速查表](./gemini-skill/TOOLS-CHEATSHEET.md)

> **非官方开源项目声明（Disclaimer）**：本项目为社区独立开源工具，基于 Google 官方公开的 **Gemini Connected Apps Model Context Protocol (MCP)** 与 **OAuth 2.1** 标准构建，与 Google 官方无隶属或背书关系。

让 **Google Gemini 桌面端（`Gemini.exe`）/ 网页版 / 手机 App** 拥有高度对齐 **Antigravity Desktop** 的全栈本地 Windows 工作台体验——**打开原装 `Gemini.exe` 自动以 `3:1`（左 75% : 右 25%）零缝隙磁吸弹出同色系高级感工作台、右侧固定 `25%~80%` 上下限比例滑块、内置本地文件树直编 + PowerShell 终端 + 提示词一键打包、自动时光机快照与双栏红绿回滚、右侧沙箱交付物与 Office 转 PDF 高保真预览、Word/Excel/16:9 PPTX 零依赖原生生成、`ripgrep` 百倍极速检索与代码语义诊断、只读预演 + 单次确认批改与并发自检、零 Playwright 原生 Edge/Chrome CDP 浏览器智能体、本机 Codex/StepCode 多模型子智能体协同（支持隔离 `git worktree`）、带紧急开关的 Win32 无障碍桌面操控、动态场景工具档位以及按需自动识别的 Origin/Aspen 科研软件连接器**全部运行在你自己的 Windows 电脑本地，并配备**高清透明渐变星标 Windows 系统托盘管家与置顶画中画（PiP）步骤条**。

---

## 目录
- [核心特性](#核心特性)
- [支持的系统与客户端](#支持的系统与客户端)
- [环境与依赖说明（必选与可选）](#环境与依赖说明必选与可选)
- [架构概览](#架构概览)
- [53 / 54 项内置工具一览](#53--54-项内置工具一览)
- [快速开始](#快速开始)
- [本地自检与端到端验证](#本地自检与端到端验证)
- [常见问题与安全提示](#常见问题与安全提示)

---

## 核心特性

- **MCP 与 OAuth 接入**：基于 FastMCP（Streamable HTTP）+ 本机单用户 Keycloak（OAuth 2.1 + PKCE）+ Cloudflare Tunnel HTTPS 转发，同时兼容动态客户端注册（DCR）、`client_secret_basic` 与 Google Account Linking 表单鉴权，通过配置的 HTTPS 端点交换 MCP 请求与 OAuth 令牌。
- **Antigravity Desktop 对标级 53 / 54 项全栈工具（31 项注册为只读 + 5 档场景动态切换）**：
  - **极简编程 `lean_coding`**：仅暴露 14 个核心工具（8 个只读），覆盖代码定位、审查、批量修改、计划应用、校验与回滚；其他 4 档工具数量保持不变。
  - **写后自动校验与可选回滚**：`apply_edits` 与 `apply_change_plan` 支持 `verify_commands` / `verify_shell` / `verify_timeout_sec` / `rollback_on_verify_failure`；危险命令和越界 cwd 在写盘前拦截，`dry_run` 跳过执行，校验失败可保留修改或完整还原。
  - **0ms 只收窄工作区热切换**：工作台顶栏、文件工具条或托盘可把基线授权内的目录即时锁定为沙箱，也可即时解除；`mcp://workspace/status` 只读暴露 `active_workspace` 与 `narrowed`，不存在允许 LLM 修改沙箱的 MCP 工具。
  - **自动时光机快照与一键回滚**：所有写操作底层自动保存 SHA-256 去重快照，支持在工作台双栏红绿对比 Diff 并按单文件或整轮秒级撤回（新建文件自动入回收站，撤回前自动生成防悔快照，内置外部修改冲突拦截）；
  - **交付物沙箱实时预览 & 全套 Office 引擎**：零额外依赖原生生成 `.docx`、`.xlsx` 和 **16:9 `.pptx` 幻灯片**，支持调用本机隔离 Office COM 导出高保真 `.pdf`（`office_export`），并在工作台右侧 `<iframe>` 实时渲染 HTML、Markdown、Mermaid、LaTeX、SVG、PDF、图片与 Office 文档；
  - **极速检索、预演批改与代码智能**：`search_text` 自动启用 `ripgrep` 极速引擎；`plan_changes` + `apply_change_plan` 将最多 20 步跨文件改动合并为“只读 Diff 预演 → 单次确认原子落盘”；`run_checks` 并发执行最多 8 项检查；`code_intel` 提供 AST + `rg` 定义/引用跳转与 `ruff`/`pyright`/`tsc` 诊断；
  - **原生 CDP 浏览器、多模型子智能体、Win32 UIA 与科研软件联动**：零 Playwright 驱动独立隔离 Profile 的 Edge/Chrome（`[e1]` 快照、点击输入、脱敏 Console/Network 日志与网页截图）；后台非阻塞调度本机 `codex` / `stepcode` CLI（支持隔离临时 `git worktree` 编码与审查合并）；`.NET UIAutomation` 桌面无障碍操控（敏感窗口黑名单 + 托盘/工作台一键暂停开关）；本机装有 Origin / Aspen Plus 时自动暴露 `science_connector`。
- **Antigravity（AGY）风格实时工作台、`3:1` 自动磁吸伴随 & 高清透明星标托盘管家（`127.0.0.1:17662`）**：
  - **基于 Win32 的 `3:1` 双窗自动磁吸伴随（`power_dock.py`）**：纯操作系统级 Win32 窗口外框定位（0 调试端口、0 网页注入、0 模拟点击，自动扣除 Win11 透明阴影边框、高分屏 DPI 误差并锚定 `Gemini.exe` 所在显示器）——**双击打开原装 `Gemini.exe` 时自动在右侧 `25%` 伴随弹出工作台（默认 `3:1`）**，支持**右侧固定 `25%~80%` 上下限比例滑块**、手动调整自动暂停/一键恢复、左右互换与原生 DWM 深浅色标题栏同步；
  - **Antigravity（AGY）精密 IDE 风格 UI & 本地三件套（`hud_assets/`）**：采用 AGY 黑曜石石墨暗色与冷灰白浅色双主题、顶部克制氛围光晕、等宽代码数据排版与单线 SVG 图标，内置 **`动态` · `文件`（目录树浏览 + 512 KiB 在线直编保存自动建快照 + 一键重载）· `终端`（交互式 PowerShell 控制台）· `审查`（实时预览 / 红绿 Diff 与撤回 / 浏览器 / 子智能体）** 四大分段视图，以及**按对话隔离的底部提示词组装栏**（一键引用失败检查、当前差异或生成交接摘要）；
  - 物理绑定 `127.0.0.1` 本地回环并内置 `Host`/`Origin`/`Sec-Fetch-Site`/`X-HUD-Token` + 端口绑定 `HttpOnly` Cookie 鉴权（重启 MCP 后自动续签自愈 SSE 推送），搭配严格预览沙箱 `Content-Security-Policy`（多文件本地 HTML 同目录安全内联且不降级沙箱隔离），绝不通过公网隧道暴露；
  - **32 位透明抗锯齿星标系统托盘管家（`tray_host.py`）**：4×4 超采样透明渐变四角星 + 状态呼吸点，分级子菜单支持一键 `3:1` 并排唤起、自动伴随开关、**工具场景档位**、**桌面无障碍操控 (UIA) 开关（默认关闭）**，内置 Explorer 重启图标自动恢复与气泡异常兜底。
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
| `pypdf` | `>=5.0.0` | 推荐（可选降级） | 支撑 `read_document` 提取 `.pdf` 目录书签与分页文本；若未安装，53 项通用工具仍可注册，Office 格式可继续读写。 |

### 3. 按需可选系统工具（Optional Host Tools，自动探测、缺失优雅降级）
- **`ripgrep`（`rg.exe`）**：检测到时自动为 `search_text` 与 `code_intel` 提供百倍多核全文/正则搜索加速（未安装时自动无缝回退至内置纯 Python 引擎）。
- **Git for Windows（`git.exe`）**：支撑 `git_status_diff` 及 `subagent_dispatch(mode="worktree_code")` 隔离临时工作树。
- **Microsoft Edge 或 Google Chrome**：Windows 10/11 自带 Edge，直接支撑 `browser_inspect` / `browser_act` 原生 CDP 网页自动化（无需安装重型 Playwright 浏览器包）。
- **Microsoft Office（Word / Excel / PowerPoint）**：支撑 `office_export` 导出正式排版 `.pdf` 及工作台右侧 Office 高保真预览（未安装 Office 时 `.docx/.xlsx/.pptx` 纯 Python 读写仍完全可用，预览自动降级为离线结构化 HTML）。
- **OpenAI Codex CLI（`codex.exe`）/ StepCode CLI（`step.exe`）及 `ruff` / `pyright` / `tsc`**：供 `subagent_dispatch` 多模型后台协同与 `code_intel(action="diagnostics")` 静态检查按需调用。
- **Origin（`OriginLab`）/ Aspen Plus**：仅在本机注册表检测到对应 COM 组件时才动态挂载第 54 项工具 `science_connector`，普通电脑完全隐藏不占上下文。
- **Windows 系统自带组件（无需单独安装）**：`.NET System.Drawing` / `System.Windows.Forms` / `UIAutomationClient`（截图、图像裁剪、剪贴板与 `desktop_inspect`/`desktop_act` 无障碍操控）、`System32\curl.exe`、`netstat.exe`、`tasklist.exe`。

---

## 架构概览

```text
Gemini Desktop / Web / Mobile
        │  HTTPS + OAuth 2.1 (PKCE)
        ▼
Cloudflare Tunnel (bin/cloudflared.exe)
        │  仅转发至本机 127.0.0.1 回环端口
        ├──► 127.0.0.1:17661  Keycloak (单用户本地身份认证)
        └──► 127.0.0.1:17658  FastMCP v2.1 Server (53/54 Tools + Auto Checkpoints + Dynamic Profiles)
                                   │
                                   ├──► 127.0.0.1:17662  Gemini-Styled Live IDE Workbench & PiP (文件直编/终端/预览/Diff回滚)
                                   ├──► power_dock.py    Win32 窗口几何 3:1 双窗自动伴随与 25%~80% 比例磁吸引擎
                                   └──► tray_host.py     32 位透明星标系统托盘管家 (自动伴随/场景档位/UIA 紧急开关)
```

---

## 53 / 54 项内置工具一览

括号内为 `readOnlyHint: true` 数量。`all` 有 53（31）项，`lean_coding` 有 14（8）项，`coding` 有 43（26）项，`office_research` 有 31（18）项，`automation` 有 29（19）项。检测到科研软件时，全能与办公档各增加一个 `science_connector`。参数与降级路径见[工具速查表](./gemini-skill/TOOLS-CHEATSHEET.md)。

| 能力分类 | 数量 | 包含工具 |
| :--- | :---: | :--- |
| **任务进度、时光机快照与预演批改** | 6 | `task_progress`、`checkpoint_inspect`、`checkpoint_revert`、`plan_changes`、`apply_change_plan`、`run_checks` |
| **代码检索、语义分析与 Git 只读探索** | 12 | `list_directory`、`directory_tree`、`search_names`、`search_text`（`rg` 加速）、`code_intel`（定义/引用/诊断）、`file_info`、`file_outline`、`read_text`、`read_files_batch`、`read_file_chunk`、`compare_files`、`git_status_diff` |
| **交付物预览、全套 Office/PDF 与科研软件** | 5 (+1 可选) | `artifact_inspect`（右侧实时预览）、`read_document`（`.docx/.xlsx/.csv/.tsv/.pptx/.pdf`）、`write_document`（原生生成 `.docx` / `.xlsx` / **16:9 `.pptx`**）、`office_export`（转高保真 `.pdf`）、`query_sqlite`；本机装有 Origin/Aspen 时自动启用 `science_connector` |
| **原生 CDP 浏览器智能体与多模态视觉** | 6 | `browser_inspect`（打开/快照/Console&Network/网页截图）、`browser_act`（点击/输入/按键/选择/滚动）、`view_image`（支持 `crop_box` 原图局部裁剪）、`capture_screen`、`read_clipboard`、`write_clipboard` |
| **多模型子智能体协同与桌面无障碍操控** | 4 | `subagent_dispatch`（`codex` / `stepcode` 只读审查与隔离 `worktree` 编码）、`subagent_status`、`desktop_inspect`（窗口与 `[u1]` 控件树）、`desktop_act`（受 UIA 紧急开关保护） |
| **精准编辑、文件管理与安全归档** | 10 | `edit_text`、`apply_edits`、`write_text`、`write_file_chunk`、`create_directory`、`copy_path`、`move_path`、`recycle_path`、`inspect_archive`、`manage_archive` |
| **终端、后台长任务、网络与跨对话记忆** | 10 | `run_local_task`、`run_command`、`background_job_control`、`background_job_status`、`system_diagnostics`、`inspect_processes_ports`、`http_fetch`、`http_download`、`memory_read`、`memory_write` |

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
3. **导入配套技能包**：打开 Gemini **技能（Skills）** 页面，直接将本仓库下的 **[`gemini-skill`](./gemini-skill)** 文件夹拖入上传框（注意直接拖文件夹或内部 `.md` 文件，不要压缩成 `.zip`），即可激活 `task_progress` 步骤播报、预演批改与 54 工具最佳组合策略。

---

## 本地自检与端到端验证

无需配置公网域名或 Keycloak，克隆安装依赖后即可直接运行完整离线自检（覆盖全部 53/54 项工具、自动时光机快照与回滚、预演批改、交付物沙箱预览与 CSP、原生 Word/Excel/PPTX 读写、CDP 无头浏览器、动态场景档位、全盘安全边界及三栏工作台 CSRF 防护）：

```powershell
.\.venv\Scripts\python.exe .\verify_local.py
```

公网服务启动后，可运行完整 OAuth 2.1 + PKCE + 令牌刷新 + 全量工具端到端联调（若本机开启了系统代理，可通过 `--proxy http://127.0.0.1:7890` 指定）：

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
- **安全边界提醒**：初次使用建议先用默认 [`file-scope.example.json`](./file-scope.example.json)（仅开放 `./pilot`）；`run_command` 与 `background_job_control` 以当前 Windows 登录用户权限运行 PowerShell/cmd 命令，`protected_mode` 下的命令规则检查属于**防误操作护栏（best-effort guardrail）而非操作系统级内核沙箱**，在 Gemini 弹出写文件或执行命令确认框时请核对参数后再放行；切勿将 `.private/` 目录上传或分享给他人。

## 开源协议

本项目基于 [Apache License 2.0](./LICENSE) 开源。
