FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=UTC \
    AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 \
    AGY_CLI_DISABLE_AUTO_UPDATE=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Antigravity (agy) CLI for the per-user agent login/headless runs. Installed
# via the official installer; the binary lands in ~/.local/bin/agy and is
# moved onto the system PATH. pipefail + `agy --version` make the build fail
# loudly if the download/install breaks, instead of shipping an image where
# login silently reports "CLI not installed".
RUN bash -o pipefail -c 'curl -fsSL https://antigravity.google/cli/install.sh | bash' \
    && install -m 0755 "$HOME/.local/bin/agy" /usr/local/bin/agy \
    && agy --version

COPY pyproject.toml ./
RUN pip install --no-cache-dir .

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
COPY entrypoint.sh ./entrypoint.sh
RUN chmod +x ./entrypoint.sh && mkdir -p /data/agy /data/backups

EXPOSE 8000

# Single worker is strictly enforced so APScheduler / 0-token SL/TP monitors never duplicate
ENTRYPOINT ["./entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
