# VibeTrading Arena

Self-hosted multi-user VPS aplikace (**GitHub + Docker Compose**) spojující řízeného AI agenta (`agy` CLI s fallbackem na `openrouter/free`), deterministický sběr tržních dat (`yfinance` + RSS), tvrdý ochranný proxy server nad Trading 212 (`t212_guard`), režim **Autopilot** (pro Paper i Live) a noční 0-tokenové měření chybovosti doporučení (`evaluator`).

Podrobný architektonický návrh je v [PLAN.md](./PLAN.md).

---

## Rychlé nasazení na VPS (Docker Compose / Coolify)

### 1. Příprava `.env`
Zkopíruj šablonu a doplň vlastní tajné klíče (`.env` nikdy necommituj do Gitu):

```bash
cp .env.example .env
```

Vygeneruj bezpečné `APP_SECRET` a `ENCRYPTION_KEY`:

```bash
python3 -c "import secrets; print('APP_SECRET=' + secrets.token_hex(32))"
python3 -c "from cryptography.fernet import Fernet; print('ENCRYPTION_KEY=' + Fernet.generate_key().decode())"
```

### 2. Nastavení Authentik OIDC (Multi-user)
V Authentiku vytvoř **OAuth2/OpenID Provider** + **Application**:
- **Client type:** Confidential
- **Redirect URI:** `https://arena.tvoje-domena.cz/api/auth/callback`
- **Scopes:** `openid`, `profile`, `email`
- Zkopíruj `OIDC_ISSUER_URL`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` a `FRONTEND_URL` do `.env`.

### 3. Spuštění stacku
```bash
docker compose up -d --build
```

Co se stane automaticky:
- Spustí se `postgres:16-alpine` s `TZ=UTC` a persistentním volume `pg_data`.
- `backend` při startu automaticky provede `alembic upgrade head`, zkontroluje bezpečnostní invarianty (`DEV_AUTH_BYPASS` + `ENCRYPTION_KEY`), získá `pg_advisory_lock` a spustí FastAPI + APScheduler v režimu `--workers 1`.
- `frontend` (Nginx) servíruje dark-first trading terminál a proxyuje `/api/` i WebSocket `/ws/` (s `proxy_read_timeout 3600s`).
- `db-backup` každý den provádí `pg_dump -Fc` do volume `db_backups` s 14denní rotací.
- Healthcheck pro Coolify / Uptime Kuma: `GET /health`.

---

## Lokální vývoj a testy (bez Authentiku)

```powershell
# Backend testy
cd backend
python -m venv .venv
.\.venv\Scripts\pip.exe install -e ".[dev]"
.\.venv\Scripts\pytest.exe -v

# Frontend dev server / build
cd ..\frontend
npm install
npm run build
```

> **Bezpečnostní pojistka:** `DEV_AUTH_BYPASS=true` je tvrdě zablokováno při startu, pokud je `T212_ENV=live` nebo `APP_ENV != development`.

---

## Doporučený 3fázový provoz
1. **Fáze 1 (`T212_ENV=sandbox`, režim `VIRTUAL_OVERRIDE`):** Připoj `agy` přes webový PTY modal (nebo ulož OpenRouter Free klíč), založ sezónu s vlastní délkou (`duration_days`), otestuj **Dry-Run**, **Historical Replay** a **Autopilot**.
2. **Fáze 2 (`T212_ENV=demo`, režim `VIRTUAL_BUDGET_ON_LIVE`):** Ulož Trading 212 Demo API klíč, synchronizuj T212 katalog a otestuj 7 dní reálných zlomkových objednávek, 2 % polštáře a rekonciliace.
3. **Fáze 3 (`T212_ENV=live`, režim `VIRTUAL_BUDGET_ON_LIVE`):** Přepni `T212_ENV=live`, ulož Live API klíč, zamkni whitelist a spusť 1 000 Kč arénu.
