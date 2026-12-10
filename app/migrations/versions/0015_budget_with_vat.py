"""НДС в бюджете — настройка владельца, а не всего сервиса (было BUDGET_WITH_VAT): у пользователя и в каждом плане."""

import sqlalchemy as sa
from alembic import op

revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("budget_with_vat", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("plans", sa.Column("budget_with_vat", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("plans") as batch:
        batch.drop_column("budget_with_vat")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("budget_with_vat")
