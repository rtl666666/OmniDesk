#!/bin/sh
set -eu
case "${1:-up}" in
 up|start|deploy) python tools/init_mysql.py && docker compose up -d --build --wait ;;
 stop) docker compose stop ;;
 restart) docker compose restart ;;
 logs) docker compose logs -f ;;
 status) docker compose ps ;;
 backup)
   umask 077
   folder="backups/$(date +%Y%m%d_%H%M%S)"
   mkdir -p "$folder"
   for service in mysql shopdb; do
     docker compose exec -T "$service" sh -ec 'MYSQL_PWD="$MYSQL_PASSWORD" mysqldump --single-transaction --no-tablespaces --set-gtid-purged=OFF -u "$MYSQL_USER" "$MYSQL_DATABASE"' > "$folder/$service.sql"
   done ;;
 *) echo 'up | stop | restart | logs | status | backup' >&2; exit 1 ;;
esac
