import zipfile
from functools import wraps
from xml.etree.ElementTree import ParseError

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from openpyxl.utils.exceptions import InvalidFileException

from .api import _asset_file_response
from .models import TrendVideo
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
    return render(request, "studio/trend_library.html",
                  {"clips": TrendVideo.objects.order_by("id_order", "pk"), "schedule": schedule_summary()})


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
    if not clip.file or not clip.file.storage.exists(clip.file.name):
        raise Http404
    name = f"{clip.author}-{clip.pk}.mp4"
    if request.GET.get("download") == "1":
        return FileResponse(clip.file.open("rb"), as_attachment=True, filename=name, content_type="video/mp4")
    return _asset_file_response(request, clip, content_type="video/mp4", filename=name)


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


@library_access
@require_POST
def archive(request):
    ids = set(request.POST.getlist("clips"))
    if not 0 < len(ids) <= MAX_ROWS:
        return HttpResponse("Select one or more ready videos.", status=400)
    clips = list(TrendVideo.objects.filter(pk__in=ids,status="ready").order_by("id_order","pk"))
    if len(clips)!=len(ids) or any(not c.file or not c.file.storage.exists(c.file.name) for c in clips):
        return HttpResponse("Some selected videos are unavailable. Refresh the library.",status=409)
    response = StreamingHttpResponse(archive_chunks(clips), content_type="application/zip")
    response["Content-Disposition"] = 'attachment; filename="studio-trend-videos.zip"'
    response["X-Accel-Buffering"] = "no"
    return response
