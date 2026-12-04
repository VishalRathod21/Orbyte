#!/bin/sh
# Install the daily Nexus backup on a Linux host (Milestone 4.1 closure, decision A.10).
#
#   sudo deploy/backup/install-schedule.sh /var/backups/nexus [systemd|cron]
#
# Runs every day at 02:00 (host time): a verified `pg_dump` (nexus_backup.py create), then the
# 30-day prune, which never deletes the last verified backup. The compose command is the
# production one; run this from the repository checkout used for deployment. Re-running replaces
# the schedule (idempotent). Remove: `systemctl disable --now nexus-backup.timer` or delete
# /etc/cron.d/nexus-backup.
set -eu

DIR="${1:?usage: install-schedule.sh <backup directory> [systemd|cron]}"
MODE="${2:-systemd}"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$(command -v python3)"
COMPOSE="docker compose -f $REPO/deploy/compose/docker-compose.prod.yml --env-file $REPO/.env --env-file $REPO/deploy/compose/prod.env"
JOB="$PY $REPO/deploy/backup/nexus_backup.py create --dir $DIR -- $COMPOSE && $PY $REPO/deploy/backup/nexus_backup.py prune --dir $DIR"

install -d -m 0700 "$DIR"

if [ "$MODE" = "systemd" ]; then
    cat > /etc/systemd/system/nexus-backup.service <<EOF
[Unit]
Description=Nexus PostgreSQL backup (verified dump + 30-day prune)
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
WorkingDirectory=$REPO
ExecStart=/bin/sh -c '$JOB'
EOF
    cat > /etc/systemd/system/nexus-backup.timer <<EOF
[Unit]
Description=Daily Nexus backup

[Timer]
OnCalendar=*-*-* 02:00:00
Persistent=true
RandomizedDelaySec=300

[Install]
WantedBy=timers.target
EOF
    systemctl daemon-reload
    systemctl enable --now nexus-backup.timer
    systemctl list-timers nexus-backup.timer --no-pager
elif [ "$MODE" = "cron" ]; then
    printf '0 2 * * * root cd %s && %s >> %s/backup.log 2>&1\n' "$REPO" "$JOB" "$DIR" > /etc/cron.d/nexus-backup
    chmod 0644 /etc/cron.d/nexus-backup
    cat /etc/cron.d/nexus-backup
else
    echo "mode must be systemd or cron" >&2
    exit 2
fi
echo "installed: daily backup to $DIR (30-day retention). Validate with: $PY $REPO/deploy/backup/nexus_backup.py verify <dump> -- $COMPOSE"
