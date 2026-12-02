import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from datetime import timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

from .models import TrendVideo
from .trend_library import POST
from .trend_schedule import pause_until, reserve_clip

MAX_FILE = 96 * 1024**2


class ProviderRateLimit(ValueError):
    def __init__(self, until):
        super().__init__("TikTok rate limited this request. The queue is paused.")
        self.until = until


def _provider_error(tail):
    if re.search(r"\bhttp(?: error)?\s*[:=]?\s*429\b|too many requests|rate[ -]limit", tail, re.I):
        now = timezone.now()
        until = now + timedelta(days=1)
        header = re.search(r"retry-after\s*:\s*([^\r\n]+)", tail, re.I)
        if header:
            value = header.group(1).strip()
            try:
                retry = now + timedelta(seconds=int(value)) if value.isdecimal() else parsedate_to_datetime(value)
                if retry.tzinfo is not None:
                    until = max(until, retry)
            except (TypeError, ValueError, OverflowError):
                pass
        return ProviderRateLimit(until)
    if re.search(r"\bhttp(?: error)?\s*[:=]?\s*403\b|forbidden|blocked|captcha|challenge", tail, re.I):
        return ValueError("TikTok restricted this request.")
    if any(word in tail.lower() for word in ("private", "unavailable", "not available", "not found", "login", "log in")):
        return ValueError("This video is unavailable to a guest.")
    return ValueError("The provider could not deliver a source video.")


def _run(args, directory, identity, timeout, *, provider=False):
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
            if provider:
                raise _provider_error(logs.read().decode("utf-8", "replace"))
            raise ValueError("FFmpeg could not convert the source to a playable MP4.")


def fetch_clip(clip, token):
    url = f"https://www.tiktok.com/@{clip.author}/video/{clip.pk}"
    if not POST.fullmatch(url):
        raise ValueError("Invalid source URL.")
    root = Path(settings.STUDIO_PRIVATE_MEDIA_ROOT) / "trend-library"
    root.mkdir(exist_ok=True, parents=True)
    if shutil.disk_usage(root).free < 2 * 1024**3:
        raise ValueError("Server storage is low.")
    used = 0
    for stored in root.glob("*.mp4"):
        try:
            used += stored.stat().st_size
        except FileNotFoundError:
            continue  # Staff may remove an existing clip during this scan.
    if used >= 10 * 1024**3 - MAX_FILE:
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
              "--max-filesize", str(MAX_FILE), "--socket-timeout", "18", "--retries", "0", "--extractor-retries", "0",
              "--fragment-retries", "0", "-f", "b[ext=mp4][vcodec^=avc]/b[ext=mp4]",
              "-o", "source.mp4", "--", url], directory, identity, 100, provider=True)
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
        reservation = reserve_clip(timezone.now())
        if reservation is None:
            return False
        key, token = reservation
        clip = TrendVideo.objects.get(pk=key)
        owned = TrendVideo.objects.filter(pk=key, claim=token, status="working")
        try:
            filename = fetch_clip(clip, token)
        except (ValueError, OSError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "Server storage or download tool is unavailable."
            with transaction.atomic():
                if isinstance(exc, ProviderRateLimit):
                    pause_until(exc.until)
                owned.update(status="failed", error=reason, claim="")
        else:
            if not owned.update(status="ready", file=filename, downloaded_at=timezone.now(), error="", claim=""):
                (Path(settings.STUDIO_PRIVATE_MEDIA_ROOT) / filename).unlink(missing_ok=True)
        return True
    finally:
        close_old_connections()
