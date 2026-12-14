# 任务协议 v1

每个项目通过本地可信 JSON 配置绑定一个 Git 根目录、任务目录、任务编号前缀以及角色映射（必选 `implementer`、`reviewer`，可选 `co_lead`；并可配置 `max_discussion_rounds`，默认 `3`，范围 `1..5`）。项目标识与任务编号的组合确定任务身份。不同项目可按配置使用相同的任务编号。工作区启动的每个工具实例只绑定一个项目和一个角色。

每项任务保存为一份 `<任务编号>.md`。开头是受限 YAML frontmatter，每行一个键与一个 JSON 字面量。文件记录协议版本、项目与任务标识、风险级别、路线、阶段、主管角色（`manager`）、当前阶段角色（`owner`）、分支、初始 SHA、当前绑定 SHA、审查 SHA 和提交回执；对于 `discuss` 路线，额外记录当前讨论轮次（`discussion_round`）、轮次上限（`max_discussion_rounds`）和共签 SHA（`plan_agreed_sha`）。旧 v1 缺少 `manager` 的任务保持可读并沿用旧角色映射；新任务均持久化 `manager`，仍拒绝未知字段和非法 `manager`。正文保留任务说明、各阶段文字及本地批准/裁决记录。P0 合成文件继续留在原审计目录，v1 对不同结构或未知版本报错。

| 路线 | 可用等级 | 状态顺序 |
|---|---|---|
| `solo` | S、M | 对端执行（`IMPLEMENT`）→ 等人工确认 → 完成 |
| `review` | M | 对端提案（`PROPOSE`）→ 主管审查（`REVIEW`）→ 对端收敛（`FINALIZE`）→ 等人工确认 → 完成 |
| `discuss` | L | `DISCUSS_LEAD`（主管）↔ `DISCUSS_CO_LEAD`（`co_lead`，传入 `decision='agree'\|'revise'`，上限 1～5 轮）→（若达上限未共识则暂停为 `AWAITING_DECISION` 由操作者 `resolve-discussion` 裁决）→ `PLAN_HANDOFF`（主管锁定 `plan_agreed_sha` 并编写施工图）→ `IMPLEMENT`（对端）→ `REVIEW`（主管）→ 等人工确认 → 完成 |

提交使用 `fetch_task` 返回的 `head_sha` 和独立请求 ID。`DISCUSS_CO_LEAD` 阶段完成交接时必须显式传入 `decision`（`"agree"` 或 `"revise"`），其余阶段禁止传入 `decision`。原样重试只记录一次，复用 ID 更改内容、结果类别或 `decision` 会失败。`plan_agreed_sha` 表示两位主管已就该提交的方案达成共识（或由操作者裁决锁定），`reviewed_sha` 表示审查人已复核该提交，最后的批准由本地操作者执行。切换分支或修改 HEAD 后须由本地操作者重新绑定，清空当前审查 SHA 与共签 SHA，讨论轮次重置为 `1`，从首阶段重跑。历史正文和回执保留。

`submit_handoff` 的 `outcome` 可选。完成时使用 `completed`，阻塞时使用 `blocked` 并说明原因。旧客户端可在回执中单列 `BLOCKED` 或 `BLOCKED: 原因`。否定标记如 `BLOCKED: false` 和 `BLOCKED：否` 表示未阻塞。

阻塞回执将自身的 `status` 记为 `BLOCKED`，保留任务阶段、负责人、讨论轮次、共签 SHA 和审查 SHA。此时 `next_action` 为 `resolve_blocker`，无法批准。解决问题后用新的请求 ID 重试。只有成功完成审查才会写入本轮审查 SHA，最后由本地操作者批准。

旧版已进入待批阶段的任务，若本轮推进阶段的回执中有明确阻塞标记，`next_action` 显示 `review_legacy_blocker` 并拒绝批准。核查并解决阻塞后重新建单，旧记录保留。处理新格式的阻塞回执前，重启仍在运行的旧版 MCP 实例。

任务目录逐层拒绝符号链接，任务文件与锁拒绝非普通文件和硬链接。写入按任务加文件锁，通过同目录原子替换提交。项目目录及配置由当前系统用户信任，各项目之间的保护针对经 AgentRelay 的访问。项目任务目录下的隐藏 `.*.lock` 是互斥使用的文件，当前进程释放锁后可重新使用。项目可将这类文件以及 `.*.tmp` 忽略于 Git。

两个 MCP 工具（`fetch_task`、`submit_handoff`）传输任务上下文和结果。用户承担最终批准、分歧裁决（`resolve-discussion`）和合并，试点没有命令执行、自动启动模型、账号轮换或项目跨根选择的工具。
