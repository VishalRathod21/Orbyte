#!/bin/sh
# Runs once, on first initialization of an empty data volume (docker-entrypoint-initdb.d).
# Re-run later (idempotent) with:  docker compose ... exec postgres /docker-entrypoint-initdb.d/10-nexus-bootstrap.sh
# Passwords are passed via PGOPTIONS session settings so they never appear in the SQL file
# or in process arguments. Note: passwords must not contain spaces or backslashes.

: "${NEXUS_DB_OWNER_PASSWORD:?NEXUS_DB_OWNER_PASSWORD must be set}"
: "${NEXUS_DB_APP_PASSWORD:?NEXUS_DB_APP_PASSWORD must be set}"

# Milestone 4.1: the retention worker's role password, when provided (optional).
PURGE_OPTION=""
if [ -n "${NEXUS_DB_PURGE_PASSWORD:-}" ]; then
    PURGE_OPTION="-c nexus.purge_password=${NEXUS_DB_PURGE_PASSWORD}"
fi

PGOPTIONS="-c nexus.owner_password=${NEXUS_DB_OWNER_PASSWORD} -c nexus.app_password=${NEXUS_DB_APP_PASSWORD} ${PURGE_OPTION}" \
    psql -v ON_ERROR_STOP=1 \
        --username "${POSTGRES_USER:-postgres}" \
        --dbname "${POSTGRES_DB:-nexus}" \
        -f /nexus/bootstrap.sql
