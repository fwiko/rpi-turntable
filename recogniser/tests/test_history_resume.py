import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from recognition_service import Config, EventHub, History, RecognitionService
from recognition_service.models.track import Track


class HistoryResumeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name, "history.db"))
        self.track = Track(
            "Joy Crookes",
            "When You Were Mine",
            duration_seconds=180,
            album="Skin",
            cover_url="https://example.test/cover.jpg",
            shazam_url="https://example.test/track",
        )

    def config(self, window=300):
        return Config(
            lastfm_api_key="",
            db_path=self.path,
            resume_window_seconds=window,
            recognition_timeout=15,
        )

    def after_restart(self, window=300):
        history = History(self.path)
        self.addCleanup(history.close)
        with patch("recognition_service.recognition_service.MusicRecogniser"):
            service = RecognitionService(self.config(window), history, EventHub())
        return history, service

    def test_recent_open_play_is_resumed_after_restart(self):
        before = History(self.path)
        started = time.time() - 42
        play_id = before.start_play(self.track, started)
        before.mark_scrobbled(play_id)
        before.close()

        history, service = self.after_restart()
        rows = history.recent()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], play_id)
        self.assertIsNone(rows[0]["ended_at"])
        self.assertEqual(service.state.current_track, self.track)
        self.assertEqual(service.state.play_id, play_id)
        self.assertAlmostEqual(service.state.start_time, started)
        self.assertTrue(service.state.scrobbled)

        # Recognising the same record again does not create another row.
        service.state.last_detected = self.track
        service.state.detect_count = service.config.debounce_required
        self.assertEqual(service.state.current_track, self.track)
        self.assertEqual(len(history.recent()), 1)

    def test_stale_open_play_is_closed_and_hidden(self):
        before = History(self.path)
        old_started = time.time() - 1000
        before.start_play(self.track, old_started)
        before.close()

        history, service = self.after_restart(window=300)
        self.assertIsNone(service.state.current_track)
        self.assertEqual(history.recent(), [])
        stats = history.stats(now=time.time())
        self.assertEqual(stats["plays_24h"], 0)
        self.assertEqual(stats["listening_seconds_24h"], 0)
        self.assertEqual(stats["total_plays"], 0)

    def test_zero_length_restart_artifacts_are_not_counted(self):
        history = History(":memory:")
        self.addCleanup(history.close)
        now = time.time()
        artifact = history.start_play(self.track, now - 20)
        history.end_play(artifact, now - 20)
        valid = history.start_play(self.track, now - 10)
        history.end_play(valid, now)

        rows = history.recent()
        self.assertEqual([row["id"] for row in rows], [valid])
        stats = history.stats(now=now)
        self.assertEqual(stats["plays_24h"], 1)
        self.assertEqual(stats["total_plays"], 1)
        self.assertEqual(stats["listening_seconds_24h"], 10)


if __name__ == "__main__":
    unittest.main()
