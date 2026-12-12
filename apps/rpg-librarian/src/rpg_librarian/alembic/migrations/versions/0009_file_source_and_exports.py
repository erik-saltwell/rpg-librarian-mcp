"""add file.source and export_record

`file.source` names the intake that first brought a file in (a sync source, a declared
intake name, or `manual`); its intake time is the existing `created_at`. Every existing
file starts as `manual`; `rpg-librarian intake backfill` then marks the files that sync
journals bind to a registered source.

`export_record` remembers which files `export` has copied to which destination folder.

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "file",
        sa.Column("source", sa.String(), nullable=False, server_default="manual"),
    )
    op.create_index("ix_file_source", "file", ["source"])
    op.create_table(
        "export_record",
        sa.Column(
            "file_id",
            sa.Integer(),
            sa.ForeignKey("file.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("destination", sa.String(), primary_key=True),
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("relative_path", sa.String(), nullable=False),
        sa.Column("exported_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_export_record_destination_sha256",
        "export_record",
        ["destination", "sha256"],
    )


def downgrade() -> None:
    op.drop_index("ix_export_record_destination_sha256", table_name="export_record")
    op.drop_table("export_record")
    op.drop_index("ix_file_source", table_name="file")
    with op.batch_alter_table("file") as batch:
        batch.drop_column("source")
