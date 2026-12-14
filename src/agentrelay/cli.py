"""Operate AgentRelay tasks and generate workspace MCP configuration."""
import argparse
import json
import sys
from pathlib import Path

from .adapters import workspace_config, workspace_instructions
from .controller import Controller
from .dispatch import dispatch_task
from .hud_feed import publish
from .projects import load_profile
from .protocol import DEFAULT_DISCUSSION_ROUNDS, Rejected
from .setup_project import setup_project


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=False)
    commands = parser.add_subparsers(dest="action", required=True)
    setup = commands.add_parser("setup", help="onboard a local Git repository in one step")
    setup.add_argument("--repo", type=Path, default=Path.cwd())
    setup.add_argument("--project-id", required=True)
    setup.add_argument("--prefix", default=None)
    setup.add_argument("--profile-out", type=Path, default=None)
    setup.add_argument("--implementer", default="sol")
    setup.add_argument("--reviewer", default="neon")
    setup.add_argument("--co-lead", default="astra")
    setup.add_argument("--max-discussion-rounds", type=int, default=DEFAULT_DISCUSSION_ROUNDS)
    setup.add_argument("--codex", type=Path, default=None)
    setup.add_argument("--agy", type=Path, default=None)
    setup.add_argument("--force", action="store_true")
    init = commands.add_parser("init")
    init.add_argument("task_id")
    init.add_argument("--level", choices=["S", "M", "L"], required=True)
    init.add_argument("--route", choices=["solo", "review", "discuss"], required=True)
    init.add_argument("--from", dest="initiator", choices=["codex", "antigravity"], required=True)
    init.add_argument("--brief", type=Path, required=True, help="UTF-8 file path or - for standard input")
    init.add_argument("--max-rounds", type=int, default=None)

    for action in ("status", "approve", "rebind-head"):
        commands.add_parser(action).add_argument("task_id")

    resolve = commands.add_parser("resolve-discussion", help="operator decision when L-level plan discussion hits round limit")
    resolve.add_argument("task_id")
    note_group = resolve.add_mutually_exclusive_group(required=True)
    note_group.add_argument("--note")
    note_group.add_argument("--note-file", type=Path)

    disp = commands.add_parser("dispatch", help="run the current owner's configured official CLI for one stage")
    disp.add_argument("task_id")
    disp.add_argument("--timeout", type=int, default=None)
    disp.add_argument("--tier", choices=["medium"], default=None)
    disp.add_argument("--dry-run", action="store_true")

    hud = commands.add_parser("hud-feed", help="publish read-only task status for a local panel")
    hud.add_argument("task_id")
    hud.add_argument("--output", type=Path, required=True)
    hud.add_argument("--watch", action="store_true")

    config = commands.add_parser("workspace-config")
    config.add_argument("--client", choices=["codex", "antigravity"], required=True)
    config.add_argument("--role", required=True)

    commands.add_parser("workspace-rules", help="print project AGENTS.md rules for optional handoffs")

    args = parser.parse_args()
    try:
        if args.action == "setup":
            result = setup_project(
                repo=args.repo,
                project_id=args.project_id,
                prefix=args.prefix,
                profile_out=args.profile_out,
                implementer=args.implementer,
                reviewer=args.reviewer,
                co_lead=args.co_lead,
                max_discussion_rounds=args.max_discussion_rounds,
                codex_bin=args.codex,
                agy_bin=args.agy,
                force=args.force,
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return
        if args.profile is None:
            parser.error("the following arguments are required: --profile")
        profile = load_profile(args.profile)
        controller = Controller(profile)
        if args.action == "workspace-config":
            print(workspace_config(args.client, args.profile, profile, args.role), end="")
            return
        if args.action == "workspace-rules":
            print(workspace_instructions(args.profile, profile), end="")
            return
        if args.action == "hud-feed":
            publish(controller, args.task_id, args.output, args.watch)
            return
        if args.action == "init":
            result = controller.initialize(
                args.task_id,
                args.level,
                args.route,
                (sys.stdin.buffer.read().decode("utf-8-sig") if args.brief == Path("-")
                 else args.brief.read_text(encoding="utf-8-sig")),
                initiator=args.initiator,
                max_discussion_rounds=args.max_rounds,
            )
        elif args.action == "status":
            result = controller.status(args.task_id)
        elif args.action == "approve":
            result = controller.approve(args.task_id)
        elif args.action == "resolve-discussion":
            note = args.note if args.note is not None else args.note_file.read_text(encoding="utf-8-sig")
            result = controller.resolve_discussion(args.task_id, note)
        elif args.action == "dispatch":
            result = dispatch_task(
                controller,
                args.task_id,
                timeout=args.timeout,
                dry_run=args.dry_run,
                tier=args.tier,
            )
        else:
            result = controller.rebind_head(args.task_id)
        print(json.dumps(result, indent=2, ensure_ascii=False))
    except (Rejected, OSError, UnicodeError) as exc:
        parser.exit(1, f"agentrelay: {exc}\n")


if __name__ == "__main__":
    main()
