import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { numberHelpers } from './number_helpers.mjs';

const METADATA_JS_PATH = path.resolve(process.cwd(), 'app/static/js/pages/metadata.js');
const WORKSPACE_JS_PATH = path.resolve(process.cwd(), 'app/static/js/workspace.js');
const SESSION_JS_PATH = path.resolve(process.cwd(), 'app/static/js/batch-session.js');

function loadWorkspaceMetadata() {
  const source = fs.readFileSync(WORKSPACE_JS_PATH, 'utf8');
  const windowObj = {};
  const sandbox = {
    window: windowObj,
    document: {
      documentElement: { classList: { add() {} } },
      cookie: '',
    },
    setTimeout,
    clearTimeout,
  };
  vm.runInNewContext(source, sandbox, { filename: WORKSPACE_JS_PATH });
  return windowObj.Metadata;
}

function createDialogStub() {
  return {
    open: false,
    showCalls: 0,
    closeCalls: 0,
    showModal() {
      this.open = true;
      this.showCalls += 1;
    },
    close() {
      this.open = false;
      this.closeCalls += 1;
    },
  };
}

function createWorkspaceHarness({ boot = {}, apiFetchImpl = null } = {}) {
  const source = fs.readFileSync(METADATA_JS_PATH, 'utf8');
  const backdropBound = [];
  const apiCalls = [];
  let wakeStarts = 0;
  let wakeStops = 0;
  const toasts = [];
  const startedTrackIds = [];
  const headerEl = { textContent: '' };
  const listeners = {};
  const objectUrls = { created: [], revoked: [] };

  class StubEventSource {
    constructor(url) {
      startedTrackIds.push(url.split('/').at(-2));
    }

    close() {}
  }

  class StubWakeLockGuard {
    async start() {
      wakeStarts += 1;
    }
    async stop() {
      wakeStops += 1;
    }
  }

  const windowObj = {
    addEventListener(type, fn) {
      listeners[type] = fn;
    },
    EventSource: StubEventSource,
    Metadata: {
      ...numberHelpers(),
      readJsonScript() {
        return boot;
      },
      WakeLockGuard: StubWakeLockGuard,
      async prepareMediaForUpload(file) {
        return { blob: { preparedFrom: file.name }, mime: 'image/jpeg' };
      },
      formatMetadataBundle(item) {
        return `Title: ${item.title}`;
      },
      createCopyTracker() {
        return { copiedKey: '', copyField() {} };
      },
      setupDialogBackdropDismiss(dialog) {
        backdropBound.push(dialog);
      },
      async apiFetch(url, opts) {
        apiCalls.push({ url, opts });
        if (apiFetchImpl) return apiFetchImpl(url, opts);
        return {};
      },
      toast(message, type) {
        toasts.push({ message, type });
      },
      formatLabel(_g, v) {
        return String(v || '');
      },
      showCreditBalance(balance) {
        headerEl.textContent = balance;
      },
    },
  };

  const sandbox = {
    window: windowObj,
    document: {
      querySelector() {
        return null;
      },
    },
    URL: {
      createObjectURL(blob) {
        const url = `blob:${blob.preparedFrom ? `prepared-${blob.preparedFrom}` : blob.name}`;
        objectUrls.created.push(url);
        return url;
      },
      revokeObjectURL(url) {
        objectUrls.revoked.push(url);
      },
    },
    sessionStorage: {
      getItem() {
        return '';
      },
      setItem() {},
      removeItem() {},
    },
    // Timers never fire here; `batch_session.test.mjs` drives the clock.
    setTimeout: () => 1,
    clearTimeout() {},
    setInterval: () => 1,
    clearInterval() {},
  };

  vm.runInNewContext(fs.readFileSync(SESSION_JS_PATH, 'utf8'), sandbox, { filename: SESSION_JS_PATH });
  vm.runInNewContext(source, sandbox, { filename: METADATA_JS_PATH });
  const app = windowObj.workspaceApp();
  const fallbackDialog = createDialogStub();
  const regenerateDialog = createDialogStub();
  app.$refs = { fallbackDialog, regenerateDialog };

  return {
    app,
    fallbackDialog,
    regenerateDialog,
    backdropBound,
    apiCalls,
    toasts,
    startedTrackIds,
    headerEl,
    listeners,
    objectUrls,
    getWakeCounts: () => ({ wakeStarts, wakeStops }),
  };
}

test('canRegenerate and remainingRegenerations reflect batch eligibility states', () => {
  const { app } = createWorkspaceHarness();

  // No active batch
  assert.equal(app.canRegenerate(), false);
  assert.equal(app.remainingRegenerations(), 0);

  // Running text batch -> false even if flag were true
  app.batchSession.adopt({
    id: 'b-run',
    input_mode: 'text',
    status: 'processing',
    total_items: 1,
    regen_count: 0,
    max_regenerations: 3,
    regenerable_items: 1,
    can_regenerate: false,
  });
  assert.equal(app.canRegenerate(), false);
  assert.equal(app.remainingRegenerations(), 3);

  // Completed text batch with 2 regenerations used -> 1 left
  app.batchSession.adopt({
    id: 'b-text',
    input_mode: 'text',
    status: 'completed',
    total_items: 1,
    regen_count: 2,
    max_regenerations: 3,
    regenerable_items: 1,
    can_regenerate: true,
  });
  assert.equal(app.canRegenerate(), true);
  assert.equal(app.remainingRegenerations(), 1);
  assert.equal(app.isPartialRegenerate(), false);

  // Regen-capped text batch
  app.activeBatch.regen_count = 3;
  app.activeBatch.can_regenerate = false;
  assert.equal(app.canRegenerate(), false);
  assert.equal(app.remainingRegenerations(), 0);

  // Partial media batch with 1 live preview out of 3
  app.batchSession.adopt({
    id: 'b-partial',
    input_mode: 'media',
    status: 'partial_failure',
    total_items: 3,
    regen_count: 1,
    max_regenerations: 3,
    regenerable_items: 1,
    can_regenerate: true,
  });
  assert.equal(app.canRegenerate(), true);
  assert.equal(app.remainingRegenerations(), 2);
  assert.equal(app.isPartialRegenerate(), true);
});

test('showPurgedMediaNote displays only for terminal media batches with zero regenerable items under cap', () => {
  const { app } = createWorkspaceHarness();

  // Completed media batch (all Temporary Previews Purged) -> true
  app.batchSession.adopt({
    input_mode: 'media',
    status: 'completed',
    total_items: 2,
    regen_count: 0,
    max_regenerations: 3,
    regenerable_items: 0,
    can_regenerate: false,
  });
  assert.equal(app.showPurgedMediaNote(), true);

  // Failed/canceled media batch where all previews reached Expiry -> true
  app.activeBatch.status = 'failed';
  assert.equal(app.showPurgedMediaNote(), true);
  app.activeBatch.status = 'canceled';
  assert.equal(app.showPurgedMediaNote(), true);

  // Media batch still running -> false
  app.activeBatch.status = 'processing';
  assert.equal(app.showPurgedMediaNote(), false);

  // Partial media batch with live previews -> false
  app.activeBatch.status = 'partial_failure';
  app.activeBatch.regenerable_items = 1;
  assert.equal(app.showPurgedMediaNote(), false);

  // Media batch that reached regen cap -> false
  app.activeBatch.status = 'completed';
  app.activeBatch.regenerable_items = 0;
  app.activeBatch.regen_count = 3;
  assert.equal(app.showPurgedMediaNote(), false);

  // Text Concept batch -> false
  app.batchSession.adopt({
    input_mode: 'text',
    status: 'completed',
    total_items: 1,
    regen_count: 0,
    max_regenerations: 3,
    regenerable_items: 0,
    can_regenerate: false,
  });
  assert.equal(app.showPurgedMediaNote(), false);
});

test('openRegenerateModal selects batch model when accessible, falls back when locked, and binds backdrop dismiss', async () => {
  const models = [
    { id: 'm-lite', label: 'Gemini Lite', provider_name: 'Google Gemini', tier: 'lite', locked: false, is_default: true, platform: true, credit_cost: 1, supports_vision: true },
    { id: 'm-flash', label: 'Gemini Flash', provider_name: 'Google Gemini', tier: 'flash', locked: false, is_default: false, platform: true, credit_cost: 2, supports_vision: true },
    { id: 'm-pro', label: 'Claude Pro', provider_name: 'Anthropic', tier: 'pro', locked: true, is_default: false, platform: true, credit_cost: 5, supports_vision: true },
  ];
  const { app, fallbackDialog, regenerateDialog, backdropBound } = createWorkspaceHarness({
    boot: { models, userCredits: 20 },
  });

  await app.init();
  assert.ok(backdropBound.includes(fallbackDialog));
  assert.ok(backdropBound.includes(regenerateDialog));
  assert.deepEqual(
    app.regenerateChoices().map((m) => m.id),
    ['m-lite', 'm-flash'],
  );

  // When not regenerable, openRegenerateModal is a no-op.
  app.batchSession.adopt({
    id: 'b-purged',
    input_mode: 'media',
    status: 'completed',
    model_row_id: 'm-flash',
    can_regenerate: false,
    regenerable_items: 0,
    regen_count: 0,
    max_regenerations: 3,
  });
  app.openRegenerateModal();
  assert.equal(regenerateDialog.open, false);

  // Defaults to batch's current model when unlocked.
  app.activeBatch.can_regenerate = true;
  app.activeBatch.regenerable_items = 1;
  app.openRegenerateModal();
  assert.equal(regenerateDialog.open, true);
  assert.equal(app.regenerateModelId, 'm-flash');

  app.closeRegenerateModal();
  assert.equal(regenerateDialog.open, false);

  // Falls back to unlocked selectedModelId when batch's model is locked.
  app.activeBatch.model_row_id = 'm-pro';
  app.openRegenerateModal();
  assert.equal(regenerateDialog.open, true);
  assert.equal(app.regenerateModelId, 'm-lite');
});

test('submitRegenerate posts model_row_id, closes modal, starts tracking, refreshes credits, and handles 409', async () => {
  const models = [
    { id: 'm-lite', label: 'Gemini Lite', provider_name: 'Google Gemini', tier: 'lite', locked: false, is_default: true, platform: true, credit_cost: 1, supports_vision: true },
  ];
  let failWith409 = false;
  const { app, regenerateDialog, apiCalls, startedTrackIds, headerEl, getWakeCounts } = createWorkspaceHarness({
    boot: { models, userCredits: 20 },
    apiFetchImpl(url, opts) {
      if (url === '/api/v1/batches/b-1/regenerate' && opts?.method === 'POST') {
        if (failWith409) {
          const err = new Error('Source files were deleted after processing for privacy.');
          err.status = 409;
          throw err;
        }
        return {
          id: 'b-1',
          input_mode: 'text',
          status: 'pending',
          model_row_id: opts.json.model_row_id,
          regen_count: 1,
          max_regenerations: 3,
          regenerable_items: 1,
          can_regenerate: false,
        };
      }
      if (url === '/api/v1/auth/me') {
        return { credit_balance: 19 };
      }
      if (url === '/api/v1/batches/b-1') {
        return {
          id: 'b-1',
          input_mode: 'media',
          status: 'failed',
          regen_count: 0,
          max_regenerations: 3,
          regenerable_items: 0,
          can_regenerate: false,
        };
      }
      return {};
    },
  });

  app.batchSession.adopt({
    id: 'b-1',
    input_mode: 'text',
    status: 'completed',
    model_row_id: 'm-lite',
    regen_count: 0,
    max_regenerations: 3,
    regenerable_items: 1,
    can_regenerate: true,
  });
  app.openRegenerateModal();
  assert.equal(regenerateDialog.open, true);

  await app.submitRegenerate();
  assert.equal(regenerateDialog.open, false);
  assert.equal(app.regeneratingBatch, false);
  assert.equal(app.activeBatch.status, 'pending');
  assert.equal(app.activeBatch.regen_count, 1);
  assert.deepEqual(startedTrackIds, ['b-1']);
  assert.equal(app.userCredits, 19);
  assert.equal(headerEl.textContent, 19);
  assert.equal(apiCalls[0].url, '/api/v1/batches/b-1/regenerate');
  assert.equal(apiCalls[0].opts.method, 'POST');
  assert.equal(apiCalls[0].opts.json.model_row_id, 'm-lite');

  // 409 conflict path: closes modal, sets errorMsg, stops wakeLock, reloads batch to sync eligibility.
  failWith409 = true;
  app.batchSession.adopt({
    id: 'b-1',
    input_mode: 'media',
    status: 'failed',
    model_row_id: 'm-lite',
    regen_count: 0,
    max_regenerations: 3,
    regenerable_items: 1,
    can_regenerate: true,
  });
  app.openRegenerateModal();
  await app.submitRegenerate();
  assert.equal(regenerateDialog.open, false);
  assert.match(app.errorMsg, /deleted after processing/i);
  assert.equal(app.activeBatch.can_regenerate, false);
  assert.equal(app.activeBatch.regenerable_items, 0);
  assert.ok(getWakeCounts().wakeStops >= 1);
});

test('formatMetadataBundle uses Content Type label and UI_LABELS content_type group', () => {
  const Metadata = loadWorkspaceMetadata();
  Metadata.setLabels({
    content_type: {
      photos: 'Photos',
      illustrations: 'Illustrations',
      vectors: 'Vectors',
      videos: 'Videos',
    },
    input_mode: {
      media: 'Media',
      text: 'Text Concept',
    },
  });

  const bundle = Metadata.formatMetadataBundle({
    title: 'Flat vector business icon set on clean white background',
    keywords: 'vector, icon, business, minimalist',
    category: 'Graphic Resources',
    category_id: 8,
    content_type: 'Vectors',
  });

  assert.equal(
    bundle,
    [
      'Title: Flat vector business icon set on clean white background',
      'Keywords: vector, icon, business, minimalist',
      'Category: Graphic Resources (#8)',
      'Content Type: Vectors',
    ].join('\n'),
  );
  assert.doesNotMatch(bundle, /Media Type:/);
});

test('formatMetadataBundle formats all four canonical Content Types and falls back when labels unset', () => {
  const Metadata = loadWorkspaceMetadata();
  for (const contentType of ['Photos', 'Illustrations', 'Vectors', 'Videos']) {
    const out = Metadata.formatMetadataBundle({
      title: 'Sample title',
      keywords: 'sample, keyword',
      category: 'Business',
      category_id: 3,
      content_type: contentType,
    });
    assert.match(out, new RegExp(`Content Type: ${contentType}$`));
  }
});

test('Retry is offered only for failed Items whose source is still available', async () => {
  let latest = null;
  const { app, fallbackDialog } = createWorkspaceHarness({
    apiFetchImpl(url) {
      if (url === '/api/v1/batches/b-1/retry-failed') {
        const err = new Error('No failed Items can be retried.');
        err.status = 409;
        throw err;
      }
      return url === '/api/v1/batches/b-1' ? latest : {};
    },
  });
  const batch = {
    id: 'b-1', input_mode: 'media', status: 'partial_failure', total_items: 4,
    completed_items: 1, failed_items: 3, retryable_items: 2, regenerable_items: 2,
    regen_count: 0, max_regenerations: 3,
  };

  app.batchSession.adopt({ ...batch });
  assert.equal(app.canRetryFailed(), true);
  assert.equal(app.isPartialRetry(), true);
  assert.equal(app.showPurgedMediaNote(), false);

  app.batchSession.adopt({ ...batch, retryable_items: 3 });
  assert.equal(app.isPartialRetry(), false);
  app.batchSession.adopt({ ...batch, status: 'processing' });
  assert.equal(app.canRetryFailed(), false);

  // Previews expired while the page was open: the 409 refreshes the Batch and hides Retry.
  app.batchSession.adopt({ ...batch });
  latest = { ...batch, retryable_items: 0, regenerable_items: 0, regen_count: 3 };
  app.openFallbackModal();
  assert.equal(fallbackDialog.open, true);
  await app.submitRetryFailed();
  assert.equal(fallbackDialog.open, false);
  assert.equal(app.canRetryFailed(), false);
  assert.equal(app.showPurgedMediaNote(), true);
  assert.equal(app.errorMsg, 'No failed Items can be retried.');
});

test('a failed Item shows the server message unchanged, with a fallback when there is none', () => {
  const { app } = createWorkspaceHarness();
  const failed = { status: 'failed', error_code: 'all_models_exhausted' };

  assert.equal(app.itemNote({ ...failed, error_message: 'Server said why.' }), 'Server said why.');
  assert.equal(app.itemNote({ ...failed, error_message: '' }), 'Processing failed.');
  assert.equal(app.itemNote({ status: 'processing', waiting: true }), 'Waiting for a slot');
  assert.equal(app.itemNote({ status: 'processing' }), 'Processing...');
});

const textOnly = {
  id: 'm-text', label: 'Text Only', provider_name: 'Mine', tier: 'flash', locked: false, is_default: true,
  platform: false, credit_cost: 0, supports_vision: false,
};
const vision = {
  id: 'm-vision', label: 'Vision', provider_name: 'Google Gemini', tier: 'flash', locked: false, is_default: false,
  platform: true, credit_cost: 2, supports_vision: true,
};

test('initial selection skips a text-only default Model', async () => {
  const { app } = createWorkspaceHarness({ boot: { models: [textOnly, vision] } });
  await app.init();
  assert.equal(app.selectedModelId, 'm-vision');
});

test('switching to media moves a text-only selection with a notice; Text Concept keeps it', async () => {
  const { app, toasts } = createWorkspaceHarness({ boot: { models: [textOnly, vision] } });
  await app.init();

  app.setInputMode('text');
  app.selectedModelId = 'm-text';
  assert.equal(app.canUseModel(textOnly), true);
  app.setInputMode('media');
  assert.equal(app.inputMode, 'media');
  assert.equal(app.selectedModelId, 'm-vision');
  assert.equal(toasts.length, 1);
  assert.equal(toasts[0].type, 'info');
  assert.match(toasts[0].message, /Vision/);

  app.setInputMode('text');
  assert.equal(app.selectedModelId, 'm-vision');
  assert.equal(toasts.length, 1);
});

test('switching to media clears the selection when no Model can read images', async () => {
  const { app, toasts } = createWorkspaceHarness({ boot: { models: [textOnly, { ...vision, locked: true }] } });
  await app.init();
  assert.equal(app.selectedModelId, '');

  app.setInputMode('text');
  app.selectedModelId = 'm-text';
  app.setInputMode('media');
  assert.equal(app.selectedModelId, '');
  assert.match(toasts[0].message, /no available model can read images/i);
});

test('submit validation blocks a text-only Model before any API call', async () => {
  const { app, apiCalls } = createWorkspaceHarness({ boot: { models: [textOnly, vision] } });
  app.selectedModelId = 'm-text';
  app.files = [{ file: { name: 'a.png' } }];

  await app.startGeneration();

  assert.match(app.errorMsg, /text-only/i);
  assert.equal(apiCalls.length, 0);
});

test('Retry and Regenerate choices follow the input mode of the Batch, not of the form', async () => {
  const { app } = createWorkspaceHarness({ boot: { models: [textOnly, vision], userCredits: 20 } });
  await app.init();
  const ids = (models) => Array.from(models, (m) => m.id);
  const batch = {
    id: 'b-1', input_mode: 'media', status: 'failed', failed_items: 1, retryable_items: 1,
    regenerable_items: 1, can_regenerate: true, model_row_id: 'm-text',
  };

  app.setInputMode('text');
  app.selectedModelId = 'm-text';
  app.batchSession.adopt({ ...batch });
  assert.deepEqual(ids(app.manualFallbackChoices()), ['m-vision']);
  assert.deepEqual(ids(app.regenerateChoices()), ['m-vision']);
  app.openRegenerateModal();
  assert.equal(app.regenerateModelId, 'm-vision');

  app.setInputMode('media');
  app.batchSession.adopt({ ...batch, input_mode: 'text' });
  assert.deepEqual(ids(app.manualFallbackChoices()), ['m-text', 'm-vision']);
  assert.deepEqual(ids(app.regenerateChoices()), ['m-text', 'm-vision']);

});

test('Retry does not preselect a Model that cannot be used for the Batch', () => {
  const { app } = createWorkspaceHarness({ boot: { models: [textOnly] } });
  app.selectedModelId = 'm-text';
  app.batchSession.adopt({ id: 'b-1', input_mode: 'media', status: 'failed', failed_items: 1, retryable_items: 1 });

  app.openFallbackModal();

  assert.equal(app.fallbackModelId, '');
});

const retryModels = [
  { id: 'm-lite', label: 'Lite', provider_name: 'Google Gemini', tier: 'lite', locked: false, platform: true, credit_cost: 1, supports_vision: true },
  { id: 'm-flash', label: 'Flash', provider_name: 'Google Gemini', tier: 'flash', locked: false, platform: true, credit_cost: 2, supports_vision: true },
  { id: 'm-own', label: 'My Key', provider_name: 'My Proxy', tier: 'flash', locked: false, platform: false, credit_cost: 0, supports_vision: true },
];

function retryBatch(offers) {
  return {
    id: 'b-1', input_mode: 'media', status: 'partial_failure', model_row_id: 'm-flash', total_items: 4,
    completed_items: 1, failed_items: 3, retryable_items: 2,
    items: [{ id: 'i-1', status: 'failed', available_fallbacks: offers }],
  };
}

// The shape the server stores: no price, and the Provider under `provider`.
const offer = (id) => ({ id, label: 'Stored label', tier: 'flash', provider: 'Stored provider' });
const ids = (models) => Array.from(models, (m) => m.id);

function openRetry(offers, models = retryModels) {
  const harness = createWorkspaceHarness({ boot: { models } });
  harness.app.batchSession.adopt(retryBatch(offers));
  harness.app.openFallbackModal();
  return harness.app;
}

test('Retry starts with the Model of the Batch, then the Models of the Fallback Offer', () => {
  const app = openRetry([offer('m-own')]);

  assert.deepEqual(ids(app.manualFallbackChoices()), ['m-flash', 'm-own']);
  assert.equal(app.fallbackModelId, 'm-flash');
});

test('Retry shows Provider, Tier, Credits per Item and the total for the Items that can be retried', () => {
  const app = openRetry([offer('m-own')]);
  const [own, byok] = app.manualFallbackChoices();

  assert.equal(app.modelOptionLabel(own), 'Flash (Google Gemini) [flash · 2 credits]');
  assert.equal(app.modelOptionLabel(byok), 'My Key (My Proxy) [flash · BYOK]');
  assert.equal(app.retryCostLabel(), 'Total: 4 credits for 2 items');
  app.fallbackModelId = 'm-own';
  assert.equal(app.retryCostLabel(), 'Total: 0 credits (BYOK) for 2 items');
});

test('Retry leaves out an offered Model that no longer exists', () => {
  const app = openRetry([offer('m-deleted'), offer('m-lite')]);

  assert.deepEqual(ids(app.manualFallbackChoices()), ['m-flash', 'm-lite']);
});

test('Retry offers every usable Model when there is no Fallback Offer', () => {
  const app = openRetry([], [...retryModels, { ...retryModels[0], id: 'm-locked', locked: true }]);

  assert.deepEqual(ids(app.manualFallbackChoices()), ['m-flash', 'm-lite', 'm-own']);
});

test('a Retry that works clears the error of an earlier try', async () => {
  let works = false;
  const running = { ...retryBatch([]), status: 'pending' };
  const { app } = createWorkspaceHarness({
    boot: { models: retryModels },
    apiFetchImpl(url) {
      if (url.endsWith('/retry-failed')) {
        if (!works) throw Object.assign(new Error('Not enough credits.'), { status: 402 });
        return running;
      }
      return url === '/api/v1/batches/b-1' ? retryBatch([]) : {};
    },
  });
  app.batchSession.adopt(retryBatch([]));
  app.openFallbackModal();
  await app.submitRetryFailed();
  assert.equal(app.bannerMessage(), 'Not enough credits.');

  works = true;
  app.openFallbackModal();
  await app.submitRetryFailed();

  assert.equal(app.bannerMessage(), '');
  assert.equal(app.activeBatch.status, 'pending');
});

test('a canceled Batch says so only when it is finished', async () => {
  const running = { id: 'b-1', input_mode: 'text', status: 'processing', total_items: 1 };
  let latest = { ...running, cancel_requested: true };
  const { app, toasts } = createWorkspaceHarness({
    apiFetchImpl(url) {
      return url.startsWith('/api/v1/batches/b-1') ? latest : {};
    },
  });
  await app.init();
  app.batchSession.adopt(running);
  await app.batchSession.cancel();
  assert.equal(app.cancelingBatch, true);
  assert.equal(toasts.length, 0);

  latest = { ...latest, status: 'canceled' };
  await app.batchSession.cancel(); // a second click does nothing
  await app.batchSession.resume('b-1');

  assert.equal(app.cancelingBatch, false);
  assert.deepEqual(toasts.map((t) => t.message), ['Batch canceled']);
});

/* The gallery screen (issue #94). Values come back from another realm, so compare plain copies. */
const plain = (value) => JSON.parse(JSON.stringify(value));

function fakeFile(name, type, size = 2_000_000) {
  return { name, type, size, slice: () => ({ name }) };
}

const threeFiles = () => [
  fakeFile('dahlia.jpg', 'image/jpeg', 19_084_083),
  fakeFile('icons.svg', '', 40_000),
  fakeFile('waves.mp4', 'video/mp4', 9_000_000),
];

function item(id, name, status = 'pending', extra = {}) {
  return { id, original_filename: name, status, error_message: '', title: '', keywords: '', ...extra };
}

function mediaBatch(id, status, items, extra = {}) {
  const count = (s) => items.filter((it) => it.status === s).length;
  return {
    id, input_mode: 'media', status, model_row_id: 'm-vision', total_items: items.length,
    completed_items: count('completed'), failed_items: count('failed'), canceled_items: count('canceled'),
    retryable_items: count('failed'), regenerable_items: count('failed'), can_regenerate: false,
    regen_count: 0, max_regenerations: 3, items, ...extra,
  };
}

/* Submits the three files from the page and returns the harness with the running Batch. */
async function submitThree() {
  let batch = null;
  const harness = createWorkspaceHarness({
    boot: { models: [vision], userCredits: 20 },
    apiFetchImpl(url, opts) {
      if (url === '/api/v1/assets') return { id: `a-${opts.headers['X-Original-Filename']}` };
      if (url === '/api/v1/batches') {
        batch = mediaBatch('b-own', 'pending', [
          item('i-1', 'dahlia.jpg'), item('i-2', 'icons.svg'), item('i-3', 'waves.mp4'),
        ]);
        return batch;
      }
      return { credit_balance: 14 };
    },
  });
  await harness.app.init();
  harness.app.addFiles(threeFiles());
  await harness.app.startGeneration();
  return harness;
}

test('photos() lists the staged files with a preview where the browser can show one', async () => {
  const { app } = createWorkspaceHarness();
  app.addFiles(threeFiles());

  const photos = plain(app.photos());
  assert.deepEqual(
    photos.map(({ name, size, ext, preview, kind, item: it, state }) => ({ name, size, ext, preview, kind, it, state })),
    [
      { name: 'dahlia.jpg', size: 19_084_083, ext: 'JPG', preview: 'blob:dahlia.jpg', kind: 'photo', it: null, state: 'staged' },
      { name: 'icons.svg', size: 40_000, ext: 'SVG', preview: 'blob:icons.svg', kind: 'vector', it: null, state: 'staged' },
      { name: 'waves.mp4', size: 9_000_000, ext: 'MP4', preview: '', kind: 'video', it: null, state: 'staged' },
    ],
  );
  assert.equal(new Set(photos.map((p) => p.key)).size, 3);
});

test('photos() of a Batch submitted from this page keeps the files, and a video gets its storyboard', async () => {
  const { app } = await submitThree();

  app.activeBatch.items[0].status = 'completed';
  app.activeBatch.items[1].status = 'processing';
  app.activeBatch.items[2].status = 'processing';
  app.activeBatch.items[2].waiting = true;
  const photos = plain(app.photos());

  assert.deepEqual(photos.map((p) => p.state), ['ready', 'running', 'waiting']);
  assert.deepEqual(photos.map((p) => p.preview), ['blob:dahlia.jpg', 'blob:icons.svg', 'blob:prepared-waves.mp4']);
  assert.deepEqual(photos.map((p) => p.size), [19_084_083, 40_000, 9_000_000]);
  assert.deepEqual(photos.map((p) => p.key), ['i-1', 'i-2', 'i-3']);
});

test('photos() of a resumed Batch has no previews and no sizes', () => {
  const { app } = createWorkspaceHarness();
  app.addFiles(threeFiles());
  app.batchSession.adopt(mediaBatch('b-old', 'partial_failure', [
    item('i-1', 'tower.png', 'completed'), item('i-2', 'loop.webm', 'failed'), item('i-3', 'x.jpg', 'canceled'),
  ]));

  const photos = plain(app.photos());

  assert.deepEqual(photos.map((p) => [p.name, p.preview, p.size, p.ext, p.kind, p.state]), [
    ['tower.png', '', null, 'PNG', 'photo', 'ready'],
    ['loop.webm', '', null, 'WEBM', 'video', 'failed'],
    ['x.jpg', '', null, 'JPG', 'photo', 'canceled'],
  ]);
});

test('photos() of a Text Concept is one card, and staging one lists no files', () => {
  const { app } = createWorkspaceHarness();
  app.addFiles(threeFiles());
  app.setInputMode('text');
  assert.deepEqual(plain(app.photos()), []);

  app.batchSession.adopt({ ...mediaBatch('b-text', 'completed', [item('i-t', 'text_concept.txt', 'completed')]), input_mode: 'text' });

  assert.deepEqual(plain(app.photos()).map((p) => [p.name, p.kind, p.preview, p.state]), [
    ['Text concept', 'text', '', 'ready'],
  ]);
});

test('the photo on show follows the Item that finished, until the Contributor picks one', async () => {
  const { app } = await submitThree();
  app.syncSelection();
  assert.equal(app.selectedIndex(), 0);

  app.activeBatch.items[1].status = 'completed';
  app.syncSelection();
  assert.equal(app.selectedIndex(), 1);

  app.select(0);
  app.activeBatch.items[2].status = 'failed';
  app.syncSelection();
  assert.equal(app.selectedIndex(), 0);

  // The next run follows again.
  app.batchSession.adopt(mediaBatch('b-own', 'partial_failure', [
    item('i-1', 'dahlia.jpg', 'completed'), item('i-2', 'icons.svg', 'completed'), item('i-3', 'waves.mp4', 'failed'),
  ]));
  app.syncSelection();
  app.batchSession.adopt(mediaBatch('b-own', 'pending', [
    item('i-1', 'dahlia.jpg', 'completed'), item('i-2', 'icons.svg', 'completed'), item('i-3', 'waves.mp4'),
  ]));
  app.syncSelection();
  app.batchSession.adopt(mediaBatch('b-own', 'completed', [
    item('i-1', 'dahlia.jpg', 'completed'), item('i-2', 'icons.svg', 'completed'), item('i-3', 'waves.mp4', 'completed'),
  ]));
  app.syncSelection();
  assert.equal(app.selectedIndex(), 2);
});

test('a run is announced once when it starts and once when it ends', async () => {
  const { app } = await submitThree();
  app.syncSelection();
  assert.equal(app.announcement, 'Generating metadata for 3 files.');

  app.activeBatch.items[0].status = 'completed';
  app.syncSelection();
  assert.equal(app.announcement, 'Generating metadata for 3 files.');

  app.batchSession.adopt(mediaBatch('b-own', 'partial_failure', [
    item('i-1', 'dahlia.jpg', 'completed'), item('i-2', 'icons.svg', 'completed'), item('i-3', 'waves.mp4', 'failed'),
  ]));
  app.syncSelection();
  assert.equal(app.announcement, '2 of 3 ready, 1 failed');
});

test('previews are revoked on New batch and when the page goes away', async () => {
  const own = await submitThree();
  assert.deepEqual(own.objectUrls.revoked, []);
  own.app.resetWorkspace();
  assert.deepEqual(own.objectUrls.revoked, ['blob:dahlia.jpg', 'blob:icons.svg', 'blob:prepared-waves.mp4']);
  assert.deepEqual(plain(own.app.photos()), []);

  const gone = createWorkspaceHarness();
  await gone.app.init();
  gone.app.addFiles([fakeFile('a.jpg', 'image/jpeg')]);
  gone.listeners.pagehide();
  assert.deepEqual(gone.objectUrls.revoked, ['blob:a.jpg']);
});

test('the list of files cannot change while it is being uploaded', () => {
  const { app } = createWorkspaceHarness();
  app.addFiles([fakeFile('a.jpg', 'image/jpeg')]);
  app.submitting = true;

  app.addFiles([fakeFile('b.jpg', 'image/jpeg')]);
  app.removeFile(0);
  app.clearFiles();

  assert.deepEqual(plain(app.photos()).map((p) => p.name), ['a.jpg']);
});

test('dropping files stages them, is ignored while a Batch runs and starts a new one after it', async () => {
  const { app, toasts } = createWorkspaceHarness();
  app.setInputMode('text');
  app.dropFiles([fakeFile('a.jpg', 'image/jpeg')]);
  assert.equal(app.inputMode, 'media');
  assert.equal(app.files.length, 1);

  app.batchSession.adopt(mediaBatch('b-1', 'processing', [item('i-1', 'a.jpg', 'processing')]));
  app.dropFiles([fakeFile('b.jpg', 'image/jpeg')]);
  assert.equal(app.files.length, 1);
  assert.ok(app.activeBatch);

  app.batchSession.adopt(mediaBatch('b-1', 'completed', [item('i-1', 'a.jpg', 'completed')]));
  app.dropFiles([fakeFile('b.jpg', 'image/jpeg')]);
  assert.equal(app.activeBatch, null);
  assert.deepEqual(plain(app.photos()).map((p) => p.name), ['b.jpg']);
  assert.match(toasts.at(-1).message, /History/);
});

test('the floating menu follows the state of the page', async () => {
  const { app } = createWorkspaceHarness({ boot: { models: [vision] } });
  assert.equal(app.dockState(), 'hidden');

  app.addFiles([fakeFile('a.jpg', 'image/jpeg')]);
  assert.equal(app.dockState(), 'staged');
  app.submitting = true;
  assert.equal(app.dockState(), 'uploading');
  app.submitting = false;

  app.batchSession.adopt(mediaBatch('b-1', 'processing', [item('i-1', 'a.jpg', 'completed'), item('i-2', 'b.jpg', 'processing')]));
  assert.equal(app.dockState(), 'running');
  assert.equal(app.stopProgress(), '1 of 2');
  assert.equal(app.canExport(), false);

  app.batchSession.adopt(mediaBatch('b-1', 'completed', [item('i-1', 'a.jpg', 'completed')]));
  assert.equal(app.dockState(), 'finished');
  assert.equal(app.canExport(), true);
  assert.equal(app.canRetryFailed(), false);
  assert.deepEqual(plain(app.exportLinks()).map((l) => [l.label, l.href, l.download]), [
    ['Adobe Stock', '/api/v1/batches/b-1/export.csv?format=adobe_stock', 'aidoforyou_adobe_stock_b-1.csv'],
    ['Shutterstock', '/api/v1/batches/b-1/export.csv?format=shutterstock', 'aidoforyou_shutterstock_b-1.csv'],
    ['Freepik', '/api/v1/batches/b-1/export.csv?format=freepik', 'aidoforyou_freepik_b-1.csv'],
  ]);

  app.batchSession.adopt(mediaBatch('b-1', 'partial_failure', [item('i-1', 'a.jpg', 'completed'), item('i-2', 'b.jpg', 'failed')]));
  assert.equal(app.dockState(), 'finished');
  assert.equal(app.canRetryFailed(), true);
  assert.equal(app.canExport(), true);

  app.batchSession.adopt(mediaBatch('b-1', 'failed', [item('i-1', 'a.jpg', 'failed')]));
  assert.equal(app.canExport(), false);

  app.resetWorkspace();
  app.setInputMode('text');
  assert.equal(app.dockState(), 'staged');
});

test('the Generate button counts the files and says photos only when all are images', async () => {
  const { app } = createWorkspaceHarness({ boot: { models: [vision], userCredits: 7 } });
  await app.init();
  app.addFiles([fakeFile('a.jpg', 'image/jpeg'), fakeFile('b.png', 'image/png')]);
  assert.equal(app.generateLabel(), 'Generate 2 photos');
  assert.equal(app.generateCost(), '4 credits');
  assert.equal(app.summaryText(), '2 photos');
  assert.equal(app.shortageText(), '');

  app.addFiles([fakeFile('c.mp4', 'video/mp4'), fakeFile('d.jpg', 'image/jpeg')]);
  assert.equal(app.generateLabel(), 'Not enough credits');
  assert.equal(app.generateCost(), '');
  assert.equal(app.shortageText(), '8 needed, 7 left');
  assert.equal(app.summaryText(), '4 files');

  app.batchSession.adopt(mediaBatch('b-1', 'partial_failure', [item('i-1', 'a.jpg', 'completed'), item('i-2', 'b.jpg', 'failed')]));
  assert.equal(app.summaryText(), '1 of 2 ready, 1 failed');
  assert.equal(app.summaryPercent(), 50);
});

test('the quality menu lists Lite, Flash, Pro, then own keys, and says why one is off', () => {
  const base = { supports_vision: true, locked: false, cooling_down: false, platform: true, provider_name: 'Google Gemini' };
  const models = [
    { ...base, id: 'own', label: 'My Flash', tier: 'flash', platform: false, credit_cost: 9, provider_name: 'My Gemini' },
    { ...base, id: 'pro', label: 'Pro One', tier: 'pro', credit_cost: 10, locked: true },
    { ...base, id: 'flash-b', label: 'Flash Two', tier: 'flash', credit_cost: 5, cooling_down: true },
    { ...base, id: 'flash-a', label: 'Flash One', tier: 'flash', credit_cost: 5 },
    { ...base, id: 'lite', label: 'Lite One', tier: 'lite', credit_cost: 2, supports_vision: false },
  ];
  const { app } = createWorkspaceHarness({ boot: { models } });
  app.selectedModelId = 'flash-a';

  assert.deepEqual(plain(app.qualityRows()).map((r) => [r.id, r.icon, r.note, r.credits, r.reason]), [
    ['lite', 'lite', 'lite, Google Gemini', 2, 'Cannot read images'],
    ['flash-b', 'flash', 'flash, Google Gemini', 5, 'Resting'],
    ['flash-a', 'flash', 'flash, Google Gemini', 5, ''],
    ['pro', 'pro', 'pro, Google Gemini', 10, 'Not in your plan'],
    ['own', 'own', 'flash, My Gemini', 0, ''],
  ]);
  // Two Models of one Tier: the button names the Model.
  assert.deepEqual(plain(app.qualityButton()), { icon: 'flash', label: 'Flash One', credits: '5 credits' });
  app.selectModel('own');
  assert.deepEqual(plain(app.qualityButton()), { icon: 'own', label: 'My key', credits: '0 credits' });
  app.selectModel('pro');
  assert.equal(app.selectedModelId, 'own');
});

test('one notice at a time: an error before the trial, and a closed trial stays closed', () => {
  const { app } = createWorkspaceHarness({ boot: { trial: 'active' } });
  assert.equal(app.notice().kind, 'trial');

  app.errorMsg = 'Something went wrong.';
  assert.deepEqual(plain(app.notice()), { kind: 'error', text: 'Something went wrong.', signIn: false });
  app.closeNotice();
  assert.equal(app.notice().kind, 'trial');

  app.closeNotice();
  assert.equal(app.notice(), null);

  const ended = createWorkspaceHarness({ boot: { trial: 'ended' } }).app;
  assert.equal(ended.notice().kind, 'trial_ended');
  ended.batchSession.signedOut = true;
  ended.batchSession.error = 'Your sign-in has expired. Sign in again to continue.';
  assert.equal(ended.notice().signIn, true);
});

test('the wall takes the colour of the photo within readable limits', () => {
  const { app } = createWorkspaceHarness();
  const pixels = (...colours) => colours.flatMap(([r, g, b, a = 255]) => [r, g, b, a]);

  // Too pale and too light: raised saturation, lowered lightness.
  assert.equal(app.wallColorOf(pixels([230, 190, 190])), 'hsl(0 45% 48%)');
  // Too dark: raised lightness.
  assert.equal(app.wallColorOf(pixels([0, 40, 0], [0, 40, 0])), 'hsl(120 100% 30%)');
  // Transparent pixels do not count.
  assert.equal(app.wallColorOf(pixels([0, 0, 255], [255, 0, 0, 0])), 'hsl(240 100% 48%)');
  // A grey or empty picture keeps the default wall.
  assert.equal(app.wallColorOf(pixels([128, 128, 128])), '');
  assert.equal(app.wallColorOf(pixels([10, 200, 30, 0])), '');
});

test('the More menu says why a Batch cannot be generated again, and Copy all takes every ready Item', () => {
  const { app } = createWorkspaceHarness({ boot: { models: [vision] } });
  const done = [
    item('i-1', 'a.jpg', 'completed', { title: 'One' }),
    item('i-2', 'b.jpg', 'completed', { title: 'Two' }),
  ];

  app.batchSession.adopt(mediaBatch('b-1', 'completed', done, { can_regenerate: true, regenerable_items: 2 }));
  assert.equal(app.regenerateReason(), '');
  app.openRegenerateModal();
  assert.equal(app.regenerateCostLabel(), 'Total: 4 credits for 2 items');

  app.batchSession.adopt(mediaBatch('b-1', 'completed', done));
  assert.equal(app.regenerateReason(), 'Temporary previews are gone. Start a new batch.');
  app.batchSession.adopt(mediaBatch('b-1', 'completed', done, { regen_count: 3 }));
  assert.equal(app.regenerateReason(), 'No runs left for this batch.');

  assert.equal(app.allMetadataText(), 'File: a.jpg\nTitle: One\n\nFile: b.jpg\nTitle: Two');
  app.batchSession.adopt(mediaBatch('b-1', 'completed', done.slice(0, 1)));
  assert.equal(app.allMetadataText(), 'Title: One');
});
