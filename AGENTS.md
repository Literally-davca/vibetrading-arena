# VibeTrading Arena

Self-hosted multi-user VPS trading app (Docker Compose) combining a Python FastAPI backend (`backend/`), React/Vite/TypeScript frontend (`frontend/`), deterministic market ingestion (`yfinance` + RSS), Trading 212 guard proxy (`t212_guard`), and nightly evaluator. Architecture details live in `PLAN.md`.

## Commands
- Backend tests: `cd backend && pytest`
- Frontend typecheck & build: `cd frontend && npm run build`
- Frontend dev server: `cd frontend && npm run dev`
- Full stack (Docker): `docker compose up --build`

## Guardrails
- Never commit `.env`, `APP_SECRET`, `ENCRYPTION_KEY`, or broker API keys.
- Never weaken `t212_guard` safety checks, position/risk limits, or Paper vs. Live isolation.
- Keep `backend/` compatible with Python >= 3.11; note `pexpect` is Linux/macOS only (`sys_platform != 'win32'`).
- Check `PLAN.md` before changing trading flows, autopilot logic, or database schema (use Alembic migrations in `backend/`).
