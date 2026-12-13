from contextlib import AsyncExitStack
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from agentrelay.adapters import workspace_config
from agentrelay.controller import Controller
from agentrelay.projects import load_profile
from test_core import TASK_ID, fixture


@unittest.skipUnless(importlib.util.find_spec("mcp"), "requires the installed MCP extra")
class StdioHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_installed_project_stdio_roundtrip(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def connect(stack, profile_path, profile, role):
            config = json.loads(workspace_config("antigravity", profile_path, profile, role))
            server = config["mcpServers"]["workflow-mcp"]
            stderr = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
            read, write = await stack.enter_async_context(stdio_client(StdioServerParameters(
                command=server["command"], args=server["args"], cwd=server["cwd"],
            ), errlog=stderr))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            tools = await session.list_tools()
            self.assertEqual({tool.name for tool in tools.tools}, {"fetch_task", "submit_handoff"})
            return session

        async def call(session, name, arguments):
            reply = await session.call_tool(name, arguments)
            self.assertFalse(reply.isError, reply)
            if reply.structuredContent is not None:
                return reply.structuredContent
            return json.loads(reply.content[0].text)

        with tempfile.TemporaryDirectory(prefix="agentrelay-stdio-") as temp:
            path = fixture(Path(temp).resolve(), "DEMO")
            profile = load_profile(path)
            operator = Controller(profile)
            task = operator.initialize(TASK_ID, "M", "review", "Synthetic stdio brief")
            task_file = profile.repository_root.joinpath(*profile.task_dir, f"{TASK_ID}.md")
            codex_config = workspace_config("codex", path, profile, "sol")
            self.assertIn('args = ["-I", "-m", "agentrelay.mcp"', codex_config)
            self.assertIn('"--role", "sol"', codex_config)
            self.assertIn('default_tools_approval_mode = "prompt"', codex_config)

            async with AsyncExitStack() as stack:
                sol = await connect(stack, path, profile, "sol")
                neon = await connect(stack, path, profile, "neon")
                before = task_file.read_bytes()
                wrong = await neon.call_tool("fetch_task", {"task_id": TASK_ID})
                trigger = await sol.call_tool("start_session", {})
                self.assertTrue(wrong.isError)
                self.assertTrue(trigger.isError)
                self.assertEqual(task_file.read_bytes(), before)

                held = await call(sol, "submit_handoff", {
                    "task_id": TASK_ID, "head_sha": task["head_sha"], "request_id": "hold",
                    "result": "Missing input", "outcome": "blocked",
                })
                self.assertEqual(held["status"], "PROPOSE")
                self.assertEqual(held["outcome"], "blocked")
                self.assertEqual(held["owner"], "sol")

                for session, expected, request, result, previous in (
                    (sol, "REVIEW", "s1", "proposal", "Synthetic stdio brief"),
                    (neon, "FINALIZE", "n1", "counterexample", "proposal"),
                    (sol, "AWAITING_APPROVAL", "s2", "final", "counterexample"),
                ):
                    assigned = await call(session, "fetch_task", {"task_id": TASK_ID})
                    self.assertIn(previous, assigned["context"])
                    self.assertEqual(assigned["head_sha"], task["head_sha"])
                    receipt = await call(session, "submit_handoff", {
                        "task_id": TASK_ID, "head_sha": assigned["head_sha"], "request_id": request, "result": result,
                    })
                    self.assertEqual(receipt["status"], expected)

            self.assertEqual(operator.approve(TASK_ID)["status"], "CLOSED")


if __name__ == "__main__":
    unittest.main()
