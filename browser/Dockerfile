# Под удалённого браузера (docs/remote-browser.md): Chromium под Playwright, вход в Яндекс по QR, выход, браузерный фолбэк.
# Сборка из корня репозитория: docker build -f browser/Dockerfile .
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
WORKDIR /srv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
COPY browser/pyproject.toml browser/uv.lock ./
RUN uv sync --frozen --no-dev
# Chromium и его системные библиотеки — отдельным слоем: меняется только при обновлении playwright
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends libatomic1 \
    && .venv/bin/playwright install --with-deps --no-shell chromium \
    && rm -rf /var/lib/apt/lists/*
COPY browser/server.py ./
RUN useradd -u 10001 -m browser
USER browser
EXPOSE 8000
# Без журнала запросов: в адресе — ключ пода
CMD [".venv/bin/uvicorn", "server:app", "--no-access-log", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
