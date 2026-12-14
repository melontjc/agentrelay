# 官方 CLI 双向按需派单

常规本地工作可以直接完成。需要分工或交叉审查时，发起端可在授权范围内调用 `dispatch`，由当前阶段负责方的官方 CLI 执行一轮。Codex、Antigravity 和本地终端均可发起派单。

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
        "L": {"model": "gpt-6.2-sol", "effort": "medium"},
        "medium": {"model": "gpt-6.2-sol", "effort": "medium"}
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
        "medium": {"model": "gpt-6.2-astra", "effort": "medium"}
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
        "L": {"model": "gemini-4-neon-medium"},
        "medium": {"model": "gemini-4-neon-medium"}
      }
    }
  }
}
```

- `kind` 仅支持 `"codex"`（调用 `codex exec -C <repo> ... <prompt>`）和 `"antigravity"`（调用 `agy -p <prompt> --output-format json ...`）。
- `executable` 必须是真实存在且具有可执行权限的绝对路径；`timeout_seconds` 允许范围 `1..1800`，默认 `300`。
- 未配置 `runners` 时，现有 `fetch_task` / `submit_handoff` / `approve` 流程保持完全兼容。

## 配套项目规则

运行以下命令即可为任意接入项目输出 `AGENTS.md` 规则片段（也可参考 [AGENTS.template.md](../examples/AGENTS.template.md)）：

```sh
agentrelay --profile /absolute/path/to/profile.json workspace-rules
```

任务说明写清目标、允许改动的范围和验收方式即可。派单期间可以并行处理独立工作，避免双方同时修改相同文件或占用同一个构建目录。

## 使用方式

`init --brief` 可以读取文件。临时任务也可以用 `--brief -` 从标准输入读取 UTF-8 文本，只在任务记录中保存一份说明。以下示例适用于使用 UTF-8 管道的 PowerShell 7。

```powershell
'更新 README 中的启动说明，只改该文件，检查命令和链接。' | agentrelay --profile "$HOME\.agentrelay\profiles\demo.json" init DEMO-001 --level S --route solo --from codex --brief -
```

建单时按发起端填写 `--from antigravity` 或 `--from codex`。发起端负责规划和验收，另一端负责实施，双方沿用各自的配置。以下命令派发已建任务的当前阶段。

```sh
agentrelay --profile /absolute/path/to/profile.json dispatch DEMO-001
```

可用 `--dry-run` 预检角色与命令，或用 `--timeout` 覆盖单次超时秒数。运行时固定使用 Medium 档（主角色 Codex 为 `gpt-6.2-sol (medium)`、Antigravity 为 `gemini-4-neon-medium`；`co_lead` 为 `gpt-6.2-astra (medium)`）。允许 `--tier medium`，拒绝 `--tier high` 和通过 `extra_args` 覆写模型、推理强度或配置的尝试。

## L 级双主管方案讨论隔离

当任务处于 `L / discuss` 阶段派发 `astra`（`gpt-6.2-astra (medium)`）时，`dispatch` 会自动：
1. 为 `codex exec` 注入 `-s read-only`，确保方案讨论阶段绝不修改工作区文件；
2. 通过 `-c mcp_servers.workflow-mcp.args=...` 将 `workflow-mcp` 的 `--role` 临时绑定为 `astra`（无需改动 `.codex/config.toml` 默认的 `sol` 身份）。

## 核对派单结果

以本次 `request_id` 对应的回执判断进度。仅当本次请求成功推进阶段时，`advanced` 才为 `true`。

| `outcome` | 含义 | 下一步 |
| --- | --- | --- |
| `completed` | 收到完成回执 | 核对 `advanced`、实际改动与验证结果，再按 `to_status` 继续 |
| `blocked` | 执行方报告阻塞，保留当前阶段 | 处理阻塞后重新派单，使用新的 `request_id` |
| `missing` | 未收到本次请求的回执 | 查看日志、任务记录与工作区，确认原进程已停止后再决定是否重试 |

任务进入 `AWAITING_DECISION`、`AWAITING_APPROVAL` 或 `CLOSED` 后，`dispatch` 拒绝继续派单：`AWAITING_DECISION` 需由操作者运行 `resolve-discussion` 裁决后才能进入 `PLAN_HANDOFF`，只有本地操作者可在核验结果后执行 `approve` 关闭待批任务。关闭任务不会提交或合并代码。

## 安全护栏

1. **禁止递归接力**。每次 `dispatch` 只执行一个阶段，启动子进程时注入 `AGENTRELAY_DISPATCH_DEPTH=1`，拒绝子 Agent 再次派单。
2. **日志隔离**：子进程的完整输出写入任务同级的 `logs/` 目录（如 `.agent-workflow/logs/`），命令仅向主控窗口返回精简 JSON 摘要（`to_status`、`next_owner`、耗时、日志路径和不超过 500 字符的阶段摘录）。
3. **Controller 裁决**：目标角色、绑定分支与 `head_sha` 完全由任务文件与 Git 现状决定，模型不能越权指定目标或跳过 `rebind-head`。
4. **单任务互斥锁与超时**：派单期间持有 `.{TASK_ID}.dispatch.lock`，防止同一任务并发重复启动，超时自动终止并提示查看日志。
