#!/usr/bin/env bash
# Run the tests of both addons in throwaway containers: a PostgreSQL and the official Odoo 18 image.
# Needs Docker. Touches no existing database. Everything it starts is removed when it ends.
#   scripts/run-tests.sh                 # odoo:18
#   ODOO_IMAGE=my-odoo:18.0 scripts/run-tests.sh
set -euo pipefail
cd "$(dirname "$0")/.."
ID="podtest-$$"
IMAGE="${ODOO_IMAGE:-odoo:18}"
cleanup() { docker rm -f "$ID-db" >/dev/null 2>&1 || true; docker network rm "$ID" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker network create "$ID" >/dev/null
docker run -d --name "$ID-db" --network "$ID" -e POSTGRES_USER=odoo -e POSTGRES_PASSWORD=odoo \
  -e POSTGRES_DB=postgres postgres:16 >/dev/null
for _ in $(seq 30); do docker exec "$ID-db" pg_isready -U odoo >/dev/null 2>&1 && break; sleep 1; done
docker run --rm --network "$ID" -e HOST="$ID-db" -e USER=odoo -e PASSWORD=odoo \
  -v "$PWD/printify_connector:/mnt/extra-addons/printify_connector:ro" \
  -v "$PWD/printkk_connector:/mnt/extra-addons/printkk_connector:ro" "$IMAGE" \
  odoo -d podtest -i printify_connector,printkk_connector --test-tags /printify_connector,/printkk_connector \
  --stop-after-init --no-http --without-demo=all --log-level=test
