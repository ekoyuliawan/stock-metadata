import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const AUTH_JS_PATH = path.resolve(process.cwd(), 'app/static/js/pages/auth.js');

function loadLoginForm(boot) {
  const focused = [];
  const window = {
    location: { hash: '' },
    requestAnimationFrame: (run) => run(),
    Metadata: { readJsonScript: (id, fallback) => (id === 'auth-boot' && boot ? boot : fallback) },
  };
  vm.runInNewContext(fs.readFileSync(AUTH_JS_PATH, 'utf8'), { window, URLSearchParams }, { filename: AUTH_JS_PATH });
  const form = Object.assign(window.loginForm(), {
    $nextTick: (run) => run(),
    $refs: { error: { focus: () => focused.push('error') } },
  });
  form.init();
  return { form, focused };
}

test('shows why a sign-in with Google was turned away, and moves the focus there', () => {
  const { form, focused } = loadLoginForm({ error: 'Admin accounts sign in with a password.' });
  assert.equal(form.error, 'Admin accounts sign in with a password.');
  assert.deepEqual(focused, ['error']);
});

test('starts without a message and leaves the focus alone', () => {
  const { form, focused } = loadLoginForm(null);
  assert.equal(form.error, '');
  assert.deepEqual(focused, []);
});
