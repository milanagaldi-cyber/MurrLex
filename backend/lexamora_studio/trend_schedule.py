"""Shared, persistent rate limit for the TikTok download queue."""
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone as utc_timezone
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import TrendDownloadSchedule, TrendVideo

LIMIT = 200
WINDOW = timedelta(days=1)
# Five gaps total 36 minutes, or forty cycles per day.
GAPS_MINUTES = (6, 8, 5, 10, 7)
LEGACY_TRANSIENT_ERRORS = (
    "The provider or media conversion could not deliver a playable MP4.",
    "Time limit reached.",
)


def _due_after(starts, sequence):
    last = datetime.fromtimestamp(starts[-1], tz=utc_timezone.utc)
    due = last + timedelta(minutes=GAPS_MINUTES[(sequence - 1) % len(GAPS_MINUTES)])
    if len(starts) >= LIMIT:
        oldest = datetime.fromtimestamp(starts[-LIMIT], tz=utc_timezone.utc)
        due = max(due, oldest + WINDOW)
    return due


def _upgrade_window(state, now):
    # Keep manual/provider cooldowns; replace only the precise timestamp generated
    # by the old pacing rule. Merge the remaining legacy pilot starts with retries.
    old = state.starts
    due = state.next_start
    if old:
        old_gaps = (24, 30, 36, 26, 28)
        regular = datetime.fromtimestamp(old[-1], tz=utc_timezone.utc) + timedelta(
            minutes=old_gaps[(state.sequence - 1) % len(old_gaps)])
        if len(old) >= 50:
            regular = max(regular, datetime.fromtimestamp(old[-50], tz=utc_timezone.utc) + WINDOW)
        if due == regular:
            due = None
    cutoff = now - WINDOW
    persisted = Counter(stamp for stamp in old if stamp > cutoff.timestamp())
    clips = TrendVideo.objects.filter(started__gt=cutoff).values_list("started", flat=True)
    observed = Counter(start.timestamp() for start in clips)
    starts = sorted((persisted | observed).elements())[-LIMIT:]
    if starts:
        paced = _due_after(starts, state.sequence)
        due = max(due, paced) if due else paced
    TrendDownloadSchedule.objects.filter(
        pk=state.pk, window_limit=state.window_limit, sequence=state.sequence, next_start=state.next_start,
    ).update(window_limit=LIMIT, starts=starts, next_start=due)
    state.refresh_from_db()
    return state


def _state(now):
    state = TrendDownloadSchedule.objects.filter(pk=1).first()
    if state is not None:
        return state if state.window_limit == LIMIT else _upgrade_window(state, now)
    # First boot after upgrading: adopt recorded starts from the old worker.
    # Do this here, after the old systemd process stops, rather than at migration time.
    latest = TrendVideo.objects.filter(started__gt=now - WINDOW).order_by("-started")
    starts = list(reversed([t.timestamp() for t in latest.values_list("started", flat=True)[:LIMIT]]))
    with transaction.atomic():
        state, created = TrendDownloadSchedule.objects.get_or_create(
            pk=1, defaults={
                "starts": starts, "sequence": len(starts), "window_limit": LIMIT,
                "next_start": _due_after(starts, len(starts)) if starts else None,
            },
        )
        if created:
            # Only the old, ambiguous conversion failure and timeout get one new try.
            TrendVideo.objects.filter(status="failed", error__in=LEGACY_TRANSIENT_ERRORS).update(
                status="queued", error="", claim="",
            )
    return state


def reserve_clip(now):
    state = _state(now)
    if state.next_start and state.next_start > now:
        return None
    available = Q(status="queued") | Q(status="working", started__lt=now - timedelta(minutes=10))
    key = TrendVideo.objects.filter(available).order_by("id_order", "pk").values_list("pk", flat=True).first()
    if key is None:
        return None
    cutoff = (now - WINDOW).timestamp()
    starts = [stamp for stamp in state.starts if stamp > cutoff]
    starts.append(now.timestamp())
    sequence = state.sequence + 1
    claim = uuid.uuid4().hex
    with transaction.atomic():
        # A concurrent worker (or a provider cooldown) may have changed the gate.
        gate = TrendDownloadSchedule.objects.filter(pk=1, sequence=state.sequence, next_start=state.next_start)
        if not gate.update(starts=starts, sequence=sequence, next_start=_due_after(starts, sequence)):
            return None
        if not TrendVideo.objects.filter(available, pk=key).update(
            status="working", started=now, claim=claim, error="",
        ):
            transaction.set_rollback(True)
            return None
    return key, claim


def pause_until(until):
    TrendDownloadSchedule.objects.filter(pk=1).filter(
        Q(next_start__isnull=True) | Q(next_start__lt=until)
    ).update(next_start=until)


def schedule_summary():
    state = TrendDownloadSchedule.objects.filter(pk=1).first()
    now = timezone.now()
    cutoff = (now - WINDOW).timestamp()
    used = sum(stamp > cutoff for stamp in state.starts) if state else 0
    next_start = state.next_start if state and state.next_start and state.next_start > now else None
    local = next_start.astimezone(ZoneInfo("Europe/Warsaw")) if next_start else None
    return {"limit": LIMIT, "used": used, "next_start": local.strftime("%d.%m %H:%M %Z") if local else ""}
