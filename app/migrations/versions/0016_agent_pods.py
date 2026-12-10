"""Агент, Т-2 (specs/agent.md): назначение ключа, расход токенов модели, поды агентов."""

import sqlalchemy as sa
from alembic import op

revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("agent_keys") as t:
        t.add_column(sa.Column("purpose", sa.String(8), nullable=False, server_default="user"))
    op.create_table(
        "agent_usage",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("day", sa.String(10), primary_key=True),
        sa.Column("tokens", sa.BigInteger(), nullable=False),
        sa.Column("requests", sa.Integer(), nullable=False),
    )
    op.create_table(
        "agent_pods",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("pod", sa.String(63), nullable=False),
        sa.Column("key_enc", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("active_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("agent_pods")
    op.drop_table("agent_usage")
    with op.batch_alter_table("agent_keys") as t:
        t.drop_column("purpose")
