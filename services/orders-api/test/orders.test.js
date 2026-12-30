// These tests need PostgreSQL. Run them with test.sh.
import assert from 'node:assert/strict';
import { get } from 'node:http';
import { connect } from 'node:net';
import { mkdtemp, readdir, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, test } from 'node:test';
import { pathToFileURL } from 'node:url';
import pg from 'pg';
import { migrate } from '../src/migrate.js';
import { createApp } from '../src/server.js';

const folder = new URL('../migrations/', import.meta.url);
let pool;
let server;
let url;

before(async () => {
  pool = new pg.Pool({ max: 5, connectionTimeoutMillis: 2000 });
  server = createApp(pool);
  await new Promise((resolve) => server.listen(0, resolve));
  url = `http://127.0.0.1:${server.address().port}`;
});
after(async () => {
  server.close();
  await pool.end();
});

async function withClient(action) {
  const client = await pool.connect();
  try {
    return await action(client);
  } finally {
    client.release();
  }
}

test('two Pods can migrate at the same time, and a second run changes nothing', async () => {
  const results = await Promise.all([withClient((client) => migrate(client)), withClient((client) => migrate(client))]);
  const files = (await readdir(folder)).sort();
  assert.deepEqual(results.flat().sort(), files);
  assert.deepEqual(await withClient((client) => migrate(client)), []);
});

test('the previous version still works on the new schema', async () => {
  // SQL of the version before 002_add_order_note.sql. During a canary both versions run.
  const { rows } = await pool.query("INSERT INTO orders (item, quantity) VALUES ('old', 1) RETURNING id, item, quantity");
  assert.equal(rows[0].item, 'old');
  await pool.query('SELECT id, item, quantity FROM orders ORDER BY id DESC LIMIT 50');
});

test('migrations only extend the schema', async () => {
  for (const name of await readdir(folder)) {
    const sql = (await readFile(new URL(name, folder), 'utf8')).replace(/--.*$/gm, '');
    assert.match(name, /^\d{3}_[a-z_]+\.sql$/);
    assert.doesNotMatch(sql, /\b(DROP|RENAME|TRUNCATE|DELETE|SET\s+NOT\s+NULL|ALTER\s+COLUMN)\b/i, name);
    for (const column of sql.match(/ADD\s+COLUMN[^;,]*/gi) ?? []) {
      assert.ok(!/NOT\s+NULL/i.test(column) || /DEFAULT/i.test(column), `${name}: a required column needs a default`);
    }
  }
});

test('an edited or failing migration stops without a partial change', async () => {
  const temporary = pathToFileURL(`${await mkdtemp(join(tmpdir(), 'migrations-'))}/`);
  await writeFile(new URL('001_create_orders.sql', temporary), 'SELECT 1;');
  await assert.rejects(withClient((client) => migrate(client, temporary)), /changed after it was applied/);
  const broken = pathToFileURL(`${await mkdtemp(join(tmpdir(), 'migrations-'))}/`);
  await writeFile(new URL('900_broken.sql', broken), 'CREATE TABLE partial (id int); SELECT missing_function();');
  await assert.rejects(withClient((client) => migrate(client, broken)));
  assert.equal((await pool.query("SELECT to_regclass('partial') AS name")).rows[0].name, null);
});

test('orders can be created and listed, and bad input is refused', async () => {
  const send = (body) => fetch(`${url}/orders`, { method: 'POST', body });
  const created = await send(JSON.stringify({ item: 'book', quantity: 2, note: 'gift' }));
  assert.equal(created.status, 201);
  assert.equal((await (await fetch(`${url}/orders`)).json())[0].item, 'book');
  for (const body of ['', '[]', 'null', '{"item":"","quantity":1}', '{"item":"a","quantity":0}', '{"item":"a","quantity":"1"}',
    JSON.stringify({ item: 'a', quantity: 1, note: 'x'.repeat(5000) })]) {
    assert.equal((await send(body)).status, 400, body.slice(0, 30));
  }
  assert.equal((await fetch(`${url}/missing`)).status, 404);
});

test('metrics count requests by route and status, without probes', async () => {
  await fetch(`${url}/healthz`);
  const text = await (await fetch(`${url}/metrics`)).text();
  assert.match(text, /orders_api_http_requests_total\{route="orders",status_class="2xx"\} \d+/);
  assert.match(text, /orders_api_http_request_duration_seconds_bucket\{route="orders",le="\+Inf"\} \d+/);
  assert.doesNotMatch(text, /healthz/);
});

test('a lost database fails readiness and requests, but not liveness', async () => {
  const offline = new pg.Pool({ host: '127.0.0.1', port: 1, connectionTimeoutMillis: 500 });
  const app = createApp(offline);
  await new Promise((resolve) => app.listen(0, resolve));
  const base = `http://127.0.0.1:${app.address().port}`;
  assert.equal((await fetch(`${base}/healthz`)).status, 503);
  assert.equal((await fetch(`${base}/livez`)).status, 200);
  assert.equal((await fetch(`${base}/orders`)).status, 500);
  app.close();
  await offline.end();
});

test('an unusual path gets an answer and does not stop the process', async () => {
  for (const path of ['//', '//[', '/orders?limit=1', '*']) {
    const status = await new Promise((resolve, reject) => {
      get({ port: server.address().port, path, agent: false }, (response) => resolve(response.resume().statusCode)).on('error', reject);
    });
    assert.equal(status, path.startsWith('/orders') ? 200 : 404, path);
  }
});

test('a client cannot cause a server error, which would stop a canary', async () => {
  const errors = async () => (await (await fetch(`${url}/metrics`)).text()).match(/requests_total\{route="orders",status_class="5xx"\} (\d+)/)?.[1] ?? '0';
  const start = await errors();
  for (const order of [{ item: 'a\u0000b', quantity: 1 }, { item: 'a', quantity: 1, note: '\u0000' }]) {
    assert.equal((await fetch(`${url}/orders`, { method: 'POST', body: JSON.stringify(order) })).status, 400);
  }
  await new Promise((resolve) => {
    const socket = connect(server.address().port, '127.0.0.1', () => {
      socket.write('POST /orders HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n{"item"', () => setTimeout(() => socket.destroy(), 100));
    }).on('close', () => setTimeout(resolve, 200));
  });
  assert.equal(await errors(), start);
});
