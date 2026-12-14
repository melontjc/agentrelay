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
outcome = os.environ.get("MOCK_HANDOFF", "completed")
if outcome == "missing":
    sys.exit(0)
if outcome == "unrelated":
    controller.submit_handoff(task_id, head_sha, "other-request", "Other work")
    sys.exit(0)
controller.submit_handoff(
    task_id,
    head_sha,
    request_id,
    "Input unavailable" if outcome == "blocked" else f"Completed stage by {{role}} via {{mode}}.",
    outcome=outcome,
)
"""

SLEEP_RUNNER_CODE = """
import sys
import time

time.sleep(3)
"""


class DispatchTests(unittest.TestCase):
    def setUp(self):
        env_patch = patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop(DISPATCH_DEPTH_ENV, None)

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
        self.assertEqual(lead_plan["selected_model"], "gemini-4-neon-medium")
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

        with self.assertRaises(Rejected):
            dispatch_task(operator, "TASK-020", dry_run=True, tier="high")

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
            self.assertTrue(s1["summary"])
            s2 = dispatch_task(operator, "TASK-021")
            self.assertEqual((s2["from_status"], s2["to_status"], s2["discussion_round"]), ("DISCUSS_CO_LEAD", "DISCUSS_LEAD", 2))
            self.assertTrue(s2["summary"])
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

        # Initiating with --from codex works when co_lead (astra) also uses kind='codex'.
        codex_solo = operator.initialize("TASK-023", "S", "solo", "Codex with co_lead present", initiator="codex")
        self.assertEqual((codex_solo["manager"], codex_solo["owner"]), ("sol", "neon"))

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
        self.assertEqual(codex_plan["manager"], "neon")
        self.assertEqual(codex_plan["owner"], "sol")
        self.assertEqual(codex_plan["role"], "sol")
        self.assertEqual(codex_plan["runner_kind"], "codex")
        self.assertEqual(codex_plan["selected_model"], "gpt-6.2-sol (medium)")
        self.assertEqual(codex_plan["command"][:4], [str(self.codex_runner), "exec", "-C", str(self.repo)])
        self.assertEqual(
            codex_plan["command"][4:8],
            ["-m", "gpt-6.2-sol", "-c", 'model_reasoning_effort="medium"'],
        )
        self.assertIn('mcp_servers.workflow-mcp.default_tools_approval_mode="approve"', codex_plan["command"])
        self.assertTrue(any("agentrelay.mcp" in arg for arg in codex_plan["command"]))

        Controller(self.profile, "sol").submit_handoff(
            TASK_ID, self.task["head_sha"], "prep-1", "Proposal"
        )
        agy_plan = dispatch_task(self.operator, TASK_ID, dry_run=True)
        self.assertEqual(agy_plan["manager"], "neon")
        self.assertEqual(agy_plan["owner"], "neon")
        self.assertEqual(agy_plan["role"], "neon")
        self.assertEqual(agy_plan["runner_kind"], "antigravity")
        self.assertEqual(agy_plan["selected_model"], "gemini-4-neon-medium")
        self.assertEqual(agy_plan["command"][0], str(self.agy_runner))
        self.assertEqual(agy_plan["command"][1], "-p")
        self.assertEqual(agy_plan["command"][3:6], ["--output-format", "json", "--settings"])
        self.assertIn("mcp(workflow-mcp/fetch_task)", agy_plan["command"][6])
        self.assertEqual(agy_plan["command"][-2:], ["--model", "gemini-4-neon-medium"])

    def test_dispatch_prompt_includes_execution_discipline(self):
        plan = dispatch_task(self.operator, TASK_ID, dry_run=True)
        prompt = plan["command"][-1]
        self.assertIn("fetch_task", prompt)
        self.assertIn("submit_handoff", prompt)
        self.assertIn(plan["request_id"], prompt)
        self.assertIn("outcome='blocked'", prompt)
        self.assertNotIn("at most 2 failed fix attempts", prompt)

    def test_dispatch_distinguishes_blocked_missing_and_unrelated_receipts(self):
        for outcome in ("blocked", "missing", "unrelated"):
            with self.subTest(outcome=outcome), patch.dict(os.environ, {
                "MOCK_PROFILE_PATH": str(self.profile_path), "MOCK_HANDOFF": outcome,
            }):
                reply = dispatch_task(self.operator, TASK_ID)
                self.assertFalse(reply["advanced"])
                if outcome == "blocked":
                    self.assertEqual(reply["outcome"], "blocked")
                    self.assertEqual(reply["next_action"], "resolve_blocker")
                    self.assertIn("Input unavailable", reply["summary"])
                else:
                    self.assertEqual(reply["outcome"], "missing")
                    self.assertEqual(reply["summary"], "")
                self.assertEqual(reply["to_status"], "REVIEW" if outcome == "unrelated" else "PROPOSE")

    def test_bidirectional_dispatch_roundtrip_and_log_isolation(self):
        with patch.dict(os.environ, {"MOCK_PROFILE_PATH": str(self.profile_path)}):
            first = dispatch_task(self.operator, TASK_ID)
            self.assertEqual(first["manager"], "neon")
            self.assertEqual(first["owner"], "sol")
            self.assertEqual(first["dispatched_role"], "sol")
            self.assertEqual(first["runner_kind"], "codex")
            self.assertEqual(first["from_status"], "PROPOSE")
            self.assertEqual(first["to_status"], "REVIEW")
            self.assertEqual(first["next_owner"], "neon")
            self.assertTrue(first["advanced"])
            self.assertEqual(first["outcome"], "completed")
            self.assertIn("Completed stage by sol via exec.", first["summary"])
            self.assertNotIn("NOISY_STDOUT_TOKEN_DO_NOT_LEAK", first["summary"])
            self.assertNotIn("NOISY_STDERR_TOKEN_DO_NOT_LEAK", first["summary"])

            first_log = Path(first["log_path"]).read_text(encoding="utf-8")
            self.assertIn("NOISY_STDOUT_TOKEN_DO_NOT_LEAK 1", first_log)
            self.assertIn("NOISY_STDERR_TOKEN_DO_NOT_LEAK", first_log)

            second = dispatch_task(self.operator, TASK_ID)
            self.assertEqual(second["manager"], "neon")
            self.assertEqual(second["owner"], "neon")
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

    def test_workspace_rules_match_the_optional_dispatch_template(self):
        rules = workspace_instructions(self.profile_path, self.profile)
        template = Path(SRC_DIR).parent / "examples" / "AGENTS.template.md"
        expected = template.read_text(encoding="utf-8").replace("<PROJECT_ID>", "ALPHA")
        self.assertEqual(rules, expected.replace("<PROFILE_PATH>", str(self.profile_path.resolve())))
        self.assertIn("HANDOFF.md", rules)
        self.assertIn("approve", rules)
        self.assertIn("gpt-6.2-astra", rules)
        self.assertIn("resolve-discussion", rules)
        self.assertNotIn("静默等待", rules)
        self.assertNotIn("优先派单", rules)

    def test_level_and_tier_model_selection_for_codex_and_antigravity(self):
        # Even with legacy high entries configured, runtime dispatch is locked to fixed Medium models.
        self.write_profile({
            "sol": {
                "kind": "codex",
                "executable": str(self.codex_runner),
                "timeout_seconds": 30,
                "models": {
                    "M": {"model": "gpt-6.2-sol", "effort": "high"},
                    "L": {"model": "gpt-6.2-sol", "effort": "high"},
                    "medium": {"model": "gpt-6.2-sol", "effort": "high"},
                    "high": {"model": "gpt-6.2-sol", "effort": "high"},
                },
            },
            "neon": {
                "kind": "antigravity",
                "executable": str(self.agy_runner),
                "timeout_seconds": 30,
                "models": {
                    "M": {"model": "gemini-4-neon-high"},
                    "L": {"model": "gemini-4-neon-high"},
                    "medium": {"model": "gemini-4-neon-high"},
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
        codex_med_tier = dispatch_task(operator, TASK_ID, dry_run=True, tier="medium")
        self.assertEqual(codex_med_tier["selected_model"], "gpt-6.2-sol (medium)")

        with self.assertRaises(Rejected):
            dispatch_task(operator, TASK_ID, dry_run=True, tier="high")
        with self.assertRaises(Rejected):
            dispatch_task(operator, TASK_ID, dry_run=True, tier="invalid")

        Controller(load_profile(self.profile_path), "sol").submit_handoff(
            TASK_ID, self.task["head_sha"], "model-prep-1", "Proposal"
        )
        agy_m = dispatch_task(operator, TASK_ID, dry_run=True)
        self.assertEqual(agy_m["selected_model"], "gemini-4-neon-medium")
        self.assertEqual(agy_m["command"][-2:], ["--model", "gemini-4-neon-medium"])
        agy_med_tier = dispatch_task(operator, TASK_ID, dry_run=True, tier="medium")
        self.assertEqual(agy_med_tier["selected_model"], "gemini-4-neon-medium")

        with self.assertRaises(Rejected):
            dispatch_task(operator, TASK_ID, dry_run=True, tier="high")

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

    def test_extra_args_anti_override_guard_and_allowed_flags(self):
        # Allowed existing flags pass
        self.write_profile({
            "sol": {
                "kind": "codex",
                "executable": str(self.codex_runner),
                "timeout_seconds": 30,
                "extra_args": ["--sandbox", "workspace-write", "-c", 'approval_policy="never"'],
            },
            "neon": {
                "kind": "antigravity",
                "executable": str(self.agy_runner),
                "timeout_seconds": 30,
                "extra_args": ["--trust"],
            },
        })
        operator = Controller(load_profile(self.profile_path))
        codex_plan = dispatch_task(operator, TASK_ID, dry_run=True)
        self.assertIn("--sandbox", codex_plan["command"])
        self.assertIn('approval_policy="never"', codex_plan["command"])

        codex_task = operator.initialize("TASK-050", "S", "solo", "Codex manager", initiator="codex")
        self.assertEqual(codex_task["manager"], "sol")
        self.assertEqual(codex_task["owner"], "neon")
        agy_plan = dispatch_task(operator, "TASK-050", dry_run=True)
        self.assertIn("--trust", agy_plan["command"])
        self.assertEqual(agy_plan["selected_model"], "gemini-4-neon-medium")

        # Forbidden override attempts are rejected before launching runner
        forbidden_cases = [
            ["-m", "gpt-6.2-sol"],
            ["-mgpt-6.2-sol"],
            ["--model", "gemini-4-neon-high"],
            ["--model=gemini-4-neon-high"],
            ["--effort", "high"],
            ["--effort=high"],
            ["-effort=high"],
            ["--settings", '{"model":"gemini-4-neon-high"}'],
            ["--reasoning-effort=high"],
            ["--model-reasoning-effort", "high"],
            ["--profile", "high"],
            ["--profile=high"],
            ["-p", "high"],
            ["-phigh"],
            ["-c", 'model_reasoning_effort="high"'],
            ['-cmodel_reasoning_effort="high"'],
            ['-c=model="other"'],
            ["--config", 'model="other"'],
            ['--config=model_reasoning_effort="high"'],
            ["--config", "/tmp/override.toml"],
            ["-c"],
        ]
        for bad_args in forbidden_cases:
            self.write_profile({
                "sol": {
                    "kind": "codex",
                    "executable": str(self.codex_runner),
                    "timeout_seconds": 30,
                    "extra_args": bad_args,
                },
            })
            op = Controller(load_profile(self.profile_path))
            with self.assertRaises(Rejected, msg=f"should reject {bad_args}"):
                dispatch_task(op, TASK_ID, dry_run=True)

    def test_cli_init_reads_utf8_brief_without_a_second_file(self):
        message = "修正标注。仅改说明文件。检查链接。"
        reply = subprocess.run(
            [sys.executable, "-m", "agentrelay.cli", "--profile", str(self.profile_path),
             "init", "TASK-200", "--from", "codex", "--level", "S", "--route", "solo", "--brief", "-"],
            cwd=self.repo, env=dict(os.environ, PYTHONPATH=SRC_DIR),
            input=message.encode("utf-8-sig"), capture_output=True, check=True,
        )
        self.assertEqual(json.loads(reply.stdout)["owner"], "neon")
        task = Controller(self.profile, "neon").fetch_task("TASK-200")
        self.assertEqual(task["context"].strip(), message)
        self.assertFalse((self.repo / "-").exists())

    def test_cli_init_from_and_dispatch_tier_high_rejected(self):
        brief = self.temp / "brief.md"
        brief.write_text("CLI init test brief.\n", encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=SRC_DIR)

        # Missing --from is rejected
        missing = subprocess.run(
            [sys.executable, "-m", "agentrelay.cli", "--profile", str(self.profile_path),
             "init", "TASK-201", "--level", "S", "--route", "solo", "--brief", str(brief)],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(missing.returncode, 0)

        # --from codex sets manager=sol, owner=neon
        from_codex = subprocess.run(
            [sys.executable, "-m", "agentrelay.cli", "--profile", str(self.profile_path),
             "init", "TASK-201", "--level", "M", "--route", "review", "--from", "codex", "--brief", str(brief)],
            env=env, capture_output=True, text=True, check=True,
        )
        codex_summary = json.loads(from_codex.stdout)
        self.assertEqual(codex_summary["manager"], "sol")
        self.assertEqual(codex_summary["owner"], "neon")

        # --from antigravity sets manager=neon, owner=sol
        from_agy = subprocess.run(
            [sys.executable, "-m", "agentrelay.cli", "--profile", str(self.profile_path),
             "init", "TASK-202", "--level", "S", "--route", "solo", "--from", "antigravity", "--brief", str(brief)],
            env=env, capture_output=True, text=True, check=True,
        )
        agy_summary = json.loads(from_agy.stdout)
        self.assertEqual(agy_summary["manager"], "neon")
        self.assertEqual(agy_summary["owner"], "sol")

        # CLI dispatch --tier high is rejected before launching runner
        tier_high = subprocess.run(
            [sys.executable, "-m", "agentrelay.cli", "--profile", str(self.profile_path),
             "dispatch", "TASK-201", "--tier", "high"],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(tier_high.returncode, 0)

        # CLI dispatch --tier medium --dry-run succeeds
        tier_med = subprocess.run(
            [sys.executable, "-m", "agentrelay.cli", "--profile", str(self.profile_path),
             "dispatch", "TASK-201", "--tier", "medium", "--dry-run"],
            env=env, capture_output=True, text=True, check=True,
        )
        plan = json.loads(tier_med.stdout)
        self.assertEqual(plan["manager"], "sol")
        self.assertEqual(plan["owner"], "neon")
        self.assertEqual(plan["selected_model"], "gemini-4-neon-medium")

    def test_codex_initiated_dispatch_roundtrip_and_ambiguous_runner_mapping(self):
        # Codex initiates -> neon proposes, sol reviews, neon finalizes
        t_codex = self.operator.initialize("TASK-301", "M", "review", "Codex manager flow", initiator="codex")
        self.assertEqual(t_codex["manager"], "sol")
        self.assertEqual(t_codex["owner"], "neon")
        with patch.dict(os.environ, {"MOCK_PROFILE_PATH": str(self.profile_path)}):
            step1 = dispatch_task(self.operator, "TASK-301")
            self.assertEqual(step1["manager"], "sol")
            self.assertEqual(step1["owner"], "neon")
            self.assertEqual(step1["runner_kind"], "antigravity")
            self.assertEqual(step1["selected_model"], "gemini-4-neon-medium")
            self.assertEqual(step1["to_status"], "REVIEW")
            self.assertEqual(step1["next_owner"], "sol")

            step2 = dispatch_task(self.operator, "TASK-301")
            self.assertEqual(step2["manager"], "sol")
            self.assertEqual(step2["owner"], "sol")
            self.assertEqual(step2["runner_kind"], "codex")
            self.assertEqual(step2["selected_model"], "gpt-6.2-sol (medium)")
            self.assertEqual(step2["to_status"], "FINALIZE")
            self.assertEqual(step2["next_owner"], "neon")

        # Ambiguous runners (both roles bound to codex) must reject initiator mapping
        amb_path = self.temp / "ambiguous.json"
        amb_path.write_text(json.dumps({
            "project_id": "ALPHA",
            "repository_root": str(self.repo),
            "task_dir": ".agent-workflow/tasks",
            "task_id_prefix": "TASK",
            "roles": {"implementer": "builder", "reviewer": "lead"},
            "runners": {
                "builder": {"kind": "codex", "executable": str(self.codex_runner)},
                "lead": {"kind": "codex", "executable": str(self.codex_runner)},
            },
        }), encoding="utf-8")
        amb_profile = load_profile(amb_path)
        with self.assertRaises(Rejected):
            amb_profile.role_for_client("codex")
        with self.assertRaises(Rejected):
            amb_profile.role_for_client("antigravity")

        # Swapped custom role names mapped uniquely via runner.kind
        swap_path = self.temp / "swapped.json"
        swap_path.write_text(json.dumps({
            "project_id": "ALPHA",
            "repository_root": str(self.repo),
            "task_dir": ".agent-workflow/tasks",
            "task_id_prefix": "TASK",
            "roles": {"implementer": "builder", "reviewer": "lead"},
            "runners": {
                "builder": {"kind": "antigravity", "executable": str(self.agy_runner)},
                "lead": {"kind": "codex", "executable": str(self.codex_runner)},
            },
        }), encoding="utf-8")
        swap_profile = load_profile(swap_path)
        self.assertEqual(swap_profile.role_for_client("codex"), "lead")
        self.assertEqual(swap_profile.role_for_client("antigravity"), "builder")


if __name__ == "__main__":
    unittest.main()
