"""Enable HTTP renewal using real profile/module captured during initial setup.

Never opens a browser and never sends a prompt. Captures are private files from
scripts/chatgpt-profile-setup.js; the supported integrity module is hash pinned.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import tempfile
from pathlib import Path

from omnimcp import chatgpt_auth
from omnimcp.adapters.chatgpt import session_path
from omnimcp.chatgpt_pow import profile_from_proof

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--module", type=Path, required=True)
parser.add_argument("--libraries", type=Path, required=True)
args = parser.parse_args()
session_file = session_path()
directory = session_file.parent
info = directory.lstat()
if directory.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
    raise SystemExit("Setup requires a private directory owned by this user.")
with chatgpt_auth.private_file(directory / "vm-discovery.json") as source:
    discovery = json.load(source)
with chatgpt_auth.private_file(directory / "device-profile.json") as source:
    snapshot = json.load(source)
module = args.module.read_text()
if hashlib.sha256(module.encode()).hexdigest() != chatgpt_auth.MODULE_SHA256:
    raise SystemExit("Unsupported integrity module; review the changed protocol first.")
with chatgpt_auth.private_file(session_file, write=True) as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    session = json.load(stream)
    project = session["project_id"]
    path = snapshot["location"]["href"].split("https://chatgpt.com/g/", 1)
    if len(path) != 2 or not (
        path[1].split("/", 1)[0] == project or path[1].split("/", 1)[0].startswith(project + "-")
    ):
        raise SystemExit("Capture belongs to another Project.")
    config = {
        "version": 1,
        "project_id": project,
        "profile": profile_from_proof(discovery["profile_proof"]),
        "snapshot": snapshot,
        "source": module,
        "libraries": json.loads(args.libraries.read_text()),
    }
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".runtime-", dir=directory)
        with os.fdopen(fd, "w") as dest:
            json.dump(config, dest)
            dest.flush()
            os.fsync(dest.fileno())
        os.replace(temporary, directory / "runtime.json")
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)
    chatgpt_auth.runtime_config(session_file, project)
    # Preserve identity/template; refresh allowed base headers from the same setup.
    captured = discovery.get("headers", {})
    for name in list(session["headers"]):
        if name in captured and not name.startswith("openai-sentinel-"):
            session["headers"][name] = captured[name]
    session["headers"] = {
        k: v for k, v in session["headers"].items() if not k.startswith("openai-sentinel-")
    }
    session["authentication"] = chatgpt_auth.MODE
    session["tickets"] = []
    stream.seek(0)
    stream.write(json.dumps(session).encode())
    stream.truncate()
    stream.flush()
    os.fsync(stream.fileno())
print(
    json.dumps(
        {
            "status": "ready",
            "project_id": project,
            "authentication": chatgpt_auth.MODE,
            "browser_required_at_runtime": False,
            "stored_tickets": 0,
        }
    )
)
