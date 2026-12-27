/* Batch session: the one owner of the active Batch in the browser. It follows the event stream, reloads the
 * Batch, counts the elapsed time, holds the screen lock and remembers the id. The page asks it to do things
 * and shows its state.
 *
 * Methods reach state through `this` only, so that Alpine's proxy sees every change. */
window.Metadata = window.Metadata || {};

window.Metadata.createBatchSession = function createBatchSession({
  apiFetch = (url, options) => window.Metadata.apiFetch(url, options),
  EventSourceImpl = window.EventSource,
  clock = {
    now: () => Date.now(),
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (timer) => clearTimeout(timer),
    setInterval: (fn, ms) => setInterval(fn, ms),
    clearInterval: (timer) => clearInterval(timer),
  },
  storage = {
    getItem: (key) => sessionStorage.getItem(key),
    setItem: (key, value) => sessionStorage.setItem(key, value),
    removeItem: (key) => sessionStorage.removeItem(key),
  },
  screenLock,
}) {
  const STORAGE_KEY = 'metadata_active_batch_id';
  const RUNNING = ['pending', 'processing'];
  const POLL_MS = 2500;
  const DEBOUNCE_MS = 600;
  const MAX_PAUSE_MS = 30000;
  const FAILURES_BEFORE_ERROR = 5;
  const MAX_RECONNECTS = 5;
  const isRunning = (batch) => Boolean(batch) && RUNNING.includes(batch.status);

  return {
    // State the page reads.
    batch: null,
    elapsedText: '',
    error: '',
    signedOut: false,
    /** Called with the Batch when a Batch that was running has finished. */
    onFinished: null,

    batchId: '',
    // Goes up with every change. An answer to a request made before it moved is dropped.
    version: 0,
    changingVersion: -1,
    reloadingVersion: -1,
    reloadAgain: false,
    reloadFailures: 0,
    reloadTimer: null,
    streamNo: 0,
    streamBatchId: '',
    eventSource: null,
    reconnects: 0,
    reconnectTimer: null,
    elapsedTimer: null,
    holdingScreen: false,
    cancelPending: false,

    get canceling() {
      return this.cancelPending || Boolean(isRunning(this.batch) && this.batch.cancel_requested);
    },

    rememberedId() {
      try {
        return storage.getItem(STORAGE_KEY) || '';
      } catch {
        return '';
      }
    },

    /** Show a Batch that the server already has, such as after a page reload. */
    async resume(batchId) {
      this._invalidate();
      this.batchId = batchId;
      this._remember(batchId);
      await this._reload();
    },

    /** Make `batch` the active Batch. */
    adopt(batch) {
      this._invalidate();
      this._show(batch);
    },

    /**
     * Submit, Retry, Regenerate or Cancel: `request` resolves to the changed Batch.
     * Returns false when a newer change made this one out of date; its result and its error are dropped.
     */
    async change(request) {
      const version = this._invalidate();
      this.changingVersion = version;
      await this._holdScreen();
      let batch = null;
      let failure = null;
      try {
        batch = await request();
      } catch (e) {
        failure = e;
      }
      if (version !== this.version) return false;
      this.changingVersion = -1;
      if (failure) {
        if (failure.status === 401) {
          this._signOut();
        } else {
          if (!isRunning(this.batch)) this._releaseScreen();
          await this._reload();
        }
        throw failure;
      }
      const again = this.reloadAgain;
      this.reloadAgain = false;
      this._show(batch);
      if (again && isRunning(this.batch)) this._reload();
      return true;
    },

    async cancel() {
      if (!isRunning(this.batch) || this.canceling) return false;
      const { id } = this.batch;
      this.cancelPending = true;
      try {
        return await this.change(() => apiFetch(`/api/v1/batches/${id}/cancel`, { method: 'POST' }));
      } finally {
        this.cancelPending = false;
      }
    },

    /** "New Batch": stop following and forget the Batch. */
    close() {
      this._invalidate();
      this.changingVersion = -1;
      this.reloadAgain = false;
      this.reloadFailures = 0;
      this.cancelPending = false;
      this._stop();
      this.batch = null;
      this.batchId = '';
      this.error = '';
      this.signedOut = false;
      try { storage.removeItem(STORAGE_KEY); } catch {}
    },

    _remember(batchId) {
      try { storage.setItem(STORAGE_KEY, batchId); } catch {}
    },

    _invalidate() {
      if (this.reloadTimer || this.reloadingVersion === this.version) this.reloadAgain = true;
      this._clearReloadTimer();
      this.version += 1;
      return this.version;
    },

    _show(batch) {
      const wasRunning = this.batch?.id === batch.id && isRunning(this.batch);
      if (this.batch && this.batch.id === batch.id) this._keepWaiting(batch);
      this.batch = batch;
      this.batchId = batch.id;
      this._remember(batch.id);
      this.error = '';
      this.signedOut = false;
      this.reloadFailures = 0;
      if (isRunning(batch)) {
        this._follow();
        return;
      }
      this._stop();
      if (wasRunning && this.onFinished) this.onFinished(this.batch);
    },

    /** The server does not store that an Item waits for a slot: only the stream says so. */
    _keepWaiting(batch) {
      const waiting = new Set((this.batch.items || []).filter((it) => it.waiting).map((it) => it.id));
      for (const item of batch.items || []) {
        if (item.status === 'processing' && waiting.has(item.id)) item.waiting = true;
      }
    },

    _follow() {
      this._holdScreen();
      if (this.streamBatchId !== this.batchId) {
        this._closeStream();
        this.reconnects = 0;
        this._openStream();
      }
      this._tick();
      if (!this.elapsedTimer) this.elapsedTimer = clock.setInterval(() => this._tick(), 250);
    },

    _stop() {
      this._clearReloadTimer();
      this._closeStream();
      if (this.elapsedTimer) clock.clearInterval(this.elapsedTimer);
      this.elapsedTimer = null;
      this.elapsedText = '';
      this._releaseScreen();
    },

    _holdScreen() {
      if (this.holdingScreen) return undefined;
      this.holdingScreen = true;
      return screenLock.start();
    },

    _releaseScreen() {
      if (!this.holdingScreen) return;
      this.holdingScreen = false;
      screenLock.stop();
    },

    /** Time since the run started. A Batch that is only waiting has none. */
    _tick() {
      const started = Date.parse(this.batch?.started_at || '');
      if (!Number.isFinite(started)) {
        this.elapsedText = '';
        return;
      }
      const sec = Math.max(0, (clock.now() - started) / 1000);
      if (sec < 60) {
        this.elapsedText = `${sec.toFixed(1)}s`;
        return;
      }
      const mins = String(Math.floor(sec / 60)).padStart(2, '0');
      const rem = String(Math.floor(sec % 60)).padStart(2, '0');
      this.elapsedText = `${mins}:${rem}`;
    },

    async _reload() {
      const batchId = this.batchId;
      const version = this.version;
      if (!batchId) return;
      if (this.changingVersion === version || this.reloadingVersion === version) {
        this.reloadAgain = true;
        return;
      }
      this._clearReloadTimer();
      this.reloadingVersion = version;
      this.reloadAgain = false;
      let latest = null;
      let failure = null;
      try {
        latest = await apiFetch(`/api/v1/batches/${batchId}`);
      } catch (e) {
        failure = e;
      }
      if (version !== this.version) return;
      this.reloadingVersion = -1;
      if (failure) {
        this._reloadFailed(failure);
        return;
      }
      const recovered = this.reloadFailures > 0;
      const again = this.reloadAgain;
      this._show(latest);
      if (!isRunning(this.batch)) return;
      if (recovered && !this.eventSource && !this.reconnectTimer) {
        this.reconnects = 0;
        this._openStream();
      }
      if (again) this._scheduleReload(0);
      else if (!this.eventSource) this._scheduleReload(POLL_MS);
    },

    _reloadFailed(failure) {
      if (failure.status === 401) {
        this._signOut();
        return;
      }
      if (failure.status === 404) {
        const wasShown = Boolean(this.batch);
        this.close();
        if (wasShown) this.error = 'This Batch is no longer available.';
        return;
      }
      this.reloadFailures += 1;
      if (this.reloadFailures >= FAILURES_BEFORE_ERROR) {
        this.error = 'Cannot reach the server to update this Batch. Check your connection, then reload the page.';
        this._releaseScreen();
      }
      this._clearReloadTimer();
      this._scheduleReload(Math.min(1000 * 2 ** (this.reloadFailures - 1), MAX_PAUSE_MS));
    },

    _signOut() {
      this._invalidate();
      this.reloadAgain = false;
      this._stop();
      this.signedOut = true;
      this.error = 'Your sign-in has expired. Sign in again to continue.';
    },

    _scheduleReload(pauseMs) {
      if (this.reloadTimer) return;
      this.reloadTimer = clock.setTimeout(() => {
        this.reloadTimer = null;
        this._reload();
      }, pauseMs);
    },

    _clearReloadTimer() {
      if (this.reloadTimer) clock.clearTimeout(this.reloadTimer);
      this.reloadTimer = null;
    },

    _openStream() {
      const batchId = this.batchId;
      this.streamNo += 1;
      const stream = this.streamNo;
      const source = new EventSourceImpl(`/api/v1/batches/${batchId}/events`);
      this.eventSource = source;
      this.streamBatchId = batchId;
      source.onopen = () => {
        if (stream !== this.streamNo) return;
        this.reconnects = 0;
        // Events sent while there was no connection are gone.
        this._reload();
      };
      source.onmessage = (event) => {
        if (stream !== this.streamNo) return;
        this.reconnects = 0;
        let message = null;
        try { message = JSON.parse(event.data); } catch {}
        this._apply(message);
      };
      source.onerror = () => {
        source.close();
        if (stream !== this.streamNo) return;
        this.eventSource = null;
        // Without the stream nothing would take the flag back; the next heartbeat restores it.
        for (const item of this.batch?.items || []) item.waiting = false;
        if (!isRunning(this.batch)) return;
        this._scheduleReload(POLL_MS);
        if (this.reconnects >= MAX_RECONNECTS) return;
        const pause = Math.min(1000 * 2 ** this.reconnects, 10000);
        this.reconnects += 1;
        this.reconnectTimer = clock.setTimeout(() => {
          this.reconnectTimer = null;
          if (isRunning(this.batch)) this._openStream();
        }, pause);
      };
    },

    _closeStream() {
      this.streamNo += 1;
      this.streamBatchId = '';
      if (this.eventSource) this.eventSource.close();
      this.eventSource = null;
      if (this.reconnectTimer) clock.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    },

    _apply(message) {
      const batch = this.batch;
      if (!message || !batch || batch.id !== this.streamBatchId) return;
      if (message.type === 'progress') {
        batch.completed_items = message.completed ?? batch.completed_items;
        batch.failed_items = message.failed ?? batch.failed_items;
        batch.canceled_items = message.canceled ?? batch.canceled_items;
        if (RUNNING.includes(message.status)) batch.status = message.status;
        if (batch.status === 'processing' && !batch.started_at) this._scheduleReload(DEBOUNCE_MS);
      } else if (message.type === 'item') {
        const item = (batch.items || []).find((it) => it.id === message.item_id);
        if (item) {
          item.status = message.status || item.status;
          item.error_message = message.error || '';
          item.waiting = Boolean(message.waiting);
        }
        if (['completed', 'failed', 'canceled'].includes(message.status)) this._scheduleReload(DEBOUNCE_MS);
      } else if (message.type === 'batch') {
        // A final status is shown only with the Items that go with it, so it waits for the reload.
        if (RUNNING.includes(message.status)) batch.status = message.status;
        this._reload();
      }
    },
  };
};
