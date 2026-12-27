import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const SCRIPTS = ['app/static/js/providers-core.js', 'app/static/js/pages/providers.js'];

/* The Admin's Providers & Models page, which shares providers-core.js with API Connections. */
function load(boot, answers) {
  const window = {};
  const sandbox = { window };
  vm.runInNewContext(fs.readFileSync(path.resolve('app/static/js/workspace.js'), 'utf8'), {
    window,
    document: { documentElement: { classList: { add() {} } } },
  });
  const calls = [];
  window.Metadata.readJsonScript = () => boot;
  window.Metadata.apiFetch = async (url, opts = {}) => {
    calls.push(`${opts.method || 'GET'} ${url}`);
    return answers(url, opts);
  };
  window.Metadata.toast = () => {};
  window.Metadata.confirm = async () => true;
  for (const script of SCRIPTS) {
    vm.runInNewContext(fs.readFileSync(path.resolve(script), 'utf8'), sandbox, { filename: script });
  }
  const app = window.adminProviders();
  app.$refs = {};
  return { app, calls };
}

const BOOT = {
  presets: [],
  providers: [{ id: 'p', name: 'Gemini', base_url: '', peak_rpm: 20, keys: [] }],
  models: [{ id: 'm', provider_id: 'p', provider_name: 'Gemini', model_id: 'g', label: 'G' }],
};
const copy = () => JSON.parse(JSON.stringify(BOOT));

test('adding and removing a key updates the Platform Provider', async () => {
  const { app, calls } = load(copy(), (url, opts) => (opts.method === 'POST' ? { id: 'k', key_hint: '…1' } : {}));
  app.keyDrafts.p_key = ' secret ';
  await app.addKey('p');
  assert.equal(app.providers[0].keys.length, 1);
  assert.equal(app.keyDrafts.p_key, '');
  await app.deleteKey('p', app.providers[0].keys[0]);
  assert.equal(app.providers[0].keys.length, 0);
  assert.deepEqual(calls, ['POST /api/v1/admin/providers/p/keys', 'DELETE /api/v1/admin/providers/p/keys/k']);
});

test('renaming a Platform Provider renames it on its Models, and deleting removes them', async () => {
  const { app } = load(copy(), (url, opts) => ({ ...BOOT.providers[0], ...(opts.json || {}) }));
  app.openEditProvider(app.providers[0]);
  app.editProvForm.name = 'Renamed';
  await app.saveProviderEdit();
  assert.equal(app.models[0].provider_name, 'Renamed');
  await app.deleteProvider(app.providers[0]);
  assert.equal(app.providers.length, 0);
  assert.equal(app.models.length, 0);
});

test('a failed Connection Test is kept as a result', async () => {
  const { app } = load(copy(), () => { throw new Error('Add at least one active API key first.'); });
  await app.testProv(app.providers[0]);
  assert.equal(app.testResults.p.status, 'failed');
  assert.equal(app.testResults.p.error, 'Add at least one active API key first.');
});
