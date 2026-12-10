"""Агент, Т-4 (specs/agent.md): предложения правок с согласием владельца в чате."""

import sqlalchemy as sa
from alembic import op

revision = '0019'
down_revision = '0018'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_proposals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("public_id", sa.String(32), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("conversation_id", sa.Integer(), sa.ForeignKey("agent_conversations.id", ondelete="CASCADE")),
        sa.Column("draft_id", sa.Integer(), sa.ForeignKey("drafts.id"), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("before", sa.JSON(), nullable=False),
        sa.Column("after", sa.JSON(), nullable=False),
        sa.Column("why", sa.Text(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("result", sa.Text()),
        sa.Column("told", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_agent_proposals_public_id", "agent_proposals", ["public_id"], unique=True)
    op.create_index("ix_agent_proposals_user_id", "agent_proposals", ["user_id"])
    op.create_index("ix_agent_proposals_conversation_id", "agent_proposals", ["conversation_id"])
    op.create_index("ix_agent_proposals_draft_id", "agent_proposals", ["draft_id"])


def downgrade() -> None:
    op.drop_table("agent_proposals")
