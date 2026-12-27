/* API Connections: the list of BYOK Connections and the details of the selected one. The dialog and the
   details are in connection-parts.js, the calls and the shared state in providers-core.js. */
window.connectionsApp = function connectionsApp() {
  const boot = window.Metadata.readJsonScript('providers-boot-data', {});

  return {
    ...window.Metadata.createProviderCore({ apiBase: '/api/v1/byok' }),
    ...window.Metadata.createConnectionDialog(),
    ...window.Metadata.createConnectionDetails(),
    allowPrivate: Boolean(boot.allow_private_urls),

    init() {
      this.startClock();
      for (const dialog of [this.$refs?.connectionDialog, this.$refs?.editModelDialog]) {
        if (dialog) window.Metadata.setupDialogBackdropDismiss(dialog);
      }
      const needy = this.providers.find((p) => ['warn', 'wait'].includes(this.statusOf(p).kind));
      this.select((needy || this.providers[0])?.id || '');
    },
    /* A click in the list: on a phone the details are below it. */
    choose(id) {
      this.select(id);
      if (typeof window.matchMedia !== 'function' || !window.matchMedia('(max-width: 900px)').matches) return;
      const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      this.$nextTick(() => this.$refs.details?.scrollIntoView({ behavior: still ? 'auto' : 'smooth', block: 'start' }));
    },
    afterDelete() {
      this.select(this.providers[0]?.id || '');
    },
  };
};
