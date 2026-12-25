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
from contextlib import suppress
from dataclasses import dataclass
from multiprocessing import get_context, parent_process
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn

from .. import progress
from ..observability import CallTracker, configure_wide_event_logs

# DriveThruRPG and LLM text analysis spend most of their time waiting on remote
# responses, so their rows are shared among four processes each. The others stay at one
# process: RPGGeek asks clients to go slowly, and Google shares one search among entries
# with equal queries.
_WORKERS = {"dtrpg": 4, "text_analysis": 4}


@dataclass(frozen=True)
class Job:
    source: str
    label: str
    entry_ids: list[int]
    repair: bool = False
    force: bool = False
    context_prefix: str | None = None
    deadline_seconds: float | None = None


def split(
    source: str,
    entry_ids: Sequence[int],
    *,
    repair: bool = False,
    force: bool = False,
    context_prefix: str | None = None,
    deadline_seconds: float | None = None,
) -> list[Job]:
    count = _WORKERS.get(source, 1)
    shares = [list(entry_ids[index::count]) for index in range(count)]
    return [
        Job(
            source,
            f"{source} {number}" if count > 1 else source,
            share,
            repair=repair,
            force=force,
            context_prefix=context_prefix,
            deadline_seconds=deadline_seconds,
        )
        for number, share in enumerate(shares, start=1)
        if share
    ]


def _read_snapshot(snapshot: Path) -> dict[str, Any] | None:
    with suppress(OSError, json.JSONDecodeError):
        return json.loads(snapshot.read_text())
    return None


def _report_batch_progress(
    jobs: Sequence[Job], snapshots: Sequence[Path], *, force: bool = False
) -> None:
    completed = 0
    total = 0
    errors = 0
    by_source: dict[str, list[int]] = {}
    for job, snapshot in zip(jobs, snapshots, strict=True):
        state = _read_snapshot(snapshot)
        done = int(state.get("completed") or 0) if state else 0
        job_total = (
            int(state["total"])
            if state and state.get("total") is not None
            else len(job.entry_ids)
        )
        job_errors = int(state.get("errors") or 0) if state else 0
        completed += done
        total += job_total
        errors += job_errors
        acc = by_source.setdefault(job.source, [0, 0])
        acc[0] += done
        acc[1] += job_total
    detail = " · ".join(f"{src} {done}/{tot}" for src, (done, tot) in by_source.items())
    progress.report(
        "Enriching (parallel)",
        completed=completed,
        total=total,
        unit="entries",
        detail=detail,
        errors=errors,
        force=force,
    )


def run_jobs[T](
    jobs: Sequence[Job], catalog_path: Path, work: Callable[[Job, Path], T]
) -> list[T | BaseException]:
    """Each job's result, or the exception that ended it, in the order given. One job
    failing does not stop the others. `work` must be a module-level function."""
    if not jobs:
        return []
    with TemporaryDirectory(prefix="rpg-librarian-") as folder:
        snapshots = [Path(folder) / f"{index}.json" for index in range(len(jobs))]
        batch_mode = progress.active()
        with ProcessPoolExecutor(len(jobs), mp_context=get_context("spawn")) as pool:
            futures: list[Future[T]] = [
                pool.submit(_work, job, catalog_path, snapshot, work)
                for job, snapshot in zip(jobs, snapshots, strict=True)
            ]
            if batch_mode:
                _report_batch_progress(jobs, snapshots, force=True)
                while wait(futures, timeout=1).not_done:
                    _report_batch_progress(jobs, snapshots)
                _report_batch_progress(jobs, snapshots, force=True)
            else:
                with _display() as display:
                    tasks = [
                        display.add_task(job.label, total=len(job.entry_ids), errors=0)
                        for job in jobs
                    ]
                    waiting = True
                    while waiting:
                        waiting = bool(wait(futures, timeout=1).not_done)
                        for task, snapshot in zip(tasks, snapshots, strict=True):
                            state = _read_snapshot(snapshot)
                            if state is None:
                                continue
                            display.update(
                                task,
                                completed=state.get("completed", 0),
                                total=state.get("total"),
                                errors=state.get("errors", 0),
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
