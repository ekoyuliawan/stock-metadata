import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const SCRIPTS = [
  'app/static/js/workspace.js', 'app/static/js/providers-core.js', 'app/static/js/connection-parts.js',
  'app/static/js/pages/connections.js',
];

const PRESETS = [
  ['gemini', 'Google Gemini', 'gemini_native', 'https://generativelanguage.googleapis.com', 5],
  ['9router', '9Router', 'openai_compatible', 'http://localhost:20128/v1', 30],
  ['openrouter', 'OpenRouter', 'openai_compatible', 'https://openrouter.ai/api/v1', 20],
  ['litellm', 'LiteLLM', 'openai_compatible', 'http://localhost:4000/v1', 30],
  ['openai', 'OpenAI', 'openai_compatible', 'https://api.openai.com/v1', 30],
  ['deepseek', 'DeepSeek', 'openai_compatible', 'https://api.deepseek.com/v1', 30],
  ['glm', 'GLM (Zhipu)', 'openai_compatible', 'https://open.bigmodel.cn/api/paas/v4', 20],
  ['anthropic', 'Anthropic', 'anthropic_native', 'https://api.anthropic.com', 20],
  ['groq', 'Groq', 'openai_compatible', 'https://api.groq.com/openai/v1', 20],
  ['custom', 'Custom OpenAI-compatible', 'openai_compatible', '', 10],
].map(([slug, name, protocol, base_url, default_rpm]) => ({ slug, name, protocol, base_url, default_rpm, note: '' }));

const NOW = Date.parse('2026-12-27T12:00:00Z');
const inMinutes = (n) => new Date(NOW + n * 60_000).toISOString();

const key = (id, extra = {}) => ({
  id, label: '', key_hint: `…${id}`, is_active: true, cooldown_until: null, last_error: null,
  total_requests: 0, total_failures: 0, ...extra,
});
const provider = (id, extra = {}) => ({
  id, slug: 'gemini', name: `Connection ${id}`, protocol: 'gemini_native', base_url: 'https://example.test',
  peak_rpm: 5, use_proxy: false, custom_proxy_url: '', keys: [], ...extra,
});
const model = (id, providerId, extra = {}) => ({
  id, provider_id: providerId, model_id: id, label: id, tier: 'flash', thinking_level: 'high',
  fallback_priority: 10, allow_auto_fallback: true, supports_vision: true, is_active: true, ...extra,
});

/* A stand-in for /api/v1/byok. A key that starts with "bad" fails its Connection Test. */
function fakeServer({ discovered = [], rejectModels = {}, testResult = null } = {}) {
  const calls = [];
  const keys = new Map();
  let next = 0;
  const fail = (message) => Promise.reject(Object.assign(new Error(message), { status: 409 }));
  async function handle(url, opts = {}) {
    const method = opts.method || 'GET';
    const body = opts.json ? JSON.parse(JSON.stringify(opts.json)) : null;
    const route = url.replace('/api/v1/byok', '');
    calls.push({ method, route, body });
    let match;
    if (method === 'POST' && route === '/providers') {
      next += 1;
      return { ...provider(`p${next}`), ...body, keys: [] };
    }
    if (method === 'PATCH' && (match = route.match(/^\/providers\/([^/]+)$/))) {
      return { ...provider(match[1]), ...body, keys: [] };
    }
    if (method === 'POST' && (match = route.match(/^\/providers\/([^/]+)\/keys$/))) {
      next += 1;
      const row = key(`k${next}`, { label: body.label });
      keys.set(row.id, { raw: body.raw_key, providerId: match[1], hint: row.key_hint });
      return row;
    }
    if (method === 'DELETE' && (match = route.match(/\/keys\/([^/]+)$/))) {
      keys.delete(match[1]);
      return { message: 'API key removed.' };
    }
    if (method === 'POST' && (match = route.match(/^\/providers\/([^/]+)\/test$/))) {
      if (testResult) return testResult;
      const used = [...keys.values()].find((k) => k.providerId === match[1]);
      const bad = used?.raw.startsWith('bad');
      return {
        success: !bad, status: bad ? 'failed' : 'healthy', key_hint: used?.hint || '', latency_ms: 420,
        error: bad ? 'Authentication rejected (HTTP 401): Verify your API key.' : '',
        discovered_models: bad ? [] : discovered,
      };
    }
    if (method === 'POST' && route === '/models') {
      if (rejectModels[body.model_id]) return fail(rejectModels[body.model_id]);
      next += 1;
      return { ...model(`m${next}`, body.provider_id), ...body };
    }
    if (method === 'PATCH' && (match = route.match(/^\/models\/([^/]+)$/))) {
      return { id: match[1], ...body };
    }
    return { message: 'ok' };
  }
  return { handle, calls, keys };
}

function load({ boot = {}, server = fakeServer(), confirm = true, fetchImpl = null } = {}) {
  const window = {};
  const document = { documentElement: { classList: { add() {} } }, cookie: '' };
  const sandbox = { window, document, setTimeout, clearTimeout };
  for (const script of SCRIPTS.slice(0, 1)) {
    vm.runInNewContext(fs.readFileSync(path.resolve(script), 'utf8'), sandbox, { filename: script });
  }
  const toasts = [];
  window.Metadata.readJsonScript = () => ({ presets: PRESETS, providers: [], models: [], allow_private_urls: false, ...boot });
  window.Metadata.apiFetch = fetchImpl || server.handle;
  window.Metadata.toast = (message, kind) => toasts.push({ message, kind });
  window.Metadata.confirm = async () => confirm;
  window.Metadata.setupDialogBackdropDismiss = () => {};
  for (const script of SCRIPTS.slice(1)) {
    vm.runInNewContext(fs.readFileSync(path.resolve(script), 'utf8'), sandbox, { filename: script });
  }
  const app = window.connectionsApp();
  const dialog = () => ({
    open: false,
    showModal() { this.open = true; },
    close() {
      if (!this.open) return;
      this.open = false;
      this.onclose?.();
    },
  });
  const connectionDialog = dialog();
  connectionDialog.onclose = () => app.onWizardClosed();
  app.$refs = { connectionDialog, editModelDialog: dialog() };
  app.$nextTick = (fn) => fn();
  app.clock = () => NOW;
  app.init();
  return { app, toasts, calls: server.calls, keys: server.keys, connectionDialog };
}

const posted = (calls, route) => calls.filter((c) => c.method === 'POST' && c.route === route);
const plain = (value) => JSON.parse(JSON.stringify(value));

test('a connection says whether it works, needs a key, rests or has no models', () => {
  const { app } = load({
    boot: {
      providers: [
        provider('ok', { keys: [key('a'), key('b', { cooldown_until: inMinutes(12) })] }),
        provider('nokey'),
        provider('off', { keys: [key('c', { is_active: false })] }),
        provider('resting', { keys: [key('d', { cooldown_until: inMinutes(5) })] }),
        provider('woke', { keys: [key('e', { cooldown_until: inMinutes(-1) })] }),
        provider('nomodel', { keys: [key('f')] }),
        provider('alloff', { keys: [key('g')] }),
      ],
      models: [
        model('m1', 'ok'), model('m2', 'resting'), model('m3', 'woke'),
        model('m4', 'alloff', { is_active: false }),
      ],
    },
  });
  assert.deepEqual(
    app.providers.map((p) => app.statusOf(p).text),
    ['Working', 'Needs an API key', 'Needs an API key', 'Resting', 'Working', 'No models yet', 'No models on'],
  );
});

test('the first connection that needs action is selected, otherwise the first', () => {
  const working = provider('ok', { keys: [key('a')] });
  const models = [model('m1', 'ok'), model('m2', 'ok2')];
  const needy = load({ boot: { providers: [working, provider('nokey')], models } });
  assert.equal(needy.app.selectedId, 'nokey');
  const fine = load({ boot: { providers: [working, provider('ok2', { keys: [key('b')] })], models } });
  assert.equal(fine.app.selectedId, 'ok');
});

test('a resting key is named with how long it rests and what carries on', () => {
  const { app } = load({
    boot: {
      providers: [provider('p', {
        keys: [
          key('a'),
          key('b', { label: 'Second account', cooldown_until: inMinutes(12), last_error: 'Rate limit reached (HTTP 429)' }),
        ],
      })],
    },
  });
  assert.equal(
    app.restNotice(app.providers[0]),
    'Second account reached its limit and rests for 12 minutes. Your other key carries on.',
  );
  const [first, second] = app.providers[0].keys;
  assert.equal(app.keyName(first, 0), 'Key 1');
  assert.equal(app.keyStatus(first).text, 'In use');
  assert.equal(app.keyStatus(second).text, 'Rests 12 min');
});

test('the service list has AI companies, then gateways, then Other service', () => {
  const { app } = load();
  const [companies, gateways] = app.serviceGroups();
  assert.deepEqual(plain(companies.items.map((s) => s.name)), ['Google Gemini', 'OpenAI', 'Anthropic', 'DeepSeek', 'GLM (Zhipu)', 'Groq']);
  assert.deepEqual(plain(gateways.items.map((s) => s.name)), ['OpenRouter', '9Router', 'LiteLLM', 'Other service']);
});

test('only a key is needed to connect a known service', async () => {
  const server = fakeServer({ discovered: ['gemini-4-hydrogen', 'gemini-flash-lite'] });
  const { app, calls, connectionDialog } = load({ server });
  app.openAddConnection();
  assert.equal(connectionDialog.open, true);
  assert.equal(app.wizard.step, 1);
  app.pickService('gemini');
  assert.equal(app.wizard.step, 2);
  assert.equal(app.needsAddress(), false);
  app.wizard.key = 'good-key';
  await app.findModels();

  assert.deepEqual(plain(posted(calls, '/providers')[0].body), {
    slug: 'gemini', name: 'Google Gemini', protocol: 'gemini_native',
    base_url: 'https://generativelanguage.googleapis.com', peak_rpm: 5,
  });
  assert.equal(app.wizard.step, 3);
  assert.equal(app.wizard.key, '');
  assert.equal(app.selectedId, 'p1');
  assert.deepEqual(plain(app.wizard.found.map((r) => [r.label, r.tier, r.on])), [
    ['Gemini 4 Hydrogen', 'flash', true],
    ['Gemini Flash Lite', 'lite', false],
  ]);
});

test('a second connection to the same service gets its own name', async () => {
  const { app, calls } = load({ boot: { providers: [provider('x', { name: 'google gemini' })] } });
  app.openAddConnection();
  app.pickService('gemini');
  app.wizard.key = 'good-key';
  await app.findModels();
  assert.equal(posted(calls, '/providers')[0].body.name, 'Google Gemini 2');
});

test('a wrong key then a right one reuses the connection and replaces the key', async () => {
  const server = fakeServer({ discovered: ['gemini-4-hydrogen'] });
  const { app, calls, keys } = load({ server });
  app.openAddConnection();
  app.pickService('gemini');
  app.wizard.key = 'bad-key';
  await app.findModels();
  assert.equal(app.wizard.step, 2);
  assert.match(app.wizard.error, /Authentication rejected/);
  assert.equal(app.wizard.key, 'bad-key', 'the input is kept for correction');
  assert.equal(app.wizard.byHandOffer, false);

  app.wizard.key = 'good-key';
  await app.findModels();
  assert.equal(app.wizard.step, 3);
  assert.equal(app.wizard.error, '');
  assert.equal(posted(calls, '/providers').length, 1);
  assert.equal(app.providers.length, 1);
  assert.deepEqual([...keys.values()].map((k) => k.raw), ['good-key']);
  assert.equal(app.providers[0].keys.length, 1);
});

test('closing after a wrong key keeps the connection and removes the key', async () => {
  const { app, keys, connectionDialog } = load();
  app.openAddConnection();
  app.pickService('gemini');
  app.wizard.key = 'bad-key';
  await app.findModels();
  await connectionDialog.close();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(keys.size, 0);
  assert.equal(app.providers.length, 1);
  assert.equal(app.statusOf(app.providers[0]).text, 'Needs an API key');
  assert.equal(app.wizard.key, '');
});

test('closing while the key is being checked still removes a wrong key', async () => {
  const server = fakeServer();
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const { app, connectionDialog } = load({
    server,
    fetchImpl: async (url, opts) => {
      if (url.endsWith('/test')) await gate;
      return server.handle(url, opts);
    },
  });
  app.openAddConnection();
  app.pickService('gemini');
  app.wizard.key = 'bad-key';
  const running = app.findModels();
  await new Promise((resolve) => setImmediate(resolve));
  connectionDialog.close();
  release();
  await running;
  assert.equal(server.keys.size, 0);
});

test('a service that cannot list models can still be set up by hand', async () => {
  const testResult = { success: false, status: 'failed', key_hint: '…k2', error: 'HTTP 404', discovered_models: [] };
  const { app, calls, keys } = load({ server: fakeServer({ testResult }), boot: { allow_private_urls: true } });
  app.openAddConnection();
  app.pickService('custom');
  assert.equal(app.needsName(), true);
  app.wizard.name = 'My service';
  app.wizard.address = 'https://llm.example.test/v1';
  app.wizard.key = 'good-key';
  await app.findModels();
  assert.equal(app.wizard.byHandOffer, true);
  app.continueByHand();
  assert.equal(app.wizard.step, 3);
  app.wizard.handId = ' my-model ';
  app.addByHand();
  await app.addSelected();
  assert.equal(posted(calls, '/models')[0].body.model_id, 'my-model');
  assert.equal(keys.size, 1, 'the key stays');
});

test('a service on this computer asks for a public address unless private ones are allowed', () => {
  const closed = load();
  closed.app.openAddConnection();
  closed.app.pickService('9router');
  assert.equal(closed.app.needsAddress(), true);
  assert.equal(closed.app.wizard.address, '');
  assert.equal(closed.app.addressHint(), 'Use an address that is reachable from the internet.');

  const open = load({ boot: { allow_private_urls: true } });
  open.app.openAddConnection();
  open.app.pickService('9router');
  assert.equal(open.app.wizard.address, 'http://localhost:20128/v1');
  assert.equal(open.app.addressHint(), '');
});

test('the tier is suggested from whole words of the model id', () => {
  const { app } = load();
  const cases = {
    'gemini-4-hydrogen': 'flash', 'gemini-4-argon': 'pro', 'gemini-flash-lite': 'lite', 'gpt-6-mini': 'lite',
    'gpt-6-nano': 'lite', 'claude-haiku-5': 'lite', 'meta-llama/llama-4-8b': 'lite', 'claude-opus-5': 'pro',
    'claude-sonnet-5': 'pro', 'mistral-large': 'pro', 'qwen-max': 'pro', 'gemini-2.5-pro': 'pro',
    'minimax-m2': 'flash', 'deepseek-v4': 'flash',
  };
  for (const [id, tier] of Object.entries(cases)) assert.equal(app.suggestedTier(id), tier, id);
});

test('models already added are marked and cannot be added twice', async () => {
  const server = fakeServer({ discovered: ['one', 'two', 'two', 'text-embedding-9'] });
  const { app, calls } = load({
    server,
    boot: {
      providers: [provider('p', { keys: [key('a')] })],
      models: [model('m1', 'p', { model_id: 'one', is_active: false, fallback_priority: 12 })],
    },
  });
  await app.openAddModel(app.providers[0]);
  assert.deepEqual(plain(app.wizard.found.map((r) => [r.id, r.added, r.on])), [
    ['one', true, false], ['two', false, true], ['text-embedding-9', false, false],
  ]);
  app.wizard.found[0].on = true;
  assert.equal(app.addCount(), 1);
  app.wizard.handId = 'one';
  app.addByHand();
  assert.equal(app.wizard.handError, 'This model is already added.');
  await app.addSelected();
  assert.deepEqual(plain(posted(calls, '/models').map((c) => c.body)), [{
    provider_id: 'p', model_id: 'two', label: 'Two', tier: 'flash', thinking_level: 'high',
    fallback_priority: 13, allow_auto_fallback: true, supports_vision: true,
  }]);
});

test('a model that cannot be saved stays in the list with its message', async () => {
  const server = fakeServer({ discovered: ['alpha', 'beta', 'gamma'], rejectModels: { beta: 'Model limit reached.' } });
  const { app, calls, connectionDialog, toasts } = load({ server });
  app.openAddConnection();
  app.pickService('openai');
  app.wizard.key = 'good-key';
  await app.findModels();
  app.wizard.found.forEach((row) => { row.on = true; });
  assert.equal(app.addLabel(), 'Add 3 models');
  await app.addSelected();

  assert.deepEqual(plain(posted(calls, '/models').map((c) => c.body.fallback_priority)), [10, 11, 11]);
  assert.equal(connectionDialog.open, true);
  assert.deepEqual(plain(app.wizard.found.map((r) => [r.added, r.error])), [
    [true, ''], [false, 'Model limit reached.'], [true, ''],
  ]);
  assert.equal(app.addLabel(), 'Add 1 model');
  assert.equal(app.models.length, 2);
  assert.equal(toasts.length, 0);
});

test('adding every chosen model closes the dialog', async () => {
  const server = fakeServer({ discovered: ['alpha'] });
  const { app, connectionDialog, toasts } = load({ server });
  app.openAddConnection();
  app.pickService('openai');
  app.wizard.key = 'good-key';
  await app.findModels();
  await app.addSelected();
  assert.equal(connectionDialog.open, false);
  assert.equal(toasts.at(-1).message, 'Added 1 model');
});

test('a key for a connection that has models is added without choosing models again', async () => {
  const server = fakeServer({ discovered: ['alpha'] });
  const { app, connectionDialog, toasts, keys } = load({
    server,
    boot: { providers: [provider('p', { keys: [key('a')] })], models: [model('m1', 'p')] },
  });
  app.openAddKey(app.providers[0]);
  assert.equal(app.wizard.step, 2);
  app.wizard.key = 'good-key';
  await app.findModels();
  assert.equal(connectionDialog.open, false);
  assert.equal(toasts.at(-1).message, 'API key added');
  assert.equal(keys.size, 1);
});

test('a key is not blamed for a test that used another key', async () => {
  const testResult = { success: false, status: 'failed', key_hint: '…a', error: 'Old key failed', discovered_models: [] };
  const { app, toasts, keys, connectionDialog } = load({
    server: fakeServer({ testResult }),
    boot: { providers: [provider('p', { keys: [key('a')] })], models: [model('m1', 'p')] },
  });
  app.openAddKey(app.providers[0]);
  app.wizard.key = 'good-key';
  await app.findModels();
  assert.equal(connectionDialog.open, false);
  assert.equal(keys.size, 1);
  assert.equal(toasts.at(-1).message, 'API key added. It is checked the first time it is used.');
});

test('the server message for a limit is shown in the dialog', async () => {
  const { app } = load({
    fetchImpl: async () => { throw new Error('You can add at most 10 connections.'); },
  });
  app.openAddConnection();
  app.pickService('openai');
  app.wizard.key = 'good-key';
  await app.findModels();
  assert.equal(app.wizard.error, 'You can add at most 10 connections.');
  assert.equal(app.wizard.step, 2);
});

test('a model switch goes back when the change is refused', async () => {
  const { app } = load({
    boot: { providers: [provider('p', { keys: [key('a')] })], models: [model('m1', 'p')] },
    fetchImpl: async () => { throw new Error('Model not found.'); },
  });
  const input = { checked: false };
  await app.toggleModel(app.models[0], { target: input });
  assert.equal(input.checked, true);
  assert.equal(app.models[0].is_active, true);
  assert.equal(app.modelErrors.m1, 'Model not found.');
});

test('a model switch saves only whether the model is on', async () => {
  const { app, calls } = load({
    boot: { providers: [provider('p', { keys: [key('a')] })], models: [model('m1', 'p')] },
  });
  await app.toggleModel(app.models[0], { target: { checked: false } });
  assert.deepEqual(plain(calls.at(-1)), { method: 'PATCH', route: '/models/m1', body: { is_active: false } });
  assert.equal(app.models[0].is_active, false);
});

test('keys typed on the page are cleared once sent and when the dialog closes', async () => {
  const { app, connectionDialog } = load({ boot: { providers: [provider('p')] } });
  app.inlineKey = 'good-key';
  await app.connectInline(app.providers[0]);
  assert.equal(app.inlineKey, '');
  assert.equal(app.wizard.key, '');

  app.openAddKey(app.providers[0]);
  app.wizard.key = 'typed-but-not-sent';
  connectionDialog.close();
  assert.equal(app.wizard.key, '');
});

test('only what changed in the advanced settings is saved', async () => {
  const { app, calls } = load({ boot: { providers: [provider('p', { keys: [key('a')] })] } });
  app.settings.name = 'Renamed';
  assert.equal(app.settingsDirty(), true);
  await app.saveSettings();
  assert.deepEqual(plain(calls.at(-1)), { method: 'PATCH', route: '/providers/p', body: { name: 'Renamed' } });
  assert.equal(app.providers[0].name, 'Renamed');
  assert.equal(app.providers[0].keys.length, 1, 'the keys stay when the server answers without them');
});

test('the test result reads as a sentence, and counts the models found', async () => {
  const server = fakeServer({ discovered: ['alpha', 'beta'] });
  const { app } = load({ server, boot: { providers: [provider('p', { keys: [key('a')] })] } });
  await app.testConnection(app.providers[0]);
  assert.deepEqual(plain(app.testSummary(app.providers[0])), { kind: 'ok', text: 'It works, 420 ms', found: 2 });
  app.openFound(app.providers[0]);
  assert.equal(app.wizard.step, 3);
  assert.deepEqual(plain(app.wizard.found.map((r) => r.id)), ['alpha', 'beta']);
});

test('a gateway that answers while the model fails is a warning with the server message', async () => {
  const testResult = { success: false, status: 'degraded', key_hint: '…a', error: 'Test message failed.', discovered_models: [] };
  const { app } = load({ server: fakeServer({ testResult }), boot: { providers: [provider('p', { keys: [key('a')] })] } });
  await app.testConnection(app.providers[0]);
  assert.deepEqual(plain(app.testSummary(app.providers[0])), { kind: 'warn', text: 'Test message failed.', found: 0 });
});

test('the dialog cannot go back while a key is being checked or models are being saved', async () => {
  const server = fakeServer({ discovered: ['alpha'] });
  let release;
  let gate;
  const hold = () => { gate = new Promise((resolve) => { release = resolve; }); };
  const { app, calls } = load({
    server,
    fetchImpl: async (url, opts) => {
      if (url.endsWith('/test') || url.endsWith('/models')) await gate;
      return server.handle(url, opts);
    },
  });
  app.openAddConnection();
  app.pickService('openai');
  app.wizard.key = 'good-key';
  hold();
  const finding = app.findModels();
  await new Promise((resolve) => setImmediate(resolve));
  app.back();
  assert.equal(app.wizard.step, 2);
  release();
  await finding;

  hold();
  const saving = app.addSelected();
  app.back();
  assert.equal(app.wizard.step, 3);
  release();
  await saving;
  assert.equal(posted(calls, '/models').length, 1);
});

test('a key that passed is saved for good: going back asks for no other and deletes none', async () => {
  const server = fakeServer({ discovered: ['alpha'] });
  const { app, calls, keys } = load({ server });
  app.openAddConnection();
  app.pickService('openai');
  app.wizard.key = 'good-key';
  await app.findModels();
  app.back();
  assert.equal(app.keySaved(), true);
  await app.findModels();
  assert.equal(app.wizard.step, 3);
  assert.equal(posted(calls, '/providers/p1/keys').length, 1);
  assert.equal(keys.size, 1);
});

test('two keys with the same hint leave a failed test unattributed', async () => {
  const testResult = { success: false, status: 'failed', key_hint: '***', error: 'Old key failed', discovered_models: [] };
  const server = fakeServer({ testResult });
  const { app, connectionDialog, toasts } = load({
    boot: { providers: [provider('p', { keys: [key('a', { key_hint: '***' })] })], models: [model('m1', 'p')] },
    fetchImpl: async (url, opts) => {
      const answer = await server.handle(url, opts);
      return url.endsWith('/keys') ? { ...answer, key_hint: '***' } : answer;
    },
  });
  app.openAddKey(app.providers[0]);
  app.wizard.key = 'short';
  await app.findModels();
  assert.equal(connectionDialog.open, false);
  assert.equal(app.providers[0].keys.length, 2);
  assert.equal(toasts.at(-1).message, 'API key added. It is checked the first time it is used.');
});

test('a corrected address shows in the advanced settings too', async () => {
  const { app } = load({ boot: { allow_private_urls: true } });
  app.openAddConnection();
  app.pickService('custom');
  Object.assign(app.wizard, { name: 'Mine', address: 'https://wrong.example.test', key: 'bad-key' });
  await app.findModels();
  Object.assign(app.wizard, { address: 'https://right.example.test', key: 'good-key' });
  await app.findModels();
  assert.equal(app.settings.base_url, 'https://right.example.test');
  assert.equal(app.settingsDirty(), false);
});

test('a key added to a connection can be given a label', async () => {
  const { app, calls } = load({ boot: { providers: [provider('p', { keys: [key('a')] })], models: [model('m1', 'p')] } });
  app.openAddKey(app.providers[0]);
  Object.assign(app.wizard, { key: 'good-key', keyLabel: ' Second account ' });
  await app.findModels();
  assert.equal(posted(calls, '/providers/p/keys')[0].body.label, 'Second account');
});

test('the dialog still closes when the form that opened it has left the page', async () => {
  const { app, connectionDialog } = load({ boot: { providers: [provider('p')], models: [model('m1', 'p')] } });
  app.inlineKey = 'good-key';
  const server = app.findModels;
  app.findModels = async function findModels() {
    // Alpine looks refs up from the element that called; a removed one finds none.
    this.$refs = {};
    return server.call(this);
  };
  await app.connectInline(app.providers[0]);
  assert.equal(connectionDialog.open, false);
});

test('deleting the selected connection selects another one', async () => {
  const { app } = load({ boot: { providers: [provider('p'), provider('q', { keys: [key('a')] })] } });
  await app.deleteProvider(app.providers[0]);
  assert.equal(app.selectedId, 'q');
  assert.equal(app.providers.length, 1);
});
