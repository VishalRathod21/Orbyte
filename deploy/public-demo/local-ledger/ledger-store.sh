#!/bin/sh
# The LOCAL deletion-ledger store of the Orbyte public demo (README.md in this folder): a second,
# separate SeaweedFS that holds only the ledger bucket, with its own volume and its own identity
# (read, write and list on that one bucket). It keeps the ledger apart from the document store's
# container and volume, but it is on the SAME MACHINE: not an independent failure domain.
set -eu
: "${S3_LEDGER_ACCESS_KEY:?}"
: "${S3_LEDGER_SECRET_KEY:?}"
B="${NEXUS_RETENTION_LEDGER_BUCKET:?}"
rm -f /tmp/ready
umask 077
cat > /tmp/s3.json <<EOF
{"identities": [{"name": "nexus-ledger",
  "credentials": [{"accessKey": "${S3_LEDGER_ACCESS_KEY}", "secretKey": "${S3_LEDGER_SECRET_KEY}"}],
  "actions": ["Read:${B}", "Write:${B}", "List:${B}"]}]}
EOF
weed server -dir=/data -s3 -s3.port=8333 -s3.config=/tmp/s3.json \
    -master.volumeSizeLimitMB=256 -volume.max=0 &
pid=$!
until wget -q -O /dev/null http://127.0.0.1:8333/healthz 2>/dev/null; do sleep 1; done
until echo "s3.bucket.list" | weed shell -master=127.0.0.1:9333 2>/dev/null \
        | awk '{print $1}' | grep -qx "$B"; do
    echo "s3.bucket.create -name $B" | weed shell -master=127.0.0.1:9333 >/dev/null 2>&1 || true
    sleep 1
done
touch /tmp/ready
wait "$pid"
