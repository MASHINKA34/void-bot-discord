from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import disnake

logger = logging.getLogger(__name__)

IDLE_SECONDS = 2 * 60 * 60


@dataclass(frozen=True, slots=True)
class TrackedChannel:
    guild_id: int
    channel_id: int
    bot_id: int
    active_at: float


def human_message(message: disnake.Message) -> bool:
    return not message.author.bot and message.webhook_id is None


class IdleChannels:
    """Only channel creation can register a channel. Activity never adds new IDs."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = asyncio.Lock()
        self.entries: dict[int, TrackedChannel] = {}
        started = time.monotonic()
        if path.is_file():
            try:
                for row in json.loads(path.read_text(encoding="utf-8")):
                    entry = TrackedChannel(**row)
                    if not all(
                        type(i) is int and i > 0
                        for i in (entry.guild_id, entry.channel_id, entry.bot_id)
                    ) or not (0 < entry.active_at < float("inf")):
                        raise ValueError("Invalid channel ID or timestamp")
                    self.entries[entry.channel_id] = entry
            except (TypeError, ValueError, OSError):
                logger.exception("Cannot load bunker channel timers path=%s", path)
                raise
        logger.info(
            "Loaded bunker channel timers path=%s channels=%d idle_s=%d elapsed_ms=%.0f",
            path,
            len(self.entries),
            IDLE_SECONDS,
            (time.monotonic() - started) * 1000,
        )

    def _write(self, data: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(data, encoding="utf-8")
        os.replace(temp, self.path)

    async def _save(self, channel_id: int) -> None:
        started = time.monotonic()
        async with self._lock:
            data = json.dumps([asdict(entry) for entry in self.entries.values()], indent=2)
            try:
                await asyncio.to_thread(self._write, data)
            except OSError:
                logger.exception(
                    "Cannot persist channel timers path=%s channel=%d", self.path, channel_id
                )
                raise
        logger.debug(
            "Saved timers path=%s channel=%d bytes=%d elapsed_ms=%.0f",
            self.path,
            channel_id,
            len(data),
            (time.monotonic() - started) * 1000,
        )

    async def register(self, guild_id: int, channel_id: int, bot_id: int, request_id: int) -> None:
        self.entries[channel_id] = TrackedChannel(guild_id, channel_id, bot_id, time.time())
        logger.info(
            "Tracking new bunker request_id=%d guild=%d channel=%d idle_s=%d",
            request_id,
            guild_id,
            channel_id,
            IDLE_SECONDS,
        )
        await self._save(channel_id)

    async def forget(self, channel_id: int) -> None:
        if self.entries.pop(channel_id, None) is not None:
            logger.info("Removing bunker timer channel=%d", channel_id)
            await self._save(channel_id)

    async def touch(
        self, channel_id: int, user_id: int, event_id: int, source: str, at: float
    ) -> None:
        entry = self.entries.get(channel_id)
        if entry is None or at <= entry.active_at:
            return
        self.entries[channel_id] = replace(entry, active_at=at)
        logger.info(
            "Bunker activity request_id=%d channel=%d user=%d source=%s active_at=%.3f",
            event_id,
            channel_id,
            user_id,
            source,
            at,
        )
        await self._save(channel_id)

    async def delete_if_idle(
        self, bot: disnake.Client, entry: TrackedChannel, cutoff: float
    ) -> bool:
        channel_id = entry.channel_id
        if entry.active_at > cutoff or bot.user is None or entry.bot_id != bot.user.id:
            return False
        started = time.monotonic()
        logger.info(
            "Checking idle bunker guild=%d channel=%d cutoff=%d", entry.guild_id, channel_id, cutoff
        )
        channel = bot.get_channel(channel_id)
        if channel is None:
            channel = await bot.fetch_channel(channel_id)
        if (
            not isinstance(channel, disnake.TextChannel)
            or channel.id != channel_id
            or channel.guild.id != entry.guild_id
        ):
            logger.warning(
                "Skipping mismatched bunker channel=%d guild=%d", channel_id, entry.guild_id
            )
            return False
        permissions = channel.permissions_for(channel.guild.me)
        if not (
            permissions.view_channel
            and permissions.read_message_history
            and permissions.manage_channels
        ):
            logger.warning(
                "Skipping idle channel=%d, cannot verify history or manage channel", channel_id
            )
            return False

        # Account for messages sent while the gateway or the entire bot was offline.
        after = datetime.fromtimestamp(cutoff, tz=timezone.utc)
        async for message in channel.history(limit=None, after=after, oldest_first=False):
            if human_message(message):
                await self.touch(
                    channel_id,
                    message.author.id,
                    message.id,
                    "history",
                    message.created_at.timestamp(),
                )
                return False
        # A click or a message may have arrived while we waited for Discord.
        if self.entries.get(channel_id) != entry:
            logger.info("Bunker changed during history check, keeping channel=%d", channel_id)
            return False
        logger.info(
            "Deleting idle bunker channel=%d last_activity=%.3f", channel_id, entry.active_at
        )
        await channel.delete(reason="Бункер: 2 часа без сообщений и игровых действий")
        logger.info(
            "Idle bunker deleted channel=%d elapsed_ms=%.0f",
            channel_id,
            (time.monotonic() - started) * 1000,
        )
        return True
