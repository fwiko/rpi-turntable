import sys
import types
import unittest
from unittest.mock import Mock, patch

from recognition_service import Config
from recognition_service.sonos import (
    SonosController,
    SonosDisabledError,
    SonosError,
    SonosRoomNotFound,
)


STREAM = "x-rincon-mp3radio://http://192.168.1.164:8000/live.mp3"


class FakeDevice:
    def __init__(self, name, coordinator=True):
        self.player_name = name
        self.is_coordinator = coordinator
        self.calls = []

    def play_uri(self, uri, **kwargs):
        self.calls.append(("play_uri", uri, kwargs))

    def stop(self):
        self.calls.append(("stop",))


class SonosControllerTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(
            sonos_enabled=True,
            sonos_stream_url=STREAM,
            sonos_discovery_timeout=3,
        )
        self.controller = SonosController(self.config)
        self.discover = Mock()
        self.soco = types.ModuleType("soco")
        self.soco.discover = self.discover
        self.modules = patch.dict(sys.modules, {"soco": self.soco})
        self.modules.start()
        self.addCleanup(self.modules.stop)

    def test_disabled_controller_does_not_discover(self):
        config = Config(sonos_enabled=False, sonos_stream_url="")
        controller = SonosController(config)
        self.assertEqual(
            controller.status(),
            {
                "enabled": False,
                "available": False,
                "rooms": [],
                "stream_url": config.sonos_stream_url,
                "error": None,
            },
        )
        with self.assertRaises(SonosDisabledError):
            controller.play("Living Room")
        self.discover.assert_not_called()

    def test_status_lists_sorted_coordinator_rooms(self):
        self.discover.return_value = [
            FakeDevice("Living Room"),
            FakeDevice("Dining Room", coordinator=False),
            FakeDevice("Bedroom"),
            FakeDevice(""),
        ]
        status = self.controller.status()
        self.assertTrue(status["enabled"])
        self.assertTrue(status["available"])
        self.assertEqual(status["rooms"], [{"name": "Bedroom"}, {"name": "Living Room"}])
        self.assertIsNone(status["error"])
        self.discover.assert_called_once_with(timeout=3)

    def test_play_sends_radio_uri_then_play_via_soco(self):
        living = FakeDevice("Living Room")
        self.discover.return_value = [living]
        self.controller.status()
        result = self.controller.play("Living Room")
        self.assertEqual(result, {"ok": True, "room": "Living Room", "playing": True})
        self.assertEqual(
            living.calls,
            [("play_uri", STREAM, {"title": "Turntable", "start": True})],
        )
        # The recent discovery cache is reused for the button press.
        self.discover.assert_called_once()

    def test_unknown_room_refreshes_once_then_fails(self):
        self.discover.side_effect = [
            [FakeDevice("Bedroom")],
            [FakeDevice("Living Room")],
            [FakeDevice("Living Room")],
        ]
        self.controller.status()
        result = self.controller.play("Living Room")
        self.assertEqual(result["room"], "Living Room")
        self.assertEqual(self.discover.call_count, 2)

        with self.assertRaises(SonosRoomNotFound):
            self.controller.play("Kitchen")
        self.assertEqual(self.discover.call_count, 3)

    def test_missing_stream_url_is_reported_without_discovery(self):
        config = Config(sonos_enabled=True, sonos_stream_url="")
        controller = SonosController(config)
        self.assertEqual(controller.status()["error"], "SONOS_STREAM_URL is not configured")
        with self.assertRaises(SonosError):
            controller.play("Living Room")
        self.discover.assert_not_called()

    def test_discovery_failure_is_reported_without_crashing(self):
        self.discover.side_effect = OSError("network unreachable")
        status = self.controller.status()
        self.assertFalse(status["available"])
        self.assertEqual(status["rooms"], [])
        self.assertEqual(status["error"], "Could not scan the local network for Sonos speakers")

    def test_play_and_stop_errors_become_controller_errors(self):
        bedroom = FakeDevice("Bedroom")
        bedroom.play_uri = Mock(side_effect=OSError("speaker asleep"))
        bedroom.stop = Mock(side_effect=OSError("speaker asleep"))
        self.discover.return_value = [bedroom]
        with self.assertRaisesRegex(SonosError, "Sonos could not play on Bedroom"):
            self.controller.play("Bedroom")
        with self.assertRaisesRegex(SonosError, "Sonos could not stop Bedroom"):
            self.controller.stop("Bedroom")

    def test_stop_uses_selected_room(self):
        bedroom = FakeDevice("Bedroom")
        self.discover.return_value = [bedroom]
        self.assertEqual(self.controller.stop("Bedroom"), {"ok": True, "room": "Bedroom", "playing": False})
        self.assertEqual(bedroom.calls, [("stop",)])


if __name__ == "__main__":
    unittest.main()
