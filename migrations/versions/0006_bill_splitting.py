"""bill splitting: bill_splits, bill_shares

Revision ID: 0006
Revises: 0005

See docs/adr/0012-bill-splitting.md. No ledger changes: a BillSplit records
an expense that already happened outside this system, and a BillShare only
becomes a real ledger movement once it's settled — via an ordinary Payment,
not a new kind of ledger entry.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bill_splits",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column(
            "payer_account_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id"), nullable=False,
        ),
        sa.Column("description", sa.String(256), nullable=False),
        sa.Column("total_minor", sa.BigInteger, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("idempotency_key", name="uq_bill_splits_idempotency"),
        sa.CheckConstraint("total_minor > 0", name="ck_bill_splits_total_positive"),
    )

    op.create_table(
        "bill_shares",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "bill_split_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bill_splits.id"), nullable=False, index=True,
        ),
        sa.Column(
            "account_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id"), nullable=False,
        ),
        sa.Column("share_minor", sa.BigInteger, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="owed"),
        sa.Column(
            "settled_payment_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("payments.id"), nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.CheckConstraint("share_minor > 0", name="ck_bill_shares_positive"),
        sa.UniqueConstraint(
            "bill_split_id", "account_id", name="uq_bill_shares_split_account"
        ),
    )


def downgrade() -> None:
    op.drop_table("bill_shares")
    op.drop_table("bill_splits")
