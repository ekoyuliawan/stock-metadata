import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const SOURCE = path.resolve(process.cwd(), 'app/static/js/pages/admin-logs.js');

function createPage({ category = '', answer = true } = {}) {
  const calls = { api: [], confirm: [], reloads: 0 };
  const window = {
    location: { reload: () => (calls.reloads += 1) },
    Metadata: {
      toast() {},
      confirm: async (options) => {
        calls.confirm.push(options);
        return answer;
      },
      apiFetch: async (url, options) => calls.api.push([options.method, url]),
    },
  };
  vm.runInNewContext(fs.readFileSync(SOURCE, 'utf8'), { window }, { filename: SOURCE });
  const page = window.adminLogs();
  page.$el = { dataset: { category } };
  page.init();
  return { page, calls };
}

test('clearing names the scope and asks first', async () => {
  const all = createPage({ answer: false });
  await all.page.clearLogs();
  assert.match(all.calls.confirm[0].message, /all system logs/i);
  assert.equal(all.calls.api.length, 0);

  const one = createPage({ category: 'provider' });
  await one.page.clearLogs();
  assert.match(one.calls.confirm[0].message, /provider logs/i);
  assert.deepEqual(one.calls.api, [['DELETE', '/api/v1/admin/logs?category=provider']]);
  assert.equal(one.calls.reloads, 1);
});
