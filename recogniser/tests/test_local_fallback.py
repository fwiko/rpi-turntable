import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from recognition_service import Config, EventHub, History, RecognitionService
from recognition_service.models.track import Track

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audio_helpers import make_song, slice_wav


class LocalFallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.a_song = make_song(self.dir / "a24.wav", 24, 110.0)
        self.b_song = make_song(self.dir / "b24.wav", 24, 257.0)
        self.a1 = slice_wav(self.a_song, self.dir / "a1.wav", 0, 12)
        self.a2 = slice_wav(self.a_song, self.dir / "a2.wav", 12, 12)
        self.b1 = slice_wav(self.b_song, self.dir / "b1.wav", 0, 12)
        self.config = Config(
            lastfm_api_key="",
            db_path=str(self.dir / "history.db"),
            review_clip_dir=str(self.dir / "clips"),
            debounce_required=2,
            silence_rms_threshold=500,
            resume_window_seconds=0,
            fft_review_after_misses=2,
        )
        self.history = History(self.config.db_path)
        self.addCleanup(self.history.close)
        with patch("recognition_service.recognition_service.MusicRecogniser"):
            self.service = RecognitionService(
                self.config, self.history, EventHub()
            )
        self.service.recogniser.recognise = AsyncMock(return_value=None)
        self.service.icecast.update_metadata = Mock()
        self.service.lastfm = None

    async def test_unrecognised_song_gets_review_then_local_reference(self):
        # First miss only starts the miss streak; the second queues a review.
        self.assertFalse(await self.service.process_audio_file(self.a1))
        self.assertEqual(self.history.pending_review_count(), 0)
        self.assertFalse(await self.service.process_audio_file(self.a2))
        self.assertEqual(self.history.pending_review_count(), 1)

        review = self.history.reviews("pending")[0]
        self.assertEqual(review["reason"], "unrecognised")
        self.assertEqual(review["fingerprint_count"], 2)
        self.assertEqual(review["clip_file"], "review_1.wav")
        self.assertTrue((self.dir / "clips" / "review_1.wav").is_file())
        # FFT band data is stored for every snippet, even before review.
        self.assertEqual(self.history.fingerprint_count(), 2)

        track = Track(
            "Test Artist", "Test Song", album="Test Album", duration_seconds=180
        )
        result = await self.service.classify_review(review["id"], track)
        self.assertEqual(result["review"]["status"], "classified")
        self.assertEqual(self.service.state.current_track, track)
        latest = self.history.recent(1)[0]
        self.assertEqual((latest["artist"], latest["title"]), ("Test Artist", "Test Song"))
        self.assertIsNone(latest["ended_at"])
        self.assertEqual(result["review"]["play_id"], latest["id"])

        samples = self.history.reference_samples()
        self.assertGreaterEqual(len(samples), 1)
        self.assertEqual(samples[0]["artist"], "Test Artist")
        self.assertIsNotNone(samples[0]["hash_data"])

        # End the live play, then the same audio must be recognised locally
        # even though Shazam still returns nothing.
        await self.service.end_current_track()
        self.assertIsNone(self.service.state.current_track)
        recognised = await self.service.process_audio_file(self.a1)
        self.assertTrue(recognised)
        self.assertIsNotNone(self.service.state.current_track)
        self.assertEqual(self.service.state.current_track.title, "Test Song")
        self.assertEqual(
            self.history.recent(1)[0]["title"], "Test Song"
        )

    async def test_spectral_change_splits_two_unrecognised_songs(self):
        await self.service.process_audio_file(self.a1)
        await self.service.process_audio_file(self.a2)
        first = self.history.reviews("pending")[0]

        # Different song while still unrecognised: the FFT boundary closes the
        # first review segment and starts a second review item.
        await self.service.process_audio_file(self.b1)
        pending = self.history.reviews("pending")
        self.assertEqual(len(pending), 2)
        first_after = self.history.get_review(first["id"])
        self.assertIsNotNone(first_after["ended_at"])
        newest = pending[0]
        self.assertNotEqual(newest["id"], first["id"])
        self.assertEqual(newest["reason"], "unrecognised")
        self.assertTrue((self.dir / "clips" / f"review_{newest['id']}.wav").is_file())

    async def test_same_id_after_spectral_change_flags_suspect_review(self):
        track_a = Track("Artist A", "Song A")
        self.service.recogniser.recognise = AsyncMock(return_value=track_a)
        await self.service.process_audio_file(self.a1)
        await self.service.process_audio_file(self.a2)
        self.assertEqual(self.service.state.current_track, track_a)
        old_play_id = self.service.state.play_id

        # Song B starts but Shazam keeps saying Song A.
        await self.service.process_audio_file(self.b1)
        self.assertEqual(self.history.pending_review_count(), 1)
        review = self.history.reviews("pending")[0]
        self.assertEqual(review["reason"], "suspect")
        self.assertEqual(review["shazam_title"], "Song A")
        self.assertEqual(review["play_id"], old_play_id)
        self.assertEqual(self.service.state.current_track, track_a)

        track_b = Track("Artist B", "Song B")
        result = await self.service.classify_review(review["id"], track_b)
        self.assertEqual(result["review"]["status"], "classified")
        self.assertEqual(self.service.state.current_track, track_b)
        old_play = self.history.get_play(old_play_id)
        self.assertIsNotNone(old_play["ended_at"])
        self.assertLessEqual(old_play["ended_at"], result["review"]["started_at"] + 1e-6)
        latest = self.history.recent(1)[0]
        self.assertEqual((latest["artist"], latest["title"]), ("Artist B", "Song B"))
        self.assertIsNone(latest["ended_at"])

    async def test_change_with_shazam_failure_ends_current_track(self):
        track_a = Track("Artist A", "Song A")
        self.service.recogniser.recognise = AsyncMock(return_value=track_a)
        await self.service.process_audio_file(self.a1)
        await self.service.process_audio_file(self.a2)
        old_play_id = self.service.state.play_id

        self.service.recogniser.recognise = AsyncMock(return_value=None)
        await self.service.process_audio_file(self.b1)
        self.assertIsNone(self.service.state.current_track)
        old_play = self.history.get_play(old_play_id)
        self.assertIsNotNone(old_play["ended_at"])
        pending = self.history.reviews("pending")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["reason"], "unrecognised")

    async def test_snippet_gap_does_not_split_a_review(self):
        # Mimic segmenter filenames and a processing gap (missing index 3).
        named = []
        for name, source in (
            ("snippet_000000001.wav", self.a1),
            ("snippet_000000002.wav", self.b1),
            ("snippet_000000004.wav", self.a1),
        ):
            target = self.dir / name
            target.write_bytes(Path(source).read_bytes())
            named.append(str(target))

        await self.service.process_audio_file(named[0])
        await self.service.process_audio_file(named[1])
        self.assertEqual(self.history.pending_review_count(), 1)
        first_review = self.history.reviews("pending")[0]

        # index 2 -> 4 is not contiguous: skip boundary comparison and chain
        # the fingerprint onto the same pending review.
        await self.service.process_audio_file(named[2])
        self.assertEqual(self.history.pending_review_count(), 1)
        self.assertTrue(self.service.local.change_metrics.get("skipped"))
        review = self.history.get_review(first_review["id"])
        self.assertEqual(review["fingerprint_count"], 3)
        self.assertIsNone(review["ended_at"])

    async def test_adjacent_classifications_merge_into_one_play(self):
        await self.service.process_audio_file(self.a1)
        await self.service.process_audio_file(self.a2)
        first = self.history.reviews("pending")[0]

        await self.service.process_audio_file(self.b1)
        pending = self.history.reviews("pending")
        self.assertEqual(len(pending), 2)
        second = [item for item in pending if item["id"] != first["id"]][0]
        track = Track("Merged Artist", "Merged Song")
        await self.service.classify_review(first["id"], track)
        result = await self.service.classify_review(second["id"], track)

        rows = [row for row in self.history.recent() if row["title"] == "Merged Song"]
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["started_at"], first["started_at"])
        self.assertIsNone(rows[0]["ended_at"])
        self.assertEqual(result["review"]["play_id"], rows[0]["id"])
        self.assertEqual(self.service.state.play_id, rows[0]["id"])
        self.assertEqual(self.history.pending_review_count(), 0)


if __name__ == "__main__":
    unittest.main()
