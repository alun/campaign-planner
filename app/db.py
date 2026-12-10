import uuid
from datetime import datetime, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, LargeBinary, String, Text, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.config import settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_public_id() -> str:
    return uuid.uuid4().hex


if settings.database_url.startswith("sqlite:///"):
    Path(settings.database_url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)

engine = create_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class User(Base):
    """Пользователь сервиса, вошедший через Яндекс ID."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    yandex_id: Mapped[str] = mapped_column(String(64), unique=True)
    login: Mapped[str] = mapped_column(String(255))
    name: Mapped[str | None] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Бюджет вводит с НДС. По умолчанию без: так же, как деньги на балансе кабинетов Директа и VK
    budget_with_vat: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class AdAccount(Base):
    """Подключённый кабинет Директа (может принадлежать другому логину Яндекса, Ф-01)."""

    __tablename__ = "ad_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    platform: Mapped[str] = mapped_column(String(32), default="yandex_direct")
    # ClientId Директа: один кабинет — один пользователь сервиса
    external_id: Mapped[str] = mapped_column(String(64), unique=True)
    login: Mapped[str] = mapped_column(String(255))
    currency: Mapped[str | None] = mapped_column(String(8))
    access_token_enc: Mapped[str] = mapped_column(Text)
    refresh_token_enc: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scope: Mapped[str | None] = mapped_column(Text)
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Сессия браузера Яндекса (storage_state) для действий вне API — шифрованная, как токены (specs/remote-browser.md)
    browser_session_enc: Mapped[str | None] = mapped_column(Text)
    browser_session_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VkService(Base):
    """Токен кабинета VK Рекламы самого сервиса (ключи — VK_CLIENT_ID/VK_CLIENT_SECRET в .env). Одна строка, id = 1.

    Токен живёт сутки и обновляется refresh_token под блокировкой строки: у пары «приложение — кабинет» не больше
    5 токенов, а после обновления старый перестаёт работать (docs/vk-ads.md).
    """

    __tablename__ = "vk_service"

    id: Mapped[int] = mapped_column(primary_key=True)
    cabinet_id: Mapped[str | None] = mapped_column(String(64))
    access_token_enc: Mapped[str | None] = mapped_column(Text)
    refresh_token_enc: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VkAccount(Base):
    """Кабинет VK Рекламы владельца (specs/vk-ads.md, ВК-02). Два способа подключения:

    доступ «Другому кабинету» кабинету сервиса (client_id пуст): pending — владелец сообщил, что выдал доступ, ждём,
    пока администратор примет его в VK; connected — кабинет найден в user/access.json, запросы идут с ?sudo=username;
    limited — найден, но права неполные; missing — администратор не нашёл приглашения в VK, владелец должен выдать доступ
    заново; lost — доступ отозван.

    свои ключи API кабинета (client_id задан): сразу connected после проверки ключей, запросы идут токеном этого
    кабинета без sudo. Секрет хранится зашифрованным и наружу не отдаётся — его можно только заменить.
    """

    __tablename__ = "vk_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    # ID кабинета VK Рекламы: один кабинет — один пользователь сервиса
    external_id: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    username: Mapped[str | None] = mapped_column(String(255))
    name: Mapped[str | None] = mapped_column(String(255))
    rights: Mapped[str | None] = mapped_column(String(255))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    client_id: Mapped[str | None] = mapped_column(String(255))
    client_secret_enc: Mapped[str | None] = mapped_column(Text)
    access_token_enc: Mapped[str | None] = mapped_column(Text)
    refresh_token_enc: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TelegramLink(Base):
    """Личный чат владельца с ботом для сообщений о кампаниях."""

    __tablename__ = "telegram_links"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(String(255))
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Business(Base):
    """Бизнес владельца: профиль с сайта и подобранные фразы."""

    __tablename__ = "businesses"

    id: Mapped[int] = mapped_column(primary_key=True)
    # в адресах страниц: по порядковому id видно, сколько записей в сервисе
    public_id: Mapped[str] = mapped_column(String(32), unique=True, index=True, default=new_public_id)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    url: Mapped[str] = mapped_column(Text)
    # profile_running | profile_ready | profile_confirmed | keywords_running | keywords_ready
    state: Mapped[str] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(Text)
    profile: Mapped[dict | None] = mapped_column(JSON)
    keywords: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # иконка объявлений VK, PNG 256×256 (app/icons.py); icon_from — адрес на сайте, "upload" или "not_found" (искали, нет)
    icon: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    icon_from: Mapped[str | None] = mapped_column(String(1000))


class Plan(Base):
    """План кампании одной площадки: бюджет, прогноз и объявления до отправки в кабинет."""

    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(String(32), unique=True, index=True, default=new_public_id)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    # площадка (app/platforms): yandex_direct | vk_ads
    platform: Mapped[str] = mapped_column(String(32), default="yandex_direct", server_default="yandex_direct")
    state: Mapped[str] = mapped_column(String(32))  # running | ready
    error: Mapped[str | None] = mapped_column(Text)
    budget: Mapped[int]  # ₽, сколько утвердил владелец
    budget_with_vat: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # настройка владельца на момент плана
    days: Mapped[int]
    name: Mapped[str | None] = mapped_column(String(255))  # своё название владельца
    forecast: Mapped[dict | None] = mapped_column(JSON)
    ads: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Draft(Base):
    """Черновик плана в кабинете площадки плана. Один на план; spec — утверждённая версия, она не меняется."""

    __tablename__ = "drafts"

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), unique=True)
    account_id: Mapped[str] = mapped_column(String(64))  # кабинет площадки: ClientId Директа, ID кабинета VK
    state: Mapped[str] = mapped_column(String(32))  # running | failed | saved
    error: Mapped[str | None] = mapped_column(Text)
    spec: Mapped[dict] = mapped_column(JSON)
    campaign_id: Mapped[int | None] = mapped_column(BigInteger)  # кампания в кабинете площадки
    mismatches: Mapped[list | None] = mapped_column(JSON)
    # «Регион на карте», заданный через сервис: {segments:[...], region_ids:[...], at}. Сверяем с ним, а не с городами плана
    geo: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Job(Base):
    """Фоновая задача (очередь): переживает рестарт, выполняется раннером. Пока — запись «регион на карте» через браузер."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(32))  # geo_apply, ...
    params: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)  # queued | running | done | failed
    result: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(default=0)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Event(Base):
    """Журнал действий с кампанией: кто что решил и что ответил Директ."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("drafts.id"), index=True)
    action: Mapped[str] = mapped_column(String(32))  # moderate | launch | pause | limit, с _failed при ошибке
    result: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Demo(Base):
    """Демо корректировок: выдуманная статистика, копия настроек и журнал «было — стало». В Директ не уходит."""

    __tablename__ = "demos"

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), unique=True)
    version: Mapped[int]  # растёт с каждым изменением: правку подтверждают для того, что видели
    scenario: Mapped[str] = mapped_column(String(16))
    state: Mapped[dict] = mapped_column(JSON)
    stats: Mapped[dict] = mapped_column(JSON)
    log: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Stat(Base):
    """Последняя статистика Директа по черновику, выбранные цели и журнал внесённых правок."""

    __tablename__ = "stats"

    id: Mapped[int] = mapped_column(primary_key=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("drafts.id"), unique=True)
    version: Mapped[int]
    state: Mapped[str] = mapped_column(String(16))  # ready | running | applying
    error: Mapped[str | None] = mapped_column(Text)
    goals: Mapped[list] = mapped_column(JSON)
    data: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    log: Mapped[list] = mapped_column(JSON)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Check(Base):
    """Последняя удачная проверка автопаузой (app/guard.py) и ошибка, если после неё проверить не вышло."""

    __tablename__ = "checks"

    draft_id: Mapped[int] = mapped_column(ForeignKey("drafts.id"), primary_key=True)
    at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)


class Image(Base):
    """Картинка для РСЯ: нарисованная по сюжету модели, загруженная владельцем или взятая с его сайта, и выбор владельца."""

    __tablename__ = "images"

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), index=True)
    n: Mapped[int]
    angle: Mapped[str] = mapped_column(String(16))
    idea: Mapped[str] = mapped_column(Text)
    prompt: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(16))  # running | ready | failed
    error: Mapped[str | None] = mapped_column(Text)
    data: Mapped[bytes | None] = mapped_column(LargeBinary)
    chosen: Mapped[bool] = mapped_column(default=False)
    ad_group: Mapped[int | None]  # номер группы объявлений в плане; пусто — подходит ко всем
    source: Mapped[str] = mapped_column(String(16), default="drawn", server_default="drawn")  # drawn | upload | site
    width: Mapped[int | None]  # у нарисованных пусто: всегда 1536×1024
    height: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WordstatCache(Base):
    """Ответы Вордстата: квота 100 запросов в час, данные меняются медленно."""

    __tablename__ = "wordstat_cache"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)



class AgentKey(Base):
    """Ключ агента (specs/agent.md): по нему MCP узнаёт пользователя. Храним только SHA-256, сам ключ показываем один раз."""

    __tablename__ = "agent_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # user — выпустил владелец для своего Codex (только MCP); pod — ключ пода агента: MCP и прокси модели
    purpose: Mapped[str] = mapped_column(String(8), default="user", server_default="user")


class AgentUsage(Base):
    """Токены модели, которые агент пользователя потратил за сутки (по Москве): лимит AGENT_USER_BUDGET."""

    __tablename__ = "agent_usage"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    tokens: Mapped[int] = mapped_column(BigInteger, default=0)  # по цене: кэшированный вход с весом 0,1 (agent.CACHED_WEIGHT)
    requests: Mapped[int] = mapped_column(default=0)
    fresh: Mapped[int] = mapped_column(BigInteger, default=0)  # новый вход
    cached: Mapped[int] = mapped_column(BigInteger, default=0)  # вход из кэша модели
    output: Mapped[int] = mapped_column(BigInteger, default=0)


class AgentPod(Base):
    """Под агента пользователя: имя, разговор Codex, когда к нему обращались (по простою под удаляется)."""

    __tablename__ = "agent_pods"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    pod: Mapped[str] = mapped_column(String(63))
    key_enc: Mapped[str] = mapped_column(Text)  # ключ пода, шифрованный: им приложение входит в под
    thread_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentConversation(Base):
    """Разговор владельца с агентом. thread_id — разговор Codex; файл разговора Codex хранится кусками (AgentSessionChunk),
    session_size и session_hash — сколько байт файла уже сохранено и их SHA-256: под отдаёт только новые строки."""

    __tablename__ = "agent_conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(String(32), unique=True, index=True, default=new_public_id)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    thread_id: Mapped[str | None] = mapped_column(String(64))
    session_path: Mapped[str | None] = mapped_column(String(255))  # путь файла разговора в CODEX_HOME пода
    session_size: Mapped[int] = mapped_column(BigInteger, default=0)
    session_hash: Mapped[str | None] = mapped_column(String(64))
    summary: Mapped[str | None] = mapped_column(Text)  # последнее изложение, которым Codex сжал разговор
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentMessage(Base):
    """Сообщение в ленте чата: владелец, ответ агента, вызов инструмента, график, служебная строка или ошибка."""

    __tablename__ = "agent_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("agent_conversations.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(8))  # user | agent | tool | chart | note | error
    text: Mapped[str] = mapped_column(Text)
    data: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentSessionChunk(Base):
    """Кусок файла разговора Codex (gzip), по порядку. Файл только дописывается, поэтому склейка кусков — весь файл."""

    __tablename__ = "agent_session_chunks"

    conversation_id: Mapped[int] = mapped_column(ForeignKey("agent_conversations.id", ondelete="CASCADE"), primary_key=True)
    seq: Mapped[int] = mapped_column(primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)


class AgentProposal(Base):
    """Предложение правки от агента (Т-4): кабинет не меняется, пока владелец не нажмёт «Применить» или не ответит «да».
    before/after — значения правки; карточку собирает сервис из них, а не из слов модели."""

    __tablename__ = "agent_proposals"

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(String(32), unique=True, index=True, default=new_public_id)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    # разговор, в ленте которого карточка; пусто — предложение ещё не показано (оно пришло не из чата сервиса)
    conversation_id: Mapped[int | None] = mapped_column(ForeignKey("agent_conversations.id", ondelete="CASCADE"), index=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("drafts.id"), index=True)
    action: Mapped[str] = mapped_column(String(16))  # pause | launch | minus | ceiling | limit
    before: Mapped[dict] = mapped_column(JSON)  # {"value": ...}
    after: Mapped[dict] = mapped_column(JSON)
    why: Mapped[str] = mapped_column(Text)  # объяснение агента; на карточке подписано как его слова
    state: Mapped[str] = mapped_column(String(16))  # open | applying | applied | failed | rejected | stale
    result: Mapped[str | None] = mapped_column(Text)
    told: Mapped[bool] = mapped_column(default=False)  # итог передан агенту
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentChart(Base):
    """График, который агент передал инструментом show_chart: ряды точек, рисует сервис."""

    __tablename__ = "agent_charts"

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(String(32), unique=True, index=True, default=new_public_id)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    spec: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

def init_db() -> None:
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations").replace("%", "%%"))
    command.upgrade(cfg, "head")


def get_session() -> Session:
    return SessionLocal()
