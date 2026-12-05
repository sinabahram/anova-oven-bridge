"""Changing the cavity temperature of a running cook without stopping it.

Verified on the appliance on 2026-12-05: CMD_APO_SET_TEMPERATURE_BULBS is applied
to the active stage within about a second and keeps the cook and its ids.
Fixture transports only; never the real bridge.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
LOCAL = REPO
MAIN = LOCAL / "lib/main.js"
OPERATIONS = LOCAL / "lib/operations.js"
HTTP = LOCAL / "lib/http.js"
CLI = LOCAL / "bin/anova-oven-control"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")

ROUTE = "/v1/oven/cook/temperature"
COMMAND = "CMD_APO_SET_TEMPERATURE_BULBS"
F350 = (350 - 32) * 5 / 9


def node(script: str, *args: str) -> dict[str, Any]:
    completed = subprocess.run(
        [NODE, "-e", script, *args], text=True, capture_output=True, check=False, timeout=20
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


# ---------------------------------------------------------------- the route


def validate(body: str) -> dict[str, Any]:
    script = r"""
const httpContract = require(process.argv[1]);
process.stdout.write(JSON.stringify(httpContract.validateRequest({source: '192.0.2.6',
  path: '/v1/oven/cook/temperature', method: 'POST', authorization: 'Bearer fixed',
  contentType: 'application/json', body: process.argv[2]}, {source: '192.0.2.6', token: 'fixed'})));
"""
    return node(script, str(HTTP), body)


def test_temperature_route_normalizes_to_celsius() -> None:
    accepted = validate('{"temperature":{"value":350,"unit":"F"}}')
    assert accepted["status"] == 200
    assert accepted["operation"] == "set-temperature"
    assert accepted["wait"] is False
    assert accepted["temperature"] == {"celsius": pytest.approx(F350)}
    assert validate('{"temperature":{"value":180,"unit":"C"}}')["temperature"] == {"celsius": 180}


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("{}", "temperature_invalid"),
        ('{"temperature":{"value":350,"unit":"K"}}', "temperature_invalid"),
        ('{"temperature":{"value":"350","unit":"F"}}', "temperature_invalid"),
        ('{"temperature":{"value":350,"unit":"F"},"fan":0}', "temperature_invalid"),
        ('{"temperature":{"value":600,"unit":"F"}}', "temperature_out_of_range"),
        ('{"temperature":{"value":20,"unit":"C"}}', "temperature_out_of_range"),
    ],
)
def test_temperature_route_rejects_anything_else(body: str, reason: str) -> None:
    assert validate(body) == {"status": 400, "reason": reason}


# -------------------------------------------------------------- the arbiter


def cook_state(second: int, celsius: float, **stage: Any) -> dict[str, Any]:
    action: dict[str, Any] = {
        "temperatureBulbs": {"mode": "dry", "dry": {"setpoint": {"celsius": celsius}}},
        **stage.get("do", {}),
    }
    encoded = {
        "id": "stage-1",
        "do": action,
        "exit": stage.get("exit", {"conditions": {"and": {}}}),
    }
    return {
        "updatedTimestamp": f"2026-12-05T15:00:{second:02d}.000Z",
        "state": {"mode": "cook"},
        "nodes": {"timer": {"mode": "idle"}, "door": {"closed": True}},
        "cook": {
            "cookId": "cook-1",
            "activeStageIndex": 0,
            "activeStageId": "stage-1",
            "activeStageMode": "running",
            "stages": [encoded],
        },
    }


def arbiter_scenario(states: list[dict[str, Any]], celsius: float, **spec: Any) -> dict[str, Any]:
    """The first state is the baseline; the rest arrive after the request."""
    script = r"""
const { CommandArbiter } = require(process.argv[1]);
const spec = JSON.parse(process.argv[2]);
const sent = [];
let uuid = 0;
const arbiter = new CommandArbiter({uuid: () => `id-${++uuid}`, now: () => 1000});
const socket = () => ({readyState: 1, send: (body) => sent.push(JSON.parse(body))});
arbiter.setTransport('app', socket());
arbiter.setTransport('pat', socket());
arbiter.setIdentity('oven-test');
arbiter.setAppAuth({state: 'app', expiresAt: 5000});
arbiter.acceptState(spec.states[0]);
const first = arbiter.setTemperature({celsius: spec.celsius});
for (const state of spec.states.slice(1)) arbiter.acceptState(state);
if (spec.expire) arbiter.expireCurrent();
process.stdout.write(JSON.stringify({first, sent, record: arbiter.view(arbiter.result),
  inhibited: arbiter.startInhibited}));
"""
    return node(script, str(OPERATIONS), json.dumps({"states": states, "celsius": celsius, **spec}))


def test_setpoint_change_is_confirmed_by_the_active_stage() -> None:
    result = arbiter_scenario([cook_state(0, 165.55556), cook_state(1, 176.66667)], F350)
    assert result["first"]["state"] == "sent"
    assert result["sent"] == [
        {
            "command": COMMAND,
            "requestId": result["first"]["operation_id"],
            "payload": {
                "id": "oven-test",
                "type": COMMAND,
                "payload": {"mode": "dry", "dry": {"setpoint": {"celsius": F350}}},
            },
        }
    ]
    assert result["record"]["operation"] == "set-temperature"
    assert result["record"]["state"] == "confirmed"
    assert result["record"]["reason"] == "fresh_setpoint_match"


def test_unchanged_setpoint_times_out_unknown_without_inhibiting_start() -> None:
    result = arbiter_scenario(
        [cook_state(0, 165.55556), cook_state(1, 165.55556)], F350, expire=True
    )
    assert result["record"]["state"] == "outcome_unknown"
    assert result["record"]["diagnostics"]["mismatch_paths"] == [
        "cook.stages.do.temperatureBulbs.setpoint.celsius"
    ]
    assert result["inhibited"] is False


def test_another_cook_does_not_confirm_the_change() -> None:
    other = cook_state(1, 176.66667)
    other["cook"]["cookId"] = "cook-2"
    result = arbiter_scenario([cook_state(0, 165.55556), other], F350)
    assert result["record"]["state"] == "sent"
    assert result["record"]["diagnostics"]["mismatch_paths"] == ["cook.cookId"]


TEMPERATURE_EXIT = {
    "conditions": {"and": {"nodes.temperatureBulbs.dry.current.celsius": {">=": 165.55556}}}
}


@pytest.mark.parametrize(
    ("baseline", "celsius", "reason"),
    [
        (cook_state(0, 165.55556), 251.0, "temperature_out_of_range"),
        (cook_state(0, 165.55556), 24.0, "temperature_out_of_range"),
        (
            cook_state(0, 165.55556, do={"temperatureProbe": {"setpoint": {"celsius": 60}}}),
            55.0,
            "probe_target_invalid",
        ),
    ],
)
def test_change_is_refused_before_dispatch(
    baseline: dict[str, Any], celsius: float, reason: str
) -> None:
    result = arbiter_scenario([baseline], celsius)
    assert result["first"] == {"state": "rejected", "reason": reason}
    assert result["sent"] == []


@pytest.mark.parametrize(
    "baseline",
    [
        cook_state(0, 165.55556, exit=TEMPERATURE_EXIT),
        cook_state(0, 165.55556, do={"timer": {"initial": 600, "entry": TEMPERATURE_EXIT}}),
    ],
)
def test_stage_with_a_temperature_threshold_is_rewritten_with_it(baseline: dict[str, Any]) -> None:
    # Measured 2026-12-05: with only the setpoint changed, a timer waiting on the old
    # temperature never started once the target was lowered below it.
    baseline["cook"]["stages"][0]["do"]["type"] = "cook"
    result = arbiter_scenario([baseline], 180.0)
    assert result["first"]["state"] == "sent"
    [frame] = result["sent"]
    assert frame["command"] == "CMD_APO_UPDATE_COOK_STAGES"
    stage = frame["payload"]["payload"]["stages"][0]
    assert stage["do"]["temperatureBulbs"]["dry"]["setpoint"]["celsius"] == 180.0
    key = "nodes.temperatureBulbs.dry.current.celsius"
    holders = [stage["exit"], stage["do"].get("timer", {}).get("entry")]
    rewritten = [
        holder["conditions"]["and"][key]
        for holder in holders
        if holder and key in holder["conditions"]["and"]
    ]
    assert rewritten == [{">=": 180.0}]
    assert result["record"]["operation"] == "set-temperature"


def test_change_needs_a_running_cook() -> None:
    idle = {
        "updatedTimestamp": "2026-12-05T15:00:00.000Z",
        "state": {"mode": "idle"},
        "nodes": {"timer": {"mode": "idle"}, "door": {"closed": True}},
    }
    result = arbiter_scenario([idle], 180.0)
    assert result["first"] == {"state": "rejected", "reason": "cook_not_active"}
    assert result["sent"] == []


# --------------------------------------------------------------- the bridge


def test_bridge_refreshes_a_stale_cook_then_sends_the_change() -> None:
    script = r"""
const { Bridge } = require(process.argv[1]);
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;
(async () => {
  const bridge = new Bridge({ANOVA_PAT: 'synthetic', HASS_TOKEN: 'synthetic'},
    {commandTimeoutMs: 250, refreshWaitMs: 400, refreshSecondLaneMs: 120});
  bridge.schedulePublish = () => {};
  bridge.writeStatusFile = () => {};
  bridge.cookerId = 'synthetic-oven';
  bridge.appAuth = {state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600};
  const sent = [];
  let tick = 0;
  const ingest = (celsius, ids) => {
    tick += 1;
    const stage = {id: 'stage-1', exit: {conditions: {and: {}}},
      do: {temperatureBulbs: {mode: 'dry', dry: {setpoint: {celsius}}}}};
    bridge.handleFrame(JSON.stringify({command: 'EVENT_APO_STATE', payload: {
      cookerId: bridge.cookerId, type: 'oven_v2', state: {
        updatedTimestamp: new Date(Date.now() - 2000 + tick).toISOString(),
        state: {mode: 'cook', temperatureUnit: 'F', processedCommandIds: ids},
        nodes: {timer: {mode: 'idle'}, door: {closed: true}},
        cook: {cookId: 'cook-1', activeStageIndex: 0, activeStageId: 'stage-1',
          activeStageMode: 'running', stages: [stage]}}}}), 'app');
  };
  // The fixture oven answers a report request with a fresh sample and applies
  // a setpoint change to the active stage, as the appliance does.
  const socket = (lane) => ({readyState: 1, send: (body) => {
    const frame = JSON.parse(body);
    sent.push([lane, frame.command]);
    const applied = frame.command === 'CMD_APO_SET_TEMPERATURE_BULBS'
      ? frame.payload.payload.dry.setpoint.celsius : 165.55556;
    setTimeout(() => ingest(applied, [frame.requestId]), 5);
  }});
  bridge.ws = socket('pat');
  bridge.appWs = socket('app');
  ingest(165.55556, []);
  bridge.lastStateMs = Date.now() - 130000;
  const result = await bridge.requestSemantic({operation: 'set-temperature',
    temperature: {celsius: 176.66666666666666}, wait: true});
  write(JSON.stringify({result, sent, record: bridge.arbiter.view(bridge.arbiter.result)}));
  process.exit(0);
})();
"""
    result = node(script, str(MAIN))
    assert result["sent"] == [["app", "CMD_APO_SET_TEMPERATURE_UNIT"], ["app", COMMAND]]
    assert result["result"]["state"] == "confirmed"
    assert result["result"]["reason"] == "fresh_setpoint_match"
    assert result["record"]["diagnostics"]["device_processed"] is True


# ------------------------------------------------------------------ the CLI


class FixtureBridge:
    """A local stand-in for the private command route. Never the real bridge."""

    def __init__(self, tmp_path: Path, behaviour: str) -> None:
        self.requests: list[tuple[str, str | None, Any]] = []
        self.status_file = tmp_path / "status.json"
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                client_id = self.headers.get("x-anova-operation-id")
                outer.requests.append((self.path, client_id, json.loads(body)))
                payload: dict[str, Any]
                if behaviour == "refused":
                    payload = {
                        "operation": "set-temperature",
                        "state": "rejected",
                        "reason": "cook_not_active",
                    }
                    status = 409
                else:
                    payload = {
                        "operation": "set-temperature",
                        "operation_id": "op-1",
                        "client_operation_id": client_id,
                        "state": "sent",
                        "reason": "frame_sent",
                    }
                    status = 202
                    record = {**payload, "state": "confirmed", "reason": "fresh_setpoint_match"}
                    entities = {"sensor.kitchen_anova_oven_target_temperature": "176.7"}
                    outer.status_file.write_text(
                        json.dumps({"operations": [record], "entities": entities}),
                        encoding="utf-8",
                    )
                encoded = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env_file = tmp_path / "anova.env"
        self.env_file.write_text(
            "ANOVA_BRIDGE_HTTP_BIND=127.0.0.1\n"
            f"ANOVA_BRIDGE_HTTP_PORT={self.server.server_address[1]}\n"
            "ANOVA_BRIDGE_COMMAND_TOKEN=synthetic-test-token\n",
            encoding="utf-8",
        )

    def run(self, *args: str) -> tuple[int, dict[str, Any]]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HASS_", "ANOVA_"))}
        env.update(
            ANOVA_OVEN_ENV_FILE=str(self.env_file),
            ANOVA_BRIDGE_STATUS_FILE=str(self.status_file),
            ANOVA_OVEN_READBACK_TIMEOUT_MS="1500",
        )
        completed = subprocess.run(
            [NODE, str(CLI), "set-temperature", *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        assert completed.stderr == ""
        parsed: dict[str, Any] = json.loads(completed.stdout)
        return completed.returncode, parsed

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_cli_submits_once_and_reads_back_its_own_operation(tmp_path: Path) -> None:
    bridge = FixtureBridge(tmp_path, "accepted")
    try:
        code, result = bridge.run("--temperature", "350", "--unit", "F")
    finally:
        bridge.close()
    assert code == 0
    assert result["operation"] == "set-temperature"
    assert result["state"] == "confirmed"
    assert result["reason"] == "fresh_setpoint_match"
    assert result["oven"]["target_c"] == "176.7"
    [(path, client_id, body)] = bridge.requests
    assert path == ROUTE
    assert body == {"temperature": {"value": 350, "unit": "F"}}
    assert client_id == result["client_operation_id"]


def test_cli_reports_a_refusal_without_waiting(tmp_path: Path) -> None:
    bridge = FixtureBridge(tmp_path, "refused")
    try:
        code, result = bridge.run("--temperature", "180", "--unit", "C")
    finally:
        bridge.close()
    assert code == 2
    assert result["state"] == "rejected"
    assert result["reason"] == "cook_not_active"
    assert result["submitted"] is False
    assert len(bridge.requests) == 1


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--temperature", "350"],
        ["--temperature", "hot", "--unit", "F"],
        ["--temperature", "350", "--unit", "K"],
        ["--temperature", "350", "--unit", "F", "--fan", "0"],
    ],
)
def test_cli_rejects_bad_arguments_locally(tmp_path: Path, args: list[str]) -> None:
    bridge = FixtureBridge(tmp_path, "accepted")
    try:
        code, result = bridge.run(*args)
    finally:
        bridge.close()
    assert code == 2
    assert result == {"operation": "local", "state": "rejected", "reason": "invalid_arguments"}
    assert bridge.requests == []


def test_cli_without_a_bridge_is_bridge_unavailable(tmp_path: Path) -> None:
    bridge = FixtureBridge(tmp_path, "accepted")
    bridge.close()
    code, result = bridge.run("--temperature", "350", "--unit", "F")
    assert code == 2
    assert result == {"operation": "local", "state": "rejected", "reason": "bridge_unavailable"}
