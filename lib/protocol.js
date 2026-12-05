'use strict';

const { catalog } = require('./presets.js');

const STATIC_ROUTES = Object.freeze([
  { path: '/v1/oven/stop', operation: 'stop' },
  { path: '/v1/oven/refresh', operation: 'refresh' },
  { path: '/v1/oven/cook/start', operation: 'start', typed: true, wait: false },
  { path: '/v1/oven/cook/temperature', operation: 'set-temperature', typed: 'temperature', wait: false },
  { path: '/v1/oven/cook/adjust', operation: 'adjust', typed: 'adjust', wait: false },
  { path: '/v1/oven/timer', operation: 'set-timer', typed: 'timer', wait: false },
  { path: '/v1/oven/lamp', operation: 'lamp', typed: 'lamp', wait: false },
  ...catalog.map((preset) => ({ path: preset.route, operation: 'start', preset: preset.id })),
  { path: '/v1/oven/stage/advance', operation: 'advance' },
  { path: '/v1/oven/stages/replace-tail/hold-70', operation: 'replace-tail' },
]);

// One source of truth for every deadline that spans the bridge and the operator
// CLI. The CLI must wait at least as long as the bridge can legitimately take
// (auth gap wait before dispatch, confirmation window after it) or it would
// misreport a possible dispatch as a rejection.
const OPERATION_DEADLINES = Object.freeze({
  app_auth_wait_ms: 10000,
  command_confirm_ms: 20000,
  stop_confirm_ms: 45000,
  late_reconcile_window_ms: 120000,
  cli_submit_timeout_ms: 25000,
  cli_readback_timeout_ms: 30000,
});

function envelope(command, cookerId, requestId, payload) {
  if (typeof cookerId !== 'string' || !cookerId || typeof requestId !== 'string' || !requestId) {
    throw new Error('protocol_identity_invalid');
  }
  const frame = { command, requestId, payload: { id: cookerId, type: command } };
  if (payload !== undefined) frame.payload.payload = payload;
  return frame;
}

function buildStop(cookerId, requestId) {
  return envelope('CMD_APO_STOP', cookerId, requestId);
}

function buildAdvance(cookerId, stageId, requestId) {
  if (typeof stageId !== 'string' || !stageId) throw new Error('stage_identity_invalid');
  return envelope('CMD_APO_START_STAGE', cookerId, requestId, { stageId });
}

function buildReplace(cookerId, stages, requestId) {
  // Five cook stages plus the stop stage of a cook that switches itself off.
  if (!Array.isArray(stages) || stages.length < 1 || stages.length > 6) throw new Error('stage_graph_invalid');
  return envelope('CMD_APO_UPDATE_COOK_STAGES', cookerId, requestId, { stages });
}

// Cavity setpoint of the running cook, in the bulb mode that cook already uses.
// Measured live 2026-12-05: the oven applies it to the active stage and to
// nodes.temperatureBulbs within about a second and keeps the cook and its ids.
function buildSetTemperature(cookerId, mode, celsius, requestId) {
  if (!['dry', 'wet'].includes(mode) || !Number.isFinite(celsius)) throw new Error('temperature_invalid');
  return envelope('CMD_APO_SET_TEMPERATURE_BULBS', cookerId, requestId, { mode, [mode]: { setpoint: { celsius } } });
}

// CMD_APO_SET_TIMER is deliberately not built here. Measured 2026-12-05: on a
// stage that has a timer of its own it left nodes.timer `completed`, that
// stage's exit condition, and ended the cook; on a stage with no timer it
// started a free-standing countdown once and did nothing another time. Timer
// changes go through buildReplace (see CommandArbiter.setTimer).

// The door lamp. Measured 2026-12-05: during a cook nodes.doorLamp.on follows
// within a second; an idle oven may act late or not at all.
function buildSetLamp(cookerId, on, requestId) {
  if (typeof on !== 'boolean') throw new Error('lamp_invalid');
  return envelope('CMD_APO_SET_LAMP', cookerId, requestId, { on });
}

function responseStatus(frame) {
  const requestId = frame && frame.command === 'RESPONSE' && typeof frame.requestId === 'string' ? frame.requestId : null;
  const status = frame && frame.payload && frame.payload.status;
  return { request_id: requestId, ok: requestId !== null && status === 'ok' };
}

function playbackUrl(frame) {
  const candidates = [
    frame && frame.data,
    frame && frame.payload && frame.payload.data,
    frame && frame.payload,
  ];
  for (const candidate of candidates) {
    const value = candidate && candidate.webRTCPlayback && candidate.webRTCPlayback.url;
    if (typeof value === 'string' && /^https:\/\//.test(value)) return value;
  }
  return null;
}

function semanticRoutes() {
  return STATIC_ROUTES.map((route) => ({ ...route }));
}

function scrub(value) {
  return String(value ?? '')
    .replace(/([?&](?:token|key)=)[^&\s"']+/gi, '$1<redacted>')
    .replace(/Bearer\s+[^\s"']+/gi, 'Bearer <redacted>')
    .replace(/eyJ[A-Za-z0-9._-]+/g, '<redacted-jwt>');
}

module.exports = {
  OPERATION_DEADLINES,
  buildAdvance,
  buildReplace,
  buildSetLamp,
  buildSetTemperature,
  buildStop,
  playbackUrl,
  responseStatus,
  scrub,
  semanticRoutes,
};
