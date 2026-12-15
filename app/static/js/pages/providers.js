/* Unified Admin & BYOK Provider / Key Pool / Model Catalog controller. */
window.Metadata.createProviderManager = function createProviderManager({ apiBase, isAdmin, bootId }) {
  const boot = window.Metadata.readJsonScript(bootId || 'providers-boot-data', {
    providers: [],
    models: [],
    presets: [],
  });
  const defaultProvForm = isAdmin
    ? { slug: '9router', name: '', protocol: 'openai_compatible', base_url: '', peak_rpm: 20, use_proxy: false, custom_proxy_url: '' }
    : { slug: '9router', name: '9Router', protocol: 'openai_compatible', base_url: 'http://localhost:20128/v1', peak_rpm: 30, use_proxy: false, custom_proxy_url: '' };

  function notifyTestOutcome(provName, res) {
    const kind = res.status === 'healthy' ? 'success' : (res.status === 'degraded' ? 'info' : 'error');
    const msg = res.status === 'healthy'
      ? `${provName}: OK (${res.latency_ms}ms)`
      : (res.status === 'degraded'
        ? `${provName}: Gateway OK, ping failed for ${res.model_id}`
        : `${provName}: ${res.error}`);
    window.Metadata.toast(msg, kind);
  }

  return {
    apiBase,
    isAdmin: Boolean(isAdmin),
    presets: boot.presets || [],
    providers: boot.providers || [],
    models: boot.models || [],
    keyDrafts: {},
    openKeyForms: {},
    testResults: {},
    testModelPick: {},
    showAddProvider: false,
    showAddModel: false,
    tierFilter: '',
    providerFilter: '',
    modelFormError: '',
    conflictModel: null,
    editProvError: '',
    editModelError: '',
    settingDefaultId: '',
    ...window.Metadata.createBusyTracker(),
    get creatingProvider() { return this.isBusy('createProv'); },
    get savingProvider() { return this.isBusy('saveProv'); },
    get creatingModel() { return this.isBusy('createModel'); },
    get savingModel() { return this.isBusy('saveModel'); },
    editProvForm: { id: '', name: '', base_url: '', peak_rpm: 20 },
    editProvSnapshot: '',
    editModelForm: {
      id: '', model_id: '', label: '', tier: 'flash', thinking_level: 'high',
      fallback_priority: 10, allow_auto_fallback: true, supports_vision: true, is_active: true, is_default: false,
    },
    editModelSnapshot: '',
    provForm: { ...defaultProvForm },
    modelForm: {
      provider_id: '', model_id: '', label: '', tier: 'flash', thinking_level: 'high',
      fallback_priority: 10, allow_auto_fallback: true, supports_vision: true, supports_video: false,
    },
    init() {
      if (this.$refs.editProvDialog) window.Metadata.setupDialogBackdropDismiss(this.$refs.editProvDialog);
      if (this.$refs.editModelDialog) window.Metadata.setupDialogBackdropDismiss(this.$refs.editModelDialog);
    },
    filteredModels() {
      return this.models.filter((m) => {
        if (this.tierFilter && m.tier !== this.tierFilter) return false;
        if (this.providerFilter && m.provider_id !== this.providerFilter) return false;
        return true;
      });
    },
    applyPreset(p) {
      this.provForm.slug = p.slug;
      this.provForm.name = p.name;
      this.provForm.protocol = p.protocol;
      this.provForm.base_url = p.base_url;
      this.provForm.peak_rpm = p.default_rpm;
      this.provForm.use_proxy = false;
      this.provForm.custom_proxy_url = '';
      this.showAddProvider = true;
    },
    selectedPresetNote() {
      const p = this.presets.find((x) => x.slug === this.provForm.slug);
      return p?.note || '';
    },
    findRegisteredModel(providerId, modelId) {
      const target = String(modelId || '').trim();
      if (!providerId || !target) return null;
      return this.models.find((m) => m.provider_id === providerId && m.model_id === target && m.is_active !== false) || null;
    },
    isModelRegistered(providerId, modelId) {
      return Boolean(this.findRegisteredModel(providerId, modelId));
    },
    prefillDiscoveredModel(providerId, modelId) {
      this.modelFormError = '';
      this.conflictModel = null;
      const existing = this.findRegisteredModel(providerId, modelId);
      if (existing) {
        this.openEditModel(existing);
        window.Metadata.toast(`"${modelId}" is already registered — opened Edit modal`, 'info');
        return;
      }
      this.modelForm.provider_id = providerId;
      this.modelForm.model_id = modelId;
      this.modelForm.label = window.Metadata.humanizeModelLabel(modelId);
      this.showAddModel = true;
      this.$nextTick(() => {
        if (this.$refs.modelIdInput) this.$refs.modelIdInput.scrollIntoView({ behavior: 'smooth', block: 'center' });
        if (this.$refs.modelLabelInput) this.$refs.modelLabelInput.focus();
      });
      window.Metadata.toast(`Prefilled "${modelId}" — review tier and save`, 'info');
    },
    async createProvider() {
      await this.withBusy('createProv', async () => {
        try {
          const created = await window.Metadata.apiFetch(`${this.apiBase}/providers`, { method: 'POST', json: this.provForm });
          this.providers.push(created);
          if (this.isAdmin) this.provForm.name = '';
          this.showAddProvider = false;
          this.openKeyForms[created.id] = true;
          if (!this.modelForm.provider_id) this.modelForm.provider_id = created.id;
          window.Metadata.toast(this.isAdmin ? 'Provider created' : 'Connection added — now add an API key', 'success');
        } catch (e) {
          window.Metadata.toast(e.message || 'Request failed', 'error');
        }
      });
    },
    openEditProvider(prov) {
      this.editProvError = '';
      this.editProvForm = { id: prov.id, name: prov.name, base_url: prov.base_url || '', peak_rpm: prov.peak_rpm };
      this.editProvSnapshot = JSON.stringify(this.editProvForm);
      if (this.$refs.editProvDialog && !this.$refs.editProvDialog.open) this.$refs.editProvDialog.showModal();
    },
    closeEditProvider() {
      this.editProvError = '';
      if (this.$refs.editProvDialog && this.$refs.editProvDialog.open) this.$refs.editProvDialog.close();
    },
    editProvDirty() {
      return JSON.stringify(this.editProvForm) !== this.editProvSnapshot;
    },
    async saveProviderEdit() {
      await this.withBusy('saveProv', async () => {
        this.editProvError = '';
        try {
          const updated = await window.Metadata.apiFetch(`${this.apiBase}/providers/${this.editProvForm.id}`, {
            method: 'PATCH',
            json: { name: this.editProvForm.name, base_url: this.editProvForm.base_url, peak_rpm: this.editProvForm.peak_rpm },
          });
          const idx = this.providers.findIndex((p) => p.id === updated.id);
          if (idx !== -1) this.providers[idx] = updated;
          this.models.forEach((m) => { if (m.provider_id === updated.id) m.provider_name = updated.name; });
          this.closeEditProvider();
          window.Metadata.toast(`Updated ${updated.name}`, 'success');
        } catch (e) {
          this.editProvError = e.message || 'Request failed';
          window.Metadata.toast(this.editProvError, 'error');
        }
      });
    },
    async deleteProvider(prov) {
      if (this.isBusy(`delProv:${prov.id}`)) return;
      const ok = await window.Metadata.confirm({
        title: this.isAdmin ? 'Delete platform provider?' : 'Delete connection?',
        message: `Delete "${prov.name}" along with all its API keys and models?`,
        confirmLabel: this.isAdmin ? 'Delete Provider' : 'Delete Connection',
        danger: true,
      });
      if (!ok) return;
      await this.withBusy(`delProv:${prov.id}`, async () => {
        try {
          await window.Metadata.apiFetch(`${this.apiBase}/providers/${prov.id}`, { method: 'DELETE' });
          this.providers = this.providers.filter((p) => p.id !== prov.id);
          this.models = this.models.filter((m) => m.provider_id !== prov.id);
          if (this.modelForm.provider_id === prov.id) this.modelForm.provider_id = '';
          window.Metadata.toast(`Deleted ${prov.name}`, 'success');
        } catch (e) {
          window.Metadata.toast(e.message || 'Request failed', 'error');
        }
      });
    },
    async toggleProxy(prov, ev) {
      const enabled = ev.target.checked;
      const { ran } = await this.withBusy(`proxy:${prov.id}`, async () => {
        try {
          const updated = await window.Metadata.apiFetch(`${this.apiBase}/providers/${prov.id}`, {
            method: 'PATCH',
            json: { use_proxy: enabled },
          });
          prov.use_proxy = updated.use_proxy;
        } catch (e) {
          ev.target.checked = prov.use_proxy;
          window.Metadata.toast(e.message || 'Request failed', 'error');
        }
      });
      if (!ran) ev.target.checked = prov.use_proxy;
    },
    async saveProxy(prov) {
      await this.withBusy(`saveProxy:${prov.id}`, async () => {
        try {
          await window.Metadata.apiFetch(`${this.apiBase}/providers/${prov.id}`, {
            method: 'PATCH',
            json: { use_proxy: prov.use_proxy, custom_proxy_url: prov.custom_proxy_url },
          });
          window.Metadata.toast('Custom Proxy Endpoint saved', 'success');
        } catch (e) {
          window.Metadata.toast(e.message || 'Request failed', 'error');
        }
      });
    },
    async addKey(providerId) {
      const raw_key = (this.keyDrafts[providerId + '_key'] || '').trim();
      const label = (this.keyDrafts[providerId + '_label'] || '').trim();
      if (!raw_key) return;
      await this.withBusy(`addKey:${providerId}`, async () => {
        try {
          const key = await window.Metadata.apiFetch(`${this.apiBase}/providers/${providerId}/keys`, {
            method: 'POST',
            json: { label, raw_key },
          });
          this.providers.find((x) => x.id === providerId)?.keys.push(key);
          this.keyDrafts[providerId + '_key'] = '';
          this.keyDrafts[providerId + '_label'] = '';
          this.openKeyForms[providerId] = false;
          window.Metadata.toast('API key added', 'success');
        } catch (e) {
          window.Metadata.toast(e.message || 'Request failed', 'error');
        }
      });
    },
    async resetCooldown(providerId, keyId) {
      await this.withBusy(`resetKey:${keyId}`, async () => {
        try {
          const k = await window.Metadata.apiFetch(`${this.apiBase}/providers/${providerId}/keys/${keyId}/reset-cooldown`, {
            method: 'POST',
          });
          const p = this.providers.find((x) => x.id === providerId);
          if (p) {
            const idx = p.keys.findIndex((x) => x.id === keyId);
            if (idx !== -1) p.keys[idx] = k;
          }
          window.Metadata.toast('Cooldown cleared', 'success');
        } catch (e) {
          window.Metadata.toast(e.message || 'Request failed', 'error');
        }
      });
    },
    async deleteKey(providerId, keyObj) {
      if (this.isBusy(`delKey:${keyObj.id}`)) return;
      const ok = await window.Metadata.confirm({
        title: 'Remove API key?',
        message: `Remove key "${keyObj.label || keyObj.key_hint}" from this connection?`,
        confirmLabel: 'Remove Key',
        danger: true,
      });
      if (!ok) return;
      await this.withBusy(`delKey:${keyObj.id}`, async () => {
        try {
          await window.Metadata.apiFetch(`${this.apiBase}/providers/${providerId}/keys/${keyObj.id}`, { method: 'DELETE' });
          const p = this.providers.find((x) => x.id === providerId);
          if (p) p.keys = p.keys.filter((k) => k.id !== keyObj.id);
          window.Metadata.toast('API key removed', 'success');
        } catch (e) {
          window.Metadata.toast(e.message || 'Request failed', 'error');
        }
      });
    },
    async testConnection(prov, modelId = '') {
      await this.withBusy(`test:${prov.id}`, async () => {
        try {
          const res = await window.Metadata.apiFetch(`${this.apiBase}/providers/${prov.id}/test`, {
            method: 'POST',
            json: { prompt: 'Reply with OK', model_id: modelId || null },
          });
          this.testResults[prov.id] = res;
          if (!this.testModelPick[prov.id] && res.discovered_models?.length) {
            this.testModelPick[prov.id] = res.model_id && res.discovered_models.includes(res.model_id)
              ? res.model_id
              : res.discovered_models[0];
          }
          notifyTestOutcome(prov.name, res);
        } catch (e) {
          this.testResults[prov.id] = { success: false, status: 'failed', error: e.message || 'Connection test failed' };
          window.Metadata.toast(e.message || 'Connection test failed', 'error');
        }
      });
    },
    testProv(prov, modelId = '') {
      return this.testConnection(prov, modelId);
    },
    async createModel() {
      await this.withBusy('createModel', async () => {
        this.modelFormError = '';
        this.conflictModel = null;
        try {
          const m = await window.Metadata.apiFetch(`${this.apiBase}/models`, { method: 'POST', json: this.modelForm });
          const existingIdx = this.models.findIndex((x) => x.id === m.id);
          if (existingIdx !== -1) Object.assign(this.models[existingIdx], m);
          else this.models.push(m);
          this.modelForm.model_id = '';
          this.modelForm.label = '';
          this.showAddModel = false;
          window.Metadata.toast('Model added', 'success');
        } catch (e) {
          this.modelFormError = e.message || 'Request failed';
          this.conflictModel = this.findRegisteredModel(this.modelForm.provider_id, this.modelForm.model_id);
          window.Metadata.toast(this.modelFormError, 'error');
        }
      });
    },
    editConflictModel() {
      if (!this.conflictModel) return;
      const target = this.conflictModel;
      this.modelFormError = '';
      this.conflictModel = null;
      this.openEditModel(target);
    },
    openEditModel(m) {
      this.editModelError = '';
      this.editModelForm = {
        id: m.id, model_id: m.model_id, label: m.label, tier: m.tier, thinking_level: m.thinking_level,
        fallback_priority: m.fallback_priority, allow_auto_fallback: m.allow_auto_fallback,
        supports_vision: m.supports_vision, is_active: m.is_active, is_default: m.is_default,
      };
      this.editModelSnapshot = JSON.stringify(this.editModelForm);
      if (this.$refs.editModelDialog && !this.$refs.editModelDialog.open) this.$refs.editModelDialog.showModal();
    },
    closeEditModel() {
      this.editModelError = '';
      if (this.$refs.editModelDialog && this.$refs.editModelDialog.open) this.$refs.editModelDialog.close();
    },
    editModelDirty() {
      return JSON.stringify(this.editModelForm) !== this.editModelSnapshot;
    },
    async saveModelEdit() {
      await this.withBusy('saveModel', async () => {
        this.editModelError = '';
        try {
          const f = this.editModelForm;
          const updated = await window.Metadata.apiFetch(`${this.apiBase}/models/${f.id}`, {
            method: 'PATCH',
            json: {
              model_id: f.model_id, label: f.label, tier: f.tier, thinking_level: f.thinking_level,
              fallback_priority: f.fallback_priority, allow_auto_fallback: f.allow_auto_fallback,
              supports_vision: f.supports_vision, is_active: f.is_active,
            },
          });
          const target = this.models.find((x) => x.id === f.id);
          if (target) Object.assign(target, updated);
          this.closeEditModel();
          window.Metadata.toast(`Saved ${updated.label}`, 'success');
        } catch (e) {
          this.editModelError = e.message || 'Failed to save model';
          window.Metadata.toast(this.editModelError, 'error');
        }
      });
    },
    async setDefault(m, ev) {
      if (this.settingDefaultId) return;
      const prevDefaultId = (this.models.find((x) => x.is_default) || {}).id;
      this.settingDefaultId = m.id;
      try {
        await window.Metadata.apiFetch(`${this.apiBase}/models/${m.id}`, { method: 'PATCH', json: { is_default: true } });
        this.models.forEach((x) => { x.is_default = (x.id === m.id); });
        window.Metadata.toast(`${m.label} set as default`, 'success');
      } catch (e) {
        this.models.forEach((x) => { x.is_default = (x.id === prevDefaultId); });
        if (ev && ev.target) ev.target.checked = false;
        window.Metadata.toast(e.message || 'Failed to update default model', 'error');
      } finally {
        this.settingDefaultId = '';
      }
    },
    async deleteModel(modelObj) {
      if (this.isBusy(`delModel:${modelObj.id}`)) return;
      const ok = await window.Metadata.confirm({
        title: this.isAdmin ? 'Delete platform model?' : 'Delete BYOK model?',
        message: `Remove "${modelObj.label}" (${modelObj.model_id})?`,
        confirmLabel: 'Delete Model',
        danger: true,
      });
      if (!ok) return;
      await this.withBusy(`delModel:${modelObj.id}`, async () => {
        try {
          await window.Metadata.apiFetch(`${this.apiBase}/models/${modelObj.id}`, { method: 'DELETE' });
          this.models = this.models.filter((m) => m.id !== modelObj.id);
          window.Metadata.toast('Model removed', 'success');
        } catch (e) {
          window.Metadata.toast(e.message || 'Failed to delete model', 'error');
        }
      });
    },
  };
};

window.byokApp = function byokApp() {
  return window.Metadata.createProviderManager({ apiBase: '/api/v1/byok', isAdmin: false, bootId: 'providers-boot-data' });
};

window.adminProviders = function adminProviders() {
  return window.Metadata.createProviderManager({ apiBase: '/api/v1/admin', isAdmin: true, bootId: 'providers-boot-data' });
};
