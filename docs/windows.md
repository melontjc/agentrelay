# Windows 宿主移植与安装指南

AgentRelay 核心流程（`setup` / `init` / `status` / `dispatch` / `approve` / `workflow-mcp`）支持直接在原生 Windows 宿主机运行，无需 WSL2。

> [!NOTE]
> 第三方桌面悬浮窗 `agent-hud-open` 属于独立上游项目（Node 24 + pnpm + Rust），不影响双端接力核心工作流。Windows 端可先跳过 HUD，仅部署 AgentRelay 核心。

## 1. 环境准备

- **Python 3.10+**（本地任务操作最低支持 3.9，MCP 服务需要 3.10+）
- **Git for Windows**（`git` 在 `PATH` 中可用）
- **Codex CLI**（`npm install -g @openai/codex`）与 **Antigravity CLI (`agy`)**（安装至 `%LOCALAPPDATA%\agy\bin\agy.exe`）：安装并确保可通过 `where.exe codex` / `where.exe agy` 找到（或记录绝对路径供 `--codex` / `--agy` 传入）

## 2. 安装 AgentRelay（PowerShell）

### 方式 A：一键脚本部署（推荐）

将仓库克隆到 Windows 本机（如 `%USERPROFILE%\AgentRelay`）后，直接运行仓库自带的一键部署脚本（自动创建虚拟环境、安装 `.[mcp]`、写入用户级 `PATH`、安装 `agentrelay-setup` Skill、可选安装缺失的 `codex`/`agy` 并运行全量单元测试）：

```powershell
git clone https://github.com/melontjc/agentrelay.git "$env:USERPROFILE\AgentRelay"
cd "$env:USERPROFILE\AgentRelay"
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1 -InstallClis
```

### 方式 B：手动分步安装

```powershell
# 1. 创建专用虚拟环境并安装（含 MCP SDK）
python -m venv "$env:USERPROFILE\.agentrelay\venv"
& "$env:USERPROFILE\.agentrelay\venv\Scripts\python.exe" -m pip install -e "C:\path\to\AgentRelay[mcp]"

# 2. 运行全量单元测试验证锁、Git、dispatch 与 stdio MCP
& "$env:USERPROFILE\.agentrelay\venv\Scripts\python.exe" -m unittest discover -s "C:\path\to\AgentRelay\tests" -v
```

建议将 `$env:USERPROFILE\.agentrelay\venv\Scripts` 加入用户环境变量 `PATH`，之后即可在任意目录直接运行 `agentrelay`。

## 3. 安装 Antigravity 一键接入 Skill

如果使用手动安装，需将仓库自带的跨平台 Skill 复制到 Windows 的 Antigravity 配置目录：

```powershell
$skillDir = "$env:USERPROFILE\.gemini\config\skills\agentrelay-setup"
New-Item -ItemType Directory -Force -Path $skillDir | Out-Null
Copy-Item "C:\path\to\AgentRelay\skills\agentrelay-setup\SKILL.md" "$skillDir\SKILL.md" -Force
```

## 4. 接入项目并验证

```powershell
# 一键接入本地 Git 仓库
agentrelay setup --repo "C:\path\to\your-repo" --project-id DEMO

# 创建任务并预检派单命令（按当前发起端填写 --from antigravity 或 --from codex）
agentrelay --profile "$env:USERPROFILE\.agentrelay\profiles\demo.json" init DEMO-001 --level M --route review --from antigravity --brief .\brief.md
agentrelay --profile "$env:USERPROFILE\.agentrelay\profiles\demo.json" dispatch DEMO-001 --dry-run
```

## 5. 跨平台协作注意事项

- **CRLF / LF 兼容**：AgentRelay 在读取任务文件时会自动兼容 `\r\n`，写回时统一输出 `\n`。建议在目标仓库的 `.gitattributes` 中加上 `.agent-workflow/** text eol=lf` 以减少无意义的换行符 diff。
- **npm `.cmd` 包装器自动解包**：如果 Windows 上的 `codex` 或 `agy` 是通过 npm 全局安装的 `.cmd` 脚本，AgentRelay 在 `dispatch` 时会自动解析其入口 `.js` 并直接通过 `node.exe` 拉起，避免 `cmd.exe` 的 8,191 字符命令行限制和引号转义问题。
- **文件与目录安全**：Windows 后端会拒绝符号链接（symlink）和 NTFS 目录联接点（junction），使用 Win32 `LockFileEx` 实施独占/非阻塞锁，并在 `dispatch` 超时时通过 `taskkill /F /T` 清理整棵子进程树。
