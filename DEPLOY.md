# Production Deployment Guide — AlmaLinux 10.3 + Nginx + Docker 29 + PostgreSQL 18 + Redis 8 + Taskiq + Shared `tmpfs` Transit

Panduan lengkap men-deploy **AIdoforyou Stock Metadata** dari lingkungan lokal ke server produksi **AlmaLinux 10.3** tanpa membawa `.venv`, cache lokal, database SQLite, maupun dokumen/konfigurasi agen (`.agents/`, `docs/`, `AGENTS.md`, `CLAUDE.md`).

---

## 1. Transfer File Bersih ke Server

Jalankan dari mesin lokal (atau pull dari Git) agar hanya file runtime yang terkirim ke `/opt/stock-metadata`. `uv.lock` dan `requirements-uv.txt` wajib ikut, karena image dibangun dari versi yang tercatat di sana:

### Opsi A — `tar` + `scp` (cocok dari Windows PowerShell / macOS / Linux)
Dari folder root repositori (`aidoforyou-stock-metadata-2`):
```bash
tar --exclude='.venv' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='*.egg-info' \
    --exclude='.mypy_cache' \
    --exclude='.pytest_cache' \
    --exclude='.ruff_cache' \
    --exclude='metadata.db*' \
    --exclude='*.db*' \
    --exclude='.env' \
    --exclude='tests' \
    --exclude='.agents' \
    --exclude='docs' \
    --exclude='AGENTS.md' \
    --exclude='CLAUDE.md' \
    --exclude='styles' \
    --exclude='.git' \
    --exclude='stock-metadata-release.tar.gz' \
    -czf stock-metadata-release.tar.gz .

scp stock-metadata-release.tar.gz root@YOUR_SERVER_IP:/tmp/
```
Di server AlmaLinux 10.3:
```bash
mkdir -p /opt/stock-metadata
tar -xzf /tmp/stock-metadata-release.tar.gz -C /opt/stock-metadata
rm -f /tmp/stock-metadata-release.tar.gz
cd /opt/stock-metadata
```

### Opsi B — `rsync` (Linux / macOS / WSL)
```bash
rsync -avz --delete \
  --exclude='.venv/' --exclude='__pycache__/' --exclude='*.pyc' \
  --exclude='*.egg-info/' --exclude='.mypy_cache/' --exclude='.pytest_cache/' \
  --exclude='.ruff_cache/' --exclude='metadata.db*' --exclude='*.db*' --exclude='.env' \
  --exclude='tests/' --exclude='.agents/' --exclude='docs/' \
  --exclude='AGENTS.md' --exclude='CLAUDE.md' --exclude='styles/' \
  --exclude='.git/' --exclude='stock-metadata-release.tar.gz' \
  ./ root@YOUR_SERVER_IP:/opt/stock-metadata/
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
   - Sesudah stack berjalan, login sebagai Admin, buka Settings › Bot Protection, isi Site Key dan Secret Key, aktifkan, lalu simpan.
   - Biarkan `ALLOW_REGISTRATION_WITHOUT_TURNSTILE` tidak diisi atau `false`. Nilai `true` hanya untuk pemeriksaan otomatis tanpa kunci.

> **Catatan Shared `tmpfs` Ephemeral Transit:**
> - Tidak ada bucket S3/R2 pihak ketiga: `app`, `worker`, dan `scheduler` berbagi volume RAM `transit_media` (`tmpfs` `256m,mode=1777`) di `/var/tmp/stock-metadata-transit`.
> - Hanya temporary preview terkompresi (<= 5 MB default, batas keras 10 MB) yang dikirim ke server; preview milik Item yang gagal otomatis kadaluarsa dalam 30 menit (`1800s`) dan dibersihkan cron GC.

---

## 3. Build & Jalankan Stack Docker (`docker-compose.prod.yml`)

```bash
cd /opt/stock-metadata
docker compose -f docker-compose.prod.yml up -d --build
```

Verifikasi seluruh container dan healthcheck:
```bash
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml logs -n 40 migrate app worker scheduler
curl -fsS http://127.0.0.1:8000/healthz
curl -fsS http://127.0.0.1:8000/readyz
```
`app` harus tampil `healthy`. `worker` dan `scheduler` tidak punya healthcheck (keduanya tidak melayani HTTP), jadi cukup tampil `Up`; periksa log-nya bila ragu.

Target output `/readyz`: `{"status":"ready","db":true,"storage":true,"redis":true}`.

> Setelah login Admin pertama kali dan mengganti/memverifikasi akun admin, Anda bisa mengubah `BOOTSTRAP_ADMIN_PASSWORD=` (kosong) atau membiarkan idempotent, serta menjaga `SEED_ON_STARTUP=true` hanya jika ingin sinkronisasi plan/preset awal otomatis.

---

## 4. Konfigurasi Nginx + SELinux + TLS (AlmaLinux 10.3)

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
Setelah mentransfer kode terbaru ke `/opt/stock-metadata`:
```bash
cd /opt/stock-metadata
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml logs -n 30 migrate app worker scheduler
```
Service `migrate` akan otomatis menjalankan `alembic upgrade head` terlebih dahulu sebelum `app`, `worker`, dan `scheduler` restart.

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

# 4. Jalankan seluruh layanan (migrate, app, worker, scheduler)
docker compose -f docker-compose.prod.yml up -d --build
```

### Backup & Restore PostgreSQL 18
```bash
# Backup compressed dump
docker compose -f docker-compose.prod.yml exec -T postgres \
  pg_dump -U metadata -d metadata -Fc > "backup_metadata_$(date +%F_%H%M).dump"

# Restore ke database kosong
docker compose -f docker-compose.prod.yml exec -T postgres \
  pg_restore -U metadata -d metadata --clean --if-exists < backup_metadata_YYYY-MM-DD_HHMM.dump
```
