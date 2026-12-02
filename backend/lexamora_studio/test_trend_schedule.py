from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.test import TestCase

from .models import TrendDownloadSchedule, TrendVideo
from .trend_download import ProviderRateLimit, _provider_error, process_next
from .trend_schedule import reserve_clip, schedule_summary


class TrendScheduleTests(TestCase):
    start = datetime(2026, 12, 2, 8, tzinfo=timezone.utc)

    def clips(self, count):
        TrendVideo.objects.bulk_create([
            TrendVideo(video_id=str(i), author="pilot") for i in range(count)
        ])

    def test_spacing_persists_and_two_hundred_attempts_in_rolling_day(self):
        self.clips(402)
        now = self.start
        starts = []
        gaps = []
        for _ in range(401):
            reservation = reserve_clip(now)
            self.assertIsNotNone(reservation)
            TrendVideo.objects.filter(pk=reservation[0]).update(status="ready")
            starts.append(now)
            self.assertLessEqual(sum(t > now - timedelta(days=1) for t in starts), 200)
            state = TrendDownloadSchedule.objects.get(pk=1)
            self.assertLessEqual(len(state.starts), 200)
            self.assertIsNone(reserve_clip(state.next_start - timedelta(seconds=1)))
            gaps.append((state.next_start - now).total_seconds() / 60)
            now = state.next_start
        self.assertEqual(starts[200] - starts[0], timedelta(days=1))
        self.assertEqual(set(gaps), {6, 8, 5, 10, 7})

    def test_late_restart_does_not_catch_up_and_stale_worker_cannot_double_claim(self):
        self.clips(3)
        self.assertIsNotNone(reserve_clip(self.start))
        stale = TrendDownloadSchedule.objects.get(pk=1)
        now = self.start + timedelta(days=2)
        self.assertIsNotNone(reserve_clip(now))
        with patch("lexamora_studio.trend_schedule._state", return_value=stale):
            self.assertIsNone(reserve_clip(now))
        self.assertEqual(len(TrendDownloadSchedule.objects.get(pk=1).starts), 1)

    def test_adopts_old_batch_and_requeues_only_known_transient_failures_once(self):
        self.clips(203)
        err = "The provider or media conversion could not deliver a playable MP4."
        TrendVideo.objects.update(started=self.start, status="failed", error=err)
        TrendVideo.objects.filter(pk="0").update(status="ready", error="")
        TrendVideo.objects.filter(pk="1").update(error="TikTok restricted this request.")
        now = self.start + timedelta(minutes=5)
        self.assertIsNone(reserve_clip(now))
        self.assertEqual(TrendVideo.objects.filter(status="queued").count(), 201)
        self.assertEqual(TrendVideo.objects.get(pk="0").status, "ready")
        self.assertEqual(TrendVideo.objects.get(pk="1").status, "failed")
        self.assertEqual(TrendDownloadSchedule.objects.get(pk=1).next_start, self.start + timedelta(days=1))
        TrendVideo.objects.filter(pk="2").update(status="failed", error=err)
        self.assertIsNone(reserve_clip(now))
        self.assertEqual(TrendVideo.objects.get(pk="2").status, "failed")

    def test_previous_quota_wait_is_recalculated_but_provider_pause_survives(self):
        self.clips(1)
        starts = [(self.start - timedelta(minutes=i)).timestamp() for i in reversed(range(50))]
        state = TrendDownloadSchedule.objects.create(pk=1, starts=starts, sequence=50,
            next_start=self.start - timedelta(minutes=49) + timedelta(days=1))
        now = self.start + timedelta(minutes=8)
        self.assertIsNotNone(reserve_clip(now))
        state.refresh_from_db()
        self.assertEqual((state.window_limit, len(state.starts)), (200, 51))
        until = self.start + timedelta(days=2)
        state.window_limit, state.next_start = None, until
        state.save()
        self.assertIsNone(reserve_clip(now))
        state.refresh_from_db()
        self.assertEqual(state.next_start, until)

    def test_provider_backoff_counts_failure_and_blocks_manual_retry(self):
        self.clips(1)
        until = self.start + timedelta(days=2)
        with patch("django.utils.timezone.now", return_value=self.start):
            exc = _provider_error("HTTP Error 429: Too Many Requests\nRetry-After: 172800")
            self.assertIsInstance(exc, ProviderRateLimit)
            self.assertEqual(exc.until, until)
            self.assertNotIsInstance(_provider_error("video 7711429789012345678 could not be loaded"), ProviderRateLimit)
            with patch("lexamora_studio.trend_download.fetch_clip", side_effect=exc):
                self.assertTrue(process_next())
            self.assertEqual(schedule_summary()["used"], 1)
            self.assertEqual(TrendVideo.objects.get().status, "failed")
        TrendVideo.objects.update(status="queued")
        self.assertIsNone(reserve_clip(until - timedelta(seconds=1)))
        self.assertIsNotNone(reserve_clip(until))
