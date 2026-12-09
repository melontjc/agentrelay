"""One-step onboarding for local Git repositories."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil

from ._fs import IS_WINDOWS, is_executable_file, is_reparse_or_symlink
from .adapters import workspace_config, workspace_instructions
from .projects import load_profile, revision
from .protocol import (
    DEFAULT_DISCUSSION_ROUNDS,
    MAX_DISCUSSION_ROUNDS,
    MIN_DISCUSSION_ROUNDS,
    PROJECT_ID,
    ROLE,
    Rejected,
    matches,
)

DEFAULT_CODEX_PATH = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
DEFAULT_AGY_PATH = Path.home() / ".local" / "bin" / "agy"
AGENTS_MARKER = "# AgentRelay 协作规则"


def _default_codex_candidates() -> tuple[Path, ...]:
    if not IS_WINDOWS:
        return (DEFAULT_CODEX_PATH,)
    candidates = []
    if appdata := os.environ.get("APPDATA"):
        candidates.append(Path(appdata) / "npm" / "codex.cmd")
    if localappdata := os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(localappdata) / "Programs" / "codex" / "codex.exe")
    candidates.append(Path.home() / ".local" / "bin" / "codex.exe")
    return tuple(candidates)


def _default_agy_candidates() -> tuple[Path, ...]:
    if not IS_WINDOWS:
        return (DEFAULT_AGY_PATH,)
    candidates = []
    if localappdata := os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(localappdata) / "agy" / "bin" / "agy.exe")
        candidates.append(Path(localappdata) / "Programs" / "antigravity" / "agy.exe")
    candidates.extend([
        Path.home() / ".local" / "bin" / "agy.exe",
        Path.home() / ".local" / "bin" / "agy.cmd",
    ])
    if appdata := os.environ.get("APPDATA"):
        candidates.append(Path(appdata) / "npm" / "agy.cmd")
    return tuple(candidates)


def _detect_executable(explicit: Path | None, candidates: tuple[Path, ...], which_name: str) -> Path | None:
    if explicit is not None:
        candidate = explicit.expanduser()
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise Rejected(f"{which_name} executable is unavailable: {explicit}") from exc
        if not is_executable_file(resolved):
            raise Rejected(f"{which_name} executable is not executable: {explicit}")
        return resolved

    which_hit = shutil.which(which_name)
    if IS_WINDOWS:
        found = [Path(which_hit)] if which_hit else []
        found.extend(candidates)
    else:
        found = list(candidates)
        if which_hit:
            found.append(Path(which_hit))
    for item in found:
        try:
            resolved = item.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if is_executable_file(resolved):
            return resolved
    return None


def _write_project_file(path: Path, content: str, *, force: bool) -> str:
    if is_reparse_or_symlink(path.parent):
        raise Rejected(f"refusing to write under symbolic link directory: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if is_reparse_or_symlink(path):
        raise Rejected(f"refusing to overwrite symbolic link: {path}")
    if path.exists() and not force:
        return "skipped_existing"
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(content)
    return "written"


def _update_agents_md(path: Path, instructions: str) -> str:
    if is_reparse_or_symlink(path):
        raise Rejected(f"refusing to modify symbolic link: {path}")
    if not path.exists():
        with path.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(instructions)
        return "written"
    existing = path.read_text(encoding="utf-8")
    if AGENTS_MARKER in existing:
        return "already_present"
    separator = "" if not existing or existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(f"{existing}{separator}{instructions}")
    return "appended"


def setup_project(
    *,
    repo: Path,
    project_id: str,
    prefix: str | None = None,
    profile_out: Path | None = None,
    implementer: str = "sol",
    reviewer: str = "neon",
    co_lead: str | None = "astra",
    max_discussion_rounds: int = DEFAULT_DISCUSSION_ROUNDS,
    codex_bin: Path | None = None,
    agy_bin: Path | None = None,
    force: bool = False,
) -> dict:
    """Create a trusted project profile and write workspace MCP and AGENTS rules."""
    if not matches(PROJECT_ID, project_id):
        raise Rejected("invalid project_id (use uppercase letters and digits, max 24 chars)")
    task_prefix = project_id if prefix is None else prefix
    if not matches(PROJECT_ID, task_prefix):
        raise Rejected("invalid task prefix (use uppercase letters and digits, max 24 chars)")
    if not matches(ROLE, implementer) or not matches(ROLE, reviewer) or implementer == reviewer:
        raise Rejected("implementer and reviewer must be distinct valid role names")
    if co_lead is not None:
        if not matches(ROLE, co_lead) or co_lead in (implementer, reviewer):
            raise Rejected("co_lead must be a distinct valid role name")
    if (
        isinstance(max_discussion_rounds, bool)
        or not isinstance(max_discussion_rounds, int)
        or not (MIN_DISCUSSION_ROUNDS <= max_discussion_rounds <= MAX_DISCUSSION_ROUNDS)
    ):
        raise Rejected(
            f"max_discussion_rounds must be between {MIN_DISCUSSION_ROUNDS} and {MAX_DISCUSSION_ROUNDS}"
        )

    try:
        resolved_repo = repo.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise Rejected("target repository path does not exist") from exc
    if not resolved_repo.is_dir():
        raise Rejected("target repository path must be a directory")

    target_profile = (
        Path.home() / ".agentrelay" / "profiles" / f"{project_id.lower()}.json"
        if profile_out is None
        else profile_out.expanduser()
    )
    if not target_profile.is_absolute():
        raise Rejected("profile output path must be absolute")
    if is_reparse_or_symlink(target_profile):
        raise Rejected("profile output path cannot be a symbolic link")

    existed_before = target_profile.exists()
    if existed_before and not force:
        raise Rejected(f"profile already exists at {target_profile}; pass --force to update")

    codex_exe = _detect_executable(codex_bin, _default_codex_candidates(), "codex")
    agy_exe = _detect_executable(agy_bin, _default_agy_candidates(), "agy")

    runners = {}
    if codex_exe is not None:
        runners[implementer] = {
            "kind": "codex",
            "executable": str(codex_exe),
            "timeout_seconds": 300,
            "models": {
                "S": {"model": "gpt-6.2-sol", "effort": "medium"},
                "M": {"model": "gpt-6.2-sol", "effort": "medium"},
                "L": {"model": "gpt-6.2-sol", "effort": "high"},
                "medium": {"model": "gpt-6.2-sol", "effort": "medium"},
                "high": {"model": "gpt-6.2-sol", "effort": "high"},
            },
        }
        if co_lead is not None:
            runners[co_lead] = {
                "kind": "codex",
                "executable": str(codex_exe),
                "timeout_seconds": 300,
                "models": {
                    "L": {"model": "gpt-6.2-astra", "effort": "medium"},
                    "default": {"model": "gpt-6.2-astra", "effort": "medium"},
                    "medium": {"model": "gpt-6.2-astra", "effort": "medium"},
                    "high": {"model": "gpt-6.2-astra", "effort": "high"},
                },
            }
    if agy_exe is not None:
        runners[reviewer] = {
            "kind": "antigravity",
            "executable": str(agy_exe),
            "timeout_seconds": 300,
            "models": {
                "S": {"model": "gemini-4-neon-medium"},
                "M": {"model": "gemini-4-neon-medium"},
                "L": {"model": "gemini-4-neon-high"},
                "medium": {"model": "gemini-4-neon-medium"},
                "high": {"model": "gemini-4-neon-high"},
            },
        }

    roles_payload = {
        "implementer": implementer,
        "reviewer": reviewer,
    }
    if co_lead is not None:
        roles_payload["co_lead"] = co_lead

    payload: dict = {
        "project_id": project_id,
        "repository_root": str(resolved_repo),
        "task_dir": ".agent-workflow/tasks",
        "task_id_prefix": task_prefix,
        "roles": roles_payload,
    }
    if co_lead is not None:
        payload["max_discussion_rounds"] = max_discussion_rounds
    if runners:
        payload["runners"] = runners

    target_profile.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    previous_text = target_profile.read_text(encoding="utf-8") if existed_before else None
    target_profile.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    try:
        profile = load_profile(target_profile)
        revision(profile)
    except Exception:
        if not existed_before:
            target_profile.unlink(missing_ok=True)
        elif previous_text is not None:
            target_profile.write_text(previous_text, encoding="utf-8")
        raise

    codex_status = _write_project_file(
        resolved_repo / ".codex" / "config.toml",
        workspace_config("codex", target_profile, profile, profile.implementer),
        force=force,
    )
    agy_status = _write_project_file(
        resolved_repo / ".agents" / "mcp_config.json",
        workspace_config("antigravity", target_profile, profile, profile.reviewer),
        force=force,
    )
    agents_status = _update_agents_md(
        resolved_repo / "AGENTS.md",
        workspace_instructions(target_profile, profile),
    )

    return {
        "project_id": profile.project_id,
        "repository_root": str(profile.repository_root),
        "profile_path": str(target_profile),
        "detected_runners": sorted(runners.keys()),
        "files": {
            "profile": "written",
            "codex_config": codex_status,
            "antigravity_config": agy_status,
            "agents_md": agents_status,
        },
    }
