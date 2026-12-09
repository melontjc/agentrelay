import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agentrelay import _fs, setup_project
from agentrelay.dispatch import resolve_windows_runner_prefix
from agentrelay.projects import _git, load_profile, revision
from agentrelay.protocol import Rejected, Task, decode, encode
from test_core import fixture


class WindowsCompatTests(unittest.TestCase):
    def test_decode_tolerates_crlf_task_records(self):
        task = Task(
            protocol_version=1,
            project_id="ALPHA",
            id="TASK-001",
            level="S",
            route="solo",
            status="IMPLEMENT",
            owner="sol",
            branch="main",
            base_sha="a" * 40,
            head_sha="a" * 40,
            reviewed_sha=None,
            receipts={},
            body="Line one\nLine two\n",
        )
        crlf_bytes = encode(task).replace(b"\n", b"\r\n")
        decoded = decode(crlf_bytes)
        self.assertEqual(decoded.id, "TASK-001")
        self.assertEqual(decoded.body, "Line one\nLine two\n")

    def test_load_profile_rejects_windows_drive_and_backslash_task_dir(self):
        with tempfile.TemporaryDirectory(prefix="agentrelay-win-") as temp:
            profile_path = fixture(Path(temp).resolve(), "ALPHA")
            data = json.loads(profile_path.read_text(encoding="utf-8"))
            for bad_dir in (r"..\other", "C:/tmp", r"nested\tasks", "D:tasks"):
                data["task_dir"] = bad_dir
                profile_path.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(Rejected):
                    load_profile(profile_path)

    def test_revision_accepts_posix_slash_git_toplevel(self):
        with tempfile.TemporaryDirectory(prefix="agentrelay-win-") as temp:
            profile_path = fixture(Path(temp).resolve(), "ALPHA")
            profile = load_profile(profile_path)

            def fake_git(_profile, *args):
                if args == ("rev-parse", "--show-toplevel"):
                    return profile.repository_root.as_posix()
                if args == ("symbolic-ref", "--short", "HEAD"):
                    return "main"
                if args == ("rev-parse", "--verify", "HEAD"):
                    return "a" * 40
                raise AssertionError(args)

            with patch("agentrelay.projects._git", side_effect=fake_git):
                branch, head = revision(profile)
            self.assertEqual(branch, "main")
            self.assertEqual(head, "a" * 40)

    def test_is_executable_file_windows_pathext(self):
        with tempfile.TemporaryDirectory(prefix="agentrelay-win-") as temp:
            root = Path(temp)
            exe_file = root / "codex.EXE"
            cmd_file = root / "agy.cmd"
            bat_file = root / "runner.bat"
            txt_file = root / "notes.txt"
            plain_file = root / "codex"
            for item in (exe_file, cmd_file, bat_file, txt_file, plain_file):
                item.write_text("stub", encoding="utf-8")

            self.assertTrue(_fs.is_executable_file(exe_file, windows=True, pathext=".EXE;.CMD;.BAT"))
            self.assertTrue(_fs.is_executable_file(cmd_file, windows=True, pathext=".EXE;.CMD;.BAT"))
            self.assertTrue(_fs.is_executable_file(bat_file, windows=True, pathext=".EXE;.CMD;.BAT"))
            self.assertFalse(_fs.is_executable_file(txt_file, windows=True, pathext=".EXE;.CMD;.BAT"))
            self.assertFalse(_fs.is_executable_file(plain_file, windows=True, pathext=".EXE;.CMD;.BAT"))

    def test_resolve_windows_runner_prefix_unwraps_npm_cmd_shim(self):
        with tempfile.TemporaryDirectory(prefix="agentrelay-win-") as temp:
            root = Path(temp).resolve()
            entry_js = root / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            entry_js.parent.mkdir(parents=True)
            entry_js.write_text("console.log('ok');\n", encoding="utf-8")

            node_exe = root / "node.exe"
            node_exe.write_text("stub", encoding="utf-8")

            npm_cmd = root / "codex.cmd"
            npm_cmd.write_text(
                '@ECHO off\r\n"%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n',
                encoding="utf-8",
            )
            plain_cmd = root / "custom.cmd"
            plain_cmd.write_text("@echo off\r\necho hello\r\n", encoding="utf-8")

            self.assertEqual(
                resolve_windows_runner_prefix(npm_cmd, windows=True),
                [str(node_exe), str(entry_js)],
            )
            self.assertEqual(
                resolve_windows_runner_prefix(plain_cmd, windows=True),
                [str(plain_cmd)],
            )

    def test_replace_file_retries_transient_permission_error_on_windows(self):
        attempts = {"count": 0}

        def flaky_replace(src, dst):
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise PermissionError("WinError 32 sharing violation")

        with patch("agentrelay._fs.IS_WINDOWS", True), patch("agentrelay._fs.os.replace", side_effect=flaky_replace):
            _fs.replace_file("a.tmp", "a.md", max_attempts=5)
        self.assertEqual(attempts["count"], 3)

        with patch("agentrelay._fs.IS_WINDOWS", True), patch(
            "agentrelay._fs.os.replace", side_effect=FileNotFoundError("missing")
        ):
            with self.assertRaises(FileNotFoundError):
                _fs.replace_file("a.tmp", "a.md", max_attempts=5)

    def test_verify_root_identity_allows_zero_inode_and_rejects_mismatch(self):
        info = os.stat_result((0o040755, 123, 456, 1, 0, 0, 0, 0, 0, 0))
        _fs.verify_root_identity(info, (456, 0))
        _fs.verify_root_identity(info, (456, 123))
        with self.assertRaises(Rejected):
            _fs.verify_root_identity(info, (456, 999))

    def test_git_detaches_stdin_to_avoid_mcp_stdio_deadlock(self):
        with tempfile.TemporaryDirectory(prefix="agentrelay-win-") as temp:
            profile = load_profile(fixture(Path(temp).resolve(), "ALPHA"))
            with patch("agentrelay.projects.subprocess.check_output", return_value="main\n") as mocked:
                result = _git(profile, "symbolic-ref", "--short", "HEAD")
            self.assertEqual(result, "main")
            self.assertIs(mocked.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_default_agy_candidates_include_official_localappdata_bin(self):
        with patch("agentrelay.setup_project.IS_WINDOWS", True), patch.dict(
            os.environ, {"LOCALAPPDATA": r"C:\Users\Tester\AppData\Local"}, clear=False
        ):
            candidates = setup_project._default_agy_candidates()
        self.assertIn(Path(r"C:\Users\Tester\AppData\Local") / "agy" / "bin" / "agy.exe", candidates)

    def test_windows_discuss_co_lead_command_preserves_shim_unwrap_and_read_only(self):
        from agentrelay.dispatch import build_command
        from agentrelay.projects import ModelSpec, Runner

        with tempfile.TemporaryDirectory(prefix="agentrelay-win-astra-") as temp:
            root = Path(temp).resolve()
            npm_dir = root / "npm"
            npm_dir.mkdir()
            node_exe = npm_dir / "node.exe"
            node_exe.write_text("node", encoding="utf-8")
            entry_js = npm_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            entry_js.parent.mkdir(parents=True)
            entry_js.write_text("console.log('ok');", encoding="utf-8")
            shim = npm_dir / "codex.cmd"
            shim.write_text('@"%~dp0\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n', encoding="utf-8")

            profile = load_profile(fixture(root, "ALPHA"))
            runner = Runner("codex", shim)
            spec = ModelSpec("gpt-6.2-astra", "medium")
            with patch("agentrelay.dispatch.IS_WINDOWS", True):
                cmd = build_command(profile, runner, "Review plan", spec, role="astra", status="DISCUSS_CO_LEAD")

            self.assertEqual(cmd[:2], [str(node_exe), str(entry_js)])
            self.assertIn("-m", cmd)
            self.assertEqual(cmd[cmd.index("-m") + 1], "gpt-6.2-astra")
            self.assertIn('model_reasoning_effort="medium"', cmd)
            self.assertIn("-s", cmd)
            self.assertEqual(cmd[cmd.index("-s") + 1], "read-only")
            self.assertIn('mcp_servers.workflow-mcp.default_tools_approval_mode="approve"', cmd)
            mcp_args = [arg for arg in cmd if arg.startswith("mcp_servers.workflow-mcp.args=")]
            self.assertEqual(len(mcp_args), 1)
            self.assertIn('"--role", "astra"', mcp_args[0])


if __name__ == "__main__":
    unittest.main()
