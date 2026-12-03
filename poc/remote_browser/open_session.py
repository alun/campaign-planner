"""Открыть адрес с сохранённой сессией в видимом браузере — для ручной проверки, что сессия открывает (Т-1/Т-2).

    uv run --project poc/remote_browser python poc/remote_browser/open_session.py [URL] [файл.enc]

URL по умолчанию — Яндекс ID (`https://id.yandex.ru/`), файл — самый свежий в private/poc-sessions/.
Браузер остаётся открытым, пока не нажать Enter в терминале. Ничего не нажимает и не сохраняет.
TOKEN_ENCRYPTION_KEY берётся из окружения. Это инструмент проверки, а не часть продукта.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

from cryptography.fernet import Fernet
from playwright.async_api import async_playwright

SESSION_DIR = Path("private/poc-sessions")


def latest_session() -> Path:
    files = sorted(SESSION_DIR.glob("*.enc"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        sys.exit(f"Нет файлов сессии в {SESSION_DIR}/")
    return files[0]


async def main(url: str, path: Path):
    state = json.loads(Fernet(os.environ["TOKEN_ENCRYPTION_KEY"].encode()).decrypt(path.read_bytes()))
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chromium", headless=False)
        ua = f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{browser.version} Safari/537.36"
        context = await browser.new_context(
            storage_state=state, locale="ru-RU", timezone_id="Europe/Moscow", user_agent=ua,
            viewport={"width": 1280, "height": 900},
        )
        page = await context.new_page()
        await page.goto(url)
        print(f"Открыт {url} ({path.name}). Посмотрите и нажмите Enter здесь, чтобы закрыть.")
        # stdin часто занят (heredoc/пайп) — читаем прямо из терминала
        def wait_enter():
            try:
                with open("/dev/tty") as tty:
                    tty.readline()
            except OSError:
                import time
                time.sleep(180)
        await asyncio.get_event_loop().run_in_executor(None, wait_enter)
        await browser.close()


if __name__ == "__main__":
    args = [a for a in sys.argv[1:]]
    url = next((a for a in args if a.startswith("http")), "https://id.yandex.ru/")
    file_arg = next((a for a in args if not a.startswith("http")), None)
    asyncio.run(main(url, Path(file_arg) if file_arg else latest_session()))
