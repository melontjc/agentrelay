"""The two project-bound AgentRelay tools over local MCP stdio."""
import argparse
from pathlib import Path
from typing import Literal

from .controller import Controller
from .projects import load_profile
from .protocol import Rejected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--role", required=True)
    args = parser.parse_args()
    try:
        controller = Controller(load_profile(args.profile), args.role)
    except Rejected as exc:
        parser.error(str(exc))

    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError:
        parser.error("install AgentRelay with the 'mcp' extra using Python 3.10 or newer")

    app = FastMCP(
        "workflow-mcp",
        instructions="Read and submit the assigned local task. Use its returned head_sha. "
        "The next owner is started manually. Submit does not approve or merge changes.",
    )

    @app.tool()
    def fetch_task(task_id: str) -> dict:
        """Read your current assigned task, its checkout SHA and handoff context."""
        return controller.fetch_task(task_id)

    @app.tool()
    def submit_handoff(
        task_id: str,
        head_sha: str,
        request_id: str,
        result: str,
        decision: str | None = None,
        outcome: Literal["completed", "blocked"] = "completed",
    ) -> dict:
        """Report the result. Use outcome='blocked' to keep this stage open; in DISCUSS_CO_LEAD pass decision='agree' or 'revise'."""
        return controller.submit_handoff(task_id, head_sha, request_id, result, decision=decision, outcome=outcome)

    app.run(transport="stdio")


if __name__ == "__main__":
    main()
