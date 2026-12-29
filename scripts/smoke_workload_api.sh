#!/usr/bin/env bash
# Start the image and check both routes. Usage: smoke_workload_api.sh IMAGE
set -euo pipefail
container=$(docker run -d --rm --read-only --tmpfs /tmp -p 127.0.0.1::8080 "$1")
trap 'docker logs "$container" | tail -n 20; docker rm -f "$container" >/dev/null' EXIT
url=http://$(docker port "$container" 8080/tcp)
curl -fsS --retry 30 --retry-all-errors --retry-delay 1 --retry-max-time 30 --max-time 3 "$url/healthz"
curl -fsS --max-time 3 "$url/" | python3 -c \
  'import json, sys; body = json.load(sys.stdin); assert body["app"] == "workload-api" and body["version"]'
