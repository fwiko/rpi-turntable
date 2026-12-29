import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from recognition_service import Config, EventHub, History
from recognition_service.models.track import Track
from recognition_service.web import create_app


class FakeService:
    def __init__(self, history):
        self.history = history

    async def classify_review(self, review_id, track):
        review = self.history.get_review(review_id)
        if not review:
            raise LookupError("Review item not found")
        if review["status"] != "pending":
            raise ValueError("Review item has already been resolved")
        play_id = self.history.start_play(track, review["started_at"])
        self.history.resolve_review(
            review_id, "classified", track=track, play_id=play_id
        )
        return {
            "review": self.history.get_review(review_id),
            "track": track.to_dict(),
        }

    def dismiss_review(self, review_id):
        review = self.history.get_review(review_id)
        if not review:
            raise LookupError("Review item not found")
        if review["status"] != "pending":
            raise ValueError("Review item has already been resolved")
        self.history.resolve_review(review_id, "dismissed")
        return {"review": self.history.get_review(review_id)}


class ReviewRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.config = Config(
            db_path=str(self.dir / "history.db"),
            review_clip_dir=str(self.dir / "clips"),
        )
        self.history = History(self.config.db_path)
        self.addCleanup(self.history.close)
        self.clips = self.dir / "clips"
        self.clips.mkdir()
        review_id = self.history.create_review(
            "unrecognised",
            started_at=time.time() - 12,
            ended_at=time.time(),
        )
        self.review_id = review_id
        fp_id = self.history.add_fingerprint(
            captured_at=time.time(),
            duration=12.0,
            sample_rate=44100,
            frames=129,
            band_count=16,
            band_data=b"bands",
            hash_data=b"hashes",
            hash_count=3,
        )
        self.history.link_review_fingerprint(review_id, fp_id)
        (self.clips / f"review_{review_id}.wav").write_bytes(b"RIFF1234WAVEdata")
        self.history.set_review_clip(review_id, f"review_{review_id}.wav")
        self.second_id = self.history.create_review(
            "suspect",
            started_at=time.time() - 20,
            shazam_track=Track("Guess", "Song"),
        )
        self.service = FakeService(self.history)
        app = create_app(
            self.config,
            self.service,
            self.history,
            EventHub(),
            sonos=object(),
            gain=object(),
        )
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_review_page_and_listing(self):
        page = await self.client.get("/review")
        self.assertEqual(page.status, 200)
        self.assertEqual(page.headers["Cache-Control"], "no-cache, must-revalidate")
        self.assertIn("Review clips", await page.text())

        response = await self.client.get("/api/reviews?status=pending")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        data = await response.json()
        self.assertEqual(data["pending_count"], 2)
        self.assertEqual(len(data["reviews"]), 2)
        item = data["reviews"][-1]
        self.assertEqual(item["id"], self.review_id)
        self.assertEqual(item["reason"], "unrecognised")
        self.assertEqual(item["clip_url"], f"/api/reviews/{self.review_id}/clip")
        self.assertEqual(item["fingerprints"], 1)
        self.assertTrue(item["clip_available"])
        self.assertEqual((await self.client.get("/api/reviews?status=bogus")).status, 400)

    async def test_clip_serving_supports_byte_ranges(self):
        url = f"/api/reviews/{self.review_id}/clip"
        full = await self.client.get(url)
        self.assertEqual(full.status, 200)
        self.assertEqual(full.headers["Content-Type"], "audio/wav")
        self.assertEqual(full.headers["Accept-Ranges"], "bytes")
        self.assertEqual(await full.read(), b"RIFF1234WAVEdata")

        partial = await self.client.get(url, headers={"Range": "bytes=0-3"})
        self.assertEqual(partial.status, 206)
        self.assertEqual(partial.headers["Content-Range"], "bytes 0-3/16")
        self.assertEqual(await partial.read(), b"RIFF")

        bad = await self.client.get(url, headers={"Range": "bytes=50-60"})
        self.assertEqual(bad.status, 416)

        missing = await self.client.get(f"/api/reviews/{self.second_id}/clip")
        self.assertEqual(missing.status, 404)

    async def test_classify_and_dismiss_validation(self):
        url = f"/api/reviews/{self.review_id}/classify"
        for payload in ({}, {"artist": "Only Artist"}, {"artist": "A", "title": "B", "duration_seconds": -1}):
            response = await self.client.post(url, json=payload)
            self.assertEqual(response.status, 400, payload)
        malformed = await self.client.post(
            url, data="not json", headers={"Content-Type": "application/json"}
        )
        self.assertEqual(malformed.status, 400)

        response = await self.client.post(
            url,
            json={
                "artist": "  Test Artist ",
                "title": "Test Song",
                "album": "Album",
                "duration_seconds": 200,
                "cover_url": "https://example.test/cover.jpg",
            },
        )
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["review"]["status"], "classified")
        self.assertEqual(data["track"]["artist"], "Test Artist")
        self.assertIn("shazam.com/search", data["track"]["shazam_url"])
        self.assertEqual(self.history.recent()[0]["title"], "Test Song")
        # Already resolved.
        self.assertEqual(
            (await self.client.post(url, json={"artist": "A", "title": "B"})).status,
            400,
        )

        dismiss_url = f"/api/reviews/{self.second_id}/dismiss"
        response = await self.client.post(dismiss_url)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["review"]["status"], "dismissed")
        self.assertEqual((await self.client.post("/api/reviews/999/dismiss")).status, 404)

    async def test_search_proxies_itunes_results(self):
        async def fake_search(request):
            return web.json_response(
                {
                    "resultCount": 1,
                    "results": [
                        {
                            "artistName": "Sade",
                            "trackName": "Love Is Stronger Than Pride",
                            "collectionName": "Stronger Than Pride",
                            "trackTimeMillis": 265000,
                            "artworkUrl100": "https://example.test/art/100x100bb.jpg",
                        }
                    ],
                }
            )

        fake_app = web.Application()
        fake_app.router.add_get("/search", fake_search)
        fake = TestServer(fake_app)
        await fake.start_server()
        self.addAsyncCleanup(fake.close)
        with patch("recognition_service.web.ITUNES_SEARCH_URL", str(fake.make_url("/search"))):
            response = await self.client.get("/api/reviews/search?q=sade")
        self.assertEqual(response.status, 200)
        results = (await response.json())["results"]
        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertEqual((result["artist"], result["title"]), ("Sade", "Love Is Stronger Than Pride"))
        self.assertEqual(result["duration_seconds"], 265)
        self.assertEqual(result["cover_url"], "https://example.test/art/600x600bb.jpg")
        self.assertIn("shazam.com/search", result["shazam_url"])
        short = await self.client.get("/api/reviews/search?q=s")
        self.assertEqual((await short.json())["results"], [])


if __name__ == "__main__":
    unittest.main()
