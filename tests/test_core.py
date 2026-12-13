import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agentrelay.controller import Controller
from agentrelay.projects import load_profile, revision
from agentrelay.protocol import Rejected, decode

TASK_ID = "TASK-001"


def git(root, *args):
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.check_output(
        ["git", "-C", str(root), "-c", "user.name=AgentRelay Tests",
         "-c", "user.email=agentrelay-tests@example.invalid", "-c", "commit.gpgsign=false",
         "-c", f"core.hooksPath={os.devnull}", *args], env=environment, encoding="utf-8",
    ).strip()


def fixture(parent, project_id):
    root = parent / project_id.lower()
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "commit", "-qm", "Synthetic checkout", "--allow-empty")
    path = parent / f"{project_id.lower()}.json"
    data = {"project_id": project_id, "repository_root": str(root), "task_dir": ".agent-workflow/tasks",
            "task_id_prefix": "TASK", "roles": {"implementer": "sol", "reviewer": "neon"}}
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class ProjectTaskTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agentrelay-p1-")
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name).resolve()
        self.profile_path = fixture(self.temp, "ALPHA")
        self.project = load_profile(self.profile_path)
        self.operator = Controller(self.project)
        self.sol = Controller(self.project, "sol")
        self.neon = Controller(self.project, "neon")
        self.task = self.operator.initialize(TASK_ID, "M", "review", "Synthetic alpha goal\n---\nScope.")
        self.file = self.project.repository_root.joinpath(*self.project.task_dir, f"{TASK_ID}.md")

    def reject(self, action):
        before = self.file.read_bytes()
        with self.assertRaises(Rejected):
            action()
        self.assertEqual(before, self.file.read_bytes())

    def submit(self, controller, request="one", result="draft", head=None):
        sha = self.task["head_sha"] if head is None else head
        return controller.submit_handoff(TASK_ID, sha, request, result)

    def test_review_roundtrip_and_manual_approval(self):
        self.assertIn("\n---\n", self.sol.fetch_task(TASK_ID)["context"])
        self.assertEqual(self.submit(self.sol)["status"], "REVIEW")
        self.assertIn("draft", self.neon.fetch_task(TASK_ID)["context"])
        self.assertEqual(self.submit(self.neon, "two", "counterexample")["status"], "FINALIZE")
        self.assertIn("counterexample", self.sol.fetch_task(TASK_ID)["context"])
        pending = self.submit(self.sol, "three", "final")
        self.assertEqual(pending["status"], "AWAITING_APPROVAL")
        self.assertEqual(pending["reviewed_sha"], self.task["head_sha"])
        self.assertEqual(pending["next_action"], "approve_manually")
        self.reject(lambda: self.sol.approve(TASK_ID))
        self.assertEqual(self.operator.approve(TASK_ID)["status"], "CLOSED")
        before = self.file.read_bytes()
        self.assertEqual(self.operator.approve(TASK_ID)["status"], "CLOSED")
        self.assertEqual(self.file.read_bytes(), before)

    def test_blocked_review_stages_are_retryable_and_never_grant_approval(self):
        sha = self.task["head_sha"]
        for worker, phase, following in (
            (self.sol, "PROPOSE", "REVIEW"),
            (self.neon, "REVIEW", "FINALIZE"),
            (self.sol, "FINALIZE", "AWAITING_APPROVAL"),
        ):
            with self.subTest(phase=phase):
                prior = self.operator.status(TASK_ID)
                args = TASK_ID, sha, phase, "Build tool unavailable"
                blocked = worker.submit_handoff(*args, outcome="blocked")
                self.assertEqual(blocked["outcome"], "blocked")
                self.assertEqual(blocked["status"], phase)
                self.assertEqual(blocked["owner"], worker.role)
                self.assertEqual(blocked["reviewed_sha"], prior["reviewed_sha"])
                self.assertEqual(self.operator.status(TASK_ID)["next_action"], "resolve_blocker")
                self.assertIn("Build tool unavailable", worker.fetch_task(TASK_ID)["context"])
                self.reject(lambda: self.operator.approve(TASK_ID))
                before = self.file.read_bytes()
                self.assertTrue(worker.submit_handoff(*args, outcome="blocked")["duplicate"])
                self.assertEqual(before, self.file.read_bytes())
                self.reject(lambda: worker.submit_handoff(*args, outcome="completed"))
                self.reject(lambda: worker.submit_handoff(*args, outcome="unknown"))
                retry = self.submit(worker, phase + "-retry", "Checks passed")
                self.assertEqual(retry["status"], following)
                self.assertEqual(retry["outcome"], "completed")
        self.assertEqual(self.operator.approve(TASK_ID)["status"], "CLOSED")

    def test_legacy_blocked_marker_does_not_advance_solo(self):
        for n, (stop, done) in enumerate((
            ("BLOCKED", "BLOCKED: false"),
            ("- BLOCKED：是", "- BLOCKED：否"),
            ("BLOCKED: No such file or directory", "BLOCKED: No"),
            ("**BLOCKED**: true", "**BLOCKED**: false"),
            ("Checks failed\nBLOCKED: build lock", "No BLOCKED status reported"),
        )):
            task_id = f"TASK-80{n}"
            task = self.operator.initialize(task_id, "S", "solo", "Mention BLOCKED in the report.")
            args = task_id, task["head_sha"]
            hold = self.sol.submit_handoff(*args, "stop", stop)
            self.assertEqual(hold["status"], "IMPLEMENT")
            with self.assertRaises(Rejected):
                self.operator.approve(task_id)
            retry = self.sol.submit_handoff(*args, "retry", done)
            self.assertEqual(retry["status"], "AWAITING_APPROVAL")
            self.assertEqual(retry["next_action"], "approve_manually")

    def test_pre_upgrade_blocked_report_cannot_be_approved(self):
        # Reproduce the old writer, which advanced even on a blocked review.
        self.submit(self.sol)
        with patch("agentrelay.controller.handoff_outcome", return_value="completed"):
            self.submit(self.neon, "review", "BLOCKED: reviewer could not inspect the change")
        self.submit(self.sol, "final", "Submitted")
        self.assertEqual(self.operator.status(TASK_ID)["next_action"], "review_legacy_blocker")
        self.reject(lambda: self.operator.approve(TASK_ID))

        # A full rerun at the same SHA on a rebound branch has its own review.
        git(self.project.repository_root, "checkout", "-qb", "fresh")
        self.operator.rebind_head(TASK_ID)
        for worker, request in ((self.sol, "draft2"), (self.neon, "review2"), (self.sol, "final2")):
            self.submit(worker, request, "BLOCKED: false")
        self.assertEqual(self.operator.approve(TASK_ID)["status"], "CLOSED")

    def test_cross_project_same_id_has_independent_context_and_receipts(self):
        profile = load_profile(fixture(self.temp, "BETA"))
        beta_task = Controller(profile).initialize(TASK_ID, "M", "review", "Synthetic beta goal")
        beta = Controller(profile, "sol")
        self.assertNotIn("alpha", beta.fetch_task(TASK_ID)["context"])
        self.submit(self.sol, "same-key", "alpha result")
        self.assertNotIn("alpha", beta.fetch_task(TASK_ID)["context"])
        self.assertEqual(beta.submit_handoff(TASK_ID, beta_task["head_sha"], "same-key", "beta result")["status"], "REVIEW")
        self.assertNotIn("beta", self.neon.fetch_task(TASK_ID)["context"])
        beta_task_path = profile.repository_root.joinpath(*profile.task_dir, f"{TASK_ID}.md")
        beta_task_path.write_bytes(self.file.read_bytes())
        with self.assertRaisesRegex(Rejected, "does not belong"):
            Controller(profile, "neon").fetch_task(TASK_ID)

    def test_role_invalid_input_and_request_reuse(self):
        self.reject(lambda: self.neon.fetch_task(TASK_ID))
        self.reject(lambda: self.submit(self.neon))
        self.reject(lambda: self.sol.fetch_task("../TASK-001"))
        self.reject(lambda: self.sol.fetch_task("OTHER-001"))
        self.reject(lambda: self.submit(self.sol, head="0" * 40))
        self.reject(lambda: self.submit(self.sol, request="bad id"))
        self.reject(lambda: self.submit(self.sol, result="界" * 2667))
        self.reject(lambda: self.submit(self.sol, result="\ud800"))
        self.reject(lambda: self.operator.approve(TASK_ID))
        self.submit(self.sol)
        before = self.file.read_bytes()
        self.assertTrue(self.submit(self.sol)["duplicate"])
        self.assertEqual(before, self.file.read_bytes())
        self.reject(lambda: self.submit(self.sol, result="different"))

    def test_stale_head_and_explicit_rebind(self):
        self.submit(self.sol)
        self.submit(self.neon, "two", "review")
        git(self.project.repository_root, "commit", "-qm", "Change", "--allow-empty")
        self.assertFalse(self.operator.status(TASK_ID)["current_revision"])
        self.reject(lambda: self.sol.fetch_task(TASK_ID))
        self.reject(lambda: self.submit(self.sol, "three"))
        rebound = self.operator.rebind_head(TASK_ID)
        self.assertIsNone(rebound["reviewed_sha"])
        self.assertEqual(rebound["status"], "PROPOSE")
        self.assertNotEqual(self.task["head_sha"], rebound["head_sha"])
        self.reject(lambda: self.submit(self.sol, head=rebound["head_sha"]))
        self.assertEqual(self.submit(self.sol, "fresh", head=rebound["head_sha"])["status"], "REVIEW")

    def test_wrong_branch_at_same_head(self):
        git(self.project.repository_root, "checkout", "-qb", "second")
        self.reject(lambda: self.sol.fetch_task(TASK_ID))

    def test_atomic_failure_and_concurrent_duplicate(self):
        before = self.file.read_bytes()
        with patch("agentrelay.store.os.replace", side_effect=OSError("synthetic replace failure")):
            with self.assertRaises(OSError):
                self.submit(self.sol)
        self.assertEqual(before, self.file.read_bytes())
        self.assertFalse(list(self.file.parent.glob("*.tmp")))
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.submit(self.sol), range(2)))
        self.assertEqual(sum(x["duplicate"] for x in results), 1)
        self.assertEqual(len(decode(self.file.read_bytes()).receipts), 1)

    def test_symlink_and_hardlink_do_not_cross_boundary(self):
        out = self.temp / "outside.md"
        original = self.file.read_bytes()
        self.file.replace(out)
        try:
            self.file.symlink_to(out)
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                out.replace(self.file)
                self.skipTest("creating symlinks on Windows requires Developer Mode or elevation")
            raise
        with self.assertRaises(Rejected):
            self.submit(self.sol)
        self.file.unlink()
        os.link(out, self.file)
        with self.assertRaises(Rejected):
            self.submit(self.sol)
        self.file.unlink()
        out.replace(self.file)
        directory = self.file.parent
        outside = self.temp / "other-tasks"
        directory.replace(outside)
        directory.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(Rejected):
            self.sol.fetch_task(TASK_ID)
        self.assertEqual((outside / self.file.name).read_bytes(), original)

    def test_unsupported_version_and_unsafe_profile(self):
        data = self.file.read_bytes()
        with self.assertRaisesRegex(Rejected, "unsupported task protocol"):
            decode(data.replace(b"protocol_version: 1", b"protocol_version: 2"))
        with self.assertRaises(Rejected):
            decode(data.replace(b"protocol_version: 1", b"protocol_version: true"))
        profile = json.loads(self.profile_path.read_text())
        for unsafe in ("/tmp", "../other", ".GIT/tasks", "nested//tasks"):
            profile["task_dir"] = unsafe
            self.profile_path.write_text(json.dumps(profile))
            with self.assertRaises(Rejected):
                load_profile(self.profile_path)

    def test_root_alias_and_git_environment_cannot_redirect(self):
        alias = self.temp / "alias"
        try:
            alias.symlink_to(self.project.repository_root, target_is_directory=True)
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                self.skipTest("creating symlinks on Windows requires Developer Mode or elevation")
            raise
        values = json.loads(self.profile_path.read_text())
        values["repository_root"] = str(alias)
        self.profile_path.write_text(json.dumps(values))
        with self.assertRaises(Rejected):
            load_profile(self.profile_path)
        with patch.dict(os.environ, {"GIT_WORK_TREE": str(alias), "GIT_DIR": "/nonexistent"}):
            self.assertEqual(revision(self.project)[1], self.task["head_sha"])

    def test_solo_and_no_high_risk_task(self):
        init = self.operator.initialize("TASK-002", "S", "solo", "Single handoff")
        self.assertEqual(init["manager"], "neon")
        self.assertEqual(init["owner"], "sol")
        pending = self.sol.submit_handoff("TASK-002", init["head_sha"], "only", "completed")
        self.assertEqual(pending["status"], "AWAITING_APPROVAL")
        self.assertIsNone(pending["reviewed_sha"])
        with self.assertRaises(Rejected):
            self.operator.initialize("TASK-003", "L", "review", "High-risk task")
        self.assertFalse(self.file.with_name("TASK-003.md").exists())

    def test_bidirectional_interleaved_review_and_solo_with_rebind(self):
        # Task A initiated by antigravity -> manager=neon, worker=sol
        task_a = self.operator.initialize("TASK-101", "M", "review", "AGY initiated", initiator="antigravity")
        self.assertEqual(task_a["manager"], "neon")
        self.assertEqual(task_a["owner"], "sol")

        # Task B initiated by codex -> manager=sol, worker=neon
        task_b = self.operator.initialize("TASK-102", "M", "review", "Codex initiated", initiator="codex")
        self.assertEqual(task_b["manager"], "sol")
        self.assertEqual(task_b["owner"], "neon")

        # Interleave handoffs across both directions
        self.assertEqual(
            self.sol.submit_handoff("TASK-101", task_a["head_sha"], "a1", "sol proposal")["owner"],
            "neon",
        )
        self.assertEqual(
            self.neon.submit_handoff("TASK-102", task_b["head_sha"], "b1", "neon proposal")["owner"],
            "sol",
        )
        self.assertEqual(
            self.neon.submit_handoff("TASK-101", task_a["head_sha"], "a2", "neon review")["owner"],
            "sol",
        )
        self.assertEqual(
            self.sol.submit_handoff("TASK-102", task_b["head_sha"], "b2", "sol review")["owner"],
            "neon",
        )
        self.assertEqual(
            self.sol.submit_handoff("TASK-101", task_a["head_sha"], "a3", "sol final")["status"],
            "AWAITING_APPROVAL",
        )
        self.assertEqual(
            self.neon.submit_handoff("TASK-102", task_b["head_sha"], "b3", "neon final")["status"],
            "AWAITING_APPROVAL",
        )

        # Solo initiated by codex -> manager=sol, owner=neon
        solo_codex = self.operator.initialize("TASK-103", "S", "solo", "Codex solo", initiator="codex")
        self.assertEqual(solo_codex["manager"], "sol")
        self.assertEqual(solo_codex["owner"], "neon")
        with self.assertRaises(Rejected):
            self.sol.fetch_task("TASK-103")
        self.assertEqual(
            self.neon.submit_handoff("TASK-103", solo_codex["head_sha"], "s1", "done")["status"],
            "AWAITING_APPROVAL",
        )

        # Rebind preserves codex manager and resets owner to neon
        git(self.project.repository_root, "commit", "-qm", "Move head", "--allow-empty")
        rebound = self.operator.rebind_head("TASK-102")
        self.assertEqual(rebound["manager"], "sol")
        self.assertEqual(rebound["status"], "PROPOSE")
        self.assertEqual(rebound["owner"], "neon")
        self.assertIsNone(rebound["reviewed_sha"])

    def test_legacy_v1_without_manager_and_invalid_manager_rejected(self):
        # Strip manager line to simulate a legacy v1 task file
        raw = self.file.read_text(encoding="utf-8")
        legacy_lines = [line for line in raw.splitlines() if not line.startswith("manager: ")]
        self.file.write_text("\n".join(legacy_lines) + "\n", encoding="utf-8")

        loaded = decode(self.file.read_bytes())
        self.assertIsNone(loaded.manager)
        status = self.operator.status(TASK_ID)
        self.assertIsNone(status["manager"])
        self.assertEqual(status["owner"], "sol")

        # Legacy mapping works through full review roundtrip without injecting manager: null
        self.assertEqual(self.submit(self.sol, "leg1", "proposal")["owner"], "neon")
        self.assertNotIn("manager:", self.file.read_text(encoding="utf-8"))
        self.assertEqual(self.submit(self.neon, "leg2", "review")["owner"], "sol")
        self.assertEqual(self.submit(self.sol, "leg3", "final")["status"], "AWAITING_APPROVAL")

        # Invalid manager values and unknown fields are rejected
        for bad_line in (
            'manager: null',
            'manager: "INVALID ROLE"',
            'unknown_field: "x"',
        ):
            bad_bytes = ("\n".join([legacy_lines[0], bad_line, *legacy_lines[1:]]) + "\n").encode("utf-8")
            with self.assertRaises(Rejected):
                decode(bad_bytes)

        # Valid syntax but unconfigured manager role is rejected on load
        stranger_bytes = ("\n".join([legacy_lines[0], 'manager: "stranger"', *legacy_lines[1:]]) + "\n").encode("utf-8")
        self.file.write_bytes(stranger_bytes)
        with self.assertRaises(Rejected):
            self.operator.status(TASK_ID)

    def test_custom_role_aliases_and_invalid_manager_init(self):
        root = self.temp / "custom"
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        git(root, "commit", "-qm", "Init", "--allow-empty")
        custom_path = self.temp / "custom.json"
        custom_path.write_text(json.dumps({
            "project_id": "CUST",
            "repository_root": str(root),
            "task_dir": ".agent-workflow/tasks",
            "task_id_prefix": "CUST",
            "roles": {"implementer": "alpha", "reviewer": "beta"},
        }), encoding="utf-8")
        profile = load_profile(custom_path)
        op = Controller(profile)
        t_codex = op.initialize("CUST-001", "S", "solo", "From codex", initiator="codex")
        self.assertEqual(t_codex["manager"], "alpha")
        self.assertEqual(t_codex["owner"], "beta")

        t_agy = op.initialize("CUST-002", "S", "solo", "From agy", initiator="antigravity")
        self.assertEqual(t_agy["manager"], "beta")
        self.assertEqual(t_agy["owner"], "alpha")

        with self.assertRaises(Rejected):
            op.initialize("CUST-003", "S", "solo", "Bad manager", manager="unknown")
        with self.assertRaises(Rejected):
            op.initialize("CUST-004", "S", "solo", "Both", initiator="codex", manager="alpha")


if __name__ == "__main__":
    unittest.main()
