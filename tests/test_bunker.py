from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import disnake

from bot.bunker.session import JoinResult
from bot.bunker.story import SCENARIOS, Scenario
from bot.bunker.views import JOIN_BUTTON_ID, VotingView
from bot.cogs.bunker import Bunker


def interaction(user_id: int, action="join", *, channel_id: int = 20, message_id: int = 30):
    return SimpleNamespace(
        id=100 + user_id,
        application_id=50,
        guild_id=10,
        channel_id=channel_id,
        channel=SimpleNamespace(id=channel_id),
        message=SimpleNamespace(id=message_id),
        data=SimpleNamespace(custom_id=f"bunker:{action}"),
        created_at=disnake.utils.utcnow(),
        user=SimpleNamespace(id=user_id, display_name=f"Player{user_id}", bot=False),
        response=SimpleNamespace(
            send_message=AsyncMock(),
            edit_message=AsyncMock(),
            defer=AsyncMock(),
            is_done=lambda: True,
        ),
        edit_original_response=AsyncMock(),
    )


class BunkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        bot = MagicMock()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        bot.settings = SimpleNamespace(
            storage_path=Path(directory.name) / "guilds.json",
            text_cards=False,
            bunker_channel_name="game",
            reveal_duration=21,
            voting_duration=43,
        )
        bot.user.id = 50
        self.bunker = Bunker(bot)
        self.invitation = SimpleNamespace(id=30, edit=AsyncMock())
        self.channel = SimpleNamespace(
            id=20, mention="<#20>", send=AsyncMock(return_value=self.invitation), delete=AsyncMock()
        )
        host = interaction(1)
        host.guild = MagicMock(id=10)
        host.guild.me.guild_permissions.manage_channels = True
        host.guild.create_text_channel = AsyncMock(return_value=self.channel)
        story = Scenario("Катастрофа", "Пепел закрыл солнце", 0x112233)
        with patch("bot.cogs.bunker.random_scenario", return_value=story):
            await Bunker.start_game.callback(self.bunker, host)
        self.post = self.channel.send.await_args.kwargs
        self.channel.send = AsyncMock(
            return_value=SimpleNamespace(id=31, delete=AsyncMock(), edit=AsyncMock())
        )
        self.session = self.bunker._sessions[10]

    async def click(self, user_id, action, **kwargs):
        click = interaction(user_id, action, **kwargs)
        await self.bunker.on_button_click(click)
        return click

    async def test_guide_precedes_story_even_without_image(self):
        guide, story, roster = self.post["embeds"]
        self.assertEqual(story.title, "Катастрофа")
        self.assertIsNone(self.post["file"])
        text = guide.description + "\n".join(field.value for field in guide.fields)
        self.assertIn("Игроки · 0", roster.title)
        self.assertIn("<@1>", text)
        self.assertIn("Только создатель", text)
        self.assertIn("2 часа", guide.footer.text)
        self.assertNotIn("/join", text)
        self.assertIn("21 с", text)
        self.assertIn("43 с", text)
        buttons = [b for row in self.post["components"] for b in row]
        self.assertEqual(
            [b.custom_id for b in buttons],
            [JOIN_BUTTON_ID, "bunker:card", "bunker:players", "bunker:panel"],
        )
        button = buttons[0]
        self.assertEqual(button.label, "Присоединиться к игре")
        self.assertEqual(button.style, disnake.ButtonStyle.success)
        self.assertFalse(button.disabled)

    async def test_double_click_only_creates_one_player_and_one_public_notice(self):
        first, second = interaction(1), interaction(1)
        await asyncio.gather(*(self.bunker.on_button_click(i) for i in (first, second)))
        self.assertEqual(len(self.session.players), 1)
        self.channel.send.assert_not_awaited()
        self.invitation.edit.assert_awaited_once()
        roster = self.invitation.edit.await_args.kwargs["embeds"][-1]
        self.assertEqual(roster.description, "<@1>")
        self.assertIn("Игроки · 1", roster.title)
        for click in (first, second):
            self.assertTrue(click.response.send_message.await_args.kwargs["ephemeral"])
        self.assertIn("уже в игре", second.response.send_message.await_args.args[0])

    async def test_expired_invitation_cannot_join_current_game(self):
        for click in (interaction(1, channel_id=44), interaction(1, message_id=45)):
            await self.bunker.on_button_click(click)
            self.assertIn("не действует", click.response.send_message.await_args.args[0])
            self.assertTrue(click.response.send_message.await_args.kwargs["ephemeral"])
        self.assertFalse(self.session.players)
        self.bunker._sessions.clear()
        click = interaction(1)
        await self.bunker.on_button_click(click)
        self.assertIn("не действует", click.response.send_message.await_args.args[0])

    async def check_first_round(self, action):
        await self.bunker.on_button_click(interaction(1))
        await self.bunker.on_button_click(interaction(2))
        self.invitation.edit.reset_mock()
        with patch("bot.cogs.bunker.asyncio.sleep", new=AsyncMock()):
            await self.click(1, action)
        self.invitation.edit.assert_awaited_once()
        button = self.invitation.edit.await_args.kwargs["components"][0][0]
        self.assertTrue(button.disabled)
        self.assertEqual(button.label, "Набор закрыт")
        self.assertFalse(self.session.reveal_round_active or self.session.voting_active)
        late = interaction(3)
        await self.bunker.on_button_click(late)
        self.assertIn("Набор закрыт", late.response.send_message.await_args.args[0])
        self.assertTrue(late.response.send_message.await_args.kwargs["ephemeral"])
        self.assertIsNone(self.session.get(3))

    async def test_first_reveal_closes_entry_permanently(self):
        await self.check_first_round("round")

    async def test_first_vote_closes_entry_permanently(self):
        await self.check_first_round("vote")

    async def test_rejected_vote_and_failed_round_keep_entry_open(self):
        await self.bunker.on_button_click(interaction(1))
        self.invitation.edit.reset_mock()
        await self.click(1, "vote")
        self.assertEqual(self.session.join(interaction(2).user)[0], JoinResult.JOINED)
        self.channel.send.side_effect = TimeoutError("test timeout")
        with (
            self.assertLogs("bot.cogs.bunker", level="ERROR"),
            self.assertLogs("bot.diagnostics", level="ERROR") as logs,
            self.assertRaises(TimeoutError),
        ):
            await self.click(1, "round")
        self.assertIn("action=bunker:round status=failed request_id=101", logs.output[0])
        self.assertIn("test timeout", logs.output[0])
        self.invitation.edit.assert_not_awaited()
        self.assertEqual(self.session.join(interaction(3).user)[0], JoinResult.JOINED)

    async def test_failed_button_edit_does_not_allow_late_players(self):
        self.invitation.edit.side_effect = TimeoutError("test timeout")
        with self.assertLogs("bot.cogs.bunker", level="ERROR"):
            await self.check_first_round("round")
        self.invitation.edit.side_effect = None
        await self.bunker.cleanup()
        self.assertEqual(self.invitation.edit.await_count, 2)
        self.assertTrue(self.invitation.edit.await_args.kwargs["components"][0][0].disabled)

    async def test_host_can_lead_without_joining_and_controls_are_private(self):
        await self.click(2, "join")
        panel = await self.click(1, "panel")
        response = panel.response.send_message.await_args.kwargs
        self.assertTrue(response["ephemeral"])
        self.assertEqual(
            [b.custom_id for b in response["components"]],
            ["bunker:round", "bunker:vote", "bunker:end"],
        )
        self.assertIsNone(self.session.get(1))
        for action in ("panel", "round", "vote", "end", "confirm", "cancel"):
            click = await self.click(2, action)
            self.assertIn("создатель", click.response.send_message.await_args.args[0])
            self.assertTrue(click.response.send_message.await_args.kwargs["ephemeral"])
        self.channel.send.assert_not_awaited()
        self.channel.delete.assert_not_awaited()
        with patch("bot.cogs.bunker.asyncio.sleep", new=AsyncMock()):
            await self.click(1, "round")
        self.assertEqual(self.session.get(2).revealed_count, 1)

    async def test_end_requires_same_panel_confirmation_and_honours_cancel(self):
        await self.click(1, "confirm", message_id=50)
        request = await self.click(1, "end", message_id=55)
        self.assertIn("удалится", request.response.edit_message.await_args.kwargs["content"])
        await self.click(1, "confirm", message_id=50)
        await self.click(1, "cancel", message_id=55)
        await self.click(1, "confirm", message_id=55)
        self.channel.delete.assert_not_awaited()
        await self.click(1, "end", message_id=55)
        with patch("bot.cogs.bunker.asyncio.sleep", new=AsyncMock()) as wait:
            await self.click(1, "confirm", message_id=55)
        wait.assert_awaited_once_with(5)
        self.channel.delete.assert_awaited_once()
        self.assertFalse(self.bunker._sessions)
        self.assertFalse(self.bunker.idle.entries)

    async def test_vote_dossier_is_private_and_eliminated_host_keeps_controls(self):
        await self.click(1, "join")
        await self.click(2, "join")
        player = self.session.get(1)
        hidden = next(iter(player.characters.values()))
        hidden.value = "private-value"
        forbidden = await self.click(2, "dossier:1")
        self.assertIn("недоступно", forbidden.response.send_message.await_args.args[0])

        async def vote(_):
            view = self.channel.send.await_args.kwargs["view"]
            await view.children[0].callback(interaction(2))

        with patch("bot.cogs.bunker.asyncio.sleep", side_effect=vote):
            await self.click(1, "vote")
        self.assertFalse(player.alive)
        result = self.channel.send.await_args
        self.assertNotIn(hidden.value, result.args[0])
        button = result.kwargs["components"][0]
        self.assertEqual(button.custom_id, "bunker:dossier:1")
        self.assertEqual(button.label, "Открыть досье")
        roster = self.invitation.edit.await_args.kwargs["embeds"][-1]
        self.assertIn("1 из 2", roster.title)
        self.assertIn("~~<@1>~~", roster.description)
        click = await self.click(3, "dossier:1", message_id=89)
        response = click.response.send_message.await_args.kwargs
        self.assertTrue(response["ephemeral"])
        self.assertIn(hidden.value, str(response["embed"].to_dict()))
        panel = await self.click(1, "panel")
        self.assertTrue(panel.response.send_message.await_args.kwargs["components"])

    async def test_private_card_and_paged_list_never_share_hidden_values(self):
        await asyncio.gather(*(self.click(i, "join") for i in range(1, 7)))
        lobby = self.invitation.edit.await_args.kwargs["embeds"][-1]
        self.assertIn("Игроки · 6", lobby.title)
        for i in range(1, 7):
            self.assertIn(f"<@{i}>", lobby.description)
        player = self.session.get(1)
        public, hidden, *_ = player.characters.values()
        public.value, hidden.value = "public-value", "private-value"
        public.reveal()
        card = (await self.click(1, "card")).response.send_message.await_args.kwargs
        self.assertTrue(card["ephemeral"])
        self.assertIn(hidden.value, str(card["embed"].to_dict()))
        self.assertIn("1 из 10", card["embed"].footer.text)
        listing = (await self.click(2, "players")).response.send_message.await_args.kwargs
        self.assertTrue(listing["ephemeral"])
        self.assertIn(public.value, str(listing["embed"].to_dict()))
        self.assertNotIn(hidden.value, str(listing["embed"].to_dict()))
        self.assertEqual(listing["components"][0].custom_id, "bunker:page:1")
        second = (await self.click(2, "page:1")).response.edit_message.await_args.kwargs
        self.assertIn("Player6", str(second["embed"].to_dict()))
        self.bunker.bot.settings.text_cards = True
        text = (await self.click(1, "card")).response.send_message.await_args.kwargs
        self.assertEqual(text["content"], player.card(full=True))
        self.assertTrue(text["ephemeral"])

    async def test_large_vote_one_ballot_across_pages_and_old_page_expires(self):
        for i in range(1, 31):
            self.session.join(interaction(i).user)
        self.session.start_voting()
        first = VotingView(self.session, timeout=30)
        self.assertEqual(len(first.children), 25)
        click = interaction(1)
        await first.children[-1].callback(click)
        response = click.response.send_message.await_args.kwargs
        self.assertTrue(response["ephemeral"])
        second = response["view"]
        self.assertEqual(second.children[-1].label, "Player30")
        await second.children[-1].callback(interaction(1))
        duplicate = interaction(1)
        await first.children[1].callback(duplicate)
        self.assertIn("уже проголосовали", duplicate.response.send_message.await_args.args[0])
        self.assertEqual(self.session.finish_voting().id, 30)
        self.session.start_voting()
        stale = interaction(2)
        await second.children[0].callback(stale)
        self.assertIn("окончено", stale.response.send_message.await_args.args[0])
        self.assertIsNone(self.session.finish_voting())

    async def test_new_stories_fit_discord_with_large_roster(self):
        from bot.bunker.presentation import roster

        self.assertGreaterEqual(len(SCENARIOS), 5)
        for i in range(300):
            self.session.join(SimpleNamespace(id=10**18 + i))
        for scenario in SCENARIOS:
            story, file = scenario.to_message()
            if file:
                file.close()
            self.assertNotIn("Эмбед", story.title)
            self.session.intro[1] = story
            lobby = roster(self.session)
            self.assertIn("ещё", lobby.description)
            self.assertLessEqual(len(lobby.description), 4096)
            self.assertLessEqual(sum(map(len, self.session.intro)) + len(lobby), 6000)
