"""A START the oven consumed without starting is sent once more.

Measured on the appliance on 2026-12-05, once in about a dozen tries: a START
sent two seconds after the oven's own stop stage had switched it off was listed
in state.processedCommandIds, and the oven reported that cook's id while staying
idle. Fixture transports only; never the real bridge.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
LIB = REPO / "lib"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")

SCRIPT = r"""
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
// The cook the oven's own stop stage has just ended, as the oven keeps reporting it.
const ended = {cookId: 'cook-before', activeStageIndex: 1, activeStageId: 'off',
  activeStageMode: 'running',
  stages: [{id: 'bake', do: {type: 'cook'}}, {id: 'off', do: {type: 'stop'}}]};
const failed = {failed: false, watts: 0};
const nodes = {timer: {mode: 'idle'}, door: {closed: true}, fan: {failed: false},
  heatingElements: {top: failed, bottom: failed, rear: failed},
  waterTank: {low: false, empty: false, removed: false},
  wasteWaterTank: {full: false, removed: false}, steamGenerators: {failed: false}};
let second = 0;
const stamp = () => `2026-12-05T15:00:${String(second++).padStart(2, '0')}.000Z`;
const idle = (ids) => ({updatedTimestamp: stamp(),
  state: {mode: 'idle', cavityOverheated: false, processedCommandIds: ids}, nodes,
  ...(spec.lingering ? {cook: ended} : {})});
arbiter.acceptState(idle([]));
const stage = {temperature: {value: 350, unit: 'F'}};
const first = arbiter.startCook(presets.normalizeCookSpec({stages: [stage]}));
for (const step of spec.steps) {
  const latest = sent[sent.length - 1];
  if (step === 'idle') arbiter.acceptState(idle([]));
  if (step === 'idle-listed') arbiter.acceptState(idle([latest.requestId]));
  if (step === 'expire') arbiter.expireCurrent();
  if (step === 'later-command') {
    arbiter.noteCommandSent('later-1');
    arbiter.acceptState(idle(['later-1']));
  }
  if (step === 'cooking') {
    const cook = latest.payload.payload;
    arbiter.acceptState({updatedTimestamp: stamp(),
      state: {mode: 'cook', processedCommandIds: [latest.requestId]}, nodes,
      cook: {cookId: cook.cookId, activeStageId: cook.stages[0].id, activeStageIndex: 0,
        activeStageMode: 'running', stages: cook.stages}});
  }
}
const frames = sent.map((frame) => ({command: frame.command, requestId: frame.requestId,
  cookId: frame.payload.payload.cookId, cook: frame.payload.payload}));
const record = arbiter.view(arbiter.result);
process.stdout.write(JSON.stringify({first, frames, record, inhibited: arbiter.startInhibited}));
"""


def scenario(*steps: str, lingering: bool = True) -> dict[str, Any]:
    completed = subprocess.run(
        [
            NODE,
            "-e",
            SCRIPT,
            str(LIB / "presets.js"),
            str(LIB / "operations.js"),
            json.dumps({"steps": steps, "lingering": lingering}),
        ],
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


@pytest.mark.parametrize("lingering", [True, False])
def test_start_consumed_without_effect_is_sent_once_more(lingering: bool) -> None:
    result = scenario("idle-listed", "idle-listed", "cooking", lingering=lingering)
    first, second = result["frames"]
    assert (first["command"], second["command"]) == ("CMD_APO_START", "CMD_APO_START")
    # The same cook under new request, cook and stage ids.
    assert second["requestId"] != first["requestId"]
    assert second["cookId"] != first["cookId"]
    renamed = [dict(stage, id=None) for stage in second["cook"]["stages"]]
    assert renamed == [dict(stage, id=None) for stage in first["cook"]["stages"]]
    assert {stage["id"] for stage in second["cook"]["stages"]}.isdisjoint(
        stage["id"] for stage in first["cook"]["stages"]
    )
    assert (result["record"]["state"], result["record"]["reason"]) == (
        "confirmed",
        "fresh_exact_cook_graph",
    )
    assert result["record"]["operation_id"] == first["requestId"]
    assert result["record"]["diagnostics"]["reconciliation"] == "resent_after_processed_while_idle"


@pytest.mark.parametrize(
    "steps",
    [
        ("idle-listed", "cooking"),  # one idle report: the oven may still be switching over
        ("idle", "idle", "idle"),  # not listed as processed: it may still arrive
        ("idle-listed", "idle", "idle-listed"),  # not two reports in a row
    ],
)
def test_start_is_not_sent_again_without_that_evidence(steps: tuple[str, ...]) -> None:
    assert len(scenario(*steps)["frames"]) == 1


def test_start_is_sent_again_only_once() -> None:
    steps = ["idle-listed"] * 6
    result = scenario(*steps, "expire")
    assert len(result["frames"]) == 2
    assert (result["record"]["state"], result["record"]["reason"]) == (
        "outcome_unknown",
        "confirmation_timeout",
    )
    assert result["inhibited"] is True


@pytest.mark.parametrize("lingering", [True, False])
def test_an_idle_oven_that_processed_a_later_command_lifts_the_hold(lingering: bool) -> None:
    # The cook an oven's own stop stage ended stays in its reports; that is still idle.
    result = scenario("idle", "expire", "later-command", lingering=lingering)
    assert result["record"]["state"] == "outcome_unknown"
    assert result["inhibited"] is False
