"""Случайные id бизнеса и плана для адресов страниц."""

import uuid

import sqlalchemy as sa
from alembic import op

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None
TABLES = ("businesses", "plans")


def upgrade() -> None:
    conn = op.get_bind()
    # На Postgres значение по умолчанию есть и в базе: прежняя версия сервиса сможет писать при выкладке и откате
    default = sa.text("replace(gen_random_uuid()::text, '-', '')") if conn.dialect.name == "postgresql" else None
    for name in TABLES:
        op.add_column(name, sa.Column("public_id", sa.String(32)))
        t = sa.table(name, sa.column("id"), sa.column("public_id"))
        for row_id in conn.scalars(sa.select(t.c.id)).all():
            conn.execute(sa.update(t).where(t.c.id == row_id).values(public_id=uuid.uuid4().hex))
        with op.batch_alter_table(name) as batch:
            batch.alter_column("public_id", existing_type=sa.String(32), nullable=False, server_default=default)
        op.create_index(f"ix_{name}_public_id", name, ["public_id"], unique=True)


def downgrade() -> None:
    for name in TABLES:
        op.drop_index(f"ix_{name}_public_id", name)
        with op.batch_alter_table(name) as batch:
            batch.drop_column("public_id")
