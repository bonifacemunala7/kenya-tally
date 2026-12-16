#!/bin/sh
# Run from cron every few minutes on election night, and copy the result OFF the server (another machine or cloud storage).
#   */10 * * * * /srv/kenya-tally/deploy/backup.sh /srv/backups
set -e
OUT="${1:-./backups}"; mkdir -p "$OUT"
docker compose -f "$(dirname "$0")/docker-compose.yml" exec -T tally python manage.py backup /data/backups >/dev/null
docker compose -f "$(dirname "$0")/docker-compose.yml" cp tally:/data/backups/. "$OUT/"
# photos are content-addressed and never change once written, so a plain sync is safe:
docker compose -f "$(dirname "$0")/docker-compose.yml" cp tally:/data/uploads/. "$OUT/uploads/" 2>/dev/null || true
echo "backup copied to $OUT"
