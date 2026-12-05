"""Offline security and lifecycle tests for durable Anova Firebase app auth."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from base64 import urlsafe_b64encode
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
AUTH = REPO / "lib/auth.js"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")


def node_call(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
    script = r"""
const fs = require('node:fs');
const auth = require(process.argv[1]);
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => { input += chunk; });
process.stdin.on('end', async () => {
  const spec = JSON.parse(input || '{}');
  try {
    let result;
    if (spec.operation === 'load') result = auth.loadCredential(spec.path, spec.uid);
    else if (spec.operation === 'save') {
      result = auth.saveCredential(spec.path, spec.token, spec.generation, spec.now);
    } else if (spec.operation === 'jwt') {
      result = auth.validateIdToken(spec.token, spec.expected, spec.now);
    }
    else if (spec.operation === 'refresh') {
      result = await auth.acceptRefreshResponse(spec.current, spec.response, {
        path: spec.path,
        uid: spec.uid,
        now: spec.now,
        persist: spec.persist === false
          ? () => { throw new Error('injected persistence failure'); }
          : undefined,
      });
    } else if (spec.operation === 'exchange') {
      const calls = [];
      const fetchImpl = async (url, options) => {
        calls.push({url, options});
        return {
          ok: spec.httpStatus === undefined || spec.httpStatus === 200,
          status: spec.httpStatus || 200,
          json: async () => spec.response,
          arrayBuffer: async () => new ArrayBuffer(0),
        };
      };
      const value = await auth.refreshCredential(spec.path, {
        uid: spec.uid,
        now: spec.now,
        apiKey: 'public-test-key',
        fetchImpl,
      });
      result = {value, calls};
    } else throw new Error('unknown operation');
    process.stdout.write(JSON.stringify({ok: true, result}));
  } catch (error) {
    process.stdout.write(JSON.stringify({ok: false, code: error.code || 'internal_error'}));
  }
});
"""
    result = subprocess.run(
        [NODE, "-e", script, str(AUTH)],
        input=json.dumps({"operation": operation, **payload}),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def jwt(claims: dict[str, Any]) -> str:
    def segment(value: dict[str, Any]) -> str:
        return (
            urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode())
            .rstrip(b"=")
            .decode()
        )

    return f"{segment({'alg': 'RS256', 'typ': 'JWT'})}.{segment(claims)}.synthetic-signature"


def secure_credential(tmp_path: Path, *, generation: int = 2) -> Path:
    os.chmod(tmp_path, 0o700)
    target = tmp_path / "refresh-token.json"
    target.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "refresh_token": "synthetic-refresh-token",
                "generation": generation,
                "rotated_at": "2026-08-24T00:00:00.000Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    target.chmod(0o600)
    return target


def test_load_accepts_only_owned_mode_0700_parent_and_mode_0600_regular_file(
    tmp_path: Path,
) -> None:
    target = secure_credential(tmp_path)
    loaded = node_call("load", {"path": str(target), "uid": os.getuid()})
    assert loaded == {
        "ok": True,
        "result": {"refreshToken": "synthetic-refresh-token", "generation": 2},
    }

    target.chmod(0o640)
    assert node_call("load", {"path": str(target), "uid": os.getuid()}) == {
        "ok": False,
        "code": "credential_mode_invalid",
    }
    target.chmod(0o600)
    tmp_path.chmod(0o750)
    assert node_call("load", {"path": str(target), "uid": os.getuid()}) == {
        "ok": False,
        "code": "credential_directory_mode_invalid",
    }


def test_load_rejects_symlink_nonregular_and_wrong_owner(tmp_path: Path) -> None:
    target = secure_credential(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(target)
    assert node_call("load", {"path": str(link), "uid": os.getuid()}) == {
        "ok": False,
        "code": "credential_symlink_rejected",
    }
    assert node_call("load", {"path": str(target), "uid": os.getuid() + 1}) == {
        "ok": False,
        "code": "credential_owner_invalid",
    }


def test_atomic_save_uses_schema_generation_and_exact_permissions(tmp_path: Path) -> None:
    target = secure_credential(tmp_path, generation=3)
    saved = node_call(
        "save",
        {
            "path": str(target),
            "token": "rotated-synthetic-token",
            "generation": 4,
            "now": "2026-08-24T01:00:00.000Z",
        },
    )
    assert saved == {"ok": True, "result": {"generation": 4}}
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".*.tmp"))
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload == {
        "schema_version": 1,
        "refresh_token": "rotated-synthetic-token",
        "generation": 4,
        "rotated_at": "2026-08-24T01:00:00.000Z",
    }


def test_id_token_claims_require_project_audience_and_safe_lifetime() -> None:
    now = 1_787_536_800
    expected = {"projectId": "anova-app", "audience": "anova-app"}
    token = jwt(
        {
            "aud": "anova-app",
            "iss": "https://securetoken.google.com/anova-app",
            "iat": now - 5,
            "exp": now + 3600,
        }
    )
    accepted = node_call("jwt", {"token": token, "expected": expected, "now": now})
    assert accepted == {"ok": True, "result": {"expiresAt": now + 3600, "lifetimeSeconds": 3600}}

    for changed, code in (
        ({"aud": "wrong"}, "id_token_audience_invalid"),
        ({"iss": "https://securetoken.google.com/wrong"}, "id_token_issuer_invalid"),
        ({"iat": now + 601}, "clock_invalid"),
        ({"exp": now + 119}, "id_token_lifetime_insufficient"),
    ):
        claims = {
            "aud": "anova-app",
            "iss": "https://securetoken.google.com/anova-app",
            "iat": now - 5,
            "exp": now + 3600,
        }
        claims.update(changed)
        rejected = node_call("jwt", {"token": jwt(claims), "expected": expected, "now": now})
        assert rejected == {"ok": False, "code": code}


def test_rotated_refresh_token_is_durable_before_id_token_is_returned(tmp_path: Path) -> None:
    target = secure_credential(tmp_path, generation=7)
    now = 1_787_536_800
    id_token = jwt(
        {
            "aud": "anova-app",
            "iss": "https://securetoken.google.com/anova-app",
            "iat": now - 5,
            "exp": now + 3600,
        }
    )
    response = {"id_token": id_token, "refresh_token": "rotated-token", "expires_in": "3600"}
    accepted = node_call(
        "refresh",
        {
            "path": str(target),
            "uid": os.getuid(),
            "now": now,
            "current": {"refreshToken": "old-token", "generation": 7},
            "response": response,
        },
    )
    assert accepted["ok"] is True
    assert accepted["result"]["generation"] == 8
    assert accepted["result"]["idToken"] == id_token
    assert json.loads(target.read_text(encoding="utf-8"))["refresh_token"] == "rotated-token"

    failed = node_call(
        "refresh",
        {
            "path": str(target),
            "uid": os.getuid(),
            "now": now,
            "current": {"refreshToken": "rotated-token", "generation": 8},
            "response": {**response, "refresh_token": "newer-token"},
            "persist": False,
        },
    )
    assert failed == {"ok": False, "code": "refresh_rotation_persistence_failed"}


def test_refresh_exchange_uses_fixed_endpoint_form_body_and_rotates_before_return(
    tmp_path: Path,
) -> None:
    target = secure_credential(tmp_path, generation=4)
    now = 1_787_536_800
    id_token = jwt(
        {
            "aud": "anova-app",
            "iss": "https://securetoken.google.com/anova-app",
            "iat": now - 5,
            "exp": now + 3600,
        }
    )
    result = node_call(
        "exchange",
        {
            "path": str(target),
            "uid": os.getuid(),
            "now": now,
            "response": {
                "id_token": id_token,
                "refresh_token": "next-refresh-token",
                "expires_in": "3600",
            },
        },
    )
    assert result["ok"] is True
    exchange = result["result"]
    assert exchange["value"]["generation"] == 5
    assert exchange["calls"][0]["url"] == (
        "https://securetoken.googleapis.com/v1/token?key=public-test-key"
    )
    assert exchange["calls"][0]["options"]["method"] == "POST"
    assert exchange["calls"][0]["options"]["headers"] == {
        "Content-Type": "application/x-www-form-urlencoded"
    }
    assert exchange["calls"][0]["options"]["body"].startswith(
        "grant_type=refresh_token&refresh_token="
    )
    assert json.loads(target.read_text(encoding="utf-8"))["generation"] == 5


def test_refresh_exchange_redacts_provider_failure_and_preserves_credential(tmp_path: Path) -> None:
    target = secure_credential(tmp_path, generation=4)
    before = target.read_bytes()
    failed = node_call(
        "exchange",
        {
            "path": str(target),
            "uid": os.getuid(),
            "now": 1_787_536_800,
            "response": {"error": {"message": "synthetic-secret-provider-body"}},
            "httpStatus": 400,
        },
    )
    assert failed == {"ok": False, "code": "refresh_invalid_grant"}
    assert target.read_bytes() == before
