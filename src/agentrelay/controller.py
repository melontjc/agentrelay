"""Project-bound handoff, review and manual approval."""
from dataclasses import replace

from .projects import revision
from .protocol import (
    GIT_SHA, MAX_RESULT_BYTES, PROTOCOL_VERSION, REQUEST_ID, ROUTES, TERMINAL,
    Rejected, Task, handoff_fingerprint, matches,
)
from .store import TaskStore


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
        if task.status not in TERMINAL and self.profile.stage_owner(task.status) != task.owner:
            raise Rejected("task role does not match the project profile")
        return task

    def _verify_head(self, task):
        if revision(self.profile) != (task.branch, task.head_sha):
            raise Rejected("project branch or HEAD changed; rebind and repeat the handoff")

    def initialize(self, task_id, level, route, brief):
        self._operator()
        if route not in ROUTES or level not in ("S", "M") or (level == "S" and route != "solo"):
            raise Rejected("supported pilot routes are S/solo, M/solo and M/review")
        if not isinstance(brief, str) or not brief.strip():
            raise Rejected("task brief is empty")
        with self.store.directory(task_id, create=True) as (directory, filename):
            with self.store.exclusive(directory, filename):
                branch, head = revision(self.profile)
                status = ROUTES[route][0]
                task = Task(
                    PROTOCOL_VERSION, self.profile.project_id, task_id, level, route, status,
                    self.profile.stage_owner(status), branch, head, head, None, {}, brief.strip() + "\n",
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

    def submit_handoff(self, task_id, head_sha, request_id, result):
        if self.role is None or not matches(GIT_SHA, head_sha) or not matches(REQUEST_ID, request_id):
            raise Rejected("invalid role, HEAD SHA or request ID")
        try:
            valid_result = isinstance(result, str) and result.strip() and len(result.encode()) <= MAX_RESULT_BYTES
        except UnicodeEncodeError:
            valid_result = False
        if not valid_result:
            raise Rejected("invalid or oversized handoff result")
        fingerprint = handoff_fingerprint(self.role, head_sha, result)

        with self.store.directory(task_id) as (directory, filename):
            with self.store.exclusive(directory, filename):
                task = self._load(directory, filename)
                self._verify_head(task)
                if head_sha != task.head_sha:
                    raise Rejected("handoff HEAD SHA does not match the task")
                if request_id in task.receipts:
                    if task.receipts[request_id]["fingerprint"] != fingerprint:
                        raise Rejected("request ID conflict")
                    return dict(task.summary(), duplicate=True)
                if self.role != task.owner:
                    raise Rejected("task is not assigned to this role")
                steps = ROUTES[task.route] + ("AWAITING_APPROVAL",)
                following = steps[steps.index(task.status) + 1]
                receipt = {"fingerprint": fingerprint, "role": self.role,
                           "status": following, "head_sha": head_sha}
                updated = replace(
                    task,
                    status=following,
                    owner=None if following in TERMINAL else self.profile.stage_owner(following),
                    reviewed_sha=head_sha if task.status == "REVIEW" else task.reviewed_sha,
                    receipts=dict(task.receipts, **{request_id: receipt}),
                    body=(f"{task.body.rstrip()}\n\n"
                          f"## {task.status} · {self.role} · {request_id}\n\n"
                          f"Commit: `{head_sha}`\n\n{result}\n"),
                )
                self.store.save(directory, filename, updated)
                return dict(updated.summary(), duplicate=False)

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
                    owner=self.profile.stage_owner(status),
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
                updated = replace(
                    task, status="CLOSED",
                    body=f"{task.body.rstrip()}\n\n## Manual approval\n\nApproved `{task.head_sha}`.\n",
                )
                self.store.save(directory, filename, updated)
                return updated.summary()

    def _operator(self):
        if self.role is not None:
            raise Rejected("this action requires the local operator")
