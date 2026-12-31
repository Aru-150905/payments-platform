"""index accounts.created_at and payments.created_at

Revision ID: 0008
Revises: 0007

GET /accounts and GET /payments (app/api/routes.py) both do
`ORDER BY created_at DESC LIMIT 500` with no filter, and neither column was
indexed — every call was a full-table sort. Harmless at today's row counts,
but the two hottest read endpoints in the console degrading together as the
tables grow is exactly the kind of thing that's cheap to fix now and easy to
forget until it shows up as a slow dashboard later. Plain b-tree DESC
indexes, since both queries only ever seek "most recent N".
"""
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_accounts_created_at", "accounts", ["created_at"], unique=False,
        postgresql_ops={"created_at": "DESC"},
    )
    op.create_index(
        "ix_payments_created_at", "payments", ["created_at"], unique=False,
        postgresql_ops={"created_at": "DESC"},
    )


def downgrade() -> None:
    op.drop_index("ix_payments_created_at", table_name="payments")
    op.drop_index("ix_accounts_created_at", table_name="accounts")
