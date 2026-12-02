"""Сравнение моделей на всей цепочке «сайт → профиль → фразы».

uv run --env-file .env python -m scripts.compare_models URL [--city "Москва, Питер"] [модель ...]
"""

import argparse
import asyncio
import json

from app import keywords, profile, site, websearch
from app.db import init_db
from app.errors import UserError


async def main(url: str, city: str | None, models: list[str]) -> None:
    init_db()  # кэш Вордстата
    text, pages = await site.read_site(site.normalize_url(url))
    web = await websearch.find(url, text)
    print(f"##### {url}: {len(text)} символов, сниппетов из открытых источников {len(web)}")
    for model in models:
        try:
            r = await profile.build(text, pages, model, web)
            if city:
                r.data["city"] = city
            items = [i for k in profile.SECTIONS for i in r.data[k]]
            ok = sum(i["basis"] == "site" for i in items)
            print(f"\n=== {model}: профиль {r.seconds:.1f} с, токены {r.input_tokens}/{r.output_tokens}, "
                  f"пунктов {len(items)}, подтверждено сайтом {ok}")
            print("город:", r.data["city"])
            for key, title in profile.SECTIONS.items():
                for i in r.data[key]:
                    print(f"  {title} [{i['basis']}]: {i['value']}")
            print(json.dumps(await keywords.collect(r.data, model=model), ensure_ascii=False, indent=1))
        except UserError as e:
            print(f"=== {model}: ошибка: {e}")


p = argparse.ArgumentParser()
p.add_argument("url")
p.add_argument("--city")
p.add_argument("models", nargs="*", default=["gpt-6.1-sol", "gpt-6-luna"])
a = p.parse_args()
asyncio.run(main(a.url, a.city, a.models or ["gpt-6.1-sol", "gpt-6-luna"]))
