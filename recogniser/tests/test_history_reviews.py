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


    def test_delete_and_prune_fft_data(self):
        old_id = self.history.add_fingerprint(
            captured_at=time.time() - 10 * 86400,
            duration=12.0, sample_rate=44100, frames=2, band_count=16,
            band_data=b"old", hash_data=b"oldhash", hash_count=4,
        )
        new_id = self.history.add_fingerprint(
            captured_at=time.time(),
            duration=12.0, sample_rate=44100, frames=2, band_count=16,
            band_data=b"new", hash_data=b"newhash", hash_count=4,
        )
        ref_id = self.history.upsert_reference(self.track, source="manual")
        self.history.add_reference_fingerprint(ref_id, old_id)
        self.history.add_reference_fingerprint(ref_id, new_id)
        review_id = self.history.create_review("unrecognised", time.time() - 12)
        self.history.set_review_clip(review_id, f"review_{review_id}.wav")
        self.history.link_review_fingerprint(review_id, old_id)

        summary = self.history.fft_summary()
        self.assertEqual(summary["fingerprints"], 2)
        self.assertEqual(summary["fingerprints_with_hashes"], 2)
        refs = self.history.references_with_counts()
        self.assertEqual(refs[0]["sample_count"], 2)

        page = self.history.fingerprints_page(limit=1)
        self.assertEqual(len(page), 1)
        self.assertEqual(page[0]["id"], new_id)
        detail = self.history.get_fingerprint_detail(old_id)
        self.assertEqual(detail["review_ids"], [review_id])
        self.assertEqual(detail["reference_labels"], ["Manual Artist – Manual Song"])
        self.assertIn(f"/api/reviews/{review_id}/preview.mp3", detail["audio_preview_url"] or "")

        # Deleting a fingerprint removes its links but keeps the reference while
        # it still has another sample.
        self.assertTrue(self.history.delete_fingerprint(old_id))
        self.assertIsNone(self.history.get_fingerprint(old_id))
        self.assertEqual(self.history.references_with_counts()[0]["sample_count"], 1)
        self.assertFalse(self.history.delete_fingerprint(999_999))

        # Pruning removes remaining old data and cleans up empty references.
        cutoff = time.time() - 86400
        pruned = self.history.prune_fingerprints(cutoff)
        self.assertEqual(pruned["fingerprints"], 0)
        self.assertEqual(self.history.fingerprint_count(), 1)
        self.assertTrue(self.history.delete_reference(ref_id))
        self.assertIsNotNone(self.history.get_fingerprint(new_id))
        self.assertEqual(self.history.references_with_counts(), [])
        self.assertTrue(self.history.delete_review(review_id))
        self.assertIsNone(self.history.get_review(review_id))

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
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.history = History(str(Path(directory.name) / "history.db"))
        self.addCleanup(self.history.close)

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

    def test_save_resolved_play_merges_adjacent_fragments(self):
        track = Track("Fragment Artist", "Fragment Song")
        first_id, removed = self.history.save_resolved_play(
            track, 1_000.0, 1_012.0, live=False, gap_seconds=45.0
        )
        self.assertEqual(removed, [])
        second_id, removed = self.history.save_resolved_play(
            track, 1_012.0, 1_024.0, live=False, gap_seconds=45.0
        )
        self.assertEqual(second_id, first_id)
        self.assertEqual(removed, [])
        rows = [row for row in self.history.recent() if row["title"] == "Fragment Song"]
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["started_at"], 1_000.0)
        self.assertAlmostEqual(rows[0]["ended_at"], 1_024.0)

        # A live classification next to a closed fragment reopens the row.
        third_id, removed = self.history.save_resolved_play(
            track, 1_024.0, None, live=True, gap_seconds=45.0
        )
        self.assertEqual(third_id, first_id)
        self.assertEqual(removed, [])
        row = self.history.get_play(first_id)
        self.assertIsNone(row["ended_at"])
        self.assertAlmostEqual(row["started_at"], 1_000.0)

    def test_coalesce_adjacent_plays_merges_contiguous_duplicates(self):
        track = Track("Repeat Artist", "Repeat Song")
        now = time.time()
        ids = []
        for index in range(3):
            play_id = self.history.start_play(track, now - 90 + index * 20)
            self.history.end_play(play_id, now - 90 + (index + 1) * 20)
            ids.append(play_id)
        self.history.mark_scrobbled(ids[1])
        # A separate play of the same track well after a gap stays separate.
        later = self.history.start_play(track, now - 5)
        self.history.end_play(later, now)

        merges = self.history.coalesce_adjacent_plays(gap_seconds=2.0)
        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0]["kept"], ids[0])
        self.assertEqual(set(merges[0]["removed"]), {ids[1], ids[2]})
        rows = [row for row in self.history.recent() if row["title"] == "Repeat Song"]
        self.assertEqual(len(rows), 2)
        merged = [row for row in rows if row["id"] == ids[0]][0]
        self.assertAlmostEqual(merged["started_at"], now - 90)
        self.assertAlmostEqual(merged["ended_at"], now - 30)
        self.assertEqual(merged["scrobbled"], 1)
        self.assertEqual(self.history.get_play(later)["id"], later)


if __name__ == "__main__":
    unittest.main()
