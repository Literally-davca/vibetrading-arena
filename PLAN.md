# VibeTrading Arena — Architektonický a implementační plán

**VibeTrading Arena** je multi-user self-hosted VPS aplikace (GitHub + Docker Compose), která spojuje řízeného AI agenta (`agy` CLI s fallbackem na `openrouter/free`), deterministický sběr tržních dat (`yfinance` + volitelné RSS), tvrdý ochranný proxy server nad Trading 212 (`t212_guard`) a noční 0-tokenové měření chybovosti doporučení (`evaluator`).

AI nikdy nemá přístup k API klíčům ani neovládá celý účet napřímo — operuje v izolované 30denní „survival“ aréně (výchozí rozpočet 1 000 Kč) výhradně přes zabezpečené MCP nástroje chráněné centrálním Admission Controllerem.

---

## 1. Tech Stack, nasazení & multi-user izolace

### Stack & infrastruktura
- **Backend:** Python 3.12+ (**FastAPI**, async SQLAlchemy / Alembic, APScheduler / interní async worker).
- **Frontend:** **React + Vite + Tailwind CSS** (dark-first trading terminál, responzivní i pro mobil, výchozí jazyk `cs` s připravenou `i18n` strukturou).
- **Databáze:** **PostgreSQL** v `docker-compose.yml` (čisté souběžné zápisy mezi API, schedulerem, MCP serverem a nočním evaluátorem).
- **Kontejnery & čas:** Všechny kontejnery běží s `TZ=UTC` (prevence známé smyčky odhlašování `agy` na headless Linuxu); převod na lokální čas (Praha) řeší UI a scheduler.
- **Persistentní volumes:** PostgreSQL data, `/data/agy/` (izolované profily `~/.gemini` per uživatel), `/data/backups/` (noční `pg_dump`).
- **Observabilita & zálohy:**
  - Endpoint `GET /health` (pro Coolify / Uptime Kuma): kontroluje konektivitu PostgreSQL, stáří posledního úspěšného `yfinance` batche a heartbeat scheduleru.
  - Automatický noční `pg_dump` s rotací do persistentního volume.

### Autentizace & multi-user izolace
- **Přihlášení:** **Authentik OIDC** (Authorization Code Flow s PKCE přímo ve FastAPI backendu — plně přenositelné za Coolify, Traefik i Nginx).
- **Izolace dat & klíčů:**
  - Veškeré arény, peněženky, hlídače, kvóty a logy jsou striktně svázané s `user_id`.
  - Trading 212 API klíče, OpenRouter klíče a notifikační tokeny jsou šifrované v PostgreSQL pomocí `ENCRYPTION_KEY` (Fernet/AES-GCM). Agent k nim nikdy nemá přístup.
- **Izolace `agy` CLI:**
  - Každý uživatel má vlastní izolovaný adresář `HOME=/data/agy/<user_id>` (včetně `.gemini/settings.json`, kde backend natvrdo vynucuje `"useG1Credits": false`).
  - Přihlášení do `agy` probíhá přímo z webového UI přes PTY wrapper (`agy login --no-browser` → OAuth URL do modalu → OAuth kód zpět do `stdin`).
  - **Volitelnost `agy`:** Uživatel může provozovat arénu i čistě na vlastní bezplatný OpenRouter klíč bez připojeného `agy`.
- **Sdílený `yfinance` pool:** Protože aplikace běží z jedné IP adresy VPS, sdílí všichni uživatelé jeden globální `yfinance` batch worker a cache (tickery se slučují napříč uživateli) s globálním VPS stropem i per-user limitem slotů.
- **Notifikace (per uživatel):** In-app notifikace v dashboardu + konfigurovatelný **Discord webhook** a **Telegram bot**.

### Adresářová struktura repozitáře
```text
VibeTrading Arena/
├── PLAN.md
├── docker-compose.yml
├── .env.example              # APP_SECRET, ENCRYPTION_KEY, OIDC_*, POSTGRES_*, T212_ENV
├── backend/
│   ├── Dockerfile
│   ├── pyproject.toml
│   ├── alembic/              # DB migrace
│   └── app/
│       ├── main.py           # FastAPI entrypoint, /health
│       ├── config.py
│       ├── db/               # modely, session, šifrování
│       ├── auth/             # Authentik OIDC + session + šifrované klíče
│       ├── agy_bridge/       # PTY login wrapper, agy usage --json, headless runner
│       ├── llm_router/       # 4 prahy kvót, OpenRouter fallback, hybridní Bull/Bear, Grounding Gate
│       ├── prompts/          # verzované systémové prompty, Day 0 bootstrap, hygiena kontextu
│       ├── rate_limiter/     # token buckety (T212, yfinance, LLM) + Admission Controller
│       ├── market_data/      # globální yfinance batch worker, FX, indikátory, RSS/news sanitizace
│       ├── t212_guard/       # proxy nad T212, multi-currency virtual_ledger, whitelist, idempotence
│       ├── mcp_server/       # scoped MCP endpoint (per-run bearer token)
│       ├── scheduler/        # 0-tokenové hlídače, SL/TP, Split Circuit Breaker, watchdog
│       ├── evaluator/        # noční cron (Triple Barrier, Brier, Alpha, MAE, Grounding) + post-mortem
│       └── notifications/    # in-app, Discord webhook, Telegram bot
└── frontend/
    ├── Dockerfile
    ├── package.json
    └── src/                  # React + Vite + Tailwind (HUD, aréna, logy, grafy, Dry-Run, nastavení)
```

---

## 2. AI Engine (`agy_bridge`), `llm_router` & Prompt architektura

### Hlídání kvót Antigravity (`quota_policies`)
Před každým i po každém běhu volá backend `agy usage --json` (v izolovaném `HOME` daného uživatele) a vynucuje **4 nezávislé prahy**:
1. **5h minimální rezerva pro uživatele (Reserve Floor)** — např. min. 40 % zůstává nedotknutelných.
2. **Týdenní minimální rezerva pro uživatele** — např. min. 30 %.
3. **5h strop bota (Bot Window Cap)** — max. spotřeba bota v aktuálním 5h okně (`remaining_before - remaining_after`).
4. **Týdenní strop bota** — max. celková týdenní spotřeba bota.

### Fallback (`llm_router`) & výpadek obou providerů
- **OpenRouter Free:** Pouze bezúdržbový auto-router **`openrouter/free`** s denním čítačem v DB (limit 50 req/den pro $0 účet) a pevnou rezervou (např. 10 req/den) vyhrazenou jen pro urgentní události.
- **Sjednocené nástroje:** `agy` komunikuje s lokálním MCP serverem přes krátkodobý bearer token svázaný s `(user_id, season_id)`; OpenRouter dostává totožný prompt, čerstvý snapshot a stejné MCP funkce namapované jako OpenAI tool calling. Identitu uživatele a sezóny bere MCP server vždy z tokenu, nikdy z argumentů modelu.
- **Současný výpadek `agy` i OpenRouteru:** Běžné i obchodní úlohy přejdou do stavu **`DEFER`** (odložení do nejbližšího resetu kvóty + notifikace uživateli). **Ochranný Stop-Loss, Take-Profit a Kill-Switch běží deterministicky za 0 tokenů bez LLM.**

### Hybridní oponentura (Bull vs. Bear) & Grounding Gate
- **Hybridní 2-fázový režim:**
  1. **Rutinní check / analýza:** 1 strukturované LLM volání (JSON schéma vynucuje `bull_case`, `bear_case`, `invalidation_reason`, `action`). Pokud je výsledek `HOLD` / pouze úprava hlídačů, běh končí (úspora kvóty).
  2. **Oponentura „Ďáblův advokát“ (Bear):** Pokud agent navrhne otevřít obchod (`BUY`), spustí se samostatné 2. LLM volání se zadáním zpochybnit tezi, ověřit rizika a vydat finální verdikt.
- **Grounding Gate:** Python validátor ověří JSON schéma a shodu cen/indikátorů oproti poslednímu snapshotu (v rámci tolerance např. ±0,5 %).
  - Při 1. selhání provede **1 automatický retry** s konkrétním popisem chyby (první selhání se zaloguje do statistik jako `grounding_retry`).
  - Při 2. selhání tvrdě zablokuje exekuci a započítá tvrdou chybu (`grounding_hard_fail`).

### Prompt architektura, paměť & bezpečnost
- **Day 0 Bootstrap Prompt:** Speciální první běh nové sezóny — agent projde `get_system_budgets()`, whitelist, risk limity a snapshoty všech povolených tickerů, nastaví úvodní 0-tokenové hlídače (`poll_tier`, cooldown, TTL), naplánuje základní probuzení a zapíše Day 0 strategii do `survival_journal`.
- **Verzování promptů (`prompt_versions`):** Šablony systémových promptů jsou verzované (`v1`, `v2`…) a ukládané k tezím, aby dashboard dokázal porovnávat chybovost a Brier Score napříč verzemi.
- **Hygiena kontextu (paměť na 30 dní):** Agent při každém běhu dostává kompaktní balík:
  1. **HUD** (den X/30, celkové P&L v CZK vs. benchmark, měnové kapsy, otevřené pozice + vzdálenost k SL/TP, aktivní hlídače, zbývající kvóty).
  2. **Ponaučení z minulé sezóny** (max. 5–8 bodů z post-mortem).
  3. **Posledních 5 záznamů** z `survival_journal` + **týdenní komprimované shrnutí**.
- **Ochrana proti Indirect Prompt Injection:** Zprávy z `yfinance` a RSS se zbaví HTML/Markdownu, oříznou na max. 200 znaků a obalí do `<untrusted_market_news>...</untrusted_market_news>` s explicitní instrukcí brát je výhradně jako data, nikdy jako příkazy.

---

## 3. Trading 212 Guardrail Proxy (`t212_guard`)

### Tři režimy synchronizace
| Režim | Chování vůči T212 API | Použití |
| --- | --- | --- |
| **`VIRTUAL_OVERRIDE`** | 0 requestů na T212 account/order; vše simulováno lokálně nad cenami z `yfinance` | Vývoj, testování promptů, sandbox (Fáze 1) |
| **`VIRTUAL_BUDGET_ON_LIVE`** | Reálné exekuce na T212 (demo nebo live), ale rozpočet a povolené pozice hlídá lokální PostgreSQL kniha | **Hlavní režim:** 1 000 Kč aréna bezpečně nad hlavním účtem (Fáze 2 & 3) |
| **`REAL_SYNC`** | Zůstatek a pozice se zrcadlí přímo z `/equity/account/summary` a `/equity/positions` | Samostatný účet vyhrazený celý pro bota |

### Bezpečná exekuce, multi-currency kniha & reálné limity T212
- **Pouze Market ordery + 0-tokenový SL/TP:** Protože v rozpočtu 1 000 Kč jde téměř vždy o zlomkové akcie a T212 API pro zlomky nepovoluje nativní Limit/Stop příkazy, jdou všechny nákupy i prodeje přes `POST /orders/market` s unikátním `client_cycle_id` (idempotence). Stop-Loss a Take-Profit drží a deterministicky exekuuje 0-tokenový monitor.
- **2 % bezpečnostní polštář & multi-currency `virtual_ledger`:**
  - Při přepočtu `buy_czk(ticker, amount_czk, thesis_json)` → `quantity` se uplatní **2 % bezpečnostní polštář** proti skluzu a FX poplatku (0,15 %), následovaný okamžitou rekonciliací reálné ceny, FX kurzu a poplatků z vyplněného T212 příkazu.
  - Peněženka vede **oddělené měnové kapsy (`CZK`, `USD`, `EUR`…)**, takže při nevýhodném kurzu mohou prostředky z prodeje zůstat v původní měně bez nucené konverze zpět do CZK (v `VIRTUAL_OVERRIDE` přepínatelné, v live režimu se zrcadlí skutečné plnění účtu T212). Celkové P&L a cíl arény se vždy přepočítávají do CZK.
- **Hard Whitelist & Sell Cap:** Pokus koupit mimo povolený seznam, překročit volnou hotovost, porušit risk limity nebo prodat víc kusů, než má bot v knize (včetně ručně „odblokovaných“ starších kusů uživatele), končí okamžitým `403` bez kontaktu s T212.
- **Nesoulad pozic (`VIRTUAL_BUDGET_ON_LIVE`):** Pokud reálný zůstatek kusů na T212 klesne pod množství v botově knize (např. ruční prodej uživatelem v mobilní appce) → **tvrdý stop bota pouze pro daný ticker + okamžitá notifikace** uživateli k ručnímu srovnání (v režimu Autopilot bot dál bez přerušení obchoduje zbytek whitelistu).
- **Katalog & mapování tickerů:** Uživatel vybírá akcie v UI z cachovaného T212 katalogu (`/equity/metadata/instruments`); backend navrhne odpovídající `yfinance` ticker s možností ruční úpravy a jednoklikového testu ceny.
- **Split Circuit Breaker:** Při nočním cenovém gapu **> 25 %** oproti předchozí zavíračce se automaticky **pozastaví 0-tokenový SL pro daný ticker**, zkontroluje se stock split / změna kusů v T212 a odešle se alert uživateli (prevence panického prodeje při splitu).

---

## 4. Pravidla 30denní arény, Autopilot & risk management

- **Nastavitelná délka sezóny (`duration_days`):** Délku sezóny lze nastavit vždy na jejím začátku (výchozí 30 dní); v režimu Autopilot se dědí do další sezóny (s možností úpravy předem).
- **Režim Autopilot (`autopilot_enabled` — pro Paper i Live):**
  - Přepínač per aréna navržený pro **maximální autonomii bez lidského zásahu** (funguje stejně v `VIRTUAL_OVERRIDE`, na T212 Demo i na Live):
  - **Auto-Bootstrap & nepřetržitý cyklus sezón:** Po spuštění arény (i na začátku každé další sezóny) se automaticky spustí Day 0 Bootstrap Prompt. Na konci 30. dne systém automaticky vygeneruje Season Report (CSV/Markdown), provede **Post-mortem revizi**, uloží ponaučení a **sám nastartuje Sezónu N+1** (přenesením otevřených pozic a měnových kapes; v paper režimu volitelně i auto-reset rozpočtu).
  - **Bezobslužný každodenní provoz:** Automatické přepínání `agy` → `openrouter/free` → `DEFER` → auto-obnovení po resetu kvóty, automatický úklid expirovaných hlídačů, deterministické 0-tokenové SL/TP a 24h watchdog proti „usnutí“ agenta.
  - **Autopilot vs. Kill-Switch:** Při dosažení max drawdownu (-15 %) Kill-Switch zamrazí nové nákupy pro zbytek aktuální sezóny (ochrana kapitálu), ale v režimu Autopilot se po uzavření sezóny automaticky provede post-mortem a otevře nová sezóna bez čekání na kliknutí (s notifikací uživateli).
  - **Nepřekročitelné mantinely i v Autopilotu:** Ani v plném Autopilotu na Live nemůže bot obejít Hard Whitelist, rozpočet 1 000 Kč ve `virtual_ledger`, max drawdown (-15 %), Split Circuit Breaker (>25 % gap) ani ochranu proti nesouladu pozic na konkrétním tickeru.
- **Cíl přežití (parametrizovatelný):** Výchozí = překonat benchmark (S&P 500) nebo dosáhnout čistého zisku po poplatcích alespoň +2 % za 30 dní.
- **Tvrdý Kill-Switch (výchozí -15 % drawdown):** Okamžitě **zmrazí nové nákupy + odešle notifikaci** uživateli; existující pozice si dál drží své SL/TP.
- **Konec 30. dne (bez Autopilota):** Sezóna se uzavře, vygeneruje se závěrečný report a post-mortem, pozice zůstanou zmrazené (uživatel je buď prodá, nebo přenese do další sezóny).
- **Risk & rozložení nebezpečí (parametrizovatelné per sezóna):**
  - Max. % rozpočtu na 1 ticker (nastavitelné, výchozí např. 50 %).
  - Rozložení rizika: max. expozice na sektor / měnu a max. risk na obchod (dle vzdálenosti SL / ATR).
  - Min. velikost obchodu (např. 100 Kč) a denní frekvenční brzda (max. počet obchodů denně).
- **Zprávy pro analýzu:** Vestavěné `yfinance` news per ticker + volitelné RSS feedy (makro/trhy), vše sanitizované.

---

## 5. Tržní data (`yfinance`), rate limity, Admission Controller & MCP

### Polling, cache & ochrana proti výpadkům
- **`poll_tier` intervaly (v obchodních hodinách):** `fast = 60 s`, `normal = 5 min`, `slow = 15 min`. Mimo obchodní hodiny dané burzy (z cachovaného T212 `/equity/metadata/exchanges`) polling automaticky stojí.
- **Denní svíčky & indikátory:** OHLCV pro SMA, RSI, ATR se stahují 1× denně a ukládají do PostgreSQL.
- **Staleness Gate & výpadek `yfinance`:** Data starší než **5 minut** během obchodních hodin tvrdě zablokují exekuci obchodů i Grounding Gate. Při 3 selháních `yfinance` v řadě nastoupí exponenciální backoff + notifikace.

### Admission Controller & probouzení agenta
- **Tvrdé schvalování (80 % strop):** Každý požadavek přes MCP na přidání/úpravu hlídače nebo probuzení nejdřív přepočítá zátěž `yfinance` slotů (globálních i per-user), T212 polling budgetu a denního rozpočtu LLM volání. Při překročení 80 % kapacity vrátí `RATE_LIMIT_BUDGET_EXCEEDED` se seznamem aktuálních slotů.
- **Rytmus probouzení:**
  1. Pevný základní rytmus (např. po otevření US trhu).
  2. Vlastní 0-tokenové cenové hlídače a naplánovaná probuzení agenta (`scheduled_wakeups`).
  3. **Watchdog pojistka:** Pokud nemá agent v obchodní den naplánovanou žádnou akci ani aktivní hlídač déle než 24 h, systém ho automaticky probudí.

### MCP nástroje vystavené agentovi
- `get_system_budgets()`
- `get_market_snapshot(tickers)`
- `upsert_price_monitor(ticker, condition, threshold, poll_tier, cooldown_minutes, expires_in_hours, reason)`
- `schedule_agent_wakeup(run_at_utc, recurrence, priority, context_note)`
- `list_my_monitors()` / `delete_monitor(monitor_id)`
- `buy_czk(ticker, amount_czk, thesis_json)` / `sell_shares(ticker, quantity, reason)`

---

## 6. Noční evaluátor chybovosti (`evaluator`) & Post-mortem

- **Rozsah:** Každý večer po zavření trhu projde 0-tokenový cron **všechny teze** — jak reálně exekuované, tak zamítnuté / neexekuované („paper“), abys viděl skutečnou kvalitu nápadů.
- **Metriky (rozpad podle `provider`, `model_used`, `prompt_version`):**
  1. **Triple Barrier Outcome:** `TP` / `SL` / `TIME_EXPIRED`. Při kolizi SL i TP v téže denní svíčce bez intraday dat vyhrává konzervativně **SL**.
  2. **Brier Score:** Kalibrace deklarované `confidence` vs. realita (`0` / `1`).
  3. **Alpha vs. Benchmark:** Výnos teze minus S&P 500 a Buy & Hold akcie ve stejném okně.
  4. **Max Adverse Excursion (MAE):** Největší průběžný propad proti vstupní ceně.
  5. **Grounding Error Rate:** Odděleně sleduje `grounding_retry` (opraveno na 2. pokus) i `grounding_hard_fail`.
- **Post-mortem revize:** Spustitelná ručně tlačítkem v UI + automaticky na konci 30denní sezóny. Vygenerované ponaučení se uloží do profilu arény pro další sezónu.
- **Export Season Reportu:** Jednoklikový export (kdykoli i automaticky na konci 30. dne) v **CSV** (všechny obchody, FX kurzy, poplatky, realizované P&L) a **Markdown** souhrnu (výsledek vs. benchmark, metriky evaluátoru, post-mortem ponaučení).

---

## 7. Přehled PostgreSQL schématu

- `users` & `encrypted_credentials` — OIDC identita z Authentiku, šifrované klíče (T212, OpenRouter), notifikační kanály (Discord, Telegram).
- `arena_seasons` — sezóny s nastavitelnou délkou (`duration_days`, výchozí 30 dní), režim účtu, přepínač `autopilot_enabled` (včetně auto-rolloveru), cíl, Kill-Switch, risk & diverzifikační limity, stav (`active`, `paused`, `kill_switched`, `completed`), post-mortem ponaučení.
- `whitelist_instruments` — mapování `(t212_ticker, yf_ticker, currency, sector, unlocked_user_shares)` per sezóna.
- `virtual_cash_balances` & `virtual_positions` — multi-currency peněženka (`CZK`, `USD`, `EUR`…) a botem vlastněné kusy.
- `quota_policies` & `quota_usage_log` — 4 prahy `agy` + denní čítač OpenRouter Free + historie spotřeby.
- `prompt_versions` — verzované šablony systémových a bootstrap promptů.
- `monitors` & `scheduled_wakeups` — 0-tokenové hlídače (včetně auto-SL/TP) a naplánovaná probuzení.
- `market_cache` & `exchange_schedules` — sdílené ceny, denní OHLCV, FX kurzy, indikátory, sanitizované zprávy a obchodní hodiny burz.
- `trade_theses` & `thesis_evaluations` — neměnný záznam všech tezí (exekuovaných i paper), Grounding Gate výsledky a noční metriky.
- `survival_journal`, `order_audit_log` & `notifications` — deník agenta (včetně týdenních shrnutí), audit všech pokusů o příkazy (`200`, `403`, `RATE_LIMIT_BUDGET_EXCEEDED`, `SPLIT_BREAKER`) a in-app notifikace.

---

## 8. Dashboard UI (Dark-first trading terminál, `cs` + `i18n`)

- **Arena HUD (hlavní obrazovka):** Zbývající dny, P&L v CZK vs. benchmark, rozpad měnových kapes, otevřené pozice (vzdálenost k SL/TP), stav kvót (`agy` 5h/týden + OpenRouter), přepínač **Autopilot (Paper / Live)**, tlačítko **Emergency Pause** a **Test Run (Dry-Run)**.
- **Hlídače & Plánovač:** Aktivní 0-tokenové hlídače, obsazenost slotů Admission Controlleru, stav burz, nadcházející probuzení.
- **Deník & Audit:** `survival_journal`, raw průběh běhů (včetně Dry-Run inspektora: prompt → JSON → Ďáblův advokát → Grounding Gate), `order_audit_log`.
- **Chybovost & Evaluace:** Grafy Triple Barrier, Brier Score, Alpha, MAE a Grounding Error Rate s filtry podle `provider`, `model_used` a `prompt_version` + tlačítko pro **Post-mortem revizi** a **Export Season Reportu (CSV / Markdown)**.
- **Nastavení & Propojení:** PTY modal *Připojit Antigravity (`agy`)*, šifrované klíče (T212, OpenRouter), správa whitelistu z T212 katalogu + test `yfinance` ceny, konfigurace Discord/Telegram notifikací a správa promptů.

---

## 9. Doporučený rollout (Fáze 1–4)

1. **Fáze 1 — Lokální sandbox (`VIRTUAL_OVERRIDE`):** Docker Compose stack (FastAPI + React + Postgres), Authentik OIDC login, PTY login do `agy`, dvojité kvóty, fallback na `openrouter/free`, globální `yfinance` batch, Admission Controller, Day 0 Bootstrap, Dry-Run & Emergency Pause, noční evaluátor a export Season Reportu (CSV/Markdown).
2. **Fáze 2 — 7denní zátěžový test (`demo.trading212.com` v `VIRTUAL_BUDGET_ON_LIVE`):** Ověření přepočtu CZK → zlomkové `quantity` s 2 % polštářem, multi-currency rekonciliace poplatků, idempotence (`client_cycle_id`), respektování `x-ratelimit-*`, 0-tokenového SL/TP a Split Circuit Breakeru.
3. **Fáze 3 — Ostrá 30denní sezóna (`live.trading212.com` v `VIRTUAL_BUDGET_ON_LIVE`):** Přepnutí `T212_ENV=live`, zamčení whitelistu, spuštění 1 000 Kč arény a průběžné sledování HUD + evaluátoru.
4. **Fáze 4 (později) — Historical Replay / Backtest promptů:** Přehrání historických 30denních svíček z `yfinance` nanečisto pro rychlé otestování nových verzí promptů (s pevným stropem LLM volání).
