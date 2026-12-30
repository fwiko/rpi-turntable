import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

from recognition_service import spectral

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audio_helpers import make_song, slice_wav, write_wav


class SpectralTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        song_a = make_song(self.dir / "a24.wav", 24, 110.0)
        song_b = make_song(self.dir / "b24.wav", 24, 257.0)
        self.segment_a1 = spectral.analyse(slice_wav(song_a, self.dir / "a1.wav", 0, 12))
        self.segment_a2 = spectral.analyse(slice_wav(song_a, self.dir / "a2.wav", 12, 12))
        self.segment_b1 = spectral.analyse(slice_wav(song_b, self.dir / "b1.wav", 0, 12))
        self.song_a = spectral.analyse(make_song(self.dir / "a.wav", 13, 110.0))
        self.song_b = spectral.analyse(make_song(self.dir / "b.wav", 13, 257.0))
        for analysis in (self.song_a, self.song_b, self.segment_a1, self.segment_a2, self.segment_b1):
            self.assertIsNotNone(analysis)

    def test_short_or_invalid_audio_is_ignored(self):
        short = write_wav(self.dir / "short.wav", np.zeros(32, dtype=np.float32))
        self.assertIsNone(spectral.analyse(short))
        broken = self.dir / "broken.wav"
        broken.write_bytes(b"not a wav")
        self.assertIsNone(spectral.analyse(str(broken)))
        self.assertIsNone(spectral.analyse(str(self.dir / "missing.wav")))

    def test_boundary_metrics_flag_a_song_change(self):
        same = spectral.boundary_metrics(self.segment_a1, self.segment_a2)
        self.assertFalse(same.boundary)
        changed = spectral.boundary_metrics(self.segment_a2, self.segment_b1)
        self.assertTrue(changed.boundary)
        self.assertGreater(changed.score, 1.0)

    def test_band_fingerprint_roundtrip_and_hash_roundtrip(self):
        encoded = spectral.encode_bands(self.song_a.bands)
        decoded = spectral.decode_bands(encoded, self.song_a.frames, self.song_a.band_count)
        self.assertEqual(decoded.shape, self.song_a.bands.shape)
        self.assertLess(float(np.max(np.abs(decoded - self.song_a.bands))), 1.6)

        blob = spectral.encode_hashes(self.song_a.hash_keys, self.song_a.hash_times)
        keys, times = spectral.decode_hashes(blob)
        self.assertTrue(np.array_equal(keys, self.song_a.hash_keys))
        self.assertTrue(np.array_equal(times, self.song_a.hash_times))
        # Hashes compress well and stay small enough for regular snippets.
        self.assertLess(len(blob), 12000)

    def test_hashes_match_same_passage_but_not_another_song(self):
        self.assertGreater(self.song_a.hash_total, 50)
        # Same signal, one-second time offset and overlapping audio.
        a = spectral.analyse(make_song(self.dir / "a8.wav", 8, 110.0))
        b = spectral.analyse(make_song(self.dir / "a9.wav", 9, 110.0))
        # Trim b to start one second in via a fresh file.
        import wave

        with wave.open(str(self.dir / "a9.wav"), "rb") as wf:
            params = wf.getparams()
            frames = wf.readframes(wf.getnframes())[44100 * 2:]
        trimmed = self.dir / "a9_trim.wav"
        with wave.open(str(trimmed), "wb") as wf:
            wf.setparams(params)
            wf.writeframes(frames)
        b_shifted = spectral.analyse(str(trimmed))
        same_score, _ = spectral.hash_match_score(a.hash_index, b_shifted.hash_index)
        other_score, _ = spectral.hash_match_score(
            self.song_a.hash_index, self.song_b.hash_index
        )
        self.assertGreater(same_score, 0.12)
        self.assertLess(other_score, 0.05)

    def test_internal_boundary_reports_split_position(self):
        import wave

        song_a = make_song(self.dir / "mix_a.wav", 12, 110.0)
        song_b = make_song(self.dir / "mix_b.wav", 12, 257.0)
        with wave.open(str(song_a), "rb") as wf:
            params = wf.getparams()
            a_frames = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")
        with wave.open(str(song_b), "rb") as wf:
            b_frames = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")
        half = len(a_frames) // 2
        mixed_path = self.dir / "mixed.wav"
        with wave.open(str(mixed_path), "wb") as wf:
            wf.setparams(params)
            wf.writeframes(np.concatenate([a_frames[:half], b_frames[half:]]).tobytes())
        mixed = spectral.analyse(str(mixed_path))
        pure_a = spectral.analyse(
            slice_wav(make_song(self.dir / "pure_a.wav", 12, 110.0),
                      self.dir / "pure_a_seg.wav", 0, 12)
        )
        self.assertIsNotNone(mixed)
        self.assertIsNotNone(pure_a)
        metrics = spectral.boundary_metrics(pure_a, mixed)
        self.assertTrue(metrics.boundary)
        self.assertGreater(metrics.internal_db, 10.0)
        self.assertGreater(metrics.split_fraction, 0.3)
        self.assertLess(metrics.split_fraction, 0.7)


if __name__ == "__main__":
    unittest.main()
