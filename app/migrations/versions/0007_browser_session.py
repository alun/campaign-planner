"""Сессия браузера Яндекса в БД (шифрованная) для действий вне API — переживает перезапуск пода."""

import sqlalchemy as sa
from alembic import op

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ad_accounts", sa.Column("browser_session_enc", sa.Text()))
    op.add_column("ad_accounts", sa.Column("browser_session_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    with op.batch_alter_table("ad_accounts") as batch:
        batch.drop_column("browser_session_at")
        batch.drop_column("browser_session_enc")
