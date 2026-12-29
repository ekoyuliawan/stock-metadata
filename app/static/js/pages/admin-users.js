/* Admin Users & Credits controller. */
window.adminUsers = function adminUsers() {
  const LIST_LIMIT = 200; // The server sends at most this many accounts.
  const boot = window.Metadata.readJsonScript('admin-users-boot', { users: [], currentUserId: '' });
  const planLabel = (slug) => window.Metadata.formatLabel('plan', slug) || 'No plan';
  const { formatNumber, formatCredits: credits } = window.Metadata;
  // A value the server refuses (422) arrives as a list, not as a sentence.
  const errorText = (e, fallback) => {
    const detail = e.data?.detail;
    if (!Array.isArray(detail)) return e.message || fallback;
    const names = { delta: 'Amount', note: 'Note', plan_slug: 'Plan' };
    return detail.map((d) => `${names[d.loc.at(-1)] || d.loc.at(-1)}: ${d.msg}`).join(' ');
  };
  return {
    users: boot.users || [],
    currentUserId: boot.currentUserId || '',
    search: '',
    planFilter: '',
    selected: null,
    planDraft: '',
    creditMode: 'add',
    amount: '',
    note: '',
    savingPlan: false,
    savingCredits: false,
    planError: '',
    planDone: '',
    creditError: '',
    creditDone: '',
    planLabel,
    filtered() {
      const q = this.search.trim().toLowerCase();
      return this.users.filter(
        (u) =>
          (!this.planFilter || u.plan_slug === this.planFilter) &&
          (!q || u.username.toLowerCase().includes(q) || u.email.toLowerCase().includes(q)),
      );
    },
    countLabel() {
      const total = this.users.length;
      const shown = this.filtered().length;
      const unit = total === 1 ? 'account' : 'accounts';
      return shown === total ? `${total} ${unit}` : `${shown} of ${total} ${unit}`;
    },
    listFull() {
      return this.users.length >= LIST_LIMIT;
    },
    joined(u) {
      const date = new Date(u.created_at);
      if (Number.isNaN(date.getTime())) return '';
      return new Intl.DateTimeFormat(undefined, { year: 'numeric', month: 'short', day: 'numeric' }).format(date);
    },
    init() {
      window.Metadata.setupDialogBackdropDismiss(this.$refs.manageDialog);
    },
    // Says why a save failed: in the dialog while it still shows that account, else as a toast.
    fail(u, field, message) {
      if (this.selected === u && this.$refs.manageDialog.open) this[field] = message;
      else window.Metadata.toast(`${u.username}: ${message}`, 'error');
    },
    open(u) {
      this.selected = u;
      this.planDraft = u.plan_slug;
      this.creditMode = 'add';
      this.amount = '';
      this.note = '';
      this.planError = this.planDone = this.creditError = this.creditDone = '';
      this.$refs.manageDialog.showModal();
    },
    close() {
      this.$refs.manageDialog.close();
    },
    apply(u, res) {
      Object.assign(u, res);
      if (res.id === this.currentUserId) window.Metadata.showCreditBalance(res.credit_balance);
    },
    canChangePlan() {
      return Boolean(this.selected && this.planDraft && this.planDraft !== this.selected.plan_slug && !this.savingPlan);
    },
    async changePlan() {
      if (!this.canChangePlan()) return;
      const u = this.selected;
      const plan = this.planDraft;
      this.savingPlan = true;
      this.planError = this.planDone = '';
      try {
        const ok = await window.Metadata.confirm({
          title: 'Change plan?',
          message: `Change ${u.username} from ${planLabel(u.plan_slug)} to ${planLabel(plan)}? If the new plan includes monthly credits, they are added right away.`,
          confirmLabel: 'Change plan',
        });
        if (!ok) {
          if (this.selected === u) this.planDraft = u.plan_slug;
          return;
        }
        const res = await window.Metadata.apiFetch(`/api/v1/admin/users/${u.id}`, {
          method: 'PATCH',
          json: { plan_slug: plan },
        });
        this.apply(u, res);
        if (this.selected === u) this.planDone = `Plan changed to ${planLabel(res.plan_slug)}.`;
      } catch (e) {
        if (this.selected === u) this.planDraft = u.plan_slug;
        this.fail(u, 'planError', errorText(e, 'The plan could not be changed.'));
      } finally {
        this.savingPlan = false;
      }
    },
    creditAmount() {
      const n = Number(this.amount);
      return Number.isInteger(n) && n > 0 ? n : 0;
    },
    creditPreview() {
      if (!this.selected) return '';
      const n = this.creditAmount();
      if (!n) return this.amount === '' ? `Balance now: ${credits(this.selected.credit_balance)}` : 'Enter a whole number above 0.';
      const balance = this.selected.credit_balance;
      if (this.creditMode === 'remove' && n > balance) return `This account has only ${credits(balance)}.`;
      return `${formatNumber(balance)} becomes ${credits(this.creditMode === 'remove' ? balance - n : balance + n)}`;
    },
    canSaveCredits() {
      return this.creditAmount() > 0 && !this.savingCredits;
    },
    async saveCredits() {
      if (!this.selected || !this.canSaveCredits()) return;
      const u = this.selected;
      const n = this.creditAmount();
      const removing = this.creditMode === 'remove';
      const note = this.note.trim();
      this.savingCredits = true;
      this.creditError = this.creditDone = '';
      try {
        if (removing) {
          const ok = await window.Metadata.confirm({
            title: 'Remove credits?',
            message: `Remove ${credits(n)} from ${u.username}?`,
            confirmLabel: 'Remove credits',
            danger: true,
          });
          if (!ok) return;
        }
        const res = await window.Metadata.apiFetch(`/api/v1/admin/users/${u.id}/credits`, {
          method: 'POST',
          json: { delta: removing ? -n : n, note },
        });
        this.apply(u, res);
        if (this.selected === u) {
          this.amount = '';
          this.note = '';
          this.creditDone = `Saved. The balance is now ${credits(res.credit_balance)}.`;
        }
      } catch (e) {
        this.fail(u, 'creditError', errorText(e, 'The credits could not be saved.'));
      } finally {
        this.savingCredits = false;
      }
    },
  };
};
