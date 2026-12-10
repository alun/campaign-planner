import os
from dataclasses import dataclass


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None or value == "":
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return value


def norm_login(login: str) -> str:
    """В логинах Яндекса точка и дефис равнозначны."""
    return login.strip().lower().replace(".", "-")


@dataclass(frozen=True)
class Settings:
    yandex_client_id: str
    yandex_client_secret: str
    yandex_redirect_uri: str
    database_url: str
    session_secret: str
    token_encryption_key: str
    secure_cookies: bool
    allowed_logins: frozenset[str]
    openai_api_key: str | None
    llm_base_url: str
    llm_model: str
    llm_reasoning: str | None
    wordstat_api_key: str | None
    wordstat_folder_id: str | None
    launch_enabled: bool = False
    # Удалённый браузер (вход в Яндекс по QR для действий вне API) — прототип, по умолчанию выключен (specs/remote-browser.md)
    remote_browser: bool = False
    remote_browser_key: str | None = None
    poc_url: str = "http://poc-browser"  # сервис пода прототипа в том же namespace
    image_model: str | None = None
    site_proxy: str | None = None
    resume: bool = True
    telegram_bot_token: str | None = None
    # Метка в начале сообщений бота: один бот на prod и qa, сообщения тестовой среды так видно сразу
    telegram_prefix: str = ""
    vk_api_url: str = "https://ads.vk.ru"
    # Ключи API кабинета VK Рекламы самого сервиса; владельцы выдают этому кабинету доступ (docs/vk-ads.md)
    vk_client_id: str | None = None
    vk_client_secret: str | None = None
    # Владелец может подключить кабинет своими ключами API вместо доступа кабинету сервиса; VK_OWN_KEYS=0 — выключить
    vk_own_keys: bool = True
    # Чат администратора: «примите доступ к кабинету VK»
    telegram_admin_chat_id: str | None = None
    # Раннер очереди в веб-процессе. В Kubernetes выключен: задачи берёт отдельный под-воркер (python -m app.worker)
    jobs_in_web: bool = True
    # Агент (specs/agent.md): MCP к Метрике и кабинетам; AGENT_ENABLED=1 — включить, AGENT_LOGINS — кому виден (пусто — всем)
    agent_enabled: bool = False
    agent_logins: frozenset[str] = frozenset()
    agent_model: str | None = None  # пусто — LLM_MODEL
    agent_image: str | None = None  # образ пода агента; пусто — поды не создаются (только MCP)
    agent_namespace: str | None = None
    agent_internal_url: str | None = None  # адрес приложения изнутри кластера, для пода агента
    agent_idle_minutes: int = 30
    agent_max_pods: int = 10
    agent_user_budget: int = 3_000_000  # токенов модели на пользователя в сутки
    agent_history_days: int = 90  # сколько хранить разговоры
    agent_write: bool = False  # предложения правок с согласием владельца в чате (Т-4)


def load() -> Settings:
    redirect = _env("YANDEX_REDIRECT_URI")
    return Settings(
        yandex_client_id=_env("YANDEX_CLIENT_ID"),
        yandex_client_secret=_env("YANDEX_CLIENT_SECRET"),
        yandex_redirect_uri=redirect,
        database_url=_env("DATABASE_URL", "sqlite:///./data/shoutout.db"),
        session_secret=_env("SESSION_SECRET"),
        token_encryption_key=_env("TOKEN_ENCRYPTION_KEY"),
        secure_cookies=redirect.startswith("https://"),
        allowed_logins=frozenset(norm_login(x) for x in os.environ.get("ALLOWED_LOGINS", "").split(",") if x.strip()),
        openai_api_key=os.environ.get("OPENAI_API_KEY") or None,
        llm_base_url=(os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/"),
        llm_model=os.environ.get("LLM_MODEL") or "gpt-6.1-sol",
        llm_reasoning=os.environ.get("LLM_REASONING") or None,
        wordstat_api_key=os.environ.get("WORDSTAT_API_KEY") or None,
        wordstat_folder_id=os.environ.get("WORDSTAT_FOLDER_ID") or None,
        launch_enabled=os.environ.get("LAUNCH_ENABLED") == "1",
        remote_browser=os.environ.get("REMOTE_BROWSER") == "1",
        remote_browser_key=os.environ.get("POC_KEY") or None,
        poc_url=(os.environ.get("POC_URL") or "http://poc-browser").rstrip("/"),
        image_model=os.environ.get("IMAGE_MODEL") or None,
        site_proxy=os.environ.get("SITE_PROXY") or None,
        resume=os.environ.get("RESUME_ON_START", "1") != "0",
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN") or None,
        telegram_prefix=os.environ.get("TELEGRAM_PREFIX") or "",
        vk_api_url=(os.environ.get("VK_API_URL") or "https://ads.vk.ru").rstrip("/"),
        vk_client_id=os.environ.get("VK_CLIENT_ID") or None,
        vk_client_secret=os.environ.get("VK_CLIENT_SECRET") or None,
        vk_own_keys=os.environ.get("VK_OWN_KEYS", "1") != "0",
        telegram_admin_chat_id=os.environ.get("TELEGRAM_ADMIN_CHAT_ID") or None,
        jobs_in_web=os.environ.get("JOBS_IN_WEB", "1") != "0",
        agent_enabled=os.environ.get("AGENT_ENABLED") == "1",
        agent_logins=frozenset(norm_login(x) for x in os.environ.get("AGENT_LOGINS", "").split(",") if x.strip()),
        agent_model=os.environ.get("AGENT_MODEL") or None,
        agent_image=os.environ.get("AGENT_IMAGE") or None,
        agent_namespace=os.environ.get("AGENT_NAMESPACE") or None,
        agent_internal_url=(os.environ.get("AGENT_INTERNAL_URL") or "").rstrip("/") or None,
        agent_idle_minutes=int(os.environ.get("AGENT_IDLE_MINUTES") or 30),
        agent_max_pods=int(os.environ.get("AGENT_MAX_PODS") or 10),
        agent_user_budget=int(os.environ.get("AGENT_USER_BUDGET") or 3_000_000),
        agent_history_days=int(os.environ.get("AGENT_HISTORY_DAYS") or 90),
        agent_write=os.environ.get("AGENT_WRITE") == "1",
    )


settings = load()
