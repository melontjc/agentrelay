"""Trusted project profiles and a read-only Git binding."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess

from ._fs import is_executable_file, is_reparse_or_symlink, verify_root_identity
from .protocol import (
    DEFAULT_DISCUSSION_ROUNDS,
    GIT_SHA,
    MAX_DISCUSSION_ROUNDS,
    MIN_DISCUSSION_ROUNDS,
    PROJECT_ID,
    ROLE,
    STAGE_ROLE,
    Rejected,
    matches,
    unique_object,
)

MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ALLOWED_MODEL_KEYS = {"S", "M", "L", "default", "medium", "high"}
ALLOWED_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
CLIENTS = ("codex", "antigravity")


@dataclass(frozen=True)
class ModelSpec:
    model: str
    effort: str | None = None

    def label(self) -> str:
        return f"{self.model} ({self.effort})" if self.effort else self.model

    def to_config(self) -> dict[str, str]:
        data = {"model": self.model}
        if self.effort is not None:
            data["effort"] = self.effort
        return data


FIXED_RUNNER_MODELS: dict[str, ModelSpec] = {
    "codex": ModelSpec("gpt-6.2-sol", "medium"),
    "antigravity": ModelSpec("gemini-4-neon-medium"),
}
CO_LEAD_FIXED_MODEL = ModelSpec("gpt-6.2-astra", "medium")


def fixed_model_for_kind(kind: str, *, co_lead: bool = False) -> ModelSpec:
    if kind not in FIXED_RUNNER_MODELS:
        raise Rejected("unsupported runner kind")
    if co_lead and kind == "codex":
        return CO_LEAD_FIXED_MODEL
    return FIXED_RUNNER_MODELS[kind]


def default_runner_models(kind: str, *, co_lead: bool = False) -> dict[str, dict[str, str]]:
    spec = fixed_model_for_kind(kind, co_lead=co_lead)
    keys = ("L", "default", "medium") if co_lead else ("S", "M", "L", "medium")
    return {key: spec.to_config() for key in keys}


@dataclass(frozen=True)
class Runner:
    kind: str
    executable: Path
    extra_args: tuple[str, ...] = ()
    timeout_seconds: int = 300
    models: tuple[tuple[str, ModelSpec], ...] = ()
    is_co_lead: bool = False

    def model_for(self, level: str, *, tier: str | None = None) -> ModelSpec:
        if tier is not None and tier != "medium":
            raise Rejected(f"unsupported model tier {tier!r}; only 'medium' is allowed")
        return fixed_model_for_kind(self.kind, co_lead=self.is_co_lead)


@dataclass(frozen=True)
class Profile:
    project_id: str
    repository_root: Path
    task_dir: tuple[str, ...]
    task_id_prefix: str
    implementer: str
    reviewer: str
    root_identity: tuple[int, int]
    runners: tuple[tuple[str, Runner], ...] = ()
    profile_path: Path | None = None
    co_lead: str | None = None
    max_discussion_rounds: int = DEFAULT_DISCUSSION_ROUNDS

    def configured_roles(self) -> tuple[str, ...]:
        roles = [self.implementer, self.reviewer]
        if self.co_lead is not None:
            roles.append(self.co_lead)
        return tuple(roles)

    def is_primary_role(self, role: str) -> bool:
        return role in (self.implementer, self.reviewer)

    def peer_role(self, role: str) -> str:
        if role == self.implementer:
            return self.reviewer
        if role == self.reviewer:
            return self.implementer
        raise Rejected("role is not configured for this project")

    def role_for_client(self, client: str) -> str:
        if client not in CLIENTS:
            raise Rejected(f"unsupported initiator client {client!r}")
        primary = (self.implementer, self.reviewer)
        matched = [role for role, runner in self.runners if role in primary and runner.kind == client]
        if len(matched) > 1:
            raise Rejected(f"ambiguous runner mapping for client {client!r}")
        if len(matched) == 1:
            return matched[0]
        fallback = self.implementer if client == "codex" else self.reviewer
        bound_other = {role for role, runner in self.runners if role in primary and runner.kind != client}
        if len(bound_other) > 1 or fallback in bound_other:
            raise Rejected(f"ambiguous runner mapping for client {client!r}")
        return fallback

    def stage_owner(self, stage: str, *, manager: str | None = None) -> str:
        slot = STAGE_ROLE[stage]
        if slot == "co_lead":
            if self.co_lead is None:
                raise Rejected("co_lead role is not configured for this project")
            return self.co_lead
        if manager is None:
            return getattr(self, slot)
        if not self.is_primary_role(manager):
            raise Rejected("task manager is not configured for this project")
        return manager if slot == "reviewer" else self.peer_role(manager)

    def accepts_role(self, role):
        return role in self.configured_roles()

    def runner_for(self, role: str) -> Runner:
        for name, runner in self.runners:
            if name == role:
                return runner
        raise Rejected(f"no CLI runner configured for role {role!r}")


def _parse_models(raw) -> tuple[tuple[str, ModelSpec], ...]:
    if not isinstance(raw, dict):
        raise Rejected("invalid runner models configuration")
    parsed = []
    for key, spec in raw.items():
        if key not in ALLOWED_MODEL_KEYS:
            raise Rejected(f"unsupported model routing key {key!r}")
        if not isinstance(spec, dict):
            raise Rejected("invalid model specification")
        keys = set(spec)
        if "model" not in keys or not keys.issubset({"model", "effort"}):
            raise Rejected("unexpected or missing model fields")
        model = spec["model"]
        if not matches(MODEL_NAME, model):
            raise Rejected("invalid model identifier")
        effort = spec.get("effort")
        if effort is not None and (not isinstance(effort, str) or effort not in ALLOWED_EFFORTS):
            raise Rejected("invalid model reasoning effort")
        parsed.append((key, ModelSpec(model, effort)))
    return tuple(parsed)


def _parse_runners(raw, valid_roles, *, co_lead: str | None = None) -> tuple[tuple[str, Runner], ...]:
    if not isinstance(raw, dict):
        raise Rejected("invalid project runners configuration")
    parsed = []
    for role, spec in raw.items():
        if role not in valid_roles:
            raise Rejected(f"runner role {role!r} is not configured for this project")
        if not isinstance(spec, dict):
            raise Rejected("invalid runner specification")
        keys = set(spec)
        required = {"kind", "executable"}
        optional = {"extra_args", "timeout_seconds", "models"}
        if not required.issubset(keys) or not keys.issubset(required | optional):
            raise Rejected("unexpected or missing runner fields")
        kind = spec["kind"]
        if kind not in ("codex", "antigravity"):
            raise Rejected("unsupported runner kind")
        exe_value = spec["executable"]
        if not isinstance(exe_value, str) or not exe_value or "\x00" in exe_value:
            raise Rejected("invalid runner executable")
        exe_path = Path(exe_value)
        if not exe_path.is_absolute():
            raise Rejected("runner executable must be an absolute path")
        try:
            resolved = exe_path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise Rejected("runner executable is unavailable") from exc
        if not is_executable_file(resolved):
            raise Rejected("runner executable must be an executable regular file")

        raw_args = spec.get("extra_args", [])
        if (not isinstance(raw_args, list) or len(raw_args) > 16
                or not all(isinstance(arg, str) and "\x00" not in arg for arg in raw_args)):
            raise Rejected("invalid runner extra_args")

        timeout = spec.get("timeout_seconds", 300)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not (1 <= timeout <= 1800):
            raise Rejected("runner timeout_seconds must be between 1 and 1800")

        models = _parse_models(spec["models"]) if "models" in spec else ()
        parsed.append((role, Runner(kind, resolved, tuple(raw_args), timeout, models, is_co_lead=(co_lead is not None and role == co_lead))))
    return tuple(parsed)


def load_profile(path: Path) -> Profile:
    try:
        values = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError) as exc:
        raise Rejected("could not load project profile") from exc
    required = {"project_id", "repository_root", "task_dir", "task_id_prefix", "roles"}
    optional = {"runners", "max_discussion_rounds"}
    if not isinstance(values, dict):
        raise Rejected("unexpected or missing project profile fields")
    keys = set(values)
    if not required.issubset(keys) or not keys.issubset(required | optional):
        raise Rejected("unexpected or missing project profile fields")

    project_id = values["project_id"]
    prefix = values["task_id_prefix"]
    if not matches(PROJECT_ID, project_id) or not matches(PROJECT_ID, prefix):
        raise Rejected("invalid project identity or task prefix")

    root_value = values["repository_root"]
    if not isinstance(root_value, str) or "\x00" in root_value:
        raise Rejected("invalid repository root")
    root = Path(root_value)
    if not root.is_absolute() or is_reparse_or_symlink(root):
        raise Rejected("repository root must be absolute")
    try:
        if root.resolve(strict=True) != root or not root.is_dir():
            raise Rejected("repository root must be a canonical directory")
        token = root.stat()
    except (OSError, RuntimeError) as exc:
        raise Rejected("repository root is unavailable") from exc

    task_dir = values["task_dir"]
    if not isinstance(task_dir, str) or not task_dir or "\x00" in task_dir or "\\" in task_dir or ":" in task_dir:
        raise Rejected("invalid task directory")
    parts = tuple(task_dir.split("/"))
    if PurePosixPath(task_dir).is_absolute() or any(part.casefold() in ("", ".", "..", ".git") for part in parts):
        raise Rejected("task directory must stay inside the project")
    roles = values["roles"]
    if (
        not isinstance(roles, dict)
        or not {"implementer", "reviewer"}.issubset(roles)
        or not set(roles).issubset({"implementer", "reviewer", "co_lead"})
    ):
        raise Rejected("invalid project roles")
    role_values = list(roles.values())
    if not all(matches(ROLE, name) for name in role_values) or len(role_values) != len(set(role_values)):
        raise Rejected("project roles must be distinct valid identifiers")
    max_rounds = values.get("max_discussion_rounds", DEFAULT_DISCUSSION_ROUNDS)
    if (
        isinstance(max_rounds, bool)
        or not isinstance(max_rounds, int)
        or not (MIN_DISCUSSION_ROUNDS <= max_rounds <= MAX_DISCUSSION_ROUNDS)
    ):
        raise Rejected(
            f"max_discussion_rounds must be an integer between {MIN_DISCUSSION_ROUNDS} and {MAX_DISCUSSION_ROUNDS}"
        )
    runners = _parse_runners(values["runners"], tuple(role_values), co_lead=roles.get("co_lead")) if "runners" in values else ()
    return Profile(
        project_id,
        root,
        parts,
        prefix,
        roles["implementer"],
        roles["reviewer"],
        (token.st_dev, token.st_ino),
        runners,
        profile_path=path.resolve(),
        co_lead=roles.get("co_lead"),
        max_discussion_rounds=max_rounds,
    )


def _git(profile: Profile, *args):
    root = profile.repository_root
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0")
    try:
        return subprocess.check_output(
            ["git", "-C", str(root), *args], env=environment, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="strict", timeout=5,
        ).rstrip("\r\n")
    except (OSError, subprocess.SubprocessError) as exc:
        raise Rejected("could not verify the project's Git state") from exc


def revision(profile: Profile):
    root = profile.repository_root
    try:
        if is_reparse_or_symlink(root):
            raise Rejected("configured project root has changed")
        info = root.stat()
        verify_root_identity(info, profile.root_identity)
        if root.resolve(strict=True) != root:
            raise Rejected("configured project root has changed")
        if is_reparse_or_symlink(root / ".git"):
            raise Rejected("repository metadata cannot be a symbolic link")
    except (OSError, RuntimeError) as exc:
        raise Rejected("configured project root is unavailable") from exc
    canonical = _git(profile, "rev-parse", "--show-toplevel")
    try:
        canonical_root = Path(canonical).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise Rejected("configured directory is not the Git repository root") from exc
    if canonical_root != root:
        raise Rejected("configured directory is not the Git repository root")
    branch = _git(profile, "symbolic-ref", "--short", "HEAD")
    head = _git(profile, "rev-parse", "--verify", "HEAD")
    if not branch or not matches(GIT_SHA, head):
        raise Rejected("project must be on a named branch with a commit")
    return branch, head
