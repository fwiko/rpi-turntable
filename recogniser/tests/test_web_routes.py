import unittest

from aiohttp.test_utils import TestClient, TestServer

from recognition_service import Config, EventHub
from recognition_service.web import create_app


class FakeSonos:
    def __init__(self):
        self.calls = []
        self.refreshes = []

    def status(self, refresh=False):
        self.refreshes.append(refresh)
        return {
            "enabled": True,
            "available": True,
            "rooms": [{"name": "Bedroom", "volume": 40, "state": "PLAYING", "playing_turntable": True}],
            "stream_url": "x-rincon-mp3radio://http://example.test/live.mp3",
            "error": None,
        }

    def play(self, room):
        self.calls.append(("play", room))
        return {"ok": True, "room": room, "playing": True}

    def stop(self, room):
        self.calls.append(("stop", room))
        return {"ok": True, "room": room, "playing": False}

    def stop_all(self):
        self.calls.append(("stop_all",))
        return {"ok": True, "stopped": ["Bedroom"], "playing": False}

    def set_volume(self, room, volume):
        self.calls.append(("volume", room, volume))
        return {"ok": True, "room": room, "volume": volume}

    def align_volumes(self, room):
        self.calls.append(("align", room))
        return {"ok": True, "reference": room, "volume": 40, "aligned": ["Bedroom", "Office"], "changed": ["Office"]}


class FakeGain:
    def __init__(self):
        self.calls = []

    async def status(self):
        return {"gain_db": 3.0, "linear": 1.413, "min_db": 0.0, "max_db": 24.0}

    async def set_gain_db(self, gain_db):
        if isinstance(gain_db, bool) or not isinstance(gain_db, (int, float)) or not 0 <= gain_db <= 24:
            raise ValueError("gain_db must be a number")
        self.calls.append(gain_db)
        return {"gain_db": float(gain_db), "linear": 1.413, "min_db": 0.0, "max_db": 24.0}


class WebRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sonos = FakeSonos()
        self.gain = FakeGain()
        app = create_app(Config(), service=None, history=None, events=EventHub(), sonos=self.sonos, gain=self.gain)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_dashboard_and_assets_are_not_heuristically_cached(self):
        index = await self.client.get("/")
        self.assertEqual(index.status, 200)
        self.assertEqual(index.headers["Cache-Control"], "no-cache, must-revalidate")
        self.assertEqual(index.headers["X-Content-Type-Options"], "nosniff")
        text = await index.text()
        self.assertIn('id="sonos-align"', text)
        script = await self.client.get("/static/dashboard.js")
        self.assertEqual(script.headers["Cache-Control"], "no-cache, must-revalidate")
        js = await script.text()
        self.assertIn('action === "align" ? "align-volume"', js)

    async def test_sonos_status_and_play_routes(self):
        response = await self.client.get("/api/sonos?refresh=1")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual((await response.json())["rooms"][0]["playing_turntable"], True)
        self.assertEqual(self.sonos.refreshes, [True])

        response = await self.client.post("/api/sonos/play", json={"room": "  Living Room  "})
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"ok": True, "room": "Living Room", "playing": True})
        self.assertEqual(self.sonos.calls[-1], ("play", "Living Room"))

        for payload in ({}, {"room": ""}, {"room": 42}, {"room": "x" * 129}):
            response = await self.client.post("/api/sonos/play", json=payload)
            self.assertEqual(response.status, 400)
        malformed = await self.client.post("/api/sonos/play", data="not json", headers={"Content-Type": "application/json"})
        self.assertEqual(malformed.status, 400)

    async def test_stop_supports_all_and_single_room(self):
        response = await self.client.post("/api/sonos/stop", json={"all": True})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["stopped"], ["Bedroom"])
        self.assertEqual(self.sonos.calls[-1], ("stop_all",))
        response = await self.client.post("/api/sonos/stop", json={"room": "Bedroom"})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.sonos.calls[-1], ("stop", "Bedroom"))
        self.assertEqual((await self.client.post("/api/sonos/stop", json={})).status, 400)

    async def test_volume_and_align_routes(self):
        response = await self.client.post("/api/sonos/volume", json={"room": "Bedroom", "volume": 47})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["volume"], 47)
        self.assertEqual(self.sonos.calls[-1], ("volume", "Bedroom", 47))
        for volume in (101, -1, 12.5, True, "loud", None):
            response = await self.client.post("/api/sonos/volume", json={"room": "Bedroom", "volume": volume})
            self.assertEqual(response.status, 400, volume)

        for path in ("/api/sonos/align-volume", "/api/sonos/align"):
            response = await self.client.post(path, json={"room": "Bedroom"})
            self.assertEqual(response.status, 200, path)
            data = await response.json()
            self.assertEqual(data["reference"], "Bedroom")
            self.assertEqual(data["changed"], ["Office"])
            self.assertEqual(self.sonos.calls[-1], ("align", "Bedroom"))
        self.assertEqual((await self.client.post("/api/sonos/align-volume", json={})).status, 400)

    async def test_gain_routes(self):
        response = await self.client.get("/api/gain")
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["gain_db"], 3.0)
        response = await self.client.post("/api/gain", json={"gain_db": 12})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual((await response.json())["gain_db"], 12.0)
        self.assertEqual(self.gain.calls, [12])
        self.assertEqual((await self.client.post("/api/gain", json={})).status, 400)
        self.assertEqual((await self.client.post("/api/gain", json={"gain_db": 99})).status, 400)


if __name__ == "__main__":
    unittest.main()
