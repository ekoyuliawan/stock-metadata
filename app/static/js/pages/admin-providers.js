/* The Admin's Providers & Models page: the backup order of each Tier and the list of Providers. A Provider's
   details and the "Add provider" dialog are in connection-parts.js, the calls in providers-core.js. */
(() => {
  const TIERS = [['lite', 'Lite'], ['flash', 'Flash'], ['pro', 'Pro']];
  const SEARCH_ABOVE = 12;

  const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`;
  /* As the server sorts: by priority, then by name, character by character. */
  const serverOrder = (a, b) => a.model.fallback_priority - b.model.fallback_priority
    || (a.model.label < b.model.label ? -1 : Number(a.model.label > b.model.label));

  /* One column per Tier. `ranked` holds the Models that take over on their own, the numbered ones first;
     `manual` those that run only when chosen. The server runs the numbered ones in this order. */
  window.Metadata.backupColumns = function backupColumns(providers, models) {
    const byId = new Map(providers.map((p) => [p.id, p]));
    const row = (model) => {
      const provider = byId.get(model.provider_id);
      let note = '';
      if (!model.is_active || !provider?.is_active) note = 'Switched off';
      else if (!provider.keys.some((k) => k.is_active)) note = 'Skipped, no API key';
      // A photo never goes to a Model that cannot read it; a Text Concept still does.
      const textOnly = !note && !model.supports_vision;
      const sub = note || (textOnly ? 'Text only, skipped for photos' : provider.name);
      return { model, provider, note, sub, warn: Boolean(note) || textOnly, rank: null };
    };
    return TIERS.map(([tier, name]) => {
      const rows = models.filter((m) => m.tier === tier).map(row).sort(serverOrder);
      const automatic = rows.filter((r) => r.model.allow_auto_fallback);
      const numbered = automatic.filter((r) => !r.note);
      numbered.forEach((r, i) => { r.rank = i + 1; });
      return {
        tier,
        name,
        ranked: [...numbered, ...automatic.filter((r) => r.note)],
        manual: rows.filter((r) => !r.model.allow_auto_fallback),
      };
    });
  };

  window.adminProviders = function adminProviders() {
    const boot = window.Metadata.readJsonScript('providers-boot-data', {});
    const core = window.Metadata.createProviderCore({ apiBase: '/api/v1/admin' });
    const details = window.Metadata.createConnectionDetails();

    return {
      ...core,
      ...window.Metadata.createConnectionDialog(),
      ...details,
      // The Admin's Providers may run next to the app.
      allowPrivate: true,
      tierCosts: boot.tier_costs || {},
      tab: 'order',
      search: '',
      orderError: '',
      orderNews: '',
      actionError: '',

      init() {
        this.startClock();
        this.readTab();
        const dialogs = [this.$refs?.manageDialog, this.$refs?.connectionDialog, this.$refs?.editModelDialog];
        for (const dialog of dialogs) if (dialog) window.Metadata.setupDialogBackdropDismiss(dialog);
      },

      // ---- tabs --------------------------------------------------------------
      readTab() {
        this.tab = window.location?.hash === '#providers' ? 'providers' : 'order';
      },
      setTab(tab) {
        this.tab = tab;
        this.openMenu = '';
        window.history?.replaceState(null, '', `#${tab}`);
      },
      onTabKeydown(event) {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        // Gone from the event by the next tick.
        const list = event.currentTarget;
        const next = { Home: 'order', End: 'providers' }[event.key] || (this.tab === 'order' ? 'providers' : 'order');
        this.setTab(next);
        this.$nextTick(() => list?.querySelector('[aria-selected="true"]')?.focus());
      },

      // ---- backup order ------------------------------------------------------
      searchable() {
        return this.models.length > SEARCH_ABOVE;
      },
      searching() {
        return this.searchable() && Boolean(this.search.trim());
      },
      columns() {
        const query = this.searching() ? this.search.trim().toLowerCase() : '';
        const matches = ({ model, provider }) =>
          `${model.label} ${model.model_id} ${provider?.name}`.toLowerCase().includes(query);
        return window.Metadata.backupColumns(this.providers, this.models).map((column) => {
          const cost = this.tierCosts[column.tier] ?? 0;
          return {
            ...column,
            cost: `${window.Metadata.formatCredits(cost)} a file`,
            ranked: column.ranked.filter(matches),
            manual: column.manual.filter(matches),
            empty: !column.ranked.length && !column.manual.length,
          };
        });
      },
      /* The numbered Models of a Tier, whatever the search shows. */
      numbered(tier) {
        const column = window.Metadata.backupColumns(this.providers, this.models).find((c) => c.tier === tier);
        return column.ranked;
      },
      canMove(row, direction) {
        if (row.rank === null || this.searching()) return false;
        const last = this.numbered(row.model.tier).filter((r) => r.rank !== null).length;
        const to = row.rank + direction;
        return to >= 1 && to <= last;
      },
      /* Swaps two neighbours, numbers the Tier 10, 20, 30 and saves the priorities that changed. */
      async move(row, direction, button = null) {
        if (!this.canMove(row, direction) || this.isBusy('order')) return;
        const { id, tier, label } = row.model;
        const order = this.numbered(tier).map((r) => r.model);
        const at = order.findIndex((m) => m.id === id);
        [order[at], order[at + direction]] = [order[at + direction], order[at]];
        const step = order.length > 100 ? 1 : 10;
        const changes = order
          .map((model, i) => ({ model, priority: (i + 1) * step }))
          .filter(({ model, priority }) => model.fallback_priority !== priority);
        await this.withBusy('order', async () => {
          this.orderError = '';
          this.orderNews = `${label} is now number ${at + direction + 1}`;
          // The list moves at once; the server catches up.
          const before = changes.map(({ model }) => model.fallback_priority);
          let saved = 0;
          changes.forEach(({ model, priority }) => { model.fallback_priority = priority; });
          this.keepFocus(button, id, direction);
          try {
            for (const { model, priority } of changes) {
              await this.apiUpdateModel(model.id, { fallback_priority: priority });
              saved += 1;
            }
          } catch (e) {
            this.orderNews = '';
            this.orderError = e.message || 'Request failed';
            changes.slice(saved).forEach(({ model }, i) => { model.fallback_priority = before[saved + i]; });
            try {
              await this.apiReloadModels();
            } catch {
              this.orderError += '. Reload the page to see the saved order.';
            }
          }
        });
      },
      /* A moved row keeps the focus, on the other button when it reached an end. */
      keepFocus(button, id, direction) {
        const root = button?.closest('.pm-columns');
        if (!root) return;
        this.$nextTick(() => {
          const find = (way) => root.querySelector(`[data-move="${way}:${id}"]:not(.pm-hidden)`);
          (find(direction) || find(-direction))?.focus();
        });
      },
      async makeDefault(model) {
        this.closeMenu({ refocus: true });
        await this.withBusy('default', async () => {
          try {
            await this.apiUpdateModel(model.id, { is_default: true });
            this.models.forEach((m) => { m.is_default = m.id === model.id; });
            window.Metadata.toast(`${model.label} is now the default`, 'success');
          } catch (e) {
            this.fail(e);
          }
        });
      },
      async setActive(model, on) {
        this.closeMenu({ refocus: true });
        await this.withBusy(`model:${model.id}`, async () => {
          try {
            await this.apiUpdateModel(model.id, { is_active: on });
          } catch (e) {
            this.fail(e);
          }
        });
      },

      // ---- Providers ---------------------------------------------------------
      modelCountText(provider) {
        const count = this.modelsOf(provider.id).length;
        return count ? plural(count, 'model') : 'No models yet';
      },
      keysText(provider) {
        if (!provider.keys.length) return 'No API key';
        const resting = this.activeKeys(provider).filter((k) => this.restMinutes(k)).length;
        return `${plural(provider.keys.length, 'API key')}${resting ? `, ${resting} resting` : ''}`;
      },
      select(id) {
        details.select.call(this, id);
        this.actionError = '';
        if (this.tab !== 'providers' && this.$refs?.connectionDialog?.open) this.setTab('providers');
      },
      openManage(provider) {
        this.select(provider.id);
        const dialog = this.$refs?.manageDialog;
        dialog?.showModal();
        if (!provider.keys.length) {
          this.$nextTick(() => dialog?.querySelector('.conn-inline input')?.focus());
        }
      },
      closeManage() {
        this.$refs?.manageDialog?.close();
      },
      onManageClosed() {
        this.openMenu = '';
        this.inlineKey = '';
        this.actionError = '';
      },
      withBusy(key, fn) {
        this.actionError = '';
        return core.withBusy.call(this, key, fn);
      },
      /* Inside the dialog a toast would sit behind it. */
      fail(e) {
        const message = e.message || 'Request failed';
        if (this.$refs?.manageDialog?.open) this.actionError = message;
        else window.Metadata.toast(message, 'error');
      },
      deleteQuestion(provider) {
        const models = this.modelsOf(provider.id).length;
        const keys = provider.keys.length;
        const gone = [models && plural(models, 'model'), keys && plural(keys, 'API key')].filter(Boolean);
        const verb = models + keys === 1 ? 'is' : 'are';
        return {
          title: 'Delete provider?',
          message: `Delete "${provider.name}"? ${gone.length
            ? `Its ${gone.join(' and ')} ${verb} deleted with it.`
            : 'It has no models or API keys.'}`,
          confirmLabel: 'Delete provider',
          danger: true,
        };
      },
      modelQuestion(model) {
        return {
          title: 'Delete model?',
          message: `Delete "${model.label}" from ${model.provider_name}?`,
          confirmLabel: 'Delete model',
          danger: true,
        };
      },
      afterDelete() {
        this.closeManage();
        this.selectedId = '';
      },
      nextPriority(providerId, tier) {
        return Math.max(0, ...this.models.filter((m) => m.tier === tier).map((m) => m.fallback_priority)) + 10;
      },
    };
  };
})();
