"""Descriptor-relative task files and atomic, serialized updates."""
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import stat
from uuid import uuid4

from ._fs import (
    IS_WINDOWS,
    is_reparse_or_symlink,
    lock_file,
    replace_file,
    unlock_file,
    verify_regular_stat,
    verify_root_identity,
)
from .protocol import MAX_TASK_BYTES, TASK_ID, Rejected, decode, encode, matches


def verify_regular(fd):
    verify_regular_stat(os.fstat(fd))


class TaskStore:
    def __init__(self, profile):
        self.profile = profile

    @contextmanager
    def directory(self, task_id, *, create=False):
        if not matches(TASK_ID, task_id) or not task_id.startswith(f"{self.profile.task_id_prefix}-"):
            raise Rejected("task ID does not match this project's prefix")

        if IS_WINDOWS:
            root = self.profile.repository_root
            if is_reparse_or_symlink(root):
                raise Rejected("could not open the configured project root")
            try:
                info = os.lstat(root)
            except OSError as exc:
                raise Rejected("could not open the configured project root") from exc
            if not stat.S_ISDIR(info.st_mode):
                raise Rejected("could not open the configured project root")
            verify_root_identity(info, self.profile.root_identity)

            current = root
            for part in self.profile.task_dir:
                next_dir = current / part
                if is_reparse_or_symlink(next_dir):
                    raise Rejected("task directory is missing or unsafe")
                try:
                    if create:
                        try:
                            os.mkdir(next_dir)
                        except FileExistsError:
                            pass
                    if is_reparse_or_symlink(next_dir) or not next_dir.is_dir():
                        raise Rejected("task directory is missing or unsafe")
                    resolved = next_dir.resolve(strict=True)
                    resolved.relative_to(root)
                except (OSError, RuntimeError, ValueError) as exc:
                    raise Rejected("task directory is missing or unsafe") from exc
                current = next_dir
            yield current, f"{task_id}.md"
            return

        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            fd = os.open(self.profile.repository_root, flags)
        except OSError as exc:
            raise Rejected("could not open the configured project root") from exc

        try:
            info = os.fstat(fd)
            verify_root_identity(info, self.profile.root_identity)
            for part in self.profile.task_dir:
                try:
                    if create:
                        try:
                            os.mkdir(part, mode=0o700, dir_fd=fd)
                        except FileExistsError:
                            pass
                    child = os.open(part, flags, dir_fd=fd)
                except OSError as exc:
                    raise Rejected("task directory is missing or unsafe") from exc
                os.close(fd)
                fd = child
            yield fd, f"{task_id}.md"
        finally:
            os.close(fd)

    @contextmanager
    def exclusive(self, fd, filename):
        if IS_WINDOWS:
            lock_path = Path(fd) / f".{filename}.lock"
            if is_reparse_or_symlink(lock_path):
                raise Rejected("task lock is unavailable or unsafe")
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0)
            try:
                lock = os.open(lock_path, flags, 0o600)
            except OSError as exc:
                raise Rejected("task lock is unavailable or unsafe") from exc
            try:
                if is_reparse_or_symlink(lock_path):
                    raise Rejected("task lock is unavailable or unsafe")
                verify_regular(lock)
                lock_file(lock, nonblocking=False)
                yield
            finally:
                with suppress(OSError):
                    unlock_file(lock)
                os.close(lock)
            return

        flags = os.O_CREAT | os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW
        try:
            lock = os.open(f".{filename}.lock", flags, 0o600, dir_fd=fd)
        except OSError as exc:
            raise Rejected("task lock is unavailable or unsafe") from exc
        try:
            verify_regular(lock)
            lock_file(lock, nonblocking=False)
            yield
        finally:
            with suppress(OSError):
                unlock_file(lock)
            os.close(lock)

    def load(self, fd, filename):
        if IS_WINDOWS:
            member_path = Path(fd) / filename
            if is_reparse_or_symlink(member_path):
                raise Rejected("task file is missing or unsafe")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            try:
                member = os.open(member_path, flags)
            except OSError as exc:
                raise Rejected("task file is missing or unsafe") from exc
            try:
                verify_regular(member)
                with os.fdopen(member, "rb", closefd=False) as reader:
                    task = decode(reader.read(MAX_TASK_BYTES + 1))
            finally:
                os.close(member)
            if task.project_id != self.profile.project_id or filename != f"{task.id}.md":
                raise Rejected("task does not belong to this project")
            return task

        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        try:
            member = os.open(filename, flags, dir_fd=fd)
        except OSError as exc:
            raise Rejected("task file is missing or unsafe") from exc
        try:
            verify_regular(member)
            with os.fdopen(member, "rb", closefd=False) as reader:
                task = decode(reader.read(MAX_TASK_BYTES + 1))
        finally:
            os.close(member)
        if task.project_id != self.profile.project_id or filename != f"{task.id}.md":
            raise Rejected("task does not belong to this project")
        return task

    def save(self, fd, filename, task, *, create=False):
        data = encode(task)
        name = f".{filename}.{uuid4().hex}.tmp"
        if IS_WINDOWS:
            target = Path(fd) / filename
            temp_path = Path(fd) / name
            if not create:
                if is_reparse_or_symlink(target):
                    raise Rejected("task changed to an unsafe file")
                verify_regular_stat(os.lstat(target))
            temp = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            try:
                with os.fdopen(temp, "wb") as writer:
                    writer.write(data)
                    writer.flush()
                    os.fsync(writer.fileno())
                if create:
                    if is_reparse_or_symlink(target):
                        raise Rejected("task changed to an unsafe file")
                    try:
                        os.link(temp_path, target)
                    except FileExistsError as exc:
                        raise Rejected("task already exists") from exc
                else:
                    replace_file(temp_path, target)
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(temp_path)
            return

        mode = 0o600
        if not create:
            original = os.stat(filename, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(original.st_mode) or original.st_nlink != 1:
                raise Rejected("task changed to an unsafe file")
            mode = stat.S_IMODE(original.st_mode) & 0o777
        temp = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=fd)
        try:
            with os.fdopen(temp, "wb") as writer:
                os.fchmod(writer.fileno(), mode)
                writer.write(data)
                writer.flush()
                os.fsync(writer.fileno())
            if create:
                try:
                    os.link(name, filename, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                except FileExistsError as exc:
                    raise Rejected("task already exists") from exc
            else:
                replace_file(name, filename, src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=fd)
