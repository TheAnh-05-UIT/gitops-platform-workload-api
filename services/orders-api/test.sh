#!/usr/bin/env bash
# Run the tests with PostgreSQL in Docker. Node.js is not needed on the host.
set -euo pipefail
cd "$(dirname "$0")"
name=orders-api-test-$$
work=$(mktemp -d)
trap 'docker rm -f "$name" >/dev/null 2>&1; docker network rm "$name" >/dev/null 2>&1; rm -rf "$work"' EXIT
cp -r package.json package-lock.json src migrations test "$work"
docker network create "$name" >/dev/null
docker run -d --rm --name "$name" --network "$name" --network-alias db --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_USER=app -e POSTGRES_DB=app -e POSTGRES_PASSWORD=local-test \
  postgres:17-alpine@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325 >/dev/null
for _ in $(seq 60); do docker exec "$name" pg_isready -q -h 127.0.0.1 -U app && break; sleep 0.5; done
tar -C "$work" -c . | docker run --rm -i --network "$name" -e PGHOST=db -e PGUSER=app -e PGDATABASE=app -e PGPASSWORD=local-test \
  node:26-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 \
  sh -c 'mkdir /work && cd /work && tar -x && npm ci --ignore-scripts --no-audit --no-fund && npm test'
