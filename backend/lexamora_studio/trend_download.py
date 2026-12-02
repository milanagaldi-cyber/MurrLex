import os
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone

from .models import TrendVideo
from .trend_library import POST

MAX_FILE = 96 * 1024**2


def _run(args, directory, identity, timeout):
    env = {"PATH": os.defpath, "HOME": str(directory), "TMPDIR": str(directory),
           "PYTHONNOUSERSITE": "1", "LANG": "C.UTF-8"}
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    elif sys.platform == "linux":
        args = ["prlimit", f"--fsize={MAX_FILE}:{MAX_FILE}", "--", *args]
    with tempfile.TemporaryFile() as logs:
        process = subprocess.Popen(args, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                                   stdout=logs, stderr=logs, start_new_session=os.name=="posix", **identity)
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
            process.wait()
            raise ValueError("Time limit reached.")
        if process.returncode:
            logs.seek(0, 2)
            logs.seek(max(0, logs.tell()-4000))
            tail = logs.read().decode("utf-8", "replace").lower()
            if any(word in tail for word in ("403", "429", "blocked", "captcha", "challenge", "rate limit")):
                raise ValueError("TikTok restricted this request.")
            if any(word in tail for word in ("private", "unavailable", "not available", "not found", "login", "log in")):
                raise ValueError("This video is unavailable to a guest.")
            raise ValueError("The provider or media conversion could not deliver a playable MP4.")


def fetch_clip(clip, token):
    url = f"https://www.tiktok.com/@{clip.author}/video/{clip.pk}"
    if not POST.fullmatch(url):
        raise ValueError("Invalid source URL.")
    root = Path(settings.STUDIO_PRIVATE_MEDIA_ROOT) / "trend-library"
    root.mkdir(exist_ok=True, parents=True)
    if shutil.disk_usage(root).free < 2 * 1024**3:
        raise ValueError("Server storage is low.")
    if sum(f.stat().st_size for f in root.glob("*.mp4")) >= 10 * 1024**3 - MAX_FILE:
        raise ValueError("Library storage limit reached.")
    with tempfile.TemporaryDirectory(prefix="studio-trend-") as tmp:
        directory = Path(tmp)
        identity = {}
        if os.name == "posix" and os.geteuid() == 0:
            import pwd
            account = pwd.getpwnam("nobody")
            os.chown(tmp, account.pw_uid, account.pw_gid)
            identity = dict(user=account.pw_uid, group=account.pw_gid, extra_groups=[])
        _run([sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs",
              "--no-cache-dir", "--no-playlist", "--no-progress", "--no-colors",
              "--max-filesize", str(MAX_FILE), "--socket-timeout", "18", "--retries", "1",
              "--fragment-retries", "1", "-f", "b[ext=mp4][vcodec^=avc]/b[ext=mp4]",
              "-o", "source.mp4", "--", url], directory, identity, 100)
        source = directory / "source.mp4"
        if not source.is_file() or source.stat().st_size not in range(1, MAX_FILE+1):
            raise ValueError("No MP4 within the file size limit.")
        # Normalize uncommon TikTok codecs for browser playback, with bounded output.
        _run(["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-i","source.mp4",
              "-map","0:v:0","-map","0:a:0?","-vf","scale='min(1080,iw)':-2",
              "-c:v","libx264","-threads","2","-preset","veryfast","-crf","23","-pix_fmt","yuv420p",
              "-c:a","aac","-b:a","128k","-movflags","+faststart","play.mp4"],
             directory, identity, 240)
        video = directory / "play.mp4"
        if not video.is_file() or not 0 < video.stat().st_size <= MAX_FILE:
            raise ValueError("Converted video exceeds the file size limit.")
        name = f"{clip.pk}-{token}.mp4"
        partial = root / (name + ".part")
        try:
            shutil.copyfile(video, partial)
            os.replace(partial, root / name)
        finally:
            partial.unlink(missing_ok=True)
        return "trend-library/" + name


def process_next():
    close_old_connections()
    try:
        now = timezone.now()
        available = Q(status="queued") | Q(status="working", started__lt=now-timedelta(minutes=10))
        key = TrendVideo.objects.filter(available).order_by("id_order").values_list("pk",flat=True).first()
        if not key:
            return False
        token = uuid.uuid4().hex
        if not TrendVideo.objects.filter(available, pk=key).update(status="working", started=now, claim=token, error=""):
            return True
        clip = TrendVideo.objects.get(pk=key)
        owned = TrendVideo.objects.filter(pk=key, claim=token, status="working")
        try:
            filename = fetch_clip(clip, token)
        except (ValueError, OSError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "Server storage or download tool is unavailable."
            owned.update(status="failed", error=reason, claim="")
        else:
            if not owned.update(status="ready", file=filename, error="", claim=""):
                (Path(settings.STUDIO_PRIVATE_MEDIA_ROOT) / filename).unlink(missing_ok=True)
        return True
    finally:
        close_old_connections()
