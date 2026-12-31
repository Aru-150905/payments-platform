"""index created_at on instruments, trades, flagged_payments, subscriptions, bill_splits

Revision ID: 0009
Revises: 0008

Same reasoning as 0008 (accounts/payments), applied to the rest of the
GET list endpoints that do `ORDER BY created_at DESC LIMIT N` with no
filter: GET /instruments, GET /trades, GET /fraud/flags, GET /subscriptions,
GET /bill-splits (app/api/*.py). None of these columns were indexed, so
each call was a full-table sort. Plain b-tree DESC indexes, matching 0008's
choice, since every one of these queries only ever seeks "most recent N".
"""
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

_TARGETS = [
    ("ix_instruments_created_at", "instruments"),
    ("ix_trades_created_at", "trades"),
    ("ix_flagged_payments_created_at", "flagged_payments"),
    ("ix_subscriptions_created_at", "subscriptions"),
    ("ix_bill_splits_created_at", "bill_splits"),
]


def upgrade() -> None:
    for name, table in _TARGETS:
        op.create_index(
            name, table, ["created_at"], unique=False,
            postgresql_ops={"created_at": "DESC"},
        )


def downgrade() -> None:
    for name, table in reversed(_TARGETS):
        op.drop_index(name, table_name=table)
