"""Named cooking styles and the forgiving front end for typed cooks.

A request names what the cook wants; the bridge fills in the rest and resolves
combinations the oven cannot run instead of refusing them. Every rule here was
checked against the appliance on 2026-12-05. Fixture transports only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
LOCAL = REPO
PRESETS = LOCAL / "lib/presets.js"
OPERATIONS = LOCAL / "lib/operations.js"
CLI = LOCAL / "bin/anova-oven-control"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")

TOP_BOTTOM = {"top": True, "bottom": True, "rear": False}
REAR = {"top": False, "bottom": False, "rear": True}
F350 = {"value": 350, "unit": "F"}


def node(script: str, *args: str) -> Any:
    completed = subprocess.run(
        [NODE, "-e", script, *args], text=True, capture_output=True, check=False, timeout=20
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def normalize(cook: dict[str, Any]) -> dict[str, Any]:
    script = r"""
const presets = require(process.argv[1]);
try {
  const cook = presets.normalizeCookSpec(JSON.parse(process.argv[2]));
  process.stdout.write(JSON.stringify({ok: true, cook}));
} catch (error) {
  process.stdout.write(JSON.stringify({ok: false, code: error.code || error.message}));
}
"""
    result: dict[str, Any] = node(script, str(PRESETS), json.dumps(cook))
    return result


def stage_of(stage: dict[str, Any]) -> dict[str, Any]:
    result = normalize({"stages": [stage]})
    assert result["ok"] is True, result
    normalized: dict[str, Any] = result["cook"]["stages"][0]
    return normalized


# ------------------------------------------------------------------- styles


@pytest.mark.parametrize(
    ("style", "bulb", "elements", "fan", "humidity"),
    [
        ("bake", "dry", TOP_BOTTOM, 0, None),
        ("convection", "dry", REAR, 100, None),
        ("bottom", "dry", {"top": False, "bottom": True, "rear": False}, 33, None),
        ("air-fry", "dry", {"top": True, "bottom": False, "rear": True}, 100, None),
        ("steam-bake", "dry", REAR, 100, {"mode": "steam-percentage", "percent": 30}),
    ],
)
def test_style_sets_everything_but_the_temperature(
    style: str, bulb: str, elements: dict[str, bool], fan: int, humidity: dict[str, Any] | None
) -> None:
    stage = stage_of({"style": style, "temperature": F350})
    assert stage["style"] == style
    assert stage["bulb"] == bulb
    assert stage["elements"] == elements
    assert stage["fan"] == fan
    assert stage.get("humidity") == humidity
    assert stage["cavity_c"] == pytest.approx((350 - 32) * 5 / 9)
    assert "adjusted" not in stage


@pytest.mark.parametrize(
    ("style", "bulb", "celsius", "humidity"),
    [
        ("broil", "dry", 250, None),
        ("steam", "dry", 100, {"mode": "steam-percentage", "percent": 100}),
        ("proof", "wet", 30, {"mode": "relative-humidity", "percent": 70}),
        ("dehydrate", "dry", 57, None),
        ("keep-warm", "dry", 65, None),
    ],
)
def test_style_with_a_default_temperature_needs_nothing_else(
    style: str, bulb: str, celsius: int, humidity: dict[str, Any] | None
) -> None:
    stage = stage_of({"style": style})
    assert stage["bulb"] == bulb
    assert stage["cavity_c"] == celsius
    assert stage.get("humidity") == humidity
    assert stage["adjusted"] == ["temperature_defaulted_for_style"]


@pytest.mark.parametrize(
    ("spoken", "style"),
    [
        ("Regular Bake", "bake"),
        ("conventional", "bake"),
        ("Convection Bake", "convection"),
        ("roast", "convection"),
        ("grill", "broil"),
        ("air_fryer", "air-fry"),
        ("Sous Vide Mode", "sous-vide"),
        ("combi", "steam-bake"),
        ("warm", "keep-warm"),
    ],
)
def test_style_names_are_matched_loosely(spoken: str, style: str) -> None:
    assert stage_of({"style": spoken, "temperature": {"value": 60, "unit": "C"}})["style"] == style


def test_sous_vide_style_is_wet_bulb_at_full_humidity() -> None:
    stage = stage_of({"style": "sous-vide", "temperature": {"value": 140, "unit": "F"}})
    assert stage["bulb"] == "wet"
    assert stage["humidity"] == {"mode": "relative-humidity", "percent": 100}
    assert stage["elements"] == REAR
    assert stage["fan"] == 100


def test_explicit_settings_override_the_style() -> None:
    stage = stage_of({"style": "bake", "temperature": F350, "fan": 33, "elements": "top"})
    assert stage["fan"] == 33
    assert stage["elements"] == {"top": True, "bottom": False, "rear": False}


# ------------------------------------------------------- forgiving defaults


def test_steam_at_zero_percent_is_a_dry_stage_with_no_adjustment() -> None:
    stage = stage_of({"style": "bake", "temperature": F350, "steam": 0})
    assert stage["humidity"] == {"mode": "steam-percentage", "percent": 0}
    assert stage["fan"] == 0
    assert "adjusted" not in stage


def test_steam_needs_the_fan_at_full_so_it_is_raised() -> None:
    # Measured: top and bottom heat, fan 0, steam 10 percent was denied by the oven's cloud.
    stage = stage_of({"style": "bake", "temperature": F350, "steam": 10})
    assert stage["humidity"] == {"mode": "steam-percentage", "percent": 10}
    assert stage["elements"] == TOP_BOTTOM
    assert stage["fan"] == 100
    assert stage["adjusted"] == ["fan_set_to_100_for_steam"]


def test_humidity_mode_follows_the_bulb_when_left_out() -> None:
    dry = stage_of({"temperature": F350, "humidity": {"percent": 40}})
    assert dry["humidity"] == {"mode": "steam-percentage", "percent": 40}
    wet = stage_of({"mode": "wet", "temperature": {"value": 60, "unit": "C"}, "steam": 80})
    assert wet["humidity"] == {"mode": "relative-humidity", "percent": 80}
    fixed = stage_of(
        {"temperature": F350, "humidity": {"mode": "relative-humidity", "percent": 40}}
    )
    assert fixed["humidity"] == {"mode": "steam-percentage", "percent": 40}
    assert fixed["adjusted"] == ["humidity_mode_set_to_steam_percentage"]


def test_fan_off_with_no_elements_named_means_top_and_bottom_heat() -> None:
    stage = stage_of({"temperature": F350, "fan": 0})
    assert stage["elements"] == TOP_BOTTOM
    assert stage["fan"] == 0
    assert stage["adjusted"] == ["elements_set_to_top_and_bottom_for_fan_off"]


def test_rear_element_with_the_fan_off_gets_the_fan() -> None:
    stage = stage_of({"temperature": F350, "fan": 0, "elements": REAR})
    assert stage["fan"] == 100
    assert stage["adjusted"] == ["fan_set_to_100_for_rear_element"]
    assert stage_of({"temperature": F350, "fan": 75, "elements": REAR})["fan"] == 75


@pytest.mark.parametrize(
    ("given", "elements"),
    [
        ("top+bottom", TOP_BOTTOM),
        ("rear", REAR),
        ("Top and Bottom", TOP_BOTTOM),
        ("bottom, rear", {"top": False, "bottom": True, "rear": True}),
        ({"top": True, "bottom": True}, TOP_BOTTOM),
        ({"rear": True}, REAR),
    ],
)
def test_elements_can_be_named_or_partly_given(given: Any, elements: dict[str, bool]) -> None:
    assert stage_of({"temperature": F350, "elements": given})["elements"] == elements


def test_timer_starts_when_preheated_unless_told_otherwise() -> None:
    assert stage_of({"temperature": F350, "timer": {"seconds": 1200}})["timer_start"] == (
        "when-preheated"
    )
    now = stage_of({"temperature": F350, "timer": {"seconds": 1200, "start": "immediately"}})
    assert now["timer_start"] == "immediately"


def test_a_plain_temperature_keeps_the_old_default_cook() -> None:
    stage = stage_of({"temperature": F350})
    assert stage["bulb"] == "dry"
    assert stage["elements"] == REAR
    assert stage["fan"] == 100
    assert "style" not in stage
    assert "adjusted" not in stage


@pytest.mark.parametrize(
    ("stage", "code"),
    [
        ({"style": "flambe", "temperature": F350}, "style_unknown"),
        ({"style": 7, "temperature": F350}, "style_unknown"),
        ({"style": "bake"}, "temperature_invalid"),
        (
            {"style": "sous-vide", "temperature": {"value": 250, "unit": "F"}},
            "temperature_out_of_range",
        ),
        (
            {"style": "bottom", "temperature": {"value": 480, "unit": "F"}},
            "temperature_out_of_range",
        ),
        ({"temperature": F350, "steam": 30, "humidity": {"percent": 30}}, "humidity_invalid"),
        ({"temperature": F350, "steam": 130}, "humidity_invalid"),
        ({"temperature": F350, "elements": "top+bottom+rear"}, "elements_invalid"),
    ],
)
def test_what_the_oven_cannot_run_is_still_refused_with_a_reason(
    stage: dict[str, Any], code: str
) -> None:
    assert normalize({"stages": [stage]}) == {"ok": False, "code": code}


# ------------------------------------------------------- switch off at the end


def compiled_stages(cook: dict[str, Any]) -> list[dict[str, Any]]:
    script = r"""
const presets = require(process.argv[1]);
let n = 0;
const cook = presets.normalizeCookSpec(JSON.parse(process.argv[2]));
const frame = presets.compileCook(cook, 'oven', () => `id-${++n}`);
process.stdout.write(JSON.stringify(frame.payload.payload.stages));
"""
    stages: list[dict[str, Any]] = node(script, str(PRESETS), json.dumps(cook))
    return stages


def test_when_done_off_appends_a_stop_stage_after_the_timed_stage() -> None:
    timed = {"style": "bake", "temperature": F350, "timer": {"seconds": 1200}}
    cook = normalize({"stages": [timed], "when_done": "off"})["cook"]
    assert cook["when_done"] == "off"
    stages = compiled_stages({"stages": [timed], "when_done": "off"})
    assert [stage["do"]["type"] for stage in stages] == ["cook", "stop"]
    assert stages[0]["exit"] == {"conditions": {"and": {"nodes.timer.mode": {"=": "completed"}}}}
    assert stages[1]["do"]["heatingElements"] == {
        "top": {"on": False},
        "bottom": {"on": False},
        "rear": {"on": False},
    }
    assert stages[1]["do"]["fan"] == {"speed": 0}
    assert stages[1]["id"] == "id-4"


def test_when_done_hold_or_absent_leaves_the_cook_as_it_was() -> None:
    timed = {"style": "bake", "temperature": F350, "timer": {"seconds": 1200}}
    assert "when_done" not in normalize({"stages": [timed], "when_done": "hold"})["cook"]
    assert len(compiled_stages({"stages": [timed]})) == 1
    assert len(compiled_stages({"stages": [timed], "when_done": "hold"})) == 1


def test_when_done_off_without_a_timer_or_probe_is_dropped_and_said_so() -> None:
    cook = normalize({"stages": [{"style": "bake", "temperature": F350}], "when_done": "off"})[
        "cook"
    ]
    assert "when_done" not in cook
    assert cook["stages"][0]["adjusted"] == ["when_done_off_ignored_without_timer_or_probe"]


def test_when_done_takes_only_off_or_hold() -> None:
    cook = {"stages": [{"temperature": F350}], "when_done": "explode"}
    assert normalize(cook) == {"ok": False, "code": "when_done_invalid"}


# -------------------------------------------------------------- the arbiter


def idle_state(**water: Any) -> dict[str, Any]:
    return {
        "updatedTimestamp": "2026-12-05T15:00:00.000Z",
        "state": {"mode": "idle", "cavityOverheated": False},
        "nodes": {
            "timer": {"mode": "idle"},
            "door": {"closed": True},
            "heatingElements": {
                name: {"failed": False, "watts": 0} for name in ("top", "bottom", "rear")
            },
            "fan": {"failed": False},
            "waterTank": {"low": False, "empty": False, "removed": False, **water},
            "wasteWaterTank": {"full": False, "removed": False},
            "steamGenerators": {"failed": False},
        },
    }


def start_scenario(
    stage: dict[str, Any], baseline: dict[str, Any], echo: dict[str, Any] | None = None
) -> dict[str, Any]:
    """START one typed stage; optionally let the oven echo it with the given changes."""
    script = r"""
const presets = require(process.argv[1]);
const { CommandArbiter } = require(process.argv[2]);
const spec = JSON.parse(process.argv[3]);
const sent = [];
let uuid = 0;
const arbiter = new CommandArbiter({uuid: () => `id-${++uuid}`, now: () => 1000});
const socket = () => ({readyState: 1, send: (body) => sent.push(JSON.parse(body))});
arbiter.setTransport('app', socket());
arbiter.setTransport('pat', socket());
arbiter.setIdentity('oven-test');
arbiter.setAppAuth({state: 'app', expiresAt: 5000});
arbiter.acceptState(spec.baseline);
const first = arbiter.startCook(presets.normalizeCookSpec({stages: [spec.stage]}));
if (spec.echo && sent.length) {
  const cook = JSON.parse(JSON.stringify(sent[0].payload.payload));
  const round = (node) => {
    if (!node || typeof node !== 'object') return;
    for (const key of Object.keys(node)) {
      const value = node[key];
      const fraction = typeof value === 'number' && !Number.isInteger(value);
      if (fraction) node[key] = Number(value.toFixed(5));
      else round(value);
    }
  };
  if (spec.echo.rounded) round(cook.stages);
  arbiter.acceptState({updatedTimestamp: '2026-12-05T15:00:01.000Z', state: {mode: 'cook'},
    nodes: {timer: {mode: 'idle'}, door: {closed: true}},
    cook: {cookId: cook.cookId, activeStageId: cook.stages[0].id, activeStageIndex: 0,
      activeStageMode: spec.echo.stageMode, stages: cook.stages}});
}
const record = arbiter.view(arbiter.result);
process.stdout.write(JSON.stringify({first, frames: sent.length, record}));
"""
    result: dict[str, Any] = node(
        script,
        str(PRESETS),
        str(OPERATIONS),
        json.dumps({"stage": stage, "baseline": baseline, "echo": echo}),
    )
    return result


@pytest.mark.parametrize(
    ("water", "steam", "reason"),
    [
        ({"empty": True}, 0, None),
        ({"removed": True}, 0, None),
        ({"low": True}, 0, None),
        ({"low": True}, 30, None),
        ({"empty": True}, 30, "fresh_water_unavailable"),
        ({"removed": True}, 30, "fresh_water_unavailable"),
    ],
)
def test_water_is_needed_only_for_real_steam_and_a_low_tank_still_steams(
    water: dict[str, bool], steam: int, reason: str | None
) -> None:
    stage = {"style": "bake", "temperature": F350, "steam": steam}
    result = start_scenario(stage, idle_state(**water))
    if reason is None:
        assert result["first"]["state"] == "sent"
        assert result["frames"] == 1
    else:
        assert result["first"] == {"state": "rejected", "reason": reason}
        assert result["frames"] == 0


@pytest.mark.parametrize("stage_mode", ["entering", "running"])
def test_fahrenheit_cook_with_a_preheat_timer_is_confirmed_while_it_preheats(
    stage_mode: str,
) -> None:
    # The oven reports 'entering' until preheated and echoes 176.66667 for 176.66666666666666,
    # in the setpoint and in both entry thresholds. Each used to leave this START unknown.
    stage = {"style": "convection", "temperature": F350, "timer": {"seconds": 300}}
    result = start_scenario(stage, idle_state(), {"stageMode": stage_mode, "rounded": True})
    assert result["record"]["state"] == "confirmed"
    assert result["record"]["reason"] == "fresh_exact_cook_graph"
    assert result["record"]["diagnostics"]["mismatch_paths"] == []


def test_fahrenheit_probe_target_is_confirmed_despite_rounding() -> None:
    stage = {"style": "convection", "temperature": F350, "probe": {"value": 145, "unit": "F"}}
    baseline = idle_state()
    baseline["nodes"]["temperatureProbe"] = {"connected": True, "current": {"celsius": 20}}
    result = start_scenario(stage, baseline, {"stageMode": "entering", "rounded": True})
    assert result["record"]["state"] == "confirmed"


def test_a_stage_mode_that_is_neither_entering_nor_running_does_not_confirm() -> None:
    stage = {"style": "bake", "temperature": F350}
    result = start_scenario(stage, idle_state(), {"stageMode": "paused", "rounded": True})
    assert result["record"]["state"] == "sent"
    assert result["record"]["diagnostics"]["mismatch_paths"] == ["cook.activeStageMode"]


# ------------------------------------------------------------------ the CLI


def cli(*args: str) -> tuple[int, dict[str, Any]]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HASS_", "ANOVA_"))}
    completed = subprocess.run(
        [NODE, str(CLI), *args], capture_output=True, text=True, env=env, timeout=20
    )
    assert completed.stderr == ""
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return completed.returncode, parsed


def test_cli_bake_needs_only_a_style_and_a_temperature() -> None:
    code, result = cli("compile", "--style", "bake", "--temperature", "330F")
    assert code == 0
    assert result["stages"] == [
        {
            "mode": "dry",
            "temperature": {"unit": "C", "value": pytest.approx((330 - 32) * 5 / 9)},
            "fan": 0,
            "elements": TOP_BOTTOM,
            "style": "bake",
        }
    ]


@pytest.mark.parametrize(
    ("args", "seconds", "start"),
    [
        (["--minutes", "20"], 1200, "when-preheated"),
        (["--timer", "1h30m"], 5400, "when-preheated"),
        (["--timer", "90s"], 90, "when-preheated"),
        (["--timer", "1:30"], 5400, "when-preheated"),
        (["--timer", "25"], 1500, "when-preheated"),
        (["--timer-minutes", "2.5"], 150, "when-preheated"),
        (["--timer-seconds", "600", "--timer-start", "now"], 600, "immediately"),
        (["--minutes", "5", "--timer-start", "preheated"], 300, "when-preheated"),
    ],
)
def test_cli_timer_forms(args: list[str], seconds: int, start: str) -> None:
    code, result = cli("compile", "--style", "bake", "--temperature", "350", "--unit", "F", *args)
    assert code == 0
    assert result["stages"][0]["timer"] == {"seconds": seconds, "start": start}


def test_cli_steam_probe_fan_and_element_shorthand() -> None:
    code, result = cli(
        "compile",
        "--style",
        "convection",
        "--temperature",
        "400 F",
        "--steam",
        "40%",
        "--probe",
        "145",
        "--fan",
        "high",
    )
    assert code == 0
    stage = result["stages"][0]
    assert stage["humidity"] == {"mode": "steam-percentage", "percent": 40}
    assert stage["probe"] == {"unit": "C", "value": pytest.approx((145 - 32) * 5 / 9)}
    assert stage["fan"] == 100
    code, result = cli(
        "compile", "--temperature", "180C", "--elements", "top+bottom", "--fan", "low"
    )
    assert code == 0
    assert result["stages"][0]["elements"] == TOP_BOTTOM
    assert result["stages"][0]["fan"] == 33
    code, result = cli("compile", "--temperature", "180C", "--top", "true")
    assert code == 0
    assert result["stages"][0]["elements"] == {"top": True, "bottom": False, "rear": False}


def test_cli_stages_are_separated_by_then_and_can_switch_off_at_the_end() -> None:
    code, result = cli(
        "compile",
        "--style",
        "steam",
        "--minutes",
        "10",
        "--then",
        "--style",
        "bake",
        "--temperature",
        "450F",
        "--minutes",
        "25",
        "--when-done",
        "off",
    )
    assert code == 0
    assert [stage["style"] for stage in result["stages"]] == ["steam", "bake"]
    assert result["stages"][0]["temperature"]["value"] == 100
    assert result["when_done"] == "off"


def test_cli_styles_lists_every_style_offline() -> None:
    code, result = cli("styles")
    assert code == 0
    names = [item["style"] for item in result["styles"]]
    assert names == [
        "bake",
        "convection",
        "broil",
        "bottom",
        "air-fry",
        "steam",
        "steam-bake",
        "sous-vide",
        "proof",
        "dehydrate",
        "keep-warm",
    ]
    bake = result["styles"][0]
    assert bake["elements"] == "top+bottom"
    assert bake["fan"] == 0
    assert "conventional" in bake["aliases"]


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["--style", "bake"], "temperature_invalid"),
        (["--mode", "dry"], "temperature_required"),
        (["--temperature", "350"], "temperature_unit_required"),
        (["--temperature", "350F", "--unit", "C"], "temperature_invalid"),
        (["--temperature", "hot", "--unit", "F"], "temperature_invalid"),
        (["--style", "flambe", "--temperature", "350F"], "style_unknown"),
        (["--temperature", "350F", "--timer-start", "now"], "timer_fields_required"),
        (["--temperature", "350F", "--minutes", "5", "--timer", "5m"], "timer_invalid"),
        (["--temperature", "350F", "--timer", "soon"], "timer_invalid"),
        (["--temperature", "350F", "--minutes", "5", "--timer-start", "later"], "timer_invalid"),
        (
            ["--temperature", "350F", "--steam", "10", "--humidity-percent", "10"],
            "humidity_invalid",
        ),
        (
            ["--temperature", "350F", "--humidity-mode", "steam-percentage"],
            "humidity_fields_required",
        ),
        (["--temperature", "350F", "--probe-unit", "F"], "probe_fields_required"),
        (
            ["--temperature", "350F", "--probe", "145", "--probe-temperature", "145"],
            "probe_invalid",
        ),
        (["--temperature", "350F", "--when-done", "explode"], "when_done_invalid"),
        (["--temperature", "350F", "--when-done", "off", "--when-done", "off"], "duplicate_flag"),
        (["--temperature", "350F", "--then"], "invalid_arguments"),
    ],
)
def test_cli_refuses_only_what_cannot_be_understood(args: list[str], reason: str) -> None:
    code, result = cli("compile", *args)
    assert code == 2
    assert result == {"operation": "local", "state": "rejected", "reason": reason}
