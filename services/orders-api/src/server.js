import { createServer } from 'node:http';
import { pathToFileURL } from 'node:url';
import pg from 'pg';
import { Metrics } from './metrics.js';

export const VERSION = 'v1';
const MAX_BODY = 4096;

class BadRequest extends Error {}

async function readOrder(request) {
  let body = '';
  try {
    for await (const chunk of request) {
      body += chunk;
      if (body.length > MAX_BODY) break;
    }
  } catch {
    // The client closed the connection. A 5xx here would count against a canary.
    throw new BadRequest('Body is incomplete');
  }
  if (body.length > MAX_BODY) throw new BadRequest('Body is too large');
  let order;
  try {
    order = JSON.parse(body);
  } catch {
    throw new BadRequest('Body must be JSON');
  }
  const { item, quantity, note = '' } = order ?? {};
  if (typeof item !== 'string' || item.length < 1 || item.length > 100
      || !Number.isInteger(quantity) || quantity < 1 || quantity > 1000
      || typeof note !== 'string' || note.length > 200
      || (item + note).includes('\0')) { // PostgreSQL text cannot hold NUL.
    throw new BadRequest('Expected item, quantity from 1 to 1000, and an optional note');
  }
  return [item, quantity, note];
}

const routes = {
  'GET /': ['index', async () => [200, { app: 'orders-api', version: VERSION }]],
  // Liveness: the process answers. It must not depend on the database.
  'GET /livez': [null, async () => [200, { status: 'ok' }]],
  // Readiness: send traffic only when the database answers.
  'GET /healthz': [null, async (pool) => {
    try {
      await pool.query('SELECT 1');
      return [200, { status: 'ok' }];
    } catch {
      return [503, { status: 'database unavailable' }];
    }
  }],
  'GET /orders': ['orders', async (pool) => {
    const { rows } = await pool.query('SELECT id, item, quantity, note FROM orders ORDER BY id DESC LIMIT 50');
    return [200, rows];
  }],
  'POST /orders': ['orders', async (pool, request) => {
    const { rows } = await pool.query(
      'INSERT INTO orders (item, quantity, note) VALUES ($1, $2, $3) RETURNING id, item, quantity, note',
      await readOrder(request),
    );
    return [201, rows[0]];
  }],
};

export function createApp(pool, metrics = new Metrics()) {
  return createServer(async (request, response) => {
    const started = performance.now();
    // URL() throws on paths such as "//". An exception here would stop the process.
    const [pathname] = request.url.split('?');
    if (request.method === 'GET' && pathname === '/metrics') {
      response.writeHead(200, { 'Content-Type': 'text/plain; version=0.0.4; charset=utf-8' }).end(metrics.render());
      return;
    }
    const [name, handler] = routes[`${request.method} ${pathname}`] ?? ['unmatched', async () => [404, { error: 'Not found' }]];
    let status;
    let body;
    try {
      [status, body] = await handler(pool, request);
    } catch (error) {
      [status, body] = error instanceof BadRequest ? [400, { error: error.message }] : [500, { error: 'Internal error' }];
      if (status === 500) console.error(JSON.stringify({ event: 'request_failed', route: name, code: error.code }));
    }
    response.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' }).end(JSON.stringify(body));
    if (name) metrics.observe(name, status, (performance.now() - started) / 1000);
  });
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  const pool = new pg.Pool({ max: 5, connectionTimeoutMillis: 2000, query_timeout: 3000 });
  pool.on('error', (error) => console.error(JSON.stringify({ event: 'database_error', code: error.code })));
  const server = createApp(pool).listen(8080, () => console.log(JSON.stringify({ event: 'listening', version: VERSION })));
  process.on('SIGTERM', () => server.close(() => pool.end().then(() => process.exit(0))));
}
