/* Admin Settings & Prompts controller. */
const _MODULE_FIELDS = ['title', 'trigger_condition', 'content', 'is_active'];

function _snapshotModules(list) {
  return Object.fromEntries(list.map((m) => [m.id, { ...m }]));
}

// The names the page shows, so the save bar can say what changed.
const _SETTING_LABELS = {
  max_bulk_files: 'Most files per batch',
  max_upload_mb: 'Largest preview',
  api_timeout_seconds: 'AI timeout',
  media_resolution: 'Picture detail',
  google_search_enabled: 'Google Search',
  gemini_proxy_url: 'Gemini proxy',
  trial_credits: 'Trial credits',
  trial_days: 'Trial length',
  tier_cost_lite: 'Lite price',
  tier_cost_flash: 'Flash price',
  tier_cost_pro: 'Pro price',
  allow_free_byok: 'Own AI account after the trial',
  turnstile_enabled: 'Bot protection',
  turnstile_site_key: 'Site key',
  trial_credits_google_only: 'Trial credits only with Google',
  google_login_enabled: 'Google sign-in',
  google_client_id: 'Client ID',
  base_prompt: 'Base instructions',
};

// A value the server refuses (422) arrives as a list, not as a sentence.
function _errorText(e) {
  const detail = e.data?.detail;
  if (!Array.isArray(detail)) return e.message || 'The changes could not be saved.';
  return detail.map((d) => `${_SETTING_LABELS[d.loc.at(-1)] || d.loc.at(-1)}: ${d.msg}`).join(' ');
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
    googleSecretInput: '',
    showGoogleSecret: false,
    redirectUri: boot.googleRedirectUri || '',
    testPrompt: 'Explain microstock metadata in one short sentence.',
    testing: false,
    saving: false,
    saveError: '',
    resettingPrompts: false,
    showSecret: false,
    testOut: null,
    init() {
      window.addEventListener('beforeunload', (ev) => {
        if (!this.hasAnyUnsaved()) return;
        ev.preventDefault();
        ev.returnValue = '';
      });
    },
    // Arrow keys move between the tabs.
    moveTab(step) {
      const tabs = ['general', 'prices', 'protection', 'prompts'];
      this.activeTab = tabs[(tabs.indexOf(this.activeTab) + step + tabs.length) % tabs.length];
      this.$nextTick(() => document.getElementById(`adm-tab-${this.activeTab}`)?.focus());
    },
    // What keeps Production Mode from accepting registrations, judged by the saved settings.
    registrationBlockers() {
      if (!boot.registrationNeedsTurnstile) return [];
      const saved = this.savedCfg;
      return [
        !saved.turnstile_enabled && 'Turn on bot protection',
        !saved.turnstile_site_key && 'Site key',
        !saved.turnstile_secret_set && 'Secret key',
      ].filter(Boolean);
    },
    // Whether people can sign up with Google, judged by the saved settings.
    googleReady() {
      const saved = this.savedCfg;
      return Boolean(saved.google_login_enabled && saved.google_client_id && saved.google_client_secret_set);
    },
    noTrialCredits() {
      const saved = this.savedCfg;
      return Boolean(saved.trial_credits > 0 && saved.trial_credits_google_only && !this.googleReady());
    },
    copyRedirectUri() {
      return window.Metadata.copyText(this.redirectUri);
    },
    changes() {
      const list = Object.keys(this.savedCfg)
        .filter((key) => this.cfg[key] !== this.savedCfg[key])
        .map((key) => _SETTING_LABELS[key] || key);
      if (this.turnstileSecretInput.trim()) list.push('Secret key');
      if (this.googleSecretInput.trim()) list.push('Client secret');
      return list;
    },
    settingsDirty() {
      return this.changes().length > 0;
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
      const rules = this.dirtyModules().map((m) => `rule “${m.title}”`);
      return `Changed: ${[...this.changes(), ...rules].join(', ')}`;
    },
    discardChanges() {
      this.cfg = { ...this.savedCfg };
      this.turnstileSecretInput = '';
      this.googleSecretInput = '';
      this.saveError = '';
      this.modules.forEach((m, idx) => {
        const snap = this.moduleSnapshots[m.id];
        if (snap) this.modules[idx] = { ...snap };
      });
    },
    async saveAll() {
      if (this.saving || !this.hasAnyUnsaved()) return;
      this.saving = true;
      this.saveError = '';
      const emptied = Object.keys(this.savedCfg).filter(
        (key) => typeof this.savedCfg[key] === 'number' && !Number.isFinite(this.cfg[key]),
      );
      if (emptied.length) {
        this.saveError = emptied.map((key) => `${_SETTING_LABELS[key] || key}: enter a number.`).join(' ');
        this.saving = false;
        return;
      }
      try {
        if (this.settingsDirty()) await this.saveSettings();
        for (const m of this.dirtyModules()) {
          await this.saveModule(m).catch((e) => {
            throw new Error(`Rule “${m.title}”: ${_errorText(e)}`);
          });
        }
        window.Metadata.toast('Settings saved', 'success');
      } catch (e) {
        this.saveError = _errorText(e);
      } finally {
        this.saving = false;
      }
    },
    async saveSettings() {
      const payload = { ...this.cfg };
      delete payload.turnstile_secret_set;
      delete payload.google_client_secret_set;
      if (this.googleSecretInput.trim()) payload.google_client_secret = this.googleSecretInput.trim();
      if (this.turnstileSecretInput.trim()) payload.turnstile_secret = this.turnstileSecretInput.trim();
      this.cfg = await window.Metadata.apiFetch('/api/v1/admin/settings', { method: 'PUT', json: payload });
      this.savedCfg = { ...this.cfg };
      this.turnstileSecretInput = '';
      this.googleSecretInput = '';
    },
    async resetPrompts() {
      if (this.resettingPrompts) return;
      const ok = await window.Metadata.confirm({
        title: 'Reset prompts?',
        message:
          'Your base instructions and your changes to the built-in rules are replaced with the original text. Unsaved rule edits are lost. Rules you added stay.',
        confirmLabel: 'Reset prompts',
        danger: true,
      });
      if (!ok) return;
      this.resettingPrompts = true;
      try {
        const res = await window.Metadata.apiFetch('/api/v1/admin/settings/reset-prompts', { method: 'POST' });
        this.cfg.base_prompt = this.savedCfg.base_prompt = res.base_prompt;
        this.modules = await window.Metadata.apiFetch('/api/v1/admin/prompt-modules');
        this.moduleSnapshots = _snapshotModules(this.modules);
        window.Metadata.toast('Prompts reset to the original text', 'success');
      } catch (e) {
        window.Metadata.toast(e.message || 'Failed to reset prompts', 'error');
      } finally {
        this.resettingPrompts = false;
      }
    },
    async saveModule(m) {
      const updated = await window.Metadata.apiFetch(`/api/v1/admin/prompt-modules/${m.id}`, {
        method: 'PATCH',
        json: { title: m.title, trigger_condition: m.trigger_condition, content: m.content, is_active: m.is_active },
      });
      Object.assign(m, updated);
      this.moduleSnapshots[m.id] = { ...m };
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
