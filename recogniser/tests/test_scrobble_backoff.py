import time
import unittest
from unittest.mock import patch

from recognition_service import Config, EventHub, History, RecognitionService
from recognition_service.models.track import Track


class FakeLastFm:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def scrobble(self, track, timestamp):
        self.calls.append((track, timestamp))
        return self.results.pop(0)

    def calculate_scrobble_threshold(self, _track):
        return 30


class ScrobbleBackoffTests(unittest.IsolatedAsyncioTestCase):
    async def make_service(self, results):
        self.history = History(":memory:")
        self.addCleanup(self.history.close)
        self.lastfm = FakeLastFm(results)
        config = Config(
            lastfm_api_key="key",
            lastfm_api_secret="secret",
            lastfm_session_key="session",
            min_play_seconds=30,
        )
        with (
            patch("recognition_service.recognition_service.LastFm", return_value=self.lastfm),
            patch("recognition_service.recognition_service.MusicRecogniser"),
        ):
            service = RecognitionService(config, self.history, EventHub())
        self.track = Track("Joy Crookes", "Poison")
        self.started = time.time() - 60
        service.state.current_track = self.track
        service.state.start_time = self.started
        service.state.play_id = self.history.start_play(self.track, self.started)
        return service

    async def test_periodic_failures_back_off_and_success_resets(self):
        service = await self.make_service([False, False, True])
        with self.assertLogs("recognition_service.recognition_service", level="WARNING"):
            await service.check_scrobble()
        self.assertEqual(len(self.lastfm.calls), 1)
        self.assertEqual(service.state.scrobble_failures, 1)
        self.assertGreaterEqual(service.state.scrobble_retry_at, time.time() + 29)
        self.assertFalse(service.state.scrobbled)
        self.assertEqual(self.history.recent()[0]["scrobbled"], 0)

        # A tick during the cooldown must not contact Last.fm again.
        await service.check_scrobble()
        self.assertEqual(len(self.lastfm.calls), 1)

        service.state.scrobble_retry_at = 0
        with self.assertLogs("recognition_service.recognition_service", level="WARNING"):
            await service.check_scrobble()
        self.assertEqual(len(self.lastfm.calls), 2)
        self.assertEqual(service.state.scrobble_failures, 2)
        self.assertGreaterEqual(service.state.scrobble_retry_at, time.time() + 59)

        service.state.scrobble_retry_at = 0
        await service.check_scrobble()
        self.assertEqual(len(self.lastfm.calls), 3)
        self.assertTrue(service.state.scrobbled)
        self.assertEqual(service.state.scrobble_failures, 0)
        self.assertEqual(service.state.scrobble_retry_at, 0.0)
        self.assertEqual(self.history.recent()[0]["scrobbled"], 1)

    async def test_end_of_track_makes_final_attempt_despite_backoff(self):
        service = await self.make_service([False, True])
        with self.assertLogs("recognition_service.recognition_service", level="WARNING"):
            await service.check_scrobble()
        self.assertEqual(len(self.lastfm.calls), 1)
        self.assertGreater(service.state.scrobble_retry_at, time.time())

        await service.end_current_track()
        self.assertEqual(len(self.lastfm.calls), 2)
        self.assertIsNone(service.state.current_track)
        row = self.history.recent()[0]
        self.assertEqual(row["scrobbled"], 1)
        self.assertIsNotNone(row["ended_at"])


if __name__ == "__main__":
    unittest.main()
