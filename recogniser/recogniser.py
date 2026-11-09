import asyncio
import logging
import os

from recognition_service import Config, EventHub, History, RecognitionService, start_web


async def main():
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    config = Config()
    history = History(config.db_path)
    events = EventHub()
    service = RecognitionService(config, history, events)

    if not config.lastfm_enabled:
        logging.info("Last.fm credentials not set; scrobbling disabled")

    runner = await start_web(config, service, history, events)
    try:
        await service.run()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
