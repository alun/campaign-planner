from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app import db
from app.db import Business, Plan, User, get_session
from app.main import app
from tests.test_flow import _login


def test_old_database_gets_public_ids(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    monkeypatch.setattr(db, "engine", engine)
    cfg = Config()
    cfg.set_main_option("script_location", "app/migrations")
    command.upgrade(cfg, "0001")
    with engine.begin() as c:
        c.execute(text("drop table alembic_version"))  # база, созданная прежним create_all
        c.execute(text("drop table telegram_links"))
        c.execute(text("insert into users (id, yandex_id, login, created_at, last_login_at) values (1, 'y', 'l', '2026-12-01', '2026-12-01')"))
        for i in (1, 2):
            c.execute(text("insert into businesses (id, user_id, url, state, created_at) "
                           "values (:i, 1, 'https://example.com/', 'profile_ready', '2026-12-01')"), {"i": i})
            c.execute(text("insert into plans (id, business_id, state, budget, days, created_at) "
                           "values (:i, :i, 'ready', 10000, 14, '2026-12-01')"), {"i": i})
    db.init_db()
    db.init_db()
    with engine.connect() as c:
        for table in ("businesses", "plans"):
            ids = c.scalars(text(f"select public_id from {table}")).all()
            assert len(set(ids)) == 2 and all(len(x) == 32 for x in ids)
        assert c.scalars(text("select business_id from plans order by id")).all() == [1, 2]
        ctx = MigrationContext.configure(c, opts={"render_as_batch": True})
        assert compare_metadata(ctx, db.Base.metadata) == []  # модели и миграции не разошлись
    command.downgrade(cfg, "0001")


def test_pages_do_not_open_by_number():
    with TestClient(app) as c:
        with get_session() as s:
            u = User(yandex_id="pub", login="pub")
            s.add(u)
            s.commit()
            b = Business(user_id=u.id, url="https://example.com/", state="profile_ready")
            s.add(b)
            s.commit()
            p = Plan(business_id=b.id, state="ready", budget=10000, days=14)
            s.add(p)
            s.commit()
        _login(c, u.id)
        get = lambda path: c.get(path, follow_redirects=False)  # noqa: E731
        assert get(f"/business/{b.public_id}").status_code == get(f"/plan/{p.public_id}").status_code == 200
        for path in (f"/business/{b.id}", f"/plan/{p.id}", "/business/%00", "/plan/%00", "/plan/нет"):
            assert get(path).headers["location"] == "/", path
        page = c.get(f"/plan/{p.public_id}").text + c.get(f"/business/{b.public_id}/campaigns").text
        assert f'/plan/{p.id}"' not in page and f'/business/{b.id}"' not in page and f"/business/{b.id}/" not in page
