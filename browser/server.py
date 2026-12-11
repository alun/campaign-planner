"""Под удалённого браузера: вход в Яндекс по QR, выход и браузерный фолбэк «региона на карте» (docs/remote-browser.md).

Chromium без экрана на сервере, кадры через CDP Page.startScreencast по WebSocket в <canvas>, ввод обратно
через Input.dispatch*. После входа storage_state шифруется TOKEN_ENCRYPTION_KEY и уходит в сообщении «done» тому, кто
открыл WebSocket (приложению), — под сессии не хранит: выход и браузерный фолбэк получают сессию в теле запроса.
Так у каждого владельца своя сессия и под не может перепутать их. Куки, адреса страниц и содержимое сессии в журнал не
пишутся. BROWSER_SESSION_DIR (только для локальной отладки) — дополнительно положить копию в файл.

Режим по умолчанию — QR (mode=qr): сервер сам открывает экран входа по QR-коду, владелец сканирует его приложением
Яндекса, трансляция и ввод не нужны. Полный интерактивный вход (мышь и клавиатура) — mode=full, запасной вариант.
После входа — разведка «только чтение» (Т-5): открываем страницу группы и показываем, где задаётся «регион на карте»
(город с радиусом), которого нет в API. Ничего не сохраняем и не меняем в кабинете.
"""

import asyncio
import base64
import hmac
import json
import logging
import os
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import psutil
from cryptography.fernet import Fernet
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, PlainTextResponse
from playwright.async_api import BrowserContext, CDPSession, Page, async_playwright

BROWSER_KEY = os.environ["BROWSER_KEY"]
FERNET = Fernet(os.environ["TOKEN_ENCRYPTION_KEY"].encode())
SESSION_DIR = Path(os.environ["BROWSER_SESSION_DIR"]) if os.environ.get("BROWSER_SESSION_DIR") else None  # копия для отладки
START_URL = "https://passport.yandex.ru/auth?retpath=https://direct.yandex.ru/"
LOGIN_TIMEOUT = 600  # секунд без входа — браузер закрывается
MAX_FPS = 15
JPEG_QUALITY = 60
SETTLE_AFTER_LOGIN = 15  # секунд ждём перехода в Директ после появления Директа
# Разведка «регион на карте» (Т-5, только чтение): id тестовой кампании и группы, если известны
RECON_CAMPAIGN = os.environ.get("BROWSER_RECON_CAMPAIGN", "")
RECON_GROUP = os.environ.get("BROWSER_RECON_GROUP", "")

MOUSE_FIELDS = {"type", "x", "y", "button", "buttons", "clickCount", "deltaX", "deltaY", "modifiers"}
KEY_FIELDS = {"type", "key", "code", "windowsVirtualKeyCode", "modifiers", "text", "unmodifiedText", "commands"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("browser")


class HideKey(logging.Filter):
    """uvicorn пишет адрес WebSocket с параметрами даже без журнала запросов (--no-access-log) — ключ пода вырезаем."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "key=" in msg:
            record.msg, record.args = re.sub(r"key=[^&\s\"']+", "key=***", msg), ()
        return True


logging.getLogger("uvicorn.error").addFilter(HideKey())
app = FastAPI()
busy = asyncio.Lock()  # один браузер на весь процесс


def session_state(payload: dict) -> dict:
    """Сессия владельца из тела запроса (base64 зашифрованного storage_state). ValueError — нет или не расшифровалась."""
    enc = payload.get("enc")
    if not enc:
        raise ValueError("нет сессии")
    try:
        return json.loads(FERNET.decrypt(base64.b64decode(enc)))
    except Exception as e:
        raise ValueError("сессия не расшифровалась") from e


def session_context_args(browser) -> dict:
    ua = f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{browser.version} Safari/537.36"
    return dict(locale="ru-RU", timezone_id="Europe/Moscow", user_agent=ua, viewport={"width": 1280, "height": 900})


def key_ok(key: str | None) -> bool:
    return bool(key) and hmac.compare_digest(key, BROWSER_KEY)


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
        self.mode = "full"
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

    async def export(self) -> str:
        """Зашифрованная сессия (base64) для сообщения «done». На диск пода не пишется, кроме отладочной копии."""
        state = await self.context.storage_state()
        blob = FERNET.encrypt(json.dumps(state).encode())
        if SESSION_DIR:
            SESSION_DIR.mkdir(parents=True, exist_ok=True)
            path = SESSION_DIR / f"session-{time.strftime('%Y%m%d-%H%M%S')}.enc"
            path.write_bytes(blob)
            path.chmod(0o600)
        log.info("сессия готова, кук %d", len(state["cookies"]))
        return base64.b64encode(blob).decode()

    # --- QR-вход и разведка ---

    async def dismiss_cookies(self):
        """Баннер cookies (у IP вне России — на английском) перекрывает кнопку «QR-код»: принимаем только необходимые."""
        try:
            btn = self.page.get_by_role("button", name=re.compile(r"essential|необходим", re.I))
            await btn.first.click(timeout=5000)
        except Exception:
            pass  # баннера нет

    async def goto_qr(self):
        """Открыть экран входа по QR-коду. Если не вышло — остаётся обычный экран, вход через mode=full."""
        await self.status("Открываем вход по QR-коду…")
        try:
            await self.page.wait_for_load_state("domcontentloaded")
        except Exception:
            pass
        await self.dismiss_cookies()
        for _ in range(6):
            try:
                qr = self.page.get_by_role("button", name=re.compile("QR", re.I))
                if not await qr.count():
                    qr = self.page.get_by_text(re.compile("QR", re.I))
                await qr.first.click(timeout=4000)
            except Exception:
                await self.page.wait_for_timeout(1000)
                continue
            # Клик срабатывает вхолостую, пока SPA не навесила обработчик: ждём реального перехода на экран кода
            try:
                await self.page.wait_for_url(re.compile(r"/magic"), timeout=4000)
                await self.status("Отсканируйте QR-код приложением Яндекса")
                return
            except Exception:
                await self.page.wait_for_timeout(1000)
        await self.status("Нажмите «QR-код» на странице и отсканируйте его")

    async def recon(self):
        """Т-5, только чтение: показать, где в группе задаётся «регион на карте» (город с радиусом). Без сохранения."""
        try:
            if RECON_CAMPAIGN and RECON_GROUP:
                await self.status("Открываем настройки группы…")
                await self.page.goto(
                    f"https://direct.yandex.ru/dna/groups-edit/?campaigns-ids={RECON_CAMPAIGN}&groups-ids={RECON_GROUP}",
                    wait_until="domcontentloaded")
                caption = ("Настройки группы. «Указать регион на карте» (город с радиусом) задаётся здесь — "
                           "в API этого нет. Это только показ, ничего не сохранялось.")
            else:
                await self.status("Открываем список кампаний…")
                await self.page.goto("https://direct.yandex.ru/dna/grid/campaigns/", wait_until="domcontentloaded")
                caption = ("Вы в Директе (список кампаний). Следующий шаг разведки — открыть в группе «Указать регион "
                           "на карте» (город с радиусом), которого нет в API. Ничего не сохранялось.")
            await self.page.wait_for_timeout(5000)
            png = await self.page.screenshot()
            await self.send({"t": "recon", "data": base64.b64encode(png).decode(), "caption": caption})
            log.info("разведка: показан экран %s", "группы" if RECON_GROUP else "кампаний")
        except Exception:
            log.warning("разведка не удалась")

    async def stream_qr(self):
        """Снимать только картинку QR-кода на экране /magic и слать на страницу. Яндекс обновляет код — шлём раз в 2 с."""
        while True:
            try:
                if "/magic" in self.page.url:
                    imgs = self.page.locator("img")
                    target, best = None, 0
                    for i in range(await imgs.count()):
                        box = await imgs.nth(i).bounding_box()
                        area = box["width"] * box["height"] if box else 0
                        if area > best:  # QR крупнее логотипа — берём самую большую картинку
                            best, target = area, imgs.nth(i)
                    if target is not None and best > 0:
                        png = await target.screenshot(timeout=3000)
                        await self.send({"t": "qr", "data": base64.b64encode(png).decode()})
            except Exception:
                pass
            await asyncio.sleep(2)

    async def run(self):
        first = json.loads(await self.ws.receive_text())
        if first.get("t") == "resize":
            self.size = (clamp(first.get("w", 1280), 320, 1920), clamp(first.get("h", 800), 300, 1200))
        self.mode = "qr" if first.get("mode") == "qr" else "full"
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
            page = await self.context.new_page()
            if self.mode == "qr":
                # Без трансляции: отдаём только картинку QR-кода, браузер на сервере не виден владельцу
                self.page = page
                await page.goto(START_URL, wait_until="domcontentloaded")
                await self.goto_qr()
            else:
                self.context.on("page", lambda pg: asyncio.create_task(self.attach(pg)))
                await self.attach(page)
                await page.goto(START_URL, wait_until="commit")
                await self.status("Войдите в Яндекс")
            reader = asyncio.create_task(self.read_input())
            watcher = asyncio.create_task(self.watch(started))
            extra = [asyncio.create_task(self.stream_qr())] if self.mode == "qr" else []
            try:
                done, _ = await asyncio.wait({reader, watcher}, return_when=asyncio.FIRST_COMPLETED)
                if watcher in done:
                    result = watcher.result()
                    if result == "logged_in":
                        await self.recon()
                        await self.send({"t": "done", "enc": await self.export()})
                    else:
                        await self.send({"t": "status", "text": "Время вышло, браузер закрыт", "final": True})
                    log.info("итог: %s", result)
                else:
                    log.info("клиент отключился")
            finally:
                reader.cancel()
                watcher.cancel()
                for t in extra:
                    t.cancel()
                log.info("пик RSS браузера %.0f МБ, кадров %d, %.0f с",
                         self.peak_rss, self.frames, time.monotonic() - started)
                await browser.close()


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz():
    return "ok"


@app.post("/logout")
async def session_logout(payload: dict, key: str | None = None):
    """Выйти на стороне Яндекса с сессией из тела запроса. Под ничего не хранит, стирать нечего."""
    if not key_ok(key):
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        state = session_state(payload)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if busy.locked():
        return JSONResponse({"error": "занято"}, status_code=409)
    async with busy:
        try:
            yu = next((c["value"] for c in state["cookies"] if c["name"] == "yandexuid"), "")
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(channel="chromium", args=["--disable-dev-shm-usage"])
                context = await browser.new_context(storage_state=state, **session_context_args(browser))
                page = await context.new_page()
                await page.goto(f"https://passport.yandex.ru/passport?mode=logout&yu={yu}", wait_until="domcontentloaded")
                await page.wait_for_timeout(4000)
                await browser.close()
        except Exception:
            log.warning("выход на стороне Яндекса не удался")
            return JSONResponse({"error": "выход не удался"}, status_code=502)
        log.info("выход на стороне Яндекса выполнен")
    return {"ok": True}


async def apply_geo(state: dict, campaign_id: str, group_ids: list[str], segments: list[dict]) -> list[dict]:
    """Записать точки «регион на карте» во все группы через сессию. segments: [{lat, lon, radius_m, name}].

    На сохранении каждой группы перехватываем UpdateUnifiedAdGroups и подменяем hyperlocalGeoSegments на наши координаты —
    так группа сохраняется сразу с нужными точками. Только тестовый кабинет; реальное действие, см. гейт Т-0.
    """
    segs = [{
        "segmentType": "REGULAR",
        "points": [{"latitude": float(s["lat"]), "longitude": float(s["lon"])}],
        "radius": str(int(s["radius_m"])),
        "name": s.get("name") or "Точка на карте",
    } for s in segments]
    results = []

    async def route(r):
        req = r.request
        if req.method == "POST" and "UpdateUnifiedAdGroups" in req.url:
            try:
                body = json.loads(req.post_data)
                for g in body["variables"]["unifiedUpdateInput"]:
                    g["hyperlocalGeoSegments"] = segs
                    g["regionIds"] = None
                await r.continue_(post_data=json.dumps(body))
                return
            except Exception:
                pass
        await r.continue_()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chromium", args=["--disable-dev-shm-usage"])
        context = await browser.new_context(storage_state=state, **session_context_args(browser))
        await context.route("**/grid/api*", route)
        page = await context.new_page()
        for gid in group_ids:
            try:
                await page.goto(f"https://direct.yandex.ru/dna/groups-edit/?campaigns-ids={campaign_id}&groups-ids={gid}",
                                wait_until="domcontentloaded")
                await page.wait_for_timeout(4000)
                await page.get_by_text("Указать регион на карте", exact=False).first.click()
                await page.wait_for_timeout(1500)
                await page.get_by_role("button", name="Выбрать на карте").first.click()
                await page.wait_for_timeout(3500)
                await page.mouse.click(900, 500)
                await page.wait_for_timeout(2000)
                await page.get_by_role("button", name="Применить").first.click()
                await page.wait_for_timeout(2000)
                async with page.expect_response(lambda x: "UpdateUnifiedAdGroups" in x.url, timeout=25000) as ri:
                    await page.get_by_role("button", name="Сохранить изменения").first.click()
                ok = (await (await ri.value).json()).get("success", False)
                results.append({"group": gid, "ok": bool(ok)})
            except Exception as e:
                results.append({"group": gid, "ok": False, "error": type(e).__name__})
            await page.wait_for_timeout(1500)
        await browser.close()
    log.info("регион на карте: %d групп, успешно %d", len(results), sum(1 for r in results if r["ok"]))
    return results


@app.post("/geo/apply")
async def geo_apply(payload: dict, key: str | None = None):
    if not key_ok(key):
        return JSONResponse({"error": "not found"}, status_code=404)
    campaign_id = str(payload.get("campaign_id") or "")
    group_ids = [str(g) for g in (payload.get("group_ids") or [])]
    segments = payload.get("segments") or []
    if not (campaign_id and group_ids and segments):
        return JSONResponse({"error": "нужны campaign_id, group_ids, segments"}, status_code=400)
    try:
        state = session_state(payload)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if busy.locked():
        return JSONResponse({"error": "занято"}, status_code=409)
    async with busy:
        try:
            results = await apply_geo(state, campaign_id, group_ids, segments)
            return {"results": results, "ok": all(r["ok"] for r in results)}
        except Exception as e:
            log.exception("apply_geo упал")
            return JSONResponse({"error": str(e)}, status_code=500)


@app.websocket("/ws")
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
