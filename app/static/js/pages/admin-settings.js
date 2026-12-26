/* Admin Settings & Prompts controller. */
const _MODULE_FIELDS = ['title', 'trigger_condition', 'content', 'is_active'];

function _shallowEqual(a, b) {
  const keys = Object.keys(b);
  for (let i = 0; i < keys.length; i += 1) {
    const k = keys[i];
    if (a[k] !== b[k]) return false;
  }
  return Object.keys(a).length === keys.length;
}

function _snapshotModules(list) {
  return Object.fromEntries(list.map((m) => [m.id, { ...m }]));
}

window.adminSettings = function adminSettings() {
  const boot = window.Metadata.readJsonScript('admin-settings-boot', { settings: {}, modules: [] });
  const initialCfg = boot.settings || {};
  const initialModules = boot.modules || [];
  return {
    activeTab: 'general',
    cfg: { ...initialCfg },
    savedCfg: { ...initialCfg },
    modules: initialModules.map((m) => ({ ...m })),
    moduleSnapshots: _snapshotModules(initialModules),
    expandedModules: {},
    turnstileSecretInput: '',
    testPrompt: 'Explain microstock metadata in one short sentence.',
    testing: false,
    savingSettings: false,
    savingAll: false,
    resettingPrompts: false,
    savingModuleIds: {},
    testOut: null,
    // What keeps Production Mode from accepting registrations, judged by the saved settings.
    registrationBlockers() {
      if (!boot.registrationNeedsTurnstile) return [];
      const saved = this.savedCfg;
      return [
        !saved.turnstile_enabled && 'Enable Challenge Protection',
        !saved.turnstile_site_key && 'Protection Site Key',
        !saved.turnstile_secret_set && 'Protection Secret Key',
      ].filter(Boolean);
    },
    settingsDirty() {
      return !_shallowEqual(this.cfg, this.savedCfg) || this.turnstileSecretInput.trim().length > 0;
    },
    isModuleDirty(m) {
      const snap = this.moduleSnapshots[m.id];
      if (!snap) return false;
      return _MODULE_FIELDS.some((field) => m[field] !== snap[field]);
    },
    dirtyModules() {
      return this.modules.filter((m) => this.isModuleDirty(m));
    },
    hasAnyUnsaved() {
      return this.settingsDirty() || this.dirtyModules().length > 0;
    },
    unsavedSummary() {
      const modCount = this.dirtyModules().length;
      const parts = [];
      if (this.settingsDirty()) parts.push('platform settings');
      if (modCount > 0) parts.push(`${modCount} prompt rule${modCount > 1 ? 's' : ''}`);
      return `Unsaved changes to ${parts.join(' & ')}`;
    },
    discardChanges() {
      this.cfg = { ...this.savedCfg };
      this.turnstileSecretInput = '';
      this.modules.forEach((m, idx) => {
        const snap = this.moduleSnapshots[m.id];
        if (snap) this.modules[idx] = { ...snap };
      });
      window.Metadata.toast('Unsaved changes discarded', 'info');
    },
    async saveAllDirty() {
      if (this.savingAll || this.savingSettings) return;
      this.savingAll = true;
      try {
        if (this.settingsDirty()) await this.saveSettings();
        for (const m of this.dirtyModules()) {
          await this.saveModule(m);
        }
      } finally {
        this.savingAll = false;
      }
    },
    async saveSettings() {
      if (this.savingSettings) return;
      this.savingSettings = true;
      const payload = { ...this.cfg };
      delete payload.turnstile_secret_set;
      if (this.turnstileSecretInput.trim()) payload.turnstile_secret = this.turnstileSecretInput.trim();
      try {
        this.cfg = await window.Metadata.apiFetch('/api/v1/admin/settings', { method: 'PUT', json: payload });
        this.savedCfg = { ...this.cfg };
        this.turnstileSecretInput = '';
        window.Metadata.toast('Settings saved', 'success');
      } catch (e) {
        window.Metadata.toast(e.message || 'Failed to save settings', 'error');
      } finally {
        this.savingSettings = false;
      }
    },
    async resetPrompts() {
      if (this.resettingPrompts) return;
      const ok = await window.Metadata.confirm({
        title: 'Reset all prompts to defaults?',
        message: 'This will overwrite your custom Base System Prompt and all Modular Prompt Rules with factory defaults.',
        confirmLabel: 'Reset Prompts',
        danger: true,
      });
      if (!ok) return;
      this.resettingPrompts = true;
      try {
        this.cfg = await window.Metadata.apiFetch('/api/v1/admin/settings/reset-prompts', { method: 'POST' });
        this.savedCfg = { ...this.cfg };
        this.modules = await window.Metadata.apiFetch('/api/v1/admin/prompt-modules');
        this.moduleSnapshots = _snapshotModules(this.modules);
        window.Metadata.toast('Prompts reset to default', 'success');
      } catch (e) {
        window.Metadata.toast(e.message || 'Failed to reset prompts', 'error');
      } finally {
        this.resettingPrompts = false;
      }
    },
    async saveModule(m) {
      if (this.savingModuleIds[m.id]) return;
      this.savingModuleIds[m.id] = true;
      try {
        const updated = await window.Metadata.apiFetch(`/api/v1/admin/prompt-modules/${m.id}`, {
          method: 'PATCH',
          json: { title: m.title, trigger_condition: m.trigger_condition, content: m.content, is_active: m.is_active },
        });
        Object.assign(m, updated);
        this.moduleSnapshots[m.id] = { ...m };
        window.Metadata.toast(`Module ${m.slug} saved`, 'success');
      } catch (e) {
        window.Metadata.toast(e.message || 'Failed to save module', 'error');
      } finally {
        delete this.savingModuleIds[m.id];
      }
    },
    async runTest() {
      if (this.testing) return;
      this.testing = true;
      this.testOut = null;
      try {
        this.testOut = await window.Metadata.apiFetch('/api/v1/admin/test-connection', {
          method: 'POST',
          json: { prompt: this.testPrompt },
        });
      } catch (e) {
        this.testOut = { success: false, error: e.message };
      } finally {
        this.testing = false;
      }
    },
  };
};
