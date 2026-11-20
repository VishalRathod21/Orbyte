#!/bin/sh
# One-off job: create the application bucket if it does not exist (idempotent).
set -eu
: "${NEXUS_S3_BUCKET:?NEXUS_S3_BUCKET must be set}"
MASTER="${SEAWEEDFS_MASTER:-seaweedfs:9333}"

bucket_exists() {
    echo "s3.bucket.list" | weed shell -master="$MASTER" 2>/dev/null \
        | awk '{print $1}' | grep -qx "$NEXUS_S3_BUCKET"
}

if bucket_exists; then
    echo "bucket '$NEXUS_S3_BUCKET' already exists"
else
    echo "s3.bucket.create -name $NEXUS_S3_BUCKET" | weed shell -master="$MASTER"
fi

bucket_exists || { echo "failed to create bucket '$NEXUS_S3_BUCKET'" >&2; exit 1; }
echo "bucket '$NEXUS_S3_BUCKET' ready"
