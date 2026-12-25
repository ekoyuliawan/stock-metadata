/* Metadata Studio workspace controller (staging, browser media prep, SSE Mission Control). */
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
    cancelingBatch: false,
    retryingFailed: false,
    regeneratingBatch: false,
    uploadStatus: 'Preparing...',
    errorMsg: '',
    activeBatch: null,
    exportFormat: 'adobe_stock',
    _tracker: null,
    reloading: false,
    reloadQueued: false,
    fallbackModelId: '',
    regenerateModelId: '',
    elapsedText: '',
    wakeLock: new window.Metadata.WakeLockGuard(),
    ...window.Metadata.createCopyTracker(),

    async init() {
      const def = this.defaultModel();
      if (def) this.selectedModelId = def.id;
      if (this.$refs?.fallbackDialog) _workspaceRoot.Metadata.setupDialogBackdropDismiss(this.$refs.fallbackDialog);
      if (this.$refs?.regenerateDialog) _workspaceRoot.Metadata.setupDialogBackdropDismiss(this.$refs.regenerateDialog);
      if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
        window.addEventListener('pagehide', () => this.clearFiles());
      }
      let storedBatchId = '';
      try { storedBatchId = sessionStorage.getItem('metadata_active_batch_id') || ''; } catch {}
      const resumeId = this.initialBatchId || storedBatchId;
      if (!resumeId) return;
      await this.reloadBatch(resumeId);
      if (this.activeBatch && this.isRunning()) {
        this.startTracking(this.activeBatch.id);
      } else if (!this.activeBatch) {
        try { sessionStorage.removeItem('metadata_active_batch_id'); } catch {}
      }
    },
    statusBadgeClass(status) {
      if (status === 'completed') return 'ds-badge-success';
      if (status === 'failed') return 'ds-badge-danger';
      if (status === 'partial_failure') return 'ds-badge-warning';
      if (status === 'canceled') return 'ds-badge-neutral';
      return 'ds-badge-accent';
    },
    itemNote(it) {
      if (it.status === 'failed') return window.Metadata.formatError(it.error_code, it.error_message);
      if (it.error_message) return it.error_message;
      if (it.status === 'completed') return `${it.category} · ${it.keyword_count} keywords`;
      if (it.status === 'processing') return 'Processing...';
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
      await this.wakeLock.start();
      let trackingStarted = false;
      try {
        const assetIds = [];
        if (this.inputMode === 'media') {
          for (let i = 0; i < this.files.length; i++) {
            this.uploadStatus = `Optimizing & uploading ${i + 1}/${this.files.length}...`;
            assetIds.push(await this.uploadOne(this.files[i]));
          }
        }
        this.uploadStatus = 'Queuing background job...';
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
        this.activeBatch = batch;
        try { sessionStorage.setItem('metadata_active_batch_id', batch.id); } catch {}
        this.startTracking(batch.id);
        trackingStarted = true;
        this.refreshCredits();
      } catch (e) {
        this.errorMsg = e.message;
        if (window.turnstile) try { window.turnstile.reset(); } catch {}
      } finally {
        this.submitting = false;
        if (!trackingStarted || !this.isRunning()) await this.wakeLock.stop();
      }
    },
    isTerminalStatus(status) {
      return ['completed', 'partial_failure', 'failed', 'canceled'].includes(status);
    },
    _getTracker() {
      if (!this._tracker) {
        this._tracker = window.Metadata.createBatchStreamTracker({
          getBatch: () => this.activeBatch,
          isRunning: () => this.isRunning(),
          isTerminal: (s) => this.isTerminalStatus(s),
          onReload: (id) => this.reloadBatch(id),
          onStopWakeLock: () => this.wakeLock.stop(),
          onElapsed: (t) => { this.elapsedText = t; },
        });
      }
      return this._tracker;
    },
    stopTracking() {
      this._getTracker().stop();
    },
    async _applySseEvent(msg, batchId) {
      return await this._getTracker().applyEvent(msg, batchId);
    },
    startTracking(batchId) {
      this._getTracker().start(batchId);
    },
    async reloadBatch(batchId) {
      if (this.reloading) { this.reloadQueued = true; return; }
      this.reloading = true;
      try {
        do {
          this.reloadQueued = false;
          const latest = await window.Metadata.apiFetch(`/api/v1/batches/${batchId}`);
          if (this.activeBatch && this.activeBatch.id !== batchId) return;
          this.activeBatch = latest;
          if (this.isTerminalStatus(latest.status)) {
            this.stopTracking();
            await this.wakeLock.stop();
            await this.refreshCredits();
            return;
          }
        } while (this.reloadQueued);
      } catch {
      } finally {
        this.reloading = false;
      }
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
      if (!this.activeBatch || this.cancelingBatch) return;
      const ok = await window.Metadata.confirm({
        title: 'Cancel running batch?',
        message: 'Pending items will be canceled and reserved credits will be refunded.',
        confirmLabel: 'Cancel Batch',
        danger: true,
      });
      if (!ok) return;
      this.cancelingBatch = true;
      try {
        this.activeBatch = await window.Metadata.apiFetch(`/api/v1/batches/${this.activeBatch.id}/cancel`, { method: 'POST' });
        if (!this.isRunning()) { this.stopTracking(); await this.wakeLock.stop(); }
        await this.refreshCredits();
        window.Metadata.toast('Batch canceled', 'info');
      } catch (e) {
        window.Metadata.toast(e.message || 'Failed to cancel batch', 'error');
      } finally {
        this.cancelingBatch = false;
      }
    },
    manualFallbackChoices() {
      const firstFailed = (this.activeBatch?.items || []).find((i) => i.status === 'failed' && i.available_fallbacks?.length);
      if (firstFailed) return firstFailed.available_fallbacks;
      return this.usableModels(this.activeBatch?.input_mode);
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
      await this.wakeLock.start();
      try {
        this.activeBatch = await window.Metadata.apiFetch(`/api/v1/batches/${this.activeBatch.id}/retry-failed`, {
          method: 'POST',
          json: { model_row_id: this.fallbackModelId || null },
        });
        this.closeFallbackModal();
        this.startTracking(this.activeBatch.id);
        await this.refreshCredits();
      } catch (e) {
        this.errorMsg = e.message;
        this.closeFallbackModal();
        await this.wakeLock.stop();
        if (e.status === 409 && this.activeBatch?.id) await this.reloadBatch(this.activeBatch.id);
      } finally {
        this.retryingFailed = false;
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
      this.errorMsg = '';
      await this.wakeLock.start();
      try {
        this.activeBatch = await _workspaceRoot.Metadata.apiFetch(`/api/v1/batches/${this.activeBatch.id}/regenerate`, {
          method: 'POST',
          json: { model_row_id: this.regenerateModelId || null },
        });
        this.closeRegenerateModal();
        this.startTracking(this.activeBatch.id);
        await this.refreshCredits();
      } catch (e) {
        this.errorMsg = e.message;
        this.closeRegenerateModal();
        await this.wakeLock.stop();
        if (e.status === 409 && this.activeBatch?.id) {
          await this.reloadBatch(this.activeBatch.id);
        }
      } finally {
        this.regeneratingBatch = false;
      }
    },
    resetWorkspace() {
      this.stopTracking();
      this.wakeLock.stop();
      this.errorMsg = '';
      this.activeBatch = null;
      this.elapsedText = '';
      this.batchStartedAt = 0;
      this.copiedKey = '';
      try { sessionStorage.removeItem('metadata_active_batch_id'); } catch {}
      this.clearFiles();
    },
  };
};
