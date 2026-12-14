"""Controlled single-stage dispatch to official Codex or Antigravity CLIs."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from uuid import uuid4

from ._fs import (
    IS_WINDOWS,
    is_reparse_or_symlink,
    lock_file,
    unlock_file,
    verify_root_identity,
)
from .projects import ModelSpec, Profile, Runner, fixed_model_for_kind
from .protocol import DISCUSS_STAGES, OPERATOR_GATED, Rejected
from .store import TaskStore, verify_regular

DISPATCH_DEPTH_ENV = "AGENTRELAY_DISPATCH_DEPTH"
MAX_SUMMARY_CHARS = 500
AGY_SCOPED_SETTINGS = (
    '{"permissions":{"allow":['
    '"mcp(workflow-mcp)",'
    '"mcp(workflow-mcp/fetch_task)",'
    '"mcp(workflow-mcp/submit_handoff)"'
    ']}}'
)


def build_prompt(
    task_id: str,
    status: str,
    role: str,
    head_sha: str,
    request_id: str,
    *,
    discussion_round: int | None = None,
    max_discussion_rounds: int | None = None,
) -> str:
    """Give the assigned role a bounded, single-stage handoff."""
    if status == "DISCUSS_LEAD":
        return (
            f"You are acting as Technical Lead role '{role}' for Level-L AgentRelay task '{task_id}' "
            f"at stage '{status}' (discussion round {discussion_round}/{max_discussion_rounds}). "
            f"Use workflow-mcp `fetch_task` with task_id='{task_id}' to read the task brief and any prior co-lead feedback. "
            f"Perform read-only reconnaissance only—do NOT modify project files or run mutating commands. "
            f"Draft or refine a complete technical plan (architecture, file whitelist, risks, rollback, and verification plan) "
            f"and submit it via `submit_handoff` with task_id='{task_id}', head_sha='{head_sha}', "
            f"and request_id='{request_id}' (without setting `decision`). Do NOT dispatch or trigger any subsequent handoff. "
            "If blocked, set outcome='blocked' and explain what is needed."
        )
    if status == "DISCUSS_CO_LEAD":
        return (
            f"You are acting as equal-status Co-Lead Technical Lead role '{role}' for Level-L AgentRelay task '{task_id}' "
            f"at stage '{status}' (discussion round {discussion_round}/{max_discussion_rounds}). "
            f"Both Technical Leads share joint accountability for the quality and safety of the final deliverable. "
            f"Use workflow-mcp `fetch_task` with task_id='{task_id}' to read the task brief and the lead's proposal. "
            f"Perform read-only code inspection only—do NOT modify any project files. "
            f"Critically evaluate architecture, security, data/migration risks, edge cases, and verification gaps. "
            f"Submit your review via `submit_handoff` with task_id='{task_id}', head_sha='{head_sha}', "
            f"request_id='{request_id}', and an explicit `decision`: pass decision='agree' to co-sign the plan, "
            f"or decision='revise' with concrete counterexamples/required changes (note: on the final round "
            f"{discussion_round}/{max_discussion_rounds}, decision='revise' pauses and escalates to the user). "
            "Do NOT dispatch or trigger any subsequent handoff. "
            "If blocked, set outcome='blocked' and explain what is needed."
        )
    if status == "PLAN_HANDOFF":
        return (
            f"You are acting as Technical Lead role '{role}' for Level-L AgentRelay task '{task_id}' "
            f"at stage '{status}'. The co-leads have agreed on the plan. "
            f"Use workflow-mcp `fetch_task` with task_id='{task_id}' to read the co-signed plan. "
            f"Do NOT modify project files—compile the co-signed plan into a deterministic 6-part execution blueprint "
            f"for the worker and submit it via `submit_handoff` with task_id='{task_id}', head_sha='{head_sha}', "
            f"and request_id='{request_id}'. Do NOT dispatch or trigger any subsequent handoff. "
            "If blocked, set outcome='blocked' and explain what is needed."
        )
    return (
        f"You are role '{role}' for AgentRelay task '{task_id}' at stage '{status}'. "
        f"Read workflow-mcp fetch_task with task_id='{task_id}'. "
        "Work only on this stage and within the authorized scope. Protect existing changes. "
        "Choose checks appropriate to the task and serialize checks sharing build outputs. "
        "Do not dispatch, approve, commit or merge. "
        f"Report changes and verification via submit_handoff with task_id='{task_id}', "
        f"head_sha='{head_sha}', request_id='{request_id}'. "
        "If blocked, set outcome='blocked' and explain what is needed."
    )


_NPM_SHIM_RE = re.compile(r"""["']?(?:%~?dp0%?[\\/]+)([^"'\r\n]+?\.c?m?js)["']?""", re.IGNORECASE)


def resolve_windows_runner_prefix(executable: Path, *, windows: bool | None = None) -> list[str]:
    """Unwrap npm .cmd/.bat shims into [node.exe, entry.js] on Windows to avoid cmd.exe quoting and 8K limits."""
    is_win = IS_WINDOWS if windows is None else windows
    if not is_win or executable.suffix.lower() not in (".cmd", ".bat"):
        return [str(executable)]
    try:
        content = executable.read_bytes()[:8192].decode("utf-8", errors="ignore")
    except OSError:
        return [str(executable)]
    match = _NPM_SHIM_RE.search(content)
    if not match:
        return [str(executable)]
    target_js = (executable.parent / match.group(1).replace("\\", "/")).resolve()
    if not target_js.is_file():
        return [str(executable)]
    local_node = executable.parent / "node.exe"
    node_exe = str(local_node) if local_node.is_file() else shutil.which("node")
    if not node_exe:
        return [str(executable)]
    return [node_exe, str(target_js)]


_FORBIDDEN_LONG_FLAGS = (
    "--model",
    "--effort",
    "-effort",
    "--settings",
    "-settings",
    "--reasoning-effort",
    "--model-reasoning-effort",
    "--profile",
)


def _is_allowed_config_override(value: str) -> bool:
    key, sep, raw_val = value.partition("=")
    if not sep:
        return False
    return key.strip().casefold() == "approval_policy" and bool(raw_val.strip())


def validate_extra_args(extra_args: tuple[str, ...] | list[str]) -> None:
    """Reject extra_args attempting to override model, effort, profile, or disallowed config keys."""
    i = 0
    total = len(extra_args)
    while i < total:
        arg = extra_args[i]
        lower = arg.casefold()
        for flag in _FORBIDDEN_LONG_FLAGS:
            if lower == flag or lower.startswith(f"{flag}="):
                raise Rejected(f"runner extra_args cannot override {flag}")
        if not arg.startswith("--"):
            if arg.startswith("-m") or arg.startswith("-p"):
                raise Rejected(f"runner extra_args cannot override {arg[:2]}")
            if arg == "-c":
                if i + 1 >= total or not _is_allowed_config_override(extra_args[i + 1]):
                    raise Rejected("runner extra_args cannot use -c to override model, effort, profile, or config")
                i += 2
                continue
            if arg.startswith("-c="):
                if not _is_allowed_config_override(arg[3:]):
                    raise Rejected("runner extra_args cannot use -c to override model, effort, profile, or config")
                i += 1
                continue
            if arg.startswith("-c"):
                if not _is_allowed_config_override(arg[2:]):
                    raise Rejected("runner extra_args cannot use -c to override model, effort, profile, or config")
                i += 1
                continue
        if lower == "--config":
            if i + 1 >= total or not _is_allowed_config_override(extra_args[i + 1]):
                raise Rejected("runner extra_args cannot use --config to override model, effort, profile, or config")
            i += 2
            continue
        if lower.startswith("--config="):
            if not _is_allowed_config_override(arg.split("=", 1)[1]):
                raise Rejected("runner extra_args cannot use --config to override model, effort, profile, or config")
            i += 1
            continue
        i += 1


def build_command(
    profile: Profile,
    runner: Runner,
    prompt: str,
    model_spec: ModelSpec | None = None,
    *,
    role: str | None = None,
    status: str | None = None,
) -> list[str]:
    """Build the official non-interactive CLI invocation for the configured runner."""
    is_co_lead = runner.is_co_lead or status == "DISCUSS_CO_LEAD" or (profile.co_lead is not None and role == profile.co_lead)
    expected_model = fixed_model_for_kind(runner.kind, co_lead=is_co_lead)
    if model_spec is None:
        model_spec = expected_model
    elif model_spec != expected_model:
        raise Rejected(f"unsupported model {model_spec.label()!r}; only {expected_model.label()!r} is allowed")
    validate_extra_args(runner.extra_args)
    prefix = resolve_windows_runner_prefix(runner.executable)
    if runner.kind == "codex":
        cmd = [*prefix, "exec", "-C", str(profile.repository_root)]
        if model_spec is not None:
            cmd.extend(["-m", model_spec.model])
            if model_spec.effort:
                cmd.extend(["-c", f'model_reasoning_effort="{model_spec.effort}"'])
        if status in (*DISCUSS_STAGES, "PLAN_HANDOFF"):
            cmd.extend(["-s", "read-only"])
        cmd.extend([
            "-c", 'mcp_servers.workflow-mcp.default_tools_approval_mode="approve"',
            "-c", 'mcp_servers.workflow-mcp.enabled_tools=["fetch_task", "submit_handoff"]',
        ])
        if profile.profile_path is not None and role is not None:
            mcp_args = ["-I", "-m", "agentrelay.mcp", "--profile", str(profile.profile_path), "--role", role]
            cmd.extend([
                "-c", f"mcp_servers.workflow-mcp.command={json.dumps(sys.executable)}",
                "-c", f"mcp_servers.workflow-mcp.args={json.dumps(mcp_args)}",
                "-c", f"mcp_servers.workflow-mcp.cwd={json.dumps(str(profile.repository_root))}",
            ])
        cmd.extend([*runner.extra_args, prompt])
        return cmd
    if runner.kind == "antigravity":
        cmd = [
            *prefix,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--settings",
            AGY_SCOPED_SETTINGS,
        ]
        if model_spec is not None:
            cmd.extend(["--model", model_spec.model])
            if model_spec.effort:
                cmd.extend(["--effort", model_spec.effort])
        cmd.extend(runner.extra_args)
        return cmd
    raise Rejected("unsupported runner kind")


def _dispatch_result(task, before, request_id):
    """A different writer's handoff must not count as this runner's result."""
    receipt = task.receipts.get(request_id)
    if (not receipt or receipt["role"] != before["owner"]
            or receipt["head_sha"] != before["head_sha"]):
        return "missing", ""
    outcome = "blocked" if receipt["status"] == "BLOCKED" else "completed"
    prefix = f"## {before['status']}"
    suffix = f" · {before['owner']} · {request_id}\n"
    section = ""
    for part in task.body.split("\n## "):
        head, _, rest = part.partition("\n")
        candidate = f"## {head}\n"
        if candidate.startswith(prefix) and candidate.endswith(suffix):
            section = rest.strip()
            break
    if len(section) > MAX_SUMMARY_CHARS:
        section = section[: MAX_SUMMARY_CHARS - 3].rstrip() + "..."
    return outcome, section


@contextmanager
def _open_dispatch_lock(dir_handle: int | Path, task_id: str):
    if IS_WINDOWS or isinstance(dir_handle, Path):
        lock_path = Path(dir_handle) / f".{task_id}.dispatch.lock"
        if is_reparse_or_symlink(lock_path):
            raise Rejected("dispatch lock is unavailable or unsafe")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
        try:
            lock_fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise Rejected("dispatch lock is unavailable or unsafe") from exc
        try:
            if is_reparse_or_symlink(lock_path):
                raise Rejected("dispatch lock is unavailable or unsafe")
            verify_regular(lock_fd)
            try:
                lock_file(lock_fd, nonblocking=True)
            except BlockingIOError as exc:
                raise Rejected("dispatch already in progress for this task") from exc
            yield
        finally:
            with suppress(OSError):
                unlock_file(lock_fd)
            os.close(lock_fd)
        return

    flags = os.O_CREAT | os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        lock_fd = os.open(f".{task_id}.dispatch.lock", flags, 0o600, dir_fd=dir_handle)
    except OSError as exc:
        raise Rejected("dispatch lock is unavailable or unsafe") from exc
    try:
        verify_regular(lock_fd)
        try:
            lock_file(lock_fd, nonblocking=True)
        except BlockingIOError as exc:
            raise Rejected("dispatch already in progress for this task") from exc
        yield
    finally:
        with suppress(OSError):
            unlock_file(lock_fd)
        os.close(lock_fd)


def _open_log_file(profile: Profile, task_id: str, stage: str, role: str) -> tuple[Path, int]:
    log_parts = (*profile.task_dir[:-1], "logs")
    if IS_WINDOWS:
        root = profile.repository_root
        if is_reparse_or_symlink(root):
            raise Rejected("could not open the configured project root")
        try:
            info = os.lstat(root)
        except OSError as exc:
            raise Rejected("could not open the configured project root") from exc
        verify_root_identity(info, profile.root_identity)
        current = root
        for part in log_parts:
            next_dir = current / part
            if is_reparse_or_symlink(next_dir):
                raise Rejected("log directory is missing or unsafe")
            try:
                try:
                    os.mkdir(next_dir)
                except FileExistsError:
                    pass
                if is_reparse_or_symlink(next_dir) or not next_dir.is_dir():
                    raise Rejected("log directory is missing or unsafe")
                next_dir.resolve(strict=True).relative_to(root)
            except (OSError, RuntimeError, ValueError) as exc:
                raise Rejected("log directory is missing or unsafe") from exc
            current = next_dir
        filename = f"{task_id}-{stage.lower()}-{role}-{uuid4().hex[:8]}.log"
        log_path = current / filename
        log_fd = os.open(
            log_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o600,
        )
        return log_path, log_fd

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(profile.repository_root, flags)
    except OSError as exc:
        raise Rejected("could not open the configured project root") from exc

    try:
        info = os.fstat(fd)
        verify_root_identity(info, profile.root_identity)
        for part in log_parts:
            try:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                raise Rejected("log directory is missing or unsafe") from exc
            os.close(fd)
            fd = child

        filename = f"{task_id}-{stage.lower()}-{role}-{uuid4().hex[:8]}.log"
        log_fd = os.open(
            filename,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=fd,
        )
        log_path = profile.repository_root.joinpath(*log_parts, filename)
        return log_path, log_fd
    finally:
        os.close(fd)


def dispatch_task(
    controller,
    task_id: str,
    *,
    timeout: int | None = None,
    dry_run: bool = False,
    tier: str | None = None,
) -> dict:
    """Dispatch the active stage owner's configured official CLI once and return a compact summary."""
    depth = os.environ.get(DISPATCH_DEPTH_ENV, "").strip()
    if depth not in ("", "0"):
        raise Rejected("nested dispatch is forbidden")

    before = controller.status(task_id)
    if not before["current_revision"]:
        raise Rejected("project branch or HEAD changed; rebind before dispatching")
    if before["status"] in OPERATOR_GATED or before["owner"] is None:
        raise Rejected("task is not waiting on an agent role")

    role = before["owner"]
    runner = controller.profile.runner_for(role)
    model_spec = runner.model_for(before["level"], tier=tier)
    effective_timeout = runner.timeout_seconds if timeout is None else timeout
    if (
        isinstance(effective_timeout, bool)
        or not isinstance(effective_timeout, int)
        or not (1 <= effective_timeout <= 1800)
    ):
        raise Rejected("dispatch timeout must be between 1 and 1800 seconds")

    request_id = f"dispatch-{role}-{uuid4().hex[:12]}"
    prompt = build_prompt(
        task_id,
        before["status"],
        role,
        before["head_sha"],
        request_id,
        discussion_round=before.get("discussion_round"),
        max_discussion_rounds=before.get("max_discussion_rounds"),
    )
    command = build_command(
        controller.profile,
        runner,
        prompt,
        model_spec,
        role=role,
        status=before["status"],
    )

    if dry_run:
        plan = {
            "dry_run": True,
            "project_id": controller.profile.project_id,
            "task_id": task_id,
            "manager": before["manager"],
            "owner": role,
            "role": role,
            "runner_kind": runner.kind,
            "selected_model": model_spec.label() if model_spec else None,
            "from_status": before["status"],
            "head_sha": before["head_sha"],
            "request_id": request_id,
            "timeout_seconds": effective_timeout,
            "command": command,
        }
        if before.get("route") == "discuss":
            plan["discussion_round"] = before["discussion_round"]
            plan["max_discussion_rounds"] = before["max_discussion_rounds"]
        return plan

    store = TaskStore(controller.profile)
    with store.directory(task_id) as (dir_fd, filename):
        with _open_dispatch_lock(dir_fd, task_id):
            log_path, log_fd = _open_log_file(controller.profile, task_id, before["status"], role)
            child_env = dict(os.environ)
            child_env[DISPATCH_DEPTH_ENV] = "1"
            started = time.monotonic()
            popen_kwargs = {
                "cwd": str(controller.profile.repository_root),
                "env": child_env,
                "stdin": subprocess.DEVNULL,
                "stderr": subprocess.STDOUT,
            }
            if IS_WINDOWS:
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            with os.fdopen(log_fd, "wb") as log_stream:
                popen_kwargs["stdout"] = log_stream
                proc = subprocess.Popen(command, **popen_kwargs)
                try:
                    returncode = proc.wait(timeout=effective_timeout)
                except subprocess.TimeoutExpired as exc:
                    if IS_WINDOWS:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            check=False,
                        )
                        with suppress(subprocess.TimeoutExpired):
                            proc.wait(timeout=5)
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait()
                    else:
                        proc.kill()
                        proc.wait()
                    log_stream.write(
                        f"\n[agentrelay] dispatch timed out after {effective_timeout}s\n".encode("utf-8")
                    )
                    log_stream.flush()
                    raise Rejected(
                        f"dispatch timed out after {effective_timeout}s; see {log_path}"
                    ) from exc

            after = controller.status(task_id)
            outcome, summary = _dispatch_result(store.load(dir_fd, filename), before, request_id)

    duration = round(time.monotonic() - started, 3)
    advanced = (outcome == "completed" and after["current_revision"]
                and after["head_sha"] == before["head_sha"] and after["status"] != before["status"])
    if returncode != 0 and outcome == "missing":
        raise Rejected(
            f"runner exited with code {returncode} without advancing task; see {log_path}"
        )

    result = {
        "project_id": controller.profile.project_id,
        "task_id": task_id,
        "manager": before["manager"],
        "owner": role,
        "dispatched_role": role,
        "runner_kind": runner.kind,
        "selected_model": model_spec.label() if model_spec else None,
        "request_id": request_id,
        "from_status": before["status"],
        "to_status": after["status"],
        "next_owner": after["owner"],
        "next_action": after["next_action"],
        "outcome": outcome,
        "advanced": advanced,
        "exit_code": returncode,
        "duration_seconds": duration,
        "log_path": str(log_path),
        "summary": summary,
    }
    if after.get("route") == "discuss":
        result["discussion_round"] = after["discussion_round"]
        result["max_discussion_rounds"] = after["max_discussion_rounds"]
    return result
