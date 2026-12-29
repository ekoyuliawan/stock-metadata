/* Metadata Studio workspace controller (staging, browser media prep, the gallery screen, dialogs). The active
 * Batch belongs to the Batch session (`batch-session.js`).
 *
 * One strip of photos serves both sides of a run: the staged files before a Batch and its Items afterwards. */
const _workspaceRoot = typeof window !== 'undefined' ? window : globalThis;
const VIDEO_NAME = /\.(mp4|mov|webm)$/i;
const SVG_NAME = /\.svg$/i;
const IMAGE_NAME = /\.(jpe?g|png|webp|svg)$/i;
const ITEM_STATES = {
  pending: 'waiting', processing: 'running', completed: 'ready', failed: 'failed', canceled: 'canceled',
};
const STATE_WORDS = {
  staged: 'Waiting', waiting: 'Waiting', running: 'Generating', ready: 'Ready', failed: 'Failed', canceled: 'Canceled',
};
const TIER_ORDER = ['lite', 'flash', 'pro'];
const SHOPS = [['adobe_stock', 'Adobe Stock'], ['shutterstock', 'Shutterstock'], ['freepik', 'Freepik']];
const TRIAL_CLOSED_KEY = 'metadata_trial_notice_closed';
const creditsText = (count) => _workspaceRoot.Metadata.formatCredits(count);
const extensionOf = (name) => (name.includes('.') ? name.split('.').pop().toUpperCase() : 'FILE');
const kindOf = (name, type = '') => {
  if (type.startsWith('video/') || VIDEO_NAME.test(name)) return 'video';
  return type.includes('svg') || SVG_NAME.test(name) ? 'vector' : 'photo';
};
_workspaceRoot.workspaceApp = function workspaceApp() {
  const boot = _workspaceRoot.Metadata.readJsonScript('metadata-boot-data', {});
  return {
    models: boot.models || [],
    presets: boot.presets || [],
    initialBatchId: boot.initialBatchId || '',
    userCredits: boot.userCredits ?? 0,
    maxBulk: boot.maxBulk ?? 50,
    maxMb: boot.maxMb ?? 5,
    inputMode: 'media',
    dragging: false,
    files: [],
    textInput: '',
    userContext: '',
    newPresetName: '',
    selectedModelId: '',
    submitting: false,
    savingPreset: false,
    editingPresetId: '',
    deletingPresetId: '',
    retryingFailed: false,
    regeneratingBatch: false,
    uploadStatus: 'Starting…',
    errorMsg: '',
    trial: boot.trial || '',
    trialClosed: false,
    resuming: false,
    view: 'photo',
    selected: 0,
    pickedByUser: false,
    submittedBatchId: '',
    submittedText: '',
    broken: {},
    aspects: {},
    room: '',
    openMenu: '',
    announcement: '',
    _seenRun: null,
    _walls: {},
    _menuButton: null,
    batchSession: window.Metadata.createBatchSession({ screenLock: new window.Metadata.WakeLockGuard() }),
    fallbackModelId: '',
    regenerateModelId: '',
    ...window.Metadata.createCopyTracker(),

    get activeBatch() {
      return this.batchSession.batch;
    },
    get elapsedText() {
      return this.batchSession.elapsedText;
    },
    get cancelingBatch() {
      return this.batchSession.canceling;
    },

    async init() {
      const def = this.defaultModel();
      if (def) this.selectedModelId = def.id;
      if (this.$refs?.fallbackDialog) _workspaceRoot.Metadata.setupDialogBackdropDismiss(this.$refs.fallbackDialog);
      if (this.$refs?.regenerateDialog) _workspaceRoot.Metadata.setupDialogBackdropDismiss(this.$refs.regenerateDialog);
      if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
        window.addEventListener('pagehide', () => this._dropStaged());
      }
      try { this.trialClosed = Boolean(sessionStorage.getItem(TRIAL_CLOSED_KEY)); } catch {}
      this.batchSession.onFinished = (batch) => {
        if (batch.cancel_requested) window.Metadata.toast('Batch canceled', 'info');
        this.refreshCredits();
      };
      this.$watch?.('batchSignature', () => this.syncSelection());
      this.$watch?.('currentPreview', () => this.updateWall());
      this.$watch?.('selected', () => this.revealThumb());
      const resumeId = this.initialBatchId || this.batchSession.rememberedId();
      if (!resumeId) return;
      this.resuming = true;
      try {
        await this.batchSession.resume(resumeId);
      } finally {
        this.resuming = false;
      }
    },
    bannerMessage() {
      const session = this.batchSession;
      return session.signedOut ? session.error : this.errorMsg || session.error;
    },
    dismissBanner() {
      this.errorMsg = '';
      this.batchSession.error = '';
    },
    itemNote(it) {
      if (it.status === 'failed') return it.error_message || 'Processing failed.';
      if (it.error_message) return it.error_message;
      if (it.status === 'completed') return `${it.category} · ${it.keyword_count} keywords`;
      if (it.status === 'processing') return it.waiting ? 'Waiting for a slot' : 'Processing...';
      if (it.status === 'canceled') return 'Canceled';
      return 'In queue';
    },
    selectedModel() {
      return this.models.find((m) => m.id === this.selectedModelId) || null;
    },
    canUseModel(m, inputMode = this.inputMode) {
      return !m.locked && (inputMode !== 'media' || Boolean(m.supports_vision));
    },
    usableModels(inputMode = this.inputMode) {
      return this.models.filter((m) => this.canUseModel(m, inputMode));
    },
    defaultModel() {
      const usable = this.usableModels();
      return usable.find((m) => m.is_default && !m.cooling_down)
        || usable.find((m) => !m.cooling_down)
        || usable.find((m) => m.is_default)
        || usable[0]
        || null;
    },
    setInputMode(inputMode) {
      this.inputMode = inputMode;
      const selected = this.selectedModel();
      if (!selected || this.canUseModel(selected)) return;
      const next = this.defaultModel();
      this.selectedModelId = next?.id || '';
      window.Metadata.toast(
        next
          ? `${selected.label} is text-only. Switched to ${next.label}.`
          : 'No available model can read images.',
        'info',
      );
    },
    requiredCredits() {
      const m = this.selectedModel();
      if (!m || !m.platform) return 0;
      const count = this.inputMode === 'media' ? Math.max(1, this.files.length) : 1;
      return m.credit_cost * count;
    },
    insufficientCredits() {
      const req = this.requiredCredits();
      return req > 0 && this.userCredits < req;
    },
    submitFromShortcut() {
      if (!this.submitting) this.startGeneration();
    },
    /** The files cannot change while they are read one by one for the upload. */
    isUploading() {
      return this.submitting && !this.activeBatch;
    },
    addFiles(fileList) {
      if (this.isUploading()) return;
      for (const f of Array.from(fileList || [])) {
        if (this.files.length >= this.maxBulk) {
          this.errorMsg = `Maximum ${this.maxBulk} files per batch.`;
          break;
        }
        if (window.Metadata.isSupportedMediaFile && !window.Metadata.isSupportedMediaFile(f)) {
          this.errorMsg = `Unsupported format "${f.name}". ${window.Metadata.SUPPORTED_MEDIA_HINT || 'Use JPG, PNG, WEBP, SVG, MP4, MOV, or WEBM.'}`;
          continue;
        }
        const type = f.type || '';
        let preview = '';
        // A video gets its preview from the storyboard that is made for the upload.
        if (kindOf(f.name, type) !== 'video' && (type.startsWith('image/') || IMAGE_NAME.test(f.name))) {
          // Without a type an SVG would not show.
          preview = URL.createObjectURL(!type && SVG_NAME.test(f.name) ? f.slice(0, f.size, 'image/svg+xml') : f);
        }
        this.files.push({ uid: `${Date.now()}-${Math.random()}`, file: f, preview, ext: extensionOf(f.name) });
      }
    },
    removeFile(idx) {
      if (this.isUploading()) return;
      const [removed] = this.files.splice(idx, 1);
      if (removed?.preview) URL.revokeObjectURL(removed.preview);
      if (idx < this.selected) this.selected -= 1;
      this.selected = Math.max(0, Math.min(this.selected, this.files.length - 1));
    },
    clearFiles() {
      if (!this.isUploading()) this._dropStaged();
    },
    _dropStaged() {
      this.files.forEach((f) => { if (f.preview) URL.revokeObjectURL(f.preview); });
      this.files = [];
      this.submittedBatchId = '';
      this.submittedText = '';
      this.selected = 0;
    },
    dropFiles(fileList) {
      const dropped = Array.from(fileList || []);
      if (!dropped.length || this.isRunning() || this.submitting) return;
      const supported = window.Metadata.isSupportedMediaFile;
      // A finished Batch makes room, but not for files the page would turn away.
      if (this.activeBatch && (!supported || dropped.some((f) => supported(f)))) {
        this.resetWorkspace();
        window.Metadata.toast('New batch started. The earlier one is in History.', 'info');
      }
      if (this.inputMode !== 'media') this.setInputMode('media');
      this.addFiles(dropped);
    },
    hasDraggedFiles(ev) {
      return Array.from(ev.dataTransfer?.types || []).includes('Files');
    },
    onDragOver(ev) {
      if (!this.hasDraggedFiles(ev)) return;
      // Always prevented: the browser would otherwise open the file and leave the page.
      ev.preventDefault();
      this.dragging = !this.isRunning() && !this.submitting;
    },
    onDragLeave(ev) {
      if (!ev.relatedTarget) this.dragging = false;
    },
    onDrop(ev) {
      if (!this.hasDraggedFiles(ev)) return;
      ev.preventDefault();
      this.dragging = false;
      this.dropFiles(ev.dataTransfer.files);
    },
    startEditPreset(p) {
      this.editingPresetId = p.id;
      this.newPresetName = p.name;
      this.userContext = p.content;
    },
    cancelEditPreset() {
      this.editingPresetId = '';
      this.newPresetName = '';
    },
    async savePreset() {
      const name = this.newPresetName.trim();
      const content = this.userContext.trim();
      if (!name || !content || this.savingPreset) return;
      this.savingPreset = true;
      try {
        if (this.editingPresetId) {
          const updated = await window.Metadata.apiFetch(`/api/v1/context-presets/${this.editingPresetId}`, {
            method: 'PATCH',
            json: { name, content },
          });
          const idx = this.presets.findIndex((item) => item.id === updated.id);
          if (idx !== -1) Object.assign(this.presets[idx], updated);
          this.editingPresetId = '';
          this.newPresetName = '';
          window.Metadata.toast('Context preset updated', 'success');
        } else {
          const created = await window.Metadata.apiFetch('/api/v1/context-presets', {
            method: 'POST',
            json: { name, content },
          });
          this.presets.push(created);
          this.newPresetName = '';
          window.Metadata.toast('Context preset saved', 'success');
        }
      } catch (e) {
        this.errorMsg = e.message;
      } finally {
        this.savingPreset = false;
      }
    },
    async deletePreset(p) {
      if (this.deletingPresetId) return;
      const ok = await window.Metadata.confirm({
        title: 'Delete context preset?',
        message: `Remove saved preset "${p.name}"? This cannot be undone.`,
        confirmLabel: 'Delete preset',
        danger: true,
      });
      if (!ok) return;
      this.deletingPresetId = p.id;
      try {
        await window.Metadata.apiFetch(`/api/v1/context-presets/${p.id}`, { method: 'DELETE' });
        this.presets = this.presets.filter((item) => item.id !== p.id);
        window.Metadata.toast(`Preset "${p.name}" deleted`, 'success');
      } catch (e) {
        window.Metadata.toast(e.message || 'Failed to delete preset', 'error');
      } finally {
        this.deletingPresetId = '';
      }
    },
    async uploadOne(item) {
      const prepared = await window.Metadata.prepareMediaForUpload(item.file, { maxMb: this.maxMb });
      if (!item.preview && kindOf(item.file.name, item.file.type || '') === 'video') {
        item.preview = URL.createObjectURL(prepared.blob);
      }
      const asset = await window.Metadata.apiFetch('/api/v1/assets', {
        method: 'POST',
        headers: {
          'Content-Type': prepared.mime || 'image/jpeg',
          'X-Original-Filename': encodeURIComponent(item.file.name || 'preview.jpg'),
        },
        body: prepared.blob,
      });
      return asset.id;
    },
    _validateSubmission() {
      const model = this.selectedModel();
      if (!model || model.locked) return 'Please select an active model.';
      if (!this.canUseModel(model)) return 'This model is text-only and cannot read images. Choose a vision-capable model.';
      if (this.insufficientCredits()) return 'Insufficient platform credits for this run.';
      if (this.inputMode === 'media' && this.files.length === 0) return 'Drop at least one media file.';
      if (this.inputMode === 'text' && this.textInput.trim().length < 15) return 'Text concept must be at least 15 characters.';
      return '';
    },
    async startGeneration() {
      if (this.submitting) return;
      this.errorMsg = this._validateSubmission();
      if (this.errorMsg) return;
      this.submitting = true;
      this.uploadStatus = 'Starting…';
      this.openMenu = '';
      try {
        const submitted = await this.batchSession.change(async () => {
          const assetIds = [];
          if (this.inputMode === 'media') {
            for (let i = 0; i < this.files.length; i++) {
              this.uploadStatus = `Uploading ${i + 1} of ${this.files.length}`;
              assetIds.push(await this.uploadOne(this.files[i]));
            }
          }
          this.uploadStatus = 'Starting…';
          const ts = document.querySelector('[name="cf-turnstile-response"]')?.value || null;
          const batch = await window.Metadata.apiFetch('/api/v1/batches', {
            method: 'POST',
            json: {
              input_mode: this.inputMode,
              model_row_id: this.selectedModelId,
              asset_ids: assetIds,
              text_input: this.textInput,
              user_context: this.userContext,
              cf_turnstile_response: ts,
            },
          });
          // The server keeps the upload order, so `files[i]` belongs to `batch.items[i]`.
          this.submittedBatchId = batch.id;
          this.submittedText = this.inputMode === 'text' ? this.textInput : '';
          return batch;
        });
        if (submitted) await this.refreshCredits();
      } catch (e) {
        this.errorMsg = e.message;
        if (window.turnstile) try { window.turnstile.reset(); } catch {}
      } finally {
        this.submitting = false;
      }
    },
    isTerminalStatus(status) {
      return ['completed', 'partial_failure', 'failed', 'canceled'].includes(status);
    },
    async refreshCredits() {
      try {
        const me = await window.Metadata.apiFetch('/api/v1/auth/me');
        this.userCredits = me.credit_balance;
        window.Metadata.showCreditBalance(me.credit_balance);
      } catch {}
    },
    isRunning() {
      return this.activeBatch && ['pending', 'processing'].includes(this.activeBatch.status);
    },
    async cancelBatch() {
      if (!this.isRunning() || this.cancelingBatch) return;
      const ok = await window.Metadata.confirm({
        title: 'Stop this batch?',
        message: 'Items that have not started are canceled and their credits are refunded.',
        confirmLabel: 'Stop batch',
        cancelLabel: 'Keep running',
        danger: true,
      });
      if (!ok) return;
      try {
        if (await this.batchSession.cancel()) await this.refreshCredits();
      } catch (e) {
        window.Metadata.toast(e.message || 'Failed to stop the batch', 'error');
      }
    },
    /** The Batch's own Model first, then those of the Fallback Offer, or every usable Model without an offer. */
    manualFallbackChoices() {
      const batch = this.activeBatch;
      if (!batch) return [];
      const usable = this.usableModels(batch.input_mode);
      const failed = (batch.items || []).find((i) => i.status === 'failed' && i.available_fallbacks?.length);
      // A stored offer has no price and may name Models that are gone, so only its ids are used.
      const offered = (failed?.available_fallbacks || [])
        .map((offer) => usable.find((m) => m.id === offer.id))
        .filter(Boolean);
      const choices = offered.length ? offered : usable;
      const own = usable.find((m) => m.id === batch.model_row_id);
      return own ? [own, ...choices.filter((m) => m.id !== own.id)] : choices;
    },
    modelOptionLabel(m) {
      const price = m.platform ? creditsText(m.credit_cost) : 'BYOK';
      return `${m.label} (${m.provider_name}) [${window.Metadata.formatLabel('tier', m.tier)} · ${price}]`;
    },
    retryCostLabel() {
      return this._costLabel(this.manualFallbackChoices(), this.fallbackModelId, this.activeBatch?.retryable_items || 0);
    },
    _costLabel(choices, modelId, count) {
      const model = choices.find((m) => m.id === modelId);
      if (!model) return '';
      const items = `${count} ${count === 1 ? 'item' : 'items'}`;
      const price = model.platform ? creditsText(model.credit_cost * count) : '0 credits (BYOK)';
      return `Total: ${price} for ${items}`;
    },
    canRetryFailed() {
      const b = this.activeBatch;
      return Boolean(b && !this.isRunning() && (b.failed_items || 0) > 0 && (b.retryable_items || 0) > 0);
    },
    isPartialRetry() {
      return this.canRetryFailed() && this.activeBatch.retryable_items < this.activeBatch.failed_items;
    },
    openFallbackModal() {
      if (!this.canRetryFailed()) return;
      const choices = this.manualFallbackChoices();
      this.fallbackModelId = choices[0]?.id || '';
      if (this.$refs.fallbackDialog && !this.$refs.fallbackDialog.open) this.$refs.fallbackDialog.showModal();
    },
    closeFallbackModal() {
      if (this.$refs.fallbackDialog && this.$refs.fallbackDialog.open) this.$refs.fallbackDialog.close();
    },
    async submitRetryFailed() {
      if (!this.activeBatch || this.retryingFailed) return;
      this.retryingFailed = true;
      await this._requeue('retry-failed', this.fallbackModelId, () => this.closeFallbackModal());
      this.retryingFailed = false;
    },
    async _requeue(action, modelId, closeDialog) {
      const { id } = this.activeBatch;
      this.errorMsg = '';
      try {
        const requeued = await this.batchSession.change(() =>
          window.Metadata.apiFetch(`/api/v1/batches/${id}/${action}`, {
            method: 'POST',
            json: { model_row_id: modelId || null },
          }),
        );
        closeDialog();
        if (requeued) await this.refreshCredits();
      } catch (e) {
        this.errorMsg = e.message;
        closeDialog();
      }
    },
    remainingRegenerations() {
      if (!this.activeBatch) return 0;
      const max = this.activeBatch.max_regenerations ?? 3;
      const used = this.activeBatch.regen_count ?? 0;
      return Math.max(0, max - used);
    },
    canRegenerate() {
      return Boolean(this.activeBatch && !this.isRunning() && this.activeBatch.can_regenerate);
    },
    showPurgedMediaNote() {
      const b = this.activeBatch;
      if (!b || b.input_mode !== 'media' || !this.isTerminalStatus(b.status)) return false;
      if ((b.failed_items || 0) > 0 && (b.retryable_items || 0) === 0) return true;
      return (b.regenerable_items ?? 0) === 0 && this.remainingRegenerations() > 0;
    },
    isPartialRegenerate() {
      const b = this.activeBatch;
      if (!b) return false;
      const total = b.total_items || 0;
      const regenerable = b.regenerable_items || 0;
      return regenerable > 0 && regenerable < total;
    },
    regenerateChoices() {
      return this.usableModels(this.activeBatch?.input_mode);
    },
    openRegenerateModal() {
      if (!this.canRegenerate()) return;
      const choices = this.regenerateChoices();
      const currentId = this.activeBatch?.model_row_id || '';
      const hasCurrent = choices.some((m) => m.id === currentId);
      this.regenerateModelId = hasCurrent
        ? currentId
        : (choices.find((m) => m.id === this.selectedModelId)?.id || choices[0]?.id || '');
      if (this.$refs?.regenerateDialog && !this.$refs.regenerateDialog.open) {
        this.$refs.regenerateDialog.showModal();
      }
    },
    closeRegenerateModal() {
      if (this.$refs?.regenerateDialog && this.$refs.regenerateDialog.open) {
        this.$refs.regenerateDialog.close();
      }
    },
    async submitRegenerate() {
      if (!this.activeBatch || this.regeneratingBatch) return;
      this.regeneratingBatch = true;
      await this._requeue('regenerate', this.regenerateModelId, () => this.closeRegenerateModal());
      this.regeneratingBatch = false;
    },
    resetWorkspace() {
      this.batchSession.close();
      this.errorMsg = '';
      this.copiedKey = '';
      this.openMenu = '';
      this.announcement = '';
      this.pickedByUser = false;
      this._seenRun = null;
      this._dropStaged();
    },

    /* The photos. A Batch submitted from this page keeps its previews; a resumed one has none. */
    photos() {
      const batch = this.activeBatch;
      if (!batch) {
        if (this.inputMode === 'text') return [];
        return this.files.map((f) => this._photo(f.uid, f.file.name, f, null, 'staged'));
      }
      const own = batch.input_mode === 'media' && batch.id === this.submittedBatchId;
      return (batch.items || []).map((item, i) => {
        const state = item.status === 'processing' && item.waiting ? 'waiting' : ITEM_STATES[item.status] || 'waiting';
        if (batch.input_mode === 'text') {
          return { key: item.id, name: 'Text concept', size: null, ext: 'TXT', preview: '', kind: 'text', item, state };
        }
        return this._photo(item.id, item.original_filename, own ? this.files[i] : null, item, state);
      });
    },
    _photo(key, name, staged, item, state) {
      const preview = staged?.preview && !this.broken[staged.preview] ? staged.preview : '';
      return {
        key, name, preview, item, state,
        size: staged?.file.size ?? null,
        ext: extensionOf(name),
        kind: kindOf(name, staged?.file.type || ''),
      };
    },
    /** What the panel says instead of metadata; empty when there is metadata or nothing to show. */
    panelNote() {
      const photo = this.current();
      if (!photo) return this.inputMode === 'text' && !this.activeBatch ? 'staged' : '';
      return photo.state === 'ready' ? '' : photo.state;
    },
    photoCount() {
      if (this.activeBatch) return (this.activeBatch.items || []).length;
      return this.inputMode === 'text' ? 0 : this.files.length;
    },
    /** Every row of the strip and the list asks for this, so it does not build the photos. */
    selectedIndex() {
      return Math.max(0, Math.min(this.selected, this.photoCount() - 1));
    },
    current() {
      return this.photos()[this.selectedIndex()] || null;
    },
    get currentPreview() {
      return this.current()?.preview || '';
    },
    select(index) {
      this.selected = index;
      this.pickedByUser = true;
    },
    step(delta) {
      const count = this.photos().length;
      if (count > 1) this.select((this.selectedIndex() + delta + count) % count);
    },
    onKeydown(ev) {
      const delta = { ArrowLeft: -1, ArrowRight: 1 }[ev.key];
      if (!delta || ev.defaultPrevented || ev.altKey || ev.ctrlKey || ev.metaKey || this.openMenu) return;
      if (ev.target?.closest?.('input, textarea, select, [contenteditable="true"], dialog')) return;
      if (this.photos().length < 2) return;
      ev.preventDefault();
      this.step(delta);
    },
    get batchSignature() {
      const batch = this.activeBatch;
      return batch ? [batch.id, batch.status, ...(batch.items || []).map((i) => i.status)].join() : '';
    },
    /** While running, show the Item that just finished, until the Contributor picks one. */
    syncSelection() {
      const batch = this.activeBatch;
      if (!batch) {
        this._seenRun = null;
        return;
      }
      const running = Boolean(this.isRunning());
      const done = (batch.items || []).map((i) => ['completed', 'failed', 'canceled'].includes(i.status));
      const before = this._seenRun?.id === batch.id ? this._seenRun : null;
      if (running && !before?.running) {
        this.pickedByUser = false;
        this.announcement = `Generating metadata for ${done.length} ${this.noun(done.length)}.`;
      }
      if (before?.running) {
        const last = done.reduce((found, isDone, i) => (isDone && !before.done[i] ? i : found), -1);
        if (last >= 0 && !this.pickedByUser) this.selected = last;
        if (!running) this.announcement = this.summaryText();
      }
      this._seenRun = { id: batch.id, running, done };
    },

    noun(count) {
      const photos = this.photos();
      const word = photos.length && photos.every((p) => p.kind === 'photo') ? 'photo' : 'file';
      return count === 1 ? word : `${word}s`;
    },
    countState(state) {
      return this.photos().filter((p) => p.state === state).length;
    },
    summaryText() {
      const total = this.photos().length;
      if (!this.activeBatch) return total ? `${total} ${this.noun(total)}` : '';
      const failed = this.countState('failed');
      return `${this.countState('ready')} of ${total} ready${failed ? `, ${failed} failed` : ''}`;
    },
    summaryPercent() {
      const total = this.photos().length;
      return total ? Math.round((this.countState('ready') / total) * 100) : 0;
    },
    stopProgress() {
      const photos = this.photos();
      const done = photos.filter((p) => ['ready', 'failed', 'canceled'].includes(p.state)).length;
      return `${done} of ${photos.length}`;
    },
    stateWord(photo) {
      return photo.state === 'waiting' && photo.item?.waiting ? 'Waiting for a slot' : STATE_WORDS[photo.state];
    },
    sizeText(bytes) {
      if (bytes === null || bytes === undefined) return '';
      if (bytes < 1048576) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
      return `${(bytes / 1048576).toFixed(1)} MB`;
    },
    keywordList(item) {
      return String(item?.keywords || '').split(',').map((k) => k.trim()).filter(Boolean);
    },
    allMetadataText() {
      const items = (this.activeBatch?.items || []).filter((i) => i.status === 'completed');
      if (this.activeBatch?.items?.length === 1) return window.Metadata.formatMetadataBundle(items[0]);
      return items.map((i) => `File: ${i.original_filename}\n${window.Metadata.formatMetadataBundle(i)}`).join('\n\n');
    },

    /* The floating menu. */
    dockState() {
      if (this.activeBatch) return this.isRunning() ? 'running' : 'finished';
      if (this.resuming) return 'hidden';
      if (this.submitting) return 'uploading';
      return this.inputMode === 'text' || this.files.length ? 'staged' : 'hidden';
    },
    isStartScreen() {
      return !this.activeBatch && !this.resuming && this.inputMode === 'media' && this.files.length === 0;
    },
    shownView() {
      return this.photos().length ? this.view : 'photo';
    },
    generateLabel() {
      if (this.submitting) return this.uploadStatus;
      if (!this.selectedModel()) return 'Choose a model';
      if (this.insufficientCredits()) return 'Not enough credits';
      if (this.inputMode === 'text') return 'Generate';
      return `Generate ${this.files.length} ${this.noun(this.files.length)}`;
    },
    generateCost() {
      if (this.submitting || !this.selectedModel() || this.insufficientCredits()) return '';
      return creditsText(this.requiredCredits());
    },
    shortageText() {
      const { formatNumber } = window.Metadata;
      return this.insufficientCredits() ? `${formatNumber(this.requiredCredits())} needed, ${formatNumber(this.userCredits)} left` : '';
    },
    qualityRows() {
      const rank = (m) => (m.platform ? TIER_ORDER.indexOf(m.tier) : TIER_ORDER.length);
      return [...this.models].sort((a, b) => rank(a) - rank(b)).map((m) => {
        let reason = '';
        if (m.locked) reason = 'Not in your plan';
        else if (!this.canUseModel(m)) reason = 'Cannot read images';
        else if (m.cooling_down) reason = 'Resting';
        return {
          id: m.id,
          label: m.label,
          icon: m.platform ? m.tier : 'own',
          note: `${window.Metadata.formatLabel('tier', m.tier)}, ${m.provider_name}`,
          credits: m.platform ? m.credit_cost : 0,
          reason,
        };
      });
    },
    qualityButton() {
      const model = this.selectedModel();
      if (!model) return { icon: '', label: 'Quality', credits: '' };
      const group = (m) => (m.platform ? m.tier : 'own');
      const alike = this.models.filter((m) => !m.locked && group(m) === group(model)).length;
      const name = model.platform ? window.Metadata.formatLabel('tier', model.tier) : 'My key';
      return {
        icon: group(model),
        label: alike > 1 ? model.label : name,
        credits: creditsText(model.platform ? model.credit_cost : 0),
      };
    },
    selectModel(id) {
      if (this.qualityRows().find((r) => r.id === id)?.reason !== '') return;
      this.selectedModelId = id;
      this.closeMenu(true);
    },
    canExport() {
      return Boolean(this.activeBatch && !this.isRunning() && (this.activeBatch.completed_items || 0) > 0);
    },
    exportLinks() {
      const id = this.activeBatch?.id || '';
      return SHOPS.map(([format, label]) => ({
        format,
        label,
        href: `/api/v1/batches/${id}/export.csv?format=${format}`,
        download: `aidoforyou_${format}_${id.slice(0, 8)}.csv`,
      }));
    },
    regenerateReason() {
      if (this.canRegenerate()) return '';
      if (this.showPurgedMediaNote()) return 'Temporary previews are gone. Start a new batch.';
      if (this.remainingRegenerations() === 0) return 'No runs left for this batch.';
      return 'This batch cannot be generated again.';
    },
    regenerateCostLabel() {
      return this._costLabel(this.regenerateChoices(), this.regenerateModelId, this.activeBatch?.regenerable_items || 0);
    },

    /* One line under the header at most: an error comes before the trial. */
    notice() {
      const message = this.bannerMessage();
      if (message) return { kind: 'error', text: message, signIn: this.batchSession.signedOut };
      if (!this.trial || this.trialClosed) return null;
      return { kind: this.trial === 'active' ? 'trial' : 'trial_ended' };
    },
    closeNotice() {
      if (this.bannerMessage()) {
        this.dismissBanner();
        return;
      }
      this.trialClosed = true;
      try { sessionStorage.setItem(TRIAL_CLOSED_KEY, '1'); } catch {}
    },

    /* The colour of the wall behind the photo. An empty answer keeps the default. */
    wallColorOf(rgba) {
      let red = 0;
      let green = 0;
      let blue = 0;
      let count = 0;
      for (let i = 0; i < rgba.length; i += 4) {
        if (rgba[i + 3] < 128) continue;
        red += rgba[i];
        green += rgba[i + 1];
        blue += rgba[i + 2];
        count += 1;
      }
      if (!count) return '';
      const [r, g, b] = [red, green, blue].map((sum) => sum / count / 255);
      const max = Math.max(r, g, b);
      const min = Math.min(r, g, b);
      const spread = max - min;
      const light = (max + min) / 2;
      const saturation = spread ? spread / (1 - Math.abs(2 * light - 1)) : 0;
      // A grey picture has no colour to take.
      if (saturation < 0.08) return '';
      let hue = (r - g) / spread + 4;
      if (max === r) hue = ((g - b) / spread + 6) % 6;
      else if (max === g) hue = (b - r) / spread + 2;
      const percent = (value, low, high) => Math.round(Math.min(high, Math.max(low, value)) * 100);
      return `hsl(${Math.round(hue * 60)} ${percent(saturation, 0.45, 1)}% ${percent(light, 0.3, 0.48)}%)`;
    },
    sampleColor(url) {
      return new Promise((resolve) => {
        const img = new Image();
        img.onload = () => {
          try {
            const canvas = document.createElement('canvas');
            canvas.width = 16;
            canvas.height = 16;
            const context = canvas.getContext('2d', { willReadFrequently: true });
            context.drawImage(img, 0, 0, 16, 16);
            resolve(this.wallColorOf(context.getImageData(0, 0, 16, 16).data));
          } catch {
            resolve('');
          }
        };
        img.onerror = () => resolve('');
        img.src = url;
      });
    },
    async updateWall() {
      const url = this.currentPreview;
      if (url && this._walls[url] === undefined) this._walls[url] = await this.sampleColor(url);
      // Another photo may be on show by now.
      if (url === this.currentPreview) this.room = this._walls[url] || '';
    },
    markBroken(url) {
      this.broken = { ...this.broken, [url]: true };
    },
    setAspect(url, img) {
      if (img.naturalWidth && img.naturalHeight) {
        this.aspects = { ...this.aspects, [url]: img.naturalWidth / img.naturalHeight };
      }
    },
    aspectOf(photo) {
      return this.aspects[photo?.preview] || 1.5;
    },
    revealThumb() {
      this.$nextTick?.(() => {
        const strip = this.$refs.strip;
        const thumb = strip?.children[this.selectedIndex()];
        // Only the strip moves: scrollIntoView would also move the page on a phone.
        if (!thumb) return;
        const left = thumb.offsetLeft - strip.offsetLeft;
        if (left < strip.scrollLeft) strip.scrollLeft = left - 16;
        else if (left + thumb.offsetWidth > strip.scrollLeft + strip.clientWidth) {
          strip.scrollLeft = left + thumb.offsetWidth - strip.clientWidth + 16;
        }
      });
    },

    /* Menus open from their button, close on Escape, outside click and choice, and give the focus back. */
    toggleMenu(name, ev) {
      if (this.openMenu === name) {
        this.closeMenu(true);
        return;
      }
      this.openMenu = name;
      this._menuButton = ev?.currentTarget || null;
      this.$nextTick?.(() => {
        const panel = this._menuButton?.parentElement;
        (panel?.querySelector('[role="menuitem"]:not(:disabled), [role="menuitemradio"][aria-checked="true"]')
          || panel?.querySelector('[role="menuitemradio"]:not(:disabled), textarea, a[href]'))?.focus();
      });
    },
    closeMenu(refocus = false) {
      if (!this.openMenu) return;
      this.openMenu = '';
      if (refocus) this._menuButton?.focus();
    },
    onMenuKeydown(ev) {
      if (!this.openMenu) return;
      if (ev.key === 'Escape') {
        ev.preventDefault();
        this.closeMenu(true);
        return;
      }
      if (this.openMenu === 'context') return;
      if (ev.key === 'Tab') {
        this.closeMenu(true);
        return;
      }
      const items = Array.from(ev.currentTarget.querySelectorAll('[role^="menuitem"]:not(:disabled)'));
      const at = items.indexOf(document.activeElement);
      const next = {
        ArrowDown: (at + 1) % items.length,
        ArrowUp: (at <= 0 ? items.length : at) - 1,
        Home: 0,
        End: items.length - 1,
      }[ev.key];
      if (next === undefined || !items.length) return;
      ev.preventDefault();
      items[next].focus();
    },
  };
};
