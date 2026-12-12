from __future__ import annotations

from datetime import datetime

from sqlalchemy import Column, ForeignKey, Index, Integer
from sqlmodel import Field, SQLModel

from .core import UTCDateTime, utc_now


class ExportRecord(SQLModel, table=True):
    """One file copied by `export` to one destination folder.

    `export` skips a file that already has a record for the destination, whether or
    not the copy is still there: clearing the destination after uploading it never
    causes a re-export. `sha256` is the content that was copied, so identical content
    held by another file row is not exported to the same destination twice.
    """

    __tablename__ = "export_record"
    __table_args__ = (
        Index("ix_export_record_destination_sha256", "destination", "sha256"),
    )

    file_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("file.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    # The resolved destination folder, as an absolute path.
    destination: str = Field(primary_key=True)
    sha256: str = Field(nullable=False)
    size_bytes: int = Field(nullable=False)
    # Where the copy was written, relative to the destination.
    relative_path: str = Field(nullable=False)
    exported_at: datetime = Field(default_factory=utc_now, sa_type=UTCDateTime)
