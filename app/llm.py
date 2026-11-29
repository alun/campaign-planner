"""Языковая модель: OpenAI Responses API со строгой JSON-схемой. Модель задаётся в LLM_MODEL."""

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.config import settings
from app.errors import UserError

log = logging.getLogger("shoutout.llm")


@dataclass
class Result:
    data: dict
    seconds: float
    input_tokens: int
    output_tokens: int


def prompt(name: str) -> str:
    return (Path(__file__).parent / "prompts" / f"{name}.md").read_text()


def obj(**props) -> dict:
    """Объект строгой схемы: все поля обязательны, лишние запрещены."""
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def arr(items: dict) -> dict:
    return {"type": "array", "items": items}


STR = {"type": "string"}
INT = {"type": "integer"}


def extract(resp: dict) -> dict:
    if resp.get("status") != "completed":
        raise UserError("Модель не закончила ответ. Попробуйте ещё раз.")
    for item in resp.get("output", []):
        for part in item.get("content") or []:
            if part.get("type") == "refusal":
                raise UserError("Модель отказалась обрабатывать эти сведения. Заполните описание вручную.")
            if part.get("type") == "output_text":
                return json.loads(part["text"])
    raise UserError("Модель вернула пустой ответ. Попробуйте ещё раз.")


async def ask(prompt_name: str, user: str, schema: dict, model: str | None = None) -> Result:
    if not settings.openai_api_key:
        raise UserError("Не подключена языковая модель. Администратору сервиса нужно задать OPENAI_API_KEY.")
    body = {
        "model": model or settings.llm_model,
        "input": [{"role": "system", "content": prompt(prompt_name)}, {"role": "user", "content": user}],
        "text": {"format": {"type": "json_schema", "name": prompt_name, "schema": schema, "strict": True}},
        "store": False,
    }
    if settings.llm_reasoning:
        body["reasoning"] = {"effort": settings.llm_reasoning}
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            resp = await client.post(f"{settings.llm_base_url}/responses", json=body,
                                     headers={"Authorization": f"Bearer {settings.openai_api_key}"})
    except httpx.HTTPError as e:
        log.warning("llm request failed: %s", type(e).__name__)
        raise UserError("Языковая модель не отвечает. Попробуйте через несколько минут.")
    if resp.status_code != 200:
        log.warning("llm http %s: %s", resp.status_code, resp.text[:300])
        raise UserError("Языковая модель вернула ошибку. Попробуйте через несколько минут.")
    payload = resp.json()
    usage = payload.get("usage") or {}
    result = Result(extract(payload), time.monotonic() - started,
                    usage.get("input_tokens", 0), usage.get("output_tokens", 0))
    log.info("llm %s %s %.1fs in=%s out=%s", body["model"], prompt_name, result.seconds,
             result.input_tokens, result.output_tokens)
    return result
