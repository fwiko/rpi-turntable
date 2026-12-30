# Turntable Track Recognition — README

A system that streams audio from a turntable to an Icecast server, segments the stream into short snippets, recognises music from those snippets, updates Icecast metadata with the current track, and optionally scrobbles tracks to Last.fm. It can also play the live stream directly on a Sonos room from the dashboard.

This repository contains the following:
- Stream input: [stream/stream.liq](stream/stream.liq) used by the Liquidsoap container.
- Segmenter: [segmenter/Dockerfile](segmenter/Dockerfile) that uses ffmpeg to segment the Icecast stream into snippets and writes them to the shared `/audio` volume.
- Recogniser service: Dockerised Python service in [recogniser/](recogniser) that monitors `/audio`, recognises tracks, updates Icecast and scrobbles to Last.fm. It now also runs a local FFT fallback that detects song changes, matches previously confirmed recordings, and queues unrecognised or suspect clips for manual review on `/review`.
- Optional speaker output: an opt-in **Speaker output** card on the dashboard uses the **Sonos** provider via [Python SoCo](https://github.com/SoCo/SoCo) to discover rooms and send the selected coordinator `SetAVTransportURI` followed by `Play`.
- Orchestration: [docker-compose.yml](docker-compose.yml)

Quick start
-----------
1. Copy [.env.example](.env.example) -> `.env` and fill in your Last.fm credentials (if you want to use scrobbling).
    * The [get_lastfm_session_token.py](recogniser/recognition_service/helpers/get_lastfm_session_token.py) script can be used to generate a Last.fm session key.
    * Change the Icecast passwords if the Pi is reachable beyond your LAN.
    * Optionally set `SONOS_ENABLED=true` and `SONOS_STREAM_URL` for direct Sonos control; see [Sonos direct output](#sonos-direct-output-optional).
2. Build and run the system: `docker compose up --build -d` (see [docker-compose.yml](docker-compose.yml).)
3. Open the dashboard at `http://<pi-address>:8081`.

Dashboard
---------
The recogniser serves a web dashboard on port **8081**:

- **Now playing:** cover art, album, progress towards the Last.fm scrobble point, and a live input-level meter showing the silence threshold. Fresh levels and the “Listening for a track” state are pushed to the dashboard as soon as a snippet is analysed, without waiting for the Shazam lookup to finish. There is deliberately no track-elapsed timer: Shazam identifies a record only after playback has started and does not report the playback offset, so a timer from recognition time would be misleading.
- **Listen live:** plays audio in the browser through the dashboard’s `live.mp3` route. When sharing the dashboard through Tailscale, forwarding the dashboard port (8081) also carries the audio.
- **Speaker output (optional):** when Sonos control is enabled and speakers are detected, a room selector, **room volume slider**, and **Play** / **Stop** buttons appear in a card tagged with the **Sonos** provider. The UI name is provider-neutral, but Sonos is currently the only implemented provider. See [Sonos direct output](#sonos-direct-output-optional).
- **Turntable input gain:** a software preamplifier slider boosts or attenuates the turntable signal before it is encoded into the stream. It affects both the browser and Sonos. See [Turntable input amplification](#turntable-input-amplification).
- **Stats:** tracks, listening time and scrobbles over the last 24h, a tracks-per-hour chart and top artists for the last 7 days.
- **Review clips:** a link in the header opens `/review`, the manual classification page for clips that Shazam could not identify (or that the local FFT check thinks Shazam misidentified). The badge shows how many clips are waiting. Confirming adjacent clips for the same track merges them into one play entry.
- **FFT data:** `/fft` (linked from the review page) shows the stored FFT fingerprints and local references. Each fingerprint can be previewed as a spectrogram of the extracted 16 log-frequency bands, with a low-quality 32 kbps mono MP3 preview when an associated review clip is still retained. Individual fingerprints, references and review clips can be deleted, or old fingerprints pruned by age.
- **Recently played:** the play history, kept in SQLite on the `data` volume so it survives restarts.

It updates live over Server-Sent Events. The JSON API is available too: `/api/status`, `/api/history?limit=N`, `/api/stats`, `/api/config`, `/api/gain`, `/api/events` (SSE), `/api/reviews`, `/api/reviews/search`, `/api/reviews/<id>/clip`, `/api/reviews/<id>/preview.mp3`, `/api/reviews/<id>/classify`, `/api/reviews/<id>/dismiss`, `/api/fft`, `/api/fft/fingerprints/<id>`, `/api/fft/references/<id>`, `/api/fft/prune`, `/api/sonos`, `/api/sonos/play`, `/api/sonos/stop`, `/api/sonos/volume`, `/api/sonos/align-volume` and `/healthz`.

Dashboard HTML and static assets are served with `Cache-Control: no-cache, must-revalidate`, so a normal refresh picks up a newly deployed UI instead of reusing a stale cached copy; API responses use `no-store`. `/api/sonos/align` is kept as a short compatibility alias for `/api/sonos/align-volume`, so cached clients from the original button release also work.

The raw-snippet browser on port 8080 is now opt-in: `docker compose --profile debug up -d`.

Local FFT fallback and review clips
----------------------------------

Each 12-second audio snippet goes through the pipeline **song play → Shazam check → local FFT check → loop**. The local check is pure numpy and needs no network:

- **Band fingerprint:** 16 log-spaced FFT band energies per frame (stored compressed in SQLite for every snippet, and kept even after audio clips rotate out). Comparing consecutive snippets' 1-second edges, dynamic profiles and internal jumps detects a change between songs.
- **Landmark hashes:** stable spectral peaks paired in time, stored with a fingerprint when it is linked to a reference or review item. Matching uses a time-offset histogram, so the same passage on another play (even with different gain/turntable noise) matches while another song does not.
- **Shazam first:** Shazam's result wins when present. If Shazam fails, a confident match against the local reference library identifies the track instead (and a very strong local match overrules a contradictory Shazam ID).
- **Unrecognised songs:** after `FFT_REVIEW_AFTER_MISSES` consecutive misses the snippet is saved as a pending review clip. If the spectrum changes while a recognised track is still being reported, a **Check match** review item is queued without interrupting playback. When a later Shazam/local ID arrives, the pending review is marked superseded automatically.
- **Review page:** open **Review clips** (`/review`) from the dashboard header. Play the stored WAV sample, search the iTunes catalogue for the song (no API key; proxied by the server), or type artist/title/album/duration manually, then confirm. Confirming inserts the play into history with the same metadata fields as a Shazam result, adds the review's fingerprints to the local reference library, and makes future plays recognisable locally. You can also ignore a clip.
- **Retention & cleanup:** only the newest `REVIEW_CLIP_LIMIT` (default 10) audio samples are kept under the `data` volume (`/data/reference_clips`). FFT fingerprints and hash data remain in SQLite, and older review items can still be classified from the page. Use `/fft` to preview/delete individual fingerprints or references, prune FFT data by age, or remove review clips. `RECOGNITION_TIMEOUT_SECONDS` defaults to 8 seconds so a stalled Shazam lookup finishes inside the 12-second snippet cadence; if the loop still misses snippets, the FFT boundary check re-baselines instead of treating the gap as a song change. Threshold settings are documented in [.env.example](.env.example).

Sonos direct output (optional)
------------------------------

The turntable stream is always available from Icecast on port 8000. By default nothing is pushed to Sonos and the Sonos controls are disabled. To enable the dashboard feature, set these in `.env` (`.env.example` shows the same keys):

```dotenv
SONOS_ENABLED=true
# Must be reachable from the Sonos speakers themselves. Replace with your Pi's LAN IP.
SONOS_STREAM_URL=x-rincon-mp3radio://http://192.168.1.164:8000/live.mp3
SONOS_DISCOVERY_TIMEOUT=3
```

Then rebuild/recreate the recogniser so the Python dependency (`soco==0.33.0`) and environment are installed:

```bash
docker compose up -d --build music-recogniser
```

How it works:

- On load the backend uses `soco.discover()` over SSDP to detect Sonos players on the LAN; the dashboard asks it to rediscover every 30 seconds. Only group coordinators are returned as rooms. Each room carries its current `volume`, transport `state` (for example `PLAYING`, `STOPPED` or `TRANSITIONING`) and a boolean `playing_turntable`. If the feature is disabled or no rooms are detected, the card stays hidden.
- The dashboard **tracks the actual Sonos state**, rather than remembering only which button was last clicked. It polls `/api/sonos` every 2 seconds, reading each room's transport state and current media URI through SoCo. A room is marked `playing_turntable` only when its URI matches `SONOS_STREAM_URL` and its state is `PLAYING` or `TRANSITIONING`; unrelated radio or music does not count. The status pill, room option label, auto-selected room and enabled state of **Stop Sonos** all follow this live data. Refresh the page or start playback from the Sonos app/another client and the dashboard still follows where the turntable is actually playing. The room volume slider also follows external Sonos volume changes.
- Choose a room and press **Play**. The browser sends `POST /api/sonos/play` with `{"room":"Living Room"}`. The recogniser finds that discovered room and calls SoCo's `play_uri(..., title="Turntable", start=True)`, which sends `AVTransport.SetAVTransportURI` with the configured `x-rincon-mp3radio://` URI followed by `AVTransport.Play`.
- Sonos then fetches the MP3 stream from Icecast directly. The audio does not flow through the browser or through the recogniser process.
- **Stop Sonos** sends `POST /api/sonos/stop` with `{"all":true}`. The backend finds every room currently reporting turntable playback and calls SoCo's `stop()` on each, returning the stopped room names in `stopped`. Nothing else playing on Sonos is touched.
- The **Volume** slider is independent of the turntable preamplifier. Releasing it sends `POST /api/sonos/volume` with `{"room":"Living Room","volume":35}`. The backend calls SoCo to set that coordinator's own speaker volume; it does not alter the Icecast stream or the browser player. In a grouped set each member keeps its own volume, just as in the Sonos app.
- **Align volume** appears when the turntable is playing on **at least two Sonos rooms**. Choose the room whose volume you want to use as the reference in the Room dropdown, then press **Align volume**. `POST /api/sonos/align-volume` with `{"room":"Living Room"}` makes the backend re-read live playback, copy that playing reference room's current volume to every other room playing the turntable through SoCo, and return `aligned`, `changed`, `reference` and `volume`. It ignores stopped rooms and rooms playing other Sonos sources. If the selected room is not currently playing the turntable the button is disabled; if all playing rooms already match, the request succeeds with an empty `changed` list.
- To play on several speakers, group them in the Sonos app first. Sonos exposes the group's coordinator as the room; sending Play to it plays every member. Rooms can be grouped or ungrouped while playback continues. This feature does not change Sonos groups itself.

The recogniser service uses `network_mode: host` so SoCo's SSDP multicast discovery works on Linux. In the previous bridge network the container received no SSDP replies. Its Icecast connection uses the host-local address `http://127.0.0.1:8000` through `ICECAST_URL`; the dashboard still listens directly on host port 8081. This also means the dashboard and its Sonos control endpoints have **no authentication** and are reachable by anyone who can reach port 8081 on the LAN/Tailnet. Disable the feature with `SONOS_ENABLED=false` (the default) when it is not wanted.

`SONOS_STREAM_URL` is intentionally separate from `PUBLIC_STREAM_URL`: the former is embedded in Sonos's UPnP command and must use a LAN address the speakers can reach, whereas the latter is only for the browser's "Listen live" button. If the Pi's LAN IP changes, update `SONOS_STREAM_URL` and recreate the recogniser.

You can also control Sonos through the API directly:

```bash
curl -sS http://127.0.0.1:8081/api/sonos
curl -sS -X POST http://127.0.0.1:8081/api/sonos/play \
  -H 'Content-Type: application/json' -d '{"room":"Living Room"}'
curl -sS -X POST http://127.0.0.1:8081/api/sonos/stop \
  -H 'Content-Type: application/json' -d '{"all":true}'
# Or stop one explicit room:
# curl -sS -X POST http://127.0.0.1:8081/api/sonos/stop \
#   -H 'Content-Type: application/json' -d '{"room":"Living Room"}'
curl -sS -X POST http://127.0.0.1:8081/api/sonos/volume \
  -H 'Content-Type: application/json' -d '{"room":"Living Room","volume":35}'
# Match other rooms playing the turntable to Living Room's current volume:
curl -sS -X POST http://127.0.0.1:8081/api/sonos/align-volume \
  -H 'Content-Type: application/json' -d '{"room":"Living Room"}'
```

The Sonos controls are independent of AirConnect: the turntable goes directly from Icecast to Sonos through SoCo and does not use an AirPlay bridge.

Turntable input amplification
-----------------------------

The **Turntable input gain** card controls a software preamplifier inside Liquidsoap, *before* the MP3 encoder and Icecast output. Raising it makes quiet records louder for every consumer of the stream: the dashboard's **Listen live**, Sonos direct playback, and any Sonos radio station you previously saved for `http://<pi>:8000/live.mp3`. It is not a browser-only volume control.

- Liquidsoap runs `amplify(gain, stream)` on the turntable input. Its initial linear factor comes from `INPUT_GAIN` in `.env` (`1.0` = 0 dB/unity, `2.0` ≈ +6 dB, `4.0` ≈ +12 dB). The compose default is `1.0`.
- The dashboard requests `GET /api/gain` on load. Moving the slider previews the value; releasing it sends `POST /api/gain` with JSON such as `{"gain_db": 6}`. The backend converts dB to a linear factor (`10 ** (dB / 20)`) and sets Liquidsoap's `input_gain` interactive variable over its local control socket. The slider accepts 0–24 dB.
- The backend reads the actual value back from Liquidsoap. If the control socket is unavailable, the optional gain card stays hidden and the rest of the dashboard continues to work.
- Liquidsoap persists the chosen value in `interactive.json` on the new `source_state` Docker volume mounted at `/state`. The slider value therefore survives source-stream and Pi restarts; `INPUT_GAIN` is the initial value when no saved setting exists yet. To return to unity simply move the slider to **0 dB**.
- The recogniser's decoded snippets are also checked for peak sample level. `/api/status` includes `peak` and a `clipping` flag, and when a decoded sample is within about 0.2 dB of PCM16 full scale the input meter turns red and the gain card displays **“Signal is hitting full scale”**. This is a headroom warning: decoded MP3 peaks can already be near full scale before boosting, and only a listening check can confirm audible distortion. Lower the slider or the source level when the warning appears alongside harsh sound.
- Silence detection compensates for the live preamp. The recogniser reads Liquidsoap's current gain multiplier, divides the observed RMS by it, and compares that pre-gain level with `SILENCE_RMS_THRESHOLD`. Raising gain therefore does not lift amplified surface noise above the silence threshold and leave a stale “Now playing” track stuck on screen. `/api/status` reports `input_gain_linear`, and `silence_threshold` is the effective threshold in post-gain meter units so the marker moves with the gain slider.
- The control socket is Liquidsoap's telnet-style server inside `source-stream`. Compose publishes it only as `127.0.0.1:${INPUT_GAIN_CONTROL_PORT:-12345}:1234`, so it is reachable only from the Docker host (where the host-networked recogniser runs), not from the LAN. Change `INPUT_GAIN_CONTROL_PORT` in `.env` if 12345 is already used on the host.
- Software gain cannot repair a signal that is already clipping at the USB interface. Start with a few dB at a time and listen for distortion; if loud passages sound harsh, lower the gain or the turntable/interface input level. The amplification also raises the signal the recogniser and segmenter see.

```bash
# Read the current preamplifier state
curl -sS http://127.0.0.1:8081/api/gain
# Set +6 dB of software gain (the slider also accepts whole dB values 0–24)
curl -sS -X POST http://127.0.0.1:8081/api/gain \
  -H 'Content-Type: application/json' -d '{"gain_db":6}'
```

Rebuild instructions: a fresh checkout uses `docker compose up -d --build`. An existing installation upgrading to this feature should rebuild **both** affected services so the new Liquidsoap script and Python backend are in place:

```bash
docker compose up -d --build source-stream music-recogniser
```

System overview
-----------------------
1. Liquidsoap (see [stream/stream.liq](stream/stream.liq)) publish ADC input to the Icecast container.
2. The segmenter (see [segmenter/Dockerfile](segmenter/Dockerfile)) runs ffmpeg to save 12s audio snippets in the shared `/audio` volume.
3. The recogniser service (see [recogniser/Dockerfile](recogniser/Dockerfile) and [recogniser/recogniser.py](recogniser/recogniser.py)) monitors the `/audio` directory and processes eligible snippets:
   - Music recognition using Shazam via [`music_recogniser.MusicRecogniser`](recogniser/recognition_service/music_recogniser.py)
   - Icecast metadata updates via [`icecast.Icecast`](recogniser/recognition_service/icecast.py)
   - Last.fm integration via [`lastfm.LastFm`](recogniser/recognition_service/lastfm.py)
   - Main service loop: [`recognition_service.RecognitionService`](recogniser/recognition_service/recognition_service.py)
   - Optional Sonos discovery and playback via [`sonos.SonosController`](recogniser/recognition_service/sonos.py) and the API routes in [`web.py`](recogniser/recognition_service/web.py)
   - Live Liquidsoap preamplifier control via [`gain.InputGainController`](recogniser/recognition_service/gain.py)
4. Optional: pressing **Play** in the Sonos-tagged speaker output card asks the selected Sonos coordinator to pull the Icecast MP3 stream directly as a live radio source.

### Example Output (Recogniser)
```
Now playing: Joy Crookes - Wild Jasmine
Scrobbled: Joy Crookes - Wild Jasmine
Now playing: Joy Crookes - Skin
Scrobbled: Joy Crookes - Skin
Now playing: Joy Crookes - Power
Scrobbled: Joy Crookes - Power
```

### Hardware
- Raspberry Pi 5
- Behringer U-PHONE UFO202
- Audiotechncia AT-LP60X


Configuration
-------------
Configuration values live in [`config.Config`](recogniser/recognition_service/config.py). Set them in `.env` (see [.env.example](.env.example)):

| Variable | Default | Purpose |
|---|---|---|
| `LASTFM_API_KEY`, `LASTFM_API_SECRET`, `LASTFM_SESSION_KEY` | — | Last.fm scrobbling. It is disabled if any of them is missing. |
| `ICECAST_SOURCE_PASSWORD` / `ICECAST_ADMIN_PASSWORD` | `hackme` / `admin` | Icecast credentials, shared by all services. |
| `ALSA_DEVICE` | `plughw:0,0` | Capture device for Liquidsoap (`arecord -l`). |
| `PUBLIC_STREAM_URL` | blank | Leave blank to use the dashboard’s own stream, or set a browser-accessible URL to override it. |
| `INPUT_GAIN` | `1.0` | Initial linear software preamplifier for Liquidsoap before encoding: `1.0` = 0 dB, `2.0` ≈ +6 dB, `4.0` ≈ +12 dB. Once changed in the dashboard the saved `source_state` value takes precedence. |
| `INPUT_GAIN_CONTROL_PORT` | `12345` | Host-loopback port mapped to Liquidsoap's control socket on internal port 1234. Change only if the host port conflicts (the recogniser reads this too). |
| `SONOS_ENABLED` | `false` | Opt in to the dashboard's Sonos room selector, Play/Stop controls and SoCo discovery. |
| `SONOS_STREAM_URL` | blank | URI sent to the selected Sonos coordinator. When enabled, set it to `x-rincon-mp3radio://http://<pi-lan-ip>:8000/live.mp3`, as in `.env.example`. |
| `SONOS_DISCOVERY_TIMEOUT` | `3` | Seconds allowed for SoCo SSDP discovery (clamped to 1–30 in the controller). |
| `SILENCE_RMS_THRESHOLD` | `500` | Pre-gain RMS below which a snippet counts as silence. Observed stream RMS is divided by the current software gain before comparison, so changing input gain does not break silence detection. The dashboard's level meter helps you tune it. |
| `DEBOUNCE_REQUIRED` | `2` | Number of matching recognitions in a row needed before a track is accepted. |
| `RECOGNITION_TIMEOUT_SECONDS` | `15` | Maximum time one Shazam lookup may take (clamped to 1–120 seconds). A hung lookup is cancelled so meter updates, silence detection and later snippets keep running. |
| `RESUME_WINDOW_SECONDS` | `300` | After a recogniser restart, continue the unfinished history entry if it began within this many seconds (clamped to 0–86400; `0` disables resuming). Prevents container rebuilds from splitting one record into duplicate or zero-length plays. Older unfinished entries are closed and excluded from history/statistics. |
| `TZ` | `Europe/London` | Timezone for logs. |

Other tunables (`min_file_size`, `min_file_age`, `max_snippets`, scrobble thresholds) are defined in `Config`.

Recognition resilience: each Shazam lookup is bounded by `RECOGNITION_TIMEOUT_SECONDS`. If it times out, the lookup is cancelled, the Shazamio client's pooled HTTP connections are closed, and a fresh client is created for the next snippet. This prevents cancelled retry requests from leaving stale aiohttp sessions around during an upstream slowdown. Fresh input levels and the listening state are published before the lookup begins, so meter updates continue independently. Short restarts preserve an in-progress history entry through `RESUME_WINDOW_SECONDS`, and zero-length shutdown artefacts are excluded from recent plays and statistics.

Last.fm resilience: if a scrobble request fails, the pending track is not hammered at the once-per-second service tick. Retries back off exponentially from 30 seconds up to a five-minute ceiling, then reset on success. When the track ends or changes while a retry is pending, the service makes one final immediate attempt before closing the play so a recovered connection can still record it.
