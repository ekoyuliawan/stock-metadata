import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const ADMIN_SETTINGS_JS_PATH = path.resolve(process.cwd(), 'app/static/js/pages/admin-settings.js');

function createPage(boot, { reply, answer = true } = {}) {
  const calls = { api: [], confirm: [], toasts: [], listeners: {} };
  const window = {
    addEventListener: (name, fn) => (calls.listeners[name] = fn),
    Metadata: {
      readJsonScript: () => boot,
      toast: (message, kind) => calls.toasts.push([message, kind]),
      confirm: async (options) => {
        calls.confirm.push(options);
        return answer;
      },
      apiFetch: async (url, options = {}) => {
        calls.api.push({ url, method: options.method || 'GET', json: options.json });
        return reply(url, options);
      },
    },
  };
  const source = fs.readFileSync(ADMIN_SETTINGS_JS_PATH, 'utf8');
  vm.runInNewContext(source, { window }, { filename: ADMIN_SETTINGS_JS_PATH });
  const page = window.adminSettings();
  page.init?.();
  return Object.assign(page, { calls });
}

const UNSET = { turnstile_enabled: false, turnstile_site_key: '', turnstile_secret_set: false };
const READY = { turnstile_enabled: true, turnstile_site_key: 'site-key', turnstile_secret_set: true };
const SETTINGS = { ...READY, trial_credits: 20, max_bulk_files: 50, base_prompt: 'Original instructions for the AI.' };
const RULE = { id: 'm1', slug: 'people', title: 'People', trigger_condition: '', content: 'Rule', is_active: true };

const saving = (url, options) =>
  url.endsWith('/settings') ? { ...SETTINGS, ...options.json, turnstile_secret: undefined } : { ...RULE, ...options.json };

test('warns with everything that keeps registration closed', () => {
  const page = createPage({ registrationNeedsTurnstile: true, settings: UNSET, modules: [] });
  assert.deepEqual([...page.registrationBlockers()], ['Turn on bot protection', 'Site key', 'Secret key']);
});

test('judges the saved settings, not unsaved edits', () => {
  const page = createPage({
    registrationNeedsTurnstile: true,
    settings: { ...READY, turnstile_secret_set: false },
    modules: [],
  });
  page.cfg.turnstile_secret_set = true;
  assert.deepEqual([...page.registrationBlockers()], ['Secret key']);
  page.savedCfg = { ...READY };
  assert.deepEqual([...page.registrationBlockers()], []);
});

test('stays quiet where registration does not depend on Turnstile', () => {
  const page = createPage({ registrationNeedsTurnstile: false, settings: UNSET, modules: [] });
  assert.deepEqual([...page.registrationBlockers()], []);
});

test('says what changed and saves every tab at once', async () => {
  const page = createPage({ settings: SETTINGS, modules: [RULE] }, { reply: saving });
  assert.equal(page.hasAnyUnsaved(), false);
  page.cfg.trial_credits = 30;
  page.turnstileSecretInput = 'new-secret';
  page.modules[0].is_active = false;
  assert.equal(page.unsavedSummary(), 'Changed: Trial credits, Secret key, rule “People”');
  await page.saveAll();
  assert.deepEqual(
    page.calls.api.map((c) => [c.method, c.url]),
    [
      ['PUT', '/api/v1/admin/settings'],
      ['PATCH', '/api/v1/admin/prompt-modules/m1'],
    ],
  );
  assert.equal(page.calls.api[0].json.turnstile_secret, 'new-secret');
  assert.equal(page.hasAnyUnsaved(), false);
});

test('a failed save keeps the changes and shows why', async () => {
  const page = createPage(
    { settings: SETTINGS, modules: [] },
    {
      reply: () => {
        throw new Error('Gemini Proxy URL is not allowed.');
      },
    },
  );
  page.cfg.trial_credits = 30;
  await page.saveAll();
  assert.equal(page.saveError, 'Gemini Proxy URL is not allowed.');
  assert.equal(page.hasAnyUnsaved(), true);
  assert.equal(page.saving, false);
});

test('discard restores everything', () => {
  const page = createPage({ settings: SETTINGS, modules: [RULE] });
  page.cfg.trial_credits = 30;
  page.turnstileSecretInput = 'x';
  page.modules[0].title = 'Other';
  page.discardChanges();
  assert.equal(page.hasAnyUnsaved(), false);
  assert.equal(page.modules[0].title, 'People');
});

test('warns before leaving only with unsaved changes', () => {
  const page = createPage({ settings: SETTINGS, modules: [] });
  const leave = () => {
    let stopped = false;
    page.calls.listeners.beforeunload({ preventDefault: () => (stopped = true) });
    return stopped;
  };
  assert.equal(leave(), false);
  page.cfg.trial_credits = 30;
  assert.equal(leave(), true);
});

test('reset asks first and keeps other unsaved settings', async () => {
  const reply = (url) =>
    url.endsWith('reset-prompts') ? { ...SETTINGS, base_prompt: 'Factory instructions for the AI.' } : [RULE];
  const refused = createPage({ settings: SETTINGS, modules: [RULE] }, { reply, answer: false });
  await refused.resetPrompts();
  assert.equal(refused.calls.api.length, 0);

  const page = createPage({ settings: SETTINGS, modules: [RULE] }, { reply });
  page.cfg.trial_credits = 30;
  await page.resetPrompts();
  assert.match(page.calls.confirm[0].message, /replaced/);
  assert.equal(page.cfg.base_prompt, 'Factory instructions for the AI.');
  assert.equal(page.cfg.trial_credits, 30);
  assert.equal(page.unsavedSummary(), 'Changed: Trial credits');
});

test('a refused value is named in words', async () => {
  const page = createPage(
    { settings: SETTINGS, modules: [] },
    {
      reply: () => {
        const error = new Error('[object Object]');
        error.data = { detail: [{ loc: ['body', 'max_bulk_files'], msg: 'Input should be less than or equal to 200' }] };
        throw error;
      },
    },
  );
  page.cfg.max_bulk_files = 201;
  await page.saveAll();
  assert.equal(page.saveError, 'Most files per batch: Input should be less than or equal to 200');
});

test('an emptied number is not sent', async () => {
  const page = createPage({ settings: SETTINGS, modules: [] }, { reply: saving });
  page.cfg.trial_credits = '';
  await page.saveAll();
  assert.equal(page.calls.api.length, 0);
  assert.equal(page.saveError, 'Trial credits: enter a number.');
});

const GOOGLE_OFF = { google_login_enabled: false, google_client_id: '', google_client_secret_set: false };
const GOOGLE_ON = { google_login_enabled: true, google_client_id: 'client', google_client_secret_set: true };

test('warns that no one gets trial credits while they need Google and Google sign-in is not ready', () => {
  const settings = { ...SETTINGS, ...GOOGLE_OFF, trial_credits_google_only: true };
  const page = createPage({ settings, modules: [] });
  assert.equal(page.noTrialCredits(), true);
  page.savedCfg = { ...settings, ...GOOGLE_ON };
  assert.equal(page.noTrialCredits(), false);
  page.savedCfg = { ...settings, trial_credits_google_only: false };
  assert.equal(page.noTrialCredits(), false);
  page.savedCfg = { ...settings, trial_credits: 0 };
  assert.equal(page.noTrialCredits(), false);
});

test('sends a typed Google client secret once, and never the flag that says one is saved', async () => {
  const settings = { ...SETTINGS, ...GOOGLE_ON };
  const page = createPage({ settings, modules: [] }, { reply: (url, options) => ({ ...settings, ...options.json }) });
  page.googleSecretInput = ' new-google-secret ';
  assert.equal(page.unsavedSummary(), 'Changed: Client secret');
  await page.saveAll();
  assert.equal(page.calls.api[0].json.google_client_secret, 'new-google-secret');
  assert.equal('google_client_secret_set' in page.calls.api[0].json, false);
  assert.equal(page.googleSecretInput, '');
});
