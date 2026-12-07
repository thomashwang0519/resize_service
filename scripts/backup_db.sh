#!/usr/bin/env bash
# 영구 테이블(presets, service_settings, daily_stats, schema_migrations) 일일 백업 스크립트
# cron 예시: 0 3 * * * /opt/resize_service/scripts/backup_db.sh

set -euo pipefail

DB_HOST="${DB_HOST:?DB_HOST 환경변수가 필요합니다}"
DB_NAME="${DB_NAME:?DB_NAME 환경변수가 필요합니다}"
DB_PASSWORD="${DB_PASSWORD:?DB_PASSWORD 환경변수가 필요합니다}"

BACKUP_DIR="${BACKUP_DIR:-/var/backups/resize_service}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
STAMP="$(date +%Y%m%d_%H%M%S)"
OUT_FILE="${BACKUP_DIR}/${DB_NAME}_${STAMP}.dump"

mkdir -p "${BACKUP_DIR}"
chmod 700 "${BACKUP_DIR}"

TMP_PGPASS="$(mktemp "${BACKUP_DIR}/.pgpass.XXXXXX")"
chmod 600 "${TMP_PGPASS}"
trap 'rm -f "${TMP_PGPASS}"' EXIT
printf '*:*:*:*:%s\n' "${DB_PASSWORD}" > "${TMP_PGPASS}"

PGSSLMODE="${DB_SSLMODE:-verify-full}" \
PGPASSFILE="${TMP_PGPASS}" \
pg_dump \
  -h "${DB_HOST}" \
  -p "${DB_PORT:-5432}" \
  -U "${DB_USER:-resize_app}" \
  -d "${DB_NAME}" \
  -Fc \
  --exclude-table-data=ephemeral_sessions \
  -f "${OUT_FILE}"

chmod 600 "${OUT_FILE}"
find "${BACKUP_DIR}" -type f -name "${DB_NAME}_*.dump" -mtime "+${RETENTION_DAYS}" -delete
echo "백업 완료: ${OUT_FILE}"
