# 官方 CLI 双向派单（确认后接力）

AgentRelay 可以通过 `dispatch` 子命令在用户确认后自动唤起另一端官方 CLI 完成当前单阶段任务，而无需在多个桌面窗口之间手动切换和复制结果。无论用户当前停留在 Codex 窗口、Antigravity 窗口还是本地终端，都可以作为主控台执行同一条命令。

## 在项目配置中启用 `runners`

在项目 JSON 配置中可选增加 `runners` 字段，显式绑定各角色对应的官方 CLI 绝对路径：

```json
{
  "project_id": "DEMO",
  "repository_root": "/absolute/path/to/repository",
  "task_dir": ".agent-workflow/tasks",
  "task_id_prefix": "DEMO",
  "roles": {
    "implementer": "sol",
    "reviewer": "neon",
    "co_lead": "astra"
  },
  "max_discussion_rounds": 3,
  "runners": {
    "sol": {
      "kind": "codex",
      "executable": "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
      "extra_args": [],
      "timeout_seconds": 300,
      "models": {
        "S": {"model": "gpt-6.2-sol", "effort": "medium"},
        "M": {"model": "gpt-6.2-sol", "effort": "medium"},
        "L": {"model": "gpt-6.2-sol", "effort": "high"},
        "medium": {"model": "gpt-6.2-sol", "effort": "medium"},
        "high": {"model": "gpt-6.2-sol", "effort": "high"}
      }
    },
    "astra": {
      "kind": "codex",
      "executable": "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
      "extra_args": [],
      "timeout_seconds": 300,
      "models": {
        "L": {"model": "gpt-6.2-astra", "effort": "medium"},
        "default": {"model": "gpt-6.2-astra", "effort": "medium"},
        "medium": {"model": "gpt-6.2-astra", "effort": "medium"},
        "high": {"model": "gpt-6.2-astra", "effort": "high"}
      }
    },
    "neon": {
      "kind": "antigravity",
      "executable": "/Users/<your-username>/.local/bin/agy",
      "extra_args": [],
      "timeout_seconds": 300,
      "models": {
        "S": {"model": "gemini-4-neon-medium"},
        "M": {"model": "gemini-4-neon-medium"},
        "L": {"model": "gemini-4-neon-high"},
        "medium": {"model": "gemini-4-neon-medium"},
        "high": {"model": "gemini-4-neon-high"}
      }
    }
  }
}
```

- `kind` 仅支持 `"codex"`（调用 `codex exec -C <repo> ... <prompt>`）和 `"antigravity"`（调用 `agy -p <prompt> --output-format json ...`）。
- `executable` 必须是真实存在且具有可执行权限的绝对路径；`timeout_seconds` 允许范围 `1..1800`，默认 `300`。
- 未配置 `runners` 时，现有 `fetch_task` / `submit_handoff` / `approve` 流程保持完全兼容。

## 配套项目规则（自动定级 + 确认后派单）

运行以下命令即可为任意接入项目输出 `AGENTS.md` 规则片段（也可参考 [AGENTS.template.md](../examples/AGENTS.template.md)）：

```sh
agentrelay --profile /absolute/path/to/profile.json workspace-rules
```

该规则引导两端模型在收到需求时先评估 `S` / `M` / `L` 等级并向用户确认，再决定是否建任务或执行 `dispatch`。

## 使用方式

每当主控窗口向用户展示上一阶段摘要并获得确认后，执行：

```sh
agentrelay --profile /absolute/path/to/profile.json dispatch DEMO-001
```

可用 `--dry-run` 预检将要派发的角色、命令和 `request_id`，用 `--tier medium|high` 临时覆盖模型档位（未指定时按任务等级 `S`/`M`/`L` 自动匹配 `models`），或用 `--timeout` 覆盖单次超时秒数。任务到达 `AWAITING_DECISION`、`AWAITING_APPROVAL` 或 `CLOSED` 后，`dispatch` 会拒绝继续派单：`AWAITING_DECISION` 需由操作者运行 `resolve-discussion` 裁决后才能进入 `PLAN_HANDOFF`，`AWAITING_APPROVAL` 仍由本地操作者执行 `approve` 关闭。

## L 级双主管方案讨论隔离

当任务处于 `DISCUSS_CO_LEAD` 阶段派发 `astra`（`gpt-6.2-astra`）时，`dispatch` 会自动：
1. 为 `codex exec` 注入 `-s read-only`，确保方案讨论阶段绝不修改工作区文件；
2. 通过 `-c mcp_servers.workflow-mcp.args=...` 将 `workflow-mcp` 的 `--role` 临时绑定为 `astra`（无需改动 `.codex/config.toml` 默认的 `sol` 身份）。

## 安全护栏

1. **禁止递归接力**：`dispatch` 启动子进程时注入 `AGENTRELAY_DISPATCH_DEPTH=1`；子 Agent 再次调用 `dispatch` 会被直接拒绝，每次确认严格只推进一棒。
2. **日志隔离**：子进程的完整输出写入任务同级的 `logs/` 目录（如 `.agent-workflow/logs/`），命令仅向主控窗口返回精简 JSON 摘要（`to_status`、`next_owner`、耗时、日志路径和不超过 500 字符的阶段摘录）。
3. **Controller 裁决**：目标角色、绑定分支与 `head_sha` 完全由任务文件与 Git 现状决定，模型不能越权指定目标或跳过 `rebind-head`。
4. **单任务互斥锁与超时**：派单期间持有 `.{TASK_ID}.dispatch.lock`，防止同一任务并发重复启动，超时自动终止并提示查看日志。
