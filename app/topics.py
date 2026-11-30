"""Тематики с ограничениями Директа. Проверяет код по описанию, которое подтвердил владелец.

Правила: yandex.ru/support/direct/ru/moderation/restricted-categories, categories/alcohol, categories/smoking.
"""

import re

ITEM = r"\b(?:"
# слова, которых не должно быть в объявлениях и запросах; формы перечислены, чтобы не задеть «винегрет» и «виноград»
WORDS = {
    "алкоголь": r"алкогол\w*|вин(?:о|а|у|ом|е)?|винн(?:ый|ая|ое|ые|ую|ой) (?:бар|карт\w+|погреб\w*|магазин\w*)|пив(?:о|а|у|ом|е)|"
                r"пивн(?:ой|ая|ые) (?:бар\w*|магазин\w*|карт\w+)|водк\w+|коньяк\w*|виски|шампанск\w+|ликёр\w*|ликер\w*|"
                r"текил\w+|бренди|вермут\w*|просекко|сидр\w*|самогон\w*",
    "табак и кальяны": r"табак\w*|табач\w+|кальян\w*|сигар\w+|вейп\w*|никотин\w*",
    "азартные игры": r"казино|букмекер\w*|покер\w*|азартн\w+ игр\w+|игров\w+ автомат\w*|ставк\w+ на спорт",
    "оружие": r"оружи\w+|огнестрел\w+|боеприпас\w*",
    "наркотики": r"наркотик\w*|наркотическ\w+|психотропн\w+",
    "криптовалюта": r"криптовалют\w*",
    "рецептурные лекарства": r"рецептурн\w+ (?:лекарств\w+|препарат\w*)",
}
FORBIDDEN = {k: re.compile(ITEM + v + r")\b", re.I) for k, v in WORDS.items()}
# страница сайта про запрещённый товар: подпись может быть нейтральной, адрес — нет
SLUG = re.compile(r"(?:^|[#/_-])(?:vino|wine|pivo|beer|alko\w*|alcohol\w*|bar-?menu|kalyan\w*|hookah\w*|tabak\w*|tobacco|vape\w*)(?:[#/_.-]|$)", re.I)
# разрешено с документами: кампанию готовим, но предупреждаем
LICENSED = {k: re.compile(ITEM + v + r")", re.I) for k, v in {
    "медицинские услуги": r"медицин|стоматолог|клиник|косметолог|хирург|массаж лечебн|лечебн\w+ массаж",
    "лекарства": r"лекарств|аптек",
    "БАД": r"бады?\b|биологически активн|биодобав|пищев\w+ добавк",
    "финансовые услуги": r"кредит|займ|заём|ломбард|страхован|инвестиц|ипотек",
    "долевое строительство": r"долев|новострой",
}.items()}


def forbidden(text: str) -> str | None:
    return next((k for k, r in FORBIDDEN.items() if r.search(text)), None)


def page_ok(page: dict) -> bool:
    return not forbidden(page["label"]) and not SLUG.search(page["url"].split("//", 1)[-1].partition("/")[2])


def _values(prof: dict, *keys: str) -> list[str]:
    return [i["value"] for k in keys for i in prof.get(k, [])]


def stop(prof: dict) -> str | None:
    """Почему этот бизнес нельзя рекламировать в Директе. Владелец может поправить описание, если мы ошиблись."""
    services = _values(prof, "services")
    found = [forbidden(x) for x in services]
    # бар и ресторан с алкоголем рекламировать можно, поэтому по занятию останавливаем только остальное
    main = next((t for x in _values(prof, "activity") if (t := forbidden(x)) and t != "алкоголь"), None)
    topic = main or (found[0] if found and all(found) else None)
    return topic and (f"Директ не разрешает рекламу на тему «{topic}». Если это не основное занятие, "
                      "уберите его из описания и оставьте то, что хотите рекламировать.")


def warnings(prof: dict) -> list[str]:
    values = _values(prof, "activity", "services", "advantages", "offers")
    out = []
    banned = list(dict.fromkeys(t for x in values if (t := forbidden(x))))
    if banned:
        out.append(f"В описании есть: {', '.join(banned)}. Упоминать это в рекламе нельзя, поэтому в запросы и объявления не берём.")
    licensed = [k for k, r in LICENSED.items() if any(r.search(x) for x in values)]
    if licensed:
        out.append(f"Похоже на тему с ограничениями: {', '.join(licensed)}. Модерация Директа может попросить лицензию или другие документы.")
    return out
