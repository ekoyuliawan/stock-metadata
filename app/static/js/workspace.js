/* Shared Metadata helpers: CSRF fetch, toasts, labels, copy/busy trackers. */
const _metadataRoot = typeof window !== 'undefined' ? window : globalThis;
_metadataRoot.Metadata = Object.assign(_metadataRoot.Metadata || {}, (() => {
  if (
    typeof HTMLInputElement !== 'undefined' &&
    typeof document !== 'undefined' &&
    !('switch' in HTMLInputElement.prototype)
  ) {
    document.documentElement.classList.add('no-native-switch');
  }

  let uiLabels = {};

  function setLabels(map) {
    if (map && typeof map === 'object') {
      uiLabels = map;
    }
  }

  function formatLabel(group, value) {
    if (value === null || value === undefined || value === '') return '';
    const raw = String(value).trim();
    const mapped = uiLabels?.[group]?.[raw.toLowerCase()];
    if (mapped) return mapped;
    return raw.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
  }

  function getCookie(name) {
    const m = document.cookie.match(new RegExp('(?:^|; )' + name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '=([^;]*)'));
    return m ? decodeURIComponent(m[1]) : '';
  }

  async function apiFetch(url, options = {}) {
    const headers = new Headers(options.headers || {});
    const method = (options.method || 'GET').toUpperCase();
    if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) {
      const csrf = getCookie('metadata_csrf');
      if (csrf) headers.set('X-CSRF-Token', csrf);
    }
    if (options.json !== undefined) {
      headers.set('Content-Type', 'application/json');
      options.body = JSON.stringify(options.json);
      delete options.json;
    }
    const resp = await fetch(url, { credentials: 'same-origin', ...options, headers });
    const text = await resp.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = text; }
    if (!resp.ok) {
      const msg = data?.error?.message || data?.detail || `Request failed (${resp.status})`;
      const err = new Error(msg);
      err.status = resp.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function toast(message, kind = 'info') {
    window.dispatchEvent(new CustomEvent('metadata-toast', { detail: { message, kind } }));
  }

  async function copyText(text, options = {}) {
    try {
      await navigator.clipboard.writeText(text || '');
      if (!options.silent) toast('Copied to clipboard', 'success');
      return true;
    } catch {
      toast('Clipboard permission denied', 'error');
      return false;
    }
  }

  function formatMetadataBundle(item) {
    if (!item) return '';
    const contentTypeLabel = formatLabel('content_type', item.content_type) || item.content_type || '';
    const cat = item.category_id ? `${item.category} (#${item.category_id})` : (item.category || '');
    return [
      `Title: ${item.title || ''}`,
      `Keywords: ${item.keywords || ''}`,
      `Category: ${cat}`,
      `Content Type: ${contentTypeLabel}`,
    ].join('\n');
  }

  function humanizeModelLabel(modelId) {
    if (!modelId) return '';
    const raw = String(modelId).trim().replace(/^models\//i, '');
    const stripped = raw.includes('/') ? raw.slice(raw.lastIndexOf('/') + 1) : raw;
    const acronyms = new Set(['gpt', 'glm', 'ai', 'vl', 'pro', 'o1', 'o3', 'r1']);
    return stripped
      .split(/[-_]+/)
      .filter(Boolean)
      .map((part) => {
        const lower = part.toLowerCase();
        if (acronyms.has(lower)) return lower.toUpperCase();
        if (/^v\d+(\.\d+)?$/i.test(part) || /^\d+(\.\d+)?$/.test(part)) return part;
        return lower.charAt(0).toUpperCase() + lower.slice(1);
      })
      .join(' ');
  }

  function localizeTimestamps(root = document) {
    const scope = root && typeof root.querySelectorAll === 'function' ? root : document;
    scope.querySelectorAll('time[data-utc]').forEach((el) => {
      const iso = el.dataset.utc;
      if (!iso) return;
      const date = new Date(iso);
      if (Number.isNaN(date.getTime())) return;
      const includeSeconds = el.dataset.seconds === '1';
      try {
        const fmt = new Intl.DateTimeFormat(undefined, {
          year: 'numeric',
          month: 'short',
          day: '2-digit',
          hour: '2-digit',
          minute: '2-digit',
          ...(includeSeconds ? { second: '2-digit' } : {}),
        });
        el.textContent = fmt.format(date);
        const utcLabel = el.dataset.utcDisplay || iso;
        el.title = `UTC: ${utcLabel}`;
      } catch {
        // Keep server-rendered UTC fallback cleanly if Intl formatting fails.
      }
    });
    scope.querySelectorAll('[data-tz-header]').forEach((th) => {
      th.textContent = 'Date (Local)';
    });
  }

  function setupDialogBackdropDismiss(dialog) {
    if (!dialog || dialog.dataset.backdropBound === '1') return;
    dialog.dataset.backdropBound = '1';
    if ('closedBy' in HTMLDialogElement.prototype) return;
    const isOutside = (e) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    dialog.addEventListener('pointerdown', (e) => {
      pressedOutside = isOutside(e);
    });
    dialog.addEventListener('pointerup', (e) => {
      if (pressedOutside && isOutside(e) && dialog.open) {
        dialog.close('');
      }
      pressedOutside = false;
    });
  }

  function confirm({
    title = 'Confirm action',
    message = 'Are you sure you want to continue?',
    confirmLabel = 'Confirm',
    cancelLabel = 'Cancel',
    danger = false,
  } = {}) {
    const dialog = document.getElementById('metadata-confirm-dialog');
    if (!dialog || typeof dialog.showModal !== 'function') {
      return Promise.resolve(window.confirm(message));
    }
    setupDialogBackdropDismiss(dialog);
    const titleEl = document.getElementById('metadata-confirm-title');
    const descEl = document.getElementById('metadata-confirm-desc');
    const cancelBtn = document.getElementById('metadata-confirm-cancel');
    const okBtn = document.getElementById('metadata-confirm-ok');
    if (titleEl) titleEl.textContent = title;
    if (descEl) descEl.textContent = message;
    if (cancelBtn) cancelBtn.textContent = cancelLabel;
    if (okBtn) {
      okBtn.textContent = confirmLabel;
      okBtn.classList.toggle('ds-btn-danger', Boolean(danger));
      okBtn.classList.toggle('ds-btn-primary', !danger);
    }
    dialog.returnValue = '';
    return new Promise((resolve) => {
      dialog.addEventListener(
        'close',
        () => {
          const accepted = dialog.returnValue === 'confirm';
          dialog.returnValue = '';
          resolve(accepted);
        },
        { once: true }
      );
      dialog.showModal();
      if (danger && cancelBtn) {
        cancelBtn.focus();
      } else if (okBtn) {
        okBtn.focus();
      }
    });
  }

  function readJsonScript(id, fallback = {}) {
    const el = document.getElementById(id);
    if (!el || !el.textContent) return fallback;
    try {
      return JSON.parse(el.textContent);
    } catch {
      return fallback;
    }
  }

  function createCopyTracker(timeoutMs = 1800) {
    return {
      copiedKey: '',
      _copiedTimer: null,
      async copyField(key, text) {
        const ok = await copyText(text);
        if (!ok) return;
        this.copiedKey = key;
        if (this._copiedTimer) clearTimeout(this._copiedTimer);
        this._copiedTimer = setTimeout(() => {
          if (this.copiedKey === key) this.copiedKey = '';
        }, timeoutMs);
      },
    };
  }

  function formatError(code, fallbackMessage) {
    const map = {
      all_models_exhausted:
        'All available AI models in this tier are currently busy or unreachable. Your credits were automatically refunded — try Retry Failed or use BYOK.',
      provider_rejected:
        'The AI provider rejected this request. Try switching models or adjusting your prompt context.',
      unsupported_media:
        'The selected AI model does not support this media format. Switch to a vision-capable model or use Text Concept mode.',
      asset_expired:
        'The temporary preview expired after 30 minutes. Please add the file again in a new batch.',
      storage_error:
        'Temporary preview storage is unavailable. Any reserved credits were automatically refunded — please retry shortly.',
      timeout:
        'Processing timed out waiting for the AI provider. Your credits were refunded — try another model or Retry Failed.',
      interrupted:
        'Processing was interrupted. Your reserved credits were refunded — click Retry Failed to continue.',
      model_missing:
        'The selected model is no longer active. Please pick another ready model.',
    };
    if (code && map[code]) return map[code];
    return fallbackMessage || 'Processing failed. Reserved credits were refunded.';
  }

  function createBusyTracker() {
    return {
      busyMap: {},
      isBusy(key) {
        return Boolean(this.busyMap[key]);
      },
      async withBusy(key, fn) {
        if (this.busyMap[key]) return { ran: false, result: undefined };
        this.busyMap[key] = true;
        try {
          return { ran: true, result: await fn() };
        } finally {
          delete this.busyMap[key];
        }
      },
    };
  }

  function alertClassForTest(res) {
    if (!res) return '';
    if (res.status === 'healthy' || (res.success && !res.status)) return 'ds-alert-success';
    if (res.status === 'degraded') return 'ds-alert-warning';
    return 'ds-alert-danger';
  }

  function formatTestHeadline(res) {
    if (!res) return '';
    if (res.status === 'healthy' || res.success) {
      const prefix = res.model_id ? `OK · ${res.model_id}` : 'OK';
      return `${prefix} (${res.latency_ms} ms): ${res.response_text}`;
    }
    return res.error || 'Connection test failed.';
  }

  return {
    getCookie,
    readJsonScript,
    createCopyTracker,
    createBusyTracker,
    apiFetch,
    toast,
    copyText,
    formatMetadataBundle,
    humanizeModelLabel,
    localizeTimestamps,
    alertClassForTest,
    formatTestHeadline,
    confirm,
    formatError,
    setLabels,
    formatLabel,
    setupDialogBackdropDismiss,
  };
})());
