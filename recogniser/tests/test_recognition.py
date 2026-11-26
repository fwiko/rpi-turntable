import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from recognition_service import Config, EventHub, History, RecognitionService
from recognition_service.models.track import Track


class RecognitionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.audio = self.wav(directory.name, "audio.wav", [1000] * 16)
        self.quiet = self.wav(directory.name, "quiet.wav", [0] * 16)
        self.empty = self.wav(directory.name, "empty.wav", [])
        self.unfinished = Path(directory.name, "unfinished.wav")
        # ffmpeg leaves the data length unset until it closes the segment.
        header, frames = Path(self.quiet).read_bytes().split(b"data", 1)
        self.unfinished.write_bytes(header + b"data" + b"\xff" * 4 + frames[4:])
        config = Config(lastfm_api_key="", debounce_required=2, silence_rms_threshold=500)
        self.history = History(":memory:")
        self.addCleanup(self.history.close)
        with patch("recognition_service.recognition_service.MusicRecogniser"):
            self.service = RecognitionService(config, self.history, EventHub())
        self.track = Track("Artist", "Title")
        self.service.recogniser.recognise = AsyncMock(return_value=self.track)
        self.service.icecast.update_metadata = Mock()

    @staticmethod
    def wav(directory, name, samples):
        path = str(Path(directory, name))
        with wave.open(path, "wb") as audio:
            audio.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
            audio.writeframes(struct.pack(f"<{len(samples)}h", *samples))
        return path

    async def test_only_consecutive_matches_start_a_play(self):
        recognise = self.service.recogniser.recognise
        recognise.side_effect = [self.track, self.track, None, self.track, self.track]
        for path in [self.audio, self.quiet, self.audio, self.audio, self.audio]:
            await self.service.process_audio_file(path)
            self.assertEqual(self.history.recent(), [])
        await self.service.process_audio_file(self.audio)
        self.assertEqual(len(self.history.recent()), 1)
        self.assertEqual(self.service.state.current_track, self.track)

    async def test_missing_audio_isnt_evidence_of_silence(self):
        await self.service.process_audio_file(self.audio)
        await self.service.process_audio_file(self.audio)
        for invalid in [self.empty, self.unfinished]:
            for path in [self.quiet, self.quiet, invalid]:
                await self.service.process_audio_file(path)
            self.assertEqual(self.service.state.current_track, self.track)
            self.assertIsNone(self.history.recent()[0]["ended_at"])
        for _ in range(self.service.config.silence_reset_count):
            await self.service.process_audio_file(self.quiet)
        self.assertIsNone(self.service.state.current_track)
        self.assertIsNotNone(self.history.recent()[0]["ended_at"])
