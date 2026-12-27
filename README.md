# AIdoforyou Stock Metadata (SaaS v3)

Standalone, multi-provider, BYOK-capable Python 3.14+ SaaS for generating **Adobe Stock** metadata (title, keywords, category, media type) and exporting submission-ready CSVs.

## Key Capabilities
- **Dedicated Async Worker (`Redis 8` + `Taskiq`)**: Heavy AI calls and batch pacing run outside the FastAPI web process via `RedisStreamBroker` and `TaskiqScheduler`; users can close tabs mid-batch and track live progress via SSE.
- **Zero-Raw Temporary Previews & Ephemeral Local Transit**: Original master files never leave the browser. Browser Web Worker / `<canvas>` converts supported `JPG/PNG/WEBP/SVG` and `MP4/MOV/WEBM` assets locally into compact JPEG temporary previews (<= 5 MB default, <= 10 MB ceiling), uploads in 1 streaming step (`POST /api/v1/assets`) to a shared local `tmpfs` transit volume, and purges immediately on completion (+ 15-minute GC / 30-minute orphan TTL).
- **Multi-Provider & BYOK**: Supports `gemini_native` (with optional Custom Proxy Endpoint), `openai_compatible` (**9Router**, OpenRouter, OpenAI, DeepSeek, GLM, Groq, custom), and `anthropic_native`.
- **Single-Phase Cognitive Pipeline**: Base universal rules + conditional `<module>` routing + mandatory `pre_generation_audit` with `thinking_level=high` default.
- **3-Tier Credits & Same-Tier Auto-Fallback**: `lite` (2 cr), `flash` (5 cr), `pro` (10 cr, disabled on Trial). Trial grants 20 credits / 14 days; BYOK costs 0 platform credits.

## Local Quickstart (SQLite + In-Process Worker)
```bash
python -m pip install --user -r requirements-uv.txt  # uv, once
python -m uv sync --locked --extra dev               # creates .venv with the versions in uv.lock
# Windows: .venv\Scripts\activate   |   Linux/macOS: source .venv/bin/activate
copy .env.example .env  # set BOOTSTRAP_ADMIN_PASSWORD
alembic upgrade head
uvicorn app.main:app --reload
```

## Production Launch (Docker Compose: FastAPI + Taskiq Worker/Scheduler + PostgreSQL 18 + Redis 8 + Local Transit)
```bash
cp .env.example .env
# Set strong SECRET_KEY, ENCRYPTION_KEY, and BOOTSTRAP_ADMIN_PASSWORD
docker compose up -d --build
```

Media transit runs inside the shared local `transit_media` volume (`tmpfs` `256m,mode=1777` in `docker-compose.prod.yml`) mounted at `/var/tmp/stock-metadata-transit` across `stock-metadata-web`, `worker`, and `scheduler` — no external S3 or Cloudflare R2 bucket is required.

## 9Router & Self-Hosted Gateways
Users can connect **9Router** (`http://localhost:20128/v1` or public gateway URL) in **API Connections (BYOK)**, test connectivity, auto-discover models, and set a custom Peak RPM. For local self-hosted 9Router behind private IPs, set `ALLOW_PRIVATE_BYOK_URLS=true`.

## Quality & Tests
```bash
python scripts/check.py           # ruff, mypy, JS tests, pytest
python scripts/check.py fast      # the same without pytest
python scripts/check.py postgres  # migrations on a temporary PostgreSQL 18 (needs Docker)
python scripts/check.py server    # Production Mode stack with a fake Provider (needs Docker)
```
