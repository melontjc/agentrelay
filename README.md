**中文** | [English](README_EN.md)

# AgentRelay

> **面向本地 Git 仓库的双端 AI Agent 协作与按需派单工具（基于 MCP stdio）**
>
> *Local, Git-bound multi-agent handoff and on-demand dispatch connecting **OpenAI Codex** and **Google Antigravity (`agy`)** via MCP stdio.*

AgentRelay 让 **OpenAI Codex** 与 **Google Antigravity（`agy`）** 在同一个本地 Git 项目中接力协作。常规本地工作可以直接完成。需要分工或交叉审查时，在授权范围内按需派单。每个任务的状态与交接记录保存在 `.agent-workflow/tasks/<TASK_ID>.md`，双方通过项目级 MCP stdio（`workflow-mcp`）调用 `fetch_task` 与 `submit_handoff`。

---

## 核心特性

- **项目强绑定与防漂移**：每个任务严格绑定项目配置、当前 Git 分支与 `HEAD` 提交 SHA；若工作区分支或提交发生变化，自动拒绝过期交接，必须由本地操作者显式执行 `rebind-head` 后重开。
- **双端分工与按需派单**
  - 发起端（`--from antigravity` 或 `--from codex`）负责规划、派单与验收，另一端负责实施。双方沿用各自的配置。
  - 在 L 级高风险任务（`L / discuss`）中，引入 **`gpt-6.2-astra`（`astra`）** 作为联合技术主管（`co_lead`），在只读沙盒中共同讨论并共签方案后再派单实施。
  - 每次 `dispatch` 只启动当前阶段负责方的官方 CLI，运行时固定使用 **Medium 档**模型（主角色为 `gpt-6.2-sol (medium)` / `gemini-4-neon-medium`，`co_lead` 为 `gpt-6.2-astra (medium)`）。
  - 每次 `dispatch` 自动注入 `AGENTRELAY_DISPATCH_DEPTH=1`（禁止递归套娃派单）、单任务互斥文件锁、独立日志隔离（`.agent-workflow/logs/`）以及超时进程树清理。
- **最小权限作用域 MCP**：非交互派单期间，两端 CLI 仅被授予 `workflow-mcp` 的 `fetch_task` 与 `submit_handoff` 两个工具权限，不放大全局环境权限。
- **原生跨平台支持**：原生支持 **macOS / Linux / Windows**（无需 WSL2），在 Windows 上已内置 Win32 `LockFileEx` 锁、npm `.cmd` 包装器直接 `node.exe` 解包、CRLF/LF 自动兼容以及 MCP stdio 子进程管道隔离。
- **可审计本地 Markdown 任务单 + 只读 HUD 摘要**：任务单明文可读；支持通过 `hud-feed` 导出不含正文/凭证的只读状态摘要给第三方 Agent HUD 预览。

---

## 典型工作流

| 模式 | 适用场景 | 状态流转 |
| --- | --- | --- |
| `S / solo` | 明确的小型单人任务 | `IMPLEMENT` → `AWAITING_APPROVAL` → `CLOSED` |
| `M / solo` | 常规单角色直通任务 | `IMPLEMENT` → `AWAITING_APPROVAL` → `CLOSED` |
| `M / review` | 标准双端分工与交叉审查 | `PROPOSE`（对端）→ `REVIEW`（主管）→ `FINALIZE`（对端）→ `AWAITING_APPROVAL` → `CLOSED` |
| `L / discuss` | 高风险双主管方案讨论与共签 | `DISCUSS_LEAD`（主管）↔ `DISCUSS_CO_LEAD` (`astra`, 上限 1～5 轮，默认 3 轮；达上限暂停为 `AWAITING_DECISION` 由 `resolve-discussion` 裁决) → `PLAN_HANDOFF`（主管）→ `IMPLEMENT`（对端）→ `REVIEW`（主管）→ `AWAITING_APPROVAL` → `CLOSED` |

> 任务到达 `AWAITING_APPROVAL` 后，由本地开发者检查改动并手动执行 `approve` 关闭任务。该命令不会提交或合并代码。

---

## 一键部署

### macOS / Linux

前置要求：Python `3.10+`、`git`；可选 `codex`（`@openai/codex`）与 `agy`（Antigravity CLI）。

```sh
git clone https://github.com/melontjc/agentrelay.git ~/AgentRelay
cd ~/AgentRelay
./scripts/install.sh --install-clis
```

### Windows (PowerShell)

前置要求：Python `3.10+`（非 Microsoft Store 占位符）、Git for Windows；可选 `Node.js / npm`（用于安装 `@openai/codex`）。

```powershell
git clone https://github.com/melontjc/agentrelay.git "$env:USERPROFILE\AgentRelay"
cd "$env:USERPROFILE\AgentRelay"
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1 -InstallClis
```

> 安装脚本会自动完成：创建 `~/.agentrelay/venv` 虚拟环境、以可编辑模式安装 `.[mcp]`、配置 `agentrelay` 命令入口与用户 `PATH`、安装 `skills/agentrelay-setup/SKILL.md` 到 `~/.gemini/config/skills/agentrelay-setup/`、检测/安装官方 CLI 并运行全量单元测试（不自动安装 CLI 时可去掉 `--install-clis` / `-InstallClis`）。

### 手动安装

Python 3.9+ 可运行基础本地任务命令；使用官方 MCP SDK 需 **Python 3.10+**：

```sh
python -m venv ~/.agentrelay/venv
~/.agentrelay/venv/bin/python -m pip install -e ".[mcp]"
~/.agentrelay/venv/bin/python -m unittest discover -s tests -v
```

---

## 快速上手

1. **一键接入任意本地 Git 仓库**（自动生成项目配置、`AGENTS.md` 协作规则、`.codex/config.toml` 与 `.agents/mcp_config.json`）：

```sh
agentrelay setup --repo /absolute/path/to/your-repo --project-id MYPROJ
```

2. **创建任务并查看状态**（按当前发起端填写 `--from antigravity` 或 `--from codex`）：

```sh
agentrelay --profile ~/.agentrelay/profiles/myproj.json init MYPROJ-001 --level M --route review --from antigravity --brief /absolute/path/to/brief.md
agentrelay --profile ~/.agentrelay/profiles/myproj.json status MYPROJ-001
```

3. **预检与派单（或由两端窗口手动调用 `fetch_task` / `submit_handoff`）**：

```sh
agentrelay --profile ~/.agentrelay/profiles/myproj.json dispatch MYPROJ-001 --dry-run
agentrelay --profile ~/.agentrelay/profiles/myproj.json dispatch MYPROJ-001
```

4. **核对回执并按需继续**。仅当本次回执为 `outcome=completed` 且 `advanced=true` 时，才按新阶段继续。遇到 `blocked`，先解决阻塞再用新请求重试。遇到 `missing`，先核对日志和工作区。详见[派单指南](docs/dispatch.md)。

若 L 级讨论达轮次上限暂停为 `AWAITING_DECISION`，或分支/`HEAD` 发生变化时，执行分歧裁决或重新绑定：

```sh
agentrelay --profile ~/.agentrelay/profiles/myproj.json resolve-discussion MYPROJ-001 --note "采纳方案 B"
agentrelay --profile ~/.agentrelay/profiles/myproj.json rebind-head MYPROJ-001
```

5. **人工审批**。仅在任务进入 `AWAITING_APPROVAL` 且已核验结果后执行。

```sh
agentrelay --profile ~/.agentrelay/profiles/myproj.json approve MYPROJ-001
```

---

## 进阶文档

- [任务协议与安全边界](docs/task-protocol.md)
- [官方 CLI 双向派单指南](docs/dispatch.md)
- [Windows 原生宿主移植与安装指南](docs/windows.md)
- [第三方 Agent HUD 只读摘要接入](docs/agent-hud.md)
- [项目配置示例](examples/project-profile.example.json) · [AGENTS 规则模板](examples/AGENTS.template.md)

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
