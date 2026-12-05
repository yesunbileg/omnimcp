"""Independent JS vectors, bounded work and protection of the setup profile."""

import base64
import json

import pytest

from omnimcp import chatgpt_pow as pow
from omnimcp.core.registry import Fault


@pytest.mark.parametrize(
    "text,expected",
    [
        ("", "ab3e7c0b"),
        ("abc", "1cc93dbc"),
        ("hello", "888d766e"),
        ("Монгол", "18ba81f1"),
        ("😀", "6a85a426"),
    ],
)
def test_hash_matches_observed_javascript_vectors(text, expected):
    assert pow.fingerprint_hash(text) == expected


def test_local_solution_keeps_setup_profile_and_hides_token():
    profile = list(range(25))
    challenge = {"required": True, "seed": "synthetic-seed", "difficulty": "0fffff"}
    result = pow.solve(challenge, profile)
    assert pow.verify(challenge, result.token)
    assert result.token not in repr(result)
    decoded = pow.profile_from_proof(result.token)
    assert all(decoded[i] == profile[i] for i in range(25) if i not in {3, 9})
    assert profile == list(range(25))
    assert result.attempts == decoded[3] + 1


def test_no_work_requested_does_not_need_profile():
    assert pow.solve({"required": False}, []) is None
    assert pow.verify({"required": False}, None)


@pytest.mark.parametrize(
    "challenge",
    [
        {},
        {"required": 1},
        {"required": True, "seed": "", "difficulty": "0f"},
        {"required": True, "seed": "x", "difficulty": "not-hex"},
        {"required": True, "seed": "x", "difficulty": "0" * 9},
    ],
)
def test_invalid_challenge_fails_before_work(challenge):
    with pytest.raises(Fault) as error:
        pow.solve(challenge, list(range(25)))
    assert error.value.code == "invalid_params"


def test_cancellation_is_not_swallowed():
    def check():
        raise Fault("cancelled", "stop")

    with pytest.raises(Fault) as error:
        pow.solve(
            {"required": True, "seed": "x", "difficulty": "ffffffff"}, list(range(25)), check=check
        )
    assert error.value.code == "cancelled"


def test_timeout_is_enforced(monkeypatch):
    ticks = iter([0, 10])
    monkeypatch.setattr(pow.time, "monotonic", lambda: next(ticks))
    with pytest.raises(Fault) as error:
        pow.solve(
            {"required": True, "seed": "x", "difficulty": "ffffffff"}, list(range(25)), timeout_s=1
        )
    assert error.value.code == "proof_timeout"


def test_attempt_budget_is_enforced(monkeypatch):
    monkeypatch.setattr(pow, "fingerprint_hash", lambda text: "ffffffff")
    with pytest.raises(Fault) as error:
        pow.solve(
            {"required": True, "seed": "x", "difficulty": "0"}, list(range(25)), max_attempts=2
        )
    assert error.value.code == "proof_exhausted"


def test_bad_profile_is_not_exposed():
    profile = ["private-profile-data"] * 25
    profile[5] = object()
    with pytest.raises(Fault) as error:
        pow.solve({"required": True, "seed": "x", "difficulty": "ffffffff"}, profile)
    assert error.value.code == "invalid_proof_profile"
    assert "private-profile-data" not in str(error.value)


def test_unknown_profile_version_is_rejected():
    token = "gAAAAAB" + base64.b64encode(json.dumps([1, 2]).encode()).decode() + "~S"
    with pytest.raises(Fault) as error:
        pow.profile_from_proof(token)
    assert error.value.code == "invalid_proof_profile"


def test_mutated_payload_fails_verification():
    challenge = {"required": True, "seed": "x", "difficulty": "0"}
    assert not pow.verify(challenge, "gAAAAABinvalid~S")
