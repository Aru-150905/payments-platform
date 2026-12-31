"""recurring payments: subscriptions

Revision ID: 0005
Revises: 0004

See docs/adr/0011-recurring-payments.md. `interval_seconds` instead of a
DAILY/WEEKLY/MONTHLY enum — see app/db/models.py's Subscription docstring
for why a plain number is the more honest schema here.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "subscriptions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column(
            "payer_account_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id"), nullable=False,
        ),
        sa.Column(
            "payee_account_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id"), nullable=False,
        ),
        sa.Column("amount_minor", sa.BigInteger, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("interval_seconds", sa.BigInteger, nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cycle_number", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("failure_count", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), onupdate=sa.func.now(),
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_subscriptions_idempotency"),
        sa.CheckConstraint("amount_minor > 0", name="ck_subscriptions_amount_positive"),
        sa.CheckConstraint("interval_seconds > 0", name="ck_subscriptions_interval_positive"),
        sa.CheckConstraint(
            "payer_account_id <> payee_account_id",
            name="ck_subscriptions_distinct_accounts",
        ),
    )
    # The scheduler's due-query is `status = 'active' AND next_run_at <=
    # now()` every few seconds for as long as the process runs — worth a
    # composite index rather than a sequential scan over every subscription
    # that ever existed, active or not.
    op.create_index(
        "ix_subscriptions_due", "subscriptions", ["status", "next_run_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_subscriptions_due", table_name="subscriptions")
    op.drop_table("subscriptions")
