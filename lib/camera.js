'use strict';

const { spawn } = require('node:child_process');
const { playbackUrl: extractUrl } = require('./protocol.js');

const KEEPALIVE_MS = 50_000;
const IDLE_CLOSE_MS = 30_000;
const HARD_CAP_MS = 15 * 60_000;

// A worker that already told us why it is unusable keeps that reason: "it exited"
// is true but useless next to "the account has no camera subscription".
const DIAGNOSED_REASONS = ['subscription_required', 'worker_error'];

class CameraManager {
  constructor(options) {
    this.sendCommand = options.sendCommand;
    this.cookerId = options.cookerId;
    this.workerPath = options.workerPath;
    this.pythonPath = options.pythonPath;
    this.spawn = options.spawn || spawn;
    this.worker = null;
    this.streaming = false;
    this.frame = null;
    this.waiters = [];
    this.viewers = 0;
    this.reason = 'idle';
    this.keepalive = null;
    this.idleTimer = null;
    this.hardCap = null;
    this.closing = null;
    this.detachHandlers = null;
    this.opening = null;
    this.keepalivePending = null;
    // One live-stream session owes the oven exactly one STOP, and only once a
    // START has actually handed back a signed URL.
    this.stopOwed = false;
  }

  // One session at a time: concurrent viewers share the single opening in
  // flight, and a viewer arriving mid-teardown waits for it rather than sending
  // a START that would race the STOP still going out.
  async ensure() {
    while (this.closing) await this.closing.catch(() => {});
    if (this.worker) return;
    if (this.opening) return this.opening;
    this.opening = this.open().finally(() => {
      this.opening = null;
    });
    return this.opening;
  }

  async open() {
    const response = await this.sendCommand('CMD_APO_START_LIVE_STREAM');
    const signedUrl = extractUrl(response);
    if (!signedUrl) {
      this.reason = response && response.status === 403 ? 'subscription_required' : 'provisioning_failed';
      throw new Error(this.reason);
    }
    this.stopOwed = true;
    const child = this.spawn(this.pythonPath, [this.workerPath], {
      stdio: ['pipe', 'pipe', 'pipe'],
      shell: false,
      windowsHide: true,
    });
    this.worker = child;
    child.stdin.end(`${JSON.stringify({ url: signedUrl })}\n`);
    let buffered = '';
    child.stdout.setEncoding('utf8');
    const onData = (chunk) => {
      // Only the child this manager is currently running speaks for it.
      if (this.worker !== child) return;
      buffered += chunk;
      const lines = buffered.split('\n');
      buffered = lines.pop();
      for (const line of lines) this.handleWorkerLine(line);
    };
    child.stdout.on('data', onData);
    child.stderr.resume();
    const onExit = () => {
      // Only the current child speaks for this manager, and only until it dies.
      if (this.worker !== child) return;
      this.detachWorker();
      this.worker = null;
      this.streaming = false;
      this.frame = null;
      this.reason = DIAGNOSED_REASONS.includes(this.reason) ? this.reason : 'worker_exited';
      this.clearTimers();
      // A viewer waiting on a frame that can no longer arrive learns now, not at
      // its own timeout; the viewer count itself is the caller's to unwind.
      this.rejectWaiters(this.reason);
      if (this.closing) return;
      // The child is gone: nothing to signal, nothing to wait for, no restart.
      this.closing = this.cleanup(null).finally(() => {
        this.closing = null;
      });
    };
    child.once('exit', onExit);
    this.detachHandlers = () => {
      child.stdout.removeListener('data', onData);
      child.removeListener('exit', onExit);
    };
    this.keepalive = setInterval(() => {
      // A tick that belongs to a dead session, a session being torn down, or a
      // keepalive that has not answered yet sends nothing and waits its turn.
      if (this.worker !== child || this.closing || this.keepalivePending) return;
      const pending = this.sendCommand('CMD_APO_START_LIVE_STREAM').then(
        () => {},
        () => {},
      );
      this.keepalivePending = pending;
      pending.then(() => {
        if (this.keepalivePending === pending) this.keepalivePending = null;
      });
    }, KEEPALIVE_MS);
    this.hardCap = setTimeout(() => this.close('hard_cap'), HARD_CAP_MS);
  }

  detachWorker() {
    if (this.detachHandlers) this.detachHandlers();
    this.detachHandlers = null;
  }

  clearTimers() {
    if (this.keepalive) clearInterval(this.keepalive);
    if (this.idleTimer) clearTimeout(this.idleTimer);
    if (this.hardCap) clearTimeout(this.hardCap);
    this.keepalive = null;
    this.idleTimer = null;
    this.hardCap = null;
  }

  rejectWaiters(reason) {
    const waiters = this.waiters.splice(0);
    for (const waiter of waiters) {
      clearTimeout(waiter.timer);
      waiter.reject(new Error(reason));
    }
  }

  // The one teardown path both an explicit close and a worker death go through.
  // `child` is null when the process has already exited.
  async cleanup(child) {
    if (child) {
      child.kill('SIGTERM');
      await new Promise((resolve) => {
        const timeout = setTimeout(resolve, 2_000);
        child.once('exit', () => {
          clearTimeout(timeout);
          resolve();
        });
      });
    }
    // A keepalive START still in flight would otherwise land after the STOP and
    // quietly revive the session; let it settle first, however it settles.
    if (this.keepalivePending) await this.keepalivePending;
    this.keepalivePending = null;
    // Worker owns bounded WHEP DELETE cleanup before exit. The oven session is
    // this manager's debt: consumed atomically so it is paid at most once.
    const owed = this.stopOwed;
    this.stopOwed = false;
    if (!owed) return;
    try {
      await this.sendCommand('CMD_APO_STOP_LIVE_STREAM');
    } catch {
      // Safety cleanup is best effort and does not busy-loop.
    }
  }

  handleWorkerLine(line) {
    let event;
    try {
      event = JSON.parse(line);
    } catch {
      return;
    }
    if (event.type === 'ready') {
      this.streaming = true;
      this.reason = 'streaming';
    } else if (event.type === 'frame' && typeof event.jpeg === 'string') {
      this.frame = Buffer.from(event.jpeg, 'base64');
      const waiters = this.waiters.splice(0);
      for (const waiter of waiters) {
        clearTimeout(waiter.timer);
        waiter.resolve(this.frame);
      }
    } else if (event.type === 'error') {
      this.reason = event.reason === 'subscription_required' ? 'subscription_required' : 'worker_error';
    }
  }

  async snapshot(timeoutMs = 15_000) {
    this.viewers += 1;
    try {
      await this.ensure();
      if (this.frame) return this.frame;
      return await new Promise((resolve, reject) => {
        const waiter = { resolve, reject, timer: null };
        waiter.timer = setTimeout(() => {
          const index = this.waiters.indexOf(waiter);
          if (index !== -1) this.waiters.splice(index, 1);
          reject(new Error('snapshot_timeout'));
        }, timeoutMs);
        this.waiters.push(waiter);
      });
    } finally {
      this.viewers -= 1;
      this.scheduleIdleClose();
    }
  }

  async addViewer() {
    this.viewers += 1;
    if (this.idleTimer) clearTimeout(this.idleTimer);
    this.idleTimer = null;
    await this.ensure();
  }

  removeViewer() {
    this.viewers = Math.max(0, this.viewers - 1);
    this.scheduleIdleClose();
  }

  scheduleIdleClose() {
    if (this.viewers !== 0 || this.idleTimer || !this.worker) return;
    this.idleTimer = setTimeout(() => this.close('idle'), IDLE_CLOSE_MS);
  }

  // Every caller of an in-flight close waits on that same teardown, and the
  // reason that started it is the reason that sticks.
  close(reason = 'closed') {
    if (this.closing) return this.closing;
    this.reason = reason;
    this.closing = this.teardown(reason).finally(() => {
      this.closing = null;
    });
    return this.closing;
  }

  async teardown(reason) {
    // A START already in flight will produce a worker and a stoppable session;
    // let it land so this teardown closes the session it is about to open.
    if (this.opening) await this.opening.catch(() => {});
    // Detach before signalling: the exit this close is about to cause is not an
    // unexpected death, and must not re-enter teardown.
    const child = this.worker;
    this.detachWorker();
    this.worker = null;
    this.streaming = false;
    this.frame = null;
    this.reason = reason;
    this.clearTimers();
    this.rejectWaiters(reason);
    await this.cleanup(child);
  }
}

module.exports = { CameraManager, HARD_CAP_MS, IDLE_CLOSE_MS, KEEPALIVE_MS };
