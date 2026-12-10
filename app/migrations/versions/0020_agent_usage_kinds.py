"""Агент: расход модели по видам токенов — новый вход, вход из кэша, выход. В лимит кэш идёт с весом 0,1."""

import sqlalchemy as sa
from alembic import op

revision = '0020'
down_revision = '0019'
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("fresh", "cached", "output"):
        op.add_column("agent_usage", sa.Column(name, sa.BigInteger(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("agent_usage") as batch:
        for name in ("fresh", "cached", "output"):
            batch.drop_column(name)
