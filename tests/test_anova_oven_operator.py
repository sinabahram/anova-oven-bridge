"""Offline contract for the tracked operator CLI `anova-oven-control`.

`compile` is pure: it parses flags, runs the shared normalizer, and prints the selected settings
without reading credentials or touching the network. `start` is only exercised against an empty
environment file so it fails closed before any socket is opened.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
CLI = REPO / "bin/anova-oven-control"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")

REAR_ONLY = {"top": False, "bottom": False, "rear": True}
BASE = ["--mode", "dry", "--temperature", "180", "--unit", "C"]


def run(args: list[str], tmp_path: Path) -> tuple[int, dict[str, Any] | str]:
    env = {
        **os.environ,
        "ANOVA_OVEN_ENV_FILE": str(tmp_path / "missing.env"),
        "ANOVA_BRIDGE_STATUS_FILE": str(tmp_path / "missing-status.json"),
    }
    completed = subprocess.run(
        [NODE, str(CLI), *args],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )
    assert completed.stderr == ""
    text = completed.stdout.strip()
    try:
        return completed.returncode, json.loads(text)
    except json.JSONDecodeError:
        return completed.returncode, text


def test_tracked_cli_is_executable_and_help_documents_fan_and_element_flags(
    tmp_path: Path,
) -> None:
    assert CLI.stat().st_mode & 0o111
    code, text = run(["help"], tmp_path)
    assert code == 0
    assert isinstance(text, str)
    for flag in (
        "--style <name>",
        "--fan <0..100|off|low|medium|high>",
        "--top/--bottom/--rear <true|false>",
        "--elements <top+bottom|rear|top|bottom|top+rear|bottom+rear>",
        "--steam <0..100>",
        "--when-done <off|hold>",
        "--then",
    ):
        assert flag in text
    assert "rear element, fan 100" in text
    assert "resolved instead of refused" in text
    assert "Steam at 0 percent never needs water" in text
    assert "offline" in text


def test_compile_defaults_to_rear_only_full_fan_and_prints_selected_settings(
    tmp_path: Path,
) -> None:
    code, result = run(["compile", *BASE], tmp_path)
    assert code == 0
    assert result == {
        "operation": "compile",
        "state": "validated",
        "stages": [
            {
                "mode": "dry",
                "temperature": {"unit": "C", "value": 180},
                "fan": 100,
                "elements": REAR_ONLY,
            }
        ],
    }


def test_compile_steam_with_the_fan_off_gets_the_full_fan_the_oven_requires(
    tmp_path: Path,
) -> None:
    code, result = run(
        [
            "compile",
            "--mode",
            "dry",
            "--temperature",
            "330",
            "--unit",
            "F",
            "--humidity-mode",
            "steam-percentage",
            "--humidity-percent",
            "10",
            "--fan",
            "0",
            "--top",
            "true",
            "--bottom",
            "true",
            "--rear",
            "false",
        ],
        tmp_path,
    )
    assert code == 0
    assert isinstance(result, dict)
    stage = result["stages"][0]
    assert stage["temperature"]["unit"] == "C"
    assert stage["temperature"]["value"] == pytest.approx((330 - 32) * 5 / 9)
    assert stage["fan"] == 100
    assert stage["adjusted"] == ["fan_set_to_100_for_steam"]
    assert stage["elements"] == {"top": True, "bottom": True, "rear": False}
    assert stage["humidity"] == {"mode": "steam-percentage", "percent": 10}


@pytest.mark.parametrize("fan", ["0", "1", "75", "99", "100"])
def test_compile_accepts_integer_fan_boundaries_with_non_rear_elements(
    fan: str, tmp_path: Path
) -> None:
    code, result = run(
        ["compile", *BASE, "--fan", fan, "--top", "true", "--bottom", "false", "--rear", "false"],
        tmp_path,
    )
    assert code == 0
    assert isinstance(result, dict)
    assert result["stages"][0]["fan"] == int(fan)


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (["--fan", "101"], "fan_invalid"),
        (["--fan", "-1"], "fan_invalid"),
        (["--fan", "50.5"], "fan_invalid"),
        (["--fan", "warp"], "fan_invalid"),
        (["--fan", ""], "fan_invalid"),
        (["--fan", "   "], "fan_invalid"),
        (["--fan", "75", "--fan", "100"], "duplicate_flag"),
        (["--top", "yes", "--bottom", "false", "--rear", "false"], "element_flag_invalid"),
        (["--top", "1", "--bottom", "0", "--rear", "0"], "element_flag_invalid"),
        (["--top", "True", "--bottom", "false", "--rear", "false"], "element_flag_invalid"),
        (["--top", "true", "--bottom", "true", "--rear", "true"], "elements_invalid"),
        (["--top", "false", "--bottom", "false", "--rear", "false"], "elements_invalid"),
        (["--elements", "sideways"], "elements_invalid"),
        (["--elements", "top", "--top", "true"], "element_flag_invalid"),
        (["--fan-speed", "75"], "unsupported_flag"),
    ],
)
def test_compile_rejects_invalid_fan_and_element_flags(
    extra: list[str], reason: str, tmp_path: Path
) -> None:
    code, result = run(["compile", *BASE, *extra], tmp_path)
    assert code == 2
    assert result == {"operation": "local", "state": "rejected", "reason": reason}


def test_start_fails_closed_without_bridge_environment(tmp_path: Path) -> None:
    code, result = run(["start", *BASE, "--fan", "75"], tmp_path)
    assert code == 2
    assert result == {"operation": "local", "state": "rejected", "reason": "bridge_unavailable"}


@pytest.mark.parametrize(
    "kind", ["own", "confirmed", "missing", "duplicate", "bad_id", "bad_reason"]
)
def test_keyed_result_reads_only_one_valid_receipt(tmp_path: Path, kind: str) -> None:
    key = "00000000-0000-4000-8000-00000000000a"
    own = {
        "client_operation_id": key,
        "operation_id": "op-a",
        "operation": "stop",
        "state": "confirmed" if kind == "confirmed" else "outcome_unknown",
        "reason": "observed" if kind == "confirmed" else "confirmation_timeout",
    }
    other = {**own, "client_operation_id": key[:-1] + "b", "operation_id": "op-b"}
    other.update(state="confirmed", reason="observed")
    records = [other] if kind == "missing" else [other, own]
    if kind == "duplicate":
        records.append({**own, "state": "confirmed", "operation_id": "op-c"})
    if kind == "bad_id":
        own.update(state="confirmed", operation_id=" ")
    if kind == "bad_reason":
        own.update(state="confirmed", reason="")
    (tmp_path / "missing-status.json").write_text(
        json.dumps({"latest_command": other, "operations": records}), encoding="utf-8"
    )
    code, receipt = run(["result", "--client-operation-id", key], tmp_path)
    assert isinstance(receipt, dict)
    assert receipt["client_operation_id"] == key
    assert code == (0 if kind == "confirmed" else 2)
    if kind in {"own", "confirmed"}:
        assert receipt == own
    else:
        assert receipt["state"] == "outcome_unknown"
        assert receipt["operation_id"] is None
    assert run(["result"], tmp_path) == (0, {**other, "historical": True})


def test_start_validates_before_touching_environment(tmp_path: Path) -> None:
    code, result = run(["start", *BASE, "--fan", "101"], tmp_path)
    assert code == 2
    assert result == {"operation": "local", "state": "rejected", "reason": "fan_invalid"}


DEADLINES = json.loads(
    subprocess.run(
        [
            NODE,
            "-e",
            "process.stdout.write(JSON.stringify(require(process.argv[1]).OPERATION_DEADLINES))",
            str(
                REPO
                / "lib"
                / "protocol.js"
            ),
        ],
        text=True,
        capture_output=True,
        check=False,
    ).stdout
    or "{}"
)


class MockBridge:
    """A local mock of the private command route. Never the real bridge."""

    def __init__(self, behaviour: str, tmp_path: Path) -> None:
        self.requests: list[dict[str, Any]] = []
        self.behaviour = behaviour
        self.status_file = tmp_path / "status.json"
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length)
                outer.requests.append(
                    {
                        "path": self.path,
                        "client_id": self.headers.get("x-anova-operation-id"),
                        "body": json.loads(body),
                    }
                )
                if outer.behaviour.startswith("hang"):
                    # Possible dispatch, response genuinely dropped.
                    outer.write_status(outer.requests[-1]["client_id"], "sent", "frame_sent")
                    self.close_connection = True
                    self.connection.close()
                    return
                if outer.behaviour == "delayed":
                    # Longer than the old 900 ms client timeout, shorter than the
                    # bridge's own 10 s auth-gap wait: a legitimate slow dispatch.
                    time.sleep(1.2)
                if outer.behaviour == "rejected":
                    payload = {"operation": "start", "state": "rejected", "reason": "door_open"}
                    status = 409
                else:
                    payload = {
                        "operation": "start",
                        "operation_id": "op-1",
                        "client_operation_id": outer.requests[-1]["client_id"],
                        "state": "sent",
                        "reason": "frame_sent",
                    }
                    status = 202
                    # Publish before replying so readback does not race a timer
                    # thread against the CLI deadline on a busy CI worker. The
                    # HTTP reply stays "sent": success still requires readback.
                    outer.write_status(
                        outer.requests[-1]["client_id"],
                        "confirmed",
                        "fresh_exact_cook_graph",
                    )
                encoded = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def write_status(self, client_id: str | None, state: str, reason: str) -> None:
        if self.behaviour == "hang-lost":
            return
        record: dict[str, Any] = {
            "operation": "start",
            "operation_id": "op-1",
            "client_operation_id": client_id,
            "state": state,
            "reason": reason,
            "diagnostics": {"mismatch_paths": [], "timeout_reason": None},
        }
        other = {
            **record,
            "operation_id": "op-other",
            "client_operation_id": None,
            "state": "rejected",
        }
        self.status_file.write_text(
            json.dumps({"latest_command": other, "operations": [record, other]}), encoding="utf-8"
        )

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def run_start(tmp_path: Path, mock: MockBridge) -> tuple[int, dict[str, Any]]:
    env_file = tmp_path / "anova.env"
    env_file.write_text(
        "ANOVA_BRIDGE_HTTP_BIND=127.0.0.1\n"
        f"ANOVA_BRIDGE_HTTP_PORT={mock.server.server_address[1]}\n"
        "ANOVA_BRIDGE_COMMAND_TOKEN=synthetic-test-token\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "ANOVA_OVEN_ENV_FILE": str(env_file),
        "ANOVA_BRIDGE_STATUS_FILE": str(mock.status_file),
        # Use the CLI default: 300 ms can expire before fetch dispatches on busy CI.
        # Clear inherited overrides; lost-response mocks close the socket themselves.
        "ANOVA_OVEN_SUBMIT_TIMEOUT_MS": "",
        "ANOVA_OVEN_READBACK_TIMEOUT_MS": "1500",
    }
    completed = subprocess.run(
        [NODE, str(CLI), "start", *BASE],
        text=True,
        capture_output=True,
        check=False,
        env=env,
        timeout=20,
    )
    assert completed.stderr == ""
    return completed.returncode, json.loads(completed.stdout.strip())


def test_cli_deadlines_cover_bridge_auth_wait_and_confirmation_windows(tmp_path: Path) -> None:
    assert DEADLINES["app_auth_wait_ms"] == 10000
    assert DEADLINES["command_confirm_ms"] == 20000
    assert DEADLINES["cli_submit_timeout_ms"] > DEADLINES["app_auth_wait_ms"]
    assert DEADLINES["cli_readback_timeout_ms"] > DEADLINES["command_confirm_ms"]
    code, text = run(["help"], tmp_path)
    assert code == 0
    assert "never resubmits" in text


def test_cli_start_reads_back_own_operation_and_sends_once(tmp_path: Path) -> None:
    mock = MockBridge("ok", tmp_path)
    try:
        code, result = run_start(tmp_path, mock)
    finally:
        mock.close()
    assert code == 0, {
        "result": result,
        "requests": mock.requests,
        "status": mock.status_file.read_text(encoding="utf-8")
        if mock.status_file.exists()
        else None,
    }
    assert len(mock.requests) == 1
    client_id = mock.requests[0]["client_id"]
    assert isinstance(client_id, str) and len(client_id) == 36
    assert mock.requests[0]["body"] == {
        "stages": [{"mode": "dry", "temperature": {"value": 180, "unit": "C"}}]
    }
    assert result["operation"] == "start"
    assert result["operation_id"] == "op-1"
    assert result["client_operation_id"] == client_id
    assert result["state"] == "confirmed"
    assert result["reason"] == "fresh_exact_cook_graph"
    assert result["submitted"] is True
    assert result["effect"]["diagnostics"]["mismatch_paths"] == []


def test_cli_lost_response_after_possible_dispatch_never_resubmits(tmp_path: Path) -> None:
    mock = MockBridge("hang", tmp_path)
    try:
        code, result = run_start(tmp_path, mock)
    finally:
        mock.close()
    assert len(mock.requests) == 1, "a lost response must never cause a second submission"
    assert code == 2, "an unproven effect is never presented as success"
    assert result["submitted"] is True
    assert result["response_lost"] is True
    assert result["state"] == "outcome_unknown"
    assert result["reason"] == "confirmation_unverified"
    assert result["effect"]["last_observed_state"] == "sent"
    assert result["effect"]["last_observed_reason"] == "frame_sent"
    assert result["operation_id"] == "op-1"
    assert result["client_operation_id"] == mock.requests[0]["client_id"]


def test_cli_lost_response_without_readback_is_outcome_unknown(tmp_path: Path) -> None:
    mock = MockBridge("hang-lost", tmp_path)
    try:
        code, result = run_start(tmp_path, mock)
    finally:
        mock.close()
    assert len(mock.requests) == 1
    assert code == 2
    assert result["state"] == "outcome_unknown"
    assert result["reason"] == "response_lost"
    assert result["response_lost"] is True


def test_cli_waits_through_a_dispatch_slower_than_the_old_900ms_timeout(tmp_path: Path) -> None:
    mock = MockBridge("delayed", tmp_path)
    try:
        started = time.monotonic()
        code, result = run_start(tmp_path, mock)
        elapsed = time.monotonic() - started
    finally:
        mock.close()
    assert elapsed > 1.2
    assert len(mock.requests) == 1
    assert code == 0
    assert result["state"] == "confirmed"
    assert result["response_lost"] is False


def test_cli_local_rejection_by_bridge_is_reported_without_readback(tmp_path: Path) -> None:
    mock = MockBridge("rejected", tmp_path)
    try:
        code, result = run_start(tmp_path, mock)
    finally:
        mock.close()
    assert code == 2
    assert result["state"] == "rejected"
    assert result["reason"] == "door_open"
    assert len(mock.requests) == 1


def test_cli_connection_refused_is_still_bridge_unavailable(tmp_path: Path) -> None:
    mock = MockBridge("ok", tmp_path)
    mock.close()
    code, result = run_start(tmp_path, mock)
    assert code == 2
    assert result == {"operation": "local", "state": "rejected", "reason": "bridge_unavailable"}


@pytest.mark.parametrize(
    "body_loss",
    ["truncated_json", "decode_error", "null", "array", "missing_id", "invalid_state", "other_id"],
)
@pytest.mark.parametrize("readback_state", [None, "sent", "confirmed"])
def test_cli_response_body_loss_reads_only_own_operation_and_posts_once(
    tmp_path: Path, body_loss: str, readback_state: str | None
) -> None:
    """Inject fetch before loading the tracked CLI; no listening socket or network."""
    preload = tmp_path / "fetch-preload.cjs"
    requests_file = tmp_path / "requests.json"
    status_file = tmp_path / "status.json"
    env_file = tmp_path / "synthetic.env"
    env_file.write_text("", encoding="utf-8")
    preload.write_text(
        r"""
const fs = require('node:fs');
const requests = [];
globalThis.fetch = async (url, options) => {
  requests.push({url, method: options.method, client_id: options.headers['X-Anova-Operation-Id']});
  fs.writeFileSync(process.env.TEST_REQUESTS_FILE, JSON.stringify(requests));
  const own = {
    operation: 'start', operation_id: 'own-operation',
    client_operation_id: requests[0].client_id,
    state: process.env.TEST_READBACK_STATE,
    reason: process.env.TEST_READBACK_STATE === 'confirmed'
      ? 'fresh_exact_cook_graph' : 'frame_sent',
  };
  const other = {
    ...own, operation_id: 'other-operation', client_operation_id: 'other-client',
    state: 'rejected', reason: 'door_open',
  };
  fs.writeFileSync(process.env.ANOVA_BRIDGE_STATUS_FILE, JSON.stringify({
    latest_command: other,
    operations: process.env.TEST_READBACK_STATE ? [other, own] : [other],
  }));
  if (process.env.TEST_BODY_LOSS === 'truncated_json') {
    return new Response('{"operation_id":', {status: 202});
  }
  return {status: 202, json: async () => {
    switch (process.env.TEST_BODY_LOSS) {
      case 'decode_error':
        // Refusal-like errors AFTER headers are still ambiguous, not pre-dispatch refusal.
        throw new TypeError('synthetic body decode failure', {cause: {code: 'ECONNREFUSED'}});
      case 'null': return null;
      case 'array': return [];
      case 'missing_id': return {state: 'rejected', reason: 'malformed_success'};
      case 'invalid_state': return {...own, state: 'not_a_state'};
      case 'other_id': return other;
    }
  }};
};
""",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [NODE, "--require", str(preload), str(CLI), "start", *BASE],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
        env={
            **os.environ,
            "ANOVA_OVEN_ENV_FILE": str(env_file),
            "ANOVA_BRIDGE_STATUS_FILE": str(status_file),
            "ANOVA_BRIDGE_HTTP_BIND": "127.0.0.1",
            "ANOVA_BRIDGE_COMMAND_TOKEN": "synthetic-test-token",
            "ANOVA_OVEN_SUBMIT_TIMEOUT_MS": "100",
            "ANOVA_OVEN_READBACK_TIMEOUT_MS": "10",
            "TEST_REQUESTS_FILE": str(requests_file),
            "TEST_READBACK_STATE": readback_state or "",
            "TEST_BODY_LOSS": body_loss,
        },
    )
    assert completed.stderr == ""
    requests = json.loads(requests_file.read_text(encoding="utf-8"))
    assert len(requests) == 1
    assert requests[0]["method"] == "POST"
    result = json.loads(completed.stdout)
    assert result["state"] == ("confirmed" if readback_state == "confirmed" else "outcome_unknown")
    assert completed.returncode == (0 if readback_state == "confirmed" else 2)
    assert result["client_operation_id"] == requests[0]["client_id"]
    assert result["response_lost"] is True
    assert result["submitted"] is True
    assert result["operation_id"] == ("own-operation" if readback_state else None)
    if readback_state == "sent":
        assert result["reason"] == "confirmation_unverified"
        assert result["effect"]["last_observed_state"] == "sent"
    elif readback_state == "confirmed":
        assert result["reason"] == "fresh_exact_cook_graph"
    else:
        assert result["reason"] == "response_lost"


@pytest.mark.parametrize("response_kind", ["refused", "rejected"])
def test_cli_mock_transport_preserves_proven_rejection_compatibility(
    tmp_path: Path, response_kind: str
) -> None:
    preload = tmp_path / "fetch-preload.cjs"
    env_file = tmp_path / "synthetic.env"
    env_file.write_text("", encoding="utf-8")
    preload.write_text(
        r"""
globalThis.fetch = async () => {
  if (process.env.TEST_RESPONSE_KIND === 'refused') {
    throw new TypeError('synthetic refusal', {cause: {code: 'ECONNREFUSED'}});
  }
  return new Response(JSON.stringify({operation: 'start', state: 'rejected', reason: 'door_open'}),
    {status: 409});
};
""",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [NODE, "--require", str(preload), str(CLI), "start", *BASE],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
        env={
            **os.environ,
            "ANOVA_OVEN_ENV_FILE": str(env_file),
            "ANOVA_BRIDGE_STATUS_FILE": str(tmp_path / "missing-status.json"),
            "ANOVA_BRIDGE_HTTP_BIND": "127.0.0.1",
            "ANOVA_BRIDGE_COMMAND_TOKEN": "synthetic-test-token",
            "ANOVA_OVEN_READBACK_TIMEOUT_MS": "10",
            "TEST_RESPONSE_KIND": response_kind,
        },
    )
    assert completed.returncode == 2
    assert completed.stderr == ""
    result = json.loads(completed.stdout)
    assert result["state"] == "rejected"
    if response_kind == "refused":
        assert result == {"operation": "local", "state": "rejected", "reason": "bridge_unavailable"}
    else:
        assert result["reason"] == "door_open"
        assert result["response_lost"] is False


@pytest.mark.parametrize("reply", ["missing_key", "wrong_operation_id", "no_record"])
def test_start_cannot_confirm_from_uncorrelated_success(tmp_path: Path, reply: str) -> None:
    preload = tmp_path / "fetch.cjs"
    preload.write_text(
        r"""
const fs = require('node:fs');
let calls = 0;
globalThis.fetch = async (_, options) => {
  if (++calls !== 1) process.exit(99);
  const body = {client_operation_id: options.headers['X-Anova-Operation-Id'], operation: 'start',
    operation_id: 'http-id', state: 'confirmed', reason: 'observed'};
  if (process.env.REPLY === 'wrong_operation_id') {
    fs.writeFileSync(process.env.ANOVA_BRIDGE_STATUS_FILE, JSON.stringify({
      operations: [{...body, operation_id: 'different-id'}], latest_command: body}));
  }
  if (process.env.REPLY === 'missing_key') delete body.client_operation_id;
  return new Response(JSON.stringify(body), {status: 200});
};
""",
        encoding="utf-8",
    )
    env_file = tmp_path / "synthetic.env"
    env_file.write_text("", encoding="utf-8")
    completed = subprocess.run(
        [NODE, "--require", str(preload), str(CLI), "start", *BASE],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
        env={
            **os.environ,
            "ANOVA_OVEN_ENV_FILE": str(env_file),
            "ANOVA_BRIDGE_STATUS_FILE": str(tmp_path / "status.json"),
            "ANOVA_BRIDGE_HTTP_BIND": "127.0.0.1",
            "ANOVA_BRIDGE_COMMAND_TOKEN": "fixture",
            "ANOVA_OVEN_READBACK_TIMEOUT_MS": "10",
            "REPLY": reply,
        },
    )
    assert completed.returncode == 2, completed.stderr
    receipt = json.loads(completed.stdout)
    assert receipt["state"] == "outcome_unknown"
    assert receipt["response_lost"] is (reply == "missing_key")
    if reply == "wrong_operation_id":
        assert receipt["operation_id"] is None


@pytest.mark.parametrize("body_lost", [True, False])
@pytest.mark.parametrize(
    "status_json",
    [
        "null",
        "false",
        "42",
        '"other-operation"',
        '[{"operation_id":"other-operation","state":"confirmed"}]',
    ],
)
def test_cli_non_object_readback_is_unknown_after_one_post(
    tmp_path: Path, body_lost: bool, status_json: str
) -> None:
    preload = tmp_path / "fetch-preload.cjs"
    requests_file = tmp_path / "requests.json"
    status_file = tmp_path / "status.json"
    status_file.write_text(status_json, encoding="utf-8")
    env_file = tmp_path / "synthetic.env"
    env_file.write_text("", encoding="utf-8")
    preload.write_text(
        r"""
const fs = require('node:fs');
const requests = [];
globalThis.fetch = async (url, options) => {
  requests.push({method: options.method, client_id: options.headers['X-Anova-Operation-Id']});
  fs.writeFileSync(process.env.TEST_REQUESTS_FILE, JSON.stringify(requests));
  const body = process.env.TEST_BODY_LOST === 'true' ? '{"operation_id":' : JSON.stringify({
    operation: 'start', operation_id: 'own-operation',
    client_operation_id: requests[0].client_id, state: 'sent', reason: 'frame_sent',
  });
  return new Response(body, {status: 202});
};
""",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [NODE, "--require", str(preload), str(CLI), "start", *BASE],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
        env={
            **os.environ,
            "ANOVA_OVEN_ENV_FILE": str(env_file),
            "ANOVA_BRIDGE_STATUS_FILE": str(status_file),
            "ANOVA_BRIDGE_HTTP_BIND": "127.0.0.1",
            "ANOVA_BRIDGE_COMMAND_TOKEN": "synthetic-test-token",
            "ANOVA_OVEN_SUBMIT_TIMEOUT_MS": "100",
            "ANOVA_OVEN_READBACK_TIMEOUT_MS": "10",
            "TEST_REQUESTS_FILE": str(requests_file),
            "TEST_BODY_LOST": str(body_lost).lower(),
        },
    )
    assert completed.returncode == 2
    assert completed.stderr == ""
    requests = json.loads(requests_file.read_text(encoding="utf-8"))
    assert len(requests) == 1
    assert requests[0]["method"] == "POST"
    result = json.loads(completed.stdout)
    assert result["state"] == "outcome_unknown"
    assert result["operation"] == "start"
    assert result["client_operation_id"] == requests[0]["client_id"]
    assert result["operation_id"] == (None if body_lost else "own-operation")
    assert result["submitted"] is True
    assert result["response_lost"] is body_lost
    assert result["reason"] == ("response_lost" if body_lost else "confirmation_unverified")
    if body_lost:
        assert result["effect"] is None
    else:
        assert result["effect"]["last_observed_state"] == "sent"
