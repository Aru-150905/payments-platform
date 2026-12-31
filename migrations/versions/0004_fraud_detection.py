"""fraud detection: flagged_payments

Revision ID: 0004
Revises: 0003

See docs/adr/0010-fraud-detection.md. One table: a hold for human review,
written by a new consumer group (app/events/fraud_consumer.py) reacting to
`payment.authorized` off the existing event stream — nothing here changes
how a payment is created or authorized.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "flagged_payments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "payment_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("payments.id"), nullable=False, index=True,
        ),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("detail", sa.String(256), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("flagged_payments")
