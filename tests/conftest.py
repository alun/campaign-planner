import os
import tempfile

from cryptography.fernet import Fernet

os.environ.update(
    YANDEX_CLIENT_ID="x", YANDEX_CLIENT_SECRET="x", YANDEX_REDIRECT_URI="http://localhost/cb", SESSION_SECRET="x" * 32,
    TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(), DATABASE_URL=f"sqlite:///{tempfile.mkdtemp()}/t.db",
    OPENAI_API_KEY="", WORDSTAT_API_KEY="k", WORDSTAT_FOLDER_ID="f",
)
