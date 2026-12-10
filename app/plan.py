"""Раздел «Кампании»: список и новая кампания; план — бюджет → прогноз Директа и объявления → предпросмотр и правки."""

import logging
import secrets


from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app import ads, direct, direct_session, forecast, icons, images, jobs, keywords, platforms, profile, remote, telegram, topics
from app.business import outdated, own, read_form
from app.crypto import decrypt
from app.db import AdAccount, Business, Draft, Image, Plan, get_session
from app.errors import UserError
from app.web import current_user, error_page, render

log = logging.getLogger("shoutout.plan")
NAME_MAX = 100
router = APIRouter()


def recover() -> None:
    with get_session() as s:
        s.execute(update(Plan).where(Plan.state == "running").values(
            state="ready", error="Обработка прервалась. Попробуйте ещё раз."))
        s.execute(update(Draft).where(Draft.state == "running").values(
            state="failed", error=f"Сохранение прервалось. {direct.AGAIN}"))
        s.commit()


def _find(request: Request, plan_id: str) -> tuple[Plan, Business] | None:
    user = current_user(request)
    if not user or not plan_id.isalnum():
        return None
    with get_session() as s:
        found = s.execute(select(Plan, Business).join(Business, Plan.business_id == Business.id)
                          .where(Plan.public_id == plan_id, Business.user_id == user.id)).first()
    return (found[0], found[1]) if found else None


def _account(b: Business) -> AdAccount | None:
    with get_session() as s:
        return s.scalar(select(AdAccount).where(AdAccount.user_id == b.user_id))


def _draft(plan_id: int) -> Draft | None:
    with get_session() as s:
        return s.scalar(select(Draft).where(Draft.plan_id == plan_id))


def _banned(b: Business) -> str | None:
    """Описание и запросы могли появиться до проверки тематик или измениться после плана."""
    phrases = [p["phrase"] for g in b.keywords["groups"] for p in g["phrases"] if topics.forbidden(p["phrase"])]
    return topics.stop(b.profile or {}) or (
        "Уберите запросы, которые Директ не разрешает: " + ", ".join(phrases) if phrases else None)


def _no_region(b: Business) -> str | None:
    if outdated(b) == "city":
        return f"В описании город теперь «{b.profile['city']}», а запросы подобраны для «{b.keywords['city']}». Подберите запросы заново."
    return None if b.keywords["region_ids"] else (
        "В описании бизнеса не указан город. Укажите города или всю Россию и подберите запросы заново.")


def _set_draft(draft_id: int, **values) -> None:
    with get_session() as s:
        s.execute(update(Draft).where(Draft.id == draft_id).values(**values))
        s.commit()


async def _forecast(b: Business, budget: int, days: int, with_vat: bool = False) -> dict:
    acc = _account(b)
    if not acc:
        return {"error": "Подключите кабинет Директа, чтобы увидеть прогноз кликов."}
    phrases = sorted((p for g in b.keywords["groups"] for p in g["phrases"]), key=lambda p: -(p["count"] or 0))
    try:
        monthly = await forecast.request(decrypt(acc.access_token_enc), [p["phrase"] for p in phrases],
                                         b.keywords["region_ids"])
    except UserError as e:
        return {"error": str(e)}
    return {"monthly": monthly, **forecast.estimate(monthly, direct.limit(budget, with_vat), days)}


async def _task(plan_id: int, b: Business, budget: int, days: int, platform: str = platforms.DIRECT, with_vat: bool = False) -> None:
    values: dict = {"state": "ready", "error": None}
    try:
        if platform == platforms.DIRECT:
            values["forecast"] = await _forecast(b, budget, days, with_vat)
        else:  # у VK прогноза по запросам нет: фразы для него — интерес аудитории, а не поиск
            if b.icon_from is None:  # иконка объявлений — с сайта, один раз на бизнес (ВК-06)
                await icons.find_for(b)
            values["forecast"] = {"error": "Прогноза для VK Рекламы нет: VK не считает его заранее для таких кампаний. "
                                           "Начните с небольшой суммы и смотрите расход в кабинете VK."}
        f = values["forecast"]
        parts = keywords.layout(b.keywords, f.get("monthly") or {}, f.get("clicks") or None)
        extra = {} if platform == platforms.DIRECT else {"platform": platform}
        values["ads"] = {**await ads.write(b.profile, keywords.arrange(b.keywords, parts), **extra), "layout": parts,
                         "profile_text": profile.as_text({"city": "", **(b.profile or {})})}
    except UserError as e:
        values["error"] = str(e)
    except Exception:
        log.exception("plan %s failed", plan_id)
        values["error"] = "Что-то пошло не так. Попробуйте ещё раз."
    with get_session() as s:
        s.execute(update(Plan).where(Plan.id == plan_id).values(**values))
        s.commit()


async def _statuses(user_id: int, rows: list[tuple[Plan, Draft]]) -> tuple[dict[tuple[str, int], str], str | None]:
    """Состояние кампаний в кабинетах площадок: (площадка, номер) → подпись. Кабинет не ответил — список всё равно
    показываем."""
    labels, problems = {}, []
    for name in {p.platform for p, _ in rows}:
        pf = platforms.get(name)
        acc = pf.account(user_id)
        cids = [d.campaign_id for p, d in rows if p.platform == name and acc and d.account_id == acc.external_id]
        if not cids:
            continue
        try:
            found = await pf.statuses(pf.conn(acc), cids)
        except UserError as e:
            problems.append(str(e).removesuffix(f" {pf.AGAIN}"))
            continue
        labels.update({(name, cid): pf.label(c) for cid, c in found.items()})
    return labels, " ".join(problems) or None


@router.get("/business/{business_id}/campaigns")
async def campaigns(request: Request, business_id: str):
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    with get_session() as s:
        rows = s.execute(select(Plan, Draft).outerjoin(Draft, Draft.plan_id == Plan.id)
                         .where(Plan.business_id == b.id).order_by(Plan.id.desc())).all()
    acc = _account(b)
    labels, problem = await _statuses(b.user_id, [(p, d) for p, d in rows if d and d.state == "saved" and d.campaign_id])
    accounts = {name: platforms.get(name).account(b.user_id) for name in {p.platform for p, _ in rows} | {platforms.VK}}
    return render(request, "campaigns.html", user=current_user(request), b=b, rows=rows, account=acc, problem=problem,
                  labels=labels, accounts=accounts, vk=accounts[platforms.VK], outdated=outdated(b),
                  running=any(p.state == "running" or d and d.state == "running" for p, d in rows))


@router.post("/business/{business_id}/plan")
async def create(request: Request, business_id: str, tasks: BackgroundTasks):
    b = own(request, business_id)
    if not b:
        return RedirectResponse("/", status_code=303)
    if b.state != "keywords_ready":
        return RedirectResponse(f"/business/{b.public_id}/campaigns", status_code=303)
    if why := _banned(b):
        return error_page(request, "Директ не примет такую рекламу", why)
    if why := _no_region(b):
        return error_page(request, "Не указано, где показывать", why)
    form = await read_form(request)
    platform = (form.get("platform") or [platforms.DIRECT])[0]
    if platform not in (platforms.DIRECT, platforms.VK):
        platform = platforms.DIRECT
    pf = platforms.get(platform)
    if platform == platforms.VK and not pf.account(b.user_id):
        return error_page(request, "Кабинет VK Рекламы не подключён", "Подключите его в настройках и составьте план ещё раз.")
    try:
        budget, days = int(form["budget"][0].replace(" ", "")), int(form["days"][0])
    except (KeyError, ValueError):
        return error_page(request, "Не поняли сумму или срок", "Введите целые числа: сумму в рублях и число дней.")
    with_vat = current_user(request).budget_with_vat  # режим НДС фиксируется в плане: смена настройки не трогает старые
    # минимум площадки относится к сумме без НДС и без запаса
    if not 7 <= days <= forecast.MAX_DAYS or budget > 1_000_000 or not pf.fits(budget, days, with_vat):
        per = f"для {max(days, 7)} дней " if platform == platforms.DIRECT else "на кампанию "
        return error_page(request, f"Такой бюджет {pf.TITLE} не примет",
                          f"Срок — от 7 до 90 дней, бюджет — не меньше {pf.least(max(days, 7), with_vat)} ₽ {per}"
                          "(с запасом) и не больше 1 000 000 ₽.")
    with get_session() as s:
        p = Plan(business_id=b.id, state="running", budget=budget, days=days, platform=platform, budget_with_vat=with_vat)
        s.add(p)
        s.commit()
    tasks.add_task(_task, p.id, b, budget, days, platform, with_vat)
    return RedirectResponse(f"/plan/{p.public_id}", status_code=303)


@router.post("/plan/{plan_id}/retry")
def retry(request: Request, plan_id: str, tasks: BackgroundTasks):
    """Повторить неудавшийся план с тем же бюджетом и сроком. Готовые объявления не переписываем."""
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    p, b = found
    back = RedirectResponse(f"/plan/{p.public_id}", status_code=303)
    if p.ads or p.state != "ready":
        return back
    if b.state != "keywords_ready":
        return error_page(request, "Запросы не готовы", "Проверьте описание бизнеса и подберите поисковые запросы, затем повторите.")
    if why := _banned(b):
        return error_page(request, "Директ не примет такую рекламу", why)
    if why := _no_region(b):
        return error_page(request, "Не указано, где показывать", why)
    with get_session() as s:
        n = s.execute(update(Plan).where(Plan.id == p.id, Plan.state == "ready").values(state="running", error=None)).rowcount
        s.commit()
    if n:  # второе нажатие задачу не повторит
        tasks.add_task(_task, p.id, b, p.budget, p.days, p.platform, p.budget_with_vat)
    return back


@router.get("/plan/{plan_id}")
async def show(request: Request, plan_id: str):
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    p, b = found
    d, pf = _draft(p.id), platforms.of(p)
    return render(request, "plan.html", user=current_user(request), p=p, b=b, pf=pf, f=forecast.view(p.forecast, pf.limit(p.budget, p.budget_with_vat), p.days),
                  stale=bool((p.ads or {}).get("profile_text")) and p.ads["profile_text"] != profile.as_text({"city": "", **(b.profile or {})}),
                  max_days=forecast.MAX_DAYS, few_clicks=forecast.FEW_CLICKS,
                  d=d, variants=direct.variants, angles=ads.ANGLES, pics=images.ordered(images.of_plan(p.id)),
                  pic_angles=images.ANGLES, max_pics=images.MAX_CHOSEN, pic_sources=images.SOURCES, max_upload=images.MAX_UPLOAD,
                  pic_wide=lambda im: pf.SMALL_WIDE or images.has_wide(im),
                  warnings=topics.warnings(b.profile or {}), limit=pf.limit(p.budget, p.budget_with_vat), running=p.state == "running",
                  about=_last_about(b.id) if p.platform == platforms.VK else "", icon_ok=_icon_ok(b), icon_min=icons.MIN)


def _icon_ok(b: Business) -> bool:
    return b.icon_from not in (None, "not_found")


@router.get("/plan/{plan_id}/icon.png")
def icon_png(request: Request, plan_id: str):
    found = _find(request, plan_id)
    with get_session() as s:
        data = s.scalar(select(Business.icon).where(Business.id == found[1].id)) if found else None
    if not data:
        return Response(status_code=404)
    return Response(data, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})


@router.post("/plan/{plan_id}/icon/find")
async def icon_find(request: Request, plan_id: str):
    """Поискать иконку на сайте ещё раз (например, после того как владелец добавил её на сайт)."""
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    if not await icons.find_for(found[1]):
        return error_page(request, "Иконка не найдена", f"На сайте нет логотипа или фавиконки от {icons.MIN}×{icons.MIN} px. "
                                                        "Загрузите свою картинку — квадратную, PNG или JPEG.")
    return RedirectResponse(f"/plan/{plan_id}#vk-icon", status_code=303)


@router.post("/plan/{plan_id}/icon")
async def icon_upload(request: Request, plan_id: str):
    """Своя иконка: файл приходит телом запроса (без multipart), приводится к 256×256."""
    found = _find(request, plan_id)
    if not found:
        return JSONResponse({"error": "нет доступа"}, status_code=403)
    body = await request.body()
    if not body or len(body) > icons.MAX_UPLOAD:
        return JSONResponse({"error": f"Файл пустой или больше {icons.MAX_UPLOAD // 1_000_000} МБ."}, status_code=400)
    try:
        png = icons.square(body)
    except UserError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    icons.keep(found[1].id, png, "upload")
    return JSONResponse({"ok": True})


def _last_about(business_id: int) -> str:
    """«О рекламодателе» из прошлой кампании VK этого бизнеса: данные продавца не меняются от плана к плану."""
    with get_session() as s:
        specs = s.scalars(select(Draft.spec).join(Plan, Plan.id == Draft.plan_id)
                          .where(Plan.business_id == business_id, Plan.platform == platforms.VK).order_by(Draft.id.desc()))
        return next((x.get("about") for x in specs if x and x.get("about")), "")


async def _enqueue_geo(request: Request, segments: list) -> JSONResponse:
    """Поставить задачу «регион на карте» (задать или убрать) для кампании текущего пользователя и ответить id задачи.

    Пустой `segments` = убрать точку (вернуть обычные регионы показа). Запись/очистка идёт в фоне (очередь)."""
    user = current_user(request)
    if not user:
        return JSONResponse({"error": "no auth"}, status_code=403)
    campaign_id = (await request.json()).get("campaign_id")
    if not campaign_id:
        return JSONResponse({"error": "нужен campaign_id"}, status_code=400)
    with get_session() as s:
        d = s.scalar(select(Draft).where(Draft.campaign_id == int(campaign_id)))
        if not d:
            return JSONResponse({"error": "черновик не найден"}, status_code=404)
        plan = s.get(Plan, d.plan_id)
        biz = s.get(Business, plan.business_id) if plan else None
        if not biz or biz.user_id != user.id:
            return JSONResponse({"error": "no access"}, status_code=403)
        acc = s.scalar(select(AdAccount).where(AdAccount.external_id == d.account_id))
        did, token = d.id, decrypt(acc.access_token_enc) if acc else None
        acc_id = acc.id if acc else None
    if not token:
        return JSONResponse({"error": "кабинет не подключён"}, status_code=400)
    groups = await direct.items(token, "adgroups", "AdGroups",
                                {"SelectionCriteria": {"CampaignIds": [int(campaign_id)]}, "FieldNames": ["Id"]})
    group_ids = [str(g["Id"]) for g in groups]
    job_id = jobs.enqueue("geo_apply", {"user_id": user.id, "account_id": acc_id, "draft_id": did, "campaign_id": str(campaign_id),
                                        "group_ids": group_ids, "segments": segments})
    return JSONResponse({"job_id": job_id})


@router.post("/geo/apply")
async def geo_apply(request: Request):
    """Задать «регион на карте» и сразу ответить id задачи; карта опрашивает статус."""
    body = await request.json()
    if not body.get("segments"):
        return JSONResponse({"error": "нужны segments"}, status_code=400)
    return await _enqueue_geo(request, body["segments"])


@router.post("/geo/clear")
async def geo_clear(request: Request):
    """Убрать «регион на карте» во всех группах (вернуть обычные регионы показа). Фоном, с опросом статуса."""
    return await _enqueue_geo(request, [])


@router.get("/geo/job/{job_id}")
async def geo_job(request: Request, job_id: int):
    if not current_user(request):
        return JSONResponse({"error": "no auth"}, status_code=403)
    st = jobs.status(job_id)
    return JSONResponse(st or {"error": "нет задачи"}, status_code=200 if st else 404)


@router.get("/geo/current")
async def geo_current(request: Request, campaign: str = "", groups: str = ""):
    """Текущие точки «регион на карте» — для карты. Читает приложение (сессия из БД, свежий CSRF), а не под:
    у пода сессия только в памяти и пропадает при его перезапуске."""
    user = current_user(request)
    if not user:
        return JSONResponse({"error": "no auth"}, status_code=403)
    gids = [g for g in groups.split(",") if g.isdigit()]
    if not (campaign.isdigit() and gids):
        return JSONResponse({"error": "нужны campaign и groups"}, status_code=400)
    with get_session() as s:
        acc = s.scalar(select(AdAccount).where(AdAccount.user_id == user.id))
        enc = acc.browser_session_enc if acc else None
    if not enc:
        return JSONResponse({"error": "нужен вход в Яндекс"}, status_code=409)
    try:
        return JSONResponse({"groups": await direct_session.read_geo(enc, campaign, gids)})
    except Exception as e:
        log.warning("чтение региона на карте не удалось: %s", type(e).__name__)
        return JSONResponse({"error": "Директ не ответил"}, status_code=502)


@router.get("/geo/session-status")
async def geo_session_status(request: Request):
    """Жива ли сессия Яндекса (быстро, без браузера) — чтобы не открывать карту, когда нужен вход. Зовёт кнопка."""
    user = current_user(request)
    if not user:
        return JSONResponse({"error": "no auth"}, status_code=403)
    if not remote.enabled():
        return JSONResponse({"enabled": False, "valid": False})
    with get_session() as s:
        acc = s.scalar(select(AdAccount).where(AdAccount.user_id == user.id))
        enc = acc.browser_session_enc if acc else None
    return JSONResponse({"enabled": True, "has_session": bool(enc),
                         "valid": await direct_session.session_valid(enc)})


def _geo_lazy(d: Draft | None) -> bool:
    """Показывать ли место под кнопку «регион на карте»: сама кнопка приходит отдельно, ей нужен ответ Директа."""
    return bool(remote.enabled() and d and d.state == "saved" and d.campaign_id)


@router.get("/plan/{plan_id}/geo")
async def geo_button(request: Request, plan_id: str):
    found = _find(request, plan_id)
    if not found:
        return Response(status_code=404)
    d = _draft(found[0].id)
    tg = telegram.state(current_user(request).id)
    url = await _geo_url(found[1], d)
    return render(request, "_geo_button.html", p=found[0], d=d, tg=tg, geo_url=url and f"{url}&tg={tg}")


async def _geo_url(b: Business, d: Draft | None) -> str | None:
    """Ссылка на карту «регион на карте» для этой кампании (по флагу REMOTE_BROWSER). Группы берём из API Директа."""
    if not _geo_lazy(d):
        return None
    acc = _account(b)
    if not acc:
        return None
    try:
        groups = await direct.items(decrypt(acc.access_token_enc), "adgroups", "AdGroups",
                                    {"SelectionCriteria": {"CampaignIds": [d.campaign_id]}, "FieldNames": ["Id"]})
        gids = ",".join(str(g["Id"]) for g in groups)
        url = f"/geo/map?campaign={d.campaign_id}&groups={gids}"
        seg = ((d.geo or {}).get("segments") or [None])[0]
        if seg:  # последняя записанная сервисом точка: карта откроется на ней, даже если Директ не прочитается
            url += f"&lat={seg['lat']}&lon={seg['lon']}&r={seg['radius_m']}"
        return url
    except Exception:
        log.warning("не удалось получить группы для регион-на-карте")
        return None


@router.post("/plan/{plan_id}/name")
async def rename(request: Request, plan_id: str):
    """Своё название. Если черновик уже в Директе, переименовываем и там, чтобы владелец узнал кампанию в кабинете."""
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    p, b = found
    name = " ".join((await read_form(request)).get("name", [""])[0].split())[:NAME_MAX] or None
    d = _draft(p.id)
    if d and d.state != "saved":
        return error_page(request, "Название не изменено", "Черновик сейчас сохраняется в Директ. Переименуйте, когда он сохранится.")
    if d and name != p.name:
        pf = platforms.of(p)
        acc = pf.account(b.user_id)
        if not acc or acc.external_id != d.account_id:
            return error_page(request, "Название не изменено", f"Кампания в другом кабинете ({pf.TITLE}). Подключите его, чтобы переименовать.")
        marker = d.spec.get("marker") or d.spec["name"].rsplit(" · ", 1)[-1]
        new = direct.campaign_name(b.url, marker, name)
        try:
            await pf.rename(pf.conn(acc), d.campaign_id, new)
        except UserError as e:
            return error_page(request, "Название не изменено", str(e))
        _set_draft(d.id, spec={**d.spec, "name": new})
    with get_session() as s:
        s.execute(update(Plan).where(Plan.id == p.id).values(name=name))
        s.commit()
    return RedirectResponse(f"/plan/{p.public_id}", status_code=303)


@router.post("/plan/{plan_id}/ads")
async def save_ads(request: Request, plan_id: str):
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    p, b = found
    if _draft(p.id):
        return error_page(request, "План уже сохранён в Директе", "Чтобы изменить объявления, создайте новый план.")
    if p.ads and p.state == "ready":
        new, errors = ads.from_form(await read_form(request), p.ads, b.url, ads.own_caps(b.profile or {}), ads.LIMITS[p.platform])
        if errors:
            return error_page(request, "Объявления не сохранены", "Вернитесь назад и поправьте: " + "; ".join(errors))
        with get_session() as s:
            s.execute(update(Plan).where(Plan.id == p.id).values(ads={**p.ads, **new}))
            s.commit()
    return RedirectResponse(f"/plan/{p.public_id}", status_code=303)


def _keep_hashes(draft_id: int, per_group: list[list[str]]) -> None:
    with get_session() as s:
        d = s.scalar(select(Draft).where(Draft.id == draft_id).with_for_update())
        d.spec = {**d.spec, "groups": [{**g, "image_hashes": h} for g, h in zip(d.spec["groups"], per_group)]}
        s.commit()


async def _save_draft(d: Draft, pf, conn) -> None:
    try:
        ids = d.spec.get("images") or []
        with get_session() as s:
            chosen = list(s.scalars(select(Image).where(Image.id.in_(ids)).order_by(Image.n)))
            icon = s.scalar(select(Business.icon).join(Plan, Plan.business_id == Business.id).where(Plan.id == d.plan_id)) \
                if d.spec.get("icon") == "business" else None
        # черновик, начатый до привязки картинок к группам: все картинки ко всем группам
        spec = {**d.spec, "groups": [{**g, "images": g.get("images", ids)} for g in d.spec["groups"]]}
        files = {i.id: images.files(i, pf.SMALL_WIDE) for i in chosen}
        if d.spec.get("icon") == "business":
            if not icon:
                raise UserError("Иконка бизнеса пропала. Загрузите её заново на странице плана и сохраните ещё раз.")
            files["business"] = [None, (f"shoutout-icon-{d.plan_id}", icon)]
        wrong = await pf.save(conn, spec, lambda cid: _set_draft(d.id, campaign_id=cid), files, lambda h: _keep_hashes(d.id, h))
        values = {"state": "saved", "error": None, "mismatches": wrong}
    except UserError as e:
        values = {"state": "failed", "error": str(e)}
    except Exception:
        log.exception("draft %s failed", d.id)
        values = {"state": "failed", "error": f"Что-то пошло не так. {pf.AGAIN}"}
    _set_draft(d.id, **values)


@router.post("/plan/{plan_id}/draft")
async def save_draft(request: Request, plan_id: str, tasks: BackgroundTasks):
    found = _find(request, plan_id)
    if not found:
        return RedirectResponse("/", status_code=303)
    p, b = found
    form = await read_form(request)
    back = RedirectResponse(f"/plan/{p.public_id}", status_code=303)
    pf = platforms.of(p)
    acc, d = pf.account(b.user_id), _draft(p.id)
    if not acc:
        return error_page(request, "Кабинет не подключён", "Подключите его в настройках.")
    if p.state != "ready" or not p.ads or (d and d.state != "failed"):
        return back
    if d and d.account_id != acc.external_id:
        return error_page(request, "Подключён другой кабинет", "Черновик начат в другом кабинете. Подключите его или создайте новый план.")
    if not d:
        if b.state != "keywords_ready" or [g["name"] for g in keywords.arrange(b.keywords, p.ads.get("layout"))["groups"]] != [g["name"] for g in p.ads["groups"]]:
            return error_page(request, "Запросы изменились", "После создания плана вы поменяли запросы. Создайте новый план.")
        if why := _banned(b):
            return error_page(request, f"{pf.TITLE} не примет такую рекламу", why)
        if why := _no_region(b):
            return error_page(request, "Не указано, где показывать", why)
        empty = [g["name"] for g in p.ads["groups"] if not direct.variants(g)]
        if empty:
            return error_page(request, "Не хватает объявлений", "Напишите хотя бы одно объявление для групп: " + ", ".join(empty))
        have = images.of_plan(p.id)
        pics = [i for i in have if i.chosen and i.state == "ready"]
        if any(i.state == "running" for i in have):
            return error_page(request, "Картинки ещё рисуются", "Дождитесь картинок или сохраните черновик, когда они будут готовы.")
        plan = {"ads": p.ads, "forecast": p.forecast, "budget": p.budget, "days": p.days, "name": p.name, "with_vat": p.budget_with_vat}
        try:
            spec = await pf.spec(pf.conn(acc), plan, b, secrets.token_hex(3), form, pics)
        except UserError as e:
            return error_page(request, "Черновик не сохранён", str(e))
        d = Draft(plan_id=p.id, account_id=acc.external_id, state="running", spec={**spec, "images": [i.id for i in pics]})
        try:
            with get_session() as s:
                s.add(d)
                s.commit()
        except IntegrityError:  # второе нажатие
            return back
    else:
        with get_session() as s:
            n = s.execute(update(Draft).where(Draft.id == d.id, Draft.state == "failed").values(
                state="running", error=None)).rowcount
            s.commit()
        if not n:
            return back
    tasks.add_task(_save_draft, d, pf, pf.conn(acc))
    return back
