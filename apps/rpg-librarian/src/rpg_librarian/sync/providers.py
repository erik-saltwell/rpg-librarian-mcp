"""Provider boundary: observation, version checks and verified downloads."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from rpg_librarian_tools.errors import SourceBudgetExceeded
from rpg_librarian_tools.onedrive import OneDrive

from ..batch.records import now
from ..errors import UsageError
from ..imports.auth import TokenProvider
from ..imports.discovery import content_version, discover
from ..imports.state import State
from ..imports.transfer import destination_path
from ..infrastructure.walk import is_filtered
from .registry import Registry


@dataclass(frozen=True)
class RemoteFile:
    identity: str
    version: str
    path: str
    size: int

    def record(self) -> dict:
        return asdict(self)


class Provider(Protocol):
    def observe(self) -> list[RemoteFile]: ...
    def validate(self, item: RemoteFile) -> None: ...
    def download(self, item: RemoteFile, destination: Path) -> str: ...
    def close(self) -> None: ...


class InPlaceProvider(Provider, Protocol):
    """Optional capability: content readable where it sits (`in_place` is True).

    The engine then proves files with `hash` and publishes straight from `path`
    instead of staging downloads.
    """

    in_place: bool

    def path(self, item: RemoteFile) -> Path: ...
    def hash(self, item: RemoteFile) -> str: ...


class OneDriveProvider:
    def __init__(
        self,
        registry: Registry,
        source: dict,
        state: State,
        deadline: float,
        diagnostic: Callable[[dict], None] | None = None,
    ):
        config = registry.config(source)
        self.credentials = TokenProvider(config)
        self.diagnostic = diagnostic
        self.client = OneDrive(
            self.access_token,
            config.drive,
            config.root,
            deadline,
            refresh_token=lambda: self.access_token(force_refresh=True),
            diagnostic=diagnostic,
        )
        self.state, self.deadline = state, deadline
        self.checked_parents: set[str] = set()

    def access_token(self, *, force_refresh: bool = False) -> str:
        previous = self.credentials.expires_at
        try:
            value = self.credentials.get(force_refresh=force_refresh)
        except Exception as error:
            if self.diagnostic:
                self.diagnostic(
                    {
                        "operation": "token",
                        "outcome": "failed",
                        "error_type": type(error).__name__,
                        "force_refresh": force_refresh,
                    }
                )
            raise
        if self.diagnostic and (
            previous != self.credentials.expires_at or force_refresh
        ):
            self.diagnostic(
                {
                    "operation": "token",
                    "outcome": "completed",
                    "force_refresh": force_refresh,
                    "expires_at_epoch": self.credentials.expires_at,
                    "renewed_at": now(),
                }
            )
        return value

    def observe(self) -> list[RemoteFile]:
        if "folder" not in self.client.metadata(self.client.root):
            raise RuntimeError("Registered source is no longer a folder.")
        if not discover(self.state, self.client, self.deadline):
            raise SourceBudgetExceeded(
                "Source discovery is incomplete; nothing admitted."
            )
        return [
            RemoteFile(r["id"], r["version"], r["path"], r["size"])
            for r in self.state.db.execute(
                "SELECT * FROM remote WHERE eligible=1 AND deleted=0 ORDER BY path,id"
            )
            if not any(is_filtered(Path(part)) for part in Path(r["path"]).parts)
        ]

    def validate(self, item: RemoteFile) -> None:
        if time.monotonic() >= self.deadline:
            raise SourceBudgetExceeded("Source time budget reached; progress saved.")
        actual = self.client.metadata(item.identity)
        row = self.state.db.execute(
            "SELECT data FROM remote WHERE id=?", (item.identity,)
        ).fetchone()
        if row is None:
            raise RuntimeError("Source observation missing; run discovery again.")
        recorded = json.loads(row[0])
        if (
            "deleted" in actual
            or content_version(actual) != item.version
            or actual.get("size") != item.size
        ):
            raise RuntimeError(
                "Source content changed; retry discovery on the next run."
            )
        if actual.get("name") != recorded.get("name") or actual.get(
            "parentReference", {}
        ).get("id") != recorded.get("parentReference", {}).get("id"):
            raise RuntimeError("Source moved or renamed since discovery.")
        parent = actual.get("parentReference", {}).get("id")
        visited: set[str] = set()
        while (
            parent and parent != self.client.root and parent not in self.checked_parents
        ):
            if parent in visited:
                raise RuntimeError("Source ancestry contains a cycle.")
            visited.add(parent)
            row = self.state.db.execute(
                "SELECT data FROM remote WHERE id=?", (parent,)
            ).fetchone()
            if row is None:
                raise RuntimeError("Source ancestry incomplete.")
            expected, current = json.loads(row[0]), self.client.metadata(parent)
            if (
                "deleted" in current
                or current.get("name", "").startswith("_")
                or current.get("name") != expected.get("name")
                or current.get("parentReference", {}).get("id")
                != expected.get("parentReference", {}).get("id")
            ):
                raise RuntimeError("Source ancestry changed; retry discovery.")
            parent = current.get("parentReference", {}).get("id")
        if not parent:
            raise RuntimeError("Source item left the registered folder.")
        self.checked_parents.update(visited)

    def download(self, item: RemoteFile, destination: Path) -> str:
        self.validate(item)
        digest = self.client.download(item.identity, destination, item.size)
        self.validate(item)
        return digest

    def close(self) -> None:
        self.client.close()


class SourceUnavailable(UsageError):
    """A local source folder is missing or not on its registered drive.

    Deliberately not retryable: the sync run marks the source failed and the failure
    email names the reason, so a missing drive is never mistaken for a night with no
    new files. At the command line it is reported as a plain error.
    """


def filesystem_identity(path: Path) -> dict:
    """The mounted filesystem holding `path`: its mount target, UUID and type."""
    try:
        output = subprocess.run(
            ["findmnt", "--json", "--output", "TARGET,UUID,FSTYPE", "--target", path],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
        systems = json.loads(output).get("filesystems") or []
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SourceUnavailable(
            f"Could not identify the filesystem holding {path} "
            f"({type(error).__name__})."
        ) from None
    if not systems:
        raise SourceUnavailable(f"No mounted filesystem holds {path}.")
    found = systems[0]
    return {
        "target": found.get("target"),
        "uuid": found.get("uuid"),
        "fstype": found.get("fstype"),
    }


def check_drive(path: Path, expected_uuid: str | None) -> dict:
    """Require `path` on a mounted, identifiable filesystem other than `/`.

    With `expected_uuid`, that filesystem must also be the registered one.
    """
    if not path.is_dir():
        raise SourceUnavailable(
            f"Source folder {path} is missing; is its drive mounted?"
        )
    found = filesystem_identity(path)
    if found["target"] == "/":
        raise SourceUnavailable(
            f"Source folder {path} is on the root filesystem, not on its own drive; "
            "the drive is probably not mounted and an empty mount point was left "
            "behind."
        )
    if not found["uuid"]:
        raise SourceUnavailable(
            f"The filesystem holding {path} ({found['target']}) has no UUID, so the "
            "source cannot be pinned to it."
        )
    if expected_uuid is not None and found["uuid"] != expected_uuid:
        raise SourceUnavailable(
            f"Source folder {path} is on filesystem {found['uuid']} mounted at "
            f"{found['target']}, not on the registered drive {expected_uuid}. If the "
            "drive was replaced or reformatted, register the source again."
        )
    return found


def local_version(observed: os.stat_result) -> str:
    """Content version from size and modification time.

    Not device or inode numbers, which can change when a removable drive is
    remounted, and not ctime, which changes on renames.
    """
    return hashlib.sha256(
        f"{observed.st_size}:{observed.st_mtime_ns}".encode()
    ).hexdigest()


class LocalFolderProvider:
    """A folder on a local drive, pinned to that drive's filesystem UUID.

    Identity is the path below the folder. Content is proven by hashing a file where
    it sits (`hash`) and published by copying straight from `path`, so nothing is
    staged first (`in_place`). The folder is only ever read.
    """

    in_place = True

    def __init__(
        self,
        registry: Registry,
        source: dict,
        state: State,
        deadline: float,
        diagnostic: Callable[[dict], None] | None = None,
    ):
        self.root = Path(source["path"])
        self.deadline = deadline
        self.filesystem = check_drive(self.root, source["filesystem_uuid"])

    def check_time(self) -> None:
        if time.monotonic() >= self.deadline:
            raise SourceBudgetExceeded("Source time budget reached; progress saved.")

    def observe(self) -> list[RemoteFile]:
        def fail(error: OSError) -> None:
            raise error  # an unreadable folder must not look like an empty one

        items = []
        for directory, dirs, files in os.walk(self.root, onerror=fail):
            self.check_time()
            base = Path(directory)
            # Same filter as every other listing: dotfiles and dot-folders (such as
            # macOS `._*` files) are never offered. Prune folders, never follow links.
            dirs[:] = sorted(
                d
                for d in dirs
                if not is_filtered(Path(d)) and not (base / d).is_symlink()
            )
            for name in sorted(files):
                if is_filtered(Path(name)):
                    continue
                path = base / name
                observed = path.lstat()
                if not stat.S_ISREG(observed.st_mode):
                    continue  # symlinks, sockets and the like
                relative = path.relative_to(self.root).as_posix()
                items.append(
                    RemoteFile(
                        relative, local_version(observed), relative, observed.st_size
                    )
                )
        return sorted(items, key=lambda item: item.path)

    def path(self, item: RemoteFile) -> Path:
        return destination_path(self.root, item.path)

    def validate(self, item: RemoteFile) -> None:
        self.check_time()
        try:
            observed = self.path(item).lstat()
        except FileNotFoundError:
            raise RuntimeError(
                f"Source file {item.path} disappeared; retry discovery on the next run."
            ) from None
        if (
            not stat.S_ISREG(observed.st_mode)
            or observed.st_size != item.size
            or local_version(observed) != item.version
        ):
            raise RuntimeError(
                f"Source file {item.path} changed; retry discovery on the next run."
            )

    def hash(self, item: RemoteFile) -> str:
        """SHA-256 of the file where it sits, checked unchanged before and after."""
        self.validate(item)
        with self.path(item).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        self.validate(item)
        return digest

    def download(self, item: RemoteFile, destination: Path) -> str:
        """A verified copy; the engine uses `path` and `hash` instead (`in_place`)."""
        self.validate(item)
        digest = hashlib.sha256()
        with self.path(item).open("rb") as reader, destination.open("wb") as writer:
            while chunk := reader.read(1024 * 1024):
                digest.update(chunk)
                writer.write(chunk)
        self.validate(item)
        return digest.hexdigest()

    def close(self) -> None:
        pass


PROVIDERS: dict[str, type[OneDriveProvider] | type[LocalFolderProvider]] = {
    "onedrive": OneDriveProvider,
    "local": LocalFolderProvider,
}


def open_provider(
    registry: Registry,
    source: dict,
    state: State,
    deadline: float,
    diagnostic: Callable[[dict], None] | None = None,
) -> Provider:
    if source["provider"] not in PROVIDERS:
        raise UsageError(f"Unsupported source provider: {source['provider']}")
    return PROVIDERS[source["provider"]](registry, source, state, deadline, diagnostic)
