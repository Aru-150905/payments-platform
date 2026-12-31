"""spending limits: account_limits

Revision ID: 0007
Revises: 0006

See docs/adr/0013-spending-limits.md. Opt-in per-account caps, checked in
app/services/payments.py before the ledger is ever touched — a rejected
payment here never reaches ledger.post(), so it costs nothing to reject.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "account_limits",
        sa.Column(
            "account_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id"), primary_key=True,
        ),
        sa.Column("daily_limit_minor", sa.BigInteger, nullable=True),
        sa.Column("monthly_limit_minor", sa.BigInteger, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), onupdate=sa.func.now(),
        ),
        sa.CheckConstraint(
            "daily_limit_minor IS NOT NULL OR monthly_limit_minor IS NOT NULL",
            name="ck_account_limits_at_least_one",
        ),
        sa.CheckConstraint(
            "daily_limit_minor IS NULL OR daily_limit_minor > 0",
            name="ck_account_limits_daily_positive",
        ),
        sa.CheckConstraint(
            "monthly_limit_minor IS NULL OR monthly_limit_minor > 0",
            name="ck_account_limits_monthly_positive",
        ),
    )


def downgrade() -> None:
    op.drop_table("account_limits")
