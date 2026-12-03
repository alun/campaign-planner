"""Проверка концепции Т-1: вход в Яндекс через трансляцию браузера (specs/remote-browser-poc.md).

Chromium без экрана на сервере, кадры через CDP Page.startScreencast по WebSocket в <canvas>, ввод обратно
через Input.dispatch*. После входа storage_state шифруется TOKEN_ENCRYPTION_KEY и пишется в POC_SESSION_DIR.
Куки, адреса страниц и содержимое сессии в журнал не пишутся.
"""

import asyncio
import hmac
import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import urlparse

import psutil
from cryptography.fernet import Fernet
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, PlainTextResponse
from playwright.async_api import BrowserContext, CDPSession, Page, async_playwright

POC_KEY = os.environ["POC_KEY"]
FERNET = Fernet(os.environ["TOKEN_ENCRYPTION_KEY"].encode())
SESSION_DIR = Path(os.environ.get("POC_SESSION_DIR", "private/poc-sessions"))
START_URL = "https://passport.yandex.ru/auth?retpath=https://direct.yandex.ru/"
LOGIN_TIMEOUT = 600  # секунд без входа — браузер закрывается
MAX_FPS = 15
JPEG_QUALITY = 60
SETTLE_AFTER_LOGIN = 15  # секунд ждём перехода в Директ после появления Session_id

MOUSE_FIELDS = {"type", "x", "y", "button", "buttons", "clickCount", "deltaX", "deltaY", "modifiers"}
KEY_FIELDS = {"type", "key", "code", "windowsVirtualKeyCode", "modifiers", "text", "unmodifiedText", "commands"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("poc")
app = FastAPI()
busy = asyncio.Lock()  # один браузер на весь процесс
PAGE = (Path(__file__).parent / "login.html").read_text(encoding="utf-8")


def key_ok(key: str | None) -> bool:
    return bool(key) and hmac.compare_digest(key, POC_KEY)


def browser_rss_mb() -> float:
    """Сумма RSS дочерних процессов (драйвер Playwright и Chromium), МБ. Общая память считается несколько раз."""
    total = 0
    for p in psutil.Process().children(recursive=True):
        try:
            total += p.memory_info().rss
        except psutil.Error:
            pass
    return total / 2**20


def clamp(v, lo, hi) -> int:
    return max(lo, min(hi, int(v)))


class LoginSession:
    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.send_lock = asyncio.Lock()
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.cdp: CDPSession | None = None
        self.size = (1280, 800)
        self.last_frame = 0.0
        self.frames = 0
        self.peak_rss = 0.0

    async def send(self, msg: dict):
        async with self.send_lock:
            await self.ws.send_text(json.dumps(msg))

    async def status(self, text: str):
        await self.send({"t": "status", "text": text})

    # --- трансляция ---

    async def attach(self, page: Page):
        """Транслировать эту вкладку (новые вкладки и всплывающие окна входа забирают трансляцию)."""
        if page is self.page:  # первую вкладку подключаем сами, событие «page» приходит и для неё
            return
        old = self.cdp
        self.page = page
        self.cdp = cdp = await self.context.new_cdp_session(page)
        cdp.on("Page.screencastFrame", lambda p: asyncio.create_task(self.on_frame(cdp, p)))
        page.on("close", lambda _: asyncio.create_task(self.on_close(page)))
        await self.start_screencast()
        if old:
            try:
                await old.detach()
            except Exception:
                pass

    async def on_close(self, page: Page):
        if page is self.page and self.context and self.context.pages:
            await self.attach(self.context.pages[-1])

    async def start_screencast(self):
        w, h = self.size
        await self.cdp.send("Page.startScreencast", {
            "format": "jpeg", "quality": JPEG_QUALITY, "maxWidth": w, "maxHeight": h, "everyNthFrame": 1,
        })

    async def on_frame(self, cdp: CDPSession, p: dict):
        if cdp is not self.cdp:
            return
        meta = p["metadata"]
        try:
            await self.send({"t": "frame", "data": p["data"], "w": meta["deviceWidth"], "h": meta["deviceHeight"]})
            self.frames += 1
            # Кадры идут, пока подтверждаем: задержка подтверждения ограничивает частоту
            wait = 1 / MAX_FPS - (time.monotonic() - self.last_frame)
            if wait > 0:
                await asyncio.sleep(wait)
            self.last_frame = time.monotonic()
            await cdp.send("Page.screencastFrameAck", {"sessionId": p["sessionId"]})
        except Exception:
            pass  # вкладка закрылась или клиент ушёл

    # --- ввод ---

    async def handle(self, m: dict):
        t = m.get("t")
        if t == "mouse":
            await self.cdp.send("Input.dispatchMouseEvent", {k: v for k, v in m.items() if k in MOUSE_FIELDS})
        elif t == "key":
            await self.cdp.send("Input.dispatchKeyEvent", {k: v for k, v in m.items() if k in KEY_FIELDS})
        elif t == "text":
            await self.cdp.send("Input.insertText", {"text": str(m.get("text", ""))[:2000]})
        elif t == "resize":
            await self.resize(m)

    async def resize(self, m: dict):
        self.size = (clamp(m.get("w", 1280), 320, 1920), clamp(m.get("h", 800), 300, 1200))
        w, h = self.size
        await self.page.set_viewport_size({"width": w, "height": h})
        await self.cdp.send("Page.stopScreencast")
        await self.start_screencast()

    async def read_input(self):
        while True:
            m = json.loads(await self.ws.receive_text())
            try:
                await self.handle(m)
            except Exception as e:  # ввод в закрывающуюся вкладку и т. п. не должен рвать сессию
                log.warning("input %s failed: %s", m.get("t"), type(e).__name__)

    # --- признак входа, память, таймаут ---

    async def watch(self, started: float) -> str:
        logged_at = None
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            rss = browser_rss_mb()
            self.peak_rss = max(self.peak_rss, rss)
            host = urlparse(self.page.url).hostname or ""
            await self.send({"t": "stats", "rss_mb": round(rss), "host": host})
            cookies = await self.context.cookies()
            if any(c["name"] == "Session_id" for c in cookies):
                if logged_at is None:
                    logged_at = now
                    log.info("Session_id появился через %.0f с", now - started)
                    await self.status("Вход выполнен, ждём Директ…")
                if host.endswith("direct.yandex.ru") or now - logged_at > SETTLE_AFTER_LOGIN:
                    return "logged_in"
            if logged_at is None and now - started > LOGIN_TIMEOUT:
                return "timeout"

    async def save(self) -> str:
        state = await self.context.storage_state()
        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        path = SESSION_DIR / f"session-{time.strftime('%Y%m%d-%H%M%S')}.enc"
        path.write_bytes(FERNET.encrypt(json.dumps(state).encode()))
        path.chmod(0o600)
        log.info("сессия сохранена: %s, кук %d", path.name, len(state["cookies"]))
        return path.name

    async def run(self):
        first = json.loads(await self.ws.receive_text())
        if first.get("t") == "resize":
            self.size = (clamp(first.get("w", 1280), 320, 1920), clamp(first.get("h", 800), 300, 1200))
        started = time.monotonic()
        log.info("RSS сервера до запуска браузера: %.0f МБ", psutil.Process().memory_info().rss / 2**20)
        await self.status("Запускаем браузер…")
        async with async_playwright() as pw:
            # channel=chromium — полный Chromium в новом режиме без экрана, а не урезанный headless shell
            browser = await pw.chromium.launch(channel="chromium", args=["--disable-dev-shm-usage"])
            log.info("браузер запущен за %.1f с", time.monotonic() - started)
            # Без «HeadlessChrome» в User-Agent: иначе Яндекс видит робота ещё до входа
            ua = f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{browser.version} Safari/537.36"
            w, h = self.size
            self.context = await browser.new_context(
                viewport={"width": w, "height": h}, locale="ru-RU", timezone_id="Europe/Moscow", user_agent=ua,
            )
            self.context.on("page", lambda pg: asyncio.create_task(self.attach(pg)))
            page = await self.context.new_page()
            await self.attach(page)
            await page.goto(START_URL, wait_until="commit")
            await self.status("Войдите в Яндекс")
            reader = asyncio.create_task(self.read_input())
            watcher = asyncio.create_task(self.watch(started))
            try:
                done, _ = await asyncio.wait({reader, watcher}, return_when=asyncio.FIRST_COMPLETED)
                if watcher in done:
                    result = watcher.result()
                    if result == "logged_in":
                        name = await self.save()
                        await self.send({"t": "done", "file": name})
                    else:
                        await self.send({"t": "status", "text": "Время вышло, браузер закрыт", "final": True})
                    log.info("итог: %s", result)
                else:
                    log.info("клиент отключился")
            finally:
                reader.cancel()
                watcher.cancel()
                log.info("пик RSS браузера %.0f МБ, кадров %d, %.0f с",
                         self.peak_rss, self.frames, time.monotonic() - started)
                await browser.close()


@app.get("/poc/healthz", response_class=PlainTextResponse)
async def healthz():
    return "ok"


@app.get("/poc/login", response_class=HTMLResponse)
async def login_page(key: str | None = None):
    if not key_ok(key):
        return HTMLResponse("Not found", status_code=404)
    return PAGE


@app.websocket("/poc/ws")
async def ws_endpoint(ws: WebSocket, key: str | None = None):
    if not key_ok(key):
        await ws.close(code=4403)
        return
    await ws.accept()
    if busy.locked():
        await ws.send_text(json.dumps({"t": "status", "text": "Браузер уже занят другим входом", "final": True}))
        await ws.close()
        return
    async with busy:
        try:
            await LoginSession(ws).run()
        except WebSocketDisconnect:
            log.info("клиент отключился")
        except Exception:
            log.exception("сессия упала")
        try:
            await ws.close()
        except Exception:
            pass
