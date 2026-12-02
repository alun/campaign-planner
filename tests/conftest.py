import os
import tempfile

import pytest
from cryptography.fernet import Fernet

os.environ.update(
    YANDEX_CLIENT_ID="x", YANDEX_CLIENT_SECRET="x", YANDEX_REDIRECT_URI="http://localhost/cb", SESSION_SECRET="x" * 32,
    TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(), DATABASE_URL=f"sqlite:///{tempfile.mkdtemp()}/t.db",
    OPENAI_API_KEY="", WORDSTAT_API_KEY="k", WORDSTAT_FOLDER_ID="f",
    RESUME_ON_START="0",  # иначе старт приложения в тесте запускал бы недоделанное из соседних тестов
)


@pytest.fixture(autouse=True)
def no_web_search(monkeypatch):
    """Поиск платный: без подмены запрос уходит в никуда и сервис работает только по сайту."""
    from app import websearch
    monkeypatch.setattr(websearch, "URL", "http://127.0.0.1:9/")
