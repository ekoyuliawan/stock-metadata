/* State and API calls for Providers, keys, Models and Connection Tests, shared by API Connections and the
   Admin's Providers & Models page. Every call updates the state and throws the server's message on failure;
   the page decides how to say it. */
window.Metadata.createProviderCore = function createProviderCore({ apiBase, bootId = 'providers-boot-data' }) {
  const boot = window.Metadata.readJsonScript(bootId, { providers: [], models: [], presets: [] });
  const call = (path, method, json) => window.Metadata.apiFetch(
    `${apiBase}${path}`,
    json === undefined ? { method } : { method, json },
  );

  return {
    apiBase,
    presets: boot.presets || [],
    providers: boot.providers || [],
    models: boot.models || [],
    testResults: {},
    ...window.Metadata.createBusyTracker(),

    providerById(id) {
      return this.providers.find((p) => p.id === id) || null;
    },
    modelsOf(providerId) {
      return this.models.filter((m) => m.provider_id === providerId);
    },

    async apiCreateProvider(payload) {
      const created = await call('/providers', 'POST', payload);
      this.providers.push(created);
      return this.providerById(created.id);
    },
    async apiUpdateProvider(id, changes) {
      const updated = await call(`/providers/${id}`, 'PATCH', changes);
      const current = this.providerById(id);
      // A change of settings never changes the keys, so the list in hand stays.
      if (current) Object.assign(current, updated, { keys: current.keys });
      this.modelsOf(id).forEach((m) => { m.provider_name = updated.name ?? m.provider_name; });
      return updated;
    },
    async apiDeleteProvider(id) {
      await call(`/providers/${id}`, 'DELETE');
      this.providers = this.providers.filter((p) => p.id !== id);
      this.models = this.models.filter((m) => m.provider_id !== id);
      delete this.testResults[id];
    },

    async apiAddKey(providerId, { label, raw_key }) {
      const key = await call(`/providers/${providerId}/keys`, 'POST', { label, raw_key });
      this.providerById(providerId)?.keys.push(key);
      return key;
    },
    async apiDeleteKey(providerId, keyId) {
      await call(`/providers/${providerId}/keys/${keyId}`, 'DELETE');
      const provider = this.providerById(providerId);
      if (provider) provider.keys = provider.keys.filter((k) => k.id !== keyId);
    },
    async apiResetCooldown(providerId, keyId) {
      const key = await call(`/providers/${providerId}/keys/${keyId}/reset-cooldown`, 'POST');
      const keys = this.providerById(providerId)?.keys || [];
      const at = keys.findIndex((k) => k.id === keyId);
      if (at !== -1) keys[at] = key;
      return key;
    },

    /* A request that fails reads like a failed test, so a page has one shape to show. */
    async apiTest(providerId, modelId) {
      let result;
      try {
        result = await call(`/providers/${providerId}/test`, 'POST', { prompt: 'Reply with OK', model_id: modelId || null });
      } catch (e) {
        result = { success: false, status: 'failed', error: e.message || 'Connection test failed' };
      }
      this.testResults[providerId] = result;
      return result;
    },

    async apiCreateModel(payload) {
      const created = await call('/models', 'POST', payload);
      const current = this.models.find((m) => m.id === created.id);
      if (current) Object.assign(current, created);
      else this.models.push(created);
      return created;
    },
    async apiUpdateModel(id, changes) {
      const updated = await call(`/models/${id}`, 'PATCH', changes);
      const current = this.models.find((m) => m.id === id);
      if (current) Object.assign(current, updated);
      return updated;
    },
    async apiDeleteModel(id) {
      await call(`/models/${id}`, 'DELETE');
      this.models = this.models.filter((m) => m.id !== id);
    },
    async apiReloadModels() {
      this.models = await call('/models', 'GET');
    },
  };
};
