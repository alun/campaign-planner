"""Проверка концепции Т-1: вход в Яндекс через трансляцию браузера (specs/remote-browser-poc.md).

Chromium без экрана на сервере, кадры через CDP Page.startScreencast по WebSocket в <canvas>, ввод обратно
через Input.dispatch*. После входа storage_state шифруется TOKEN_ENCRYPTION_KEY и пишется в POC_SESSION_DIR.
Куки, адреса страниц и содержимое сессии в журнал не пишутся.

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
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import httpx
import psutil
from cryptography.fernet import Fernet
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from playwright.async_api import BrowserContext, CDPSession, Page, async_playwright

POC_KEY = os.environ["POC_KEY"]
FERNET = Fernet(os.environ["TOKEN_ENCRYPTION_KEY"].encode())
SESSION_DIR = Path(os.environ.get("POC_SESSION_DIR", "private/poc-sessions"))
START_URL = "https://passport.yandex.ru/auth?retpath=https://direct.yandex.ru/"
LOGIN_TIMEOUT = 600  # секунд без входа — браузер закрывается
MAX_FPS = 15
JPEG_QUALITY = 60
SETTLE_AFTER_LOGIN = 15  # секунд ждём перехода в Директ после появления Директа
# Разведка «регион на карте» (Т-5, только чтение): id тестовой кампании и группы, если известны
RECON_CAMPAIGN = os.environ.get("POC_RECON_CAMPAIGN", "")
RECON_GROUP = os.environ.get("POC_RECON_GROUP", "")

MOUSE_FIELDS = {"type", "x", "y", "button", "buttons", "clickCount", "deltaX", "deltaY", "modifiers"}
KEY_FIELDS = {"type", "key", "code", "windowsVirtualKeyCode", "modifiers", "text", "unmodifiedText", "commands"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("poc")
app = FastAPI()
busy = asyncio.Lock()  # один браузер на весь процесс
QR_PAGE = (Path(__file__).parent / "qr.html").read_text(encoding="utf-8")        # вход по QR (по умолчанию)
FULL_PAGE = (Path(__file__).parent / "login.html").read_text(encoding="utf-8")   # трансляция с мышью (mode=full)
SETTINGS_PAGE = (Path(__file__).parent / "settings.html").read_text(encoding="utf-8")  # статус сессии, вход, выход
GEO_PAGE = (Path(__file__).parent / "geo.html").read_text(encoding="utf-8")  # карта с меткой: регион на карте во все группы
GEO_QUERY = json.loads((Path(__file__).parent / "gfe_query.json").read_text(encoding="utf-8"))  # внутренний GroupsForEdit для чтения точки


async def read_geo(campaign_id: str, group_ids: list[str]) -> list[dict]:
    """Прочитать текущие точки «регион на карте» по группам через сессию (httpx + csrf из куки, без браузера)."""
    f = latest_session()
    if not f:
        raise RuntimeError("нет сессии")
    state = json.loads(FERNET.decrypt(f.read_bytes()))
    cookies = {c["name"]: c["value"] for c in state["cookies"] if c["domain"].endswith("yandex.ru")}
    csrf = cookies.get("_direct_csrf_token", "")
    login = (cookies.get("yandex_login") or "").replace(".", "-").lower()
    body = json.loads(json.dumps(GEO_QUERY))  # копия шаблона
    for k in ("adGroupsInput", "adGroupAccessInput"):
        body["variables"][k]["filter"]["adGroupIdIn"] = group_ids
        body["variables"][k]["filter"]["campaignIdIn"] = [campaign_id]
    body["variables"]["login"] = login
    headers = {"content-type": "application/json", "x-csrf-token": csrf, "x-operation-name": "GroupsForEdit",
               "x-operation-transport": "graphql", "x-direct-api": "1", "x-operation-type": "query"}
    url = f"https://direct.yandex.ru/web-api/grid/api?operationName=GroupsForEdit&ulogin={login}"
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(url, headers=headers, cookies=cookies, content=json.dumps(body))
    r.raise_for_status()

    def rowset(o):
        if isinstance(o, dict):
            if isinstance(o.get("rowset"), list):
                return o["rowset"]
            for v in o.values():
                found = rowset(v)
                if found is not None:
                    return found
        return None

    out = []
    for g in rowset(r.json()) or []:
        segs = []
        for s in g.get("hyperlocalGeoSegments") or []:
            p = (s.get("points") or [{}])[0]
            segs.append({"name": s.get("name"), "radius_m": int(s.get("radius") or 0),
                         "lat": p.get("latitude"), "lon": p.get("longitude")})
        out.append({"group": str(g.get("id")), "segments": segs})
    return out


def latest_session() -> Path | None:
    files = sorted(SESSION_DIR.glob("*.enc"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def session_context_args(browser) -> dict:
    ua = f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{browser.version} Safari/537.36"
    return dict(locale="ru-RU", timezone_id="Europe/Moscow", user_agent=ua, viewport={"width": 1280, "height": 900})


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

    async def save(self) -> str:
        state = await self.context.storage_state()
        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        path = SESSION_DIR / f"session-{time.strftime('%Y%m%d-%H%M%S')}.enc"
        path.write_bytes(FERNET.encrypt(json.dumps(state).encode()))
        path.chmod(0o600)
        log.info("сессия сохранена: %s, кук %d", path.name, len(state["cookies"]))
        return path.name

    # --- QR-вход и разведка ---

    async def goto_qr(self):
        """Открыть экран входа по QR-коду. Если не вышло — остаётся обычный экран, вход через mode=full."""
        await self.status("Открываем вход по QR-коду…")
        try:
            await self.page.wait_for_load_state("domcontentloaded")
        except Exception:
            pass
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
                for t in extra:
                    t.cancel()
                log.info("пик RSS браузера %.0f МБ, кадров %d, %.0f с",
                         self.peak_rss, self.frames, time.monotonic() - started)
                await browser.close()


@app.get("/poc/healthz", response_class=PlainTextResponse)
async def healthz():
    return "ok"


@app.get("/poc/session/export")
async def session_export(key: str | None = None):
    """Отдать текущую сессию (зашифрованный blob) приложению — оно кладёт её в БД. Содержимое не расшифровываем."""
    if not key_ok(key):
        return JSONResponse({"error": "not found"}, status_code=404)
    f = latest_session()
    if not f:
        return {"enc": None}
    return {"enc": base64.b64encode(f.read_bytes()).decode()}


@app.post("/poc/session/import")
async def session_import(payload: dict, key: str | None = None):
    """Положить сессию из БД в под (на каждый запуск задачи приложение шлёт свежую). Blob уже зашифрован тем же ключом."""
    if not key_ok(key):
        return JSONResponse({"error": "not found"}, status_code=404)
    enc = payload.get("enc")
    if not enc:
        return JSONResponse({"error": "нет enc"}, status_code=400)
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    path = SESSION_DIR / "imported.enc"
    path.write_bytes(base64.b64decode(enc))
    path.chmod(0o600)
    return {"ok": True}


@app.get("/poc/login", response_class=HTMLResponse)
async def login_page(key: str | None = None, mode: str | None = None):
    if not key_ok(key):
        return HTMLResponse("Not found", status_code=404)
    return FULL_PAGE if mode == "full" else QR_PAGE


@app.get("/poc/settings", response_class=HTMLResponse)
async def settings_page(key: str | None = None):
    if not key_ok(key):
        return HTMLResponse("Not found", status_code=404)
    return SETTINGS_PAGE


@app.get("/poc/status")
async def session_status(key: str | None = None):
    """Быстрый статус без браузера: есть ли сохранённая сессия и когда сохранена."""
    if not key_ok(key):
        return JSONResponse({"error": "not found"}, status_code=404)
    f = latest_session()
    if not f:
        return {"saved": False, "busy": busy.locked()}
    saved_at = datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    return {"saved": True, "saved_at": saved_at, "busy": busy.locked()}


@app.post("/poc/check")
async def session_check(key: str | None = None):
    """Проверка через браузер: открыть Директ и понять, действует ли сессия. Занимает единственный браузер."""
    if not key_ok(key):
        return JSONResponse({"error": "not found"}, status_code=404)
    f = latest_session()
    if not f:
        return {"result": "нет сессии"}
    if busy.locked():
        return JSONResponse({"result": "занято"}, status_code=409)
    async with busy:
        try:
            state = json.loads(FERNET.decrypt(f.read_bytes()))
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(channel="chromium", args=["--disable-dev-shm-usage"])
                context = await browser.new_context(storage_state=state, **session_context_args(browser))
                page = await context.new_page()
                await page.goto("https://direct.yandex.ru/dna/grid/campaigns/", wait_until="domcontentloaded")
                try:
                    await page.wait_for_load_state("networkidle", timeout=15000)
                except Exception:
                    pass
                host = urlparse(page.url).hostname or ""
                path = urlparse(page.url).path
                await browser.close()
            if not host.endswith("direct.yandex.ru"):
                result = "разлогинена"
            elif path.startswith("/wizard"):
                result = "вход есть, но Директ не подключён"
            else:
                result = "активна"
            log.info("проверка сессии: %s", result)
            return {"result": result, "checked_at": datetime.now().strftime("%H:%M:%S")}
        except Exception:
            log.exception("проверка сессии упала")
            return JSONResponse({"result": "ошибка проверки"}, status_code=500)


@app.post("/poc/logout")
async def session_logout(key: str | None = None):
    """Выйти: закрыть сессию на стороне Яндекса и удалить все сохранённые файлы."""
    if not key_ok(key):
        return JSONResponse({"error": "not found"}, status_code=404)
    f = latest_session()
    if not f:
        return {"ok": True, "note": "сессии не было"}
    if busy.locked():
        return JSONResponse({"error": "занято"}, status_code=409)
    async with busy:
        try:
            state = json.loads(FERNET.decrypt(f.read_bytes()))
            yu = next((c["value"] for c in state["cookies"] if c["name"] == "yandexuid"), "")
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(channel="chromium", args=["--disable-dev-shm-usage"])
                context = await browser.new_context(storage_state=state, **session_context_args(browser))
                page = await context.new_page()
                await page.goto(f"https://passport.yandex.ru/passport?mode=logout&yu={yu}", wait_until="domcontentloaded")
                await page.wait_for_timeout(4000)
                await browser.close()
        except Exception:
            log.warning("выход на стороне Яндекса не удался, файлы всё равно удаляем")
        finally:
            for p in SESSION_DIR.glob("*.enc"):
                p.unlink(missing_ok=True)
        log.info("сессия удалена по кнопке «Выйти»")
    return {"ok": True}


async def apply_geo(campaign_id: str, group_ids: list[str], segments: list[dict]) -> list[dict]:
    """Записать точки «регион на карте» во все группы через сессию. segments: [{lat, lon, radius_m, name}].

    На сохранении каждой группы перехватываем UpdateUnifiedAdGroups и подменяем hyperlocalGeoSegments на наши координаты —
    так группа сохраняется сразу с нужными точками. Только тестовый кабинет; реальное действие, см. гейт Т-0.
    """
    f = latest_session()
    if not f:
        raise RuntimeError("нет сессии")
    state = json.loads(FERNET.decrypt(f.read_bytes()))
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


@app.get("/poc/geo", response_class=HTMLResponse)
async def geo_page(key: str | None = None):
    if not key_ok(key):
        return HTMLResponse("Not found", status_code=404)
    return GEO_PAGE


@app.get("/poc/geo/current")
async def geo_current(key: str | None = None, campaign: str | None = None, groups: str | None = None):
    if not key_ok(key):
        return JSONResponse({"error": "not found"}, status_code=404)
    gids = [g for g in (groups or "").split(",") if g]
    if not (campaign and gids):
        return JSONResponse({"error": "нужны campaign и groups"}, status_code=400)
    try:
        return {"groups": await read_geo(campaign, gids)}
    except Exception as e:
        log.warning("чтение региона на карте не удалось: %s", type(e).__name__)
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/poc/geo/apply")
async def geo_apply(payload: dict, key: str | None = None):
    if not key_ok(key):
        return JSONResponse({"error": "not found"}, status_code=404)
    campaign_id = str(payload.get("campaign_id") or "")
    group_ids = [str(g) for g in (payload.get("group_ids") or [])]
    segments = payload.get("segments") or []
    if not (campaign_id and group_ids and segments):
        return JSONResponse({"error": "нужны campaign_id, group_ids, segments"}, status_code=400)
    if busy.locked():
        return JSONResponse({"error": "занято"}, status_code=409)
    async with busy:
        try:
            results = await apply_geo(campaign_id, group_ids, segments)
            return {"results": results, "ok": all(r["ok"] for r in results)}
        except Exception as e:
            log.exception("apply_geo упал")
            return JSONResponse({"error": str(e)}, status_code=500)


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
