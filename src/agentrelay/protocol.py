"""Versioned Markdown task records and their validated state."""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
import hashlib
import json
import re

PROTOCOL_VERSION = 1
MAX_TASK_BYTES = 262_144
MAX_RESULT_BYTES = 8_000
PROJECT_ID = re.compile(r"[A-Z][A-Z0-9]{0,23}")
TASK_ID = re.compile(r"[A-Z][A-Z0-9]{0,23}-[0-9]{3,8}")
ROLE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
GIT_SHA = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?")
SHA256 = re.compile(r"[a-f0-9]{64}")
MIN_DISCUSSION_ROUNDS = 1
MAX_DISCUSSION_ROUNDS = 5
DEFAULT_DISCUSSION_ROUNDS = 3
DISCUSS_DECISIONS = ("agree", "revise")
DISCUSS_STAGES = ("DISCUSS_LEAD", "DISCUSS_CO_LEAD")
PLAN_LOCKED_STAGES = ("PLAN_HANDOFF", "IMPLEMENT", "REVIEW", "AWAITING_APPROVAL", "CLOSED")
ROUTES = {
    "solo": ("IMPLEMENT",),
    "review": ("PROPOSE", "REVIEW", "FINALIZE"),
    "discuss": ("DISCUSS_LEAD", "DISCUSS_CO_LEAD", "PLAN_HANDOFF", "IMPLEMENT", "REVIEW"),
}
STAGE_ROLE = {
    "IMPLEMENT": "implementer",
    "PROPOSE": "implementer",
    "REVIEW": "reviewer",
    "FINALIZE": "implementer",
    "DISCUSS_LEAD": "reviewer",
    "DISCUSS_CO_LEAD": "co_lead",
    "PLAN_HANDOFF": "reviewer",
}
TERMINAL = ("AWAITING_APPROVAL", "CLOSED")
OPERATOR_GATED = ("AWAITING_DECISION", "AWAITING_APPROVAL", "CLOSED")


class Rejected(ValueError):
    """A request failed protocol or project checks."""


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise Rejected(f"duplicate field: {key}")
        value[key] = item
    return value


@dataclass(frozen=True)
class Task:
    protocol_version: int
    project_id: str
    id: str
    level: str
    route: str
    status: str
    owner: str | None
    branch: str
    base_sha: str
    head_sha: str
    reviewed_sha: str | None
    receipts: dict
    body: str
    manager: str | None = None
    discussion_round: int | None = None
    max_discussion_rounds: int | None = None
    plan_agreed_sha: str | None = None

    def has_legacy_blocker(self):
        """Older workers could advance despite reporting BLOCKED. Check this round only."""
        if self.status != "AWAITING_APPROVAL":
            return False
        first_transition = (ROUTES[self.route] + ("AWAITING_APPROVAL",))[1]
        body = self.body
        for request_id, receipt in reversed(self.receipts.items()):
            if receipt["head_sha"] != self.head_sha:
                break
            marker = f" · {receipt['role']} · {request_id}\n\nCommit: `{self.head_sha}`\n\n"
            body, found, report = body.rpartition(marker)
            if not found:
                break
            if receipt["status"] == "BLOCKED":
                continue  # This attempt did not advance. A later retry completed the stage.
            if handoff_outcome(report, "completed") == "blocked":
                return True
            if receipt["status"] == first_transition:
                break
        return False

    def summary(self):
        last = next(reversed(self.receipts.values()), None)
        blocked = (last and last["status"] == "BLOCKED" and last["head_sha"] == self.head_sha
                   and last["role"] == self.owner)
        next_action = (
            "review_legacy_blocker" if self.has_legacy_blocker()
            else "approve_manually" if self.status == "AWAITING_APPROVAL"
            else "resolve_plan_manually" if self.status == "AWAITING_DECISION"
            else "none" if self.status == "CLOSED"
            else "resolve_blocker" if blocked
            else "start_owner_manually"
        )
        data = {
            "protocol_version": self.protocol_version,
            "project_id": self.project_id,
            "id": self.id,
            "level": self.level,
            "route": self.route,
            "status": self.status,
            "manager": self.manager,
            "owner": self.owner,
            "branch": self.branch,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "reviewed_sha": self.reviewed_sha,
            "next_action": next_action,
        }
        if self.route == "discuss":
            data["discussion_round"] = self.discussion_round
            data["max_discussion_rounds"] = self.max_discussion_rounds
            data["plan_agreed_sha"] = self.plan_agreed_sha
        return data


DISCUSS_META_FIELDS = ("discussion_round", "max_discussion_rounds", "plan_agreed_sha")
OPTIONAL_META_FIELDS = {"manager"}
BASE_META_FIELDS = {field.name for field in fields(Task)} - {"body", *DISCUSS_META_FIELDS}


def validate(task: Task):
    if type(task.protocol_version) is not int or task.protocol_version != PROTOCOL_VERSION:
        raise Rejected("unsupported task protocol version")
    if not matches(PROJECT_ID, task.project_id) or not matches(TASK_ID, task.id):
        raise Rejected("invalid project or task identity")
    if not isinstance(task.route, str) or task.route not in ROUTES:
        raise Rejected("unsupported route")
    if (task.level, task.route) not in (("S", "solo"), ("M", "solo"), ("M", "review"), ("L", "discuss")):
        raise Rejected("invalid risk level or route")
    stages = ROUTES[task.route]
    allowed_statuses = stages + (OPERATOR_GATED if task.route == "discuss" else TERMINAL)
    if task.status not in allowed_statuses:
        raise Rejected("invalid task status")
    if task.manager is not None and not matches(ROLE, task.manager):
        raise Rejected("invalid task manager")
    if task.status in OPERATOR_GATED:
        if task.owner is not None:
            raise Rejected("terminal or paused task cannot have an owner")
    elif not matches(ROLE, task.owner):
        raise Rejected("invalid task owner")
    if not isinstance(task.branch, str) or not task.branch or "\n" in task.branch:
        raise Rejected("invalid branch")
    if not all(matches(GIT_SHA, sha) for sha in (task.base_sha, task.head_sha)):
        raise Rejected("invalid Git SHA")
    if task.route == "discuss":
        if (
            type(task.max_discussion_rounds) is not int
            or not (MIN_DISCUSSION_ROUNDS <= task.max_discussion_rounds <= MAX_DISCUSSION_ROUNDS)
        ):
            raise Rejected("invalid max_discussion_rounds")
        if type(task.discussion_round) is not int or not (1 <= task.discussion_round <= task.max_discussion_rounds):
            raise Rejected("invalid discussion_round")
        plan_locked = task.status in PLAN_LOCKED_STAGES
        if task.plan_agreed_sha != (task.head_sha if plan_locked else None):
            raise Rejected("plan agreement evidence does not match its phase or SHA")
        review_completed = task.status in TERMINAL
    else:
        if any(
            value is not None
            for value in (task.discussion_round, task.max_discussion_rounds, task.plan_agreed_sha)
        ):
            raise Rejected("discussion fields are only valid for the discuss route")
        review_completed = task.route == "review" and task.status in ("FINALIZE", *TERMINAL)
    if task.reviewed_sha != (task.head_sha if review_completed else None):
        raise Rejected("review evidence does not match its phase or SHA")
    if not isinstance(task.receipts, dict):
        raise Rejected("invalid handoff receipts")
    allowed_receipt_statuses = (
        stages + ("AWAITING_DECISION", "AWAITING_APPROVAL", "BLOCKED")
        if task.route == "discuss"
        else stages + ("AWAITING_APPROVAL", "BLOCKED")
    )
    for request_id, receipt in task.receipts.items():
        if not matches(REQUEST_ID, request_id) or not isinstance(receipt, dict):
            raise Rejected("invalid handoff receipt")
        if (
            set(receipt) != {"fingerprint", "role", "status", "head_sha"}
            or not matches(SHA256, receipt["fingerprint"])
            or not matches(ROLE, receipt["role"])
            or receipt["status"] not in allowed_receipt_statuses
            or not matches(GIT_SHA, receipt["head_sha"])
        ):
            raise Rejected("invalid handoff receipt")
    if not isinstance(task.body, str) or not task.body.strip():
        raise Rejected("task body is empty")


def encode(task: Task) -> bytes:
    validate(task)
    meta = asdict(task)
    body = meta.pop("body")
    if meta.get("manager") is None:
        meta.pop("manager", None)
    if task.route != "discuss":
        for key in DISCUSS_META_FIELDS:
            meta.pop(key, None)
    lines = ((f"{key}: {json.dumps(value, ensure_ascii=False, allow_nan=False)}\n")
             for key, value in meta.items())
    encoded = ("---\n" + "".join(lines) + "---\n" + body).encode()
    if len(encoded) > MAX_TASK_BYTES:
        raise Rejected("task document exceeds the size limit")
    return encoded


def decode(data: bytes) -> Task:
    if len(data) > MAX_TASK_BYTES:
        raise Rejected("task document exceeds the size limit")
    try:
        decoded = data.decode("utf-8").replace("\r\n", "\n")
        opening, text = decoded.split("\n", 1)
        metadata, closing, body = text.partition("\n---\n")
        if opening != "---" or not closing:
            raise Rejected("invalid Markdown frontmatter")
        values = {}
        for line in metadata.splitlines():
            key, separator, raw = line.partition(": ")
            if not separator or key in values:
                raise Rejected("invalid or duplicate frontmatter field")
            values[key] = json.loads(raw, object_pairs_hook=unique_object)
        expected = BASE_META_FIELDS | set(DISCUSS_META_FIELDS) if values.get("route") == "discuss" else BASE_META_FIELDS
        required = expected - OPTIONAL_META_FIELDS
        keys = set(values)
        if not required.issubset(keys) or not keys.issubset(expected):
            raise Rejected("unexpected or missing task fields")
        if "manager" in values and not matches(ROLE, values["manager"]):
            raise Rejected("invalid task manager")
        task = Task(**values, body=body)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise Rejected("invalid task document encoding") from exc
    except ValueError as exc:
        if isinstance(exc, Rejected):
            raise
        raise Rejected("invalid Markdown frontmatter") from exc
    validate(task)
    return task


def handoff_outcome(result, outcome):
    if outcome not in ("completed", "blocked"):
        raise Rejected("invalid handoff outcome")
    # Older clients report a standalone BLOCKED label, sometimes with a negative flag.
    for line in result.splitlines():
        key, _, value = line.replace("：", ":").partition(":")
        if key.strip(" \t*-`").upper() != "BLOCKED":
            continue
        if value.strip(" \t*`。.").lower() not in {"false", "no", "0", "否", "无", "未阻塞"}:
            return "blocked"
    return outcome


def handoff_fingerprint(role, head_sha, result, outcome="completed", decision=None):
    # Keep existing success receipts idempotent across upgrades.
    parts = [role, head_sha, result]
    if outcome == "blocked":
        parts.append(outcome)
    if decision is not None:
        parts.append(decision)
    value = json.dumps(parts, ensure_ascii=False)
    return hashlib.sha256(value.encode()).hexdigest()
