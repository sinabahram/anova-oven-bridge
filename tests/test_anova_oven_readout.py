"""STOP from the oven's processed list, timer changes, the status readout, waiting routes.

Measured on the appliance on 2026-12-05: the oven reports idle with a STOP's id
processed within a second, while its element readings repeat the last value from
the cook until its next idle report about thirty seconds later. A timer change
only works as a rewrite of the cook's stages, in a different shape for each
state the timer can be in. Six of about 800 captured reports, all during a
cook, carried a dry-bulb reading of exactly zero. Fixture transports only; never
the real bridge.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
LOCAL = REPO
MAIN = LOCAL / "lib/main.js"
OPERATIONS = LOCAL / "lib/operations.js"
CLI = LOCAL / "bin/anova-oven-control"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")

KEY = "nodes.temperatureBulbs.dry.current.celsius"
UPDATE = "CMD_APO_UPDATE_COOK_STAGES"
F350 = (350 - 32) * 5 / 9


def node(script: str, *args: str, stdin: str | None = None) -> dict[str, Any]:
    completed = subprocess.run(
        [NODE, "-e", script, *args],
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
        input=stdin,
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


# ------------------------------------------------------------------- STOP

STALE_WATTS = {"top": {"on": True, "watts": 400}, "bottom": {"on": True, "watts": 300}}
ZERO_WATTS = {name: {"on": False, "watts": 0} for name in ("top", "bottom", "rear")}


def stop_scenario(**sample: Any) -> dict[str, Any]:
    """STOP a running cook, then deliver one later sample described by `sample`."""
    script = r"""
const { CommandArbiter } = require(process.argv[1]);
const spec = JSON.parse(process.argv[2]);
const sent = [];
let uuid = 0;
let wall = Date.parse('2026-12-05T17:23:44.000Z');
const clocks = {now: () => 1000, wallNow: () => wall};
const arbiter = new CommandArbiter({uuid: () => `id-${++uuid}`, ...clocks});
const socket = () => ({readyState: 1, send: (body) => sent.push(JSON.parse(body))});
arbiter.setTransport('app', socket());
arbiter.setTransport('pat', socket());
arbiter.setIdentity('oven-test');
arbiter.setAppAuth({state: 'app', expiresAt: 5000});
arbiter.acceptState({updatedTimestamp: '2026-12-05T17:23:40.000Z', state: {mode: 'cook'},
  nodes: {timer: {mode: 'idle'}}, cook: {cookId: 'cook-1', activeStageIndex: 0, stages: []}});
const first = arbiter.stop();
const requestId = sent[0].requestId;
wall += spec.after_ms;
const state = {updatedTimestamp: new Date(wall - 50).toISOString(),
  state: {mode: spec.mode || 'idle'},
  nodes: {timer: {mode: 'idle'}, heatingElements: {rear: {on: false, watts: 0}, ...spec.elements}}};
if (spec.processed === 'listed') state.state.processedCommandIds = ['report-1', requestId, 'older'];
if (spec.processed === 'other') state.state.processedCommandIds = ['report-1', 'older'];
if (spec.mode === 'cook') state.cook = {cookId: 'cook-1', activeStageIndex: 0, stages: []};
arbiter.acceptState(state);
process.stdout.write(JSON.stringify({first, commands: sent.map((frame) => frame.command),
  record: arbiter.view(arbiter.result), pending: arbiter.pendingStop !== null,
  inhibited: arbiter.startInhibited}));
"""
    return node(script, str(OPERATIONS), json.dumps(sample))


def test_stop_is_confirmed_as_soon_as_the_oven_lists_it_and_reports_idle() -> None:
    result = stop_scenario(after_ms=1000, processed="listed", elements=STALE_WATTS)
    assert result["commands"] == ["CMD_APO_STOP"]
    record = result["record"]
    assert (record["state"], record["reason"]) == ("confirmed", "fresh_idle_stop_processed")
    assert record["evidence"] == "stop_processed_idle_no_session_no_timer"
    assert record["diagnostics"]["device_processed"] is True
    assert result["pending"] is False
    assert result["inhibited"] is False


def test_stop_with_zero_power_keeps_its_stronger_reason() -> None:
    result = stop_scenario(after_ms=1000, processed="listed", elements=ZERO_WATTS)
    record = result["record"]
    assert (record["state"], record["reason"]) == ("confirmed", "fresh_idle_zero_power")
    assert record["evidence"] == "idle_no_session_no_timer_zero_element_watts"


@pytest.mark.parametrize(
    ("sample", "state", "reason"),
    [
        # Inside the clock-uncertainty window and not listed: the sample proves nothing.
        ({"after_ms": 1000, "processed": "other", "elements": STALE_WATTS}, "sent", "frame_sent"),
        ({"after_ms": 1000, "processed": None, "elements": ZERO_WATTS}, "sent", "frame_sent"),
        # Late enough for the clock rule, not listed, readings not zero: keep waiting.
        (
            {"after_ms": 6000, "processed": "other", "elements": STALE_WATTS},
            "acknowledged",
            "semantic_idle_zero_pending",
        ),
        # Listed, but the oven still reports a cook.
        (
            {"after_ms": 1000, "processed": "listed", "elements": ZERO_WATTS, "mode": "cook"},
            "sent",
            "frame_sent",
        ),
    ],
)
def test_stop_is_not_confirmed_without_that_evidence(
    sample: dict[str, Any], state: str, reason: str
) -> None:
    result = stop_scenario(**sample)
    assert (result["record"]["state"], result["record"]["reason"]) == (state, reason)
    assert result["pending"] is True


# ------------------------------------------------------------ timer changes

TIMER_SCRIPT = r"""
const { CommandArbiter } = require(process.argv[1]);
const spec = JSON.parse(process.argv[2]);
const sent = [];
let uuid = 0;
let wall = Date.parse(spec.wall || '2026-12-05T15:00:41.000Z');
const arbiter = new CommandArbiter({uuid: () => `id-${++uuid}`, now: () => 1000,
  wallNow: () => wall});
const socket = () => ({readyState: 1, send: (body) => sent.push(JSON.parse(body))});
arbiter.setTransport('app', socket());
arbiter.setTransport('pat', socket());
arbiter.setIdentity('oven-test');
arbiter.setAppAuth({state: 'app', expiresAt: 5000});
const report = (second, cook, timer) => ({
  updatedTimestamp: `2026-12-05T15:00:${second}.000Z`,
  state: {mode: 'cook'}, nodes: {timer}, cook: {cookId: 'cook-1', ...cook}});
arbiter.acceptState(report(40, spec.before.cook, spec.before.timer));
const first = arbiter.setTimer(...spec.call);
const stages = sent.length ? sent[0].payload.payload.stages : null;
if (spec.after) {
  // The oven reports what it was sent, without these two fields.
  const reported = (stages || spec.before.cook.stages)
    .map(({description, rackPosition, ...stage}) => stage);
  if (spec.after.dropLast) reported.pop();
  const cook = {...spec.before.cook, stages: reported};
  if (spec.after.advance) {
    cook.activeStageIndex += 1;
    cook.activeStageId = reported[cook.activeStageIndex].id;
  }
  if (spec.after.stageMode) cook.activeStageMode = spec.after.stageMode;
  wall += 2000;
  arbiter.acceptState(report(42, cook, spec.after.timer));
}
const record = arbiter.view(arbiter.result);
const command = sent.length ? sent[0].command : null;
process.stdout.write(JSON.stringify({first, command, frames: sent.length, stages, record}));
"""

PREHEATED = {"conditions": {"and": {KEY: {">=": 200}}}}
TIMER_DONE = {"conditions": {"and": {"nodes.timer.mode": {"=": "completed"}}}}
NEVER: dict[str, Any] = {"conditions": {"and": {}}}
OFF_STAGE = {"id": "stage-off", "do": {"type": "stop"}, "exit": NEVER}
CONFIRMED = ("confirmed", "fresh_timer_match")


def timed_stage(initial: int | None, stage_id: str = "stage-1") -> dict[str, Any]:
    """A dry stage at 200 C as the oven reports it, with or without a timer of its own."""
    action: dict[str, Any] = {
        "type": "cook",
        "temperatureBulbs": {"mode": "dry", "dry": {"setpoint": {"celsius": 200}}},
    }
    if initial is None:
        return {"id": stage_id, "do": action, "exit": NEVER}
    action["timer"] = {"initial": initial, "entry": PREHEATED}
    return {"id": stage_id, "do": action, "entry": PREHEATED, "exit": TIMER_DONE}


def running_cook(stages: list[dict[str, Any]], mode: str = "running") -> dict[str, Any]:
    return {
        "activeStageIndex": 0,
        "activeStageId": stages[0]["id"],
        "activeStageMode": mode,
        "stages": stages,
    }


def timer_scenario(
    cook: dict[str, Any],
    timer: dict[str, Any],
    call: list[Any],
    after: dict[str, Any] | None = None,
    wall: str | None = None,
) -> dict[str, Any]:
    """Set the timer on `cook`, whose countdown node reads `timer`; then one report."""
    spec = {"before": {"cook": cook, "timer": timer}, "call": call, "after": after, "wall": wall}
    return node(TIMER_SCRIPT, str(OPERATIONS), json.dumps(spec))


def outcome(result: dict[str, Any]) -> tuple[str, str]:
    return result["record"]["state"], result["record"]["reason"]


def test_timer_waiting_for_preheat_gets_its_new_length_and_keeps_waiting() -> None:
    # Measured 2026-12-05: CMD_APO_SET_TIMER here left the countdown `completed`,
    # the stage's own exit condition, and the cook ended when the oven was hot.
    result = timer_scenario(
        running_cook([timed_stage(300)], "entering"),
        {"mode": "idle", "initial": 300},
        [120],
        after={"timer": {"mode": "idle", "initial": 120}},
    )
    assert result["command"] == UPDATE
    assert result["stages"] == [timed_stage(120)]
    assert outcome(result) == CONFIRMED


@pytest.mark.parametrize(
    ("wall", "started", "length"),
    [
        (None, "2026-12-05T15:00:20.000Z", 141),  # 21 s on the wall clock since it started
        ("2026-12-05T19:00:00.000Z", "2026-12-05T15:00:20.000Z", 140),  # clocks disagree: report
        (None, None, 120),  # no start time reported: nothing to add
    ],
)
def test_timer_that_is_counting_gets_the_elapsed_seconds_added(
    wall: str | None, started: str | None, length: int
) -> None:
    # The oven counts a stage timer from the moment it started, not from the change.
    counting = {"mode": "running", "initial": 300, "startedAtTimestamp": started}
    result = timer_scenario(
        running_cook([timed_stage(300)]),
        counting,
        [120],
        after={"timer": {**counting, "initial": length}},
        wall=wall,
    )
    assert result["stages"] == [timed_stage(length)]
    assert outcome(result) == CONFIRMED


@pytest.mark.parametrize("finished", [{"mode": "idle"}, {"mode": "completed", "initial": 300}])
def test_more_time_after_the_timer_finished_is_a_copy_of_the_stage(
    finished: dict[str, Any],
) -> None:
    # Measured 2026-12-05: a new length on a finished stage timer did nothing. The
    # oven moves on to a stage placed behind the finished one at once.
    cook = running_cook([timed_stage(300)])
    moved = {"timer": {"mode": "running", "initial": 600}, "advance": True}
    result = timer_scenario(cook, finished, [600], after=moved)
    assert result["stages"] == [timed_stage(300), timed_stage(600, "id-1")]
    assert outcome(result) == CONFIRMED
    stayed = timer_scenario(cook, finished, [600], after={"timer": {"mode": "idle"}})
    assert stayed["record"]["state"] == "sent"
    assert stayed["record"]["diagnostics"]["mismatch_paths"] == ["nodes.timer.initial"]


def test_timer_can_also_make_the_cook_switch_itself_off() -> None:
    cook = running_cook([timed_stage(None)])
    running = {"mode": "running", "initial": 900}
    result = timer_scenario(cook, {"mode": "idle"}, [900, "off"], after={"timer": running})
    first, last = result["stages"]
    assert first == timed_stage(900)
    assert (last["do"]["type"], last["title"], last["exit"]) == ("stop", "Off", NEVER)
    assert outcome(result) == CONFIRMED
    lost = {"timer": running, "dropLast": True}
    partial = timer_scenario(cook, {"mode": "idle"}, [900, "off"], after=lost)
    assert partial["record"]["state"] == "sent"
    assert partial["record"]["diagnostics"]["mismatch_paths"] == ["cook.stages.length"]


def test_timer_can_also_make_the_cook_hold_instead_of_switching_off() -> None:
    cook = running_cook([timed_stage(300), OFF_STAGE], "entering")
    waiting = {"mode": "idle", "initial": 300}
    after = {"timer": {"mode": "idle", "initial": 120}}
    result = timer_scenario(cook, waiting, [120, "hold"], after=after)
    assert result["stages"] == [timed_stage(120)]
    assert outcome(result) == CONFIRMED
    kept = timer_scenario(cook, waiting, [120], after=after)
    assert kept["stages"] == [timed_stage(120), OFF_STAGE]
    assert outcome(kept) == CONFIRMED


def test_a_completed_countdown_is_never_taken_for_a_timer_change() -> None:
    # What CMD_APO_SET_TIMER produced on the appliance; no rewrite produces it.
    result = timer_scenario(
        running_cook([timed_stage(300)], "entering"),
        {"mode": "idle", "initial": 300},
        [120],
        after={"timer": {"mode": "completed", "initial": 0}},
    )
    assert result["record"]["state"] == "sent"
    assert result["record"]["diagnostics"]["mismatch_paths"] == ["nodes.timer.initial"]


@pytest.mark.parametrize(
    ("stage_mode", "timer"),
    [
        # Counting, 21 s gone: the time left goes from 279 s to 399 s.
        (
            "running",
            {"mode": "running", "initial": 300, "startedAtTimestamp": "2026-12-05T15:00:20.000Z"},
        ),
        ("entering", {"mode": "idle", "initial": 300}),  # still waiting for preheat
    ],
)
def test_added_time_lengthens_the_timer_the_stage_already_has(
    stage_mode: str, timer: dict[str, Any]
) -> None:
    # The oven counts from where the countdown started, so a longer length is more time left.
    result = timer_scenario(
        running_cook([timed_stage(300)], stage_mode),
        timer,
        [120, None, True],
        after={"timer": {**timer, "initial": 420}},
    )
    assert result["command"] == UPDATE
    assert result["stages"] == [timed_stage(420)]
    assert outcome(result) == CONFIRMED


def test_added_time_never_passes_the_longest_timer_the_oven_takes() -> None:
    counting = {"mode": "running", "initial": 359900}
    result = timer_scenario(
        running_cook([timed_stage(359900)]),
        counting,
        [600, None, True],
        after={"timer": {**counting, "initial": 359940}},
    )
    assert result["stages"] == [timed_stage(359940)]
    assert outcome(result) == CONFIRMED


def test_added_time_with_nothing_to_lengthen_is_a_timer_of_that_length() -> None:
    # After the countdown finished: a copy of the stage, as for a new length.
    done = running_cook([timed_stage(300)])
    moved = {"timer": {"mode": "running", "initial": 300}, "advance": True}
    after_end = timer_scenario(
        done, {"mode": "completed", "initial": 300}, [300, None, True], after=moved
    )
    assert after_end["stages"] == [timed_stage(300), timed_stage(300, "id-1")]
    assert outcome(after_end) == CONFIRMED
    # On a cook that never had one: the stage gets its first timer.
    plain = running_cook([timed_stage(None)])
    counting = {"timer": {"mode": "running", "initial": 300}}
    first = timer_scenario(plain, {"mode": "idle"}, [300, "off", True], after=counting)
    stage, last = first["stages"]
    assert stage == timed_stage(300)
    assert last["do"]["type"] == "stop"
    assert outcome(first) == CONFIRMED


PROBE_STAGE = {
    **timed_stage(None),
    "exit": {"conditions": {"and": {"nodes.temperatureProbe.current.celsius": {">=": 60}}}},
}
SIX_STAGES = [timed_stage(300), *(timed_stage(300, f"stage-{n}") for n in range(2, 7))]


@pytest.mark.parametrize(
    ("stages", "call", "reason"),
    [
        ([PROBE_STAGE], [900], "stage_ends_without_timer"),
        ([OFF_STAGE], [900], "cook_state_incoherent"),
        (SIX_STAGES, [900], "too_many_stages"),  # the copy would be a seventh
        (
            [timed_stage(None), timed_stage(None, "stage-2")],
            [900, "off"],
            "when_done_off_needs_timer",
        ),
    ],
)
def test_timer_change_is_refused_before_anything_is_sent(
    stages: list[dict[str, Any]], call: list[Any], reason: str
) -> None:
    result = timer_scenario(running_cook(stages), {"mode": "idle"}, call)
    assert result["first"] == {"state": "rejected", "reason": reason}
    assert result["frames"] == 0


# ----------------------------------------------------------------- readout


def oven_state(**extra: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "updatedTimestamp": "2026-12-05T15:00:00.000Z",
        "state": {"mode": "idle", "temperatureUnit": "F"},
        "nodes": {
            "temperatureBulbs": {"mode": "dry", "dry": {"current": {"celsius": 111.6}}},
            "timer": {"mode": "idle"},
            "door": {"closed": True},
            "doorLamp": {"on": False},
            "waterTank": {"low": False, "empty": False, "removed": False},
            "temperatureProbe": {"connected": False},
        },
    }
    state["nodes"].update(extra.get("nodes", {}))
    if "cook" in extra:
        state["state"]["mode"] = "cook"
        state["cook"] = extra["cook"]
    return state


def readout(state: Any) -> Any:
    script = r"""
const { readout } = require(process.argv[1]);
process.stdout.write(JSON.stringify({value: readout(JSON.parse(process.argv[2]))}));
"""
    return node(script, str(MAIN), json.dumps(state))["value"]


def test_readout_counts_the_time_left_from_when_the_countdown_started() -> None:
    # The oven reports when the countdown started, not how long it has run.
    started = {"mode": "running", "initial": 300, "startedAtTimestamp": "2026-12-05T14:58:20.000Z"}
    assert readout(oven_state(nodes={"timer": started}))["timer"] == {
        "mode": "running",
        "remaining_seconds": 200,
        "initial_seconds": 300,
    }


GLITCH_SCRIPT = r"""
const { holdTemperatureGlitch } = require(process.argv[1]);
const memory = {};
const out = [];
for (const [ms, dry, wet] of JSON.parse(process.argv[2])) {
  const bulbs = {dry: {current: {celsius: dry}}, wet: {current: {celsius: wet}}};
  const held = holdTemperatureGlitch({nodes: {temperatureBulbs: bulbs}}, memory, ms);
  out.push([bulbs.dry.current.celsius, bulbs.wet.current.celsius, held]);
}
process.stdout.write(JSON.stringify({out}));
"""


def held_readings(samples: list[list[float]]) -> list[list[float]]:
    """Each sample is [ms, dry, wet]; each result is [dry, wet, readings held]."""
    out: list[list[float]] = node(GLITCH_SCRIPT, str(MAIN), json.dumps(samples))["out"]
    return out


def test_a_single_zero_reading_between_ordinary_ones_is_held() -> None:
    # Measured 2026-12-05: 207.8, 0, 206.35 one second apart, six times in about 800 reports.
    samples = [[0, 207.8, 189.9], [1000, 0, 189.9], [2000, 206.35, 0]]
    assert held_readings(samples) == [[207.8, 189.9, 0], [207.8, 189.9, 1], [206.35, 189.9, 1]]


@pytest.mark.parametrize(
    ("samples", "last"),
    [
        ([[0, 0, 0]], [0, 0, 0]),  # nothing earlier to hold
        ([[0, 4.0, 4.0], [1000, 0, 0]], [0, 0, 0]),  # a cold cavity can read zero
        ([[0, 200, 150], [130000, 0, 150]], [0, 150, 0]),  # too long since the last reading
        # A reading that stays at zero is a sensor fault and must show.
        (
            [[0, 200, 150], [1000, 0, 150], [2000, 0, 150], [3000, 0, 150], [4000, 0, 150]],
            [0, 150, 0],
        ),
    ],
)
def test_a_zero_reading_that_could_be_real_is_let_through(
    samples: list[list[float]], last: list[float]
) -> None:
    assert held_readings(samples)[-1] == last


def test_readout_of_an_idle_oven_is_what_its_display_would_say() -> None:
    assert readout(oven_state()) == {
        "mode": "idle",
        "display_unit": "F",
        "temperature": {"c": 111.6, "f": 233},
        "timer": {"mode": "idle", "remaining_seconds": None, "initial_seconds": None},
        "door": "closed",
        "door_light": "off",
        "water": "ok",
    }
    assert readout(None) is None


STEAM_BAKE_STAGE = {
    "id": "stage-1",
    "do": {
        "type": "cook",
        "fan": {"speed": 100},
        "heatingElements": {"top": {"on": False}, "bottom": {"on": False}, "rear": {"on": True}},
        "temperatureBulbs": {"mode": "dry", "dry": {"setpoint": {"celsius": 176.66667}}},
        "steamGenerators": {"mode": "steam-percentage", "steamPercentage": {"setpoint": 30}},
        "temperatureProbe": {"setpoint": {"celsius": 60}},
        "timer": {"initial": 1200, "entry": {"conditions": {"and": {KEY: {">=": 176.66667}}}}},
    },
}
STOP_STAGE = {"id": "stage-2", "do": {"type": "stop"}}


def test_readout_of_a_cook_names_its_settings_progress_and_ending() -> None:
    cook = {
        "cookId": "cook-1",
        "activeStageIndex": 0,
        "activeStageId": "stage-1",
        "activeStageMode": "entering",
        "stages": [STEAM_BAKE_STAGE, STOP_STAGE],
    }
    nodes = {
        "timer": {"mode": "idle", "initial": 1200},
        "doorLamp": {"on": True},
        "temperatureProbe": {"connected": True, "current": {"celsius": 21.5}},
    }
    result = readout(oven_state(cook=cook, nodes=nodes))
    assert result["mode"] == "cook"
    assert result["door_light"] == "on"
    assert result["probe"] == {"c": 21.5, "f": 71}
    assert result["timer"] == {"mode": "idle", "remaining_seconds": None, "initial_seconds": 1200}
    assert result["cook"] == {
        "stage": 1,
        "stages": 1,
        "stage_state": "entering",
        "at_temperature": False,
        "target": {"c": 176.7, "f": 350},
        "bulb": "dry",
        "elements": "rear",
        "fan": 100,
        "steam_percent": 30,
        "steam_mode": "steam-percentage",
        "stage_timer_seconds": 1200,
        "timer_starts": "when-preheated",
        "probe_target": {"c": 60, "f": 140},
        "when_done": "off",
    }


def test_readout_of_a_plain_bake_that_has_reached_temperature() -> None:
    stage = {
        "id": "stage-1",
        "do": {
            "type": "cook",
            "fan": {"speed": 0},
            "heatingElements": {"top": {"on": True}, "bottom": {"on": True}, "rear": {"on": False}},
            "temperatureBulbs": {"mode": "dry", "dry": {"setpoint": {"celsius": 112}}},
            "timer": {"initial": 600},
        },
    }
    cook = {"cookId": "c", "activeStageIndex": 0, "activeStageMode": "running", "stages": [stage]}
    nodes = {"timer": {"mode": "running", "initial": 600, "current": 150}}
    result = readout(oven_state(cook=cook, nodes=nodes))
    assert result["timer"] == {"mode": "running", "remaining_seconds": 450, "initial_seconds": 600}
    assert result["cook"]["at_temperature"] is True
    assert result["cook"]["elements"] == "top+bottom"
    assert (result["cook"]["steam_percent"], result["cook"]["steam_mode"]) == (0, None)
    assert result["cook"]["timer_starts"] == "immediately"
    assert result["cook"]["when_done"] == "hold"
    assert "probe_target" not in result["cook"]


@pytest.mark.parametrize(
    ("tank", "word"),
    [
        ({"low": True}, "low"),
        ({"low": True, "empty": True}, "empty"),
        ({"empty": True, "removed": True}, "removed"),
    ],
)
def test_readout_names_the_water_tank_state(tank: dict[str, bool], word: str) -> None:
    assert readout(oven_state(nodes={"waterTank": tank}))["water"] == word


def test_status_document_carries_the_readout_only_while_the_oven_is_reachable() -> None:
    script = r"""
const { Bridge } = require(process.argv[1]);
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;
const bridge = new Bridge({ANOVA_PAT: 'synthetic', HASS_TOKEN: 'synthetic'}, {});
bridge.latest = JSON.parse(process.argv[2]);
bridge.available = true;
const reachable = bridge.statusSummary({}).readout;
bridge.available = false;
write(JSON.stringify({reachable, unreachable: bridge.statusSummary({}).readout}));
process.exit(0);
"""
    result = node(script, str(MAIN), json.dumps(oven_state()))
    assert result["reachable"]["mode"] == "idle"
    assert result["unreachable"] is None


def cli_status(tmp_path: Path, document: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat()
    base = {"available": True, "updated": now, "last_seen": now, "device_updated": now}
    (tmp_path / "status.json").write_text(json.dumps({**base, **document}), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HASS_", "ANOVA_"))}
    env.update(
        ANOVA_OVEN_ENV_FILE=str(tmp_path / "missing.env"),
        ANOVA_BRIDGE_STATUS_FILE=str(tmp_path / "status.json"),
    )
    completed = subprocess.run(
        [NODE, str(CLI), "status"], capture_output=True, text=True, env=env, timeout=10
    )
    assert completed.stderr == ""
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


def entities(mode: str, watts: str) -> dict[str, str]:
    return {
        "binary_sensor.kitchen_anova_oven_data_fresh": "on",
        "sensor.kitchen_anova_oven_mode": mode,
        "sensor.kitchen_anova_oven_element_power": watts,
    }


def test_cli_status_passes_the_readout_through(tmp_path: Path) -> None:
    document = {"entities": entities("cook", "1600"), "readout": {"mode": "cook", "cook": {}}}
    result = cli_status(tmp_path, document)
    assert result["readout"] == {"mode": "cook", "cook": {}}
    assert "element_power_note" not in result
    assert "readout" not in cli_status(tmp_path, {"entities": entities("cook", "1600")})


def test_cli_status_marks_a_leftover_power_reading_on_an_idle_oven(tmp_path: Path) -> None:
    result = cli_status(tmp_path, {"entities": entities("idle", "700")})
    assert result["element_power_watts"] == "700"
    assert "last reading from the cook" in result["element_power_note"]
    assert "element_power_note" not in cli_status(tmp_path, {"entities": entities("idle", "0")})


# ----------------------------------------------------------- waiting routes


def http_scenario(wait_header: bool) -> dict[str, Any]:
    """One typed START through the production HTTP handler, confirmed 50 ms later."""
    script = r"""
const { EventEmitter } = require('node:events');
const { Bridge } = require(process.argv[1]);
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;
(async () => {
  let uuid = 0;
  const bridge = new Bridge({
    ANOVA_PAT: 'selftest', HASS_URL: 'http://127.0.0.1:1', HASS_TOKEN: 'selftest',
    ANOVA_BRIDGE_HTTP_BIND: '192.0.2.142', ANOVA_BRIDGE_HA_SOURCE: '192.0.2.6',
    ANOVA_BRIDGE_COMMAND_TOKEN: 'selftest-secret',
  }, {uuid: () => `uuid-${++uuid}`, commandTimeoutMs: 2000});
  let statusWrites = 0;
  bridge.writeStatusFile = () => { statusWrites += 1; };
  bridge.schedulePublish = () => {};
  bridge.cookerId = 'oven-selftest';
  bridge.latest = {
    updatedTimestamp: new Date(Date.now() - 1000).toISOString(),
    state: {mode: 'idle', cavityOverheated: false},
    nodes: {timer: {mode: 'idle'}, door: {closed: true},
      heatingElements: {top: {failed: false}, bottom: {failed: false}, rear: {failed: false}},
      fan: {failed: false}, waterTank: {}, wasteWaterTank: {},
      steamGenerators: {failed: false}, temperatureProbe: {connected: false}},
  };
  bridge.available = true;
  bridge.lastStateMs = Date.now();
  bridge.appAuth = {state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600, generation: 2};
  bridge.appWs = {readyState: 1, send: () => {}};
  const started = Date.now();
  const reply = new Promise((resolve) => {
    const req = new EventEmitter();
    req.url = '/v1/oven/cook/start';
    req.method = 'POST';
    req.headers = {authorization: 'Bearer selftest-secret', 'content-type': 'application/json',
      'x-anova-operation-id': '0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e',
      ...(process.argv[2] === 'wait' ? {'x-anova-wait': 'true'} : {})};
    req.socket = {remoteAddress: '192.0.2.6'};
    req.resume = () => {};
    req.destroy = () => {};
    const res = {
      writeHead(status) { this.status = status; },
      end(payload) {
        resolve({status: this.status, body: JSON.parse(payload), status_writes: statusWrites});
      },
    };
    bridge.handleCommandHttp(req, res);
    const body = JSON.stringify({stages: [{style: 'bake', temperature: {value: 350, unit: 'F'}}]});
    queueMicrotask(() => { req.emit('data', Buffer.from(body)); req.emit('end'); });
  });
  setTimeout(() => {
    const record = bridge.arbiter.nonStop;
    bridge.arbiter.acceptState({
      updatedTimestamp: new Date().toISOString(), state: {mode: 'cook'},
      cook: {cookId: record.expectedCookId, stages: record.expectedStages,
        activeStageId: record.expectedActiveStageId,
        activeStageIndex: record.expectedActiveStageIndex, activeStageMode: 'running'},
    });
    bridge.finishSemanticFromArbiter();
  }, 50);
  const response = await reply;
  write(JSON.stringify({...response, elapsed_ms: Date.now() - started}));
  process.exit(0);
})();
"""
    return node(script, str(MAIN), "wait" if wait_header else "no-wait")


def test_typed_route_replies_at_once_unless_the_caller_asks_it_to_wait() -> None:
    immediate = http_scenario(wait_header=False)
    assert immediate["status"] == 202
    assert immediate["body"]["state"] == "sent"
    waited = http_scenario(wait_header=True)
    assert waited["status"] == 200
    assert waited["body"]["operation"] == "start"
    assert waited["body"]["state"] == "confirmed"
    assert waited["body"]["reason"] == "fresh_exact_cook_graph"
    assert waited["elapsed_ms"] >= 40
    # Whoever waited can read the status document at once: it is written before the reply.
    assert waited["status_writes"] >= 1
