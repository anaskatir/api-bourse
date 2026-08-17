#!/usr/bin/env bash
# Sauvegarde quotidienne de la base SQLite (cron recommandé).
set -euo pipefail

APP_DIR="${CASA_BOURSE_APP_DIR:-/home/casabourse/casa-bourse-api}"
DB_PATH="${CASA_BOURSE_DB_PATH:-$APP_DIR/data/cote.db}"
BACKUP_DIR="${CASA_BOURSE_BACKUP_DIR:-$APP_DIR/backups}"
RETAIN_DAYS="${CASA_BOURSE_BACKUP_RETAIN_DAYS:-14}"

mkdir -p "$BACKUP_DIR"

if [[ ! -f "$DB_PATH" ]]; then
  echo "Base introuvable: $DB_PATH" >&2
  exit 1
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
DEST="$BACKUP_DIR/cote-${STAMP}.db"

cp "$DB_PATH" "$DEST"
echo "Backup créé: $DEST"

find "$BACKUP_DIR" -name 'cote-*.db' -type f -mtime +"$RETAIN_DAYS" -delete
