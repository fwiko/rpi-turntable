import asyncio
import logging
import os
from contextlib import closing

from recognition_service import (
    Config,
    EventHub,
    History,
    InputGainController,
    RecognitionService,
    start_web,
)


async def main():
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    config = Config()
    with closing(History(config.db_path)) as history:
        events = EventHub()
        gain = InputGainController(config)
        service = RecognitionService(config, history, events, gain=gain)

        if not config.lastfm_enabled:
            logging.info("Last.fm credentials not set; scrobbling disabled")

        runner = await start_web(config, service, history, events, gain=gain)
        try:
            await service.run()
        finally:
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
