import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { numberHelpers } from './number_helpers.mjs';

const SOURCE = path.resolve(process.cwd(), 'app/static/js/pages/admin-users.js');
const PLANS = { trial: 'Trial', byok_free: 'BYOK Free', pro: 'Pro', agency: 'Agency' };

function user(over = {}) {
  return { id: 'u1', username: 'sari', email: 'sari@example.com', plan_slug: 'trial', credit_balance: 86, ...over };
}

function createPage({ users = [user()], currentUserId = 'admin', answer = true, reply } = {}) {
  const calls = { api: [], confirm: [], header: [], toasts: [] };
  const window = {
    Metadata: {
      ...numberHelpers(),
      readJsonScript: () => ({ users, currentUserId }),
      toast: (message, kind) => calls.toasts.push([message, kind]),
      setupDialogBackdropDismiss() {},
      formatLabel: (_group, value) => PLANS[value] || value,
      showCreditBalance: (balance) => calls.header.push(balance),
      confirm: async (options) => {
        calls.confirm.push(options);
        return answer;
      },
      apiFetch: async (url, options) => {
        calls.api.push({ url, method: options.method, json: options.json });
        return reply(url, options);
      },
    },
  };
  vm.runInNewContext(fs.readFileSync(SOURCE, 'utf8'), { window }, { filename: SOURCE });
  const page = window.adminUsers();
  page.$refs = { manageDialog: { showModal() { this.open = true; }, close() { this.open = false; } } };
  return { page, calls };
}

test('searches by name or e-mail and filters by plan', () => {
  const { page } = createPage({
    users: [user(), user({ id: 'u2', username: 'budi', email: 'budi@studio.id', plan_slug: 'pro' })],
  });
  page.search = ' STUDIO ';
  assert.deepEqual(Array.from(page.filtered(), (u) => u.id), ['u2']);
  page.search = 'sar';
  assert.deepEqual(Array.from(page.filtered(), (u) => u.id), ['u1']);
  page.search = '';
  page.planFilter = 'pro';
  assert.deepEqual(Array.from(page.filtered(), (u) => u.id), ['u2']);
  assert.equal(page.countLabel(), '1 of 2 accounts');
});

test('says when the list is full', () => {
  assert.equal(createPage().page.listFull(), false);
  const users = Array.from({ length: 200 }, (_, n) => user({ id: `u${n}` }));
  assert.equal(createPage({ users }).page.listFull(), true);
});

test('a plan change asks first and names the user and both plans', async () => {
  const { page, calls } = createPage({ reply: () => user({ plan_slug: 'pro', credit_balance: 1086 }) });
  page.open(page.users[0]);
  page.planDraft = 'pro';
  await page.changePlan();
  assert.match(calls.confirm[0].message, /sari.*Trial.*Pro/s);
  assert.deepEqual(calls.api.map((c) => [c.method, c.url]), [['PATCH', '/api/v1/admin/users/u1']]);
  assert.equal(calls.api[0].json.plan_slug, 'pro');
  assert.equal(page.users[0].plan_slug, 'pro');
  assert.equal(page.users[0].credit_balance, 1086);
});

test('nothing is sent for the same plan or a canceled question', async () => {
  const same = createPage();
  same.page.open(same.page.users[0]);
  await same.page.changePlan();
  assert.equal(same.calls.confirm.length, 0);
  assert.equal(same.calls.api.length, 0);

  const canceled = createPage({ answer: false });
  canceled.page.open(canceled.page.users[0]);
  canceled.page.planDraft = 'pro';
  await canceled.page.changePlan();
  assert.equal(canceled.calls.api.length, 0);
  assert.equal(canceled.page.planDraft, 'trial');
});

test('a refused plan change goes back and shows why', async () => {
  const { page } = createPage({
    reply: () => {
      throw new Error('User update conflicted.');
    },
  });
  page.open(page.users[0]);
  page.planDraft = 'agency';
  await page.changePlan();
  assert.equal(page.planDraft, 'trial');
  assert.equal(page.planError, 'User update conflicted.');
  assert.equal(page.savingPlan, false);
});

test('previews the balance and refuses zero, negative and broken amounts', () => {
  const { page } = createPage();
  page.open(page.users[0]);
  for (const amount of ['', '0', '-5', '1.5', 'abc']) {
    page.amount = amount;
    assert.equal(page.canSaveCredits(), false, `amount ${amount}`);
  }
  page.amount = '100';
  assert.equal(page.creditPreview(), '86 becomes 186 credits');
  page.creditMode = 'remove';
  page.amount = '85';
  assert.equal(page.creditPreview(), '86 becomes 1 credit');
  page.open(user({ credit_balance: 7654821 }));
  page.amount = '1000';
  assert.equal(page.creditPreview(), '7,654,821 becomes 7,655,821 credits');
});

test('adding sends once, without a question, and updates the administrator header', async () => {
  let finish;
  const { page, calls } = createPage({
    currentUserId: 'u1',
    reply: () => new Promise((resolve) => (finish = resolve)),
  });
  page.open(page.users[0]);
  page.amount = '100';
  page.note = 'Bonus';
  const first = page.saveCredits();
  assert.equal(page.canSaveCredits(), false);
  await page.saveCredits();
  finish(user({ credit_balance: 186 }));
  await first;
  assert.equal(calls.confirm.length, 0);
  assert.equal(calls.api.length, 1);
  assert.equal(calls.api[0].url, '/api/v1/admin/users/u1/credits');
  assert.equal(calls.api[0].json.delta, 100);
  assert.equal(calls.api[0].json.note, 'Bonus');
  assert.deepEqual(calls.header, [186]);
  assert.equal(page.amount, '');
});

test('removing asks first, and the server message is shown', async () => {
  const canceled = createPage({ answer: false });
  canceled.page.open(canceled.page.users[0]);
  canceled.page.creditMode = 'remove';
  canceled.page.amount = '10';
  await canceled.page.saveCredits();
  assert.equal(canceled.calls.api.length, 0);

  const refused = createPage({
    reply: () => {
      throw new Error('You need at least 500 credit(s).');
    },
  });
  refused.page.open(refused.page.users[0]);
  refused.page.creditMode = 'remove';
  refused.page.amount = '500';
  await refused.page.saveCredits();
  assert.equal(refused.calls.api[0].json.delta, -500);
  assert.equal(refused.page.creditError, 'You need at least 500 credit(s).');
  assert.equal(refused.page.amount, '500');
});

test('a refused amount is named in words', async () => {
  const { page } = createPage({
    reply: () => {
      const error = new Error('[object Object]');
      error.data = { detail: [{ loc: ['body', 'delta'], msg: 'Input should be less than or equal to 100000' }] };
      throw error;
    },
  });
  page.open(page.users[0]);
  page.amount = '200000';
  await page.saveCredits();
  assert.equal(page.creditError, 'Amount: Input should be less than or equal to 100000');
});

test('a failure after the dialog moved on is still reported', async () => {
  let fail;
  const { page, calls } = createPage({
    users: [user(), user({ id: 'u2', username: 'budi' })],
    reply: () => new Promise((_resolve, reject) => (fail = reject)),
  });
  page.open(page.users[0]);
  page.amount = '10';
  const saving = page.saveCredits();
  page.close();
  page.open(page.users[1]);
  fail(new Error('Refused.'));
  await saving;
  assert.deepEqual(calls.toasts, [['sari: Refused.', 'error']]);
  assert.equal(page.creditError, '');
});
