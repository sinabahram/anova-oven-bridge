"""Fixed catalog, bounds, and exact APO2 frame tests for Anova controls."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
LIB = REPO / "lib"
PRESETS = LIB / "presets.js"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")

EXPECTED = {
    "dry-preheat-180": (
        "/v1/oven/presets/dry-preheat-180/start",
        "script.anova_oven_preheat_dry_180",
        "Preheat Anova Oven Dry to 180 Degrees",
    ),
    "dry-bake-180-30-preheated": (
        "/v1/oven/presets/dry-bake-180-30-preheated/start",
        "script.anova_oven_bake_dry_180_for_30_minutes",
        "Bake Anova Oven Dry at 180 Degrees for 30 Minutes",
    ),
    "dry-hold-90-30-now": (
        "/v1/oven/presets/dry-hold-90-30-now/start",
        "script.anova_oven_hold_dry_90_for_30_minutes",
        "Hold Anova Oven Dry at 90 Degrees for 30 Minutes",
    ),
    "proof-30-70rh-60-preheated": (
        "/v1/oven/presets/proof-30-70rh-60-preheated/start",
        "script.anova_oven_proof_30_at_70_percent_humidity",
        "Proof in Anova Oven at 30 Degrees and 70 Percent Humidity",
    ),
    "wet-55-70rh-60-preheated": (
        "/v1/oven/presets/wet-55-70rh-60-preheated/start",
        "script.anova_oven_cook_wet_55_at_70_percent_humidity",
        "Cook in Anova Oven Wet at 55 Degrees and 70 Percent Humidity",
    ),
    "steam-100-100pct-20-preheated": (
        "/v1/oven/presets/steam-100-100pct-20-preheated/start",
        "script.anova_oven_steam_100_for_20_minutes",
        "Steam in Anova Oven at 100 Degrees for 20 Minutes",
    ),
    "steam-bake-190-30pct-30-preheated": (
        "/v1/oven/presets/steam-bake-190-30pct-30-preheated/start",
        "script.anova_oven_bake_190_with_30_percent_steam",
        "Bake in Anova Oven at 190 Degrees with 30 Percent Steam",
    ),
    "dry-180-two-stage": (
        "/v1/oven/presets/dry-180-two-stage/start",
        "script.anova_oven_start_two_stage_dry_bake",
        "Start Anova Oven Two Stage Dry Bake",
    ),
    "probe-roast-180-to-63": (
        "/v1/oven/presets/probe-roast-180-to-63/start",
        "script.anova_oven_roast_180_to_probe_63",
        "Roast in Anova Oven at 180 Degrees to 63 Degree Probe",
    ),
}


def node_call(payload: dict[str, Any]) -> dict[str, Any]:
    script = r"""
const presets = require(process.argv[1]);
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => input += chunk);
process.stdin.on('end', () => {
  const spec = JSON.parse(input || '{}');
  try {
    const uuid = (() => { let n = 0; return () => `uuid-${++n}`; })();
    const result = spec.operation === 'catalog'
      ? presets.catalogSummary()
      : spec.operation === 'compile'
        ? presets.compilePreset(spec.id, spec.cookerId, uuid)
        : spec.operation === 'normalize'
          ? presets.normalizeCookSpec(spec.cook)
          : spec.operation === 'compile_cook'
            ? presets.compileCook(spec.cook, spec.cookerId, uuid)
            : spec.operation === 'compile_typed'
              ? presets.compileCook(presets.normalizeCookSpec(spec.cook), spec.cookerId, uuid)
              : presets.validateCatalog(spec.catalog);
    process.stdout.write(JSON.stringify({ok: true, result}));
  } catch (error) {
    process.stdout.write(JSON.stringify({ok: false, code: error.code || 'internal_error'}));
  }
});
"""
    result = subprocess.run(
        [NODE, "-e", script, str(PRESETS)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def test_catalog_has_exactly_nine_fixed_start_scripts_and_routes() -> None:
    result = node_call({"operation": "catalog"})
    assert result["ok"] is True
    summary = result["result"]
    assert len(summary) == 9
    assert {
        item["id"]: (item["route"], item["entity_id"], item["alias"]) for item in summary
    } == EXPECTED


@pytest.mark.parametrize("preset_id", EXPECTED)
def test_every_preset_compiles_one_nonretrying_exact_app_start_frame(preset_id: str) -> None:
    result = node_call({"operation": "compile", "id": preset_id, "cookerId": "oven-test"})
    assert result["ok"] is True
    compiled = result["result"]
    assert compiled["command"] == "CMD_APO_START"
    assert compiled["requestId"] == "uuid-1"
    assert compiled["payload"]["id"] == "oven-test"
    assert compiled["payload"]["type"] == "CMD_APO_START"
    cook = compiled["payload"]["payload"]
    assert cook["cookId"] == "uuid-2"
    assert cook["cookerId"] == "oven-test"
    assert cook["cookableId"] == ""
    assert cook["type"] == "oven_v2"
    assert cook["originSource"] == "android"
    assert cook["cookableType"] == "manual"
    assert 1 <= len(cook["stages"]) <= 5
    for stage in cook["stages"]:
        action = stage["do"]
        assert action["type"] == "cook"
        assert action["fan"] == {"speed": 100}
        assert action["heatingElements"] == {
            "top": {"on": False},
            "bottom": {"on": False},
            "rear": {"on": True},
        }
        assert action["exhaustVent"] == {"state": "closed"}


def test_dry_timer_and_two_stage_graphs_are_exact() -> None:
    bake = node_call({"operation": "compile", "id": "dry-bake-180-30-preheated", "cookerId": "o"})[
        "result"
    ]
    stage = bake["payload"]["payload"]["stages"][0]
    assert stage["do"]["temperatureBulbs"] == {"mode": "dry", "dry": {"setpoint": {"celsius": 180}}}
    assert stage["do"]["timer"] == {
        "initial": 1800,
        "entry": {
            "conditions": {"and": {"nodes.temperatureBulbs.dry.current.celsius": {">=": 180}}}
        },
    }
    assert stage["exit"] == {"conditions": {"and": {"nodes.timer.mode": {"=": "completed"}}}}

    immediate = node_call({"operation": "compile", "id": "dry-hold-90-30-now", "cookerId": "o"})[
        "result"
    ]
    assert immediate["payload"]["payload"]["stages"][0]["do"]["timer"] == {"initial": 1800}

    two = node_call({"operation": "compile", "id": "dry-180-two-stage", "cookerId": "o"})["result"]
    stages = two["payload"]["payload"]["stages"]
    assert len(stages) == 2
    assert stages[0]["exit"] == {
        "conditions": {"and": {"nodes.temperatureBulbs.dry.current.celsius": {">=": 180}}}
    }
    assert stages[1]["do"]["timer"] == {"initial": 1800}


def test_wet_steam_and_probe_graphs_are_distinct_and_exact() -> None:
    proof = node_call(
        {"operation": "compile", "id": "proof-30-70rh-60-preheated", "cookerId": "o"}
    )["result"]
    proof_do = proof["payload"]["payload"]["stages"][0]["do"]
    assert proof_do["temperatureBulbs"]["mode"] == "wet"
    assert proof_do["steamGenerators"] == {
        "mode": "relative-humidity",
        "relativeHumidity": {"setpoint": 70},
    }

    steam = node_call(
        {"operation": "compile", "id": "steam-100-100pct-20-preheated", "cookerId": "o"}
    )["result"]
    steam_do = steam["payload"]["payload"]["stages"][0]["do"]
    assert steam_do["steamGenerators"] == {
        "mode": "steam-percentage",
        "steamPercentage": {"setpoint": 100},
    }

    probe = node_call({"operation": "compile", "id": "probe-roast-180-to-63", "cookerId": "o"})[
        "result"
    ]
    probe_stage = probe["payload"]["payload"]["stages"][0]
    assert probe_stage["do"]["temperatureProbe"] == {"setpoint": {"celsius": 63}}
    assert probe_stage["entry"] == {
        "conditions": {"and": {"nodes.temperatureProbe.connected": {"=": True}}}
    }
    assert probe_stage["exit"] == {
        "conditions": {"and": {"nodes.temperatureProbe.current.celsius": {">=": 63}}}
    }


def test_validator_rejects_every_hard_bound_and_unreviewed_element_plan() -> None:
    base = {
        "id": "x",
        "route": "/x",
        "entity_id": "script.x",
        "alias": "X",
        "title": "X",
        "stages": [
            {"bulb": "dry", "cavity_c": 180, "fan": 100, "elements": "rear", "vent": "closed"}
        ],
    }
    mutations = [
        {"cavity_c": 24},
        {"cavity_c": 251},
        {"duration_s": 59},
        {"duration_s": 86401},
        {"humidity": {"mode": "relative-humidity", "percent": 101}},
        {"probe_c": 29},
        {"probe_c": 181},
        {"fan": 101},
        {"fan": -1},
        {"fan": 99.5},
        {"fan": "100"},
        {"elements": "top"},
        {"elements": {"top": True, "bottom": True}},
        {"elements": {"top": "true", "bottom": False, "rear": False}},
        {"elements": {"top": False, "bottom": False, "rear": True}, "fan": 0},
        {"vent": "open"},
    ]
    for mutation in mutations:
        candidate = json.loads(json.dumps(base))
        candidate["stages"][0].update(mutation)
        rejected = node_call({"operation": "validate", "catalog": [candidate]})
        assert rejected == {"ok": False, "code": "preset_catalog_invalid"}, mutation


def test_catalog_validator_accepts_explicit_elements_and_numeric_fan() -> None:
    base = {
        "id": "x",
        "route": "/x",
        "entity_id": "script.x",
        "alias": "X",
        "title": "X",
        "stages": [
            {
                "bulb": "dry",
                "cavity_c": 180,
                "fan": 75,
                "elements": {"top": True, "bottom": True, "rear": False},
                "vent": "closed",
            }
        ],
    }
    assert node_call({"operation": "validate", "catalog": [base]}) == {"ok": True, "result": True}


def typed(stage: dict[str, Any]) -> dict[str, Any]:
    return {"stages": [{"mode": "dry", "temperature": {"value": 180, "unit": "C"}, **stage}]}


def test_typed_omitted_fan_and_elements_keep_rear_only_full_fan_defaults() -> None:
    result = node_call({"operation": "compile_typed", "cook": typed({}), "cookerId": "o"})
    assert result["ok"] is True
    action = result["result"]["payload"]["payload"]["stages"][0]["do"]
    assert action["fan"] == {"speed": 100}
    assert action["heatingElements"] == {
        "top": {"on": False},
        "bottom": {"on": False},
        "rear": {"on": True},
    }


@pytest.mark.parametrize(
    ("elements", "fan"),
    [
        ({"top": True, "bottom": False, "rear": False}, 0),
        ({"top": False, "bottom": True, "rear": False}, 0),
        ({"top": False, "bottom": False, "rear": True}, 100),
        ({"top": True, "bottom": True, "rear": False}, 0),
        ({"top": True, "bottom": True, "rear": False}, 75),
        ({"top": True, "bottom": True, "rear": False}, 100),
        ({"top": True, "bottom": False, "rear": True}, 75),
        ({"top": False, "bottom": True, "rear": True}, 75),
        ({"top": True, "bottom": False, "rear": False}, 1),
        ({"top": True, "bottom": False, "rear": False}, 99),
    ],
)
def test_typed_explicit_elements_and_fan_compile_exactly(
    elements: dict[str, bool], fan: int
) -> None:
    cook = typed({"elements": elements, "fan": fan})
    normalized = node_call({"operation": "normalize", "cook": cook})
    assert normalized["ok"] is True
    stage = normalized["result"]["stages"][0]
    assert stage["fan"] == fan
    assert stage["elements"] == elements
    compiled = node_call({"operation": "compile_typed", "cook": cook, "cookerId": "o"})
    assert compiled["ok"] is True
    action = compiled["result"]["payload"]["payload"]["stages"][0]["do"]
    assert action["fan"] == {"speed": fan}
    assert action["heatingElements"] == {name: {"on": on} for name, on in elements.items()}
    assert action["exhaustVent"] == {"state": "closed"}


@pytest.mark.parametrize(
    ("stage", "code"),
    [
        ({"fan": 101}, "fan_invalid"),
        ({"fan": -1}, "fan_invalid"),
        ({"fan": 50.5}, "fan_invalid"),
        ({"fan": "75"}, "fan_invalid"),
        ({"fan": None}, "fan_invalid"),
        ({"fan": True}, "fan_invalid"),
        ({"elements": "sideways"}, "elements_invalid"),
        ({"elements": {}}, "elements_invalid"),
        ({"elements": {"top": True, "bottom": True, "rear": False, "x": 1}}, "elements_invalid"),
        ({"elements": {"top": "true", "bottom": False, "rear": False}}, "elements_invalid"),
        ({"elements": {"top": 1, "bottom": 0, "rear": 0}}, "elements_invalid"),
        ({"elements": {"top": None, "bottom": False, "rear": True}}, "elements_invalid"),
        ({"elements": ["top"]}, "elements_invalid"),
        ({"elements": None}, "elements_invalid"),
        # The oven runs one or two elements at a time, never all three or none.
        ({"elements": {"top": True, "bottom": True, "rear": True}, "fan": 100}, "elements_invalid"),
        (
            {"elements": {"top": False, "bottom": False, "rear": False}, "fan": 0},
            "elements_invalid",
        ),
        (
            {"elements": {"top": False, "bottom": False, "rear": False}, "fan": 100},
            "elements_invalid",
        ),
        ({"fan_speed": 50}, "stage_field_unsupported"),
        ({"heatingElements": {"top": {"on": True}}}, "stage_field_unsupported"),
    ],
)
def test_typed_fan_and_element_rejections(stage: dict[str, Any], code: str) -> None:
    assert node_call({"operation": "normalize", "cook": typed(stage)}) == {
        "ok": False,
        "code": code,
    }


def test_typed_steam_with_the_fan_off_gets_the_full_fan_the_oven_requires() -> None:
    # Measured 2026-12-05: top and bottom heat, fan 0, steam 10 percent was denied by the cloud.
    cook = {
        "stages": [
            {
                "mode": "dry",
                "temperature": {"value": 330, "unit": "F"},
                "humidity": {"mode": "steam-percentage", "percent": 10},
                "elements": {"top": True, "bottom": True, "rear": False},
                "fan": 0,
            }
        ]
    }
    normalized = node_call({"operation": "normalize", "cook": cook})
    assert normalized["ok"] is True
    stage = normalized["result"]["stages"][0]
    assert stage["cavity_c"] == pytest.approx((330 - 32) * 5 / 9)
    assert stage["fan"] == 100
    assert stage["adjusted"] == ["fan_set_to_100_for_steam"]
    assert stage["elements"] == {"top": True, "bottom": True, "rear": False}
    assert stage["humidity"] == {"mode": "steam-percentage", "percent": 10}
    compiled = node_call({"operation": "compile_typed", "cook": cook, "cookerId": "o"})
    action = compiled["result"]["payload"]["payload"]["stages"][0]["do"]
    assert action["fan"] == {"speed": 100}
    assert action["heatingElements"] == {
        "top": {"on": True},
        "bottom": {"on": True},
        "rear": {"on": False},
    }
    assert action["steamGenerators"] == {
        "mode": "steam-percentage",
        "steamPercentage": {"setpoint": 10},
    }
    assert action["temperatureBulbs"]["dry"]["setpoint"]["celsius"] == pytest.approx(
        (330 - 32) * 5 / 9
    )

    celsius = node_call(
        {
            "operation": "compile_typed",
            "cook": typed({"fan": 75, "elements": {"top": False, "bottom": True, "rear": True}}),
            "cookerId": "o",
        }
    )
    assert celsius["result"]["payload"]["payload"]["stages"][0]["do"]["temperatureBulbs"] == {
        "mode": "dry",
        "dry": {"setpoint": {"celsius": 180}},
    }


def test_compile_cook_shares_validation_so_hand_built_stages_cannot_bypass() -> None:
    stage = {"bulb": "dry", "cavity_c": 180, "vent": "closed"}
    for bad in (
        {**stage, "fan": 100, "elements": "top"},
        {**stage, "fan": 0, "elements": "rear"},
        {**stage, "fan": 100.5, "elements": "rear"},
        {**stage, "fan": 100, "elements": {"top": "yes", "bottom": False, "rear": False}},
    ):
        result = node_call(
            {"operation": "compile_cook", "cook": {"stages": [bad]}, "cookerId": "o"}
        )
        assert result == {"ok": False, "code": "preset_catalog_invalid"}, bad
