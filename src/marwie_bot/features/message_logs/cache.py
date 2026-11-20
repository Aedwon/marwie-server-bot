"""Bounded local snapshots and attachment downloads for message logs."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import stat
import tempfile
import unicodedata
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import aiohttp
from pydantic import TypeAdapter, ValidationError

ALLOWED_ATTACHMENT_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
DEFAULT_MAX_ATTACHMENT_BYTES = 7_864_320
DEFAULT_MAX_CACHE_BYTES = 100 * 1024 * 1024
DEFAULT_CACHE_TTL_HOURS = 24
DEFAULT_MAX_CACHED_MESSAGES = 5000

logger = logging.getLogger(__name__)


class CacheSecurityError(RuntimeError):
    """A cache path or identifier is unsafe."""


class AttachmentDownloadError(RuntimeError):
    """An attachment could not be downloaded within the allowed limits."""

    def __init__(
        self,
        reason: Literal[
            "disallowed_url", "bad_status", "too_large", "timeout", "network", "cache_budget"
        ],
        detail: str = "",
    ) -> None:
        self.reason = reason
        super().__init__(f"{reason}: {detail}" if detail else reason)


def sanitize_filename(filename: str) -> str:
    name = "".join(
        char
        for char in filename
        if char not in "/\\" and not unicodedata.category(char).startswith("C")
    )
    name = name.strip(" .")
    while ".." in name:
        name = name.replace("..", "")
    if len(name) > 180:
        stem, suffix = os.path.splitext(name)
        name = stem[: 180 - len(suffix)] + suffix if len(suffix) < 180 else name[:180]
    return name or "attachment"


def is_allowed_attachment_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return (
            parts.scheme == "https"
            and parts.hostname in ALLOWED_ATTACHMENT_HOSTS
            and parts.username is None
            and parts.password is None
            and parts.port in (None, 443)
        )
    except ValueError:
        return False


async def download_discord_attachment(
    url: str,
    *,
    max_bytes: int,
    session: aiohttp.ClientSession | None = None,
    timeout_seconds: float = 10.0,
) -> bytes:
    if not is_allowed_attachment_url(url):
        raise AttachmentDownloadError("disallowed_url")

    if session is None:
        async with aiohttp.ClientSession() as client:
            return await download_discord_attachment(
                url, max_bytes=max_bytes, session=client, timeout_seconds=timeout_seconds
            )

    try:
        async with session.get(
            url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=timeout_seconds)
        ) as response:
            if response.status != 200:
                raise AttachmentDownloadError("bad_status", str(response.status))
            with suppress(ValueError):
                if int(response.headers.get("Content-Length", "0")) > max_bytes:
                    raise AttachmentDownloadError("too_large")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                if len(data) + len(chunk) > max_bytes:
                    raise AttachmentDownloadError("too_large")
                data.extend(chunk)
            return bytes(data)
    except TimeoutError as error:
        raise AttachmentDownloadError("timeout") from error
    except (aiohttp.ClientError, OSError) as error:
        raise AttachmentDownloadError("network") from error


@dataclass(frozen=True, slots=True)
class CachedAttachment:
    attachment_id: int
    filename: str
    content_type: str | None
    size: int
    url: str
    status: str
    stored_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class CachedMessageSnapshot:
    guild_id: int
    channel_id: int
    message_id: int
    author_id: int | None
    author_name: str | None
    author_is_bot: bool
    created_at: datetime | None
    cached_at: datetime
    content: str
    attachments: tuple[CachedAttachment, ...]


_snapshot_json = TypeAdapter(CachedMessageSnapshot)


@dataclass(frozen=True, slots=True)
class _Entry:
    snapshot: CachedMessageSnapshot
    total_bytes: int


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _id_component(value: int) -> str:
    if type(value) is not int or value <= 0:
        raise CacheSecurityError("Cache IDs must be positive integers")
    return str(value)


def _numeric_name(name: str) -> bool:
    return name.isascii() and name.isdecimal() and not name.startswith("0")


def _lstat(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise CacheSecurityError(f"Symlink in message log cache: {path}")
    return info


def _atomic_write(path: Path, data: bytes) -> None:
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temp:
            temp_path = Path(temp.name)
            os.fchmod(temp.fileno(), 0o600)
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        _lstat(path)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


class MessageLogCache:
    """A single-process cache. Use one writable instance per cache directory."""

    def __init__(
        self,
        root_dir: Path | str,
        *,
        max_total_bytes: int = DEFAULT_MAX_CACHE_BYTES,
        max_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
        ttl_hours: int = DEFAULT_CACHE_TTL_HOURS,
        max_messages: int = DEFAULT_MAX_CACHED_MESSAGES,
        read_only: bool = False,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if min(max_total_bytes, max_attachment_bytes, ttl_hours, max_messages) < 1:
            raise ValueError("Cache limits must be positive")
        root = Path(root_dir).absolute()
        # Resolve parent aliases (such as macOS /tmp) without following the cache root.
        self._root = root.parent.resolve() / root.name
        self._max_total_bytes = max_total_bytes
        self._max_attachment_bytes = max_attachment_bytes
        self._ttl = timedelta(hours=ttl_hours)
        self._max_messages = max_messages
        self._read_only = read_only
        self._clock = clock
        self._lock = asyncio.Lock()
        self._entries: dict[tuple[int, int], _Entry] = {}
        self._total_bytes = 0
        self._reserved_bytes = 0
        self._hydrated = False

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    @property
    def message_count(self) -> int:
        return len(self._entries)

    @property
    def reserved_bytes(self) -> int:
        return self._reserved_bytes

    @staticmethod
    async def _offload[T](operation: Callable[[], T]) -> T:
        # A cancelled caller must keep the lock until its worker stops touching disk.
        worker = asyncio.create_task(asyncio.to_thread(operation))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            while not worker.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.wait({worker})
            if not worker.cancelled() and (error := worker.exception()) is not None:
                logger.error("Cache operation failed after cancellation", exc_info=error)
            raise

    async def _run[T](self, operation: Callable[[], T]) -> T:
        async with self._lock:
            return await self._offload(operation)

    def _check_path(self, path: Path, *, directory: bool = False) -> os.stat_result | None:
        chain = (path, *path.parents)
        for component in reversed(chain[: chain.index(self._root) + 1]):
            info = _lstat(component)
            if info is None:
                return None
            expected = stat.S_ISDIR if directory or component != path else stat.S_ISREG
            if not expected(info.st_mode):
                raise CacheSecurityError(f"Unexpected cache path type: {component}")
        return info

    def _message_dir(self, guild_id: int, message_id: int) -> Path:
        return self._root / _id_component(guild_id) / _id_component(message_id)

    def _set_entry(self, key: tuple[int, int], entry: _Entry | None) -> None:
        previous = self._entries.pop(key, None)
        if previous is not None:
            self._total_bytes -= previous.total_bytes
        if entry is not None:
            self._entries[key] = entry
            self._total_bytes += entry.total_bytes

    def _remove_message_dir(self, directory: Path) -> None:
        if self._check_path(directory, directory=True) is not None:
            try:
                children = list(directory.iterdir())
            except PermissionError:
                directory.chmod(0o700)
                children = list(directory.iterdir())
            for child in children:
                _lstat(child)
            shutil.rmtree(directory)
        self._remove_empty_guild(directory.parent)

    @staticmethod
    def _remove_empty_guild(directory: Path) -> None:
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()

    def _delete(self, key: tuple[int, int]) -> None:
        self._remove_message_dir(self._message_dir(*key))
        self._set_entry(key, None)

    def _load_entry(self, directory: Path, *, sweep: bool) -> _Entry | None:
        try:
            files = {path.name: _lstat(path) for path in directory.iterdir()}
        except PermissionError:
            return None
        if sweep:
            for name, info in files.items():
                if info is not None and stat.S_ISREG(info.st_mode):
                    (directory / name).chmod(0o600, follow_symlinks=False)
        meta = directory / "meta.json"
        try:
            info = files.get(meta.name)
            if info is None or not stat.S_ISREG(info.st_mode):
                return None
            payload = meta.read_bytes()
            snapshot = _snapshot_json.validate_json(payload, strict=True)
            if self._message_dir(snapshot.guild_id, snapshot.message_id) != directory:
                return None
            if snapshot.cached_at.utcoffset() is None:
                return None
            ids = [_id_component(attachment.attachment_id) for attachment in snapshot.attachments]
            if len(set(ids)) != len(ids):
                return None
        except (OSError, ValidationError, CacheSecurityError):
            return None

        tracked = set()
        attachments = []
        total = len(payload)
        for attachment, attachment_id in zip(snapshot.attachments, ids, strict=True):
            blob_name = f"{attachment_id}.bin"
            blob = files.get(blob_name)
            if attachment.status == "stored":
                if (
                    blob is not None
                    and stat.S_ISREG(blob.st_mode)
                    and blob.st_size == attachment.stored_bytes
                ):
                    tracked.add(blob_name)
                    total += blob.st_size
                else:
                    attachment = replace(attachment, status="unavailable", stored_bytes=None)
            elif attachment.stored_bytes is not None:
                attachment = replace(attachment, stored_bytes=None)
            attachments.append(replace(attachment, filename=sanitize_filename(attachment.filename)))

        if sweep:
            for name, file_info in files.items():
                if (
                    file_info is not None
                    and stat.S_ISREG(file_info.st_mode)
                    and (name.endswith(".tmp") or (name.endswith(".bin") and name not in tracked))
                ):
                    (directory / name).unlink()
        return _Entry(replace(snapshot, attachments=tuple(attachments)), total)

    def _hydrate(self, *, sweep: bool = False) -> int:
        removed = 0
        entries = {}
        if self._check_path(self._root, directory=True) is not None:
            if sweep:
                self._root.chmod(0o700, follow_symlinks=False)
            for guild in self._root.iterdir():
                guild_info = _lstat(guild)
                if guild_info is None:
                    continue
                if not stat.S_ISDIR(guild_info.st_mode) or not _numeric_name(guild.name):
                    if (
                        sweep
                        and stat.S_ISREG(guild_info.st_mode)
                        and guild.suffix in {".tmp", ".bin"}
                    ):
                        guild.unlink()
                    continue
                if sweep:
                    guild.chmod(0o700, follow_symlinks=False)
                for directory in guild.iterdir():
                    directory_info = _lstat(directory)
                    if directory_info is None:
                        continue
                    if not stat.S_ISDIR(directory_info.st_mode):
                        if (
                            sweep
                            and stat.S_ISREG(directory_info.st_mode)
                            and directory.suffix in {".tmp", ".bin"}
                        ):
                            directory.unlink()
                        continue
                    if not _numeric_name(directory.name):
                        continue
                    if sweep:
                        directory.chmod(0o700, follow_symlinks=False)
                    entry = self._load_entry(directory, sweep=sweep)
                    if entry is not None:
                        entries[entry.snapshot.guild_id, entry.snapshot.message_id] = entry
                    elif sweep:
                        self._remove_message_dir(directory)
                        removed += 1
                if sweep:
                    self._remove_empty_guild(guild)
        self._entries = entries
        self._total_bytes = sum(entry.total_bytes for entry in entries.values())
        self._hydrated = True
        if sweep:
            removed += self._prune(self._clock())
            removed += self._fit()[1]
        return removed

    def _ensure_index(self) -> None:
        if not self._hydrated:
            self._hydrate(sweep=not self._read_only)

    async def startup_sweep(self) -> int:
        """Reload the index and return the number of message directories removed."""
        return await self._run(lambda: self._hydrate(sweep=not self._read_only))

    def _prune(self, now: datetime) -> int:
        expired = [
            key
            for key, entry in self._entries.items()
            if now - entry.snapshot.cached_at >= self._ttl
        ]
        for key in expired:
            self._delete(key)
        return len(expired)

    async def prune(self, now: datetime | None = None) -> int:
        if self._read_only:
            return 0

        def operation() -> int:
            self._ensure_index()
            return self._prune(now if now is not None else self._clock())

        return await self._run(operation)

    def _fit(
        self,
        *,
        extra_bytes: int = 0,
        extra_messages: int = 0,
        protect: tuple[int, int] | None = None,
        newer_than: datetime | None = None,
    ) -> tuple[bool, int]:
        remaining_bytes = self._total_bytes + self._reserved_bytes + extra_bytes
        remaining_messages = len(self._entries) + extra_messages

        def fits() -> bool:
            return (
                remaining_bytes <= self._max_total_bytes
                and remaining_messages <= self._max_messages
            )

        if fits():
            return True, 0

        victims = []
        for key, entry in sorted(
            self._entries.items(), key=lambda pair: pair[1].snapshot.cached_at
        ):
            if newer_than is not None and entry.snapshot.cached_at > newer_than:
                break
            if key != protect:
                victims.append(key)
                remaining_bytes -= entry.total_bytes
                remaining_messages -= 1
                if fits():
                    for victim in victims:
                        self._delete(victim)
                    return True, len(victims)
        return False, 0

    def _get(self, guild_id: int, message_id: int) -> CachedMessageSnapshot | None:
        directory = self._message_dir(guild_id, message_id)
        self._ensure_index()
        info = self._check_path(directory / "meta.json")
        entry = self._entries.get((guild_id, message_id))
        if info is None or entry is None or self._clock() - entry.snapshot.cached_at >= self._ttl:
            return None
        return entry.snapshot

    async def get_snapshot(self, guild_id: int, message_id: int) -> CachedMessageSnapshot | None:
        return await self._run(lambda: self._get(guild_id, message_id))

    def _read_blob(self, path: Path, attachment: CachedAttachment | None) -> bytes | None:
        info = self._check_path(path)
        if (
            info is None
            or attachment is None
            or attachment.status != "stored"
            or info.st_size != attachment.stored_bytes
        ):
            return None
        with suppress(FileNotFoundError):
            return path.read_bytes()
        return None

    async def read_attachment_bytes(
        self, guild_id: int, message_id: int, attachment_id: int
    ) -> bytes | None:
        def operation() -> bytes | None:
            path = self._message_dir(guild_id, message_id) / f"{_id_component(attachment_id)}.bin"
            snapshot = self._get(guild_id, message_id)
            attachment = (
                next(
                    (item for item in snapshot.attachments if item.attachment_id == attachment_id),
                    None,
                )
                if snapshot is not None
                else None
            )
            return self._read_blob(path, attachment)

        return await self._run(operation)

    def _read_blobs(self, snapshot: CachedMessageSnapshot) -> dict[int, bytes]:
        directory = self._message_dir(snapshot.guild_id, snapshot.message_id)
        blobs = {}
        for attachment in snapshot.attachments:
            path = directory / f"{attachment.attachment_id}.bin"
            if (data := self._read_blob(path, attachment)) is not None:
                blobs[attachment.attachment_id] = data
        return blobs

    async def read_message_blobs(self, guild_id: int, message_id: int) -> dict[int, bytes]:
        def operation() -> dict[int, bytes]:
            snapshot = self._get(guild_id, message_id)
            return self._read_blobs(snapshot) if snapshot is not None else {}

        return await self._run(operation)

    def _save_snapshot(
        self, snapshot: CachedMessageSnapshot, previous: CachedMessageSnapshot | None
    ) -> bool:
        key = (snapshot.guild_id, snapshot.message_id)
        directory = self._message_dir(*key)
        previous_attachments = (
            {item.attachment_id: item for item in previous.attachments}
            if previous is not None
            else {}
        )
        attachments = []
        ids = set()
        for attachment in snapshot.attachments:
            attachment_id = _id_component(attachment.attachment_id)
            self._check_path(directory / f"{attachment_id}.bin")
            if attachment.attachment_id in ids:
                raise CacheSecurityError("Duplicate attachment ID in message snapshot")
            ids.add(attachment.attachment_id)
            stored = previous_attachments.get(attachment.attachment_id)
            if stored is not None and stored.status == "stored":
                attachment = replace(attachment, status="stored", stored_bytes=stored.stored_bytes)
            elif attachment.status == "stored":
                attachment = replace(attachment, status="unavailable", stored_bytes=None)
            elif attachment.stored_bytes is not None:
                attachment = replace(attachment, stored_bytes=None)
            attachments.append(replace(attachment, filename=sanitize_filename(attachment.filename)))
        snapshot = replace(snapshot, attachments=tuple(attachments))
        removed_paths = [directory / f"{item}.bin" for item in previous_attachments.keys() - ids]
        for path in removed_paths:
            self._check_path(path)
        meta = directory / "meta.json"
        self._check_path(meta)
        payload = _snapshot_json.dump_json(snapshot)
        total = len(payload) + sum(item.stored_bytes or 0 for item in attachments)
        existing = self._entries.get(key)
        if not self._fit(
            extra_bytes=len(payload),
            extra_messages=int(existing is None),
            protect=key,
            newer_than=snapshot.cached_at,
        )[0]:
            return False
        for path in (self._root, directory.parent, directory):
            if self._check_path(path, directory=True) is None:
                path.mkdir(mode=0o700, parents=path == self._root)
            path.chmod(0o700)
        _atomic_write(meta, payload)
        self._set_entry(key, _Entry(snapshot, total))
        for path in removed_paths:
            path.unlink(missing_ok=True)
        return True

    async def store_snapshot(self, snapshot: CachedMessageSnapshot) -> bool:
        if self._read_only:
            return False

        def operation() -> bool:
            previous = self._get(snapshot.guild_id, snapshot.message_id)
            now = self._clock()
            self._prune(now)
            if snapshot.cached_at.utcoffset() is None:
                raise ValueError("cached_at must be timezone-aware")
            if now - snapshot.cached_at >= self._ttl:
                return False
            return self._save_snapshot(snapshot, previous)

        return await self._run(operation)

    @asynccontextmanager
    async def reserve_bytes(self, byte_count: int) -> AsyncIterator[None]:
        """Hold download space until exit. Raise cache_budget if it cannot fit."""
        if self._read_only:
            yield
            return
        if type(byte_count) is not int or byte_count < 0:
            raise ValueError("Reservation must be a nonnegative integer")

        def reserve() -> bool:
            self._ensure_index()
            self._prune(self._clock())
            return self._fit(extra_bytes=byte_count)[0]

        async with self._lock:
            if not await self._offload(reserve):
                raise AttachmentDownloadError("cache_budget")
            self._reserved_bytes += byte_count
        try:
            yield
        finally:
            # Reservations are made and released on the event loop. A concurrent
            # worker may retain the higher budget until its current operation ends.
            self._reserved_bytes -= byte_count

    async def store_attachment_bytes(
        self, guild_id: int, message_id: int, attachment_id: int, data: bytes
    ) -> bool:
        if self._read_only or len(data) > self._max_attachment_bytes:
            return False

        def operation() -> bool:
            key = (guild_id, message_id)
            directory = self._message_dir(*key)
            path = directory / f"{_id_component(attachment_id)}.bin"
            self._ensure_index()
            self._prune(self._clock())
            snapshot = self._get(*key)
            if snapshot is None:
                return False
            attachment = next(
                (item for item in snapshot.attachments if item.attachment_id == attachment_id), None
            )
            if attachment is None:
                return False
            self._check_path(path)
            updated = replace(
                snapshot,
                attachments=tuple(
                    replace(item, status="stored", stored_bytes=len(data))
                    if item.attachment_id == attachment_id
                    else item
                    for item in snapshot.attachments
                ),
            )
            payload = _snapshot_json.dump_json(updated)
            total = len(payload) + sum(item.stored_bytes or 0 for item in updated.attachments)
            # The blob temp file coexists with the old blob. The metadata temp
            # file then coexists with the new blob and the old metadata.
            blob_growth = len(data) - (attachment.stored_bytes or 0)
            peak_bytes = max(len(data), blob_growth + len(payload))
            if not self._fit(extra_bytes=peak_bytes, protect=key)[0]:
                return False
            original = self._read_blob(path, attachment)
            _atomic_write(path, data)
            try:
                _atomic_write(directory / "meta.json", payload)
            except (OSError, CacheSecurityError):
                try:
                    self._check_path(path)
                    if original is None:
                        path.unlink(missing_ok=True)
                    else:
                        _atomic_write(path, original)
                except (OSError, CacheSecurityError):
                    self._hydrated = False
                    logger.exception("Could not roll back cached attachment %s", path)
                raise
            self._set_entry(key, _Entry(updated, total))
            return True

        return await self._run(operation)

    async def update_edit(
        self,
        guild_id: int,
        message_id: int,
        *,
        content: str,
        attachments: Sequence[CachedAttachment],
        author_id: int | None = None,
        author_name: str | None = None,
        created_at: datetime | None = None,
    ) -> tuple[CachedMessageSnapshot | None, dict[int, bytes]]:
        """Update a cached message, returning its prior snapshot and removed blobs.

        A cache miss returns (None, {}) because an edit has no channel ID.
        """

        def operation() -> tuple[CachedMessageSnapshot | None, dict[int, bytes]]:
            previous = self._get(guild_id, message_id)
            if previous is None:
                return None, {}
            new_ids = {_id_component(item.attachment_id) for item in attachments}
            removed = replace(
                previous,
                attachments=tuple(
                    item for item in previous.attachments if str(item.attachment_id) not in new_ids
                ),
            )
            blobs = self._read_blobs(removed)
            if not self._read_only:
                self._prune(self._clock())
                updated = replace(
                    previous,
                    content=content,
                    attachments=tuple(attachments),
                    author_id=author_id if author_id is not None else previous.author_id,
                    author_name=author_name if author_name is not None else previous.author_name,
                    created_at=created_at if created_at is not None else previous.created_at,
                )
                if (guild_id, message_id) in self._entries and not self._save_snapshot(
                    updated, previous
                ):
                    self._delete((guild_id, message_id))
            return previous, blobs

        return await self._run(operation)

    async def pop_message(
        self, guild_id: int, message_id: int
    ) -> tuple[CachedMessageSnapshot, dict[int, bytes]] | None:
        def operation() -> tuple[CachedMessageSnapshot, dict[int, bytes]] | None:
            snapshot = self._get(guild_id, message_id)
            if snapshot is None:
                return None
            blobs = self._read_blobs(snapshot)
            if not self._read_only:
                self._delete((guild_id, message_id))
            return snapshot, blobs

        return await self._run(operation)
