import asyncio
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

from recognition_service import Config, EventHub, GainError, History, RecognitionService


class FixedGain:
    def __init__(self, linear=1.0, error=None):
        self.linear = linear
        self.error = error

    async def status(self):
        if self.error:
            raise self.error
        return {"linear": self.linear, "gain_db": 0.0}


class SignalHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.config = Config(lastfm_api_key="", debounce_required=2, silence_rms_threshold=500)
        self.history = History(":memory:")
        self.addCleanup(self.history.close)
        self.events = EventHub()
        with patch("recognition_service.recognition_service.MusicRecogniser"):
            self.service = RecognitionService(self.config, self.history, self.events)
        self.service.recogniser.recognise = AsyncMock(return_value=None)

    def wav(self, name, samples):
        path = str(Path(self.directory, name))
        with wave.open(path, "wb") as audio:
            audio.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
            audio.writeframes(struct.pack(f"<{len(samples)}h", *samples))
        return path

    async def test_snapshot_reports_peak_and_clipping_risk(self):
        hot = self.wav("hot.wav", [32767, -32768] * 16)
        normal = self.wav("normal.wav", [1000] * 32)
        await self.service.process_audio_file(hot)
        snapshot = self.service.snapshot()
        self.assertEqual(snapshot["peak"], 32768)
        self.assertTrue(snapshot["clipping"])
        self.assertEqual(snapshot["rms"], 32767)

        await self.service.process_audio_file(normal)
        snapshot = self.service.snapshot()
        self.assertEqual(snapshot["peak"], 1000)
        self.assertFalse(snapshot["clipping"])

    async def test_invalid_audio_clears_stale_signal_health(self):
        hot = self.wav("hot.wav", [32767, -32768] * 16)
        broken = str(Path(self.directory, "broken.wav"))
        Path(broken).write_bytes(b"not a wave file")
        await self.service.process_audio_file(hot)
        self.assertTrue(self.service.snapshot()["clipping"])
        await self.service.process_audio_file(broken)
        snapshot = self.service.snapshot()
        self.assertIsNone(snapshot["peak"])
        self.assertIsNone(snapshot["rms"])
        self.assertFalse(snapshot["clipping"])

    async def test_fresh_levels_and_listening_state_publish_before_shazam_returns(self):
        audio = self.wav("audio.wav", [1000] * 32)
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_recognition(_path):
            entered.set()
            await release.wait()
            return None

        self.service.recogniser.recognise = slow_recognition
        queue = self.events.subscribe()
        task = asyncio.create_task(self.service.process_audio_file(audio))
        await asyncio.wait_for(entered.wait(), timeout=1)
        snapshot = self.service.snapshot()
        self.assertEqual(snapshot["status"], "listening")
        self.assertEqual(snapshot["rms"], 1000)
        self.assertEqual(snapshot["peak"], 1000)
        self.assertIsNotNone(snapshot["last_check_at"])
        self.assertEqual(await asyncio.wait_for(queue.get(), timeout=1), "status")
        release.set()
        await asyncio.wait_for(task, timeout=1)

    async def test_silence_threshold_compensates_for_software_gain(self):
        self.service.gain = FixedGain(2.0)
        # Raw RMS 600 is above the base 500 threshold, but represents only 300
        # before the 2x software preamp and is therefore quiet surface noise.
        quiet_record = self.wav("quiet-record.wav", [600] * 32)
        await self.service.process_audio_file(quiet_record)
        snapshot = self.service.snapshot()
        self.assertEqual(snapshot["status"], "silent")
        self.assertEqual(snapshot["rms"], 600)
        self.assertEqual(snapshot["input_gain_linear"], 2.0)
        self.assertEqual(snapshot["silence_threshold"], 1000.0)

        music = self.wav("music.wav", [1200] * 32)
        await self.service.process_audio_file(music)
        snapshot = self.service.snapshot()
        self.assertEqual(snapshot["status"], "listening")
        self.assertEqual(snapshot["input_gain_linear"], 2.0)
        self.assertGreater(snapshot["rms"], snapshot["silence_threshold"])

    async def test_unavailable_gain_reader_falls_back_to_unity(self):
        self.service.gain = FixedGain(error=GainError("control socket unavailable"))
        audio = self.wav("audio.wav", [600] * 32)
        await self.service.process_audio_file(audio)
        snapshot = self.service.snapshot()
        self.assertEqual(snapshot["input_gain_linear"], 1.0)
        self.assertEqual(snapshot["silence_threshold"], 500.0)
        self.assertEqual(snapshot["status"], "listening")


if __name__ == "__main__":
    unittest.main()
