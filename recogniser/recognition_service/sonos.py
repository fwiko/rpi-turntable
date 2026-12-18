import logging
import threading
import time
from typing import Dict

log = logging.getLogger(__name__)


class SonosError(RuntimeError):
    """A Sonos operation could not be completed."""


class SonosDisabledError(SonosError):
    """Sonos output was not enabled in the configuration."""


class SonosRoomNotFound(SonosError):
    """The requested room is not a visible Sonos group coordinator."""


class SonosStateError(SonosError):
    """The speakers' current playback state does not allow this action."""


class SonosController:
    """Discover Sonos rooms and ask one to play the turntable stream.

    SoCo performs blocking SSDP discovery and UPnP calls. The web layer runs
    these methods in a worker thread so the recognition loop and dashboard
    remain responsive.
    """

    CACHE_SECONDS = 60.0

    def __init__(self, config):
        self.config = config
        self._lock = threading.Lock()
        self._devices: Dict[str, object] = {}
        self._discovered = False
        self._cache_at = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.config.sonos_enabled)

    def _discover_devices(self) -> Dict[str, object]:
        try:
            from soco import discover
        except ImportError as exc:
            raise SonosError("SoCo is not installed in this container") from exc

        timeout = max(1, min(int(self.config.sonos_discovery_timeout), 30))
        try:
            found = discover(timeout=timeout) or []
        except Exception as exc:
            log.warning("Sonos discovery failed: %s", exc)
            raise SonosError("Could not scan the local network for Sonos speakers") from exc

        devices: Dict[str, object] = {}
        for device in found:
            try:
                name = str(device.player_name).strip()
                if not name:
                    continue
                # Only coordinators can accept transport commands. For a
                # grouped set, that is the room Sonos is currently playing;
                # members of its group follow automatically.
                if not getattr(device, "is_coordinator", True):
                    continue
            except Exception as exc:
                log.debug("Ignoring Sonos device that could not be inspected: %s", exc)
                continue
            devices[name] = device

        return dict(sorted(devices.items(), key=lambda item: item[0].casefold()))

    def _get_devices(self, refresh: bool = False) -> Dict[str, object]:
        with self._lock:
            stale = (time.monotonic() - self._cache_at) >= self.CACHE_SECONDS
            if refresh or not self._discovered or stale:
                self._devices = self._discover_devices()
                self._discovered = True
                self._cache_at = time.monotonic()
                log.info(
                    "Sonos rooms detected: %s",
                    ", ".join(self._devices) if self._devices else "none",
                )
            return dict(self._devices)

    def status(self, refresh: bool = False) -> dict:
        result = {
            "enabled": self.enabled,
            "available": False,
            "rooms": [],
            "stream_url": self.config.sonos_stream_url,
            "error": None,
        }
        if not self.enabled:
            return result
        if not self.config.sonos_stream_url:
            result["error"] = "SONOS_STREAM_URL is not configured"
            return result
        try:
            devices = self._get_devices(refresh=refresh)
        except SonosError as exc:
            result["error"] = str(exc)
            return result
        rooms = []
        for name, device in devices.items():
            try:
                volume = int(device.volume)
            except Exception:
                volume = None
            state = "UNKNOWN"
            uri = ""
            try:
                transport = device.get_current_transport_info() or {}
                state = str(transport.get("current_transport_state") or "UNKNOWN").upper()
            except Exception as exc:
                log.debug("Could not read Sonos transport state for %s: %s", name, exc)
            try:
                media = device.get_current_media_info() or {}
                uri = str(media.get("uri") or "").strip()
            except Exception as exc:
                log.debug("Could not read Sonos media URI for %s: %s", name, exc)
            rooms.append(
                {
                    "name": name,
                    "volume": volume,
                    "state": state,
                    "playing_turntable": state in {"PLAYING", "TRANSITIONING"}
                    and uri == self.config.sonos_stream_url.strip(),
                }
            )
        result["rooms"] = rooms
        result["available"] = bool(devices)
        return result

    def _resolve(self, room: str):
        name = room.strip() if isinstance(room, str) else ""
        if not name:
            raise SonosRoomNotFound("Choose a Sonos room")

        devices = self._get_devices()
        device = devices.get(name)
        if device is None:
            # The cache may predate a rename or a newly added player.
            devices = self._get_devices(refresh=True)
            device = devices.get(name)
        if device is None:
            raise SonosRoomNotFound(f"Sonos room '{name}' was not found")
        return name, device

    def play(self, room: str) -> dict:
        if not self.enabled:
            raise SonosDisabledError("Sonos control is disabled")
        if not self.config.sonos_stream_url:
            raise SonosError("SONOS_STREAM_URL is not configured")

        name, device = self._resolve(room)
        try:
            # SoCo sends AVTransport.SetAVTransportURI with the supplied URI,
            # then AVTransport.Play. Sonos fetches the MP3 stream directly
            # from Icecast; no audio passes through this container.
            device.play_uri(self.config.sonos_stream_url, title="Turntable", start=True)
        except Exception as exc:
            log.warning("Sonos refused to play on %s: %s", name, exc)
            with self._lock:
                self._cache_at = 0.0
            raise SonosError(f"Sonos could not play on {name}: {exc}") from exc

        log.info("Asked Sonos room '%s' to play %s", name, self.config.sonos_stream_url)
        return {"ok": True, "room": name, "playing": True}

    def stop(self, room: str) -> dict:
        if not self.enabled:
            raise SonosDisabledError("Sonos control is disabled")

        name, device = self._resolve(room)
        try:
            device.stop()
        except Exception as exc:
            log.warning("Sonos refused to stop %s: %s", name, exc)
            with self._lock:
                self._cache_at = 0.0
            raise SonosError(f"Sonos could not stop {name}: {exc}") from exc

        log.info("Asked Sonos room '%s' to stop", name)
        return {"ok": True, "room": name, "playing": False}

    def stop_all(self) -> dict:
        """Stop every coordinator currently playing this turntable stream."""
        if not self.enabled:
            raise SonosDisabledError("Sonos control is disabled")

        active = [room["name"] for room in self.status()["rooms"] if room["playing_turntable"]]
        stopped = []
        error = None
        for name in active:
            try:
                self.stop(name)
                stopped.append(name)
            except SonosError as exc:
                error = str(exc)
                log.warning("Could not stop turntable playback on %s: %s", name, exc)
        result = {"ok": error is None, "stopped": stopped, "playing": False}
        if error:
            result["error"] = error
        return result

    def set_volume(self, room: str, volume: int) -> dict:
        if not self.enabled:
            raise SonosDisabledError("Sonos control is disabled")
        if isinstance(volume, bool) or not isinstance(volume, int) or not 0 <= volume <= 100:
            raise ValueError("volume must be an integer from 0 to 100")

        name, device = self._resolve(room)
        try:
            device.volume = volume
        except Exception as exc:
            log.warning("Sonos refused volume change on %s: %s", name, exc)
            with self._lock:
                self._cache_at = 0.0
            raise SonosError(f"Sonos could not change the volume on {name}: {exc}") from exc

        log.info("Set Sonos room '%s' volume to %d", name, volume)
        return {"ok": True, "room": name, "volume": volume}

    def align_volumes(self, reference_room: str) -> dict:
        """Match every turntable-playing room's volume to one playing reference room."""
        if not self.enabled:
            raise SonosDisabledError("Sonos control is disabled")

        reference = reference_room.strip() if isinstance(reference_room, str) else ""
        status = self.status()
        if status["error"]:
            raise SonosError(status["error"])
        rooms = status["rooms"]
        playing = [room for room in rooms if room["playing_turntable"] and room["volume"] is not None]
        names = [room["name"] for room in playing]
        if len(names) < 2:
            raise SonosStateError("Align volume is available when the turntable is playing on at least two Sonos rooms")
        target = next((room for room in playing if room["name"] == reference), None)
        if target is None:
            raise SonosStateError(f"Select a room that is playing the turntable as the volume reference: {', '.join(names)}")

        volume = int(target["volume"])
        changed = []
        for room in playing:
            if room["name"] == target["name"] or room["volume"] == volume:
                continue
            self.set_volume(room["name"], volume)
            changed.append(room["name"])

        log.info(
            "Aligned turntable volumes on %s to %s's volume (%d)",
            ", ".join(names),
            target["name"],
            volume,
        )
        return {
            "ok": True,
            "reference": target["name"],
            "volume": volume,
            "aligned": names,
            "changed": changed,
        }
