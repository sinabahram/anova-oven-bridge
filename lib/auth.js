'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const DEFAULT_EXPECTED = Object.freeze({ projectId: 'anova-app', audience: 'anova-app' });
const FIREBASE_TOKEN_ENDPOINT = 'https://securetoken.googleapis.com/v1/token';
const DEFAULT_ENROLLMENT_HELPER = path.join(__dirname, '..', 'bin', 'anova-oven-auth-enroll');

class AuthError extends Error {
  constructor(code) {
    super(code);
    this.name = 'AuthError';
    this.code = code;
  }
}

function fail(code) {
  throw new AuthError(code);
}

function exactMode(stat, expected) {
  return (stat.mode & 0o777) === expected;
}

function validateParent(filePath, expectedUid = process.getuid()) {
  const parent = path.dirname(filePath);
  let stat;
  try {
    stat = fs.lstatSync(parent);
  } catch {
    fail('credential_directory_missing');
  }
  if (stat.isSymbolicLink() || !stat.isDirectory()) fail('credential_directory_invalid');
  if (stat.uid !== expectedUid) fail('credential_owner_invalid');
  if (!exactMode(stat, 0o700)) fail('credential_directory_mode_invalid');
  return parent;
}

function openCredential(filePath, expectedUid = process.getuid()) {
  validateParent(filePath, expectedUid);
  let lstat;
  try {
    lstat = fs.lstatSync(filePath);
  } catch (error) {
    if (error && error.code === 'ENOENT') fail('credential_missing');
    fail('credential_invalid');
  }
  if (lstat.isSymbolicLink()) fail('credential_symlink_rejected');
  if (!lstat.isFile()) fail('credential_not_regular');
  const flags = fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0);
  let fd;
  try {
    fd = fs.openSync(filePath, flags);
    const stat = fs.fstatSync(fd);
    if (!stat.isFile()) fail('credential_not_regular');
    if (stat.uid !== expectedUid) fail('credential_owner_invalid');
    if (!exactMode(stat, 0o600)) fail('credential_mode_invalid');
    return fd;
  } catch (error) {
    if (fd !== undefined) fs.closeSync(fd);
    if (error instanceof AuthError) throw error;
    if (error && error.code === 'ELOOP') fail('credential_symlink_rejected');
    fail('credential_invalid');
  }
}

function loadCredential(filePath, expectedUid = process.getuid()) {
  const fd = openCredential(filePath, expectedUid);
  try {
    let payload;
    try {
      payload = JSON.parse(fs.readFileSync(fd, 'utf8'));
    } catch {
      fail('credential_malformed');
    }
    if (
      !payload ||
      payload.schema_version !== 1 ||
      typeof payload.refresh_token !== 'string' ||
      payload.refresh_token.length < 8 ||
      !Number.isSafeInteger(payload.generation) ||
      payload.generation < 1
    ) {
      fail('credential_malformed');
    }
    return { refreshToken: payload.refresh_token, generation: payload.generation };
  } finally {
    fs.closeSync(fd);
  }
}

function validateExistingTarget(filePath, expectedUid) {
  try {
    const fd = openCredential(filePath, expectedUid);
    fs.closeSync(fd);
  } catch (error) {
    if (error && error.code === 'credential_missing') return;
    throw error;
  }
}

function saveCredential(filePath, refreshToken, generation, nowIso = new Date().toISOString(), expectedUid = process.getuid()) {
  const parent = validateParent(filePath, expectedUid);
  validateExistingTarget(filePath, expectedUid);
  if (typeof refreshToken !== 'string' || refreshToken.length < 8 || /[\r\n]/.test(refreshToken)) {
    fail('credential_malformed');
  }
  if (!Number.isSafeInteger(generation) || generation < 1) fail('credential_malformed');
  const payload = `${JSON.stringify({
    schema_version: 1,
    refresh_token: refreshToken,
    generation,
    rotated_at: nowIso,
  })}\n`;
  const temporary = path.join(parent, `.${path.basename(filePath)}.${crypto.randomBytes(16).toString('hex')}.tmp`);
  let fd;
  try {
    fd = fs.openSync(temporary, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL | (fs.constants.O_NOFOLLOW || 0), 0o600);
    fs.writeFileSync(fd, payload, { encoding: 'utf8' });
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = undefined;
    fs.renameSync(temporary, filePath);
    const directoryFd = fs.openSync(parent, fs.constants.O_RDONLY | (fs.constants.O_DIRECTORY || 0));
    try {
      fs.fsyncSync(directoryFd);
    } finally {
      fs.closeSync(directoryFd);
    }
  } catch (error) {
    if (fd !== undefined) fs.closeSync(fd);
    try {
      fs.unlinkSync(temporary);
    } catch {
      // Nothing was published.
    }
    if (error instanceof AuthError) throw error;
    fail('credential_persistence_failed');
  }
  return { generation };
}

function decodeJwtPayload(token) {
  if (typeof token !== 'string') fail('id_token_malformed');
  const parts = token.split('.');
  if (parts.length !== 3 || !parts[1]) fail('id_token_malformed');
  try {
    return JSON.parse(Buffer.from(parts[1], 'base64url').toString('utf8'));
  } catch {
    fail('id_token_malformed');
  }
}

function validateIdToken(token, expected = DEFAULT_EXPECTED, nowSeconds = Math.floor(Date.now() / 1000)) {
  const claims = decodeJwtPayload(token);
  if (claims.aud !== expected.audience) fail('id_token_audience_invalid');
  if (claims.iss !== `https://securetoken.google.com/${expected.projectId}`) fail('id_token_issuer_invalid');
  if (!Number.isFinite(claims.iat) || !Number.isFinite(claims.exp) || claims.exp <= claims.iat) {
    fail('id_token_malformed');
  }
  if (claims.iat > nowSeconds + 600 || claims.exp > nowSeconds + 7200 || claims.exp < nowSeconds - 600) {
    fail('clock_invalid');
  }
  const lifetimeSeconds = claims.exp - nowSeconds;
  if (lifetimeSeconds < 120) fail('id_token_lifetime_insufficient');
  return { expiresAt: claims.exp, lifetimeSeconds };
}

async function acceptRefreshResponse(current, response, options) {
  if (!response || typeof response.id_token !== 'string') fail('refresh_response_malformed');
  const expected = options.expected || DEFAULT_EXPECTED;
  const validated = validateIdToken(response.id_token, expected, options.now);
  const expiresIn = Number(response.expires_in);
  if (!Number.isFinite(expiresIn) || expiresIn < 120 || Math.abs(expiresIn - validated.lifetimeSeconds) > 600) {
    fail('refresh_response_malformed');
  }
  let generation = current.generation;
  const rotated = response.refresh_token;
  if (typeof rotated === 'string' && rotated && rotated !== current.refreshToken) {
    generation += 1;
    const persist = options.persist || ((target, token, nextGeneration, iso, uid) =>
      saveCredential(target, token, nextGeneration, iso, uid));
    try {
      persist(options.path, rotated, generation, new Date(options.now * 1000).toISOString(), options.uid);
    } catch {
      fail('refresh_rotation_persistence_failed');
    }
  }
  return { idToken: response.id_token, expiresAt: validated.expiresAt, generation };
}

function loadPublicApiKey(helperPath = DEFAULT_ENROLLMENT_HELPER) {
  let source;
  try {
    source = fs.readFileSync(helperPath, 'utf8');
  } catch {
    fail('firebase_configuration_unavailable');
  }
  const match = source.match(/^FIREBASE_API_KEY = ["']([^"']+)["']$/m);
  if (!match || !match[1] || !match[1].startsWith('AIza')) fail('firebase_configuration_unavailable');
  return match[1];
}

async function refreshCredential(filePath, options = {}) {
  const current = loadCredential(filePath, options.uid);
  const apiKey = options.apiKey || loadPublicApiKey(options.helperPath);
  const fetchImpl = options.fetchImpl || globalThis.fetch;
  const body = new URLSearchParams({
    grant_type: 'refresh_token',
    refresh_token: current.refreshToken,
  }).toString();
  let response;
  try {
    response = await fetchImpl(`${FIREBASE_TOKEN_ENDPOINT}?key=${encodeURIComponent(apiKey)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body,
      signal: AbortSignal.timeout(options.timeoutMs || 20_000),
    });
  } catch {
    fail('refresh_unavailable');
  }
  if (!response.ok) {
    try {
      await response.arrayBuffer();
    } catch {
      // Provider body is deliberately discarded and never logged.
    }
    if ([400, 401, 403].includes(response.status)) fail('refresh_invalid_grant');
    fail('refresh_unavailable');
  }
  let payload;
  try {
    payload = await response.json();
  } catch {
    fail('refresh_response_malformed');
  }
  return acceptRefreshResponse(current, payload, {
    path: filePath,
    uid: options.uid,
    now: options.now === undefined ? Math.floor(Date.now() / 1000) : options.now,
    expected: options.expected || DEFAULT_EXPECTED,
    persist: options.persist,
  });
}

module.exports = {
  AuthError,
  DEFAULT_EXPECTED,
  FIREBASE_TOKEN_ENDPOINT,
  acceptRefreshResponse,
  loadCredential,
  loadPublicApiKey,
  refreshCredential,
  saveCredential,
  validateIdToken,
};
