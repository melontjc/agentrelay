[中文](README.md) | **English**

# AgentRelay

> **Local, Git-bound multi-agent handoff and on-demand dispatch connecting OpenAI Codex and Google Antigravity (`agy`) over MCP stdio.**

AgentRelay gives **OpenAI Codex** and **Google Antigravity (`agy`)** a single, auditable local handoff protocol inside any Git repository. Each task lives in one project-local Markdown file (`.agent-workflow/tasks/<TASK_ID>.md`), exposed through a project-scoped MCP stdio server (`workflow-mcp`) with only two tools (`fetch_task` and `submit_handoff`). Every stage is bound to the exact repository root, Git branch, and `HEAD` SHA, and final task closure always requires explicit human approval.

---

## Key Features

- **Git-Bound & Drift-Safe**: Every handoff verifies the configured repository root, branch, and `HEAD` commit SHA. If the branch or `HEAD` moves, stale handoffs are rejected until the local operator explicitly runs `rebind-head`.
- **On-Demand Bidirectional Dispatch**
  - Handle routine work locally. Dispatch within the authorized scope when a second client can help with implementation or review.
  - The initiating client (`--from antigravity` or `--from codex`) owns planning, dispatch, and review. The peer implements the task. Both keep their existing configurations.
  - For Level-L high-risk tasks (`L / discuss`), pairs the manager with an equal-status co-lead (`astra` / `gpt-6.2-astra`) in a read-only sandbox for bounded plan discussion and co-signing before dispatching implementation.
  - Each `dispatch` invokes the current owner's official CLI for one stage using a **Medium-tier** model (`gpt-6.2-sol (medium)` / `gemini-4-neon-medium` for primary roles; `gpt-6.2-astra (medium)` for `co_lead`).
  - Enforces anti-recursion (`AGENTRELAY_DISPATCH_DEPTH=1`), per-task exclusive dispatch file locks, isolated log capture (`.agent-workflow/logs/`), and timeout process-tree cleanup.
- **Least-Privilege Scoped MCP**: Non-interactive dispatch scopes CLI permissions strictly to `workflow-mcp` (`fetch_task` and `submit_handoff`) without modifying global user configs or trusting arbitrary repos.
- **Native Cross-Platform Support**: Runs natively on **macOS, Linux, and Windows** (no WSL2 required), with Win32 `LockFileEx` file locking, automatic npm `.cmd` shim unwrapping to `node.exe`, CRLF/LF normalization, and stdio-safe Git subprocess execution.
- **Auditable Markdown State & Read-Only HUD Feed**: Plaintext task records live in the repo; `hud-feed` exports minimal status snapshots (no task bodies, paths, or credentials) for read-only HUD previews.

---

## Workflow & Routing

| Level / Route | Use Case | Stage Progression |
| --- | --- | --- |
| `S / solo` | Small single-owner task | `IMPLEMENT` → `AWAITING_APPROVAL` → `CLOSED` |
| `M / solo` | Standard single-owner flow | `IMPLEMENT` → `AWAITING_APPROVAL` → `CLOSED` |
| `M / review` | Proposal, cross-review, and finalization | `PROPOSE` (worker) → `REVIEW` (manager) → `FINALIZE` (worker) → `AWAITING_APPROVAL` → `CLOSED` |
| `L / discuss` | High-risk co-lead plan discussion & co-sign | `DISCUSS_LEAD` (manager) ↔ `DISCUSS_CO_LEAD` (`astra`, 1–5 rounds, default 3; deadlock escalates to `AWAITING_DECISION` for `resolve-discussion`) → `PLAN_HANDOFF` (manager) → `IMPLEMENT` (worker) → `REVIEW` (manager) → `AWAITING_APPROVAL` → `CLOSED` |

> Once a task reaches `AWAITING_APPROVAL`, the local operator reviews the changes and runs `approve` to close it. This command does not commit or merge code.

---

## One-Step Installation

### macOS / Linux

Prerequisites: Python `3.10+`, `git`; optional `codex` (`@openai/codex`) and `agy` (Antigravity CLI).

```sh
git clone https://github.com/melontjc/agentrelay.git ~/AgentRelay
cd ~/AgentRelay
./scripts/install.sh --install-clis
```

### Windows (PowerShell)

Prerequisites: Python `3.10+` (standard installer, not Microsoft Store stub), Git for Windows; optional `Node.js / npm` for `@openai/codex`.

```powershell
git clone https://github.com/melontjc/agentrelay.git "$env:USERPROFILE\AgentRelay"
cd "$env:USERPROFILE\AgentRelay"
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1 -InstallClis
```

> Both installers create `~/.agentrelay/venv`, install `.[mcp]` in editable mode, configure `agentrelay` on `PATH`, install `skills/agentrelay-setup/SKILL.md` into `~/.gemini/config/skills/agentrelay-setup/`, check or install official CLIs (omit `--install-clis` / `-InstallClis` to skip CLI installation), and run the full unit test suite.

### Manual Installation

Local task commands support Python 3.9+; the official MCP SDK requires **Python 3.10+**:

```sh
python -m venv ~/.agentrelay/venv
~/.agentrelay/venv/bin/python -m pip install -e ".[mcp]"
~/.agentrelay/venv/bin/python -m unittest discover -s tests -v
```

---

## Quickstart

1. **Onboard a local Git repository** (generates the project profile, `AGENTS.md` collaboration rules, `.codex/config.toml`, and `.agents/mcp_config.json`):

```sh
agentrelay setup --repo /absolute/path/to/your-repo --project-id MYPROJ
```

2. **Initialize and inspect a task** (pass `--from antigravity` or `--from codex` according to the initiating client):

```sh
agentrelay --profile ~/.agentrelay/profiles/myproj.json init MYPROJ-001 --level M --route review --from antigravity --brief /absolute/path/to/brief.md
agentrelay --profile ~/.agentrelay/profiles/myproj.json status MYPROJ-001
```

3. **Dry-run or dispatch the current stage**:

```sh
agentrelay --profile ~/.agentrelay/profiles/myproj.json dispatch MYPROJ-001 --dry-run
agentrelay --profile ~/.agentrelay/profiles/myproj.json dispatch MYPROJ-001
```

4. **Check the receipt**. Continue to the next stage only when this request returns `outcome=completed` and `advanced=true`. For `blocked`, resolve the issue and retry with a new request. For `missing`, inspect the log and working tree first. See the [dispatch guide](docs/dispatch.md).

If a Level-L discussion hits the round limit (`AWAITING_DECISION`), resolve it first; if the branch or `HEAD` changes, rebind and restart from the first stage:

```sh
agentrelay --profile ~/.agentrelay/profiles/myproj.json resolve-discussion MYPROJ-001 --note "Adopt option B"
agentrelay --profile ~/.agentrelay/profiles/myproj.json rebind-head MYPROJ-001
```

5. **Approve locally** only after reviewing the results of a task in `AWAITING_APPROVAL`.

```sh
agentrelay --profile ~/.agentrelay/profiles/myproj.json approve MYPROJ-001
```

---

## Documentation (Chinese)

- [Task Protocol & Security Boundaries](docs/task-protocol.md)
- [Official CLI Bidirectional Dispatch](docs/dispatch.md)
- [Windows Native Host Setup Guide](docs/windows.md)
- [Read-Only Agent HUD Feed](docs/agent-hud.md)
- [Example Profile](examples/project-profile.example.json) · [AGENTS Rules Template](examples/AGENTS.template.md)

---

## License

Licensed under the [MIT License](LICENSE).
