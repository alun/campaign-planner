"""Миграции применяются при запуске сервиса (app.db.init_db).

Новая: поменять модели в app/db.py, затем uv run --env-file .env alembic revision --autogenerate -m "что меняется"
и проверить файл глазами. DATABASE_URL должен указывать на локальную базу, приведённую к последней версии.
"""

from alembic import context

from app.db import Base, engine

with engine.connect() as conn:
    # batch: SQLite не умеет менять колонки, таблица пересоздаётся
    context.configure(connection=conn, target_metadata=Base.metadata, render_as_batch=conn.dialect.name == "sqlite")
    with context.begin_transaction():
        context.run_migrations()
