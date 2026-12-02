# Shoutout — реклама в Яндекс Директе без агентства

Владелец малого бизнеса указывает сайт и бюджет. Сервис:
- составляет профиль бизнеса по сайту и открытым источникам;
- подбирает запросы в Вордстате и пишет объявления;
- сохраняет кампанию черновиком в кабинете Директа владельца.

Модерация, запуск, пауза и снижение бюджета — отдельные действия владельца. Ход кампании видно в статистике, автопауза
останавливает её, если расход дошёл до порога.

## Быстрый старт (Docker)
Нужны Docker с Compose, OAuth-приложение Яндекса и ключ Вордстата (см. «Настройка»).

```bash
cp .env.example .env      # заполните переменные, см. таблицу ниже
docker compose up --build -d
open http://localhost:18743
```

Поднимаются PostgreSQL, веб-приложение и автопауза (проверка раз в час). Миграции базы применяются при старте приложения.

## Разработка без Docker
```bash
uv sync                                   # Python 3.12+, зависимости из uv.lock
uv run --env-file .env uvicorn app.main:app --port 18743 --reload   # база по умолчанию SQLite в ./data
uv run pytest -q                          # тесты, без внешних сервисов
```

## Настройка
Все параметры — переменные окружения, шаблон без секретов — `.env.example`. Код менять не нужно.

| Переменная | Что это | Где взять |
|---|---|---|
| `YANDEX_CLIENT_ID`, `YANDEX_CLIENT_SECRET`, `YANDEX_REDIRECT_URI` | OAuth-приложение: вход, Директ, Метрика | `docs/yandex-oauth-app.md` |
| `SESSION_SECRET`, `TOKEN_ENCRYPTION_KEY` | Подпись сессии и шифрование токенов в базе | команды в `.env.example` |
| `DATABASE_URL` | PostgreSQL; пусто — SQLite в `./data` | — |
| `WORDSTAT_API_KEY`, `WORDSTAT_FOLDER_ID` | Вордстат и поиск по открытым источникам (Yandex Cloud Search API) | `docs/wordstat-key.md` |
| `OPENAI_API_KEY`, `LLM_MODEL`, `LLM_REASONING`, `LLM_BASE_URL` | Языковая модель; меняется без правки кода | `docs/prompts.md` |
| `IMAGE_MODEL` | Необязательно: модель для картинок; пусто — `LLM_MODEL` | — |
| `SITE_PROXY` | Необязательно: прокси для сайтов, которые не открываются напрямую | `http://` или `socks5://` с логином и паролем |
| `ALLOWED_LOGINS` | Кто может войти; пусто — все | — |
| `LAUNCH_ENABLED` | `1` — разрешить модерацию и запуск. По умолчанию выключено | — |
| `TELEGRAM_BOT_TOKEN` | Необязательно: уведомления владельцу | BotFather |

## Документы
| Документ | О чём |
|---|---|
| `docs/install.md` | Установка на сервер, обновление, резервная копия и восстановление |
| `docs/yandex-oauth-app.md`, `docs/wordstat-key.md` | OAuth-приложение, доступ к API Директа, ключ Вордстата |
| `docs/metrika.md` | Инструкция владельцу: счётчик и цели Метрики |
| `docs/marking.md` | Маркировка рекламы: что делает Яндекс, рекламодатель и сервис |
| `docs/budget-control.md` | Как сервис не выходит за утверждённую сумму |
| `docs/prompts.md` | Промпты, модель, что проверяет код, а не модель |
| `docs/decisions.md` | Принятые решения и почему |
| `docs/dependencies.md` | Зависимости, лицензии, тарифы и лимиты внешних сервисов |
| `docs/limitations.md` | Известные ограничения |
| `docs/acceptance.md` | Сценарий проверки и демонстрационные данные |

## Устройство
FastAPI, шаблоны Jinja2, SQLAlchemy и Alembic, httpx. Код в `app/`:
- `site.py`, `profile.py` — сайт и профиль;
- `wordstat.py`, `keywords.py`, `regions.py` — запросы и регионы;
- `ads.py` — объявления;
- `images.py` — картинки для РСЯ;
- `forecast.py` — прогноз;
- `direct.py` — API Директа;
- `plan.py`, `launch.py` — план и кампания;
- `stats.py`, `reports.py`, `adjust.py` — статистика и корректировки;
- `guard.py` — автопауза;
- `marking.py` — данные для маркировки;
- `telegram.py` — уведомления.

Промпты лежат в `app/prompts/`, миграции — в `app/migrations/`.
