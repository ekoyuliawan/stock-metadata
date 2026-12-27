/* Admin System Logs controller. */
window.adminLogs = function adminLogs() {
  return {
    category: '',
    clearing: false,
    menuOpen: false,
    init() {
      this.category = this.$el.dataset.category || '';
    },
    toggleMenu() {
      this.menuOpen = !this.menuOpen;
      if (this.menuOpen) this.$nextTick(() => this.$refs.clearItem?.focus());
    },
    closeMenu({ refocus = false } = {}) {
      if (!this.menuOpen) return;
      this.menuOpen = false;
      if (refocus) this.$refs.menuButton?.focus();
    },
    async clearLogs() {
      this.closeMenu({ refocus: true });
      if (this.clearing) return;
      const scope = this.category ? `all ${this.category} logs` : 'ALL system logs';
      const ok = await window.Metadata.confirm({
        title: 'Clear error logs?',
        message: `Permanently delete ${scope}? This action cannot be undone.`,
        confirmLabel: 'Clear logs',
        danger: true,
      });
      if (!ok) return;
      this.clearing = true;
      try {
        const qs = this.category ? `?category=${encodeURIComponent(this.category)}` : '';
        await window.Metadata.apiFetch(`/api/v1/admin/logs${qs}`, { method: 'DELETE' });
        window.location.reload();
      } catch (e) {
        window.Metadata.toast(e.message || 'Failed to clear logs', 'error');
        this.clearing = false;
      }
    },
    copy(el) {
      window.Metadata.copyText(el.dataset.value);
    },
  };
};
