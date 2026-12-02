"""Картинка привязана к группе объявлений: суши не покажутся рядом с пиццей."""

import sqlalchemy as sa
from alembic import op

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("images", sa.Column("ad_group", sa.Integer()))


def downgrade() -> None:
    with op.batch_alter_table("images") as batch:
        batch.drop_column("ad_group")
