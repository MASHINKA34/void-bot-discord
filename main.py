from __future__ import annotations

import logging
import os
import sys
import time

import aiohttp
import disnake

from bot.client import VoidBot
from bot.config import ConfigError, Settings
from bot.diagnostics import configure_logging

logger = logging.getLogger(__name__)


def _async_error(loop, context) -> None:
    logger.error(
        "Unhandled task error: %s", context.get("message"), exc_info=context.get("exception")
    )


def main() -> int:
    configure_logging()
    started = time.monotonic()
    logger.info(
        "Starting platform=%s python=%s disnake=%s aiohttp=%s, loading configuration",
        sys.platform,
        sys.version.split()[0],
        disnake.__version__,
        aiohttp.__version__,
    )

    try:
        settings = Settings.from_env()
        logging.getLogger().setLevel(os.getenv("LOG_LEVEL", "INFO").strip().upper())
        # Library debug output contains raw message content and Discord credentials.
        logging.getLogger("disnake").setLevel(max(logging.INFO, logging.getLogger().level))
    except (ConfigError, ValueError):
        logger.exception("Invalid bot configuration")
        return 1

    logger.info(
        "Configuration loaded test_guilds=%d reveal_s=%d vote_s=%d elapsed_ms=%.0f",
        len(settings.test_guilds or []),
        settings.reveal_duration,
        settings.voting_duration,
        (time.monotonic() - started) * 1000,
    )
    bot = VoidBot(settings)
    bot.loop.set_exception_handler(_async_error)
    bot.load_all_extensions()
    logger.info(
        "Connecting to Discord port=443 route=%s", "proxy" if settings.discord_proxy else "direct"
    )
    try:
        bot.run(settings.token)
    finally:
        logger.info("Bot stopped uptime_ms=%.0f", (time.monotonic() - started) * 1000)
    return 0


if __name__ == "__main__":
    sys.exit(main())
