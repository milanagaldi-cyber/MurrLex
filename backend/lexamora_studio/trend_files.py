"""Server-side review and physical removal of private trend MP4 files."""
import hashlib
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.files import locks
from django.db import transaction

from .models import TrendVideo

WARSAW = ZoneInfo("Europe/Warsaw")
REMOVABLE = ("ready", "del_error")


def library_directory():
    directory = Path(settings.STUDIO_PRIVATE_MEDIA_ROOT).resolve() / "trend-library"
    if directory.is_symlink() or directory.resolve() != directory:
        raise ValueError("Unexpected library directory.")
    return directory


def file_path(clip):
    match = re.fullmatch(r"trend-library/([0-9]{15,21})-[0-9a-f]{32}\.mp4", clip.file.name or "")
    if not match or match[1] != clip.pk:
        raise ValueError("Unexpected library file.")
    path = library_directory() / Path(clip.file.name).name
    if path.is_symlink():
        raise ValueError("Unexpected library file.")
    return path


@contextmanager
def library_lock(*, exclusive):
    # A ZIP may still be reading later members after deletion has been confirmed.
    # Opening this shared lock once also protects large ZIPs without opening every MP4.
    directory = library_directory()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ".transfer.lock"
    if path.is_symlink():
        raise ValueError("Unexpected transfer lock.")
    if not path.exists():
        path.touch(exist_ok=True)
    with path.open("rb") as handle:
        flags = locks.LOCK_EX | locks.LOCK_NB if exclusive else locks.LOCK_SH
        acquired = locks.lock(handle, flags)
        try:
            yield acquired
        finally:
            if acquired:
                locks.unlock(handle)


@dataclass
class StoredFile:
    clip: TrendVideo
    saved: datetime
    size: int
    modified_ns: int


def inspect_file(clip):
    info = file_path(clip).stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Unexpected library file type.")
    saved = clip.downloaded_at or datetime.fromtimestamp(info.st_mtime, timezone.utc)
    return StoredFile(clip, saved.astimezone(WARSAW), info.st_size, info.st_mtime_ns)


def selection(post):
    mode = post.get("scope")
    if mode == "all":
        return {"scope": mode}
    if mode == "dates":
        try:
            first = date.fromisoformat(post.get("first", ""))
            last = date.fromisoformat(post.get("last", ""))
        except ValueError:
            raise ValueError("Choose both dates.") from None
        if first > last:
            raise ValueError("The end date must be on or after the start date.")
        return {"scope": mode, "first": first.isoformat(), "last": last.isoformat()}
    if mode in ("one", "selected"):
        ids = [post.get("clip", "")] if mode == "one" else post.get("ids", "").split(",")
        if not ids or any(not re.fullmatch(r"[0-9]{15,21}", i) for i in ids):
            raise ValueError("Select saved files.")
        return {"scope": mode, "ids": sorted(set(ids))}
    raise ValueError("Choose which files to delete.")


def reviewed_files(criteria):
    clips = TrendVideo.objects.filter(status__in=REMOVABLE).order_by("pk")
    ids = set(criteria.get("ids", ()))
    if ids and len(ids) <= 400:
        clips = clips.filter(pk__in=ids)
    result = []
    digest = hashlib.sha256()
    for clip in clips.iterator():
        if ids and clip.pk not in ids:
            continue
        try:
            record = inspect_file(clip)
        except (FileNotFoundError, ValueError):
            continue
        if criteria["scope"] == "dates":
            day = record.saved.date().isoformat()
            if not criteria["first"] <= day <= criteria["last"]:
                continue
        result.append(record)
        digest.update(f"{clip.pk}|{clip.file.name}|{record.size}|{record.modified_ns}\n".encode())
    return result, digest.hexdigest()


class SelectionChanged(Exception):
    pass


@transaction.atomic
def queue_removal(records):
    # Only IDs from the confirmed snapshot can be marked, even if a new download finishes.
    keys = [record.clip.pk for record in records]
    for start in range(0, len(keys), 400):
        batch = keys[start:start + 400]
        changed = TrendVideo.objects.filter(pk__in=batch, status__in=REMOVABLE).update(status="deleting", error="")
        if changed != len(batch):
            raise SelectionChanged


def purge_pending(limit=128):
    pending = TrendVideo.objects.filter(status="deleting").order_by("pk")
    if not pending.exists():
        return
    with library_lock(exclusive=True) as acquired:
        if not acquired:
            return
        for clip in pending[:limit]:
            owned = TrendVideo.objects.filter(pk=clip.pk, status="deleting", file=clip.file.name)
            try:
                file_path(clip).unlink(missing_ok=True)
            except (OSError, ValueError):
                owned.update(status="del_error", error="File could not be removed. Review and retry.")
            else:
                owned.update(status="removed", file="", error="")
