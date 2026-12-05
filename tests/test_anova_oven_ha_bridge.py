"""Focused deterministic tests for Anova observability and canonical STOP.

The bridge is a dependency-free Node 22 script; these tests drive its offline
``--selftest`` mode with recorded oven_v2 frame shapes, so no network, no oven,
and no Home Assistant instance is required.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

REPO = Path(__file__).parents[1]
BRIDGE = REPO / "bin/anova-oven-bridge"
MAIN = REPO / "lib/main.js"
UNIT = REPO / "examples/systemd/anova-oven-bridge.service"
NOW = "2026-08-13T04:11:16.618Z"

NODE = shutil.which("node") or "node"

pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")

WIFI_LIST = {
    "command": "EVENT_APO_WIFI_LIST",
    "payload": [
        {"cookerId": "other-1", "type": "oven_v1"},
        {"cookerId": "oven-abc", "type": "oven_v2"},
    ],
}

# Node shapes below are taken from a live oven_v2 EVENT_APO_STATE frame.
OVEN_STATE = {
    "nodes": {
        "temperatureBulbs": {
            "mode": "dry",
            "dry": {"current": {"celsius": 22.29}, "setpoint": {"celsius": 250}},
            "wet": {"current": {"celsius": 25.47}},
        },
        "temperatureProbe": {"connected": False, "current": {"celsius": 0}},
        "door": {"closed": True},
        "cavityLamp": {"on": False, "failed": False},
        "doorLamp": {"on": False, "failed": False},
        "steamGenerators": {
            "mode": "steam-percentage",
            "steamPercentage": {"current": 0, "setpoint": 0},
        },
        "heatingElements": {
            "top": {"on": False, "failed": False, "watts": 0},
            "bottom": {"on": False, "failed": False, "watts": 0},
            "rear": {"on": False, "failed": False, "watts": 0},
        },
        "fan": {"speed": 0, "failed": False},
        "waterTank": {"low": False, "empty": False, "removed": False},
        "wasteWaterTank": {"full": False, "removed": False},
        "exhaustVent": {"state": "closed"},
        "timer": {"mode": "idle"},
        "displayBoard": {"celsius": 31.1},
    },
    "systemInfo": {
        "online": True,
        "firmwareVersion": "11_231_1.4.3_01.01.26",
        "hardwareVersion": "apo2",
        "lastConnectedTimestamp": "2026-08-13T04:00:00.000Z",
    },
    "state": {"mode": "idle", "temperatureUnit": "F", "cavityOverheated": False},
    "updatedTimestamp": "2026-08-13T04:11:16.618Z",
}


def selftest(frames: list[dict[str, Any]]) -> dict[str, Any]:
    stdin = "\n".join(json.dumps(frame) for frame in frames)
    result = subprocess.run(
        [NODE, str(BRIDGE), "--selftest", "--now", NOW],
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def state_frame(**overrides: Any) -> dict[str, Any]:
    state = json.loads(json.dumps(OVEN_STATE))
    for path, value in overrides.items():
        cursor = state
        parts = path.split(".")
        for part in parts[:-1]:
            cursor = cursor.setdefault(part, {})
        cursor[parts[-1]] = value
    return {
        "command": "EVENT_APO_STATE",
        "payload": {"cookerId": "oven-abc", "type": "oven_v2", "state": state},
    }


def test_live_frame_shape_preserves_seven_ids_and_adds_normalized_entities() -> None:
    result = selftest([WIFI_LIST, state_frame()])
    assert result["cooker_id_found"] is True
    assert result["accepted_states"] == 1
    preserved = {
        "current_temperature": "sensor.kitchen_anova_oven_current_temperature",
        "target_temperature": "sensor.kitchen_anova_oven_target_temperature",
        "mode": "sensor.kitchen_anova_oven_mode",
        "cook_stage": "sensor.kitchen_anova_oven_cook_stage",
        "door_state": "sensor.kitchen_anova_oven_door_state",
        "timer": "sensor.kitchen_anova_oven_timer",
        "connectivity": "sensor.kitchen_anova_oven_connectivity",
    }
    assert {key: result["entity_ids"][key] for key in preserved} == preserved
    assert result["entity_ids"]["probe_connected"] == (
        "binary_sensor.kitchen_anova_oven_probe_connected"
    )
    assert result["entity_ids"]["last_command"] == "sensor.kitchen_anova_oven_last_command"
    entities = result["entities"]
    assert entities["current_temperature"]["state"] == "22.3"
    assert entities["target_temperature"]["state"] == "250"
    assert entities["mode"]["state"] == "idle"
    assert entities["door_state"]["state"] == "closed"
    assert entities["timer"]["state"] == "idle"
    assert entities["cook_stage"]["state"] == "idle"
    assert entities["connectivity"]["state"] == "connected"
    assert entities["dry_temperature"]["state"] == "22.3"
    assert entities["wet_temperature"]["state"] == "25.5"
    assert entities["display_temperature"]["state"] == "31.1"
    assert entities["probe_connected"]["state"] == "off"
    assert entities["probe_temperature"]["state"] == "unavailable"
    assert entities["probe_temperature"]["attributes"]["setpoint_celsius"] is None
    assert entities["element_power"]["state"] == "0"
    assert entities["water"]["state"] == "normal"
    assert entities["lamps"]["attributes"]["read_only"] is True
    assert entities["device_info"]["state"] == "11_231_1.4.3_01.01.26"
    for key, payload in entities.items():
        if key in {"stop_available", "last_command"}:
            continue
        assert payload["attributes"]["last_seen"] == NOW
        assert payload["attributes"]["status"] == "connected"
        assert payload["attributes"]["friendly_name"].startswith("Kitchen Anova Oven ")


def test_wet_bulb_mode_reports_the_bulb_the_oven_is_regulating() -> None:
    entities = selftest(
        [
            WIFI_LIST,
            state_frame(
                **{
                    "nodes.temperatureBulbs": {
                        "mode": "wet",
                        "dry": {"current": {"celsius": 22.29}, "setpoint": {"celsius": 250}},
                        "wet": {"current": {"celsius": 99.44}, "setpoint": {"celsius": 100}},
                    }
                }
            ),
        ]
    )["entities"]
    assert entities["current_temperature"]["state"] == "99.4"
    assert entities["target_temperature"]["state"] == "100"
    assert (
        entities["current_temperature"]["attributes"]["source_node"]
        == "nodes.temperatureBulbs.wet.current.celsius"
    )


def test_open_door_and_running_timer_are_reported_from_real_nodes() -> None:
    entities = selftest(
        [
            WIFI_LIST,
            state_frame(
                **{
                    "nodes.door": {"closed": False},
                    "nodes.timer": {"mode": "running", "initial": 600, "current": 90},
                    "state.mode": "cook",
                }
            ),
        ]
    )["entities"]
    assert entities["door_state"]["state"] == "open"
    assert entities["mode"]["state"] == "cook"
    timer_attributes = entities["timer"]["attributes"]
    assert entities["timer"]["state"] == "running"
    assert timer_attributes["remaining_seconds"] == 510
    assert timer_attributes["elapsed_seconds"] == 90
    assert entities["cook_stage"]["state"] == "active"


def test_cook_stage_prefers_a_real_stage_field_when_present() -> None:
    entities = selftest(
        [WIFI_LIST, state_frame(**{"state.mode": "cook", "state.cook": {"activeStageId": "sear"}})]
    )["entities"]
    assert entities["cook_stage"]["state"] == "sear"
    assert entities["cook_stage"]["attributes"]["source_node"] == "state.cook.activeStageId"


def test_frames_for_other_devices_and_junk_never_produce_state() -> None:
    result = selftest(
        [
            {"command": "EVENT_APO_WIFI_LIST", "payload": [{"cookerId": "x", "type": "oven_v1"}]},
            {"command": "EVENT_USER_STATE", "payload": {"anything": 1}},
            {
                "command": "EVENT_APO_STATE",
                "payload": {"cookerId": "someone-else", "type": "oven_v2", "state": {"nodes": {}}},
            },
        ]
    )
    assert result["cooker_id_found"] is False
    assert result["accepted_states"] == 0
    entities = result["entities"]
    assert entities["connectivity"]["state"] == "disconnected"
    assert {
        payload["state"]
        for key, payload in entities.items()
        if key not in {"connectivity", "stop_available", "last_command"}
    } == {"unavailable"}
    assert all(
        payload["attributes"]["status"] == "disconnected"
        for key, payload in entities.items()
        if key not in {"stop_available", "last_command"}
    )


def test_backoff_is_exponential_bounded_and_resets_on_valid_state() -> None:
    delays = selftest([WIFI_LIST, state_frame()])["backoff_ms"]
    assert delays[:4] == [1000, 2000, 4000, 8000]  # jitter source pinned to the midpoint
    assert max(delays) <= 60000
    assert delays[-1] == 60000
    assert delays == sorted(delays)


def command_selftest(scenario: dict[str, Any]) -> dict[str, Any]:
    result = subprocess.run(
        [NODE, str(BRIDGE), "--command-selftest"],
        input=json.dumps(scenario),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def valid_request(**overrides: Any) -> dict[str, Any]:
    request = {
        "source": "192.0.2.6",
        "path": "/v1/oven/stop",
        "method": "POST",
        "authorization": "Bearer selftest-secret",
        "contentType": "application/json",
        "body": "{}",
    }
    request.update(overrides)
    return request


@pytest.mark.parametrize(
    ("overrides", "status", "reason"),
    [
        ({"source": "192.0.2.7"}, 403, "source_forbidden"),
        ({"source": "::ffff:192.0.2.6"}, 200, "accepted"),
        ({"path": "/v1/oven/start"}, 404, "unknown_endpoint"),
        ({"path": "/v1/oven/stop?operation=start"}, 404, "unknown_endpoint"),
        ({"method": "GET"}, 405, "method_not_allowed"),
        ({"authorization": "Bearer wrong"}, 401, "unauthorized"),
        ({"contentType": "text/plain"}, 415, "content_type_required"),
        ({"body": "{"}, 400, "invalid_json"),
        ({"body": '{"anything":1}'}, 400, "body_must_be_empty_object"),
        ({"body": "x" * 8193}, 413, "body_too_large"),
    ],
)
def test_semantic_endpoint_validation(overrides: dict[str, Any], status: int, reason: str) -> None:
    result = command_selftest({"kind": "validate", "request": valid_request(**overrides)})
    assert result == {"status": status, "reason": reason}


def test_http_handler_validates_the_exact_request_target_including_query() -> None:
    source = MAIN.read_text(encoding="utf-8")
    assert "String(req.url || '').split('?')[0]" not in source
    assert source.count("path: String(req.url || ''),") == 2


def test_semantic_endpoint_rate_limit_is_finite_and_fail_closed() -> None:
    # Thirty a minute: room to change a running cook step by step, and a stuck caller still stops.
    accepted = command_selftest({"kind": "rate", "calls": 32})["accepted"]
    assert accepted == [True] * 30 + [False, False]


def test_typed_local_nonblocking_and_status_contracts_form_one_generation() -> None:
    script = r"""
const { validateRequest } = require(process.argv[1]);
const body = JSON.stringify({
  stages: [{mode: 'dry', temperature: {value: 350, unit: 'F'}}],
});
const result = validateRequest({
  source: '192.0.2.142', path: '/v1/oven/cook/start', method: 'POST',
  authorization: 'Bearer fixed', contentType: 'application/json', body,
}, {source: '192.0.2.6', localSource: '192.0.2.142', token: 'fixed'});
process.stdout.write(JSON.stringify(result));
"""
    completed = subprocess.run(
        [NODE, "-e", script, str(MAIN.parent / "http.js")],
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["status"] == 200
    assert result["operation"] == "start"
    assert result["wait"] is False
    assert result["cook"]["stages"][0]["cavity_c"] == pytest.approx(176.66666666666666)

    source = MAIN.read_text(encoding="utf-8")
    assert "route.operation === 'start' && route.cook" in source
    assert "this.arbiter.startCook(route.cook)" in source
    assert "checked.wait === false" in source
    assert "? 202" in source
    assert "latest_command: this.latestCommand ?" in source
    assert "app transport acknowledged operation=" in source


def auth_gap_http_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    script = r"""
const ovenEpoch = Date.parse('2026-08-23T21:00:00.000Z');
const clockStart = performance.now();
Date.now = () => ovenEpoch + Math.floor(performance.now() - clockStart);
const { EventEmitter } = require('node:events');
const { Bridge } = require(process.argv[1]);
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (chunk) => input += chunk);
process.stdin.on('end', async () => {
  const scenario = JSON.parse(input || '{}');
  const sent = [];
  let uuid = 0;
  let refreshCalls = 0;
  const bridge = new Bridge({
    ANOVA_PAT: 'selftest',
    HASS_URL: 'http://127.0.0.1:1',
    HASS_TOKEN: 'selftest',
    ANOVA_BRIDGE_HTTP_BIND: '192.0.2.142',
    ANOVA_BRIDGE_HA_SOURCE: '192.0.2.6',
    ANOVA_BRIDGE_COMMAND_TOKEN: 'selftest-secret',
    ANOVA_APP_REFRESH_TOKEN_FILE: '/selftest/refresh-token.json',
  }, {
    appAuthWaitMs: scenario.auth_wait_ms || 40,
    commandTimeoutMs: 100,
    stopConfirmationTimeoutMs: scenario.stop_timeout_ms || 10,
    uuid: () => `uuid-${++uuid}`,
  });
  bridge.schedulePublish = () => {};
  bridge.cookerId = 'oven-selftest';
  bridge.available = true;
  bridge.lastStateMs = Date.now();
  bridge.latest = {
    updatedTimestamp: '2026-08-23T21:00:00.000Z',
    state: {mode: 'idle', cavityOverheated: false},
    nodes: {
      timer: {mode: 'idle'}, door: {closed: true},
      heatingElements: {
        top: {failed: false}, bottom: {failed: false}, rear: {failed: false},
      },
      fan: {failed: false}, waterTank: {}, wasteWaterTank: {},
      steamGenerators: {failed: false}, temperatureProbe: {connected: false},
    },
  };
  bridge.ws = {
    readyState: 1,
    send: (body) => sent.push({transport: 'pat', frame: JSON.parse(body)}),
  };
  bridge.appAuth = scenario.telemetry_conflict
    ? {state: 'telemetry_conflict', expiresAt: 0, generation: 2}
    : {state: 'unavailable', expiresAt: 0, generation: 2};
  // Stub the credential exchange, never the refreshAppAuth boundary itself, so
  // the production single-flight wrapper stays in the path under test.
  bridge.performAppAuthRefresh = async () => {
    refreshCalls += 1;
    if (scenario.refresh === 'hang') await new Promise(() => {});
    await new Promise((resolve) => setTimeout(resolve, scenario.refresh_delay_ms || 1));
    bridge.appAuth = {
      state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600, generation: 2,
    };
    bridge.appWs = {
      readyState: 1,
      send: (body) => sent.push({transport: 'app', frame: JSON.parse(body)}),
    };
  };

  function issue(path, body = '{}') {
    return new Promise((resolve) => {
      const req = new EventEmitter();
      req.url = path;
      req.method = 'POST';
      req.headers = {
        authorization: 'Bearer selftest-secret',
        'content-type': 'application/json',
      };
      req.socket = {remoteAddress: '192.0.2.142'};
      req.resume = () => {};
      req.destroy = () => {};
      const res = {
        status: null,
        writeHead(status) { this.status = status; },
        end(payload) { resolve({status: this.status, body: JSON.parse(payload)}); },
      };
      bridge.handleCommandHttp(req, res);
      queueMicrotask(() => {
        req.emit('data', Buffer.from(body));
        req.emit('end');
      });
    });
  }

  const typedBody = JSON.stringify({
    stages: [{mode: 'dry', temperature: {value: 80, unit: 'C'}}],
  });
  const started = Date.now();
  let responses;
  if (scenario.concurrent_stop) {
    const first = issue('/v1/oven/cook/start', typedBody);
    const second = issue('/v1/oven/cook/start', typedBody);
    await new Promise((resolve) => setTimeout(resolve, 1));
    const stopStarted = Date.now();
    const stop = issue('/v1/oven/stop');
    const stopResponse = await stop;
    const stopElapsed = Date.now() - stopStarted;
    responses = {
      first: await first,
      second: await second,
      stop: stopResponse,
      stop_elapsed_ms: stopElapsed,
    };
  } else {
    responses = {command: await issue('/v1/oven/cook/start', typedBody)};
  }
  if (bridge.pendingSemantic) {
    clearTimeout(bridge.pendingSemantic.timer);
    if (bridge.pendingSemantic.ackFallbackTimer) {
      clearTimeout(bridge.pendingSemantic.ackFallbackTimer);
    }
    if (bridge.pendingSemantic.semanticFallbackTimer) {
      clearTimeout(bridge.pendingSemantic.semanticFallbackTimer);
    }
  }
  process.stdout.write(JSON.stringify({
    responses,
    refresh_calls: refreshCalls,
    sent,
    elapsed_ms: Date.now() - started,
  }));
  process.exit(0);
});
"""
    completed = subprocess.run(
        [NODE, "-e", script, str(MAIN)],
        input=json.dumps(scenario),
        text=True,
        capture_output=True,
        check=False,
        timeout=2,
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


def test_auth_gap_http_command_refreshes_and_waits_for_app_transport() -> None:
    result = auth_gap_http_scenario({"refresh_delay_ms": 5, "auth_wait_ms": 80})
    assert result["refresh_calls"] == 1
    assert result["responses"]["command"]["status"] == 202
    assert result["responses"]["command"]["body"]["state"] == "sent"
    assert [item["transport"] for item in result["sent"]] == ["app"]
    assert result["sent"][0]["frame"]["command"] == "CMD_APO_START"


def test_auth_gap_wait_exhaustion_is_bounded_and_sends_nothing() -> None:
    result = auth_gap_http_scenario({"refresh": "hang", "auth_wait_ms": 20})
    assert result["refresh_calls"] == 1
    assert result["elapsed_ms"] < 250
    assert result["responses"]["command"] == {
        "status": 409,
        "body": {
            "operation": "start",
            "state": "rejected",
            "reason": "authentication_unavailable",
            "outcome_text": "Anova Oven command: rejected (authentication unavailable)",
        },
    }
    assert result["sent"] == []


def test_telemetry_conflict_fails_closed_without_refresh() -> None:
    result = auth_gap_http_scenario({"telemetry_conflict": True})
    assert result["refresh_calls"] == 0
    assert result["responses"]["command"]["status"] == 409
    assert result["responses"]["command"]["body"]["reason"] == "authentication_unavailable"
    assert result["sent"] == []


def test_overlapping_auth_gap_commands_share_refresh_and_stop_preempts_waiters() -> None:
    result = auth_gap_http_scenario(
        {
            "concurrent_stop": True,
            "refresh_delay_ms": 50,
            "auth_wait_ms": 80,
            "stop_timeout_ms": 5,
        }
    )
    assert result["refresh_calls"] == 1
    assert result["responses"]["stop"]["status"] == 504
    assert result["responses"]["stop_elapsed_ms"] < 40
    assert result["responses"]["first"]["body"]["reason"] == "superseded_by_stop"
    assert result["responses"]["second"]["body"]["reason"] == "superseded_by_stop"
    assert [item["transport"] for item in result["sent"]] == ["pat"]
    assert result["sent"][0]["frame"]["command"] == "CMD_APO_STOP"


SAFE_IDLE_STATE = {
    "updatedTimestamp": "2026-08-23T21:00:00.000Z",
    "state": {"mode": "idle", "cavityOverheated": False},
    "nodes": {
        "timer": {"mode": "idle"},
        "door": {"closed": True},
        "heatingElements": {
            "top": {"failed": False},
            "bottom": {"failed": False},
            "rear": {"failed": False},
        },
        "fan": {"failed": False},
        "waterTank": {},
        "wasteWaterTank": {},
        "steamGenerators": {"failed": False},
        "temperatureProbe": {"connected": False},
    },
}


def app_refresh_single_flight_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    """Drive a real refresh entry point against a gated credential exchange.

    The seam is the shared ``auth.js`` module: ``refreshCredential`` is replaced
    before ``main.js`` binds it, so the Bridge's own refresh wrapper and every
    state/token/socket/timer side effect it owns stay real. ``refreshAppAuth``
    itself is never replaced - it is the boundary under test.
    """
    script = r"""
const { EventEmitter } = require('node:events');
const nodePath = require('node:path');
const mainPath = process.argv[1];
const ovenEpoch = Date.parse('2026-08-23T21:00:00.000Z');
const clockStart = performance.now();
Date.now = () => ovenEpoch + Math.floor(performance.now() - clockStart);
const auth = require(nodePath.join(nodePath.dirname(mainPath), 'auth.js'));
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (chunk) => { input += chunk; });
process.stdin.on('end', async () => {
  const scenario = JSON.parse(input || '{}');
  const logs = [];
  const realWrite = process.stdout.write.bind(process.stdout);
  process.stdout.write = (chunk) => { logs.push(String(chunk)); return true; };

  const exchanges = [];
  let releaseGate;
  const gate = new Promise((resolve) => { releaseGate = resolve; });
  auth.refreshCredential = async () => {
    const index = exchanges.length + 1;
    exchanges.push(index);
    if (index >= scenario.gate_from) await gate;
    return {
      idToken: `id-token-${index}`,
      expiresAt: Math.floor(Date.now() / 1000) +
        (index === 1 ? scenario.first_lifetime_s : 3600),
      generation: index,
    };
  };

  const sent = [];
  const appSockets = [];
  globalThis.WebSocket = class TestWebSocket {
    constructor() {
      this.readyState = 1;
      appSockets.push(this);
      queueMicrotask(() => { if (this.onopen) this.onopen(); });
    }
    send(body) { sent.push({transport: 'app', frame: JSON.parse(body)}); }
    close() { this.readyState = 3; }
  };

  const { Bridge } = require(mainPath);
  let uuid = 0;
  const bridge = new Bridge({
    ANOVA_PAT: 'selftest',
    HASS_URL: 'http://127.0.0.1:1',
    HASS_TOKEN: 'selftest',
    ANOVA_BRIDGE_HTTP_BIND: '192.0.2.142',
    ANOVA_BRIDGE_HA_SOURCE: '192.0.2.6',
    ANOVA_BRIDGE_COMMAND_TOKEN: 'selftest-secret',
    ANOVA_APP_REFRESH_TOKEN_FILE: '/selftest/refresh-token.json',
  }, {
    appAuthWaitMs: 2000,
    commandTimeoutMs: 5000,
    uuid: () => `uuid-${++uuid}`,
  });
  bridge.schedulePublish = () => {};
  bridge.cookerId = 'oven-selftest';
  bridge.latest = scenario.state;
  bridge.available = true;
  bridge.lastStateMs = Date.now();
  bridge.ws = {
    readyState: 1,
    send: (body) => sent.push({transport: 'pat', frame: JSON.parse(body)}),
  };

  function issue(path, body) {
    return new Promise((resolve) => {
      const req = new EventEmitter();
      req.url = path;
      req.method = 'POST';
      req.headers = {
        authorization: 'Bearer selftest-secret',
        'content-type': 'application/json',
      };
      req.socket = {remoteAddress: '192.0.2.142'};
      req.resume = () => {};
      req.destroy = () => {};
      const res = {
        status: null,
        writeHead(status) { this.status = status; },
        end(payload) { resolve({status: this.status, body: JSON.parse(payload)}); },
      };
      bridge.handleCommandHttp(req, res);
      queueMicrotask(() => {
        req.emit('data', Buffer.from(body));
        req.emit('end');
      });
    });
  }

  async function until(predicate) {
    const deadline = Date.now() + 5000;
    while (!predicate() && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 1));
    }
  }

  // The refresh entry the command has to share: startup calls refreshAppAuth
  // directly, scheduled lets the proactive refresh-before-expiry timer fire.
  if (scenario.entry === 'startup') {
    bridge.refreshAppAuth().catch(() => {});
  } else {
    await bridge.refreshAppAuth();
  }
  await until(() => exchanges.length >= scenario.gate_from);

  const command = issue('/v1/oven/cook/start', JSON.stringify({
    stages: [{mode: 'dry', temperature: {value: 80, unit: 'C'}}],
  }));
  await new Promise((resolve) => setTimeout(resolve, 25));
  const exchangesWhileWaiting = exchanges.length;
  releaseGate();
  const response = await command;
  await new Promise((resolve) => setTimeout(resolve, 5));

  const result = {
    response,
    exchanges: exchanges.length,
    exchanges_while_waiting: exchangesWhileWaiting,
    app_sockets: appSockets.length,
    app_auth: {state: bridge.appAuth.state, generation: bridge.appAuth.generation},
    refresh_in_flight_after: bridge.appRefreshPromise !== null,
    refresh_timer_pending: bridge.appRefreshTimer !== null,
    sent,
  };
  if (bridge.pendingSemantic) {
    clearTimeout(bridge.pendingSemantic.timer);
    clearTimeout(bridge.pendingSemantic.ackFallbackTimer);
    clearTimeout(bridge.pendingSemantic.semanticFallbackTimer);
  }
  clearTimeout(bridge.appRefreshTimer);
  clearTimeout(bridge.appReconnectTimer);
  process.stdout.write = realWrite;
  process.stdout.write(JSON.stringify(result));
  process.exit(0);
});
"""
    completed = subprocess.run(
        [NODE, "-e", script, str(MAIN)],
        input=json.dumps({"state": SAFE_IDLE_STATE, **scenario}),
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


def test_startup_refresh_and_auth_gap_command_share_one_credential_exchange() -> None:
    """Startup calls refreshAppAuth directly; an overlapping command must join it.

    The single-flight boundary used to live inside ``ensureAppCommandReady``, so
    a command arriving during the startup refresh opened a second refresh-token
    exchange, a second app socket, and a second refresh timer behind its back.
    """
    result = app_refresh_single_flight_scenario(
        {"entry": "startup", "gate_from": 1, "first_lifetime_s": 3600}
    )
    assert result["exchanges_while_waiting"] == 1, "the command must join the startup refresh"
    assert result["exchanges"] == 1
    assert result["app_sockets"] == 1, "one refresh, one app socket, no last-writer race"
    assert result["app_auth"] == {"state": "app", "generation": 1}
    assert result["refresh_in_flight_after"] is False
    assert result["refresh_timer_pending"] is True, "exactly one refresh-before-expiry timer"
    assert result["response"]["status"] == 202
    assert result["response"]["body"]["state"] == "sent"
    assert [item["transport"] for item in result["sent"]] == ["app"]
    assert result["sent"][0]["frame"]["command"] == "CMD_APO_START"


def test_scheduled_refresh_and_auth_gap_command_share_one_credential_exchange() -> None:
    """The proactive refresh timer fires; an overlapping command must join it."""
    result = app_refresh_single_flight_scenario(
        {"entry": "scheduled", "gate_from": 2, "first_lifetime_s": 120}
    )
    assert result["exchanges_while_waiting"] == 2, "the command must join the scheduled refresh"
    assert result["exchanges"] == 2, "startup exchange plus exactly one scheduled exchange"
    assert result["app_sockets"] == 2
    assert result["app_auth"] == {"state": "app", "generation": 2}
    assert result["refresh_in_flight_after"] is False
    assert result["refresh_timer_pending"] is True
    assert result["response"]["status"] == 202
    assert result["response"]["body"]["state"] == "sent"
    assert [item["transport"] for item in result["sent"]] == ["app"]
    assert result["sent"][0]["frame"]["command"] == "CMD_APO_START"


def connecting_refresh_ownership_scenario() -> dict[str, Any]:
    """Hold the replacement app socket CONNECTING after credentials return."""
    script = r"""
const nodePath = require('node:path');
const mainPath = process.argv[1];
const auth = require(nodePath.join(nodePath.dirname(mainPath), 'auth.js'));
const realWrite = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;

let exchanges = 0;
let credentialReturned = false;
auth.refreshCredential = async () => {
  exchanges += 1;
  credentialReturned = true;
  return {
    idToken: `id-token-${exchanges}`,
    expiresAt: Math.floor(Date.now() / 1000) + 3600,
    generation: exchanges,
  };
};

const sockets = [];
globalThis.WebSocket = class TestWebSocket {
  constructor() {
    this.readyState = 0;
    this.closeCalls = 0;
    sockets.push(this);
  }
  open() {
    if (this.readyState !== 0) return;
    this.readyState = 1;
    if (this.onopen) this.onopen();
  }
  send() {}
  close() {
    this.closeCalls += 1;
    this.readyState = 3;
  }
};

const { Bridge } = require(mainPath);
const bridge = new Bridge({
  ANOVA_PAT: 'selftest',
  HASS_URL: 'http://127.0.0.1:1',
  HASS_TOKEN: 'selftest',
  ANOVA_BRIDGE_HTTP_BIND: '192.0.2.142',
  ANOVA_BRIDGE_HA_SOURCE: '192.0.2.6',
  ANOVA_BRIDGE_COMMAND_TOKEN: 'selftest-secret',
  ANOVA_APP_REFRESH_TOKEN_FILE: '/selftest/refresh-token.json',
}, {appAuthWaitMs: 2000});
bridge.schedulePublish = () => {};

const until = async (predicate) => {
  const deadline = Date.now() + 1000;
  while (!predicate() && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 1));
  }
  if (!predicate()) throw new Error('scenario_setup_timeout');
};

(async () => {
  let startupSettled = false;
  let demandSettled = false;
  const startup = bridge.refreshAppAuth().then(() => { startupSettled = true; });
  await until(() => credentialReturned && sockets.length === 1);
  await new Promise((resolve) => setImmediate(resolve));

  const ownedWhileConnecting = bridge.appRefreshPromise !== null;
  const startupSettledWhileConnecting = startupSettled;
  const demand = bridge.ensureAppCommandReady().then(() => { demandSettled = true; });
  await new Promise((resolve) => setImmediate(resolve));
  const exchangesWhileConnecting = exchanges;
  const demandSettledWhileConnecting = demandSettled;

  for (const socket of sockets) socket.open();
  await Promise.all([startup, demand]);
  await new Promise((resolve) => setImmediate(resolve));

  const proactiveTimerBeforeCleanup = bridge.appRefreshTimer !== null;
  clearTimeout(bridge.appRefreshTimer);
  bridge.appRefreshTimer = null;
  clearTimeout(bridge.appReconnectTimer);
  bridge.appReconnectTimer = null;
  const result = {
    exchanges,
    exchanges_while_connecting: exchangesWhileConnecting,
    socket_count: sockets.length,
    socket_winner: sockets.indexOf(bridge.appWs),
    socket_close_calls: sockets.map((socket) => socket.closeCalls),
    owned_while_connecting: ownedWhileConnecting,
    startup_settled_while_connecting: startupSettledWhileConnecting,
    demand_settled_while_connecting: demandSettledWhileConnecting,
    command_ready_after_open: bridge.appCommandReady(),
    callers_settled_after_open: startupSettled && demandSettled,
    refresh_in_flight_after: bridge.appRefreshPromise !== null,
    proactive_timer_before_cleanup: proactiveTimerBeforeCleanup,
    refresh_timer_after_cleanup: bridge.appRefreshTimer !== null,
    reconnect_timer_after_cleanup: bridge.appReconnectTimer !== null,
  };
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


def test_refresh_ownership_extends_through_connecting_socket_readiness() -> None:
    result = connecting_refresh_ownership_scenario()
    assert result["owned_while_connecting"] is True
    assert result["startup_settled_while_connecting"] is False
    assert result["demand_settled_while_connecting"] is False
    assert result["exchanges_while_connecting"] == 1
    assert result["exchanges"] == 1
    assert result["socket_count"] == 1
    assert result["socket_winner"] == 0
    assert result["socket_close_calls"] == [0]
    assert result["command_ready_after_open"] is True
    assert result["callers_settled_after_open"] is True
    assert result["refresh_in_flight_after"] is False
    assert result["proactive_timer_before_cleanup"] is True
    assert result["refresh_timer_after_cleanup"] is False
    assert result["reconnect_timer_after_cleanup"] is False


def terminal_failure_demand_recovery_scenario() -> dict[str, Any]:
    """Fail one owned socket, recover on demand, then cross the old deadline."""
    script = r"""
const nodePath = require('node:path');
const mainPath = process.argv[1];
const auth = require(nodePath.join(nodePath.dirname(mainPath), 'auth.js'));
const realWrite = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;

const realSetTimeout = globalThis.setTimeout;
const realClearTimeout = globalThis.clearTimeout;
const reconnectTimers = [];
globalThis.setTimeout = (callback, delay, ...args) => {
  if (delay !== 5000) return realSetTimeout(callback, delay, ...args);
  const timer = {callback, cleared: false, fired: false, unref() {}};
  reconnectTimers.push(timer);
  return timer;
};
globalThis.clearTimeout = (timer) => {
  if (reconnectTimers.includes(timer)) {
    timer.cleared = true;
    return;
  }
  return realClearTimeout(timer);
};
const advancePastReconnectDeadline = () => {
  for (const timer of reconnectTimers) {
    if (timer.cleared || timer.fired) continue;
    timer.fired = true;
    timer.callback();
  }
};

let exchanges = 0;
auth.refreshCredential = async () => {
  exchanges += 1;
  return {
    idToken: `id-token-${exchanges}`,
    expiresAt: Math.floor(Date.now() / 1000) + 3600,
    generation: exchanges,
  };
};

const sockets = [];
globalThis.WebSocket = class TestWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.closeCalls = 0;
    sockets.push(this);
  }
  open() {
    if (this.readyState !== 0) return;
    this.readyState = 1;
    if (this.onopen) this.onopen();
  }
  fail() {
    if (this.readyState === 3) return;
    this.readyState = 3;
    if (this.onclose) this.onclose();
  }
  send() {}
  close() {
    this.closeCalls += 1;
    this.readyState = 3;
  }
};

const { Bridge } = require(mainPath);
const bridge = new Bridge({
  ANOVA_PAT: 'selftest',
  HASS_URL: 'http://127.0.0.1:1',
  HASS_TOKEN: 'selftest',
  ANOVA_BRIDGE_HTTP_BIND: '192.0.2.142',
  ANOVA_BRIDGE_HA_SOURCE: '192.0.2.6',
  ANOVA_BRIDGE_COMMAND_TOKEN: 'selftest-secret',
  ANOVA_APP_REFRESH_TOKEN_FILE: '/selftest/refresh-token.json',
}, {appAuthWaitMs: 2000});
bridge.schedulePublish = () => {};

const until = async (predicate) => {
  const deadline = Date.now() + 1000;
  while (!predicate() && Date.now() < deadline) {
    await new Promise((resolve) => realSetTimeout(resolve, 1));
  }
  if (!predicate()) throw new Error('scenario_setup_timeout');
};

(async () => {
  let firstSettled = false;
  let demandSettled = false;
  const first = bridge.refreshAppAuth().then(() => { firstSettled = true; });
  await until(() => sockets.length === 1);
  sockets[0].fail();
  await first;
  const staleReconnectTimer = bridge.appReconnectTimer;

  const demand = bridge.ensureAppCommandReady().then(() => { demandSettled = true; });
  await until(() => sockets.length === 2);
  sockets[1].open();
  await demand;
  const healthyWinner = bridge.appWs;
  const afterRecovery = {
    exchanges,
    socket_count: sockets.length,
    winner: sockets.indexOf(healthyWinner),
    command_ready: bridge.appCommandReady(),
    callers_settled: firstSettled && demandSettled,
    reconnect_timer_pending: bridge.appReconnectTimer !== null,
    stale_timer_cleared: staleReconnectTimer && staleReconnectTimer.cleared,
  };

  advancePastReconnectDeadline();
  await new Promise((resolve) => setImmediate(resolve));
  const afterOldDeadline = {
    exchanges,
    socket_count: sockets.length,
    winner_unchanged: bridge.appWs === healthyWinner,
    socket_close_calls: sockets.map((socket) => socket.closeCalls),
    reconnect_timer_pending: bridge.appReconnectTimer !== null,
    stale_timer_fired: staleReconnectTimer && staleReconnectTimer.fired,
  };

  healthyWinner.fail();
  const afterGenuineFailure = {
    reconnect_timer_pending: bridge.appReconnectTimer !== null,
    active_reconnect_timers:
      reconnectTimers.filter((timer) => !timer.cleared && !timer.fired).length,
  };

  clearTimeout(bridge.appRefreshTimer);
  bridge.appRefreshTimer = null;
  clearTimeout(bridge.appReconnectTimer);
  bridge.appReconnectTimer = null;
  const result = {
    after_recovery: afterRecovery,
    after_old_deadline: afterOldDeadline,
    after_genuine_failure: afterGenuineFailure,
  };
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


def test_demand_recovery_cancels_failed_sockets_obsolete_reconnect_timer() -> None:
    result = terminal_failure_demand_recovery_scenario()
    assert result["after_recovery"] == {
        "exchanges": 2,
        "socket_count": 2,
        "winner": 1,
        "command_ready": True,
        "callers_settled": True,
        "reconnect_timer_pending": False,
        "stale_timer_cleared": True,
    }
    assert result["after_old_deadline"] == {
        "exchanges": 2,
        "socket_count": 2,
        "winner_unchanged": True,
        "socket_close_calls": [1, 0],
        "reconnect_timer_pending": False,
        "stale_timer_fired": False,
    }
    assert result["after_genuine_failure"] == {
        "reconnect_timer_pending": True,
        "active_reconnect_timers": 1,
    }


def telemetry_conflict_during_refresh_scenario() -> dict[str, Any]:
    """Inject conflicting telemetry while the real refresh awaits credentials."""
    script = r"""
const nodePath = require('node:path');
const mainPath = process.argv[1];
const auth = require(nodePath.join(nodePath.dirname(mainPath), 'auth.js'));
const realWrite = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;

let releaseCredential;
let refreshStarted = false;
const credentialGate = new Promise((resolve) => { releaseCredential = resolve; });
auth.refreshCredential = async () => {
  refreshStarted = true;
  await credentialGate;
  return {
    idToken: 'id-token-conflicted',
    expiresAt: Math.floor(Date.now() / 1000) + 3600,
    generation: 7,
  };
};

const sockets = [];
const sent = [];
globalThis.WebSocket = class TestWebSocket {
  constructor() {
    this.readyState = 0;
    sockets.push(this);
    queueMicrotask(() => {
      this.readyState = 1;
      if (this.onopen) this.onopen();
    });
  }
  send(body) { sent.push(JSON.parse(body)); }
  close() { this.readyState = 3; }
};

const { Bridge } = require(mainPath);
const bridge = new Bridge({
  ANOVA_PAT: 'selftest',
  HASS_URL: 'http://127.0.0.1:1',
  HASS_TOKEN: 'selftest',
  ANOVA_BRIDGE_HTTP_BIND: '192.0.2.142',
  ANOVA_BRIDGE_HA_SOURCE: '192.0.2.6',
  ANOVA_BRIDGE_COMMAND_TOKEN: 'selftest-secret',
  ANOVA_APP_REFRESH_TOKEN_FILE: '/selftest/refresh-token.json',
}, {uuid: () => 'uuid-conflict', appAuthWaitMs: 100});
bridge.schedulePublish = () => {};
bridge.cookerId = 'oven-selftest';

const safeState = {
  updatedTimestamp: '2026-08-23T21:00:00.000Z',
  state: {mode: 'idle', cavityOverheated: false},
  nodes: {
    timer: {mode: 'idle'}, door: {closed: true},
    heatingElements: {
      top: {failed: false}, bottom: {failed: false}, rear: {failed: false},
    },
    fan: {failed: false}, waterTank: {}, wasteWaterTank: {},
    steamGenerators: {failed: false}, temperatureProbe: {connected: false},
  },
};
const frame = (state) => JSON.stringify({
  command: 'EVENT_APO_STATE',
  payload: {cookerId: 'oven-selftest', type: 'oven_v2', state},
});
const until = async (predicate) => {
  const deadline = Date.now() + 1000;
  while (!predicate() && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 1));
  }
  if (!predicate()) throw new Error('scenario_setup_timeout');
};

(async () => {
  const refresh = bridge.refreshAppAuth();
  await until(() => refreshStarted);
  bridge.handleFrame(frame(safeState), 'pat');
  const conflictingState = JSON.parse(JSON.stringify(safeState));
  conflictingState.state.mode = 'cook';
  bridge.handleFrame(frame(conflictingState), 'app');
  const stateDuringRefresh = bridge.appAuth.state;

  releaseCredential();
  await refresh;
  const command = await bridge.requestSemantic({
    operation: 'start',
    cook: {stages: [{mode: 'dry', temperature: {value: 80, unit: 'C'}}]},
    wait: false,
  });

  const refreshTimerBeforeCleanup = bridge.appRefreshTimer !== null;
  if (bridge.pendingSemantic) {
    clearTimeout(bridge.pendingSemantic.timer);
    clearTimeout(bridge.pendingSemantic.ackFallbackTimer);
    clearTimeout(bridge.pendingSemantic.semanticFallbackTimer);
  }
  clearTimeout(bridge.appRefreshTimer);
  bridge.appRefreshTimer = null;
  clearTimeout(bridge.appReconnectTimer);
  bridge.appReconnectTimer = null;
  const result = {
    state_during_refresh: stateDuringRefresh,
    state_after_refresh: bridge.appAuth.state,
    command_ready_after_refresh: bridge.appCommandReady(),
    command,
    sent,
    socket_count: sockets.length,
    refresh_in_flight_after: bridge.appRefreshPromise !== null,
    refresh_timer_before_cleanup: refreshTimerBeforeCleanup,
    refresh_timer_after_cleanup: bridge.appRefreshTimer !== null,
    reconnect_timer_after_cleanup: bridge.appReconnectTimer !== null,
  };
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


def test_telemetry_conflict_remains_authoritative_during_refresh() -> None:
    result = telemetry_conflict_during_refresh_scenario()
    assert result["state_during_refresh"] == "telemetry_conflict"
    assert result["state_after_refresh"] == "telemetry_conflict"
    assert result["command_ready_after_refresh"] is False
    assert result["command"]["state"] == "rejected"
    assert result["command"]["reason"] == "device_state_unavailable"
    assert result["sent"] == []
    assert result["socket_count"] == 0
    assert result["refresh_in_flight_after"] is False
    assert result["refresh_timer_before_cleanup"] is False
    assert result["refresh_timer_after_cleanup"] is False
    assert result["reconnect_timer_after_cleanup"] is False


def confirmed_stop_state(timestamp: str = "2026-08-23T21:00:01.000Z") -> dict[str, Any]:
    state = cast(dict[str, Any], json.loads(json.dumps(OVEN_STATE)))
    state["updatedTimestamp"] = timestamp
    state["state"]["mode"] = "idle"
    state["nodes"]["timer"] = {"mode": "idle"}
    return state


def test_stop_frame_acknowledgement_and_fresh_state_confirmation() -> None:
    request_id = "123e4567-e89b-42d3-a456-426614174000"
    outcome = command_selftest(
        {
            "kind": "flow",
            # The device runs 4.5 s ahead. Its 21:00:01 sample arrives 1 s after send.
            "clock": "2026-08-23T20:59:55.500Z",
            "frameDelaysMs": [100, 900],
            "frames": [
                {"command": "RESPONSE", "requestId": request_id, "status": "ok"},
                {
                    "command": "EVENT_APO_STATE",
                    "payload": {
                        "cookerId": "oven-selftest",
                        "type": "oven_v2",
                        "state": confirmed_stop_state(),
                    },
                },
            ],
        }
    )
    assert outcome["sent"] == [
        {
            "command": "CMD_APO_STOP",
            "requestId": request_id,
            "payload": {"id": "oven-selftest", "type": "CMD_APO_STOP"},
        }
    ]
    assert outcome["outcome"]["state"] == "confirmed"
    assert outcome["outcome"]["reason"] == "fresh_idle_zero_power"


def test_ack_alone_is_unknown_and_stop_coalesces_after_synthetic_start_unknown() -> None:
    request_id = "123e4567-e89b-42d3-a456-426614174000"
    outcome = command_selftest(
        {
            "kind": "flow",
            "syntheticStartOutcomeUnknown": True,
            "coalesce": True,
            "frames": [{"command": "RESPONSE", "requestId": request_id, "status": "ok"}],
        }
    )
    assert len(outcome["sent"]) == 1
    assert outcome["outcome"]["state"] == "outcome_unknown"
    assert outcome["coalescedOutcome"] == outcome["outcome"]
    assert outcome["startInhibited"] is True


def test_missing_timestamp_after_synthetic_start_unknown_still_sends_one_stop() -> None:
    request_id = "123e4567-e89b-42d3-a456-426614174000"
    outcome = command_selftest(
        {
            "kind": "flow",
            "syntheticStartOutcomeUnknown": True,
            "preState": {},
            "frames": [{"command": "RESPONSE", "requestId": request_id, "status": "ok"}],
        }
    )
    assert outcome["sent"] == [
        {
            "command": "CMD_APO_STOP",
            "requestId": request_id,
            "payload": {"id": "oven-selftest", "type": "CMD_APO_STOP"},
        }
    ]
    assert outcome["outcome"]["state"] == "outcome_unknown"
    assert outcome["outcome"]["reason"] == "confirmation_timeout"
    assert outcome["startInhibited"] is True


def test_untrustworthy_baseline_and_one_idle_frame_cannot_falsely_confirm() -> None:
    outcome = command_selftest(
        {
            "kind": "flow",
            "preState": {"updatedTimestamp": "not-a-device-time"},
            # The sole frame is credible in time but can only establish a baseline.
            "clock": "2026-08-23T20:59:55.000Z",
            "frameDelaysMs": [6000],
            "frames": [
                {
                    "command": "EVENT_APO_STATE",
                    "payload": {
                        "cookerId": "oven-selftest",
                        "type": "oven_v2",
                        "state": confirmed_stop_state(),
                    },
                }
            ],
        }
    )
    assert len(outcome["sent"]) == 1
    assert outcome["outcome"]["state"] == "outcome_unknown"
    assert outcome["outcome"]["reason"] == "confirmation_timeout"


def test_missing_baseline_confirms_only_after_two_increasing_post_command_frames() -> None:
    first = "2026-08-23T21:00:01.000Z"
    second = "2026-08-23T21:00:02.000Z"
    outcome = command_selftest(
        {
            "kind": "flow",
            "clock": "2026-08-23T20:59:55.000Z",
            "frameDelaysMs": [6000, 1000],
            "preState": {},
            "frames": [
                {
                    "command": "EVENT_APO_STATE",
                    "payload": {
                        "cookerId": "oven-selftest",
                        "type": "oven_v2",
                        "state": confirmed_stop_state(first),
                    },
                },
                {
                    "command": "EVENT_APO_STATE",
                    "payload": {
                        "cookerId": "oven-selftest",
                        "type": "oven_v2",
                        "state": confirmed_stop_state(second),
                    },
                },
            ],
        }
    )
    assert len(outcome["sent"]) == 1
    assert outcome["outcome"]["state"] == "confirmed"
    assert outcome["outcome"]["reason"] == "fresh_idle_zero_power"


def test_reconnect_clock_regression_rebases_only_after_monotonic_progress() -> None:
    first = "2026-08-23T20:00:01.000Z"
    second = "2026-08-23T20:00:02.000Z"
    outcome = command_selftest(
        {
            "kind": "flow",
            "clock": "2026-08-23T19:59:55.000Z",
            "frameDelaysMs": [6000, 1000],
            "preState": {},
            "lifetimeDeviceTimestamp": "2026-08-23T21:00:00.000Z",
            "beginTimestampEpoch": True,
            "frames": [
                {
                    "command": "EVENT_APO_STATE",
                    "payload": {
                        "cookerId": "oven-selftest",
                        "type": "oven_v2",
                        "state": confirmed_stop_state(first),
                    },
                },
                {
                    "command": "EVENT_APO_STATE",
                    "payload": {
                        "cookerId": "oven-selftest",
                        "type": "oven_v2",
                        "state": confirmed_stop_state(second),
                    },
                },
            ],
        }
    )
    assert len(outcome["sent"]) == 1
    assert outcome["outcome"]["state"] == "confirmed"
    assert outcome["acceptedStates"] == 1
    assert outcome["latestDeviceTimestamp"] == second


def test_stale_timestamp_does_not_suppress_stop_transmission() -> None:
    outcome = command_selftest(
        {
            "kind": "flow",
            "preState": {"updatedTimestamp": "2020-01-01T00:00:00.000Z"},
            "frames": [],
        }
    )
    assert len(outcome["sent"]) == 1
    assert outcome["stopAvailable"] is True
    assert outcome["outcome"]["state"] == "outcome_unknown"


@pytest.mark.parametrize("unavailable", ["socket", "identity"])
def test_stop_rejects_without_send_when_transport_eligibility_is_missing(
    unavailable: str,
) -> None:
    scenario: dict[str, Any] = {"kind": "flow", "frames": []}
    scenario["socketOpen" if unavailable == "socket" else "cookerIdentity"] = False
    outcome = command_selftest(scenario)
    assert outcome["sent"] == []
    assert outcome["stopAvailable"] is False
    assert outcome["outcome"]["state"] == "rejected"
    assert outcome["outcome"]["reason"] == "transport_unavailable"


def test_stop_confirmation_requires_new_timestamp_idle_timer_and_zero_power() -> None:
    pre = "2026-08-23T21:00:00.000Z"
    assert (
        command_selftest({"kind": "confirm", "preTimestamp": pre, "state": confirmed_stop_state()})[
            "confirmed"
        ]
        is True
    )
    assert (
        command_selftest(
            {"kind": "confirm", "preTimestamp": pre, "state": confirmed_stop_state(pre)}
        )["confirmed"]
        is False
    )
    logical_on_zero_watts = confirmed_stop_state()
    logical_on_zero_watts["nodes"]["heatingElements"]["rear"]["on"] = True
    assert (
        command_selftest({"kind": "confirm", "preTimestamp": pre, "state": logical_on_zero_watts})[
            "confirmed"
        ]
        is True
    )
    powered = confirmed_stop_state()
    powered["nodes"]["heatingElements"]["rear"]["watts"] = 15
    assert (
        command_selftest({"kind": "confirm", "preTimestamp": pre, "state": powered})["confirmed"]
        is False
    )
    no_timer = confirmed_stop_state()
    del no_timer["nodes"]["timer"]
    assert (
        command_selftest({"kind": "confirm", "preTimestamp": pre, "state": no_timer})["confirmed"]
        is False
    )


# ------------------------------------------------------ reconnect recovery ---


def reconnect_selftest(scenario: dict[str, Any]) -> dict[str, Any]:
    result = subprocess.run(
        [NODE, str(BRIDGE), "--reconnect-selftest"],
        input=json.dumps(scenario),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def test_a_wedged_socket_is_thrown_away_and_a_reconnect_is_scheduled() -> None:
    """The 2026-08-13 outage: nine days offline, no retry, no alert, no restart.

    A network flap left the socket half open - readyState OPEN, no frames, and
    ``onclose`` never fired. Reconnection only ever ran from ``onclose``, and the
    supervisor's staleness branch was gated on ``available``, which had already
    gone false. Nothing could make progress, and ``Restart=on-failure`` never
    fired because the process was perfectly healthy.
    """
    result = reconnect_selftest({"socket": "wedged", "silent_ms": 600000})
    assert result["socket_after"] is None, "the dead socket must not be retained"
    assert result["close_calls"] == 1
    assert result["terminate_calls"] == 1, "close() alone can hang forever on a half-open socket"
    assert result["reconnect_pending"] is True
    assert result["forced_reconnects"] == 1
    assert result["available_after"] is False


def test_a_healthy_socket_is_left_alone() -> None:
    result = reconnect_selftest({"socket": "wedged", "silent_ms": 0})
    assert result["socket_after"] == "present"
    assert result["close_calls"] == 0
    assert result["forced_reconnects"] == 0
    assert result["reconnect_pending"] is False


def test_no_socket_and_no_pending_reconnect_is_repaired_on_the_next_pass() -> None:
    """The state the bridge must never be able to sit in, whatever the cause."""
    result = reconnect_selftest({"socket": "none"})
    assert result["reconnect_pending"] is True
    assert result["attempts"] == 1


def test_reconnection_retries_without_bound_and_never_schedules_two_at_once() -> None:
    rounds = 40
    result = reconnect_selftest({"socket": "none", "drain": True, "rounds": rounds})
    assert result["connects"] == list(range(1, rounds + 1)), "one attempt per scheduled reconnect"
    assert result["attempts"] == rounds


def test_the_backoff_between_attempts_stays_capped_however_long_the_outage_runs() -> None:
    delays = reconnect_selftest({"socket": "wedged", "silent_ms": 0})["backoff_ms"]
    assert delays[0] == 1000
    assert max(delays) == 60000
    assert delays[-1] == 60000, "attempt 500 waits a minute, not a century"


def test_a_long_outage_is_reported_at_error_and_not_repeated_every_pass() -> None:
    result = reconnect_selftest(
        {"socket": "wedged", "silent_ms": 0, "telemetry_age_ms": 3600000, "passes": 3}
    )
    assert len(result["alerts"]) == 1, "one ERROR per alert window, not one per supervision tick"
    assert "no oven telemetry for 60 minutes" in result["alerts"][0]


def test_a_stopping_bridge_schedules_nothing() -> None:
    result = reconnect_selftest({"socket": "none", "stopping": True})
    assert result["reconnect_pending"] is False
    assert result["attempts"] == 0


def test_bridge_scrubs_query_strings_and_never_logs_secrets() -> None:
    source = MAIN.read_text(encoding="utf-8")
    assert "function scrub(" in source
    assert "token=<redacted>" in source
    # Secret material is only ever read from the environment, never emitted.
    assert "log('INFO', `token" not in source
    for name in ("ANOVA_PAT", "HASS_TOKEN"):
        for line in source.splitlines():
            if name in line and "log(" in line:
                pytest.fail(f"{name} appears on a logging line: {line.strip()}")




def test_source_exposes_only_fixed_semantic_operations_and_retains_no_raw_machinery() -> None:
    forbidden = (
        "CMD_APO_SET_LAMP",
        "START_REQUEST",
        "ANOVA_BRIDGE_RAW_CAPTURE",
        "raw-frames.jsonl",
        "/command/",
        "/v1/oven/generic",
        "/v1/oven/raw",
    )
    for artifact in (BRIDGE, MAIN, UNIT):
        text = artifact.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, (
                f"{artifact.name} retains forbidden command/capture token {token}"
            )

    source = MAIN.read_text(encoding="utf-8")
    assert "const CMD_STOP = 'CMD_APO_STOP';" in source
    assert "'/v1/oven/stop'" in source
    assert source.count("this.ws.send(") == 1
    assert "http.createServer" in source
    assert "validateSemanticRequest" in source
    assert "crypto.timingSafeEqual" in source
    assert "this.startSupervision();" in source
    assert "this.connect();" in source
    assert "Object.keys(ENTITY_IDS)" in source






