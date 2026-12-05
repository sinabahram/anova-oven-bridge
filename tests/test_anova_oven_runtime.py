"""Service-level app/PAT wiring and lifecycle surface tests."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
MAIN = REPO / "lib/main.js"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")


@pytest.mark.parametrize("first_lane", ["pat", "app"])
def test_cold_idle_duplicate_on_both_lanes(tmp_path: Path, first_lane: str) -> None:
    script = r"""
const { Bridge } = require(process.argv[1]);
const first = process.argv[2];
const epoch = 1700000000000;
let now = epoch;
Date.now = () => now;
const bridge = new Bridge(process.env);
let patReconnects = 0;
let appReconnects = 0;
let sends = 0;
bridge.schedulePublish = () => {};
bridge.scheduleReconnect = () => { patReconnects++; };
bridge.scheduleAppReconnect = () => { appReconnects++; };
function socket() {
  return {
    readyState: 1,
    close() { this.readyState = 3; },
    send() { sends++; },
  };
}
bridge.ws = socket();
bridge.appWs = socket();
bridge.patOwner.replace(bridge.ws);
bridge.appOwner.replace(bridge.appWs);
const device = { cookerId: 'fixture', type: 'oven_v2' };
const frame = (command, payload) => JSON.stringify({ command, payload });
bridge.handleFrame(frame('EVENT_APO_WIFI_LIST', [device]), 'pat');
const sample = frame('EVENT_APO_STATE', {
  ...device,
  state: {
    updatedTimestamp: new Date(epoch).toISOString(),
    state: { mode: 'idle' },
    nodes: {
      timer: { mode: 'idle' },
      door: { closed: true },
      heatingElements: { top: { watts: 0 }, bottom: { watts: 0 }, rear: { watts: 0 } },
    },
  },
});
bridge.handleFrame(sample, first);
now += 50;
bridge.handleFrame(sample, first === 'pat' ? 'app' : 'pat');
const freshAtReceipt = bridge.deviceCommandReady();
function superviseAt(offset) {
  now = epoch + offset;
  const deadline = bridge.laneDeadlineMs();
  bridge.superviseOnce();
  return {
    deadline, patReconnects, appReconnects, retained: Boolean(bridge.latest),
    commandReady: bridge.deviceCommandReady(), sends,
  };
}
const quiet = superviseAt(120020);
const expired = superviseAt(315000);
console.log(JSON.stringify({ freshAtReceipt, quiet, expired }));
"""
    result = subprocess.run(
        [NODE, "-e", script, str(MAIN), first_lane],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
        },
        text=True,
        capture_output=True,
        check=True,
    )
    observed = json.loads(result.stdout.splitlines()[-1])
    assert observed["freshAtReceipt"] is True
    assert observed["quiet"] == {
        "deadline": 300000,
        "patReconnects": 0,
        "appReconnects": 0,
        "retained": True,
        "commandReady": False,
        "sends": 0,
    }
    assert observed["expired"] == {
        "deadline": 300000,
        "patReconnects": 1,
        "appReconnects": 1,
        "retained": False,
        "commandReady": False,
        "sends": 0,
    }


def runtime_snapshot() -> dict[str, Any]:
    script = r"""
const { Bridge } = require(process.argv[1]);
const bridge = new Bridge({
  ANOVA_PAT: 'pat', HASS_URL: 'http://127.0.0.1', HASS_TOKEN: 'ha',
  ANOVA_BRIDGE_HTTP_BIND: '127.0.0.1', ANOVA_BRIDGE_HA_SOURCE: '127.0.0.1',
  ANOVA_BRIDGE_COMMAND_TOKEN: 'command', ANOVA_APP_REFRESH_TOKEN_FILE: '/secret/refresh-token.json',
  ANOVA_CAMERA_PYTHON: '/camera/python',
});
process.stdout.write(JSON.stringify(bridge.runtimeSnapshot()));
"""
    result = subprocess.run(
        [NODE, "-e", script, str(MAIN)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def timed_stop_scenario() -> dict[str, Any]:
    script = r"""
const { Bridge } = require(process.argv[1]);
// The device runs four seconds ahead throughout the recorded sample sequence.
const dispatchMs = Date.parse('2026-08-24T04:13:04.100Z');
let wallMs = dispatchMs;
Date.now = () => wallMs;
const baseline = {
  updatedTimestamp: '2026-08-24T04:13:08.100Z',
  state: {mode: 'cook'},
  cook: {cookId: 'cook-live'},
  nodes: {timer: {mode: 'running'}},
};
const hotIdle = {
  updatedTimestamp: '2026-08-24T04:13:09.661Z',
  state: {mode: 'idle'},
  nodes: {
    timer: {mode: 'idle'},
    heatingElements: {
      top: {watts: 0}, bottom: {watts: 0}, rear: {watts: 1600},
    },
  },
};
const zeroIdle = {
  updatedTimestamp: '2026-08-24T04:13:39.665Z',
  state: {mode: 'idle'},
  nodes: {
    timer: {mode: 'idle'},
    heatingElements: {
      top: {watts: 0}, bottom: {watts: 0}, rear: {watts: 0},
    },
  },
};
let uuid = 0;
const bridge = new Bridge({
  ANOVA_PAT: 'pat', HASS_URL: 'http://127.0.0.1', HASS_TOKEN: 'ha',
  ANOVA_BRIDGE_HTTP_BIND: '127.0.0.1', ANOVA_BRIDGE_HA_SOURCE: '127.0.0.1',
  ANOVA_BRIDGE_COMMAND_TOKEN: 'command',
}, {
  uuid: () => `uuid-${++uuid}`,
  commandTimeoutMs: 10,
  stopConfirmationTimeoutMs: 40,
});
bridge.schedulePublish = () => {};
bridge.cookerId = 'oven-test';
bridge.latest = baseline;
bridge.appWs = {readyState: 1, send() {}};
bridge.appAuth = {state: 'app', expiresAt: 5000};
const result = bridge.requestSemantic({operation: 'stop'});
setTimeout(() => {
  wallMs = dispatchMs + 1561; // Semantic idle arrives before the 2 s ACK fallback.
  bridge.arbiter.acceptState(hotIdle);
  bridge.finishSemanticFromArbiter();
}, 5);
setTimeout(() => {
  wallMs = dispatchMs + 31565;
  bridge.arbiter.acceptState(zeroIdle);
  bridge.finishSemanticFromArbiter();
}, 25);
result.then((outcome) => process.stdout.write(JSON.stringify(outcome)));
"""
    result = subprocess.run(
        [NODE, "-e", script, str(MAIN)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def stop_displaces_dispatched_start_scenario() -> dict[str, Any]:
    """Drive two real HTTP requests against a really-listening command server.

    A ``wait=true`` preset start is dispatched on the app transport and left
    unconfirmed, then ``/v1/oven/stop`` arrives. Both requests must settle. The
    routes, the arbiter, the pending slot and the timers are all the production
    ones; only the app socket and the credential-free auth state are stubbed.
    """
    script = r"""
const mainPath = process.argv[1];

// Timer instrumentation: the displaced request's own timers must be cleared,
// never left to fire into STOP's window.
const timers = new Map();
const realSetTimeout = globalThis.setTimeout;
const realClearTimeout = globalThis.clearTimeout;
globalThis.setTimeout = (fn, ms, ...rest) => {
  const record = {cleared: false, fired: false};
  const fire = (...args) => { record.fired = true; return fn(...args); };
  const handle = realSetTimeout(fire, ms, ...rest);
  timers.set(handle, record);
  return handle;
};
globalThis.clearTimeout = (handle) => {
  const record = timers.get(handle);
  if (record) record.cleared = true;
  return realClearTimeout(handle);
};
const timerState = (handle) => timers.get(handle) || {cleared: false, fired: false};

const logs = [];
const realWrite = process.stdout.write.bind(process.stdout);
process.stdout.write = (chunk) => { logs.push(String(chunk)); return true; };

const ovenEpoch = Date.parse('2026-08-23T21:00:00.000Z');
const clockStart = performance.now();
Date.now = () => ovenEpoch + Math.floor(performance.now() - clockStart);
const { Bridge } = require(mainPath);

const START_TIMEOUT_MS = 400;
const STOP_TIMEOUT_MS = 60;

(async () => {
  const sent = [];
  let uuid = 0;
  const bridge = new Bridge({
    ANOVA_PAT: 'selftest', HASS_URL: 'http://127.0.0.1:1', HASS_TOKEN: 'selftest',
    ANOVA_BRIDGE_HTTP_BIND: '127.0.0.1', ANOVA_BRIDGE_HA_SOURCE: '127.0.0.1',
    ANOVA_BRIDGE_COMMAND_TOKEN: 'selftest-secret',
  }, {
    uuid: () => `uuid-${++uuid}`,
    commandTimeoutMs: START_TIMEOUT_MS,
    stopConfirmationTimeoutMs: STOP_TIMEOUT_MS,
  });
  bridge.schedulePublish = () => {};
  bridge.cookerId = 'oven-selftest';
  bridge.latest = {
    updatedTimestamp: '2026-08-23T21:00:00.000Z',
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
  bridge.appWs = {
    readyState: 1,
    send: (body) => sent.push({transport: 'app', at: Date.now(), frame: JSON.parse(body)}),
  };

  bridge.commandPort = 0; // ephemeral port; the route surface itself is untouched
  bridge.startCommandServer();
  await new Promise((resolve) => bridge.commandServer.once('listening', resolve));
  const base = `http://127.0.0.1:${bridge.commandServer.address().port}`;

  const post = async (route) => {
    const started = Date.now();
    const response = await fetch(`${base}${route}`, {
      method: 'POST',
      headers: {
        authorization: 'Bearer selftest-secret',
        'content-type': 'application/json',
      },
      body: '{}',
    });
    return {status: response.status, body: await response.json(), elapsed_ms: Date.now() - started};
  };
  const settle = (request) => Promise.race([
    request.then((value) => ({settled: true, ...value})),
    new Promise((resolve) => realSetTimeout(() => resolve({settled: false}), 1200)),
  ]);
  const until = async (predicate) => {
    const deadline = Date.now() + 2000;
    while (!predicate() && Date.now() < deadline) {
      await new Promise((resolve) => realSetTimeout(resolve, 1));
    }
  };

  const startRequest = post('/v1/oven/presets/dry-preheat-180/start');
  await until(() => bridge.pendingSemantic !== null);
  const displaced = bridge.pendingSemantic;
  const dispatch = {
    frames: sent.map((item) => item.frame.command),
    arbiter: bridge.arbiter.currentResult(),
    pending_operation_id: displaced ? displaced.operationId : null,
  };

  const stopIssuedAt = Date.now();
  const stopRequest = post('/v1/oven/stop');
  const [start, stop] = await Promise.all([settle(startRequest), settle(stopRequest)]);

  // Past the displaced request's original confirmation deadline: a surviving
  // timer would fire here and could still rewrite STOP's settled result.
  await new Promise((resolve) => realSetTimeout(resolve, START_TIMEOUT_MS + 200));

  const stopFrame = sent.find((item) => item.frame.command === 'CMD_APO_STOP');
  const result = {
    dispatch,
    start,
    stop,
    stop_frame_delay_ms: stopFrame ? stopFrame.at - stopIssuedAt : null,
    sent: sent.map((item) => ({transport: item.transport, command: item.frame.command})),
    displaced_timer: displaced ? timerState(displaced.timer) : null,
    displaced_ack_timer: displaced ? displaced.ackFallbackTimer : null,
    displaced_semantic_timer: displaced ? displaced.semanticFallbackTimer : null,
    pending_semantic_after: bridge.pendingSemantic,
    latest_command_after: bridge.latestCommand && {
      operation: bridge.latestCommand.operation,
      state: bridge.latestCommand.state,
      reason: bridge.latestCommand.reason,
    },
    start_inhibited: bridge.arbiter.startInhibited,
  };
  process.stdout.write = realWrite;
  process.stdout.write(JSON.stringify(result));
  process.exit(0);
})();
"""
    completed = subprocess.run(
        [NODE, "-e", script, str(MAIN)],
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


def test_stop_displaces_a_dispatched_wait_true_start_without_deadlock() -> None:
    """STOP used to overwrite ``pendingSemantic`` and orphan the request it displaced.

    The displaced start had already put ``CMD_APO_START`` on the wire and its
    HTTP caller was still holding the connection open, so repointing the arbiter
    and the pending slot at STOP left that caller hanging forever while the
    orphaned confirmation timer stayed armed over STOP's own window.
    """
    result = stop_displaces_dispatched_start_scenario()

    # The START really was dispatched before STOP arrived.
    assert result["dispatch"]["frames"] == ["CMD_APO_START"]
    assert result["dispatch"]["arbiter"]["operation"] == "start"
    assert result["dispatch"]["arbiter"]["state"] == "sent"
    dispatched_id = result["dispatch"]["arbiter"]["operation_id"]
    assert result["dispatch"]["pending_operation_id"] == dispatched_id

    # Both HTTP requests settle: no deadlock on either side.
    assert result["start"]["settled"] is True, "the displaced start must not hang its caller"
    assert result["stop"]["settled"] is True

    # The displaced start reports conservative supersession *after* dispatch,
    # which 504 distinguishes from the 409 of a pre-dispatch rejection.
    assert result["start"]["status"] == 504
    assert result["start"]["body"].pop("diagnostics")["superseded_by"] == "stop"
    assert result["start"]["body"] == {
        "operation": "start",
        "operation_id": result["dispatch"]["pending_operation_id"],
        "state": "outcome_unknown",
        "reason": "superseded_by_stop",
        "outcome_text": "Anova Oven command: outcome_unknown (superseded by stop)",
    }

    # STOP is not delayed by the request it displaced and keeps its own terminal
    # semantics: sent on the app transport, unconfirmed, so outcome_unknown.
    assert result["stop_frame_delay_ms"] < 100
    assert result["stop"]["elapsed_ms"] < 400
    assert result["stop"]["status"] == 504
    assert result["stop"]["body"]["operation"] == "stop"
    assert result["stop"]["body"]["state"] == "outcome_unknown"
    assert result["stop"]["body"]["reason"] == "confirmation_timeout"
    assert result["start_inhibited"] is True

    # Only the two expected frames, and nothing after STOP settled.
    assert result["sent"] == [
        {"transport": "app", "command": "CMD_APO_START"},
        {"transport": "app", "command": "CMD_APO_STOP"},
    ]

    # The displaced request owns no timer that could still alter STOP's result.
    assert result["displaced_timer"] == {"cleared": True, "fired": False}
    assert result["displaced_ack_timer"] is None
    assert result["displaced_semantic_timer"] is None
    assert result["pending_semantic_after"] is None
    assert result["latest_command_after"] == {
        "operation": "stop",
        "state": "outcome_unknown",
        "reason": "confirmation_timeout",
    }


def repeated_stop_scenario() -> dict[str, Any]:
    """Await two overlapping wait=true STOPs through the real HTTP route."""
    script = r"""
const mainPath = process.argv[1];
const timerRecords = new Map();
const realSetTimeout = globalThis.setTimeout;
const realClearTimeout = globalThis.clearTimeout;
globalThis.setTimeout = (fn, ms, ...rest) => {
  const record = {cleared: false, fired: false};
  const fire = (...args) => { record.fired = true; return fn(...args); };
  const handle = realSetTimeout(fire, ms, ...rest);
  timerRecords.set(handle, record);
  return handle;
};
globalThis.clearTimeout = (handle) => {
  const record = timerRecords.get(handle);
  if (record) record.cleared = true;
  return realClearTimeout(handle);
};
const timerState = (handle) => handle ? timerRecords.get(handle) : null;

const logs = [];
const realWrite = process.stdout.write.bind(process.stdout);
process.stdout.write = (chunk) => { logs.push(String(chunk)); return true; };

const { Bridge } = require(mainPath);
let uuid = 0;
const sent = [];
const bridge = new Bridge({
  ANOVA_PAT: 'pat', HASS_URL: 'http://127.0.0.1:1', HASS_TOKEN: 'ha',
  ANOVA_BRIDGE_HTTP_BIND: '127.0.0.1', ANOVA_BRIDGE_HA_SOURCE: '127.0.0.1',
  ANOVA_BRIDGE_COMMAND_TOKEN: 'command-secret',
}, {
  uuid: () => `uuid-${++uuid}`,
  commandTimeoutMs: 500,
  stopConfirmationTimeoutMs: 40,
});
bridge.schedulePublish = () => {};
bridge.cookerId = 'oven-test';
bridge.latest = {
  updatedTimestamp: '2026-08-24T04:13:08.100Z',
  state: {mode: 'cook'},
  cook: {cookId: 'cook-live'},
  nodes: {timer: {mode: 'running'}},
};
bridge.appWs = {
  readyState: 1,
  send: (body) => sent.push(JSON.parse(body)),
};
bridge.appAuth = {state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600, generation: 1};

let semanticRequests = 0;
const realRequestSemantic = bridge.requestSemantic.bind(bridge);
bridge.requestSemantic = (route) => {
  semanticRequests += 1;
  return realRequestSemantic(route);
};

const until = async (predicate) => {
  const deadline = Date.now() + 500;
  while (!predicate() && Date.now() < deadline) {
    await new Promise((resolve) => realSetTimeout(resolve, 1));
  }
  if (!predicate()) throw new Error('scenario_setup_timeout');
};

const post = async (base, signal) => {
  const response = await fetch(`${base}/v1/oven/stop`, {
    method: 'POST',
    headers: {
      authorization: 'Bearer command-secret',
      'content-type': 'application/json',
    },
    body: '{}',
    signal,
  });
  return {status: response.status, body: await response.json()};
};

(async () => {
  bridge.commandPort = 0;
  bridge.startCommandServer();
  await new Promise((resolve) => bridge.commandServer.once('listening', resolve));
  const base = `http://127.0.0.1:${bridge.commandServer.address().port}`;
  const firstController = new AbortController();
  const secondController = new AbortController();

  const firstRequest = post(base, firstController.signal);
  await until(() => semanticRequests === 1 && bridge.pendingSemantic !== null);
  const firstPending = bridge.pendingSemantic;
  const firstOperationId = firstPending.operationId;
  const ownedTimers = [
    firstPending.timer,
    firstPending.ackFallbackTimer,
    firstPending.semanticFallbackTimer,
  ];

  const secondRequest = post(base, secondController.signal);
  await until(() => semanticRequests === 2);
  const secondPending = bridge.pendingSemantic;

  // Abort only to bound the known deadlock. Both original HTTP promises are
  // still retained and awaited together; a correct implementation clears this
  // deadline after returning two complete route responses.
  const deadlockTimer = realSetTimeout(() => {
    firstController.abort();
    secondController.abort();
  }, 500);
  const responses = await Promise.allSettled([firstRequest, secondRequest]);
  realClearTimeout(deadlockTimer);

  const serializedResponses = responses.map((response) => response.status === 'fulfilled'
    ? {settled: true, ...response.value}
    : {settled: false, error: response.reason && response.reason.name});
  const result = {
    responses: serializedResponses,
    first_operation_id: firstOperationId,
    same_pending_operation: secondPending && secondPending.operationId === firstOperationId,
    same_timer_set: secondPending &&
      secondPending.timer === firstPending.timer &&
      secondPending.ackFallbackTimer === firstPending.ackFallbackTimer &&
      secondPending.semanticFallbackTimer === firstPending.semanticFallbackTimer,
    sent,
    arbiter_after: bridge.arbiter.currentResult(),
    pending_semantic_after: bridge.pendingSemantic !== null,
    pending_stop_after: bridge.arbiter.pendingStop !== null,
    owned_timer_states: ownedTimers.map(timerState),
  };
  if (bridge.commandServer.closeAllConnections) bridge.commandServer.closeAllConnections();
  bridge.commandServer.close();
  process.stdout.write = realWrite;
  process.stdout.write(JSON.stringify(result));
  process.exit(0);
})().catch((error) => {
  process.stdout.write = realWrite;
  process.stderr.write(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
"""
    completed = subprocess.run(
        [NODE, "-e", script, str(MAIN)],
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


def test_overlapping_wait_true_stop_routes_share_one_result_and_settle() -> None:
    result = repeated_stop_scenario()

    expected_body = {
        "operation": "stop",
        "operation_id": result["first_operation_id"],
        "state": "outcome_unknown",
        "reason": "confirmation_timeout",
        "transports": ["app"],
        "outcome_text": "Stop Anova Oven: outcome_unknown (confirmation timeout)",
    }
    for response in result["responses"]:
        diagnostics = response["body"].pop("diagnostics")
        assert diagnostics["provider_status"] is None
        assert diagnostics["mismatch_paths"] == []
    assert result["responses"] == [
        {"settled": True, "status": 504, "body": expected_body},
        {"settled": True, "status": 504, "body": expected_body},
    ]

    # Both route calls remain attached to the one arbiter operation, one frame,
    # and one owned confirmation/fallback timer set.
    assert result["same_pending_operation"] is True
    assert result["same_timer_set"] is True
    assert len(result["sent"]) == 1
    assert result["sent"][0] == {
        "command": "CMD_APO_STOP",
        "requestId": "uuid-2",
        "payload": {"id": "oven-test", "type": "CMD_APO_STOP"},
    }
    assert result["arbiter_after"] == {
        "operation": "stop",
        "operation_id": result["first_operation_id"],
        "state": "outcome_unknown",
        "reason": "confirmation_timeout",
        "transports": ["app"],
    }

    assert result["pending_semantic_after"] is False
    assert result["pending_stop_after"] is False
    assert result["owned_timer_states"] == [
        {"cleared": True, "fired": True},
        {"cleared": True, "fired": False},
        {"cleared": True, "fired": False},
    ]


def test_bridge_has_one_arbiter_two_owned_sockets_and_fail_closed_app_state() -> None:
    snapshot = runtime_snapshot()
    assert snapshot == {
        "app_auth": "unavailable",
        "app_socket": False,
        "pat_socket": False,
        "arbiter": True,
        "reducer": True,
        "refresh_file_configured": True,
        "camera_worker_configured": True,
    }


def test_stop_window_accepts_live_delayed_fresh_zero_power_after_semantic_idle() -> None:
    source = MAIN.read_text(encoding="utf-8")
    assert "const STOP_CONFIRM_TIMEOUT_MS = protocol.OPERATION_DEADLINES.stop_confirm_ms;" in source
    assert "stop_confirm_ms: 45000," in (MAIN.parent / "protocol.js").read_text(encoding="utf-8")
    assert timed_stop_scenario() == {
        "operation": "stop",
        "operation_id": "uuid-1",
        "reason": "fresh_idle_zero_power",
        "state": "confirmed",
        "transports": ["app"],
        "outcome_text": "Stop Anova Oven: confirmed (fresh idle zero power)",
    }


def test_main_wires_all_runtime_modules_and_refresh_before_expiry() -> None:
    source = MAIN.read_text(encoding="utf-8")
    for required in (
        "require('./auth.js')",
        "require('./sockets.js')",
        "require('./protocol.js')",
        "require('./operations.js')",
        "require('./http.js')",
        "require('./home_assistant.js')",
        "require('./camera.js')",
        "refreshCredential",
        "connectApp",
        "refreshAppAuth",
        "5 * 60",
    ):
        assert required in source
    assert source.count("new CommandArbiter") == 1


def test_camera_http_is_source_restricted_on_demand_and_never_preloaded() -> None:
    source = MAIN.read_text(encoding="utf-8")
    for required in (
        "handleCameraHttp",
        "'/v1/camera/snapshot'",
        "'/v1/camera/stream'",
        "sourceAddress(req.socket && req.socket.remoteAddress) !== this.commandSource",
        "this.cameraManager().snapshot()",
        "this.cameraManager().addViewer()",
        "this.cameraManager().removeViewer()",
    ):
        assert required in source
    start_method = source[
        source.index("  start() {") : source.index("\n  }\n}", source.index("  start() {"))
    ]
    assert "cameraManager" not in start_method


@pytest.mark.parametrize("condition", ["active", "pending"])
@pytest.mark.parametrize("fresh_lane", ["pat", "app", "neither"])
def test_pat_and_app_socket_staleness_are_supervised_independently(
    tmp_path: Path, condition: str, fresh_lane: str
) -> None:
    script = r"""
const assert = require('node:assert/strict');
const [mainPath, condition, freshLane] = process.argv.slice(1);
const epoch = 1700000000000;
let now = epoch;
Date.now = () => now;
const { Bridge } = require(mainPath);
const bridge = new Bridge(process.env);
const reconnects = { pat: 0, app: 0 };
let sends = 0;
bridge.schedulePublish = () => {};
bridge.scheduleReconnect = () => { reconnects.pat++; };
bridge.scheduleAppReconnect = () => { reconnects.app++; };
function socket() {
  return {
    readyState: 1,
    close() { this.readyState = 3; },
    send() { sends++; },
  };
}
const pat = socket();
const app = socket();
bridge.ws = pat;
bridge.appWs = app;
bridge.patOwner.replace(pat);
bridge.appOwner.replace(app);
const device = { cookerId: 'fixture', type: 'oven_v2' };
function deliver(command, payload, lane) {
  bridge.handleFrame(JSON.stringify({ command, payload }), lane);
}
function deliverState(lane) {
  deliver('EVENT_APO_STATE', {
    ...device,
    state: {
      updatedTimestamp: new Date(now).toISOString(),
      state: { mode: condition === 'active' ? 'cook' : 'idle' },
      nodes: {
        timer: { mode: condition === 'active' ? 'running' : 'idle' },
        door: { closed: true },
        heatingElements: { top: { watts: 0 }, bottom: { watts: 0 }, rear: { watts: 0 } },
      },
    },
  }, lane);
}
deliver('EVENT_APO_WIFI_LIST', [device], 'pat');
deliverState('pat');
deliverState('app');
if (condition === 'pending') {
  assert.equal(bridge.laneDeadlineMs(), 300000);
  bridge.clientRequests.set('fixture-request', {});
}
assert.equal(bridge.laneDeadlineMs(), 120000);
now = epoch + 120000;
bridge.superviseOnce();
assert.deepEqual(reconnects, { pat: 0, app: 0 });
assert.equal(bridge.ws, pat);
assert.equal(bridge.appWs, app);
assert.equal(bridge.available, true);
now = epoch + 121000;
if (freshLane !== 'neither') deliverState(freshLane);
bridge.superviseOnce();
assert.deepEqual(reconnects, {
  pat: freshLane === 'pat' ? 0 : 1,
  app: freshLane === 'app' ? 0 : 1,
});
assert.equal(bridge.ws, freshLane === 'pat' ? pat : null);
assert.equal(bridge.appWs, freshLane === 'app' ? app : null);
assert.equal(bridge.available, freshLane !== 'neither');
if (freshLane === 'neither') {
  assert.ok(!bridge.latest);
} else {
  assert.equal(bridge.latest.updatedTimestamp, new Date(now).toISOString());
}
assert.equal(sends, 0);
"""
    result = subprocess.run(
        [NODE, "-e", script, str(MAIN), condition, fresh_lane],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
        },
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def conflict_recovery_scenario(spec: dict[str, Any]) -> dict[str, Any]:
    """Drive real frames through ``handleFrame`` on both sources with stub sockets.

    No network: the app WebSocket constructor is a stub whose ``onopen`` is
    driven by the scenario, the credential exchange is stubbed at the
    ``auth.refreshCredential`` seam, and every timer is inspected rather than
    awaited.
    """
    script = r"""
const nodePath = require('node:path');
const mainPath = process.argv[1];
const auth = require(nodePath.join(nodePath.dirname(mainPath), 'auth.js'));
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (chunk) => input += chunk);
process.stdin.on('end', async () => {
  const spec = JSON.parse(input || '{}');
  // Keep startup and each scenario step on distinct, deterministic milliseconds.
  let now = Date.parse('2026-09-01T00:00:00Z');
  Date.now = () => now;
  const realWrite = process.stdout.write.bind(process.stdout);
  process.stdout.write = () => true;
  const sockets = [];
  globalThis.WebSocket = class StubSocket {
    constructor(url) {
      this.readyState = 0;
      this.retainedToken = new URL(url).searchParams.get('token') === 'id-token-live';
      sockets.push(this);
    }
    send(body) { sent.push(['app', JSON.parse(body).command]); }
    close() { this.readyState = 3; }
    open() { this.readyState = 1; if (this.onopen) this.onopen(); }
  };
  let exchanges = 0;
  let releaseCredential = null;
  auth.refreshCredential = async () => {
    exchanges += 1;
    if (spec.gate_first_refresh && exchanges === 1) {
      await new Promise((resolve) => { releaseCredential = resolve; });
    }
    return {
      idToken: 'id-token', expiresAt: Math.floor(Date.now() / 1000) + 3600, generation: exchanges,
    };
  };
  const { Bridge } = require(mainPath);
  const bridge = new Bridge({
    ANOVA_PAT: 'selftest', HASS_URL: 'http://127.0.0.1:1', HASS_TOKEN: 'selftest',
    ANOVA_BRIDGE_HTTP_BIND: '127.0.0.1', ANOVA_BRIDGE_HA_SOURCE: '127.0.0.1',
    ANOVA_BRIDGE_COMMAND_TOKEN: 'selftest-secret',
    ANOVA_APP_REFRESH_TOKEN_FILE: '/selftest/refresh-token.json',
  }, {uuid: () => 'uuid-fixed', appAuthWaitMs: 50});
  bridge.schedulePublish = () => {};
  bridge.cookerId = 'oven-selftest';
  const sent = [];
  bridge.ws = {readyState: 1, send(body) { sent.push(['pat', JSON.parse(body).command]); }};
  bridge.appAuth = {state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600, generation: 1};
  bridge.appToken = 'id-token-live';
  bridge.arbiter.setAppAuth(bridge.appAuth);
  bridge.appWs = {readyState: 1, send(body) { sent.push(['app', JSON.parse(body).command]); }};
  bridge.arbiter.setTransport('app', bridge.appWs);
  if (spec.start_inhibited) bridge.arbiter.startInhibited = true;

  const base = {
    state: {mode: 'idle', cavityOverheated: false},
    nodes: {
      timer: {mode: 'idle'}, door: {closed: true},
      heatingElements: {
        top: {failed: false, watts: 0},
        bottom: {failed: false, watts: 0},
        rear: {failed: false, watts: 0},
      },
      fan: {failed: false}, waterTank: {}, wasteWaterTank: {},
      steamGenerators: {failed: false}, temperatureProbe: {connected: false},
    },
  };
  const state = (timestamp, mode = 'idle') => {
    const copy = JSON.parse(JSON.stringify(base));
    copy.updatedTimestamp = timestamp;
    copy.state.mode = mode;
    return copy;
  };
  const frame = (payload) => JSON.stringify({
    command: 'EVENT_APO_STATE',
    payload: {cookerId: 'oven-selftest', type: 'oven_v2', state: payload},
  });
  const snapshots = [];
  const snap = (label) => snapshots.push({
    label,
    auth: bridge.appAuth.state,
    conflict: bridge.telemetryConflict ? bridge.telemetryConflict.active : null,
    app_ready: bridge.appCommandReady(),
    app_socket: bridge.appWs !== null,
    reconnect_timer: bridge.appReconnectTimer !== null,
    refresh_timer: bridge.appRefreshTimer !== null,
    refresh_pending: bridge.appRefreshPromise !== null,
    retained_token: bridge.appToken === 'id-token-live',
    sockets: sockets.length,
    epoch: bridge.appAuthEpoch,
    exchanges,
    inhibited: bridge.arbiter.startInhibited,
    available: bridge.available,
    app_progress_advanced: bridge.appLastProgressMs > bridge.startedMs,
    pat_progress_advanced: bridge.patLastProgressMs > bridge.startedMs,
    recoveries: bridge.telemetryConflict ? bridge.telemetryConflict.recoveries : null,
    exhausted: bridge.telemetryConflict ? bridge.telemetryConflict.exhausted : null,
    history_length: bridge.reducer.snapshot().conflict_history.length,
    metadata_only_count: bridge.reducer.snapshot().metadata_only.count,
    state_frames: bridge.stateCount,
    last_state_ms: bridge.lastStateMs,
    pending_stop: bridge.arbiter.pendingStop ? bridge.arbiter.pendingStop.state : null,
  });
  const pending = [];
  for (const step of spec.steps) {
    now += 1;
    if (step.frame) {
      const payload = state(step.ts, step.mode);
      if (step.incoherent === 'no_mode') delete payload.state.mode;
      if (step.incoherent === 'cook_without_session') payload.state.mode = 'cook';
      if (step.meta) payload.systemInfo = {firmwareVersion: '1.2.3', ...step.meta};
      bridge.handleFrame(frame(payload), step.source);
    }
    else if (step.refresh) {
      pending.push(bridge.refreshAppAuth());
      await new Promise((resolve) => setTimeout(resolve, 2)); // let the exchange begin
    }
    else if (step.queue_refresh) pending.push(bridge.refreshAppAuth()); // queued, not yet started
    else if (step.release) { releaseCredential(); await Promise.all(pending); }
    else if (step.stopping) bridge.stopping = true;
    else if (step.open_socket) {
      if (sockets[step.open_socket - 1]) sockets[step.open_socket - 1].open();
      await new Promise((resolve) => setTimeout(resolve, 2)); // settle the connect promise
    }
    else if (step.fire_reconnect) {
      // Fire the scheduled app reconnect timer now rather than in five seconds.
      const timer = bridge.appReconnectTimer;
      if (timer) { const run = timer._onTimeout; clearTimeout(timer); run(); }
      await new Promise((resolve) => setTimeout(resolve, 2));
    }
    else if (step.stop) pending.push(bridge.requestSemantic({operation: 'stop', wait: false}));
    else if (step.settle) await new Promise((resolve) => setTimeout(resolve, step.settle));
    else if (step.age_app) bridge.appLastProgressMs = Date.now() - step.age_app;
    else if (step.age_state) bridge.lastStateMs = Date.now() - step.age_state;
    else if (step.supervise) bridge.superviseOnce();
    snap(step.label || JSON.stringify(step));
  }
  if (bridge.pendingSemantic) {
    clearTimeout(bridge.pendingSemantic.timer);
    clearTimeout(bridge.pendingSemantic.ackFallbackTimer);
    clearTimeout(bridge.pendingSemantic.semanticFallbackTimer);
  }
  clearTimeout(bridge.appRefreshTimer);
  clearTimeout(bridge.appReconnectTimer);
  clearTimeout(bridge.reconnectTimer);
  process.stdout.write = realWrite;
  const status = bridge.statusSummary({});
  process.stdout.write(JSON.stringify({
    snapshots, sockets: sockets.length, exchanges, sent,
    retained_socket_tokens: sockets.every((socket) => socket.retainedToken),
    status_conflict: {
      active: status.telemetry_conflict,
      paths: status.telemetry_conflict_paths,
      count: status.telemetry_conflict_count,
      history: status.telemetry_conflict_history,
      recovery: status.telemetry_conflict_recovery,
      metadata_only: status.telemetry_metadata_only,
    },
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
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


def by_label(result: dict[str, Any], label: str) -> dict[str, Any]:
    matches = [item for item in result["snapshots"] if item["label"] == label]
    assert len(matches) == 1, label
    snapshot: dict[str, Any] = matches[0]
    return snapshot


def test_telemetry_conflict_fails_closed_then_recovers_on_strictly_newer_coherent_state() -> None:
    result = conflict_recovery_scenario(
        {
            "start_inhibited": True,
            "steps": [
                {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:01Z", "label": "baseline"},
                {
                    "frame": True,
                    "source": "app",
                    "ts": "2026-08-24T00:00:01Z",
                    "mode": "cook",
                    "label": "conflict",
                },
                {
                    "frame": True,
                    "source": "app",
                    "ts": "2026-08-24T00:00:01Z",
                    "mode": "cook",
                    "label": "repeat",
                },
                {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:00Z", "label": "stale"},
                {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:02Z", "label": "newer"},
                {"fire_reconnect": True, "label": "reconnect"},
                {"open_socket": 1, "label": "opened"},
            ],
        }
    )
    baseline = by_label(result, "baseline")
    assert baseline["auth"] == "app"
    assert baseline["app_ready"] is True
    conflict = by_label(result, "conflict")
    assert conflict["auth"] == "telemetry_conflict"
    assert conflict["conflict"] is True
    assert conflict["app_ready"] is False
    assert conflict["app_socket"] is False
    assert conflict["reconnect_timer"] is False
    # Equal-time repeats and stale frames do not recover.
    for label in ("repeat", "stale"):
        assert by_label(result, label)["auth"] == "telemetry_conflict"
        assert by_label(result, label)["reconnect_timer"] is False
    newer = by_label(result, "newer")
    assert newer["conflict"] is False
    assert newer["auth"] == "app", "credential state survives a telemetry-integrity fault"
    assert newer["app_ready"] is False, "readiness stays fail-closed until the owner reconnects"
    assert newer["reconnect_timer"] is True, "recovery goes through the existing connection owner"
    assert newer["epoch"] > conflict["epoch"]
    assert newer["inhibited"] is True, "recovery never clears unknown-effect inhibition"
    assert newer["recoveries"] == 1
    opened = by_label(result, "opened")
    assert opened["app_ready"] is True
    assert opened["inhibited"] is True
    assert result["sockets"] == 1
    assert result["exchanges"] == 0, "a valid retained token reconnects without a new exchange"


def test_stale_refresh_from_before_the_conflict_cannot_settle_after_recovery() -> None:
    result = conflict_recovery_scenario(
        {
            "steps": [
                {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:01Z", "label": "baseline"},
                {"refresh": True, "label": "refresh_started"},
                {
                    "frame": True,
                    "source": "app",
                    "ts": "2026-08-24T00:00:01Z",
                    "mode": "cook",
                    "label": "conflict",
                },
                {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:02Z", "label": "newer"},
                {"release": True, "label": "old_refresh_completes"},
                {"fire_reconnect": True, "label": "reconnect"},
            ],
            "gate_first_refresh": True,
        }
    )
    old = by_label(result, "old_refresh_completes")
    assert old["auth"] == "app"
    assert old["app_socket"] is False, "the pre-conflict exchange must not open a socket"
    assert old["reconnect_timer"] is True, "and must not cancel the recovery reconnect"
    assert by_label(result, "reconnect")["app_socket"] is True
    assert result["sockets"] == 1


@pytest.mark.parametrize("invalidate", ["none", "conflict", "stopping", "recover_again"])
def test_recovery_timer_waits_for_old_refresh_without_losing_reconnect(invalidate: str) -> None:
    steps: list[dict[str, Any]] = [
        {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:01Z"},
        {"refresh": True, "label": "refresh_started"},
        {"frame": True, "source": "app", "ts": "2026-08-24T00:00:01Z", "mode": "cook"},
        {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:02Z"},
        {"fire_reconnect": True, "label": "joined_old_refresh"},
    ]
    if invalidate in ("conflict", "recover_again"):
        steps.append({"frame": True, "source": "app", "ts": "2026-08-24T00:00:02Z", "mode": "cook"})
    if invalidate == "recover_again":
        steps.extend(
            [
                {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:03Z"},
                {"fire_reconnect": True, "label": "joined_new_epoch"},
            ]
        )
    if invalidate == "stopping":
        steps.append({"stopping": True})
    steps.extend(
        [
            {"release": True, "label": "old_refresh_completes"},
            {"fire_reconnect": True, "label": "reconnect"},
            {"open_socket": 1, "label": "opened"},
        ]
    )
    result = conflict_recovery_scenario(
        {"steps": steps, "gate_first_refresh": True, "start_inhibited": True}
    )
    joined = by_label(result, "joined_old_refresh")
    assert joined["refresh_pending"] is True
    assert joined["reconnect_timer"] is False
    assert joined["sockets"] == 0, "no socket may race the old exchange"
    assert joined["exchanges"] == 1
    settled = by_label(result, "old_refresh_completes")
    opened = by_label(result, "opened")
    assert settled["refresh_pending"] is False
    assert result["exchanges"] == 1, "the retained credential needs no competing exchange"
    assert all(snapshot["retained_token"] for snapshot in result["snapshots"])
    assert all(snapshot["inhibited"] for snapshot in result["snapshots"])
    assert result["sent"] == [], "auth recovery must not replay commands"
    assert result["retained_socket_tokens"] is True
    if invalidate in ("conflict", "stopping"):
        assert settled["reconnect_timer"] is False
        assert opened["app_socket"] is False
        assert opened["refresh_timer"] is False
        assert result["sockets"] == 0, "invalidated deferred recovery cannot open a socket"
    else:
        assert settled["reconnect_timer"] is True, "old refresh settlement must rearm recovery"
        assert opened["app_ready"] is True
        assert opened["refresh_timer"] is True
        assert result["sockets"] == 1


def test_refresh_queued_before_the_conflict_never_runs_and_recovery_restores_renewal() -> None:
    """A refresh queued (not yet started) before the conflict must not start after
    recovery as a competing exchange, and reconnecting on the retained token must
    re-arm the proactive renewal timer the conflict cancelled."""
    result = conflict_recovery_scenario(
        {
            "steps": [
                {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:01Z", "label": "baseline"},
                {"queue_refresh": True, "label": "queued"},
                {
                    "frame": True,
                    "source": "app",
                    "ts": "2026-08-24T00:00:01Z",
                    "mode": "cook",
                    "label": "conflict",
                },
                {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:02Z", "label": "newer"},
                {"settle": 5, "label": "queued_ran"},
                {"fire_reconnect": True, "label": "reconnect"},
                {"open_socket": 1, "label": "opened"},
            ],
        }
    )
    assert result["exchanges"] == 0, "the queued pre-conflict exchange was discarded"
    assert by_label(result, "queued_ran")["app_socket"] is False
    opened = by_label(result, "opened")
    assert opened["app_ready"] is True
    assert opened["refresh_timer"] is True, "renewal lifecycle restored by the owner"
    assert result["sockets"] == 1


@pytest.mark.parametrize("incoherent", ["no_mode", "cook_without_session"])
def test_timestamp_only_or_inconsistent_state_does_not_recover_but_coherent_state_does(
    incoherent: str,
) -> None:
    result = conflict_recovery_scenario(
        {
            "steps": [
                {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:01Z", "label": "baseline"},
                {
                    "frame": True,
                    "source": "app",
                    "ts": "2026-08-24T00:00:01Z",
                    "mode": "cook",
                    "label": "conflict",
                },
                {
                    "frame": True,
                    "source": "pat",
                    "ts": "2026-08-24T00:00:02Z",
                    "incoherent": incoherent,
                    "label": "newer_incoherent",
                },
                {
                    "frame": True,
                    "source": "pat",
                    "ts": "2026-08-24T00:00:03Z",
                    "label": "newer_coherent",
                },
            ],
        }
    )
    incoherent_snapshot = by_label(result, "newer_incoherent")
    assert incoherent_snapshot["auth"] == "telemetry_conflict"
    assert incoherent_snapshot["conflict"] is True
    assert incoherent_snapshot["reconnect_timer"] is False
    coherent = by_label(result, "newer_coherent")
    assert coherent["conflict"] is False
    assert coherent["reconnect_timer"] is True


def test_conflict_recovery_is_bounded_and_relatches_when_conflicts_keep_repeating() -> None:
    steps: list[dict[str, Any]] = [
        {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:00Z", "label": "baseline"}
    ]
    for round_index in range(1, 6):
        steps.append(
            {
                "frame": True,
                "source": "app",
                "ts": f"2026-08-24T00:00:{2 * round_index - 2:02d}Z",
                "mode": "cook",
                "label": f"conflict{round_index}",
            }
        )
        steps.append(
            {
                "frame": True,
                "source": "pat",
                "ts": f"2026-08-24T00:00:{2 * round_index:02d}Z",
                "label": f"newer{round_index}",
            }
        )
        steps.append({"fire_reconnect": True, "label": f"reconnect{round_index}"})
        steps.append({"open_socket": round_index, "label": f"opened{round_index}"})
    result = conflict_recovery_scenario({"steps": steps})
    assert by_label(result, "newer1")["conflict"] is False
    assert by_label(result, "newer3")["conflict"] is False
    latched = by_label(result, "newer5")
    assert latched["auth"] == "telemetry_conflict"
    assert latched["conflict"] is True
    assert latched["reconnect_timer"] is False
    assert latched["recoveries"] == 3
    assert result["sockets"] == 3
    # The recovery-budget latch is visible, and the first refused recovery
    # (round four) is when it flipped, not when the fourth conflict landed.
    assert by_label(result, "newer3")["exhausted"] is False
    assert by_label(result, "conflict4")["exhausted"] is False
    assert by_label(result, "newer4")["exhausted"] is True
    assert latched["exhausted"] is True
    status = result["status_conflict"]
    assert status["active"] is True
    # This is the diagnostic gap: the reducer accepted the newer frame and
    # cleared the live paths while the owner stays latched. The history keeps
    # the cause of the conflict the owner refused to recover from.
    assert status["paths"] == []
    assert status["history"][-1]["paths"] == ["state.mode"]
    assert status["recovery"] == {
        "recoveries": 3,
        "window_used": 3,
        "limit": 3,
        "window_ms": 3_600_000,
        "exhausted": True,
    }


def test_status_retains_conflict_history_through_recovery_and_budget_exhaustion() -> None:
    """After the budget is spent, `telemetry_conflict_paths` alone cannot say
    what the earlier recovered conflicts disagreed on; the bounded history can."""
    steps: list[dict[str, Any]] = [
        {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:00Z", "label": "baseline"}
    ]
    for round_index in range(1, 6):
        steps.append(
            {
                "frame": True,
                "source": "app",
                "ts": f"2026-08-24T00:00:{2 * round_index - 2:02d}Z",
                "mode": "cook",
                "label": f"conflict{round_index}",
            }
        )
        steps.append(
            {
                "frame": True,
                "source": "pat",
                "ts": f"2026-08-24T00:00:{2 * round_index:02d}Z",
                "label": f"newer{round_index}",
            }
        )
    result = conflict_recovery_scenario({"steps": steps})
    # Ordinary accepted frames clear the live view but never the history.
    assert by_label(result, "newer1")["history_length"] == 1
    assert by_label(result, "newer3")["history_length"] == 3
    status = result["status_conflict"]
    assert status["count"] == 5
    history = status["history"]
    assert len(history) == 5
    assert all(entry["paths"] == ["state.mode"] for entry in history)
    assert all(entry["incoming_source"] == "app" for entry in history)
    assert all(entry["retained_source"] == "pat" for entry in history)
    assert [entry["repeats"] for entry in history] == [1, 1, 1, 1, 1]
    # Every conflict was followed by a strictly newer pat frame; the reducer
    # records that regardless of whether the owner's budget allowed recovery.
    assert all(entry["recovered"] and entry["recovered"]["source"] == "pat" for entry in history)
    assert [entry["device_timestamp_ms"] for entry in history] == [
        1787529600000 + 2000 * index for index in range(5)
    ]
    assert status["recovery"]["exhausted"] is True
    assert status["recovery"]["recoveries"] == 3
    serialized = json.dumps(status)
    for forbidden in ("oven-selftest", "digest", "cook-", "id-token"):
        assert forbidden not in serialized


def test_connection_metadata_churn_never_locks_the_owner_or_refreshes_device_state() -> None:
    """Five same-timestamp cycles differing only in root systemInfo connection
    metadata (the live 20:49Z class) leave the app owner untouched: no latch,
    no credential recycle, no recovery budget spent, and no device freshness,
    frame count or STOP settlement without a strictly newer device state."""
    online = {"online": True, "lastDisconnectedTimestamp": "2026-08-23T00:00:00Z"}
    offline = {"online": False, "lastDisconnectedTimestamp": "2026-08-24T00:00:00Z"}
    steps: list[dict[str, Any]] = [
        {
            "frame": True,
            "source": "pat",
            "ts": "2026-08-24T00:00:01Z",
            "meta": online,
            "label": "baseline",
        },
        {"stop": True, "label": "stop_sent"},
    ]
    for cycle in range(1, 6):
        steps.append(
            {
                "frame": True,
                "source": "app",
                "ts": "2026-08-24T00:00:01Z",
                "meta": offline,
                "label": f"app_churn{cycle}",
            }
        )
        steps.append(
            {
                "frame": True,
                "source": "pat",
                "ts": "2026-08-24T00:00:01Z",
                "meta": online if cycle % 2 else offline,
                "label": f"pat_churn{cycle}",
            }
        )
    steps.append(
        {
            "frame": True,
            "source": "pat",
            "ts": "2026-08-24T00:00:02Z",
            "meta": offline,
            "label": "newer",
        }
    )
    result = conflict_recovery_scenario({"steps": steps})
    baseline = by_label(result, "baseline")
    assert baseline["auth"] == "app"
    stop_sent = by_label(result, "stop_sent")
    assert stop_sent["pending_stop"] == "sent"
    for cycle in range(1, 6):
        for label in (f"app_churn{cycle}", f"pat_churn{cycle}"):
            snapshot = by_label(result, label)
            assert snapshot["auth"] == "app", label
            assert snapshot["conflict"] is False, label
            assert snapshot["app_ready"] is True, label
            assert snapshot["app_socket"] is True, label
            assert snapshot["reconnect_timer"] is False, label
            assert snapshot["epoch"] == baseline["epoch"], label
            assert snapshot["recoveries"] == 0, label
            assert snapshot["exhausted"] is False, label
            assert snapshot["history_length"] == 0, label
            assert snapshot["state_frames"] == baseline["state_frames"], label
            assert snapshot["last_state_ms"] == baseline["last_state_ms"], label
            assert snapshot["pending_stop"] == "sent", "no settlement without newer device state"
    last_churn = by_label(result, "pat_churn5")
    # Five app frames plus pat cycles 2 and 4; pat cycles 1, 3, 5 exactly
    # duplicate the retained pat frame and are classed `duplicate`.
    assert last_churn["metadata_only_count"] == 7
    assert last_churn["app_progress_advanced"] is True, (
        "metadata frames still prove transport liveness"
    )
    newer = by_label(result, "newer")
    assert newer["state_frames"] == baseline["state_frames"] + 1
    assert newer["last_state_ms"] >= baseline["last_state_ms"]
    assert result["sockets"] == 0, "no credential or socket recycle happened"
    assert result["exchanges"] == 0
    status = result["status_conflict"]
    assert status["active"] is False
    assert status["count"] == 0
    assert status["recovery"]["recoveries"] == 0
    assert status["metadata_only"]["count"] == 7
    # Last metadata-only frame is app cycle 5; pat cycle 5 duplicated the retained frame.
    assert status["metadata_only"]["latest"]["incoming_source"] == "app"
    assert status["metadata_only"]["latest"]["retained_source"] == "pat"
    assert status["metadata_only"]["latest"]["device_timestamp_ms"] == 1787529601000
    assert "2026-08-23" not in json.dumps(status)


def test_metadata_only_traffic_after_a_genuine_conflict_cannot_clear_latch_or_inhibition() -> None:
    """Once a real conflict is latched, same-timestamp metadata churn is still
    only liveness: the reducer conflict, owner latch, epoch and unknown-effect
    inhibition all stand until a strictly newer coherent device state."""
    result = conflict_recovery_scenario(
        {
            "start_inhibited": True,
            "steps": [
                {
                    "frame": True,
                    "source": "pat",
                    "ts": "2026-08-24T00:00:01Z",
                    "meta": {"online": True},
                    "label": "baseline",
                },
                {
                    "frame": True,
                    "source": "app",
                    "ts": "2026-08-24T00:00:01Z",
                    "mode": "cook",
                    "meta": {"online": True},
                    "label": "conflict",
                },
                {
                    "frame": True,
                    "source": "app",
                    "ts": "2026-08-24T00:00:01Z",
                    "meta": {"online": False},
                    "label": "app_meta",
                },
                {
                    "frame": True,
                    "source": "pat",
                    "ts": "2026-08-24T00:00:01Z",
                    "meta": {"online": False, "lastDisconnectedTimestamp": "x"},
                    "label": "pat_meta",
                },
                {
                    "frame": True,
                    "source": "pat",
                    "ts": "2026-08-24T00:00:02Z",
                    "meta": {"online": True},
                    "label": "newer",
                },
            ],
        }
    )
    conflict = by_label(result, "conflict")
    assert conflict["auth"] == "telemetry_conflict"
    for label in ("app_meta", "pat_meta"):
        snapshot = by_label(result, label)
        assert snapshot["auth"] == "telemetry_conflict", label
        assert snapshot["conflict"] is True, label
        assert snapshot["app_ready"] is False, label
        assert snapshot["reconnect_timer"] is False, label
        assert snapshot["epoch"] == conflict["epoch"], label
        assert snapshot["recoveries"] == 0, label
        assert snapshot["inhibited"] is True, label
        assert snapshot["state_frames"] == conflict["state_frames"], label
    assert by_label(result, "pat_meta")["metadata_only_count"] == 2
    newer = by_label(result, "newer")
    assert newer["conflict"] is False
    assert newer["recoveries"] == 1
    assert newer["reconnect_timer"] is True
    assert newer["inhibited"] is True, "recovery never clears unknown-effect inhibition"


def test_metadata_churn_with_a_real_state_difference_still_fails_closed_and_spends_budget() -> None:
    steps: list[dict[str, Any]] = [
        {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:00Z", "meta": {"online": True}}
    ]
    for round_index in range(1, 6):
        steps.append(
            {
                "frame": True,
                "source": "app",
                "ts": f"2026-08-24T00:00:{2 * round_index - 2:02d}Z",
                "mode": "cook",
                "meta": {"online": False},
                "label": f"conflict{round_index}",
            }
        )
        steps.append(
            {
                "frame": True,
                "source": "pat",
                "ts": f"2026-08-24T00:00:{2 * round_index:02d}Z",
                "meta": {"online": True},
                "label": f"newer{round_index}",
            }
        )
    result = conflict_recovery_scenario({"steps": steps})
    for round_index in range(1, 6):
        assert by_label(result, f"conflict{round_index}")["auth"] == "telemetry_conflict"
    assert by_label(result, "newer3")["conflict"] is False
    latched = by_label(result, "newer5")
    assert latched["conflict"] is True
    assert latched["recoveries"] == 3
    assert latched["exhausted"] is True
    assert latched["metadata_only_count"] == 0
    history = result["status_conflict"]["history"]
    assert len(history) == 5
    assert all(sorted(entry["paths"]) == ["state.mode", "systemInfo.online"] for entry in history)


def test_duplicate_source_traffic_is_transport_liveness_but_not_device_freshness() -> None:
    result = conflict_recovery_scenario(
        {
            "steps": [
                {
                    "frame": True,
                    "source": "pat",
                    "ts": "2026-08-24T00:00:01Z",
                    "label": "pat_first",
                },
                {
                    "frame": True,
                    "source": "app",
                    "ts": "2026-08-24T00:00:01Z",
                    "label": "app_duplicate",
                },
                {"age_app": 900000, "label": "aged"},
                {
                    "frame": True,
                    "source": "app",
                    "ts": "2026-08-24T00:00:01Z",
                    "label": "app_duplicate_again",
                },
                {"supervise": True, "label": "supervised"},
                {"age_state": 900000, "label": "device_stale"},
                {"supervise": True, "label": "supervised_stale"},
            ],
        }
    )
    first = by_label(result, "pat_first")
    assert first["available"] is True
    assert first["pat_progress_advanced"] is True
    assert by_label(result, "app_duplicate")["app_progress_advanced"] is True
    assert by_label(result, "app_duplicate_again")["app_progress_advanced"] is True
    supervised = by_label(result, "supervised")
    assert supervised["app_socket"] is True, "duplicates prove the socket works; do not recycle it"
    assert supervised["available"] is True
    stale = by_label(result, "supervised_stale")
    assert stale["available"] is False, "device timestamp not advancing is not hidden by liveness"
    assert stale["app_socket"] is True


def test_stop_during_conflict_keeps_priority_and_pat_fallback() -> None:
    result = conflict_recovery_scenario(
        {
            "steps": [
                {"frame": True, "source": "pat", "ts": "2026-08-24T00:00:01Z", "label": "baseline"},
                {
                    "frame": True,
                    "source": "app",
                    "ts": "2026-08-24T00:00:01Z",
                    "mode": "cook",
                    "label": "conflict",
                },
                {"stop": True, "label": "stop"},
                {"settle": 5, "label": "settled"},
            ],
        }
    )
    assert by_label(result, "conflict")["app_socket"] is False
    assert by_label(result, "stop")["auth"] == "telemetry_conflict"
    assert result["sent"] == [["pat", "CMD_APO_STOP"]], "STOP falls back to PAT while app is closed"


def dispatch_freshness_scenario(spec: dict[str, Any]) -> dict[str, Any]:
    """Real reducer, supervision and semantic dispatch; only transports/auth are mocks."""
    script = r"""
const { Bridge } = require(process.argv[1]);
const spec = JSON.parse(process.argv[2]);
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;
(async () => {
  const bridge = new Bridge({ANOVA_PAT: 'synthetic', HASS_TOKEN: 'synthetic'},
    {commandTimeoutMs: 1000, stopConfirmationTimeoutMs: 1000});
  bridge.schedulePublish = () => {};
  bridge.cookerId = 'synthetic-oven';
  const sent = [];
  const socket = (source) => ({readyState: 1,
    send: (body) => sent.push([source, JSON.parse(body).command])});
  bridge.ws = socket('pat');
  bridge.appWs = socket('app');
  bridge.appAuth = {state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600};
  const state = {
    state: {mode: spec.operation === 'start' ? 'idle' : 'cook'},
    nodes: {timer: {mode: 'idle'}, door: {closed: true}},
  };
  if (spec.operation !== 'start') state.cook = {
    cookId: 'synthetic-cook', activeStageIndex: 0, activeStageId: 'stage-1',
    stages: [{id: 'stage-1'}, {id: 'stage-2'}],
  };
  // Device times are relative to one epoch fixed before the first ingest, so the
  // samples are recent to this process while their mutual ordering is unchanged.
  const epoch = Date.now() - 5000;
  const ingest = (second, source = 'pat') => bridge.handleFrame(JSON.stringify({
    command: 'EVENT_APO_STATE', payload: {cookerId: bridge.cookerId, type: 'oven_v2',
      state: {...state, updatedTimestamp: new Date(epoch + second * 1000).toISOString()}},
  }), source);
  ingest(2);
  const route = {operation: spec.operation, preset: 'dry-preheat-180', wait: false};
  if (spec.unknown) {
    await bridge.requestSemantic(route);
    bridge.arbiter.expireCurrent();
    bridge.finishSemanticFromArbiter();
    sent.length = 0;
  }
  if (spec.auth_wait) {
    bridge.appAuth = {state: 'unavailable', expiresAt: 0};
    bridge.refreshAppAuth = async () => {
      bridge.lastStateMs = Date.now() - 130000;
      bridge.appAuth = {state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600};
    };
  } else {
    bridge.lastStateMs = Date.now() - 130000;
  }
  ingest(2, 'app'); // duplicate traffic keeps app transport healthy
  ingest(1, 'pat'); // stale traffic keeps PAT transport healthy
  if (spec.supervise) bridge.superviseOnce();
  if (spec.unavailable) { bridge.lastStateMs = Date.now(); bridge.available = false; }
  if (spec.conflict) { bridge.lastStateMs = Date.now(); bridge.telemetryConflict.active = true; }
  const transportReady = bridge.appCommandReady();
  const blocked = await bridge.requestSemantic(route);
  const staleSent = [...sent];
  bridge.telemetryConflict.active = false;
  ingest(3);
  const restored = await bridge.requestSemantic(route);
  if (spec.pat_only) bridge.appWs = null;
  bridge.lastStateMs = Date.now() - 130000;
  bridge.available = false;
  const stop = await bridge.requestSemantic({operation: 'stop', wait: false});
  write(JSON.stringify({blocked, restored, stop, staleSent, sent, transportReady,
    inhibited: bridge.arbiter.startInhibited}));
  process.exit(0);
})();
"""
    completed = subprocess.run(
        [NODE, "-e", script, str(MAIN), json.dumps(spec)],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


@pytest.mark.parametrize("operation", ["start", "advance", "replace-tail"])
@pytest.mark.parametrize("supervise", [False, True])
def test_non_stop_dispatch_requires_fresh_device_state(operation: str, supervise: bool) -> None:
    result = dispatch_freshness_scenario({"operation": operation, "supervise": supervise})
    assert result["transportReady"] is True
    assert result["staleSent"] == []
    assert result["blocked"]["state"] == "rejected"
    assert result["blocked"]["reason"] == "device_state_unavailable"
    assert result["restored"]["state"] == "sent"
    assert result["stop"]["state"] == "sent"
    assert result["sent"][-1] == ["app", "CMD_APO_STOP"]


@pytest.mark.parametrize("operation", ["start", "advance", "replace-tail"])
@pytest.mark.parametrize("condition", ["auth_wait", "unavailable", "conflict"])
def test_dispatch_rechecks_readiness_after_auth_and_rejects_untrusted_state(
    condition: str, operation: str
) -> None:
    result = dispatch_freshness_scenario(
        {"operation": operation, condition: True, "pat_only": True}
    )
    assert result["staleSent"] == []
    assert result["blocked"]["reason"] == "device_state_unavailable"
    assert result["restored"]["state"] == "sent"
    assert result["sent"][-1] == ["pat", "CMD_APO_STOP"]


def test_freshness_recovery_does_not_clear_unknown_start_inhibition() -> None:
    result = dispatch_freshness_scenario({"operation": "start", "unknown": True})
    assert result["staleSent"] == []
    assert result["restored"]["reason"] == "start_inhibited"
    assert result["inhibited"] is True
    assert result["sent"] == [["app", "CMD_APO_STOP"]]


@pytest.mark.parametrize("mode", ["arbiter", "runtime"])
@pytest.mark.parametrize(
    "scenario",
    [
        "offline",
        "send_throw",
        "identity",
        "denied_success",
        "unrecognized_success",
        "pat_denied",
        "pat_unavailable",
        "pat_throw",
        "missing_id",
        "reordered",
        "missing_status",
        "pat_unrecognized",
        "direct_pat_denied",
        "disconnect_pat_throw",
        "disconnect_pat_unavailable",
        "ack_timeout_pat_throw",
        "ack_timeout_pat_unavailable",
        "semantic_timeout_pat_throw",
        "semantic_timeout_pat_unavailable",
        "disconnect",
        "ack_timeout",
        "semantic_timeout",
        "confirmed_first",
        "deadline",
    ],
)
def test_stop_adverse_transports_with_fake_clock(mode: str, scenario: str) -> None:
    """No sockets or wall-clock waits: exercise real arbitration and runtime timers."""
    script = r"""
const assert = require('node:assert/strict');
let now = 0;
let timerId = 0;
const timers = new Map();
global.setTimeout = (fn, delay) => {
  const id = ++timerId;
  timers.set(id, {fn, at: now + delay});
  return id;
};
global.clearTimeout = (id) => timers.delete(id);
function tick(ms) {
  const until = now + ms;
  while (true) {
    const next = [...timers.entries()].filter(([, t]) => t.at <= until)
      .sort((a, b) => a[1].at - b[1].at)[0];
    if (!next) break;
    now = next[1].at;
    timers.delete(next[0]);
    next[1].fn();
  }
  now = until;
}
const { Bridge } = require(process.argv[1]);
const epoch = Date.parse('2026-08-24T00:00:00Z');
Date.now = () => epoch + now;
const runtime = process.argv[2] === 'runtime';
const scenario = process.argv[3];
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true; // telemetry availability logs are not assertion output
const bridge = new Bridge({}, {uuid: (() => {let n = 0; return () => `id-${++n}`;})()});
bridge.schedulePublish = () => {};
bridge.ensureAppCommandReady = () => {throw new Error('STOP must not wait for auth');};
const arbiter = bridge.arbiter;
const sent = [];
const attempts = [];
const sockets = Object.fromEntries(['app', 'pat'].map(name => [name, {
  readyState: 1, fail: false,
  send(body) {
    const frame = JSON.parse(body);
    attempts.push({name, frame});
    if (this.fail) throw new Error('synthetic send failure');
    sent.push({name, frame});
  },
}]));
bridge.cookerId = 'fixture-oven';
bridge.appWs = sockets.app;
bridge.ws = sockets.pat;
arbiter.setIdentity(bridge.cookerId);
for (const name of ['app', 'pat']) arbiter.setTransport(name, sockets[name]);
function idle() {
  tick(1000); // Run every timer due before receipt, including any pending fallback.
  const deviceStamp = new Date(Date.now() + 4500).toISOString();
  const state = {updatedTimestamp: deviceStamp,
    state: {mode: 'idle'}, nodes: {timer: {mode: 'idle'},
      heatingElements: {top: {watts: 0}, bottom: {watts: 0}, rear: {watts: 0}}}};
  if (runtime) bridge.handleFrame(JSON.stringify({command: 'EVENT_APO_STATE',
    payload: {cookerId: 'fixture-oven', type: 'oven_v2', state}}), 'pat');
  else arbiter.acceptState(state);
}
function response(name, status, requestId = sent.findLast(s => s.name === name)?.frame.requestId) {
  const frame = {command: 'RESPONSE', payload: {status}};
  if (requestId !== null) frame.requestId = requestId;
  if (runtime) bridge.handleFrame(JSON.stringify(frame), name);
  else arbiter.acceptResponse(name, frame);
}
const current = () => arbiter.currentResult();
const stop = () => runtime
  ? bridge.requestSemantic({operation: 'stop', wait: false}) : arbiter.stop();
function fallback(reason) {
  arbiter.fallbackStop(reason);
  if (runtime) bridge.finishSemanticFromArbiter();
}
function disconnect() {
  sockets.app.readyState = 3;
  arbiter.transportClosed('app');
  if (runtime) bridge.finishSemanticFromArbiter();
}
function expire() {
  if (runtime) tick(45000);
  else arbiter.expireCurrent();
}
function settled(state) {
  assert.equal(current().state, state);
  assert.equal(arbiter.pendingStop, null, 'terminal STOP must release ownership');
  if (runtime) {
    assert.equal(bridge.pendingSemantic, null);
    assert.equal(timers.size, 0, 'terminal STOP cancels all owned timers');
  }
}
(async () => {
  if (['offline', 'send_throw', 'identity'].includes(scenario)) {
    sockets.app.readyState = scenario === 'send_throw' ? 1 : 3;
    sockets.pat.readyState = sockets.app.readyState;
    sockets.app.fail = sockets.pat.fail = scenario === 'send_throw';
    if (scenario === 'identity') {bridge.cookerId = null; arbiter.setIdentity(null);}
    const oldIds = [];
    for (let i = 0; i < 3; i++) {
      const rejected = await stop();
      assert.equal(rejected.state, 'rejected');
      assert.equal(arbiter.pendingStop, null, 'unsent rejection must release pendingStop');
      if (rejected.operation_id) oldIds.push(rejected.operation_id);
      idle();
      fallback('app_ack_timeout');
      if (current()) assert.equal(current().state, 'rejected');
    }
    assert.equal(new Set(oldIds).size, oldIds.length);
    assert.equal(sent.length, 0);
    sockets.app.readyState = sockets.pat.readyState = 1;
    sockets.app.fail = sockets.pat.fail = false;
    bridge.cookerId = 'fixture-oven'; arbiter.setIdentity(bridge.cookerId);
    tick(5000); idle();
    assert.equal(sent.length, 0, 'recovery alone never retries STOP');
    const fresh = await stop();
    assert.equal(fresh.state, 'sent');
    assert.equal(sent.length, 1);
    await stop();
    assert.equal(sent.length, 1, 'active sent STOP coalesces');
    idle(); settled('confirmed');
    for (const id of oldIds) {
      const old = arbiter.operationStatus(id);
      assert.equal(old.state, 'rejected');
      assert.deepEqual(old.transports, []);
      assert.equal(old.evidence, null);
    }
  } else {
    if (scenario === 'direct_pat_denied') sockets.app.readyState = 3;
    await stop();
    const id = current().operation_id;
    const owner = bridge.pendingSemantic;
    if (scenario === 'direct_pat_denied') {
      assert.deepEqual(sent.map(s => s.name), ['pat']);
      response('pat', 'denied'); settled('outcome_unknown');
      idle(); fallback('semantic_idle_timeout'); tick(45000);
      assert.equal(sent.length, 1); settled('outcome_unknown');
      await stop(); assert.notEqual(current().operation_id, id);
      idle(); settled('confirmed');
    } else if (scenario === 'missing_id') {
      response('pat', 'denied', null);
      response('app', 'ok', null);
      response('pat', 'ok', sent[0].frame.requestId);
      response('app', 'denied', 'unrelated');
      assert.equal(current().state, 'sent', 'absent/wrong ids cannot correlate');
      assert.equal(sent.length, 1);
      idle(); settled('confirmed');
    } else if (scenario === 'confirmed_first') {
      idle(); settled('confirmed');
      response('app', 'denied');
      disconnect(); fallback('app_ack_timeout'); tick(45000);
      settled('confirmed'); assert.equal(sent.length, 1);
    } else if (scenario === 'deadline') {
      expire(); settled('outcome_unknown');
      const count = sent.length;
      response('app', 'denied'); idle(); tick(45000);
      settled('outcome_unknown'); assert.equal(sent.length, count);
      await stop(); assert.notEqual(current().operation_id, id);
      idle(); settled('confirmed');
      assert.equal(arbiter.operationStatus(id).state, 'outcome_unknown');
    } else {
      const fallbackFails = scenario.endsWith('pat_unavailable') || scenario.endsWith('pat_throw');
      if (scenario.endsWith('pat_unavailable')) sockets.pat.readyState = 3;
      if (scenario.endsWith('pat_throw')) sockets.pat.fail = true;
      if (scenario.startsWith('disconnect')) disconnect();
      else if (scenario.startsWith('ack_timeout')) {
        if (runtime) {tick(1999); assert.equal(sent.length, 1); tick(1);}
        else fallback('app_ack_timeout');
      } else if (scenario.startsWith('semantic_timeout')) {
        response('app', 'ok');
        if (runtime) {tick(4999); assert.equal(sent.length, 1); tick(1);}
        else fallback('semantic_idle_timeout');
      } else response('app', scenario === 'unrecognized_success' ? 'unexpected' :
        scenario === 'missing_status' ? undefined : 'denied');
      if (fallbackFails) {
        settled('outcome_unknown');
        const tried = attempts.length;
        sockets.pat.readyState = 1; sockets.pat.fail = false;
        for (let n = 0; n < 3; n++) {
          response('app', 'denied'); disconnect(); fallback('semantic_idle_timeout');
        }
        tick(45000); idle(); settled('outcome_unknown');
        assert.equal(attempts.length, tried, 'failed PAT fallback is finite');
        await stop(); assert.notEqual(current().operation_id, id);
        idle(); settled('confirmed');
      } else {
        assert.deepEqual(sent.map(s => s.name), ['app', 'pat'], 'one PAT fallback survives');
        assert.equal(current().state, 'sent');
        assert.equal(current().operation_id, id);
        if (runtime) assert.equal(bridge.pendingSemantic, owner, 'same operation and timers');
        const waiter = runtime ? bridge.requestSemantic({operation: 'stop'}) : null;
        await stop(); assert.equal(sent.length, 2);
        response('app', 'denied'); response('app', 'unexpected');
        if (runtime) tick(5000);
        else {fallback('app_ack_timeout'); fallback('semantic_idle_timeout');}
        assert.equal(current().state, 'sent');
        assert.equal(sent.length, 2, 'responses and both timers share one fallback budget');
        response('pat', scenario === 'pat_denied' ? 'denied' :
          scenario === 'pat_unrecognized' ? 'unexpected' : 'ok');
        if (['pat_denied', 'pat_unrecognized'].includes(scenario)) {
          settled('outcome_unknown');
          response('app', 'ok'); idle(); settled('outcome_unknown');
        } else {
          assert.equal(current().state, 'acknowledged', 'ACK is not physical confirmation');
          const diagnostics = arbiter.operationStatus(id).diagnostics;
          assert.equal(diagnostics.provider_responses.pat.provider_status, 'ok');
          assert.ok(diagnostics.provider_responses.app);
          for (const status of ['denied', 'ok', 'unexpected', 'denied']) response('app', status);
          assert.equal(current().state, 'acknowledged',
            'late app response cannot undo PAT progress');
          response('pat', 'denied');
          assert.equal(current().state, 'acknowledged',
            'duplicate response cannot rewrite first verdict');
          disconnect(); fallback('semantic_idle_timeout');
          assert.equal(sent.length, 2);
          idle(); settled('confirmed');
        }
        if (waiter) assert.equal((await waiter).operation_id, id);
        tick(45000); assert.equal(sent.length, 2);
        sockets.app.readyState = 1;
        await stop(); assert.notEqual(current().operation_id, id);
        idle(); settled('confirmed');
      }
    }
  }
  assert.equal(attempts.filter(s => s.frame.command === 'CMD_APO_START').length, 0);
  assert.ok(attempts.every(s => s.frame.command === 'CMD_APO_STOP'));
  write('STOP safety assertions passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    result = subprocess.run(
        [NODE, "-e", script, str(MAIN), mode, scenario],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "STOP safety assertions passed"


@pytest.mark.parametrize("replacement", ["close", "force", "replace"])
@pytest.mark.parametrize(
    "trigger",
    [
        "denied",
        "ack_timeout",
        "semantic_timeout",
        "disconnect",
        "connecting",
        "deadline",
        "stale",
        "shutdown",
    ],
)
def test_stop_pat_socket_replacement_callbacks(replacement: str, trigger: str) -> None:
    """Run production callbacks on distinct fake sockets, including captured stale callbacks."""
    script = r"""
const assert = require('node:assert/strict');
let now = Date.parse('2026-09-01T00:00:00Z');
Date.now = () => now;
let timerId = 0;
const timers = new Map();
global.setTimeout = (fn, delay) => {
  const id = ++timerId;
  timers.set(id, {fn, at: now + delay});
  return id;
};
global.clearTimeout = id => timers.delete(id);
function tick(ms) {
  const until = now + ms;
  let callbacks = 0;
  while (true) {
    const next = [...timers.entries()].filter(([, t]) => t.at <= until)
      .sort((a, b) => a[1].at - b[1].at)[0];
    if (!next) break;
    assert.ok(++callbacks < 100, 'no timer/reconnect storm');
    now = next[1].at;
    timers.delete(next[0]);
    next[1].fn();
  }
  now = until;
}
const sent = [];
const sockets = [];
global.WebSocket = class {
  constructor() {this.readyState = 0; sockets.push(this);}
  open() {this.readyState = 1; this.onopen();}
  send(body) {
    assert.equal(this.readyState, 1);
    sent.push({socket: this, frame: JSON.parse(body)});
  }
  close() {} // simulate a wedged transport that stays OPEN and emits nothing
  terminate() {}
  closed() {this.readyState = 3; this.onclose({code: 1006});}
  message(frame) {this.onmessage({data: JSON.stringify(frame)});}
};
const { Bridge } = require(process.argv[1]);
const replacement = process.argv[2], trigger = process.argv[3];
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;
const bridge = new Bridge({ANOVA_PAT: 'synthetic'}, {
  uuid: (() => {let n = 0; return () => `id-${++n}`;})(),
});
bridge.schedulePublish = () => {};
bridge.publishNow = async () => {}; // shutdown must not publish or persist anything
bridge.reconnectDelayMs = () => 10;
bridge.cookerId = 'fixture-oven';
bridge.appAuth = {state: 'app', expiresAt: now / 1000 + 3600};
const current = () => bridge.arbiter.currentResult();
const response = (requestId, status) => ({command: 'RESPONSE', requestId, payload: {status}});
function state(offset, idle, watts) {
  return {command: 'EVENT_APO_STATE', payload: {cookerId: 'fixture-oven', type: 'oven_v2',
    state: {updatedTimestamp: new Date(Date.parse('2026-09-01T00:00:00Z') + offset).toISOString(),
      state: {mode: idle ? 'idle' : 'cook'}, cook: idle ? undefined : {cookId: 'fixture-cook'},
      nodes: {timer: {mode: idle ? 'idle' : 'running'}, fan: {speed: 100},
        heatingElements: {top: {watts: 0}, bottom: {watts: 0}, rear: {watts}}}}}};
}
function capture(socket) {
  return Object.fromEntries(['onopen', 'onclose', 'onmessage'].map(k => [k, socket[k]]));
}
(async () => {
  bridge.connect();
  const old = bridge.ws;
  old.open();
  old.message(state(0, false, 1600));
  const appReady = bridge.connectApp('synthetic');
  const app = bridge.appWs;
  app.open();
  assert.equal(await appReady, true);
  const initial = await bridge.requestSemantic({operation: 'stop', wait: false});
  const pending = bridge.pendingSemantic;
  const terminal = pending.promise;
  const waiter = bridge.requestSemantic({operation: 'stop'});
  let settled = false;
  waiter.then(() => {settled = true;});
  const deadline = timers.get(pending.timer).at;
  const ownedTimers = [pending.timer, pending.ackFallbackTimer, pending.semanticFallbackTimer];
  const appId = sent[0].frame.requestId;
  assert.equal(sent[0].socket, app);
  const abandoned = capture(old);
  if (replacement === 'close') {old.closed(); tick(10);}
  else if (replacement === 'force') {
    bridge.forceReconnect('synthetic half-open');
    assert.equal(bridge.patOwner.current(), null, 'force reconnect releases owner');
    assert.equal(bridge.arbiter.transports.pat, null, 'force reconnect releases transport');
    tick(10);
  } else bridge.connect();
  const newest = bridge.ws;
  assert.notEqual(newest, old);
  assert.equal(bridge.patOwner.current(), newest);
  assert.equal(newest.readyState, 0);
  assert.equal(bridge.arbiter.transports.pat, null, 'abandoned OPEN transport is unusable');
  assert.ok(['onopen', 'onclose', 'onmessage'].every(k => old[k] === null));
  function assertPending() {
    assert.equal(current().operation_id, initial.operation_id);
    assert.equal(bridge.pendingSemantic, pending, 'same operation and waiter owner');
    assert.equal(pending.promise, terminal, 'same wait=true promise');
    assert.equal(timers.get(pending.timer).at, deadline, 'original deadline');
    assert.equal(settled, false);
  }
  function replayAbandoned() {
    const before = {
      epoch: bridge.timestampRebaseAllowed, progress: bridge.patLastProgressMs,
      stateCount: bridge.stateCount, latest: bridge.latest, reducer: bridge.reducer.snapshot(),
      result: current(), attempt: bridge.attempt, reconnect: bridge.reconnectTimer,
      available: bridge.available, transport: bridge.arbiter.transports.pat,
    };
    abandoned.onopen();
    abandoned.onclose({code: 1006});
    abandoned.onmessage({data: JSON.stringify(state(100000, true, 0))});
    const patId = sent.find(s => s.socket === newest)?.frame.requestId;
    if (patId) abandoned.onmessage({data: JSON.stringify(response(patId, 'ok'))});
    assert.equal(bridge.ws, newest);
    assert.equal(bridge.patOwner.current(), newest);
    assert.equal(bridge.arbiter.transports.pat, before.transport);
    assert.equal(bridge.timestampRebaseAllowed, before.epoch, 'stale open cannot rebase epoch');
    assert.equal(bridge.patLastProgressMs, before.progress);
    assert.equal(bridge.stateCount, before.stateCount, 'stale state cannot confirm STOP');
    assert.equal(bridge.latest, before.latest);
    assert.deepEqual(bridge.reducer.snapshot(), before.reducer);
    assert.deepEqual(current(), before.result, 'stale ACK/state cannot change outcome');
    assert.equal(bridge.attempt, before.attempt);
    assert.equal(bridge.reconnectTimer, before.reconnect);
    assert.equal(bridge.available, before.available);
  }
  if (['stale', 'connecting'].includes(trigger)) replayAbandoned();
  if (trigger !== 'connecting') newest.open();
  if (trigger === 'shutdown') {
    const callbacks = capture(newest);
    const appCallbacks = capture(app);
    let exitCode;
    process.exit = code => {exitCode = code;};
    await bridge.stop('synthetic');
    assert.equal(exitCode, 0);
    assert.equal((await waiter).state, 'outcome_unknown');
    assert.equal(bridge.ws, null);
    assert.equal(bridge.patOwner.current(), null);
    assert.equal(bridge.arbiter.transports.pat, null);
    callbacks.onopen(); callbacks.onclose({code: 1006});
    callbacks.onmessage({data: JSON.stringify(state(100000, true, 0))});
    appCallbacks.onopen(); appCallbacks.onclose({code: 1006});
    assert.equal(bridge.arbiter.transports.pat, null);
    assert.equal(bridge.arbiter.transports.app, null);
    assert.equal(bridge.latest, null);
    assert.equal(current().state, 'outcome_unknown');
    assert.equal(sent.length, 1);
  } else {
    if (trigger === 'ack_timeout') tick(2000 - (now - (deadline - 45000)));
    else if (trigger === 'semantic_timeout') {
      app.message(response(appId, 'ok'));
      assert.equal(current().state, 'acknowledged');
      tick(5000 - (now - (deadline - 45000)));
    } else if (trigger === 'disconnect') app.closed();
    else app.message(response(appId, 'denied'));
    if (trigger === 'connecting') {
      assert.equal(current().state, 'outcome_unknown');
      assert.equal(current().reason, 'app_denied_pat_unavailable');
      assert.equal(sent.length, 1, 'CONNECTING is not a live fallback');
      newest.open();
      app.message(response(appId, 'denied'));
      tick(5000);
      newest.message(state(6000, true, 0));
      assert.equal(current().state, 'outcome_unknown');
      assert.equal(sent.length, 1, 'opening later does not replenish fallback budget');
      assert.equal((await waiter).state, 'outcome_unknown');
    } else {
      assert.equal(sent.length, 2, 'one PAT fallback on replacement socket');
      assert.equal(sent[1].socket, newest);
      assert.equal(current().state, 'sent');
      assert.equal(bridge.arbiter.transports.pat, newest);
      assertPending();
      replayAbandoned();
      newest.message(response(sent[1].frame.requestId, 'ok'));
      await Promise.resolve();
      assert.equal(current().state, 'acknowledged', 'ACK is not effect confirmation');
      assertPending();
      for (let i = 0; i < 3; i++) {
        if (app.onmessage) app.message(response(appId, 'denied'));
      }
      if (app.onclose) app.closed();
      tick(5000);
      assertPending();
      assert.equal(sent.length, 2, 'all triggers share one fallback budget');
      replayAbandoned();
      if (trigger === 'deadline') {
        tick(deadline - now - 1);
        assertPending();
        tick(1);
        assert.equal((await waiter).state, 'outcome_unknown');
        newest.message(state(46000, true, 0));
        assert.equal(current().state, 'outcome_unknown');
      } else {
        newest.message(state(6000, true, 1600));
        assert.equal(current().state, 'acknowledged', 'idle alone is not heating cessation');
        newest.message(state(7000, true, 0));
        const result = await waiter;
        assert.equal(result.state, 'confirmed', 'fresh idle zero heating power confirms STOP');
        assert.equal(result.operation_id, initial.operation_id);
      }
      assert.equal(bridge.pendingSemantic, null);
      assert.ok(ownedTimers.every(id => !timers.has(id)), 'STOP timers released');
      tick(45000);
      assert.equal(sent.length, 2);
    }
  }
  assert.equal(sockets.length, 3, 'no extra sockets from abandoned callbacks');
  assert.ok(sent.every(s => s.frame.command === 'CMD_APO_STOP'), 'zero START commands');
  write('owned PAT callback assertions passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    result = subprocess.run(
        [NODE, "-e", script, str(MAIN), replacement, trigger],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "owned PAT callback assertions passed"
