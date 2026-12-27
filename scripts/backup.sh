#!/usr/bin/env bash
# Satu cadangan PostgreSQL. Jalankan dari folder repositori di server: bash scripts/backup.sh
# Folder tujuan: BACKUP_DIR (default /var/backups/stock-metadata).
set -euo pipefail

export COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.prod.yml}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/stock-metadata}"
KEEP_DAYS=14

partial=""
saved=""
finished=false
on_exit() {
  if [[ -n $partial ]]; then rm -f -- "$partial"; fi
  if [[ $finished == true ]]; then return; fi
  if [[ -n $saved ]]; then
    echo "GAGAL: cadangan $saved sudah dibuat, tapi cadangan lama belum selesai dibersihkan." >&2
  else
    echo "GAGAL: cadangan tidak dibuat. Cadangan lama tidak dihapus." >&2
  fi
}
trap on_exit EXIT
trap 'exit 1' HUP INT TERM

# Folder dan file hanya bisa dibaca pemiliknya.
mkdir -p -m 700 -- "$BACKUP_DIR"
umask 077
partial="$(mktemp "$BACKUP_DIR/.metadata.XXXXXX")"

docker compose exec -T postgres sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' </dev/null >"$partial"
docker compose exec -T postgres pg_restore --list <"$partial" >/dev/null

target="$BACKUP_DIR/metadata_$(date +%F_%H%M%S).dump"
mv -- "$partial" "$target"
partial=""
saved="$target"
echo "Cadangan dibuat: $target"

# Hanya file dengan pola nama cadangan ini yang dihapus, dan hanya setelah cadangan baru berhasil.
day='[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
time_of_day='[0-9][0-9][0-9][0-9][0-9][0-9]'
find "$BACKUP_DIR" -maxdepth 1 -type f -name "metadata_${day}_${time_of_day}.dump" \
  -mmin "+$((KEEP_DAYS * 24 * 60))" -printf 'Cadangan lama dihapus: %p\n' -delete
finished=true
