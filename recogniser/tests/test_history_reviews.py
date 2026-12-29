import sys
import tempfile
import time
import unittest
from pathlib import Path

from recognition_service import History
from recognition_service.clips import ClipStore
from recognition_service.models.track import Track

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audio_helpers import make_song


class HistoryLocalIndexTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.history = History(str(self.dir / "history.db"))
        self.addCleanup(self.history.close)
        self.track = Track(
            "Manual Artist",
            "Manual Song",
            duration_seconds=210,
            album="Manual Album",
            cover_url="https://example.test/cover.jpg",
            shazam_url="https://www.shazam.com/search?q=manual",
        )

    def test_fingerprints_and_hashes_are_stored_and_updatable(self):
        fp_id = self.history.add_fingerprint(
            captured_at=time.time() - 10,
            duration=12.0,
            sample_rate=44100,
            frames=129,
            band_count=16,
            band_data=b"bands",
        )
        self.assertIsNotNone(fp_id)
        row = self.history.get_fingerprint(fp_id)
        self.assertEqual(row["band_data"], b"bands")
        self.assertIsNone(row["hash_data"])
        self.history.set_fingerprint_hashes(fp_id, b"hashes", 42)
        row = self.history.get_fingerprint(fp_id)
        self.assertEqual(row["hash_data"], b"hashes")
        self.assertEqual(row["hash_count"], 42)

    def test_reference_upsert_keeps_manual_source_and_sample_limit(self):
        ref_id = self.history.upsert_reference(self.track, source="auto")
        self.assertEqual(ref_id, self.history.upsert_reference(self.track, source="manual"))
        self.history.upsert_reference(self.track, source="auto")
        fp_ids = []
        for index in range(3):
            fp_id = self.history.add_fingerprint(
                captured_at=time.time() - index,
                duration=12.0,
                sample_rate=44100,
                frames=129,
                band_count=16,
                band_data=b"bands",
                hash_data=f"hash{index}".encode(),
                hash_count=10 + index,
            )
            fp_ids.append(fp_id)
            self.history.add_reference_fingerprint(ref_id, fp_id, now=time.time() - index)
        samples = self.history.reference_samples(max_per_reference=2)
        self.assertEqual(len(samples), 2)
        self.assertTrue(all(sample["source"] == "manual" for sample in samples))
        self.assertTrue(all(sample["artist"] == "Manual Artist" for sample in samples))
        self.assertEqual({sample["hash_data"] for sample in samples}, {b"hash0", b"hash1"})
        # Duplicate links are ignored.
        self.history.add_reference_fingerprint(ref_id, fp_ids[0])
        self.assertEqual(len(self.history.reference_samples(max_per_reference=10)), 3)

    def test_review_lifecycle_and_count(self):
        fp_id = self.history.add_fingerprint(
            captured_at=time.time(),
            duration=12.0,
            sample_rate=44100,
            frames=129,
            band_count=16,
            band_data=b"bands",
            hash_data=b"hashes",
            hash_count=5,
        )
        review_id = self.history.create_review(
            "suspect",
            started_at=time.time() - 12,
            shazam_track=self.track,
            play_id=7,
        )
        self.history.link_review_fingerprint(review_id, fp_id)
        self.history.set_review_clip(review_id, f"review_{review_id}.wav")
        self.assertEqual(self.history.pending_review_count(), 1)
        pending = self.history.reviews("pending")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["fingerprint_count"], 1)
        self.assertEqual(pending[0]["shazam_title"], "Manual Song")
        self.assertEqual(pending[0]["play_id"], 7)

        resolved_track = Track("Resolved", "Song")
        play_id = self.history.start_play(resolved_track, time.time() - 30)
        self.history.resolve_review(
            review_id, "classified", track=resolved_track, play_id=play_id
        )
        self.assertEqual(self.history.pending_review_count(), 0)
        row = self.history.get_review(review_id)
        self.assertEqual(row["status"], "classified")
        self.assertEqual(row["resolved_title"], "Song")
        self.assertEqual(row["play_id"], play_id)
        self.assertEqual(len(self.history.reviews("resolved")), 1)
        self.assertEqual(self.history.reviews("pending"), [])

        # Rotating a clip out clears only the file reference, not the review.
        self.history.clear_review_clip_by_file(f"review_{review_id}.wav")
        self.assertIsNone(self.history.get_review(review_id)["clip_file"])


class ClipStoreTests(unittest.TestCase):
    def test_keeps_only_the_newest_clips(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_dir = root / "source"
            source_dir.mkdir()
            sources = []
            for index in range(5):
                source = source_dir / f"s{index}.wav"
                make_song(source, seconds=2, base=120 + index * 40)
                sources.append(str(source))
            store = ClipStore(str(root / "clips"), limit=3)
            removed = []
            for review_id, source in enumerate(sources, start=1):
                saved, dropped = store.save(review_id, source)
                self.assertEqual(saved, f"review_{review_id}.wav")
                removed.extend(dropped)
            self.assertEqual(removed, ["review_1.wav", "review_2.wav"])
            remaining = sorted(path.name for path in (root / "clips").iterdir())
            self.assertEqual(
                remaining, ["review_3.wav", "review_4.wav", "review_5.wav"]
            )
            self.assertIsNone(store.resolve("../review_3.wav"))
            self.assertIsNotNone(store.resolve("review_5.wav"))


if __name__ == "__main__":
    unittest.main()
