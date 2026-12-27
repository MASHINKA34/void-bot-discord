from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import disnake
from aiohttp import web
from aiohttp.test_utils import TestServer
from disnake.ext import commands
from disnake.http import Route

from bot.client import VoidBot
from bot.cogs.greetings import Greetings
from bot.config import Settings
from bot.storage import GuildConfig, GuildConfigStore


def member_data(user_id, *roles, bot=False):
    return {
        "user": {
            "id": str(user_id), "username": f"user{user_id}",
            "avatar": None, "discriminator": "0", "bot": bot,
        },
        "roles": list(map(str, roles)),
    }


def role_data(role_id, position, *, managed=False, **permissions):
    return {
        "id": str(role_id), "name": f"role{role_id}", "position": position,
        "managed": managed, "permissions": str(disnake.Permissions(**permissions).value),
        "colors": {"primary_color": 0, "secondary_color": None, "tertiary_color": None},
    }


class GreetingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Exercise disnake's actual interaction, channel and role adapters against loopback.
        self.requests = []
        self.members = [
            member_data(1, 50, bot=True), member_data(10, 54), member_data(11),
            member_data(12, 52), member_data(13, 51), member_data(14, bot=True),
            member_data(15, 53),
        ]
        self.message = {
            "id": "900", "type": 0, "channel_id": "20", "author": self.members[0]["user"],
            "content": "", "attachments": [], "embeds": [], "edited_timestamp": None,
            "pinned": False, "mention_everyone": False, "tts": False,
        }
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.discord)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(patch.object(Route, "BASE", str(server.make_url("/")).rstrip("/")))
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "guilds.json"
        self.bot = VoidBot(Settings(
            token="test", command_prefix="!", test_guilds=None, welcome_channel_id=None,
            autorole_id=51, bunker_channel_name="test", reveal_duration=30, voting_duration=30,
            storage_path=self.path,
        ))
        self.addAsyncCleanup(self.bot.close)
        self.cog = Greetings(self.bot)
        self.bot.add_cog(self.cog)
        self.state = self.bot._connection
        me = await self.bot.http.static_login("test")
        self.state.user = disnake.ClientUser(state=self.state, data=me)
        self.guild = self.state._add_guild_from_data({
            "id": "42", "owner_id": "10", "name": "Test",
            "roles": [
                role_data(42, 0, view_channel=True, send_messages=True, embed_links=True),
                role_data(50, 5, manage_roles=True), role_data(51, 1), role_data(52, 2),
                role_data(53, 3, managed=True), role_data(54, 4, administrator=True),
                role_data(55, 6),
            ],
            "members": self.members, "member_count": len(self.members),
            "channels": [
                {"id": "20", "type": 0, "position": 0, "name": "admin"},
                {"id": "21", "type": 0, "position": 1, "name": "welcome"},
            ],
        })
        self.store = self.bot.guild_config
        self.requests.clear()

    async def discord(self, request):
        body = await request.json() if request.can_read_body else {}
        self.requests.append((request.method, request.path, body))
        if request.path.endswith("/callback") or request.method == "PUT":
            return web.Response(status=204)
        if request.path == "/users/@me":
            data = self.members[0]["user"]
        elif request.path == "/guilds/42/members":
            data = self.members
        else:
            data = self.message
        return web.Response(body=json.dumps(data).encode(), content_type="application/json")

    def payload(self, admin):
        permissions = disnake.Permissions(administrator=admin, manage_guild=True)
        return {
            "id": str(disnake.utils.time_snowflake(disnake.utils.utcnow())),
            "type": 2, "application_id": "1", "version": 1, "locale": "ru", "token": "test",
            "guild_id": "42", "channel": {"id": "20", "type": 0}, "attachment_size_limit": 1024,
            "member": dict(self.members[1], permissions=str(permissions.value)),
        }

    async def command(self, name, *, admin=True, **options):
        payload = self.payload(admin)
        payload["data"] = {"type": 1, "id": "5", "name": name, **options}
        inter = disnake.ApplicationCommandInteraction(state=self.state, data=payload)
        await self.bot.get_slash_command(name).invoke(inter)
        self.assertTrue(inter.response.is_done())

    async def click(self, action, value=None, *, admin=True):
        data = {"custom_id": f"admin:{action}", "component_type": 2}
        if value is not None:
            data.update(component_type=6 if action == "role" else 8, values=[str(value)])
        payload = dict(self.payload(admin), type=3, message=self.message, data=data)
        inter = disnake.MessageInteraction(state=self.state, data=payload)
        await self.cog.on_message_interaction(inter)
        self.assertTrue(inter.response.is_done())

    @property
    def grants(self):
        return [path for method, path, _ in self.requests if method == "PUT"]

    def member(self, user_id, *roles):
        return disnake.Member(
            guild=self.guild, state=self.state, data=member_data(user_id, *roles)
        )

    def assert_selections(self, panel, channel_id, role_id):
        for row, kind, expected in ((0, "channel", channel_id), (1, "role", role_id)):
            select = panel["components"][row]["components"][0]
            self.assertEqual(select["custom_id"], f"admin:{kind}")
            self.assertEqual(
                select.get("default_values", []),
                [{"type": kind, "id": expected}] if expected else [],
            )

    async def test_admin_panel_selects_persist_and_old_buttons_still_work_after_reload(self):
        await self.command("admin")
        panel = self.requests[-1][2]["data"]
        self.assertFalse(panel.get("flags", 0) & 64)
        self.assertEqual(panel["embeds"][0]["title"], "Настройки сервера")
        rows = [row["components"] for row in panel["components"]]
        self.assertEqual([row[0]["type"] for row in rows], [8, 6, 2, 2])
        self.assertTrue(rows[2][1]["disabled"])
        self.assertEqual(rows[1][0]["custom_id"], "admin:role")
        self.assert_selections(panel, None, None)
        await self.click("channel", 21)
        self.assertEqual(self.store.get(42), GuildConfig(21, 51, False))
        self.assertFalse(self.grants)
        await self.click("role", 51)
        self.assertEqual(self.grants, ["/guilds/42/members/11/roles/51"])
        self.assertEqual(self.requests[-1][2]["flags"] & 64, 64)
        self.assertIn("Выдано **1**", self.requests[-1][2]["content"])
        updates = [body for method, _, body in self.requests if method == "PATCH"]
        self.assertEqual(len(updates), 2)
        self.assert_selections(updates[0], 21, None)
        self.assert_selections(updates[1], 21, 51)
        self.assertIn("<#21>", updates[-1]["embeds"][0]["fields"][0]["value"])
        self.assertFalse(updates[-1]["components"][2]["components"][1]["disabled"])
        self.bot.guild_config = GuildConfigStore(self.path, GuildConfig())
        self.cog = Greetings(self.bot)
        self.assertEqual(self.bot.guild_config.get(42), GuildConfig(21, 51, True))
        self.assertEqual(self.bot.guild_config.get(43), GuildConfig())
        await self.click("refresh")
        self.assertEqual(self.requests[-1][2]["type"], 7)
        self.assert_selections(self.requests[-1][2]["data"], 21, 51)
        await self.click("test")
        self.assertEqual(self.requests[-2][1], "/channels/21/messages")
        self.assertEqual(self.requests[-2][2]["embeds"][0]["description"], "<@10>")
        self.assertEqual(len(self.grants), 1)
        await self.click("scan")
        self.assertIn("Проверено **7**", self.requests[-1][2]["content"])
        self.assertEqual(len(self.grants), 2)
        await self.click("role_off")
        self.assertEqual(self.bot.guild_config.get(42), GuildConfig(21, None, False))
        self.assert_selections(self.requests[-2][2], 21, None)
        await self.click("channel_off")
        self.assertEqual(self.bot.guild_config.get(42), GuildConfig())
        self.assert_selections(self.requests[-2][2], None, None)

    async def test_new_panel_reflects_saved_choices_and_omits_deleted_items(self):
        await self.store.update(42, welcome_channel_id=20, autorole_id=52, autorole_sync_enabled=True)
        await self.command("admin")
        self.assert_selections(self.requests[-1][2]["data"], 20, 52)
        await self.click("channel", 21)
        self.assert_selections(self.requests[-2][2], 21, 52)
        self.guild._remove_channel(self.guild.get_channel(21))
        self.guild._remove_role(52)
        await self.click("refresh")
        self.assert_selections(self.requests[-1][2]["data"], None, None)
        self.assertFalse(self.grants)

    async def test_hourly_check_grants_roles_without_sending_any_messages(self):
        await self.store.update(42, welcome_channel_id=21, autorole_sync_enabled=True)
        with (
            patch.object(self.bot, "is_ready", return_value=True),
            patch.object(self.cog.role_checks, "_current_loop", 1),
            self.assertLogs("bot.autorole", level="INFO") as logs,
        ):
            await self.cog.role_checks()
        self.assertIn("source=hourly", "\n".join(logs.output))
        self.assertEqual(
            [(method, path) for method, path, _ in self.requests],
            [("PUT", "/guilds/42/members/11/roles/51")],
        )

    async def test_manage_guild_alone_cannot_use_either_command_or_old_controls(self):
        for name in ("admin", "welcome"):
            command = self.bot.get_slash_command(name)
            self.assertTrue(command.body.default_member_permissions.administrator)
            with self.assertRaises(commands.CheckFailure):
                await self.command(name, admin=False)
            self.assertEqual(self.requests[-1][2]["data"]["flags"] & 64, 64)
        for action, value in (
            ("channel", 21), ("role", 51), ("scan", None), ("test", None),
            ("channel_off", None), ("role_off", None), ("refresh", None),
        ):
            await self.click(action, value, admin=False)
            data = self.requests[-1][2]["data"]
            self.assertIn("администраторам", data["content"])
            self.assertEqual(data["flags"] & 64, 64)
        self.assertFalse(self.path.exists())
        self.assertTrue(all(path.endswith("/callback") for _, path, _ in self.requests))

    async def test_legacy_defaults_only_grant_on_join_until_explicit_selection(self):
        await self.store.load_dump('{"42":{"autorole_id":51,"welcome_channel_id":21}}')
        with patch.object(self.bot, "is_ready", return_value=True):
            await self.cog.role_checks()
        await self.click("scan")
        await self.cog.on_member_update(self.member(11, 52), self.guild.get_member(11))
        self.assertFalse(self.grants)
        await self.cog.on_member_join(self.guild.get_member(12))
        await self.cog.on_member_join(self.guild.get_member(13))
        await self.cog.on_member_join(self.guild.get_member(14))
        self.assertEqual(self.grants, ["/guilds/42/members/12/roles/51"])
        posts = [body for _, path, body in self.requests if path == "/channels/21/messages"]
        self.assertEqual([p["embeds"][0]["description"] for p in posts], ["<@12>", "<@13>"])

    async def test_welcome_role_also_enables_scan_and_off_clears_it(self):
        await self.command(
            "welcome",
            options=[{"name": "role", "type": 1, "options": [
                {"name": "role", "type": 8, "value": "52"},
            ]}],
            resolved={"roles": {"52": role_data(52, 2)}},
        )
        self.assertEqual(self.store.get(42), GuildConfig(None, 52, True))
        self.assertEqual(self.grants, ["/guilds/42/members/11/roles/52"])
        self.assertIn("Выдано **1**", self.requests[-1][2]["content"])
        await self.command("welcome", options=[
            {"name": "off", "type": 1, "options": [{"name": "что", "type": 3, "value": "всё"}]},
        ])
        self.assertEqual(self.store.get(42), GuildConfig())
        await self.cog.on_member_join(self.member(23))
        self.assertEqual(len(self.grants), 1)

    async def test_only_removing_the_last_role_triggers_a_grant(self):
        await self.store.update(42, autorole_sync_enabled=True)
        await self.cog.on_member_update(self.member(12, 51, 52), self.member(12, 52))
        await self.cog.on_member_update(self.member(12, 52), self.member(12, 53))
        await self.cog.on_member_update(self.member(12), self.member(12))
        self.assertFalse(self.grants)
        await self.cog.on_member_update(self.member(12, 52), self.member(12))
        await self.cog.on_member_update(self.member(12), self.member(12, 51))
        self.assertEqual(self.grants, ["/guilds/42/members/12/roles/51"])

    async def test_guild_role_deletion_can_leave_members_without_a_role(self):
        await self.store.update(42, autorole_sync_enabled=True)
        self.guild._add_member(self.member(11, 51))
        await self.cog.on_guild_role_delete(self.guild._remove_role(52))
        self.assertEqual(self.grants, ["/guilds/42/members/12/roles/51"])
        with self.assertLogs("bot.cogs.greetings", level="WARNING"):
            await self.cog.on_guild_role_delete(self.guild._remove_role(51))
        self.assertEqual(len(self.grants), 1)
        await self.click("refresh")
        role = self.requests[-1][2]["data"]["embeds"][0]["fields"][1]
        self.assertIn("Роль не найдена", role["value"])

    async def test_startup_and_hourly_scan_include_members_missing_from_cache(self):
        await self.store.update(42, autorole_sync_enabled=True)
        self.guild._remove_member(self.guild.get_member(11))
        self.assertFalse(self.guild.chunked)
        self.assertEqual(self.cog.role_checks.hours, 1)
        with patch.object(self.bot, "is_ready", return_value=True):
            await self.cog.role_checks()
        self.assertEqual(self.requests[0][:2], ("GET", "/guilds/42/members"))
        self.assertEqual(self.grants, ["/guilds/42/members/11/roles/51"])
        self.members[2]["roles"] = ["51"]
        with patch.object(self.bot, "is_ready", return_value=True):
            await self.cog.role_checks()
        self.assertEqual(self.requests[-1][:2], ("GET", "/guilds/42/members"))
        self.assertEqual(len(self.grants), 1)

    async def test_ready_starts_one_immediate_scan_and_unload_cancels_the_loop(self):
        await self.store.update(42, autorole_sync_enabled=True)
        finished = asyncio.Event()
        original = self.cog.roles.scan

        async def scan(*args):
            result = await original(*args)
            finished.set()
            return result

        with (
            patch.object(self.bot, "is_ready", return_value=True),
            patch.object(self.cog.roles, "scan", side_effect=scan) as called,
        ):
            await self.cog.on_ready()
            task = self.cog.role_checks.get_task()
            await self.cog.on_ready()
            self.assertIs(task, self.cog.role_checks.get_task())
            await asyncio.wait_for(finished.wait(), 3)
            self.assertEqual(self.grants, ["/guilds/42/members/11/roles/51"])
            called.assert_awaited_once()
            self.assertEqual(called.await_args.args[-1], "startup")
            self.cog.cog_unload()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.cog.role_checks.is_running())

    async def test_incomplete_cache_uses_recent_roles_and_reports_listing_failures(self):
        await self.store.update(42, autorole_sync_enabled=True)
        self.guild._remove_member(self.guild.get_member(14))
        self.guild._add_member(self.member(11, 52))
        await self.click("scan")
        self.assertFalse(self.grants)
        with (
            patch.object(self.bot.http, "get_members", new=AsyncMock(side_effect=OSError("offline"))),
            self.assertLogs("bot.autorole", level="ERROR") as errors,
        ):
            await self.click("scan")
        self.assertIn("Cannot list members", errors.output[0])
        self.assertIn("Не удалось получить", self.requests[-1][2]["content"])
        self.assertFalse(self.grants)

    async def test_reject_unsafe_roles_and_unwritable_channels_before_saving(self):
        with self.assertLogs("bot.cogs.greetings", level="WARNING"):
            for role_id in (42, 50, 53, 54, 55, 999):
                await self.click("role", role_id)
                self.assertEqual(self.requests[-1][2]["data"]["flags"] & 64, 64)
            await self.click("channel", 999)
            with patch.object(
                disnake.TextChannel, "permissions_for",
                return_value=disnake.Permissions(view_channel=True, send_messages=True),
            ):
                await self.click("channel", 21)
            self.assertIn("Встраивать ссылки", self.requests[-1][2]["data"]["content"])
            with patch.object(
                disnake.Member, "guild_permissions", disnake.Permissions.none()
            ):
                await self.click("role", 51)
            self.assertIn("Управление ролями", self.requests[-1][2]["data"]["content"])
        self.assertFalse(self.grants)
        self.assertFalse(self.path.exists())

    async def test_write_failure_does_not_activate_role_or_change_backup(self):
        await self.store.update(42, welcome_channel_id=21)
        before = self.store.dumps()
        with (
            patch("bot.storage.os.replace", side_effect=OSError("disk full")),
            self.assertLogs("bot", level="ERROR") as errors,
        ):
            await self.click("role", 52)
        self.assertIn("disk full", "\n".join(errors.output))
        self.assertIn("не применены", self.requests[-1][2]["content"])
        self.assertFalse(self.grants)
        self.assertEqual(self.store.dumps(), before)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    async def test_grant_failure_does_not_block_greeting_or_next_member(self):
        await self.store.update(42, welcome_channel_id=21, autorole_sync_enabled=True)
        with (
            patch.object(self.bot.http, "add_role", new=AsyncMock(side_effect=OSError("offline"))),
            self.assertLogs("bot.autorole", level="ERROR") as errors,
        ):
            await self.cog.on_member_join(self.member(16))
            await self.click("scan")
        self.assertIn("guild=42 user=16 role=51", errors.output[0])
        self.assertIn("offline", errors.output[0])
        self.assertEqual(self.requests[0][:2], ("POST", "/channels/21/messages"))
        self.assertIn("Ошибок **1**", self.requests[-1][2]["content"])
        await self.cog.on_member_join(self.member(17))
        self.assertEqual(self.grants, ["/guilds/42/members/17/roles/51"])

    async def test_overlap_does_not_duplicate_grants_and_disabling_stops_scan(self):
        await self.store.update(42, autorole_sync_enabled=True)
        self.guild._add_member(self.member(16))
        self.members.append(member_data(16))
        started = asyncio.Event()
        resume = asyncio.Event()

        async def hold(*args, **kwargs):
            started.set()
            await resume.wait()

        with patch.object(self.bot.http, "add_role", new=AsyncMock(side_effect=hold)) as grant:
            async with asyncio.timeout(3):
                scan = asyncio.create_task(self.cog.roles.scan(self.guild, 100, "manual"))
                await started.wait()
                duplicate = await self.cog.roles.scan(self.guild, 101, "manual")
                self.assertIn("уже проверяю", duplicate.issue)
                member_id = grant.await_args.args[1]
                await self.cog.on_member_update(self.member(member_id, 52), self.member(member_id))
                await self.click("role_off")
                resume.set()
                result = await scan
        grant.assert_awaited_once()
        self.assertIn("остановлена", result.issue)
        self.assertEqual(result.assigned, 1)
