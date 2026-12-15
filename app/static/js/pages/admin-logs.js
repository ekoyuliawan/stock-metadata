/* Admin System Logs controller. */
window.adminLogs = function adminLogs() {
  return {
    category: '',
    clearing: false,
    init() {
      this.category = this.$el.dataset.category || '';
    },
    async clearLogs() {
      if (this.clearing) return;
      const scopeLabel = this.category ? `"${this.category}" logs` : 'ALL system logs';
      const ok = await window.Metadata.confirm({
        title: 'Clear error logs?',
        message: `Permanently delete ${scopeLabel}? This action cannot be undone.`,
        confirmLabel: 'Clear Logs',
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
  };
};
