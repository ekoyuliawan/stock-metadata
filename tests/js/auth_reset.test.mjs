import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const AUTH_JS_PATH = path.resolve(process.cwd(), 'app/static/js/pages/auth.js');

function createForm(hash) {
  const posted = [];
  const window = {
    location: { hash },
    Metadata: {
      apiFetch: async (url, options) => {
        posted.push({ url, ...options.json });
        return { message: 'done' };
      },
    },
  };
  const source = fs.readFileSync(AUTH_JS_PATH, 'utf8');
  vm.runInNewContext(source, { window, URLSearchParams }, { filename: AUTH_JS_PATH });
  return { form: window.resetPasswordForm(), posted };
}

test('posts the token it takes from the part of the address after #', async () => {
  const { form, posted } = createForm('#token=abc-DEF_123');
  form.password = 'EvenStronger456!';
  await form.submit();
  assert.deepEqual(posted, [
    { url: '/api/v1/auth/reset-password', token: 'abc-DEF_123', password: 'EvenStronger456!' },
  ]);
});

test('has an empty token when the address carries none', () => {
  assert.equal(createForm('').form.token, '');
});
