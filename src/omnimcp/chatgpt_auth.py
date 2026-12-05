"""HTTP session renewal and bounded isolated calculation after explicit initial setup.

Only the observed module hash is accepted. The JS process receives the challenge
and captured device profile, never login credentials. Bubblewrap is mandatory.
No browser imports, browser launch, authentication fallback or submission retries.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import http.cookiejar
import json
import math
import os
import stat
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from omnimcp import chatgpt_pow
from omnimcp.chatgpt_private import atomic_session, session_lock
from omnimcp.core.registry import Fault

MODE = "http_vm_v1"
MODULE_SHA256 = "ae22b3bbeba7730a04237257739cf41c1e5eb49efa7186b47bafc818dda2fec5"
MAX_PRIVATE = 1024 * 1024
MAX_RESPONSE = 4 * 1024 * 1024


def private_file(path: Path, *, write: bool = False):
    try:
        fd = os.open(path, (os.O_RDWR if write else os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK)
        stream = os.fdopen(fd, "r+b" if write else "rb")
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > MAX_PRIVATE
        ):
            stream.close()
            raise ValueError
        return stream
    except (OSError, ValueError):
        raise Fault(
            "authentication_required", "HTTP setup requires owner-only regular files."
        ) from None


def runtime_config(session_file: Path, project_id: str) -> dict:
    try:
        with private_file(session_file.with_name("runtime.json")) as stream:
            value = json.loads(stream.read(MAX_PRIVATE + 1))
        if (
            value.get("version") != 1
            or value.get("project_id") != project_id
            or not isinstance(value.get("source"), str)
            or hashlib.sha256(value["source"].encode()).hexdigest() != MODULE_SHA256
            or not isinstance(value.get("profile"), list)
            or len(value["profile"]) != chatgpt_pow.PROFILE_LENGTH
            or not isinstance(value.get("snapshot"), dict)
        ):
            raise ValueError
        snapshot = value["snapshot"]
        if any(
            k not in snapshot
            for k in [
                "navigator",
                "screen",
                "storage",
                "document",
                "location",
                "history",
                "recorded",
            ]
        ):
            raise ValueError
        libraries = value.get("libraries")
        if not isinstance(libraries, list) or not 1 <= len(libraries) <= 128:
            raise ValueError
        for name in libraries:
            path = Path(name)
            if not path.is_absolute() or not path.resolve().is_relative_to("/usr/lib"):
                raise ValueError
        return value
    except Fault:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise Fault(
            "authentication_required", "Captured HTTP runtime is missing or unsupported."
        ) from None


def cookie_jar(header: str) -> http.cookiejar.CookieJar:
    jar = http.cookiejar.CookieJar()
    for item in header.split(";"):
        name, sep, value = item.strip().partition("=")
        if sep and name:
            jar.set_cookie(
                http.cookiejar.Cookie(
                    0,
                    name,
                    value,
                    None,
                    False,
                    ".chatgpt.com",
                    True,
                    True,
                    "/",
                    True,
                    True,
                    None,
                    True,
                    None,
                    None,
                    {},
                    False,
                )
            )
    return jar


def cookie_header(jar) -> str:
    # Never forward cookies scoped to any other origin.
    return "; ".join(
        c.name + "=" + c.value
        for c in jar
        if c.domain.lstrip(".") == "chatgpt.com" and not c.is_expired()
    )


def compute_vm(config: dict, key: str, challenge: dict, check) -> str | None:
    if not isinstance(challenge, dict) or type(challenge.get("required")) is not bool:
        raise Fault("unsupported_vm_challenge", "Unsupported verification response.")
    if not challenge["required"]:
        return None
    if not isinstance(challenge.get("dx"), str) or len(challenge["dx"]) > 512 * 1024:
        raise Fault("unsupported_vm_challenge", "Unsupported verification payload.")
    args = [
        "/usr/bin/prlimit",
        "--cpu=3",
        "--fsize=1048576",
        "--core=0",
        "--",
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr/bin/node",
        "/node",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    for name in config["libraries"]:
        args += ["--ro-bind", name, name]
    runner = str(Path(__file__).with_name("chatgpt_vm.cjs"))
    args += ["--ro-bind", runner, "/runner.cjs", "/node", "--max-old-space-size=64", "/runner.cjs"]
    payload = json.dumps(
        {
            "source": config["source"],
            "key": key,
            "challenge": challenge,
            "profile": config["profile"],
            "snapshot": config["snapshot"],
        }
    )
    check()
    try:
        # No host environment variables or private paths reach the JS process.
        with subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={},
        ) as child:
            try:
                output, _ = child.communicate(payload, timeout=0.1)
            except subprocess.TimeoutExpired:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        check()
                        if time.monotonic() >= deadline:
                            raise Fault("verification_timeout", "Verification runtime timed out.")
                        output, _ = child.communicate(timeout=0.1)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                    except BaseException:
                        child.kill()
                        child.communicate()
                        raise
            if child.returncode or len(output) > MAX_PRIVATE:
                raise ValueError
        value = json.loads(output)
        token = value["token"]
        if not isinstance(token, str) or not 1 <= len(token) <= 512 * 1024:
            raise ValueError
        decoded = base64.b64decode(token, validate=True).decode("latin1")
        if decoded.isdigit() or any(
            x in decoded for x in ("TypeError", "ReferenceError", "Error:", "Unsupported")
        ):
            raise ValueError
        check()
        return token
    except Fault:
        raise
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        raise Fault(
            "unsupported_vm_challenge", "Verification runtime could not satisfy this challenge."
        ) from None


def renew(ctx, session_file: Path, deadline: float, *, integrity: bool = True) -> dict:
    from omnimcp.adapters.chatgpt import NoRedirect, _validate_session

    def check():
        ctx.check()
        if time.monotonic() >= deadline:
            raise Fault("timeout", "HTTP authentication deadline expired.")

    try:
        with session_lock(session_file, check, ctx.sleep):
            with private_file(session_file) as stream:
                saved = json.loads(stream.read(MAX_PRIVATE + 1))
            value = copy.deepcopy(saved)
            value["headers"] = {
                k: v
                for k, v in value["headers"].items()
                if not k.lower().startswith("openai-sentinel-")
            }
            _validate_session(value, require_ticket=False)
            if value.get("authentication") != MODE:
                raise Fault("authentication_required", "HTTP authentication is not enabled.")
            config = runtime_config(session_file, value["project_id"]) if integrity else None
            headers = dict(value["headers"])
            jar = cookie_jar(headers.pop("cookie", ""))
            opener = urllib.request.build_opener(
                NoRedirect(), urllib.request.HTTPCookieProcessor(jar)
            )

            def request(path, body=None, *, login=False):
                check()
                selected = {
                    **headers,
                    "content-type": "application/json",
                    "accept": "application/json",
                }
                if login:
                    selected.pop("authorization", None)
                req = urllib.request.Request(
                    "https://chatgpt.com" + path,
                    headers=selected,
                    data=None if body is None else json.dumps(body).encode(),
                )
                try:
                    with opener.open(
                        req, timeout=max(0.01, min(20, deadline - time.monotonic()))
                    ) as response:
                        data = response.read(MAX_RESPONSE + 1)
                    check()
                    if len(data) > MAX_RESPONSE:
                        raise ValueError
                    result = json.loads(data)
                    if not isinstance(result, dict):
                        raise ValueError
                    return result
                except urllib.error.HTTPError as exc:
                    code = exc.code
                    exc.close()
                    status = (
                        "authentication_required"
                        if code in {401, 403}
                        else "rate_limited"
                        if code == 429
                        else "remote_error"
                    )
                    raise Fault(
                        status, "HTTP authentication request was rejected.", http_status=code
                    ) from None
                except (TimeoutError, urllib.error.URLError, OSError):
                    raise Fault("network_error", "HTTP authentication request failed.") from None

            if saved.get("access_valid_until", 0) <= time.time():
                login = request("/api/auth/session", login=True)
                access = login.get("accessToken")
                if not isinstance(access, str) or not access or "\r" in access or "\n" in access:
                    raise Fault("authentication_required", "Initial sign-in must be renewed.")
                headers["authorization"] = "Bearer " + access
                saved["headers"] = {**headers, "cookie": cookie_header(jar)}
                saved["last_http_refresh_at"] = time.time()
                saved["access_valid_until"] = access_deadline(access)
                atomic_session(session_file, saved)
            value["headers"] = headers
        if integrity:
            profile = copy.deepcopy(config["profile"])
            profile[3], profile[9] = 1, 0
            key = (
                "gAAAAAC"
                + base64.b64encode(
                    json.dumps(
                        profile, separators=(",", ":"), ensure_ascii=False, allow_nan=False
                    ).encode()
                ).decode()
            )
            requirements = request("/backend-api/sentinel/chat-requirements/prepare", {"p": key})
            if requirements.get("force_login"):
                raise Fault("authentication_required", "Initial sign-in must be renewed.")
            proof = chatgpt_pow.solve(
                requirements.get("proofofwork"),
                config["profile"],
                timeout_s=min(10, max(0.01, deadline - time.monotonic())),
                check=check,
            )
            vm_token = compute_vm(config, key, requirements.get("turnstile"), check)
            final = request(
                "/backend-api/sentinel/chat-requirements/finalize",
                {
                    "prepare_token": requirements["prepare_token"],
                    **({"proofofwork": proof.token} if proof else {}),
                    **({"turnstile": vm_token} if vm_token else {}),
                },
            )
            token, expires = final.get("token"), final.get("expire_at")
            if (
                not isinstance(token, str)
                or not token
                or "\r" in token
                or "\n" in token
                or not isinstance(expires, (float, int))
                or not math.isfinite(expires)
                or expires <= time.time() + 5
            ):
                raise Fault("authentication_required", "Fresh verification was not issued.")
            value["expires_at"] = expires - 5
            value["headers"] = {
                **headers,
                "openai-sentinel-chat-requirements-token": token,
                **({"openai-sentinel-proof-token": proof.token} if proof else {}),
                **({"openai-sentinel-turnstile-token": vm_token} if vm_token else {}),
            }
        value["_cookie_jar"] = jar
        return value
    except Fault as exc:
        if integrity and exc.code == "authentication_required" and "value" in locals():
            invalidate(ctx, session_file, value, deadline)
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError):
        raise Fault(
            "authentication_required", "HTTP authentication setup or response is invalid."
        ) from None


def access_deadline(access):
    """JWT exp is only an upper bound, never used as authentication evidence."""
    now = time.time()
    try:
        payload = access.split(".")[1]
        value = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        expiry = float(value["exp"])
        if math.isfinite(expiry):
            return min(now + 300, expiry - 30)
    except (IndexError, ValueError, TypeError, KeyError):
        pass
    return now + 60


def invalidate(ctx, path, rejected, deadline):
    """A stale response cannot invalidate a different refreshed credential."""

    def check():
        ctx.check()
        if time.monotonic() >= deadline:
            raise Fault("timeout", "HTTP authentication deadline expired.")

    try:
        with session_lock(path, check, ctx.sleep):
            with private_file(path) as stream:
                saved = json.loads(stream.read(MAX_PRIVATE + 1))
            if saved["headers"].get("authorization") == rejected["headers"].get("authorization"):
                saved["access_valid_until"] = 0
                atomic_session(path, saved)
    except (Fault, OSError, ValueError, KeyError, TypeError):
        pass
