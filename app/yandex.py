"""Яндекс ID (OAuth) и минимальные вызовы API Директа и Метрики."""

from urllib.parse import urlencode

import httpx

from app.config import settings

AUTHORIZE_URL = "https://oauth.yandex.ru/authorize"
TOKEN_URL = "https://oauth.yandex.ru/token"
USERINFO_URL = "https://login.yandex.ru/info"
DIRECT_API = "https://api.direct.yandex.com/json/v5"
METRIKA_API = "https://api-metrika.yandex.net"

class YandexError(Exception):
    pass


def authorize_url(state: str, force_confirm: bool = False) -> str:
    """Без scope Яндекс запрашивает все права приложения: Директ, Метрику и Аудитории.

    Один набор прав и для входа, и для подключения кабинета: у приложения не бывает двух рабочих
    токенов с разными правами, урезанный токен входа мог бы испортить сохранённый токен кабинета.
    """
    params = {
        "response_type": "code",
        "client_id": settings.yandex_client_id,
        "redirect_uri": settings.yandex_redirect_uri,
        "state": state,
    }
    if force_confirm:
        params["force_confirm"] = "yes"
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


async def exchange_code(code: str) -> dict:
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": settings.yandex_client_id,
                "client_secret": settings.yandex_client_secret,
            },
        )
    data = resp.json()
    if resp.status_code != 200 or "access_token" not in data:
        raise YandexError(data.get("error_description") or data.get("error") or f"HTTP {resp.status_code}")
    return data


async def user_info(access_token: str) -> dict:
    """id и login отдаются по токену любого сервиса; имя и почта — только с правами login:*, которых нет."""
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(
            USERINFO_URL, params={"format": "json"}, headers={"Authorization": f"OAuth {access_token}"}
        )
    if resp.status_code != 200:
        raise YandexError(f"Яндекс ID вернул HTTP {resp.status_code}")
    return resp.json()


async def direct_call(access_token: str, service: str, method: str, params: dict) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{DIRECT_API}/{service}",
            json={"method": method, "params": params},
            headers={"Authorization": f"Bearer {access_token}", "Accept-Language": "ru"},
        )
    data = resp.json()
    if "error" in data:
        err = data["error"]
        raise YandexError(f"Директ: {err.get('error_string')} — {err.get('error_detail')} (код {err.get('error_code')})")
    return data["result"]


async def direct_client(access_token: str) -> dict:
    result = await direct_call(
        access_token, "clients", "get", {"FieldNames": ["ClientId", "Login", "Currency", "ClientInfo"]}
    )
    return result["Clients"][0]


def campaign_label(c: dict) -> str:
    """Черновик и модерация важнее включённости: до одобрения показов нет."""
    by_status = {"DRAFT": "Черновик", "MODERATION": "На модерации", "REJECTED": "Отклонена модерацией"}
    by_state = {"ON": "Включена", "OFF": "Не показывается", "SUSPENDED": "На паузе", "ENDED": "Закончилась",
                "ARCHIVED": "В архиве", "CONVERTED": "В архиве"}
    if c.get("State") in ("ARCHIVED", "CONVERTED"):
        return by_state[c["State"]]
    return by_status.get(c.get("Status")) or by_state.get(c.get("State")) or "Неизвестно"


async def direct_campaigns(access_token: str) -> list[dict]:
    result = await direct_call(
        access_token,
        "campaigns",
        "get",
        {"SelectionCriteria": {}, "FieldNames": ["Id", "Name", "Type", "State", "Status"]},
    )
    return [{**c, "label": campaign_label(c)} for c in result.get("Campaigns", [])]


async def metrika_goals(access_token: str, counter: int) -> list[dict]:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(f"{METRIKA_API}/management/v1/counter/{counter}/goals",
                                headers={"Authorization": f"OAuth {access_token}"})
    if resp.status_code != 200:
        raise YandexError(f"Метрика вернула HTTP {resp.status_code}")
    return [{"id": g["id"], "name": g["name"]} for g in resp.json().get("goals", []) if g.get("status", "Active") == "Active"]


async def metrika_counters(access_token: str) -> list[dict]:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{METRIKA_API}/management/v1/counters",
            headers={"Authorization": f"OAuth {access_token}"},
        )
    if resp.status_code != 200:
        raise YandexError(f"Метрика вернула HTTP {resp.status_code}")
    return resp.json().get("counters", [])
