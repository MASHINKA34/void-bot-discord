from __future__ import annotations

import asyncio
import logging
import pkgutil
import time

import aiohttp
import disnake
from aiohttp_socks import ProxyConnectionError, ProxyConnector, ProxyError, ProxyTimeoutError
from disnake.ext import commands

from bot.config import Settings
from bot.diagnostics import log_interaction
from bot.storage import GuildConfig, GuildConfigStore

logger = logging.getLogger(__name__)

COGS_PACKAGE = "bot.cogs"


class DiscordProxyConnector(ProxyConnector):
    async def connect(self, req, traces, timeout):
        # Login and gateway discovery run before disnake's websocket reconnect loop.
        bootstrap = req.method == "GET" and req.url.path.endswith(("/users/@me", "/gateway/bot"))
        attempt = 0
        started = time.monotonic()
        while True:
            attempt += 1
            try:
                connection = await super().connect(req, traces, timeout)
            except (ProxyTimeoutError, ProxyConnectionError, ProxyError) as error:
                if isinstance(error, ProxyError) and error.error_code not in (502, 503, 504):
                    logger.exception(
                        "Proxy rejected connection host=%s code=%s", req.host, error.error_code
                    )
                    raise
                if not bootstrap:
                    # Preserve the cause and let disnake resume its existing gateway session.
                    logger.warning(
                        "Temporary proxy failure host=%s elapsed_ms=%.0f",
                        req.host,
                        (time.monotonic() - started) * 1000,
                        exc_info=True,
                    )
                    raise aiohttp.ClientConnectionError(str(error)) from error
                delay = min(2 ** min(attempt, 5), 30)
                logger.warning(
                    "Discord bootstrap proxy failure host=%s attempt=%d retry_s=%d",
                    req.host,
                    attempt,
                    delay,
                    exc_info=True,
                )
                await asyncio.sleep(delay)
            else:
                if attempt > 1:
                    logger.info(
                        "Discord proxy recovered host=%s attempt=%d elapsed_ms=%.0f",
                        req.host,
                        attempt,
                        (time.monotonic() - started) * 1000,
                    )
                return connection


class VoidBot(commands.Bot):
    def __init__(self, settings: Settings) -> None:
        self.started_at = time.monotonic()
        intents = disnake.Intents.default()
        intents.members = True
        intents.message_content = True

        # disnake's per-request proxy is omitted by its interaction webhook adapter.
        # Set the connector on the shared session so callbacks use the same route.
        loop = disnake.utils.get_event_loop()
        connector = None
        if settings.discord_proxy:
            connector = DiscordProxyConnector.from_url(settings.discord_proxy, loop=loop)
        super().__init__(
            loop=loop,
            connector=connector,
            command_prefix=commands.when_mentioned_or(settings.command_prefix),
            help_command=None,
            intents=intents,
            test_guilds=settings.test_guilds,
        )
        self.settings = settings
        logger.info("Loading guild settings path=%s", settings.storage_path)
        started = time.monotonic()
        self.guild_config = GuildConfigStore(
            settings.storage_path,
            defaults=GuildConfig(
                welcome_channel_id=settings.welcome_channel_id,
                autorole_id=settings.autorole_id,
            ),
        )
        logger.info(
            "Guild settings loaded count=%d elapsed_ms=%.0f",
            len(self.guild_config),
            (time.monotonic() - started) * 1000,
        )

    def load_all_extensions(self) -> None:
        from bot import cogs

        modules = list(pkgutil.iter_modules(cogs.__path__))
        started = time.monotonic()
        logger.info("Loading %d extensions", len(modules))
        for module in modules:
            name = f"{COGS_PACKAGE}.{module.name}"
            try:
                self.load_extension(name)
            except commands.ExtensionError:
                logger.exception("Не удалось загрузить расширение %s", name)
            else:
                logger.info("Расширение %s загружено", name)
        logger.info(
            "Loaded %d/%d extensions in %.0fms, slash commands=%s",
            len(self.extensions),
            len(modules),
            (time.monotonic() - started) * 1000,
            sorted(command.name for command in self.slash_commands),
        )

    async def on_ready(self) -> None:
        logger.info(
            "Discord ready bot=%s guilds=%d uptime_ms=%.0f",
            self.user,
            len(self.guilds),
            (time.monotonic() - self.started_at) * 1000,
        )
        started = time.monotonic()
        logger.debug("Updating Discord presence")
        await self.change_presence(
            status=disnake.Status.online,
            activity=disnake.Activity(name="--Пустота--", type=disnake.ActivityType.watching),
        )
        logger.debug("Presence updated elapsed_ms=%.0f", (time.monotonic() - started) * 1000)

    async def on_slash_command(self, inter: disnake.ApplicationCommandInteraction) -> None:
        log_interaction(inter, inter.data.name, "received")

    async def on_slash_command_completion(
        self, inter: disnake.ApplicationCommandInteraction
    ) -> None:
        log_interaction(inter, inter.data.name, "completed")

    async def on_slash_command_error(
        self, inter: disnake.ApplicationCommandInteraction, error: commands.CommandError
    ) -> None:
        log_interaction(inter, inter.data.name, "failed", error)

    async def on_error(self, event_method: str, *args, **kwargs) -> None:
        logger.exception("Discord event failed event=%s", event_method)
