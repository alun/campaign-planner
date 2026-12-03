# Образ прототипа: Python + Playwright с одним Chromium, без кода основного сервиса
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
WORKDIR /srv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen
# Только полный Chromium (channel=chromium) и системные библиотеки для него
RUN .venv/bin/playwright install --with-deps --no-shell chromium && rm -rf /var/lib/apt/lists/*
COPY server.py login.html ./
RUN useradd -u 10001 -m app && mkdir -p /data/sessions && chown app /data/sessions
USER app
ENV POC_SESSION_DIR=/data/sessions
EXPOSE 8000
CMD [".venv/bin/uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
