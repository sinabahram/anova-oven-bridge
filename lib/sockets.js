'use strict';

const crypto = require('node:crypto');
const { mismatchPaths, TELEMETRY_PATH_TOKENS } = require('./operations.js');

const CONFLICT_PATH_LIMIT = 8;
// Bounded diagnostic history of same-timestamp conflicts. Unlike
// `conflictPaths`, it is NOT cleared by the next accepted frame, so the exact
// cause survives recovery and the owner's recovery-budget latch. Entries carry
// static allowlisted paths, the app/pat source pair and timestamps only.
const CONFLICT_HISTORY_LIMIT = 8;

function canonical(value) {
  if (Array.isArray(value)) return value.map(canonical);
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.keys(value).sort().map((key) => [key, canonical(value[key])]));
  }
  return value;
}

function digest(state) {
  return crypto.createHash('sha256').update(JSON.stringify(canonical(state))).digest('hex');
}

// Root `systemInfo` connection-envelope fields. They describe the cloud link,
// are only ever read for informational connectivity attributes, and were
// observed (live, sanitized) to differ between the app and PAT copies of one
// device timestamp with no other differing fields reported. Exactly these three
// keys at exactly this location are excluded from the device-conflict
// decision; nothing else is, and only when the rest is exactly equal.
const CONNECTION_METADATA_KEYS = Object.freeze(['online', 'lastConnectedTimestamp', 'lastDisconnectedTimestamp']);

function withoutConnectionMetadata(state) {
  if (!state || typeof state !== 'object' || Array.isArray(state)) return state;
  const info = state.systemInfo;
  if (!info || typeof info !== 'object' || Array.isArray(info)) return state;
  const stripped = { ...info };
  for (const key of CONNECTION_METADATA_KEYS) delete stripped[key];
  return { ...state, systemInfo: stripped };
}

// True only when the two same-timestamp states are exactly equal apart from
// the connection metadata keys above. A missing or non-object `systemInfo` on
// either side, or any other differing key, is a genuine conflict.
function metadataOnlyDifference(state, retained) {
  const left = withoutConnectionMetadata(state);
  const right = withoutConnectionMetadata(retained);
  if (left === state || right === retained) return false; // no root systemInfo object to strip
  return digest(left) === digest(right);
}

class SourceReducer {
  constructor() {
    this.latest = null;
    this.timestampMs = null;
    this.latestDigest = null;
    this.source = null;
    this.conflict = false;
    this.conflictTimestampMs = null;
    this.conflictPaths = [];
    this.conflictHistory = [];
    this.conflictCount = 0;
    // Bounded, sanitized observation of metadata-only same-timestamp frames:
    // a counter plus the latest source, device timestamp and static paths.
    this.metadataOnly = { count: 0, latest: null };
    this.sourceFresh = { app: null, pat: null };
  }

  // Record one conflict observation. Equal-timestamp repeats with the same
  // path set and source pair coalesce into the latest entry (`repeats`), so a
  // chatty transport cannot flush earlier distinct causes out of the bound.
  recordConflict(source, timestampMs, paths) {
    this.conflictCount += 1;
    const last = this.conflictHistory[this.conflictHistory.length - 1];
    const samePaths = last && last.paths.length === paths.length && last.paths.every((p, i) => p === paths[i]);
    if (last && !last.recovered && last.device_timestamp_ms === timestampMs &&
        last.incoming_source === source && last.retained_source === this.source && samePaths) {
      last.repeats += 1;
      last.last_observed_at_ms = Date.now();
      return;
    }
    this.conflictHistory.push({
      device_timestamp_ms: timestampMs,
      incoming_source: source,
      retained_source: this.source,
      paths: [...paths],
      repeats: 1,
      observed_at_ms: Date.now(),
      last_observed_at_ms: Date.now(),
      recovered: null,
    });
    if (this.conflictHistory.length > CONFLICT_HISTORY_LIMIT) {
      this.conflictHistory.splice(0, this.conflictHistory.length - CONFLICT_HISTORY_LIMIT);
    }
  }

  // Telemetry integrity is a property of the device timeline, not of any
  // credential: a digest conflict is two different states for one device
  // timestamp. Strictly newer accepted state is the only thing that resolves
  // it, and the result says so (`recovered`) so the owner can run a bounded
  // recovery. `liveness` marks any valid, identified frame - accepted, stale or
  // duplicate - because it proves the transport delivers, independently of
  // whether the device timestamp is advancing.
  accept(source, state) {
    if (!['app', 'pat'].includes(source)) return { status: 'source_invalid' };
    const timestampMs = Date.parse(state && state.updatedTimestamp);
    if (!Number.isFinite(timestampMs)) return { status: 'timestamp_invalid' };
    const nextDigest = digest(state);
    this.sourceFresh[source] = timestampMs;
    if (this.timestampMs !== null && timestampMs < this.timestampMs) return { status: 'stale', liveness: true };
    if (this.timestampMs !== null && timestampMs === this.timestampMs) {
      if (nextDigest === this.latestDigest) return { status: 'duplicate', liveness: true };
      if (metadataOnlyDifference(state, this.latest)) {
        // Connection-envelope churn, not device-state divergence: transport
        // liveness only. The retained state, device freshness, operations and
        // the owner's conflict/recovery bookkeeping are all left untouched.
        const paths = [...new Set([
          ...mismatchPaths(state, this.latest, '', [], TELEMETRY_PATH_TOKENS),
          ...mismatchPaths(this.latest, state, '', [], TELEMETRY_PATH_TOKENS),
        ])].slice(0, CONFLICT_PATH_LIMIT);
        this.metadataOnly.count += 1;
        this.metadataOnly.latest = {
          incoming_source: source,
          retained_source: this.source,
          device_timestamp_ms: timestampMs,
          paths,
          observed_at_ms: Date.now(),
        };
        return { status: 'metadata_only', liveness: true, metadata_paths: [...paths] };
      }
      this.conflict = true;
      this.conflictTimestampMs = timestampMs;
      // Static, allowlisted field paths where the two same-timestamp states
      // disagree; no values and no identifier keys ever leave the reducer.
      // Compare both directions: command matching intentionally visits expected
      // fields only, while telemetry additions and removals both explain conflict.
      // Telemetry vocabulary names the disagreeing keys the normalizer reads;
      // the comparison and the bound are unchanged.
      this.conflictPaths = [...new Set([
        ...mismatchPaths(state, this.latest, '', [], TELEMETRY_PATH_TOKENS),
        ...mismatchPaths(this.latest, state, '', [], TELEMETRY_PATH_TOKENS),
      ])].slice(0, CONFLICT_PATH_LIMIT);
      this.recordConflict(source, timestampMs, this.conflictPaths);
      return { status: 'telemetry_conflict', liveness: false, conflict_paths: [...this.conflictPaths] };
    }
    const recovered = this.conflict && this.conflictTimestampMs !== null && timestampMs > this.conflictTimestampMs;
    if (recovered) {
      // Keep the evidence: which source delivered the strictly newer frame.
      const last = this.conflictHistory[this.conflictHistory.length - 1];
      if (last && !last.recovered) last.recovered = { source, device_timestamp_ms: timestampMs };
    }
    this.latest = state;
    this.timestampMs = timestampMs;
    this.latestDigest = nextDigest;
    this.source = source;
    this.conflict = false;
    this.conflictTimestampMs = null;
    this.conflictPaths = [];
    return { status: 'accepted', liveness: true, recovered };
  }

  snapshot() {
    return {
      state: this.latest,
      timestamp_ms: this.timestampMs,
      digest: this.latestDigest,
      source: this.source,
      conflict: this.conflict,
      conflict_timestamp_ms: this.conflictTimestampMs,
      conflict_paths: [...this.conflictPaths],
      conflict_count: this.conflictCount,
      metadata_only: {
        count: this.metadataOnly.count,
        latest: this.metadataOnly.latest ? { ...this.metadataOnly.latest, paths: [...this.metadataOnly.latest.paths] } : null,
      },
      conflict_history: this.conflictHistory.map((entry) => ({
        ...entry,
        paths: [...entry.paths],
        recovered: entry.recovered ? { ...entry.recovered } : null,
      })),
      source_fresh: { ...this.sourceFresh },
    };
  }
}

class SocketOwner {
  constructor(name) {
    this.name = name;
    this.socket = null;
  }

  current() {
    return this.socket;
  }

  replace(next) {
    const previous = this.socket;
    if (previous === next) return next;
    this.socket = next || null;
    if (previous) {
      previous.onopen = null;
      previous.onmessage = null;
      previous.onerror = null;
      previous.onclose = null;
      try {
        previous.close();
      } catch {
        // The abandoned transport is already closed.
      }
      try {
        if (typeof previous.terminate === 'function') previous.terminate();
      } catch {
        // Native WebSocket has no terminate; ws may already be gone.
      }
    }
    return this.socket;
  }

  close() {
    this.replace(null);
  }
}

module.exports = { CONNECTION_METADATA_KEYS, SocketOwner, SourceReducer, digest };
