import zipfile
from functools import wraps
from xml.etree.ElementTree import ParseError

from django.contrib import messages
from django.core import signing
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from openpyxl.utils.exceptions import InvalidFileException

from .api import _asset_file_response
from .models import TrendVideo
from .trend_files import (
    REMOVABLE, SelectionChanged, inspect_file, library_lock, purge_pending,
    queue_removal, reviewed_files, selection,
)
from .trend_library import MAX_ROWS, import_excel
from .trend_schedule import schedule_summary


def library_access(view):
    @wraps(view)
    def checked(request, *args, **kwargs):
        if not request.user.is_staff:
            return HttpResponseForbidden("Studio staff access required.")
        return view(request, *args, **kwargs)
    return never_cache(login_required(checked))


@library_access
@require_GET
def library(request):
    clips = list(TrendVideo.objects.order_by("id_order", "pk"))
    for clip in clips:
        # A previous worker may have finished during the deployment after the backfill.
        if clip.status in REMOVABLE and clip.file and clip.downloaded_at is None:
            try:
                clip.downloaded_at = inspect_file(clip).saved
            except (OSError, ValueError):
                pass
    return render(request, "studio/trend_library.html", {"clips": clips, "schedule": schedule_summary()})


@library_access
@require_POST
def upload(request):
    f = request.FILES.get("workbook")
    if not f or f.size > 3 * 1024**2 or not f.name.lower().endswith(".xlsx"):
        messages.error(request, "Choose an .xlsx workbook up to 3 MB.")
    else:
        try:
            count, existing = import_excel(f)
        except (ValueError, KeyError, OSError, TypeError, zipfile.BadZipFile, InvalidFileException, ParseError):
            messages.error(request, "The workbook could not be imported. Use a Ссылка на TikTok column with direct video links (up to 1,000).")
        else:
            messages.success(request, f"Imported {count} video links. Already in library: {existing}.")
    return redirect("studio:trend_library")


@library_access
@require_POST
def retry(request):
    ids = request.POST.getlist("clips")
    if 0 < len(ids) <= MAX_ROWS:
        count = TrendVideo.objects.filter(pk__in=ids,status="failed").update(status="queued",error="")
        messages.success(request,f"Queued {count} failed videos for another attempt.")
    return redirect("studio:trend_library")


@library_access
@require_GET
def media(request, video_id):
    clip = get_object_or_404(TrendVideo,pk=video_id,status="ready")
    if not clip.file:
        raise Http404
    name = f"{clip.author}-{clip.pk}.mp4"
    try:
        if request.GET.get("download") == "1":
            return FileResponse(clip.file.open("rb"), as_attachment=True, filename=name, content_type="video/mp4")
        return _asset_file_response(request, clip, content_type="video/mp4", filename=name)
    except FileNotFoundError:
        raise Http404 from None


class ZipBuffer:
    def __init__(self):
        self.pending = bytearray()

    def write(self, data):
        self.pending.extend(data)
        return len(data)

    def flush(self):
        pass

    def take(self):
        data = bytes(self.pending)
        self.pending.clear()
        return data


def archive_chunks(clips):
    buffer = ZipBuffer()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for clip in clips:
            with clip.file.open("rb") as source, archive.open(f"{clip.author}-{clip.pk}.mp4","w") as member:
                while chunk := source.read(256 * 1024):
                    member.write(chunk)
                    yield buffer.take()
    yield buffer.take()


def locked_archive(clips):
    with library_lock(exclusive=False) as acquired:
        if not acquired or any(not c.file or not c.file.storage.exists(c.file.name) for c in clips):
            raise SelectionChanged
        yield b""  # Enter/check the lock before sending any HTTP headers.
        yield from archive_chunks(clips)


@library_access
@require_POST
def archive(request):
    ids = set(request.POST.getlist("clips"))
    if not 0 < len(ids) <= MAX_ROWS:
        return HttpResponse("Select one or more ready videos.", status=400)
    clips = list(TrendVideo.objects.filter(pk__in=ids,status="ready").order_by("id_order","pk"))
    if len(clips) != len(ids):
        return HttpResponse("Some selected videos are unavailable. Refresh the library.",status=409)
    chunks = locked_archive(clips)
    try:
        next(chunks)
    except SelectionChanged:
        return HttpResponse("Some selected files are unavailable. Refresh the library.", status=409)
    response = StreamingHttpResponse(chunks, content_type="application/zip")
    response["Content-Disposition"] = 'attachment; filename="studio-trend-videos.zip"'
    response["X-Accel-Buffering"] = "no"
    return response


DELETE_SALT = "studio.trend.delete.v1"


def removal_review(request, criteria, records, digest, *, changed=False):
    token = signing.dumps(
        {"user": str(request.user.pk), "criteria": criteria, "digest": digest},
        salt=DELETE_SALT, compress=True,
    )
    return render(request, "studio/trend_delete_review.html", {
        "criteria": criteria, "count": len(records), "size": sum(r.size for r in records),
        "sample": records[:10], "token": token, "changed": changed,
    }, status=409 if changed else 200)


@library_access
@require_POST
def delete_review(request):
    try:
        criteria = selection(request.POST)
        records, digest = reviewed_files(criteria)
    except ValueError as exc:
        return HttpResponse(str(exc), status=400)
    except OSError:
        return HttpResponse("Storage is unavailable. Try reviewing the selection again.", status=503)
    return removal_review(request, criteria, records, digest)


@library_access
@require_POST
def delete_confirm(request):
    try:
        plan = signing.loads(request.POST.get("token", ""), salt=DELETE_SALT, max_age=900)
    except signing.BadSignature:
        return HttpResponse("Review the files again. This confirmation is invalid or has expired.", status=400)
    if plan["user"] != str(request.user.pk):
        return HttpResponseForbidden("Review the files with your own staff account.")
    criteria = plan["criteria"]
    try:
        records, digest = reviewed_files(criteria)
    except OSError:
        return HttpResponse("Storage is unavailable. Review the selection again.", status=503)
    if digest != plan["digest"] or not records:
        return removal_review(request, criteria, records, digest, changed=True)
    try:
        queue_removal(records)
    except SelectionChanged:
        records, digest = reviewed_files(criteria)
        return removal_review(request, criteria, records, digest, changed=True)
    purge_pending()
    messages.success(request, f"Confirmed removal of {len(records)} server file(s). See Status for the result.")
    return redirect("studio:trend_library")
