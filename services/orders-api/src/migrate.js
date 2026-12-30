// Apply new SQL files once, in name order. Every Pod runs this before it starts.
import { createHash } from 'node:crypto';
import { readdir, readFile } from 'node:fs/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';
import pg from 'pg';

const FOLDER = new URL('../migrations/', import.meta.url);
const LOCK = 7201; // Two Pods can start together. Only one may migrate.

export async function migrate(client, folder = FOLDER) {
  const applied = [];
  await client.query('SELECT pg_advisory_lock($1)', [LOCK]);
  try {
    await client.query('CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, checksum text NOT NULL)');
    const { rows } = await client.query('SELECT name, checksum FROM schema_migrations');
    const known = new Map(rows.map((row) => [row.name, row.checksum]));
    const names = (await readdir(fileURLToPath(folder))).filter((name) => name.endsWith('.sql')).sort();
    for (const name of names) {
      const sql = await readFile(new URL(name, folder), 'utf8');
      const checksum = createHash('sha256').update(sql).digest('hex');
      if (known.has(name)) {
        if (known.get(name) !== checksum) throw new Error(`Migration ${name} changed after it was applied`);
        continue;
      }
      await client.query('BEGIN');
      try {
        await client.query(sql);
        await client.query('INSERT INTO schema_migrations VALUES ($1, $2)', [name, checksum]);
        await client.query('COMMIT');
      } catch (error) {
        await client.query('ROLLBACK');
        throw error;
      }
      applied.push(name);
    }
  } finally {
    await client.query('SELECT pg_advisory_unlock($1)', [LOCK]);
  }
  return applied;
}

async function connect(attempts = 30) {
  for (let attempt = 1; ; attempt += 1) {
    const client = new pg.Client({ connectionTimeoutMillis: 3000 });
    try {
      await client.connect();
      return client;
    } catch (error) {
      await client.end().catch(() => {});
      if (attempt === attempts) throw error;
      await new Promise((resolve) => setTimeout(resolve, 2000));
    }
  }
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  const client = await connect();
  try {
    const applied = await migrate(client);
    console.log(JSON.stringify({ event: 'migrated', applied }));
  } finally {
    await client.end();
  }
}
