/* API Connections: the list of BYOK Connections, the details of the selected one, and the dialog that
   adds a connection, a key or models. The calls and the shared state are in providers-core.js. */
(() => {
  const COMPANIES = ['gemini', 'openai', 'anthropic', 'deepseek', 'glm', 'groq'];
  const GATEWAYS = ['openrouter', '9router', 'litellm', 'custom'];
  const LITE_WORDS = ['lite', 'mini', 'nano', 'haiku', '8b'];
  const PRO_WORDS = ['pro', 'opus', 'sonnet', 'argon', 'large', 'max'];
  // Ids of models that do not write text about a photo, so none of them is suggested.
  const NOT_FOR_METADATA = /embed|whisper|tts|dall-e|imagen|image|audio|moderation|realtime|transcribe|rerank/i;
  const TIERS = { lite: 'Lite', flash: 'Flash', pro: 'Pro' };

  const blankWizard = (id) => ({
    id, step: 1, mode: 'new', slug: '', providerId: '', name: '', address: '', key: '', error: '', notice: '',
    byHandOffer: false, keyLabel: '', keyId: '', keyHint: '', keyFailed: false, keyProven: false,
    loading: false, found: [], search: '', handOpen: false, handId: '', handError: '',
  });

  /* The word-by-word match keeps "gemini" from reading as "mini". */
  function suggestedTier(modelId) {
    const words = String(modelId).toLowerCase().split(/[^a-z0-9]+/);
    if (words.some((w) => LITE_WORDS.includes(w))) return 'lite';
    if (words.some((w) => PRO_WORDS.includes(w))) return 'pro';
    return 'flash';
  }

  const isLocalAddress = (url) => /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])([:/]|$)/i.test(url || '');
  const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`;

  /* The dialog's state and steps. A page that mixes it in has providers-core's state, `selectedId`,
     `allowPrivate`, `select(id)` and `$refs.connectionDialog`. */
  window.Metadata.createConnectionDialog = function createConnectionDialog() {
    // Kept from the first look-up: Alpine finds refs from the element that called, and a step or a saved
    // key can remove that element while its call is still running.
    let element = null;
    return {
      wizard: blankWizard(0),

      presetBySlug(slug) {
        return this.presets.find((p) => p.slug === slug) || null;
      },
      serviceName(slug) {
        if (slug === 'custom') return 'Other service';
        return this.presetBySlug(slug)?.name || '';
      },
      serviceGroups() {
        const items = (slugs) => slugs
          .filter((slug) => this.presetBySlug(slug))
          .map((slug) => ({ slug, name: this.serviceName(slug) }));
        const unlisted = this.presets.map((p) => p.slug).filter((s) => !COMPANIES.includes(s) && !GATEWAYS.includes(s));
        return [
          { title: 'AI companies', items: items([...COMPANIES, ...unlisted]) },
          { title: 'Services that join many AI companies', items: items(GATEWAYS) },
        ];
      },
      keyPlaceholder(slug) {
        const service = slug === 'custom' ? '' : this.serviceName(slug);
        return service ? `Paste your ${service} key` : 'Paste your key';
      },
      wizardTitle() {
        const w = this.wizard;
        if (w.step === 1) return 'Which service do you use?';
        const name = this.providerById(w.providerId)?.name || this.serviceName(w.slug);
        if (w.step === 3) return `Choose models from ${name}`;
        if (w.mode === 'key') return `Add a key to ${name}`;
        return w.slug === 'custom' ? 'Connect another service' : `Connect ${name}`;
      },

      dialogElement() {
        element = element || this.$refs.connectionDialog;
        return element;
      },
      showDialog() {
        const dialog = this.dialogElement();
        if (dialog && !dialog.open) dialog.showModal();
      },
      closeWizard() {
        this.dialogElement()?.close();
      },
      /* However the dialog closed: forget what was typed, and take back a key that failed. */
      onWizardClosed() {
        const { id, providerId, keyId, keyFailed } = this.wizard;
        this.wizard = blankWizard(id + 1);
        if (keyFailed && keyId) this.removeFailedKey(providerId, keyId);
      },
      async removeFailedKey(providerId, keyId) {
        // Its test result goes with it.
        delete this.testResults[providerId];
        try {
          await this.apiDeleteKey(providerId, keyId);
        } catch (e) {
          window.Metadata.toast(e.message || 'The key that failed could not be removed', 'error');
        }
      },
      startWizard(changes) {
        this.wizard = { ...blankWizard(this.wizard.id + 1), ...changes };
        this.showDialog();
        this.focusStep();
      },
      /* A new step replaces the control that had the focus: give it to the first field, or the title. */
      focusStep() {
        const dialog = this.dialogElement();
        this.$nextTick(() => {
          if (!dialog?.querySelectorAll) return;
          const field = this.wizard.step === 2
            ? Array.from(dialog.querySelectorAll('form input')).find((el) => el.offsetParent)
            : null;
          (field || dialog.querySelector('h2'))?.focus();
        });
      },
      openAddConnection() {
        this.startWizard({});
      },
      openAddKey(provider) {
        this.startWizard({ mode: 'key', step: 2, slug: provider.slug, providerId: provider.id, address: provider.base_url });
      },
      pickService(slug) {
        const w = this.wizard;
        if (w.providerId && w.slug !== slug) {
          if (w.keyFailed && w.keyId) this.removeFailedKey(w.providerId, w.keyId);
          Object.assign(w, { providerId: '', keyId: '', keyHint: '', keyFailed: false, keyProven: false });
        }
        if (w.slug !== slug) {
          const base = this.presetBySlug(slug)?.base_url || '';
          Object.assign(w, { slug, key: '', name: '', address: isLocalAddress(base) && !this.allowPrivate ? '' : base });
        }
        Object.assign(w, { step: 2, error: '', byHandOffer: false });
        this.focusStep();
      },
      needsName() {
        return this.wizard.mode === 'new' && this.wizard.slug === 'custom';
      },
      needsAddress() {
        const w = this.wizard;
        if (w.mode !== 'new') return false;
        return w.slug === 'custom' || isLocalAddress(this.presetBySlug(w.slug)?.base_url);
      },
      addressHint() {
        return this.needsAddress() && !this.allowPrivate ? 'Use an address that is reachable from the internet.' : '';
      },
      keyNote() {
        const w = this.wizard;
        return this.needsAddress() ? this.presetBySlug(w.slug)?.note || '' : '';
      },

      keyAction() {
        const w = this.wizard;
        return w.mode === 'key' && this.modelsOf(w.providerId).length ? 'Add key' : 'Find models';
      },
      /* A key that passed stays; the step shows that instead of asking again. */
      keySaved() {
        return Boolean(this.wizard.keyId && this.wizard.keyProven);
      },
      finding() {
        return this.isBusy(`wizardKey:${this.wizard.id}`);
      },
      canFind() {
        const w = this.wizard;
        if (this.finding()) return false;
        if (this.needsName() && !w.name.trim()) return false;
        if (this.needsAddress() && !w.address.trim()) return false;
        return this.keySaved() || Boolean(w.key.trim());
      },
      freeName(base) {
        const taken = new Set(this.providers.map((p) => p.name.trim().toLowerCase()));
        let name = base;
        for (let n = 2; taken.has(name.toLowerCase()); n += 1) name = `${base} ${n}`;
        return name;
      },
      /* Creates the connection once, stores the key and runs the Connection Test on it. */
      async findModels() {
        if (!this.canFind()) return;
        const w = this.wizard;
        const { id } = w;
        const closed = () => this.wizard.id !== id;
        await this.withBusy(`wizardKey:${id}`, async () => {
          Object.assign(w, { error: '', byHandOffer: false });
          try {
            await this.saveWizardConnection(w);
            if (closed()) return;
            await this.saveWizardKey(w);
            const result = await this.apiTest(w.providerId, null);
            this.judgeTest(w, result, closed);
          } catch (e) {
            w.error = e.message || 'Request failed';
          }
        });
      },
      async saveWizardConnection(w) {
        const preset = this.presetBySlug(w.slug);
        const address = this.needsAddress() ? w.address.trim() : preset?.base_url || '';
        if (!w.providerId) {
          const created = await this.apiCreateProvider({
            slug: w.slug,
            name: this.needsName() ? w.name.trim() : this.freeName(preset.name),
            protocol: preset.protocol,
            base_url: address,
            peak_rpm: preset.default_rpm,
          });
          w.providerId = created.id;
          this.select(created.id);
          return;
        }
        if (w.mode !== 'new') return;
        const current = this.providerById(w.providerId);
        const changes = {};
        if (this.needsAddress() && current.base_url !== address) changes.base_url = address;
        if (this.needsName() && current.name !== w.name.trim()) changes.name = w.name.trim();
        if (!Object.keys(changes).length) return;
        await this.apiUpdateProvider(w.providerId, changes);
        if (this.selectedId === w.providerId) this.resetSettings();
      },
      async saveWizardKey(w) {
        const raw = w.key.trim();
        if (!raw) return;
        // A key that never passed is replaced. It goes first, so the same one can be sent again.
        if (w.keyId && !w.keyProven) {
          await this.apiDeleteKey(w.providerId, w.keyId);
          Object.assign(w, { keyId: '', keyFailed: false });
        }
        const key = await this.apiAddKey(w.providerId, { label: w.keyLabel.trim(), raw_key: raw });
        Object.assign(w, { keyId: key.id, keyHint: key.key_hint, keyFailed: false, keyProven: false });
      },
      judgeTest(w, result, closed) {
        // The test picks the key itself and names it by its hint, which short keys share. Only a result
        // that can be no other key says something about the one just typed.
        const keys = this.providerById(w.providerId)?.keys || [];
        const namesIt = result.key_hint === w.keyHint && keys.filter((k) => k.key_hint === w.keyHint).length === 1;
        const tested = Boolean(result.key_hint) && (keys.length === 1 || namesIt);
        const failed = result.status === 'failed';
        const othersTested = Boolean(result.key_hint) && !tested;
        if (failed && !othersTested) {
          w.keyFailed = tested;
          if (closed()) {
            if (w.keyFailed) this.removeFailedKey(w.providerId, w.keyId);
            return;
          }
          w.error = result.error || 'Connection test failed';
          w.byHandOffer = tested && !/^Authentication rejected/.test(w.error);
          return;
        }
        Object.assign(w, { key: '', keyProven: true });
        if (closed()) return;
        if (w.mode === 'key' && this.modelsOf(w.providerId).length) {
          window.Metadata.toast(
            tested ? 'API key added' : 'API key added. It is checked the first time it is used.',
            'success',
          );
          this.closeWizard();
          return;
        }
        this.showFound(w, result);
      },
      /* For a service that answers but does not list its models. */
      continueByHand() {
        const w = this.wizard;
        Object.assign(w, {
          step: 3, key: '', error: '', notice: '', byHandOffer: false,
          keyFailed: false, keyProven: true, found: [], handOpen: true,
        });
        this.focusStep();
      },

      showFound(w, result) {
        const added = new Set(this.modelsOf(w.providerId).map((m) => m.model_id));
        const rows = [...new Set(result.discovered_models || [])].map((modelId) => ({
          id: modelId,
          label: window.Metadata.humanizeModelLabel(modelId).slice(0, 80),
          tier: suggestedTier(modelId),
          on: false,
          added: added.has(modelId),
          error: '',
        }));
        const first = rows.find((r) => !r.added && !NOT_FOR_METADATA.test(r.id));
        if (first) first.on = true;
        Object.assign(w, {
          step: 3,
          loading: false,
          found: rows,
          search: '',
          handOpen: rows.length === 0,
          notice: result.status === 'healthy' ? '' : result.error || '',
        });
        this.focusStep();
      },
      /* "Add model": the models a fresh Connection Test finds. */
      async openAddModel(provider) {
        this.startWizard({ mode: 'model', step: 3, slug: provider.slug, providerId: provider.id, loading: true });
        const w = this.wizard;
        this.testedModel[provider.id] = '';
        const result = await this.apiTest(provider.id, null);
        if (this.wizard.id === w.id) this.showFound(this.wizard, result);
      },
      /* "Found 40 models" after a test on the page. */
      openFound(provider) {
        this.startWizard({ mode: 'model', step: 3, slug: provider.slug, providerId: provider.id });
        this.showFound(this.wizard, this.testResults[provider.id] || {});
      },
      /* A running check or save writes into this dialog, so it cannot move under it. */
      back() {
        if (this.finding() || this.saving()) return;
        const w = this.wizard;
        Object.assign(w, { step: w.step === 3 ? 2 : 1, error: '' });
        this.focusStep();
      },
      canGoBack() {
        const w = this.wizard;
        if (w.step === 2) return w.mode === 'new';
        return w.step === 3 && w.mode !== 'model';
      },
      shownModels() {
        const query = this.wizard.search.trim().toLowerCase();
        if (!query) return this.wizard.found;
        return this.wizard.found.filter((r) => `${r.id} ${r.label}`.toLowerCase().includes(query));
      },
      addByHand() {
        const w = this.wizard;
        const modelId = w.handId.trim();
        if (!modelId) return;
        const row = w.found.find((r) => r.id === modelId);
        if (row?.added || this.modelsOf(w.providerId).some((m) => m.model_id === modelId)) {
          w.handError = 'This model is already added.';
          return;
        }
        if (row) row.on = true;
        else {
          w.found.unshift({
            id: modelId,
            label: window.Metadata.humanizeModelLabel(modelId).slice(0, 80),
            tier: suggestedTier(modelId),
            on: true,
            added: false,
            error: '',
          });
        }
        Object.assign(w, { handId: '', handError: '', search: '' });
      },
      chosenModels() {
        return this.wizard.found.filter((r) => r.on && !r.added);
      },
      addCount() {
        return this.chosenModels().length;
      },
      addLabel() {
        const count = this.addCount();
        return count ? `Add ${plural(count, 'model')}` : 'Add models';
      },
      saving() {
        return this.isBusy(`wizardSave:${this.wizard.id}`);
      },
      /* One after another, so the priorities follow the list and one failure stops nothing else. */
      async addSelected() {
        const w = this.wizard;
        const { id } = w;
        const rows = this.chosenModels();
        if (!rows.length) return;
        await this.withBusy(`wizardSave:${id}`, async () => {
          let priority = Math.max(9, ...this.modelsOf(w.providerId).map((m) => m.fallback_priority)) + 1;
          let added = 0;
          for (const row of rows) {
            row.error = '';
            try {
              await this.apiCreateModel({
                provider_id: w.providerId,
                model_id: row.id,
                label: row.label,
                tier: row.tier,
                thinking_level: 'high',
                fallback_priority: Math.min(priority, 1000),
                allow_auto_fallback: true,
                supports_vision: true,
              });
              row.added = true;
              priority += 1;
              added += 1;
            } catch (e) {
              row.error = e.message || 'Request failed';
            }
          }
          if (this.wizard.id !== id || rows.some((r) => r.error)) return;
          window.Metadata.toast(`Added ${plural(added, 'model')}`, 'success');
          this.closeWizard();
        });
      },
      suggestedTier,
    };
  };

  window.connectionsApp = function connectionsApp() {
    const boot = window.Metadata.readJsonScript('providers-boot-data', {});
    const failed = (e) => window.Metadata.toast(e.message || 'Request failed', 'error');

    return {
      ...window.Metadata.createProviderCore({ apiBase: '/api/v1/byok' }),
      ...window.Metadata.createConnectionDialog(),
      allowPrivate: Boolean(boot.allow_private_urls),
      selectedId: '',
      now: 0,
      clock: () => Date.now(),
      openMenu: '',
      menuButton: null,
      inlineKey: '',
      advancedOpen: false,
      settings: { name: '', base_url: '', peak_rpm: 0, custom_proxy_url: '' },
      settingsError: '',
      modelErrors: {},
      testedModel: {},
      editForm: {
        id: '', model_id: '', label: '', tier: 'flash', thinking_level: 'high',
        fallback_priority: 10, allow_auto_fallback: true, supports_vision: true,
      },
      editError: '',

      init() {
        this.now = this.clock();
        // Rest times count down while the page stays open.
        if (typeof setInterval === 'function') setInterval(() => { this.now = this.clock(); }, 15_000);
        for (const dialog of [this.$refs?.connectionDialog, this.$refs?.editModelDialog]) {
          if (dialog) window.Metadata.setupDialogBackdropDismiss(dialog);
        }
        const needy = this.providers.find((p) => ['warn', 'wait'].includes(this.statusOf(p).kind));
        this.select((needy || this.providers[0])?.id || '');
      },

      current() {
        return this.providerById(this.selectedId);
      },
      select(id) {
        this.selectedId = id;
        this.openMenu = '';
        this.inlineKey = '';
        this.advancedOpen = false;
        this.modelErrors = {};
        this.resetSettings();
      },
      /* A click in the list: on a phone the details are below it. */
      choose(id) {
        this.select(id);
        if (typeof window.matchMedia !== 'function' || !window.matchMedia('(max-width: 900px)').matches) return;
        const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        this.$nextTick(() => this.$refs.details?.scrollIntoView({ behavior: still ? 'auto' : 'smooth', block: 'start' }));
      },

      logo(provider) {
        return window.Metadata.serviceLogo(provider.slug);
      },
      initial(name) {
        return String(name || '').trim().slice(0, 1).toUpperCase();
      },

      restMinutes(key) {
        const until = Date.parse(key.cooldown_until || '');
        return until > this.now ? Math.ceil((until - this.now) / 60_000) : 0;
      },
      restText(minutes, long = false) {
        if (minutes < 60) return long ? plural(minutes, 'minute') : `${minutes} min`;
        const hours = Math.floor(minutes / 60);
        const rest = minutes % 60;
        if (long) return rest ? `${plural(hours, 'hour')} ${plural(rest, 'minute')}` : plural(hours, 'hour');
        return rest ? `${hours} h ${rest} min` : `${hours} h`;
      },
      activeKeys(provider) {
        return provider.keys.filter((k) => k.is_active);
      },
      statusOf(provider) {
        const keys = this.activeKeys(provider);
        if (!keys.length) return { kind: 'warn', text: 'Needs an API key' };
        if (keys.every((k) => this.restMinutes(k))) return { kind: 'rest', text: 'Resting' };
        const models = this.modelsOf(provider.id);
        if (!models.length) return { kind: 'wait', text: 'No models yet' };
        if (!models.some((m) => m.is_active)) return { kind: 'wait', text: 'No models on' };
        return { kind: 'ok', text: 'Working' };
      },
      subtitle(provider) {
        return {
          'Needs an API key': 'Add a key to use it',
          Resting: 'Back in Metadata Studio when a key has rested',
          'No models yet': 'Add a model to use it',
          'No models on': 'Switch a model on to use it',
          Working: 'Ready to use in Metadata Studio',
        }[this.statusOf(provider).text];
      },
      keyName(key, index) {
        return key.label || `Key ${index + 1}`;
      },
      requestsText(key) {
        return `${Number(key.total_requests).toLocaleString('en-US')} ${key.total_requests === 1 ? 'request' : 'requests'}`;
      },
      keyStatus(key) {
        const minutes = this.restMinutes(key);
        if (minutes) return { kind: 'rest', text: `Rests ${this.restText(minutes)}` };
        if (!key.is_active) return { kind: 'wait', text: 'Off' };
        return { kind: 'ok', text: 'In use' };
      },
      restNotice(provider) {
        const keys = this.activeKeys(provider);
        const resting = keys.filter((k) => this.restMinutes(k)).sort((a, b) => this.restMinutes(a) - this.restMinutes(b));
        if (!resting.length) return '';
        const soonest = this.restText(this.restMinutes(resting[0]), true);
        const others = keys.length - resting.length;
        if (!others) {
          return keys.length === 1
            ? `Your key is resting and is back in ${soonest}.`
            : `All your keys are resting. The first one is back in ${soonest}.`;
        }
        const carryOn = others === 1 ? 'Your other key carries on.' : 'Your other keys carry on.';
        if (resting.length > 1) return `${resting.length} keys are resting. The first is back in ${soonest}. ${carryOn}`;
        const limit = /429|rate|quota|exhaust/i.test(resting[0].last_error || '') ? 'reached its limit' : 'had a problem';
        const name = this.keyName(resting[0], provider.keys.indexOf(resting[0]));
        return `${name} ${limit} and rests for ${soonest}. ${carryOn}`;
      },

      // ---- menus -------------------------------------------------------------
      toggleMenu(id, button) {
        if (this.openMenu === id) {
          this.closeMenu();
          return;
        }
        this.openMenu = id;
        this.menuButton = button;
        this.$nextTick(() => button?.parentElement.querySelector('[role="menuitem"]')?.focus());
      },
      closeMenu({ refocus = false } = {}) {
        if (!this.openMenu) return;
        this.openMenu = '';
        if (refocus) this.menuButton?.focus();
      },
      onMenuKeydown(event) {
        if (!this.openMenu) return;
        if (event.key === 'Escape' || event.key === 'Tab') {
          if (event.key === 'Escape') event.preventDefault();
          this.closeMenu({ refocus: true });
          return;
        }
        const items = Array.from(event.currentTarget.querySelectorAll('[role="menuitem"]'));
        const at = items.indexOf(event.target);
        const next = {
          ArrowDown: (at + 1) % items.length,
          ArrowUp: (at <= 0 ? items.length : at) - 1,
          Home: 0,
          End: items.length - 1,
        }[event.key];
        if (next === undefined || !items.length) return;
        event.preventDefault();
        items[next].focus();
      },

      // ---- keys --------------------------------------------------------------
      /* The key field of a connection without one goes through the same steps as the dialog. */
      async connectInline(provider) {
        const raw = this.inlineKey.trim();
        if (!raw) return;
        this.inlineKey = '';
        this.openAddKey(provider);
        this.wizard.key = raw;
        await this.findModels();
      },
      async useKeyNow(provider, key) {
        await this.withBusy(`resetKey:${key.id}`, async () => {
          try {
            await this.apiResetCooldown(provider.id, key.id);
          } catch (e) {
            failed(e);
          }
        });
      },
      async removeKey(provider, key, index) {
        this.closeMenu({ refocus: true });
        const ok = await window.Metadata.confirm({
          title: 'Remove API key?',
          message: `Remove "${this.keyName(key, index)}" from ${provider.name}?`,
          confirmLabel: 'Remove key',
          danger: true,
        });
        if (!ok) return;
        await this.withBusy(`delKey:${key.id}`, async () => {
          try {
            await this.apiDeleteKey(provider.id, key.id);
            window.Metadata.toast('API key removed', 'success');
          } catch (e) {
            failed(e);
          }
        });
      },

      // ---- models ------------------------------------------------------------
      tierName(tier) {
        return TIERS[tier] || tier;
      },
      modelsText(provider) {
        const models = this.modelsOf(provider.id);
        return models.length ? `${models.filter((m) => m.is_active).length} of ${models.length} on` : '';
      },
      async toggleModel(model, event) {
        const on = event.target.checked;
        const { ran } = await this.withBusy(`model:${model.id}`, async () => {
          delete this.modelErrors[model.id];
          try {
            await this.apiUpdateModel(model.id, { is_active: on });
          } catch (e) {
            event.target.checked = model.is_active;
            this.modelErrors[model.id] = e.message || 'Request failed';
          }
        });
        if (!ran) event.target.checked = model.is_active;
      },
      openEditModel(model) {
        this.closeMenu({ refocus: true });
        const fields = Object.keys(this.editForm);
        this.editForm = Object.fromEntries(fields.map((f) => [f, model[f]]));
        this.editError = '';
        this.$refs.editModelDialog?.showModal();
      },
      closeEditModel() {
        this.$refs.editModelDialog?.close();
      },
      async saveModelEdit() {
        await this.withBusy('saveModel', async () => {
          this.editError = '';
          const { id, ...changes } = this.editForm;
          try {
            const saved = await this.apiUpdateModel(id, changes);
            this.closeEditModel();
            window.Metadata.toast(`Saved ${saved.label}`, 'success');
          } catch (e) {
            this.editError = e.message || 'Request failed';
          }
        });
      },
      async removeModel(model) {
        this.closeMenu({ refocus: true });
        const ok = await window.Metadata.confirm({
          title: 'Delete model?',
          message: `Delete "${model.label}" from this connection?`,
          confirmLabel: 'Delete model',
          danger: true,
        });
        if (!ok) return;
        await this.withBusy(`delModel:${model.id}`, async () => {
          try {
            await this.apiDeleteModel(model.id);
            window.Metadata.toast('Model deleted', 'success');
          } catch (e) {
            failed(e);
          }
        });
      },

      // ---- Connection Test ---------------------------------------------------
      testing(provider) {
        return this.isBusy(`test:${provider.id}`);
      },
      async testConnection(provider, model = null) {
        this.closeMenu({ refocus: true });
        await this.withBusy(`test:${provider.id}`, async () => {
          delete this.testResults[provider.id];
          this.testedModel[provider.id] = model?.label || '';
          const result = await this.apiTest(provider.id, model?.model_id);
          // The server ends the rest of a key that passed.
          if (result.status === 'healthy') {
            provider.keys.filter((k) => k.key_hint === result.key_hint).forEach((k) => { k.cooldown_until = null; });
          }
        });
      },
      testSummary(provider) {
        const result = this.testResults[provider.id];
        if (!result) return null;
        const ok = result.status === 'healthy';
        const tested = this.testedModel[provider.id];
        return {
          // Degraded: the gateway answers but the model does not.
          kind: ok ? 'ok' : (result.status === 'degraded' ? 'warn' : 'fail'),
          text: ok ? `${tested ? `${tested}: ` : ''}It works, ${result.latency_ms} ms` : result.error,
          found: result.discovered_models?.length || 0,
        };
      },

      // ---- settings ----------------------------------------------------------
      resetSettings() {
        const p = this.current();
        this.settings = {
          name: p?.name || '',
          base_url: p?.base_url || '',
          peak_rpm: p?.peak_rpm || 0,
          custom_proxy_url: p?.custom_proxy_url || '',
        };
        this.settingsError = '';
      },
      settingsChanges() {
        const p = this.current();
        if (!p) return {};
        return Object.fromEntries(Object.entries(this.settings).filter(([field, value]) => value !== p[field]));
      },
      settingsDirty() {
        return Object.keys(this.settingsChanges()).length > 0;
      },
      async saveSettings() {
        const { id } = this.current();
        await this.withBusy('saveSettings', async () => {
          this.settingsError = '';
          try {
            await this.apiUpdateProvider(id, this.settingsChanges());
            if (this.selectedId === id) this.resetSettings();
            window.Metadata.toast('Settings saved', 'success');
          } catch (e) {
            this.settingsError = e.message || 'Request failed';
          }
        });
      },
      async toggleProxy(provider, event) {
        const on = event.target.checked;
        const { ran } = await this.withBusy(`proxy:${provider.id}`, async () => {
          try {
            await this.apiUpdateProvider(provider.id, { use_proxy: on });
          } catch (e) {
            event.target.checked = provider.use_proxy;
            this.settingsError = e.message || 'Request failed';
          }
        });
        if (!ran) event.target.checked = provider.use_proxy;
      },
      async deleteConnection(provider) {
        const ok = await window.Metadata.confirm({
          title: 'Delete connection?',
          message: `Delete "${provider.name}" along with all its API keys and models?`,
          confirmLabel: 'Delete connection',
          danger: true,
        });
        if (!ok) return;
        await this.withBusy(`delProv:${provider.id}`, async () => {
          try {
            await this.apiDeleteProvider(provider.id);
            this.select(this.providers[0]?.id || '');
            window.Metadata.toast(`Deleted ${provider.name}`, 'success');
          } catch (e) {
            failed(e);
          }
        });
      },
    };
  };
})();
