# Зависимости, лицензии, тарифы и ограничения

## Итог по лицензиям
Сервис можно использовать, изменять и распространять как закрытый коммерческий продукт: среди зависимостей нет GPL, AGPL,
SSPL и других лицензий, требующих открывать код сервиса. Почти все лицензии разрешительные (MIT, BSD, Apache-2.0, PSF,
PostgreSQL). Две лицензии со слабым копилефтом относятся только к самим библиотекам и выполняются при использовании без
изменений:
- **psycopg, psycopg-binary — LGPL-3.0.** Подключается как обычный модуль Python, код не меняли. При работе сервиса на
  своём сервере (SaaS) требований нет. Если передавать сервис третьим лицам (образ, архив): приложить текст LGPL и
  оставить возможность заменить библиотеку (в Python это `pip install` другой версии).
- **certifi — MPL-2.0.** Копилефт на уровне файлов самой библиотеки; без изменений — только сохранить уведомление.

Пока сервис работает на своём сервере (SaaS), код пользователям не передаётся и лицензии ничего не требуют, кроме
подписи OpenStreetMap на карте (есть). В пользовательское соглашение ничего добавлять не нужно; страница «Лицензии
открытого ПО» — по желанию.

Если передавать сервис третьим лицам (образ, архив, установка у клиента):
- приложить файл `THIRD_PARTY_NOTICES` со списком компонентов, текстами лицензий и NOTICE (Apache-2.0). Тексты лежат в
  `.venv/lib/python3.*/site-packages/*.dist-info/licenses` и в `node_modules` образов;
- в лицензионном соглашении — одна фраза: продукт содержит компоненты третьих лиц на условиях их лицензий, перечень — в
  `THIRD_PARTY_NOTICES`;
- базовые образы Debian/Alpine содержат программы под GPL (bash, coreutils, busybox). Это отдельные программы рядом с
  сервисом, на его код GPL не распространяется. Тексты лицензий уже в образе (`/usr/share/doc/*/copyright`); при
  распространении образа дать ссылку на исходники пакетов (snapshot.debian.org) или обещание выдать их по запросу.

Реестр собран по метаданным установленных пакетов (`License-Expression` и классификаторы) 2026-12-11. Повторить:
`uv run --no-dev python -c "import importlib.metadata as m; [print(d.metadata['Name'], d.version,
d.metadata.get('License-Expression') or d.metadata.get('License')) for d in m.distributions()]"`.

## Библиотеки Python веб-приложения и воркера (`pyproject.toml`, точные версии — `uv.lock`)
| Пакет | Версия | Лицензия | Зачем |
|---|---|---|---|
| fastapi (annotated-doc) | 0.165 | MIT | Веб-приложение |
| starlette | 1.10 | BSD-3-Clause | Веб-приложение |
| pydantic, pydantic-core, annotated-types, typing-inspection | 2.14 | MIT | Проверка данных |
| typing-extensions | 4.16 | PSF-2.0 | Типы |
| uvicorn[standard] | 0.54 | BSD-3-Clause | HTTP-сервер |
| uvloop | 0.23 | MIT / Apache-2.0 | Цикл событий (uvicorn) |
| httptools, watchfiles | 0.9 / 1.3 | MIT | uvicorn |
| click, python-dotenv, pyyaml | 8.5 / 1.2 / 6.0 | BSD-3-Clause, BSD-3-Clause, MIT | uvicorn |
| websockets | 17.4 | BSD-3-Clause | WebSocket (удалённый браузер, uvicorn) |
| httpx, httpcore | 0.28 / 1.0 | BSD-3-Clause | Запросы к API Яндекса, VK, модели и сайтам |
| h11, anyio, socksio | 0.16 / 4.16 / 1.0 | MIT | httpx, SOCKS-прокси |
| idna | 3.20 | BSD-3-Clause | httpx |
| certifi | 2026.11 | **MPL-2.0** | Корневые сертификаты |
| sqlalchemy | 2.1 | MIT | База данных |
| alembic, mako | 1.20 / 1.4 | MIT | Миграции |
| psycopg, psycopg-binary | 3.3 | **LGPL-3.0** | Драйвер PostgreSQL (без изменений) |
| cryptography | 50 | Apache-2.0 или BSD-3-Clause | Шифрование токенов и сессий (Fernet) |
| cffi, pycparser | 2.1 / 3.12 | MIT-0, BSD-3-Clause | cryptography |
| opentelemetry-api | 1.45 | Apache-2.0 | Зависимость sqlalchemy 2.1 |
| itsdangerous | 2.2 | BSD-3-Clause | Подпись сессии |
| jinja2, markupsafe | 3.1 / 3.0 | BSD-3-Clause | Шаблоны |
| markdown | 3.11 | BSD-3-Clause | Ответы ИИ-ассистента в HTML |
| pillow | 13.0 | MIT-CMU | Нарезка картинок под форматы площадок |
| python-multipart | 0.0.34 | Apache-2.0 | Загрузка своих картинок |

Только для разработки (в образ не попадают): pytest 9.2, pluggy, iniconfig — MIT; pygments — BSD-2-Clause; packaging —
Apache-2.0 или BSD-2-Clause.

## Под удалённого браузера (`browser/`)
| Пакет | Версия | Лицензия | Зачем |
|---|---|---|---|
| playwright | 1.65 | Apache-2.0 | Управление браузером |
| Chromium (ставит Playwright) | — | BSD-3-Clause и лицензии компонентов Chromium | Браузерный фолбэк, вход по QR |
| greenlet | 3.5 | MIT и PSF-2.0 | playwright |
| psutil | 7.2 | BSD-3-Clause | Память процессов браузера |
| fastapi, uvicorn, httpx, cryptography | — | см. выше | Сервер пода |

## Под ИИ-ассистента (`agent/`)
| Компонент | Версия | Лицензия | Зачем |
|---|---|---|---|
| Node.js (образ `node:22-slim`) | 22 | MIT | Сервер пода `agent/server.mjs` (только встроенные модули Node) |
| `@openai/codex` (Codex CLI) | 0.174 | Apache-2.0 | Агент-таргетолог |

## Браузер пользователя
| Компонент | Лицензия | Условия |
|---|---|---|
| Leaflet 1.9.4 (с `unpkg.com`) | BSD-2-Clause | Карта «региона на карте» и гео VK |
| Данные и тайлы OpenStreetMap (`tile.openstreetmap.org`) | ODbL 1.0 | Подпись «© OpenStreetMap» со ссылкой на openstreetmap.org/copyright (есть на карте). [Правила тайл-сервера](https://operations.osmfoundation.org/policies/tiles/): без гарантий доступности, при большой нагрузке могут ограничить — для массового использования взять коммерческого провайдера тайлов |
| Геокодер Nominatim (`nominatim.openstreetmap.org`) | ODbL 1.0 | [Правила](https://operations.osmfoundation.org/policies/nominatim/): не больше 1 запроса в секунду, без автодополнения и массовых запросов. Сервис вызывает его только по действию пользователя |

## Инфраструктура
| Компонент | Лицензия | Примечание |
|---|---|---|
| PostgreSQL 17 (образ `postgres:17-alpine`) | PostgreSQL License | База |
| Образ `ghcr.io/astral-sh/uv:python3.12-bookworm-slim` | Apache-2.0 / MIT (uv), PSF (Python), пакеты Debian | Основа образов приложения и пода удалённого браузера |
| LiteLLM (необязательно, прокси к модели) | MIT (без каталога `enterprise/`) | Только локальные тесты промптов (`docs/prompts.md`), в поставку не входит |

## Внешние сервисы
| Сервис | Для чего | Тариф | Ограничения |
|---|---|---|---|
| Яндекс ID (OAuth) | Вход, доступ к кабинету | Бесплатно | Приложение «для авторизации пользователей»: не больше 3 групп прав |
| API Яндекс Директа v5/v501 | Кампании, статистика, данные для маркировки | Бесплатно, нужна одобренная заявка | Баллы API на кабинет в сутки, отчёты в очереди; правила — `docs/user_agreement.txt` |
| API Директа v4 Live (прогноз) | Прогноз переходов и цены | Бесплатно | Не больше 5 незабранных отчётов прогноза на кабинет |
| Yandex Cloud Search API: Wordstat | Частоты и запросы | Платно, по тарифу Yandex Cloud Search API | Квоты каталога (в коде — пауза между запросами и кэш на 7 дней) |
| Yandex Cloud Search API: веб-поиск | Сведения о бизнесе из открытых источников | Платно, по тарифу Yandex Cloud | 1–2 запроса на бизнес, кэш |
| API Яндекс Метрики | Счётчики, цели | Бесплатно | Лимиты запросов Метрики |
| Языковая модель (OpenAI Responses API или совместимая) | Профиль, запросы, объявления, проверка | За токены у провайдера | Модель задаётся `LLM_MODEL` |
| Генерация картинок (инструмент `image_generation` OpenAI Responses API) | Картинки для РСЯ | За картинку у провайдера | Модель — `IMAGE_MODEL`, по умолчанию `LLM_MODEL`; около минуты на картинку |
| Telegram Bot API (необязательно) | Уведомления | Бесплатно | Без вебхука у бота |

Рекламный бюджет оплачивает владелец кабинета в Директе. Сервис деньги не принимает и не переводит.
