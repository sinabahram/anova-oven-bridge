'use strict';

const crypto = require('node:crypto');
const { semanticRoutes } = require('./protocol.js');
const {
  normalizeAdjust, normalizeCookSpec, normalizeLamp, normalizeTemperature, normalizeTimer,
} = require('./presets.js');

// Small typed bodies: the route's `typed` name selects the normalizer and the
// field the validated body is handed on under.
const TYPED_BODIES = Object.freeze({
  temperature: { normalize: normalizeTemperature, fallback: 'temperature_invalid' },
  adjust: { normalize: normalizeAdjust, fallback: 'adjust_invalid' },
  timer: { normalize: normalizeTimer, fallback: 'timer_invalid' },
  lamp: { normalize: normalizeLamp, fallback: 'lamp_invalid' },
});

const MAX_BODY = 8192;

function sourceAddress(address) {
  return typeof address === 'string' && address.startsWith('::ffff:') ? address.slice(7) : address;
}

function safeEqual(leftValue, rightValue) {
  const left = Buffer.from(String(leftValue || ''), 'utf8');
  const right = Buffer.from(String(rightValue || ''), 'utf8');
  if (left.length !== right.length) {
    crypto.timingSafeEqual(crypto.createHash('sha256').update(left).digest(), crypto.createHash('sha256').update(right).digest());
    return false;
  }
  return left.length > 0 && crypto.timingSafeEqual(left, right);
}

function validateRequest(spec, config) {
  const allowedSources = [config.source, config.localSource].filter(Boolean);
  if (!allowedSources.includes(sourceAddress(spec.source))) return { status: 403, reason: 'source_forbidden' };
  const route = semanticRoutes().find((candidate) => candidate.path === spec.path);
  if (!route) return { status: 404, reason: 'unknown_endpoint' };
  if (spec.method !== 'POST') return { status: 405, reason: 'method_not_allowed' };
  if (!safeEqual(spec.authorization, `Bearer ${config.token}`)) return { status: 401, reason: 'unauthorized' };
  if (String(spec.contentType || '').toLowerCase() !== 'application/json') {
    return { status: 415, reason: 'content_type_required' };
  }
  if (spec.preliminary === true) {
    return { status: 200, reason: 'accepted', operation: route.operation };
  }
  const bodyText = String(spec.body || '');
  if (Buffer.byteLength(bodyText, 'utf8') > MAX_BODY) return { status: 413, reason: 'body_too_large' };
  let body;
  try {
    body = JSON.parse(bodyText);
  } catch {
    return { status: 400, reason: 'invalid_json' };
  }
  if (typeof route.typed === 'string') {
    const kind = TYPED_BODIES[route.typed];
    try {
      return {
        status: 200,
        reason: 'accepted',
        operation: route.operation,
        wait: route.wait,
        [route.typed]: kind.normalize(body),
      };
    } catch (error) {
      return { status: 400, reason: error && error.code ? error.code : kind.fallback };
    }
  }
  if (route.typed) {
    try {
      return {
        status: 200,
        reason: 'accepted',
        operation: route.operation,
        wait: route.wait,
        cook: normalizeCookSpec(body),
      };
    } catch (error) {
      return { status: 400, reason: error && error.code ? error.code : 'cook_spec_invalid' };
    }
  }
  if (!body || typeof body !== 'object' || Array.isArray(body) || Object.keys(body).length !== 0) {
    return { status: 400, reason: 'body_must_be_empty_object' };
  }
  const result = { status: 200, reason: 'accepted', operation: route.operation };
  if (route.preset) result.preset = route.preset;
  return result;
}

module.exports = { MAX_BODY, sourceAddress, validateRequest };
