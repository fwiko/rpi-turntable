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
    SonosStateError,
)


STREAM = "x-rincon-mp3radio://http://192.168.1.164:8000/live.mp3"


class FakeDevice:
    def __init__(self, name, coordinator=True):
        self.player_name = name
        self.is_coordinator = coordinator
        self._volume = 25
        self.refuse_volume = False
        self.state = "STOPPED"
        self.media_uri = ""
        self.calls = []

    @property
    def volume(self):
        return self._volume

    @volume.setter
    def volume(self, value):
        if self.refuse_volume:
            raise OSError("speaker unplugged")
        self._volume = value

    def play_uri(self, uri, **kwargs):
        self.calls.append(("play_uri", uri, kwargs))

    def stop(self):
        self.calls.append(("stop",))
        self.state = "STOPPED"

    def get_current_transport_info(self):
        return {"current_transport_state": self.state}

    def get_current_media_info(self):
        return {"uri": self.media_uri}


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
        self.assertEqual(
            status["rooms"],
            [
                {"name": "Bedroom", "volume": 25, "state": "STOPPED", "playing_turntable": False},
                {"name": "Living Room", "volume": 25, "state": "STOPPED", "playing_turntable": False},
            ],
        )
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

    def test_status_tracks_which_rooms_are_playing_the_turntable(self):
        bedroom = FakeDevice("Bedroom")
        bedroom.state, bedroom.media_uri = "TRANSITIONING", STREAM
        living = FakeDevice("Living Room")
        living.state, living.media_uri = "PLAYING", STREAM
        radio = FakeDevice("Kitchen")
        radio.state, radio.media_uri = "PLAYING", "x-rincon-mp3radio://http://example.test/other.mp3"
        self.discover.return_value = [bedroom, living, radio]

        rooms = {room["name"]: room for room in self.controller.status()["rooms"]}
        self.assertTrue(rooms["Bedroom"]["playing_turntable"])
        self.assertEqual(rooms["Bedroom"]["state"], "TRANSITIONING")
        self.assertTrue(rooms["Living Room"]["playing_turntable"])
        self.assertFalse(rooms["Kitchen"]["playing_turntable"])
        self.assertEqual(rooms["Kitchen"]["state"], "PLAYING")

        living.state = "STOPPED"
        rooms = {room["name"]: room for room in self.controller.status()["rooms"]}
        self.assertFalse(rooms["Living Room"]["playing_turntable"])
        self.discover.assert_called_once()

    def test_stop_all_stops_only_turntable_playback_rooms(self):
        bedroom = FakeDevice("Bedroom")
        bedroom.state, bedroom.media_uri = "PLAYING", STREAM
        living = FakeDevice("Living Room")
        living.state, living.media_uri = "PLAYING", "x-rincon-mp3radio://http://example.test/radio.mp3"
        kitchen = FakeDevice("Kitchen")
        kitchen.state, kitchen.media_uri = "PLAYING", STREAM
        self.discover.return_value = [bedroom, kitchen, living]

        result = self.controller.stop_all()
        self.assertEqual(result, {"ok": True, "stopped": ["Bedroom", "Kitchen"], "playing": False})
        self.assertEqual(bedroom.calls, [("stop",)])
        self.assertEqual(kitchen.calls, [("stop",)])
        self.assertEqual(living.calls, [])
        self.assertEqual(living.state, "PLAYING")

    def test_stop_all_is_idempotent_when_nothing_is_playing(self):
        bedroom = FakeDevice("Bedroom")
        bedroom.media_uri = STREAM
        self.discover.return_value = [bedroom]
        self.assertEqual(self.controller.stop_all(), {"ok": True, "stopped": [], "playing": False})
        self.assertEqual(bedroom.calls, [])

    def test_align_volumes_matches_only_other_turntable_playing_rooms(self):
        bedroom = FakeDevice("Bedroom")
        bedroom.state, bedroom.media_uri, bedroom._volume = "PLAYING", STREAM, 30
        living = FakeDevice("Living Room")
        living.state, living.media_uri, living._volume = "PLAYING", STREAM, 70
        kitchen = FakeDevice("Kitchen")
        kitchen.state, kitchen.media_uri, kitchen._volume = "PLAYING", "x-rincon-mp3radio://http://example.test/radio.mp3", 15
        office = FakeDevice("Office")
        office.state, office.media_uri, office._volume = "STOPPED", STREAM, 60
        self.discover.return_value = [office, living, kitchen, bedroom]

        result = self.controller.align_volumes("Bedroom")
        self.assertEqual(
            result,
            {
                "ok": True,
                "reference": "Bedroom",
                "volume": 30,
                "aligned": ["Bedroom", "Living Room"],
                "changed": ["Living Room"],
            },
        )
        self.assertEqual((bedroom.volume, living.volume, kitchen.volume, office.volume), (30, 30, 15, 60))

    def test_align_volumes_reports_when_already_aligned(self):
        bedroom = FakeDevice("Bedroom")
        bedroom.state, bedroom.media_uri, bedroom._volume = "PLAYING", STREAM, 42
        living = FakeDevice("Living Room")
        living.state, living.media_uri, living._volume = "PLAYING", STREAM, 42
        self.discover.return_value = [bedroom, living]
        result = self.controller.align_volumes("Bedroom")
        self.assertEqual(result["changed"], [])
        self.assertEqual(result["volume"], 42)
        self.assertEqual(result["aligned"], ["Bedroom", "Living Room"])

    def test_align_volumes_requires_at_least_two_playing_rooms(self):
        bedroom = FakeDevice("Bedroom")
        bedroom.state, bedroom.media_uri = "PLAYING", STREAM
        self.discover.return_value = [bedroom]
        with self.assertRaisesRegex(SonosStateError, "at least two Sonos rooms"):
            self.controller.align_volumes("Bedroom")

    def test_align_volumes_requires_a_playing_reference_room(self):
        bedroom = FakeDevice("Bedroom")
        bedroom.state, bedroom.media_uri = "PLAYING", STREAM
        living = FakeDevice("Living Room")
        living.state, living.media_uri = "PLAYING", STREAM
        kitchen = FakeDevice("Kitchen")
        kitchen.state, kitchen.media_uri = "PLAYING", "x-rincon-mp3radio://http://example.test/radio.mp3"
        self.discover.return_value = [bedroom, living, kitchen]
        with self.assertRaisesRegex(SonosStateError, "Select a room that is playing the turntable"):
            self.controller.align_volumes("Kitchen")
        self.assertEqual((bedroom.volume, living.volume), (25, 25))

    def test_set_volume_validates_range_and_updates_soco_device(self):
        bedroom = FakeDevice("Bedroom")
        self.discover.return_value = [bedroom]
        self.assertEqual(
            self.controller.set_volume("Bedroom", 47),
            {"ok": True, "room": "Bedroom", "volume": 47},
        )
        self.assertEqual(bedroom.volume, 47)
        self.assertEqual(
            self.controller.status()["rooms"],
            [{"name": "Bedroom", "volume": 47, "state": "STOPPED", "playing_turntable": False}],
        )
        for invalid in (-1, 101, 12.5, True, "20"):
            with self.assertRaises(ValueError):
                self.controller.set_volume("Bedroom", invalid)

    def test_set_volume_errors_become_controller_errors(self):
        bedroom = FakeDevice("Bedroom")
        bedroom.refuse_volume = True
        self.discover.return_value = [bedroom]
        with self.assertRaisesRegex(SonosError, "could not change the volume on Bedroom"):
            self.controller.set_volume("Bedroom", 10)


if __name__ == "__main__":
    unittest.main()
