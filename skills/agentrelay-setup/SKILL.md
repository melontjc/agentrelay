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

2. **确定项目代号**
   - 优先使用用户指定的代号，否则从仓库名提取易读的大写代号。以字母开头，只用大写字母和数字，最长 24 位。
   - 用户已要求接入且目标清晰时直接继续。目标不明确、代号冲突或需要覆盖现有配置时再确认。

3. **执行接入命令**
   - 保留现有配置，只有用户明确授权覆盖时才用 `--force`。
     ```sh
     agentrelay setup --repo "<REPO_ROOT>" --project-id "<PROJECT_ID>"
     ```
   - 如果提示找不到 `agentrelay` 命令，按当前系统改用完整路径：
     - **macOS / Linux**：`~/.local/bin/agentrelay setup --repo "<REPO_ROOT>" --project-id "<PROJECT_ID>"`
     - **Windows (PowerShell)**：`& "$env:USERPROFILE\.agentrelay\venv\Scripts\agentrelay.exe" setup --repo "<REPO_ROOT>" --project-id "<PROJECT_ID>"`

4. **汇报结果与生效提示**
   - 用通俗的话告诉用户已生成/更新了哪些文件（项目配置文件、`.codex/config.toml`、`.agents/mcp_config.json`、`AGENTS.md`），并说明已默认配置 `astra`（`gpt-6.2-astra`）作为 L 级任务的联合技术主管（`co_lead`，默认讨论上限 3 轮）。
   - 说明日常工作可以直接完成。按需派单时，发起端用 `--from antigravity` 或 `--from codex` 指明身份，负责核验结果。双方保留各自的配置。
   - 如果当前会话还没有加载 MCP 工具，提示用户在新会话中使用。
