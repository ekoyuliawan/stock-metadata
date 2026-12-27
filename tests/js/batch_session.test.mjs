import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const SESSION_JS_PATH = path.resolve(process.cwd(), 'app/static/js/batch-session.js');
const STORAGE_KEY = 'metadata_active_batch_id';
const T0 = Date.parse('2026-12-26T10:00:00Z');

const flush = () => new Promise((resolve) => setImmediate(resolve));

function createClock() {
  let now = T0;
  let nextId = 1;
  const timers = new Map();
  const add = (fn, ms, every) => {
    const id = nextId++;
    timers.set(id, { fn, at: now + ms, every });
    return id;
  };
  return {
    now: () => now,
    setTimeout: (fn, ms) => add(fn, ms, 0),
    setInterval: (fn, ms) => add(fn, ms, ms),
    clearTimeout: (id) => timers.delete(id),
    clearInterval: (id) => timers.delete(id),
    pending: () => timers.size,
    async advance(ms) {
      const end = now + ms;
      await flush();
      for (;;) {
        const due = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
        if (!due) break;
        const [id, timer] = due;
        now = timer.at;
        if (timer.every) timer.at += timer.every;
        else timers.delete(id);
        timer.fn();
        await flush();
      }
      now = end;
    },
  };
}

function httpError(status, message = `Request failed (${status})`) {
  return Object.assign(new Error(message), { status });
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function batchOf(overrides = {}) {
  return {
    id: 'b-1',
    status: 'processing',
    total_items: 2,
    completed_items: 0,
    failed_items: 0,
    canceled_items: 0,
    cancel_requested: false,
    created_at: '2026-12-26T09:00:00Z',
    started_at: '2026-12-26T09:59:50Z',
    items: [
      { id: 'i-1', status: 'processing', error_message: '' },
      { id: 'i-2', status: 'processing', error_message: '' },
    ],
    ...overrides,
  };
}

const finished = (overrides = {}) =>
  batchOf({
    status: 'completed',
    completed_items: 2,
    items: [
      { id: 'i-1', status: 'completed', error_message: '' },
      { id: 'i-2', status: 'completed', error_message: '' },
    ],
    ...overrides,
  });

/** `server.answer(url, options)` returns the next response; it may return a promise or throw. */
function createHarness() {
  const clock = createClock();
  const sources = [];
  const calls = [];
  const stored = new Map();
  const screen = { on: false };
  const server = { answer: () => batchOf() };

  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.closed = false;
      sources.push(this);
    }

    close() {
      this.closed = true;
    }
  }

  const windowObj = {};
  vm.runInNewContext(fs.readFileSync(SESSION_JS_PATH, 'utf8'), { window: windowObj }, { filename: SESSION_JS_PATH });
  const session = windowObj.Metadata.createBatchSession({
    apiFetch: async (url, options) => {
      calls.push(url);
      return server.answer(url, options);
    },
    EventSourceImpl: FakeEventSource,
    clock,
    storage: {
      getItem: (key) => stored.get(key) ?? null,
      setItem: (key, value) => stored.set(key, value),
      removeItem: (key) => stored.delete(key),
    },
    screenLock: {
      async start() {
        screen.on = true;
      },
      async stop() {
        screen.on = false;
      },
    },
  });
  const finishedBatches = [];
  session.onFinished = (batch) => finishedBatches.push(batch);

  return {
    session,
    server,
    clock,
    calls,
    screen,
    sources,
    finishedBatches,
    storedId: () => stored.get(STORAGE_KEY) ?? '',
    stream: () => sources.at(-1),
    async send(message) {
      sources.at(-1).onmessage({ data: JSON.stringify(message) });
      await flush();
    },
    async connect() {
      sources.at(-1).onopen();
      await flush();
    },
    async disconnect() {
      sources.at(-1).onerror();
      await flush();
    },
  };
}

test('the page shows Processing as soon as Items are being processed', async () => {
  const h = createHarness();
  h.session.adopt(batchOf({ status: 'pending', started_at: null }));

  await h.send({ type: 'progress', status: 'processing', completed: 0, failed: 0, canceled: 0 });

  assert.equal(h.session.batch.status, 'processing');
});

test('a reload that fails once is tried again until the finished Batch shows its Items', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  let attempts = 0;
  h.server.answer = () => {
    attempts += 1;
    if (attempts === 1) throw new TypeError('Failed to fetch');
    return finished();
  };

  await h.send({ type: 'batch', status: 'completed' });
  assert.equal(h.session.batch.status, 'processing', 'no final status while the Items are stale');
  await h.clock.advance(1000);

  assert.equal(h.session.batch.status, 'completed');
  assert.deepEqual(h.session.batch.items.map((i) => i.status), ['completed', 'completed']);
  assert.equal(h.screen.on, false);
  assert.equal(h.session.error, '');
});

test('after several failed reloads the page says to reload, lets the screen sleep, and keeps the Batch', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  h.server.answer = () => {
    throw new TypeError('Failed to fetch');
  };

  await h.send({ type: 'batch', status: 'completed' });
  assert.equal(h.session.error, '');
  await h.clock.advance(1000 + 2000 + 4000 + 8000);

  assert.equal(h.calls.length, 5);
  assert.match(h.session.error, /reload the page/i);
  assert.equal(h.screen.on, false);
  assert.equal(h.storedId(), 'b-1');

  // The network comes back: the next attempt clears the error without help.
  h.server.answer = () => finished();
  await h.clock.advance(30000);
  assert.equal(h.session.batch.status, 'completed');
  assert.equal(h.session.error, '');
});

test('an answer that arrives after New Batch does not bring the old Batch back', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  const late = deferred();
  h.server.answer = () => late.promise;
  await h.send({ type: 'batch', status: 'completed' });

  h.session.close();
  late.resolve(finished());
  await flush();

  assert.equal(h.session.batch, null);
  assert.equal(h.storedId(), '');
  assert.equal(h.clock.pending(), 0);
  assert.equal(h.screen.on, false);
  assert.equal(h.stream().closed, true);
});

test('a late answer does not undo a Cancel', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  const late = deferred();
  h.server.answer = () => late.promise;
  await h.send({ type: 'item', item_id: 'i-1', status: 'completed' });
  await h.clock.advance(600);

  h.server.answer = () => batchOf({ cancel_requested: true });
  await h.session.cancel();
  late.resolve(batchOf({ cancel_requested: false }));
  await flush();

  assert.equal(h.session.batch.cancel_requested, true);
});

for (const action of ['Retry', 'Regenerate']) {
  test(`a late answer does not undo a ${action}`, async () => {
    const h = createHarness();
    h.session.adopt(finished({ status: 'partial_failure' }));
    const late = deferred();
    h.server.answer = () => late.promise;
    const resumed = h.session.resume('b-1');
    await flush();
    const changed = batchOf({ status: 'pending', started_at: null });
    h.server.answer = () => changed;

    await h.session.change(async () => changed);
    late.resolve(finished({ status: 'partial_failure' }));
    await resumed;
    await flush();

    assert.equal(h.session.batch.status, 'pending');
    assert.equal(h.screen.on, true);
  });
}

test('New Batch while a Retry is on its way keeps the form empty', async () => {
  const h = createHarness();
  h.session.adopt(finished({ status: 'partial_failure' }));
  const late = deferred();
  const retried = h.session.change(() => late.promise);

  h.session.close();
  late.resolve(batchOf());

  assert.equal(await retried, false);
  assert.equal(h.session.batch, null);
  assert.equal(h.sources.length, 0);
});

test('elapsed time counts from the start of the run, not from the creation of the Batch', () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  assert.equal(h.session.elapsedText, '10.0s');
});

test('a Batch that is still waiting shows no elapsed time', async () => {
  const h = createHarness();
  h.session.adopt(batchOf({ status: 'pending', started_at: null }));
  assert.equal(h.session.elapsedText, '');

  h.server.answer = () => batchOf({ started_at: '2026-12-26T10:00:00Z' });
  await h.send({ type: 'batch', status: 'processing' });
  await h.clock.advance(61000);

  assert.equal(h.session.elapsedText, '01:01');
});

test('after Cancel the page says Canceling until the Batch is finished', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  h.server.answer = () => batchOf({ cancel_requested: true });

  await h.session.cancel();

  assert.equal(h.session.canceling, true);
  assert.equal(h.finishedBatches.length, 0);
  h.server.answer = () => finished({ status: 'canceled', cancel_requested: true });
  await h.send({ type: 'batch', status: 'canceled' });
  assert.equal(h.session.canceling, false);
  assert.equal(h.finishedBatches.length, 1);
  assert.equal(h.finishedBatches[0].cancel_requested, true);
});

test('a Batch that finishes while the Cancel is on its way still ends up finished', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  const answer = deferred();
  h.server.answer = (url) => (url.endsWith('/cancel') ? answer.promise : finished({ cancel_requested: true }));
  const canceled = h.session.cancel();
  await flush();

  await h.send({ type: 'batch', status: 'completed' });
  answer.resolve(batchOf({ cancel_requested: true }));
  await canceled;
  await flush();

  assert.equal(h.session.batch.status, 'completed');
  assert.equal(h.finishedBatches.length, 1);
});

test('after a lost connection, Items that finished meanwhile are updated', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  await h.connect();
  const oneDone = batchOf({ completed_items: 1, items: [{ id: 'i-1', status: 'completed' }, { id: 'i-2', status: 'processing' }] });

  await h.disconnect();
  h.server.answer = () => oneDone;
  await h.clock.advance(1000);
  const before = h.calls.length;
  await h.connect();

  assert.equal(h.sources.length, 2);
  assert.equal(h.calls.length, before + 1);
  assert.equal(h.session.batch.items[0].status, 'completed');
});

test('while the connection stays lost, the page keeps reloading the Batch', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  for (let i = 0; i < 6; i++) {
    await h.disconnect();
    await h.clock.advance(10000);
  }
  const before = h.calls.length;

  await h.clock.advance(10000);

  assert.equal(h.calls.length, before + 4);
});

test('a resume that fails without a network does not forget the Batch', async () => {
  const h = createHarness();
  let online = false;
  h.server.answer = () => {
    if (!online) throw new TypeError('Failed to fetch');
    return batchOf();
  };

  await h.session.resume('b-1');
  assert.equal(h.storedId(), 'b-1');
  online = true;
  await h.clock.advance(1000);

  assert.equal(h.session.batch.id, 'b-1');
  assert.equal(h.sources.length, 1);
});

test('a resumed Batch keeps the screen on and is remembered', async () => {
  const h = createHarness();

  await h.session.resume('b-1');

  assert.equal(h.screen.on, true);
  assert.equal(h.storedId(), 'b-1');
});

test('an expired sign-in stops the asking and says to sign in again', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  h.server.answer = () => {
    throw httpError(401, 'Authentication required.');
  };
  await h.disconnect();

  await h.clock.advance(60000);

  assert.equal(h.calls.length, 1);
  assert.equal(h.clock.pending(), 0);
  assert.equal(h.screen.on, false);
  assert.equal(h.session.signedOut, true);
  assert.match(h.session.error, /sign in again/i);
  assert.equal(h.storedId(), 'b-1');
});

test('a Batch the server no longer has is forgotten', async () => {
  const h = createHarness();
  h.server.answer = () => {
    throw httpError(404, 'Batch not found.');
  };

  await h.session.resume('b-1');

  assert.equal(h.storedId(), '');
  assert.equal(h.session.batch, null);
  assert.equal(h.clock.pending(), 0);
});

test('a Batch that comes back finished is shown without being followed', async () => {
  const h = createHarness();

  await h.session.change(async () => finished({ status: 'failed' }));

  assert.equal(h.session.batch.status, 'failed');
  assert.equal(h.sources.length, 0);
  assert.equal(h.clock.pending(), 0);
  assert.equal(h.screen.on, false);
  assert.equal(h.storedId(), 'b-1');
});

const waitingEvent = (waiting) => ({ type: 'item', item_id: 'i-1', status: 'processing', error: '', waiting });

test('an Item shows that it waits for a slot until the stream says it no longer does', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());

  await h.send(waitingEvent(true));
  assert.deepEqual(h.session.batch.items.map((i) => Boolean(i.waiting)), [true, false]);

  await h.send(waitingEvent(false));
  assert.equal(h.session.batch.items[0].waiting, false);
});

test('a reload of the Batch keeps the waiting flag of an Item still being processed', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  await h.connect();
  await h.send(waitingEvent(true));

  h.server.answer = () => batchOf();
  await h.send({ type: 'item', item_id: 'i-2', status: 'completed' });
  await h.clock.advance(600);

  assert.equal(h.session.batch.items[0].waiting, true);
});

test('a lost stream drops the waiting flag, since the end of the wait could be missed', async () => {
  const h = createHarness();
  h.session.adopt(batchOf());
  await h.send(waitingEvent(true));

  await h.disconnect();

  assert.equal(h.session.batch.items[0].waiting, false);
});
