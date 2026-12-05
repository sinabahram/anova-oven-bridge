"""Fresh oven state on demand and device-side command evidence.

Two facts measured on the real appliance (firmware 11_239_1.4.10_01.01.32) on
2026-12-05 drive everything here: the oven republishes its whole state as soon
as it has processed any command, and every state lists the request ids of the
last ten commands it processed. Fixture transports only; never the real bridge.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
LOCAL = REPO
MAIN = LOCAL / "lib/main.js"
OPERATIONS = LOCAL / "lib/operations.js"
HTTP = LOCAL / "lib/http.js"
PROTOCOL = LOCAL / "lib/protocol.js"
CLI = LOCAL / "bin/anova-oven-control"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")

PING = "CMD_APO_SET_TEMPERATURE_UNIT"
START = "CMD_APO_START"
STOP = "CMD_APO_STOP"


def node(script: str, *args: str, timeout: int = 20) -> dict[str, Any]:
    completed = subprocess.run(
        [NODE, "-e", script, *args], text=True, capture_output=True, check=False, timeout=timeout
    )
    assert completed.returncode == 0, completed.stderr
    parsed: dict[str, Any] = json.loads(completed.stdout)
    return parsed


# --------------------------------------------------------------- the bridge


def bridge_scenario(steps: list[dict[str, Any]], **spec: Any) -> dict[str, Any]:
    """Real reducer, arbiter and dispatch. The fixture oven answers a report
    request, on the lanes named by the latest ``answer`` step, with a newer idle
    state that lists that request first, exactly as the appliance does."""
    script = r"""
const { Bridge } = require(process.argv[1]);
const spec = JSON.parse(process.argv[2]);
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;
(async () => {
  const bridge = new Bridge({ANOVA_PAT: 'synthetic', HASS_TOKEN: 'synthetic'},
    {commandTimeoutMs: 250, stopConfirmationTimeoutMs: 250, refreshWaitMs: 400,
      refreshSecondLaneMs: 120});
  bridge.schedulePublish = () => {};
  let statusWrites = 0;
  bridge.writeStatusFile = () => { statusWrites += 1; };
  bridge.cookerId = 'synthetic-oven';
  bridge.appAuth = {state: 'app', expiresAt: Math.floor(Date.now() / 1000) + 3600};
  const sent = [];
  let answer = [];
  let tick = 0;
  const ingest = (ids, mode = 'idle') => {
    tick += 1;
    const inner = {mode};
    if (spec.unit !== null) inner.temperatureUnit = spec.unit || 'F';
    if (spec.processedList !== false) inner.processedCommandIds = ids;
    const state = {state: inner, nodes: {timer: {mode: 'idle'}, door: {closed: true}},
      updatedTimestamp: new Date(Date.now() - 2000 + tick).toISOString()};
    if (mode === 'cook') state.cook = {cookId: 'someone-elses-cook'};
    bridge.handleFrame(JSON.stringify({command: 'EVENT_APO_STATE',
      payload: {cookerId: bridge.cookerId, type: 'oven_v2', state}}), 'app');
  };
  const socket = (lane) => ({readyState: 1, send: (body) => {
    const frame = JSON.parse(body);
    const report = frame.command === 'CMD_APO_SET_TEMPERATURE_UNIT';
    const unit = report ? frame.payload.payload.temperatureUnit : null;
    sent.push(unit ? [lane, frame.command, unit] : [lane, frame.command]);
    const reply = () => ingest([frame.requestId, 'older-command']);
    if (unit && answer.includes(lane)) setTimeout(reply, 5);
  }});
  bridge.ws = socket('pat');
  bridge.appWs = socket('app');
  ingest(['older-command']);
  const results = [];
  for (const step of spec.steps) {
    if (step.answer) answer = step.answer;
    else if (step.stale) bridge.lastStateMs = Date.now() - 130000;
    else if (step.refresh) results.push(await bridge.requestRefresh());
    else if (step.operation) {
      const wait = step.wait === true;
      const route = {operation: step.operation, preset: 'dry-preheat-180', wait};
      results.push(await bridge.requestSemantic(route));
    }
  }
  write(JSON.stringify({results, sent, statusWrites, inhibited: bridge.arbiter.startInhibited,
    refresh: bridge.refreshStats,
    records: bridge.arbiter.history.map((record) => bridge.arbiter.view(record))}));
  process.exit(0);
})();
"""
    return node(script, str(MAIN), json.dumps({"steps": steps, **spec}))


def test_stale_sample_is_refreshed_and_start_is_dispatched() -> None:
    result = bridge_scenario([{"answer": ["app"]}, {"stale": True}, {"operation": "start"}])
    assert result["results"][0]["state"] == "sent"
    assert result["sent"] == [["app", PING, "F"], ["app", START]]
    assert result["refresh"]["sent"] == 1
    assert result["refresh"]["latest"]["reason"] == "fresh_device_state"


def test_fresh_sample_sends_no_report_request() -> None:
    result = bridge_scenario([{"operation": "start"}])
    assert result["results"][0]["state"] == "sent"
    assert result["sent"] == [["app", START]]
    assert result["refresh"]["sent"] == 0


def test_report_request_falls_over_to_the_second_lane() -> None:
    result = bridge_scenario([{"answer": ["pat"]}, {"stale": True}, {"operation": "start"}])
    assert result["results"][0]["state"] == "sent"
    assert result["sent"] == [["app", PING, "F"], ["pat", PING, "F"], ["app", START]]
    assert result["refresh"]["latest"]["lanes"] == ["app", "pat"]


def test_unanswered_report_request_still_refuses_a_stale_start() -> None:
    result = bridge_scenario([{"stale": True}, {"operation": "start"}])
    assert result["results"][0]["state"] == "rejected"
    assert result["results"][0]["reason"] == "device_state_unavailable"
    # One request per lane, then the refusal: an unanswered oven is not asked twice.
    assert result["sent"] == [["app", PING, "F"], ["pat", PING, "F"]]
    assert result["refresh"]["latest"]["reason"] == "no_newer_state"


def test_unknown_temperature_unit_sends_nothing() -> None:
    result = bridge_scenario([{"stale": True}, {"operation": "start"}], unit=None)
    assert result["results"][0]["reason"] == "device_state_unavailable"
    assert result["sent"] == []
    assert result["refresh"]["latest"]["reason"] == "temperature_unit_unknown"


def test_report_request_repeats_the_unit_the_oven_reported() -> None:
    result = bridge_scenario([{"answer": ["app"]}, {"stale": True}, {"refresh": True}], unit="C")
    assert result["sent"] == [["app", PING, "C"]]


def test_stop_never_waits_for_a_report() -> None:
    result = bridge_scenario([{"stale": True}, {"operation": "stop"}])
    assert result["results"][0]["state"] == "sent"
    assert result["sent"] == [["app", STOP]]


def test_explicit_refresh_reports_and_writes_the_status_document() -> None:
    result = bridge_scenario(
        [{"answer": ["app"]}, {"refresh": True}, {"stale": True}, {"refresh": True}]
    )
    already, pinged = result["results"]
    assert already["fresh"] is True
    assert already["pinged"] is False
    assert already["reason"] == "already_fresh"
    assert pinged["operation"] == "refresh"
    assert pinged["state"] == "confirmed"
    assert pinged["fresh"] is True
    assert pinged["pinged"] is True
    assert pinged["lanes"] == ["app"]
    assert 0 <= pinged["device_age_ms"] <= 15000
    assert result["statusWrites"] == 2
    assert result["sent"] == [["app", PING, "F"]]


def test_explicit_refresh_without_an_answer_is_not_confirmed() -> None:
    result = bridge_scenario([{"stale": True}, {"refresh": True}])
    assert result["results"][0]["state"] == "outcome_unknown"
    assert result["results"][0]["fresh"] is False
    assert result["results"][0]["reason"] == "no_newer_state"


def test_start_the_oven_skipped_ends_rejected_and_the_next_start_goes_out() -> None:
    # The fixture oven answers report requests and ignores START, so at the
    # confirmation deadline its processed list names the later report request
    # and not the START: proof nothing happened.
    result = bridge_scenario(
        [{"answer": ["app"]}, {"operation": "start", "wait": True}, {"operation": "start"}]
    )
    skipped, retried = result["results"]
    assert skipped["state"] == "rejected"
    assert skipped["reason"] == "not_processed_by_device"
    assert result["records"][0]["diagnostics"]["device_processed"] is False
    assert result["inhibited"] is False
    assert retried["state"] == "sent"
    assert [frame[1] for frame in result["sent"]] == [START, PING, START]


def test_unknown_start_inhibition_lifts_when_the_oven_proves_it_is_idle() -> None:
    result = bridge_scenario(
        [
            {"operation": "start", "wait": True},  # no evidence at all: unknown
            {"answer": ["app"]},
            {"operation": "start"},  # a report request proves idle and progress
        ]
    )
    unknown, retried = result["results"]
    assert unknown["state"] == "outcome_unknown"
    assert unknown["reason"] == "confirmation_timeout"
    assert retried["state"] == "sent"
    assert result["records"][0]["diagnostics"]["reconciliation"] == "not_processed_by_device"
    assert result["inhibited"] is False


def test_without_a_processed_list_an_unknown_start_still_inhibits() -> None:
    result = bridge_scenario(
        [
            {"operation": "start", "wait": True},
            {"answer": ["app"]},
            {"operation": "start"},
        ],
        processedList=False,
    )
    unknown, refused = result["results"]
    assert unknown["state"] == "outcome_unknown"
    assert refused["reason"] == "start_inhibited"
    assert result["inhibited"] is True
    # Old firmware: no proof request at the deadline, one for the inhibited retry.
    assert [frame[1] for frame in result["sent"]] == [START, PING]


# -------------------------------------------------------------- the arbiter


def state(second: int, ids: list[str] | None, mode: str = "idle") -> dict[str, Any]:
    inner: dict[str, Any] = {"mode": mode, "cavityOverheated": False}
    if ids is not None:
        inner["processedCommandIds"] = ids
    sample: dict[str, Any] = {
        "updatedTimestamp": f"2026-12-05T15:00:{second:02d}.000Z",
        "state": inner,
        "nodes": {
            "door": {"closed": True},
            "timer": {"mode": "idle"},
            "heatingElements": {
                "top": {"failed": False, "watts": 0},
                "bottom": {"failed": False, "watts": 0},
                "rear": {"failed": False, "watts": 0},
            },
            "fan": {"failed": False},
        },
    }
    if mode == "cook":
        sample["cook"] = {"cookId": "someone-elses-cook"}
    return {"type": "state", "state": sample}


def arbiter_scenario(actions: list[dict[str, Any]]) -> dict[str, Any]:
    """``$START`` in a processed list stands for the first frame's request id."""
    script = r"""
const { CommandArbiter } = require(process.argv[1]);
const actions = JSON.parse(process.argv[2]);
const sent = [];
let uuid = 0;
const arbiter = new CommandArbiter({uuid: () => `id-${++uuid}`, now: () => 1000});
const socket = () => ({readyState: 1, send: (body) => sent.push(JSON.parse(body))});
arbiter.setTransport('app', socket());
arbiter.setTransport('pat', socket());
arbiter.setIdentity('oven-test');
arbiter.setAppAuth({state: 'app', expiresAt: 5000});
const results = [];
for (const action of actions) {
  if (action.type === 'state') {
    const ids = action.state.state.processedCommandIds;
    const own = (id) => id === '$START' ? sent[0].requestId : id;
    if (ids) action.state.state.processedCommandIds = ids.map(own);
    arbiter.acceptState(action.state);
  } else if (action.type === 'start') results.push(arbiter.startPreset('dry-preheat-180'));
  else if (action.type === 'note') arbiter.noteCommandSent(action.id);
  else if (action.type === 'expire') arbiter.expireCurrent();
}
const first = arbiter.history.find((record) => record.requestId === sent[0].requestId);
process.stdout.write(JSON.stringify({results, inhibited: arbiter.startInhibited,
  first: arbiter.view(first), commands: sent.map((frame) => frame.command)}));
"""
    return node(script, str(OPERATIONS), json.dumps(actions))


START_ACTION = {"type": "start"}
EXPIRE = {"type": "expire"}


def note(command_id: str) -> dict[str, Any]:
    return {"type": "note", "id": command_id}


def test_later_command_processed_without_the_start_proves_it_was_skipped() -> None:
    result = arbiter_scenario(
        [state(0, ["old"]), START_ACTION, note("ping"), state(1, ["ping", "old"]), EXPIRE]
    )
    assert result["first"]["state"] == "rejected"
    assert result["first"]["reason"] == "not_processed_by_device"
    assert result["first"]["diagnostics"]["device_processed"] is False
    assert result["first"]["diagnostics"]["timeout_reason"] == "confirmation_timeout"
    assert result["inhibited"] is False


def test_command_sent_before_the_start_proves_nothing() -> None:
    result = arbiter_scenario(
        [state(0, ["old"]), note("earlier"), START_ACTION, state(1, ["earlier", "old"]), EXPIRE]
    )
    assert result["first"]["state"] == "outcome_unknown"
    assert result["first"]["diagnostics"]["device_processed"] is None
    assert result["inhibited"] is True


def test_processed_start_that_shows_another_cook_is_unknown_until_idle() -> None:
    actions = [
        state(0, ["old"]),
        START_ACTION,
        state(1, ["$START", "old"], mode="cook"),
        EXPIRE,
    ]
    cooking = arbiter_scenario(actions)
    assert cooking["first"]["state"] == "outcome_unknown"
    assert cooking["first"]["diagnostics"]["device_processed"] is True
    assert cooking["inhibited"] is True

    still_cooking = arbiter_scenario(
        [*actions, note("ping"), state(2, ["ping", "$START", "old"], mode="cook")]
    )
    assert still_cooking["inhibited"] is True

    idle = arbiter_scenario([*actions, note("ping"), state(2, ["ping", "$START", "old"])])
    assert idle["inhibited"] is False
    assert idle["first"]["diagnostics"]["reconciliation"] == "processed_then_idle"
    assert idle["first"]["diagnostics"]["device_processed"] is True


def test_unknown_start_inhibition_lifts_only_on_progress_and_idle() -> None:
    unknown = [state(0, ["old"]), START_ACTION, EXPIRE]
    refused = arbiter_scenario([*unknown, START_ACTION])
    assert refused["results"][1]["reason"] == "start_inhibited"

    no_progress = arbiter_scenario([*unknown, state(1, ["old"])])
    assert no_progress["inhibited"] is True

    lifted = arbiter_scenario([*unknown, note("ping"), state(1, ["ping", "old"]), START_ACTION])
    assert lifted["first"]["diagnostics"]["reconciliation"] == "not_processed_by_device"
    assert lifted["results"][1]["state"] == "sent"
    assert lifted["commands"] == [START, START]


def test_later_command_deep_in_the_list_is_not_proof() -> None:
    deep = ["a", "b", "c", "d", "e", "ping", "old"]
    result = arbiter_scenario(
        [state(0, ["old"]), START_ACTION, EXPIRE, note("ping"), state(1, deep)]
    )
    assert result["inhibited"] is True
    near = ["a", "b", "c", "d", "ping", "old"]
    result = arbiter_scenario(
        [state(0, ["old"]), START_ACTION, EXPIRE, note("ping"), state(1, near)]
    )
    assert result["inhibited"] is False


def test_state_without_a_processed_list_is_no_evidence() -> None:
    result = arbiter_scenario(
        [state(0, None), START_ACTION, note("ping"), state(1, None), EXPIRE, state(2, None)]
    )
    assert result["first"]["state"] == "outcome_unknown"
    assert result["first"]["diagnostics"]["device_processed"] is None
    assert result["inhibited"] is True


# ---------------------------------------------------------------- the route


def test_refresh_is_a_fixed_empty_object_route_with_a_longer_submit_deadline() -> None:
    script = r"""
const httpContract = require(process.argv[1]);
const { OPERATION_DEADLINES } = require(process.argv[2]);
const check = (body) => httpContract.validateRequest({source: '192.0.2.6', path: '/v1/oven/refresh',
  method: 'POST', authorization: 'Bearer fixed', contentType: 'application/json', body},
  {source: '192.0.2.6', token: 'fixed'});
process.stdout.write(JSON.stringify({ok: check('{}'), extra: check('{"unit":"C"}'),
  deadlines: OPERATION_DEADLINES}));
"""
    result = node(script, str(HTTP), str(PROTOCOL))
    assert result["ok"]["status"] == 200
    assert result["ok"]["operation"] == "refresh"
    assert result["extra"]["reason"] == "body_must_be_empty_object"
    deadlines = result["deadlines"]
    # Dispatch may now follow two report waits and the app-auth wait.
    assert deadlines["cli_submit_timeout_ms"] >= 6000 + deadlines["app_auth_wait_ms"] + 6000


# ------------------------------------------------------------------ the CLI


def document(age_seconds: float) -> dict[str, Any]:
    stamp = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
    return {
        "available": True,
        "updated": stamp,
        "last_seen": stamp,
        "device_updated": stamp,
        "telemetry_conflict": False,
        "entities": {
            "binary_sensor.kitchen_anova_oven_data_fresh": "on",
            "sensor.kitchen_anova_oven_mode": "idle",
        },
    }


class FixtureBridge:
    """A local stand-in for the private command route. Never the real bridge."""

    def __init__(self, tmp_path: Path, *, answers: bool) -> None:
        self.requests: list[tuple[str, str | None, bytes]] = []
        base = tmp_path / ("answering" if answers else "silent")
        base.mkdir(exist_ok=True)
        self.status_file = base / "status.json"
        self.status_file.write_text(json.dumps(document(600)), encoding="utf-8")
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                outer.requests.append((self.path, self.headers.get("x-anova-operation-id"), body))
                payload: dict[str, Any]
                if self.path == "/v1/oven/refresh":
                    if answers:
                        outer.status_file.write_text(json.dumps(document(0)), encoding="utf-8")
                    payload = {"operation": "refresh", "fresh": answers}
                else:
                    payload = {
                        "operation": "stop",
                        "operation_id": "op-stop",
                        "state": "confirmed" if answers else "outcome_unknown",
                        "reason": "fresh_idle_zero_power" if answers else "confirmation_timeout",
                    }
                    if answers:
                        # The bridge publishes the confirming sample with the record.
                        record = {**payload, "client_operation_id": outer.requests[-1][1]}
                        confirming = document(0)
                        confirming["entities"]["sensor.kitchen_anova_oven_element_power"] = "0"
                        confirming["operations"] = [record]
                        outer.status_file.write_text(json.dumps(confirming), encoding="utf-8")
                encoded = json.dumps(payload).encode()
                self.send_response(200 if answers else 504)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env_file = base / "anova.env"
        self.env_file.write_text(
            "ANOVA_BRIDGE_HTTP_BIND=127.0.0.1\n"
            f"ANOVA_BRIDGE_HTTP_PORT={self.server.server_address[1]}\n"
            "ANOVA_BRIDGE_COMMAND_TOKEN=synthetic-test-token\n",
            encoding="utf-8",
        )

    def run(self, *args: str, env_file: Path | None = None) -> tuple[int, dict[str, Any]]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HASS_", "ANOVA_"))}
        env.update(
            ANOVA_OVEN_ENV_FILE=str(env_file or self.env_file),
            ANOVA_BRIDGE_STATUS_FILE=str(self.status_file),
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


@pytest.fixture
def answering(tmp_path: Path) -> Any:
    bridge = FixtureBridge(tmp_path, answers=True)
    yield bridge
    bridge.close()


@pytest.fixture
def silent(tmp_path: Path) -> Any:
    bridge = FixtureBridge(tmp_path, answers=False)
    yield bridge
    bridge.close()


def test_status_asks_for_a_report_when_the_reading_is_old(answering: FixtureBridge) -> None:
    code, result = answering.run("status")
    assert code == 0
    assert result["fresh"] is True
    assert result["refreshed"] is True
    assert [(path, body) for path, _, body in answering.requests] == [("/v1/oven/refresh", b"{}")]
    # The reading is now recent, so a second status is a plain local read.
    code, result = answering.run("status")
    assert code == 0
    assert result["refreshed"] is None
    assert len(answering.requests) == 1


def test_status_no_refresh_is_a_local_read(answering: FixtureBridge) -> None:
    code, result = answering.run("status", "--no-refresh")
    assert code == 2
    assert result["fresh"] is False
    assert result["refreshed"] is None
    assert answering.requests == []


def test_status_reports_an_old_reading_when_the_oven_does_not_answer(
    silent: FixtureBridge, tmp_path: Path
) -> None:
    code, result = silent.run("status")
    assert code == 2
    assert result["fresh"] is False
    assert result["refreshed"] is False
    code, result = silent.run("status", env_file=tmp_path / "missing.env")
    assert code == 2
    assert result["refreshed"] is False
    assert len(silent.requests) == 1


def test_refresh_command_exit_code_follows_the_oven(
    answering: FixtureBridge, silent: FixtureBridge, tmp_path: Path
) -> None:
    assert answering.run("refresh") == (0, {"operation": "refresh", "fresh": True})
    assert silent.run("refresh") == (2, {"operation": "refresh", "fresh": False})
    code, result = answering.run("refresh", env_file=tmp_path / "missing.env")
    assert code == 2
    assert result == {"operation": "local", "state": "rejected", "reason": "bridge_unavailable"}


def test_stop_command_sends_once_with_its_own_operation_id(
    answering: FixtureBridge, silent: FixtureBridge
) -> None:
    code, result = answering.run("stop")
    assert code == 0
    assert result["state"] == "confirmed"
    assert result["reason"] == "fresh_idle_zero_power"
    assert result["submitted"] is True
    assert result["oven"]["mode"] == "idle"
    assert result["oven"]["element_power_watts"] == "0"
    [(path, client_id, body)] = answering.requests
    assert path == "/v1/oven/stop"
    assert body == b"{}"
    assert client_id == result["client_operation_id"]
    code, result = silent.run("stop")
    assert code == 2
    assert result["state"] == "outcome_unknown"
    assert result["oven"] is None
    assert len(silent.requests) == 1


def test_stop_command_without_a_bridge_is_bridge_unavailable(tmp_path: Path) -> None:
    bridge = FixtureBridge(tmp_path, answers=True)
    bridge.close()
    code, result = bridge.run("stop")
    assert code == 2
    assert result == {"operation": "local", "state": "rejected", "reason": "bridge_unavailable"}
