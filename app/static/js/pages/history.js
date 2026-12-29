/* History page controller: the finished Batches, their details, and the credit history. */
window.historyApp = function historyApp() {
  const TABS = ['batches', 'credits'];
  const FORMATS = [
    { id: 'adobe_stock', label: 'Adobe Stock' },
    { id: 'shutterstock', label: 'Shutterstock' },
    { id: 'freepik', label: 'Freepik' },
  ];
  const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
  const dayKey = (date) => `${date.getFullYear()}-${date.getMonth()}-${date.getDate()}`;

  return {
    formats: FORMATS,
    batches: [],
    credits: [],
    balance: 0,
    tab: 'batches',
    filter: 'all',
    menuKey: '',
    menuUp: false,
    opened: null,
    detail: null,
    detailLoading: false,
    detailError: '',
    selectedId: '',
    // Phones show the list of Items or one Item, not both.
    showItem: false,
    _request: 0,
    _menuButton: null,
    ...window.Metadata.createCopyTracker(),

    init() {
      const boot = window.Metadata.readJsonScript('history-boot', {});
      this.batches = boot.batches || [];
      this.credits = boot.credits || [];
      this.balance = boot.balance || 0;
      this.readHash();
      window.addEventListener?.('hashchange', () => this.readHash());
      if (this.$refs.detailDialog) window.Metadata.setupDialogBackdropDismiss(this.$refs.detailDialog);
    },

    readHash() {
      const name = (window.location?.hash || '').slice(1);
      this.tab = TABS.includes(name) ? name : 'batches';
    },
    setTab(name) {
      this.tab = name;
      this.closeMenu();
      window.history?.replaceState(null, '', `#${name}`);
    },
    onTabKey(event) {
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
      event.preventDefault();
      const next = TABS[(TABS.indexOf(this.tab) + 1) % TABS.length];
      this.setTab(next);
      event.currentTarget.querySelector(`#history-tab-${next}`)?.focus();
    },

    isRunning(batch) {
      return batch.status === 'pending' || batch.status === 'processing';
    },
    filteredBatches() {
      if (this.filter === 'ready') return this.batches.filter((b) => b.status === 'completed');
      if (this.filter === 'failures') return this.batches.filter((b) => b.failed_items > 0);
      return this.batches;
    },
    dayLabel(date, now = new Date()) {
      const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
      if (dayKey(date) === dayKey(now)) return 'Today';
      if (dayKey(date) === dayKey(yesterday)) return 'Yesterday';
      return new Intl.DateTimeFormat(undefined, { year: 'numeric', month: 'short', day: 'numeric' }).format(date);
    },
    // The Batches arrive newest first, so equal days are already next to each other.
    dayGroups(now = new Date()) {
      const groups = [];
      for (const batch of this.filteredBatches()) {
        const date = new Date(batch.created_at);
        const key = dayKey(date);
        if (groups.at(-1)?.key !== key) groups.push({ key, label: this.dayLabel(date, now), batches: [] });
        groups.at(-1).batches.push(batch);
      }
      return groups;
    },
    timeOf(iso) {
      return new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' }).format(new Date(iso));
    },
    dateTimeOf(iso) {
      return new Intl.DateTimeFormat(undefined, {
        year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
      }).format(new Date(iso));
    },

    batchName(batch) {
      if (batch.first_item_name) return batch.first_item_name;
      return batch.input_mode === 'text' ? 'Text Concept' : 'Untitled batch';
    },
    moreLabel(batch) {
      return batch.total_items > 1 ? `and ${batch.total_items - 1} more` : '';
    },
    batchStatus(batch) {
      if (this.isRunning(batch)) return { kind: 'running', text: 'Running' };
      if (batch.status === 'canceled') return { kind: 'canceled', text: 'Canceled' };
      const ready = batch.completed_items;
      const failed = batch.failed_items;
      if (!failed) return { kind: 'ok', text: `${ready} ready` };
      if (!ready) return { kind: 'fail', text: `${failed} failed` };
      return { kind: 'warn', text: `${ready} ready, ${failed} failed` };
    },

    exportHref(batch, format) {
      return `/api/v1/batches/${batch.id}/export.csv?format=${format}`;
    },
    exportName(batch, format) {
      return `aidoforyou_${format}_${batch.id.slice(0, 8)}.csv`;
    },
    exportNote(batch) {
      return plural(batch.completed_items, 'finished item');
    },

    toggleMenu(key, event) {
      if (this.menuKey === key) return this.closeMenu();
      this._menuButton = event.currentTarget;
      const wrap = this._menuButton.parentElement;
      // Open upward when the menu would not fit below the button and the phone's bottom bar.
      const room = (window.innerHeight || 0) - this._menuButton.getBoundingClientRect().bottom;
      this.menuUp = room < 240;
      this.menuKey = key;
      this.$nextTick?.(() => wrap.querySelector('[role="menuitem"]')?.focus());
    },
    closeMenu(refocus = false) {
      if (refocus) this._menuButton?.focus();
      this.menuKey = '';
    },
    onMenuKey(event) {
      if (!this.menuKey) return;
      if (event.key === 'Escape') {
        // Keeps the Details dialog open: only the menu closes.
        event.preventDefault();
        event.stopPropagation();
        this.closeMenu(true);
      } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        const items = [...event.currentTarget.querySelectorAll('[role="menuitem"]')];
        const step = event.key === 'ArrowDown' ? 1 : -1;
        const at = items.indexOf(event.target);
        items[(at + step + items.length) % items.length]?.focus();
      } else if (event.key === 'Tab') {
        this.closeMenu();
      }
    },

    onRowClick(batch, event) {
      // The buttons answer for themselves; a click that dismisses a menu does nothing else.
      if (event.target.closest('.hist-actions')) return undefined;
      if (this.menuKey) return this.closeMenu();
      return this.openDetail(batch);
    },
    openDetail(batch) {
      if (this.isRunning(batch)) return undefined;
      this.closeMenu();
      this.opened = batch;
      if (this.$refs.detailDialog && !this.$refs.detailDialog.open) this.$refs.detailDialog.showModal();
      return this.loadDetail();
    },
    async loadDetail() {
      const request = ++this._request;
      this.detail = null;
      this.detailError = '';
      this.detailLoading = true;
      this.selectedId = '';
      this.showItem = false;
      try {
        const detail = await window.Metadata.apiFetch(`/api/v1/batches/${this.opened.id}`);
        // A later open or retry owns the dialog now.
        if (request !== this._request) return;
        this.detail = detail;
        this.selectedId = detail.items[0]?.id || '';
      } catch (e) {
        if (request === this._request) this.detailError = e.message || 'The batch did not load.';
      } finally {
        if (request === this._request) this.detailLoading = false;
      }
    },
    closeDetail() {
      if (this.$refs.detailDialog?.open) this.$refs.detailDialog.close();
    },
    onDetailClosed() {
      this._request += 1;
      this.closeMenu();
    },

    items() {
      return this.detail?.items || [];
    },
    selected() {
      return this.items().find((i) => i.id === this.selectedId) || null;
    },
    selectedPosition() {
      return this.items().findIndex((i) => i.id === this.selectedId) + 1;
    },
    // On a phone the pane that had the focus is hidden, so it moves to the other one. Where both panes
    // show, the back button is not displayed and focusing it does nothing.
    selectItem(id) {
      this.selectedId = id;
      this.showItem = true;
      this.$nextTick?.(() => this.$refs.detailDialog.querySelector('.hist-back')?.focus());
    },
    showList() {
      this.showItem = false;
      this.$nextTick?.(() => this.$refs.detailDialog.querySelector('.hist-items [aria-current]')?.focus());
    },
    stepItem(step) {
      const next = this.items()[this.selectedPosition() - 1 + step];
      if (next) this.selectedId = next.id;
    },
    itemName(item) {
      return this.opened?.input_mode === 'text' ? 'Text Concept' : item.original_filename;
    },
    itemStatus(item) {
      if (item.status === 'completed') return { kind: 'ok', text: 'Ready' };
      if (item.status === 'failed') return { kind: 'fail', text: 'Failed' };
      return { kind: 'canceled', text: window.Metadata.formatLabel('status', item.status) };
    },
    keywordList(item) {
      return (item?.keywords || '').split(',').map((k) => k.trim()).filter(Boolean);
    },
    category(item) {
      return item.category_id ? `${item.category} (#${item.category_id})` : item.category;
    },
    copyAll(item) {
      return this.copyField(`${item.id}:all`, window.Metadata.formatMetadataBundle(item));
    },

    signed(delta) {
      const text = window.Metadata.formatNumber(delta);
      return delta > 0 ? `+${text}` : text;
    },
  };
};
