"""Чтение сайта бизнеса. Адрес вводит пользователь, поэтому внутренние адреса запрещены (SSRF)."""

import asyncio
import ipaddress
import logging
import re
import socket
from html.parser import HTMLParser
from urllib.parse import unquote, urldefrag, urljoin, urlsplit, urlunsplit

import httpx

from app.config import settings
from app.errors import UserError

log = logging.getLogger("shoutout.site")

MAX_BYTES = 2_000_000
MAX_IMAGE_BYTES = 15_000_000  # фотографии с сайта бывают крупными: обрезанный файл не откроется
MAX_PAGES = 6
MAX_CHARS = 60_000
MAX_LINKS = 60
MAX_ANCHORS = 20
HINTS = ("price", "cen", "uslug", "service", "menu", "kontakt", "contact", "about", "o-nas", "dostavka", "akci",
         "цен", "услуг", "меню", "контакт", "о нас", "достав", "акци")


def normalize_url(raw: str) -> str:
    raw = raw.strip()
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        parts, port = urlsplit(""), None
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or port not in (None, 80, 443):
        raise UserError("Проверьте адрес сайта. Он должен выглядеть так: https://moy-salon.ru")
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))


# Запасной DNS по HTTPS: DNS хостинга иногда не может достучаться до DNS-серверов российских зон (так было с 2-berega.ru)
DOH = ("https://dns.google/resolve", "https://cloudflare-dns.com/dns-query")


async def _doh(host: str) -> list[str]:
    for url in DOH:
        try:
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                resp = await client.get(url, params={"name": host, "type": "A"}, headers={"Accept": "application/dns-json"})
            ips = [a["data"] for a in resp.json().get("Answer", []) if a.get("type") == 1]
        except (httpx.HTTPError, ValueError, KeyError):
            continue
        if ips:
            log.info("site %s: адрес получен через DNS по HTTPS", host)
            return ips
    return []


async def _public_ip(host: str) -> str:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
        ips = [i[4][0] for i in infos]
    except UnicodeError:
        ips = []
    except socket.gaierror:
        ips = await _doh(host)
    if not ips:
        raise UserError("Сайт не найден. Проверьте адрес или заполните описание вручную.")
    if not ips or not all(ipaddress.ip_address(ip).is_global for ip in ips):
        raise UserError("Этот адрес недоступен из интернета. Укажите публичный адрес сайта.")
    return next((ip for ip in ips if ":" not in ip), ips[0])


class Refused(UserError):
    """Сайт ответил кодом, похожим на блокировку по адресу: через прокси может открыться."""


BLOCKED = {401, 403, 407, 429, 451}
_via_proxy: set[str] = set()  # сайты, которые напрямую не открылись, а через прокси открылись


async def _get(url: str, image: bool = False) -> tuple[str, str | bytes]:
    """Сначала напрямую; если сайт не ответил или похоже закрыл доступ, через SITE_PROXY (например, прокси в России).
    image — картинка (иконка сайта): вернуть байты, а не HTML."""
    host = urlsplit(normalize_url(url)).hostname
    proxy = settings.site_proxy
    if proxy and host in _via_proxy:
        return await _fetch(url, proxy, image)
    try:
        return await _fetch(url, None, image)
    except (Refused, httpx.HTTPError) as e:
        if not proxy:
            raise
        log.info("site %s: напрямую не открылся (%s), пробуем через прокси", host, type(e).__name__)
        try:
            result = await _fetch(url, proxy, image)
        except (UserError, httpx.HTTPError) as again:
            log.info("site %s: через прокси тоже нет (%s)", host, type(again).__name__)
            raise e
        _via_proxy.add(host)
        return result


async def _fetch(url: str, proxy: str | None, image: bool = False) -> tuple[str, str | bytes]:
    """Итоговый адрес и HTML. Напрямую соединяемся с проверенным IP; через прокси адрес разрешает прокси,
    но имя всё равно проверяем: внутренние адреса не открываем. Каждый редирект проверяется заново."""
    for _ in range(5):
        url = normalize_url(url)
        parts = urlsplit(url)
        host = parts.hostname.encode("idna").decode()
        ip = await _public_ip(host)
        netloc = f"[{ip}]" if ":" in ip else ip
        if parts.port:
            netloc += f":{parts.port}"
        target, extra = urlunsplit((parts.scheme, netloc, parts.path, parts.query, "")), {"sni_hostname": host}
        if proxy:
            target, extra = url, {}
        async with httpx.AsyncClient(timeout=20 if proxy else 15, trust_env=False, proxy=proxy) as client:
            async with client.stream(
                "GET", target, headers={"Host": host, "User-Agent": "Mozilla/5.0 (compatible; SiteReader/1.0)",
                                 "Accept-Language": "ru-RU,ru;q=0.9"},
                extensions=extra,
            ) as resp:
                if resp.is_redirect:
                    url = urljoin(url, resp.headers.get("location", ""))
                    continue
                if resp.status_code in BLOCKED or resp.status_code >= 500:
                    raise Refused(f"Сайт не пустил нас (код {resp.status_code}). Проверьте адрес или заполните описание вручную.")
                kind = resp.headers.get("content-type", "")
                wrong = ("html" in kind or kind.startswith("text/")) if image else "html" not in (kind or "html")
                if resp.status_code != 200 or wrong:
                    raise UserError(f"Сайт ответил кодом {resp.status_code} или не отдал страницу. "
                                    "Проверьте адрес или заполните описание вручную.")
                body = b""
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > (MAX_IMAGE_BYTES if image else MAX_BYTES):
                        if image:
                            raise UserError("Картинка слишком большая.")
                        break
                if image:
                    return url, body
                try:
                    return url, body.decode(resp.charset_encoding or "utf-8", "replace")
                except LookupError:
                    return url, body.decode("utf-8", "replace")
    raise UserError("Сайт слишком много раз перенаправляет. Укажите конечный адрес.")


class _Parser(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template"}

    def __init__(self) -> None:
        super().__init__()
        self.skip = 0
        self.text: list[str] = []
        self.links: list[list[str]] = []
        self.in_link = False
        self.ids: set[str] = set()
        self.images: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.images += _image_urls(tag, a)
        self.ids |= {a["id"]} if a.get("id") else set()
        self.ids |= {a["name"]} if tag == "a" and a.get("name") else set()
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "a" and a.get("href"):
            self.links.append([a["href"], ""])
            self.in_link = True
            if a["href"].startswith("tel:"):
                self.text.append(a["href"][4:])
        elif tag == "meta" and a.get("name") == "description" and a.get("content"):
            self.text.append(a["content"])

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag == "a":
            self.in_link = False

    def handle_data(self, data):
        data = " ".join(data.split())
        if data and not self.skip:
            self.text.append(data)
            if self.in_link:
                self.links[-1][1] += " " + data


def parse_html(html: str) -> tuple[str, list[list[str]]]:
    p = _Parser()
    p.feed(html)
    return "\n".join(p.text), p.links


def inner_links(start: str, links: list[list[str]]) -> list[dict]:
    """Страницы того же сайта с подписями ссылок: из них выбирается посадочная для группы."""
    out: dict[str, str] = {}
    for href, label in links:
        try:
            full = normalize_url(urljoin(start, href))
        except (UserError, ValueError):
            continue
        label = " ".join(label.split())[:80]
        if urlsplit(full).hostname == urlsplit(start).hostname and full.rstrip("/") != start.rstrip("/") and label:
            out.setdefault(full, label)
    return [{"url": u, "label": t} for u, t in list(out.items())[:MAX_LINKS]]


def section_ids(html: str) -> set[str]:
    p = _Parser()
    p.feed(html)
    return p.ids


def sections(start: str, links: list[list[str]], ids: set[str]) -> list[dict]:
    """Разделы самой главной страницы (#price): на одностраничном сайте быстрые ссылки ведут на них."""
    out: dict[str, str] = {}
    for href, label in links:
        try:
            full, frag = urldefrag(urljoin(start, href.strip()))
        except ValueError:
            continue
        label = " ".join(label.split())[:80]
        if full.rstrip("/") == start.rstrip("/") and unquote(frag) in ids and label and not set(frag) & set(" |#"):
            out.setdefault(f"{start}#{frag}", label)
    return [{"url": u, "label": t} for u, t in list(out.items())[:MAX_ANCHORS]]


async def opens(url: str) -> bool:
    """Страница открывается, не уводит на другой сайт или на главную, а раздел из адреса на ней есть."""
    frag = unquote(urldefrag(url)[1])
    for attempt in range(2):  # разовый сбой не должен лишать группу страницы
        try:
            final, html = await _get(url)
            break
        except (UserError, httpx.HTTPError):
            if attempt:
                return False
    if frag and frag not in section_ids(html):
        return False
    a, b = urlsplit(url), urlsplit(normalize_url(final))
    return a.hostname.removeprefix("www.") == b.hostname.removeprefix("www.") and (b.path != "/" or a.path == "/")


async def _crawl(url: str) -> tuple[str, list[list[str]], set[str], list[tuple[str, str]]]:
    """Главная и несколько полезных страниц (цены, услуги, контакты): адрес главной, её ссылки и разделы, все страницы."""
    try:
        start, html = await _get(url)
    except httpx.HTTPError:
        raise UserError("Сайт не открылся. Проверьте адрес или заполните описание вручную.")
    links = parse_html(html)[1]
    pages = [(start, html)]
    seen, todo = {start.rstrip("/")}, []
    for href, label in links:
        try:
            full = normalize_url(urljoin(start, href))
        except (UserError, ValueError):
            continue
        same = urlsplit(full).hostname == urlsplit(start).hostname
        if same and full.rstrip("/") not in seen and any(h in (href + label).lower() for h in HINTS):
            seen.add(full.rstrip("/"))
            todo.append(full)
    for page in todo[: MAX_PAGES - 1]:
        try:
            pages.append(await _get(page))
        except (UserError, httpx.HTTPError):
            continue
    return start, links, section_ids(html), pages


async def read_site(url: str) -> tuple[str, list[dict]]:
    """Текст главной и нескольких полезных страниц (цены, услуги, контакты) и ссылки с главной."""
    start, links, ids, pages = await _crawl(url)
    texts = [(u, parse_html(h)[0]) for u, h in pages]
    result = "\n\n".join(f"### {u}\n{t}" for u, t in texts)[:MAX_CHARS]
    if sum(len(t) for _, t in texts) < 200:
        raise UserError("На сайте почти нет текста, который можно прочитать. Заполните описание вручную.")
    return result, inner_links(start, links) + sections(start, links, ids)


async def read_image(url: str) -> bytes:
    """Картинка с сайта клиента (иконка) — с теми же проверками адреса и прокси, что и страницы."""
    return (await _get(url, image=True))[1]


async def read_page(url: str) -> tuple[str, str]:
    """Итоговый адрес и HTML одной страницы."""
    return await _get(url)


IMAGE_ATTRS = ("src", "data-src", "data-lazy-src", "data-original", "data-bg", "data-background")
_CSS_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)")


def _largest(srcset: str) -> str | None:
    """Самый крупный вариант из srcset: «a.jpg 480w, b.jpg 1200w»."""
    best, size = None, -1.0
    for part in srcset.split(","):
        bits = part.split()
        if not bits:
            continue
        try:
            n = float(bits[1][:-1]) if len(bits) > 1 and bits[1][-1] in "wx" else 0.0
        except ValueError:
            n = 0.0
        if n > size:
            best, size = bits[0], n
    return best


def _image_urls(tag: str, a: dict) -> list[str]:
    out = []
    if tag in ("img", "source"):
        for key in ("srcset", "data-srcset"):
            if a.get(key):
                out.append(_largest(a[key]))
        out += [a[k] for k in IMAGE_ATTRS if a.get(k)]
    elif tag == "meta" and (a.get("property") or a.get("name")) in ("og:image", "twitter:image") and a.get("content"):
        out.append(a["content"])
    elif tag == "link" and a.get("rel") == "image_src" and a.get("href"):
        out.append(a["href"])
    if a.get("style") and "url(" in a["style"]:
        out += _CSS_URL.findall(a["style"])
    return [u.strip() for u in out if u and not u.strip().startswith("data:")]


_SIZE_HINT = re.compile(r"[-_@.]?(\d{2,4})[x×](\d{2,4})(?:@(\d)x)?")


def _size_hint(url: str) -> tuple[int, int] | None:
    """Размер из имени файла: CDN кладут варианты одной картинки как «id-450x325@2x.jpeg»."""
    found = _SIZE_HINT.findall(urlsplit(url).path)
    if not found:
        return None
    w, h, scale = found[-1]
    k = int(scale or 1)
    return int(w) * k, int(h) * k


def _variant_key(url: str) -> str:
    path = urlsplit(url).path
    return _SIZE_HINT.sub("", path.rsplit(".", 1)[0]) + "?" + urlsplit(url).netloc


def pick_images(found: list[str], min_side: int) -> list[str]:
    """Из вариантов одной картинки — самый крупный; заведомо мелкие по имени файла отбрасываем ещё до скачивания."""
    best: dict[str, tuple[float, str]] = {}
    for u in found:
        size = _size_hint(u)
        if size and min(size) < min_side:
            continue
        area = size[0] * size[1] if size else float("inf")  # без размера в имени — скорее всего оригинал
        key = _variant_key(u)
        if key not in best or area > best[key][0]:
            best[key] = (area, u)
    return [u for _, u in best.values()]


async def image_urls(url: str, min_side: int = 0) -> list[str]:
    """Адреса картинок с главной и полезных страниц сайта: по одному на картинку, в порядке появления."""
    pages = (await _crawl(url))[3]
    out: dict[str, None] = {}
    for page, html in pages:
        p = _Parser()
        p.feed(html)
        for src in p.images:
            try:
                full = normalize_url(urljoin(page, src))
            except (UserError, ValueError):
                continue
            if not urlsplit(full).path.lower().endswith((".svg", ".ico", ".gif")):
                out.setdefault(full, None)
    return pick_images(list(out), min_side)
