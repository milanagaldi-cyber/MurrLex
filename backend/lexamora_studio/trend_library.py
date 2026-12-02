"""Staff video library. Only canonical public TikTok video links enter the queue."""
import re
import zipfile
from pathlib import Path

from django.db import transaction
from openpyxl import load_workbook

from .models import TrendVideo

POST = re.compile(r"https://www\.tiktok\.com/@([A-Za-z0-9._]{1,32})/video/([0-9]{15,21})")
MAX_ROWS = 1000
METRICS = {"Просмотры": "views", "Лайки": "likes", "Комментарии": "comments",
           "Репосты": "shares", "Сохранения": "saves"}


def parse_excel(upload):
    with zipfile.ZipFile(upload) as archive:
        if sum(item.file_size for item in archive.infolist()) > 24 * 1024**2:
            raise ValueError("Workbook is too large.")
    upload.seek(0)
    workbook = load_workbook(upload, read_only=True, data_only=True, keep_links=False)
    records = {}
    try:
        sheet = workbook.active
        if sheet.max_column and sheet.max_column > 128:
            raise ValueError("Too many worksheet columns.")
        headers = {}
        for number, row in enumerate(sheet.values, 1):
            if number > MAX_ROWS + 20:
                raise ValueError("Use up to 1,000 videos per workbook.")
            if not headers:
                if "Ссылка на TikTok" in row:
                    headers = {key: i for i, key in enumerate(row) if isinstance(key, str)}
                elif number >= 20:
                    raise ValueError("Missing column: Ссылка на TikTok.")
                continue
            def value(key):
                index = headers.get(key)
                return row[index] if index is not None and index < len(row) else None
            url = value("Ссылка на TikTok")
            if not url and not any(row):
                continue
            match = POST.fullmatch(str(url or "").strip())
            if not match:
                raise ValueError(f"Row {number}: expected a direct TikTok video URL.")
            author, post_id = match.groups()
            counts = {name: n for label, name in METRICS.items()
                      if type(n := value(label)) is int and n >= 0}
            records[post_id] = TrendVideo(video_id=post_id, author=author,
                caption=str(value("Описание в TikTok") or "")[:4000], metrics=counts)
            if len(records) > MAX_ROWS:
                raise ValueError("Use up to 1,000 videos per workbook.")
        if not records:
            raise ValueError("No video links found.")
        return list(records.values())
    finally:
        workbook.close()


def import_excel(upload):
    records = parse_excel(upload)
    with transaction.atomic():
        existing = set(TrendVideo.objects.filter(pk__in=[r.pk for r in records])
                       .values_list("pk", flat=True))
        TrendVideo.objects.bulk_create(records, ignore_conflicts=True, batch_size=100)
    return len(records), len(existing)


def seed_pilot():
    path = Path(__file__).with_name("data") / "ai-fruit-trends-100.xlsx"
    with path.open("rb") as stream:
        return import_excel(stream)
