"""Private semantic HTTP validation tests for fixed Anova routes."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
HTTP = REPO / "lib/http.js"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")


def validate(changes: dict[str, Any]) -> dict[str, Any]:
    request = {
        "source": "192.0.2.6",
        "path": "/v1/oven/presets/dry-preheat-180/start",
        "method": "POST",
        "authorization": "Bearer fixed",
        "contentType": "application/json",
        "body": "{}",
        **changes,
    }
    script = r"""
const httpContract = require(process.argv[1]);
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => input += chunk);
process.stdin.on('end', () => {
  const request = JSON.parse(input);
  const result = httpContract.validateRequest(
    request,
    {source: '192.0.2.6', token: 'fixed'},
  );
  process.stdout.write(JSON.stringify(result));
});
"""
    result = subprocess.run(
        [NODE, "-e", script, str(HTTP)],
        input=json.dumps(request),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def test_exact_fixed_empty_object_route_is_accepted() -> None:
    assert validate({}) == {
        "status": 200,
        "reason": "accepted",
        "operation": "start",
        "preset": "dry-preheat-180",
    }


@pytest.mark.parametrize(
    ("changes", "status", "reason"),
    [
        ({"source": "192.0.2.7"}, 403, "source_forbidden"),
        ({"authorization": "Bearer wrong"}, 401, "unauthorized"),
        ({"method": "GET"}, 405, "method_not_allowed"),
        ({"path": "/v1/oven/presets/user-supplied/start"}, 404, "unknown_endpoint"),
        ({"contentType": "text/plain"}, 415, "content_type_required"),
        ({"body": "not-json"}, 400, "invalid_json"),
        ({"body": '{"temperature":180}'}, 400, "body_must_be_empty_object"),
        ({"body": "{" + " " * 8193 + "}"}, 413, "body_too_large"),
    ],
)
def test_semantic_routes_fail_closed(changes: dict[str, Any], status: int, reason: str) -> None:
    result = validate(changes)
    assert result["status"] == status
    assert result["reason"] == reason


TYPED = "/v1/oven/cook/start"


def typed_body(stage: dict[str, Any]) -> str:
    return json.dumps(
        {"stages": [{"mode": "dry", "temperature": {"value": 180, "unit": "C"}, **stage}]}
    )


def test_typed_route_accepts_explicit_fan_and_elements_and_defaults_rear_full_fan() -> None:
    explicit = validate(
        {
            "path": TYPED,
            "body": typed_body(
                {"fan": 75, "elements": {"top": True, "bottom": True, "rear": False}}
            ),
        }
    )
    assert explicit["status"] == 200
    assert explicit["reason"] == "accepted"
    assert explicit["operation"] == "start"
    assert explicit["wait"] is False
    stage = explicit["cook"]["stages"][0]
    assert stage["fan"] == 75
    assert stage["elements"] == {"top": True, "bottom": True, "rear": False}
    assert stage["vent"] == "closed"

    omitted = validate({"path": TYPED, "body": typed_body({})})
    assert omitted["status"] == 200
    assert omitted["cook"]["stages"][0]["fan"] == 100
    assert omitted["cook"]["stages"][0]["elements"] == {"top": False, "bottom": False, "rear": True}


@pytest.mark.parametrize(
    ("stage", "reason"),
    [
        ({"fan": 101}, "fan_invalid"),
        ({"fan": 50.5}, "fan_invalid"),
        ({"fan": "75"}, "fan_invalid"),
        ({"elements": "sideways"}, "elements_invalid"),
        ({"elements": {}}, "elements_invalid"),
        ({"elements": {"top": True, "bottom": True, "rear": True}}, "elements_invalid"),
        ({"elements": {"top": "true", "bottom": False, "rear": False}}, "elements_invalid"),
        ({"fan_speed": 75}, "stage_field_unsupported"),
        ({"heatingElements": {"top": {"on": True}}}, "stage_field_unsupported"),
    ],
)
def test_typed_route_rejects_invalid_fan_and_elements_with_400(
    stage: dict[str, Any], reason: str
) -> None:
    assert validate({"path": TYPED, "body": typed_body(stage)}) == {"status": 400, "reason": reason}


@pytest.mark.parametrize(
    ("changes", "status", "reason"),
    [
        ({"source": "192.0.2.7"}, 403, "source_forbidden"),
        ({"authorization": "Bearer wrong"}, 401, "unauthorized"),
        ({"method": "GET"}, 405, "method_not_allowed"),
        ({"contentType": "text/plain"}, 415, "content_type_required"),
        ({"body": "not-json"}, 400, "invalid_json"),
        ({"body": "{" + " " * 8193 + "}"}, 413, "body_too_large"),
        ({"body": "{}"}, 400, "cook_spec_invalid"),
    ],
)
def test_typed_route_keeps_source_auth_content_and_body_cap_guards(
    changes: dict[str, Any], status: int, reason: str
) -> None:
    result = validate({"path": TYPED, "body": typed_body({}), **changes})
    assert result["status"] == status
    assert result["reason"] == reason


MAIN = HTTP.parent / "main.js"


def correlated_http_scenario(spec: dict[str, Any]) -> dict[str, Any]:
    """Issue typed-route requests through the production HTTP handler.

    The app transport is a recording stub, credentials are already present, and
    no socket, credential exchange, or publish is performed.
    """
    script = r"""
const { EventEmitter } = require('node:events');
const { Bridge } = require(process.argv[1]);
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (chunk) => input += chunk);
process.stdin.on('end', async () => {
  const spec = JSON.parse(input || '{}');
  const sent = [];
  let uuid = 0;
  const bridge = new Bridge({
    ANOVA_PAT: 'selftest', HASS_URL: 'http://127.0.0.1:1', HASS_TOKEN: 'selftest',
    ANOVA_BRIDGE_HTTP_BIND: '192.0.2.142', ANOVA_BRIDGE_HA_SOURCE: '192.0.2.6',
    ANOVA_BRIDGE_COMMAND_TOKEN: 'selftest-secret',
  }, {uuid: () => `uuid-${++uuid}`, commandTimeoutMs: spec.timeout_ms || 1000,
    stopConfirmationTimeoutMs: spec.stop_timeout_ms || 20});
  const statusFiles = [];
  bridge.writeStatusFile = (payloads) => {
    statusFiles.push(bridge.statusSummary(payloads));
  };
  bridge.schedulePublish = () => {};
  bridge.cookerId = 'oven-selftest';
  bridge.latest = {
    updatedTimestamp: new Date(Date.now() - 1000).toISOString(),
    state: {mode: 'idle', cavityOverheated: false},
    nodes: {
      timer: {mode: 'idle'}, door: {closed: true},
      heatingElements: {top: {failed: false}, bottom: {failed: false}, rear: {failed: false}},
      fan: {failed: false}, waterTank: {}, wasteWaterTank: {},
      steamGenerators: {failed: false}, temperatureProbe: {connected: false},
    },
  };
  bridge.available = true;
  bridge.lastStateMs = Date.now();
  bridge.appAuth = {state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600, generation: 2};
  bridge.appWs = {readyState: 1, send: (body) => sent.push(JSON.parse(body).command)};
  let releaseAuth;
  if (spec.auth_wait) {
    bridge.appAuth = {state: 'unavailable', expiresAt: 0};
    bridge.refreshAppAuth = () => new Promise((resolve) => {
      releaseAuth = () => {
        bridge.appAuth = {state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600};
        resolve();
      };
    });
  }
  const issue = (headers, body, path) => new Promise((resolve) => {
    const req = new EventEmitter();
    req.url = path || '/v1/oven/cook/start';
    req.method = 'POST';
    req.headers = {
      authorization: 'Bearer selftest-secret', 'content-type': 'application/json', ...headers,
    };
    req.socket = {remoteAddress: '192.0.2.142'};
    req.resume = () => {};
    req.destroy = () => {};
    const res = {
      writeHead(status) { this.status = status; },
      end(payload) { resolve({status: this.status, body: JSON.parse(payload)}); },
    };
    bridge.handleCommandHttp(req, res);
    queueMicrotask(() => { req.emit('data', Buffer.from(body)); req.emit('end'); });
  });
  const typed = JSON.stringify({stages: [{mode: 'dry', temperature: {value: 80, unit: 'C'}}]});
  const responses = [];
  const pending = [];
  for (const step of spec.steps) {
    if (step.wait) await new Promise((resolve) => setTimeout(resolve, step.wait));
    else if (step.release_auth) releaseAuth();
    else if (step.confirm) {
      const record = bridge.arbiter.nonStop;
      bridge.arbiter.acceptState({
        updatedTimestamp: new Date(Date.now()).toISOString(), state: {mode: 'cook'},
        cook: {cookId: record.expectedCookId, stages: record.expectedStages,
          activeStageId: record.expectedActiveStageId,
          activeStageIndex: record.expectedActiveStageIndex, activeStageMode: 'running'},
      });
      bridge.finishSemanticFromArbiter();
    }
    else if (step.expire) {
      bridge.arbiter.expireCurrent('confirmation_timeout');
      bridge.finishSemanticFromArbiter();
    } else {
      const request = issue(step.headers || {}, step.body === undefined ? typed : step.body,
        step.path);
      if (step.concurrent) {
        pending.push(request);
        await new Promise((resolve) => setImmediate(resolve));
      } else responses.push(await request);
    }
  }
  responses.push(...await Promise.all(pending));
  if (bridge.pendingSemantic) {
    clearTimeout(bridge.pendingSemantic.timer);
  }
  const summary = bridge.statusSummary({});
  process.stdout.write(JSON.stringify({
    responses, sent, operations: summary.operations, latest_command: summary.latest_command,
  }));
  process.exit(0);
});
"""
    completed = subprocess.run(
        [NODE, "-e", script, str(MAIN)],
        input=json.dumps(spec),
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


CLIENT_ID = "0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"


def test_client_operation_id_dedupes_repeat_submission_without_a_second_send() -> None:
    result = correlated_http_scenario(
        {
            "steps": [
                {"headers": {"x-anova-operation-id": CLIENT_ID}},
                {"headers": {"x-anova-operation-id": CLIENT_ID}},
            ]
        }
    )
    first, second = result["responses"]
    assert first["status"] == 202
    assert first["body"]["state"] == "sent"
    assert first["body"]["client_operation_id"] == CLIENT_ID
    assert second["status"] == 202
    assert second["body"]["operation_id"] == first["body"]["operation_id"]
    assert second["body"]["reason"] == "frame_sent"
    assert second["body"]["duplicate_submission"] is True
    assert result["sent"] == ["CMD_APO_START"], "exactly one frame for one client operation"


@pytest.mark.parametrize("header", ["not-a-uuid", "0F1E2D3C-4B5A-4968-8778-695A4B3C2D1E", "x" * 64])
def test_malformed_client_operation_id_is_rejected_before_dispatch(header: str) -> None:
    result = correlated_http_scenario({"steps": [{"headers": {"x-anova-operation-id": header}}]})
    assert result["responses"][0]["status"] == 400
    assert result["responses"][0]["body"]["reason"] == "client_operation_invalid"
    assert result["sent"] == []


def test_status_surface_retains_the_correlated_operation_despite_later_local_rejections() -> None:
    result = correlated_http_scenario(
        {
            "steps": [
                {"headers": {"x-anova-operation-id": CLIENT_ID}},
                {"expire": True},
                {"headers": {}},
                {"headers": {}},
            ]
        }
    )
    first, later, latest = result["responses"]
    assert first["status"] == 202
    assert later["status"] == 409
    assert later["body"]["reason"] == "start_inhibited"
    assert latest["body"]["reason"] == "start_inhibited"
    assert result["latest_command"]["reason"] == "start_inhibited"
    mine = [item for item in result["operations"] if item["client_operation_id"] == CLIENT_ID]
    assert len(mine) == 1
    assert mine[0]["operation_id"] == first["body"]["operation_id"]
    assert mine[0]["state"] == "outcome_unknown"
    assert mine[0]["reason"] == "confirmation_timeout"
    assert mine[0]["diagnostics"]["timeout_reason"] == "confirmation_timeout"
    assert result["sent"] == ["CMD_APO_START"]


@pytest.mark.parametrize("confirmed", [False, True])
def test_client_id_collision_rejects_stop_instead_of_returning_start_success(
    confirmed: bool,
) -> None:
    steps: list[dict[str, Any]] = [{"headers": {"x-anova-operation-id": CLIENT_ID}}]
    if confirmed:
        steps.append({"confirm": True})
    steps.append(
        {"headers": {"x-anova-operation-id": CLIENT_ID}, "path": "/v1/oven/stop", "body": "{}"}
    )
    result = correlated_http_scenario({"steps": steps})
    collision = result["responses"][1]
    assert collision["status"] == 409
    assert collision["body"]["operation"] == "stop"
    assert collision["body"]["state"] == "rejected"
    assert collision["body"]["reason"] == "client_operation_collision"
    assert collision["body"]["client_operation_id"] == CLIENT_ID
    assert collision["body"].get("operation_id") is None
    mine = [item for item in result["operations"] if item["client_operation_id"] == CLIENT_ID]
    assert len(mine) == 1
    assert mine[0]["operation"] == "start"
    assert mine[0]["state"] == ("confirmed" if confirmed else "sent")
    assert result["sent"] == ["CMD_APO_START"]


@pytest.mark.parametrize(
    "settings",
    [
        {"temperature": {"value": 81, "unit": "C"}},
        {"fan": 75},
        {"elements": {"top": True, "bottom": False, "rear": True}},
        {"timer": {"seconds": 120, "start": "immediately"}},
        {"humidity": {"mode": "steam-percentage", "percent": 10}},
    ],
)
def test_client_id_collision_includes_meaningful_validated_settings(
    settings: dict[str, Any],
) -> None:
    body = json.dumps(
        {"stages": [{"mode": "dry", "temperature": {"value": 80, "unit": "C"}, **settings}]}
    )
    result = correlated_http_scenario(
        {
            "steps": [
                {"headers": {"x-anova-operation-id": CLIENT_ID}},
                {"headers": {"x-anova-operation-id": CLIENT_ID}, "body": body},
            ]
        }
    )
    assert result["responses"][1]["status"] == 409
    assert result["responses"][1]["body"]["reason"] == "client_operation_collision"
    assert result["sent"] == ["CMD_APO_START"]
    serialized = json.dumps(result["operations"])
    assert "oven-selftest" not in serialized
    assert "cavity_c" not in serialized
    assert "clientIntent" not in serialized


@pytest.mark.parametrize("collision", ["identical", "stop", "settings"])
def test_client_id_is_reserved_during_auth_wait(collision: str) -> None:
    second: dict[str, Any] = {"headers": {"x-anova-operation-id": CLIENT_ID}, "concurrent": True}
    if collision == "stop":
        second.update({"path": "/v1/oven/stop", "body": "{}"})
    elif collision == "settings":
        second["body"] = typed_body({"fan": 75})
    result = correlated_http_scenario(
        {
            "auth_wait": True,
            "steps": [
                {"headers": {"x-anova-operation-id": CLIENT_ID}, "concurrent": True},
                second,
                {"release_auth": True},
            ],
        }
    )
    first, duplicate = result["responses"]
    assert first["status"] == 202
    if collision != "identical":
        assert duplicate["status"] == 409
        assert duplicate["body"]["reason"] == "client_operation_collision"
    else:
        assert duplicate["status"] == 202
        assert duplicate["body"]["operation_id"] == first["body"]["operation_id"]
        assert duplicate["body"]["duplicate_submission"] is True
    assert result["sent"] == ["CMD_APO_START"]


@pytest.mark.parametrize("with_header", [False, True])
def test_ordinary_stop_keeps_priority_with_distinct_or_no_client_id(with_header: bool) -> None:
    result = correlated_http_scenario(
        {
            "steps": [
                {"headers": {"x-anova-operation-id": CLIENT_ID}},
                {
                    "path": "/v1/oven/stop",
                    "body": "{}",
                    "headers": {"x-anova-operation-id": "1f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"}
                    if with_header
                    else {},
                },
            ]
        }
    )
    assert result["responses"][1]["body"]["operation"] == "stop"
    assert result["sent"] == ["CMD_APO_START", "CMD_APO_STOP"]


def test_distinct_key_during_pending_stop_retains_separate_receipts() -> None:
    second_key = "1f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"
    stop = {"path": "/v1/oven/stop", "body": "{}"}
    second = {**stop, "headers": {"x-anova-operation-id": second_key}}
    result = correlated_http_scenario(
        {
            "stop_timeout_ms": 1000,
            "steps": [
                {**stop, "headers": {"x-anova-operation-id": CLIENT_ID}, "concurrent": True},
                second,
                second,
                {"expire": True},
            ],
        }
    )
    joined, repeated, first = [response["body"] for response in result["responses"]]
    assert first["client_operation_id"] == CLIENT_ID
    assert joined["client_operation_id"] == repeated["client_operation_id"] == second_key
    assert joined["state"] == repeated["state"] == "rejected"
    assert joined["operation_id"] == repeated["operation_id"] != first["operation_id"]
    assert result["sent"] == ["CMD_APO_STOP"]
    assert len(result["operations"]) == 2


def test_identical_normalized_settings_dedupe_despite_json_order_and_explicit_defaults() -> None:
    result = correlated_http_scenario(
        {
            "steps": [
                {"headers": {"x-anova-operation-id": CLIENT_ID}},
                {
                    "headers": {"x-anova-operation-id": CLIENT_ID},
                    "body": json.dumps(
                        {
                            "stages": [
                                {
                                    "elements": {"rear": True, "bottom": False, "top": False},
                                    "fan": 100,
                                    "temperature": {"unit": "C", "value": 80},
                                    "mode": "dry",
                                }
                            ]
                        }
                    ),
                },
            ]
        }
    )
    assert result["responses"][1]["body"]["duplicate_submission"] is True
    assert result["sent"] == ["CMD_APO_START"]


@pytest.mark.parametrize("first_wait", [False, True])
def test_wait_mode_is_not_client_intent(first_wait: bool) -> None:
    """Exercise the handler's correlation boundary with both response wait policies.

    HTTP routes currently fix wait mode; there is deliberately no new wire field.
    """
    script = r"""
const { Bridge } = require(process.argv[1]);
const { normalizeCookSpec } = require(require('node:path').join(
  require('node:path').dirname(process.argv[1]), 'presets.js'));
(async () => {
  const bridge = new Bridge({ANOVA_PAT: 'synthetic', HASS_URL: 'http://127.0.0.1:1', HASS_TOKEN: 'synthetic'});
  bridge.schedulePublish = () => {};
  bridge.cookerId = 'synthetic-oven';
  bridge.latest = {updatedTimestamp: new Date(Date.now() - 1000).toISOString(),
    state: {mode: 'idle'}, nodes: {timer: {mode: 'idle'}, door: {closed: true}}};
  bridge.available = true;
  bridge.lastStateMs = Date.now();
  bridge.appAuth = {state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600};
  const sent = [];
  bridge.appWs = {readyState: 1, send: (body) => sent.push(JSON.parse(body).command)};
  const route = {operation: 'start', clientOperationId: process.argv[2],
    cook: normalizeCookSpec({stages: [{mode: 'dry', temperature: {value: 80, unit: 'C'}}]})};
  const firstWait = process.argv[3] === 'true';
  const first = bridge.requestClientSemantic({...route, wait: firstWait});
  const second = bridge.requestClientSemantic({...route, wait: !firstWait});
  const immediate = await (firstWait ? second : first);
  const record = bridge.arbiter.nonStop;
  bridge.arbiter.acceptState({updatedTimestamp: new Date(Date.now()).toISOString(),
    state: {mode: 'cook'}, cook: {cookId: record.expectedCookId,
      stages: record.expectedStages, activeStageId: record.expectedActiveStageId,
      activeStageIndex: record.expectedActiveStageIndex, activeStageMode: 'running'}});
  bridge.finishSemanticFromArbiter();
  const waited = await (firstWait ? first : second);
  const retained = await bridge.requestClientSemantic({...route, wait: false});
  process.stdout.write(JSON.stringify({sent, immediate, waited, retained}));
})();
"""
    completed = subprocess.run(
        [NODE, "-e", script, str(MAIN), CLIENT_ID, str(first_wait).lower()],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["sent"] == ["CMD_APO_START"]
    assert result["immediate"]["state"] == "sent"
    assert result["waited"]["state"] == "confirmed"
    assert result["retained"]["state"] == "confirmed"
    assert result["retained"]["duplicate_submission"] is True
    assert result["immediate"]["operation_id"] == result["waited"]["operation_id"]


@pytest.mark.parametrize("with_header", [False, True])
def test_distinct_or_no_id_stop_preempts_start_waiting_for_auth(with_header: bool) -> None:
    result = correlated_http_scenario(
        {
            "auth_wait": True,
            "steps": [
                {"headers": {"x-anova-operation-id": CLIENT_ID}, "concurrent": True},
                {
                    "path": "/v1/oven/stop",
                    "body": "{}",
                    "headers": {"x-anova-operation-id": "1f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"}
                    if with_header
                    else {},
                },
                {"release_auth": True},
            ],
        }
    )
    stop, start = result["responses"]
    assert stop["body"]["operation"] == "stop"
    assert start["status"] == 409
    assert start["body"]["reason"] == "superseded_by_stop"
    assert result["sent"] == ["CMD_APO_STOP"]


def test_rejected_unsent_stop_client_id_stays_rejected_after_transport_recovery() -> None:
    """Direct client dispatch uses retained intent-bound IDs, without opening HTTP."""
    script = r"""
const assert = require('node:assert/strict');
const { Bridge } = require(process.argv[1]);
let wallMs = Date.parse('2026-08-24T00:00:00Z');
Date.now = () => wallMs;
const bridge = new Bridge({}, {stopConfirmationTimeoutMs: 1000});
bridge.schedulePublish = () => {};
bridge.cookerId = 'fixture-oven';
const sent = [];
const socket = {readyState: 3, send(body) {sent.push(JSON.parse(body));}};
bridge.appWs = socket;
bridge.ws = {readyState: 3};
const stop = id => bridge.requestClientSemantic({operation: 'stop', wait: false,
  clientOperationId: id});
const idle = elapsedMs => {
  wallMs += elapsedMs;
  const deviceStamp = new Date(wallMs + 4500).toISOString();
  bridge.arbiter.acceptState({updatedTimestamp: deviceStamp,
    state: {mode: 'idle'}, nodes: {timer: {mode: 'idle'},
      heatingElements: {top: {watts: 0}, bottom: {watts: 0}, rear: {watts: 0}}}});
  bridge.finishSemanticFromArbiter();
};
(async () => {
  const rejected = await stop('offline-stop');
  assert.equal(rejected.state, 'rejected');
  socket.readyState = 1;
  idle(0);
  const repeat = await stop('offline-stop');
  assert.equal(repeat.state, 'rejected');
  assert.equal(repeat.operation_id, rejected.operation_id);
  assert.equal(sent.length, 0);
  const fresh = await stop('fresh-stop');
  assert.equal(fresh.state, 'sent');
  assert.notEqual(fresh.operation_id, rejected.operation_id);
  const repeatedFresh = await stop('fresh-stop');
  assert.equal(repeatedFresh.operation_id, fresh.operation_id);
  assert.equal(sent.length, 1);
  idle(750); // Device stamp is 5250 ms after send, before the 1 s fixture deadline.
  const final = await stop('fresh-stop');
  assert.equal(final.state, 'confirmed');
  const historical = await stop('offline-stop');
  assert.equal(historical.state, 'rejected');
  const record = bridge.arbiter.operationStatus(rejected.operation_id);
  assert.equal(record.state, 'rejected');
  assert.deepEqual(record.transports, []);
  assert.equal(record.evidence, null);
  assert.equal(bridge.pendingSemantic, null);
  assert.equal(bridge.arbiter.pendingStop, null);
  assert.equal(sent.filter(frame => frame.command === 'CMD_APO_START').length, 0);
  assert.deepEqual(sent.map(frame => frame.command), ['CMD_APO_STOP']);
  process.stdout.write('client STOP correlation passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    result = subprocess.run(
        [NODE, "-e", script, str(MAIN)],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "client STOP correlation passed"


def test_stop_has_an_independent_finite_allowance_and_keyed_retries_send_once() -> None:
    stop = {"path": "/v1/oven/stop", "body": "{}"}
    stop_id = "1f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"
    keyed_stop = {**stop, "headers": {"x-anova-operation-id": stop_id}}
    limit = 30
    ordinary = [{"headers": {"x-anova-operation-id": CLIENT_ID}}, *({} for _ in range(limit))]
    result = correlated_http_scenario(
        {
            "steps": [
                *ordinary,
                {**stop, "headers": {"authorization": "Bearer invalid-selftest"}},
                keyed_stop,
                keyed_stop,
            ]
        }
    )
    *starts, unauthorized, first, retry = result["responses"]
    statuses = [response["status"] for response in starts]
    assert statuses[0] == 202
    assert all(status != 429 for status in statuses[:limit]), starts
    assert statuses[limit:] == [429], starts
    assert unauthorized["status"] == 401, unauthorized
    assert first["status"] != 429, first
    assert result["sent"] == ["CMD_APO_START", "CMD_APO_STOP"]
    assert first["body"].get("client_operation_id") == stop_id, first
    assert first["body"]["operation"] == "stop"
    assert first["body"].get("operation_id"), first
    assert retry["status"] != 429, retry
    assert retry["body"].get("operation_id") == first["body"]["operation_id"], retry
    assert retry["body"].get("duplicate_submission") is True, retry

    # Keep one STOP pending so distinct requests get separate admission decisions
    # without waiting for a confirmation timeout on each request.
    distinct_stops: list[dict[str, Any]] = [
        {**stop, "headers": {"x-anova-operation-id": f"00000000-0000-4000-8000-{i:012x}"}}
        for i in range(limit)
    ]
    burst = correlated_http_scenario(
        {
            "stop_timeout_ms": 5000,
            "steps": [
                {**keyed_stop, "concurrent": True},
                *distinct_stops,
                {"expire": True},
            ],
        }
    )
    # The fake collects concurrent responses last. The first STOP used one slot.
    *within_limit, overflow, pending = burst["responses"]
    assert pending["status"] != 429, pending
    assert pending["body"].get("client_operation_id") == stop_id, pending
    for request, response in zip(distinct_stops[:-1], within_limit, strict=True):
        assert response["status"] != 429, response
        assert response["body"].get("operation_id"), response
        expected_key = request["headers"]["x-anova-operation-id"]
        assert response["body"].get("client_operation_id") == expected_key, response
    assert overflow["status"] == 429, overflow
    assert burst["sent"] == ["CMD_APO_STOP"]
