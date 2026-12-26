import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const ADMIN_SETTINGS_JS_PATH = path.resolve(process.cwd(), 'app/static/js/pages/admin-settings.js');

function createPage(boot) {
  const window = { Metadata: { readJsonScript: () => boot } };
  const source = fs.readFileSync(ADMIN_SETTINGS_JS_PATH, 'utf8');
  vm.runInNewContext(source, { window }, { filename: ADMIN_SETTINGS_JS_PATH });
  return window.adminSettings();
}

const UNSET = { turnstile_enabled: false, turnstile_site_key: '', turnstile_secret_set: false };
const READY = { turnstile_enabled: true, turnstile_site_key: 'site-key', turnstile_secret_set: true };

test('warns with everything that keeps registration closed', () => {
  const page = createPage({ registrationNeedsTurnstile: true, settings: UNSET, modules: [] });
  assert.deepEqual(
    [...page.registrationBlockers()],
    ['Enable Challenge Protection', 'Protection Site Key', 'Protection Secret Key'],
  );
});

test('judges the saved settings, not unsaved edits', () => {
  const page = createPage({
    registrationNeedsTurnstile: true,
    settings: { ...READY, turnstile_secret_set: false },
    modules: [],
  });
  page.cfg.turnstile_secret_set = true;
  assert.deepEqual([...page.registrationBlockers()], ['Protection Secret Key']);
  page.savedCfg = { ...READY };
  assert.deepEqual([...page.registrationBlockers()], []);
});

test('stays quiet where registration does not depend on Turnstile', () => {
  const page = createPage({ registrationNeedsTurnstile: false, settings: UNSET, modules: [] });
  assert.deepEqual([...page.registrationBlockers()], []);
});
