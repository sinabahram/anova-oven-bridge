"""Dual-source reducer and single-socket-owner tests."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
SOCKETS = REPO / "lib/sockets.js"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")


def scenario(spec: dict[str, Any]) -> dict[str, Any]:
    script = r"""
const { SourceReducer, SocketOwner } = require(process.argv[1]);
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => input += chunk);
process.stdin.on('end', () => {
  const spec = JSON.parse(input || '{}');
  if (spec.kind === 'reducer') {
    const reducer = new SourceReducer();
    const results = spec.events.map(item => reducer.accept(item.source, item.state));
    process.stdout.write(JSON.stringify({results, snapshot: reducer.snapshot()}));
    return;
  }
  const calls = [];
  const socket = name => ({
    name,
    readyState: 1,
    onopen: () => {},
    onmessage: () => {},
    onerror: () => {},
    onclose: () => {},
    close() { calls.push(`close:${name}`); },
  });
  const owner = new SocketOwner(spec.name || 'app');
  const first = socket('first');
  const second = socket('second');
  owner.replace(first);
  owner.replace(second);
  process.stdout.write(JSON.stringify({
    calls,
    first: {
      onopen: first.onopen,
      onmessage: first.onmessage,
      onerror: first.onerror,
      onclose: first.onclose,
    },
    current: owner.current().name,
  }));
});
"""
    result = subprocess.run(
        [NODE, "-e", script, str(SOCKETS)],
        input=json.dumps(spec),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def state(timestamp: str, mode: str = "idle") -> dict[str, Any]:
    return {"updatedTimestamp": timestamp, "state": {"mode": mode}}


def test_reducer_accepts_newer_state_deduplicates_equal_digest_and_fails_conflict_closed() -> None:
    result = scenario(
        {
            "kind": "reducer",
            "events": [
                {"source": "pat", "state": state("2026-08-24T00:00:00Z")},
                {"source": "app", "state": state("2026-08-24T00:00:00Z")},
                {"source": "app", "state": state("2026-08-24T00:00:00Z", "cook")},
                {"source": "app", "state": state("2026-08-24T00:00:01Z", "cook")},
            ],
        }
    )
    assert [item["status"] for item in result["results"]] == [
        "accepted",
        "duplicate",
        "telemetry_conflict",
        "accepted",
    ]
    assert result["snapshot"]["source"] == "app"
    assert result["snapshot"]["conflict"] is False


def test_socket_owner_detaches_abandoned_socket_before_close_and_keeps_one_current() -> None:
    result = scenario({"kind": "owner", "name": "app"})
    assert result["calls"] == ["close:first"]
    assert result["first"] == {"onopen": None, "onmessage": None, "onerror": None, "onclose": None}
    assert result["current"] == "second"


def test_reducer_reports_recovery_only_on_strictly_newer_state_after_conflict() -> None:
    """A digest conflict at one timestamp is cleared by strictly newer telemetry.

    Equal-time repeats keep the conflict, stale frames keep it, and the first
    strictly newer accepted state reports ``recovered`` so the bridge can run a
    bounded recovery instead of latching forever. Duplicate and stale frames
    still count as source liveness because the transport demonstrably works.
    """
    result = scenario(
        {
            "kind": "reducer",
            "events": [
                {"source": "pat", "state": state("2026-08-24T00:00:01Z")},
                {"source": "app", "state": state("2026-08-24T00:00:01Z", "cook")},
                {"source": "app", "state": state("2026-08-24T00:00:01Z", "cook")},
                {"source": "pat", "state": state("2026-08-24T00:00:00Z")},
                {"source": "app", "state": state("2026-08-24T00:00:01Z")},
                {"source": "pat", "state": state("2026-08-24T00:00:02Z")},
                {"source": "pat", "state": state("2026-08-24T00:00:03Z")},
            ],
        }
    )
    statuses = [item["status"] for item in result["results"]]
    assert statuses == [
        "accepted",
        "telemetry_conflict",
        "telemetry_conflict",
        "stale",
        "duplicate",
        "accepted",
        "accepted",
    ]
    assert [item.get("recovered", False) for item in result["results"]] == [
        False,
        False,
        False,
        False,
        False,
        True,
        False,
    ]
    assert [item.get("liveness", False) for item in result["results"]] == [
        True,
        False,
        False,
        True,
        True,
        True,
        True,
    ]
    assert result["snapshot"]["conflict"] is False
    assert result["snapshot"]["conflict_timestamp_ms"] is None
    assert result["snapshot"]["conflict_paths"] == []
    # The conflict itself names the disagreeing static field, never a value.
    assert result["results"][1]["conflict_paths"] == ["state.mode"]
    assert "cook" not in json.dumps(result["results"][1])


def test_conflict_paths_are_static_allowlisted_and_bounded() -> None:
    left = state("2026-08-24T00:00:01Z")
    right = state("2026-08-24T00:00:01Z")
    right["nodes"] = {"fan": {"speed": 0}, "cookerSerial-XYZ": {"secret": 1}}
    left["nodes"] = {"fan": {"speed": 100}, "cookerSerial-XYZ": {"secret": 2}}
    result = scenario(
        {
            "kind": "reducer",
            "events": [{"source": "pat", "state": left}, {"source": "app", "state": right}],
        }
    )
    paths = result["results"][1]["conflict_paths"]
    assert "nodes.fan.speed" in paths
    assert all("XYZ" not in item and "secret" not in item for item in paths)
    assert len(paths) <= 8
    assert "100" not in json.dumps(result["results"][1])


@pytest.mark.parametrize("added", [True, False])
def test_conflict_paths_include_added_and_removed_fields(added: bool) -> None:
    without_speed = {**state("2026-08-24T00:00:01Z"), "nodes": {"fan": {}}}
    with_speed = {**state("2026-08-24T00:00:01Z"), "nodes": {"fan": {"speed": 75}}}
    before, after = (without_speed, with_speed) if added else (with_speed, without_speed)
    result = scenario(
        {
            "kind": "reducer",
            "events": [{"source": "pat", "state": before}, {"source": "app", "state": after}],
        }
    )
    conflict = result["results"][1]
    assert conflict["status"] == "telemetry_conflict"
    assert conflict["conflict_paths"] == ["nodes.fan.speed"]
    assert result["snapshot"]["conflict_paths"] == ["nodes.fan.speed"]
    assert "75" not in json.dumps(conflict)


def test_conflict_paths_name_telemetry_keys_the_normalizer_reads() -> None:
    """Conflict naming uses the telemetry vocabulary, so a same-timestamp
    disagreement in element watts or firmware is named rather than masked."""
    left = {
        **state("2026-08-24T00:00:01Z"),
        "nodes": {
            "heatingElements": {"top": {"watts": 0, "failed": False}},
            "door": {"closed": True},
        },
        "systemInfo": {"firmwareVersion": "1", "vendorSecretField": "a"},
    }
    right = {
        **state("2026-08-24T00:00:01Z"),
        "nodes": {
            "heatingElements": {"top": {"watts": 1600, "failed": False}},
            "door": {"closed": False},
        },
        "systemInfo": {"firmwareVersion": "2", "vendorSecretField": "b"},
    }
    result = scenario(
        {
            "kind": "reducer",
            "events": [{"source": "pat", "state": left}, {"source": "app", "state": right}],
        }
    )
    paths = result["results"][1]["conflict_paths"]
    assert "nodes.heatingElements.top.watts" in paths
    assert "nodes.door.closed" in paths
    assert "systemInfo.firmwareVersion" in paths
    assert "systemInfo.?" in paths
    # The conflict result and the diagnostic history carry paths only; the
    # retained raw state itself lives elsewhere in the snapshot by design.
    serialized = json.dumps([result["results"][1], result["snapshot"]["conflict_history"]])
    assert "vendorSecretField" not in serialized
    assert "1600" not in serialized


def test_conflict_history_survives_newer_frames_coalesces_repeats_and_marks_recovery() -> None:
    """`conflict_paths` clears on the next accepted frame; the bounded history
    does not, so the exact cause of each recovered conflict remains readable."""
    t1, t2, t3 = "2026-08-24T00:00:01Z", "2026-08-24T00:00:02Z", "2026-08-24T00:00:03Z"

    def fan(ts: str, speed: int) -> dict[str, Any]:
        return {**state(ts), "nodes": {"fan": {"speed": speed}}}

    result = scenario(
        {
            "kind": "reducer",
            "events": [
                {"source": "pat", "state": state(t1)},
                {"source": "app", "state": state(t1, "cook")},
                {"source": "app", "state": state(t1, "cook")},  # same cause: coalesced
                {"source": "pat", "state": state(t2)},  # recovery frame
                {"source": "pat", "state": fan(t3, 50)},  # ordinary newer frame
                {"source": "pat", "state": fan(t3, 0)},  # new, different cause
                {"source": "app", "state": fan(t3, 100)},
            ],
        }
    )
    statuses = [item["status"] for item in result["results"]]
    assert statuses == [
        "accepted",
        "telemetry_conflict",
        "telemetry_conflict",
        "accepted",
        "accepted",
        "telemetry_conflict",
        "telemetry_conflict",
    ]
    snapshot = result["snapshot"]
    assert snapshot["conflict_count"] == 4
    history = snapshot["conflict_history"]
    assert len(history) == 3
    first, second, third = history
    assert first["paths"] == ["state.mode"]
    assert first["repeats"] == 2
    assert (first["incoming_source"], first["retained_source"]) == ("app", "pat")
    assert first["device_timestamp_ms"] == 1787529601000
    assert first["recovered"] == {"source": "pat", "device_timestamp_ms": 1787529602000}
    assert isinstance(first["observed_at_ms"], int)
    assert first["last_observed_at_ms"] >= first["observed_at_ms"]
    # A different cause at the same device timestamp is a new entry, not a repeat.
    assert second["paths"] == ["nodes.fan.speed"]
    assert (second["incoming_source"], second["retained_source"]) == ("pat", "pat")
    assert second["recovered"] is None
    assert third["paths"] == ["nodes.fan.speed"]
    assert (third["incoming_source"], third["retained_source"]) == ("app", "pat")
    # The live conflict view is unchanged: still the current conflict only.
    assert snapshot["conflict"] is True
    assert snapshot["conflict_paths"] == ["nodes.fan.speed"]
    # Entries carry static paths, the source pair and timestamps only.
    expected_keys = {
        "device_timestamp_ms",
        "incoming_source",
        "retained_source",
        "paths",
        "repeats",
        "observed_at_ms",
        "last_observed_at_ms",
        "recovered",
    }
    assert all(set(entry) == expected_keys for entry in history)
    recovered_keys = {"source", "device_timestamp_ms"}
    assert all(set(entry["recovered"] or {}) <= recovered_keys for entry in history)
    for key in ("digest", "updatedTimestamp", "cook"):
        assert key not in json.dumps(history)


def test_conflict_history_is_bounded_and_keeps_the_newest_entries() -> None:
    events: list[dict[str, Any]] = [{"source": "pat", "state": state("2026-08-24T00:00:00Z")}]
    for second in range(12):
        ts = f"2026-08-24T00:01:{second:02d}Z"
        events.append({"source": "pat", "state": state(ts)})
        # Alternate the cause so no two consecutive conflicts coalesce.
        cause = {"nodes": {"fan": {"speed": second}}} if second % 2 else {"state": {"mode": "cook"}}
        events.append({"source": "app", "state": {**state(ts), **cause}})
    result = scenario({"kind": "reducer", "events": events})
    history = result["snapshot"]["conflict_history"]
    assert result["snapshot"]["conflict_count"] == 12
    assert len(history) == 8
    assert history[-1]["device_timestamp_ms"] == 1787529671000
    assert history[0]["device_timestamp_ms"] == 1787529664000
    assert all(entry["repeats"] == 1 for entry in history)


def with_meta(base: dict[str, Any], **info: Any) -> dict[str, Any]:
    return {**base, "systemInfo": {"firmwareVersion": "1.2.3", **info}}


def test_same_timestamp_frames_differing_only_in_connection_metadata_are_not_conflicts() -> None:
    """Live evidence: app and PAT copies of one device timestamp disagreed only
    on root systemInfo.online / lastDisconnectedTimestamp. That is transport
    envelope churn, credited as liveness, never as device-state divergence."""
    t1 = "2026-08-24T00:00:01Z"
    retained = with_meta(state(t1), online=True, lastDisconnectedTimestamp="2026-08-23T00:00:00Z")
    churn_a = with_meta(state(t1), online=False, lastDisconnectedTimestamp="2026-08-24T00:00:00Z")
    churn_b = with_meta(state(t1), online=True, lastConnectedTimestamp="2026-08-24T00:00:01Z")
    result = scenario(
        {
            "kind": "reducer",
            "events": [
                {"source": "pat", "state": retained},
                {"source": "app", "state": churn_a},
                {"source": "pat", "state": churn_a},
                {"source": "app", "state": churn_b},
                {"source": "app", "state": retained},  # exact duplicate of retained
            ],
        }
    )
    statuses = [item["status"] for item in result["results"]]
    assert statuses == ["accepted", "metadata_only", "metadata_only", "metadata_only", "duplicate"]
    assert all(item["liveness"] is True for item in result["results"])
    assert sorted(result["results"][1]["metadata_paths"]) == [
        "systemInfo.lastDisconnectedTimestamp",
        "systemInfo.online",
    ]
    assert sorted(result["results"][3]["metadata_paths"]) == [
        "systemInfo.lastConnectedTimestamp",
        "systemInfo.lastDisconnectedTimestamp",
    ]
    snapshot = result["snapshot"]
    assert snapshot["conflict"] is False
    assert snapshot["conflict_count"] == 0
    assert snapshot["conflict_history"] == []
    assert snapshot["state"] == retained, "the retained state is not replaced by metadata churn"
    assert snapshot["source"] == "pat"
    assert snapshot["metadata_only"]["count"] == 3
    latest = snapshot["metadata_only"]["latest"]
    assert latest["incoming_source"] == "app"
    assert latest["retained_source"] == "pat"
    assert latest["device_timestamp_ms"] == 1787529601000
    assert set(latest) == {
        "incoming_source",
        "retained_source",
        "device_timestamp_ms",
        "paths",
        "observed_at_ms",
    }
    assert "2026-08-23" not in json.dumps([result["results"], snapshot["metadata_only"]])


@pytest.mark.parametrize(
    ("label", "mutate"),
    [
        ("state_mode", lambda s: s["state"].__setitem__("mode", "cook")),
        ("unknown_system_info_key", lambda s: s["systemInfo"].__setitem__("vendorFlag", 1)),
        ("firmware", lambda s: s["systemInfo"].__setitem__("firmwareVersion", "9")),
        ("system_info_removed", lambda s: s.pop("systemInfo")),
        ("system_info_not_object", lambda s: s.__setitem__("systemInfo", "online")),
        ("nested_online_elsewhere", lambda s: s.__setitem__("nodes", {"fan": {"online": False}})),
        ("actuator", lambda s: s.__setitem__("nodes", {"fan": {"speed": 0}})),
    ],
)
def test_metadata_exclusion_never_masks_any_other_difference(label: str, mutate: Any) -> None:
    t1 = "2026-08-24T00:00:01Z"
    retained = with_meta(state(t1), online=True)
    retained["nodes"] = {"fan": {"speed": 100, "online": True}}
    incoming = json.loads(json.dumps(retained))
    incoming["systemInfo"]["online"] = False  # metadata churn present alongside
    mutate(incoming)
    result = scenario(
        {
            "kind": "reducer",
            "events": [{"source": "pat", "state": retained}, {"source": "app", "state": incoming}],
        }
    )
    conflict = result["results"][1]
    assert conflict["status"] == "telemetry_conflict", label
    assert conflict["liveness"] is False
    assert result["snapshot"]["conflict"] is True
    assert result["snapshot"]["conflict_count"] == 1
    assert result["snapshot"]["metadata_only"]["count"] == 0
    assert "systemInfo.online" in conflict["conflict_paths"] or label in (
        "system_info_removed",
        "system_info_not_object",
    )


def test_symmetric_conflict_paths_deduplicate_sanitized_keys_and_bound_output() -> None:
    before = {**state("2026-08-24T00:00:01Z"), "nodes": {"fan": {"speed": 0}}}
    after = {
        **state("2026-08-24T00:00:01Z"),
        "nodes": {
            "fan": {"speed": 100},
            "private-key-1": "private-value-1",
            "private-key-2": "private-value-2",
            "timer": {"mode": "running", "initial": 60},
            "heatingElements": {"top": {}, "bottom": {}, "rear": {}},
            "door": {"closed": True},
            "temperatureProbe": {"connected": True},
            "steamGenerators": {"failed": False},
        },
    }
    result = scenario(
        {
            "kind": "reducer",
            "events": [{"source": "pat", "state": before}, {"source": "app", "state": after}],
        }
    )
    conflict = result["results"][1]
    paths = conflict["conflict_paths"]
    assert "nodes.fan.speed" in paths
    assert len(paths) == len(set(paths))
    assert 1 < len(paths) <= 8
    assert "private-" not in json.dumps(conflict)
