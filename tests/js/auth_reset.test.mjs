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
    requestAnimationFrame: (run) => run(),
    Metadata: {
      apiFetch: async (url, options) => {
        posted.push({ url, ...options.json });
        return { message: 'done' };
      },
    },
  };
  const source = fs.readFileSync(AUTH_JS_PATH, 'utf8');
  vm.runInNewContext(source, { window, URLSearchParams }, { filename: AUTH_JS_PATH });
  const form = window.resetPasswordForm();
  return { form: Object.assign(form, { $nextTick: (run) => run(), $refs: {} }), posted };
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

function loadForms(apiFetch) {
  const focused = [];
  const window = { location: { hash: '' }, requestAnimationFrame: (run) => run(), Metadata: { apiFetch } };
  const source = fs.readFileSync(AUTH_JS_PATH, 'utf8');
  vm.runInNewContext(source, { window, URLSearchParams }, { filename: AUTH_JS_PATH });
  // The parts of an Alpine component that the forms use.
  const mount = (form) =>
    Object.assign(form, {
      $nextTick: (run) => run(),
      $refs: {
        error: { focus: () => focused.push('error') },
        sent: { focus: () => focused.push('sent') },
        done: { focus: () => focused.push('done') },
      },
    });
  return { window, mount, focused };
}

const refuse = async () => {
  throw new Error('Wrong email or password.');
};

test('after a failed sign-in the message and the typed email stay, and the message gets the focus', async () => {
  const { window, mount, focused } = loadForms(refuse);
  const form = mount(window.loginForm());
  form.identifier = 'someone@test.example';
  await form.submit();
  assert.equal(form.error, 'Wrong email or password.');
  assert.equal(form.identifier, 'someone@test.example');
  assert.equal(form.loading, false);
  assert.deepEqual(focused, ['error']);
});

test('a sent reset link replaces the form, and the message gets the focus', async () => {
  const { window, mount, focused } = loadForms(async () => ({ message: 'If that email exists, a reset link has been sent.' }));
  const form = mount(window.forgotPasswordForm());
  assert.equal(form.sent, false);
  await form.submit();
  assert.equal(form.sent, true);
  assert.equal(form.message, 'If that email exists, a reset link has been sent.');
  assert.deepEqual(focused, ['sent']);
});

test('a reset link that could not be requested keeps the form', async () => {
  const { window, mount, focused } = loadForms(refuse);
  const form = mount(window.forgotPasswordForm());
  await form.submit();
  assert.equal(form.sent, false);
  assert.equal(form.error, 'Wrong email or password.');
  assert.deepEqual(focused, ['error']);
});

test('a refused field is named in words, and a cut-off reset link says what to do', async () => {
  const refused = (field, msg) => async () => {
    throw Object.assign(new Error('[object Object]'), { data: { detail: [{ loc: ['body', field], msg }] } });
  };
  const register = loadForms(refused('email', 'value is not a valid email address'));
  const form = register.mount(register.window.registerForm());
  await form.submit();
  assert.equal(form.error, 'Enter a valid email address.');

  const reset = loadForms(refused('token', 'String should have at least 10 characters'));
  const other = reset.mount(reset.window.resetPasswordForm());
  await other.submit();
  assert.equal(other.error, 'This reset link is not complete. Request a new one.');
});

test('a new password is confirmed by a message that gets the focus', async () => {
  const { window, mount, focused } = loadForms(async () => ({ message: 'Password updated. Please sign in.' }));
  const form = mount(window.resetPasswordForm());
  await form.submit();
  assert.equal(form.message, 'Password updated. Please sign in.');
  assert.deepEqual(focused, ['done']);
});
