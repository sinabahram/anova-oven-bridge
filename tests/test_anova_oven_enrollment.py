"""Offline contract tests for the audited Anova refresh-token enrollment helper."""

from __future__ import annotations

import json
import os
import runpy
import stat
import subprocess
import urllib.request
from base64 import urlsafe_b64encode
from pathlib import Path

import pytest

REPO = Path(__file__).parents[1]
ENROLL = REPO / "bin/anova-oven-auth-enroll"


def test_enrollment_offline_selftest_covers_atomic_rotation_and_redaction(tmp_path: Path) -> None:
    result = subprocess.run(
        [str(ENROLL), "--selftest", str(tmp_path)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report == {
        "atomic_replace": True,
        "directory_mode": "0700",
        "file_mode": "0600",
        "refresh_only": True,
        "symlink_rejected": True,
        "redacted": True,
    }
    assert "synthetic-refresh" not in result.stdout + result.stderr


def test_real_enrollment_refuses_non_tty_before_network_or_prompt() -> None:
    result = subprocess.run([str(ENROLL)], input="", text=True, capture_output=True, check=False)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "enrollment_requires_tty\n"


def test_id_token_accepts_production_anova_app_project() -> None:
    now = 1_787_536_800

    def segment(value: dict[str, object]) -> str:
        encoded = json.dumps(value, separators=(",", ":")).encode()
        return urlsafe_b64encode(encoded).rstrip(b"=").decode()

    token = ".".join(
        (
            segment({"alg": "RS256", "typ": "JWT"}),
            segment(
                {
                    "aud": "anova-app",
                    "iss": "https://securetoken.google.com/anova-app",
                    "iat": now - 5,
                    "exp": now + 3600,
                }
            ),
            "synthetic-signature",
        )
    )
    helper = runpy.run_path(str(ENROLL))

    helper["validate_id_token"](token, now=now)


def test_store_refuses_preexisting_wrong_mode_without_residue_or_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential_directory = tmp_path / "credentials"
    credential_directory.mkdir(mode=0o750)
    os.chmod(credential_directory, 0o750)
    target = credential_directory / "refresh-token.json"
    helper = runpy.run_path(str(ENROLL))
    network_requests: list[object] = []

    def record_network_request(*args: object, **kwargs: object) -> None:
        network_requests.append((args, kwargs))

    monkeypatch.setattr(urllib.request, "urlopen", record_network_request)

    with pytest.raises(helper["EnrollmentError"], match=r"^credential_boundary_invalid$"):
        helper["atomic_store"](target, "synthetic-refresh")

    assert stat.S_IMODE(credential_directory.stat().st_mode) == 0o750
    assert list(credential_directory.iterdir()) == []
    assert network_requests == []


def test_helper_is_stdlib_only_fixed_endpoint_and_never_accepts_secret_inputs() -> None:
    source = ENROLL.read_text(encoding="utf-8")
    assert "identitytoolkit.googleapis.com/v1/accounts:signInWithPassword" in source
    assert "securetoken.googleapis.com/v1/token" not in source
    assert "getpass.getpass" in source
    assert "refreshToken" in source
    assert "idToken" in source
    assert "localId" not in source
    assert "argparse" not in source
    assert "os.environ" not in source
    assert "requests" not in source
    assert "httpx" not in source
    assert "__ANOVA_FIREBASE_API_KEY__" not in source
    tracked = subprocess.run(
        ["git", "ls-files", "--stage", "--", str(ENROLL.relative_to(REPO))],
        cwd=REPO,
        text=True,
        capture_output=True,
        check=False,
    )
    assert tracked.returncode == 0, tracked.stderr
    tracked_mode = int(tracked.stdout.split(maxsplit=1)[0], 8)
    assert tracked_mode & 0o111
