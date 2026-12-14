import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from agentrelay.controller import Controller
from agentrelay.projects import load_profile
from agentrelay.protocol import Rejected
from agentrelay.setup_project import setup_project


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


def make_exec(path: Path) -> Path:
    if os.name == "nt":
        cmd_path = path.with_suffix(".cmd")
        cmd_path.write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")
        return cmd_path
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(path, 0o700)
    return path


class SetupProjectTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agentrelay-setup-")
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name).resolve()
        self.repo = self.temp / "myrepo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "commit", "-qm", "Initial synthetic commit", "--allow-empty")
        self.codex = make_exec(self.temp / "codex")
        self.agy = make_exec(self.temp / "agy")
        self.profile_out = self.temp / "profiles" / "ll.json"

    def test_setup_onboards_fresh_git_repo_and_is_immediately_usable(self):
        result = setup_project(
            repo=self.repo,
            project_id="LL",
            profile_out=self.profile_out,
            codex_bin=self.codex,
            agy_bin=self.agy,
        )
        self.assertEqual(result["project_id"], "LL")
        self.assertEqual(result["detected_runners"], ["astra", "neon", "sol"])
        self.assertEqual(
            result["files"],
            {
                "profile": "written",
                "codex_config": "written",
                "antigravity_config": "written",
                "agents_md": "written",
            },
        )
        self.assertTrue(self.profile_out.is_file())
        self.assertTrue((self.repo / ".codex" / "config.toml").is_file())
        self.assertTrue((self.repo / ".agents" / "mcp_config.json").is_file())
        agents_text = (self.repo / "AGENTS.md").read_text(encoding="utf-8")
        self.assertTrue(agents_text.startswith("# AgentRelay 协作规则（LL）"))
        self.assertIn(str(self.profile_out), agents_text)
        self.assertIn("--from antigravity", agents_text)
        self.assertIn("--from codex", agents_text)
        self.assertIn("自主执行", agents_text)
        self.assertIn("按需协作", agents_text)
        self.assertIn("质量与安全", agents_text)
        self.assertNotIn("Dispatch-First", agents_text)

        raw_profile = json.loads(self.profile_out.read_text(encoding="utf-8"))
        for role_name in ("sol", "neon"):
            models_cfg = raw_profile["runners"][role_name]["models"]
            self.assertEqual(set(models_cfg.keys()), {"S", "M", "L", "medium"})
            self.assertNotIn("high", models_cfg)
        astra_models = raw_profile["runners"]["astra"]["models"]
        self.assertEqual(set(astra_models.keys()), {"L", "default", "medium"})
        self.assertNotIn("high", astra_models)

        profile = load_profile(self.profile_out)
        self.assertEqual(profile.co_lead, "astra")
        self.assertEqual(profile.max_discussion_rounds, 3)
        self.assertEqual(profile.runner_for("sol").executable, self.codex)
        self.assertEqual(profile.runner_for("astra").executable, self.codex)
        self.assertEqual(profile.runner_for("neon").executable, self.agy)
        self.assertEqual(profile.runner_for("sol").model_for("M").label(), "gpt-6.2-sol (medium)")
        self.assertEqual(profile.runner_for("sol").model_for("L").label(), "gpt-6.2-sol (medium)")
        self.assertEqual(profile.runner_for("astra").model_for("L").label(), "gpt-6.2-astra (medium)")
        self.assertEqual(profile.runner_for("neon").model_for("M").label(), "gemini-4-neon-medium")
        self.assertEqual(profile.runner_for("neon").model_for("L").label(), "gemini-4-neon-medium")
        for role_name in ("sol", "neon", "astra"):
            with self.assertRaises(Rejected):
                profile.runner_for(role_name).model_for("M", tier="high")
        task = Controller(profile).initialize("LL-001", "M", "review", "Synthetic onboarding test.")
        self.assertEqual(task["status"], "PROPOSE")
        self.assertEqual(task["manager"], "neon")
        self.assertEqual(task["owner"], "sol")
        discuss_task = Controller(profile).initialize("LL-002", "L", "discuss", "High-risk onboarding test.")
        self.assertEqual(discuss_task["status"], "DISCUSS_LEAD")
        self.assertEqual(discuss_task["owner"], "neon")
        self.assertEqual(discuss_task["discussion_round"], 1)
        self.assertEqual(discuss_task["max_discussion_rounds"], 3)

    def test_setup_preserves_existing_agents_md_and_refuses_overwrite_without_force(self):
        agents_md = self.repo / "AGENTS.md"
        agents_md.write_text("# Existing Repo Rules\nKeep user rules intact.\n", encoding="utf-8")
        codex_cfg = self.repo / ".codex" / "config.toml"
        codex_cfg.parent.mkdir(parents=True)
        codex_cfg.write_text("# custom codex config\n", encoding="utf-8")

        first = setup_project(
            repo=self.repo,
            project_id="LL",
            profile_out=self.profile_out,
            codex_bin=self.codex,
            agy_bin=self.agy,
        )
        self.assertEqual(first["files"]["codex_config"], "skipped_existing")
        self.assertEqual(first["files"]["agents_md"], "appended")
        self.assertEqual(codex_cfg.read_text(encoding="utf-8"), "# custom codex config\n")
        merged = agents_md.read_text(encoding="utf-8")
        self.assertTrue(merged.startswith("# Existing Repo Rules\nKeep user rules intact.\n"))
        self.assertIn("# AgentRelay 协作规则（LL）", merged)

        with self.assertRaises(Rejected):
            setup_project(
                repo=self.repo,
                project_id="LL",
                profile_out=self.profile_out,
                codex_bin=self.codex,
                agy_bin=self.agy,
            )

        second = setup_project(
            repo=self.repo,
            project_id="LL",
            profile_out=self.profile_out,
            codex_bin=self.codex,
            agy_bin=self.agy,
            force=True,
        )
        self.assertEqual(second["files"]["codex_config"], "written")
        self.assertEqual(second["files"]["agents_md"], "already_present")
        self.assertEqual(agents_md.read_text(encoding="utf-8").count("# AgentRelay 协作规则（LL）"), 1)
        self.assertIn("[mcp_servers.workflow-mcp]", codex_cfg.read_text(encoding="utf-8"))

    def test_setup_rejects_non_git_directory(self):
        non_git = self.temp / "plain-dir"
        non_git.mkdir()
        bad_profile = self.temp / "profiles" / "bad.json"
        with self.assertRaises(Rejected):
            setup_project(
                repo=non_git,
                project_id="BAD",
                profile_out=bad_profile,
                codex_bin=self.codex,
                agy_bin=self.agy,
            )
        self.assertFalse(bad_profile.exists())


if __name__ == "__main__":
    unittest.main()
