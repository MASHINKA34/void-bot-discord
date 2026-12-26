from __future__ import annotations

import logging
import pkgutil
import time

import disnake
from aiohttp_socks import ProxyConnector
from disnake.ext import commands

from bot.config import Settings
from bot.diagnostics import log_interaction
from bot.storage import GuildConfig, GuildConfigStore

logger = logging.getLogger(__name__)

COGS_PACKAGE = "bot.cogs"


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
            connector = ProxyConnector.from_url(settings.discord_proxy, loop=loop)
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
