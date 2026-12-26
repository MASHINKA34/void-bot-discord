from __future__ import annotations

import json
import logging
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import disnake
from aiohttp import web
from aiohttp.test_utils import TestServer
from aiohttp_socks import ProxyConnector
from disnake.http import Route

from bot.bunker.views import RevealView, VotingView
from bot.client import VoidBot
from bot.config import ConfigError, Settings
from bot.diagnostics import SafeFormatter

PROXY = "http://127.0.0.1:8080"


def settings(**overrides: str) -> Settings:
    env = {"DISCORD_TOKEN": "test-token", "STORAGE_PATH": os.devnull, **overrides}
    with patch.dict(os.environ, env, clear=True), patch("bot.config.load_dotenv"):
        return Settings.from_env()


class ConfigurationTests(unittest.TestCase):
    def test_auto_and_explicit_routes(self):
        with patch("bot.config._windows_proxy", return_value=PROXY):
            self.assertEqual(settings().discord_proxy, PROXY)
            self.assertIsNone(settings(DISCORD_PROXY="off").discord_proxy)
            other = "http://localhost:3000"
            self.assertEqual(settings(DISCORD_PROXY=other).discord_proxy, other)
        with patch("bot.config._windows_proxy", return_value=""):
            self.assertIsNone(settings().discord_proxy)

    def test_invalid_proxy_does_not_silently_switch_to_direct(self):
        for value in ("bad-url", "http://localhost:0", "http://localhost:bad"):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                settings(DISCORD_PROXY=value)

    def test_secrets_filtered_but_request_context_retained(self):
        cfg = settings(DISCORD_PROXY="http://user:password@localhost:3000")
        text = (
            f"{cfg!r} {cfg.token} {cfg.discord_proxy} /interactions/1/secret1/callback "
            "/webhooks/2/secret2/messages/@original session ID: secret3 "
            "RESUMED session secret4 request_id=123 WinError 121"
        )
        record = logging.LogRecord("test", logging.ERROR, __file__, 1, text, (), None)
        with patch.dict(os.environ, {"DISCORD_TOKEN": cfg.token}):
            result = SafeFormatter().format(record)
        self.assertNotRegex(result, "test-token|password|secret")
        self.assertIn("request_id=123 WinError 121", result)


class DiscordTests(unittest.IsolatedAsyncioTestCase):
    async def test_unacknowledged_failure_is_logged_with_request_id(self):
        bot = VoidBot(settings(DISCORD_PROXY="off"))
        self.addAsyncCleanup(bot.close)
        inter = SimpleNamespace(
            id=123,
            guild_id=42,
            channel_id=20,
            user=SimpleNamespace(id=10),
            data=SimpleNamespace(name="start-game"),
            created_at=disnake.utils.utcnow(),
            response=SimpleNamespace(is_done=lambda: False),
        )
        with self.assertLogs("bot.diagnostics", level="ERROR") as logs:
            await bot.on_slash_command_error(
                inter, disnake.ext.commands.CommandInvokeError(TimeoutError("WinError 121"))
            )
        self.assertIn("action=start-game status=failed request_id=123", logs.output[0])
        self.assertIn("acknowledged=False", logs.output[0])
        self.assertIn("WinError 121", logs.output[0])

    async def test_real_proxy_connector_and_direct_mode(self):
        bot = VoidBot(settings(DISCORD_PROXY=PROXY))
        self.assertIsInstance(bot.http.connector, ProxyConnector)
        await bot.http.connector.close()
        await bot.close()
        direct = VoidBot(settings(DISCORD_PROXY="off"))
        self.assertIsNone(direct.http.connector)
        await direct.close()

    async def test_shared_connector_for_login_start_game_and_buttons(self):
        # Point the actual disnake REST and webhook adapters at a loopback fixture.
        requests = []
        message = {
            "id": "900",
            "type": 0,
            "content": "",
            "attachments": [],
            "embeds": [],
            "edited_timestamp": None,
            "pinned": False,
            "mention_everyone": False,
            "tts": False,
        }

        async def discord(request):
            body = await request.json() if request.can_read_body else {}
            requests.append((request.method, request.path, body))
            if request.method == "POST":
                return web.Response(status=204)
            data = message if request.method == "PATCH" else {"id": "1"}
            return web.Response(body=json.dumps(data).encode(), content_type="application/json")

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", discord)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        route = patch.object(Route, "BASE", str(server.make_url("/")).rstrip("/"))
        route.start()
        self.addCleanup(route.stop)
        connector = aiohttp.TCPConnector()
        with patch.object(ProxyConnector, "from_url", return_value=connector) as factory:
            bot = VoidBot(settings(DISCORD_PROXY=PROXY))
        self.addAsyncCleanup(bot.close)
        factory.assert_called_once_with(PROXY, loop=bot.loop)
        bot.load_all_extensions()
        guild = MagicMock(spec=disnake.Guild)
        guild.id = 42
        guild.me.guild_permissions.manage_channels = True
        guild.get_channel_or_thread.return_value = SimpleNamespace(id=20)
        channel = SimpleNamespace(id=30, mention="<#30>", send=AsyncMock())
        guild.create_text_channel = AsyncMock(return_value=channel)
        user = {"id": "10", "username": "player", "discriminator": "0", "avatar": None}
        payload = {
            "type": 2,
            "id": "100",
            "application_id": "1",
            "version": 1,
            "locale": "ru",
            "token": "test",
            "guild_id": "42",
            "user": user,
            "channel": {"id": "20", "type": 0},
            "attachment_size_limit": 1024,
            "data": {"type": 1, "id": "5", "name": "start-game"},
        }
        with (
            patch.object(bot._connection, "_get_guild", return_value=guild),
            patch.object(connector, "connect", wraps=connector.connect) as connections,
        ):
            await bot.http.static_login("test-token")
            inter = disnake.ApplicationCommandInteraction(state=bot._connection, data=payload)
            await bot.get_slash_command("start-game").invoke(inter)
            self.assertTrue(inter.response.is_done())
            guild.create_text_channel.assert_awaited_once()
            channel.send.assert_awaited_once()
            channel.send.await_args.kwargs["file"].close()
            session = bot.get_cog("Bunker")._sessions[42]
            _, player = session.join(inter.user)
            session.join(SimpleNamespace(id=11, display_name="second"))
            session.start_reveal_round()
            view = RevealView(session, timeout=30)
            await self.click(view.children[0], bot, payload, message, "101")
            self.assertEqual(player.revealed_count, 1)
            session.finish_reveal_round()
            session.start_voting()
            vote = VotingView(session, timeout=30)
            await self.click(vote.children[1], bot, payload, message, "102")
            self.assertEqual(session.finish_voting().id, 11)
            self.assertEqual(connections.await_count, 5)

        self.assertEqual(
            [(method, path) for method, path, _ in requests],
            [
                ("GET", "/users/@me"),
                ("POST", "/interactions/100/test/callback"),
                ("PATCH", "/webhooks/1/test/messages/@original"),
                ("POST", "/interactions/101/test/callback"),
                ("POST", "/interactions/102/test/callback"),
            ],
        )
        self.assertEqual(requests[1][2]["type"], 5)
        self.assertIn("<#30>", requests[2][2]["content"])
        self.assertEqual(requests[3][2]["type"], 4)
        self.assertEqual(requests[4][2]["data"]["flags"], disnake.MessageFlags.ephemeral.flag)

    async def click(self, button, bot, payload, message, number):
        data = {"component_type": 2, "custom_id": button.custom_id}
        body = dict(payload, type=3, id=number, data=data, message=message)
        inter = disnake.MessageInteraction(state=bot._connection, data=body)
        await button.callback(inter)
        self.assertTrue(inter.response.is_done())
