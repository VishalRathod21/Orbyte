#!/usr/bin/env bash
# Verify a running Compose stack's Qdrant wiring (P0a; ADR-0022). Used by CI and on the laptop.
#
#   bash scripts/verify_qdrant_deployment.sh       # after `... --profile app up -d --wait`
#   ENV_FILE=/path/to.env PROJECT=nexus-p0a bash scripts/verify_qdrant_deployment.sh
#
# Proves, against the real server with the real deployed keys (never printed):
#   CI3  /readyz reports qdrant healthy (api, read-only key)
#   CI4  the worker's dependency_check reports qdrant healthy (worker, admin key)
#   P3   the api's key is refused a write (403); the worker's key can create and delete
#   CI5  no environment value in the api container equals the admin key (compared by SHA-256);
#        the api holds the read-only key and the worker the admin key
#   CI6  Qdrant has no egress (from the qdrant container and from a throwaway container on
#        qdrant_net only), while qdrant_net itself works (positive control)
#   CI7  no host port is published for 6333/6334
#   R    the running container is uid 1000, read-only rootfs, all capabilities dropped,
#        no-new-privileges
set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash: keep container paths (/dev/tcp, /qdrant) unmangled

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-$ROOT/deploy/compose/docker-compose.yml}"
ENV_FILE="${ENV_FILE:-$ROOT/.env}"
PROJECT="${PROJECT:-nexus}"
if command -v cygpath >/dev/null 2>&1; then # Git Bash on Windows: docker.exe needs native paths
  COMPOSE_FILE="$(cygpath -m "$COMPOSE_FILE")"
  ENV_FILE="$(cygpath -m "$ENV_FILE")"
fi
IMAGE_TAG="$(grep -E '^NEXUS_IMAGE_TAG=' "$ENV_FILE" | cut -d= -f2- || true)"
API_PORT="$(grep -E '^NEXUS_HOST_API_PORT=' "$ENV_FILE" | cut -d= -f2- || true)"
API_URL="${API_URL:-http://127.0.0.1:${API_PORT:-8080}}"
PROBE_IP="${PROBE_IP:-1.1.1.1}" # any routable public address; nothing is sent beyond a TCP SYN

dc() { docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" -p "$PROJECT" --profile app "$@"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok   $*"; }
sha() { printf '%s' "$1" | sha256sum | cut -d' ' -f1; }
env_value() { grep -E "^$1=" "$ENV_FILE" | head -n1 | cut -d= -f2-; }

ADMIN_SHA="$(sha "$(env_value QDRANT_API_KEY)")"
RO_SHA="$(sha "$(env_value QDRANT_READ_ONLY_API_KEY)")"
[ "$ADMIN_SHA" != "$RO_SHA" ] || fail "QDRANT_API_KEY and QDRANT_READ_ONLY_API_KEY are identical"

# ---------------------------------------------------------------- CI3: api readiness (read-only key)
deadline=$((SECONDS + 90))
until curl -fsS "$API_URL/readyz" 2>/dev/null | python3 -c \
  'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d["status"]=="ready" and d["checks"]["qdrant"]["healthy"] else 1)'; do
  [ $SECONDS -lt $deadline ] || fail "/readyz did not report qdrant healthy within 90s"
  sleep 2
done
ok "CI3 /readyz: ready, qdrant healthy (api, read-only key)"

# ---------------------------------------------------------------- CI4: worker readiness (admin key)
dc exec -T worker python - <<'PY' || fail "CI4 worker dependency_check"
from nexus.worker import get_celery_app
app = get_celery_app()
app.loader.import_default_modules()
report = app.tasks["nexus.system.dependency_check"].delay().get(timeout=60)
q = report["checks"].get("qdrant")
assert q is not None and q["healthy"], {k: v["healthy"] for k, v in report["checks"].items()}
assert report["ready"], {k: v["healthy"] for k, v in report["checks"].items()}
PY
ok "CI4 worker dependency_check: qdrant healthy (worker, admin key)"

# ---------------------------------------------------------------- CI5: which key each process holds
check_keys() { # service, expected-sha
  dc exec -T -e EXPECTED_SHA="$2" -e ADMIN_SHA="$ADMIN_SHA" "$1" python - <<'PY'
import hashlib, os
digest = lambda v: hashlib.sha256(v.encode()).hexdigest()
held = digest(os.environ.get("NEXUS_QDRANT_API_KEY", ""))
assert held == os.environ["EXPECTED_SHA"], "NEXUS_QDRANT_API_KEY is not the expected key"
PY
}
check_keys api "$RO_SHA" || fail "CI5 api does not hold the read-only key"
check_keys worker "$ADMIN_SHA" || fail "CI5 worker does not hold the admin key"
dc exec -T -e ADMIN_SHA="$ADMIN_SHA" api python - <<'PY' || fail "CI5 admin key found in the api environment"
import hashlib, os
admin = os.environ.pop("ADMIN_SHA")
hits = [k for k, v in os.environ.items() if hashlib.sha256(v.encode()).hexdigest() == admin]
assert not hits, f"admin key present in api env vars: {hits}"
PY
ok "CI5 api holds only the read-only key; worker holds the admin key; admin key absent from api env"

# ---------------------------------------------------------------- P3: real server-side permissions
probe() { # service, expect: denied|allowed
  dc exec -T -e EXPECT="$2" "$1" python - <<'PY'
import json, os, secrets, urllib.error, urllib.request
url, key, expect = os.environ["NEXUS_QDRANT_URL"], os.environ["NEXUS_QDRANT_API_KEY"], os.environ["EXPECT"]
def call(method, path, body=None):
    req = urllib.request.Request(url + path, method=method, headers={"api-key": key,
          "content-type": "application/json"}, data=json.dumps(body).encode() if body else None)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
assert call("GET", "/collections") == 200, "key cannot read"
name = "nexus_probe_" + secrets.token_hex(4)
spec = {"vectors": {"size": 4, "distance": "Cosine"}}
status = call("PUT", f"/collections/{name}", spec)
if expect == "denied":
    assert status == 403, f"write with this key returned {status}, expected 403"
else:
    assert status == 200, f"create returned {status}"
    assert call("DELETE", f"/collections/{name}") == 200, "delete failed"
PY
}
probe api denied || fail "P3 api key was not refused a write"
probe worker allowed || fail "P3 worker key could not create/delete"
ok "P3 api key: write refused (403); worker key: create + delete succeeded"

# ---------------------------------------------------------------- CI6: no egress from qdrant_net
if dc exec -T qdrant bash -c "timeout 5 bash -c 'exec 3<>/dev/tcp/$PROBE_IP/443'" 2>/dev/null; then
  fail "CI6 qdrant container reached $PROBE_IP:443"
fi
NET="${PROJECT}_qdrant_net"
docker run --rm --network "$NET" --entrypoint python "nexus-backend:${IMAGE_TAG:-dev}" -c "
import socket, sys
socket.create_connection(('qdrant', 6333), 5).close()          # positive control
try:
    socket.create_connection(('$PROBE_IP', 443), 5).close()
except OSError:
    sys.exit(0)
sys.exit('egress possible from $NET')
" || fail "CI6 egress check on $NET"
ok "CI6 no egress from the qdrant container or from $NET (qdrant reachable inside it)"

# ---------------------------------------------------------------- CI7: no host port
# Decide on what `port` prints, not on its exit status: for an unpublished port older Compose
# releases exit non-zero with no output, newer ones exit 0 and print ":0" (the GitHub runner's
# release failed this check although the Compose file publishes nothing). A real binding prints
# an address with a non-zero port. The container's actual bindings are checked right below.
for port in 6333 6334; do
  bound="$(dc port qdrant "$port" 2>/dev/null || true)"
  case "$bound" in
    "" | *:0) ;;
    *) fail "CI7 qdrant port $port is published at $bound" ;;
  esac
done
CID="$(dc ps -q qdrant)"
[ "$(docker inspect -f '{{json .NetworkSettings.Ports}}' "$CID" | python3 -c \
  'import json,sys; print(any(v for v in (json.load(sys.stdin) or {}).values()))')" = "False" ] \
  || fail "CI7 qdrant has host port bindings"
ok "CI7 no host port bindings for qdrant"

# ---------------------------------------------------------------- R: runtime hardening as deployed
[ "$(dc exec -T qdrant id -u)" = "1000" ] || fail "R5 qdrant is not uid 1000"
[ "$(dc exec -T qdrant stat -c %u /qdrant/storage)" = "1000" ] || fail "R1 storage not owned by 1000"
[ "$(dc exec -T qdrant stat -c %u /qdrant/snapshots)" = "1000" ] || fail "R1 snapshots not owned by 1000"
if dc exec -T qdrant touch /qdrant/.write-test 2>/dev/null; then fail "R2 root filesystem is writable"; fi
docker inspect -f '{{.HostConfig.ReadonlyRootfs}} {{json .HostConfig.CapDrop}} {{json .HostConfig.SecurityOpt}}' "$CID" \
  | python3 -c 'import sys; s=sys.stdin.read(); sys.exit(0 if s.startswith("true") and "ALL" in s and "no-new-privileges:true" in s else 1)' \
  || fail "R2/R4 hardening flags missing on the running container"
[ "$(dc exec -T qdrant bash -c 'grep CapEff /proc/self/status' | awk '{print $2}')" = "0000000000000000" ] \
  || fail "R4 qdrant process has effective capabilities"
ok "R1-R5 uid 1000, volumes owned by 1000, read-only rootfs, no capabilities, no-new-privileges"

echo "Qdrant deployment verification passed."
