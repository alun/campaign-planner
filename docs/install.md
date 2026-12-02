# Установка, обновление, восстановление

## Что нужно заранее
1. **OAuth-приложение Яндекса** с правами Директа, Метрики и Аудиторий, без прав Яндекс ID (`docs/yandex-oauth-app.md`). Redirect URI —
   `https://<ваш домен>/auth/yandex/callback`.
2. **Доступ к API Директа** для этого приложения: заявка в кабинете Директа → Инструменты → API. Без одобрения Яндекс
   возвращает ошибку доступа, подключить кабинет нельзя.
3. **Ключ Yandex Cloud Search API** (Вордстат и поиск): `docs/wordstat-key.md`. Без него подбор запросов не работает.
4. **Ключ языковой модели** (OpenAI или совместимый API, `LLM_BASE_URL`).
5. Сервер с Docker либо кластер Kubernetes, домен с HTTPS.

## Вариант 1: сервер с Docker Compose
```bash
git clone <репозиторий> shoutout && cd shoutout
cp .env.example .env    # заполнить; YANDEX_REDIRECT_URI=https://<домен>/auth/yandex/callback
docker compose up --build -d
```
Приложение слушает порт `PORT` (по умолчанию 18743). HTTPS делает обратный прокси (nginx, Caddy, Traefik) перед ним.
Пароль PostgreSQL в `docker-compose.yml` задан для локального запуска: на сервере замените его в обоих местах.

Сервисы: `db` (PostgreSQL 17), `app` (веб, миграции при старте), `guard` (автопауза раз в час).

## Вариант 2: Kubernetes
Манифесты лежат в `deploy/k8s/`:
- `postgres.yaml` — StatefulSet с томом;
- `app.yaml` — Deployment, Service, Ingress;
- `guard.yaml` — CronJob автопаузы, в 07 минут каждого часа.

`deploy/deploy.sh` собирает образ, создаёт секрет из `.env` и применяет манифесты. Он написан для кластера разработчика: перед
использованием замените контекст (`KUBE_CONTEXT`), реестр образов, домен в `app.yaml` и `guard.yaml`, а также источник `regcred`.

## Без Docker
Python 3.12+ и uv:
```bash
uv sync --no-dev
uv run --env-file .env uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers
```
Автопауза — строка cron с теми же переменными окружения:
```
7 * * * * cd /srv/shoutout && uv run --env-file .env python -m app.guard
```

## Обновление
- Docker: `git pull && docker compose up --build -d`.
- Kubernetes: `./deploy/deploy.sh`.

Миграции (Alembic, `app/migrations/`) применяются при старте приложения. Перед обновлением сделайте резервную копию базы.

## Резервная копия и восстановление
В базе: пользователи, зашифрованные токены, профили, планы, черновики, журнал действий.
Кампании хранятся в Директе, сервис находит их по названию и номеру.

```bash
# копия
docker compose exec -T db pg_dump -U shoutout shoutout | gzip > shoutout-$(date +%F).sql.gz
# восстановление в пустую базу
gunzip -c shoutout-2026-12-02.sql.gz | docker compose exec -T db psql -U shoutout shoutout
```
В Kubernetes то же самое через `kubectl exec postgres-0 -- pg_dump ...`.

**Храните `TOKEN_ENCRYPTION_KEY` вместе с копией.** Без него токены не расшифровать, и владельцам придётся заново подключить кабинеты.
`SESSION_SECRET` при потере просто заменяется: всем придётся войти заново.

## Проверка после установки
1. `GET /healthz` → `{"ok": true}`.
2. Вход через Яндекс ID → «Настройки» → «Подключить кабинет»: видны кампании и счётчики Метрики.
3. Новый бизнес по адресу сайта: профиль → запросы (нужен ключ Вордстата) → план → черновик в Директе.
4. Автопауза: `docker compose exec guard .venv/bin/python -m app.guard` выводит `guard: кампаний N, с ошибкой 0`.

## Журналы
Пишутся в stdout контейнера (`docker compose logs app`). Токены и секреты в журнал не попадают.
