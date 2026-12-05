"""Changing a running cook in place, the oven's countdown, and the door lamp.

Verified on the appliance on 2026-12-05: CMD_APO_UPDATE_COOK_STAGES rewrites the
active stage within a second and keeps the cook and a running timer; timer
changes go through that same rewrite (more in tests/test_anova_oven_readout.py);
CMD_APO_SET_LAMP drives the door lamp whether or not anything is cooking.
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

UPDATE = "CMD_APO_UPDATE_COOK_STAGES"
KEY = "nodes.temperatureBulbs.dry.current.celsius"
F350 = (350 - 32) * 5 / 9
REAR = {"top": False, "bottom": False, "rear": True}
BOTTOM = {"top": False, "bottom": True, "rear": False}


def node(script: str, *args: str) -> dict[str, Any]:
    completed = subprocess.run(
        [NODE, "-e", script, *args], text=True, capture_output=True, check=False, timeout=20
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


# --------------------------------------------------------------- the routes


def validate(path: str, body: str) -> dict[str, Any]:
    script = r"""
const httpContract = require(process.argv[1]);
process.stdout.write(JSON.stringify(httpContract.validateRequest({source: '192.0.2.6',
  path: process.argv[2], method: 'POST', authorization: 'Bearer fixed',
  contentType: 'application/json', body: process.argv[3]}, {source: '192.0.2.6', token: 'fixed'})));
"""
    return node(script, str(HTTP), path, body)


def test_adjust_route_takes_any_of_the_four_settings() -> None:
    body = '{"temperature":{"value":350,"unit":"F"},"steam":30,"fan":100,"elements":"rear"}'
    accepted = validate("/v1/oven/cook/adjust", body)
    assert accepted["status"] == 200
    assert accepted["operation"] == "adjust"
    assert accepted["adjust"] == {
        "celsius": pytest.approx(F350),
        "steam": 30,
        "fan": 100,
        "elements": REAR,
    }
    assert validate("/v1/oven/cook/adjust", '{"fan":0}')["adjust"] == {"fan": 0}
    ending = validate("/v1/oven/cook/adjust", '{"when_done":"off"}')
    assert ending["adjust"] == {"whenDone": "off"}


@pytest.mark.parametrize(
    ("path", "body", "reason"),
    [
        ("/v1/oven/cook/adjust", "{}", "adjust_invalid"),
        ("/v1/oven/cook/adjust", '{"mode":"wet"}', "adjust_invalid"),
        (
            "/v1/oven/cook/adjust",
            '{"temperature":{"value":600,"unit":"F"}}',
            "temperature_out_of_range",
        ),
        ("/v1/oven/cook/adjust", '{"steam":101}', "humidity_invalid"),
        ("/v1/oven/cook/adjust", '{"fan":50.5}', "fan_invalid"),
        ("/v1/oven/cook/adjust", '{"elements":"top+bottom+rear"}', "elements_invalid"),
        ("/v1/oven/timer", "{}", "timer_invalid"),
        ("/v1/oven/timer", '{"seconds":0}', "timer_invalid"),
        ("/v1/oven/timer", '{"seconds":90.5}', "timer_invalid"),
        ("/v1/oven/timer", '{"seconds":359941}', "timer_invalid"),
        ("/v1/oven/timer", '{"seconds":60,"start":"now"}', "timer_invalid"),
        ("/v1/oven/timer", '{"seconds":60,"when_done":"later"}', "when_done_invalid"),
        ("/v1/oven/timer", '{"add_seconds":0}', "timer_invalid"),
        ("/v1/oven/timer", '{"add_seconds":359941}', "timer_invalid"),
        ("/v1/oven/timer", '{"seconds":60,"add_seconds":60}', "timer_invalid"),
        ("/v1/oven/cook/adjust", '{"when_done":"later"}', "when_done_invalid"),
        ("/v1/oven/lamp", "{}", "lamp_invalid"),
        ("/v1/oven/lamp", '{"on":"yes"}', "lamp_invalid"),
    ],
)
def test_small_typed_routes_reject_anything_else(path: str, body: str, reason: str) -> None:
    assert validate(path, body) == {"status": 400, "reason": reason}


def test_timer_and_lamp_routes_accept_their_one_field() -> None:
    timer = validate("/v1/oven/timer", '{"seconds":900}')
    assert (timer["status"], timer["operation"], timer["timer"]) == (
        200,
        "set-timer",
        {"seconds": 900},
    )
    ending = validate("/v1/oven/timer", '{"seconds":900,"when_done":"off"}')
    assert ending["timer"] == {"seconds": 900, "when_done": "off"}
    more = validate("/v1/oven/timer", '{"add_seconds":300,"when_done":"hold"}')
    assert (more["operation"], more["timer"]) == (
        "set-timer",
        {"add_seconds": 300, "when_done": "hold"},
    )
    lamp = validate("/v1/oven/lamp", '{"on":false}')
    assert (lamp["status"], lamp["operation"], lamp["lamp"]) == (200, "lamp", {"on": False})


# -------------------------------------------------------------- the arbiter


def cook_stage(celsius: float = 200.0, **extra: Any) -> dict[str, Any]:
    """A top-and-bottom dry stage as the oven reports it."""
    action: dict[str, Any] = {
        "type": "cook",
        "fan": {"speed": extra.get("fan", 0)},
        "heatingElements": {"top": {"on": True}, "bottom": {"on": True}, "rear": {"on": False}},
        "exhaustVent": {"state": "closed"},
        "temperatureBulbs": {"mode": "dry", "dry": {"setpoint": {"celsius": celsius}}},
        **extra.get("do", {}),
    }
    stage: dict[str, Any] = {
        "id": extra.get("id", "stage-1"),
        "do": action,
        "exit": {"conditions": {"and": {}}},
        "title": "Stage",
    }
    if extra.get("preheat_timer"):
        threshold = {"conditions": {"and": {KEY: {">=": celsius}}}}
        action["timer"] = {"initial": 600, "entry": threshold}
        stage["entry"] = json.loads(json.dumps(threshold))
        stage["exit"] = {"conditions": {"and": {"nodes.timer.mode": {"=": "completed"}}}}
    return stage


def state(second: int, stages: list[dict[str, Any]] | None, **nodes: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "updatedTimestamp": f"2026-12-05T15:00:{second:02d}.000Z",
        "state": {"mode": "cook" if stages else "idle"},
        "nodes": {
            "timer": {"mode": "idle"},
            "door": {"closed": True},
            "doorLamp": {"on": False},
            "waterTank": {"low": False, "empty": False, "removed": False},
            "wasteWaterTank": {"full": False, "removed": False},
            **nodes,
        },
    }
    if stages:
        document["cook"] = {
            "cookId": "cook-1",
            "activeStageIndex": 0,
            "activeStageId": stages[0]["id"],
            "activeStageMode": "running",
            "stages": stages,
        }
    return document


def scenario(baseline: dict[str, Any], call: list[Any], **spec: Any) -> dict[str, Any]:
    """Run one arbiter call; with echo, the oven then reports what it was sent."""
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
arbiter.acceptState(spec.baseline);
const first = arbiter[spec.call[0]](...spec.call.slice(1));
const next = JSON.parse(JSON.stringify(spec.baseline));
next.updatedTimestamp = '2026-12-05T15:00:30.000Z';
if (spec.echo && sent.length && sent[0].command === 'CMD_APO_UPDATE_COOK_STAGES') {
  const round = (value) => {
    if (!value || typeof value !== 'object') return;
    for (const key of Object.keys(value)) {
      const item = value[key];
      const fraction = typeof item === 'number' && !Number.isInteger(item);
      if (fraction) value[key] = Number(item.toFixed(5));
      else round(item);
    }
  };
  next.cook.stages = JSON.parse(JSON.stringify(sent[0].payload.payload.stages));
  // The oven's report of a stage never carries these two fields.
  for (const stage of next.cook.stages) { delete stage.description; delete stage.rackPosition; }
  round(next.cook.stages);
}
if (spec.after) Object.assign(next.nodes, spec.after);
if (spec.echo || spec.after) arbiter.acceptState(next);
if (spec.expire) arbiter.expireCurrent();
const frame = sent[0] ? {command: sent[0].command, body: sent[0].payload.payload} : null;
const record = arbiter.view(arbiter.result);
process.stdout.write(JSON.stringify({first, frame, frames: sent.length, record,
  inhibited: arbiter.startInhibited}));
"""
    return node(script, str(OPERATIONS), json.dumps({"baseline": baseline, "call": call, **spec}))


def test_adjust_rewrites_the_active_stage_and_its_thresholds_together() -> None:
    baseline = state(0, [cook_stage(200.0, preheat_timer=True), cook_stage(180.0, id="stage-2")])
    changes = {"celsius": F350, "steam": 30, "elements": REAR}
    result = scenario(baseline, ["adjust", changes], echo=True)
    assert result["first"]["state"] == "sent"
    assert result["frame"]["command"] == UPDATE
    first, second = result["frame"]["body"]["stages"]
    assert first["id"] == "stage-1"
    assert first["do"]["temperatureBulbs"]["dry"]["setpoint"]["celsius"] == F350
    assert first["entry"]["conditions"]["and"][KEY] == {">=": F350}
    assert first["do"]["timer"] == {
        "initial": 600,
        "entry": {"conditions": {"and": {KEY: {">=": F350}}}},
    }
    assert first["exit"] == {"conditions": {"and": {"nodes.timer.mode": {"=": "completed"}}}}
    assert first["do"]["steamGenerators"] == {
        "mode": "steam-percentage",
        "steamPercentage": {"setpoint": 30},
    }
    assert first["do"]["heatingElements"] == {name: {"on": on} for name, on in REAR.items()}
    # Steam and the rear element both need the fan at full: it is raised with them.
    assert first["do"]["fan"] == {"speed": 100}
    assert second == cook_stage(180.0, id="stage-2")
    # The oven echoes 176.66667 for 176.66666666666666 in all three places.
    assert result["record"]["state"] == "confirmed"
    assert result["record"]["reason"] == "fresh_exact_cook_graph"
    assert result["record"]["diagnostics"]["mismatch_paths"] == []


def test_adjust_changes_only_what_was_asked() -> None:
    baseline = state(0, [cook_stage(200.0)])
    result = scenario(baseline, ["adjust", {"fan": 33}], echo=True)
    expected = cook_stage(200.0, fan=33)
    assert result["frame"]["body"]["stages"] == [expected]
    assert result["record"]["state"] == "confirmed"


def test_adjust_is_not_confirmed_by_an_unchanged_cook() -> None:
    baseline = state(0, [cook_stage(200.0)])
    result = scenario(
        baseline, ["adjust", {"fan": 33}], after={"door": {"closed": True}}, expire=True
    )
    assert result["record"]["state"] == "outcome_unknown"
    assert result["record"]["diagnostics"]["mismatch_paths"] == ["cook.stages[0].do.fan.speed"]
    assert result["inhibited"] is False


def test_adjust_keeps_the_steam_mode_the_stage_already_uses() -> None:
    humid = {"steamGenerators": {"mode": "relative-humidity", "relativeHumidity": {"setpoint": 70}}}
    baseline = state(0, [cook_stage(60.0, fan=100, do=humid)])
    result = scenario(baseline, ["adjust", {"steam": 90}])
    assert result["frame"]["body"]["stages"][0]["do"]["steamGenerators"] == {
        "mode": "relative-humidity",
        "relativeHumidity": {"setpoint": 90},
    }


def test_adjust_to_zero_steam_needs_no_water() -> None:
    baseline = state(0, [cook_stage(200.0)], waterTank={"empty": True})
    assert scenario(baseline, ["adjust", {"steam": 0}])["first"]["state"] == "sent"


WET = {"temperatureBulbs": {"mode": "wet", "wet": {"setpoint": {"celsius": 60}}}}
PROBE = {"temperatureProbe": {"setpoint": {"celsius": 60}}}


@pytest.mark.parametrize(
    ("baseline", "changes", "reason"),
    [
        (state(0, None), {"fan": 100}, "cook_not_active"),
        (state(0, [cook_stage(200.0)]), {"celsius": 24.0}, "temperature_out_of_range"),
        (state(0, [cook_stage(200.0)]), {"celsius": 251.0}, "temperature_out_of_range"),
        (state(0, [cook_stage(60.0, do=WET)]), {"celsius": 101.0}, "temperature_out_of_range"),
        (state(0, [cook_stage(240.0)]), {"elements": BOTTOM}, "temperature_out_of_range"),
        (state(0, [cook_stage(200.0, do=PROBE)]), {"celsius": 55.0}, "probe_target_invalid"),
        (
            state(0, [cook_stage(200.0)], waterTank={"empty": True}),
            {"steam": 20},
            "fresh_water_unavailable",
        ),
        (
            state(0, [cook_stage(200.0)], wasteWaterTank={"full": True}),
            {"steam": 20},
            "waste_water_unavailable",
        ),
        (state(0, [cook_stage(200.0, do={"type": "stop"})]), {"fan": 100}, "cook_state_incoherent"),
    ],
)
def test_adjust_is_refused_before_dispatch(
    baseline: dict[str, Any], changes: dict[str, Any], reason: str
) -> None:
    result = scenario(baseline, ["adjust", changes])
    assert result["first"] == {"state": "rejected", "reason": reason}
    assert result["frames"] == 0


def test_adjust_can_make_the_cook_switch_itself_off_or_hold() -> None:
    timed = cook_stage(200.0, preheat_timer=True)
    off = scenario(state(0, [timed]), ["adjust", {"whenDone": "off"}], echo=True)
    stages = off["frame"]["body"]["stages"]
    assert [stage["do"]["type"] for stage in stages] == ["cook", "stop"]
    assert stages[0] == timed
    # The stop stage is sent as a START sends it; the oven reports it without
    # `description` and `rackPosition`, and that report is still a match.
    assert (stages[1]["description"], stages[1]["rackPosition"]) == ("", 3)
    assert (off["record"]["state"], off["record"]["reason"]) == (
        "confirmed",
        "fresh_exact_cook_graph",
    )
    hold = scenario(state(0, [timed, stages[1]]), ["adjust", {"whenDone": "hold"}], echo=True)
    assert hold["frame"]["body"]["stages"] == [timed]
    assert hold["record"]["state"] == "confirmed"


def test_adjust_cannot_switch_off_a_cook_that_never_ends() -> None:
    # A stop stage only acts once the stage before it exits, and this one has no
    # timer or probe target to exit on.
    refused = scenario(state(0, [cook_stage(200.0)]), ["adjust", {"whenDone": "off"}])
    assert refused["first"] == {"state": "rejected", "reason": "when_done_off_needs_timer"}
    assert refused["frames"] == 0


def test_timer_on_a_cook_without_one_is_added_to_its_stage() -> None:
    # Measured 2026-12-05: CMD_APO_SET_TIMER did nothing here, and a timer added
    # without a start condition never started.
    baseline = state(0, [cook_stage(200.0)])
    running = {"timer": {"mode": "running", "initial": 900}}
    result = scenario(baseline, ["setTimer", 900], echo=True, after=running)
    assert result["frame"]["command"] == UPDATE
    (stage,) = result["frame"]["body"]["stages"]
    preheated = {"conditions": {"and": {KEY: {">=": 200}}}}
    assert stage["do"]["timer"] == {"initial": 900, "entry": preheated}
    assert stage["entry"] == preheated
    assert stage["exit"] == {"conditions": {"and": {"nodes.timer.mode": {"=": "completed"}}}}
    assert result["record"]["operation"] == "set-timer"
    assert result["record"]["state"] == "confirmed"
    assert result["record"]["reason"] == "fresh_timer_match"


def test_timer_is_not_confirmed_until_the_countdown_runs_and_needs_a_cook() -> None:
    baseline = state(0, [cook_stage(200.0)])
    result = scenario(baseline, ["setTimer", 900], echo=True)
    assert result["record"]["state"] == "sent"
    assert result["record"]["diagnostics"]["mismatch_paths"] == ["nodes.timer.initial"]
    idle = scenario(state(0, None), ["setTimer", 900])
    assert idle["first"] == {"state": "rejected", "reason": "cook_not_active"}


@pytest.mark.parametrize("cooking", [False, True])
def test_lamp_works_whether_or_not_anything_is_cooking(cooking: bool) -> None:
    baseline = state(0, [cook_stage(200.0)] if cooking else None)
    result = scenario(baseline, ["setLamp", True], after={"doorLamp": {"on": True}})
    assert result["frame"] == {"command": "CMD_APO_SET_LAMP", "body": {"on": True}}
    assert result["record"]["operation"] == "lamp"
    assert result["record"]["state"] == "confirmed"
    assert result["record"]["reason"] == "fresh_lamp_match"


def test_lamp_is_not_confirmed_until_the_lamp_node_follows() -> None:
    result = scenario(state(0, None), ["setLamp", True], after={"door": {"closed": True}})
    assert result["record"]["state"] == "sent"
    assert result["record"]["diagnostics"]["mismatch_paths"] == ["nodes.doorLamp.on"]


# --------------------------------------------------------------- the bridge


@pytest.mark.parametrize(
    ("route", "command"),
    [
        ({"operation": "adjust", "adjust": {"fan": 33}}, UPDATE),
        ({"operation": "set-timer", "timer": {"seconds": 900}}, UPDATE),
        ({"operation": "set-timer", "timer": {"add_seconds": 300}}, UPDATE),
        ({"operation": "lamp", "lamp": {"on": True}}, "CMD_APO_SET_LAMP"),
    ],
)
def test_bridge_dispatches_each_operation_on_the_app_connection(
    route: dict[str, Any], command: str
) -> None:
    script = r"""
const { Bridge } = require(process.argv[1]);
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;
(async () => {
  const secrets = {ANOVA_PAT: 'synthetic', HASS_TOKEN: 'synthetic'};
  const bridge = new Bridge(secrets, {commandTimeoutMs: 250});
  bridge.schedulePublish = () => {};
  bridge.writeStatusFile = () => {};
  bridge.cookerId = 'synthetic-oven';
  bridge.appAuth = {state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600};
  const sent = [];
  const record = (lane) => (body) => sent.push([lane, JSON.parse(body).command]);
  const socket = (lane) => ({readyState: 1, send: record(lane)});
  bridge.ws = socket('pat');
  bridge.appWs = socket('app');
  const stage = {id: 'stage-1', exit: {conditions: {and: {}}}, do: {type: 'cook', fan: {speed: 0},
    heatingElements: {top: {on: true}, bottom: {on: true}, rear: {on: false}},
    temperatureBulbs: {mode: 'dry', dry: {setpoint: {celsius: 200}}}}};
  bridge.handleFrame(JSON.stringify({command: 'EVENT_APO_STATE', payload: {
    cookerId: bridge.cookerId, type: 'oven_v2', state: {
      updatedTimestamp: new Date(Date.now() - 500).toISOString(),
      state: {mode: 'cook', temperatureUnit: 'F', processedCommandIds: []},
      nodes: {timer: {mode: 'idle'}, door: {closed: true}, doorLamp: {on: false}},
      cook: {cookId: 'cook-1', activeStageIndex: 0, activeStageId: 'stage-1',
        activeStageMode: 'running', stages: [stage]}}}}), 'app');
  const result = await bridge.requestSemantic({...JSON.parse(process.argv[2]), wait: false});
  write(JSON.stringify({result, sent}));
  process.exit(0);
})();
"""
    result = node(script, str(MAIN), json.dumps(route))
    assert result["sent"] == [["app", command]]
    assert result["result"]["state"] == "sent"
    assert result["result"]["operation"] == route["operation"]


# ------------------------------------------------------------------ the CLI


class FixtureBridge:
    """A local stand-in for the private command routes. Never the real bridge."""

    def __init__(self, tmp_path: Path, operation: str, refused: str | None = None) -> None:
        self.requests: list[tuple[str, Any]] = []
        self.status_file = tmp_path / "status.json"
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                client_id = self.headers.get("x-anova-operation-id")
                outer.requests.append((self.path, json.loads(body)))
                payload: dict[str, Any]
                if refused:
                    payload = {"operation": operation, "state": "rejected", "reason": refused}
                    status = 409
                else:
                    payload = {
                        "operation": operation,
                        "operation_id": "op-1",
                        "client_operation_id": client_id,
                        "state": "sent",
                        "reason": "frame_sent",
                    }
                    status = 202
                    record = {**payload, "state": "confirmed", "reason": "fresh_exact_cook_graph"}
                    outer.status_file.write_text(
                        json.dumps({"operations": [record], "entities": {}}), encoding="utf-8"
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
            [NODE, str(CLI), *args], capture_output=True, text=True, env=env, timeout=20
        )
        assert completed.stderr == ""
        parsed: dict[str, Any] = json.loads(completed.stdout)
        return completed.returncode, parsed

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.parametrize(
    ("args", "operation", "path", "body"),
    [
        (
            [
                "adjust",
                "--temperature",
                "375F",
                "--steam",
                "30%",
                "--fan",
                "high",
                "--elements",
                "rear",
            ],
            "adjust",
            "/v1/oven/cook/adjust",
            {
                "temperature": {"value": 375, "unit": "F"},
                "steam": 30,
                "fan": 100,
                "elements": "rear",
            },
        ),
        (["adjust", "--fan", "0"], "adjust", "/v1/oven/cook/adjust", {"fan": 0}),
        (
            ["adjust", "--top", "true", "--bottom", "true"],
            "adjust",
            "/v1/oven/cook/adjust",
            {"elements": {"top": True, "bottom": True}},
        ),
        (["set-timer", "--minutes", "15"], "set-timer", "/v1/oven/timer", {"seconds": 900}),
        (["set-timer", "--timer", "1h30m"], "set-timer", "/v1/oven/timer", {"seconds": 5400}),
        (["set-timer", "--seconds", "90"], "set-timer", "/v1/oven/timer", {"seconds": 90}),
        (["add-time", "--minutes", "5"], "set-timer", "/v1/oven/timer", {"add_seconds": 300}),
        (
            ["add-time", "--timer", "90s", "--when-done", "off"],
            "set-timer",
            "/v1/oven/timer",
            {"add_seconds": 90, "when_done": "off"},
        ),
        (
            ["set-timer", "--minutes", "10", "--when-done", "off"],
            "set-timer",
            "/v1/oven/timer",
            {"seconds": 600, "when_done": "off"},
        ),
        (
            ["adjust", "--when-done", "hold"],
            "adjust",
            "/v1/oven/cook/adjust",
            {"when_done": "hold"},
        ),
        (["light", "on"], "lamp", "/v1/oven/lamp", {"on": True}),
        (["light", "off"], "lamp", "/v1/oven/lamp", {"on": False}),
    ],
)
def test_cli_submits_once_and_reads_back_its_own_operation(
    tmp_path: Path, args: list[str], operation: str, path: str, body: dict[str, Any]
) -> None:
    bridge = FixtureBridge(tmp_path, operation)
    try:
        code, result = bridge.run(*args)
    finally:
        bridge.close()
    assert code == 0
    assert result["operation"] == operation
    assert result["state"] == "confirmed"
    assert bridge.requests == [(path, body)]


def test_cli_reports_a_refusal_without_waiting(tmp_path: Path) -> None:
    bridge = FixtureBridge(tmp_path, "adjust", refused="cook_not_active")
    try:
        code, result = bridge.run("adjust", "--fan", "100")
    finally:
        bridge.close()
    assert code == 2
    assert result["state"] == "rejected"
    assert result["reason"] == "cook_not_active"
    assert result["submitted"] is False


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["adjust"], "invalid_arguments"),
        (["adjust", "--mode", "wet"], "unsupported_flag"),
        (["adjust", "--temperature", "350"], "temperature_unit_required"),
        (["adjust", "--steam", "wet"], "humidity_invalid"),
        (["adjust", "--steam", "10", "--humidity-percent", "10"], "humidity_invalid"),
        (["adjust", "--fan", "warp"], "fan_invalid"),
        (["adjust", "--elements", "rear", "--rear", "true"], "element_flag_invalid"),
        (["set-timer"], "timer_invalid"),
        (["set-timer", "--timer", "soon"], "timer_invalid"),
        (["set-timer", "--minutes", "5", "--timer", "5m"], "timer_invalid"),
        (["set-timer", "--minutes", "5", "--when-done", "later"], "when_done_invalid"),
        (["add-time"], "timer_invalid"),
        (["add-time", "--minutes", "5", "--seconds", "30"], "timer_invalid"),
        (["adjust", "--when-done", "later"], "when_done_invalid"),
        (["light"], "invalid_arguments"),
        (["light", "dim"], "invalid_arguments"),
    ],
)
def test_cli_rejects_bad_arguments_locally(tmp_path: Path, args: list[str], reason: str) -> None:
    bridge = FixtureBridge(tmp_path, "adjust")
    try:
        code, result = bridge.run(*args)
    finally:
        bridge.close()
    assert code == 2
    assert result == {"operation": "local", "state": "rejected", "reason": reason}
    assert bridge.requests == []


def test_cli_without_bridge_settings_sends_nothing(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HASS_", "ANOVA_"))}
    env["ANOVA_OVEN_ENV_FILE"] = str(tmp_path / "missing.env")
    completed = subprocess.run(
        [NODE, str(CLI), "light", "on"], capture_output=True, text=True, env=env, timeout=20
    )
    assert json.loads(completed.stdout) == {
        "operation": "local",
        "state": "rejected",
        "reason": "bridge_unavailable",
    }
