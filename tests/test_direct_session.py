import asyncio
import base64
import json

import httpx

from app import direct_session


def _enc(csrf: str) -> str:
    state = {"cookies": [{"name": "_direct_csrf_token", "value": csrf, "domain": "direct.yandex.ru"},
                         {"name": "yandex_login", "value": "ivan.petrov", "domain": ".yandex.ru"},
                         {"name": "Session_id", "value": "s", "domain": ".yandex.ru"}]}
    return base64.b64encode(direct_session._fernet.encrypt(json.dumps(state).encode())).decode()


def test_stale_csrf_is_refreshed(monkeypatch):
    """Сохранённый CSRF устарел, а вход жив: берём свежий токен со страницы кампаний, а не говорим «нужен вход»."""
    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            logged_in = "Session_id=s" in req.headers.get("cookie", "")
            return httpx.Response(200, headers={"set-cookie": "_direct_csrf_token=fresh; Path=/"}) if logged_in else \
                httpx.Response(302, headers={"location": "https://passport.yandex.ru/auth"})
        if req.headers["x-csrf-token"] != "fresh":
            return httpx.Response(403, text="Invalid CSRF token")
        return httpx.Response(200, json={"data": {"reqId": "1"}})

    real = httpx.AsyncClient
    monkeypatch.setattr(direct_session.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handle), **kw))
    assert asyncio.run(direct_session.session_valid(_enc("stale")))
    state = json.loads(direct_session._fernet.decrypt(base64.b64decode(_enc("stale"))))
    state["cookies"] = [c for c in state["cookies"] if c["name"] != "Session_id"]
    logged_out = base64.b64encode(direct_session._fernet.encrypt(json.dumps(state).encode())).decode()
    assert not asyncio.run(direct_session.session_valid(logged_out))


def test_read_geo_with_stale_csrf(monkeypatch):
    """Карта читает текущую точку со свежим CSRF: с сохранённым токеном Директ отвечает 403 и карта не знала бы точку."""
    group = {"id": 5, "hyperlocalGeoSegments": [{"name": "Ломоносов", "radius": "3000",
                                                 "points": [{"latitude": 59.9, "longitude": 29.77}]}]}

    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, headers={"set-cookie": "_direct_csrf_token=fresh; Path=/"})
        if req.headers["x-csrf-token"] != "fresh":
            return httpx.Response(403, text="Invalid CSRF token")
        return httpx.Response(200, json={"data": {"client": {"adGroups": {"rowset": [group, {"id": 6}]}}}})

    real = httpx.AsyncClient
    monkeypatch.setattr(direct_session.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handle), **kw))
    assert asyncio.run(direct_session.read_geo(_enc("stale"), "1", ["5", "6"])) == [
        {"group": "5", "segments": [{"name": "Ломоносов", "radius_m": 3000, "lat": 59.9, "lon": 29.77}]},
        {"group": "6", "segments": []}]


def test_grid_retries_once_on_403(monkeypatch):
    """Токен протух между открытием и запросом: Grid сам берёт новый и повторяет — вызывающему думать не надо."""
    gets = []

    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            gets.append(1)
            return httpx.Response(200) if len(gets) == 1 else \
                httpx.Response(200, headers={"set-cookie": "_direct_csrf_token=fresh; Path=/"})
        if req.headers["x-csrf-token"] != "fresh":
            return httpx.Response(403, text="Invalid CSRF token")
        return httpx.Response(200, json={"data": {"reqId": "1"}})

    real = httpx.AsyncClient
    monkeypatch.setattr(direct_session.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handle), **kw))
    assert asyncio.run(direct_session.session_valid(_enc("stale")))
    assert len(gets) == 2
