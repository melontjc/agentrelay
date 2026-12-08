# 第三方 Agent HUD 接入

AgentRelay 仍在本地任务文件里保存交接和审查结果。独立 Agent HUD 预览从一个明确指定的摘要文件读取项目标识、任务编号、负责角色和当前阶段。

```sh
agentrelay --profile /absolute/path/to/demo.json hud-feed DEMO-001 --output /private/path/status.json --watch
```

摘要每秒原子替换一次，包含协议标记与更新时间。摘要不含任务正文、Git SHA、项目路径、凭证或模型调用权限。读取方拒绝超过 10 秒的旧数据。若项目提交变化，摘要显示「版本已变更」并清空负责角色，操作者可以重新绑定任务后继续。

第三方面板适配基于 Agent HUD v0.7.1，提交 `b3629f14895f43bf1c6872b751b960c23bfab9d5`。改动在独立上游检出分支 `agentrelay/p1-read-only-panel` 完成。预览使用不同的应用标识，标准 Agent HUD 保持原有安装。适配只给 HUD 窗口提供本地摘要，不注册工具、不启动其他 Agent。摘要对照任务阶段；会话、额度等原有数据显示仍使用 Agent HUD 自己的规则。

源版需要 Node.js 24、锁定的 pnpm 依赖和 Rust 工具链。预览在 Agent HUD 的演示模式下渲染，第三方的会话及用量样例均为合成。用预览启动脚本选择配置及任务。退出预览时，脚本停止摘要进程并清理本次临时摘要。

[Agent HUD v0.7.1](https://github.com/jazzenchen/agent-hud-open/releases/tag/v0.7.1)
