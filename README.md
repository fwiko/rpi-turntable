# Turntable Track Recognition — README

A system that streams audio from a turntable to an Icecast server, segments the stream into short snippets, recognises music from those snippets, updates Icecast metadata with the current track, and optionally scrobbles tracks to Last.fm.

This repository contains the following:
- Stream input: [stream/stream.liq](stream/stream.liq) used by the Liquidsoap container.
- Segmenter: [segmenter/Dockerfile](segmenter/Dockerfile) that uses ffmpeg to segment the Icecast stream into snippets and writes them to the shared `/audio` volume.
- Recogniser service: Dockerised Python service in [recogniser/](recogniser) that monitors `/audio`, recognises tracks, updates Icecast and scrobbles to Last.fm.
- Orchestration: [docker-compose.yml](docker-compose.yml)

Quick start
-----------
1. Copy [.env.example](.env.example) -> `.env` and fill in your Last.fm credentials (if you want to use scrobbling).
    * The [get_lastfm_session_token.py](recogniser/recognition_service/helpers/get_lastfm_session_token.py) script can be used to generate a Last.fm session key.
    * Change the Icecast passwords if the Pi is reachable beyond your LAN.
2. Build and run the system: `docker compose up --build -d` (see [docker-compose.yml](docker-compose.yml).)
3. Open the dashboard at `http://<pi-address>:8081`.

Dashboard
---------
The recogniser serves a web dashboard on port **8081**:

- **Now playing:** cover art, album, elapsed time, progress towards the Last.fm scrobble point, and a live input-level meter showing the silence threshold.
- **Listen live:** plays audio through the dashboard’s `live.mp3` route. When sharing the dashboard through Tailscale, forwarding the dashboard port (8081) also carries the audio.
- **Stats:** tracks, listening time and scrobbles over the last 24h, a tracks-per-hour chart and top artists for the last 7 days.
- **Recently played:** the play history, kept in SQLite on the `data` volume so it survives restarts.

It updates live over Server-Sent Events. The JSON API is available too: `/api/status`, `/api/history?limit=N`, `/api/stats`, `/api/events` (SSE) and `/healthz`.

The raw-snippet browser on port 8080 is now opt-in: `docker compose --profile debug up -d`.

System overview
-----------------------
1. Liquidsoap (see [stream/stream.liq](stream/stream.liq)) publish ADC input to the Icecast container.
2. The segmenter (see [segmenter/Dockerfile](segmenter/Dockerfile)) runs ffmpeg to save 12s audio snippets in the shared `/audio` volume.
3. The recogniser service (see [recogniser/Dockerfile](recogniser/Dockerfile) and [recogniser/recogniser.py](recogniser/recogniser.py)) monitors the `/audio` directory and processes eligible snippets:
   - Music recognition using Shazam via [`music_recogniser.MusicRecogniser`](recogniser/recognition_service/music_recogniser.py)
   - Icecast metadata updates via [`icecast.Icecast`](recogniser/recognition_service/icecast.py)
   - Last.fm integration via [`lastfm.LastFm`](recogniser/recognition_service/lastfm.py)
   - Main service loop: [`recognition_service.RecognitionService`](recogniser/recognition_service/recognition_service.py)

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
| `SILENCE_RMS_THRESHOLD` | `500` | RMS below which a snippet counts as silence. The dashboard's level meter helps you tune it. |
| `DEBOUNCE_REQUIRED` | `2` | Number of matching recognitions in a row needed before a track is accepted. |
| `TZ` | `Europe/London` | Timezone for logs. |

Other tunables (`min_file_size`, `min_file_age`, `max_snippets`, scrobble thresholds) are defined in `Config`.
