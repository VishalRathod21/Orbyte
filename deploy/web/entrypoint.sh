#!/bin/sh
# Nexus `web` entrypoint: validate the configuration, render the nginx site, start nginx.
#
# Fails fast with a message naming the variable when something required is missing or malformed.
# Prints no secrets (it reads none: the TLS key is only checked for readability).
# Reference for every variable: docs/deployment.md.
set -eu

OUT=/tmp/nexus-web
TEMPLATES=/etc/nginx/nexus

fail() {
    echo "nexus-web: configuration error: $*" >&2
    exit 64
}

log() {
    echo "nexus-web: $*"
}

matches() {
    # matches <value> <extended regex>
    printf '%s' "$1" | grep -Eq "$2"
}

require_int() {
    # require_int <name> <value> <min> <max>
    matches "$2" '^[0-9]{1,10}$' || fail "$1 must be a whole number, got '$2'"
    [ "$2" -ge "$3" ] && [ "$2" -le "$4" ] || fail "$1 must be between $3 and $4, got '$2'"
}

# ------------------------------------------------------------------------------ required
MODE="${NEXUS_WEB_TLS_MODE:-}"
[ -n "$MODE" ] || fail "NEXUS_WEB_TLS_MODE is required: 'terminate' (this server holds the certificate), 'proxy' (a trusted proxy in front terminates TLS) or 'off' (plain HTTP, local evaluation only)"

NAME="${NEXUS_WEB_SERVER_NAME:-}"
[ -n "$NAME" ] || fail "NEXUS_WEB_SERVER_NAME is required: the host name users open, for example nexus.example.com"
matches "$NAME" '^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$' || fail "NEXUS_WEB_SERVER_NAME must be one host name without scheme, port or wildcard, got '$NAME'"

# ------------------------------------------------------------------------------ optional
UPSTREAM="${NEXUS_WEB_API_UPSTREAM:-api:8000}"
matches "$UPSTREAM" '^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?:[0-9]{1,5}$' || fail "NEXUS_WEB_API_UPSTREAM must be host:port, got '$UPSTREAM'"

READ_TIMEOUT="${NEXUS_WEB_API_READ_TIMEOUT_SECONDS:-660}"
require_int NEXUS_WEB_API_READ_TIMEOUT_SECONDS "$READ_TIMEOUT" 10 3600

MAX_UPLOAD="${NEXUS_WEB_MAX_UPLOAD_BYTES:-10485760}"
require_int NEXUS_WEB_MAX_UPLOAD_BYTES "$MAX_UPLOAD" 1024 1073741824

RESOLVER="${NEXUS_WEB_RESOLVER:-}"
if [ -z "$RESOLVER" ]; then
    RESOLVER="$(awk '$1 == "nameserver" && $2 !~ /:/ { print $2; exit }' /etc/resolv.conf 2>/dev/null || true)"
fi
matches "$RESOLVER" '^[0-9]{1,3}(\.[0-9]{1,3}){3}(:[0-9]{1,5})?$' || fail "no IPv4 DNS resolver found in /etc/resolv.conf; set NEXUS_WEB_RESOLVER to one (Docker's is 127.0.0.11)"

HSTS_MAX_AGE="${NEXUS_WEB_HSTS_MAX_AGE:-}"
HTTPS_PORT="${NEXUS_WEB_PUBLIC_HTTPS_PORT:-443}"
require_int NEXUS_WEB_PUBLIC_HTTPS_PORT "$HTTPS_PORT" 1 65535
CERT="${NEXUS_WEB_TLS_CERT:-/run/nexus/tls/tls.crt}"
KEY="${NEXUS_WEB_TLS_KEY:-/run/nexus/tls/tls.key}"
TRUSTED="${NEXUS_WEB_TRUSTED_PROXIES:-}"

# ------------------------------------------------------------------------------ per mode
case "$MODE" in
    terminate)
        [ -r "$CERT" ] || fail "NEXUS_WEB_TLS_MODE=terminate needs a readable certificate at $CERT (NEXUS_WEB_TLS_CERT); user $(id -u) must be able to read it"
        [ -r "$KEY" ] || fail "NEXUS_WEB_TLS_MODE=terminate needs a readable private key at $KEY (NEXUS_WEB_TLS_KEY); user $(id -u) must be able to read it"
        [ -z "$TRUSTED" ] || fail "NEXUS_WEB_TRUSTED_PROXIES is only for NEXUS_WEB_TLS_MODE=proxy: in 'terminate' mode this server is the edge and trusts no forwarded address"
        PROTO=https
        HSTS_MAX_AGE="${HSTS_MAX_AGE:-31536000}"
        ;;
    proxy)
        [ -n "$TRUSTED" ] || fail "NEXUS_WEB_TLS_MODE=proxy needs NEXUS_WEB_TRUSTED_PROXIES: the comma-separated addresses or CIDR ranges of the TLS proxy, the only sources whose X-Forwarded-For is believed"
        matches "$TRUSTED" '^[0-9A-Fa-f:./]+(,[0-9A-Fa-f:./]+)*$' || fail "NEXUS_WEB_TRUSTED_PROXIES must be comma-separated IP addresses or CIDR ranges, got '$TRUSTED'"
        case ",$TRUSTED," in
            *,0.0.0.0/0,* | *,::/0,*) fail "NEXUS_WEB_TRUSTED_PROXIES must not trust every address" ;;
        esac
        PROTO=https
        HSTS_MAX_AGE="${HSTS_MAX_AGE:-31536000}"
        ;;
    off)
        [ -z "$TRUSTED" ] || fail "NEXUS_WEB_TRUSTED_PROXIES is only for NEXUS_WEB_TLS_MODE=proxy"
        if [ -n "$HSTS_MAX_AGE" ] && [ "$HSTS_MAX_AGE" != "0" ]; then
            fail "NEXUS_WEB_HSTS_MAX_AGE can't be set with NEXUS_WEB_TLS_MODE=off: HSTS over plain HTTP is ignored by browsers and would only claim protection that isn't there"
        fi
        PROTO=http
        HSTS_MAX_AGE=0
        log "WARNING: NEXUS_WEB_TLS_MODE=off serves plain HTTP. Local evaluation only: the API refuses this mode in staging and production (NEXUS_AUTH_COOKIE_SECURE)."
        ;;
    *)
        fail "NEXUS_WEB_TLS_MODE must be 'terminate', 'proxy' or 'off', got '$MODE'"
        ;;
esac
require_int NEXUS_WEB_HSTS_MAX_AGE "$HSTS_MAX_AGE" 0 63072000

# ------------------------------------------------------------------------------ render
rm -rf "$OUT"
mkdir -p "$OUT/inc"

export NEXUS_WEB_RESOLVER="$RESOLVER" NEXUS_WEB_API_UPSTREAM="$UPSTREAM" \
    NEXUS_WEB_MAX_UPLOAD_BYTES="$MAX_UPLOAD" NEXUS_WEB_API_READ_TIMEOUT_SECONDS="$READ_TIMEOUT" \
    NEXUS_WEB_FORWARDED_PROTO="$PROTO" NEXUS_WEB_SERVER_NAME="$NAME" \
    NEXUS_WEB_TLS_CERT="$CERT" NEXUS_WEB_TLS_KEY="$KEY"
if [ "$HTTPS_PORT" = "443" ]; then
    export NEXUS_WEB_REDIRECT_PORT=""
else
    export NEXUS_WEB_REDIRECT_PORT=":$HTTPS_PORT"
fi

VARS='${NEXUS_WEB_RESOLVER} ${NEXUS_WEB_API_UPSTREAM} ${NEXUS_WEB_MAX_UPLOAD_BYTES} ${NEXUS_WEB_API_READ_TIMEOUT_SECONDS} ${NEXUS_WEB_FORWARDED_PROTO} ${NEXUS_WEB_SERVER_NAME} ${NEXUS_WEB_TLS_CERT} ${NEXUS_WEB_TLS_KEY} ${NEXUS_WEB_REDIRECT_PORT}'
render() {
    # render <template> <output>: only the variables listed above are substituted, so nginx's
    # own $variables pass through untouched.
    envsubst "$VARS" <"$TEMPLATES/$1" >"$2"
}

# Security headers. HSTS exists only when the public site really is HTTPS.
render headers-common.inc.template "$OUT/inc/headers-common.inc"
if [ "$HSTS_MAX_AGE" -gt 0 ]; then
    echo "add_header Strict-Transport-Security \"max-age=$HSTS_MAX_AGE\" always;" >>"$OUT/inc/headers-common.inc"
fi
{
    cat "$OUT/inc/headers-common.inc"
    cat "$TEMPLATES/csp-app.inc"
} >"$OUT/inc/headers-app.inc"
{
    cat "$OUT/inc/headers-common.inc"
    cat "$TEMPLATES/csp-html.inc"
} >"$OUT/inc/headers-html.inc"
{
    cat "$OUT/inc/headers-common.inc"
    cat "$TEMPLATES/csp-api.inc"
} >"$OUT/inc/headers-api.inc"

render proxy.inc.template "$OUT/inc/proxy.inc"
render locations.inc.template "$OUT/inc/locations.inc"

# In 'proxy' mode the client address comes from the trusted proxy's X-Forwarded-For.
: >"$OUT/inc/realip.inc"
if [ "$MODE" = "proxy" ]; then
    for source in $(printf '%s' "$TRUSTED" | tr ',' ' '); do
        echo "set_real_ip_from $source;" >>"$OUT/inc/realip.inc"
    done
    {
        echo "real_ip_header X-Forwarded-For;"
        echo "real_ip_recursive on;"
    } >>"$OUT/inc/realip.inc"
fi

if [ "$MODE" = "terminate" ]; then
    render site-tls.conf.template "$OUT/site.conf"
else
    render site-plain.conf.template "$OUT/site.conf"
fi

nginx -t -q || fail "the rendered nginx configuration is invalid (see the message above)"

if [ "$HSTS_MAX_AGE" -gt 0 ]; then hsts="max-age=$HSTS_MAX_AGE"; else hsts="off"; fi
log "starting: tls_mode=$MODE server_name=$NAME api=$UPSTREAM hsts=$hsts max_upload_bytes=$MAX_UPLOAD api_read_timeout_s=$READ_TIMEOUT"
exec nginx -g 'daemon off;'
