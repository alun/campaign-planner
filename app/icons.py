"""Иконка объявления VK (specs/vk-ads.md, ВК-06): логотип или фавиконка сайта, иначе своя от владельца.

VK принимает иконку ровно 256×256, а показывает кружком 32–48 px. Фавиконку 16–32 px растягивать нельзя — будет мыло,
поэтому берём картинку не меньше MIN px (типичный apple-touch-icon — 120–180 px). Иконка хранится у бизнеса: она одна для всех планов.
"""

import io
import logging
import re
from html.parser import HTMLParser
from urllib.parse import urljoin

from PIL import Image as Pil
from PIL import UnidentifiedImageError
from sqlalchemy import update

from app import site
from app.db import Business, get_session
from app.errors import UserError

log = logging.getLogger("shoutout.icons")
SIZE, MIN = 256, 64
MAX_UPLOAD = 5_000_000
RELS = ("apple-touch-icon", "apple-touch-icon-precomposed", "icon", "shortcut icon")


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found: list[tuple[int, str]] = []  # (заявленный размер, адрес)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        rel = (a.get("rel") or "").lower().strip()
        if tag != "link" or rel not in RELS or not a.get("href") or (a.get("type") or "").endswith("svg+xml"):
            return
        sizes = [int(x) for x in re.findall(r"(\d+)x\d+", a.get("sizes") or "")]
        # apple-touch-icon без размера — обычно 180 px; обычная иконка без размера — обычно мелкая
        self.found.append((max(sizes) if sizes else 180 if rel.startswith("apple") else 32, a["href"]))


def candidates(page_url: str, html: str) -> list[str]:
    """Адреса возможных иконок, крупные первыми; в конце — стандартные пути."""
    p = _Links()
    p.feed(html)
    found = [urljoin(page_url, href) for _, href in sorted(p.found, key=lambda x: -x[0])]
    found += [urljoin(page_url, "/apple-touch-icon.png"), urljoin(page_url, "/favicon.ico")]
    return [u for u in dict.fromkeys(found) if u.startswith(("http://", "https://"))]


def square(data: bytes, small_ok: bool = False) -> bytes:
    """Иконка 256×256 PNG: прозрачное — на белом, вытянутое — дополняем белым по краям, а не обрезаем логотип."""
    try:
        src = Pil.open(io.BytesIO(data))
        if src.format == "ICO" and src.info.get("sizes"):
            src.size = max(src.info["sizes"])  # из .ico — самый крупный размер
        src.load()
    except (UnidentifiedImageError, OSError, ValueError, Pil.DecompressionBombError):
        raise UserError("Не удалось открыть картинку: нужен PNG, JPEG или ICO.")
    if min(src.size) < MIN and not small_ok:
        raise UserError(f"Картинка {src.width}×{src.height} слишком мелкая: нужна хотя бы {MIN}×{MIN}.")
    rgba = src.convert("RGBA")
    side = max(rgba.size)
    canvas = Pil.new("RGBA", (side, side), (255, 255, 255, 255))
    canvas.alpha_composite(rgba, ((side - rgba.width) // 2, (side - rgba.height) // 2))
    out = io.BytesIO()
    canvas.convert("RGB").resize((SIZE, SIZE), Pil.LANCZOS).save(out, "PNG")
    return out.getvalue()



async def find(url: str) -> tuple[bytes, str] | None:
    """Самая крупная подходящая иконка сайта: (PNG 256×256, адрес источника) или None."""
    try:
        page, html = await site.read_page(url)
    except UserError as e:
        log.info("icon %s: сайт не открылся: %s", url, e)
        return None
    for src in candidates(page, html)[:8]:
        try:
            return square(await site.read_image(src)), src
        except UserError as e:
            log.info("icon %s: %s", src, e)
        except Exception as e:  # сеть, редиректы, битый файл — пробуем следующую
            log.info("icon %s: %s", src, type(e).__name__)
    return None


def keep(business_id: int, png: bytes | None, source: str) -> None:
    with get_session() as s:
        s.execute(update(Business).where(Business.id == business_id).values(icon=png, icon_from=source))
        s.commit()


async def find_for(b: Business) -> bool:
    """Поиск иконки на сайте бизнеса; отметка «искали» остаётся и при неудаче — чтобы не искать на каждом плане."""
    got = await find(b.url)
    keep(b.id, got[0] if got else None, got[1] if got else "not_found")
    return bool(got)
