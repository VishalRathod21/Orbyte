#!/bin/sh
# SeaweedFS (local S3-compatible object store; replaces MinIO, see ADR-0007).
# Generates the S3 identity config from environment variables at startup so no credentials are
# committed. Two identities:
#   admin      full access (used only by the bucket-init job)
#   nexus-app  Read/Write/List/Tagging scoped to the application bucket only
# Keys must be JSON-safe (letters, digits, '-', '_').
set -eu

: "${S3_ADMIN_ACCESS_KEY:?S3_ADMIN_ACCESS_KEY must be set}"
: "${S3_ADMIN_SECRET_KEY:?S3_ADMIN_SECRET_KEY must be set}"
: "${S3_APP_ACCESS_KEY:?S3_APP_ACCESS_KEY must be set}"
: "${S3_APP_SECRET_KEY:?S3_APP_SECRET_KEY must be set}"
: "${NEXUS_S3_BUCKET:?NEXUS_S3_BUCKET must be set}"

umask 077
cat > /tmp/s3.json <<EOF
{
  "identities": [
    {
      "name": "admin",
      "credentials": [{"accessKey": "${S3_ADMIN_ACCESS_KEY}", "secretKey": "${S3_ADMIN_SECRET_KEY}"}],
      "actions": ["Admin", "Read", "Write", "List", "Tagging"]
    },
    {
      "name": "nexus-app",
      "credentials": [{"accessKey": "${S3_APP_ACCESS_KEY}", "secretKey": "${S3_APP_SECRET_KEY}"}],
      "actions": [
        "Read:${NEXUS_S3_BUCKET}", "Write:${NEXUS_S3_BUCKET}",
        "List:${NEXUS_S3_BUCKET}", "Tagging:${NEXUS_S3_BUCKET}"
      ]
    }
  ]
}
EOF

exec weed server \
    -dir=/data \
    -s3 -s3.port=8333 -s3.config=/tmp/s3.json \
    -master.volumeSizeLimitMB=1024 \
    -volume.max=0
