# Прототип: вход в Яндекс через трансляцию браузера

Задание — `specs/remote-browser-poc.md`, Т-1. В веб-приложение не встраивается.

Chromium без экрана под Playwright, кадры CDP `Page.startScreencast` идут по WebSocket в `<canvas>`, клики и клавиши
возвращаются через `Input.dispatchMouseEvent`, `Input.dispatchKeyEvent`, `Input.insertText`. Когда появляется кука `Session_id`
и страница уходит в Директ, `storage_state` шифруется `TOKEN_ENCRYPTION_KEY` и пишется в `POC_SESSION_DIR`, браузер закрывается.

## Запуск локально
Из корня репозитория (сессии лягут в `private/poc-sessions/`):
```bash
uv run --project poc/remote_browser playwright install chromium
POC_KEY=<любая строка> TOKEN_ENCRYPTION_KEY=<из .env> \
  uv run --project poc/remote_browser uvicorn --app-dir poc/remote_browser server:app --port 8765
```
Открыть `http://127.0.0.1:8765/poc/login?key=<POC_KEY>`.

## В кластере
Отдельный под из стандартного образа `python:3.12-slim`: при старте ставит `libatomic1`, зависимости из `requirements.txt`
(экспорт `uv.lock`) и Chromium через `playwright install --with-deps`, около 3 минут. Код подключается из ConfigMap.
Журнал запросов uvicorn выключен (`--no-access-log`): иначе ключ из ссылки попадает в логи.
После правки зависимостей: `uv export --no-hashes --no-header --no-annotate --frozen > requirements.txt`.

## Переменные
- `POC_KEY` — ключ в ссылке; без него страница и WebSocket отвечают отказом.
- `TOKEN_ENCRYPTION_KEY` — ключ Fernet, тот же, что у токенов сервиса.
- `POC_SESSION_DIR` — куда писать зашифрованные сессии (по умолчанию `private/poc-sessions`).

## Ограничения прототипа
- Один браузер на процесс; второй вход получает «Браузер уже занят».
- Ключ в ссылке многоразовый, а не одноразовая ссылка на пользователя сервиса.
- Через 10 минут без входа браузер закрывается.
- В строке состояния: задержка от ввода до следующего кадра, кадры в секунду, сумма RSS процессов браузера.
