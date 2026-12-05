#!/usr/bin/env node
// Anova Precision Oven 2.0 (oven_v2) app-auth control and PAT safety bridge.
//
// Owns one app-auth socket plus one PAT telemetry/emergency-STOP socket under one
// command arbiter. It keeps only the latest normalized oven state, publishes the
// fixed Home Assistant surface, and accepts reviewed static shortcuts plus one
// range-validated typed cook route, in-place changes to the running cook, the
// oven timer and the door lamp. There is no generic command, free-form
// parameter, or raw JSON path. Home Assistant state is advisory and this bridge provides no
// unattended safety guarantee.
//
// The long-running owner uses Node 22 built-ins. One bounded in-cgroup Python
// worker is spawned only for an explicit camera viewer.

'use strict';

const fs = require('node:fs');
const crypto = require('node:crypto');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { refreshCredential } = require('./auth.js');
const { SocketOwner, SourceReducer } = require('./sockets.js');
const protocol = require('./protocol.js');
const { CommandArbiter, currentStopSample, semanticIdle, zeroPower } = require('./operations.js');
const { validateRequest } = require('./http.js');
const { HomeAssistantPublisher } = require('./home_assistant.js');
const { CameraManager } = require('./camera.js');
const { controlPayloads } = require('./normalize.js');

const WS_ENDPOINT = 'wss://devices.anovaculinary.io';
const WS_SUBPROTOCOL = 'ANOVA_V2';
const SUPPORTED_ACCESSORIES = 'APO';
const PLATFORM = 'android';
const OVEN_TYPE_V2 = 'oven_v2';
const EVENT_WIFI_LIST = 'EVENT_APO_WIFI_LIST';
const EVENT_STATE = 'EVENT_APO_STATE';
const RESPONSE = 'RESPONSE';
const CMD_STOP = 'CMD_APO_STOP';
// "Report now" request. The oven republishes its full state, with a new
// updatedTimestamp, as soon as it has processed ANY command, and lists that
// command's requestId first in state.processedCommandIds. Measured live on
// firmware 11_239_1.4.10_01.01.32 (2026-12-05): provider RESPONSE in ~0.1 s and
// a fresh state on both lanes 0.4-1.0 s after the send, on the app principal
// and the PAT principal alike. Setting the temperature unit to the unit the
// oven already reports changes nothing on the appliance, so that frame is the
// read-only way to get a fresh sample from an idle oven (idle cadence ~242 s).
// On demand only: it is still a command the appliance processes and records,
// so it must never become a periodic keepalive.
const CMD_SET_TEMPERATURE_UNIT = 'CMD_APO_SET_TEMPERATURE_UNIT';
const REFRESH_WAIT_MS = 6000; // overall wait for a strictly newer sample after a refresh request
const REFRESH_SECOND_LANE_MS = 2000; // try the other lane after this long without one

const PUBLISH_MIN_INTERVAL_MS = 2000; // coalesce bursts of state frames
const HEARTBEAT_MS = 60000; // refresh last_seen even when nothing changed
const STATE_STALE_MS = 120000; // lane/evidence deadline and the data_fresh promise outside quiet cold idle
// Listening only. Observed cold-idle emission cadence is ~242 s between distinct
// device samples, so a quiet socket holding a coherent idle/zero-power sample
// with nothing pending keeps listening this long before it is declared lost.
// It never extends data_fresh (STATE_STALE_MS) or command freshness.
const COLD_IDLE_QUIET_MS = 300000;
// Non-STOP commands need one advancing identified sample whose device timestamp
// AND our receipt of it are both within this ceiling. Independent of listening.
const COMMAND_FRESH_MS = 15000;
const FUTURE_SKEW_TOLERANCE_MS = 5000; // device clock ahead of ours beyond this => sample not trusted
const FIRST_STATE_TIMEOUT_MS = 90000; // no oven state after connect => recycle socket
const SUPERVISION_INTERVAL_MS = 15000;
const OUTAGE_ALERT_MS = 900000; // shout into the journal every 15 min while blind
const HTTP_TIMEOUT_MS = 10000;
const BACKOFF_BASE_MS = 1000;
const BACKOFF_CAP_MS = 60000;
const BACKOFF_JITTER = 0.25;
const COMMAND_CONFIRM_TIMEOUT_MS = protocol.OPERATION_DEADLINES.command_confirm_ms; // 20000
const STOP_CONFIRM_TIMEOUT_MS = protocol.OPERATION_DEADLINES.stop_confirm_ms; // 45000
const APP_AUTH_WAIT_MS = protocol.OPERATION_DEADLINES.app_auth_wait_ms; // 10000
const TELEMETRY_CONFLICT_RECOVERY_LIMIT = 3; // recoveries per window before staying latched
const TELEMETRY_CONFLICT_RECOVERY_WINDOW_MS = 3600000;
const CLIENT_OPERATION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
// A five-stage cook with every option spelled out is about 1.5 kB.
const COMMAND_HTTP_MAX_BODY = 8192;
const COMMAND_RATE_WINDOW_MS = 60000;
// Loose enough for a person changing a running cook step by step (fan, steam,
// temperature, timer); still stops a caller stuck in a loop.
const COMMAND_RATE_LIMIT = 30;

const STATE_DIR = process.env.ANOVA_BRIDGE_STATE_DIR ||
  path.join(os.homedir(), '.local', 'share', 'anova-oven-bridge');

// ---------------------------------------------------------------- logging ---

// Query strings can carry the personal access token; never let one reach a log.
function scrub(value) {
  let text = typeof value === 'string' ? value : String(value && value.message ? value.message : value);
  text = text.replace(/\?[^\s"']*/g, '?<redacted-query>');
  text = text.replace(/token=[^&\s"']*/gi, 'token=<redacted>');
  return text;
}

// Logs go to stdout for journald. The offline selftests redirect them to stderr
// so their machine-readable stdout stays a single JSON document.
let logSink = (text) => process.stdout.write(text);

function log(level, message) {
  logSink(`${new Date().toISOString()} ${level} ${scrub(message)}\n`);
}

// ------------------------------------------------------------ normalizing ---

function pick(source, pathParts) {
  let current = source;
  for (const key of pathParts) {
    if (current === null || typeof current !== 'object' || !(key in current)) return undefined;
    current = current[key];
  }
  return current;
}

function round1(value) {
  return typeof value === 'number' && Number.isFinite(value) ? Math.round(value * 10) / 10 : null;
}

function present(value) {
  return value !== undefined && value !== null;
}

function scalarState(value) {
  return present(value) && value !== '' ? String(value) : 'unavailable';
}

function findOvenV2CookerId(frame) {
  const devices = frame && frame.payload;
  if (!Array.isArray(devices)) return null;
  for (const device of devices) {
    if (device && typeof device === 'object' && device.type === OVEN_TYPE_V2) {
      if (typeof device.cookerId === 'string' && device.cookerId) return device.cookerId;
    }
  }
  return null;
}

function extractOvenState(frame, expectedCookerId) {
  const payload = frame && frame.payload;
  if (!payload || typeof payload !== 'object') return null;
  if (payload.type !== OVEN_TYPE_V2) return null;
  // Require a cookerId discovered from EVENT_APO_WIFI_LIST: never adopt state
  // from a device this bridge has not positively identified as the oven_v2.
  if (!expectedCookerId || payload.cookerId !== expectedCookerId) return null;
  const state = payload.state;
  return state && typeof state === 'object' ? state : null;
}

// Bulb selection follows the oven's own reported bulb mode ("dry" / "wet"), so the
// reported cavity temperature is the bulb the appliance is actually regulating.
function activeBulb(state) {
  const mode = pick(state, ['nodes', 'temperatureBulbs', 'mode']);
  const bulbs = pick(state, ['nodes', 'temperatureBulbs']);
  if (!bulbs || typeof bulbs !== 'object') return { key: null, bulb: null };
  if (typeof mode === 'string' && bulbs[mode] && typeof bulbs[mode] === 'object') {
    return { key: mode, bulb: bulbs[mode] };
  }
  if (bulbs.dry && typeof bulbs.dry === 'object') return { key: 'dry', bulb: bulbs.dry };
  return { key: null, bulb: null };
}

// Cook stage: oven_v2 only carries cook/stage nodes while a cook is programmed.
// Report the first path that is actually present rather than inventing a value.
const COOK_STAGE_PATHS = [
  ['state', 'cook', 'activeStageId'],
  ['state', 'cook', 'activeStageIndex'],
  ['cook', 'activeStageId'],
  ['cook', 'activeStageIndex'],
  ['state', 'stageTransitionPending'],
  ['nodes', 'cook', 'activeStageId'],
];

function extractCookStage(state) {
  for (const candidate of COOK_STAGE_PATHS) {
    const value = pick(state, candidate);
    if (value !== undefined && value !== null && value !== '') {
      return { value: String(value), source: candidate.join('.') };
    }
  }
  const mode = pick(state, ['state', 'mode']);
  if (mode === 'idle') return { value: 'idle', source: 'state.mode=idle' };
  if (typeof mode === 'string' && mode) return { value: 'active', source: 'state.mode' };
  return { value: 'unknown', source: 'none' };
}

function extractTimer(state) {
  const timer = pick(state, ['nodes', 'timer']);
  const mode = timer && typeof timer === 'object' && typeof timer.mode === 'string' ? timer.mode : 'unknown';
  const initial = timer && typeof timer.initial === 'number' ? timer.initial : null;
  let current = timer && typeof timer.current === 'number' ? timer.current : null;
  // The running countdown carries its start time, not the elapsed seconds:
  // measure the elapsed time on the oven's own clock, as of this report.
  if (current === null && mode === 'running' && typeof timer.startedAtTimestamp === 'string') {
    const elapsed = (Date.parse(pick(state, ['updatedTimestamp'])) - Date.parse(timer.startedAtTimestamp)) / 1000;
    if (Number.isFinite(elapsed) && elapsed >= 0) current = Math.round(elapsed);
  }
  const remaining = initial !== null && current !== null ? Math.max(initial - current, 0) : null;
  return { mode, initial, current, remaining };
}

// Measured 2026-12-05: six of about 800 captured reports, all during a cook,
// carried a dry-bulb reading of exactly 0 degrees C between two ordinary
// readings a second apart (207.8, 0, 206.35). A cavity cannot do that, so such
// a reading is replaced by the one before it. A fourth zero in a row is let
// through: that is a sensor fault, which must stay visible. `memory` is kept by
// the caller between reports.
const GLITCH_HOLD_MS = 120000;
const GLITCH_MAX_HELD = 3;
function holdTemperatureGlitch(state, memory, nowMs) {
  let held = 0;
  for (const key of ['dry', 'wet']) {
    const current = pick(state, ['nodes', 'temperatureBulbs', key, 'current']);
    if (!current || typeof current !== 'object' || typeof current.celsius !== 'number') continue;
    const last = memory[key];
    if (current.celsius === 0 && last && last.celsius > 5 && nowMs - last.atMs <= GLITCH_HOLD_MS &&
        last.held < GLITCH_MAX_HELD) {
      current.celsius = last.celsius;
      last.held += 1;
      held += 1;
    } else {
      memory[key] = { celsius: current.celsius, atMs: nowMs, held: 0 };
    }
  }
  return held;
}

// What a person would read off the oven's display, for the status document:
// the running stage's settings, how far along it is, and what happens at the
// end. Settings only; no identifiers.
function readout(state) {
  if (!state || typeof state !== 'object') return null;
  const fahrenheit = (value) => (Number.isFinite(value) ? Math.round((value * 9) / 5 + 32) : null);
  const degrees = (value) => ({ c: round1(value), f: fahrenheit(value) });
  const mode = pick(state, ['state', 'mode']);
  const { bulb } = activeBulb(state);
  const current = pick(bulb || {}, ['current', 'celsius']);
  const timer = extractTimer(state);
  const probe = pick(state, ['nodes', 'temperatureProbe']) || {};
  const water = pick(state, ['nodes', 'waterTank']) || {};
  const out = {
    mode: typeof mode === 'string' ? mode : null,
    display_unit: pick(state, ['state', 'temperatureUnit']) === 'F' ? 'F' : 'C',
    temperature: degrees(current),
    timer: { mode: timer.mode, remaining_seconds: timer.remaining, initial_seconds: timer.initial },
    door: pick(state, ['nodes', 'door', 'closed']) === false ? 'open' : 'closed',
    door_light: pick(state, ['nodes', 'doorLamp', 'on']) === true ? 'on' : 'off',
    water: water.removed ? 'removed' : water.empty ? 'empty' : water.low ? 'low' : 'ok',
  };
  if (probe.connected === true) out.probe = degrees(pick(probe, ['current', 'celsius']));
  const cook = pick(state, ['cook']) || pick(state, ['state', 'cook']);
  const stages = cook && Array.isArray(cook.stages) ? cook.stages : null;
  const stage = stages && Number.isInteger(cook.activeStageIndex) ? stages[cook.activeStageIndex] : null;
  if (mode !== 'cook' || !stage || !stage.do) return out;
  const action = stage.do;
  const bulbMode = pick(action, ['temperatureBulbs', 'mode']);
  const target = pick(action, ['temperatureBulbs', bulbMode, 'setpoint', 'celsius']);
  const steam = action.steamGenerators || {};
  const percent = pick(steam, ['steamPercentage', 'setpoint']) ?? pick(steam, ['relativeHumidity', 'setpoint']) ?? 0;
  const probeTarget = pick(action, ['temperatureProbe', 'setpoint', 'celsius']);
  const cooking = stages.filter((item) => pick(item, ['do', 'type']) !== 'stop');
  out.cook = {
    stage: cook.activeStageIndex + 1,
    stages: cooking.length,
    // `entering` is the oven waiting for the stage's start condition, normally preheat.
    stage_state: typeof cook.activeStageMode === 'string' ? cook.activeStageMode : null,
    at_temperature: Number.isFinite(current) && Number.isFinite(target) ? current >= target - 3 : null,
    target: degrees(target),
    bulb: typeof bulbMode === 'string' ? bulbMode : null,
    elements: ['top', 'bottom', 'rear'].filter((name) => pick(action, ['heatingElements', name, 'on']) === true).join('+'),
    fan: pick(action, ['fan', 'speed']) ?? null,
    steam_percent: percent,
    steam_mode: percent > 0 && typeof steam.mode === 'string' ? steam.mode : null,
    stage_timer_seconds: pick(action, ['timer', 'initial']) ?? null,
    timer_starts: action.timer ? (action.timer.entry ? 'when-preheated' : 'immediately') : null,
    ...(Number.isFinite(probeTarget) ? { probe_target: degrees(probeTarget) } : {}),
    // A cook whose last stage is the oven's own stop stage switches itself off.
    when_done: pick(stages[stages.length - 1], ['do', 'type']) === 'stop' ? 'off' : 'hold',
  };
  return out;
}

// Turn one raw oven state into a proportional HA surface. The original seven
// keys and IDs remain stable; added entities group related low-value diagnostics
// as attributes so missing paths stay unavailable rather than becoming clutter.
function normalize(state, nowIso, deviceOnline) {
  const { key: bulbKey, bulb } = activeBulb(state);
  const current = round1(pick(bulb || {}, ['current', 'celsius']));
  const target = round1(pick(bulb || {}, ['setpoint', 'celsius']));
  const displayBoard = round1(pick(state, ['nodes', 'displayBoard', 'celsius']));
  const doorClosed = pick(state, ['nodes', 'door', 'closed']);
  const mode = pick(state, ['state', 'mode']);
  const stage = extractCookStage(state);
  const timer = extractTimer(state);
  const unitPref = pick(state, ['state', 'temperatureUnit']);
  const updated = pick(state, ['updatedTimestamp']);
  const dry = pick(state, ['nodes', 'temperatureBulbs', 'dry']) || {};
  const wet = pick(state, ['nodes', 'temperatureBulbs', 'wet']) || {};
  const probe = pick(state, ['nodes', 'temperatureProbe']) || {};
  const probeConnected = probe.connected;
  const steam = pick(state, ['nodes', 'steamGenerators']) || {};
  const fan = pick(state, ['nodes', 'fan']) || {};
  const elements = pick(state, ['nodes', 'heatingElements']) || {};
  const top = elements.top || {};
  const bottom = elements.bottom || {};
  const rear = elements.rear || {};
  const fresh = pick(state, ['nodes', 'waterTank']) || {};
  const waste = pick(state, ['nodes', 'wasteWaterTank']) || {};
  const cavityLamp = pick(state, ['nodes', 'cavityLamp']) || {};
  const doorLamp = pick(state, ['nodes', 'doorLamp']) || {};
  const systemInfo = pick(state, ['systemInfo']) || {};
  const cook = pick(state, ['cook']) || pick(state, ['state', 'cook']);

  const elementWatts = [top.watts, bottom.watts, rear.watts].filter(
    (value) => typeof value === 'number' && Number.isFinite(value),
  );
  const totalWatts = elementWatts.length ? round1(elementWatts.reduce((sum, value) => sum + value, 0)) : null;

  const common = {
    last_seen: nowIso,
    status: 'connected',
    device_updated: typeof updated === 'string' ? updated : null,
  };

  return {
    current_temperature: {
      state: current === null ? 'unknown' : String(current),
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Current Temperature',
        unit_of_measurement: '°C',
        device_class: 'temperature',
        state_class: 'measurement',
        icon: 'mdi:thermometer',
        source_node: bulbKey ? `nodes.temperatureBulbs.${bulbKey}.current.celsius` : null,
        bulb_mode: bulbKey,
        display_board_celsius: displayBoard,
        display_unit_preference: typeof unitPref === 'string' ? unitPref : null,
      },
    },
    target_temperature: {
      state: target === null ? 'unknown' : String(target),
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Target Temperature',
        unit_of_measurement: '°C',
        device_class: 'temperature',
        state_class: 'measurement',
        icon: 'mdi:thermometer-lines',
        source_node: bulbKey ? `nodes.temperatureBulbs.${bulbKey}.setpoint.celsius` : null,
        bulb_mode: bulbKey,
      },
    },
    mode: {
      state: typeof mode === 'string' && mode ? mode : 'unknown',
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Mode',
        icon: 'mdi:toaster-oven',
        source_node: 'state.mode',
        bulb_mode: bulbKey,
        steam_generator_mode: pick(state, ['nodes', 'steamGenerators', 'mode']) ?? null,
        fan_speed: pick(state, ['nodes', 'fan', 'speed']) ?? null,
        cavity_overheated: pick(state, ['state', 'cavityOverheated']) ?? null,
      },
    },
    cook_stage: {
      state: stage.value,
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Cook Stage',
        icon: 'mdi:chef-hat',
        source_node: stage.source,
        oven_mode: typeof mode === 'string' ? mode : null,
      },
    },
    door_state: {
      state: doorClosed === true ? 'closed' : doorClosed === false ? 'open' : 'unknown',
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Door State',
        icon: doorClosed === false ? 'mdi:door-open' : 'mdi:door-closed',
        source_node: 'nodes.door.closed',
        lamp_on: pick(state, ['nodes', 'cavityLamp', 'on']) ?? null,
      },
    },
    timer: {
      state: timer.mode,
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Timer',
        icon: 'mdi:timer-outline',
        source_node: 'nodes.timer',
        remaining_seconds: timer.remaining,
        elapsed_seconds: timer.current,
        initial_seconds: timer.initial,
      },
    },
    connectivity: {
      state: 'connected',
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Connectivity',
        icon: 'mdi:lan-connect',
        source_node: 'websocket + systemInfo.online',
        device_online: pick(state, ['systemInfo', 'online']) ?? null,
        firmware_version: pick(state, ['systemInfo', 'firmwareVersion']) ?? null,
        bridge_socket: deviceOnline ? 'connected' : 'disconnected',
      },
    },
    dry_temperature: {
      state: scalarState(round1(pick(dry, ['current', 'celsius']))),
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Dry Temperature',
        unit_of_measurement: '°C',
        device_class: 'temperature',
        state_class: 'measurement',
        source_node: 'nodes.temperatureBulbs.dry.current.celsius',
        setpoint_celsius: round1(pick(dry, ['setpoint', 'celsius'])),
      },
    },
    wet_temperature: {
      state: scalarState(round1(pick(wet, ['current', 'celsius']))),
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Wet Temperature',
        unit_of_measurement: '°C',
        device_class: 'temperature',
        state_class: 'measurement',
        source_node: 'nodes.temperatureBulbs.wet.current.celsius',
        setpoint_celsius: round1(pick(wet, ['setpoint', 'celsius'])),
      },
    },
    display_temperature: {
      state: scalarState(displayBoard),
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Display Temperature',
        unit_of_measurement: '°C',
        device_class: 'temperature',
        state_class: 'measurement',
        source_node: 'nodes.displayBoard.celsius',
      },
    },
    probe_connected: {
      state: probeConnected === true ? 'on' : probeConnected === false ? 'off' : 'unavailable',
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Probe Connected',
        source_node: 'nodes.temperatureProbe.connected',
        disconnected_is_normal: true,
      },
    },
    probe_temperature: {
      state: probeConnected === true ? scalarState(round1(pick(probe, ['current', 'celsius']))) : 'unavailable',
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Probe Temperature',
        unit_of_measurement: '°C',
        device_class: 'temperature',
        state_class: 'measurement',
        source_node: 'nodes.temperatureProbe.current.celsius',
        setpoint_celsius: probeConnected === true ? round1(pick(probe, ['setpoint', 'celsius'])) : null,
        unavailable_reason: probeConnected === false ? 'probe disconnected (normal)' : null,
      },
    },
    steam: {
      state: scalarState(steam.mode),
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Steam',
        source_node: 'nodes.steamGenerators',
        percentage_current: pick(steam, ['steamPercentage', 'current']) ?? null,
        percentage_setpoint: pick(steam, ['steamPercentage', 'setpoint']) ?? null,
        relative_humidity_current: pick(steam, ['relativeHumidity', 'current']) ?? null,
        relative_humidity_setpoint: pick(steam, ['relativeHumidity', 'setpoint']) ?? null,
        boiler_mode: pick(steam, ['boiler', 'mode']) ?? null,
        evaporator_mode: pick(steam, ['evaporator', 'mode']) ?? null,
      },
    },
    element_power: {
      state: scalarState(totalWatts),
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Element Power',
        unit_of_measurement: 'W',
        device_class: 'power',
        state_class: 'measurement',
        source_node: 'nodes.heatingElements',
        top_on: top.on ?? null,
        top_failed: top.failed ?? null,
        top_watts: top.watts ?? null,
        bottom_on: bottom.on ?? null,
        bottom_failed: bottom.failed ?? null,
        bottom_watts: bottom.watts ?? null,
        rear_on: rear.on ?? null,
        rear_failed: rear.failed ?? null,
        rear_watts: rear.watts ?? null,
      },
    },
    fan: {
      state: scalarState(fan.speed),
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Fan',
        source_node: 'nodes.fan',
        failed: fan.failed ?? null,
      },
    },
    water: {
      state: [fresh.low, fresh.empty, fresh.removed, waste.full, waste.removed].some((value) => value === true)
        ? 'attention'
        : [fresh.low, fresh.empty, fresh.removed, waste.full, waste.removed].some(present)
          ? 'normal'
          : 'unavailable',
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Water Tanks',
        source_node: 'nodes.waterTank + nodes.wasteWaterTank',
        fresh_low: fresh.low ?? null,
        fresh_empty: fresh.empty ?? null,
        fresh_removed: fresh.removed ?? null,
        waste_full: waste.full ?? null,
        waste_removed: waste.removed ?? null,
      },
    },
    lamps: {
      // The door lamp is the one that lights during a cook; either one counts as on.
      state: cavityLamp.on === true || doorLamp.on === true ? 'on'
        : cavityLamp.on === false || doorLamp.on === false ? 'off' : 'unavailable',
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Lamps',
        source_node: 'nodes.cavityLamp + nodes.doorLamp',
        read_only: true,
        cavity_on: cavityLamp.on ?? null,
        cavity_failed: cavityLamp.failed ?? null,
        door_on: doorLamp.on ?? null,
        door_failed: doorLamp.failed ?? null,
      },
    },
    cook_session: {
      state: cook && typeof cook === 'object' ? scalarState(cook.cookId || 'active') : mode === 'idle' ? 'idle' : 'unavailable',
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Cook Session',
        source_node: 'cook',
        cook_id: cook && typeof cook === 'object' ? cook.cookId ?? null : null,
        active_stage_id: cook && typeof cook === 'object' ? cook.activeStageId ?? null : null,
        active_stage_index: cook && typeof cook === 'object' ? cook.activeStageIndex ?? null : null,
        active_stage_mode: cook && typeof cook === 'object' ? cook.activeStageMode ?? null : null,
        stage_transition_pending_user_action:
          cook && typeof cook === 'object' ? cook.stageTransitionPendingUserAction ?? null : null,
      },
    },
    device_info: {
      state: scalarState(systemInfo.firmwareVersion),
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Device Information',
        source_node: 'systemInfo',
        firmware_version: systemInfo.firmwareVersion ?? null,
        hardware_version: systemInfo.hardwareVersion ?? null,
        online: systemInfo.online ?? null,
        last_connected: systemInfo.lastConnectedTimestamp ?? null,
        last_disconnected: systemInfo.lastDisconnectedTimestamp ?? null,
        exhaust_vent: pick(state, ['nodes', 'exhaustVent']) ?? null,
        cavity_overheated: pick(state, ['state', 'cavityOverheated']) ?? null,
      },
    },
    data_fresh: {
      state: 'on',
      attributes: {
        ...common,
        friendly_name: 'Kitchen Anova Oven Data Fresh',
        source_node: 'updatedTimestamp',
        freshness_ttl_seconds: STATE_STALE_MS / 1000,
      },
    },
  };
}

// Disconnected snapshot: every entity keeps its identity but reports unavailability
// honestly instead of freezing a stale reading as if it were live.
function unavailablePayloads(nowIso, lastSeenIso, reason) {
  const keys = [
    ['current_temperature', 'Kitchen Anova Oven Current Temperature'],
    ['target_temperature', 'Kitchen Anova Oven Target Temperature'],
    ['mode', 'Kitchen Anova Oven Mode'],
    ['cook_stage', 'Kitchen Anova Oven Cook Stage'],
    ['door_state', 'Kitchen Anova Oven Door State'],
    ['timer', 'Kitchen Anova Oven Timer'],
    ['connectivity', 'Kitchen Anova Oven Connectivity'],
    ['dry_temperature', 'Kitchen Anova Oven Dry Temperature'],
    ['wet_temperature', 'Kitchen Anova Oven Wet Temperature'],
    ['display_temperature', 'Kitchen Anova Oven Display Temperature'],
    ['probe_connected', 'Kitchen Anova Oven Probe Connected'],
    ['probe_temperature', 'Kitchen Anova Oven Probe Temperature'],
    ['steam', 'Kitchen Anova Oven Steam'],
    ['element_power', 'Kitchen Anova Oven Element Power'],
    ['fan', 'Kitchen Anova Oven Fan'],
    ['water', 'Kitchen Anova Oven Water Tanks'],
    ['lamps', 'Kitchen Anova Oven Lamps'],
    ['cook_session', 'Kitchen Anova Oven Cook Session'],
    ['device_info', 'Kitchen Anova Oven Device Information'],
    ['data_fresh', 'Kitchen Anova Oven Data Fresh'],
  ];
  const out = {};
  for (const [key, friendly] of keys) {
    out[key] = {
      state: key === 'connectivity' ? 'disconnected' : 'unavailable',
      attributes: {
        last_seen: lastSeenIso,
        status: 'disconnected',
        friendly_name: friendly,
        disconnect_reason: reason,
        reported_at: nowIso,
      },
    };
  }
  return out;
}

// last_seen / reported_at / device_updated tick on every frame regardless of
// content; they are excluded from the change comparison so unchanged telemetry
// does not cause needless REST writes. Freshness stays observable because the
// connectivity beacon is written every pass.
function materialOf(payload) {
  const attributes = { ...payload.attributes };
  delete attributes.last_seen;
  delete attributes.reported_at;
  delete attributes.device_updated;
  return { state: payload.state, attributes };
}

const ENTITY_IDS = {
  current_temperature: 'sensor.kitchen_anova_oven_current_temperature',
  target_temperature: 'sensor.kitchen_anova_oven_target_temperature',
  mode: 'sensor.kitchen_anova_oven_mode',
  cook_stage: 'sensor.kitchen_anova_oven_cook_stage',
  door_state: 'sensor.kitchen_anova_oven_door_state',
  timer: 'sensor.kitchen_anova_oven_timer',
  connectivity: 'sensor.kitchen_anova_oven_connectivity',
  dry_temperature: 'sensor.kitchen_anova_oven_dry_temperature',
  wet_temperature: 'sensor.kitchen_anova_oven_wet_temperature',
  display_temperature: 'sensor.kitchen_anova_oven_display_temperature',
  probe_connected: 'binary_sensor.kitchen_anova_oven_probe_connected',
  probe_temperature: 'sensor.kitchen_anova_oven_probe_temperature',
  steam: 'sensor.kitchen_anova_oven_steam',
  element_power: 'sensor.kitchen_anova_oven_element_power',
  fan: 'sensor.kitchen_anova_oven_fan',
  water: 'sensor.kitchen_anova_oven_water_tanks',
  lamps: 'sensor.kitchen_anova_oven_lamps',
  cook_session: 'sensor.kitchen_anova_oven_cook_session',
  device_info: 'sensor.kitchen_anova_oven_device_information',
  data_fresh: 'binary_sensor.kitchen_anova_oven_data_fresh',
  stop_available: 'binary_sensor.kitchen_anova_oven_stop_available',
  last_command: 'sensor.kitchen_anova_oven_last_command',
  door_open: 'binary_sensor.kitchen_anova_oven_door_open',
  app_control_available: 'binary_sensor.kitchen_anova_oven_app_control_available',
  authentication: 'sensor.kitchen_anova_oven_authentication',
  active_stage: 'sensor.kitchen_anova_oven_active_stage',
  camera_streaming: 'binary_sensor.kitchen_anova_oven_camera_streaming',
};

function buildStopFrame(cookerId, requestId) {
  return { command: CMD_STOP, requestId, payload: { id: cookerId, type: CMD_STOP } };
}

function sourceAddress(address) {
  return typeof address === 'string' && address.startsWith('::ffff:') ? address.slice(7) : address;
}

function safeTokenEqual(actual, expected) {
  const left = Buffer.from(String(actual || ''), 'utf8');
  const right = Buffer.from(String(expected || ''), 'utf8');
  if (left.length !== right.length) {
    crypto.timingSafeEqual(crypto.createHash('sha256').update(left).digest(), crypto.createHash('sha256').update(right).digest());
    return false;
  }
  return left.length > 0 && crypto.timingSafeEqual(left, right);
}

function validateSemanticRequest(spec, config) {
  if (sourceAddress(spec.source) !== config.source) return { status: 403, reason: 'source_forbidden' };
  if (spec.path !== '/v1/oven/stop') return { status: 404, reason: 'unknown_endpoint' };
  if (spec.method !== 'POST') return { status: 405, reason: 'method_not_allowed' };
  if (!safeTokenEqual(spec.authorization, `Bearer ${config.token}`)) return { status: 401, reason: 'unauthorized' };
  if (String(spec.contentType || '').toLowerCase() !== 'application/json') {
    return { status: 415, reason: 'content_type_required' };
  }
  if (Buffer.byteLength(String(spec.body || ''), 'utf8') > COMMAND_HTTP_MAX_BODY) {
    return { status: 413, reason: 'body_too_large' };
  }
  let body;
  try {
    body = JSON.parse(String(spec.body || ''));
  } catch {
    return { status: 400, reason: 'invalid_json' };
  }
  if (!body || typeof body !== 'object' || Array.isArray(body) || Object.keys(body).length !== 0) {
    return { status: 400, reason: 'body_must_be_empty_object' };
  }
  return { status: 200, reason: 'accepted' };
}

// Minimal coherence required before a newer frame may clear a telemetry
// integrity fault: a timestamp alone is not trustworthy state. Mode and timer
// mode must be present strings, and a cooking oven must carry a consistent
// cook identity (string cookId, stage array, integer active index in range).
function coherentDeviceState(state) {
  const mode = pick(state, ['state', 'mode']);
  if (typeof mode !== 'string' || !mode) return false;
  if (typeof pick(state, ['nodes', 'timer', 'mode']) !== 'string') return false;
  const cook = pick(state, ['cook']) ?? pick(state, ['state', 'cook']);
  if (mode === 'cook') {
    if (!cook || typeof cook !== 'object' || typeof cook.cookId !== 'string' || !cook.cookId) return false;
    if (!Array.isArray(cook.stages) || !Number.isInteger(cook.activeStageIndex)) return false;
    if (cook.stages[cook.activeStageIndex] === undefined) return false;
    return true;
  }
  return cook === undefined || cook === null;
}

// Quiet-tolerance discriminator, used ONLY to choose how long a silent socket
// keeps listening: coherent idle, idle timer, no cook anywhere, and exactly
// three finite zero element readings. A partial power read is not cold idle.
function coldIdleState(state) {
  if (!coherentDeviceState(state)) return false;
  if (pick(state, ['state', 'mode']) !== 'idle') return false;
  if (pick(state, ['nodes', 'timer', 'mode']) !== 'idle') return false;
  for (const cookPath of [['cook'], ['state', 'cook'], ['nodes', 'cook']]) {
    if (present(pick(state, cookPath))) return false;
  }
  for (const name of ['top', 'bottom', 'rear']) {
    const watts = pick(state, ['nodes', 'heatingElements', name, 'watts']);
    if (typeof watts !== 'number' || !Number.isFinite(watts) || watts !== 0) return false;
  }
  return true;
}

function deviceTimestampMs(value) {
  if (typeof value !== 'string' || value.length === 0) return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function stopConfirmed(state, preTimestamp) {
  const updatedMs = deviceTimestampMs(pick(state, ['updatedTimestamp']));
  const preTimestampMs = typeof preTimestamp === 'number' ? preTimestamp : deviceTimestampMs(preTimestamp);
  return updatedMs !== null && Number.isFinite(preTimestampMs) && updatedMs > preTimestampMs &&
    semanticIdle(state) && zeroPower(state);
}

function commandPayloads(bridge, nowIso) {
  const record = bridge.latestCommand;
  const available = bridge.stopAvailable();
  return {
    stop_available: {
      state: available ? 'on' : 'off',
      attributes: {
        friendly_name: 'Kitchen Anova Oven Stop Available',
        status: available ? 'available' : 'unavailable',
        semantic_operation: 'stop',
        updated: nowIso,
      },
    },
    last_command: {
      state: record ? record.state : 'unavailable',
      attributes: {
        friendly_name: 'Kitchen Anova Oven Last Command',
        operation: record ? record.operation || 'stop' : null,
        operation_id: record ? record.operationId : null,
        reason_code: record ? record.reason : 'no_command',
        outcome_text: record ? record.text : 'No Anova Oven command has been issued',
        started_at: record ? record.startedAt : null,
        finished_at: record ? record.finishedAt : null,
      },
    },
  };
}

function computeBackoffDelay(attempt, random) {
  const base = Math.min(BACKOFF_BASE_MS * 2 ** Math.min(attempt, 10), BACKOFF_CAP_MS);
  const jitter = 1 + (random * 2 - 1) * BACKOFF_JITTER;
  return Math.max(BACKOFF_BASE_MS, Math.round(base * jitter));
}

// --------------------------------------------------------------- selftest ---

// Deterministic offline mode used by the repository tests: read newline-delimited
// frames on stdin, print the resulting published entity payloads. No network.
function runSelftest(nowIso) {
  let input = '';
  try {
    input = fs.readFileSync(0, 'utf8');
  } catch {
    input = '';
  }
  let cookerId = null;
  let latest = null;
  let frames = 0;
  let accepted = 0;
  for (const line of input.split('\n')) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    frames += 1;
    let frame;
    try {
      frame = JSON.parse(trimmed);
    } catch {
      continue;
    }
    if (!frame || typeof frame !== 'object') continue;
    if (frame.command === EVENT_WIFI_LIST) {
      const found = findOvenV2CookerId(frame);
      if (found) cookerId = found;
      continue;
    }
    if (frame.command === EVENT_STATE) {
      const state = extractOvenState(frame, cookerId);
      if (state) {
        latest = state;
        accepted += 1;
      }
    }
  }
  const entities = latest
    ? normalize(latest, nowIso, true)
    : unavailablePayloads(nowIso, null, 'no valid oven_v2 state');
  Object.assign(entities, {
    stop_available: {
      state: 'off',
      attributes: { friendly_name: 'Kitchen Anova Oven Stop Available', status: 'unavailable' },
    },
    last_command: {
      state: 'unavailable',
      attributes: { friendly_name: 'Kitchen Anova Oven Last Command', reason_code: 'no_command' },
    },
  });
  const result = {
    cooker_id_found: cookerId !== null,
    frames,
    accepted_states: accepted,
    entity_ids: ENTITY_IDS,
    backoff_ms: [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11].map((n) => computeBackoffDelay(n, 0.5)),
    entities,
  };
  process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
  return 0;
}

async function runCommandSelftest() {
  let input = '';
  try {
    input = fs.readFileSync(0, 'utf8');
  } catch {
    input = '';
  }
  const scenario = JSON.parse(input || '{}');
  logSink = (text) => process.stderr.write(text);
  if (scenario.kind === 'validate') {
    const result = validateSemanticRequest(scenario.request || {}, {
      source: '192.0.2.6',
      token: 'selftest-secret',
    });
    process.stdout.write(`${JSON.stringify(result)}\n`);
    return 0;
  }
  if (scenario.kind === 'confirm') {
    process.stdout.write(
      `${JSON.stringify({ confirmed: stopConfirmed(scenario.state || {}, scenario.preTimestamp) })}\n`,
    );
    return 0;
  }
  if (scenario.kind === 'rate') {
    const bridge = new Bridge({});
    const accepted = Array.from({ length: Number(scenario.calls || 0) }, () =>
      bridge.consumeRate('192.0.2.6'),
    );
    process.stdout.write(`${JSON.stringify({ accepted })}\n`);
    return 0;
  }
  const sent = [];
  const bridge = new Bridge(
    {
      ANOVA_PAT: 'selftest',
      HASS_URL: 'http://127.0.0.1:1',
      HASS_TOKEN: 'selftest',
      ANOVA_BRIDGE_HTTP_BIND: '192.0.2.142',
      ANOVA_BRIDGE_HA_SOURCE: '192.0.2.6',
      ANOVA_BRIDGE_COMMAND_TOKEN: 'selftest-secret',
    },
    { commandTimeoutMs: 10, uuid: () => '123e4567-e89b-42d3-a456-426614174000' },
  );
  bridge.publishNow = async () => {};
  bridge.cookerId = scenario.cookerIdentity === false ? null : 'oven-selftest';
  bridge.latest = scenario.preState || {
    updatedTimestamp: '2026-08-23T21:00:00.000Z',
    state: { mode: 'cook' },
    nodes: { timer: { mode: 'running' } },
  };
  if (scenario.lifetimeDeviceTimestamp) {
    bridge.latestDeviceTimestamp = scenario.lifetimeDeviceTimestamp;
    bridge.latestDeviceTimestampMs = deviceTimestampMs(scenario.lifetimeDeviceTimestamp);
  }
  if (scenario.beginTimestampEpoch) bridge.beginTimestampEpoch();
  bridge.ws = {
    readyState: scenario.socketOpen === false ? 3 : 1,
    send: (body) => sent.push(JSON.parse(body)),
  };
  let clockMs = Date.parse(scenario.clock);
  if (Number.isFinite(clockMs)) Date.now = () => clockMs;
  if (scenario.syntheticStartOutcomeUnknown) bridge.startInhibited = true;
  const first = bridge.requestStop();
  const second = scenario.coalesce ? bridge.requestStop() : null;
  for (const [index, frame] of (scenario.frames || []).entries()) {
    clockMs += scenario.frameDelaysMs?.[index] ?? 0;
    bridge.handleFrame(JSON.stringify(frame));
  }
  if (scenario.disconnect) bridge.setUnavailable('selftest disconnect');
  const outcome = await first;
  const coalescedOutcome = second ? await second : null;
  process.stdout.write(
    `${JSON.stringify({
      sent,
      outcome,
      coalescedOutcome,
      startInhibited: bridge.startInhibited,
      stopAvailable: bridge.stopAvailable(),
      acceptedStates: bridge.stateCount,
      latestDeviceTimestamp: bridge.latestDeviceTimestamp,
    })}\n`,
  );
  return 0;
}

// A socket that is "open" and completely deaf: close() is accepted, changes
// nothing, and no close event is ever delivered. This is what a network flap
// actually leaves behind, and it is the exact object the old code could not
// recover from.
function wedgedSocketStub() {
  return {
    readyState: 1, // WebSocket.OPEN
    closeCalls: 0,
    terminateCalls: 0,
    close() {
      this.closeCalls += 1;
    },
    terminate() {
      this.terminateCalls += 1;
    },
  };
}

// Deterministic offline mode for the reconnect supervisor. No socket is opened,
// no port is bound, nothing is published, and the backoff is collapsed to zero so
// unbounded retry can be proved in milliseconds instead of hours.
async function runReconnectSelftest() {
  let input = '';
  try {
    input = fs.readFileSync(0, 'utf8');
  } catch {
    input = '';
  }
  const scenario = JSON.parse(input || '{}');
  const alerts = [];
  logSink = (text) => {
    if (text.includes(' ERROR ')) alerts.push(text.trim());
    process.stderr.write(text);
  };
  const bridge = new Bridge({
    ANOVA_PAT: 'selftest',
    HASS_URL: 'http://127.0.0.1:1',
    HASS_TOKEN: 'selftest',
  });
  bridge.publishNow = async () => {}; // nothing here talks to Home Assistant
  bridge.reconnectDelayMs = () => 0;

  const rounds = Number.isInteger(scenario.rounds) ? scenario.rounds : 25;
  const connects = [];
  bridge.connect = () => {
    connects.push(bridge.attempt);
    // Every attempt fails the way a cloud outage fails: nothing ever opens.
    if (connects.length < rounds) bridge.scheduleReconnect();
  };

  const socket = scenario.socket === 'wedged' ? wedgedSocketStub() : null;
  bridge.ws = socket;
  bridge.patOwner.replace(socket);
  if (typeof scenario.silent_ms === 'number') {
    bridge.lastProgressMs = Date.now() - scenario.silent_ms;
    bridge.patLastProgressMs = bridge.lastProgressMs;
  }
  if (typeof scenario.telemetry_age_ms === 'number') {
    bridge.lastStateMs = Date.now() - scenario.telemetry_age_ms;
  }
  if (scenario.available === true) bridge.available = true;
  if (scenario.stopping === true) bridge.stopping = true;

  for (let pass = 0; pass < (Number.isInteger(scenario.passes) ? scenario.passes : 1); pass += 1) {
    bridge.superviseOnce();
  }

  if (scenario.drain === true) {
    // Bounded: a supervisor that stopped retrying would hang here forever, which
    // is precisely the bug, so the wait has its own deadline and the count tells.
    const deadline = Date.now() + 5000;
    await new Promise((resolve) => {
      const wait = () => {
        if (connects.length >= rounds || Date.now() > deadline) resolve();
        else setTimeout(wait, 1);
      };
      wait();
    });
  }

  process.stdout.write(
    `${JSON.stringify(
      {
        socket_after: bridge.ws === null ? null : 'present',
        close_calls: socket ? socket.closeCalls : 0,
        terminate_calls: socket ? socket.terminateCalls : 0,
        reconnect_pending: bridge.reconnectTimer !== null,
        attempts: bridge.attempt,
        connects,
        forced_reconnects: bridge.forcedReconnects,
        available_after: bridge.available,
        alerts,
        backoff_ms: [0, 5, 10, 20, 50, 500].map((n) => computeBackoffDelay(n, 0.5)),
      },
      null,
      2,
    )}\n`,
  );
  return 0;
}

// ------------------------------------------------------------------ bridge ---

class Bridge {
  constructor(env, deps = {}) {
    this.token = env.ANOVA_PAT;
    this.hassUrl = String(env.HASS_URL || '').replace(/\/+$/, '');
    this.hassToken = env.HASS_TOKEN;
    this.commandBind = env.ANOVA_BRIDGE_HTTP_BIND;
    this.commandPort = Number(env.ANOVA_BRIDGE_HTTP_PORT || 8787);
    this.commandSource = env.ANOVA_BRIDGE_HA_SOURCE;
    this.commandToken = env.ANOVA_BRIDGE_COMMAND_TOKEN;
    this.refreshFile = env.ANOVA_APP_REFRESH_TOKEN_FILE;
    this.cameraPython = env.ANOVA_CAMERA_PYTHON;
    this.uuid = deps.uuid || (() => crypto.randomUUID());
    this.commandTimeoutMs = deps.commandTimeoutMs || COMMAND_CONFIRM_TIMEOUT_MS;
    this.stopConfirmationTimeoutMs = deps.stopConfirmationTimeoutMs || STOP_CONFIRM_TIMEOUT_MS;
    this.appAuthWaitMs = deps.appAuthWaitMs ?? APP_AUTH_WAIT_MS;
    this.cookerId = null;
    this.latest = null; // only the latest normalized snapshot is retained
    this.temperatureMemory = {}; // last ordinary reading per bulb, see holdTemperatureGlitch
    this.temperatureGlitchesHeld = 0;
    this.published = new Map(); // entity key -> material payload last published
    this.publishedAt = new Map(); // entity key -> ms of that publish
    this.ws = null;
    this.appWs = null;
    this.patOwner = new SocketOwner('pat');
    this.appOwner = new SocketOwner('app');
    this.reducer = new SourceReducer();
    this.arbiter = new CommandArbiter({ uuid: this.uuid });
    this.appAuth = { state: 'unavailable', expiresAt: 0, generation: null };
    this.appAuthEpoch = 0;
    // Telemetry integrity is tracked apart from credential state: a digest
    // conflict fails app control closed, but the credential underneath it is
    // retained so a bounded recovery can reconnect without a new exchange.
    this.telemetryConflict = {
      active: false, timestampMs: null, credential: null, recoveries: 0, recoveryTimes: [], exhausted: false,
    };
    this.appToken = null;
    this.appRefreshTimer = null;
    this.appReconnectTimer = null;
    this.appRefreshPromise = null;
    this.appConnectSettlement = null;
    this.stopGeneration = 0;
    this.pendingSemantic = null;
    this.clientRequests = new Map(); // reservations across the pre-dispatch auth wait
    this.cameraPending = null;
    this.publisher = new HomeAssistantPublisher(this.hassUrl, this.hassToken, ENTITY_IDS);
    this.camera = null;
    this.attempt = 0;
    this.reconnectTimer = null; // exactly one reconnect in flight, and never zero
    this.forcedReconnects = 0;
    this.startedMs = Date.now();
    this.lastProgressMs = Date.now(); // last sign of life FROM the socket
    this.patLastProgressMs = Date.now();
    this.appLastProgressMs = Date.now();
    // Last valid identified frame actually delivered by each lane's CURRENT
    // socket. Unlike *LastProgressMs these are never touched by opening,
    // recycling or closing a socket, so "socket opened" is not "lane delivers".
    this.patLastFrameMs = 0;
    this.appLastFrameMs = 0;
    this.dataFreshStale = false; // a publish was requested for the current sample passing its 120 s promise
    this.lastOutageAlertMs = 0;
    this.stopping = false;
    this.available = false;
    this.lastSeenIso = null;
    this.lastStateMs = 0;
    this.publishTimer = null;
    this.publishing = false;
    this.pending = false;
    this.lastPublishMs = 0;
    this.stateCount = 0;
    this.publishCount = 0;
    this.latestDeviceTimestamp = null;
    this.latestDeviceTimestampMs = null;
    this.timestampRebaseAllowed = false;
    this.timestampRebaseCandidateMs = null;
    this.lastDeviceAdvanceMs = 0;
    this.latestCommand = null;
    this.pendingStop = null;
    this.commandServer = null;
    this.rateWindows = new Map();
    this.startInhibited = false; // diagnostic only; STOP deliberately ignores it
    this.lastTemperatureUnit = null; // unit the oven last reported; survives setUnavailable
    this.refreshInFlight = null;
    this.refreshInFlightProof = false;
    this.refreshWaitMs = deps.refreshWaitMs ?? REFRESH_WAIT_MS;
    this.refreshSecondLaneMs = deps.refreshSecondLaneMs ?? REFRESH_SECOND_LANE_MS;
    this.refreshStats = { requested: 0, sent: 0, fresh: 0, failed: 0, latest: null };
  }

  socketUrl() {
    const url = new URL(WS_ENDPOINT);
    url.searchParams.set('token', this.token);
    url.searchParams.set('supportedAccessories', SUPPORTED_ACCESSORIES);
    url.searchParams.set('platform', PLATFORM);
    return url;
  }

  appSocketUrl(idToken) {
    const url = new URL(WS_ENDPOINT);
    url.searchParams.set('token', idToken);
    url.searchParams.set('supportedAccessories', SUPPORTED_ACCESSORIES);
    url.searchParams.set('platform', PLATFORM);
    return url;
  }

  runtimeSnapshot() {
    return {
      app_auth: this.appAuth.state,
      app_socket: Boolean(this.appWs),
      pat_socket: Boolean(this.ws),
      arbiter: this.arbiter instanceof CommandArbiter,
      reducer: this.reducer instanceof SourceReducer,
      refresh_file_configured: Boolean(this.refreshFile),
      camera_worker_configured: Boolean(this.cameraPython),
    };
  }

  syncArbiter() {
    this.arbiter.setTransport('app', this.appWs);
    this.arbiter.setTransport('pat', this.ws);
    this.arbiter.setIdentity(this.cookerId);
    this.arbiter.setAppAuth(this.appAuth);
    if (this.latest && this.arbiter.latest !== this.latest) this.arbiter.acceptState(this.latest);
  }

  stopAvailable() {
    return Boolean(
      this.cookerId &&
      ((this.appWs && this.appWs.readyState === 1) || (this.ws && this.ws.readyState === 1)),
    );
  }

  beginTimestampEpoch() {
    this.timestampRebaseCandidateMs = null;
    this.timestampRebaseAllowed = this.latestDeviceTimestampMs !== null;
  }

  acceptDeviceTimestamp(value) {
    const timestampMs = deviceTimestampMs(value);
    if (timestampMs === null) return false;
    if (this.latestDeviceTimestampMs === null || timestampMs > this.latestDeviceTimestampMs) {
      this.latestDeviceTimestamp = value;
      this.latestDeviceTimestampMs = timestampMs;
      this.timestampRebaseAllowed = false;
      this.timestampRebaseCandidateMs = null;
      return true;
    }
    if (!this.timestampRebaseAllowed || timestampMs === this.latestDeviceTimestampMs) return false;
    if (this.timestampRebaseCandidateMs === null || timestampMs <= this.timestampRebaseCandidateMs) {
      this.timestampRebaseCandidateMs = timestampMs;
      return false;
    }
    this.latestDeviceTimestamp = value;
    this.latestDeviceTimestampMs = timestampMs;
    this.timestampRebaseAllowed = false;
    this.timestampRebaseCandidateMs = null;
    return true;
  }

  setCommandState(state, reason, terminal = false) {
    if (!this.latestCommand) return;
    this.latestCommand.state = state;
    this.latestCommand.reason = reason;
    this.latestCommand.text = `Stop Anova Oven: ${state}${reason ? ` (${reason.replaceAll('_', ' ')})` : ''}`;
    if (terminal) this.latestCommand.finishedAt = new Date().toISOString();
    this.schedulePublish(true);
  }

  finishStop(state, reason) {
    const pending = this.pendingStop;
    if (!pending) return;
    clearTimeout(pending.timer);
    this.setCommandState(state, reason, true);
    const result = { operation: 'stop', state, reason, outcome_text: this.latestCommand.text };
    this.pendingStop = null;
    pending.resolve(result);
  }

  requestStop() {
    if (this.pendingStop) return this.pendingStop.promise;
    const operationId = this.uuid();
    this.latestCommand = {
      operationId,
      requestId: operationId,
      state: 'rejected',
      reason: null,
      text: '',
      startedAt: new Date().toISOString(),
      finishedAt: null,
    };
    if (!this.stopAvailable()) {
      this.setCommandState('rejected', 'transport_unavailable', true);
      return Promise.resolve({
        operation: 'stop',
        state: 'rejected',
        reason: 'transport_unavailable',
        outcome_text: this.latestCommand.text,
      });
    }
    const latestTimestampMs = deviceTimestampMs(pick(this.latest || {}, ['updatedTimestamp']));
    const preTimestamp =
      latestTimestampMs !== null &&
      (this.latestDeviceTimestampMs === null || latestTimestampMs === this.latestDeviceTimestampMs)
        ? latestTimestampMs
        : null;
    let resolve;
    const promise = new Promise((done) => {
      resolve = done;
    });
    this.pendingStop = {
      operationId,
      requestId: operationId,
      confirmationBaselineMs: preTimestamp,
      resolve,
      promise,
      timer: null,
    };
    this.pendingStop.timer = setTimeout(
      () => this.finishStop('outcome_unknown', 'confirmation_timeout'),
      this.commandTimeoutMs,
    );
    try {
      this.ws.send(JSON.stringify(buildStopFrame(this.cookerId, operationId)));
      this.pendingStop.dispatchedAtMs = Date.now();
      this.setCommandState('sent', 'frame_sent');
    } catch {
      this.finishStop('rejected', 'transport_send_failed');
    }
    return promise;
  }

  semanticRecord(result, operation, preset) {
    const now = new Date().toISOString();
    this.latestCommand = {
      operation,
      preset: preset || null,
      operationId: result.operation_id || this.uuid(),
      state: result.state,
      reason: result.reason,
      text: `${operation === 'stop' ? 'Stop Anova Oven' : 'Anova Oven command'}: ${result.state}${result.reason ? ` (${result.reason.replaceAll('_', ' ')})` : ''}`,
      startedAt: now,
      finishedAt: ['rejected', 'confirmed', 'outcome_unknown'].includes(result.state) ? now : null,
    };
    this.schedulePublish(true);
  }

  finishSemanticFromArbiter() {
    const current = this.arbiter.currentResult();
    if (!current) return;
    if (this.latestCommand && this.latestCommand.operationId === current.operation_id) {
      this.latestCommand.state = current.state;
      this.latestCommand.reason = current.reason;
      this.latestCommand.text = `${this.latestCommand.operation === 'stop' ? 'Stop Anova Oven' : 'Anova Oven command'}: ${current.state}${current.reason ? ` (${current.reason.replaceAll('_', ' ')})` : ''}`;
    }
    if (!this.pendingSemantic || this.pendingSemantic.operationId !== current.operation_id) {
      this.schedulePublish(true);
      return;
    }
    if (!['rejected', 'confirmed', 'outcome_unknown'].includes(current.state)) return;
    clearTimeout(this.pendingSemantic.timer);
    if (this.pendingSemantic.ackFallbackTimer) clearTimeout(this.pendingSemantic.ackFallbackTimer);
    if (this.pendingSemantic.semanticFallbackTimer) clearTimeout(this.pendingSemantic.semanticFallbackTimer);
    const pending = this.pendingSemantic;
    this.pendingSemantic = null;
    if (this.latestCommand) this.latestCommand.finishedAt = new Date().toISOString();
    // Ordinary STOP terminalization releases its slot in the arbiter. Forced
    // settlement (e.g. shutdown) must only release this waiter's own record.
    if (current.operation === 'stop' && this.arbiter.pendingStop?.operationId === current.operation_id) {
      this.arbiter.pendingStop = null;
    }
    // A caller that waited may read the status document the moment it has its
    // answer, so the document is written before the reply, not on the next pass.
    this.writeStatusNow();
    pending.resolve({ ...current, outcome_text: this.latestCommand ? this.latestCommand.text : current.state });
    if (current.operation === 'stop' && this.camera) this.camera.close('oven_stop').catch(() => {});
    this.schedulePublish(true);
  }

  appCommandReady() {
    return Boolean(
      this.appAuth.state === 'app' &&
      this.appAuth.expiresAt - Math.floor(Date.now() / 1000) >= 120 &&
      this.appWs &&
      this.appWs.readyState === 1,
    );
  }

  // Command freshness, decoupled from listening and from availability. A
  // retained sample is evidence for a non-STOP command only while BOTH its
  // device timestamp and our receipt of it are within COMMAND_FRESH_MS; a kept
  // socket, a reopened socket or a duplicate frame never makes it fresher.
  // Read-only. STOP never consults this.
  sampleFreshness(now = Date.now()) {
    const deviceMs = this.latest ? deviceTimestampMs(pick(this.latest, ['updatedTimestamp'])) : null;
    const receiptAge = this.latest && this.lastStateMs > 0 ? now - this.lastStateMs : null;
    const deviceAge = deviceMs === null ? null : now - deviceMs;
    let reason = 'ready';
    if (this.telemetryConflict.active) reason = 'telemetry_conflict';
    else if (!this.latest || deviceMs === null || receiptAge === null) reason = 'no_state';
    else if (!this.available) reason = 'evidence_expired';
    else if (deviceAge < -FUTURE_SKEW_TOLERANCE_MS) reason = 'device_clock_skew';
    else if (receiptAge < 0) reason = 'local_clock_skew';
    else if (deviceAge > COMMAND_FRESH_MS) reason = 'device_sample_stale';
    else if (receiptAge > COMMAND_FRESH_MS) reason = 'receipt_stale';
    // A sample already judged untrustworthy (e.g. a device time ahead of ours
    // at receipt) does not become command evidence because time caught up.
    else if (this.dataFreshStale) reason = 'sample_untrusted';
    return { sample_fresh: reason === 'ready', reason, device_age_ms: deviceAge, receipt_age_ms: receiptAge };
  }

  deviceCommandReady() {
    return this.sampleFreshness().sample_fresh;
  }

  // The Home Assistant data_fresh promise: the retained sample's DEVICE time
  // and our receipt of it are both within STATE_STALE_MS, the clocks are sane
  // and there is no telemetry conflict. An old reading delivered just now is
  // not fresh. Once a sample has been judged not fresh (dataFreshStale) it
  // stays so until a strictly newer identified sample; an ordinary publish, a
  // kept or reopened socket and a clock catching up never turn it back on.
  dataFresh(now = Date.now()) {
    if (this.dataFreshStale || !this.available || !this.latest || this.telemetryConflict.active) return false;
    if (!(this.lastStateMs > 0)) return false;
    const deviceMs = deviceTimestampMs(pick(this.latest, ['updatedTimestamp']));
    if (deviceMs === null) return false;
    const receiptAge = now - this.lastStateMs;
    const deviceAge = now - deviceMs;
    return receiptAge >= 0 && receiptAge <= STATE_STALE_MS &&
      deviceAge >= -FUTURE_SKEW_TOLERANCE_MS && deviceAge <= STATE_STALE_MS;
  }

  // Device timestamp of the sample currently published, or null when none is.
  deviceUpdated() {
    const value = this.available && this.latest ? pick(this.latest, ['updatedTimestamp']) : null;
    return typeof value === 'string' && deviceTimestampMs(value) !== null ? value : null;
  }

  // The instant the published sample stops being fresh: the earlier of its
  // device time and our receipt of it, plus STATE_STALE_MS. Null when not fresh.
  dataFreshUntil(now = Date.now()) {
    if (!this.dataFresh(now)) return null;
    const deviceMs = deviceTimestampMs(pick(this.latest, ['updatedTimestamp']));
    return new Date(Math.min(deviceMs, this.lastStateMs) + STATE_STALE_MS).toISOString();
  }

  // How long a silent lane keeps listening, and how long the retained sample
  // stays published. Only an identified, conflict-free, coherent cold-idle
  // sample with no work pending earns the longer deadline; everything else
  // (cooking, pending or unknown-effect work, no sample) keeps the strict one.
  laneDeadlineMs() {
    if (this.pendingSemantic || this.pendingStop || this.cameraPending || this.clientRequests.size > 0 ||
        this.arbiter.pendingStop || this.arbiter.nonStop || this.arbiter.startInhibited || this.startInhibited) {
      return STATE_STALE_MS;
    }
    if (!this.cookerId || this.telemetryConflict.active || !this.available || !this.latest) return STATE_STALE_MS;
    return coldIdleState(this.latest) ? COLD_IDLE_QUIET_MS : STATE_STALE_MS;
  }

  refreshFrame(requestId) {
    return {
      command: CMD_SET_TEMPERATURE_UNIT,
      requestId,
      payload: {
        id: this.cookerId,
        type: CMD_SET_TEMPERATURE_UNIT,
        payload: { temperatureUnit: this.lastTemperatureUnit },
      },
    };
  }

  // Fresh device state on demand. Resolves { fresh, pinged, reason, wait_ms,
  // lanes }. Sends nothing when the retained sample is already command-fresh.
  // Otherwise sends one no-op report request on the app lane (PAT when the app
  // lane is closed), a second on the other lane after refreshSecondLaneMs, and
  // waits for a strictly newer identified sample. Concurrent callers share one
  // request. Never throws.
  //
  // { proof: true } always sends, and waits for the sample that lists the
  // request itself as processed: evidence that the oven has worked through
  // everything this controller sent before it.
  refreshDeviceState(options = {}) {
    const proof = options.proof === true;
    this.refreshStats.requested += 1;
    if (!proof && this.sampleFreshness().sample_fresh) {
      return Promise.resolve({ fresh: true, pinged: false, reason: 'already_fresh', wait_ms: 0, lanes: [] });
    }
    if (this.refreshInFlight) {
      if (!proof || this.refreshInFlightProof) return this.refreshInFlight;
      return this.refreshInFlight.then(() => this.refreshDeviceState(options));
    }
    const run = async () => {
      const startedMs = Date.now();
      const lanes = [];
      const sentIds = [];
      const arrived = () => {
        if (this.stateCount <= baseline || !this.sampleFreshness().sample_fresh) return false;
        if (!proof) return true;
        const ids = pick(this.latest, ['state', 'processedCommandIds']);
        return !Array.isArray(ids) || sentIds.some((id) => ids.includes(id));
      };
      const finish = (fresh, reason) => {
        const outcome = { fresh, pinged: lanes.length > 0, reason, wait_ms: Date.now() - startedMs, lanes: [...lanes] };
        if (fresh) this.refreshStats.fresh += 1;
        else this.refreshStats.failed += 1;
        this.refreshStats.latest = { ...outcome, at: new Date().toISOString() };
        // Only a request that reached the wire and went unanswered is an anomaly.
        if (!fresh && lanes.length) log('WARN', `fresh state request unanswered: ${reason} lanes=${lanes.join('+')}`);
        return outcome;
      };
      if (this.telemetryConflict.active) return finish(false, 'telemetry_conflict');
      if (!this.cookerId) return finish(false, 'device_identity_unavailable');
      if (!['F', 'C'].includes(this.lastTemperatureUnit)) return finish(false, 'temperature_unit_unknown');
      const baseline = this.stateCount;
      const sendOn = (lane) => {
        if (lanes.includes(lane)) return false;
        const socket = lane === 'app' ? this.appWs : this.ws;
        if (!socket || socket.readyState !== 1) return false;
        const requestId = this.uuid();
        try {
          socket.send(JSON.stringify(this.refreshFrame(requestId)));
        } catch {
          return false;
        }
        sentIds.push(requestId);
        this.arbiter.noteCommandSent(requestId);
        lanes.push(lane);
        this.refreshStats.sent += 1;
        return true;
      };
      if (!sendOn('app') && !sendOn('pat')) return finish(false, 'no_open_transport');
      const deadline = startedMs + this.refreshWaitMs;
      let secondLaneAt = startedMs + this.refreshSecondLaneMs;
      while (!this.stopping && Date.now() < deadline) {
        if (arrived()) return finish(true, 'fresh_device_state');
        if (Date.now() >= secondLaneAt) {
          secondLaneAt = Infinity;
          if (!sendOn('pat')) sendOn('app');
        }
        await new Promise((resolve) => setTimeout(resolve, Math.min(25, Math.max(1, deadline - Date.now()))));
      }
      if (arrived()) return finish(true, 'fresh_device_state');
      return finish(false, this.stateCount > baseline ? this.sampleFreshness().reason : 'no_newer_state');
    };
    this.refreshInFlightProof = proof;
    this.refreshInFlight = run().finally(() => {
      this.refreshInFlight = null;
      this.refreshInFlightProof = false;
    });
    return this.refreshInFlight;
  }

  // Explicit refresh for callers (CLI status, operators): refresh, then write
  // the status document synchronously from the sample just received.
  async requestRefresh() {
    const outcome = await this.refreshDeviceState();
    const nowIso = new Date().toISOString();
    this.writeStatusFile(this.buildPayloads(nowIso));
    this.schedulePublish();
    const freshness = this.sampleFreshness();
    return {
      operation: 'refresh',
      state: outcome.fresh ? 'confirmed' : 'outcome_unknown',
      reason: outcome.reason,
      fresh: outcome.fresh,
      pinged: outcome.pinged,
      lanes: outcome.lanes,
      wait_ms: outcome.wait_ms,
      device_updated: this.deviceUpdated(),
      device_age_ms: freshness.device_age_ms,
      outcome_text: outcome.fresh
        ? 'Anova Oven state refreshed'
        : `Anova Oven state not refreshed (${String(outcome.reason).replaceAll('_', ' ')})`,
    };
  }

  async ensureAppCommandReady() {
    if (this.appCommandReady()) return;
    if (this.appAuth.state === 'telemetry_conflict') return;
    const deadline = Date.now() + this.appAuthWaitMs;
    // Join whatever refresh is already in flight - startup, reconnect, the
    // proactive timer or the retry timer - instead of opening a second
    // credential exchange behind its back. refreshAppAuth owns the boundary.
    const refresh = Promise.resolve(this.refreshAppAuth()).catch(() => {});
    const remaining = Math.max(0, deadline - Date.now());
    let waitTimer;
    await Promise.race([
      refresh,
      new Promise((resolve) => {
        waitTimer = setTimeout(resolve, remaining);
      }),
    ]);
    clearTimeout(waitTimer);
    while (!this.stopping && !this.appCommandReady() && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, Math.min(25, deadline - Date.now())));
    }
  }

  // Terminal, conservative settlement for the dispatched request STOP is about
  // to displace: the frame was sent and its effect is unknown, so it reports
  // outcome_unknown rather than the rejected of a request STOP preempted before
  // dispatch. Every timer it owns is dropped first; a survivor could otherwise
  // resolve or expire whatever occupies the pending slot next.
  displaceSemanticForStop() {
    const pending = this.pendingSemantic;
    if (!pending) return;
    // A pending stop is not displaced: the arbiter coalesces a repeated stop
    // onto the live pendingStop, so these timers are the only ones still
    // matching it and clearing them would strand the stop that is on the wire.
    if (pending.operation === 'stop') return;
    this.pendingSemantic = null;
    clearTimeout(pending.timer);
    clearTimeout(pending.ackFallbackTimer);
    clearTimeout(pending.semanticFallbackTimer);
    pending.resolve({
      operation: pending.operation,
      operation_id: pending.operationId,
      state: 'outcome_unknown',
      reason: 'superseded_by_stop',
      outcome_text: 'Anova Oven command: outcome_unknown (superseded by stop)',
    });
  }

  async requestSemantic(route) {
    const stopGeneration = this.stopGeneration;
    if (route.operation === 'stop') this.stopGeneration += 1;
    if (route.operation !== 'stop' && this.pendingSemantic) {
      return {
        operation: route.operation,
        state: 'rejected',
        reason: 'operation_in_flight',
        outcome_text: 'Anova Oven command rejected: operation in flight',
      };
    }
    if (this.cameraPending && route.operation !== 'stop') {
      return Promise.resolve({ operation: route.operation, state: 'rejected', reason: 'operation_in_flight' });
    }
    if (this.cameraPending && route.operation === 'stop') {
      const pending = this.cameraPending;
      this.cameraPending = null;
      clearTimeout(pending.timer);
      pending.reject(new Error('superseded_by_stop'));
    }
    // A stale sample is no longer a refusal: ask the oven to report now, then
    // run the unchanged admission checks against what it says.
    if (route.operation !== 'stop' && this.arbiter.startInhibited) await this.refreshDeviceState({ proof: true });
    let reported = null;
    if (route.operation !== 'stop' && !this.deviceCommandReady()) reported = await this.refreshDeviceState();
    if (route.operation !== 'stop' && this.deviceCommandReady()) await this.ensureAppCommandReady();
    // The app-auth wait can outlast command freshness; one more report request
    // costs under a second and keeps the dispatch decision on current evidence.
    // An oven that just left a request unanswered is not asked a second time.
    if (route.operation !== 'stop' && !this.deviceCommandReady() && (reported === null || reported.fresh)) {
      await this.refreshDeviceState();
    }
    if (route.operation !== 'stop' && stopGeneration !== this.stopGeneration) {
      return {
        operation: route.operation,
        state: 'rejected',
        reason: 'superseded_by_stop',
        outcome_text: 'Anova Oven command rejected: superseded by stop',
      };
    }
    if (route.operation !== 'stop' && this.pendingSemantic) {
      return {
        operation: route.operation,
        state: 'rejected',
        reason: 'operation_in_flight',
        outcome_text: 'Anova Oven command rejected: operation in flight',
      };
    }
    // STOP may displace an in-flight semantic request, but a request that has
    // already been dispatched has a frame on the wire and an HTTP caller still
    // holding the connection open. Settle it conservatively and disarm its
    // timers BEFORE the arbiter and the pending slot are repointed at STOP, so
    // it is neither orphaned nor able to touch STOP's own result afterwards.
    if (route.operation === 'stop') this.displaceSemanticForStop();
    this.syncArbiter();
    this.arbiter.bindClientOperation(route.clientOperationId || null, route.clientIntent || null);
    // Same-key repeats already join through requestClientSemantic. A distinct
    // keyed STOP sends no frame while the first STOP is pending. Remember its
    // own rejection without disturbing the first STOP's waiter or timers.
    if (route.operation === 'stop' && route.clientOperationId && this.arbiter.pendingStop) {
      const rejection = this.arbiter.reject('stop_already_pending', 'stop');
      this.schedulePublish(true);
      return { operation: 'stop', ...rejection };
    }
    let initial;
    if (route.operation === 'stop') initial = this.arbiter.stop();
    else if (!this.deviceCommandReady()) initial = this.arbiter.reject('device_state_unavailable', route.operation);
    else if (route.operation === 'start' && route.cook) initial = this.arbiter.startCook(route.cook);
    else if (route.operation === 'start') initial = this.arbiter.startPreset(route.preset);
    else if (route.operation === 'advance') initial = this.arbiter.advance();
    else if (route.operation === 'replace-tail') initial = this.arbiter.replaceTail();
    else if (route.operation === 'set-temperature') initial = this.arbiter.setTemperature(route.temperature);
    else if (route.operation === 'adjust') initial = this.arbiter.adjust(route.adjust);
    else if (route.operation === 'set-timer') {
      const add = route.timer.add_seconds !== undefined;
      initial = this.arbiter.setTimer(add ? route.timer.add_seconds : route.timer.seconds, route.timer.when_done, add);
    } else if (route.operation === 'lamp') initial = this.arbiter.setLamp(route.lamp.on);
    else initial = { state: 'rejected', reason: 'unknown_operation' };
    if (
      route.operation === 'stop' &&
      !initial.operation_id &&
      this.pendingSemantic &&
      this.pendingSemantic.operation === 'stop'
    ) {
      const current = this.arbiter.currentResult();
      if (route.wait === false) {
        return Promise.resolve({
          ...current,
          outcome_text: this.latestCommand ? this.latestCommand.text : current.state,
        });
      }
      return this.pendingSemantic.promise;
    }
    this.semanticRecord(initial, route.operation, route.preset);
    if (initial.state === 'rejected') {
      return Promise.resolve({ operation: route.operation, ...initial, outcome_text: this.latestCommand.text });
    }
    let terminalResolve;
    const terminal = new Promise((resolve) => {
      terminalResolve = resolve;
    });
    {
      const operationId = initial.operation_id;
      const ackFallbackTimer = route.operation === 'stop'
        ? setTimeout(() => {
          const current = this.arbiter.currentResult();
          if (current && current.operation_id === operationId && current.state === 'sent') {
            this.arbiter.fallbackStop('app_ack_timeout');
            this.finishSemanticFromArbiter();
          }
        }, 2_000)
        : null;
      const semanticFallbackTimer = route.operation === 'stop'
        ? setTimeout(() => {
          const current = this.arbiter.currentResult();
          if (current && current.operation_id === operationId && !['confirmed', 'outcome_unknown'].includes(current.state)) {
            this.arbiter.fallbackStop('semantic_idle_timeout');
            this.finishSemanticFromArbiter();
          }
        }, 5_000)
        : null;
      const expire = () => {
        const record = this.arbiter.result;
        if (record && record.operationId === operationId) {
          const reason = record.operation === 'stop' && record.semanticIdleSeen
            ? 'zero_power_unconfirmed'
            : 'confirmation_timeout';
          this.arbiter.expireCurrent(reason);
        }
        this.finishSemanticFromArbiter();
      };
      const timer = setTimeout(() => {
        const current = this.arbiter.nonStop;
        if (route.operation !== 'stop' && current && current.operationId === operationId &&
            current.diagnostics.device_processed === null &&
            Array.isArray(pick(this.latest, ['state', 'processedCommandIds']))) {
          // No device evidence either way yet: one report request, whose
          // processed list says whether the oven skipped this command.
          const settle = () => {
            if (this.pendingSemantic && this.pendingSemantic.operationId === operationId) expire();
          };
          this.refreshDeviceState({ proof: true }).then(settle, settle);
          return;
        }
        expire();
      }, route.operation === 'stop' ? this.stopConfirmationTimeoutMs : this.commandTimeoutMs);
      this.pendingSemantic = {
        operationId,
        operation: route.operation,
        resolve: terminalResolve,
        promise: terminal,
        timer,
        ackFallbackTimer,
        semanticFallbackTimer,
      };
    }
    if (route.wait === false) {
      return Promise.resolve({
        operation: route.operation,
        ...initial,
        outcome_text: this.latestCommand.text,
      });
    }
    return terminal;
  }

  async requestClientSemantic(route) {
    const id = route.clientOperationId;
    if (!id) return this.requestSemantic(route);
    // Validated normalized settings have a fixed schema/order. Keep only a
    // digest internally; neither settings nor the digest enter status views.
    const intent = crypto.createHash('sha256').update(JSON.stringify({
      operation: route.operation, preset: route.preset || null, cook: route.cook || null,
      ...(route.temperature ? { temperature: route.temperature } : {}),
      ...(route.adjust ? { adjust: route.adjust } : {}),
      ...(route.timer ? { timer: route.timer } : {}),
      ...(route.lamp ? { lamp: route.lamp } : {}),
    })).digest('hex');
    const existing = this.arbiter.clientOperation(id);
    const reserved = this.clientRequests.get(id);
    if ((existing && !this.arbiter.clientIntentMatches(id, intent)) ||
        (reserved && reserved.intent !== intent)) {
      return { operation: route.operation, state: 'rejected', reason: 'client_operation_collision',
        outcome_text: 'Anova Oven command rejected: client operation collision' };
    }
    const duplicate = Boolean(existing || reserved);
    let result = existing;
    if (!result) {
      let entry = reserved;
      if (!entry) {
        // Reserve before yielding or entering auth readiness. Concurrent callers
        // join this single dispatch; wait mode only controls response timing.
        entry = { intent, promise: Promise.resolve().then(() => this.requestSemantic({
          ...route, wait: false, clientIntent: intent,
        })) };
        this.clientRequests.set(id, entry);
      }
      try {
        result = await entry.promise;
      } finally {
        if (this.clientRequests.get(id) === entry) this.clientRequests.delete(id);
      }
    }
    const pending = this.pendingSemantic;
    if (route.wait !== false && pending && pending.operationId === result.operation_id) {
      result = await pending.promise;
    }
    return { ...result, ...(duplicate ? { duplicate_submission: true } : {}),
      outcome_text: this.outcomeText(result) };
  }

  consumeRate(source) {
    const now = Date.now();
    const current = this.rateWindows.get(source);
    if (!current || now - current.started >= COMMAND_RATE_WINDOW_MS) {
      this.rateWindows.set(source, { started: now, count: 1 });
      return true;
    }
    current.count += 1;
    return current.count <= COMMAND_RATE_LIMIT;
  }

  respondCommand(res, status, result) {
    const body = `${JSON.stringify(result)}\n`;
    res.writeHead(status, {
      'Content-Type': 'application/json',
      'Content-Length': Buffer.byteLength(body),
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
    });
    res.end(body);
  }

  async handleCameraHttp(req, res) {
    if (sourceAddress(req.socket && req.socket.remoteAddress) !== this.commandSource) {
      this.respondCommand(res, 403, { state: 'unavailable', reason: 'source_forbidden' });
      return;
    }
    const requestPath = String(req.url || '');
    if (req.method !== 'GET') {
      this.respondCommand(res, 405, { state: 'unavailable', reason: 'method_not_allowed' });
      return;
    }
    const mode = pick(this.latest || {}, ['state', 'mode']);
    if (mode !== 'cook' || this.appAuth.state !== 'app' || !this.cameraPython) {
      this.respondCommand(res, 503, { state: 'unavailable', reason: 'camera_precondition_failed' });
      return;
    }
    if (requestPath === '/v1/camera/snapshot') {
      try {
        const frame = await this.cameraManager().snapshot();
        res.writeHead(200, {
          'Content-Type': 'image/jpeg',
          'Content-Length': frame.length,
          'Cache-Control': 'no-store, max-age=0',
          Pragma: 'no-cache',
          'X-Content-Type-Options': 'nosniff',
        });
        res.end(frame);
      } catch (error) {
        const reason = error && error.message === 'subscription_required'
          ? 'subscription_required'
          : 'camera_unavailable';
        this.respondCommand(res, 503, { state: 'unavailable', reason });
      }
      return;
    }
    if (requestPath === '/v1/camera/stream') {
      try {
        await this.cameraManager().addViewer();
      } catch {
        this.respondCommand(res, 503, { state: 'unavailable', reason: 'camera_unavailable' });
        return;
      }
      res.writeHead(200, {
        'Content-Type': 'multipart/x-mixed-replace; boundary=anova-frame',
        'Cache-Control': 'no-store, max-age=0',
        Pragma: 'no-cache',
        Connection: 'close',
      });
      let previous = null;
      const send = () => {
        const frame = this.cameraManager().frame;
        if (!frame || frame === previous || res.destroyed) return;
        previous = frame;
        res.write(`--anova-frame\r\nContent-Type: image/jpeg\r\nContent-Length: ${frame.length}\r\n\r\n`);
        res.write(frame);
        res.write('\r\n');
      };
      const interval = setInterval(send, 250);
      let closed = false;
      const close = () => {
        if (closed) return;
        closed = true;
        clearInterval(interval);
        this.cameraManager().removeViewer();
      };
      req.once('close', close);
      res.once('close', close);
      send();
      return;
    }
    this.respondCommand(res, 404, { state: 'unavailable', reason: 'unknown_endpoint' });
  }

  handleCommandHttp(req, res) {
    if (String(req.url || '') === '/v1/camera/snapshot' || String(req.url || '') === '/v1/camera/stream') {
      this.handleCameraHttp(req, res).catch(() => {
        if (!res.headersSent) this.respondCommand(res, 503, { state: 'unavailable', reason: 'camera_unavailable' });
        else res.destroy();
      });
      return;
    }
    const source = sourceAddress(req.socket && req.socket.remoteAddress);
    const clientHeader = req.headers['x-anova-operation-id'];
    const receiptKey = typeof clientHeader === 'string' && CLIENT_OPERATION_ID.test(clientHeader)
      ? { client_operation_id: clientHeader } : {};
    const preliminary = validateRequest(
      {
        source,
        path: String(req.url || ''),
        method: req.method,
        authorization: req.headers.authorization,
        contentType: req.headers['content-type'],
        preliminary: true,
      },
      { source: this.commandSource, localSource: this.commandBind, token: this.commandToken },
    );
    if (preliminary.status !== 200) {
      req.resume();
      this.respondCommand(res, preliminary.status, {
        ...receiptKey, operation: preliminary.operation || 'unknown', state: 'rejected', reason: preliminary.reason,
        outcome_text: `Anova Oven command rejected: ${preliminary.reason.replaceAll('_', ' ')}`,
      });
      return;
    }
    const chunks = [];
    let size = 0;
    let finished = false;
    req.on('data', (chunk) => {
      if (finished) return;
      size += chunk.length;
      if (size > COMMAND_HTTP_MAX_BODY) {
        finished = true;
        this.respondCommand(res, 413, {
          ...receiptKey, operation: preliminary.operation || 'stop', state: 'rejected', reason: 'body_too_large',
          outcome_text: 'Stop Anova Oven rejected: body too large',
        });
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', async () => {
      if (finished) return;
      const checked = validateRequest(
        {
          source,
          path: String(req.url || ''),
          method: req.method,
          authorization: req.headers.authorization,
          contentType: req.headers['content-type'],
          body: Buffer.concat(chunks).toString('utf8'),
        },
        { source: this.commandSource, localSource: this.commandBind, token: this.commandToken },
      );
      if (checked.status !== 200) {
        this.respondCommand(res, checked.status, {
          ...receiptKey, operation: checked.operation || 'unknown', state: 'rejected', reason: checked.reason,
          outcome_text: `Anova Oven command rejected: ${checked.reason.replaceAll('_', ' ')}`,
        });
        return;
      }
      // A caller that cannot poll the status file (Home Assistant) may ask a typed
      // route to hold its reply until the oven's outcome is known, as the fixed
      // shortcut routes always do.
      if (req.headers['x-anova-wait'] === 'true' && checked.wait === false) delete checked.wait;
      if (clientHeader !== undefined && !receiptKey.client_operation_id) {
        this.respondCommand(res, 400, {
          operation: checked.operation, state: 'rejected', reason: 'client_operation_invalid',
          outcome_text: 'Anova Oven command rejected: client operation invalid',
        });
        return;
      }
      const knownClient = clientHeader !== undefined &&
        (this.arbiter.clientOperation(clientHeader) || this.clientRequests.has(clientHeader));
      const rateKey = checked.operation === "stop" ? `${source}:stop`
        : checked.operation === 'refresh' ? `${source}:refresh` : source;
      if (!knownClient && !this.consumeRate(rateKey)) {
        this.respondCommand(res, 429, {
          ...receiptKey, operation: checked.operation, state: 'rejected', reason: 'rate_limited',
          outcome_text: 'Anova Oven command rejected: rate limited',
        });
        return;
      }
      if (checked.operation === 'refresh') {
        const refreshed = await this.requestRefresh();
        this.respondCommand(res, refreshed.fresh ? 200 : 504, { ...refreshed, ...receiptKey });
        return;
      }
      const result = await this.requestClientSemantic({ ...checked, clientOperationId: clientHeader });
      if (result.operation_id) {
        const status = this.arbiter.operationStatus(result.operation_id);
        if (clientHeader !== undefined &&
            (status?.client_operation_id !== clientHeader || status.operation !== checked.operation)) {
          this.respondCommand(res, 504, { ...receiptKey, operation: checked.operation,
            operation_id: null, state: 'outcome_unknown', reason: 'operation_mismatch' });
          return;
        }
        if (status) {
          result.diagnostics = status.diagnostics;
          if (status.client_operation_id) result.client_operation_id = status.client_operation_id;
        }
      }
      this.respondCommand(res, this.httpStatusFor(checked, result), { ...result, ...receiptKey });
    });
  }

  httpStatusFor(checked, result) {
    return checked.wait === false && ['sent', 'acknowledged'].includes(result.state)
      ? 202
      : result.state === 'confirmed' ? 200 : result.state === 'outcome_unknown' ? 504 : 409;
  }

  outcomeText(result) {
    const prefix = result.operation === 'stop' ? 'Stop Anova Oven' : 'Anova Oven command';
    return `${prefix}: ${result.state}${result.reason ? ` (${String(result.reason).replaceAll('_', ' ')})` : ''}`;
  }

  startCommandServer() {
    const server = http.createServer((req, res) => this.handleCommandHttp(req, res));
    server.on('clientError', (_error, socket) => socket.destroy());
    server.listen(this.commandPort, this.commandBind, () => {
      log('INFO', `command endpoint listening on private interface port ${this.commandPort}`);
    });
    this.commandServer = server;
  }

  async putState(entityKey, payload, serialized) {
    const body = JSON.stringify(payload);
    const response = await fetch(`${this.hassUrl}/api/states/${ENTITY_IDS[entityKey]}`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${this.hassToken}`,
        'Content-Type': 'application/json',
      },
      body,
      signal: AbortSignal.timeout(HTTP_TIMEOUT_MS),
    });
    if (!response.ok) {
      throw new Error(`HA REST ${response.status} for ${ENTITY_IDS[entityKey]}`);
    }
    // Drain and discard: nothing from HA is retained.
    await response.arrayBuffer();
    this.published.set(entityKey, serialized);
    this.publishedAt.set(entityKey, Date.now());
  }

  // Entity payloads for the retained sample, shared by the publish pass and the
  // explicit refresh so both write the same document.
  buildPayloads(nowIso) {
    const payloads = this.available && this.latest
      ? normalize(this.latest, this.lastSeenIso || nowIso, true)
      : unavailablePayloads(nowIso, this.lastSeenIso, this.disconnectReason || 'not connected');
    Object.assign(
      payloads,
      commandPayloads(this, nowIso),
      controlPayloads(this.latest, this.appAuth, this.camera, nowIso),
    );
    // A sample kept past its 120 s promise (quiet cold-idle listening) stays
    // published as the last observation but is never reported as fresh.
    if (this.available && this.latest && !this.dataFresh()) {
      this.dataFreshStale = true; // latched until a strictly newer sample
      payloads.data_fresh.state = 'off';
    }
    return payloads;
  }

  // One bounded publish pass over exactly seven entities. Never queues work:
  // a request arriving mid-pass just sets a single "pending" flag.
  async publishNow(force) {
    if (this.publishing) {
      this.pending = true;
      return;
    }
    this.publishing = true;
    try {
      const nowIso = new Date().toISOString();
      const payloads = this.buildPayloads(nowIso);
      // Local status is snapshotted and written HERE, synchronously, from the
      // exact sample these payloads were built from. The awaited Home Assistant
      // writes below can be overtaken by newer frames; writing afterwards would
      // pair this pass's entity states with a later sample's timestamps.
      this.publishCount += 1;
      this.writeStatusFile(payloads);
      // Home Assistant is optional. Without it the status file written above is
      // the whole published surface.
      if (!this.hassUrl || !this.hassToken) {
        this.lastPublishMs = Date.now();
        return;
      }
      let changed = 0;
      let failed = 0;
      for (const key of Object.keys(ENTITY_IDS)) {
        const body = payloads[key];
        // Compare on material content only: last_seen alone ticking is not a
        // reason to rewrite six entities. Connectivity is the liveness beacon and
        // is refreshed every pass so freshness is observable from Home Assistant.
        const material = materialOf(body);
        if (key === 'element_power') {
          material.attributes.device_updated = body.attributes?.device_updated;
        }
        const serialized = `${key}:${JSON.stringify(material)}`;
        const stale = Date.now() - (this.publishedAt.get(key) || 0) > HEARTBEAT_MS;
        const beacon = key === 'connectivity';
        if (!force && !beacon && !stale && this.published.get(key) === serialized) continue;
        try {
          await this.putState(key, body, serialized);
          changed += 1;
        } catch (error) {
          failed += 1;
          this.published.delete(key);
          log('WARN', `publish failed: ${scrub(error)}`);
        }
      }
      this.lastPublishMs = Date.now();
      if (changed || failed) {
        log('INFO', `published entities updated=${changed} failed=${failed} available=${this.available}`);
      }
    } finally {
      this.publishing = false;
      if (this.pending) {
        this.pending = false;
        this.schedulePublish();
      }
    }
  }

  // Coalescing scheduler: at most one timer, at most one in-flight pass.
  schedulePublish(force) {
    if (this.stopping) return;
    if (force) {
      this.forceNext = true;
    }
    if (this.publishTimer) return;
    const wait = Math.max(0, PUBLISH_MIN_INTERVAL_MS - (Date.now() - this.lastPublishMs));
    this.publishTimer = setTimeout(() => {
      this.publishTimer = null;
      const forceNow = this.forceNext === true;
      this.forceNext = false;
      this.publishNow(forceNow).catch((error) => log('WARN', `publish pass error: ${scrub(error)}`));
    }, wait);
    if (this.publishTimer.unref) this.publishTimer.unref();
  }

  // Sanitized status document: normalized entity states, the latest command,
  // and a bounded per-operation history so a caller can read back its OWN
  // operation by id rather than whichever command happened last.
  statusSummary(payloads) {
    const latestStatus = this.latestCommand ? this.arbiter.operationStatus(this.latestCommand.operationId) : null;
    return {
      updated: new Date().toISOString(),
      available: this.available,
      last_seen: this.lastSeenIso,
      // Device time of the exact sample `entities` was built from, and when
      // its freshness lapses. Null when no sample is published / not fresh.
      device_updated: this.deviceUpdated(),
      data_fresh_until: this.dataFreshUntil(),
      state_frames: this.stateCount,
      publish_passes: this.publishCount,
      pid: process.pid,
      telemetry_conflict: this.telemetryConflict.active,
      telemetry_conflict_paths: this.reducer.snapshot().conflict_paths,
      // Diagnostic evidence that survives the next accepted frame: bounded
      // history of static paths plus source pair, and the owner's recovery
      // budget latch. No values, identifiers, digests or raw keys.
      telemetry_conflict_count: this.reducer.snapshot().conflict_count,
      telemetry_conflict_history: this.reducer.snapshot().conflict_history,
      telemetry_conflict_recovery: this.telemetryConflictRecoverySummary(),
      // Same-timestamp frames differing only in root systemInfo connection
      // metadata: counted as transport liveness, never as device conflict.
      telemetry_metadata_only: this.reducer.snapshot().metadata_only,
      latest_command: this.latestCommand ? {
        operation: this.latestCommand.operation,
        operation_id: this.latestCommand.operationId,
        client_operation_id: latestStatus ? latestStatus.client_operation_id : null,
        state: this.latestCommand.state,
        reason: this.latestCommand.reason,
        started_at: this.latestCommand.startedAt,
        finished_at: this.latestCommand.finishedAt,
        diagnostics: latestStatus ? latestStatus.diagnostics : null,
        evidence: latestStatus ? latestStatus.evidence : null,
      } : null,
      operations: this.arbiter.recentOperations(),
      refresh: { ...this.refreshStats },
      // Same sample as `entities`, in the words of the oven's own display.
      readout: this.available ? readout(this.latest) : null,
      entities: Object.fromEntries(
        Object.keys(ENTITY_IDS).map((key) => [ENTITY_IDS[key], payloads[key] ? payloads[key].state : null]),
      ),
    };
  }

  // The status document from the state held right now, outside the publish schedule.
  writeStatusNow() {
    try {
      this.writeStatusFile(this.buildPayloads(new Date().toISOString()));
    } catch (error) {
      log('WARN', `status file write failed: ${scrub(error)}`);
    }
  }

  writeStatusFile(payloads) {
    try {
      fs.mkdirSync(STATE_DIR, { recursive: true, mode: 0o700 });
      const summary = this.statusSummary(payloads);
      const tmp = path.join(STATE_DIR, `.status.${process.pid}.tmp`);
      fs.writeFileSync(tmp, `${JSON.stringify(summary, null, 2)}\n`, { mode: 0o600 });
      fs.renameSync(tmp, path.join(STATE_DIR, 'status.json'));
    } catch (error) {
      log('WARN', `status file write failed: ${scrub(error)}`);
    }
  }

  setUnavailable(reason) {
    this.disconnectReason = reason;
    if (this.pendingStop) this.finishStop('outcome_unknown', 'transport_disconnected');
    if (this.available) {
      this.available = false;
      log('INFO', `oven telemetry unavailable: ${reason}`);
    }
    this.latest = null;
    this.schedulePublish(true);
  }

  handleFrame(data, source = 'pat') {
    let frame;
    try {
      frame = JSON.parse(typeof data === 'string' ? data : String(data));
    } catch {
      return;
    }
    if (!frame || typeof frame !== 'object') return;
    if (frame.command === RESPONSE) {
      if (source === 'app' && this.cameraPending && frame.requestId === this.cameraPending.requestId) {
        const pending = this.cameraPending;
        this.cameraPending = null;
        clearTimeout(pending.timer);
        const response = protocol.responseStatus(frame);
        if (response.ok) pending.resolve(frame);
        else pending.reject(new Error('camera_command_rejected'));
      }
      const responseResult = this.arbiter.acceptResponse(source, frame);
      if (
        source === 'app' &&
        responseResult &&
        responseResult.operation_id === frame.requestId &&
        responseResult.state === 'acknowledged' &&
        responseResult.reason === 'provider_response_ok'
      ) {
        log('INFO', `app transport acknowledged operation=${responseResult.operation}`);
      }
      this.finishSemanticFromArbiter();
      if (!this.pendingStop || frame.requestId !== this.pendingStop.requestId) return;
      const status = frame.status ?? pick(frame, ['payload', 'status']);
      if (status === 'ok' || status === 'success') {
        this.setCommandState('acknowledged', 'provider_response_ok');
      } else {
        this.finishStop('rejected', 'provider_denied');
      }
      return;
    }
    if (frame.command === EVENT_WIFI_LIST) {
      const found = findOvenV2CookerId(frame);
      if (found && found !== this.cookerId) {
        this.cookerId = found;
        this.arbiter.setIdentity(found);
        log('INFO', `discovered ${OVEN_TYPE_V2} device (id withheld)`);
      }
      return;
    }
    if (frame.command !== EVENT_STATE) return;
    const state = extractOvenState(frame, this.cookerId);
    if (!state) return;
    const reduced = this.reducer.accept(source, state);
    if (reduced.liveness) {
      // Any valid identified frame - accepted, duplicate or stale - proves this
      // transport delivers. Device freshness (lastStateMs) is tracked separately.
      if (source === 'app') this.appLastProgressMs = this.appLastFrameMs = Date.now();
      else this.patLastProgressMs = this.patLastFrameMs = Date.now();
    }
    if (reduced.status === 'telemetry_conflict') {
      this.latchTelemetryConflict(deviceTimestampMs(pick(state, ['updatedTimestamp'])));
      return;
    }
    // `metadata_only`, `duplicate` and `stale` stop here: transport liveness was
    // credited above, but nothing below (device freshness, STOP/operation
    // settlement, conflict recovery and its budget) may run without a strictly
    // newer accepted device state.
    if (reduced.status !== 'accepted') return;
    const deviceTimestamp = pick(state, ['updatedTimestamp']);
    const timestampMs = deviceTimestampMs(deviceTimestamp);
    const acceptedTimestamp = this.acceptDeviceTimestamp(deviceTimestamp);
    if (acceptedTimestamp && this.telemetryConflict.active && coherentDeviceState(state)) {
      this.recoverTelemetryConflict(timestampMs);
    }
    if (this.pendingStop && timestampMs !== null) {
      if (this.pendingStop.confirmationBaselineMs === null) {
        this.pendingStop.confirmationBaselineMs = timestampMs;
      } else if (acceptedTimestamp && currentStopSample(timestampMs, this.pendingStop.dispatchedAtMs, Date.now()) &&
                 stopConfirmed(state, this.pendingStop.confirmationBaselineMs)) {
        this.finishStop('confirmed', 'fresh_idle_zero_power');
      }
    }
    if (!acceptedTimestamp) return;
    this.lastDeviceAdvanceMs = Date.now();
    this.temperatureGlitchesHeld += holdTemperatureGlitch(state, this.temperatureMemory, Date.now());
    this.latest = state; // replace, never accumulate
    {
      const unit = pick(state, ['state', 'temperatureUnit']);
      if (unit === 'F' || unit === 'C') this.lastTemperatureUnit = unit;
    }
    this.arbiter.acceptState(state);
    this.finishSemanticFromArbiter();
    this.stateCount += 1;
    this.lastSeenIso = new Date().toISOString();
    this.lastStateMs = Date.now();
    this.lastProgressMs = this.lastStateMs;
    this.dataFreshStale = false; // only a strictly newer identified sample renews evidence
    if (source === 'app') this.appLastProgressMs = this.appLastFrameMs = this.lastStateMs;
    else this.patLastProgressMs = this.patLastFrameMs = this.lastStateMs;
    if (!this.available) {
      this.available = true;
      log('INFO', 'oven telemetry available (valid oven_v2 state)');
    }
    this.attempt = 0; // reset backoff only on a valid oven state
    // Judged once, at receipt, against this exact sample: a reading whose
    // device time is already outside the window (or implausibly ahead) is
    // published as not fresh and stays that way.
    if (!this.dataFresh(this.lastStateMs)) this.dataFreshStale = true;
    this.schedulePublish();
  }

  // Read-only view of the recovery budget latch for status: how much of the
  // per-window budget is spent and whether a recovery was refused for it.
  telemetryConflictRecoverySummary() {
    const conflict = this.telemetryConflict;
    const now = Date.now();
    return {
      recoveries: conflict.recoveries,
      window_used: conflict.recoveryTimes.filter((at) => now - at < TELEMETRY_CONFLICT_RECOVERY_WINDOW_MS).length,
      limit: TELEMETRY_CONFLICT_RECOVERY_LIMIT,
      window_ms: TELEMETRY_CONFLICT_RECOVERY_WINDOW_MS,
      exhausted: conflict.exhausted,
    };
  }

  latchTelemetryConflict(timestampMs) {
    const conflict = this.telemetryConflict;
    if (!conflict.active) {
      conflict.active = true;
      conflict.credential = this.appAuth.state === 'telemetry_conflict' ? conflict.credential : this.appAuth;
      const paths = this.reducer.snapshot().conflict_paths.join(',');
      log('WARN', `telemetry conflict: app control fails closed until strictly newer coherent state paths=[${paths}]`);
    }
    conflict.timestampMs = timestampMs;
    this.appAuthEpoch += 1;
    this.appAuth = { ...this.appAuth, state: 'telemetry_conflict' };
    this.arbiter.setAppAuth(this.appAuth);
    if (this.appRefreshTimer) clearTimeout(this.appRefreshTimer);
    this.appRefreshTimer = null;
    if (this.appReconnectTimer) clearTimeout(this.appReconnectTimer);
    this.appReconnectTimer = null;
    if (this.appConnectSettlement) this.appConnectSettlement(false);
    this.appWs = null;
    this.appOwner.replace(null);
    this.arbiter.setTransport('app', null);
    this.schedulePublish(true);
  }

  // Bounded, epoch-safe recovery: strictly newer accepted telemetry restores
  // the retained credential state and hands reconnection to the existing owner
  // (scheduleAppReconnect -> refreshAppAuth -> connectApp). Readiness stays
  // fail-closed until that socket actually opens under the new epoch, and the
  // arbiter's unknown-effect inhibition is untouched. Repeated conflicts stay
  // latched once the recovery budget for the window is spent.
  recoverTelemetryConflict(timestampMs) {
    const conflict = this.telemetryConflict;
    if (!conflict.active || timestampMs === null) return false;
    if (conflict.timestampMs !== null && timestampMs <= conflict.timestampMs) return false;
    const now = Date.now();
    conflict.recoveryTimes = conflict.recoveryTimes.filter((at) => now - at < TELEMETRY_CONFLICT_RECOVERY_WINDOW_MS);
    if (conflict.recoveryTimes.length >= TELEMETRY_CONFLICT_RECOVERY_LIMIT) {
      if (!conflict.exhausted) {
        conflict.exhausted = true; // latch is visible in status until a recovery succeeds
        this.schedulePublish(true);
      }
      log('WARN', 'telemetry conflict recovery budget exhausted; staying fail-closed');
      return false;
    }
    conflict.recoveryTimes.push(now);
    conflict.recoveries += 1;
    conflict.exhausted = false;
    conflict.active = false;
    conflict.timestampMs = null;
    this.appAuthEpoch += 1; // anything captured before recovery is discarded
    const credential = conflict.credential || { state: 'unavailable', expiresAt: 0, generation: null };
    conflict.credential = null;
    this.appAuth = credential.state === 'telemetry_conflict' ? { ...credential, state: 'unavailable' } : { ...credential };
    this.arbiter.setAppAuth(this.appAuth);
    log('INFO', `telemetry conflict cleared by newer coherent state (recovery ${conflict.recoveries})`);
    this.scheduleAppReconnect();
    this.schedulePublish(true);
    return true;
  }

  scheduleAppReconnect(delayMs = 5_000) {
    if (this.stopping || this.appAuth.state === 'telemetry_conflict' || this.appReconnectTimer) return;
    // Capture the epoch at scheduling time: a conflict (or its recovery) that
    // lands while this timer is pending must make it a no-op.
    const scheduledEpoch = this.appAuthEpoch;
    this.appReconnectTimer = setTimeout(() => {
      this.appReconnectTimer = null;
      if (this.stopping || this.appAuth.state === 'telemetry_conflict' || this.appAuthEpoch !== scheduledEpoch) return;
      if (this.appRefreshPromise) {
        // Joining a pre-conflict exchange cannot reconnect: its epoch is stale.
        // Keep recovery owned by this scheduler after single-flight settlement,
        // and discard the deferred request if another conflict or stop intervenes.
        this.appRefreshPromise.finally(() => {
          if (this.stopping || this.appAuthEpoch !== scheduledEpoch || this.appWs) return;
          this.scheduleAppReconnect();
        }).catch(() => {});
        return;
      }
      const now = Math.floor(Date.now() / 1000);
      if (this.appToken && this.appAuth.expiresAt - now >= 120) this.refreshAppAuth(this.appToken).catch(() => {});
      else this.refreshAppAuth().catch(() => {});
    }, delayMs);
    if (this.appReconnectTimer.unref) this.appReconnectTimer.unref();
  }

  // The single-flight boundary for app authentication. Every entry point -
  // startup, app reconnect, the refresh-before-expiry timer, the failure retry
  // timer and a command waiting out an auth gap - goes through here, so exactly
  // one refresh-token exchange is ever in flight and exactly one writer settles
  // the resulting auth state, id token, app socket and refresh timer. Two
  // concurrent refreshes could otherwise orphan a timer, leave the socket and
  // the token written by different exchanges, or let a loser's invalid_grant
  // declare reauthentication_required over a winner's fresh credential.
  refreshAppAuth(reconnectToken = null) {
    if (this.appRefreshPromise) return this.appRefreshPromise;
    if (!reconnectToken && this.appReconnectTimer) clearTimeout(this.appReconnectTimer);
    if (!reconnectToken) this.appReconnectTimer = null;
    // Capture the epoch now, not inside the queued step: a conflict (and its
    // recovery) can land between queueing and running, and the queued exchange
    // must then be a no-op rather than a competing credential exchange.
    const queuedEpoch = this.appAuthEpoch;
    const tracked = Promise.resolve()
      .then(() => {
        if (this.appAuthEpoch !== queuedEpoch || this.appAuth.state === 'telemetry_conflict') return false;
        return reconnectToken ? this.connectApp(reconnectToken) : this.performAppAuthRefresh();
      })
      .then((ready) => {
        // (3) Reconnecting on a retained token restores the renewal lifecycle
        // the conflict cancelled; nothing else re-arms it on that path.
        if (reconnectToken && ready === true) this.armProactiveRefresh(queuedEpoch);
        return ready;
      })
      .finally(() => {
        if (this.appRefreshPromise === tracked) this.appRefreshPromise = null;
      });
    this.appRefreshPromise = tracked;
    return tracked;
  }

  armProactiveRefresh(epoch) {
    if (this.stopping || this.appRefreshTimer || this.appAuthEpoch !== epoch) return;
    if (this.appAuth.state !== 'app' || !this.appToken) return;
    const refreshSeconds = Math.max(1, this.appAuth.expiresAt - Math.floor(Date.now() / 1000) - 5 * 60);
    this.appRefreshTimer = setTimeout(() => this.refreshAppAuth().catch(() => {}), refreshSeconds * 1000);
    if (this.appRefreshTimer.unref) this.appRefreshTimer.unref();
  }

  async performAppAuthRefresh() {
    if (!this.refreshFile || this.stopping || this.appAuth.state === 'telemetry_conflict') return;
    const refreshEpoch = this.appAuthEpoch;
    if (this.appRefreshTimer) clearTimeout(this.appRefreshTimer);
    this.appRefreshTimer = null;
    try {
      const token = await refreshCredential(this.refreshFile);
      if (this.appAuthEpoch !== refreshEpoch || this.appAuth.state === 'telemetry_conflict') return;
      this.appToken = token.idToken;
      this.appAuth = { state: 'app', expiresAt: token.expiresAt, generation: token.generation };
      this.arbiter.setAppAuth(this.appAuth);
      await this.connectApp(token.idToken);
      if (this.appAuthEpoch !== refreshEpoch || this.appAuth.state === 'telemetry_conflict') return;
      const refreshSeconds = Math.max(1, token.expiresAt - Math.floor(Date.now() / 1000) - 5 * 60);
      this.appRefreshTimer = setTimeout(() => this.refreshAppAuth().catch(() => {}), refreshSeconds * 1000);
      if (this.appRefreshTimer.unref) this.appRefreshTimer.unref();
      log('INFO', `app authentication available generation=${token.generation}`);
    } catch (error) {
      if (this.appAuthEpoch !== refreshEpoch || this.appAuth.state === 'telemetry_conflict') return;
      const code = error && error.code ? error.code : 'refresh_unavailable';
      const now = Math.floor(Date.now() / 1000);
      if (code === 'refresh_invalid_grant') {
        this.appAuth = { state: 'reauthentication_required', expiresAt: 0, generation: this.appAuth.generation };
        this.appToken = null;
        this.appWs = null;
        this.appOwner.close();
      } else if (!this.appToken || this.appAuth.expiresAt - now < 120) {
        this.appAuth = { state: code === 'clock_invalid' ? 'clock_invalid' : 'refresh_unavailable', expiresAt: 0, generation: this.appAuth.generation };
        this.appWs = null;
        this.appOwner.close();
      }
      this.arbiter.setAppAuth(this.appAuth);
      log('WARN', `app authentication unavailable reason=${code}`);
      this.appRefreshTimer = setTimeout(() => this.refreshAppAuth().catch(() => {}), 30_000);
      if (this.appRefreshTimer.unref) this.appRefreshTimer.unref();
    }
    this.schedulePublish(true);
  }

  connectApp(idToken) {
    if (this.stopping || !idToken || this.appAuth.state === 'telemetry_conflict') return Promise.resolve(false);
    if (this.appConnectSettlement) this.appConnectSettlement(false);
    const connectionEpoch = this.appAuthEpoch;
    let ws;
    try {
      ws = new WebSocket(this.appSocketUrl(idToken), [WS_SUBPROTOCOL]);
    } catch {
      this.scheduleAppReconnect();
      return Promise.resolve(false);
    }
    return new Promise((resolve) => {
      let settled = false;
      const settle = (ready) => {
        if (settled) return;
        settled = true;
        if (this.appConnectSettlement === settle) this.appConnectSettlement = null;
        resolve(ready);
      };
      this.appConnectSettlement = settle;
      this.appWs = ws;
      this.appOwner.replace(ws);
      this.appLastProgressMs = Date.now();
      this.appLastFrameMs = 0; // a new socket has delivered nothing yet
      ws.onopen = () => {
        if (
          this.appWs !== ws || this.appOwner.current() !== ws ||
          this.appAuthEpoch !== connectionEpoch || this.appAuth.state !== 'app'
        ) {
          settle(false);
          return;
        }
        if (this.appReconnectTimer) clearTimeout(this.appReconnectTimer);
        this.appReconnectTimer = null;
        this.appLastProgressMs = Date.now();
        this.arbiter.setTransport('app', ws);
        log('INFO', 'app websocket connected to Anova cloud');
        this.schedulePublish(true);
        settle(true);
      };
      ws.onmessage = (event) => {
        if (this.appWs === ws && this.appOwner.current() === ws) this.handleFrame(event.data, 'app');
      };
      ws.onerror = () => {};
      ws.onclose = () => {
        settle(false);
        if (this.appWs !== ws || this.appOwner.current() !== ws) return;
        this.appWs = null;
        this.appOwner.replace(null);
        this.arbiter.setTransport('app', null);
        this.arbiter.transportClosed('app');
        this.finishSemanticFromArbiter();
        this.scheduleAppReconnect();
        this.schedulePublish(true);
      };
    });
  }

  sendCameraCommand(command) {
    if (!['CMD_APO_START_LIVE_STREAM', 'CMD_APO_STOP_LIVE_STREAM'].includes(command)) {
      return Promise.reject(new Error('camera_command_invalid'));
    }
    if (
      this.pendingSemantic || this.cameraPending || !this.cookerId ||
      !this.appWs || this.appWs.readyState !== 1 || this.appAuth.state !== 'app'
    ) {
      return Promise.reject(new Error('camera_unavailable'));
    }
    const requestId = this.uuid();
    const frame = { command, requestId, payload: { id: this.cookerId, type: command } };
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        if (this.cameraPending && this.cameraPending.requestId === requestId) this.cameraPending = null;
        reject(new Error('camera_command_timeout'));
      }, 12_000);
      this.cameraPending = { requestId, resolve, reject, timer };
      try {
        this.appWs.send(JSON.stringify(frame));
      } catch {
        clearTimeout(timer);
        this.cameraPending = null;
        reject(new Error('camera_send_failed'));
      }
    });
  }

  cameraManager() {
    if (!this.camera) {
      this.camera = new CameraManager({
        sendCommand: (command) => this.sendCameraCommand(command),
        cookerId: this.cookerId,
        pythonPath: this.cameraPython,
        workerPath: path.join(__dirname, 'camera_worker.py'),
      });
    }
    return this.camera;
  }

  recycleAppSocket(reason) {
    if (!this.appWs) return;
    if (this.appConnectSettlement) this.appConnectSettlement(false);
    this.appWs = null;
    this.appOwner.replace(null);
    this.arbiter.setTransport('app', null);
    this.arbiter.transportClosed('app');
    this.finishSemanticFromArbiter();
    this.appLastProgressMs = Date.now();
    log('WARN', `recycling app socket: ${reason}`);
    this.scheduleAppReconnect();
  }

  connect() {
    if (this.stopping) return;
    let ws;
    try {
      ws = new WebSocket(this.socketUrl(), [WS_SUBPROTOCOL]);
    } catch (error) {
      log('WARN', `connect failed: ${scrub(error)}`);
      this.scheduleReconnect();
      return;
    }
    this.ws = ws;
    this.arbiter.setTransport('pat', null);
    this.patOwner.replace(ws);
    this.lastProgressMs = Date.now();
    this.patLastProgressMs = this.lastProgressMs;
    this.patLastFrameMs = 0; // a new socket has delivered nothing yet
    let settled = false;
    const firstStateTimer = setTimeout(() => {
      if (this.ws === ws && !this.available) {
        log('WARN', 'no oven state after connect; recycling socket');
        try {
          ws.close();
        } catch {
          /* already closing */
        }
      }
    }, FIRST_STATE_TIMEOUT_MS);
    if (firstStateTimer.unref) firstStateTimer.unref();

    ws.onopen = () => {
      if (this.ws !== ws || this.patOwner.current() !== ws) return;
      this.arbiter.setTransport('pat', ws);
      this.beginTimestampEpoch();
      this.lastProgressMs = Date.now();
      this.patLastProgressMs = this.lastProgressMs;
      log('INFO', 'websocket connected to Anova cloud');
    };
    ws.onmessage = (event) => {
      if (this.ws === ws && this.patOwner.current() === ws) this.handleFrame(event.data, 'pat');
    };
    ws.onerror = (event) => {
      log('WARN', `websocket error: ${scrub(event && event.message ? event.message : 'error')}`);
    };
    ws.onclose = (event) => {
      clearTimeout(firstStateTimer);
      if (settled) return;
      settled = true;
      if (this.ws !== ws || this.patOwner.current() !== ws) return;
      this.ws = null;
      this.arbiter.setTransport('pat', null);
      this.patOwner.replace(null);
      log('INFO', `websocket closed code=${event && event.code}`);
      if (!this.appWs || this.appWs.readyState !== 1) this.setUnavailable('websocket closed');
      this.scheduleReconnect();
    };
  }

  // Delay seam: attempts are unbounded, the wait between them is capped at
  // BACKOFF_CAP_MS. Overridden by the offline reconnect selftest so retry
  // behaviour can be proved without waiting a minute per attempt.
  reconnectDelayMs() {
    return computeBackoffDelay(this.attempt, Math.random());
  }

  scheduleReconnect() {
    if (this.stopping) return;
    if (this.reconnectTimer) return; // never two, and the supervisor guarantees never zero
    const delay = this.reconnectDelayMs();
    this.attempt += 1;
    log('INFO', `reconnecting in ${delay}ms (attempt ${this.attempt})`);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, delay);
    if (this.reconnectTimer.unref) this.reconnectTimer.unref();
  }

  // Throws away a socket and guarantees a reconnect is scheduled, WITHOUT asking
  // the socket's permission.
  //
  // This is the 2026-08-13 outage. A network flap left the TCP connection half
  // open: readyState stayed OPEN, no frames ever arrived, and `onclose` never
  // fired - so scheduleReconnect, which only ran from onclose, was never reached.
  // The supervisor could not help either, because its staleness branch was gated
  // on `this.available`, which had already gone false. The process sat there for
  // nine days publishing available=false every 60 s, and `Restart=on-failure`
  // never fired because nothing failed. Recovery can never depend on a dead
  // socket announcing its own death.
  forceReconnect(reason) {
    this.ws = null;
    this.arbiter.setTransport('pat', null);
    this.patOwner.close();
    this.forcedReconnects += 1;
    log('WARN', `forcing reconnect: ${reason}`);
    this.setUnavailable(reason);
    this.lastProgressMs = Date.now();
    this.patLastProgressMs = this.lastProgressMs;
    this.scheduleReconnect();
  }

  // Per-lane PAT recycle: throw away this lane's socket and schedule its
  // backed-off reconnect WITHOUT expiring the device snapshot or availability.
  // Used only when the app lane is actually delivering frames, so this one
  // transport failed on its own. A legacy STOP still pending on the discarded
  // socket settles exactly as it does on any other forced PAT teardown.
  recyclePatSocket(reason) {
    this.ws = null;
    this.arbiter.setTransport('pat', null);
    this.patOwner.close();
    this.forcedReconnects += 1;
    log('WARN', `forcing reconnect: ${reason}`);
    if (this.pendingStop) this.finishStop('outcome_unknown', 'transport_disconnected');
    this.lastProgressMs = Date.now();
    this.patLastProgressMs = this.lastProgressMs;
    this.scheduleReconnect();
  }

  // Sibling-lane delivery: the OTHER lane is open and its current socket
  // delivered a valid identified frame within the strict window. A socket that
  // merely opened (or was just recycled) proves nothing about the device.
  siblingDelivering(lane, now) {
    const socket = lane === 'pat' ? this.appWs : this.ws;
    const frameMs = lane === 'pat' ? this.appLastFrameMs : this.patLastFrameMs;
    return Boolean(socket && socket.readyState === 1 && frameMs > 0 &&
      now - frameMs >= 0 && now - frameMs <= STATE_STALE_MS);
  }

  // Nine days of silence produced no log line louder than INFO. A long outage now
  // says so at ERROR, on a fixed cadence, so the journal shows it plainly.
  alertIfTelemetryDown(now) {
    if (this.available) return;
    const downMs = now - (this.lastStateMs || this.startedMs);
    if (downMs <= OUTAGE_ALERT_MS) return;
    if (now - this.lastOutageAlertMs <= OUTAGE_ALERT_MS) return;
    this.lastOutageAlertMs = now;
    log(
      'ERROR',
      `no oven telemetry for ${Math.round(downMs / 60000)} minutes; ` +
        `still retrying (attempt ${this.attempt}, forced ${this.forcedReconnects})`,
    );
  }

  // Runs unconditionally, whatever `available` says. Every path out of here either
  // has a live socket or a scheduled reconnect; there is no third state to wedge in.
  superviseOnce() {
    if (this.stopping) return;
    const now = Date.now();
    // Three separate clocks. Listening: each lane's own quiet time against the
    // lane deadline (120 s, or 300 s for quiet cold idle with nothing pending).
    // Evidence: age of the last strictly newer identified sample (lastStateMs),
    // never reset by a socket opening or a duplicate frame. Command freshness:
    // COMMAND_FRESH_MS in sampleFreshness(), untouched by anything here.
    const deadline = this.laneDeadlineMs();
    if (this.ws && now - this.patLastProgressMs > deadline && this.siblingDelivering('pat', now)) {
      // One silent lane while the sibling delivers: recycle it, keep evidence.
      this.recyclePatSocket('no PAT frames within staleness window while app lane delivers');
      return;
    }
    if (this.appWs && now - this.appLastProgressMs > deadline && this.siblingDelivering('app', now)) {
      this.recycleAppSocket('no app frames within staleness window while PAT lane delivers');
    } else if (this.appWs && now - this.appLastProgressMs > deadline) {
      this.recycleAppSocket('no app state within staleness window');
    }
    if (this.ws && now - this.patLastProgressMs > deadline) {
      // True loss: evidence expires and the reconnect backs off as before.
      this.forceReconnect('no oven state within staleness window');
      return;
    }
    if (this.available && now - this.lastStateMs > deadline) {
      // Transports are alive (duplicates keep arriving) but the device
      // timestamp is not advancing: telemetry is stale, the sockets are not.
      this.setUnavailable('device timestamp not advancing');
    } else if (this.available && this.latest && !this.dataFreshStale && !this.dataFresh(now)) {
      // Still listening (quiet cold idle), but the 120 s data_fresh promise
      // has lapsed on device time or receipt time: latch it and publish that
      // now rather than at the next heartbeat.
      this.dataFreshStale = true;
      this.schedulePublish();
    }
    if (!this.ws && !this.reconnectTimer) {
      log('WARN', 'no socket and no reconnect pending; scheduling one');
      this.scheduleReconnect();
      return;
    }
    this.alertIfTelemetryDown(now);
    if (now - this.lastPublishMs > HEARTBEAT_MS) {
      this.schedulePublish(true); // refresh last_seen / availability
    }
  }

  startSupervision() {
    this.supervisor = setInterval(() => this.superviseOnce(), SUPERVISION_INTERVAL_MS);
  }

  async stop(signal) {
    if (this.stopping) return;
    this.stopping = true;
    if (this.appConnectSettlement) this.appConnectSettlement(false);
    log('INFO', `received ${signal}; shutting down`);
    if (this.publishTimer) clearTimeout(this.publishTimer);
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    if (this.appRefreshTimer) clearTimeout(this.appRefreshTimer);
    if (this.appReconnectTimer) clearTimeout(this.appReconnectTimer);
    if (this.supervisor) clearInterval(this.supervisor);
    if (this.commandServer) this.commandServer.close();
    if (this.pendingStop) this.finishStop('outcome_unknown', 'bridge_stopping');
    if (this.pendingSemantic) {
      const record = this.arbiter.result;
      if (record) {
        record.state = 'outcome_unknown';
        record.reason = 'bridge_stopping';
      }
      this.finishSemanticFromArbiter();
    }
    if (this.camera) await this.camera.close('bridge_stopping');
    this.ws = null;
    this.appWs = null;
    this.arbiter.setTransport('pat', null);
    this.arbiter.setTransport('app', null);
    this.patOwner.close();
    this.appOwner.close();
    this.stopping = false; // allow the final availability publish
    this.available = false;
    this.latest = null;
    this.disconnectReason = `bridge stopped (${signal})`;
    try {
      await this.publishNow(true);
    } catch (error) {
      log('WARN', `final publish failed: ${scrub(error)}`);
    }
    this.stopping = true;
    log('INFO', 'shutdown complete');
    process.exit(0);
  }

  start() {
    log('INFO', `starting anova-oven-bridge pid=${process.pid} host=${os.hostname()}`);
    this.startSupervision();
    this.startCommandServer();
    this.schedulePublish(true);
    this.connect();
    this.refreshAppAuth().catch(() => {});
  }
}

function main(argv) {
  if (argv.includes('--selftest')) {
    const nowIndex = argv.indexOf('--now');
    const nowIso = nowIndex >= 0 && argv[nowIndex + 1] ? argv[nowIndex + 1] : '1970-01-01T00:00:00.000Z';
    return runSelftest(nowIso);
  }
  if (argv.includes('--reconnect-selftest')) {
    runReconnectSelftest()
      .then((code) => process.exit(code))
      .catch((error) => {
        process.stderr.write(`${(error && error.stack) || error}\n`);
        process.exit(1);
      });
    return null;
  }
  if (argv.includes('--command-selftest')) {
    runCommandSelftest()
      .then((code) => process.exit(code))
      .catch((error) => {
        process.stderr.write(`${(error && error.stack) || error}\n`);
        process.exit(1);
      });
    return null;
  }
  // Home Assistant (HASS_URL, HASS_TOKEN, ANOVA_BRIDGE_HA_SOURCE) and the camera
  // worker (ANOVA_CAMERA_PYTHON) are optional.
  const missing = [
    'ANOVA_PAT',
    'ANOVA_BRIDGE_HTTP_BIND',
    'ANOVA_BRIDGE_COMMAND_TOKEN',
    'ANOVA_APP_REFRESH_TOKEN_FILE',
  ].filter((name) => !process.env[name]);
  if (Boolean(process.env.HASS_URL) !== Boolean(process.env.HASS_TOKEN)) {
    missing.push('HASS_URL and HASS_TOKEN (set both or neither)');
  }
  if (missing.length) {
    log('ERROR', `missing required environment: ${missing.join(',')}`);
    return 2;
  }
  const bridge = new Bridge(process.env);
  for (const signal of ['SIGTERM', 'SIGINT', 'SIGHUP']) {
    process.on(signal, () => {
      bridge.stop(signal).catch(() => process.exit(0));
    });
  }
  bridge.start();
  return null; // long-running
}

if (require.main === module) {
  const code = main(process.argv.slice(2));
  if (code !== null) process.exit(code);
}

module.exports = {
  readout,
  holdTemperatureGlitch,
  main,
  Bridge,
  ENTITY_IDS,
  computeBackoffDelay,
  extractOvenState,
  findOvenV2CookerId,
  normalize,
  buildStopFrame,
  coherentDeviceState,
  stopConfirmed,
  validateSemanticRequest,
};
