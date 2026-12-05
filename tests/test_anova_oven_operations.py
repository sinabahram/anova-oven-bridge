"""Single-arbiter and app/PAT failover tests for Anova semantic operations."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
OPERATIONS = REPO / "lib/operations.js"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")


def run_scenario(spec: dict[str, Any]) -> dict[str, Any]:
    script = r"""
const { CommandArbiter } = require(process.argv[1]);
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => input += chunk);
process.stdin.on('end', () => {
  const spec = JSON.parse(input || '{}');
  const sent = [];
  const clockStart = Date.parse(spec.clockStart);
  let wallMs = clockStart;
  const socket = (name, open, fail) => ({
    readyState: open ? 1 : 3,
    send(body) {
      wallMs += spec.sendMs?.[name] ?? 0;
      if (fail) throw new Error('send failed');
      sent.push({transport: name, frame: JSON.parse(body)});
    },
  });
  let uuid = 0;
  const arbiter = new CommandArbiter({
    uuid: () => `uuid-${++uuid}`,
    now: () => spec.now || 1000,
    wallNow: spec.clockStart ? () => wallMs : undefined,
  });
  arbiter.setTransport('app', socket('app', spec.appOpen !== false, spec.appFail === true));
  arbiter.setTransport('pat', socket('pat', spec.patOpen !== false, spec.patFail === true));
  arbiter.setIdentity(spec.identity === false ? null : 'oven-test');
  arbiter.setAppAuth(spec.auth || {state: 'app', expiresAt: 5000});
  if (spec.state) arbiter.acceptState(spec.state);
  const results = [];
  for (const action of spec.actions || []) {
    if (action.atMs !== undefined) wallMs = clockStart + action.atMs;
    if (action.type === 'start') results.push(arbiter.startPreset(action.id));
    else if (action.type === 'typedStart') {
      const path = require('node:path');
      const { normalizeCookSpec } = require(path.join(path.dirname(process.argv[1]), 'presets.js'));
      results.push(arbiter.startCook(normalizeCookSpec(action.cook)));
    }
    else if (action.type === 'advance') results.push(arbiter.advance());
    else if (action.type === 'replace') results.push(arbiter.replaceTail());
    else if (action.type === 'stop') results.push(arbiter.stop());
    else if (action.type === 'response') {
      results.push(arbiter.acceptResponse(action.transport, action.frame));
    }
    else if (action.type === 'state') results.push(arbiter.acceptState(action.state));
    else if (action.type === 'close') results.push(arbiter.transportClosed(action.transport));
    else if (action.type === 'fallback') results.push(arbiter.fallbackStop(action.reason));
    else if (action.type === 'expire') results.push(arbiter.expireCurrent(action.reason));
  }
  process.stdout.write(JSON.stringify({sent, results, current: arbiter.currentResult(),
    record: arbiter.view(arbiter.result),
    ...(spec.clockStart ? {semanticIdleSeen: arbiter.result?.semanticIdleSeen} : {})}));
});
"""
    result = subprocess.run(
        [NODE, "-e", script, str(OPERATIONS)],
        input=json.dumps(spec),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def idle_state(
    timestamp: str = "2026-08-24T00:00:00.000Z", *, door_closed: bool = True
) -> dict[str, Any]:
    return {
        "updatedTimestamp": timestamp,
        "state": {"mode": "idle", "cavityOverheated": False},
        "nodes": {
            "door": {"closed": door_closed},
            "timer": {"mode": "idle"},
            "temperatureProbe": {"connected": False},
            "heatingElements": {
                "top": {"failed": False, "watts": 0},
                "bottom": {"failed": False, "watts": 0},
                "rear": {"failed": False, "watts": 0},
            },
            "fan": {"failed": False},
            "waterTank": {"low": False, "empty": False, "removed": False},
            "wasteWaterTank": {"full": False, "removed": False},
            "steamGenerators": {"failed": False},
        },
    }


@pytest.mark.parametrize(("mode", "fahrenheit"), [("dry", 330), ("wet", 165)])
@pytest.mark.parametrize(
    ("kind", "accepted"),
    [
        ("rounded", True),
        ("exact", True),
        ("low", False),
        ("coarse", False),
        ("string", False),
        ("missing", False),
    ],
)
def test_typed_start_cavity_precision_is_narrow(
    mode: str, fahrenheit: int, kind: str, accepted: bool
) -> None:
    exact = (fahrenheit - 32) * 5 / 9
    rounded = round(exact, 5)  # what the oven reports: 165.55556 for 330 F
    reported: dict[str, float | str | None] = {
        "rounded": rounded,
        "exact": exact,
        "low": round(rounded - 0.00004, 5),
        "coarse": round(exact, 1),
        "string": str(rounded),
        "missing": None,
    }
    actual = reported[kind]
    scenario = {
        "state": idle_state(),
        "actions": [
            {
                "type": "typedStart",
                "cook": {
                    "stages": [
                        {
                            "mode": mode,
                            "temperature": {"value": fahrenheit, "unit": "F"},
                            "fan": 0,
                            "elements": {"top": True, "bottom": True, "rear": False},
                            "humidity": {"mode": "steam-percentage", "percent": 0},
                        }
                    ]
                },
            }
        ],
    }
    sent = run_scenario(scenario)
    cook = sent["sent"][0]["frame"]["payload"]["payload"]
    # Exact numeric value observed from the active oven, not HA's rounded display.
    cook["stages"][0]["do"]["temperatureBulbs"][mode]["setpoint"]["celsius"] = actual
    state = {
        "updatedTimestamp": "2026-08-24T00:00:01.000Z",
        "state": {"mode": "cook"},
        "cook": {
            "cookId": cook["cookId"],
            "activeStageId": cook["stages"][0]["id"],
            "activeStageIndex": 0,
            "activeStageMode": "running",
            "stages": cook["stages"],
        },
        "nodes": {"timer": {"mode": "idle"}},
    }
    result = run_scenario(
        {**scenario, "actions": [*scenario["actions"], {"type": "state", "state": state}]}
    )
    assert len(result["sent"]) == 1
    assert (result["current"]["state"] == "confirmed") is accepted
    if accepted:
        assert result["record"]["diagnostics"]["mismatch_paths"] == []
        # No general numeric tolerance: even micro-changes in fan or steam fail.
        for key in ("fan", "steamGenerators", "heatingElements"):
            wrong = json.loads(json.dumps(state))
            action = wrong["cook"]["stages"][0]["do"]
            if key == "fan":
                action[key]["speed"] = 0.000001
            elif key == "steamGenerators":
                action[key]["steamPercentage"]["setpoint"] = 0.000001
            else:
                action[key]["top"]["on"] = False
            rejected = run_scenario(
                {**scenario, "actions": [*scenario["actions"], {"type": "state", "state": wrong}]}
            )
            assert rejected["current"]["state"] != "confirmed"
            paths = rejected["record"]["diagnostics"]["mismatch_paths"]
            assert len(paths) == 1 and key in paths[0]
    else:
        assert result["record"]["diagnostics"]["mismatch_paths"] == [
            f"cook.stages[0].do.temperatureBulbs.{mode}.setpoint.celsius"
        ]


def test_start_requires_fresh_safe_idle_state_and_two_validated_token_minutes() -> None:
    base = {
        "now": 1000,
        "state": idle_state(),
        "actions": [{"type": "start", "id": "dry-preheat-180"}],
    }
    accepted = run_scenario(base)
    assert len(accepted["sent"]) == 1
    assert accepted["sent"][0]["transport"] == "app"
    assert accepted["results"][0]["state"] == "sent"

    cases: list[tuple[dict[str, Any], str]] = [
        ({"state": None}, "state_unavailable"),
        ({"state": idle_state(door_closed=False)}, "door_open"),
        ({"auth": {"state": "app", "expiresAt": 1119}}, "authentication_expiring"),
        ({"appOpen": False}, "app_transport_unavailable"),
    ]
    for changes, reason in cases:
        scenario = {**base, **changes}
        rejected = run_scenario(scenario)
        assert rejected["sent"] == []
        assert rejected["results"][0]["state"] == "rejected"
        assert rejected["results"][0]["reason"] == reason


def test_start_sends_once_and_confirms_only_exact_newer_cook_graph() -> None:
    scenario = {
        "state": idle_state(),
        "actions": [
            {"type": "start", "id": "dry-hold-90-30-now"},
            {
                "type": "response",
                "transport": "app",
                "frame": {
                    "command": "RESPONSE",
                    "requestId": "uuid-1",
                    "payload": {"status": "ok"},
                },
            },
        ],
    }
    first = run_scenario(scenario)
    frame = first["sent"][0]["frame"]
    cook = frame["payload"]["payload"]
    exact_state = {
        "updatedTimestamp": "2026-08-24T00:00:01.000Z",
        "state": {"mode": "cook"},
        "cook": {
            "cookId": cook["cookId"],
            "activeStageId": cook["stages"][0]["id"],
            "activeStageIndex": 0,
            "activeStageMode": "running",
            "stages": cook["stages"],
        },
        "nodes": {"timer": {"mode": "running", "initial": 1800}},
    }
    confirmed = run_scenario(
        {**scenario, "actions": [*scenario["actions"], {"type": "state", "state": exact_state}]}
    )
    assert len(confirmed["sent"]) == 1
    assert confirmed["current"]["state"] == "confirmed"

    wrong = json.loads(json.dumps(exact_state))
    wrong["cook"]["cookId"] = "different"
    unknown = run_scenario(
        {**scenario, "actions": [*scenario["actions"], {"type": "state", "state": wrong}]}
    )
    assert unknown["current"]["state"] == "acknowledged"


def test_start_confirms_live_graph_with_provider_fields_and_running_immediate_timer() -> None:
    scenario = {
        "state": idle_state(),
        "actions": [{"type": "start", "id": "dry-hold-90-30-now"}],
    }
    sent = run_scenario(scenario)
    cook = sent["sent"][0]["frame"]["payload"]["payload"]
    expected = cook["stages"][0]
    assert expected["description"] == ""
    assert expected["rackPosition"] == 3
    action = expected["do"]
    # Fresh provider state omits these two command metadata fields.
    live_stage = {
        "title": expected["title"],
        "exit": expected["exit"],
        "do": {
            "timer": action["timer"],
            "temperatureBulbs": {
                **action["temperatureBulbs"],
                "providerActual": {"celsius": 89.8},
            },
            "exhaustVent": action["exhaustVent"],
            "heatingElements": action["heatingElements"],
            "fan": action["fan"],
            "type": action["type"],
        },
        "id": expected["id"],
        "providerRuntime": {"state": "running"},
    }
    live_state = {
        "updatedTimestamp": "2026-08-24T04:12:47.646Z",
        "state": {"mode": "cook"},
        "cook": {
            "activeStageMode": "running",
            "stages": [live_stage],
            "activeStageIndex": 0,
            "activeStageId": expected["id"],
            "cookId": cook["cookId"],
        },
        "nodes": {
            "timer": {"mode": "running", "initial": 1800},
            "heatingElements": {
                "top": {"watts": 0},
                "bottom": {"watts": 0},
                "rear": {"watts": 1600},
            },
        },
    }
    confirmed = run_scenario(
        {**scenario, "actions": [*scenario["actions"], {"type": "state", "state": live_state}]}
    )
    assert confirmed["current"]["state"] == "confirmed"

    missing = json.loads(json.dumps(live_state))
    del missing["cook"]["stages"][0]["title"]
    unconfirmed = run_scenario(
        {**scenario, "actions": [*scenario["actions"], {"type": "state", "state": missing}]}
    )
    assert unconfirmed["current"]["state"] == "sent"

    mismatched = json.loads(json.dumps(live_state))
    mismatched["cook"]["stages"][0]["do"]["fan"]["speed"] = 0
    unconfirmed = run_scenario(
        {**scenario, "actions": [*scenario["actions"], {"type": "state", "state": mismatched}]}
    )
    assert unconfirmed["current"]["state"] == "sent"

    timer_idle = json.loads(json.dumps(live_state))
    timer_idle["updatedTimestamp"] = "2026-08-24T04:12:48.646Z"
    timer_idle["nodes"]["timer"]["mode"] = "idle"
    unconfirmed = run_scenario(
        {**scenario, "actions": [*scenario["actions"], {"type": "state", "state": timer_idle}]}
    )
    assert unconfirmed["current"]["state"] == "sent"


def test_start_requires_running_active_stage_mode() -> None:
    scenario = {
        "state": idle_state(),
        "actions": [{"type": "start", "id": "dry-hold-90-30-now"}],
    }
    sent = run_scenario(scenario)
    cook = sent["sent"][0]["frame"]["payload"]["payload"]
    live_state = {
        "updatedTimestamp": "2026-08-24T04:12:47.646Z",
        "state": {"mode": "cook"},
        "cook": {
            "cookId": cook["cookId"],
            "activeStageId": cook["stages"][0]["id"],
            "activeStageIndex": 0,
            "activeStageMode": "paused",
            "stages": cook["stages"],
        },
        "nodes": {"timer": {"mode": "running", "initial": 1800}},
    }
    unconfirmed = run_scenario(
        {**scenario, "actions": [*scenario["actions"], {"type": "state", "state": live_state}]}
    )
    assert unconfirmed["current"]["state"] == "sent"


def test_stop_prefers_app_then_serializes_pat_fallback_on_failure_or_disconnect() -> None:
    normal = run_scenario({"state": idle_state(), "actions": [{"type": "stop"}]})
    assert [item["transport"] for item in normal["sent"]] == ["app"]

    failed = run_scenario({"state": idle_state(), "appFail": True, "actions": [{"type": "stop"}]})
    assert [item["transport"] for item in failed["sent"]] == ["pat"]
    assert failed["results"][0]["state"] == "sent"

    disconnected = run_scenario(
        {
            "state": idle_state(),
            "actions": [{"type": "stop"}, {"type": "close", "transport": "app"}],
        }
    )
    assert [item["transport"] for item in disconnected["sent"]] == ["app", "pat"]
    assert disconnected["sent"][0]["frame"]["command"] == "CMD_APO_STOP"
    assert disconnected["sent"][1]["frame"]["command"] == "CMD_APO_STOP"

    timed_out = run_scenario(
        {
            "state": idle_state(),
            "actions": [{"type": "stop"}, {"type": "fallback", "reason": "app_ack_timeout"}],
        }
    )
    assert [item["transport"] for item in timed_out["sent"]] == ["app", "pat"]
    assert timed_out["current"]["reason"] == "pat_fallback_app_ack_timeout"


def test_stop_sends_without_fresh_telemetry_and_confirms_semantic_then_later_zero_power() -> None:
    sent = run_scenario({"state": None, "actions": [{"type": "stop"}]})
    assert len(sent["sent"]) == 1
    assert sent["results"][0]["state"] == "sent"

    hot_idle = idle_state("2026-08-24T00:00:06.000Z")
    hot_idle["nodes"]["heatingElements"]["rear"]["watts"] = 400
    zero_idle = idle_state("2026-08-24T00:00:07.000Z")
    result = run_scenario(
        {
            "clockStart": "2026-08-24T00:00:00.000Z",
            "state": idle_state(),
            "actions": [
                {"type": "stop"},
                {"type": "state", "atMs": 6000, "state": hot_idle},
                {"type": "state", "atMs": 7000, "state": zero_idle},
            ],
        }
    )
    assert result["results"][1]["state"] == "acknowledged"
    assert result["current"]["state"] == "confirmed"
    assert result["current"]["reason"] == "fresh_idle_zero_power"


@pytest.mark.parametrize(
    ("sample", "receipt_ms", "confirmed"),
    [
        ("06.000", 6000, False),  # After entry to send, inside uncertainty after return.
        ("07.000", 7000, False),  # Exactly five seconds after successful send.
        ("07.001", 7001, True),
        ("08.001", 3000, False),  # More than five seconds ahead at receipt.
        ("08.000", 3000, True),
        ("08.000", 23001, False),  # More than fifteen seconds old at receipt.
        ("08.000", 23000, True),
    ],
)
def test_stop_evidence_uses_send_completion_and_current_receipt(
    sample: str, receipt_ms: int, confirmed: bool
) -> None:
    result = run_scenario(
        {
            "clockStart": "2026-08-24T00:00:00.000Z",
            "sendMs": {"app": 2000},
            "state": idle_state(),
            "actions": [
                {"type": "stop"},
                {
                    "type": "state",
                    "atMs": receipt_ms,
                    "state": idle_state(f"2026-08-24T00:00:{sample}Z"),
                },
            ],
        }
    )
    assert [item["transport"] for item in result["sent"]] == ["app"]
    assert result["current"]["state"] == ("confirmed" if confirmed else "sent")
    assert result["semanticIdleSeen"] is confirmed


@pytest.mark.parametrize(("element", "watts"), [("top", None), ("bottom", "0"), ("rear", False)])
def test_partial_or_nonnumeric_power_cannot_confirm_stop(element: str, watts: object) -> None:
    sample = idle_state("2026-08-24T00:00:06.000Z")
    elements = sample["nodes"]["heatingElements"]
    if watts is None:
        del elements[element]
    else:
        elements[element]["watts"] = watts
    result = run_scenario(
        {
            "clockStart": "2026-08-24T00:00:00.000Z",
            "state": idle_state(),
            "actions": [
                {"type": "stop"},
                {"type": "state", "atMs": 6000, "state": sample},
                {"type": "state", "atMs": 7000, "state": idle_state("2026-08-24T00:00:07.000Z")},
            ],
        }
    )
    assert result["results"][1]["reason"] == "semantic_idle_zero_pending"
    assert result["current"]["reason"] == "fresh_idle_zero_power"


def test_stop_times_only_the_first_successful_transport() -> None:
    spec = {
        "clockStart": "2026-08-24T00:00:00.000Z",
        "sendMs": {"app": 2000, "pat": 3000},
        "state": idle_state(),
    }
    sample = idle_state("2026-08-24T00:00:10.000Z")
    observation = {"type": "state", "atMs": 10000, "state": sample}
    pat_only = run_scenario({**spec, "appFail": True, "actions": [{"type": "stop"}, observation]})
    assert [item["transport"] for item in pat_only["sent"]] == ["pat"]
    assert pat_only["current"]["state"] == "sent"
    assert pat_only["semanticIdleSeen"] is False

    fallback = run_scenario(
        {**spec, "actions": [{"type": "stop"}, {"type": "fallback", "atMs": 7000}, observation]}
    )
    assert [item["transport"] for item in fallback["sent"]] == ["app", "pat"]
    assert fallback["current"]["state"] == "confirmed"


def test_nonstop_is_single_flight_and_stop_remains_priority() -> None:
    result = run_scenario(
        {
            "state": idle_state(),
            "actions": [
                {"type": "start", "id": "dry-preheat-180"},
                {"type": "start", "id": "dry-bake-180-30-preheated"},
                {"type": "stop"},
            ],
        }
    )
    assert [item["frame"]["command"] for item in result["sent"]] == [
        "CMD_APO_START",
        "CMD_APO_STOP",
    ]
    assert result["results"][1] == {"state": "rejected", "reason": "operation_in_flight"}
    assert result["results"][2]["state"] == "sent"


def test_unknown_start_inhibits_later_nonstop_until_stop_reaches_idle_zero_power() -> None:
    result = run_scenario(
        {
            "clockStart": "2026-08-24T00:00:00.000Z",
            "state": idle_state(),
            "actions": [
                {"type": "start", "id": "dry-preheat-180"},
                {"type": "expire", "reason": "confirmation_timeout"},
                {"type": "start", "id": "dry-hold-90-30-now"},
                {"type": "stop"},
                {"type": "state", "atMs": 1000, "state": idle_state("2026-08-24T00:00:01.000Z")},
                {"type": "start", "id": "dry-hold-90-30-now"},
                {"type": "state", "atMs": 6000, "state": idle_state("2026-08-24T00:00:06.000Z")},
                {"type": "start", "id": "dry-hold-90-30-now"},
            ],
        }
    )
    assert result["results"][1]["state"] == "outcome_unknown"
    assert result["results"][2] == {"state": "rejected", "reason": "start_inhibited"}
    assert result["results"][4]["state"] == "sent"
    assert result["results"][5] == {"state": "rejected", "reason": "start_inhibited"}
    assert result["results"][6]["state"] == "confirmed"
    assert result["results"][7]["state"] == "sent"


def active_two_stage_state(timestamp: str = "2026-08-24T00:00:00.000Z") -> dict[str, Any]:
    state = idle_state(timestamp)
    state["state"]["mode"] = "cook"
    state["nodes"]["timer"]["mode"] = "running"
    state["cook"] = {
        "cookId": "cook-1",
        "activeStageId": "stage-1",
        "activeStageIndex": 0,
        "stages": [
            {"id": "stage-1", "do": {"type": "cook"}, "exit": {"conditions": {"and": {}}}},
            {"id": "stage-2", "do": {"type": "cook"}, "exit": {"conditions": {"and": {}}}},
        ],
    }
    return state


def test_advance_sends_exact_next_stage_once_and_confirms_same_cook_new_active_stage() -> None:
    initial = active_two_stage_state()
    advanced = active_two_stage_state("2026-08-24T00:00:01.000Z")
    advanced["cook"]["activeStageId"] = "stage-2"
    advanced["cook"]["activeStageIndex"] = 1
    result = run_scenario(
        {
            "state": initial,
            "actions": [
                {"type": "advance"},
                {"type": "state", "state": advanced},
            ],
        }
    )
    assert result["sent"][0]["frame"]["command"] == "CMD_APO_START_STAGE"
    assert result["sent"][0]["frame"]["payload"]["payload"] == {"stageId": "stage-2"}
    assert result["current"]["state"] == "confirmed"


def test_replace_tail_preserves_active_stage_and_confirms_same_cook_exact_new_graph() -> None:
    initial = active_two_stage_state()
    first = run_scenario({"state": initial, "actions": [{"type": "replace"}]})
    frame = first["sent"][0]["frame"]
    assert frame["command"] == "CMD_APO_UPDATE_COOK_STAGES"
    graph = frame["payload"]["payload"]["stages"]
    assert graph[0] == initial["cook"]["stages"][0]
    assert graph[1]["do"]["temperatureBulbs"] == {
        "mode": "dry",
        "dry": {"setpoint": {"celsius": 70}},
    }
    confirmed = active_two_stage_state("2026-08-24T00:00:01.000Z")
    confirmed["cook"]["stages"] = graph

    reordered = json.loads(json.dumps(confirmed))
    reordered["cook"]["stages"] = list(reversed(reordered["cook"]["stages"]))
    result = run_scenario(
        {
            "state": initial,
            "actions": [
                {"type": "replace"},
                {"type": "state", "state": reordered},
            ],
        }
    )
    assert result["current"]["state"] == "sent"

    result = run_scenario(
        {
            "state": initial,
            "actions": [
                {"type": "replace"},
                {"type": "state", "state": confirmed},
            ],
        }
    )
    assert result["current"]["state"] == "confirmed"


def exact_start_state(cook: dict[str, Any], timestamp: str) -> dict[str, Any]:
    return {
        "updatedTimestamp": timestamp,
        "state": {"mode": "cook"},
        "cook": {
            "cookId": cook["cookId"],
            "activeStageId": cook["stages"][0]["id"],
            "activeStageIndex": 0,
            "activeStageMode": "running",
            "stages": cook["stages"],
        },
        "nodes": {"timer": {"mode": "running", "initial": 1800}},
    }


def run_history_scenario(spec: dict[str, Any]) -> dict[str, Any]:
    """Like run_scenario but also returns the arbiter's bounded operation history."""
    script = r"""
const { CommandArbiter } = require(process.argv[1]);
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => input += chunk);
process.stdin.on('end', () => {
  const spec = JSON.parse(input || '{}');
  const sent = [];
  const socket = (name) => ({
    readyState: 1,
    send(body) { sent.push({transport: name, frame: JSON.parse(body)}); },
  });
  let uuid = 0;
  let wall = spec.clockStart ? Date.parse(spec.clockStart) : 1_000_000;
  const arbiter = new CommandArbiter({
    uuid: () => `uuid-${++uuid}`, now: () => 1000, wallNow: () => wall,
  });
  arbiter.setTransport('app', socket('app'));
  arbiter.setTransport('pat', socket('pat'));
  arbiter.setIdentity('oven-test');
  arbiter.setAppAuth({state: 'app', expiresAt: 5000});
  if (spec.state) arbiter.acceptState(spec.state);
  const results = [];
  const inhibited = [];
  for (const action of spec.actions || []) {
    if (action.type === 'start') results.push(arbiter.startPreset(action.id));
    else if (action.type === 'stop') results.push(arbiter.stop());
    else if (action.type === 'response') {
      results.push(arbiter.acceptResponse(action.transport, action.frame));
    }
    else if (action.type === 'state') {
      const state = action.state;
      if (action.fromSentCook) {
        const cook = sent[action.fromSentCook - 1].frame.payload.payload;
        state.cook = {
          cookId: cook.cookId, activeStageId: cook.stages[0].id, activeStageIndex: 0,
          activeStageMode: 'running', stages: JSON.parse(JSON.stringify(cook.stages)),
        };
        if (action.mutate === 'fan0') state.cook.stages[0].do.fan.speed = 0;
        if (action.mutate === 'wrongCook') state.cook.cookId = 'different';
        if (action.mutate === 'idleTimer') state.nodes.timer.mode = 'idle';
      }
      results.push(arbiter.acceptState(state));
    }
    else if (action.type === 'expire') results.push(arbiter.expireCurrent(action.reason));
    else if (action.type === 'advance_wall') { wall += action.ms; results.push(null); }
    inhibited.push(arbiter.startInhibited);
  }
  process.stdout.write(JSON.stringify({
    sent, results, inhibited, current: arbiter.currentResult(),
    history: arbiter.recentOperations(),
    status: (spec.lookup || []).map((id) => arbiter.operationStatus(id)),
  }));
});
"""
    result = subprocess.run(
        [NODE, "-e", script, str(OPERATIONS)],
        input=json.dumps(spec),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def running_state(timestamp: str) -> dict[str, Any]:
    return {
        "updatedTimestamp": timestamp,
        "state": {"mode": "cook"},
        "nodes": {"timer": {"mode": "running", "initial": 1800}},
    }


def test_timed_out_start_is_reconciled_late_by_exact_state_and_keeps_timeout_evidence() -> None:
    result = run_history_scenario(
        {
            "state": idle_state(),
            "actions": [
                {"type": "start", "id": "dry-hold-90-30-now"},
                {
                    "type": "response",
                    "transport": "app",
                    "frame": {
                        "command": "RESPONSE",
                        "requestId": "uuid-1",
                        "payload": {"status": "ok"},
                    },
                },
                {"type": "expire", "reason": "confirmation_timeout"},
                {
                    "type": "state",
                    "fromSentCook": 1,
                    "state": running_state("2026-08-24T00:00:05.000Z"),
                },
            ],
            "lookup": ["uuid-1"],
        }
    )
    assert len(result["sent"]) == 1
    assert result["results"][2]["state"] == "outcome_unknown"
    assert result["inhibited"][2] is True
    assert result["inhibited"][3] is False, "a proven exact outcome lifts the inhibition it caused"
    status = result["status"][0]
    assert status["operation_id"] == "uuid-1"
    assert status["state"] == "confirmed"
    assert status["reason"] == "late_exact_cook_graph"
    assert status["diagnostics"]["timeout_reason"] == "confirmation_timeout"
    assert status["diagnostics"]["reconciliation"] == "late_confirmed_after_timeout"
    assert status["diagnostics"]["mismatch_paths"] == []
    assert result["current"]["state"] == "confirmed"


def test_late_mismatch_exposes_static_field_paths_only_and_keeps_inhibition() -> None:
    result = run_history_scenario(
        {
            "state": idle_state(),
            "actions": [
                {"type": "start", "id": "dry-hold-90-30-now"},
                {"type": "expire", "reason": "confirmation_timeout"},
                {
                    "type": "state",
                    "fromSentCook": 1,
                    "mutate": "fan0",
                    "state": running_state("2026-08-24T00:00:05.000Z"),
                },
                {
                    "type": "state",
                    "fromSentCook": 1,
                    "mutate": "idleTimer",
                    "state": running_state("2026-08-24T00:00:06.000Z"),
                },
            ],
            "lookup": ["uuid-1"],
        }
    )
    status = result["status"][0]
    assert status["state"] == "outcome_unknown"
    assert status["reason"] == "confirmation_timeout"
    assert result["inhibited"][-1] is True
    # Paths name the disagreeing field, never its expected/actual value and never
    # a dynamic identifier key; the last evaluation wins and is bounded.
    assert status["diagnostics"]["mismatch_paths"] == ["nodes.timer.mode"]
    assert status["diagnostics"]["mismatch_history"][0] == ["cook.stages[0].do.fan.speed"]
    serialized = json.dumps(status)
    assert "uuid" not in serialized.replace("uuid-1", "")
    assert "90" not in json.dumps(status["diagnostics"])


def test_earlier_mismatch_paths_survive_a_later_exact_late_confirmation() -> None:
    result = run_history_scenario(
        {
            "state": idle_state(),
            "actions": [
                {"type": "start", "id": "dry-hold-90-30-now"},
                {"type": "expire", "reason": "confirmation_timeout"},
                {
                    "type": "state",
                    "fromSentCook": 1,
                    "mutate": "fan0",
                    "state": running_state("2026-08-24T00:00:05.000Z"),
                },
                {
                    "type": "state",
                    "fromSentCook": 1,
                    "state": running_state("2026-08-24T00:00:06.000Z"),
                },
            ],
            "lookup": ["uuid-1"],
        }
    )
    status = result["status"][0]
    assert status["state"] == "confirmed"
    assert status["reason"] == "late_exact_cook_graph"
    assert status["diagnostics"]["mismatch_paths"] == []
    assert status["diagnostics"]["mismatch_history"] == [["cook.stages[0].do.fan.speed"]]
    assert status["diagnostics"]["timeout_reason"] == "confirmation_timeout"


def test_late_telemetry_for_a_superseded_operation_cannot_confirm_it_or_touch_the_new_one() -> None:
    result = run_history_scenario(
        {
            "clockStart": "2026-08-24T00:00:00.000Z",
            "state": idle_state(),
            "actions": [
                {"type": "start", "id": "dry-hold-90-30-now"},
                {"type": "expire", "reason": "confirmation_timeout"},
                {"type": "stop"},
                {"type": "advance_wall", "ms": 6000},
                {"type": "state", "state": idle_state("2026-08-24T00:00:06.000Z")},
                {"type": "start", "id": "dry-preheat-180"},
                {"type": "advance_wall", "ms": 1000},
                {
                    "type": "state",
                    "fromSentCook": 1,
                    "state": running_state("2026-08-24T00:00:07.000Z"),
                },
            ],
            "lookup": ["uuid-1"],
        }
    )
    first = result["status"][0]
    assert first["state"] == "outcome_unknown"
    assert first["diagnostics"]["superseded_by"] == "stop"
    assert result["current"]["operation"] == "start"
    assert result["current"]["state"] == "sent"
    assert result["current"]["operation_id"] != "uuid-1"


def test_late_reconciliation_window_is_bounded() -> None:
    result = run_history_scenario(
        {
            "state": idle_state(),
            "actions": [
                {"type": "start", "id": "dry-hold-90-30-now"},
                {"type": "expire", "reason": "confirmation_timeout"},
                {"type": "advance_wall", "ms": 600_000},
                {
                    "type": "state",
                    "fromSentCook": 1,
                    "state": running_state("2026-08-24T00:00:05.000Z"),
                },
            ],
            "lookup": ["uuid-1"],
        }
    )
    status = result["status"][0]
    assert status["state"] == "outcome_unknown"
    assert status["diagnostics"]["reconciliation"] == "window_closed"
    assert result["inhibited"][-1] is True


@pytest.mark.parametrize(
    ("payload", "state", "reason", "provider_status"),
    [
        ({"status": "error"}, "rejected", "provider_denied", "error"),
        ({"status": "unauthorized"}, "rejected", "provider_denied", "unauthorized"),
        ({}, "outcome_unknown", "provider_response_unrecognized", "missing"),
        ({"status": 42}, "outcome_unknown", "provider_response_unrecognized", "unrecognized"),
        (
            {"status": "weird-vendor-token"},
            "outcome_unknown",
            "provider_response_unrecognized",
            "unrecognized",
        ),
    ],
)
def test_only_recognized_explicit_provider_rejection_is_rejected_otherwise_unknown(
    payload: dict[str, Any], state: str, reason: str, provider_status: str
) -> None:
    result = run_history_scenario(
        {
            "state": idle_state(),
            "actions": [
                {"type": "start", "id": "dry-preheat-180"},
                {
                    "type": "response",
                    "transport": "app",
                    "frame": {"command": "RESPONSE", "requestId": "uuid-1", "payload": payload},
                },
            ],
            "lookup": ["uuid-1"],
        }
    )
    status = result["status"][0]
    assert status["state"] == state
    assert status["reason"] == reason
    assert status["diagnostics"]["provider_status"] == provider_status
    assert "weird" not in json.dumps(status)
    assert result["inhibited"][-1] is (state == "outcome_unknown")


def test_history_is_bounded_and_retains_older_operations_after_later_rejections() -> None:
    actions: list[dict[str, Any]] = [{"type": "start", "id": "dry-preheat-180"}]
    actions.append({"type": "expire", "reason": "confirmation_timeout"})
    for _ in range(20):
        actions.append({"type": "start", "id": "dry-preheat-180"})  # start_inhibited rejections
    result = run_history_scenario({"state": idle_state(), "actions": actions, "lookup": ["uuid-1"]})
    assert result["status"][0]["operation_id"] == "uuid-1"
    assert result["status"][0]["state"] == "outcome_unknown"
    assert len(result["history"]) <= 16


def test_command_mismatch_vocabulary_is_unchanged_and_telemetry_vocabulary_is_opt_in() -> None:
    """Conflict naming may use the wider telemetry allowlist; command matching
    keeps its narrower one, and neither ever admits an unlisted key."""
    script = r"""
const { mismatchPaths, TELEMETRY_PATH_TOKENS } = require(process.argv[1]);
const actual = {
  nodes: {heatingElements: {top: {watts: 0}}, fan: {speed: 0}},
  systemInfo: {firmwareVersion: '1', vendorX: 1},
};
const expected = {
  nodes: {heatingElements: {top: {watts: 9}}, fan: {speed: 9}},
  systemInfo: {firmwareVersion: '2', vendorX: 2},
};
process.stdout.write(JSON.stringify({
  command: mismatchPaths(actual, expected, '', []),
  telemetry: mismatchPaths(actual, expected, '', [], TELEMETRY_PATH_TOKENS),
}));
"""
    result = subprocess.run(
        [NODE, "-e", script, str(OPERATIONS)], text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr
    parsed = json.loads(result.stdout)
    assert parsed["command"] == ["nodes.heatingElements.top.?", "nodes.fan.speed", "?.?", "?.?"]
    assert parsed["telemetry"] == [
        "nodes.heatingElements.top.watts",
        "nodes.fan.speed",
        "systemInfo.firmwareVersion",
        "systemInfo.?",
    ]
    assert "vendorX" not in result.stdout
