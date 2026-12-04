"""«Регион на карте», заданный через сервис, — храним на черновике, чтобы сверять с ним, а не с городами плана."""

import sqlalchemy as sa
from alembic import op

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("drafts", sa.Column("geo", sa.JSON()))


def downgrade() -> None:
    with op.batch_alter_table("drafts") as batch:
        batch.drop_column("geo")
