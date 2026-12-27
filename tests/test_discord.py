from __future__ import annotations

import json
import logging
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import disnake
from aiohttp import web
from aiohttp.test_utils import TestServer
from aiohttp_socks import ProxyConnector, ProxyTimeoutError
from disnake.http import Route

from bot.bunker.presentation import guide, roster
from bot.bunker.session import GameSession
from bot.bunker.story import SCENARIOS
from bot.bunker.views import JOIN_BUTTON_ID, RevealView, VotingView, lobby_buttons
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
    async def test_real_message_send_and_edit_serialize_lobby_without_replacing_attachment(self):
        bot = VoidBot(settings(DISCORD_PROXY="off"))
        self.addAsyncCleanup(bot.close)
        channel = bot.get_partial_messageable(123, type=disnake.ChannelType.text)
        session = GameSession(50, channel, 10)
        story, file = SCENARIOS[0].to_message()
        session.intro = [guide(10, 30, 30), story]
        data = {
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
        with (
            patch.object(bot.http, "send_files", new=AsyncMock(return_value=data)) as send,
            patch.object(bot.http, "edit_message", new=AsyncMock(return_value=data)) as edit,
        ):
            invitation = await channel.send(
                embeds=[*session.intro, roster(session)], file=file, components=lobby_buttons(False)
            )
            session.join(SimpleNamespace(id=20, display_name="Test"))
            await invitation.edit(
                embeds=[*session.intro, roster(session)],
                components=lobby_buttons(True),
                allowed_mentions=disnake.AllowedMentions.none(),
            )
        before, after = send.await_args.kwargs, edit.await_args.kwargs
        self.assertEqual(len(before["embeds"]), 3)
        self.assertEqual([len(row["components"]) for row in before["components"]], [2, 2])
        self.assertFalse(before["components"][0]["components"][0]["disabled"])
        self.assertTrue(after["components"][0]["components"][0]["disabled"])
        self.assertIn("<@20>", after["embeds"][2]["description"])
        self.assertEqual(before["embeds"][:2], after["embeds"][:2])
        self.assertNotIn("attachments", after)
        self.assertFalse(after["files"])
        self.assertEqual(after["allowed_mentions"]["parse"], [])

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

    async def test_login_proxy_timeout_retries_on_same_route(self):
        bot = VoidBot(settings(DISCORD_PROXY=PROXY))
        self.addAsyncCleanup(bot.close)
        connector = bot.http.connector
        self.addAsyncCleanup(connector.close)
        req = SimpleNamespace(
            method="GET", host="discord.com", url=SimpleNamespace(path="/api/v10/users/@me")
        )
        with (
            patch.object(
                ProxyConnector, "connect", side_effect=[ProxyTimeoutError("timeout"), "connected"]
            ) as connect,
            patch("bot.client.asyncio.sleep", new=AsyncMock()) as wait,
            self.assertLogs("bot.client", level="WARNING") as logs,
        ):
            self.assertEqual(await connector.connect(req, [], None), "connected")
        wait.assert_awaited_once_with(2)
        self.assertIn("attempt=1 retry_s=2", logs.output[0])
        self.assertEqual(connect.await_count, 2)
        self.assertIs(bot.http.connector, connector)

    async def test_gateway_proxy_timeout_enters_disnake_reconnect_loop(self):
        bot = VoidBot(settings(DISCORD_PROXY=PROXY))
        self.addAsyncCleanup(bot.close)
        connector = bot.http.connector
        self.addAsyncCleanup(connector.close)
        req = SimpleNamespace(
            method="GET", host="gateway.discord.gg", url=SimpleNamespace(path="/")
        )
        limits = dict(total=3, remaining=2, reset_after=123, max_concurrency=1)

        async def open_socket(*args, **kwargs):
            return await connector.connect(req, [], None)

        class Connected(Exception):
            pass

        socket = SimpleNamespace(open=False, poll_event=AsyncMock(side_effect=Connected))
        with (
            patch.object(
                bot.http, "get_bot_gateway", return_value=(1, "wss://gateway.discord.gg", limits)
            ),
            patch("disnake.client.DiscordWebSocket.from_client", side_effect=open_socket),
            patch.object(
                ProxyConnector, "connect", side_effect=[ProxyTimeoutError("test timeout"), socket]
            ) as connect,
            patch("disnake.client.asyncio.sleep", new=AsyncMock()) as wait,
            self.assertLogs(level="WARNING") as logs,
            self.assertRaises(Connected),
        ):
            await bot.connect()
        self.assertIn("Attempting a reconnect", "\n".join(logs.output))
        self.assertEqual(connect.await_count, 2)
        wait.assert_awaited_once()
        self.assertIs(bot.http.connector, connector)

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
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with patch.object(ProxyConnector, "from_url", return_value=connector) as factory:
            bot = VoidBot(
                settings(
                    DISCORD_PROXY=PROXY, STORAGE_PATH=os.path.join(directory.name, "guilds.json")
                )
            )
        self.addAsyncCleanup(bot.close)
        factory.assert_called_once_with(PROXY, loop=bot.loop)
        bot.load_all_extensions()
        guild = MagicMock(spec=disnake.Guild)
        guild.id = 42
        guild.me.guild_permissions.manage_channels = True
        guild.get_channel_or_thread.return_value = SimpleNamespace(id=20)
        invitation = SimpleNamespace(id=900, edit=AsyncMock())
        channel = SimpleNamespace(id=30, mention="<#30>", send=AsyncMock(return_value=invitation))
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
            post = channel.send.await_args.kwargs
            post["file"].close()
            self.assertEqual(len(post["embeds"]), 3)
            self.assertIn("Памятка", post["embeds"][0].title)
            self.assertEqual(post["embeds"][1].image.url, f"attachment://{post['file'].filename}")
            self.assertEqual(
                {cmd.name for cmd in bot.slash_commands}, {"start-game", "welcome", "admin"}
            )
            button = post["components"][0][0]
            self.assertEqual(button.custom_id, JOIN_BUTTON_ID)
            guild.get_channel_or_thread.return_value = channel
            data = {"component_type": 2, "custom_id": button.custom_id}
            body = dict(
                payload,
                type=3,
                id="103",
                data=data,
                message=message,
                channel={"id": "30", "type": 0},
            )
            click = disnake.MessageInteraction(state=bot._connection, data=body)
            bunker = bot.get_cog("Bunker")
            await bunker.on_button_click(click)
            self.assertTrue(click.response.is_done())
            session = bunker._sessions[30]
            player = session.get(inter.user.id)
            self.assertIsNotNone(player)
            self.assertEqual(channel.send.await_count, 1)
            invitation.edit.assert_awaited_once()
            updated = invitation.edit.await_args.kwargs
            self.assertEqual(updated["embeds"][1].image.url, post["embeds"][1].image.url)
            self.assertIn("<@10>", updated["embeds"][2].description)
            session.join(SimpleNamespace(id=11, display_name="second"))
            session.join(SimpleNamespace(id=12, display_name="third"))
            start = disnake.MessageInteraction(
                state=bot._connection,
                data=dict(
                    body,
                    id="104",
                    message=dict(message, id="901", flags=64),
                    data={"component_type": 2, "custom_id": "bunker:start"},
                ),
            )
            await bunker.on_button_click(start)
            self.assertTrue(start.response.is_done())
            self.assertEqual(session.seats, 2)
            self.assertIn("Игра началась", channel.send.await_args.kwargs["embed"].title)
            session.start_reveal_round()
            view = RevealView(session, timeout=30)
            await self.click(view.children[0], bot, payload, message, "101")
            self.assertEqual(player.revealed_count, 1)
            session.finish_reveal_round()
            session.start_voting()
            vote = VotingView(session, timeout=30)
            await self.click(vote.children[1], bot, payload, message, "102")
            self.assertEqual(session.finish_voting().id, 11)
            self.assertEqual(connections.await_count, 8)

        self.assertEqual(
            [(method, path) for method, path, _ in requests],
            [
                ("GET", "/users/@me"),
                ("POST", "/interactions/100/test/callback"),
                ("PATCH", "/webhooks/1/test/messages/@original"),
                ("POST", "/interactions/103/test/callback"),
                ("POST", "/interactions/104/test/callback"),
                ("PATCH", "/webhooks/1/test/messages/@original"),
                ("POST", "/interactions/101/test/callback"),
                ("POST", "/interactions/102/test/callback"),
            ],
        )
        self.assertEqual(requests[1][2]["type"], 5)
        self.assertIn("<#30>", requests[2][2]["content"])
        self.assertNotIn("/join", requests[2][2]["content"])
        self.assertEqual(requests[3][2]["type"], 4)
        self.assertEqual(requests[3][2]["data"]["flags"], disnake.MessageFlags.ephemeral.flag)
        personal = requests[3][2]["data"]["embeds"][0]
        self.assertIn("Личная карточка", personal["title"])
        for character in player.characters.values():
            self.assertIn(
                character.value, "\n".join(field["value"] for field in personal["fields"])
            )
        self.assertEqual(requests[4][2]["type"], 6)
        self.assertEqual(
            [b["custom_id"] for b in requests[5][2]["components"][0]["components"]],
            ["bunker:round", "bunker:vote", "bunker:end"],
        )
        self.assertEqual(requests[6][2]["type"], 4)
        public = requests[6][2]["data"]["embeds"][0]
        self.assertEqual(public["author"]["name"], player.name)
        self.assertIn("Пол", public["title"])
        self.assertNotIn("║", str(public))
        self.assertIn("1 из 10", public["footer"]["text"])
        self.assertEqual(requests[7][2]["data"]["flags"], disnake.MessageFlags.ephemeral.flag)

    async def click(self, button, bot, payload, message, number):
        data = {"component_type": 2, "custom_id": button.custom_id}
        body = dict(
            payload, type=3, id=number, data=data, message=message, channel={"id": "30", "type": 0}
        )
        inter = disnake.MessageInteraction(state=bot._connection, data=body)
        await button.callback(inter)
        self.assertTrue(inter.response.is_done())
