import os
from dataclasses import dataclass


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None or value == "":
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return value


@dataclass(frozen=True)
class Settings:
    yandex_client_id: str
    yandex_client_secret: str
    yandex_redirect_uri: str
    database_url: str
    session_secret: str
    token_encryption_key: str
    secure_cookies: bool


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
    )


settings = load()
