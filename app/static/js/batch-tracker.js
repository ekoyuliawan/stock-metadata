/* SSE mission-control stream tracker with exponential backoff and error-only fallback polling. */
window.Metadata = window.Metadata || {};

window.Metadata.createBatchStreamTracker = function createBatchStreamTracker({
  getBatch,
  isRunning,
  isTerminal,
  onReload,
  onStopWakeLock,
  onElapsed,
}) {
  return {
    eventSource: null,
    pollTimer: null,
    sseReconnectTimer: null,
    reloadDebounceTimer: null,
    elapsedTimer: null,
    batchStartedAt: 0,
    sseRetries: 0,

    startElapsed(createdAtIso) {
      this.stopElapsed();
      const createdMs = createdAtIso ? Date.parse(createdAtIso) : NaN;
      this.batchStartedAt = Number.isFinite(createdMs) ? Math.min(createdMs, Date.now()) : Date.now();
      const tick = () => {
        const sec = Math.max(0, (Date.now() - this.batchStartedAt) / 1000);
        if (sec < 60) {
          onElapsed(`${sec.toFixed(1)}s`);
          return;
        }
        const mins = Math.floor(sec / 60);
        const rem = Math.floor(sec % 60);
        onElapsed(`${String(mins).padStart(2, '0')}:${String(rem).padStart(2, '0')}`);
      };
      tick();
      this.elapsedTimer = setInterval(tick, 250);
    },

    stopElapsed() {
      if (this.elapsedTimer) {
        clearInterval(this.elapsedTimer);
        this.elapsedTimer = null;
      }
    },

    stopPolling() {
      if (this.pollTimer) {
        clearInterval(this.pollTimer);
        this.pollTimer = null;
      }
    },

    startFallbackPolling(batchId) {
      const batch = getBatch();
      if (this.pollTimer || !batch || batch.id !== batchId || !isRunning()) return;
      this.pollTimer = setInterval(() => {
        const cur = getBatch();
        if (!cur || cur.id !== batchId || !isRunning()) {
          this.stop();
          return;
        }
        onReload(batchId);
      }, 2500);
    },

    scheduleReload(batchId, delayMs = 600) {
      if (this.reloadDebounceTimer) clearTimeout(this.reloadDebounceTimer);
      this.reloadDebounceTimer = setTimeout(() => {
        this.reloadDebounceTimer = null;
        if (getBatch()?.id === batchId) onReload(batchId);
      }, delayMs);
    },

    async applyEvent(msg, batchId) {
      const batch = getBatch();
      if (!msg || !batch || batch.id !== batchId) return;
      if (msg.type === 'progress') {
        batch.completed_items = msg.completed ?? batch.completed_items;
        batch.failed_items = msg.failed ?? batch.failed_items;
        batch.canceled_items = msg.canceled ?? batch.canceled_items;
        return;
      }
      if (msg.type === 'item') {
        const target = (batch.items || []).find((it) => it.id === msg.item_id);
        if (target) {
          target.status = msg.status || target.status;
          target.error_message = msg.error || '';
        }
        if (msg.status === 'completed' || msg.status === 'failed') {
          this.scheduleReload(batchId, 600);
        }
        return;
      }
      if (msg.type === 'batch') {
        batch.status = msg.status || batch.status;
        if (isTerminal(msg.status)) {
          if (this.reloadDebounceTimer) {
            clearTimeout(this.reloadDebounceTimer);
            this.reloadDebounceTimer = null;
          }
          await onReload(batchId);
        }
      }
    },

    open(batchId) {
      if (this.eventSource) this.eventSource.close();
      const es = new EventSource(`/api/v1/batches/${batchId}/events`);
      this.eventSource = es;
      es.onopen = () => {
        this.sseRetries = 0;
        this.stopPolling();
      };
      es.onmessage = async (ev) => {
        this.sseRetries = 0;
        this.stopPolling();
        let msg = null;
        try { msg = JSON.parse(ev.data); } catch {}
        await this.applyEvent(msg, batchId);
      };
      es.onerror = () => {
        es.close();
        if (this.eventSource === es) this.eventSource = null;
        const cur = getBatch();
        if (!cur || cur.id !== batchId || !isRunning()) return;
        this.startFallbackPolling(batchId);
        if (this.sseRetries >= 5) return;
        const delay = Math.min(1000 * Math.pow(2, this.sseRetries), 10000);
        this.sseRetries += 1;
        this.sseReconnectTimer = setTimeout(() => {
          if (getBatch()?.id === batchId && isRunning()) this.open(batchId);
        }, delay);
      };
    },

    start(batchId) {
      this.stop();
      this.sseRetries = 0;
      const batch = getBatch();
      if (batch && isTerminal(batch.status)) {
        if (onStopWakeLock) onStopWakeLock();
        return;
      }
      this.startElapsed(batch?.created_at);
      this.open(batchId);
    },

    stop() {
      this.stopElapsed();
      this.stopPolling();
      if (this.eventSource) {
        this.eventSource.close();
        this.eventSource = null;
      }
      if (this.sseReconnectTimer) {
        clearTimeout(this.sseReconnectTimer);
        this.sseReconnectTimer = null;
      }
      if (this.reloadDebounceTimer) {
        clearTimeout(this.reloadDebounceTimer);
        this.reloadDebounceTimer = null;
      }
    },
  };
};
