from __future__ import annotations

from datetime import datetime

from sqlmodel import Field, SQLModel

from .core import UTCDateTime, utc_now

# Cleared bytes the library deliberately rejected. A `duplicate` record is only a
# spare copy of something kept, so it never blocks that content's recovery.
REJECTED_DISPOSITIONS: tuple[str, ...] = ("discard", "superseded")


class ClearedContent(SQLModel, table=True):
    """Bytes that `clean` permanently deleted from the library trash.

    The catalog row and the file are gone, but the decision is not: source sync
    treats a remote file with this hash and size as already declined, so emptying
    the trash never brings rejected content back as new.
    """

    __tablename__ = "cleared_content"

    sha256: str = Field(primary_key=True)
    size_bytes: int
    disposition: str
    relative_path: str
    cleared_at: datetime = Field(default_factory=utc_now, sa_type=UTCDateTime)
