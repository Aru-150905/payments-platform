"""split groups: split_groups, split_group_members, bill_splits.group_id

Revision ID: 0010
Revises: 0009

See docs/adr/0014-groups-and-smart-settlement.md. A group is a named list of
existing accounts — no new identity/auth model (ADR 0007 Decision 4 already
settled that question for the whole platform). bill_splits.group_id is
nullable: a split has never required a group and still doesn't; group_id is
only how a split OPTIONALLY feeds into a group's net-balance/settlement
calculation.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "split_groups",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
            index=True,
        ),
    )

    op.create_table(
        "split_group_members",
        sa.Column(
            "group_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("split_groups.id"), primary_key=True,
        ),
        sa.Column(
            "account_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id"), primary_key=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )

    op.add_column(
        "bill_splits",
        sa.Column(
            "group_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("split_groups.id"), nullable=True,
        ),
    )
    op.create_index("ix_bill_splits_group_id", "bill_splits", ["group_id"])


def downgrade() -> None:
    op.drop_index("ix_bill_splits_group_id", table_name="bill_splits")
    op.drop_column("bill_splits", "group_id")
    op.drop_table("split_group_members")
    op.drop_table("split_groups")
