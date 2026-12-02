import io
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook

from .models import TrendVideo
from .trend_download import process_next
from .trend_library import import_excel, seed_pilot


class TrendLibraryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="trend-reviewer",is_staff=True)
        self.client.force_login(self.user)

    def test_pilot_from_supplied_excel_and_idempotent_import(self):
        self.assertEqual(seed_pilot(), (100, 0))
        self.assertEqual(seed_pilot(), (100, 100))
        self.assertEqual(TrendVideo.objects.filter(status="queued").count(),100)
        first = TrendVideo.objects.order_by("id_order").first()
        self.assertEqual((first.author, first.metrics["views"]),("fruti_minis",375920))
        self.assertContains(self.client.get(reverse("studio:trend_library")),"@fruti_minis")

    def test_can_only_read_as_staff_and_select_ready(self):
        clip = TrendVideo.objects.create(video_id="7713675351246802198",author="fruti_minis")
        route = reverse("studio:trend_media",args=[clip.pk])
        self.assertEqual(self.client.get(route).status_code,404)
        self.assertEqual(self.client.post(reverse("studio:trend_archive"),{"clips":[clip.pk]}).status_code,409)
        self.user.is_staff=False
        self.user.save()
        self.assertEqual(self.client.get(reverse("studio:trend_library")).status_code,403)
        self.assertEqual(self.client.get(route).status_code,403)
        self.client.logout()
        self.assertEqual(self.client.get(route).status_code,302)

    def test_worker_range_zip_and_single_file(self):
        key="7713675351246802198"
        clip=TrendVideo.objects.create(video_id=key,author="fruti_minis")
        content=b"sample for transport checks"
        with tempfile.TemporaryDirectory() as tmp:
            datafile=Path(tmp)/"media.mp4"
            datafile.write_bytes(content)
            storage=TrendVideo._meta.get_field("file").storage
            with self.settings(STUDIO_PRIVATE_MEDIA_ROOT=tmp), patch.object(storage, "path", return_value=str(datafile)), patch(
                    "lexamora_studio.trend_download.fetch_clip",return_value="trend-library/example.mp4"):
                self.assertTrue(process_next())
                self.assertFalse(process_next())
                clip.refresh_from_db()
                self.assertEqual(clip.status,"ready")
                route=reverse("studio:trend_media",args=[key])
                partial=self.client.get(route, HTTP_RANGE="bytes=2-8")
                self.assertEqual(partial.status_code,206)
                self.assertEqual(b"".join(partial.streaming_content),content[2:9])
                single=self.client.get(route+"?download=1")
                self.assertIn("attachment",single["Content-Disposition"])
                self.assertEqual(b"".join(single.streaming_content),content)
                response=self.client.post(reverse("studio:trend_archive"),{"clips":[key]})
                with zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content))) as result:
                    self.assertEqual(result.namelist(),[f"fruti_minis-{key}.mp4"])
                    self.assertEqual(result.read(result.namelist()[0]),content)

    def test_reject_other_hosts_atomically_and_retry_explicitly(self):
        book=Workbook(); sheet=book.active
        sheet.append(["Ссылка на TikTok"])
        sheet.append(["https://www.tiktok.com/@test/video/7713675351246802198"])
        sheet.append(["https://example.com/file.mp4"])
        stream=io.BytesIO(); book.save(stream); stream.seek(0)
        with self.assertRaises(ValueError):
            import_excel(stream)
        self.assertFalse(TrendVideo.objects.exists())
        clip=TrendVideo.objects.create(video_id="7713675351246802198",author="test")
        with patch("lexamora_studio.trend_download.fetch_clip",side_effect=ValueError("Unavailable")):
            process_next()
        clip.refresh_from_db()
        self.assertEqual(clip.status,"failed")
        self.assertFalse(process_next())
        self.client.post(reverse("studio:trend_retry"),{"clips":[clip.pk]})
        clip.refresh_from_db()
        self.assertEqual(clip.status,"queued")
