import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { numberHelpers } from './number_helpers.mjs';

const HISTORY_JS_PATH = path.resolve(process.cwd(), 'app/static/js/pages/history.js');

function batch(id, extra = {}) {
  return {
    id, input_mode: 'media', status: 'completed', total_items: 1, completed_items: 1, failed_items: 0,
    created_at: '2026-12-27T10:00:00Z', first_item_name: `${id}.jpg`, ...extra,
  };
}

function load({ boot = {}, hash = '', apiFetch = async () => ({ items: [] }) } = {}) {
  const replaced = [];
  const windowObj = {
    innerHeight: 800,
    location: { hash },
    history: { replaceState: (state, title, url) => replaced.push(url) },
    addEventListener() {},
    Metadata: {
      ...numberHelpers(),
      readJsonScript: () => boot,
      createCopyTracker: () => ({ copiedKey: '', copyField() {} }),
      setupDialogBackdropDismiss() {},
      formatLabel: (group, value) => value,
      apiFetch,
    },
  };
  vm.runInNewContext(fs.readFileSync(HISTORY_JS_PATH, 'utf8'), { window: windowObj, Intl, Date });
  const app = windowObj.historyApp();
  const dialog = {
    open: false,
    showModal() { this.open = true; },
    close() { this.open = false; },
  };
  app.$refs = { detailDialog: dialog };
  app.init();
  return { app, dialog, replaced };
}

const names = (batches) => Array.from(batches, (b) => b.id);

test('the tab is kept in the URL hash', () => {
  assert.equal(load().app.tab, 'batches');
  assert.equal(load({ hash: '#credits' }).app.tab, 'credits');
  assert.equal(load({ hash: '#nonsense' }).app.tab, 'batches');
  const { app, replaced } = load();
  app.setTab('credits');
  assert.equal(app.tab, 'credits');
  assert.deepEqual(replaced, ['#credits']);
});

test('the filter keeps the Ready Batches or the ones with failures', () => {
  const { app } = load({
    boot: {
      batches: [
        batch('ready'),
        batch('partial', { status: 'partial_failure', failed_items: 2 }),
        batch('failed', { status: 'failed', completed_items: 0, failed_items: 1 }),
        batch('canceled', { status: 'canceled' }),
        batch('running', { status: 'processing' }),
      ],
    },
  });
  assert.equal(app.filteredBatches().length, 5);
  app.filter = 'ready';
  assert.deepEqual(names(app.filteredBatches()), ['ready']);
  app.filter = 'failures';
  assert.deepEqual(names(app.filteredBatches()), ['partial', 'failed']);
});

test('Batches are grouped by local day, with Today and Yesterday named', () => {
  const now = new Date(2026, 11, 27, 15, 0);
  const at = (day, hour) => new Date(2026, 11, day, hour, 0).toISOString();
  const { app } = load({
    boot: {
      batches: [
        batch('a', { created_at: at(27, 9) }),
        batch('b', { created_at: at(27, 0) }),
        batch('c', { created_at: at(26, 23) }),
        batch('d', { created_at: at(20, 12) }),
      ],
    },
  });
  const groups = app.dayGroups(now);
  assert.deepEqual(Array.from(groups, (g) => g.batches.length), [2, 1, 1]);
  assert.equal(groups[0].label, 'Today');
  assert.equal(groups[1].label, 'Yesterday');
  assert.match(groups[2].label, /20/);
  assert.match(groups[2].label, /2026/);
});

test('a row names the first Item, counts the rest and words the status', () => {
  const { app } = load();
  assert.equal(app.batchName(batch('a')), 'a.jpg');
  assert.equal(app.batchName(batch('a', { first_item_name: '', input_mode: 'text' })), 'Text Concept');
  assert.equal(app.moreLabel(batch('a', { total_items: 12 })), 'and 11 more');
  assert.equal(app.moreLabel(batch('a')), '');
  const word = (extra) => app.batchStatus(batch('a', extra)).text;
  assert.equal(word({ completed_items: 12 }), '12 ready');
  assert.equal(word({ completed_items: 10, failed_items: 2 }), '10 ready, 2 failed');
  assert.equal(word({ completed_items: 0, failed_items: 2 }), '2 failed');
  assert.equal(word({ status: 'canceled' }), 'Canceled');
  assert.equal(word({ status: 'pending' }), 'Running');
});

test('a running Batch has no details', () => {
  let calls = 0;
  const { app, dialog } = load({ apiFetch: async () => { calls += 1; return { items: [] }; } });
  app.openDetail(batch('a', { status: 'processing' }));
  assert.equal(dialog.open, false);
  assert.equal(calls, 0);
});

test('Details show loading, then the error, then the Batch on the second try', async () => {
  const answers = [
    () => Promise.reject(new Error('Batch not found.')),
    () => Promise.resolve({ items: [{ id: 'i1' }, { id: 'i2' }] }),
  ];
  const { app, dialog } = load({ apiFetch: () => answers.shift()() });
  const first = app.openDetail(batch('a'));
  assert.equal(dialog.open, true);
  assert.equal(app.detailLoading, true);
  await first;
  assert.equal(app.detailError, 'Batch not found.');
  assert.equal(app.detailLoading, false);
  assert.equal(app.detail, null);
  await app.loadDetail();
  assert.equal(app.detailError, '');
  assert.equal(app.selectedId, 'i1');
});

test('a slow answer for an earlier Batch does not replace the one now open', async () => {
  let releaseFirst;
  const { app } = load({
    apiFetch: (url) => (url.endsWith('/first')
      ? new Promise((resolve) => { releaseFirst = resolve; })
      : Promise.resolve({ items: [{ id: 'second-item' }] })),
  });
  const first = app.openDetail(batch('first'));
  await app.openDetail(batch('second'));
  releaseFirst({ items: [{ id: 'first-item' }] });
  await first;
  assert.equal(app.selectedId, 'second-item');
  assert.equal(app.detailLoading, false);
});

test('choosing and stepping through Items', async () => {
  const { app } = load({ apiFetch: async () => ({ items: [{ id: 'i1' }, { id: 'i2' }, { id: 'i3' }] }) });
  await app.openDetail(batch('a'));
  assert.equal(app.showItem, false);
  app.selectItem('i2');
  assert.equal(app.showItem, true);
  assert.equal(app.selected().id, 'i2');
  assert.equal(app.selectedPosition(), 2);
  app.stepItem(1);
  app.stepItem(1);
  assert.equal(app.selectedId, 'i3');
});

test('the export links name the format, and credit changes keep their sign', () => {
  const { app } = load();
  const b = batch('12345678-abcd');
  assert.equal(app.exportHref(b, 'freepik'), '/api/v1/batches/12345678-abcd/export.csv?format=freepik');
  assert.equal(app.exportName(b, 'freepik'), 'aidoforyou_freepik_12345678.csv');
  assert.equal(app.signed(5), '+5');
  assert.equal(app.signed(-5), '-5');
  assert.equal(app.signed(0), '0');
  assert.equal(app.signed(-7654), '-7,654');
});

test('a row click opens Details, except on its buttons or while a menu is open', () => {
  const { app, dialog } = load();
  const click = (inActions) => ({ target: { closest: () => (inActions ? {} : null) } });
  app.onRowClick(batch('a'), click(true));
  assert.equal(dialog.open, false);
  app.menuKey = 'a';
  app.onRowClick(batch('a'), click(false));
  assert.equal(app.menuKey, '');
  assert.equal(dialog.open, false);
  app.onRowClick(batch('a'), click(false));
  assert.equal(dialog.open, true);
});
