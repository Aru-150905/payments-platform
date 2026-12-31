"""group_settlements

Revision ID: 0011
Revises: 0010

See docs/adr/0014-groups-and-smart-settlement.md and app/db/models.py's
GroupSettlement docstring for why this exists: a smart-settlement transfer
can't cleanly point back at the individual BillShare rows it settles (the
mapping is N:M), so it's recorded as its own fact instead, and
group_net_balances() nets it against the raw share-based balance.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "group_settlements",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "group_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("split_groups.id"), nullable=False, index=True,
        ),
        sa.Column(
            "payment_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("payments.id"), nullable=False,
        ),
        sa.Column(
            "debtor_account_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id"), nullable=False,
        ),
        sa.Column(
            "creditor_account_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id"), nullable=False,
        ),
        sa.Column("amount_minor", sa.BigInteger, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("group_settlements")
