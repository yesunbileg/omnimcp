"""Owner-only local report handoff and Linux inotify notifications."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import re
import select
import stat
import struct
import sys
import threading
import time
import uuid
from pathlib import Path

MAX_BYTES = 1024 * 1024
SUMMARY_BYTES = 2048
SUMMARY_PREFIX = b"<!-- OMNIMCP_SUMMARY "
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
MASK = 0x8 | 0x80 | 0x100 | 0x200 | 0x400 | 0x800
EVENT = struct.Struct("iIII")


def root_path():
    from omnimcp.config import state_dir

    return Path(os.environ.get("OMNIMCP_AGENT_REPORT_ROOT") or state_dir() / "agent_reports")


def private_dir(fd):
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Report directory must be owner-only.")
    return fd


def valid_job(job):
    if not isinstance(job, str) or not re.fullmatch(r"j[0-9a-f]{16}", job):
        raise ValueError("Invalid job ID.")
    return job


def read_file(fd, name, limit):
    with os.fdopen(os.open(name, FILE_FLAGS, dir_fd=fd), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
            or info.st_size > limit
        ):
            raise ValueError("Invalid report file.")
        data = stream.read(limit + 1)
        if len(data) > limit or len(data) != info.st_size:
            raise ValueError("Invalid report size.")
        return data


def atomic_file(fd, name, data):
    temp = "." + name + "." + uuid.uuid4().hex
    try:
        with os.fdopen(
            os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd),
            "wb",
        ) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=fd)


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


def open_root(path, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, DIR_FLAGS)
    try:
        return private_dir(fd)
    except BaseException:
        os.close(fd)
        raise


def open_job(root, job, create=False):
    valid_job(job)
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(job, 0o700, dir_fd=root)
    fd = os.open(job, DIR_FLAGS, dir_fd=root)
    try:
        return private_dir(fd)
    except BaseException:
        os.close(fd)
        raise


def descriptor(fd, job):
    value = json.loads(read_file(fd, "descriptor.json", 4096))
    if (
        not isinstance(value, dict)
        or set(value) != {"job_id", "nonce"}
        or value["job_id"] != job
        or not isinstance(value["nonce"], str)
    ):
        raise ValueError("Invalid descriptor.")
    return value


def validate_summary(value):
    """Validate child claims, not their truth. Reject rather than byte-truncate."""
    if not isinstance(value, dict) or set(value) - {
        "findings",
        "evidence",
        "unresolved",
        "failure_reason",
        "readiness_failure",
    }:
        raise ValueError("Invalid structured report summary.")
    for key, item in value.items():
        if key in {"findings", "evidence", "unresolved"}:
            if (
                not isinstance(item, list)
                or len(item) > 6
                or any(
                    not isinstance(x, str) or not x.strip() or len(x.encode()) > 512 for x in item
                )
            ):
                raise ValueError("Summary lists must contain at most six bounded strings.")
        elif not isinstance(item, str) or not item.strip() or len(item.encode()) > 512:
            raise ValueError("Invalid summary reason.")
    if len(encode(value)) > SUMMARY_BYTES:
        raise ValueError("Summary exceeds 2048 bytes.")
    return value


def report_summary(raw):
    first = raw.split(b"\n", 1)[0]
    if first.startswith(SUMMARY_PREFIX) and first.endswith(b" -->"):
        try:
            return validate_summary(json.loads(first[len(SUMMARY_PREFIX) : -4]))
        except (ValueError, TypeError, UnicodeError):
            return None
    return None


def acknowledge(path, job):
    """Idempotent job-scoped proof that the actual terminal executed the helper."""
    root = open_root(path)
    try:
        fd = open_job(root, job)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            desc = descriptor(fd, job)
            try:
                data = json.loads(read_file(fd, "started.json", 4096))
                if data.get("job_id") != job or data.get("nonce") != desc["nonce"]:
                    raise ValueError("Invalid start acknowledgement.")
            except FileNotFoundError:
                atomic_file(fd, "started.json", encode({**desc, "at": time.time()}))
        finally:
            os.close(fd)
    finally:
        os.close(root)


def publish(path, job, status, raw=None, summary=None):
    root = open_root(path)
    try:
        fd = open_job(root, job)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            desc = descriptor(fd, job)
            if raw is None:
                raw = read_file(fd, "report.md", MAX_BYTES)
            if summary is not None:
                summary = validate_summary(summary)
                # Bind the summary to the sealed report hash; prevent HTML comment escape.
                if raw.startswith(SUMMARY_PREFIX):
                    raise ValueError("Report already has a summary header.")
                header = encode(summary).replace(b"--", b"\\u002d\\u002d")
                raw = SUMMARY_PREFIX + header + b" -->\n" + raw
            if status not in {"ok", "error"} or not 0 < len(raw) <= MAX_BYTES:
                raise ValueError("Report must be nonempty and at most 1 MiB.")
            raw.decode("utf-8")
            # A sealed report must not be overwritten by a second helper invocation.
            try:
                read_file(fd, "done.json", 4096)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("A completion marker already exists.")
            try:
                previous = os.stat("report.md", dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(previous.st_mode) or previous.st_nlink != 1:
                    raise ValueError("Existing report is not a private regular file.")
            except FileNotFoundError:
                pass
            atomic_file(fd, "report.md", raw)
            atomic_file(
                fd,
                "done.json",
                encode(
                    {
                        **desc,
                        "status": status,
                        "bytes": len(raw),
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    }
                ),
            )
        finally:
            os.close(fd)
    finally:
        os.close(root)


def prompt_for(prompt, path, job):
    import shlex

    helper = str(Path(__file__).resolve())
    cmd = " ".join(
        map(
            shlex.quote,
            ["python3", helper, "finish", "--root", str(path), "--job", job, "--status", "ok"],
        )
    )
    return (
        prompt + "\n\n---\nRequired local report delivery for this job. "
        "After doing the task, use the connected terminal and run the following exact "
        "command (replace the example body with your actual Markdown report; use --status error "
        "instead of ok if the task failed). Include work performed, changed files, tests/results "
        "and remaining issues. Do not mark success unless supported. "
        "Do not write done.json yourself.\n"
        + "Before substantive work, execute this job-scoped terminal acknowledgement. "
        "If the connector is unavailable, use its exposed discovery/reconnect API "
        "with at most three retries; report only observed errors. "
        "Do not resend the prompt.\n"
        + " ".join(
            map(shlex.quote, ["python3", helper, "start", "--root", str(path), "--job", job])
        )
        + "\nSupply --summary with a JSON object containing findings, evidence "
        "and unresolved (short string arrays), failure_reason if failed, and "
        "readiness_failure only if actually observed. Max 2048 JSON bytes, "
        "six strings per array, 512 bytes each. Claims require independent "
        "verification. Example:\n"
        + cmd
        + ' --summary \'{"findings":["actual finding"],"evidence":["path or test receipt"],'
        '"unresolved":[]}\''
        + " <<'OMNIMCP_REPORT_EOF'\n# Report\nYour actual report here.\nOMNIMCP_REPORT_EOF\n"
        "For a long report, write report.md in the job directory (mode 0600), then run "
        + cmd
        + " --from-report instead of the heredoc. "
        "Finish the chat turn normally after the helper succeeds. If terminal delivery fails, "
        "state that failure; the caller will not recover your answer from the chat.\n"
    )


class Reports:
    def __init__(self, path, callback):
        self.path = Path(path)
        self.root = open_root(self.path, create=True)
        self.callback = callback
        self.lib = ctypes.CDLL(None, use_errno=True)
        self.lib.inotify_init1.argtypes = [ctypes.c_int]
        self.lib.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self.lib.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        self.fd = self.lib.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            os.close(self.root)
            raise OSError(ctypes.get_errno(), "inotify_init1")
        self.stop_r, self.stop_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        self.lock = threading.RLock()
        self.watches = {}
        self.jobs = {}
        self.thread = threading.Thread(target=self._listen, name="chatgpt-reports", daemon=True)
        self.thread.start()

    def register(self, job, nonce, create=False, watch=True):
        with self.lock:
            if job in self.jobs:
                return
            fd = open_job(self.root, job, create)
            try:
                try:
                    desc = descriptor(fd, job)
                except FileNotFoundError:
                    if not create:
                        raise
                    desc = {"job_id": job, "nonce": nonce}
                    atomic_file(fd, "descriptor.json", encode(desc))
                if desc["nonce"] != nonce:
                    raise ValueError("Wrong report descriptor.")
                wd = None
                if watch:
                    wd = self.lib.inotify_add_watch(
                        self.fd, os.fsencode("/proc/self/fd/" + str(fd)), MASK
                    )
                    if wd < 0:
                        raise OSError(ctypes.get_errno(), "inotify_add_watch")
                    self.watches[wd] = job
                self.jobs[job] = (wd, os.fstat(fd).st_ino)
            finally:
                os.close(fd)

    def settle(self, job):
        with self.lock:
            if job not in self.jobs:
                return
            wd, inode = self.jobs[job]
            if wd is not None:
                self.watches.pop(wd, None)
                self.lib.inotify_rm_watch(self.fd, wd)
                self.jobs[job] = (None, inode)

    def started(self, job, nonce):
        try:
            fd = open_job(self.root, job)
            try:
                with self.lock:
                    if self.jobs.get(job, (None, None))[1] != os.fstat(fd).st_ino:
                        return None
                value = json.loads(read_file(fd, "started.json", 4096))
                if (
                    descriptor(fd, job)["nonce"] == nonce
                    and isinstance(value, dict)
                    and set(value) == {"job_id", "nonce", "at"}
                    and value["job_id"] == job
                    and value["nonce"] == nonce
                    and type(value["at"]) in (int, float)
                    and 0 < value["at"] <= time.time() + 60
                ):
                    return value["at"]
            finally:
                os.close(fd)
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    def read(self, job, nonce):
        try:
            fd = open_job(self.root, job)
            try:
                with self.lock:
                    if self.jobs.get(job, (None, None))[1] != os.fstat(fd).st_ino:
                        return None
                desc = descriptor(fd, job)
                marker = json.loads(read_file(fd, "done.json", 4096))
                if (
                    desc["nonce"] != nonce
                    or not isinstance(marker, dict)
                    or set(marker) != {"job_id", "nonce", "status", "bytes", "sha256"}
                    or marker["job_id"] != job
                    or marker["nonce"] != nonce
                    or marker["status"] not in {"ok", "error"}
                    or type(marker["bytes"]) is not int
                    or not 0 < marker["bytes"] <= MAX_BYTES
                ):
                    return None
                raw = read_file(fd, "report.md", MAX_BYTES)
                if (
                    len(raw) != marker["bytes"]
                    or hashlib.sha256(raw).hexdigest() != marker["sha256"]
                ):
                    return None
                raw.decode("utf-8")
                return marker, raw
            finally:
                os.close(fd)
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _listen(self):
        while True:
            ready, _, _ = select.select([self.fd, self.stop_r], [], [])
            if self.stop_r in ready:
                return
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                continue
            pos, jobs = 0, set()
            with self.lock:
                while pos + EVENT.size <= len(data):
                    wd, mask, cookie, size = EVENT.unpack_from(data, pos)
                    name = data[pos + EVENT.size : pos + EVENT.size + size].rstrip(b"\0")
                    pos += EVENT.size + size
                    if mask & 0x4000:  # IN_Q_OVERFLOW: one reconciliation, not polling.
                        jobs.update(self.jobs)
                    elif wd in self.watches and name in {
                        b"done.json",
                        b"report.md",
                        b"started.json",
                    }:
                        jobs.add(self.watches[wd])
            for job in jobs:
                try:
                    self.callback(job)
                except Exception:
                    # A malformed/stale filesystem event must not kill the watcher.
                    continue

    def close(self):
        os.write(self.stop_w, b"x")
        self.thread.join()
        for fd in (self.fd, self.stop_r, self.stop_w, self.root):
            os.close(fd)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["start", "finish"])
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--job", required=True)
    p.add_argument("--status", choices=["ok", "error"])
    p.add_argument("--from-report", action="store_true")
    p.add_argument("--summary")
    args = p.parse_args()
    if args.action == "start":
        if args.status or args.from_report or args.summary:
            p.error("start does not accept report arguments")
        acknowledge(args.root, args.job)
        print("Terminal acknowledged:", args.job)
        return
    if not args.status:
        p.error("finish requires --status")
    publish(
        args.root,
        args.job,
        args.status,
        None if args.from_report else sys.stdin.buffer.read(MAX_BYTES + 1),
        json.loads(args.summary) if args.summary else None,
    )
    print("Report saved:", args.job)


if __name__ == "__main__":
    main()
