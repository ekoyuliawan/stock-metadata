/* Global application shell controller: theme, navigation drawer, command palette, toasts, and CSRF. */
(() => {
  const boot = window.Metadata.readJsonScript('metadata-shell-boot', {});
  window.Metadata.setLabels(boot.ui_labels || {});

  function applyTheme(dark, schemeHint) {
    document.documentElement.classList.toggle('dark', dark);
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.content = schemeHint || (dark ? 'dark' : 'light');
  }

  function readSidebarPref() {
    try {
      return localStorage.getItem('metadata_sidebar') !== 'collapsed';
    } catch {
      return true;
    }
  }

  function buildCommands(shell) {
    const items = [
      { id: 'nav-metadata', label: 'Metadata Studio', group: 'Workspace', hint: 'Go', href: '/' },
      { id: 'nav-history', label: 'History & Credits', group: 'Workspace', hint: 'Go', href: '/history' },
      { id: 'nav-connections', label: 'API Connections (BYOK)', group: 'Workspace', hint: 'Go', href: '/connections' },
    ];
    if (shell.isAdmin) {
      items.push(
        { id: 'adm-settings', label: 'Settings & Prompts', group: 'Admin Console', hint: 'Go', href: '/admin/settings' },
        { id: 'adm-providers', label: 'Providers & Models', group: 'Admin Console', hint: 'Go', href: '/admin/providers' },
        { id: 'adm-users', label: 'Users & Credits', group: 'Admin Console', hint: 'Go', href: '/admin/users' },
        { id: 'adm-logs', label: 'System Logs', group: 'Admin Console', hint: 'Go', href: '/admin/logs' }
      );
    }
    items.push(
      { id: 'act-theme', label: 'Toggle Light / Dark Theme', group: 'Action', hint: 'Theme', action: () => shell.toggleTheme() },
      { id: 'act-sidebar', label: 'Toggle Sidebar Width', group: 'Action', hint: 'Layout', action: () => shell.toggleSidebar() }
    );
    return items;
  }

  window.metadataShell = function metadataShell(isAdmin = boot.is_admin || false) {
    return {
      isAdmin: Boolean(isAdmin),
      sidebarOpen: readSidebarPref(),
      mobileMenuOpen: false,
      signingOut: false,
      cmdQuery: '',
      cmdIndex: 0,
      isDark: document.documentElement.classList.contains('dark'),
      toasts: [],
      init() {
        window.Metadata.localizeTimestamps();
        this._bindDialog(this.$refs.mobileDrawer, () => { this.mobileMenuOpen = false; });
        this._bindDialog(this.$refs.cmdDialog, () => {
          this.cmdQuery = '';
          this.cmdIndex = 0;
        });
        this._bindGlobalListeners();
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
      openMobileDrawer() {
        const drawer = this.$refs.mobileDrawer;
        if (drawer && !drawer.open) {
          this.mobileMenuOpen = true;
          drawer.showModal();
        }
      },
      closeMobileDrawer() {
        const drawer = this.$refs.mobileDrawer;
        if (drawer && drawer.open) drawer.close();
        this.mobileMenuOpen = false;
      },
      toggleSidebar() {
        this.sidebarOpen = !this.sidebarOpen;
        try { localStorage.setItem('metadata_sidebar', this.sidebarOpen ? 'expanded' : 'collapsed'); } catch {}
      },
      pushToast(detail) {
        const id = Date.now() + Math.random();
        this.toasts.push({ id, message: detail.message, kind: detail.kind || 'info' });
        setTimeout(() => this.removeToast(id), 4500);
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
