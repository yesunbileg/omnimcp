"""Owner-only atomic session persistence; lock inode is never replaced."""

import fcntl
import json
import os
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager

from omnimcp.core.registry import Fault


@contextmanager
def session_lock(path, check=lambda: None, sleep=None):
    lock = path.with_name(path.name + ".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Fault("authentication_required", "Session lock must be owner-only.")
        while True:
            check()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if sleep else 0))
                break
            except BlockingIOError:
                sleep(0.05)
        yield
    finally:
        os.close(fd)


def atomic_session(path, value):
    fd, name = tempfile.mkstemp(prefix=".session-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(json.dumps(value).encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def durable_turn_jobs(root):
    """Core recovery must not interrupt work owned by the durable turn queue."""
    path = root / "chatgpt.sqlite3"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return set()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Fault("permission_required", "Session database must be owner-only.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return {row[0] for row in db.execute("SELECT job_id FROM turns")}
