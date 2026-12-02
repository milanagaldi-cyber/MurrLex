import io
import os
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import TrendVideo
from .trend_files import file_path, purge_pending
from .trend_library import seed_pilot


class TrendFileTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(self.settings(STUDIO_PRIVATE_MEDIA_ROOT=tmp.name))
        storage = TrendVideo._meta.get_field("file").storage
        self.enterContext(patch.object(storage, "path", side_effect=lambda name: str(self.root / name)))
        self.staff = get_user_model().objects.create_user(username="editor", is_staff=True)
        self.client.force_login(self.staff)
        self.review = reverse("studio:trend_delete_review")
        self.confirm = reverse("studio:trend_delete_confirm")
        self.start = datetime(2026, 12, 1, 23, tzinfo=timezone.utc)  # 2 December in Warsaw

    def clip(self, suffix, saved=None, legacy=False):
        key = str(7710000000000000000 + suffix)
        name = f"trend-library/{key}-{'a' * 32}.mp4"
        moment = saved or self.start
        clip = TrendVideo.objects.create(video_id=key, author="demo", status="ready", file=name,
                                        downloaded_at=None if legacy else moment, metrics={"views": 9})
        path = file_path(clip)
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"video")
        os.utime(path, (moment.timestamp(), moment.timestamp()))
        return clip

    def test_one_file_deletion_requires_review_and_keeps_history(self):
        clip = self.clip(1)
        other = self.clip(2)
        path = file_path(clip)
        preview = self.client.post(self.review, {"scope": "one", "clip": clip.pk})
        self.assertEqual(preview.context["count"], 1)
        self.assertEqual(preview.context["size"], 5)
        self.assertTrue(path.exists())
        token = preview.context["token"]
        self.assertEqual(self.client.post(self.confirm, {"token": token+"x"}).status_code, 400)
        self.assertEqual(self.client.get(self.confirm).status_code, 405)
        self.assertEqual(self.client.post(self.confirm, {"token": token}).status_code, 302)
        clip.refresh_from_db()
        self.assertEqual((clip.status, clip.file.name, clip.metrics), ("removed", "", {"views": 9}))
        self.assertFalse(path.exists())
        self.assertTrue(file_path(other).exists())
        self.assertEqual(self.client.post(self.confirm, {"token": token}).status_code, 409)

    def test_dates_are_inclusive_warsaw_and_support_preexisting_files(self):
        before = self.clip(1, self.start - timedelta(seconds=1))
        first = self.clip(2, self.start, legacy=True)
        last = self.clip(3, self.start + timedelta(days=2, seconds=-1))
        after = self.clip(4, self.start + timedelta(days=2))
        data = {"scope": "dates", "first": "2026-12-02", "last": "2026-12-03"}
        response = self.client.post(self.review, data)
        self.assertEqual(response.context["count"], 2)
        self.client.post(self.confirm, {"token": response.context["token"]})
        self.assertTrue(file_path(before).exists())
        self.assertFalse(file_path(first).exists())
        self.assertFalse(file_path(last).exists())
        self.assertTrue(file_path(after).exists())
        self.assertEqual(self.client.post(self.review, dict(data, last="2026-12-01")).status_code, 400)

    def test_all_uses_reviewed_snapshot_and_selected_files_are_independent(self):
        first, second = self.clip(1), self.clip(2)
        review = self.client.post(self.review, {"scope": "all"})
        third = self.clip(3)
        response = self.client.post(self.confirm, {"token": review.context["token"]})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.context["count"], 3)
        self.assertEqual(TrendVideo.objects.filter(status="ready").count(), 3)
        selected = self.client.post(self.review, {"scope": "selected", "ids": f"{first.pk},{third.pk}"})
        self.client.post(self.confirm, {"token": selected.context["token"]})
        self.assertTrue(file_path(second).exists())
        review = self.client.post(self.review, {"scope": "all"})
        self.client.post(self.confirm, {"token": review.context["token"]})
        self.assertFalse(file_path(second).exists())

    def test_access_and_outside_file_are_protected(self):
        clip = self.clip(1)
        token = self.client.post(self.review, {"scope": "all"}).context["token"]
        second = get_user_model().objects.create_user(username="staff2", is_staff=True)
        self.client.force_login(second)
        self.assertEqual(self.client.post(self.confirm, {"token": token}).status_code, 403)
        second.is_staff = False
        second.save()
        self.assertEqual(self.client.post(self.review, {"scope": "all"}).status_code, 403)
        self.client.force_login(self.staff)
        outside = self.root / "other-project.mp4"
        outside.write_bytes(b"keep")
        TrendVideo.objects.filter(pk=clip.pk).update(file="../other-project.mp4", status="deleting")
        purge_pending()
        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertEqual(TrendVideo.objects.get(pk=clip.pk).status, "del_error")

    def test_open_zip_completes_and_deletion_recovers_after_restart(self):
        first, second = self.clip(1), self.clip(2)
        response = self.client.post(reverse("studio:trend_archive"), {"clips": [first.pk, second.pk]})
        token = self.client.post(self.review, {"scope": "all"}).context["token"]
        self.client.post(self.confirm, {"token": token})
        self.assertEqual(TrendVideo.objects.filter(status="deleting").count(), 2)
        with zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content))) as result:
            self.assertEqual(len(result.namelist()), 2)
            self.assertEqual(result.read(result.namelist()[1]), b"video")
        # Also recover when a previous process unlinked the file before committing status.
        file_path(first).unlink()
        purge_pending()
        self.assertEqual(TrendVideo.objects.filter(status="removed").count(), 2)

    def test_seed_does_not_restore_deleted_disk_files(self):
        seed_pilot()
        key = TrendVideo.objects.first().pk
        TrendVideo.objects.filter(pk=key).update(status="removed")
        seed_pilot()
        self.assertEqual(TrendVideo.objects.get(pk=key).status, "removed")
