/* Global application shell controller: theme, avatar menu, quick switcher, toasts, and sign-out. */
(() => {
  const boot = window.Metadata.readJsonScript('metadata-shell-boot', {});
  window.Metadata.setLabels(boot.ui_labels || {});

  function applyTheme(dark, schemeHint) {
    document.documentElement.classList.toggle('dark', dark);
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.content = schemeHint || (dark ? 'dark' : 'light');
  }

  function buildCommands(shell) {
    const items = [
      { id: 'nav-metadata', label: 'Metadata Studio', group: 'Workspace', hint: 'Go', href: '/' },
      { id: 'nav-history', label: 'History', group: 'Workspace', hint: 'Go', href: '/history' },
      { id: 'nav-connections', label: 'API Connections', group: 'Workspace', hint: 'Go', href: '/connections' },
    ];
    if (shell.isAdmin) {
      items.push(
        { id: 'adm-settings', label: 'Settings & Prompts', group: 'Admin', hint: 'Go', href: '/admin/settings' },
        { id: 'adm-providers', label: 'Providers & Models', group: 'Admin', hint: 'Go', href: '/admin/providers' },
        { id: 'adm-users', label: 'Users & Credits', group: 'Admin', hint: 'Go', href: '/admin/users' },
        { id: 'adm-logs', label: 'System Logs', group: 'Admin', hint: 'Go', href: '/admin/logs' }
      );
    }
    items.push(
      { id: 'act-theme', label: 'Switch light or dark', group: 'Action', hint: 'Theme', action: () => shell.toggleTheme() }
    );
    return items;
  }

  window.metadataShell = function metadataShell(isAdmin = boot.is_admin || false) {
    return {
      isAdmin: Boolean(isAdmin),
      accountMenuOpen: false,
      signingOut: false,
      cmdQuery: '',
      cmdIndex: 0,
      isDark: document.documentElement.classList.contains('dark'),
      toasts: [],
      init() {
        window.Metadata.localizeTimestamps();
        // On a phone the admin pages are a row that scrolls sideways; show the current one.
        document.querySelector('.ui-side [aria-current="page"]')?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
        this._bindDialog(this.$refs.cmdDialog, () => {
          this.cmdQuery = '';
          this.cmdIndex = 0;
        });
        this._bindGlobalListeners();
        // Said once by the server, so it waits until it is dismissed. Added after the live region exists.
        if (boot.notice) this.$nextTick(() => this.pushToast({ message: boot.notice, sticky: true }));
      },
      _bindDialog(dlg, onClose) {
        if (!dlg) return;
        window.Metadata.setupDialogBackdropDismiss(dlg);
        dlg.addEventListener('close', onClose);
      },
      _bindGlobalListeners() {
        window.addEventListener('keydown', (ev) => {
          if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === 'k') {
            ev.preventDefault();
            this.toggleCommandPalette();
          }
        });
        const mq = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)');
        if (mq && mq.addEventListener) {
          mq.addEventListener('change', (ev) => {
            let stored = null;
            try { stored = localStorage.getItem('metadata_theme'); } catch {}
            if (stored !== 'dark' && stored !== 'light') {
              this.isDark = ev.matches;
              applyTheme(this.isDark, 'light dark');
            }
          });
        }
        window.addEventListener('storage', (e) => {
          if (e.key !== 'metadata_theme') return;
          const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
          const dark = e.newValue === 'dark' ? true : (e.newValue === 'light' ? false : prefersDark);
          this.isDark = dark;
          applyTheme(dark, (e.newValue === 'dark' || e.newValue === 'light') ? e.newValue : 'light dark');
        });
      },
      accountItems() {
        return Array.from(this.$refs.accountMenu?.querySelectorAll('[role="menuitem"]') || []);
      },
      toggleAccountMenu() {
        if (this.accountMenuOpen) {
          this.closeAccountMenu();
          return;
        }
        this.accountMenuOpen = true;
        this.$nextTick(() => this.accountItems()[0]?.focus());
      },
      closeAccountMenu({ refocus = false } = {}) {
        if (!this.accountMenuOpen) return;
        this.accountMenuOpen = false;
        if (refocus) this.$refs.accountButton?.focus();
      },
      onAccountKeydown(ev) {
        if (!this.accountMenuOpen) return;
        if (ev.key === 'Escape') {
          ev.preventDefault();
          this.closeAccountMenu({ refocus: true });
          return;
        }
        if (ev.key === 'Tab') {
          // Not prevented: the focus goes on to whatever follows the avatar button.
          this.closeAccountMenu({ refocus: true });
          return;
        }
        const items = this.accountItems();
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
      openSwitcherFromMenu() {
        // Focus goes back to the avatar button first, so closing the switcher returns it there.
        this.closeAccountMenu({ refocus: true });
        this.openCommandPalette();
      },
      allCommands() {
        return buildCommands(this);
      },
      filteredCommands() {
        const q = this.cmdQuery.trim().toLowerCase();
        const list = this.allCommands();
        if (!q) return list;
        return list.filter((c) => c.label.toLowerCase().includes(q) || c.group.toLowerCase().includes(q));
      },
      moveCmd(delta) {
        const list = this.filteredCommands();
        if (!list.length) { this.cmdIndex = 0; return; }
        this.cmdIndex = (this.cmdIndex + delta + list.length) % list.length;
      },
      runSelectedCmd() {
        const list = this.filteredCommands();
        if (!list.length) return;
        this.executeCommand(list[this.cmdIndex] || list[0]);
      },
      executeCommand(item) {
        this.closeCommandPalette();
        if (item.href) {
          window.location.href = item.href;
        } else if (typeof item.action === 'function') {
          item.action();
        }
      },
      openCommandPalette() {
        const dlg = this.$refs.cmdDialog;
        if (!dlg) return;
        this.cmdQuery = '';
        this.cmdIndex = 0;
        if (!dlg.open) dlg.showModal();
        this.$nextTick(() => {
          if (this.$refs.cmdInput) this.$refs.cmdInput.focus();
        });
      },
      closeCommandPalette() {
        const dlg = this.$refs.cmdDialog;
        if (dlg && dlg.open) dlg.close();
      },
      toggleCommandPalette() {
        const dlg = this.$refs.cmdDialog;
        if (!dlg) return;
        if (dlg.open) this.closeCommandPalette();
        else this.openCommandPalette();
      },
      pushToast(detail) {
        const id = Date.now() + Math.random();
        this.toasts.push({ id, message: detail.message, kind: detail.kind || 'info' });
        if (!detail.sticky) setTimeout(() => this.removeToast(id), 4500);
      },
      removeToast(id) {
        this.toasts = this.toasts.filter((t) => t.id !== id);
      },
      toggleTheme() {
        const nextDark = !this.isDark;
        const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
        this.isDark = nextDark;
        if (nextDark === prefersDark) {
          try { localStorage.removeItem('metadata_theme'); } catch {}
          applyTheme(nextDark, 'light dark');
          return;
        }
        const val = nextDark ? 'dark' : 'light';
        try { localStorage.setItem('metadata_theme', val); } catch {}
        applyTheme(nextDark, val);
      },
      async signOut() {
        if (this.signingOut) return;
        this.signingOut = true;
        try { await window.Metadata.apiFetch('/api/v1/auth/logout', { method: 'POST' }); } catch {}
        window.location.href = '/login';
      },
    };
  };
})();
