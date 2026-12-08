"""Кабинет VK по ключам API самого владельца (docs/vk-ads.md): ключи и токен этого кабинета, секрет — зашифрован."""

import sqlalchemy as sa
from alembic import op

revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("vk_accounts") as t:
        t.add_column(sa.Column("client_id", sa.String(255)))
        t.add_column(sa.Column("client_secret_enc", sa.Text()))
        t.add_column(sa.Column("access_token_enc", sa.Text()))
        t.add_column(sa.Column("refresh_token_enc", sa.Text()))
        t.add_column(sa.Column("token_expires_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    with op.batch_alter_table("vk_accounts") as t:
        for c in ("token_expires_at", "refresh_token_enc", "access_token_enc", "client_secret_enc", "client_id"):
            t.drop_column(c)
