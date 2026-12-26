from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import disnake

from bot.bunker.cleanup import IDLE_SECONDS
from bot.bunker.session import GameSession
from bot.cogs.bunker import Bunker


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.bot = MagicMock()
        self.bot.user.id = 50
        self.bot.settings.storage_path = Path(directory.name) / "guilds.json"
        self.bot.is_ready.return_value = True
        self.channel = MagicMock(spec=disnake.TextChannel)
        self.channel.guild = SimpleNamespace(id=1, me=object())
        self.channel.id = 20
        self.channel.delete = AsyncMock()
        self.channel.history.return_value.__aiter__.return_value = []
        self.channel.permissions_for.return_value = disnake.Permissions.all()
        self.bot.get_channel.return_value = self.channel
        self.bunker = Bunker(self.bot)
        await self.bunker.idle.register(1, 20, 50, 100)
        self.start = self.bunker.idle.entries[20].active_at

    async def scan(self, elapsed=7200):
        with patch("bot.cogs.bunker.time.time", return_value=self.start + elapsed):
            await self.bunker.cleanup()

    def message(self, elapsed, *, bot=False, channel=20, webhook=None):
        return SimpleNamespace(
            id=250,
            channel=SimpleNamespace(id=channel),
            author=SimpleNamespace(id=3, bot=bot),
            created_at=datetime.fromtimestamp(self.start + elapsed, timezone.utc),
            webhook_id=webhook,
        )

    async def test_only_new_channel_deleted_after_two_hours_even_on_restart(self):
        self.assertEqual(IDLE_SECONDS, 7200)
        await self.bunker.on_message(self.message(100, channel=99))
        await self.bunker.on_message(self.message(200, bot=True))
        await self.bunker.on_message(self.message(300, webhook=456))
        self.bunker = Bunker(self.bot)
        self.assertEqual(set(self.bunker.idle.entries), {20})
        await self.scan(7199)
        self.channel.delete.assert_not_awaited()
        self.bot.get_channel.assert_not_called()
        await self.scan()
        self.bot.get_channel.assert_called_once_with(20)
        self.channel.delete.assert_awaited_once()
        self.assertFalse(Bunker(self.bot).idle.entries)

    async def test_messages_and_button_activity_persist_without_bot_noise(self):
        await self.bunker.on_message(self.message(600))
        await self.scan(7500)
        self.channel.delete.assert_not_awaited()
        click = SimpleNamespace(
            id=501,
            user=SimpleNamespace(id=8, bot=False),
            channel_id=20,
            created_at=self.message(7600).created_at,
        )
        await self.bunker.on_message_interaction(click)
        await self.bunker.on_message(self.message(9000, bot=True))
        self.bunker = Bunker(self.bot)
        await self.scan(14799)
        self.channel.delete.assert_not_awaited()
        await self.scan(14801)
        self.channel.delete.assert_awaited_once()

    async def test_history_during_outage_resets_timer_but_bot_messages_do_not(self):
        self.channel.history.return_value.__aiter__.return_value = [
            self.message(7150, bot=True),
            self.message(7100),
        ]
        await self.scan()
        self.channel.delete.assert_not_awaited()
        self.assertAlmostEqual(self.bunker.idle.entries[20].active_at, self.start + 7100, places=4)
        self.channel.history.return_value.__aiter__.return_value = [self.message(14000, bot=True)]
        await self.scan(14301)
        self.channel.delete.assert_awaited_once()

    async def test_concurrent_activity_prevents_delete(self):
        async def history(**kwargs):
            await self.bunker.on_message(self.message(7200))
            yield self.message(7199, bot=True)

        self.channel.history.side_effect = history
        await self.scan()
        self.channel.delete.assert_not_awaited()

    async def test_wrong_bot_guild_or_unreadable_history_never_deletes(self):
        self.bot.user.id = 100
        await self.scan()
        self.bot.get_channel.assert_not_called()
        self.bot.user.id = 50
        with self.assertLogs("bot.bunker.cleanup", level="WARNING"):
            self.channel.guild.id = 999
            await self.scan()
            self.channel.guild.id = 1
            self.channel.permissions_for.return_value.read_message_history = False
            await self.scan()
        self.channel.history.assert_not_called()
        self.channel.permissions_for.return_value.read_message_history = True
        self.channel.history.side_effect = TimeoutError("test history unavailable")
        with self.assertLogs("bot.cogs.bunker", level="ERROR") as logs:
            await self.scan()
        self.assertIn("test history unavailable", logs.output[0])
        self.assertIn(20, self.bunker.idle.entries)
        self.channel.delete.assert_not_awaited()

    async def test_manual_removal_and_other_guild_session_are_safe(self):
        current = GameSession(1, SimpleNamespace(id=21), 77)
        self.bunker._sessions[21] = current
        await self.bunker.on_guild_channel_delete(self.channel)
        self.assertIs(self.bunker._sessions[21], current)
        self.assertFalse(Bunker(self.bot).idle.entries)
        await self.scan()
        self.channel.delete.assert_not_awaited()
