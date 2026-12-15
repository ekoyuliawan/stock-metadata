/* Admin Users & Credits controller. */
window.adminUsers = function adminUsers() {
  const boot = window.Metadata.readJsonScript('admin-users-boot', { users: [], currentUserId: '' });
  return {
    users: boot.users || [],
    currentUserId: boot.currentUserId || '',
    deltas: {},
    notes: {},
    adjusting: {},
    updatingPlan: {},
    syncHeaderCredits(res) {
      if (res && res.id === this.currentUserId) {
        const el = document.getElementById('header-credit-balance');
        if (el) el.textContent = res.credit_balance;
      }
    },
    async changePlan(u, ev) {
      const planSlug = ev.target.value;
      if (this.updatingPlan[u.id]) return;
      this.updatingPlan[u.id] = true;
      try {
        const res = await window.Metadata.apiFetch(`/api/v1/admin/users/${u.id}`, {
          method: 'PATCH',
          json: { plan_slug: planSlug },
        });
        Object.assign(u, res);
        this.syncHeaderCredits(res);
        window.Metadata.toast('Plan updated', 'success');
      } catch (e) {
        ev.target.value = u.plan_slug;
        window.Metadata.toast(e.message || 'Failed to update plan', 'error');
      } finally {
        delete this.updatingPlan[u.id];
      }
    },
    async applyCredits(u) {
      const delta = Number(this.deltas[u.id] || 0);
      if (!delta || this.adjusting[u.id]) return;
      this.adjusting[u.id] = true;
      try {
        const res = await window.Metadata.apiFetch(`/api/v1/admin/users/${u.id}/credits`, {
          method: 'POST',
          json: { delta, note: (this.notes[u.id] || '').trim() },
        });
        Object.assign(u, res);
        this.syncHeaderCredits(res);
        this.deltas[u.id] = '';
        this.notes[u.id] = '';
        window.Metadata.toast('Credits updated', 'success');
      } catch (e) {
        window.Metadata.toast(e.message || 'Failed to update credits', 'error');
      } finally {
        delete this.adjusting[u.id];
      }
    },
  };
};
