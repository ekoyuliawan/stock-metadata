import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const METADATA_JS_PATH = path.resolve(process.cwd(), 'app/static/js/pages/metadata.js');
const WORKSPACE_JS_PATH = path.resolve(process.cwd(), 'app/static/js/workspace.js');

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

  class StubWakeLockGuard {
    async start() {
      wakeStarts += 1;
    }
    async stop() {
      wakeStops += 1;
    }
  }

  const windowObj = {
    addEventListener() {},
    Metadata: {
      readJsonScript() {
        return boot;
      },
      WakeLockGuard: StubWakeLockGuard,
      createCopyTracker() {
        return { copiedKey: '', copyField() {} };
      },
      setupDialogBackdropDismiss(dialog) {
        backdropBound.push(dialog);
      },
      createBatchStreamTracker() {
        return {
          start(id) {
            startedTrackIds.push(id);
          },
          stop() {},
          applyEvent() {},
        };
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
      formatError(_c, m) {
        return m || '';
      },
    },
  };

  const sandbox = {
    window: windowObj,
    document: {
      getElementById(id) {
        return id === 'header-credit-balance' ? headerEl : null;
      },
    },
    sessionStorage: {
      getItem() {
        return '';
      },
      setItem() {},
      removeItem() {},
    },
    setTimeout,
    clearTimeout,
  };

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
    getWakeCounts: () => ({ wakeStarts, wakeStops }),
  };
}

test('canRegenerate and remainingRegenerations reflect batch eligibility states', () => {
  const { app } = createWorkspaceHarness();

  // No active batch
  assert.equal(app.canRegenerate(), false);
  assert.equal(app.remainingRegenerations(), 0);

  // Running text batch -> false even if flag were true
  app.activeBatch = {
    id: 'b-run',
    input_mode: 'text',
    status: 'processing',
    total_items: 1,
    regen_count: 0,
    max_regenerations: 3,
    regenerable_items: 1,
    can_regenerate: false,
  };
  assert.equal(app.canRegenerate(), false);
  assert.equal(app.remainingRegenerations(), 3);

  // Completed text batch with 2 regenerations used -> 1 left
  app.activeBatch = {
    id: 'b-text',
    input_mode: 'text',
    status: 'completed',
    total_items: 1,
    regen_count: 2,
    max_regenerations: 3,
    regenerable_items: 1,
    can_regenerate: true,
  };
  assert.equal(app.canRegenerate(), true);
  assert.equal(app.remainingRegenerations(), 1);
  assert.equal(app.isPartialRegenerate(), false);

  // Regen-capped text batch
  app.activeBatch.regen_count = 3;
  app.activeBatch.can_regenerate = false;
  assert.equal(app.canRegenerate(), false);
  assert.equal(app.remainingRegenerations(), 0);

  // Partial media batch with 1 live preview out of 3
  app.activeBatch = {
    id: 'b-partial',
    input_mode: 'media',
    status: 'partial_failure',
    total_items: 3,
    regen_count: 1,
    max_regenerations: 3,
    regenerable_items: 1,
    can_regenerate: true,
  };
  assert.equal(app.canRegenerate(), true);
  assert.equal(app.remainingRegenerations(), 2);
  assert.equal(app.isPartialRegenerate(), true);
});

test('showPurgedMediaNote displays only for terminal media batches with zero regenerable items under cap', () => {
  const { app } = createWorkspaceHarness();

  // Completed media batch (all Temporary Previews Purged) -> true
  app.activeBatch = {
    input_mode: 'media',
    status: 'completed',
    total_items: 2,
    regen_count: 0,
    max_regenerations: 3,
    regenerable_items: 0,
    can_regenerate: false,
  };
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
  app.activeBatch = {
    input_mode: 'text',
    status: 'completed',
    total_items: 1,
    regen_count: 0,
    max_regenerations: 3,
    regenerable_items: 0,
    can_regenerate: false,
  };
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
  app.activeBatch = {
    id: 'b-purged',
    input_mode: 'media',
    status: 'completed',
    model_row_id: 'm-flash',
    can_regenerate: false,
    regenerable_items: 0,
    regen_count: 0,
    max_regenerations: 3,
  };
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

  app.activeBatch = {
    id: 'b-1',
    input_mode: 'text',
    status: 'completed',
    model_row_id: 'm-lite',
    regen_count: 0,
    max_regenerations: 3,
    regenerable_items: 1,
    can_regenerate: true,
  };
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
  app.activeBatch = {
    id: 'b-1',
    input_mode: 'media',
    status: 'failed',
    model_row_id: 'm-lite',
    regen_count: 0,
    max_regenerations: 3,
    regenerable_items: 1,
    can_regenerate: true,
  };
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

  app.activeBatch = { ...batch };
  assert.equal(app.canRetryFailed(), true);
  assert.equal(app.isPartialRetry(), true);
  assert.equal(app.showPurgedMediaNote(), false);

  app.activeBatch = { ...batch, retryable_items: 3 };
  assert.equal(app.isPartialRetry(), false);
  app.activeBatch = { ...batch, status: 'processing' };
  assert.equal(app.canRetryFailed(), false);

  // Previews expired while the page was open: the 409 refreshes the Batch and hides Retry.
  app.activeBatch = { ...batch };
  latest = { ...batch, retryable_items: 0, regenerable_items: 0, regen_count: 3 };
  app.openFallbackModal();
  assert.equal(fallbackDialog.open, true);
  await app.submitRetryFailed();
  assert.equal(fallbackDialog.open, false);
  assert.equal(app.canRetryFailed(), false);
  assert.equal(app.showPurgedMediaNote(), true);
  assert.equal(app.errorMsg, 'No failed Items can be retried.');
});

test('formatError describes the 30-minute preview lifetime and server storage accurately', () => {
  const { formatError } = loadWorkspaceMetadata();
  assert.equal(
    formatError('asset_expired', ''),
    'The temporary preview expired after 30 minutes. Please add the file again in a new batch.',
  );
  assert.equal(
    formatError('storage_error', ''),
    'Temporary preview storage is unavailable. Any reserved credits were automatically refunded — please retry shortly.',
  );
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
  const ids = (models) => models.map((m) => m.id);
  const batch = {
    id: 'b-1', input_mode: 'media', status: 'failed', failed_items: 1, retryable_items: 1,
    regenerable_items: 1, can_regenerate: true, model_row_id: 'm-text',
  };

  app.setInputMode('text');
  app.selectedModelId = 'm-text';
  app.activeBatch = { ...batch };
  assert.deepEqual(ids(app.manualFallbackChoices()), ['m-vision']);
  assert.deepEqual(ids(app.regenerateChoices()), ['m-vision']);
  app.openRegenerateModal();
  assert.equal(app.regenerateModelId, 'm-vision');

  app.setInputMode('media');
  app.activeBatch = { ...batch, input_mode: 'text' };
  assert.deepEqual(ids(app.manualFallbackChoices()), ['m-text', 'm-vision']);
  assert.deepEqual(ids(app.regenerateChoices()), ['m-text', 'm-vision']);

  // Offers on a failed Item were already filtered by the server and carry no supports_vision.
  const offers = [{ id: 'm-offer', label: 'Offer', tier: 'flash' }];
  app.activeBatch = { ...batch, items: [{ status: 'failed', available_fallbacks: offers }] };
  assert.deepEqual(app.manualFallbackChoices(), offers);
});

test('Retry does not preselect a Model that cannot be used for the Batch', () => {
  const { app } = createWorkspaceHarness({ boot: { models: [textOnly] } });
  app.selectedModelId = 'm-text';
  app.activeBatch = { id: 'b-1', input_mode: 'media', status: 'failed', failed_items: 1, retryable_items: 1 };

  app.openFallbackModal();

  assert.equal(app.fallbackModelId, '');
});
