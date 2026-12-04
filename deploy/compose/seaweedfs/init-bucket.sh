#!/bin/sh
# One-off job: create the application bucket and, when NEXUS_RETENTION_LEDGER_BUCKET is set
# (local development only; Milestone 4.1), the deletion-ledger bucket, if they do not exist
# (idempotent). Production keeps the ledger on a separate storage service.
set -eu
: "${NEXUS_S3_BUCKET:?NEXUS_S3_BUCKET must be set}"
MASTER="${SEAWEEDFS_MASTER:-seaweedfs:9333}"

bucket_exists() {
    echo "s3.bucket.list" | weed shell -master="$MASTER" 2>/dev/null \
        | awk '{print $1}' | grep -qx "$1"
}

for bucket in "$NEXUS_S3_BUCKET" ${NEXUS_RETENTION_LEDGER_BUCKET:-}; do
    if bucket_exists "$bucket"; then
        echo "bucket '$bucket' already exists"
    else
        echo "s3.bucket.create -name $bucket" | weed shell -master="$MASTER"
    fi
    bucket_exists "$bucket" || { echo "failed to create bucket '$bucket'" >&2; exit 1; }
    echo "bucket '$bucket' ready"
done
