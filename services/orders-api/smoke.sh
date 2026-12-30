#!/usr/bin/env bash
# Migrate an empty database, start the image and create one order. Usage: smoke.sh IMAGE
set -euo pipefail
name=orders-api-smoke-$$
trap 'docker logs "$name-app" 2>&1 | tail -n 20; docker rm -f "$name-app" "$name-db" >/dev/null 2>&1; docker network rm "$name" >/dev/null 2>&1' EXIT
docker network create "$name" >/dev/null
docker run -d --rm --name "$name-db" --network "$name" --network-alias db --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_USER=app -e POSTGRES_DB=app -e POSTGRES_PASSWORD=local-test \
  postgres:17-alpine@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325 >/dev/null
env=(-e PGHOST=db -e PGUSER=app -e PGDATABASE=app -e PGPASSWORD=local-test)
docker run --rm --read-only --network "$name" "${env[@]}" "$1" node src/migrate.js
docker run -d --rm --name "$name-app" --read-only --network "$name" -p 127.0.0.1::8080 "${env[@]}" "$1" >/dev/null
url=http://$(docker port "$name-app" 8080/tcp)
curl -fsS --retry 30 --retry-all-errors --retry-delay 1 --retry-max-time 30 --max-time 3 "$url/healthz"
curl -fsS --max-time 3 -d '{"item":"smoke","quantity":1}' "$url/orders"
curl -fsS --max-time 3 "$url/" | python3 -c \
  'import json, sys; body = json.load(sys.stdin); assert body["app"] == "orders-api" and body["version"]'
