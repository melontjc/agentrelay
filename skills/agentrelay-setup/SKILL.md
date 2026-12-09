---
name: agentrelay-setup
description: >-
  当用户说“为当前项目开启/启用/接入 AgentRelay”、“配置双端接力”、“开启 Codex 和 Antigravity 协同”或
  "enable/setup AgentRelay for this project" 时使用，自动检测当前 Git 仓库并一键完成接入配置。
---

# 为当前项目一键启用 AgentRelay

当用户希望在当前打开的项目中启用 AgentRelay 双端接力时，按下面 4 步执行（全程使用通俗易懂的语言与用户沟通）：

1. **自动定位当前 Git 仓库**
   - 运行 `git rev-parse --show-toplevel` 获取项目根目录，并确认当前在有效分支且至少有一次提交（`git rev-parse --verify HEAD`）。
   - 如果当前目录不是 Git 仓库或还没有任何提交，用通俗的话告知原因并停止。

2. **提议项目代号并请用户确认**
   - 根据仓库文件夹名自动起一个简短的大写代号（2～10 位大写字母或数字，例如 `DemoApp` → `DEMO`，`MyWebApp` → `MYWEBAPP`）。
   - 用一句简短的话向用户确认：「是否确认把当前项目（`<REPO_ROOT>`）接入 AgentRelay，任务代号设为 `<PROJECT_ID>`？」

3. **执行一键接入命令**
   - 用户确认后，直接运行（不要额外加 `--force`，除非用户明确要求覆盖已有配置）：
     ```sh
     agentrelay setup --repo "<REPO_ROOT>" --project-id "<PROJECT_ID>"
     ```
   - 如果提示找不到 `agentrelay` 命令，按当前系统改用完整路径：
     - **macOS / Linux**：`~/.local/bin/agentrelay setup --repo "<REPO_ROOT>" --project-id "<PROJECT_ID>"`
     - **Windows (PowerShell)**：`& "$env:USERPROFILE\.agentrelay\venv\Scripts\agentrelay.exe" setup --repo "<REPO_ROOT>" --project-id "<PROJECT_ID>"`

4. **汇报结果与生效提示**
   - 用通俗的话告诉用户已生成/更新了哪些文件（项目配置文件、`.codex/config.toml`、`.agents/mcp_config.json`、`AGENTS.md`），并说明已默认配置 `astra`（`gpt-6.2-astra`）作为 L 级任务的联合技术主管（`co_lead`，默认讨论上限 3 轮）。
   - 提醒用户：**如果当前窗口之前没加载 MCP 工具，重开一个新对话（或重新打开该工作区）后，双端接力就正式生效了。**
