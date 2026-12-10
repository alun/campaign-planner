"""Свои картинки владельца и картинки с сайта рядом с нарисованными: откуда картинка и её размер."""

import sqlalchemy as sa
from alembic import op

revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("images", sa.Column("source", sa.String(16), nullable=False, server_default="drawn"))
    op.add_column("images", sa.Column("width", sa.Integer()))
    op.add_column("images", sa.Column("height", sa.Integer()))


def downgrade() -> None:
    with op.batch_alter_table("images") as batch:
        batch.drop_column("height")
        batch.drop_column("width")
        batch.drop_column("source")
