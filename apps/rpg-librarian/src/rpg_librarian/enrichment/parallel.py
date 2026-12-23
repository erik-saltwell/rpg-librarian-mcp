"""Run several enrichment jobs at once, each in a process of its own.

Each process has its own catalog session and commits one entry at a time, so they
share the catalog the way separate `enrich` runs would.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ProcessPoolExecutor, wait
from dataclasses import dataclass
from multiprocessing import get_context, parent_process
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn

from .. import progress
from ..observability import CallTracker, configure_wide_event_logs

# DriveThruRPG answers slowly, so its rows are shared among this many processes, each
# still pausing between its own requests. The others are one process each: RPGGeek asks
# clients to go slowly, and Google shares one search among entries with equal queries.
_WORKERS = {"dtrpg": 4}


@dataclass(frozen=True)
class Job:
    source: str
    label: str
    entry_ids: list[int]


def split(source: str, entry_ids: Sequence[int]) -> list[Job]:
    count = _WORKERS.get(source, 1)
    shares = [list(entry_ids[index::count]) for index in range(count)]
    return [
        Job(source, f"{source} {number}" if count > 1 else source, share)
        for number, share in enumerate(shares, start=1)
        if share
    ]


def run_jobs[T](
    jobs: Sequence[Job], catalog_path: Path, work: Callable[[Job, Path], T]
) -> list[T | BaseException]:
    """Each job's result, or the exception that ended it, in the order given. One job
    failing does not stop the others. `work` must be a module-level function."""
    if not jobs:
        return []
    with TemporaryDirectory(prefix="rpg-librarian-") as folder:
        snapshots = [Path(folder) / f"{index}.json" for index in range(len(jobs))]
        with (
            ProcessPoolExecutor(len(jobs), mp_context=get_context("spawn")) as pool,
            _display() as display,
        ):
            tasks = [display.add_task(job.label, total=None, errors=0) for job in jobs]
            futures: list[Future[T]] = [
                pool.submit(_work, job, catalog_path, snapshot, work)
                for job, snapshot in zip(jobs, snapshots, strict=True)
            ]
            waiting = True
            while waiting:
                waiting = bool(wait(futures, timeout=1).not_done)
                for task, snapshot in zip(tasks, snapshots, strict=True):
                    if snapshot.exists():
                        state = json.loads(snapshot.read_text())
                        display.update(
                            task,
                            completed=state["completed"],
                            total=state["total"],
                            errors=state["errors"],
                        )
        return [future.exception() or future.result() for future in futures]


def _display() -> Progress:
    return Progress(
        TextColumn("{task.description}"),
        TextColumn("- {task.completed}/{task.total}"),
        TextColumn("- {task.fields[errors]} errors"),
        BarColumn(),
        TimeElapsedColumn(),
        console=Console(file=sys.stderr),
    )


def _work(
    job: Job, catalog_path: Path, snapshot: Path, work: Callable[[Job, Path], Any]
) -> Any:
    threading.Thread(target=_stop_with_parent, daemon=True).start()
    configure_wide_event_logs(catalog_path)
    progress.configure(snapshot)
    arguments = {"worker": job.label, "entries": len(job.entry_ids)}
    with CallTracker("enrich", transport="worker", arguments=arguments):
        return work(job, catalog_path)


def _stop_with_parent() -> None:
    """The parent holds the job lock, so no work may outlive it. Uncommitted work is
    rolled back by SQLite."""
    parent = parent_process()
    assert parent is not None
    parent.join()
    os._exit(1)
