'use strict';

const crypto = require('node:crypto');
const { catalog, compileCook, compilePreset, stopStage } = require('./presets.js');
const {
  buildAdvance, buildReplace, buildSetLamp, buildSetTemperature, OPERATION_DEADLINES,
} = require('./protocol.js');

const HISTORY_LIMIT = 16;
// Device-side command evidence. Every oven_v2 state lists, most recent first,
// the requestIds of the last ten commands the oven itself processed
// (state.processedCommandIds; measured live 2026-12-05). The oven does not
// de-duplicate ids, so a command is never resent to learn its fate: its id is
// looked up here instead.
const LATER_COMMAND_LIMIT = 16; // other commands this controller sent, newest last
// A later command proves an earlier one was skipped only while the earlier one
// could not have scrolled out of the ten-entry list behind it.
const PROCESSED_PROOF_DEPTH = 5;
const MISMATCH_PATH_LIMIT = 8;
const MISMATCH_HISTORY_LIMIT = 4;
const LATE_RECONCILE_WINDOW_MS = OPERATION_DEADLINES.late_reconcile_window_ms;

// Provider status vocabulary this bridge is willing to name. Anything else is
// reported as `unrecognized`, never echoed: a provider string is not evidence
// of rejection until it is a recognized, explicit rejection.
const PROVIDER_OK = Object.freeze(['ok', 'success']);
const PROVIDER_REJECTIONS = Object.freeze(['error', 'unauthorized', 'rejected', 'denied', 'failed', 'forbidden', 'invalid']);
const PROVIDER_ERROR_CODES = Object.freeze([
  'unauthorized', 'forbidden', 'invalid', 'not_found', 'busy', 'timeout', 'unsupported', 'conflict', 'offline',
]);

// Static schema tokens that may appear in a mismatch path. Anything else -
// a stage id, a cook id, a provider-invented key - is reported as `?`.
const PATH_TOKENS = new Set([
  'state', 'mode', 'cook', 'cookId', 'activeStageId', 'activeStageIndex', 'activeStageMode', 'stages',
  'id', 'title', 'do', 'exit', 'entry', 'type', 'fan', 'speed', 'heatingElements', 'top', 'bottom', 'rear',
  'on', 'exhaustVent', 'temperatureBulbs', 'dry', 'wet', 'setpoint', 'celsius', 'steamGenerators',
  'relativeHumidity', 'steamPercentage', 'temperatureProbe', 'timer', 'initial', 'conditions', 'and', 'or',
  'nodes', 'current', 'connected', 'rackPosition', 'description',
]);

// Static telemetry schema tokens the bridge normalizer already reads from
// oven_v2 state (main.js `normalize`, coherence and STOP evidence). Used only
// to NAME same-timestamp telemetry conflict paths; command matching keeps the
// narrower PATH_TOKENS above. Still an allowlist: an unlisted key is `?`.
const TELEMETRY_PATH_TOKENS = new Set([
  ...PATH_TOKENS,
  'updatedTimestamp', 'systemInfo', 'online', 'firmwareVersion', 'hardwareVersion',
  'lastConnectedTimestamp', 'lastDisconnectedTimestamp', 'temperatureUnit', 'cavityOverheated',
  'stageTransitionPending', 'stageTransitionPendingUserAction', 'watts', 'failed', 'door', 'closed',
  'displayBoard', 'cavityLamp', 'doorLamp', 'waterTank', 'wasteWaterTank', 'empty', 'low', 'full',
  'removed', 'evaporator', 'boiler', 'status',
]);

function pathToken(key, tokens = PATH_TOKENS) {
  return tokens.has(key) ? key : '?';
}

// Field paths where `actual` disagrees with `expected` (missing counts as a
// disagreement). Values are never included; only static schema paths are.
// Telemetry keeps strict equality; command matching supplies its narrowly scoped comparator.
function mismatchPaths(actual, expected, prefix, out, tokens = PATH_TOKENS, equal = Object.is) {
  if (out.length >= MISMATCH_PATH_LIMIT) return out;
  if (equal(actual, expected, prefix)) return out;
  if (Array.isArray(expected)) {
    if (!Array.isArray(actual) || actual.length !== expected.length) {
      out.push(prefix || '?');
      return out;
    }
    expected.forEach((value, index) => mismatchPaths(actual[index], value, `${prefix}[${index}]`, out, tokens, equal));
    return out;
  }
  if (expected && typeof expected === 'object') {
    if (!actual || typeof actual !== 'object' || Array.isArray(actual)) {
      out.push(prefix || '?');
      return out;
    }
    for (const key of Object.keys(expected)) {
      const next = prefix ? `${prefix}.${pathToken(key, tokens)}` : pathToken(key, tokens);
      mismatchPaths(actual[key], expected[key], next, out, tokens, equal);
    }
    return out;
  }
  out.push(prefix || '?');
  return out;
}

function classifyResponse(frame) {
  const raw = pick(frame, ['payload', 'status']);
  const status = raw === undefined ? frame && frame.status : raw;
  const codeRaw = pick(frame, ['payload', 'error', 'code']) ?? pick(frame, ['payload', 'code']);
  const providerErrorCode = typeof codeRaw === 'string' && PROVIDER_ERROR_CODES.includes(codeRaw)
    ? codeRaw
    : codeRaw === undefined || codeRaw === null ? null : 'unrecognized';
  if (status === undefined || status === null) {
    return { verdict: 'unrecognized', provider_status: 'missing', provider_error_code: providerErrorCode };
  }
  if (typeof status === 'string' && PROVIDER_OK.includes(status)) {
    return { verdict: 'ok', provider_status: 'ok', provider_error_code: providerErrorCode };
  }
  if (typeof status === 'string' && PROVIDER_REJECTIONS.includes(status)) {
    return { verdict: 'rejected', provider_status: status, provider_error_code: providerErrorCode };
  }
  return { verdict: 'unrecognized', provider_status: 'unrecognized', provider_error_code: providerErrorCode };
}

function freshDiagnostics() {
  return {
    provider_status: null,
    provider_error_code: null,
    mismatch_paths: [],
    mismatch_history: [],
    timeout_reason: null,
    reconciliation: null,
    superseded_by: null,
    device_processed: null,
  };
}

function processedIds(state) {
  const ids = pick(state, ['state', 'processedCommandIds']);
  return Array.isArray(ids) && ids.every((id) => typeof id === 'string') ? ids : null;
}

function pick(source, parts) {
  let value = source;
  for (const part of parts) {
    if (!value || typeof value !== 'object') return undefined;
    value = value[part];
  }
  return value;
}

function timestamp(state) {
  const value = Date.parse(state && state.updatedTimestamp);
  return Number.isFinite(value) ? value : null;
}

function open(socket) {
  return Boolean(socket && socket.readyState === 1);
}

function semanticIdle(state) {
  if (pick(state, ['state', 'mode']) !== 'idle') return false;
  if (pick(state, ['nodes', 'timer', 'mode']) !== 'idle') return false;
  for (const path of [['cook'], ['state', 'cook'], ['nodes', 'cook']]) {
    if (pick(state, path) !== undefined && pick(state, path) !== null) return false;
  }
  return true;
}

// Idle with nothing running: no cook at all, or a cook that the oven's own stop
// stage has ended. The oven keeps reporting such a cook, with the stop stage
// active, until the next START or STOP.
function restingIdle(state) {
  if (semanticIdle(state)) return true;
  if (pick(state, ['state', 'mode']) !== 'idle' || pick(state, ['nodes', 'timer', 'mode']) !== 'idle') return false;
  const cook = pick(state, ['cook']) || pick(state, ['state', 'cook']);
  const stage = cook && Array.isArray(cook.stages) ? cook.stages[cook.activeStageIndex] : undefined;
  return pick(stage, ['do', 'type']) === 'stop';
}

function zeroPower(state) {
  return ['top', 'bottom', 'rear'].every((name) =>
    pick(state, ['nodes', 'heatingElements', name, 'watts']) === 0);
}

const STOP_CLOCK_UNCERTAINTY_MS = 5000;
const STOP_SAMPLE_MAX_AGE_MS = 15000;

function currentStopSample(sampleMs, dispatchedAtMs, receivedAtMs) {
  return Number.isFinite(sampleMs) && Number.isFinite(dispatchedAtMs) && Number.isFinite(receivedAtMs) &&
    sampleMs <= receivedAtMs + STOP_CLOCK_UNCERTAINTY_MS &&
    sampleMs >= receivedAtMs - STOP_SAMPLE_MAX_AGE_MS &&
    sampleMs - STOP_CLOCK_UNCERTAINTY_MS > dispatchedAtMs;
}

// The oven returned 165.55556 C for an exact 330 F request (165.55555555555554 C),
// and it rounds the same way wherever that temperature is repeated: the stage's
// entry and exit thresholds, its timer's entry threshold and a probe target.
// Measured 2026-12-05: comparing those thresholds exactly made every Fahrenheit
// cook with a timer that starts when preheated time out unknown while it ran.
// Allow only that micro-degree serialization loss at temperature setpoints and
// thresholds, never general numeric coercion, HA's 0.1 C display rounding, or
// actuator/timer/identity drift. Both path spellings are matched: real keys
// (commandFieldsMatch) and the tokenized form (mismatchPaths), where a condition
// key and its operator are each reported as `?`.
const TEMPERATURE_TOLERANCE_C = 0.00002;
const TIMER_MAX_SECONDS = 359940;
const REPLACE_MAX_STAGES = 6;
const TOLERANT_PATHS = [
  /^cook\.stages\[\d+\]\.do\.temperatureBulbs\.(dry|wet)\.setpoint\.celsius$/,
  /^cook\.stages\[\d+\]\.do\.temperatureProbe\.setpoint\.celsius$/,
  /^cook\.stages\[\d+\]\.(entry|exit|do\.timer\.entry)\.conditions\.and\.(nodes\.temperature(Bulbs\.(dry|wet)|Probe)\.current\.celsius\.>=|\?\.\?)$/,
];

function commandValueEqual(actual, expected, path) {
  if (Object.is(actual, expected)) return true;
  return Number.isFinite(actual) && Number.isFinite(expected) &&
    Math.abs(actual - expected) <= TEMPERATURE_TOLERANCE_C &&
    TOLERANT_PATHS.some((pattern) => pattern.test(path));
}

function commandFieldsMatch(actual, expected, path = 'cook.stages') {
  if (commandValueEqual(actual, expected, path)) return true;
  if (Array.isArray(actual) || Array.isArray(expected)) {
    return Array.isArray(actual) && Array.isArray(expected) &&
      actual.length === expected.length &&
      expected.every((value, index) => commandFieldsMatch(actual[index], value, `${path}[${index}]`));
  }
  if (!actual || !expected || typeof actual !== 'object' || typeof expected !== 'object') return false;
  return Object.keys(expected).every((key) =>
    Object.prototype.hasOwnProperty.call(actual, key) && commandFieldsMatch(actual[key], expected[key], `${path}.${key}`));
}

function commandStagesMatch(actual, expected, operation) {
  if (operation !== 'start' || !Array.isArray(expected)) return commandFieldsMatch(actual, expected);
  const authoritative = expected.map((stage) => Object.fromEntries(
    Object.entries(stage).filter(([key]) => !['description', 'rackPosition'].includes(key))));
  return commandFieldsMatch(actual, authoritative);
}

function startTimerMatches(state, operation) {
  if (operation.operation !== 'start') return true;
  const stage = operation.expectedStages && operation.expectedStages[operation.expectedActiveStageIndex];
  const timer = pick(stage, ['do', 'timer']);
  if (!timer || pick(timer, ['entry']) !== undefined) return true;
  return pick(state, ['nodes', 'timer', 'mode']) === 'running' &&
    pick(state, ['nodes', 'timer', 'initial']) === timer.initial;
}

function cookStages(cook) {
  if (typeof cook === 'string') {
    const preset = catalog.find((item) => item.id === cook);
    return preset ? preset.stages : [];
  }
  return cook && Array.isArray(cook.stages) ? cook.stages : [];
}

// A cook needs water only when a stage actually asks for steam. A stage that
// names steam at 0 percent is a dry stage and must never be held up by a tank.
function wetCook(cook) {
  return cookStages(cook).some((stage) => stage.humidity && stage.humidity.percent > 0);
}

function probeCook(cook) {
  return cookStages(cook).some((stage) => stage.probe_c !== undefined);
}

const CONFIRMED_REASONS = Object.freeze({
  'set-temperature': 'fresh_setpoint_match',
  'set-timer': 'fresh_timer_match',
  lamp: 'fresh_lamp_match',
});

class CommandArbiter {
  constructor(deps = {}) {
    this.uuid = deps.uuid || (() => crypto.randomUUID());
    this.now = deps.now || (() => Math.floor(Date.now() / 1000));
    this.wallNow = deps.wallNow || (() => Date.now());
    this.transports = { app: null, pat: null };
    this.identity = null;
    this.appAuth = { state: 'unavailable', expiresAt: 0 };
    this.latest = null;
    this.latestTimestamp = null;
    this.nonStop = null;
    this.pendingStop = null;
    this.result = null;
    this.startInhibited = false;
    this.inhibitedBy = null;
    this.inhibitedSeq = 0;
    this.commandSeq = 0; // orders every frame this controller puts on the wire
    this.laterCommands = []; // { id, seq } of report requests and STOPs, newest last
    this.history = []; // bounded, newest last; dispatched and client-correlated operations
    this.lateMatchers = []; // timed-out non-stop operations still eligible for reconciliation
    this.startFrames = new WeakMap(); // the frame behind each START record, for its one resend
    this.pendingClientOperationId = null;
    this.pendingClientIntent = null;
  }

  // Correlation for the next operation only: the HTTP layer binds a validated
  // client operation id immediately before dispatch, and it is consumed by
  // whatever record that dispatch (or its pre-dispatch rejection) creates.
  bindClientOperation(clientOperationId, intent = null) {
    this.pendingClientOperationId = typeof clientOperationId === 'string' ? clientOperationId : null;
    this.pendingClientIntent = intent;
  }

  remember(record) {
    if (!record.diagnostics) record.diagnostics = freshDiagnostics();
    if (record.clientOperationId === undefined) {
      record.clientOperationId = this.pendingClientOperationId;
      record.clientIntent = this.pendingClientIntent;
      this.pendingClientOperationId = null;
      this.pendingClientIntent = null;
    }
    this.history.push(record);
    while (this.history.length > HISTORY_LIMIT) {
      const evicted = this.history.shift();
      this.lateMatchers = this.lateMatchers.filter((item) => item !== evicted);
    }
    return record;
  }

  // Every retained late matcher is superseded by any newer operation: late
  // telemetry may still explain the old one for the record, but it can no
  // longer change inhibition or be mistaken for the new one.
  supersedeLateMatchers(by) {
    for (const record of this.lateMatchers) record.diagnostics.superseded_by = by;
    this.lateMatchers = [];
  }

  view(record) {
    if (!record) return null;
    return {
      operation: record.operation,
      preset: record.preset ?? null,
      operation_id: record.operationId,
      client_operation_id: record.clientOperationId ?? null,
      state: record.state,
      reason: record.reason,
      transports: record.transports,
      diagnostics: { ...(record.diagnostics || freshDiagnostics()) },
      evidence: record.evidence ?? null,
    };
  }

  operationStatus(operationId) {
    for (let index = this.history.length - 1; index >= 0; index -= 1) {
      if (this.history[index].operationId === operationId) return this.view(this.history[index]);
    }
    return null;
  }

  clientOperation(clientOperationId) {
    if (typeof clientOperationId !== 'string' || !clientOperationId) return null;
    for (let index = this.history.length - 1; index >= 0; index -= 1) {
      if (this.history[index].clientOperationId === clientOperationId) return this.view(this.history[index]);
    }
    return null;
  }

  recentOperations() {
    return this.history.map((record) => this.view(record));
  }

  clientIntentMatches(clientOperationId, intent) {
    const record = this.history.findLast((item) => item.clientOperationId === clientOperationId);
    return Boolean(record && record.clientIntent === intent);
  }

  setTransport(name, socket) {
    if (!['app', 'pat'].includes(name)) throw new Error('unknown transport');
    this.transports[name] = socket;
  }

  setIdentity(identity) {
    this.identity = identity;
  }

  setAppAuth(auth) {
    this.appAuth = auth;
  }

  reject(reason, operation = null) {
    if (this.pendingClientOperationId && operation) {
      const record = this.remember({
        operation,
        operationId: this.uuid(),
        state: 'rejected',
        reason,
        diagnostics: freshDiagnostics(),
      });
      return { state: 'rejected', reason, operation_id: record.operationId, client_operation_id: record.clientOperationId };
    }
    this.pendingClientOperationId = null;
    this.pendingClientIntent = null;
    return { state: 'rejected', reason };
  }

  startPrecondition(cook) {
    if (this.nonStop) return 'operation_in_flight';
    if (this.startInhibited) return 'start_inhibited';
    if (!this.identity) return 'device_identity_unavailable';
    if (this.appAuth.state !== 'app') return 'authentication_unavailable';
    if (this.appAuth.expiresAt - this.now() < 120) return 'authentication_expiring';
    if (!open(this.transports.app)) return 'app_transport_unavailable';
    if (!this.latest) return 'state_unavailable';
    if (pick(this.latest, ['state', 'mode']) !== 'idle' || pick(this.latest, ['nodes', 'timer', 'mode']) !== 'idle') return 'oven_not_idle';
    if (pick(this.latest, ['nodes', 'door', 'closed']) !== true) return 'door_open';
    if (pick(this.latest, ['state', 'cavityOverheated']) === true) return 'cavity_overheated';
    for (const name of ['top', 'bottom', 'rear']) {
      if (pick(this.latest, ['nodes', 'heatingElements', name, 'failed']) === true) return 'element_fault';
    }
    if (pick(this.latest, ['nodes', 'fan', 'failed']) === true) return 'fan_fault';
    if (wetCook(cook)) {
      const water = pick(this.latest, ['nodes', 'waterTank']) || {};
      const waste = pick(this.latest, ['nodes', 'wasteWaterTank']) || {};
      // A low tank still makes steam; only an empty or missing one cannot.
      if (water.empty || water.removed) return 'fresh_water_unavailable';
      if (waste.full || waste.removed) return 'waste_water_unavailable';
      if (pick(this.latest, ['nodes', 'steamGenerators', 'failed']) === true) return 'steam_generator_fault';
    }
    if (probeCook(cook)) {
      if (pick(this.latest, ['nodes', 'temperatureProbe', 'connected']) !== true) return 'probe_unavailable';
      const current = pick(this.latest, ['nodes', 'temperatureProbe', 'current', 'celsius']);
      const target = cookStages(cook).find((stage) => stage.probe_c !== undefined).probe_c;
      if (!Number.isFinite(current) || current >= target) return 'probe_state_invalid';
    }
    return null;
  }

  startPreset(id) {
    const reason = this.startPrecondition(id);
    if (reason) return this.reject(reason, 'start');
    const frame = compilePreset(id, this.identity, this.uuid);
    return this.sendStart(frame, id);
  }

  startCook(cook) {
    const reason = this.startPrecondition(cook);
    if (reason) return this.reject(reason, 'start');
    let frame;
    try {
      frame = compileCook(cook, this.identity, this.uuid);
    } catch {
      return this.reject('cook_spec_invalid', 'start');
    }
    return this.sendStart(frame, null);
  }

  sendStart(frame, preset) {
    const cook = frame.payload.payload;
    const operation = {
      operation: 'start',
      preset,
      operationId: frame.requestId,
      requestId: frame.requestId,
      commandSeq: (this.commandSeq += 1),
      state: 'rejected',
      reason: null,
      baseline: this.latestTimestamp,
      expectedCookId: cook.cookId,
      expectedStages: cook.stages,
      expectedActiveStageId: cook.stages[0].id,
      expectedActiveStageIndex: 0,
      diagnostics: freshDiagnostics(),
    };
    this.supersedeLateMatchers('operation');
    this.remember(operation);
    this.nonStop = operation;
    this.result = operation;
    try {
      this.transports.app.send(JSON.stringify(frame));
      operation.state = 'sent';
      operation.reason = 'frame_sent';
      this.startFrames.set(operation, frame);
    } catch {
      operation.state = 'rejected';
      operation.reason = 'transport_send_failed';
      this.nonStop = null;
    }
    return {
      state: operation.state,
      reason: operation.reason,
      operation_id: operation.operationId,
      client_operation_id: operation.clientOperationId,
    };
  }

  activeCookPrecondition() {
    if (this.nonStop) return 'operation_in_flight';
    if (this.startInhibited) return 'start_inhibited';
    if (!this.identity) return 'device_identity_unavailable';
    if (this.appAuth.state !== 'app') return 'authentication_unavailable';
    if (this.appAuth.expiresAt - this.now() < 120) return 'authentication_expiring';
    if (!open(this.transports.app)) return 'app_transport_unavailable';
    if (!this.latest) return 'state_unavailable';
    if (pick(this.latest, ['state', 'mode']) !== 'cook') return 'cook_not_active';
    const cook = this.latest.cook || pick(this.latest, ['state', 'cook']);
    if (!cook || typeof cook.cookId !== 'string' || !Array.isArray(cook.stages)) return 'cook_state_incoherent';
    if (!Number.isInteger(cook.activeStageIndex) || cook.stages[cook.activeStageIndex] === undefined) {
      return 'cook_state_incoherent';
    }
    return null;
  }

  sendNonStop(operation, frame, expected) {
    const record = {
      operation,
      operationId: frame.requestId,
      requestId: frame.requestId,
      commandSeq: (this.commandSeq += 1),
      state: 'rejected',
      reason: null,
      baseline: this.latestTimestamp,
      diagnostics: freshDiagnostics(),
      ...expected,
    };
    this.supersedeLateMatchers('operation');
    this.remember(record);
    this.nonStop = record;
    this.result = record;
    try {
      this.transports.app.send(JSON.stringify(frame));
      record.state = 'sent';
      record.reason = 'frame_sent';
    } catch {
      record.reason = 'transport_send_failed';
      this.nonStop = null;
    }
    return {
      state: record.state,
      reason: record.reason,
      operation_id: record.operationId,
      client_operation_id: record.clientOperationId,
    };
  }

  advance() {
    const reason = this.activeCookPrecondition();
    if (reason) return this.reject(reason, 'advance');
    const cook = this.latest.cook || pick(this.latest, ['state', 'cook']);
    const nextIndex = cook.activeStageIndex + 1;
    const next = cook.stages[nextIndex];
    if (!next || typeof next.id !== 'string' || !next.id) return this.reject('next_stage_unavailable', 'advance');
    const requestId = this.uuid();
    return this.sendNonStop('advance', buildAdvance(this.identity, next.id, requestId), {
      expectedCookId: cook.cookId,
      expectedActiveStageId: next.id,
      expectedActiveStageIndex: nextIndex,
    });
  }

  replaceTail() {
    const reason = this.activeCookPrecondition();
    if (reason) return this.reject(reason, 'replace-tail');
    const cook = this.latest.cook || pick(this.latest, ['state', 'cook']);
    const retained = cook.stages.slice(0, cook.activeStageIndex + 1);
    const hold = {
      id: this.uuid(),
      do: {
        type: 'cook',
        fan: { speed: 100 },
        heatingElements: { top: { on: false }, bottom: { on: false }, rear: { on: true } },
        exhaustVent: { state: 'closed' },
        temperatureBulbs: { mode: 'dry', dry: { setpoint: { celsius: 70 } } },
      },
      exit: { conditions: { and: {} } },
      title: 'Dry hold 70',
      description: '',
      rackPosition: 3,
    };
    const stages = [...retained, hold];
    const requestId = this.uuid();
    return this.sendNonStop('replace-tail', buildReplace(this.identity, stages, requestId), {
      expectedCookId: cook.cookId,
      expectedStages: stages,
      expectedActiveStageId: cook.activeStageId,
      expectedActiveStageIndex: cook.activeStageIndex,
    });
  }

  // Change the cavity setpoint of the running cook without stopping it. When the
  // active stage has a threshold written against the old setpoint (a timer that
  // starts when preheated, an exit at temperature) the stage is rewritten so the
  // thresholds move with it. Measured 2026-12-05: left alone, a timer waiting on
  // the old temperature never started after the target was lowered below it.
  setTemperature(target) {
    const reason = this.activeCookPrecondition();
    if (reason) return this.reject(reason, 'set-temperature');
    const cook = this.latest.cook || pick(this.latest, ['state', 'cook']);
    const stage = cook.stages[cook.activeStageIndex];
    const mode = pick(stage, ['do', 'temperatureBulbs', 'mode']);
    const celsius = target && target.celsius;
    if (!['dry', 'wet'].includes(mode)) return this.reject('cook_state_incoherent', 'set-temperature');
    const conditions = JSON.stringify([stage.entry ?? null, stage.exit ?? null, pick(stage, ['do', 'timer', 'entry']) ?? null]);
    if (conditions.includes('nodes.temperatureBulbs.')) return this.adjust({ celsius }, 'set-temperature');
    if (!Number.isFinite(celsius) || celsius < 25 || celsius > (mode === 'wet' ? 100 : 250)) {
      return this.reject('temperature_out_of_range', 'set-temperature');
    }
    const probe = pick(stage, ['do', 'temperatureProbe', 'setpoint', 'celsius']);
    if (Number.isFinite(probe) && probe >= celsius) return this.reject('probe_target_invalid', 'set-temperature');
    const requestId = this.uuid();
    return this.sendNonStop('set-temperature', buildSetTemperature(this.identity, mode, celsius, requestId), {
      expectedCookId: cook.cookId,
      expectedMode: mode,
      expectedCelsius: celsius,
    });
  }

  // Change the running cook in place: any of cavity temperature, steam, fan and
  // heating elements, applied together by rewriting the active stage. Measured
  // 2026-12-05: the oven applies CMD_APO_UPDATE_COOK_STAGES to the active stage
  // within a second and keeps the cook. The same two fan rules as START apply.
  adjust(changes, operation = 'adjust') {
    const reason = this.activeCookPrecondition();
    if (reason) return this.reject(reason, operation);
    const cook = this.latest.cook || pick(this.latest, ['state', 'cook']);
    const stages = JSON.parse(JSON.stringify(cook.stages));
    const stage = stages[cook.activeStageIndex];
    const action = stage && stage.do;
    const mode = pick(action, ['temperatureBulbs', 'mode']);
    if (!action || action.type !== 'cook' || !['dry', 'wet'].includes(mode) ||
        !Number.isFinite(pick(action, ['temperatureBulbs', mode, 'setpoint', 'celsius']))) {
      return this.reject('cook_state_incoherent', operation);
    }
    if (changes.elements) {
      action.heatingElements = {
        top: { on: changes.elements.top }, bottom: { on: changes.elements.bottom }, rear: { on: changes.elements.rear },
      };
    }
    const on = (name) => pick(action, ['heatingElements', name, 'on']) === true;
    if (changes.celsius !== undefined) {
      if (!Number.isFinite(changes.celsius) || changes.celsius < 25) return this.reject('temperature_out_of_range', operation);
      const probe = pick(action, ['temperatureProbe', 'setpoint', 'celsius']);
      if (Number.isFinite(probe) && probe >= changes.celsius) return this.reject('probe_target_invalid', operation);
      action.temperatureBulbs[mode].setpoint.celsius = changes.celsius;
      const key = `nodes.temperatureBulbs.${mode}.current.celsius`;
      const rewrite = (node) => {
        if (!node || typeof node !== 'object') return;
        for (const name of Object.keys(node)) {
          if (name === key && node[name] && typeof node[name] === 'object') node[name] = { '>=': changes.celsius };
          else rewrite(node[name]);
        }
      };
      rewrite(stage.entry);
      rewrite(stage.exit);
      rewrite(pick(action, ['timer', 'entry']));
    }
    const setpoint = action.temperatureBulbs[mode].setpoint.celsius;
    const limit = mode === 'wet' ? 100 : on('bottom') && !on('top') && !on('rear') ? 230 : 250;
    if (setpoint > limit) return this.reject('temperature_out_of_range', operation);
    if (changes.steam !== undefined) {
      if (changes.steam > 0) {
        const water = pick(this.latest, ['nodes', 'waterTank']) || {};
        const waste = pick(this.latest, ['nodes', 'wasteWaterTank']) || {};
        if (water.empty || water.removed) return this.reject('fresh_water_unavailable', operation);
        if (waste.full || waste.removed) return this.reject('waste_water_unavailable', operation);
      }
      const current = pick(action, ['steamGenerators', 'mode']);
      const relative = current === 'relative-humidity' || (current === undefined && mode === 'wet');
      action.steamGenerators = relative
        ? { mode: 'relative-humidity', relativeHumidity: { setpoint: changes.steam } }
        : { mode: 'steam-percentage', steamPercentage: { setpoint: changes.steam } };
    }
    if (changes.fan !== undefined) action.fan = { speed: changes.fan };
    const steam = pick(action, ['steamGenerators', 'steamPercentage', 'setpoint']) ??
      pick(action, ['steamGenerators', 'relativeHumidity', 'setpoint']) ?? 0;
    const fan = pick(action, ['fan', 'speed']);
    if ((on('rear') && fan === 0) || (steam > 0 && fan < 100)) action.fan = { speed: 100 };
    if (changes.whenDone) {
      const refusal = this.applyWhenDone(stages, cook.activeStageIndex, changes.whenDone);
      if (refusal) return this.reject(refusal, operation);
    }
    const requestId = this.uuid();
    return this.sendNonStop(operation, buildReplace(this.identity, stages, requestId), {
      expectedCookId: cook.cookId,
      // The oven's report of a stage never carries `description` or `rackPosition`.
      expectedStages: stages.map(({ description, rackPosition, ...reported }) => reported),
      expectedActiveStageId: cook.activeStageId,
      expectedActiveStageIndex: cook.activeStageIndex,
      ...(operation === 'set-temperature' ? { expectedMode: mode, expectedCelsius: changes.celsius } : {}),
    });
  }

  // Make the cook end the way asked. `off` puts the oven's own stop stage last;
  // `hold` takes a trailing stop stage away, so the last stage keeps running.
  // Returns a refusal reason, or null.
  applyWhenDone(stages, activeIndex, whenDone) {
    const last = stages[stages.length - 1];
    const stops = pick(last, ['do', 'type']) === 'stop';
    if (whenDone === 'off' && !stops) {
      // A stop stage only acts once the stage before it exits.
      const exit = pick(last, ['exit', 'conditions', 'and']);
      if (!exit || typeof exit !== 'object' || !Object.keys(exit).length) return 'when_done_off_needs_timer';
      if (stages.length >= REPLACE_MAX_STAGES) return 'too_many_stages';
      stages.push(stopStage(this.uuid));
    }
    if (whenDone === 'hold' && stops && stages.length - 1 > activeIndex) stages.pop();
    return null;
  }

  // Seconds the oven's countdown has been running, as of now. The oven reports
  // when it started; the wall clock carries that forward from the last report,
  // unless the two clocks disagree by more than a report gap can explain.
  timerElapsed(node) {
    const started = Date.parse(node.startedAtTimestamp);
    const reported = (Date.parse(pick(this.latest, ['updatedTimestamp'])) - started) / 1000;
    const wall = (this.wallNow() - started) / 1000;
    if (!Number.isFinite(reported) || reported < 0) return 0;
    return Math.ceil(Number.isFinite(wall) && wall >= reported && wall <= reported + 300 ? wall : reported);
  }

  // Set the oven's countdown to `seconds` from now on the running cook, always
  // by rewriting its stages. Measured 2026-12-05: CMD_APO_SET_TIMER left
  // nodes.timer `completed` on a stage that has a timer of its own, which is
  // that stage's exit condition, so the cook ended (at once while the timer was
  // counting, at preheat while it was waiting); on a stage with no timer it
  // started a free-standing countdown once and did nothing another time. What
  // the oven does accept:
  // - a timer still waiting for preheat: its length is changed, it keeps waiting;
  // - a timer that is counting: it counts from the moment it started, so the
  //   seconds elapsed so far are added to the new length;
  // - a timer that has finished (the cook is holding): changing its length does
  //   nothing, so a copy of the stage with a fresh timer is put behind it, and
  //   the oven moves on to that copy at once;
  // - no timer: the stage gets one that starts when the cavity is at the
  //   setpoint, the start condition a START gives it. A timer added without a
  //   start condition never started.
  // With `add`, a countdown the stage already has is lengthened by `seconds`
  // instead of being replaced; with none to lengthen it is the same request.
  setTimer(seconds, whenDone, add = false) {
    const reason = this.activeCookPrecondition();
    if (reason) return this.reject(reason, 'set-timer');
    const cook = this.latest.cook || pick(this.latest, ['state', 'cook']);
    const stages = JSON.parse(JSON.stringify(cook.stages));
    const stage = stages[cook.activeStageIndex];
    const action = stage && stage.do;
    const mode = pick(action, ['temperatureBulbs', 'mode']);
    const setpoint = pick(action, ['temperatureBulbs', mode, 'setpoint', 'celsius']);
    if (!action || action.type !== 'cook' || !['dry', 'wet'].includes(mode) || !Number.isFinite(setpoint)) {
      return this.reject('cook_state_incoherent', 'set-timer');
    }
    const atSetpoint = () => ({
      conditions: { and: { [`nodes.temperatureBulbs.${mode}.current.celsius`]: { '>=': setpoint } } },
    });
    const timerDone = () => ({ conditions: { and: { 'nodes.timer.mode': { '=': 'completed' } } } });
    const node = pick(this.latest, ['nodes', 'timer']) || {};
    const own = action.timer && typeof action.timer === 'object';
    // A finished countdown reads `completed`, then `idle` with no length; one
    // that has not started yet reads `idle` and carries its length.
    const finished = own && cook.activeStageMode !== 'entering' &&
      (node.mode === 'completed' || (node.mode === 'idle' && node.initial === undefined));
    let initial = seconds;
    let carrier = stage;
    if (finished) {
      carrier = JSON.parse(JSON.stringify(stage));
      carrier.id = this.uuid();
      carrier.do.timer = { initial, entry: atSetpoint() };
      carrier.entry = atSetpoint();
      carrier.exit = timerDone();
      stages.splice(cook.activeStageIndex + 1, 0, carrier);
    } else if (own) {
      if (add && Number.isFinite(action.timer.initial)) {
        // The oven keeps counting from where the countdown started, so the time
        // left grows by exactly this much, whether it is counting or still waiting.
        initial = Math.min(action.timer.initial + seconds, TIMER_MAX_SECONDS);
      } else if (node.mode === 'running') {
        initial = Math.min(seconds + this.timerElapsed(node), TIMER_MAX_SECONDS);
      }
      action.timer.initial = initial;
    } else {
      // The stage must not already end some other way (probe target, temperature).
      const exit = pick(stage, ['exit', 'conditions', 'and']);
      if (exit && typeof exit === 'object' && Object.keys(exit).length) {
        return this.reject('stage_ends_without_timer', 'set-timer');
      }
      action.timer = { initial, entry: atSetpoint() };
      stage.entry = {
        conditions: { and: { ...(pick(stage, ['entry', 'conditions', 'and']) || {}), ...atSetpoint().conditions.and } },
      };
      stage.exit = timerDone();
    }
    const refusal = stages.length > REPLACE_MAX_STAGES
      ? 'too_many_stages'
      : this.applyWhenDone(stages, cook.activeStageIndex, whenDone);
    if (refusal) return this.reject(refusal, 'set-timer');
    return this.sendNonStop('set-timer', buildReplace(this.identity, stages, this.uuid()), {
      expectedCookId: cook.cookId,
      expectedTimerInitial: initial,
      expectedTimerStageId: carrier.id,
      expectedStageCount: stages.length,
    });
  }

  // The door lamp. Accepted whether or not anything is cooking. Measured
  // 2026-12-05: during a cook it follows within a second, both ways. An idle
  // oven lit it up to 19 s late or not at all, ignored `off`, and switched it
  // off by itself after about a minute, so an idle request may end unknown.
  setLamp(on) {
    if (this.nonStop) return this.reject('operation_in_flight', 'lamp');
    if (!this.identity) return this.reject('device_identity_unavailable', 'lamp');
    if (this.appAuth.state !== 'app') return this.reject('authentication_unavailable', 'lamp');
    if (this.appAuth.expiresAt - this.now() < 120) return this.reject('authentication_expiring', 'lamp');
    if (!open(this.transports.app)) return this.reject('app_transport_unavailable', 'lamp');
    const requestId = this.uuid();
    return this.sendNonStop('lamp', buildSetLamp(this.identity, on, requestId), { expectedLamp: on });
  }

  sendStopOn(name) {
    const socket = this.transports[name];
    if (!open(socket)) return false;
    const requestId = this.uuid();
    const frame = { command: 'CMD_APO_STOP', requestId, payload: { id: this.identity, type: 'CMD_APO_STOP' } };
    try {
      socket.send(JSON.stringify(frame));
    } catch {
      return false;
    }
    this.noteCommandSent(requestId);
    if (this.pendingStop.transports.length === 0) this.pendingStop.dispatchedAtMs = this.wallNow();
    this.pendingStop.requestIds[name] = requestId;
    this.pendingStop.transports.push(name);
    return true;
  }

  stop() {
    if (this.pendingStop) return { state: this.pendingStop.state, reason: this.pendingStop.reason };
    if (!this.identity) return this.reject('device_identity_unavailable', 'stop');
    if (this.nonStop) {
      if (this.nonStop.operation === 'start') this.inhibit(this.nonStop);
      this.nonStop.state = 'outcome_unknown';
      this.nonStop.reason = 'superseded_by_stop';
      this.nonStop.diagnostics.superseded_by = 'stop';
      this.nonStop = null;
    }
    this.supersedeLateMatchers('stop');
    this.pendingStop = {
      operation: 'stop',
      operationId: this.uuid(),
      requestIds: {},
      responses: {},
      patFallbackAttempted: false,
      transports: [],
      state: 'rejected',
      reason: null,
      baseline: this.latestTimestamp,
      semanticIdleSeen: false,
      diagnostics: freshDiagnostics(),
    };
    this.remember(this.pendingStop);
    this.result = this.pendingStop;
    let sent = this.sendStopOn('app');
    if (!sent) sent = this.sendStopOn('pat');
    if (!sent) {
      this.pendingStop.state = 'rejected';
      this.pendingStop.reason = 'transport_unavailable';
      // Keep the unsent rejection in history, but never let later telemetry
      // confirm it or let it coalesce a newly explicit STOP after recovery.
      this.pendingStop = null;
    } else {
      this.pendingStop.state = 'sent';
      this.pendingStop.reason = 'frame_sent';
    }
    return { state: this.result.state, reason: this.result.reason, operation_id: this.result.operationId };
  }

  fallbackStop(reason = 'app_unconfirmed') {
    if (!this.pendingStop || !this.pendingStop.requestIds.app || this.pendingStop.patFallbackAttempted) {
      return this.currentResult();
    }
    // A failed/unavailable send consumes the fallback too. Disconnects,
    // duplicate responses and both timers must never create a retry loop.
    this.pendingStop.patFallbackAttempted = true;
    if (this.sendStopOn('pat')) {
      this.pendingStop.state = 'sent';
      this.pendingStop.reason = `pat_fallback_${reason}`;
    } else {
      this.pendingStop.state = 'outcome_unknown';
      this.pendingStop.reason = reason === 'after_app_disconnect'
        ? 'app_disconnected_pat_unavailable' : `${reason}_pat_unavailable`;
      this.pendingStop = null;
    }
    return this.currentResult();
  }

  inhibit(record) {
    this.startInhibited = true;
    this.inhibitedBy = record.operationId;
    this.inhibitedSeq = record.commandSeq ?? this.commandSeq;
  }

  // Any other frame this controller put on the wire: a report request from the
  // bridge or a STOP. Its id appearing in the device's processed list orders
  // the device's progress against earlier operations.
  noteCommandSent(requestId) {
    if (typeof requestId !== 'string' || !requestId) return;
    this.laterCommands.push({ id: requestId, seq: (this.commandSeq += 1) });
    if (this.laterCommands.length > LATER_COMMAND_LIMIT) this.laterCommands.shift();
  }

  // Has the device processed a command this controller sent after `seq`?
  laterCommandProcessed(seq, ids) {
    const later = this.laterCommands.filter((item) => item.seq > seq).map((item) => item.id);
    const index = ids.findIndex((id) => later.includes(id));
    return index >= 0 && index < PROCESSED_PROOF_DEPTH;
  }

  // The oven lists this STOP's own command among those it has processed, so the
  // sample was produced after the STOP ran, whatever the two clocks say. This is
  // what lets STOP confirm in a second or two: the clock rule alone discards
  // the first five seconds of samples, and the idle oven's next report came
  // about thirty seconds later (measured 2026-12-05: STOP took 31 s to confirm).
  stopProcessed(state) {
    const ids = processedIds(state);
    if (!ids || !this.pendingStop) return false;
    const processed = Object.values(this.pendingStop.requestIds).some((id) => ids.includes(id));
    if (processed) this.pendingStop.diagnostics.device_processed = true;
    return processed;
  }

  // true: the device lists this operation's own command as processed.
  // false: it lists a later command from this controller near the head of the
  // list and not this one; commands are processed in arrival order, so this
  // one was not processed. null: no evidence either way.
  deviceProcessed(record, state) {
    const ids = processedIds(state);
    if (!ids || typeof record.requestId !== 'string') return null;
    if (ids.includes(record.requestId)) return true;
    return this.laterCommandProcessed(record.commandSeq ?? 0, ids) ? false : null;
  }

  // Unknown-effect inhibition ends on device evidence, not only on a STOP: the
  // device has processed a command sent after the unknown START and reports
  // idle with no cook (or only one its own stop stage has ended) and no timer.
  // Either that START never ran or whatever it started is over, so a new START
  // can no longer stack on it.
  resolveInhibition(state) {
    const ids = processedIds(state);
    if (!ids || !restingIdle(state) || !this.laterCommandProcessed(this.inhibitedSeq, ids)) return;
    const record = this.history.find((item) => item.operationId === this.inhibitedBy);
    if (record) {
      const processed = typeof record.requestId === 'string' && ids.includes(record.requestId);
      if (processed) record.diagnostics.device_processed = true;
      else if (record.diagnostics.device_processed !== true) record.diagnostics.device_processed = false;
      record.diagnostics.reconciliation = record.diagnostics.device_processed
        ? 'processed_then_idle'
        : 'not_processed_by_device';
    }
    this.startInhibited = false;
    this.inhibitedBy = null;
  }

  // Measured 2026-12-05, once in about a dozen tries: a START sent two seconds
  // after the oven's own stop stage had switched it off was listed as
  // processed, and the oven reported that cook's id while staying idle. Two
  // reports in a row that list the START and show an idle oven mean it was
  // consumed without effect, so the same cook goes out once more, under new
  // request, cook and stage ids so the oven cannot take it for the one it holds.
  resendDroppedStart(record, state) {
    if (record.operation !== 'start' || record.resent) return;
    const ids = processedIds(state);
    if (!ids || !ids.includes(record.requestId) || pick(state, ['state', 'mode']) !== 'idle') {
      record.idleAfterProcessed = 0;
      return;
    }
    record.idleAfterProcessed = (record.idleAfterProcessed || 0) + 1;
    const original = this.startFrames.get(record);
    if (record.idleAfterProcessed < 2 || !original || !open(this.transports.app)) return;
    const frame = JSON.parse(JSON.stringify(original));
    const cook = frame.payload.payload;
    frame.requestId = this.uuid();
    cook.cookId = this.uuid();
    for (const stage of cook.stages) stage.id = this.uuid();
    record.resent = true;
    record.requestId = frame.requestId;
    record.commandSeq = (this.commandSeq += 1);
    record.expectedCookId = cook.cookId;
    record.expectedStages = cook.stages;
    record.expectedActiveStageId = cook.stages[0].id;
    record.diagnostics.reconciliation = 'resent_after_processed_while_idle';
    try {
      this.transports.app.send(JSON.stringify(frame));
    } catch {
      // The confirmation timeout reports the outcome.
    }
  }

  // A timed-out operation is historical evidence, not a deleted matcher: the
  // record keeps its timeout, and strictly newer telemetry inside a bounded
  // window may still prove (or explain) its outcome. Effect unknown until then.
  expireCurrent(reason = 'confirmation_timeout') {
    if (this.nonStop) {
      const record = this.nonStop;
      const skipped = record.diagnostics.device_processed === false;
      // The device processed a later command and not this one: nothing
      // happened, so the caller may submit a new request. The record still
      // watches for a late effect inside the usual window.
      record.state = skipped ? 'rejected' : 'outcome_unknown';
      record.reason = skipped ? 'not_processed_by_device' : reason;
      record.diagnostics.timeout_reason = reason;
      record.diagnostics.reconciliation = 'pending';
      record.reconcileUntilMs = this.wallNow() + LATE_RECONCILE_WINDOW_MS;
      if (record.operation === 'start' && !skipped) this.inhibit(record);
      this.lateMatchers.push(record);
      this.nonStop = null;
    } else if (this.pendingStop) {
      this.pendingStop.state = 'outcome_unknown';
      this.pendingStop.reason = reason;
      this.pendingStop = null;
    }
    return this.currentResult();
  }

  transportClosed(name) {
    if (name === 'app') this.fallbackStop('after_app_disconnect');
    if (name === 'app' && this.nonStop) {
      if (this.nonStop.operation === 'start') this.inhibit(this.nonStop);
      this.nonStop.state = 'outcome_unknown';
      this.nonStop.reason = 'transport_disconnected';
      this.nonStop = null;
    }
    return this.currentResult();
  }

  acceptResponse(name, frame) {
    if (!frame || frame.command !== 'RESPONSE') return this.currentResult();
    if (this.pendingStop && typeof frame.requestId === 'string' && frame.requestId &&
        Object.prototype.hasOwnProperty.call(this.pendingStop.requestIds, name) &&
        frame.requestId === this.pendingStop.requestIds[name]) {
      const record = this.pendingStop;
      if (record.responses[name]) return this.currentResult();
      const verdict = classifyResponse(frame);
      record.responses[name] = verdict;
      record.diagnostics.provider_responses = { ...record.responses };
      // Once PAT owns the fallback, late app responses remain diagnostic only.
      if (name === 'app' && record.patFallbackAttempted) return this.currentResult();
      record.diagnostics.provider_status = verdict.provider_status;
      record.diagnostics.provider_error_code = verdict.provider_error_code;
      if (verdict.verdict === 'ok') {
        record.state = 'acknowledged';
        record.reason = 'provider_response_ok';
      } else if (name === 'app') {
        // Explicit app failure need not wait for the existing 2s/5s fallback
        // timers. Keep the same STOP owner/deadline while trying PAT once.
        return this.fallbackStop(verdict.verdict === 'rejected' ? 'app_denied' : 'app_response_unrecognized');
      } else {
        record.state = 'outcome_unknown';
        record.reason = verdict.verdict === 'rejected' ? 'provider_denied_after_send' : 'provider_response_unrecognized';
        this.pendingStop = null;
      }
      return this.currentResult();
    }
    if (this.nonStop && name === 'app' && frame.requestId === this.nonStop.requestId) {
      const verdict = classifyResponse(frame);
      const record = this.nonStop;
      record.diagnostics.provider_status = verdict.provider_status;
      record.diagnostics.provider_error_code = verdict.provider_error_code;
      if (verdict.verdict === 'ok') {
        record.state = 'acknowledged';
        record.reason = 'provider_response_ok';
      } else if (verdict.verdict === 'rejected') {
        // Only a recognized, explicit rejection proves the device did nothing.
        record.state = 'rejected';
        record.reason = 'provider_denied';
        this.nonStop = null;
      } else {
        // Missing or malformed status after a send: effect unknown, and a START
        // with unknown effect inhibits further non-stop operations.
        record.state = 'outcome_unknown';
        record.reason = 'provider_response_unrecognized';
        record.diagnostics.reconciliation = 'pending';
        record.reconcileUntilMs = this.wallNow() + LATE_RECONCILE_WINDOW_MS;
        if (record.operation === 'start') this.inhibit(record);
        this.lateMatchers.push(record);
        this.nonStop = null;
      }
    }
    return this.currentResult();
  }

  acceptState(state) {
    const nextTimestamp = timestamp(state);
    const previous = this.latestTimestamp;
    if (nextTimestamp === null || (previous !== null && nextTimestamp <= previous)) return this.currentResult();
    this.latest = state;
    this.latestTimestamp = nextTimestamp;
    if (this.pendingStop && typeof state.updatedTimestamp === 'string' &&
        (this.pendingStop.baseline === null || nextTimestamp > this.pendingStop.baseline) &&
        (currentStopSample(nextTimestamp, this.pendingStop.dispatchedAtMs, this.wallNow()) ||
         this.stopProcessed(state))) {
      if (semanticIdle(state)) {
        this.pendingStop.semanticIdleSeen = true;
        // Evidence labels: the cook is over. Neither is a claim about the
        // physical fan or about the appliance being powered off.
        const confirm = (reason, evidence) => {
          this.pendingStop.state = 'confirmed';
          this.pendingStop.reason = reason;
          this.pendingStop.evidence = evidence;
          this.startInhibited = false;
          this.inhibitedBy = null;
          this.pendingStop = null;
        };
        if (zeroPower(state)) {
          confirm('fresh_idle_zero_power', 'idle_no_session_no_timer_zero_element_watts');
        } else if (this.stopProcessed(state)) {
          // The oven has processed this STOP and reports idle with no cook and
          // no timer. Its element readings are the last ones taken while it
          // was cooking: measured 2026-12-05, five reports requested over the
          // ten seconds after a STOP all repeated the same wattage, which then
          // read zero in a report about thirty seconds after the STOP. They
          // are stale, not a sign of heating, so they are not waited for.
          confirm('fresh_idle_stop_processed', 'stop_processed_idle_no_session_no_timer');
        } else {
          this.pendingStop.state = 'acknowledged';
          this.pendingStop.reason = 'semantic_idle_zero_pending';
        }
      }
    }
    if (this.nonStop && (this.nonStop.baseline === null || nextTimestamp > this.nonStop.baseline)) {
      const record = this.nonStop;
      const processed = this.deviceProcessed(record, state);
      if (processed === true || (processed === false && record.diagnostics.device_processed === null)) {
        record.diagnostics.device_processed = processed;
      }
      if (this.evaluate(record, state)) {
        record.state = 'confirmed';
        record.reason = CONFIRMED_REASONS[record.operation] || 'fresh_exact_cook_graph';
        this.nonStop = null;
      } else {
        this.resendDroppedStart(record, state);
      }
    }
    this.reconcileLate(state, nextTimestamp);
    if (this.startInhibited) this.resolveInhibition(state);
    return this.currentResult();
  }

  // The one exact-match predicate. Session identity, active stage identity and
  // index, actuator/timer/target fields and (for START) a running stage are
  // all required; only cavity setpoint serialization loss is tolerated. Field paths are
  // recorded on the operation for diagnosis, values never are.
  evaluate(record, state) {
    const cook = state.cook || pick(state, ['state', 'cook']);
    const paths = [];
    if (record.operation === 'lamp') {
      // No cook is involved: the lamp node alone carries the outcome.
      if (pick(state, ['nodes', 'doorLamp', 'on']) !== record.expectedLamp) paths.push('nodes.doorLamp.on');
    } else if (pick(state, ['state', 'mode']) !== 'cook') {
      paths.push('state.mode');
    }
    if (record.operation !== 'lamp' && (!cook || cook.cookId !== record.expectedCookId)) paths.push('cook.cookId');
    if (record.operation === 'lamp') {
      // Nothing further to compare.
    } else if (paths.length === 0 && record.operation === 'set-timer') {
      // Same cook, the stage meant to carry the countdown is the active one and
      // carries the requested length, and the countdown is either running from
      // it or, with the stage waiting for its start condition (preheat), idle. `completed` is never a match: it
      // is what the broken state described at setTimer looks like.
      const timer = pick(state, ['nodes', 'timer']) || {};
      const stage = Array.isArray(cook.stages) ? cook.stages[cook.activeStageIndex] : undefined;
      const carried = pick(stage, ['id']) === record.expectedTimerStageId &&
        pick(stage, ['do', 'timer', 'initial']) === record.expectedTimerInitial;
      const counting = timer.mode === 'running' && timer.initial === record.expectedTimerInitial;
      const waiting = timer.mode === 'idle' && cook.activeStageMode === 'entering';
      if (!carried || !(counting || waiting)) paths.push('nodes.timer.initial');
      if (cook.stages.length !== record.expectedStageCount) paths.push('cook.stages.length');
    } else if (paths.length === 0 && record.operation === 'set-temperature') {
      // Same cook, and its active stage now carries the requested setpoint.
      const stage = Array.isArray(cook.stages) ? cook.stages[cook.activeStageIndex] : undefined;
      const actual = pick(stage, ['do', 'temperatureBulbs', record.expectedMode, 'setpoint', 'celsius']);
      if (!Number.isFinite(actual) || Math.abs(actual - record.expectedCelsius) > TEMPERATURE_TOLERANCE_C) {
        paths.push('cook.stages.do.temperatureBulbs.setpoint.celsius');
      }
    } else if (paths.length === 0) {
      if (cook.activeStageId !== record.expectedActiveStageId) paths.push('cook.activeStageId');
      if (cook.activeStageIndex !== record.expectedActiveStageIndex) paths.push('cook.activeStageIndex');
      if (record.operation !== 'advance') {
        // A stage with an entry condition (a timer that starts when preheated, a probe) reports
        // 'entering' until that condition is met, which can take many minutes. That is the oven
        // running the requested cook: measured 2026-12-05, such a START used to time out unknown.
        if (record.operation === 'start' && !['entering', 'running'].includes(cook.activeStageMode)) {
          paths.push('cook.activeStageMode');
        }
        if (!commandStagesMatch(cook.stages, record.expectedStages, record.operation)) {
          const authoritative = record.operation === 'start' && Array.isArray(record.expectedStages)
            ? record.expectedStages.map((stage) => Object.fromEntries(
              Object.entries(stage).filter(([key]) => !['description', 'rackPosition'].includes(key))))
            : record.expectedStages;
          mismatchPaths(cook.stages, authoritative, 'cook.stages', paths, PATH_TOKENS, commandValueEqual);
        }
        if (!startTimerMatches(state, record)) paths.push('nodes.timer.mode');
      }
    }
    const bounded = paths.slice(0, MISMATCH_PATH_LIMIT);
    // Earlier disagreements stay on record even when a later state matches
    // exactly; otherwise the sole diagnostic for a slow settle would vanish.
    if (record.diagnostics.mismatch_paths.length) {
      record.diagnostics.mismatch_history = [
        ...record.diagnostics.mismatch_history,
        record.diagnostics.mismatch_paths,
      ].slice(-MISMATCH_HISTORY_LIMIT);
    }
    record.diagnostics.mismatch_paths = bounded;
    return bounded.length === 0;
  }

  reconcileLate(state, nextTimestamp) {
    if (!this.lateMatchers.length) return;
    const now = this.wallNow();
    const remaining = [];
    for (const record of this.lateMatchers) {
      if (record.diagnostics.superseded_by) continue;
      if (now > record.reconcileUntilMs) {
        record.diagnostics.reconciliation = 'window_closed';
        continue;
      }
      if (record.baseline !== null && nextTimestamp <= record.baseline) {
        remaining.push(record);
        continue;
      }
      if (this.evaluate(record, state)) {
        // Historical timeout evidence stays in diagnostics.timeout_reason.
        record.state = 'confirmed';
        record.reason = 'late_exact_cook_graph';
        record.diagnostics.reconciliation = 'late_confirmed_after_timeout';
        if (this.inhibitedBy === record.operationId) {
          this.startInhibited = false;
          this.inhibitedBy = null;
        }
        continue;
      }
      remaining.push(record);
    }
    this.lateMatchers = remaining;
  }

  currentResult() {
    if (!this.result) return null;
    return {
      operation: this.result.operation,
      preset: this.result.preset,
      operation_id: this.result.operationId,
      state: this.result.state,
      reason: this.result.reason,
      transports: this.result.transports,
    };
  }
}

module.exports = {
  CommandArbiter, TELEMETRY_PATH_TOKENS, classifyResponse, currentStopSample, mismatchPaths, processedIds,
  semanticIdle, zeroPower,
};
