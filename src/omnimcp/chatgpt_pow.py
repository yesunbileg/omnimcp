"""Compute the observed ChatGPT calculation challenge locally, without a browser.

Protocol observed in 646436.68ab2e901b.js on 2026-11-30. This implements only
the calculation challenge. It neither generates Turnstile tokens nor emulates
browser/device properties: profile values must come from explicit initial setup.
Do not expose profiles or proof tokens in logs, tool results or exception text.
"""

from __future__ import annotations

import base64
import binascii
import copy
import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from omnimcp.core.registry import Fault

PREFIX = "gAAAAAB"
SUFFIX = "~S"
PROFILE_LENGTH = 25
MAX_ATTEMPTS = 500_000
MAX_PAYLOAD = 16_384


@dataclass(frozen=True, slots=True)
class Proof:
    token: str = field(repr=False)
    attempts: int
    elapsed_ms: int


def fingerprint_hash(text: str) -> str:
    """Observed 32-bit FNV-1a with avalanche; JavaScript UTF-16 code-unit semantics."""
    raw = text.encode("utf-16-le", errors="surrogatepass")
    value = 0x811C9DC5
    for index in range(0, len(raw), 2):
        unit = raw[index] | (raw[index + 1] << 8)
        value = ((value ^ unit) * 0x1000193) & 0xFFFFFFFF
    value ^= value >> 16
    value = (value * 0x85EBCA6B) & 0xFFFFFFFF
    value ^= value >> 13
    value = (value * 0xC2B2AE35) & 0xFFFFFFFF
    return f"{(value ^ (value >> 16)) & 0xFFFFFFFF:08x}"


def profile_from_proof(token: str) -> list:
    """Import the real setup profile, not fabricated browser environment data."""
    try:
        if (
            not isinstance(token, str)
            or len(token) > MAX_PAYLOAD * 2
            or not token.startswith(PREFIX)
            or not token.endswith(SUFFIX)
        ):
            raise ValueError
        raw = base64.b64decode(token[len(PREFIX) : -len(SUFFIX)], validate=True)
        profile = json.loads(raw)
        if (
            len(raw) > MAX_PAYLOAD
            or not isinstance(profile, list)
            or len(profile) != PROFILE_LENGTH
        ):
            raise ValueError
        return profile
    except (ValueError, TypeError, UnicodeError, binascii.Error):
        raise Fault("invalid_proof_profile", "Unsupported calculation profile format.") from None


def _challenge(challenge: dict) -> tuple[str, str] | None:
    if not isinstance(challenge, dict) or type(challenge.get("required")) is not bool:
        raise Fault("invalid_params", "Invalid calculation challenge.")
    if not challenge["required"]:
        return None
    seed, difficulty = challenge.get("seed"), challenge.get("difficulty")
    if (
        not isinstance(seed, str)
        or not 1 <= len(seed) <= 1024
        or not isinstance(difficulty, str)
        or not re.fullmatch("[0-9a-f]{1,8}", difficulty)
    ):
        raise Fault("invalid_params", "Unsupported calculation challenge parameters.")
    return seed, difficulty


def verify(challenge: dict, token: str | None) -> bool:
    """Check the calculation only; this is not server-side authorization."""
    values = _challenge(challenge)
    if values is None:
        return token is None
    try:
        profile_from_proof(token)
    except Fault:
        return False
    seed, difficulty = values
    payload = token[len(PREFIX) : -len(SUFFIX)]
    return fingerprint_hash(seed + payload)[: len(difficulty)] <= difficulty


def solve(
    challenge: dict,
    profile: list,
    *,
    timeout_s: float = 5,
    max_attempts: int = MAX_ATTEMPTS,
    check: Callable[[], None] | None = None,
) -> Proof | None:
    """Bounded, cancellable local calculation using the real setup profile.
    The caller must separately satisfy any other requirements the server returns.
    """
    values = _challenge(challenge)
    if values is None:
        return None
    if (
        not isinstance(profile, list)
        or len(profile) != PROFILE_LENGTH
        or not isinstance(timeout_s, (float, int))
        or not math.isfinite(timeout_s)
        or not 0 < timeout_s <= 60
        or type(max_attempts) is not int
        or not 1 <= max_attempts <= MAX_ATTEMPTS
    ):
        raise Fault("invalid_params", "Invalid calculation profile or work budget.")
    working = copy.deepcopy(profile)
    seed, difficulty = values
    started = time.monotonic()
    for nonce in range(max_attempts):
        if check is not None:
            check()
        elapsed = time.monotonic() - started
        if elapsed >= timeout_s:
            raise Fault("proof_timeout", "Calculation work budget expired.")
        working[3], working[9] = nonce, int(elapsed * 1000 + 0.5)
        try:
            raw = json.dumps(
                working, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
            if len(raw) > MAX_PAYLOAD:
                raise ValueError
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise Fault("invalid_proof_profile", "Unsupported calculation profile.") from None
        payload = base64.b64encode(raw).decode("ascii")
        if fingerprint_hash(seed + payload)[: len(difficulty)] <= difficulty:
            return Proof(PREFIX + payload + SUFFIX, nonce + 1, working[9])
    raise Fault("proof_exhausted", "Calculation attempt limit reached.")
