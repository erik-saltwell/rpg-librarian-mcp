"""Write a markdown stats report beside the catalog after each nightly sync."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..db import readonly_connection
from ..paths import TRASH_DIRNAME

REPORT_NAME = "library-stats.md"
WINDOW_DAYS = 28


def write_report(catalog: Path, *, now: datetime | None = None) -> Path:
    now = now or datetime.now(UTC)
    path = catalog.parent / REPORT_NAME
    text = render(catalog, now)
    partial = path.with_suffix(".md.part")
    partial.write_text(text)
    partial.replace(path)
    return path


def render(catalog: Path, now: datetime) -> str:
    totals, by_type, by_month, first_seen = library_counts(catalog)
    local_now = now.astimezone()
    lines = [
        "# Library stats",
        "",
        f"Generated {local_now:%Y-%m-%d %H:%M %Z} from `{catalog}`.",
        "",
        "## Library now",
        "",
        f"**{totals:,} files** across **{len(by_type)} product types**.",
        "",
        "| Product type | Products | Files |",
        "|---|---:|---:|",
    ]
    lines += [
        f"| {name} | {products:,} | {files:,} |" for name, products, files in by_type
    ]
    lines += [
        "",
        "## Files landed by month",
        "",
        "Files now in the library, by the month the catalog first recorded them. "
        f"History starts when the catalog was built ({first_seen}), so the first "
        "months include that initial build rather than real arrivals.",
        "",
        "| Month | Files landed |",
        "|---|---:|",
    ]
    lines += [f"| {month} | {count:,} |" for month, count in by_month]
    lines += ["", f"## Sync runs, past {WINDOW_DAYS} days", ""]
    lines += sync_tables(catalog.parent / "logs" / "sync-sources", now)
    return "\n".join(lines) + "\n"


def library_counts(catalog: Path):
    top = (
        "CASE WHEN instr(f.relative_path,'/')=0 THEN '' "
        "ELSE substr(f.relative_path,1,instr(f.relative_path,'/')-1) END"
    )
    live = (
        "FROM file f JOIN root r ON r.id=f.root_id "
        "WHERE r.kind='library' AND f.missing_since IS NULL "
        f"AND {top} != '{TRASH_DIRNAME}'"
    )
    with readonly_connection(catalog) as db:
        by_type = db.execute(
            f"SELECT {top} t, "
            "count(DISTINCT coalesce(fe.product_id, pe.product_id)), count(*) "
            "FROM file f JOIN root r ON r.id=f.root_id "
            "LEFT JOIN entry fe ON fe.file_id=f.id "
            "LEFT JOIN entry pe ON pe.pack_id=f.pack_id "
            "WHERE r.kind='library' AND f.missing_since IS NULL "
            f"AND {top} != '{TRASH_DIRNAME}' GROUP BY t ORDER BY 3 DESC, 1"
        ).fetchall()
        by_month = db.execute(
            f"SELECT substr(f.created_at,1,7) m, count(*) {live} GROUP BY m ORDER BY m"
        ).fetchall()
        first_seen = db.execute(
            f"SELECT substr(min(f.created_at),1,10) {live}"
        ).fetchone()[0]
    by_type = [
        (name or "(library root)", products, files) for name, products, files in by_type
    ]
    return sum(files for _, _, files in by_type), by_type, by_month, first_seen or "n/a"


def _field(source: dict, name: str, old: str | None = None):
    """A receipt counter; receipts before the shared vocabulary used `old`."""
    value = source.get(name)
    return source.get(old) if value is None and old is not None else value


def _hashed(source: dict, unit: str):
    """Library candidates plus, for an in-place source, its own files."""
    parts = [
        _field(source, f"hashed_{unit}", f"local_hashed_{unit}"),
        source.get(f"source_hashed_{unit}"),
    ]
    present = [part for part in parts if isinstance(part, int)]
    return sum(present) if present else None


# One vocabulary for every source type; see the footnote in `sync_tables`.
COLUMNS = [
    ("Started", lambda s: _local(s.get("started_at"))),
    ("Outcome", lambda s: s.get("outcome", "—")),
    ("Duration", lambda s: _duration(s.get("started_at"), s.get("finished_at"))),
    ("Seen", lambda s: _n(_field(s, "seen", "observed"))),
    ("Proofs reused", lambda s: _n(s.get("ownership_reused"))),
    ("Re-checked", lambda s: _n(s.get("ownership_reclassified"))),
    ("Hashed files", lambda s: _n(_hashed(s, "files"))),
    ("Hashed GB", lambda s: _gb(_hashed(s, "bytes"))),
    ("Fetched files", lambda s: _n(_field(s, "fetched_files", "downloaded_files"))),
    ("Fetched GB", lambda s: _gb(_field(s, "fetched_bytes", "downloaded_bytes"))),
    ("New files", lambda s: _n(_field(s, "new_files", "pending"))),
    ("Published", lambda s: _n(s.get("published"))),
]
# Only meaningful for sources reached over the network.
ONEDRIVE_COLUMNS = [
    ("Requests", lambda s: _n(s.get("request_attempts"))),
    ("Retries", lambda s: _n(s.get("retry_events"))),
]


def sync_tables(logs: Path, now: datetime) -> list[str]:
    since = now - timedelta(days=WINDOW_DAYS)
    runs: dict[str, list[dict]] = defaultdict(list)
    for summary in sorted(logs.glob("*/summary.json")):
        try:
            record = json.loads(summary.read_text())
        except (OSError, ValueError):
            continue
        for source in record.get("sources", []):
            started = _parse(source.get("started_at") or record.get("started_at"))
            if started is None or started < since:
                continue
            # A setup failure has no source of its own; keep it out of the tables.
            if source.get("name") == "sync setup":
                continue
            runs[source["name"]].append(source)
    if not runs:
        return ["No sync runs in this period."]
    lines = []
    for name in sorted(runs):
        rows = sorted(runs[name], key=lambda s: s.get("started_at") or "", reverse=True)
        # Receipts from before sources recorded their provider were all OneDrive.
        columns = COLUMNS + (
            ONEDRIVE_COLUMNS
            if any(s.get("provider", "onedrive") == "onedrive" for s in rows)
            else []
        )
        lines += [
            f"### {name}",
            "",
            "| " + " | ".join(c for c, _ in columns) + " |",
            "|"
            + "|".join("---" if i < 2 else "---:" for i in range(len(columns)))
            + "|",
        ]
        lines += ["| " + " | ".join(f(s) for _, f in columns) + " |" for s in rows]
        lines.append("")
    lines += [
        "Seen is every file the source lists. Proofs reused were matched from saved "
        "proofs; re-checked files needed a fresh comparison. Hashed counts files "
        "read to prove their content: library copies, plus a local source's own "
        "files, which are hashed where they sit. Fetched is what was brought local: "
        "downloads for OneDrive, copies into the inbox for a local folder. New "
        "files is what remained after matching; above the threshold, a run stops "
        "for manual approval and publishes nothing. Many fetched files with nothing "
        "published means the run is spending its time on checking, not on new "
        "content. Requests and retries apply to OneDrive sources only.",
    ]
    return lines


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _local(value: str | None) -> str:
    parsed = _parse(value)
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M") if parsed else "—"


def _duration(start: str | None, end: str | None) -> str:
    begun, ended = _parse(start), _parse(end)
    if not (begun and ended):
        return "—"
    minutes = round((ended - begun).total_seconds() / 60)
    return f"{minutes // 60}h {minutes % 60:02d}m"


def _n(value) -> str:
    return f"{value:,}" if isinstance(value, int) else "—"


def _gb(value) -> str:
    return f"{value / 1e9:,.1f}" if isinstance(value, int) else "—"
