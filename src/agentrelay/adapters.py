"""Generate workspace-scoped client configuration without installing it."""
import json
import sys

from .protocol import Rejected

TOOLS = ("fetch_task", "submit_handoff")


def workspace_config(client, profile_path, profile, role):
    if not profile.accepts_role(role):
        raise Rejected("role is not configured for this project")
    args = ["-I", "-m", "agentrelay.mcp", "--profile", str(profile_path.resolve()), "--role", role]
    encode = json.dumps
    if client == "codex":
        return (
            "[mcp_servers.workflow-mcp]\n"
            f"command = {encode(sys.executable)}\n"
            f"args = {encode(args)}\n"
            f"cwd = {encode(str(profile.repository_root))}\n"
            f"enabled_tools = {encode(TOOLS)}\n"
            'default_tools_approval_mode = "prompt"\n'
        )
    if client == "antigravity":
        return json.dumps({"mcpServers": {"workflow-mcp": {
            "command": sys.executable,
            "args": args,
            "cwd": str(profile.repository_root),
            "enabledTools": TOOLS,
        }}}, indent=2) + "\n"
    raise Rejected("unsupported client")


def workspace_instructions(profile_path, profile):
    """Generate project rules for local work and optional handoffs."""
    resolved = str(profile_path.resolve())
    return f"""# AgentRelay 协作规则（{profile.project_id}）

## 自主执行

- 发起端负责方案、实施、验证和交付。目标明确、可回退的本地工作直接做，自主选择工具和 Skill。
- 遇到问题先排查。只有关键决策存在实质分歧、缺少必要信息或需要授权时才询问用户。

## 按需协作

- 可独立完成的工作直接处理。需要协作时，以 `{resolved}` 建单，按发起端填写 `--from codex` 或 `--from antigravity`。
- 任务单写清目标、修改范围和验收方式。接单端只处理当前阶段，回报实际改动、验证结果和阻塞原因。
- 高风险核心改动可建 `L / discuss` 任务，与联合技术主管（`co_lead` / `gpt-6.2-astra`）在只读沙盒完成多轮方案共签后再派单实施；达轮次上限分歧时由用户执行 `resolve-discussion` 裁决。
- 独立任务可并行，避免同时写入同一文件或共用构建目录。接管前确认对端已停止，交付前核对变更和回执。
- 用户要求交班时将进度、未验证项和下一步写入 `.agent-workflow/HANDOFF.md`，接班时核对工作区。仅要求复核时只读。

## 质量与安全

- 保护已有修改，按影响范围验证，说明未验证项。遵守全局文件删除和大文件下载规则。
- 高风险、不可逆或涉及真实数据的操作，以及 `approve`、提交、合并，都须用户明确授权。
"""
