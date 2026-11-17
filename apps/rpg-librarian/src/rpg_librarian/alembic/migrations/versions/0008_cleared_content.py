"""Remember content that `clean` permanently deleted from the trash.

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cleared_content",
        sa.Column("sha256", sa.String(), primary_key=True),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("disposition", sa.String(), nullable=False),
        sa.Column("relative_path", sa.String(), nullable=False),
        sa.Column("cleared_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("cleared_content")
