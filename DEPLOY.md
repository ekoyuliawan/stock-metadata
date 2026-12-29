# Production Deployment Guide — AlmaLinux 10.3 + Nginx + Docker 29 + PostgreSQL 18 + Redis 8 + Taskiq + Shared `tmpfs` Transit

Panduan lengkap men-deploy **AIdoforyou Stock Metadata** dari lingkungan lokal ke server produksi **AlmaLinux 10.3** tanpa membawa `.venv`, cache lokal, database SQLite, maupun dokumen/konfigurasi agen (`.agents/`, `docs/`, `AGENTS.md`, `CLAUDE.md`).

---

## 1. Buat Rilis dan Transfer ke Server

Rilis selalu dibuat dengan `git archive` dari commit di `main`, **tidak pernah dari folder kerja**, supaya isi rilis selalu sama dengan tag-nya. Tag berformat `YYYYMMDD-<commit pendek>`.

Jalankan dari folder repositori di mesin lokal.

PowerShell (Windows):
```powershell
git fetch origin main
$TAG = "$(Get-Date -Format yyyyMMdd)-$(git rev-parse --short origin/main)"
git -c core.autocrlf=false archive --format=tar.gz -o "stock-metadata-$TAG.tar.gz" origin/main -- . ':(exclude)tests' ':(exclude)docs' ':(exclude).agents' ':(exclude).claude' ':(exclude)AGENTS.md' ':(exclude)CLAUDE.md' ':(exclude)styles'
scp "stock-metadata-$TAG.tar.gz" root@YOUR_SERVER_IP:/tmp/
echo $TAG
```

Bash (Linux / macOS):
```bash
git fetch origin main
TAG="$(date +%Y%m%d)-$(git rev-parse --short origin/main)"
git -c core.autocrlf=false archive --format=tar.gz -o "stock-metadata-$TAG.tar.gz" origin/main -- . ':(exclude)tests' ':(exclude)docs' ':(exclude).agents' ':(exclude).claude' ':(exclude)AGENTS.md' ':(exclude)CLAUDE.md' ':(exclude)styles'
scp "stock-metadata-$TAG.tar.gz" root@YOUR_SERVER_IP:/tmp/
echo "$TAG"
```

Di server (ganti `<TAG>` dengan tag di atas):
```bash
mkdir -p /opt/stock-metadata
cd /opt/stock-metadata
# Buang kode lama dulu, supaya file yang sudah dihapus tidak ikut masuk ke image baru.
rm -rf app alembic
tar -xzf /tmp/stock-metadata-<TAG>.tar.gz
rm -f /tmp/stock-metadata-<TAG>.tar.gz
```

---

## 2. Konfigurasi `.env` Produksi & Local Ephemeral Transit (`tmpfs`)

1. Buat `.env` dari template dan generate secret unik:
```bash
cd /opt/stock-metadata
cp .env.example .env
chmod 600 .env
openssl rand -hex 32   # pakai output 1 untuk SECRET_KEY
openssl rand -hex 32   # pakai output 2 (BERBEDA!) untuk ENCRYPTION_KEY
openssl rand -hex 24   # pakai untuk POSTGRES_PASSWORD & REDIS_PASSWORD
```

2. Pastikan nilai penting di `.env` produksi:
```dotenv
APP_ENV=production
# Versi rilis dari bagian 1, format YYYYMMDD-<commit pendek>. Wajib diisi.
IMAGE_TAG=<TAG>
APP_URL=https://metadata.aidoforyou.com
LOG_LEVEL=INFO
SEED_ON_STARTUP=true

SECRET_KEY=<64-char-hex-1>
ENCRYPTION_KEY=<64-char-hex-2-distinct>
COOKIE_SECURE=true
CORS_ORIGINS=https://metadata.aidoforyou.com
TRUSTED_PROXY_IPS=127.0.0.1

POSTGRES_USER=metadata
POSTGRES_PASSWORD=<strong-pg-pass>
POSTGRES_DB=metadata
REDIS_PASSWORD=<strong-redis-pass>

TASK_QUEUE_BACKEND=taskiq
STORAGE_BACKEND=local
TRANSIT_STORAGE_DIR=/var/tmp/stock-metadata-transit

# Alarm (misalnya worker berhenti) dikirim ke email semua Admin aktif: pakai kotak surat yang dibaca.
BOOTSTRAP_ADMIN_EMAIL=admin@aidoforyou.com
BOOTSTRAP_ADMIN_USERNAME=admin
BOOTSTRAP_ADMIN_PASSWORD=<strong-initial-admin-password>

ALLOW_PRIVATE_BYOK_URLS=false

SMTP_HOST=<host SMTP penyedia email>
SMTP_PORT=587
SMTP_USER=<user SMTP>
SMTP_PASSWORD=<password SMTP>
SMTP_FROM=no-reply@aidoforyou.com
```

3. **Siapkan akun SMTP sebelum situs dibuka untuk umum.** Reset password hanya lewat email: tanpa `SMTP_HOST`, halaman *Forgot password* meminta pengguna menghubungi Admin.
   - Port `465` memakai TLS sejak awal; port lain (misalnya `587`) wajib mendukung STARTTLS. Sertifikat server email diperiksa, dan kalau TLS gagal, email tidak dikirim.
   - Sesudah stack berjalan, minta reset password untuk akun sendiri dan pastikan emailnya sampai. Kegagalan kirim tercatat di Admin › Logs (kategori `auth`).

4. **Siapkan kunci Turnstile sebelum situs dibuka untuk umum.** Di Production Mode, pendaftaran tertutup sampai Turnstile aktif dan kedua kuncinya terisi. Login tetap bisa dipakai.
   - Buat widget Turnstile untuk domain situs di dashboard Cloudflare.
   - Sesudah stack berjalan, login sebagai Admin, buka Settings › Sign-in, bagian Bot protection, isi Site Key dan Secret Key, aktifkan, lalu simpan.
   - Biarkan `ALLOW_REGISTRATION_WITHOUT_TURNSTILE` tidak diisi atau `false`. Nilai `true` hanya untuk pemeriksaan otomatis tanpa kunci.

5. **Penuhi janji halaman `/privacy` dan `/terms` sebelum situs dibuka untuk umum.**
   - API key Gemini platform harus memakai **kuota berbayar**. Halaman privasi menyatakan Google tidak memakai kiriman lewat model platform untuk memperbaiki produknya, dan itu hanya berlaku di kuota berbayar.
   - `admin@aidoforyou.com` harus kotak surat yang benar-benar dibaca. Permintaan akses, koreksi, dan hapus akun masuk ke sana dan dikerjakan dalam 3 hari.
   - Pasang cadangan tiap malam (bagian 5), karena halaman privasi menyebut cadangan disimpan 14 hari.

6. **Taruh prompt asli di `private/prompts.json` sebelum stack pertama kali dinyalakan.** Repository ini publik dan hanya memuat prompt umum.
   - File ini tidak ada di Git atau di image, jadi kirim terpisah (misalnya `scp`) ke `/opt/stock-metadata/private/prompts.json`, lalu `chmod 644` supaya container bisa membacanya. Formatnya di `private/README.md`.
   - Sesudah menyala, log `stock-metadata-web` tidak boleh memuat `private_prompts_file_missing`. Kalau filenya baru ditaruh belakangan, nyalakan ulang `stock-metadata-web`: prompt umum yang belum diubah diganti dengan isi file.
   - Sesudah itu prompt diubah di Admin › Settings › Prompts, dan ikut dalam cadangan database. Simpan `private/` saat memasang rilis baru.

7. **Login Google (opsional).** Tombol "Continue with Google" baru muncul setelah Client ID dan Client secret diisi di Admin. Selama belum, akun baru tidak mendapat Credits trial, karena bawaannya trial hanya untuk pendaftar Google (bisa diubah di Admin › Settings › Prices and trial).
   - Buka [Google Auth Platform](https://console.developers.google.com/auth/clients) di Google Cloud, buat project, lalu tekan **Get started**: isi nama aplikasi dan email dukungan, pilih Audience **External**.
   - Di **Branding**, isi Authorized domain `aidoforyou.com`, link privasi `https://metadata.aidoforyou.com/privacy`, dan link ketentuan `https://metadata.aidoforyou.com/terms`.
   - Di **Clients**, tekan **Create client**, pilih **Web application**, lalu isi **Authorized redirect URIs**: `https://metadata.aidoforyou.com/auth/google/callback` dan, untuk mencoba di laptop, `http://localhost:8000/auth/google/callback`. Alamat persisnya juga tertulis di Admin.
   - Salin Client ID dan Client secret saat itu juga: secret hanya ditampilkan sekali. Jangan menaruhnya di GitHub atau di `.env`.
   - Di **Audience**, tekan **Publish app** supaya statusnya **In production**. Aplikasi ini hanya meminta `openid` dan `email`, jadi tidak perlu daftar test user dan tidak kena batas 100 pengguna.
   - Login sebagai Admin, buka Settings › Sign-in, bagian Google sign-in, isi kedua kunci, aktifkan, lalu simpan. `APP_URL` di `.env` harus sama dengan alamat situs, karena redirect URI dibuat dari situ.
   - Nama dan logo aplikasi baru tampil di layar Google setelah verifikasi brand, yang meminta halaman depan publik. Saat ini `/` langsung ke halaman masuk, jadi yang tampil hanya nama domain.

> **Catatan Shared `tmpfs` Ephemeral Transit:**
> - Tidak ada bucket S3/R2 pihak ketiga: `stock-metadata-web`, `worker`, dan `scheduler` berbagi volume RAM `transit_media` (`tmpfs` `256m,mode=1777`) di `/var/tmp/stock-metadata-transit`.
> - Hanya temporary preview terkompresi (<= 5 MB default, batas keras 10 MB) yang dikirim ke server; preview milik Item yang gagal otomatis kadaluarsa dalam 30 menit (`1800s`) dan dibersihkan cron GC.

---

## 3. Build & Jalankan Stack Docker (`docker-compose.prod.yml`)

```bash
cd /opt/stock-metadata
docker compose -f docker-compose.prod.yml build migrate
docker compose -f docker-compose.prod.yml up -d
```
`build migrate` membuat image `stock-metadata:<IMAGE_TAG>` yang dipakai keempat layanan. Tanpa `IMAGE_TAG` di `.env`, Compose menolak berjalan.

Verifikasi seluruh container dan healthcheck:
```bash
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml logs -n 40 migrate stock-metadata-web worker scheduler
curl -fsS http://127.0.0.1:8000/healthz
curl -fsS http://127.0.0.1:8000/readyz
```
`stock-metadata-web` harus tampil `healthy`. `worker` dan `scheduler` tidak punya healthcheck (keduanya tidak melayani HTTP), jadi cukup tampil `Up`; periksa log-nya bila ragu.

Target output `/readyz`: `{"status":"ready","db":true,"storage":true,"redis":true,"worker":true}`.

`"worker":false` (HTTP 503) berarti worker tidak menyelesaikan satu pun tugas terjadwal selama 12 menit: worker atau scheduler berhenti, macet, atau seluruh 50 tempat tugas worker terpakai selama itu. Periksa dengan:
```bash
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml logs -n 100 worker scheduler
```
- Sekitar satu menit kemudian web menulis satu baris di Admin › Logs (kategori `system`) dan, kalau SMTP terisi, mengirim email ke semua Admin aktif. Satu gangguan hanya satu alarm; saat worker kembali hanya ada satu baris log lagi.
- Tidak ada alarm dalam 12 menit pertama sejak web menyala, supaya deploy atau restore tidak memicunya.
- Tidak ada yang di-restart otomatis, dan Batch tetap bisa dikirim. Healthcheck Docker memakai `/healthz`, jadi status container tidak berubah. Pemantau uptime dari luar cukup memantau `/readyz`.
- Batasan: worker yang menyala lalu mati berulang kali dalam selang kurang dari 12 menit masih dianggap hidup.

> Setelah login Admin pertama kali dan mengganti/memverifikasi akun admin, Anda bisa mengubah `BOOTSTRAP_ADMIN_PASSWORD=` (kosong) atau membiarkan idempotent, serta menjaga `SEED_ON_STARTUP=true` hanya jika ingin sinkronisasi plan/preset awal otomatis.

---

## 4. Konfigurasi Nginx + SELinux + TLS (AlmaLinux 10.3)

> **Peringatan:** langkah di bagian ini hanya untuk server yang port 80 dan 443-nya belum dipakai apa pun. Di server yang sudah punya reverse proxy untuk situs lain, **jangan** memasang Nginx kedua atau menjalankan `certbot --nginx`, karena bisa merusak situs tersebut. Panduan untuk memakai proxy bersama menyusul di [issue #74](https://github.com/ekoyuliawan/stock-metadata/issues/74).

1. Izinkan Nginx terhubung ke `127.0.0.1:8000` (SELinux) dan buka port HTTP/HTTPS:
```bash
sudo setsebool -P httpd_can_network_connect 1
sudo firewall-cmd --permanent --add-service=http --add-service=https
sudo firewall-cmd --reload
```

2. Buat konfigurasi vhost `/etc/nginx/conf.d/stock-metadata.conf`:
```nginx
server {
    listen 80;
    server_name metadata.aidoforyou.com;

    client_max_body_size 12m;

    # Dedicated Server-Sent Events (SSE) stream block
    location ~ ^/api/v1/batches/[^/]+/events$ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
    }
}
```
Aktifkan Nginx dan TLS Let's Encrypt:
```bash
sudo nginx -t && sudo systemctl enable --now nginx
sudo certbot --nginx -d metadata.aidoforyou.com
```

---

## 5. Update Rilis, Backup & Restore PostgreSQL

### Update Aplikasi (Zero Manual Migration)
1. Backup database dulu dan catat `IMAGE_TAG` yang sedang dipakai serta nama file cadangannya. Keduanya dibutuhkan untuk kembali ke versi lama.
```bash
cd /opt/stock-metadata
bash scripts/backup.sh
```
2. Buat dan transfer rilis baru seperti di bagian 1.
3. Ganti `IMAGE_TAG` di `.env` dengan tag baru **sebelum** build, supaya image lama tidak tertimpa.
4. Build dan jalankan:
```bash
cd /opt/stock-metadata
docker compose -f docker-compose.prod.yml build migrate
docker compose -f docker-compose.prod.yml up -d --remove-orphans
docker compose -f docker-compose.prod.yml logs -n 30 migrate stock-metadata-web worker scheduler
```
Service `migrate` akan otomatis menjalankan `alembic upgrade head` terlebih dahulu sebelum `stock-metadata-web`, `worker`, dan `scheduler` restart. `--remove-orphans` membuang container lama bernama `app`, yang masih memegang port 8000 bila server berasal dari versi sebelumnya.

### Kembali ke Versi Sebelumnya
Isi `IMAGE_TAG` di `.env` dengan tag lama, lalu jalankan **tanpa build** (`--no-build` mencegah kode baru dibangun dengan tag lama):
```bash
docker compose -f docker-compose.prod.yml up -d --no-build
```
**Kalau versi yang lebih baru membawa migrasi, cara di atas gagal:** image lama tidak mengenal revisi database yang baru, sehingga `migrate` berhenti dengan error. Dengan `IMAGE_TAG` sudah diisi tag lama, pakai cadangan yang dibuat sebelum update (lihat *Restore* di bawah). Data yang masuk setelah cadangan itu tidak ikut, tapi database yang baru tetap disimpan.
```bash
bash scripts/restore.sh /var/backups/stock-metadata/metadata_YYYY-MM-DD_HHMMSS.dump --switch
```

### Membersihkan Image Lama
Simpan tiga image terakhir dan hapus yang lebih lama:
```bash
docker images stock-metadata
docker image rm stock-metadata:<TAG-LAMA>
```

### Migrasi Volume PostgreSQL 16 → PostgreSQL 18
Mulai PostgreSQL 18, `PGDATA` berpindah ke `/var/lib/postgresql/18/docker` dengan mount volume Docker pada `/var/lib/postgresql` (bukan `/var/lib/postgresql/data`). Jika meng-upgrade server yang sudah berjalan di PostgreSQL 16:
```bash
# 1. Backup dari container PostgreSQL 16 yang sedang berjalan
docker compose -f docker-compose.prod.yml exec -T postgres \
  pg_dump -U metadata -d metadata -Fc > backup_pg16.dump

# 2. Hentikan stack dan hapus volume PG 16 lama (pastikan backup sudah terverifikasi!)
docker compose -f docker-compose.prod.yml down
docker volume rm "$(basename "$PWD")_pgdata"

# 3. Jalankan PostgreSQL 18 (volume baru termount di /var/lib/postgresql) lalu restore
docker compose -f docker-compose.prod.yml up -d postgres
docker compose -f docker-compose.prod.yml exec -T postgres \
  pg_restore -U metadata -d metadata --clean --if-exists --no-owner < backup_pg16.dump

# 4. Jalankan seluruh layanan (migrate, stock-metadata-web, worker, scheduler)
docker compose -f docker-compose.prod.yml build migrate
docker compose -f docker-compose.prod.yml up -d
```

### Backup & Restore PostgreSQL 18

Jalankan semua perintah dari `/opt/stock-metadata`.

#### Cadangan tiap malam
`scripts/backup.sh` membuat satu file `metadata_<tanggal_jam>.dump` di `/var/backups/stock-metadata` (ganti dengan `BACKUP_DIR`), hanya bisa dibaca pemiliknya. Cadangan yang lebih tua dari 14 hari dihapus, hanya setelah cadangan baru berhasil. Kalau gagal, script keluar dengan error dan tidak menghapus apa pun.

Pasang jadwal cron (jam 02.00 waktu server), lalu coba sekali:
```bash
echo '0 2 * * * root cd /opt/stock-metadata && bash scripts/backup.sh >> /var/log/stock-metadata-backup.log 2>&1' \
  | sudo tee /etc/cron.d/stock-metadata-backup
cd /opt/stock-metadata && sudo bash scripts/backup.sh
```
Belum ada peringatan otomatis kalau cadangan gagal, jadi periksa `/var/log/stock-metadata-backup.log` sesekali. Cadangan masih berada di server yang sama: kalau server atau disknya hilang, cadangannya ikut hilang.

#### Simpan `ENCRYPTION_KEY` di tempat lain
`ENCRYPTION_KEY` **tidak ada di dalam dump**. Tanpa nilai yang sama, API key yang tersimpan di database tidak bisa dibaca. Simpan salinannya di luar server ini, misalnya di password manager. Redis dan file Transit tidak dicadangkan: Item yang terputus dibuat gagal dan Credit-nya dikembalikan.

#### Restore
`scripts/restore.sh` selalu memulihkan ke **database baru yang kosong** di samping database yang dipakai, memeriksanya, lalu menampilkan revisi Alembic serta jumlah pengguna dan Batch.

```bash
# Periksa dulu isi cadangan. Situs tidak disentuh.
bash scripts/restore.sh /var/backups/stock-metadata/metadata_YYYY-MM-DD_HHMMSS.dump

# Pakai cadangan itu untuk situs. Situs mati sebentar.
bash scripts/restore.sh /var/backups/stock-metadata/metadata_YYYY-MM-DD_HHMMSS.dump --switch
```
Dengan `--switch`, web, worker, dan scheduler dihentikan, database yang dipakai diganti namanya menjadi `metadata_before_<waktu>`, database hasil restore mengambil namanya, lalu stack dinyalakan lagi (`migrate` menaikkan skema cadangan lama). Di akhir, script menampilkan perintah untuk **membatalkan penukaran**. Kalau sebelumnya Anda kembali ke versi lama, kembalikan juga `IMAGE_TAG` ke tag baru sebelum membatalkan.

Database `metadata_before_…` dan `metadata_restore_…` tidak dihapus otomatis. Hapus sendiri kalau sudah tidak dibutuhkan, supaya disk tidak penuh:
```bash
docker compose -f docker-compose.prod.yml exec -T postgres psql -U metadata -d postgres -c '\l'
docker compose -f docker-compose.prod.yml exec -T postgres dropdb -U metadata <nama_database>
```

---

## 6. Menghapus Akun Atas Permintaan

Permintaan dikirim ke `admin@aidoforyou.com` dan dikerjakan dalam 3 hari. Pastikan pengirimnya memakai email akun tersebut. Jangan hapus akun Admin.

Jalankan dari `/opt/stock-metadata`:

```bash
EMAIL='orang@example.com'
db() { docker compose -f docker-compose.prod.yml exec -T postgres psql -U metadata -d metadata -v ON_ERROR_STOP=1 -v email="$EMAIL" "$@"; }

# 1. Akunnya benar, dan tidak ada Batch yang berjalan. Catat id-nya.
db <<'SQL'
SELECT id, username, email, role FROM users WHERE lower(email) = lower(:'email');
SELECT b.id, b.status FROM generation_batches b JOIN users u ON u.id = b.user_id
 WHERE lower(u.email) = lower(:'email') AND b.status IN ('pending', 'processing');
SQL

# 2. Kalau query kedua kosong, hapus. Semua data milik akun ikut terhapus (cascade).
db <<'SQL'
DELETE FROM users WHERE lower(email) = lower(:'email');
SQL

# 3. Periksa: semua hitungan harus 0.
ID='<id dari langkah 1>'
db -v id="$ID" <<'SQL'
SELECT 'users' AS tabel, count(*) FROM users WHERE id = :'id'
UNION ALL SELECT 'generation_batches', count(*) FROM generation_batches WHERE user_id = :'id'
UNION ALL SELECT 'generation_items', count(*) FROM generation_items WHERE user_id = :'id'
UNION ALL SELECT 'ephemeral_assets', count(*) FROM ephemeral_assets WHERE user_id = :'id'
UNION ALL SELECT 'credit_transactions', count(*) FROM credit_transactions WHERE user_id = :'id'
UNION ALL SELECT 'context_presets', count(*) FROM context_presets WHERE user_id = :'id'
UNION ALL SELECT 'ai_providers', count(*) FROM ai_providers WHERE owner_user_id = :'id'
UNION ALL SELECT 'subscriptions', count(*) FROM subscriptions WHERE user_id = :'id'
UNION ALL SELECT 'user_sessions', count(*) FROM user_sessions WHERE user_id = :'id'
UNION ALL SELECT 'password_reset_tokens', count(*) FROM password_reset_tokens WHERE user_id = :'id';
SQL
```

4. Balas pengirimnya bahwa datanya sudah dihapus, dan bahwa salinan di cadangan hilang paling lambat setelah 14 hari.

Database `metadata_before_…` dan `metadata_restore_…` sisa restore masih memuat data itu, jadi hapus (lihat *Restore*). Kalau situs dipulihkan dari cadangan yang dibuat sebelum penghapusan, ulangi penghapusan ini.
