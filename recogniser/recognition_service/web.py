import asyncio
import json
import logging
import os
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote_plus

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from . import spectral
from .config import Config
from .events import EventHub
from .gain import GainError, InputGainController
from .history import History
from .models.track import Track
from .sonos import (
    SonosController,
    SonosDisabledError,
    SonosError,
    SonosRoomNotFound,
    SonosStateError,
)

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
ITUNES_SEARCH_URL = "https://itunes.apple.com/search"


@lru_cache(maxsize=16)
def _cached_preview_mp3(path: str, mtime_ns: int, size: int) -> bytes:
    """Transcode a stored review WAV into a small mono MP3 preview."""
    del mtime_ns, size  # part of the cache key only
    ffmpeg = os.getenv("FFMPEG_BIN", "ffmpeg")
    result = subprocess.run(
        [
            ffmpeg, "-v", "error", "-i", path,
            "-vn", "-ac", "1", "-ar", "22050",
            "-codec:a", "libmp3lame", "-b:a", "32k",
            "-f", "mp3", "pipe:1",
        ],
        capture_output=True,
        timeout=20,
    )
    if result.returncode != 0 or not result.stdout:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"ffmpeg preview failed: {message or result.returncode}")
    return result.stdout


def _shazam_search_url(artist: str, title: str) -> str:
    return "https://www.shazam.com/search?q=" + quote_plus(f"{artist} {title}")


def _optional_text(payload: dict, key: str, limit: int = 300) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key} must be text")
    value = value.strip()
    if not value:
        return None
    if len(value) > limit:
        raise ValueError(f"{key} is too long")
    return value


def _optional_url(payload: dict, key: str) -> str | None:
    value = _optional_text(payload, key, limit=1000)
    if value is None:
        return None
    if not (value.startswith("http://") or value.startswith("https://")):
        raise ValueError(f"{key} must be an http(s) URL")
    return value


def _track_from_payload(payload: dict) -> Track:
    artist = _optional_text(payload, "artist", limit=200)
    title = _optional_text(payload, "title", limit=200)
    if not artist or not title:
        raise ValueError("Artist and title are required")
    album = _optional_text(payload, "album", limit=200)
    duration = payload.get("duration_seconds")
    if duration is not None:
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            raise ValueError("duration_seconds must be a number")
        duration = float(duration)
        if not 0 < duration <= 86_400:
            raise ValueError("duration_seconds is out of range")
    cover_url = _optional_url(payload, "cover_url")
    shazam_url = _optional_url(payload, "shazam_url") or _shazam_search_url(artist, title)
    return Track(
        artist=artist,
        title=title,
        duration_seconds=duration,
        album=album,
        cover_url=cover_url,
        shazam_url=shazam_url,
    )


def _review_payload(row: dict) -> dict:
    shazam_guess = None
    if row.get("shazam_artist") or row.get("shazam_title"):
        shazam_guess = {
            "artist": row.get("shazam_artist"),
            "title": row.get("shazam_title"),
            "album": row.get("shazam_album"),
            "duration_seconds": row.get("shazam_duration"),
            "cover_url": row.get("shazam_cover_url"),
            "shazam_url": row.get("shazam_url"),
        }
    resolved = None
    if row.get("resolved_artist") or row.get("resolved_title"):
        resolved = {
            "artist": row.get("resolved_artist"),
            "title": row.get("resolved_title"),
            "album": row.get("resolved_album"),
            "duration_seconds": row.get("resolved_duration"),
            "cover_url": row.get("resolved_cover_url"),
            "shazam_url": row.get("resolved_shazam_url"),
        }
    has_clip = bool(row.get("clip_file"))
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "reason": row["reason"],
        "status": row["status"],
        "note": row.get("note"),
        "live": row.get("ended_at") is None and row.get("status") == "pending",
        "clip_available": has_clip,
        "clip_url": f"/api/reviews/{row['id']}/clip" if has_clip else None,
        "preview_url": f"/api/reviews/{row['id']}/preview.mp3" if has_clip else None,
        "fingerprints": int(row.get("fingerprint_count") or 0),
        "shazam_guess": shazam_guess,
        "resolved": resolved,
        "play_id": row.get("play_id"),
    }


@web.middleware
async def response_cache_headers(request, handler):
    """Keep deploys immediately visible instead of serving stale dashboard assets."""
    response = await handler(request)
    if not response.prepared:
        if request.path in ("/", "/review", "/fft") or request.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        elif request.path.startswith("/api/") or request.path == "/healthz":
            response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
    return response


def create_app(
    config: Config,
    service,
    history: History,
    events: EventHub,
    sonos: SonosController | None = None,
    gain: InputGainController | None = None,
) -> web.Application:
    sonos = sonos or SonosController(config)
    gain = gain or InputGainController(config)

    async def request_payload(request) -> dict:
        try:
            payload = await request.json()
        except Exception as exc:
            raise ValueError("Request body must be JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object")
        return payload

    async def requested_room(request) -> str:
        payload = await request_payload(request)
        room = payload.get("room")
        if not isinstance(room, str) or not room.strip() or len(room) > 128:
            raise ValueError("Choose a Sonos room")
        return room.strip()

    def sonos_error(exc: Exception) -> web.Response:
        if isinstance(exc, SonosRoomNotFound):
            status = 404
        elif isinstance(exc, (SonosDisabledError, SonosStateError)):
            status = 409
        else:
            status = 502
        return web.json_response({"ok": False, "error": str(exc)}, status=status)

    async def index(_request):
        return web.FileResponse(STATIC_DIR / "index.html")

    async def status(_request):
        return web.json_response(service.snapshot())

    async def recent(request):
        try:
            limit = max(1, min(int(request.query.get("limit", 50)), 500))
        except ValueError:
            limit = 50
        return web.json_response(history.recent(limit))

    async def stats(_request):
        return web.json_response(history.stats())

    async def client_config(_request):
        return web.json_response(
            {
                "stream_url": config.public_stream_url or "live.mp3",
                "stream_port": 8000,
                "stream_mount": config.icecast_mount,
            }
        )

    async def live_stream(request):
        url = f"{config.icecast_url.rstrip('/')}/{config.icecast_mount.lstrip('/')}"
        timeout = ClientTimeout(total=None, sock_connect=5, sock_read=30)
        response = web.StreamResponse(headers={
            "Content-Type": "audio/mpeg",
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        })
        async with ClientSession(timeout=timeout) as session:
            try:
                async with session.request(request.method, url, allow_redirects=False) as upstream:
                    if upstream.status != 200:
                        raise web.HTTPBadGateway(text="Live stream unavailable")
                    await response.prepare(request)
                    async for chunk in upstream.content.iter_chunked(16 * 1024):
                        await response.write(chunk)
            except (ClientError, TimeoutError, ConnectionError) as exc:
                if not response.prepared:
                    raise web.HTTPBadGateway(text="Live stream unavailable") from exc
                response.force_close()
        return response

    async def sonos_status(request):
        refresh = request.query.get("refresh", "").lower() in {"1", "true", "yes"}
        return web.json_response(await asyncio.to_thread(sonos.status, refresh))

    async def sonos_play(request):
        try:
            room = await requested_room(request)
            result = await asyncio.to_thread(sonos.play, room)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except SonosError as exc:
            return sonos_error(exc)
        return web.json_response(result)

    async def sonos_stop(request):
        try:
            payload = await request_payload(request)
            if payload.get("all") is True:
                result = await asyncio.to_thread(sonos.stop_all)
            else:
                room = payload.get("room")
                if not isinstance(room, str) or not room.strip() or len(room) > 128:
                    raise ValueError("Choose a Sonos room")
                result = await asyncio.to_thread(sonos.stop, room.strip())
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except SonosError as exc:
            return sonos_error(exc)
        return web.json_response(result, status=200 if result.get("ok", True) else 502)

    async def sonos_volume(request):
        try:
            payload = await request_payload(request)
            room = payload.get("room")
            if not isinstance(room, str) or not room.strip() or len(room) > 128:
                raise ValueError("Choose a Sonos room")
            volume = payload.get("volume")
            if isinstance(volume, bool):
                raise ValueError("volume must be an integer from 0 to 100")
            try:
                number = float(volume)
            except (TypeError, ValueError) as exc:
                raise ValueError("volume must be an integer from 0 to 100") from exc
            if not number.is_integer() or not 0 <= number <= 100:
                raise ValueError("volume must be an integer from 0 to 100")
            result = await asyncio.to_thread(sonos.set_volume, room.strip(), int(number))
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except SonosError as exc:
            return sonos_error(exc)
        return web.json_response(result)

    async def sonos_align_volume(request):
        try:
            room = await requested_room(request)
            result = await asyncio.to_thread(sonos.align_volumes, room)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except SonosError as exc:
            return sonos_error(exc)
        return web.json_response(result)

    async def input_gain_status(_request):
        try:
            result = await gain.status()
        except GainError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=503)
        return web.json_response({"ok": True, **result})

    async def input_gain_set(request):
        try:
            payload = await request_payload(request)
            if "gain_db" not in payload:
                raise ValueError("gain_db is required")
            result = await gain.set_gain_db(payload["gain_db"])
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except GainError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=503)
        return web.json_response({"ok": True, **result})

    def media_response(request, body: bytes, content_type: str):
        """Serve bytes with byte-range support (Safari audio needs ranges)."""
        size = len(body)
        range_header = request.headers.get("Range")
        start, end, partial = 0, size - 1, False
        if range_header and range_header.startswith("bytes=") and size > 0:
            spec = range_header[6:].split(",")[0].strip()
            try:
                if spec.startswith("-"):
                    length = int(spec[1:])
                    start = max(0, size - length)
                    end = size - 1
                else:
                    first, last = spec.split("-", 1)
                    start = int(first)
                    end = int(last) if last else size - 1
                    end = min(end, size - 1)
                if start < 0 or start > end or start >= size:
                    raise ValueError
                partial = True
            except ValueError:
                return web.Response(
                    status=416, headers={"Content-Range": f"bytes */{size}"}
                )
        payload = body[start:end + 1] if partial else body
        headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
        if partial:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        return web.Response(
            body=payload,
            status=206 if partial else 200,
            content_type=content_type,
            headers=headers,
        )

    async def review_page(_request):
        return web.FileResponse(STATIC_DIR / "review.html")

    async def fft_page(_request):
        return web.FileResponse(STATIC_DIR / "fft.html")

    async def reviews_list(request):
        status = request.query.get("status", "pending")
        if status not in ("pending", "resolved", "all"):
            return web.json_response({"error": "Unknown status filter"}, status=400)
        try:
            limit = max(1, min(int(request.query.get("limit", 50)), 100))
        except ValueError:
            limit = 50
        rows = history.reviews(status, limit)
        return web.json_response(
            {
                "reviews": [_review_payload(row) for row in rows],
                "pending_count": history.pending_review_count(),
            }
        )

    async def review_clip(request):
        review = history.get_review(int(request.match_info["id"]))
        if not review or not review.get("clip_file"):
            raise web.HTTPNotFound(text="Clip no longer available")
        filename = os.path.basename(review["clip_file"])
        path = Path(config.resolved_clip_dir) / filename
        if not path.is_file():
            raise web.HTTPNotFound(text="Clip no longer available")
        return media_response(request, path.read_bytes(), "audio/wav")

    async def review_preview(request):
        review = history.get_review(int(request.match_info["id"]))
        if not review or not review.get("clip_file"):
            raise web.HTTPNotFound(text="Preview unavailable")
        filename = os.path.basename(review["clip_file"])
        path = Path(config.resolved_clip_dir) / filename
        if not path.is_file():
            raise web.HTTPNotFound(text="Preview unavailable")
        stat = path.stat()
        try:
            audio = await asyncio.to_thread(
                _cached_preview_mp3, str(path), stat.st_mtime_ns, stat.st_size
            )
        except Exception as exc:
            log.warning("Could not build MP3 preview for %s: %s", path, exc)
            return web.json_response(
                {"ok": False, "error": "Audio preview is unavailable"}, status=502
            )
        return media_response(request, audio, "audio/mpeg")

    async def review_delete(request):
        try:
            review_id = int(request.match_info["id"])
            if not service.delete_review(review_id):
                raise LookupError("Review item not found")
        except LookupError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)
        return web.json_response({"ok": True})

    async def fft_api(request):
        try:
            limit = max(1, min(int(request.query.get("limit", 50)), 200))
        except ValueError:
            limit = 50
        before_raw = request.query.get("before_id")
        try:
            before_id = int(before_raw) if before_raw not in (None, "") else None
        except ValueError:
            before_id = None
        summary = history.fft_summary()
        db_size = 0
        if config.db_path != ":memory:":
            try:
                db_size = os.path.getsize(config.db_path)
            except OSError:
                db_size = 0
        summary["db_size_bytes"] = db_size
        samples = history.fingerprints_page(limit + 1, before_id)
        if len(samples) > limit:
            fingerprints = samples[:limit]
            next_before = fingerprints[-1]["id"]
        else:
            fingerprints = samples
            next_before = None
        return web.json_response(
            {
                "summary": summary,
                "references": history.references_with_counts(),
                "fingerprints": fingerprints,
                "next_before_id": next_before,
                "band_centers_hz": spectral.band_centers_hz(),
            }
        )

    async def fft_fingerprint_detail(request):
        row = history.get_fingerprint_detail(int(request.match_info["id"]))
        if not row:
            raise web.HTTPNotFound(text="Fingerprint not found")
        try:
            bands = spectral.decode_bands(
                row["band_data"], row["frames"], row["band_count"]
            )
        except Exception:
            return web.json_response(
                {"ok": False, "error": "Stored FFT data is unreadable"}, status=500
            )
        return web.json_response(
            {
                "id": row["id"],
                "captured_at": row["captured_at"],
                "duration": row["duration"],
                "sample_rate": row["sample_rate"],
                "frames": row["frames"],
                "band_count": row["band_count"],
                "bands": [
                    [round(float(value), 1) for value in frame]
                    for frame in bands.tolist()
                ],
                "band_centers_hz": spectral.band_centers_hz(),
                "band_bytes": row.get("band_bytes"),
                "has_hashes": row.get("has_hashes"),
                "hash_count": row.get("hash_count"),
                "review_ids": row.get("review_ids", []),
                "reference_labels": row.get("reference_labels", []),
                "audio_preview_url": row.get("audio_preview_url"),
            }
        )

    async def fft_delete_fingerprint(request):
        fingerprint_id = int(request.match_info["id"])
        if not service.delete_fingerprint(fingerprint_id):
            return web.json_response(
                {"ok": False, "error": "Fingerprint not found"}, status=404
            )
        return web.json_response({"ok": True})

    async def fft_delete_reference(request):
        reference_id = int(request.match_info["id"])
        if not service.delete_reference(reference_id):
            return web.json_response(
                {"ok": False, "error": "Reference not found"}, status=404
            )
        return web.json_response({"ok": True})

    async def fft_prune(request):
        try:
            payload = await request_payload(request)
            days = payload.get("older_than_days")
            if isinstance(days, bool) or not isinstance(days, (int, float)):
                raise ValueError("older_than_days must be a number")
            if days < 0 or days > 36_500:
                raise ValueError("older_than_days is out of range")
            cutoff = time.time() - float(days) * 86_400.0
            result = service.prune_fingerprints(cutoff)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response({"ok": True, "deleted": result, "cutoff": cutoff})

    async def review_search(request):
        query_text = (request.query.get("q") or "").strip()
        if len(query_text) < 2:
            return web.json_response({"results": []})
        params = {
            "term": query_text[:200],
            "media": "music",
            "entity": "song",
            "limit": "8",
            "country": os.getenv("ITUNES_COUNTRY", "GB"),
        }
        timeout = ClientTimeout(total=8)
        try:
            async with ClientSession(timeout=timeout) as session:
                async with session.get(ITUNES_SEARCH_URL, params=params) as response:
                    if response.status != 200:
                        raise ClientError(f"iTunes returned {response.status}")
                    data = await response.json(content_type=None)
        except Exception as exc:
            log.warning("Song search failed: %s", exc)
            return web.json_response(
                {"ok": False, "error": "Song search is unavailable right now"},
                status=502,
            )
        results = []
        for item in (data or {}).get("results") or []:
            artist = item.get("artistName")
            title = item.get("trackName")
            if not isinstance(artist, str) or not isinstance(title, str):
                continue
            if not artist.strip() or not title.strip():
                continue
            artwork = item.get("artworkUrl100") or item.get("artworkUrl60")
            cover_url = None
            if isinstance(artwork, str):
                cover_url = artwork.replace("100x100bb", "600x600bb").replace(
                    "100x100", "600x600"
                )
            millis = item.get("trackTimeMillis")
            results.append(
                {
                    "artist": artist,
                    "title": title,
                    "album": item.get("collectionName"),
                    "duration_seconds": (
                        round(millis / 1000)
                        if isinstance(millis, (int, float)) and not isinstance(millis, bool)
                        else None
                    ),
                    "cover_url": cover_url,
                    "shazam_url": _shazam_search_url(artist, title),
                }
            )
        return web.json_response({"results": results})

    async def review_classify(request):
        try:
            review_id = int(request.match_info["id"])
            payload = await request_payload(request)
            track = _track_from_payload(payload)
            result = await service.classify_review(review_id, track)
        except LookupError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception:
            log.exception("Could not classify review %s", request.match_info.get("id"))
            return web.json_response(
                {"ok": False, "error": "Could not save the classification"}, status=500
            )
        return web.json_response(
            {
                "ok": True,
                "review": _review_payload(result["review"]),
                "track": result["track"],
            }
        )

    async def review_dismiss(request):
        try:
            review_id = int(request.match_info["id"])
            result = service.dismiss_review(review_id)
        except LookupError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(
            {"ok": True, "review": _review_payload(result["review"])}
        )

    async def sse(request):
        resp = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            }
        )
        await resp.prepare(request)
        q = events.subscribe()
        try:
            await resp.write(f"event: status\ndata: {json.dumps(service.snapshot())}\n\n".encode())
            while True:
                try:
                    kind = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
                    continue
                payload = json.dumps(service.snapshot())
                await resp.write(f"event: {kind}\ndata: {payload}\n\n".encode())
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            events.unsubscribe(q)
        return resp

    async def health(_request):
        return web.json_response({"ok": True})

    app = web.Application(middlewares=[response_cache_headers])
    app.router.add_get("/", index)
    app.router.add_get("/review", review_page)
    app.router.add_get("/fft", fft_page)
    app.router.add_get("/live.mp3", live_stream)
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/history", recent)
    app.router.add_get("/api/stats", stats)
    app.router.add_get("/api/config", client_config)
    app.router.add_get("/api/reviews", reviews_list)
    app.router.add_get("/api/reviews/search", review_search)
    app.router.add_get(r"/api/reviews/{id:\d+}/clip", review_clip)
    app.router.add_get(r"/api/reviews/{id:\d+}/preview.mp3", review_preview)
    app.router.add_post(r"/api/reviews/{id:\d+}/classify", review_classify)
    app.router.add_post(r"/api/reviews/{id:\d+}/dismiss", review_dismiss)
    app.router.add_delete(r"/api/reviews/{id:\d+}", review_delete)
    app.router.add_get("/api/fft", fft_api)
    app.router.add_get(r"/api/fft/fingerprints/{id:\d+}", fft_fingerprint_detail)
    app.router.add_delete(r"/api/fft/fingerprints/{id:\d+}", fft_delete_fingerprint)
    app.router.add_delete(r"/api/fft/references/{id:\d+}", fft_delete_reference)
    app.router.add_post("/api/fft/prune", fft_prune)
    app.router.add_get("/api/sonos", sonos_status)
    app.router.add_post("/api/sonos/play", sonos_play)
    app.router.add_post("/api/sonos/stop", sonos_stop)
    app.router.add_post("/api/sonos/volume", sonos_volume)
    app.router.add_post("/api/sonos/align-volume", sonos_align_volume)
    # Short alias for clients cached before the original button endpoint fix.
    app.router.add_post("/api/sonos/align", sonos_align_volume)
    app.router.add_get("/api/gain", input_gain_status)
    app.router.add_post("/api/gain", input_gain_set)
    app.router.add_get("/api/events", sse)
    app.router.add_get("/healthz", health)
    app.router.add_static("/static", STATIC_DIR)
    return app


async def start_web(
    config: Config,
    service,
    history: History,
    events: EventHub,
    gain: InputGainController | None = None,
) -> web.AppRunner:
    app = create_app(config, service, history, events, gain=gain)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, config.web_host, config.web_port)
    await site.start()
    log.info("Dashboard listening on http://%s:%d", config.web_host, config.web_port)
    return runner
