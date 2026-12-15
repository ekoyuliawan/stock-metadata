/* History & Credit Ledger page controller. */
window.historyApp = function historyApp() {
  return {
    exportFormat: 'adobe_stock',
    statusFilter: '',
    detailBatch: null,
    detailLoading: false,
    detailError: '',
    ...window.Metadata.createCopyTracker(),
    init() {
      if (this.$refs.detailDialog) {
        window.Metadata.setupDialogBackdropDismiss(this.$refs.detailDialog);
      }
    },
    async openBatchDetail(batchId) {
      this.detailBatch = null;
      this.detailError = '';
      this.detailLoading = true;
      if (this.$refs.detailDialog && !this.$refs.detailDialog.open) {
        this.$refs.detailDialog.showModal();
      }
      try {
        this.detailBatch = await window.Metadata.apiFetch(`/api/v1/batches/${batchId}`);
      } catch (e) {
        this.detailError = e.message || 'Failed to load batch details.';
      } finally {
        this.detailLoading = false;
      }
    },
    closeDetail() {
      if (this.$refs.detailDialog && this.$refs.detailDialog.open) {
        this.$refs.detailDialog.close();
      }
    },
  };
};
