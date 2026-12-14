"""Project-bound handoff, review and manual approval."""
from dataclasses import replace

from .projects import revision
from .protocol import (
    DISCUSS_DECISIONS,
    GIT_SHA,
    MAX_DISCUSSION_ROUNDS,
    MAX_RESULT_BYTES,
    MIN_DISCUSSION_ROUNDS,
    OPERATOR_GATED,
    PROTOCOL_VERSION,
    REQUEST_ID,
    ROUTES,
    TERMINAL,
    Rejected,
    Task,
    handoff_fingerprint,
    handoff_outcome,
    matches,
)
from .store import TaskStore


def _validate_text_payload(value, message):
    try:
        valid = isinstance(value, str) and value.strip() and len(value.encode()) <= MAX_RESULT_BYTES
    except UnicodeEncodeError:
        valid = False
    if not valid:
        raise Rejected(message)


class Controller:
    def __init__(self, profile, role=None):
        if role is not None and not profile.accepts_role(role):
            raise Rejected("role is not configured for this project")
        self.profile = profile
        self.role = role
        self.store = TaskStore(profile)
        revision(profile)

    def _load(self, directory, filename):
        task = self.store.load(directory, filename)
        if task.manager is not None and not self.profile.is_primary_role(task.manager):
            raise Rejected("task manager is not configured for this project")
        if task.status not in OPERATOR_GATED and self.profile.stage_owner(task.status, manager=task.manager) != task.owner:
            raise Rejected("task role does not match the project profile")
        return task

    def _verify_head(self, task):
        if revision(self.profile) != (task.branch, task.head_sha):
            raise Rejected("project branch or HEAD changed; rebind and repeat the handoff")

    def initialize(self, task_id, level, route, brief, *, initiator=None, manager=None, max_discussion_rounds=None):
        self._operator()
        if (level, route) not in (("S", "solo"), ("M", "solo"), ("M", "review"), ("L", "discuss")):
            raise Rejected("supported routes are S/solo, M/solo, M/review and L/discuss")
        if not isinstance(brief, str) or not brief.strip():
            raise Rejected("task brief is empty")
        if initiator is not None and manager is not None:
            raise Rejected("specify either initiator or manager, not both")
        if initiator is not None:
            resolved_manager = self.profile.role_for_client(initiator)
        elif manager is not None:
            if not self.profile.is_primary_role(manager):
                raise Rejected("task manager is not configured for this project")
            resolved_manager = manager
        else:
            resolved_manager = self.profile.reviewer
        if route == "discuss":
            if self.profile.co_lead is None:
                raise Rejected("L/discuss requires roles.co_lead to be configured in the project profile")
            rounds = self.profile.max_discussion_rounds if max_discussion_rounds is None else max_discussion_rounds
            if (
                isinstance(rounds, bool)
                or not isinstance(rounds, int)
                or not (MIN_DISCUSSION_ROUNDS <= rounds <= MAX_DISCUSSION_ROUNDS)
            ):
                raise Rejected(
                    f"max_discussion_rounds must be between {MIN_DISCUSSION_ROUNDS} and {MAX_DISCUSSION_ROUNDS}"
                )
            discussion_round, max_rounds = 1, rounds
        else:
            if max_discussion_rounds is not None:
                raise Rejected("max_discussion_rounds is only supported for the discuss route")
            discussion_round, max_rounds = None, None
        with self.store.directory(task_id, create=True) as (directory, filename):
            with self.store.exclusive(directory, filename):
                branch, head = revision(self.profile)
                status = ROUTES[route][0]
                task = Task(
                    PROTOCOL_VERSION,
                    self.profile.project_id,
                    task_id,
                    level,
                    route,
                    status,
                    self.profile.stage_owner(status, manager=resolved_manager),
                    branch,
                    head,
                    head,
                    None,
                    {},
                    brief.strip() + "\n",
                    manager=resolved_manager,
                    discussion_round=discussion_round,
                    max_discussion_rounds=max_rounds,
                    plan_agreed_sha=None,
                )
                self.store.save(directory, filename, task, create=True)
                return task.summary()

    def status(self, task_id):
        self._operator()
        with self.store.directory(task_id) as (directory, filename):
            task = self._load(directory, filename)
            current = revision(self.profile) == (task.branch, task.head_sha)
            result = dict(task.summary(), current_revision=current)
            if not current and task.status != "CLOSED":
                result["next_action"] = "rebind_head_manually"
            return result

    def fetch_task(self, task_id):
        with self.store.directory(task_id) as (directory, filename):
            task = self._load(directory, filename)
            self._verify_head(task)
            if self.role is None or self.role != task.owner:
                raise Rejected("task is not assigned to this role")
            return dict(task.summary(), context=task.body)

    def submit_handoff(self, task_id, head_sha, request_id, result, decision=None, *, outcome="completed"):
        if self.role is None or not matches(GIT_SHA, head_sha) or not matches(REQUEST_ID, request_id):
            raise Rejected("invalid role, HEAD SHA or request ID")
        if decision is not None and (not isinstance(decision, str) or decision not in DISCUSS_DECISIONS):
            raise Rejected("invalid handoff decision; expected 'agree' or 'revise'")
        _validate_text_payload(result, "invalid or oversized handoff result")
        outcome = handoff_outcome(result, outcome)
        fingerprint = handoff_fingerprint(self.role, head_sha, result, outcome=outcome, decision=decision)

        with self.store.directory(task_id) as (directory, filename):
            with self.store.exclusive(directory, filename):
                task = self._load(directory, filename)
                self._verify_head(task)
                if head_sha != task.head_sha:
                    raise Rejected("handoff HEAD SHA does not match the task")
                if request_id in task.receipts:
                    if task.receipts[request_id]["fingerprint"] != fingerprint:
                        raise Rejected("request ID conflict")
                    return dict(task.summary(), outcome=outcome, duplicate=True)
                if self.role != task.owner:
                    raise Rejected("task is not assigned to this role")
                if task.status != "DISCUSS_CO_LEAD" and decision is not None:
                    raise Rejected("handoff decision is only allowed during DISCUSS_CO_LEAD")
                blocked = outcome == "blocked"
                if blocked:
                    following = task.status
                    next_round = task.discussion_round
                    next_plan_agreed_sha = task.plan_agreed_sha
                elif task.status == "DISCUSS_CO_LEAD":
                    if decision not in DISCUSS_DECISIONS:
                        raise Rejected("DISCUSS_CO_LEAD requires decision='agree' or 'revise'")
                    if decision == "agree":
                        following = "PLAN_HANDOFF"
                        next_round = task.discussion_round
                        next_plan_agreed_sha = head_sha
                    elif task.discussion_round < task.max_discussion_rounds:
                        following = "DISCUSS_LEAD"
                        next_round = task.discussion_round + 1
                        next_plan_agreed_sha = None
                    else:
                        following = "AWAITING_DECISION"
                        next_round = task.discussion_round
                        next_plan_agreed_sha = None
                else:
                    steps = ROUTES[task.route] + ("AWAITING_APPROVAL",)
                    following = steps[steps.index(task.status) + 1]
                    next_round = task.discussion_round
                    next_plan_agreed_sha = task.plan_agreed_sha

                if task.status == "DISCUSS_LEAD":
                    heading = (
                        f"## DISCUSS_LEAD (round {task.discussion_round}/{task.max_discussion_rounds}) "
                        f"· {self.role} · {request_id}"
                    )
                elif task.status == "DISCUSS_CO_LEAD":
                    detail = f", decision={decision}" if decision is not None else ""
                    heading = (
                        f"## DISCUSS_CO_LEAD (round {task.discussion_round}/{task.max_discussion_rounds}"
                        f"{detail}) · {self.role} · {request_id}"
                    )
                else:
                    heading = f"## {task.status} · {self.role} · {request_id}"

                receipt = {"fingerprint": fingerprint, "role": self.role,
                           "status": "BLOCKED" if blocked else following, "head_sha": head_sha}
                note = "Blocked\n\n" if blocked else ""
                updated = replace(
                    task,
                    status=following,
                    owner=None if following in OPERATOR_GATED else self.profile.stage_owner(following, manager=task.manager),
                    reviewed_sha=head_sha if task.status == "REVIEW" and not blocked else task.reviewed_sha,
                    discussion_round=next_round,
                    plan_agreed_sha=next_plan_agreed_sha,
                    receipts=dict(task.receipts, **{request_id: receipt}),
                    body=f"{task.body.rstrip()}\n\n{heading}\n\nCommit: `{head_sha}`\n\n{note}{result}\n",
                )
                self.store.save(directory, filename, updated)
                return dict(updated.summary(), outcome=outcome, duplicate=False)

    def resolve_discussion(self, task_id, note):
        self._operator()
        _validate_text_payload(note, "invalid or oversized resolution note")
        with self.store.directory(task_id) as (directory, filename):
            with self.store.exclusive(directory, filename):
                task = self._load(directory, filename)
                self._verify_head(task)
                if task.route != "discuss" or task.status != "AWAITING_DECISION":
                    raise Rejected("task is not awaiting a discussion decision")
                updated = replace(
                    task,
                    status="PLAN_HANDOFF",
                    owner=self.profile.stage_owner("PLAN_HANDOFF", manager=task.manager),
                    plan_agreed_sha=task.head_sha,
                    body=(
                        f"{task.body.rstrip()}\n\n## Discussion resolved by operator\n\n"
                        f"Commit: `{task.head_sha}`\n\n{note.strip()}\n"
                    ),
                )
                self.store.save(directory, filename, updated)
                return updated.summary()

    def rebind_head(self, task_id):
        self._operator()
        with self.store.directory(task_id) as (directory, filename):
            with self.store.exclusive(directory, filename):
                task = self._load(directory, filename)
                branch, head = revision(self.profile)
                if (branch, head) == (task.branch, task.head_sha):
                    return task.summary()
                if task.status == "CLOSED":
                    raise Rejected("closed tasks cannot be rebound")
                status = ROUTES[task.route][0]
                updated = replace(
                    task, branch=branch, head_sha=head, reviewed_sha=None, status=status,
                    owner=self.profile.stage_owner(status, manager=task.manager),
                    discussion_round=1 if task.route == "discuss" else None,
                    plan_agreed_sha=None,
                    body=(f"{task.body.rstrip()}\n\n## Revision changed\n\n"
                          f"Prior handoffs are historical. Repeat the route for `{head}`.\n"),
                )
                self.store.save(directory, filename, updated)
                return updated.summary()

    def approve(self, task_id):
        self._operator()
        with self.store.directory(task_id) as (directory, filename):
            with self.store.exclusive(directory, filename):
                task = self._load(directory, filename)
                self._verify_head(task)
                if task.status == "CLOSED":
                    return task.summary()
                if task.status != "AWAITING_APPROVAL":
                    raise Rejected("task is not awaiting approval")
                if task.has_legacy_blocker():
                    raise Rejected("a legacy handoff reported BLOCKED; resolve the issue and repeat the task")
                updated = replace(
                    task, status="CLOSED",
                    body=f"{task.body.rstrip()}\n\n## Manual approval\n\nApproved `{task.head_sha}`.\n",
                )
                self.store.save(directory, filename, updated)
                return updated.summary()

    def _operator(self):
        if self.role is not None:
            raise Rejected("this action requires the local operator")
