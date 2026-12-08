"""Чтение сайта бизнеса. Адрес вводит пользователь, поэтому внутренние адреса запрещены (SSRF)."""

import asyncio
import ipaddress
import logging
import socket
from html.parser import HTMLParser
from urllib.parse import unquote, urldefrag, urljoin, urlsplit, urlunsplit

import httpx

from app.config import settings
from app.errors import UserError

log = logging.getLogger("shoutout.site")

MAX_BYTES = 2_000_000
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
                    if len(body) > MAX_BYTES:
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

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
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


async def read_site(url: str) -> tuple[str, list[dict]]:
    """Текст главной и нескольких полезных страниц (цены, услуги, контакты) и ссылки с главной."""
    try:
        start, html = await _get(url)
    except httpx.HTTPError:
        raise UserError("Сайт не открылся. Проверьте адрес или заполните описание вручную.")
    text, links = parse_html(html)
    anchors = sections(start, links, section_ids(html))
    pages = [(start, text)]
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
            final, html = await _get(page)
            pages.append((final, parse_html(html)[0]))
        except (UserError, httpx.HTTPError):
            continue
    result = "\n\n".join(f"### {u}\n{t}" for u, t in pages)[:MAX_CHARS]
    if sum(len(t) for _, t in pages) < 200:
        raise UserError("На сайте почти нет текста, который можно прочитать. Заполните описание вручную.")
    return result, inner_links(start, links) + anchors


async def read_image(url: str) -> bytes:
    """Картинка с сайта клиента (иконка) — с теми же проверками адреса и прокси, что и страницы."""
    return (await _get(url, image=True))[1]


async def read_page(url: str) -> tuple[str, str]:
    """Итоговый адрес и HTML одной страницы."""
    return await _get(url)
