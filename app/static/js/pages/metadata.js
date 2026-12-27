/* Metadata Studio workspace controller (staging, browser media prep, dialogs). The active Batch belongs to
 * the Batch session (`batch-session.js`). */
const _workspaceRoot = typeof window !== 'undefined' ? window : globalThis;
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
    uploadStatus: 'Preparing...',
    errorMsg: '',
    batchSession: window.Metadata.createBatchSession({ screenLock: new window.Metadata.WakeLockGuard() }),
    exportFormat: 'adobe_stock',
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
        window.addEventListener('pagehide', () => this.clearFiles());
      }
      this.batchSession.onFinished = (batch) => {
        if (batch.cancel_requested) window.Metadata.toast('Batch canceled', 'info');
        this.refreshCredits();
      };
      const resumeId = this.initialBatchId || this.batchSession.rememberedId();
      if (resumeId) await this.batchSession.resume(resumeId);
    },
    bannerMessage() {
      const session = this.batchSession;
      return session.signedOut ? session.error : this.errorMsg || session.error;
    },
    dismissBanner() {
      this.errorMsg = '';
      this.batchSession.error = '';
    },
    statusBadgeClass(status) {
      if (status === 'completed') return 'ds-badge-success';
      if (status === 'failed') return 'ds-badge-danger';
      if (status === 'partial_failure') return 'ds-badge-warning';
      if (status === 'canceled') return 'ds-badge-neutral';
      return 'ds-badge-accent';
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
    generateButtonLabel() {
      const m = this.selectedModel();
      if (!m) return 'Select a Model';
      if (!m.platform) return 'Generate Metadata (BYOK · 0 Credits)';
      return `Generate Metadata (${this.requiredCredits()} Credits)`;
    },
    submitFromShortcut() {
      if (!this.submitting) this.startGeneration();
    },
    addFiles(fileList) {
      for (const f of Array.from(fileList || [])) {
        if (this.files.length >= this.maxBulk) {
          this.errorMsg = `Maximum ${this.maxBulk} files per batch.`;
          break;
        }
        if (window.Metadata.isSupportedMediaFile && !window.Metadata.isSupportedMediaFile(f)) {
          this.errorMsg = `Unsupported format "${f.name}". ${window.Metadata.SUPPORTED_MEDIA_HINT || 'Use JPG, PNG, WEBP, SVG, MP4, MOV, or WEBM.'}`;
          continue;
        }
        const preview = f.type && f.type.startsWith('image/') && !f.type.includes('svg') ? URL.createObjectURL(f) : '';
        const ext = (f.name.split('.').pop() || 'FILE').toUpperCase();
        this.files.push({ uid: `${Date.now()}-${Math.random()}`, file: f, preview, ext });
      }
    },
    removeFile(idx) {
      const [removed] = this.files.splice(idx, 1);
      if (removed?.preview) URL.revokeObjectURL(removed.preview);
    },
    clearFiles() {
      this.files.forEach((f) => { if (f.preview) URL.revokeObjectURL(f.preview); });
      this.files = [];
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
        confirmLabel: 'Delete Preset',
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
      try {
        const submitted = await this.batchSession.change(async () => {
          const assetIds = [];
          if (this.inputMode === 'media') {
            for (let i = 0; i < this.files.length; i++) {
              this.uploadStatus = `Optimizing & uploading ${i + 1}/${this.files.length}...`;
              assetIds.push(await this.uploadOne(this.files[i]));
            }
          }
          this.uploadStatus = 'Queuing background job...';
          const ts = document.querySelector('[name="cf-turnstile-response"]')?.value || null;
          return window.Metadata.apiFetch('/api/v1/batches', {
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
        const el = typeof document !== 'undefined' ? document.getElementById('header-credit-balance') : null;
        if (el) el.textContent = me.credit_balance;
      } catch {}
    },
    isRunning() {
      return this.activeBatch && ['pending', 'processing'].includes(this.activeBatch.status);
    },
    segmentPercent(kind) {
      if (!this.activeBatch || !this.activeBatch.total_items) return 0;
      const count = kind === 'completed'
        ? (this.activeBatch.completed_items || 0)
        : (kind === 'failed' ? (this.activeBatch.failed_items || 0) : (this.activeBatch.canceled_items || 0));
      return Math.round((count / this.activeBatch.total_items) * 100);
    },
    progressPercent() {
      if (!this.activeBatch || !this.activeBatch.total_items) return 0;
      const b = this.activeBatch;
      return Math.round((((b.completed_items || 0) + (b.failed_items || 0) + (b.canceled_items || 0)) / b.total_items) * 100);
    },
    singleItem() {
      return this.activeBatch?.items?.length === 1 ? this.activeBatch.items[0] : null;
    },
    async cancelBatch() {
      if (!this.isRunning() || this.cancelingBatch) return;
      const ok = await window.Metadata.confirm({
        title: 'Cancel running batch?',
        message: 'Pending items will be canceled and reserved credits will be refunded.',
        confirmLabel: 'Cancel Batch',
        danger: true,
      });
      if (!ok) return;
      try {
        if (await this.batchSession.cancel()) await this.refreshCredits();
      } catch (e) {
        window.Metadata.toast(e.message || 'Failed to cancel batch', 'error');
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
      const price = m.platform ? `${m.credit_cost} credits` : 'BYOK';
      return `${m.label} (${m.provider_name}) [${window.Metadata.formatLabel('tier', m.tier)} · ${price}]`;
    },
    retryCostLabel() {
      const model = this.manualFallbackChoices().find((m) => m.id === this.fallbackModelId);
      if (!model) return '';
      const count = this.activeBatch.retryable_items || 0;
      const items = `${count} ${count === 1 ? 'item' : 'items'}`;
      const price = model.platform ? `${model.credit_cost * count} credits` : '0 credits (BYOK)';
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
      this.clearFiles();
    },
  };
};
