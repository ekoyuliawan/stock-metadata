import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const WORKSPACE_JS_PATH = path.resolve(process.cwd(), 'app/static/js/workspace.js');
const SHELL_JS_PATH = path.resolve(process.cwd(), 'app/static/js/shell.js');

function load({ isAdmin = false, elements = {}, notice = '', timers = [] } = {}) {
  const window = {};
  const document = {
    documentElement: { classList: { contains: () => false, toggle() {}, add() {} } },
    getElementById: (id) => elements[id] ?? null,
    querySelector: () => null,
  };
  const setTimeout = (run, delay) => timers.push(delay);
  const sandbox = { window, document, setTimeout };
  vm.runInNewContext(fs.readFileSync(WORKSPACE_JS_PATH, 'utf8'), sandbox, { filename: WORKSPACE_JS_PATH });
  window.Metadata.readJsonScript = () => ({ is_admin: isAdmin, notice });
  vm.runInNewContext(fs.readFileSync(SHELL_JS_PATH, 'utf8'), sandbox, { filename: SHELL_JS_PATH });
  return { window, document, shell: window.metadataShell() };
}

function focusable(document) {
  const el = {
    focus() {
      document.activeElement = el;
    },
  };
  return el;
}

/* An avatar button and an open-able menu with three items. */
function accountMenu() {
  const loaded = load();
  const { shell, document } = loaded;
  const button = focusable(document);
  const items = [focusable(document), focusable(document), focusable(document)];
  shell.$refs = { accountButton: button, accountMenu: { querySelectorAll: () => items } };
  shell.$nextTick = (fn) => fn();
  return { ...loaded, button, items };
}

function key(name) {
  const event = {
    key: name,
    prevented: false,
    preventDefault() {
      event.prevented = true;
    },
  };
  return event;
}

const ids = (shell) => Array.from(shell.allCommands(), (c) => c.id);

test('offers a user the pages and the theme, and no sidebar command', () => {
  assert.deepEqual(ids(load().shell), ['nav-metadata', 'nav-history', 'nav-connections', 'act-theme']);
});

test('adds the four admin pages for an admin', () => {
  assert.deepEqual(ids(load({ isAdmin: true }).shell), [
    'nav-metadata',
    'nav-history',
    'nav-connections',
    'adm-settings',
    'adm-providers',
    'adm-users',
    'adm-logs',
    'act-theme',
  ]);
});

test('opens the avatar menu on its first item', () => {
  const { shell, document, items } = accountMenu();
  shell.toggleAccountMenu();
  assert.equal(shell.accountMenuOpen, true);
  assert.equal(document.activeElement, items[0]);
});

test('moves through the avatar menu with the arrow keys and wraps around', () => {
  const { shell, document, items } = accountMenu();
  shell.toggleAccountMenu();
  shell.onAccountKeydown(key('ArrowUp'));
  assert.equal(document.activeElement, items[2]);
  shell.onAccountKeydown(key('ArrowDown'));
  assert.equal(document.activeElement, items[0]);
  shell.onAccountKeydown(key('End'));
  assert.equal(document.activeElement, items[2]);
});

test('closes the avatar menu on Escape and returns focus to its button', () => {
  const { shell, document, button } = accountMenu();
  shell.toggleAccountMenu();
  const escape = key('Escape');
  shell.onAccountKeydown(escape);
  assert.equal(shell.accountMenuOpen, false);
  assert.equal(document.activeElement, button);
  assert.equal(escape.prevented, true);
});

test('closes the avatar menu on Tab and lets the focus move on from its button', () => {
  const { shell, document, button } = accountMenu();
  shell.toggleAccountMenu();
  const tab = key('Tab');
  shell.onAccountKeydown(tab);
  assert.equal(shell.accountMenuOpen, false);
  assert.equal(document.activeElement, button);
  assert.equal(tab.prevented, false);
});

test('gives the logo address of a known service, and nothing for an unknown one', () => {
  const { window } = load();
  const url = window.Metadata.serviceLogo('gemini');
  assert.equal(url, '/static/img/services/gemini.svg');
  assert.equal(window.Metadata.serviceLogo('9router'), '');
  assert.equal(window.Metadata.serviceLogo(undefined), '');
  for (const slug of ['gemini', 'openai', 'anthropic', 'deepseek', 'glm', 'groq', 'openrouter']) {
    const file = path.join(process.cwd(), 'app', window.Metadata.serviceLogo(slug));
    assert.ok(fs.existsSync(file), `missing ${file}`);
  }
});

test('writes the header balance with one credit in the singular', () => {
  const balance = { textContent: '' };
  const unit = { textContent: '' };
  const { window } = load({ elements: { 'header-credit-balance': balance, 'header-credit-unit': unit } });
  window.Metadata.showCreditBalance(1);
  assert.deepEqual([balance.textContent, unit.textContent], ['1', 'credit']);
  window.Metadata.showCreditBalance(0);
  assert.deepEqual([balance.textContent, unit.textContent], ['0', 'credits']);
  window.Metadata.showCreditBalance(7657033);
  assert.deepEqual([balance.textContent, unit.textContent], ['7,657,033', 'credits']);
});

test('writes credits with thousands separators, whatever the language of the browser', () => {
  const { window } = load();
  const { formatNumber, formatCredits } = window.Metadata;
  assert.equal(formatNumber(1234567), '1,234,567');
  assert.equal(formatNumber(-1234), '-1,234');
  assert.equal(formatCredits(1), '1 credit');
  assert.equal(formatCredits(50000), '50,000 credits');
});

function started(options) {
  const timers = [];
  const loaded = load({ ...options, timers });
  const { shell, window } = loaded;
  window.Metadata.localizeTimestamps = () => {};
  shell.$refs = {};
  shell.$nextTick = (fn) => fn();
  shell._bindGlobalListeners = () => {};
  shell.init();
  return { ...loaded, timers };
}

test('a notice from the server stays until it is dismissed', () => {
  const { shell, timers } = started({ notice: 'Your account now uses Google.' });
  assert.deepEqual(Array.from(shell.toasts, (t) => t.message), ['Your account now uses Google.']);
  assert.deepEqual(timers, []);
});

test('an ordinary toast leaves by itself, and there is none without a notice', () => {
  const { shell, timers } = started({});
  assert.equal(shell.toasts.length, 0);
  shell.pushToast({ message: 'Saved' });
  assert.deepEqual(timers, [4500]);
});
