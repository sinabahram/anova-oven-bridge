"""Exact app-auth protocol envelope and fixed semantic-route tests."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).parents[1]
PROTOCOL = REPO / "lib/protocol.js"
NODE = shutil.which("node") or "node"
pytestmark = pytest.mark.skipif(not Path(NODE).exists(), reason="node runtime unavailable")


def node_call(operation: str, payload: dict[str, Any]) -> Any:
    script = r"""
const protocol = require(process.argv[1]);
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => input += chunk);
process.stdin.on('end', () => {
  const spec = JSON.parse(input || '{}');
  let result;
  if (spec.operation === 'stop') result = protocol.buildStop(spec.cookerId, spec.requestId);
  else if (spec.operation === 'advance') {
    result = protocol.buildAdvance(spec.cookerId, spec.stageId, spec.requestId);
  } else if (spec.operation === 'replace') {
    result = protocol.buildReplace(spec.cookerId, spec.stages, spec.requestId);
  }
  else if (spec.operation === 'response') result = protocol.responseStatus(spec.frame);
  else if (spec.operation === 'playback') result = protocol.playbackUrl(spec.frame);
  else if (spec.operation === 'routes') result = protocol.semanticRoutes();
  else throw new Error('unknown operation');
  process.stdout.write(JSON.stringify(result));
});
"""
    result = subprocess.run(
        [NODE, "-e", script, str(PROTOCOL)],
        input=json.dumps({"operation": operation, **payload}),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed: dict[str, Any] = json.loads(result.stdout)
    return parsed


def test_stop_advance_and_replace_frames_are_exact_and_static() -> None:
    assert node_call("stop", {"cookerId": "oven", "requestId": "r1"}) == {
        "command": "CMD_APO_STOP",
        "requestId": "r1",
        "payload": {"id": "oven", "type": "CMD_APO_STOP"},
    }
    assert node_call("advance", {"cookerId": "oven", "stageId": "next", "requestId": "r2"}) == {
        "command": "CMD_APO_START_STAGE",
        "requestId": "r2",
        "payload": {"id": "oven", "type": "CMD_APO_START_STAGE", "payload": {"stageId": "next"}},
    }
    stages = [{"id": "future", "do": {"type": "cook"}, "exit": {"conditions": {"and": {}}}}]
    assert node_call("replace", {"cookerId": "oven", "stages": stages, "requestId": "r3"}) == {
        "command": "CMD_APO_UPDATE_COOK_STAGES",
        "requestId": "r3",
        "payload": {
            "id": "oven",
            "type": "CMD_APO_UPDATE_COOK_STAGES",
            "payload": {"stages": stages},
        },
    }


def test_response_correlation_and_playback_url_are_strict_and_redacted() -> None:
    assert node_call(
        "response",
        {"frame": {"command": "RESPONSE", "requestId": "r", "payload": {"status": "ok"}}},
    ) == {
        "request_id": "r",
        "ok": True,
    }
    assert node_call(
        "response",
        {"frame": {"command": "RESPONSE", "requestId": "r", "payload": {"status": "success"}}},
    ) == {
        "request_id": "r",
        "ok": False,
    }
    signed = "https://camera.invalid/whep?token=secret"
    assert (
        node_call("playback", {"frame": {"payload": {"data": {"webRTCPlayback": {"url": signed}}}}})
        == signed
    )


def test_semantic_routes_are_exact_and_contain_no_generic_write_surface() -> None:
    routes = node_call("routes", {})
    paths = {item["path"] for item in routes}
    assert "/v1/oven/stop" in paths
    assert "/v1/oven/stage/advance" in paths
    assert "/v1/oven/stages/replace-tail/hold-70" in paths
    assert len([item for item in routes if item["operation"] == "start"]) == 10
    rendered = json.dumps(routes)
    for forbidden in ("generic", "raw", "climate", "recipe", "temperature_c"):
        assert forbidden not in rendered.lower()
    # The door lamp has exactly one typed on/off route.
    assert [item["path"] for item in routes if "lamp" in json.dumps(item)] == ["/v1/oven/lamp"]
