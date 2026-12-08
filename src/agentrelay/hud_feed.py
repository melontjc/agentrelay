"""Publish the minimum task status a local HUD can display."""
import json
import os
from pathlib import Path
import stat
import tempfile
import time

from ._fs import is_reparse_or_symlink, replace_file
from .protocol import Rejected

FEED_VERSION = 1


def public_status(task, *, now=None):
    # Extract display fields explicitly. Do not serialize a task, checkout, or profile.
    stale = task["next_action"] == "rebind_head_manually"
    return {
        "version": FEED_VERSION,
        "project_id": task["project_id"],
        "task_id": task["id"],
        "status": "STALE" if stale else task["status"],
        "owner": None if stale else task["owner"],
        "observed_at": int(time.time() if now is None else now),
    }


def write_status(path: Path, task):
    if not path.is_absolute():
        raise Rejected("HUD output must be an absolute path")
    if is_reparse_or_symlink(path):
        raise Rejected("HUD output must be a regular file")
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise Rejected("HUD output must be a regular file")
    except FileNotFoundError:
        pass

    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as stream:
            temp = Path(stream.name)
            json.dump(public_status(task), stream, separators=(",", ":"))
            stream.write("\n")
        replace_file(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def publish(controller, task_id, output, watch):
    write_status(output, controller.status(task_id))
    if watch:
        try:
            while True:
                time.sleep(1)
                write_status(output, controller.status(task_id))
        except KeyboardInterrupt:
            return
