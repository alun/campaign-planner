"""Т-2: жива ли сохранённая сессия. Открывает список кампаний Директа в новом контексте с этой сессией.

    uv run --project poc/remote_browser python poc/remote_browser/check_session.py private/poc-sessions/<файл>.enc

Печатает время, исходящий IP, итог («вошли», «вошли, Директ не подключён» или «просит вход») и адрес без параметров. Скриншот кладёт рядом с сессией.
Куки и содержимое сессии не печатает. TOKEN_ENCRYPTION_KEY берётся из окружения.
"""

import asyncio
import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from playwright.async_api import async_playwright

CAMPAIGNS_URL = "https://direct.yandex.ru/dna/grid/campaigns/"


def outgoing_ip() -> str:
    try:
        return urllib.request.urlopen("https://api.ipify.org", timeout=5).read().decode()
    except Exception:
        return "?"


async def check(path: Path) -> str:
    state = json.loads(Fernet(os.environ["TOKEN_ENCRYPTION_KEY"].encode()).decrypt(path.read_bytes()))
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chromium")
        ua = f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{browser.version} Safari/537.36"
        context = await browser.new_context(
            storage_state=state, viewport={"width": 1280, "height": 900}, locale="ru-RU",
            timezone_id="Europe/Moscow", user_agent=ua,
        )
        page = await context.new_page()
        await page.goto(CAMPAIGNS_URL, wait_until="domcontentloaded")
        try:
            await page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        u = urlparse(page.url)
        host = u.hostname or ""
        if not host.endswith("direct.yandex.ru"):
            result = "просит вход"
        elif u.path.startswith("/wizard"):
            result = "вошли, Директ не подключён"  # мастер регистрации: у аккаунта нет кабинета
        else:
            result = "вошли"
        shot = path.with_name(f"check-{path.stem}-{time.strftime('%Y%m%d-%H%M%S')}.png")
        await page.screenshot(path=shot)
        await browser.close()
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  IP {outgoing_ip()}  {result}  {host}{u.path}  скриншот {shot}")
    return result


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(check(Path(sys.argv[1]))).startswith("вошли") else 1)
