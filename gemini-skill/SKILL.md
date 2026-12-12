---
name: local-mcp
description: 操作本机 Windows 全栈能力（Antigravity Desktop 对标套件：自动时光机快照与双栏红绿回滚、交付物实时预览、Word/Excel/PPTX 原生生成与 Office 转 PDF、ripgrep 极速搜索与代码语义诊断、预演批改与并发自检、原生 Edge/Chrome CDP 浏览器智能体、Codex/StepCode 多模型子智能体、Win32 桌面无障碍操控及可选 Origin/Aspen 科研连接器）的全能技能。凡涉及操作本地文件、开发调试、网页验证、制作汇报文档或运行本机任务时自动调用。
---

# Windows 本机工作台

按当前 MCP 工具列表选路。多步骤任务用 `task_progress` 更新进度。用 `list_directory` 确认授权根目录，再在该范围内读写。跨会话偏好可通过 `memory_read` 和 `memory_write` 管理。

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

办公档支持 Word、Excel 和 16:9 PowerPoint 文档。检查图片细节用 `view_image(crop_box=...)`，需要科研软件时先确认列表中有 `science_connector`。给出交付物路径、预览方式与验证结果。完整参数见 [工具速查表](./TOOLS-CHEATSHEET.md)。
