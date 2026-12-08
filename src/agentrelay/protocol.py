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
ROUTES = {
    "solo": ("IMPLEMENT",),
    "review": ("PROPOSE", "REVIEW", "FINALIZE"),
}
STAGE_ROLE = {
    "IMPLEMENT": "implementer",
    "PROPOSE": "implementer",
    "REVIEW": "reviewer",
    "FINALIZE": "implementer",
}
TERMINAL = ("AWAITING_APPROVAL", "CLOSED")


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

    def summary(self):
        return {
            "protocol_version": self.protocol_version,
            "project_id": self.project_id,
            "id": self.id,
            "level": self.level,
            "route": self.route,
            "status": self.status,
            "owner": self.owner,
            "branch": self.branch,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "reviewed_sha": self.reviewed_sha,
            "next_action": (
                "approve_manually" if self.status == "AWAITING_APPROVAL"
                else "none" if self.status == "CLOSED"
                else "start_owner_manually"
            ),
        }


def validate(task: Task):
    if type(task.protocol_version) is not int or task.protocol_version != PROTOCOL_VERSION:
        raise Rejected("unsupported task protocol version")
    if not matches(PROJECT_ID, task.project_id) or not matches(TASK_ID, task.id):
        raise Rejected("invalid project or task identity")
    if not isinstance(task.route, str) or task.route not in ROUTES:
        raise Rejected("unsupported route")
    if task.level not in ("S", "M") or (task.level == "S" and task.route != "solo"):
        raise Rejected("invalid risk level or route")
    stages = ROUTES[task.route]
    if task.status not in stages + TERMINAL:
        raise Rejected("invalid task status")
    if task.status in TERMINAL:
        if task.owner is not None:
            raise Rejected("terminal task cannot have an owner")
    elif not matches(ROLE, task.owner):
        raise Rejected("invalid task owner")
    if not isinstance(task.branch, str) or not task.branch or "\n" in task.branch:
        raise Rejected("invalid branch")
    if not all(matches(GIT_SHA, sha) for sha in (task.base_sha, task.head_sha)):
        raise Rejected("invalid Git SHA")
    review_completed = task.route == "review" and task.status in ("FINALIZE", *TERMINAL)
    if task.reviewed_sha != (task.head_sha if review_completed else None):
        raise Rejected("review evidence does not match its phase or SHA")
    if not isinstance(task.receipts, dict):
        raise Rejected("invalid handoff receipts")
    for request_id, receipt in task.receipts.items():
        if not matches(REQUEST_ID, request_id) or not isinstance(receipt, dict):
            raise Rejected("invalid handoff receipt")
        if (
            set(receipt) != {"fingerprint", "role", "status", "head_sha"}
            or not matches(SHA256, receipt["fingerprint"])
            or not matches(ROLE, receipt["role"])
            or receipt["status"] not in stages + ("AWAITING_APPROVAL",)
            or not matches(GIT_SHA, receipt["head_sha"])
        ):
            raise Rejected("invalid handoff receipt")
    if not isinstance(task.body, str) or not task.body.strip():
        raise Rejected("task body is empty")


def encode(task: Task) -> bytes:
    validate(task)
    meta = asdict(task)
    body = meta.pop("body")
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
        if set(values) != {field.name for field in fields(Task)} - {"body"}:
            raise Rejected("unexpected or missing task fields")
        task = Task(**values, body=body)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise Rejected("invalid task document encoding") from exc
    except ValueError as exc:
        if isinstance(exc, Rejected):
            raise
        raise Rejected("invalid Markdown frontmatter") from exc
    validate(task)
    return task


def handoff_fingerprint(role, head_sha, result):
    value = json.dumps([role, head_sha, result], ensure_ascii=False)
    return hashlib.sha256(value.encode()).hexdigest()
