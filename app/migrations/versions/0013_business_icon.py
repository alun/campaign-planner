"""Иконка объявлений VK у бизнеса (specs/vk-ads.md, ВК-06): PNG 256×256 с сайта или от владельца."""

import sqlalchemy as sa
from alembic import op

revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("businesses") as t:
        t.add_column(sa.Column("icon", sa.LargeBinary()))
        t.add_column(sa.Column("icon_from", sa.String(1000)))


def downgrade() -> None:
    with op.batch_alter_table("businesses") as t:
        t.drop_column("icon_from")
        t.drop_column("icon")
