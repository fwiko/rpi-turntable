import asyncio
import json
import logging
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from .config import Config
from .events import EventHub
from .gain import GainError, InputGainController
from .history import History
from .sonos import (
    SonosController,
    SonosDisabledError,
    SonosError,
    SonosRoomNotFound,
    SonosStateError,
)

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


@web.middleware
async def response_cache_headers(request, handler):
    """Keep deploys immediately visible instead of serving stale dashboard assets."""
    response = await handler(request)
    if not response.prepared:
        if request.path == "/" or request.path.startswith("/static/"):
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
    app.router.add_get("/live.mp3", live_stream)
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/history", recent)
    app.router.add_get("/api/stats", stats)
    app.router.add_get("/api/config", client_config)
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
