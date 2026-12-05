"""Read-only operator paths: fixture transport only, never production credentials."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from test_anova_oven_operator import CLI, NODE

DOOR = "sensor.kitchen_anova_oven_door_state"
BINARY = "binary_sensor.kitchen_anova_oven_door_open"


def invoke(args: list[str], tmp_path: Path, **extra: str) -> tuple[int, dict[str, Any]]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HASS_", "ANOVA_"))}
    env.update(
        ANOVA_HISTORY_ENV_FILE=str(tmp_path / "missing.env"),
        # status may ask the bridge for a report; never the real one from a test.
        ANOVA_OVEN_ENV_FILE=str(tmp_path / "missing.env"),
        ANOVA_BRIDGE_STATUS_FILE=str(tmp_path / "status.json"),
        **extra,
    )
    result = subprocess.run(
        [NODE, str(CLI), *args], capture_output=True, text=True, env=env, timeout=8
    )
    assert result.stderr == ""
    return result.returncode, json.loads(result.stdout)


def test_status_fresh_and_no_credentials(tmp_path: Path) -> None:
    now = datetime.now(UTC).isoformat()
    data = {
        "available": True,
        "updated": now,
        "last_seen": now,
        "device_updated": now,
        "telemetry_conflict": False,
        "entities": {
            "binary_sensor.kitchen_anova_oven_data_fresh": "on",
            "sensor.kitchen_anova_oven_mode": "idle",
            "sensor.kitchen_anova_oven_cook_session": "idle",
            "sensor.kitchen_anova_oven_timer": "idle",
            "sensor.kitchen_anova_oven_element_power": "0",
        },
        "unrelated_secret": "must-not-appear",
    }
    (tmp_path / "status.json").write_text(json.dumps(data))
    code, result = invoke(["status"], tmp_path)
    assert code == 0
    assert result["fresh"] is True
    assert result["device_updated"] == now
    assert result["mode"] == "idle"
    assert result["element_power_watts"] == "0"
    assert "must-not-appear" not in json.dumps(result)
    data["last_seen"] = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    (tmp_path / "status.json").write_text(json.dumps(data))
    code, result = invoke(["status"], tmp_path)
    assert code == 2
    assert result["fresh"] is False


def status_document(device_updated: str | None) -> dict[str, Any]:
    """A just-written, just-received status document; only the device time varies."""
    now = datetime.now(UTC).isoformat()
    data: dict[str, Any] = {
        "available": True,
        "updated": now,
        "last_seen": now,
        "telemetry_conflict": False,
        "entities": {
            "binary_sensor.kitchen_anova_oven_data_fresh": "on",
            "sensor.kitchen_anova_oven_mode": "idle",
            "sensor.kitchen_anova_oven_connectivity": "connected",
        },
    }
    if device_updated is not None:
        data["device_updated"] = device_updated
    return data


def test_status_refuses_newly_received_590s_old_device_reading(tmp_path: Path) -> None:
    """Receipt time is not device age: every other field says fresh, the device time does not."""
    old = (datetime.now(UTC) - timedelta(seconds=590)).isoformat()
    (tmp_path / "status.json").write_text(json.dumps(status_document(old)))
    code, result = invoke(["status"], tmp_path)
    assert code == 2
    assert result["fresh"] is False
    assert result["device_updated"] == old
    # Stale evidence is not relabelled as a physical disconnect.
    assert result["connectivity"] == "connected"
    assert result["mode"] == "idle"


@pytest.mark.parametrize(
    ("device_offset_seconds", "fresh"),
    [(-2, True), (-15.5, False), (-590, False), (3, True), (60, False), (None, False)],
)
def test_status_device_age_window_and_missing_legacy_evidence(
    tmp_path: Path, device_offset_seconds: float | None, fresh: bool
) -> None:
    device = (
        None
        if device_offset_seconds is None
        else (datetime.now(UTC) + timedelta(seconds=device_offset_seconds)).isoformat()
    )
    (tmp_path / "status.json").write_text(json.dumps(status_document(device)))
    code, result = invoke(["status"], tmp_path)
    assert result["fresh"] is fresh
    assert code == (0 if fresh else 2)
    assert result["device_updated"] == device


def test_bridge_publishes_newly_received_590s_old_reading_as_not_fresh(tmp_path: Path) -> None:
    """The bridge itself: an old device sample delivered now is neither command-fresh nor
    data_fresh, stays so across an ordinary publish, and its status document carries that
    sample's own device time. A strictly newer sample restores freshness."""
    main = CLI.parents[1] / "lib" / "main.js"
    script = r"""
const { Bridge } = require(process.argv[1]);
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = () => true;
(async () => {
  const bridge = new Bridge({ANOVA_PAT: 'synthetic', HASS_URL: 'http://127.0.0.1:1', HASS_TOKEN: 'synthetic'});
  bridge.schedulePublish = () => {};
  const puts = [];
  bridge.putState = async (key, payload) => { puts.push([key, payload.state]); };
  const written = [];
  bridge.writeStatusFile = (payloads) => { written.push(bridge.statusSummary(payloads)); };
  const frame = (command, payload) => JSON.stringify({command, payload});
  const sample = (updatedTimestamp) => ({
    updatedTimestamp, state: {mode: 'idle'},
    nodes: {timer: {mode: 'idle'}, door: {closed: true},
      heatingElements: {top: {watts: 0}, bottom: {watts: 0}, rear: {watts: 0}}},
  });
  const observe = (updatedTimestamp) => bridge.handleFrame(frame('EVENT_APO_STATE',
    {type: 'oven_v2', cookerId: 'synthetic-oven', state: sample(updatedTimestamp)}), 'app');
  const flag = 'binary_sensor.kitchen_anova_oven_data_fresh';
  const view = () => {
    const status = written[written.length - 1];
    return {
      sample: bridge.sampleFreshness(), data_fresh: bridge.dataFresh(),
      command_ready: bridge.deviceCommandReady(), available: bridge.available,
      device_updated: status.device_updated, data_fresh_until: status.data_fresh_until,
      flag: status.entities[flag],
      connectivity: status.entities['sensor.kitchen_anova_oven_connectivity'],
      put_flag: puts.filter(([key]) => key === 'data_fresh').map(([, state]) => state),
      status,
    };
  };
  bridge.handleFrame(frame('EVENT_APO_WIFI_LIST',
    [{type: 'oven_v2', cookerId: 'synthetic-oven'}]), 'app');
  const old = new Date(Date.now() - 590000).toISOString();
  observe(old);
  await bridge.publishNow(true);
  const first = view();
  await bridge.publishNow(false); // an ordinary pass must not turn the flag back on
  await bridge.publishNow(true);
  const again = view();
  const recent = new Date(Date.now() - 1000).toISOString();
  observe(recent);
  await bridge.publishNow(true);
  const renewed = view();
  write(JSON.stringify({old, recent, first, again, renewed}));
  process.exit(0);
})();
"""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HASS_", "ANOVA_"))}
    env["ANOVA_BRIDGE_STATE_DIR"] = str(tmp_path / "state")
    completed = subprocess.run(
        [NODE, "-e", script, str(main)], capture_output=True, text=True, env=env, timeout=20
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert not (tmp_path / "state").exists(), "the fixture bridge writes no status file"

    for label in ("first", "again"):
        stale = result[label]
        assert stale["sample"]["sample_fresh"] is False, label
        assert stale["sample"]["reason"] == "device_sample_stale", label
        assert stale["command_ready"] is False, label
        assert stale["data_fresh"] is False, label
        assert stale["flag"] == "off", label
        assert stale["device_updated"] == result["old"], label
        assert stale["data_fresh_until"] is None, label
        # The reading is still published as the last observation, not as a disconnect.
        assert stale["available"] is True, label
        assert stale["connectivity"] == "connected", label
        assert set(stale["put_flag"]) == {"off"}, label
    # The operator read path refuses the same document the bridge wrote.
    (tmp_path / "status.json").write_text(json.dumps(result["first"]["status"]))
    code, read = invoke(["status"], tmp_path)
    assert code == 2
    assert read["fresh"] is False
    assert read["device_updated"] == result["old"]

    renewed = result["renewed"]
    assert renewed["sample"]["sample_fresh"] is True
    assert renewed["data_fresh"] is True
    assert renewed["flag"] == "on"
    assert renewed["device_updated"] == result["recent"]
    assert renewed["data_fresh_until"] is not None
    assert renewed["put_flag"][-1] == "on"
    (tmp_path / "status.json").write_text(json.dumps(renewed["status"]))
    code, read = invoke(["status"], tmp_path)
    assert code == 0
    assert read["fresh"] is True
    assert read["device_updated"] == result["recent"]


@pytest.mark.parametrize("change", [{"telemetry_conflict": True}, {"available": False}])
def test_status_fails_closed(tmp_path: Path, change: dict[str, Any]) -> None:
    now = datetime.now(UTC).isoformat()
    (tmp_path / "status.json").write_text(
        json.dumps({"updated": now, "last_seen": now, "entities": {}, **change})
    )
    code, result = invoke(["status"], tmp_path)
    assert code == 2
    assert result["fresh"] is False


def test_missing_status_and_history_env_are_sanitized(tmp_path: Path) -> None:
    code, result = invoke(["status"], tmp_path)
    assert code == 2
    assert result["reason"] == "status_unavailable"
    code, result = invoke(
        ["history", "--since", "2026-11-20T04:16:10Z", "--until", "2026-11-20T04:33:00Z"], tmp_path
    )
    assert code == 2
    assert result["reason"] == "history_unavailable"


@pytest.mark.parametrize(
    "args",
    [
        ["history"],
        ["history", "--since", "yesterday"],
        ["history", "--since", "2026-11-20T04:16:10"],
        ["history", "--since", "2026-11-20T04:16:10Z", "--until", "2026-11-01T00:00:00Z"],
        ["history", "--since", "2026-11-01T00:00:00Z", "--until", "2026-11-20T00:00:00Z"],
        ["history", "--since", "2026-11-20T04:16:10Z", "--token", "not-a-secret"],
    ],
)
def test_history_validates_before_credentials(args: list[str], tmp_path: Path) -> None:
    code, result = invoke(args, tmp_path)
    assert code == 2
    assert result["reason"] in {"history_arguments_invalid", "history_window_invalid"}


class HistoryServer:
    def __init__(self, response: object, status: int = 200) -> None:
        self.requests: list[str] = []
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:
                owner.requests.append(self.path)
                assert self.headers["Authorization"] == "Bearer fixture-only"
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())

            def do_POST(self) -> None:
                raise AssertionError("read-only command attempted a mutation")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def row(entity: str, state: str, time: str) -> dict[str, str]:
    return {"entity_id": entity, "state": state, "last_changed": time}


def call_history(tmp_path: Path, server: HistoryServer) -> tuple[int, dict[str, Any]]:
    return invoke(
        ["history", "--since", "2026-11-20T04:16:10Z", "--until", "2026-11-20T04:33:00Z"],
        tmp_path,
        HASS_URL=f"http://127.0.0.1:{server.server.server_port}",
        HASS_TOKEN="fixture-only",
    )


def test_history_excludes_boundary_and_reports_both_sensors(tmp_path: Path) -> None:
    response = [
        [
            row(entity, shut, "2026-11-20T04:16:10Z"),
            row(entity, opened, "2026-11-20T04:27:10Z"),
            row(entity, shut, "2026-11-20T04:27:19Z"),
        ]
        for entity, opened, shut in [(DOOR, "open", "closed"), (BINARY, "on", "off")]
    ]
    server = HistoryServer(response)
    try:
        code, result = call_history(tmp_path, server)
        assert code == 0
        assert result["food_loading_proven"] is False
        assert result["timezone"] == "America/New_York"
        for sensor in result["sensors"]:
            assert len(sensor["transitions"]) == 2
            assert sensor["completed_cycles"] == 1
            assert sensor["elapsed_since_close_seconds"] == 341
            assert "23:27:19" in sensor["latest_closed_local"]
        assert len(server.requests) == 1
        url = urlparse(server.requests[0])
        assert unquote(url.path) == "/api/history/period/2026-11-20T04:16:10.000Z"
        query = parse_qs(url.query)
        assert query["filter_entity_id"] == [f"{DOOR},{BINARY}"]
    finally:
        server.close()


def test_history_boundary_is_not_a_close_or_load(tmp_path: Path) -> None:
    server = HistoryServer([[row(DOOR, "closed", "2026-11-20T04:16:10Z")]])
    try:
        code, result = call_history(tmp_path, server)
        assert code == 0
        sensor = result["sensors"][0]
        assert sensor["transitions"] == []
        assert sensor["latest_closed_at"] is None
        assert sensor["elapsed_since_close_seconds"] is None
        assert result["missing_entities"] == [BINARY]
    finally:
        server.close()


def test_history_unknown_gap_not_counted_as_close(tmp_path: Path) -> None:
    server = HistoryServer(
        [
            [
                row(DOOR, "open", "2026-11-20T04:16:10Z"),
                row(DOOR, "unavailable", "2026-11-20T04:20:00Z"),
                row(DOOR, "closed", "2026-11-20T04:27:19Z"),
            ]
        ]
    )
    try:
        code, result = call_history(tmp_path, server)
        assert code == 0
        assert result["sensors"][0]["latest_closed_at"] is None
        assert result["sensors"][0]["completed_cycles"] == 0
    finally:
        server.close()


@pytest.mark.parametrize(("payload", "status"), [({"message": "secret"}, 401), ({}, 200)])
def test_history_bad_response_does_not_leak(tmp_path: Path, payload: object, status: int) -> None:
    server = HistoryServer(payload, status)
    try:
        code, result = call_history(tmp_path, server)
        assert code == 2
        assert result["reason"] == "history_unavailable"
        assert "secret" not in json.dumps(result)
    finally:
        server.close()


def test_element_power_publishes_each_distinct_device_sample(tmp_path: Path) -> None:
    main = CLI.parents[1] / "lib" / "main.js"
    script = r"""
const assert = require('node:assert/strict');
const posts = new Map();
global.fetch = async (url, options) => {
  posts.set(new URL(url).pathname.split('/').pop(), JSON.parse(options.body));
  return new Response(null, {status: 200});
};
const { Bridge } = require(process.argv[1]);
(async () => {
  const bridge = new Bridge(process.env);
  bridge.schedulePublish = () => {};
  bridge.writeStatusFile = () => {};
  const frame = (command, payload) => bridge.handleFrame(JSON.stringify({command, payload}), 'app');
  const oven = {type: 'oven_v2', cookerId: 'fixture-oven'};
  frame('EVENT_APO_WIFI_LIST', [oven]);
  const base = Date.now() - 5000;
  const stamp = (n) => new Date(base + n * 1000).toISOString();
  const observe = (n, top = {watts: 0}) => frame('EVENT_APO_STATE', {...oven, state: {
    updatedTimestamp: stamp(n), state: {mode: 'idle'},
    nodes: {timer: {mode: 'idle'}, door: {closed: true},
      heatingElements: {top, bottom: {watts: 0}, rear: {watts: 0}}},
  }});
  const power = 'sensor.kitchen_anova_oven_element_power';
  const door = 'sensor.kitchen_anova_oven_door_state';
  const mode = 'sensor.kitchen_anova_oven_mode';
  const publish = async () => {
    posts.clear();
    await bridge.publishNow(false);
    return posts.get(power);
  };

  observe(0);
  const first = await publish();
  assert.equal(String(first.state), '0');
  assert.equal(first.attributes.device_updated, stamp(0));
  assert.ok(posts.has(door) && posts.has(mode));

  observe(1);
  const second = await publish();
  assert.ok(second, 'identical watts from a newer device sample must reach HA');
  assert.equal(second.attributes.device_updated, stamp(1));
  assert.equal(second.state, first.state);
  assert.ok(!posts.has(door) && !posts.has(mode));
  assert.equal(await publish(), undefined);

  bridge.publishedAt.set('element_power', 0);
  const heartbeat = await publish();
  assert.equal(heartbeat.attributes.device_updated, stamp(1));
  assert.equal(heartbeat.state, second.state);

  observe(2, {});
  const missing = await publish();
  assert.equal(String(missing.state), '0');
  observe(3, {watts: 7});
  const changed = await publish();
  assert.equal(String(changed.state), '7');
  assert.ok(Object.entries(changed.attributes).some(([key, value]) =>
    value === 7 && first.attributes[key] === 0 && second.attributes[key] === 0 &&
    missing.attributes[key] == null), 'preserve the individual watt reading, including absence');
})().then(() => process.exit(0)).catch(error => { console.error(error); process.exit(1); });
"""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "ANOVA_BRIDGE_STATE_DIR": str(tmp_path / "state"),
        "ANOVA_PAT": "synthetic",
        "HASS_URL": "http://fixture.invalid",
        "HASS_TOKEN": "synthetic",
    }
    completed = subprocess.run(
        [NODE, "-e", script, str(main.resolve())],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert completed.returncode == 0, completed.stderr
