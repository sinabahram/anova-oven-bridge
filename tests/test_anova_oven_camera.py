"""Offline camera privacy, bounded-session, and worker-contract tests."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

REPO = Path(__file__).parents[1]
LIB = REPO / "lib"
CAMERA = LIB / "camera.js"
WORKER = LIB / "camera_worker.py"
LOCK = REPO / "requirements/anova-camera.lock"

# A real Node process drives the real CameraManager. The only fakes are the two
# edges the manager owns: the command transport (recorded) and the spawned
# worker (an EventEmitter child). No network, no oven, no camera, no disk.
DRIVER = r"""
'use strict';

const fs = require('node:fs');
const { EventEmitter } = require('node:events');

const scenario = process.argv[2];
const libDir = process.argv[3];

// The 50 s keepalive is captured rather than scheduled, so its lifecycle can be
// driven by hand and the whole suite stays instant and deterministic.
const realSetInterval = global.setInterval;
const realClearInterval = global.clearInterval;
let keepaliveFn = null;
let keepaliveCleared = 0;
global.setInterval = (fn, ms) => {
  if (ms === 50000) {
    keepaliveFn = fn;
    return { fake: 'keepalive' };
  }
  return realSetInterval(fn, ms);
};
global.clearInterval = (handle) => {
  if (handle && handle.fake === 'keepalive') {
    keepaliveCleared += 1;
    return undefined;
  }
  return realClearInterval(handle);
};

const camera = require(`${libDir}/camera.js`);
const { CameraManager } = camera;

function tick(rounds) {
  let chain = Promise.resolve();
  for (let index = 0; index < (rounds || 10); index += 1) {
    chain = chain.then(() => new Promise((resolve) => setImmediate(resolve)));
  }
  return chain;
}

async function until(predicate) {
  for (let index = 0; index < 400; index += 1) {
    if (predicate()) return true;
    await new Promise((resolve) => setImmediate(resolve));
  }
  return false;
}

function track(promise) {
  const record = { state: 'pending', value: null, error: null };
  promise.then(
    (value) => {
      record.state = 'resolved';
      record.value = Buffer.isBuffer(value) ? value.toString('utf8') : value ?? null;
    },
    (error) => {
      record.state = 'rejected';
      record.error = error && error.message ? error.message : String(error);
    },
  );
  return record;
}

function deferred() {
  const box = {};
  box.promise = new Promise((resolve, reject) => {
    box.resolve = resolve;
    box.reject = reject;
  });
  return box;
}

function fakeChild(options) {
  const child = new EventEmitter();
  child.killed = [];
  child.exited = false;
  child.stdinChunks = [];
  child.stdout = new EventEmitter();
  child.stdout.setEncoding = () => {};
  child.stderr = new EventEmitter();
  child.stderr.resume = () => {};
  child.stdin = { end: (chunk) => child.stdinChunks.push(String(chunk)) };
  child.fireExit = () => {
    if (child.exited) return;
    child.exited = true;
    child.emit('exit', 0, null);
  };
  child.kill = (signal) => {
    child.killed.push(signal);
    if (!options || options.exitOnKill !== false) setImmediate(() => child.fireExit());
  };
  child.line = (event) => child.stdout.emit('data', `${JSON.stringify(event)}\n`);
  return child;
}

function startResponse() {
  return { data: { webRTCPlayback: { url: 'https://stream.invalid/whep/session' } } };
}

function harness(options) {
  const config = options || {};
  const responders = config.responders || {};
  const commands = [];
  const children = [];
  const manager = new CameraManager({
    sendCommand: (command) => {
      commands.push(command);
      const responder = responders[command];
      if (responder) return responder(commands.length);
      if (command === 'CMD_APO_START_LIVE_STREAM') return Promise.resolve(startResponse());
      return Promise.resolve({ status: 'ok' });
    },
    cookerId: 'oven-under-test',
    pythonPath: '/nonexistent/python3',
    workerPath: '/nonexistent/camera_worker.py',
    spawn: () => {
      const child = fakeChild(config.child);
      children.push(child);
      return child;
    },
  });
  return { manager, commands, children };
}

function stateOf(manager) {
  return {
    worker_null: manager.worker === null,
    streaming: manager.streaming,
    frame_null: manager.frame === null,
    reason: manager.reason,
    waiters: manager.waiters.length,
    keepalive_null: manager.keepalive === null,
    idle_null: manager.idleTimer === null,
    hard_cap_null: manager.hardCap === null,
    viewers: manager.viewers,
    closing_null: manager.closing === null,
  };
}

// A worker that dies on its own: no close was asked for, nothing killed it, and
// a snapshot is still waiting on the frame that will now never come.
async function unexpectedExit() {
  const { manager, commands, children } = harness();
  await manager.addViewer();
  const spawned = await until(() => children.length === 1);
  const child = spawned ? children[0] : null;
  const pending = track(manager.snapshot(60000));
  await tick(6);
  const beforeExit = { state: stateOf(manager), pending: pending.state };
  if (child) child.fireExit();
  await tick(30);
  const afterExit = {
    state: stateOf(manager),
    pending: pending.state,
    error: pending.error,
    commands: commands.slice(),
    kills: child ? child.killed.slice() : null,
    children: children.length,
    keepalive_cleared: keepaliveCleared,
  };
  await manager.close('later_close');
  await tick(10);
  return {
    spawned,
    before_exit: beforeExit,
    after_exit: afterExit,
    final_commands: commands.slice(),
  };
}

// A keepalive START that is still in flight when the session ends: the STOP that
// closes the session must not overtake it, and must still happen exactly once.
async function keepaliveSettlement() {
  const keep = deferred();
  let starts = 0;
  const { manager, commands, children } = harness({
    responders: {
      CMD_APO_START_LIVE_STREAM: () => {
        starts += 1;
        return starts === 1 ? Promise.resolve(startResponse()) : keep.promise;
      },
    },
  });
  await manager.addViewer();
  const spawned = await until(() => children.length === 1);
  const captured = typeof keepaliveFn === 'function';
  if (captured) keepaliveFn();
  await tick(8);
  const afterFirst = commands.slice();
  if (captured) {
    keepaliveFn();
    keepaliveFn();
  }
  await tick(8);
  const afterGuarded = commands.slice();
  const closing = track(manager.close('idle'));
  await tick(30);
  const duringClose = { commands: commands.slice(), close: closing.state };
  if (captured) keepaliveFn();
  await tick(10);
  const afterStaleDuringClose = commands.slice();
  keep.reject(new Error('keepalive_rejected'));
  await tick(30);
  const afterSettlement = {
    commands: commands.slice(),
    close: closing.state,
    state: stateOf(manager),
  };
  if (captured) keepaliveFn();
  await tick(10);
  return {
    spawned,
    captured,
    after_first: afterFirst,
    after_guarded: afterGuarded,
    during_close: duringClose,
    after_stale_during_close: afterStaleDuringClose,
    after_settlement: afterSettlement,
    final_commands: commands.slice(),
    keepalive_cleared: keepaliveCleared,
    kills: children[0] ? children[0].killed.slice() : null,
  };
}

// Two closes at once, a child that dies because of them, and an oven that
// refuses the STOP: still one signal, one STOP, one reason, no recursion.
async function explicitClose() {
  const { manager, commands, children } = harness({
    responders: {
      CMD_APO_STOP_LIVE_STREAM: () => Promise.reject(new Error('stop_rejected')),
    },
  });
  await manager.addViewer();
  const spawned = await until(() => children.length === 1);
  const child = spawned ? children[0] : null;
  const pending = track(manager.snapshot(60000));
  await tick(6);
  const first = manager.close('bridge_stopping');
  const second = manager.close('oven_stop');
  const shared = first === second;
  const firstTracked = track(first);
  const secondTracked = track(second);
  await tick(40);
  return {
    spawned,
    shared_promise: shared,
    first: firstTracked.state,
    second: secondTracked.state,
    snapshot: { state: pending.state, error: pending.error },
    kills: child ? child.killed.slice() : null,
    exited: child ? child.exited : null,
    commands: commands.slice(),
    children: children.length,
    state: stateOf(manager),
  };
}

// Two viewers arriving together, a reopen that overlaps the closing session, and
// a discarded child that keeps talking after it was let go.
async function ensureLifecycle() {
  const stop = deferred();
  const { manager, commands, children } = harness({
    responders: { CMD_APO_STOP_LIVE_STREAM: () => stop.promise },
  });
  const first = track(manager.ensure());
  const second = track(manager.ensure());
  await tick(12);
  const afterConcurrent = {
    commands: commands.slice(),
    children: children.length,
    first: first.state,
    second: second.state,
  };
  const closing = track(manager.close('rotate'));
  const reopen = track(manager.ensure());
  await tick(30);
  const duringClose = {
    commands: commands.slice(),
    children: children.length,
    close: closing.state,
    reopen: reopen.state,
  };
  stop.resolve({ status: 'ok' });
  await tick(30);
  const afterStop = {
    commands: commands.slice(),
    children: children.length,
    close: closing.state,
    reopen: reopen.state,
  };
  const pending = track(manager.snapshot(60000));
  await tick(8);
  if (children[0]) {
    children[0].line({ type: 'ready' });
    children[0].line({ type: 'frame', jpeg: Buffer.from('stale-frame').toString('base64') });
  }
  await tick(12);
  const afterStale = {
    streaming: manager.streaming,
    frame_null: manager.frame === null,
    waiters: manager.waiters.length,
    pending: pending.state,
  };
  if (children[1]) {
    children[1].line({ type: 'ready' });
    children[1].line({ type: 'frame', jpeg: Buffer.from('live-frame').toString('base64') });
  }
  await tick(12);
  const afterLive = {
    streaming: manager.streaming,
    pending: pending.state,
    value: pending.value,
    waiters: manager.waiters.length,
  };
  return {
    after_concurrent: afterConcurrent,
    during_close: duringClose,
    after_stop: afterStop,
    after_stale: afterStale,
    after_live: afterLive,
    kills: children.map((child) => child.killed.slice()),
  };
}

// A close that lands while the START it will have to undo is still in flight.
async function closeDuringOpen() {
  const start = deferred();
  let starts = 0;
  const { manager, commands, children } = harness({
    responders: {
      CMD_APO_START_LIVE_STREAM: () => {
        starts += 1;
        return starts === 1 ? start.promise : Promise.resolve(startResponse());
      },
    },
  });
  const opening = track(manager.ensure());
  await tick(8);
  const beforeClose = { commands: commands.slice(), children: children.length };
  const closing = track(manager.close('bridge_stopping'));
  await tick(12);
  const duringOpen = {
    commands: commands.slice(),
    children: children.length,
    close: closing.state,
    opening: opening.state,
  };
  start.resolve(startResponse());
  await tick(40);
  const child = children[0] || null;
  return {
    before_close: beforeClose,
    during_open: duringOpen,
    after: {
      commands: commands.slice(),
      children: children.length,
      close: closing.state,
      opening: opening.state,
      kills: child ? child.killed.slice() : null,
      exited: child ? child.exited : null,
      state: stateOf(manager),
    },
  };
}

// A STOP is owed only by a session a START actually handed back a URL for.
async function stopDebt() {
  const idle = harness();
  await idle.manager.close('never_opened');
  await tick(10);

  const denied = harness({
    responders: { CMD_APO_START_LIVE_STREAM: () => Promise.resolve({ status: 403 }) },
  });
  const deniedEnsure = track(denied.manager.ensure());
  await tick(10);
  const deniedReason = denied.manager.reason;
  await denied.manager.close('after_denied');
  await tick(10);

  const broken = harness({
    responders: { CMD_APO_START_LIVE_STREAM: () => Promise.resolve({ payload: {} }) },
  });
  const brokenEnsure = track(broken.manager.ensure());
  await tick(10);
  await broken.manager.close('after_broken');
  await tick(10);

  return {
    idle: { commands: idle.commands.slice(), reason: idle.manager.reason },
    denied: {
      ensure: deniedEnsure.state,
      error: deniedEnsure.error,
      reason: deniedReason,
      commands: denied.commands.slice(),
      children: denied.children.length,
    },
    broken: {
      ensure: brokenEnsure.state,
      error: brokenEnsure.error,
      commands: broken.commands.slice(),
      children: broken.children.length,
    },
  };
}

// A worker that says why it is failing, then dies: the diagnosis outlives it.
async function workerErrorExit() {
  const { manager, commands, children } = harness();
  const pending = track(manager.snapshot(60000));
  const spawned = await until(() => children.length === 1);
  const child = spawned ? children[0] : null;
  if (child) child.line({ type: 'error', reason: 'subscription_required' });
  await tick(8);
  const afterError = { reason: manager.reason, pending: pending.state };
  if (child) child.fireExit();
  await tick(30);
  return {
    spawned,
    after_error: afterError,
    after_exit: {
      reason: manager.reason,
      pending: pending.state,
      error: pending.error,
      commands: commands.slice(),
      kills: child ? child.killed.slice() : null,
      worker_null: manager.worker === null,
      waiters: manager.waiters.length,
    },
  };
}

async function constants() {
  return {
    keepalive_ms: camera.KEEPALIVE_MS,
    idle_close_ms: camera.IDLE_CLOSE_MS,
    hard_cap_ms: camera.HARD_CAP_MS,
    exports: Object.keys(camera).sort(),
  };
}

const SCENARIOS = {
  constants,
  stop_debt: stopDebt,
  worker_error_exit: workerErrorExit,
  unexpected_exit: unexpectedExit,
  keepalive_settlement: keepaliveSettlement,
  explicit_close: explicitClose,
  ensure_lifecycle: ensureLifecycle,
  close_during_open: closeDuringOpen,
};

async function main() {
  const run = SCENARIOS[scenario];
  const result = run ? await run() : { error: `unknown scenario: ${scenario}` };
  fs.writeSync(1, `${JSON.stringify(result, null, 2)}\n`);
  process.exit(0);
}

main().catch((error) => {
  fs.writeSync(2, `${(error && error.stack) || String(error)}\n`);
  process.exit(1);
});
"""


def run_scenario(tmp_path: Path, scenario: str) -> dict[str, Any]:
    """Drive one camera lifecycle scenario in a real Node subprocess."""
    node = shutil.which("node")
    assert node, "camera lifecycle is behavioral: a real Node runtime is required, never skipped"
    driver = tmp_path / "camera_driver.js"
    driver.write_text(DRIVER, encoding="utf-8")
    completed = subprocess.run(
        [node, str(driver), scenario, str(LIB)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, f"driver failed: {completed.stderr}"
    result: dict[str, Any] = json.loads(completed.stdout)
    return result


def test_unexpected_worker_exit_is_terminal_bounded_and_stops_the_stream_once(
    tmp_path: Path,
) -> None:
    result = run_scenario(tmp_path, "unexpected_exit")
    assert result["spawned"] is True
    assert result["before_exit"]["pending"] == "pending"

    after = result["after_exit"]
    # The waiter learns immediately; it does not hang until its own timeout.
    assert after["pending"] == "rejected"
    assert after["error"] == "worker_exited"
    assert after["state"] == {
        "worker_null": True,
        "streaming": False,
        "frame_null": True,
        "reason": "worker_exited",
        "waiters": 0,
        "keepalive_null": True,
        "idle_null": True,
        "hard_cap_null": True,
        # The explicit viewer is still a viewer; exit never zeroes the count.
        "viewers": 1,
        "closing_null": True,
    }
    assert after["keepalive_cleared"] == 1
    # Nothing signals a child that has already exited, and nothing restarts it.
    assert after["kills"] == []
    assert after["children"] == 1
    # The session that was started is stopped exactly once, and never re-stopped.
    assert after["commands"] == ["CMD_APO_START_LIVE_STREAM", "CMD_APO_STOP_LIVE_STREAM"]
    assert result["final_commands"] == after["commands"]


def test_in_flight_keepalive_settles_before_the_single_stop_and_never_retries(
    tmp_path: Path,
) -> None:
    start = "CMD_APO_START_LIVE_STREAM"
    stop = "CMD_APO_STOP_LIVE_STREAM"
    result = run_scenario(tmp_path, "keepalive_settlement")
    assert result["spawned"] is True
    assert result["captured"] is True

    assert result["after_first"] == [start, start]
    # A keepalive still awaiting its answer does not stack more of them.
    assert result["after_guarded"] == [start, start]
    # The STOP waits for that in-flight keepalive instead of racing it.
    assert result["during_close"] == {"commands": [start, start], "close": "pending"}
    assert result["after_stale_during_close"] == [start, start]

    settled = result["after_settlement"]
    assert settled["close"] == "resolved"
    # The keepalive failed; the session still gets exactly one STOP, unretried.
    assert settled["commands"] == [start, start, stop]
    assert settled["state"]["worker_null"] is True
    assert settled["state"]["keepalive_null"] is True
    assert settled["state"]["reason"] == "idle"
    assert settled["state"]["closing_null"] is True
    # A keepalive tick that fires after the session ended sends nothing at all.
    assert result["final_commands"] == [start, start, stop]
    assert result["keepalive_cleared"] == 1
    assert result["kills"] == ["SIGTERM"]


def test_concurrent_explicit_closes_share_one_teardown_signal_reason_and_stop(
    tmp_path: Path,
) -> None:
    result = run_scenario(tmp_path, "explicit_close")
    assert result["spawned"] is True
    # Both callers wait on the same teardown rather than starting a second one.
    assert result["shared_promise"] is True
    assert result["first"] == "resolved"
    assert result["second"] == "resolved"
    # The child died because this close killed it: that exit is not a surprise.
    assert result["kills"] == ["SIGTERM"]
    assert result["exited"] is True
    assert result["children"] == 1
    # A refused STOP is swallowed and consumed, never retried into a second one.
    assert result["commands"] == ["CMD_APO_START_LIVE_STREAM", "CMD_APO_STOP_LIVE_STREAM"]
    # Waiters learn the terminal reason, and the first reason is the one kept.
    assert result["snapshot"] == {"state": "rejected", "error": "bridge_stopping"}
    assert result["state"] == {
        "worker_null": True,
        "streaming": False,
        "frame_null": True,
        "reason": "bridge_stopping",
        "waiters": 0,
        "keepalive_null": True,
        "idle_null": True,
        "hard_cap_null": True,
        "viewers": 1,
        "closing_null": True,
    }


def test_ensure_coalesces_waits_out_a_close_and_ignores_the_discarded_child(
    tmp_path: Path,
) -> None:
    start = "CMD_APO_START_LIVE_STREAM"
    stop = "CMD_APO_STOP_LIVE_STREAM"
    result = run_scenario(tmp_path, "ensure_lifecycle")

    # Two viewers at once are one session: one START, one worker.
    assert result["after_concurrent"] == {
        "commands": [start],
        "children": 1,
        "first": "resolved",
        "second": "resolved",
    }
    # A reopen during teardown waits for the STOP rather than racing it.
    assert result["during_close"] == {
        "commands": [start, stop],
        "children": 1,
        "close": "pending",
        "reopen": "pending",
    }
    assert result["after_stop"] == {
        "commands": [start, stop, start],
        "children": 2,
        "close": "resolved",
        "reopen": "resolved",
    }
    # Late output from the child that was let go changes nothing and resolves no one.
    assert result["after_stale"] == {
        "streaming": False,
        "frame_null": True,
        "waiters": 1,
        "pending": "pending",
    }
    # The current child still works normally.
    assert result["after_live"] == {
        "streaming": True,
        "pending": "resolved",
        "value": "live-frame",
        "waiters": 0,
    }
    assert result["kills"] == [["SIGTERM"], []]


def test_close_waits_for_an_in_flight_open_and_leaves_no_orphan_worker(
    tmp_path: Path,
) -> None:
    start = "CMD_APO_START_LIVE_STREAM"
    stop = "CMD_APO_STOP_LIVE_STREAM"
    result = run_scenario(tmp_path, "close_during_open")

    assert result["before_close"] == {"commands": [start], "children": 0}
    # There is nothing to tear down yet, so the teardown waits for the session
    # instead of declaring victory over a worker that does not exist.
    assert result["during_open"] == {
        "commands": [start],
        "children": 0,
        "close": "pending",
        "opening": "pending",
    }

    after = result["after"]
    assert after["opening"] == "resolved"
    assert after["close"] == "resolved"
    # Exactly one worker existed, it was signalled, and its session was stopped.
    assert after["children"] == 1
    assert after["kills"] == ["SIGTERM"]
    assert after["exited"] is True
    assert after["commands"] == [start, stop]
    assert after["state"]["worker_null"] is True
    assert after["state"]["reason"] == "bridge_stopping"
    assert after["state"]["keepalive_null"] is True
    assert after["state"]["hard_cap_null"] is True
    assert after["state"]["closing_null"] is True


def test_stop_is_owed_only_by_a_session_that_got_a_signed_url(tmp_path: Path) -> None:
    start = "CMD_APO_START_LIVE_STREAM"
    result = run_scenario(tmp_path, "stop_debt")

    # Nothing was ever started, so nothing is stopped.
    assert result["idle"] == {"commands": [], "reason": "never_opened"}

    denied = result["denied"]
    assert denied["ensure"] == "rejected"
    assert denied["error"] == "subscription_required"
    assert denied["reason"] == "subscription_required"
    assert denied["children"] == 0
    # A START that returned no playable URL left no session to stop.
    assert denied["commands"] == [start]

    broken = result["broken"]
    assert broken["ensure"] == "rejected"
    assert broken["error"] == "provisioning_failed"
    assert broken["children"] == 0
    assert broken["commands"] == [start]


def test_worker_diagnosis_survives_the_exit_that_follows_it(tmp_path: Path) -> None:
    result = run_scenario(tmp_path, "worker_error_exit")
    assert result["spawned"] is True
    assert result["after_error"] == {"reason": "subscription_required", "pending": "pending"}

    after = result["after_exit"]
    # "It exited" is true but useless next to the reason it exited.
    assert after["reason"] == "subscription_required"
    assert after["pending"] == "rejected"
    assert after["error"] == "subscription_required"
    assert after["kills"] == []
    assert after["worker_null"] is True
    assert after["waiters"] == 0
    assert after["commands"] == ["CMD_APO_START_LIVE_STREAM", "CMD_APO_STOP_LIVE_STREAM"]


def test_camera_session_bounds_are_the_reviewed_constants(tmp_path: Path) -> None:
    assert run_scenario(tmp_path, "constants") == {
        "keepalive_ms": 50_000,
        "idle_close_ms": 30_000,
        "hard_cap_ms": 900_000,
        "exports": ["CameraManager", "HARD_CAP_MS", "IDLE_CLOSE_MS", "KEEPALIVE_MS"],
    }


def test_camera_manager_contract_is_on_demand_bounded_and_pipe_only() -> None:
    text = CAMERA.read_text(encoding="utf-8")
    for expected in (
        "CMD_APO_START_LIVE_STREAM",
        "CMD_APO_STOP_LIVE_STREAM",
        "50_000",
        "30_000",
        "15 * 60_000",
        "stdio",
        "subscription_required",
        "DELETE",
    ):
        assert expected in text
    assert "shell: true" not in text
    assert "playbackUrl" not in text[text.index("spawn(") : text.index("spawn(") + 300]


def test_media_worker_is_receive_only_never_writes_disk_and_deletes_whep_resource() -> None:
    text = WORKER.read_text(encoding="utf-8")
    for expected in (
        'addTransceiver("video", direction="recvonly")',
        '"Content-Type": "application/sdp"',
        "status_code != 201",
        'response.headers.get("Location")',
        "await client.delete(resource_url)",
        "sys.stdin.readline()",
    ):
        assert expected in text
    for forbidden in (
        "open(",
        "Path(",
        "cv2.VideoWriter",
        "record",
        "timelapse",
        "analytics",
        "upload",
    ):
        assert forbidden not in text


def test_camera_dependencies_are_fully_pinned_and_hash_locked() -> None:
    text = LOCK.read_text(encoding="utf-8")
    lines = text.splitlines()
    starts = [
        index for index, line in enumerate(lines) if line and not line[0].isspace() and "==" in line
    ]
    assert len(starts) >= 20
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        block = "\n".join(lines[start:end])
        assert "--hash=sha256:" in block
    rendered = text
    for package in ("aiortc", "av", "httpx", "pillow"):
        assert package in rendered.lower()
