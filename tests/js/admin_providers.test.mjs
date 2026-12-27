import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const SCRIPTS = [
  'app/static/js/workspace.js',
  'app/static/js/providers-core.js',
  'app/static/js/connection-parts.js',
  'app/static/js/pages/admin-providers.js',
];

const NOW = Date.parse('2026-12-27T12:00:00Z');
const later = new Date(NOW + 30 * 60_000).toISOString();

const key = (id, extra = {}) => ({ id, label: '', key_hint: `…${id}`, is_active: true, cooldown_until: null, ...extra });
const provider = (id, extra = {}) => ({
  id, slug: 'gemini', name: `Provider ${id}`, protocol: 'gemini_native', base_url: '', peak_rpm: 5,
  use_proxy: false, custom_proxy_url: '', is_active: true, keys: [key(`${id}k`)], ...extra,
});
const model = (id, priority, extra = {}) => ({
  id, provider_id: 'p1', provider_name: 'Provider p1', model_id: id, label: id.toUpperCase(), tier: 'flash',
  thinking_level: 'high', fallback_priority: priority, allow_auto_fallback: true, supports_vision: true,
  is_active: true, is_default: false, ...extra,
});

/* Flash: a, b, c take over in that order; d has no key, e is switched off, f is only chosen by hand. */
const boot = () => ({
  presets: [
    { slug: 'custom', name: 'Custom', protocol: 'openai_compatible', base_url: '', default_rpm: 10, note: '' },
  ],
  tier_costs: { lite: 1, flash: 5, pro: 10 },
  providers: [provider('p1'), provider('p2', { keys: [] })],
  models: [
    model('c', 30), model('a', 1), model('b', 2, { is_default: true }),
    model('d', 3, { provider_id: 'p2', provider_name: 'Provider p2' }),
    model('e', 4, { is_active: false }),
    model('f', 5, { allow_auto_fallback: false }),
  ],
});

/* A stand-in for /api/v1/admin. `refuse` holds the Model ids whose change fails. */
function load(data = boot(), { refuse = [] } = {}) {
  const window = { location: { hash: '' }, history: { replaceState: (s, t, hash) => { window.location.hash = hash; } } };
  vm.runInNewContext(fs.readFileSync(path.resolve(SCRIPTS[0]), 'utf8'), {
    window,
    document: { documentElement: { classList: { add() {} } } },
  });
  const calls = [];
  const toasts = [];
  const questions = [];
  const server = JSON.parse(JSON.stringify(data));
  window.Metadata.readJsonScript = () => data;
  window.Metadata.toast = (message) => toasts.push(message);
  window.Metadata.confirm = async (question) => { questions.push(question); return true; };
  window.Metadata.apiFetch = async (url, opts = {}) => {
    const method = opts.method || 'GET';
    const route = url.replace('/api/v1/admin', '');
    const body = opts.json ? JSON.parse(JSON.stringify(opts.json)) : null;
    calls.push({ method, route, body });
    if (method === 'GET' && route === '/models') return JSON.parse(JSON.stringify(server.models));
    const id = route.split('/')[2];
    if (method === 'PATCH' && route.startsWith('/models/')) {
      if (refuse.includes(id)) throw new Error('Model is locked');
      const current = server.models.find((m) => m.id === id);
      Object.assign(current, body);
      return { ...current };
    }
    return {};
  };
  for (const script of SCRIPTS.slice(1)) {
    vm.runInNewContext(fs.readFileSync(path.resolve(script), 'utf8'), { window }, { filename: script });
  }
  const app = window.adminProviders();
  app.$refs = {};
  app.$nextTick = (fn) => fn();
  app.clock = () => NOW;
  app.now = NOW;
  return { app, calls, toasts, questions, window };
}

const plain = (value) => JSON.parse(JSON.stringify(value));
const column = (app, tier) => app.columns().find((c) => c.tier === tier);
const shown = (app, tier = 'flash') => column(app, tier).ranked.map((r) => `${r.rank ?? '-'} ${r.model.id}`);
const patches = (calls) => calls.filter((c) => c.method === 'PATCH').map((c) => [c.route, c.body]);

test('only Models that can take over get a number, the others say why or are listed apart', () => {
  const { app } = load();
  assert.deepEqual(plain(app.columns().map((c) => [c.tier, c.cost])), [
    ['lite', '1 credit a file'], ['flash', '5 credits a file'], ['pro', '10 credits a file'],
  ]);
  assert.deepEqual(plain(shown(app)), ['1 a', '2 b', '3 c', '- d', '- e']);
  assert.deepEqual(plain(column(app, 'flash').ranked.map((r) => r.note)), [
    '', '', '', 'Skipped, no API key', 'Switched off',
  ]);
  assert.deepEqual(plain(column(app, 'flash').manual.map((r) => [r.model.id, r.rank])), [['f', null]]);
});

test('equal priorities are ordered by name, as the server orders them', () => {
  const data = boot();
  data.models = [model('b', 10), model('a', 10)];
  const { app } = load(data);
  assert.deepEqual(plain(shown(app)), ['1 a', '2 b']);
});

test('moving up at the top and down at the bottom changes nothing', async () => {
  const { app, calls } = load();
  const { ranked } = column(app, 'flash');
  assert.equal(app.canMove(ranked[0], -1), false);
  assert.equal(app.canMove(ranked[2], 1), false);
  assert.equal(app.canMove(ranked[3], -1), false);
  await app.move(ranked[0], -1);
  await app.move(ranked[2], 1);
  assert.equal(calls.length, 0);
});

test('moving a Model renumbers its Tier and saves only the priorities that changed', async () => {
  const { app, calls } = load();
  await app.move(column(app, 'flash').ranked[1], -1);
  assert.deepEqual(plain(shown(app)), ['1 b', '2 a', '3 c', '- d', '- e']);
  // c already had 30.
  assert.deepEqual(patches(calls), [
    ['/models/b', { fallback_priority: 10 }],
    ['/models/a', { fallback_priority: 20 }],
    ['/models/d', { fallback_priority: 40 }],
    ['/models/e', { fallback_priority: 50 }],
  ]);
  assert.equal(app.orderError, '');
});

test('a failure while saving reloads the Models and shows the message', async () => {
  const { app, calls } = load(boot(), { refuse: ['a'] });
  await app.move(column(app, 'flash').ranked[1], -1);
  assert.equal(app.orderError, 'Model is locked');
  assert.deepEqual(calls.map((c) => `${c.method} ${c.route}`), [
    'PATCH /models/b', 'PATCH /models/a', 'GET /models',
  ]);
  // The server saved b only, so b and a now hold 10 and 1.
  assert.deepEqual(plain(shown(app)), ['1 a', '2 b', '3 c', '- d', '- e']);
});

test('making a Model the default takes the label from the one that had it', async () => {
  const { app, calls } = load();
  await app.makeDefault(app.models.find((m) => m.id === 'a'));
  assert.deepEqual(patches(calls), [['/models/a', { is_default: true }]]);
  assert.deepEqual(plain(app.models.filter((m) => m.is_default).map((m) => m.id)), ['a']);
});

test('switching a Model off takes its number away', async () => {
  const { app } = load();
  await app.setActive(app.models.find((m) => m.id === 'a'), false);
  assert.deepEqual(plain(shown(app)), ['1 b', '2 c', '- a', '- d', '- e']);
});

test('a Provider says how many Models and keys it has, and how many keys rest', () => {
  const data = boot();
  data.providers[0].keys = [key('one'), key('two', { cooldown_until: later })];
  const { app } = load(data);
  const [first, second] = app.providers;
  assert.equal(app.modelCountText(first), '5 models');
  assert.equal(app.keysText(first), '2 API keys, 1 resting');
  assert.equal(app.statusOf(first).text, 'Working');
  assert.equal(app.modelCountText(second), '1 model');
  assert.equal(app.keysText(second), 'No API key');
  assert.equal(app.statusOf(second).text, 'Needs an API key');
  app.models = app.models.filter((m) => m.provider_id !== 'p2');
  assert.equal(app.modelCountText(second), 'No models yet');
});

test('deleting a Provider names the Models and keys that go with it', async () => {
  const { app, questions, calls } = load();
  app.select('p1');
  await app.deleteProvider(app.providers[0]);
  assert.equal(questions[0].message, 'Delete "Provider p1"? Its 5 models and 1 API key are deleted with it.');
  assert.deepEqual(calls.map((c) => `${c.method} ${c.route}`), ['DELETE /providers/p1']);
  assert.equal(app.providers.length, 1);
  assert.equal(app.selectedId, '');
});

test('a Model added to the platform goes to the end of its Tier, whichever Provider has it', () => {
  const { app } = load();
  assert.equal(app.nextPriority('p2', 'flash'), 40);
  assert.equal(app.nextPriority('p2', 'pro'), 10);
});

test('the tab is kept in the address', () => {
  const { app, window } = load();
  app.setTab('providers');
  assert.equal(window.location.hash, '#providers');
  window.location.hash = '#order';
  app.readTab();
  assert.equal(app.tab, 'order');
});

test('above 12 Models a search narrows the columns without changing the numbers', () => {
  const data = boot();
  const { app: few } = load(data);
  assert.equal(few.searchable(), false);
  data.models.push(...Array.from({ length: 7 }, (_, n) => model(`x${n}`, 100 + n, { tier: 'pro' })));
  const { app } = load(data);
  assert.equal(app.searchable(), true);
  app.search = 'x3';
  assert.deepEqual(plain(shown(app, 'pro')), ['4 x3']);
  assert.deepEqual(plain(shown(app)), []);
  assert.equal(app.canMove(column(app, 'pro').ranked[0], -1), false);
});

test('"Add provider" sends the chosen protocol and puts new Models last in their Tier', async () => {
  const { app } = load();
  const posts = [];
  app.apiCreateProvider = async function create(payload) {
    posts.push(plain(payload));
    this.providers.push({ ...provider('new', { keys: [] }), ...payload });
    return this.providers.at(-1);
  };
  Object.assign(app.wizard, { slug: 'custom', name: 'Gateway', protocol: 'anthropic_native', address: 'https://x.test' });
  await app.saveWizardConnection(app.wizard);
  assert.equal(posts[0].protocol, 'anthropic_native');
  assert.equal(app.wizard.providerId, 'new');

  const sent = [];
  app.apiCreateModel = async (payload) => { sent.push(payload.fallback_priority); app.models.push(payload); };
  app.wizard.found = [
    { id: 'n1', label: 'N1', tier: 'flash', on: true, added: false, error: '' },
    { id: 'n2', label: 'N2', tier: 'pro', on: true, added: false, error: '' },
    { id: 'n3', label: 'N3', tier: 'flash', on: true, added: false, error: '' },
  ];
  await app.addSelected();
  assert.deepEqual(plain(sent), [40, 10, 50]);
});

test('an error in the Manage dialog is shown inside it, not as a toast behind it', async () => {
  const { app, toasts } = load(boot(), { refuse: ['a'] });
  app.$refs.manageDialog = { open: true };
  await app.setActive(app.models.find((m) => m.id === 'a'), false);
  assert.equal(app.actionError, 'Model is locked');
  assert.equal(toasts.length, 0);
});

test('a Model that cannot read photos says so and keeps its number for Text Concepts', () => {
  const data = boot();
  data.models = [model('a', 10), model('b', 20, { supports_vision: false })];
  const { app } = load(data);
  assert.deepEqual(plain(column(app, 'flash').ranked.map((r) => [r.rank, r.sub, Boolean(r.warn)])), [
    [1, 'Provider p1', false], [2, 'Text only, skipped for photos', true],
  ]);
});

test('when saving and reloading both fail, the unsaved priorities are taken back', async () => {
  const { app } = load();
  const request = async () => { throw new Error('Offline'); };
  app.apiUpdateModel = request;
  app.apiReloadModels = request;
  await app.move(column(app, 'flash').ranked[1], -1);
  assert.equal(app.orderError, 'Offline. Reload the page to see the saved order.');
  assert.deepEqual(plain(app.models.map((m) => [m.id, m.fallback_priority])), [
    ['c', 30], ['a', 1], ['b', 2], ['d', 3], ['e', 4], ['f', 5],
  ]);
});

test('arrow keys move the focus to the other tab', () => {
  const { app } = load();
  let focused = 0;
  const list = { querySelector: () => ({ focus: () => { focused += 1; } }) };
  const event = { key: 'ArrowRight', currentTarget: list, preventDefault() {} };
  const queue = [];
  app.$nextTick = (fn) => queue.push(fn);
  app.onTabKeydown(event);
  event.currentTarget = null; // the browser clears it after dispatch
  queue.forEach((fn) => fn());
  assert.equal(app.tab, 'providers');
  assert.equal(focused, 1);
});

test('the next action clears the error in the Manage dialog', async () => {
  const { app } = load();
  app.actionError = 'Model is locked';
  await app.setActive(app.models[0], false);
  assert.equal(app.actionError, '');
});
