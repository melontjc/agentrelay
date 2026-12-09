from contextlib import suppress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agentrelay._fs import lock_file, unlock_file
from agentrelay.adapters import workspace_instructions
from agentrelay.controller import Controller
from agentrelay.dispatch import DISPATCH_DEPTH_ENV, dispatch_task
from agentrelay.projects import load_profile
from agentrelay.protocol import Rejected

TASK_ID = "TASK-001"
SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")


def git(root, *args):
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.check_output(
        ["git", "-C", str(root), "-c", "user.name=AgentRelay Tests",
         "-c", "user.email=agentrelay-tests@example.invalid", "-c", "commit.gpgsign=false",
         "-c", f"core.hooksPath={os.devnull}", *args],
        env=environment,
        encoding="utf-8",
    ).strip()


def write_mock_runner(path: Path, body: str) -> Path:
    if os.name == "nt":
        py_path = path.with_suffix(".py")
        cmd_path = path.with_suffix(".cmd")
        py_path.write_text(body, encoding="utf-8")
        cmd_path.write_text(
            f'@echo off\r\n"{sys.executable}" "%~dp0{py_path.name}" %*\r\n',
            encoding="utf-8",
        )
        return cmd_path
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    os.chmod(path, 0o700)
    return path


MOCK_RUNNER_CODE = f"""
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, {SRC_DIR!r})
from agentrelay.adapters import workspace_instructions
from agentrelay.controller import Controller
from agentrelay.projects import load_profile

mode = sys.argv[1]
if mode == "exec":
    # codex exec -C <repo> <prompt>
    prompt = sys.argv[-1]
elif mode == "-p":
    # agy -p <prompt> --output-format json
    prompt = sys.argv[2]
else:
    sys.exit(2)

role = re.search(r"role '([^']+)'", prompt).group(1)
task_id = re.search(r"AgentRelay task '([^']+)'", prompt).group(1)
head_sha = re.search(r"head_sha='([0-9a-f]{{40}})'", prompt).group(1)
request_id = re.search(r"request_id='([^']+)'", prompt).group(1)
profile_path = Path(os.environ["MOCK_PROFILE_PATH"])

print("NOISY_STDOUT_TOKEN_DO_NOT_LEAK", os.environ.get("AGENTRELAY_DISPATCH_DEPTH"))
print("NOISY_STDERR_TOKEN_DO_NOT_LEAK", file=sys.stderr)

controller = Controller(load_profile(profile_path), role=role)
controller.fetch_task(task_id)
controller.submit_handoff(
    task_id,
    head_sha,
    request_id,
    f"Completed stage by {{role}} via {{mode}}.",
)
"""

SLEEP_RUNNER_CODE = """
import sys
import time

time.sleep(3)
"""


class DispatchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agentrelay-dispatch-")
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name).resolve()
        self.repo = self.temp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "commit", "-qm", "Synthetic base", "--allow-empty")

        self.codex_runner = write_mock_runner(self.temp / "mock-codex", MOCK_RUNNER_CODE)
        self.agy_runner = write_mock_runner(self.temp / "mock-agy", MOCK_RUNNER_CODE)
        self.sleep_runner = write_mock_runner(self.temp / "mock-sleep", SLEEP_RUNNER_CODE)

        self.profile_path = self.temp / "profile.json"
        self.write_profile({
            "sol": {"kind": "codex", "executable": str(self.codex_runner), "timeout_seconds": 30},
            "neon": {"kind": "antigravity", "executable": str(self.agy_runner), "timeout_seconds": 30},
        })
        self.profile = load_profile(self.profile_path)
        self.operator = Controller(self.profile)
        self.task = self.operator.initialize(TASK_ID, "M", "review", "Synthetic dispatch goal.")

    def write_profile(self, runners):
        data = {
            "project_id": "ALPHA",
            "repository_root": str(self.repo),
            "task_dir": ".agent-workflow/tasks",
            "task_id_prefix": "TASK",
            "roles": {"implementer": "sol", "reviewer": "neon"},
        }
        if runners is not None:
            data["runners"] = runners
        self.profile_path.write_text(json.dumps(data), encoding="utf-8")

    def test_runner_profile_validation_and_backward_compatibility(self):
        # Omitting runners remains valid for profiles that do not use dispatch.
        no_runners_path = self.temp / "no-runners.json"
        no_runners_path.write_text(json.dumps({
            "project_id": "ALPHA",
            "repository_root": str(self.repo),
            "task_dir": ".agent-workflow/tasks",
            "task_id_prefix": "TASK",
            "roles": {"implementer": "sol", "reviewer": "neon"},
        }), encoding="utf-8")
        plain = load_profile(no_runners_path)
        with self.assertRaises(Rejected):
            plain.runner_for("sol")

        non_exec = self.temp / ("non-exec.txt" if os.name == "nt" else "non-exec")
        non_exec.write_text("#!/bin/sh\n", encoding="utf-8")
        if os.name != "nt":
            os.chmod(non_exec, 0o600)

        bad_cases = [
            {"unknown": {"kind": "codex", "executable": str(self.codex_runner)}},
            {"sol": {"kind": "other", "executable": str(self.codex_runner)}},
            {"sol": {"kind": "codex", "executable": "relative/codex"}},
            {"sol": {"kind": "codex", "executable": str(non_exec)}},
            {"sol": {"kind": "codex", "executable": str(self.codex_runner), "extra_args": ["--ok", 1]}},
            {"sol": {"kind": "codex", "executable": str(self.codex_runner), "timeout_seconds": 0}},
            {"sol": {"kind": "codex", "executable": str(self.codex_runner), "timeout_seconds": True}},
        ]
        for bad in bad_cases:
            bad_path = self.temp / "bad-profile.json"
            bad_path.write_text(json.dumps({
                "project_id": "ALPHA",
                "repository_root": str(self.repo),
                "task_dir": ".agent-workflow/tasks",
                "task_id_prefix": "TASK",
                "roles": {"implementer": "sol", "reviewer": "neon"},
                "runners": bad,
            }), encoding="utf-8")
            with self.assertRaises(Rejected):
                load_profile(bad_path)

    def test_discuss_dry_run_configures_read_only_and_co_lead_role(self):
        discuss_profile_path = self.temp / "discuss-profile.json"
        discuss_profile_path.write_text(
            json.dumps({
                "project_id": "ALPHA",
                "repository_root": str(self.repo),
                "task_dir": ".agent-workflow/tasks",
                "task_id_prefix": "TASK",
                "roles": {"implementer": "sol", "reviewer": "neon", "co_lead": "astra"},
                "max_discussion_rounds": 3,
                "runners": {
                    "sol": {
                        "kind": "codex",
                        "executable": str(self.codex_runner),
                        "models": {"L": {"model": "gpt-6.2-sol", "effort": "high"}},
                    },
                    "astra": {
                        "kind": "codex",
                        "executable": str(self.codex_runner),
                        "models": {
                            "L": {"model": "gpt-6.2-astra", "effort": "medium"},
                            "high": {"model": "gpt-6.2-astra", "effort": "high"},
                        },
                    },
                    "neon": {
                        "kind": "antigravity",
                        "executable": str(self.agy_runner),
                        "models": {"L": {"model": "gemini-4-neon-high"}},
                    },
                },
            }),
            encoding="utf-8",
        )
        profile = load_profile(discuss_profile_path)
        operator = Controller(profile)
        l_task = operator.initialize("TASK-020", "L", "discuss", "High-risk billing refactor")

        lead_plan = dispatch_task(operator, "TASK-020", dry_run=True)
        self.assertEqual(lead_plan["role"], "neon")
        self.assertEqual(lead_plan["from_status"], "DISCUSS_LEAD")
        self.assertEqual(lead_plan["discussion_round"], 1)
        self.assertIn("discussion round 1/3", lead_plan["command"][2])

        Controller(profile, "neon").submit_handoff("TASK-020", l_task["head_sha"], "lead-1", "Draft plan")
        co_plan = dispatch_task(operator, "TASK-020", dry_run=True)
        self.assertEqual(co_plan["role"], "astra")
        self.assertEqual(co_plan["selected_model"], "gpt-6.2-astra (medium)")
        self.assertIn('model_reasoning_effort="medium"', co_plan["command"])
        self.assertEqual(co_plan["from_status"], "DISCUSS_CO_LEAD")
        self.assertIn("-s", co_plan["command"])
        self.assertEqual(co_plan["command"][co_plan["command"].index("-s") + 1], "read-only")
        self.assertIn('mcp_servers.workflow-mcp.default_tools_approval_mode="approve"', co_plan["command"])
        mcp_override = [arg for arg in co_plan["command"] if arg.startswith("mcp_servers.workflow-mcp.args=")]
        self.assertEqual(len(mcp_override), 1)
        self.assertIn('"--role", "astra"', mcp_override[0])
        self.assertIn("decision='agree'", co_plan["command"][-1])
        self.assertIn("decision='revise'", co_plan["command"][-1])

        co_plan_high = dispatch_task(operator, "TASK-020", dry_run=True, tier="high")
        self.assertEqual(co_plan_high["selected_model"], "gpt-6.2-astra (high)")
        self.assertIn('model_reasoning_effort="high"', co_plan_high["command"])

    def test_discuss_end_to_end_dispatch_and_awaiting_decision_guard(self):
        discuss_runner_code = f"""
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, {SRC_DIR!r})
from agentrelay.controller import Controller
from agentrelay.projects import load_profile

mode = sys.argv[1]
prompt = sys.argv[-1] if mode == "exec" else sys.argv[2]
role = re.search(r"role '([^']+)'", prompt).group(1)
task_id = re.search(r"AgentRelay task '([^']+)'", prompt).group(1)
head_sha = re.search(r"head_sha='([0-9a-f]{{40}})'", prompt).group(1)
request_id = re.search(r"request_id='([^']+)'", prompt).group(1)
profile_path = Path(os.environ["MOCK_PROFILE_PATH"])

controller = Controller(load_profile(profile_path), role=role)
task = controller.fetch_task(task_id)
decision = None
if task["status"] == "DISCUSS_CO_LEAD":
    decision = "revise" if task["discussion_round"] == 1 else "agree"
controller.submit_handoff(
    task_id,
    head_sha,
    request_id,
    f"Stage {{task['status']}} round={{task.get('discussion_round')}} by {{role}}",
    decision=decision,
)
"""
        codex_d = write_mock_runner(self.temp / "mock-codex-discuss", discuss_runner_code)
        agy_d = write_mock_runner(self.temp / "mock-agy-discuss", discuss_runner_code)
        discuss_profile = self.temp / "discuss-e2e.json"
        discuss_profile.write_text(
            json.dumps({
                "project_id": "ALPHA",
                "repository_root": str(self.repo),
                "task_dir": ".agent-workflow/tasks",
                "task_id_prefix": "TASK",
                "roles": {"implementer": "sol", "reviewer": "neon", "co_lead": "astra"},
                "max_discussion_rounds": 2,
                "runners": {
                    "sol": {"kind": "codex", "executable": str(codex_d), "timeout_seconds": 30},
                    "astra": {"kind": "codex", "executable": str(codex_d), "timeout_seconds": 30},
                    "neon": {"kind": "antigravity", "executable": str(agy_d), "timeout_seconds": 30},
                },
            }),
            encoding="utf-8",
        )
        profile = load_profile(discuss_profile)
        operator = Controller(profile)
        operator.initialize("TASK-021", "L", "discuss", "E2E discuss flow")

        with patch.dict(os.environ, {"MOCK_PROFILE_PATH": str(discuss_profile)}):
            s1 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s1["from_status"], s1["to_status"], s1["next_owner"]), ("DISCUSS_LEAD", "DISCUSS_CO_LEAD", "astra"))
            s2 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s2["from_status"], s2["to_status"], s2["discussion_round"]), ("DISCUSS_CO_LEAD", "DISCUSS_LEAD", 2))
            s3 = dispatch_task(operator, "TASK-021")
            self.assertEqual(s3["to_status"], "DISCUSS_CO_LEAD")
            s4 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s4["to_status"], s4["next_owner"]), ("PLAN_HANDOFF", "neon"))
            s5 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s5["to_status"], s5["next_owner"]), ("IMPLEMENT", "sol"))
            s6 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s6["to_status"], s6["next_owner"]), ("REVIEW", "neon"))
            s7 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s7["to_status"], s7["next_action"]), ("AWAITING_APPROVAL", "approve_manually"))

        # Deadlock -> AWAITING_DECISION blocks dispatch until resolve_discussion.
        operator.initialize("TASK-022", "L", "discuss", "Deadlock dispatch guard", max_discussion_rounds=1)
        with patch.dict(os.environ, {"MOCK_PROFILE_PATH": str(discuss_profile)}):
            dispatch_task(operator, "TASK-022")
            deadlock = dispatch_task(operator, "TASK-022")
            self.assertEqual(deadlock["to_status"], "AWAITING_DECISION")
            with self.assertRaises(Rejected):
                dispatch_task(operator, "TASK-022")
            operator.resolve_discussion("TASK-022", "User approved plan A.")
            resumed = dispatch_task(operator, "TASK-022")
            self.assertEqual((resumed["from_status"], resumed["to_status"]), ("PLAN_HANDOFF", "IMPLEMENT"))

    def test_anti_recursion_guard_blocks_nested_dispatch(self):
        with patch.dict(os.environ, {DISPATCH_DEPTH_ENV: "1"}):
            with self.assertRaises(Rejected):
                dispatch_task(self.operator, TASK_ID)

    def test_dry_run_builds_official_codex_and_antigravity_commands(self):
        codex_plan = dispatch_task(self.operator, TASK_ID, dry_run=True)
        self.assertTrue(codex_plan["dry_run"])
        self.assertEqual(codex_plan["role"], "sol")
        self.assertEqual(codex_plan["runner_kind"], "codex")
        self.assertEqual(codex_plan["command"][:4], [str(self.codex_runner), "exec", "-C", str(self.repo)])
        self.assertIn('mcp_servers.workflow-mcp.default_tools_approval_mode="approve"', codex_plan["command"])
        self.assertTrue(any("agentrelay.mcp" in arg for arg in codex_plan["command"]))

        Controller(self.profile, "sol").submit_handoff(
            TASK_ID, self.task["head_sha"], "prep-1", "Proposal"
        )
        agy_plan = dispatch_task(self.operator, TASK_ID, dry_run=True)
        self.assertEqual(agy_plan["role"], "neon")
        self.assertEqual(agy_plan["runner_kind"], "antigravity")
        self.assertEqual(agy_plan["command"][0], str(self.agy_runner))
        self.assertEqual(agy_plan["command"][1], "-p")
        self.assertEqual(agy_plan["command"][3:6], ["--output-format", "json", "--settings"])
        self.assertIn("mcp(workflow-mcp/fetch_task)", agy_plan["command"][6])

    def test_dispatch_prompt_includes_execution_discipline(self):
        plan = dispatch_task(self.operator, TASK_ID, dry_run=True)
        prompt = plan["command"][-1]
        self.assertIn("sole source of truth", prompt)
        self.assertIn("strictly sequentially in the foreground", prompt)
        self.assertIn("at most 2 failed fix attempts", prompt)
        self.assertIn("BLOCKED", prompt)

    def test_bidirectional_dispatch_roundtrip_and_log_isolation(self):
        with patch.dict(os.environ, {"MOCK_PROFILE_PATH": str(self.profile_path)}):
            first = dispatch_task(self.operator, TASK_ID)
            self.assertEqual(first["dispatched_role"], "sol")
            self.assertEqual(first["runner_kind"], "codex")
            self.assertEqual(first["from_status"], "PROPOSE")
            self.assertEqual(first["to_status"], "REVIEW")
            self.assertEqual(first["next_owner"], "neon")
            self.assertTrue(first["advanced"])
            self.assertIn("Completed stage by sol via exec.", first["summary"])
            self.assertNotIn("NOISY_STDOUT_TOKEN_DO_NOT_LEAK", first["summary"])
            self.assertNotIn("NOISY_STDERR_TOKEN_DO_NOT_LEAK", first["summary"])

            first_log = Path(first["log_path"]).read_text(encoding="utf-8")
            self.assertIn("NOISY_STDOUT_TOKEN_DO_NOT_LEAK 1", first_log)
            self.assertIn("NOISY_STDERR_TOKEN_DO_NOT_LEAK", first_log)

            second = dispatch_task(self.operator, TASK_ID)
            self.assertEqual(second["dispatched_role"], "neon")
            self.assertEqual(second["runner_kind"], "antigravity")
            self.assertEqual(second["from_status"], "REVIEW")
            self.assertEqual(second["to_status"], "FINALIZE")
            self.assertEqual(second["next_owner"], "sol")
            self.assertTrue(second["advanced"])
            self.assertIn("Completed stage by neon via -p.", second["summary"])
            self.assertNotIn("NOISY_STDOUT_TOKEN_DO_NOT_LEAK", second["summary"])

            second_log = Path(second["log_path"]).read_text(encoding="utf-8")
            self.assertIn("NOISY_STDOUT_TOKEN_DO_NOT_LEAK 1", second_log)

    def test_rejects_terminal_stale_head_and_missing_runner(self):
        sol = Controller(self.profile, "sol")
        neon = Controller(self.profile, "neon")
        sol.submit_handoff(TASK_ID, self.task["head_sha"], "r1", "draft")
        neon.submit_handoff(TASK_ID, self.task["head_sha"], "r2", "review")
        sol.submit_handoff(TASK_ID, self.task["head_sha"], "r3", "final")

        # AWAITING_APPROVAL cannot be dispatched.
        with self.assertRaises(Rejected):
            dispatch_task(self.operator, TASK_ID)

        # Stale HEAD cannot be dispatched.
        git(self.repo, "commit", "-qm", "Advance head", "--allow-empty")
        with self.assertRaises(Rejected):
            dispatch_task(self.operator, TASK_ID)

        # Rebind and close -> CLOSED cannot be dispatched.
        self.operator.rebind_head(TASK_ID)
        new_head = self.operator.status(TASK_ID)["head_sha"]
        sol.submit_handoff(TASK_ID, new_head, "r4", "draft2")
        neon.submit_handoff(TASK_ID, new_head, "r5", "review2")
        sol.submit_handoff(TASK_ID, new_head, "r6", "final2")
        self.operator.approve(TASK_ID)
        with self.assertRaises(Rejected):
            dispatch_task(self.operator, TASK_ID)

    def test_timeout_guard(self):
        self.write_profile({
            "sol": {"kind": "codex", "executable": str(self.sleep_runner), "timeout_seconds": 1},
        })
        operator = Controller(load_profile(self.profile_path))
        with self.assertRaises(Rejected) as ctx:
            dispatch_task(operator, TASK_ID)
        self.assertIn("timed out", str(ctx.exception))

    def test_concurrent_dispatch_lock_guard(self):
        lock_path = self.repo / ".agent-workflow" / "tasks" / f".{TASK_ID}.dispatch.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            lock_file(fd, nonblocking=True)
            with self.assertRaises(Rejected) as ctx:
                dispatch_task(self.operator, TASK_ID)
            self.assertIn("already in progress", str(ctx.exception))
        finally:
            with suppress(OSError):
                unlock_file(fd)
            os.close(fd)

    def test_workspace_rules_includes_project_triage_and_dispatch(self):
        rules = workspace_instructions(self.profile_path, self.profile)
        self.assertIn("ALPHA", rules)
        self.assertIn(str(self.profile_path.resolve()), rules)
        self.assertIn("HANDOFF.md", rules)
        self.assertIn("S 级", rules)
        self.assertIn("M 级", rules)
        self.assertIn("L 级", rules)
        self.assertIn("写交接单", rules)
        self.assertIn("接手继续", rules)
        self.assertIn("dispatch <TASK_ID>", rules)
        self.assertIn("严禁未经用户确认", rules)
        self.assertIn("派单期间严格静默等待", rules)
        self.assertIn("主管", rules)
        self.assertIn("优先派单", rules)
        self.assertIn("方案确认即含派单授权", rules)
        self.assertIn("git diff", rules)
        self.assertIn("Astra", rules)
        self.assertIn("gpt-6.2-astra", rules)
        self.assertIn("resolve-discussion", rules)

    def test_level_and_tier_model_selection_for_codex_and_antigravity(self):
        self.write_profile({
            "sol": {
                "kind": "codex",
                "executable": str(self.codex_runner),
                "timeout_seconds": 30,
                "models": {
                    "M": {"model": "gpt-6.2-sol", "effort": "medium"},
                    "L": {"model": "gpt-6.2-sol", "effort": "high"},
                    "medium": {"model": "gpt-6.2-sol", "effort": "medium"},
                    "high": {"model": "gpt-6.2-sol", "effort": "high"},
                },
            },
            "neon": {
                "kind": "antigravity",
                "executable": str(self.agy_runner),
                "timeout_seconds": 30,
                "models": {
                    "M": {"model": "gemini-4-neon-medium"},
                    "L": {"model": "gemini-4-neon-high"},
                    "medium": {"model": "gemini-4-neon-medium"},
                    "high": {"model": "gemini-4-neon-high"},
                },
            },
        })
        operator = Controller(load_profile(self.profile_path))

        codex_m = dispatch_task(operator, TASK_ID, dry_run=True)
        self.assertEqual(codex_m["selected_model"], "gpt-6.2-sol (medium)")
        self.assertEqual(
            codex_m["command"][4:8],
            ["-m", "gpt-6.2-sol", "-c", 'model_reasoning_effort="medium"'],
        )

        codex_h = dispatch_task(operator, TASK_ID, dry_run=True, tier="high")
        self.assertEqual(codex_h["selected_model"], "gpt-6.2-sol (high)")
        self.assertEqual(
            codex_h["command"][4:8],
            ["-m", "gpt-6.2-sol", "-c", 'model_reasoning_effort="high"'],
        )

        with self.assertRaises(Rejected):
            dispatch_task(operator, TASK_ID, dry_run=True, tier="invalid")

        Controller(load_profile(self.profile_path), "sol").submit_handoff(
            TASK_ID, self.task["head_sha"], "model-prep-1", "Proposal"
        )
        agy_m = dispatch_task(operator, TASK_ID, dry_run=True)
        self.assertEqual(agy_m["selected_model"], "gemini-4-neon-medium")
        self.assertEqual(agy_m["command"][-2:], ["--model", "gemini-4-neon-medium"])

        agy_h = dispatch_task(operator, TASK_ID, dry_run=True, tier="high")
        self.assertEqual(agy_h["selected_model"], "gemini-4-neon-high")
        self.assertEqual(agy_h["command"][-2:], ["--model", "gemini-4-neon-high"])

        # Reject invalid model specs in profile.
        for bad_models in (
            {"Z": {"model": "gpt-6.2-sol"}},
            {"M": {"model": "bad model!"}},
            {"M": {"model": "gpt-6.2-sol", "effort": "extreme"}},
            {"M": {"effort": "medium"}},
        ):
            bad_path = self.temp / "bad-models.json"
            bad_path.write_text(json.dumps({
                "project_id": "ALPHA",
                "repository_root": str(self.repo),
                "task_dir": ".agent-workflow/tasks",
                "task_id_prefix": "TASK",
                "roles": {"implementer": "sol", "reviewer": "neon"},
                "runners": {
                    "sol": {
                        "kind": "codex",
                        "executable": str(self.codex_runner),
                        "models": bad_models,
                    }
                },
            }), encoding="utf-8")
            with self.assertRaises(Rejected):
                load_profile(bad_path)

    def test_discuss_dry_run_configures_read_only_and_co_lead_role(self):
        discuss_profile_path = self.temp / "discuss-profile.json"
        discuss_profile_path.write_text(
            json.dumps({
                "project_id": "ALPHA",
                "repository_root": str(self.repo),
                "task_dir": ".agent-workflow/tasks",
                "task_id_prefix": "TASK",
                "roles": {"implementer": "sol", "reviewer": "neon", "co_lead": "astra"},
                "max_discussion_rounds": 3,
                "runners": {
                    "sol": {
                        "kind": "codex",
                        "executable": str(self.codex_runner),
                        "models": {"L": {"model": "gpt-6.2-sol", "effort": "high"}},
                    },
                    "astra": {
                        "kind": "codex",
                        "executable": str(self.codex_runner),
                        "models": {
                            "L": {"model": "gpt-6.2-astra", "effort": "medium"},
                            "high": {"model": "gpt-6.2-astra", "effort": "high"},
                        },
                    },
                    "neon": {
                        "kind": "antigravity",
                        "executable": str(self.agy_runner),
                        "models": {"L": {"model": "gemini-4-neon-high"}},
                    },
                },
            }),
            encoding="utf-8",
        )
        profile = load_profile(discuss_profile_path)
        operator = Controller(profile)
        l_task = operator.initialize("TASK-020", "L", "discuss", "High-risk billing refactor")

        lead_plan = dispatch_task(operator, "TASK-020", dry_run=True)
        self.assertEqual(lead_plan["role"], "neon")
        self.assertEqual(lead_plan["from_status"], "DISCUSS_LEAD")
        self.assertEqual(lead_plan["discussion_round"], 1)
        self.assertIn("discussion round 1/3", lead_plan["command"][2])

        Controller(profile, "neon").submit_handoff("TASK-020", l_task["head_sha"], "lead-1", "Draft plan")
        co_plan = dispatch_task(operator, "TASK-020", dry_run=True)
        self.assertEqual(co_plan["role"], "astra")
        self.assertEqual(co_plan["selected_model"], "gpt-6.2-astra (medium)")
        self.assertIn('model_reasoning_effort="medium"', co_plan["command"])
        self.assertEqual(co_plan["from_status"], "DISCUSS_CO_LEAD")
        self.assertIn("-s", co_plan["command"])
        self.assertEqual(co_plan["command"][co_plan["command"].index("-s") + 1], "read-only")
        self.assertIn('mcp_servers.workflow-mcp.default_tools_approval_mode="approve"', co_plan["command"])
        mcp_override = [arg for arg in co_plan["command"] if arg.startswith("mcp_servers.workflow-mcp.args=")]
        self.assertEqual(len(mcp_override), 1)
        self.assertIn('"--role", "astra"', mcp_override[0])
        self.assertIn("decision='agree'", co_plan["command"][-1])
        self.assertIn("decision='revise'", co_plan["command"][-1])

        co_plan_high = dispatch_task(operator, "TASK-020", dry_run=True, tier="high")
        self.assertEqual(co_plan_high["selected_model"], "gpt-6.2-astra (high)")
        self.assertIn('model_reasoning_effort="high"', co_plan_high["command"])

    def test_discuss_end_to_end_dispatch_and_awaiting_decision_guard(self):
        discuss_runner_code = f"""
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, {SRC_DIR!r})
from agentrelay.controller import Controller
from agentrelay.projects import load_profile

mode = sys.argv[1]
prompt = sys.argv[-1] if mode == "exec" else sys.argv[2]
role = re.search(r"role '([^']+)'", prompt).group(1)
task_id = re.search(r"AgentRelay task '([^']+)'", prompt).group(1)
head_sha = re.search(r"head_sha='([0-9a-f]{{40}})'", prompt).group(1)
request_id = re.search(r"request_id='([^']+)'", prompt).group(1)
profile_path = Path(os.environ["MOCK_PROFILE_PATH"])

controller = Controller(load_profile(profile_path), role=role)
task = controller.fetch_task(task_id)
decision = None
if task["status"] == "DISCUSS_CO_LEAD":
    decision = "revise" if task["discussion_round"] == 1 else "agree"
controller.submit_handoff(
    task_id,
    head_sha,
    request_id,
    f"Stage {{task['status']}} round={{task.get('discussion_round')}} by {{role}}",
    decision=decision,
)
"""
        codex_d = write_mock_runner(self.temp / "mock-codex-discuss", discuss_runner_code)
        agy_d = write_mock_runner(self.temp / "mock-agy-discuss", discuss_runner_code)
        discuss_profile = self.temp / "discuss-e2e.json"
        discuss_profile.write_text(
            json.dumps({
                "project_id": "ALPHA",
                "repository_root": str(self.repo),
                "task_dir": ".agent-workflow/tasks",
                "task_id_prefix": "TASK",
                "roles": {"implementer": "sol", "reviewer": "neon", "co_lead": "astra"},
                "max_discussion_rounds": 2,
                "runners": {
                    "sol": {"kind": "codex", "executable": str(codex_d), "timeout_seconds": 30},
                    "astra": {"kind": "codex", "executable": str(codex_d), "timeout_seconds": 30},
                    "neon": {"kind": "antigravity", "executable": str(agy_d), "timeout_seconds": 30},
                },
            }),
            encoding="utf-8",
        )
        profile = load_profile(discuss_profile)
        operator = Controller(profile)
        operator.initialize("TASK-021", "L", "discuss", "E2E discuss flow")

        with patch.dict(os.environ, {"MOCK_PROFILE_PATH": str(discuss_profile)}):
            s1 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s1["from_status"], s1["to_status"], s1["next_owner"]), ("DISCUSS_LEAD", "DISCUSS_CO_LEAD", "astra"))
            s2 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s2["from_status"], s2["to_status"], s2["discussion_round"]), ("DISCUSS_CO_LEAD", "DISCUSS_LEAD", 2))
            s3 = dispatch_task(operator, "TASK-021")
            self.assertEqual(s3["to_status"], "DISCUSS_CO_LEAD")
            s4 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s4["to_status"], s4["next_owner"]), ("PLAN_HANDOFF", "neon"))
            s5 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s5["to_status"], s5["next_owner"]), ("IMPLEMENT", "sol"))
            s6 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s6["to_status"], s6["next_owner"]), ("REVIEW", "neon"))
            s7 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s7["to_status"], s7["next_action"]), ("AWAITING_APPROVAL", "approve_manually"))

        # Deadlock -> AWAITING_DECISION blocks dispatch until resolve_discussion.
        operator.initialize("TASK-022", "L", "discuss", "Deadlock dispatch guard", max_discussion_rounds=1)
        with patch.dict(os.environ, {"MOCK_PROFILE_PATH": str(discuss_profile)}):
            dispatch_task(operator, "TASK-022")
            deadlock = dispatch_task(operator, "TASK-022")
            self.assertEqual(deadlock["to_status"], "AWAITING_DECISION")
            with self.assertRaises(Rejected):
                dispatch_task(operator, "TASK-022")
            operator.resolve_discussion("TASK-022", "User approved plan A.")
            resumed = dispatch_task(operator, "TASK-022")
            self.assertEqual((resumed["from_status"], resumed["to_status"]), ("PLAN_HANDOFF", "IMPLEMENT"))


if __name__ == "__main__":
    unittest.main()
