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
    """Render ready-to-paste AGENTS.md rules for manager-worker dispatch-first flow and backup handoff."""
    resolved = str(profile_path.resolve())
    max_rounds = profile.max_discussion_rounds
    co_lead = profile.co_lead or "astra"
    return (
        f"# AgentRelay 协作规则（{profile.project_id}）\n\n"
        f"- 项目标识：`{profile.project_id}`（配置文件：`{resolved}`）\n"
        "- 角色分工：\n"
        "  - **Neon（Antigravity）与 Astra（`gpt-6.2-astra`，Codex）为同等地位的技术主管负责人（Co-Leads）**："
        "在 L 级高风险任务中共同对方案质量与项目产出负责；其中 **Neon** 负责主控台需求沟通、方案起草/收敛、派单调度与完工复核，"
        f"**Astra（`{co_lead}`）** 负责 L 级独立架构挑战、风险把关与方案共签（仅在只读沙盒中审阅代码，不直接改代码）。\n"
        "  - **Sol（`gpt-6.2-sol`，Codex）为执行员工（Worker）**：听从主管安排，严格按确定性 6 段施工图落地编码、补写单测、同步规范文档与定向验证。\n"
        "- 默认模式：**「主管拍板 + 优先派单 Codex 施工（Dispatch-First）」**。在保证质量、安全与产出可控的前提下，优先将可规格化、可验证的施工任务派给 Codex 以用足其额度；"
        "`.agent-workflow/HANDOFF.md` 降级为备用手工交班路径（仅在 Codex 额度耗尽/故障或需人工切窗交互时使用）。\n\n"
        "## 1. 日常开发（先定级与派单裁决，再动手）\n\n"
        "收到新需求，主管先用 1～2 句大白话报出「建议等级 + 方案摘要 + 拟派单 Codex 施工（或直连理由）」，"
        "**等用户确认方案后**再动手（采用**方案确认即含派单授权**，用户确认后即可直接建单并派发，无需再单独请示一次派单口令）：\n\n"
        "- **优先派单给 Codex（默认路径）**：\n"
        "  - **M 级（常规功能与重构）**：多文件实现、核心逻辑调整、状态流转、单测补齐、文档同步 → 主管完成侦察与方案拍板，用户确认后默认派单 Codex 施工。\n"
        "  - **规格清晰的 S 级（明确小改）**：目标清晰、文件白名单明确、不依赖现场高频目视调优的独立改动（明确 Bug 修复、单测补充、文案/规则/文档整理）→ 同样优先派单 Codex 施工。\n"
        f"  - **L 级（高风险核心区，双主管方案讨论 + 共签后派单）**：数据库迁移、认证授权、隐私安全、不可逆操作、核心业务规则 → "
        f"先建立 `L / discuss` 任务（默认讨论上限 `{max_rounds}` 轮，可配置 1～5 轮）开展 **Neon ↔ Astra（`gpt-6.2-astra`）方案讨论**：\n"
        "    1. `DISCUSS_LEAD`（Neon 起草/修订技术方案）↔ `DISCUSS_CO_LEAD`（`dispatch` 派发 Astra 以只读沙盒独立挑战与评审，提交 `decision='agree'` 或 `'revise'`）；\n"
        f"    2. 若在 `{max_rounds}` 轮内达成共识（`decision='agree'`），锁定 `plan_agreed_sha` 进入 `PLAN_HANDOFF`；若达轮次上限仍未达成共识，任务暂停为 `AWAITING_DECISION`，"
        f"立即停止并升级交由用户裁决（`agentrelay --profile {resolved} resolve-discussion <TASK_ID> --note \"...\"`）；\n"
        "    3. 共签方案呈报用户确认后，由 **Neon** 将定稿方案转为 6 段确定性施工图提交 `PLAN_HANDOFF`，再由 **Neon** 执行 `dispatch` 派单给 **Sol（`gpt-6.2-sol`）** 施工（`IMPLEMENT`）；\n"
        "    4. Sol 完工后，由 **Neon** 对照共签方案逐行复核 `git diff` 与验证证据（`REVIEW`），确认无误后进入 `AWAITING_APPROVAL` 等待用户最终 `approve`。\n"
        "  - **批量/机械/回归类工作**：批量补单测、样板迁移、多处字段对齐与规范清理 → 优先派单 Codex。\n"
        "- **仅在以下边界由主管直连（不硬派，防止返工或负收益）**：\n"
        "  - **极微改动（约 1～5 行）**：改拼写、调单个常量，或审查 Codex 产物时顺手修 1 行笔误。\n"
        "  - **高频主观视觉/交互共创**：交互原型迭代、肉眼反复微调像素/配色/动效阶段（定稿后的大段落地仍优先派给 Codex）。\n"
        "  - **根因未明的探索性排查与方案比选**：主管先排查定位并拍板方案，定案后再把修复单派给 Codex。\n"
        "  - **异常兜底**：Codex 额度耗尽、环境故障或同一任务连续 2 轮 `BLOCKED` 时，由主管直接接管。\n"
        "- **测试尺度**：单步改动只跑受影响模块的局部测试；全量测试只在最终定稿或合并前跑一次。\n\n"
        "## 2. 备用：无缝交班与接班（Codex 不可用 / 人工切窗时）\n\n"
        "- **交班（用户说「写交接单」「交班」）**：将当前状态精简写入 `.agent-workflow/HANDOFF.md`（覆盖更新），包含：\n"
        "  1. 当前分支、工作目录与 `git status` 概要；\n"
        "  2. 本次目标与关键约束/避坑点；\n"
        "  3. 已完成改动与已验证/未验证的测试；\n"
        "  4. 下一步具体动作（让另一端能直接接着干）。\n"
        "  写完即停，代码改动留在工作区，不要顺手做额外修改。\n"
        "- **接班（用户在另一端说「接手继续」或「按交接单复核」）**：\n"
        "  先读取 `.agent-workflow/HANDOFF.md` 并核对 `git status` / `git diff --stat`，用 2～3 句复述当前进度与下一步，确认无偏差后直接继续（若为复核，则只做审查挑刺、不擅自改代码）。\n\n"
        "## 3. 安全边界与派单调度规范\n\n"
        "### 3.1 派单授权与安全红线\n\n"
        "- 最终 `approve`、提交合并或涉及真实数据的操作，永远由用户亲自确认后执行。\n"
        "- **方案确认即含派单授权**：未获用户确认方案前，严禁未经用户确认擅自改代码或派单；"
        "用户一旦确认方案，即视为授权主管自动建单并执行 `agentrelay --profile "
        f"{resolved} dispatch <TASK_ID>`，无需再次请示派单口令。同一已确认任务内的返工追派或既定分步推进也可直接派发。\n"
        "- **派单期间静默等待与事后强制审查**：执行后台 `dispatch` 后，**主端派单期间严格静默等待**，严禁自行补跑测试、做额外实验、修改代码或擅自改配置重试；"
        "失败时立即停止并向用户汇报。Codex 返回回执后，**主管必须先核查 `git diff`、白名单合规性与验证输出**，确认符合施工图与安全红线后再向用户汇报交付。\n\n"
        "### 3.2 主管派单施工图标准（6 段确定性任务单）\n\n"
        "1. **唯一目标与工作目录/分支**：一句话目标 + 唯一工作目录绝对路径 + 目标分支名。\n"
        "2. **文件白名单与精准锚点**：明确只允许改动的文件及函数/行号区间，避免满仓盲搜。\n"
        "3. **逐项确定性指令**：数据结构、边界条件、交互与文案全部定死，不留自由发挥空间。\n"
        "4. **明确黑名单（禁止项）**：严禁触碰未点名文件/schema/真实库，严禁顺手重构无关代码。\n"
        "5. **唯一验证命令**：精确的 1～2 条串行同步验证命令。\n"
        "6. **结构化短回执**：仅回报 commit SHA、变更文件、实测验证结果、是否阻塞与目标符合性。\n\n"
        "### 3.3 Codex 员工施工执行铁律\n\n"
        "- **任务单即唯一上下文**：直接 `fetch_task` 并按白名单读相关代码施工，跳过全仓无关文档冷启动。\n"
        "- **严格白名单，严禁加戏**：只改白名单内文件，不顺手重构无关代码或修改未点名文档。\n"
        "- **串行同步验证，严禁后台轮询**：按任务单验证命令逐条串行同步执行，严禁并发碰撞或高频轮询。\n"
        "- **2 次止损，遇阻即停**：同一编译/测试错误最多修 2 轮；缺信息或环境锁死立即 `submit_handoff` 汇报 `BLOCKED`。\n"
    )
