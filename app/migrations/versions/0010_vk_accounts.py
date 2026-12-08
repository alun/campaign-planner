"""VK Реклама: токен кабинета сервиса и кабинеты владельцев, выдавшие ему доступ (specs/vk-ads.md, ВК-01–ВК-04)."""

import sqlalchemy as sa
from alembic import op

revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade() -> None:
    service = op.create_table(
        "vk_service",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("cabinet_id", sa.String(64)),
        sa.Column("access_token_enc", sa.Text()),
        sa.Column("refresh_token_enc", sa.Text()),
        sa.Column("token_expires_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(service, [{"id": 1}])  # строка есть всегда: обновление токена блокирует её, а не вставляет наперегонки
    op.create_table(
        "vk_accounts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False, unique=True),
        sa.Column("external_id", sa.String(64), nullable=False, unique=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("username", sa.String(255)),
        sa.Column("name", sa.String(255)),
        sa.Column("rights", sa.String(255)),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reminded_at", sa.DateTime(timezone=True)),
        sa.Column("connected_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("vk_accounts")
    op.drop_table("vk_service")
