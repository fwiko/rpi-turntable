import asyncio
import unittest

from recognition_service.music_recogniser import MusicRecogniser


class HangingShazam:
    def __init__(self):
        self.cancelled = False
        self.closed = False

    async def recognize(self, _path):
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            self.cancelled = True
            raise

    async def close(self):
        self.closed = True


class FailingShazam:
    async def recognize(self, _path):
        raise ConnectionError("service unreachable")


class MusicRecogniserTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_hung_recognition_is_cancelled_and_returns_none(self):
        shazam = HangingShazam()
        recogniser = MusicRecogniser(timeout=1.0, shazam=shazam)
        self.assertTrue(asyncio.iscoroutinefunction(recogniser.recognise))
        startup = asyncio.get_running_loop().time()
        with self.assertLogs("recognition_service.music_recogniser", level="WARNING") as logs:
            result = await recogniser.recognise("snippet.mp3")
        elapsed = asyncio.get_running_loop().time() - startup
        self.assertIsNone(result)
        self.assertTrue(shazam.cancelled)
        self.assertTrue(shazam.closed)
        self.assertLess(elapsed, 1.5)
        self.assertIn("timed out", "\n".join(logs.output).lower())

    async def test_timed_out_owned_client_is_closed_and_recreated(self):
        created = []

        def factory():
            client = HangingShazam()
            created.append(client)
            return client

        recogniser = MusicRecogniser(timeout=1.0, shazam_factory=factory)
        self.assertEqual(len(created), 1)
        with self.assertLogs("recognition_service.music_recogniser", level="WARNING"):
            self.assertIsNone(await recogniser.recognise("snippet.mp3"))
        self.assertTrue(created[0].closed)
        self.assertEqual(len(created), 2)
        self.assertIs(recogniser.shazam, created[1])
        self.assertFalse(created[1].closed)

    async def test_recognition_errors_still_return_none(self):
        recogniser = MusicRecogniser(timeout=1, shazam=FailingShazam())
        with self.assertLogs("recognition_service.music_recogniser", level="WARNING") as logs:
            result = await recogniser.recognise("snippet.mp3")
        self.assertIsNone(result)
        self.assertIn("Recognition error", "\n".join(logs.output))

    async def test_timeout_is_clamped_to_sane_bounds(self):
        self.assertEqual(MusicRecogniser(timeout=0.01, shazam=HangingShazam()).timeout, 1.0)
        self.assertEqual(MusicRecogniser(timeout=999, shazam=HangingShazam()).timeout, 120.0)


if __name__ == "__main__":
    unittest.main()
