"""Площадка плана (specs/vk-ads.md, Т-2): yandex_direct у всех прежних планов."""

import sqlalchemy as sa
from alembic import op

revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("plans") as t:
        t.add_column(sa.Column("platform", sa.String(32), nullable=False, server_default="yandex_direct"))


def downgrade() -> None:
    with op.batch_alter_table("plans") as t:
        t.drop_column("platform")
