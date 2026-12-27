#!/usr/bin/env bash
# Pulihkan cadangan ke database BARU di samping database yang dipakai situs. Jalankan dari folder repositori:
#   bash scripts/restore.sh <file.dump>            pulihkan dan periksa saja
#   bash scripts/restore.sh <file.dump> --switch   pulihkan, lalu tukar dengan database yang dipakai situs
set -euo pipefail

export COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.prod.yml}"
# Layanan yang membuka koneksi ke database. PostgreSQL hanya bisa mengganti nama database yang tidak dipakai.
APP_SERVICES=(stock-metadata-web worker scheduler)

usage() {
  echo "Pemakaian: bash scripts/restore.sh <file.dump> [--switch]" >&2
  exit 2
}

if [[ $# -lt 1 || $# -gt 2 ]]; then usage; fi
dump=$1
switch=false
if [[ $# -eq 2 ]]; then
  [[ $2 == --switch ]] || usage
  switch=true
fi
if [[ ! -f $dump || ! -r $dump ]]; then
  echo "GAGAL: file $dump tidak bisa dibaca." >&2
  exit 1
fi

# Jalankan program PostgreSQL di dalam container, dengan user database milik container itu. Stdin diteruskan.
pg() {
  docker compose exec -T postgres sh -c 'program=$1; shift; exec "$program" -U "$POSTGRES_USER" "$@"' sh "$@"
}

admin_sql() {
  pg psql -d postgres -v ON_ERROR_STOP=1 -qtAc "$1" </dev/null
}

rename_database() {
  admin_sql "ALTER DATABASE \"$1\" RENAME TO \"$2\""
}

settings="$(docker compose exec -T postgres sh -c 'printf "%s|%s" "$POSTGRES_USER" "$POSTGRES_DB"' </dev/null)"
db_user=${settings%%|*}
db=${settings#*|}
# Nomor proses ikut dipakai: dua restore dalam detik yang sama tidak boleh berebut nama.
stamp="$(date +%Y%m%d_%H%M%S)_$$"
new="${db}_restore_${stamp}"
old="${db}_before_${stamp}"
# Perintah untuk disalin Admin.
compose="docker compose -f docker-compose.prod.yml"

drop_hint() {
  echo "$compose exec -T postgres dropdb -U $db_user $1"
}

print_undo() {
  cat <<EOF
Untuk membatalkan penukaran:
  $compose stop ${APP_SERVICES[*]}
  $compose exec -T postgres psql -U $db_user -d postgres -v ON_ERROR_STOP=1 -c 'ALTER DATABASE "$db" RENAME TO "${db}_undone_${stamp}"' -c 'ALTER DATABASE "$old" RENAME TO "$db"'
  $compose up -d --no-build
EOF
}

# Penukaran berhenti di tengah: kembalikan nama database lama dan nyalakan lagi layanan.
undo_swap() {
  local names
  if ! names="$(admin_sql 'SELECT datname FROM pg_database')"; then
    echo "GAGAL menukar database, dan daftar database tidak bisa dibaca. Periksa dulu apakah $db ada" \
      "(database lama mungkin bernama $old), baru nyalakan: $compose start ${APP_SERVICES[*]}"
    return
  fi
  if ! grep -qxF -- "$new" <<<"$names"; then
    echo "GAGAL: database sudah ditukar, tapi layanan belum dinyalakan: $compose up -d --no-build"
    print_undo
    return
  fi
  if grep -qxF -- "$old" <<<"$names" && ! rename_database "$old" "$db"; then
    echo "GAGAL: nama $db belum kembali. Ganti nama database $old menjadi $db, lalu: $compose up -d --no-build"
    return
  fi
  if ! docker compose start "${APP_SERVICES[@]}"; then
    echo "GAGAL: layanan belum menyala. Jalankan: $compose start ${APP_SERVICES[*]}"
  fi
  echo "GAGAL menukar database. $db tetap berisi data sebelumnya; hasil restore tertinggal di $new."
  echo "Hapus hasil restore dengan: $(drop_hint "$new")"
}

stage=""
on_exit() {
  # Jangan sampai pemulihan keadaan terputus oleh sinyal kedua atau terminal yang sudah tertutup.
  trap '' HUP INT TERM PIPE
  set +e
  case $stage in
    restore)
      echo "GAGAL: database $new tertinggal dan belum lengkap. Database $db tidak disentuh."
      echo "Hapus dengan: $(drop_hint "$new")"
      ;;
    swap)
      undo_swap
      ;;
    start)
      echo "GAGAL: database sudah ditukar, tapi stack tidak bisa dinyalakan. Database lama disimpan: $old"
      print_undo
      ;;
  esac
}
trap on_exit EXIT
trap 'exit 1' HUP INT TERM

if ! pg createdb -T template0 "$new" </dev/null; then
  echo "GAGAL: database baru tidak bisa dibuat. Database $db tidak disentuh." >&2
  exit 1
fi
stage=restore
pg pg_restore -d "$new" --no-owner --exit-on-error <"$dump"

summary="$(pg psql -d "$new" -v ON_ERROR_STOP=1 -tAc "SELECT (SELECT version_num FROM alembic_version),
  (SELECT count(*) FROM users), (SELECT count(*) FROM generation_batches)" </dev/null)"
IFS='|' read -r revision users batches <<<"$summary"
if [[ -z $revision ]]; then
  echo "GAGAL: cadangan ini tidak punya revisi Alembic." >&2
  exit 1
fi
echo "Database hasil restore: $new"
echo "Revisi Alembic: $revision"
echo "Pengguna: $users"
echo "Batch: $batches"

if [[ $switch == false ]]; then
  stage=""
  echo "Database $db tidak disentuh. Untuk memakai cadangan ini, jalankan lagi dengan --switch."
  echo "Hapus hasil restore ini dengan: $(drop_hint "$new")"
  exit 0
fi

stage=swap
docker compose stop "${APP_SERVICES[@]}"
rename_database "$db" "$old"
rename_database "$new" "$db"
stage=start
# Tanpa build: image lama tidak boleh tertimpa kode yang sekarang. `migrate` menaikkan skema cadangan lama.
docker compose up -d --no-build
stage=""

echo "Selesai. $db sekarang berisi cadangan, dan database lama disimpan: $old"
echo "Periksa: curl -fsS http://127.0.0.1:8000/readyz"
echo "Kalau sudah yakin, hapus database lama dengan: $(drop_hint "$old")"
print_undo
