from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import disnake

from bot.bunker.session import CLOSE_DELAY, MAX_SESSIONS, MIN_PLAYERS, GameSession, JoinResult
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
        self.session = self.bunker._sessions[20]
        host.guild.create_text_channel.assert_awaited_once()
        self.assertEqual(host.guild.create_text_channel.await_args.args[0], "game-1")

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
        self.assertIn("Начать игру", text)
        self.assertIn("округлением вверх", text)
        self.assertIn("30 секунд", guide.footer.text)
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

    async def start(self, count=3):
        for uid in range(1, count + 1):
            await self.click(uid, "join")
        return await self.click(1, "start", message_id=77)

    async def test_start_rejects_small_group_and_all_premature_rounds(self):
        self.assertEqual(MIN_PLAYERS, 3)
        for count in range(3):
            if count:
                await self.click(count, "join")
            start = await self.click(1, "start")
            self.assertIn("минимум 3", start.response.send_message.await_args.args[0])
            self.assertFalse(self.session.join_closed)
            for action in ("round", "vote"):
                early = await self.click(1, action)
                self.assertIn("Начать игру", early.response.send_message.await_args.args[0])
        await self.click(3, "join")
        await self.click(1, "round")
        await self.click(1, "vote")
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.session.seats, 0)
        self.assertFalse(any(p.revealed_count for p in self.session.alive_players))

    async def test_start_freezes_roster_and_seats_once(self):
        click = await self.start(5)
        self.assertEqual(self.session.seats, 3)
        self.assertIn("Игра началась", self.channel.send.await_args.kwargs["embed"].title)
        panel = click.edit_original_response.await_args.kwargs
        self.assertEqual(
            [b.custom_id for b in panel["components"]],
            ["bunker:round", "bunker:vote", "bunker:end"],
        )
        self.assertIn("Мест 3", self.invitation.edit.await_args.kwargs["embeds"][-1].footer.text)
        await self.click(1, "start", message_id=78)
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.session.seats, 3)

    async def check_first_round(self, action):
        for uid in range(1, 4):
            await self.click(uid, "join")
        self.invitation.edit.reset_mock()
        await self.click(1, "start")
        self.invitation.edit.assert_awaited_once()
        button = self.invitation.edit.await_args.kwargs["components"][0][0]
        self.assertTrue(button.disabled)
        self.assertEqual(button.label, "Набор закрыт")
        self.assertEqual(button.style, disnake.ButtonStyle.danger)
        with patch("bot.cogs.bunker.asyncio.sleep", new=AsyncMock()):
            await self.click(1, action)
        self.assertFalse(self.session.reveal_round_active or self.session.voting_active)
        late = await self.click(4, "join")
        self.assertIn("Набор закрыт", late.response.send_message.await_args.args[0])
        self.assertTrue(late.response.send_message.await_args.kwargs["ephemeral"])
        self.assertIsNone(self.session.get(4))

    async def test_first_reveal_keeps_entry_closed_and_uses_timeout_embed(self):
        await self.check_first_round("round")
        card = self.channel.send.await_args.kwargs["embed"]
        self.assertIn("Время вышло", card.title)
        self.assertNotIn("║", str(card.to_dict()))
        self.assertEqual(card.description.count("Пол"), 3)
        self.assertEqual(self.session.seats, 2)

    async def test_first_vote_without_votes_keeps_entry_closed_and_does_not_finish(self):
        await self.check_first_round("vote")
        card = self.channel.send.return_value.edit.await_args.kwargs["embed"]
        self.assertIn("Никто не выбыл", card.title)
        self.assertEqual(len(self.session.alive_players), 3)
        self.channel.delete.assert_not_awaited()

    async def test_rejected_vote_and_failed_start_keep_entry_open(self):
        await self.click(1, "join")
        await self.click(1, "vote")
        for uid in (2, 3):
            self.assertEqual(self.session.join(interaction(uid).user)[0], JoinResult.JOINED)
        self.channel.send.side_effect = TimeoutError("test timeout")
        with self.assertLogs("bot", level="ERROR"), self.assertRaises(TimeoutError):
            await self.click(1, "start")
        self.assertFalse(self.session.busy)
        self.assertEqual(self.session.join(interaction(4).user)[0], JoinResult.JOINED)
        self.assertFalse(self.invitation.edit.await_args.kwargs["components"][0][0].disabled)

    async def test_failed_round_keeps_started_game_locked(self):
        await self.start()
        self.invitation.edit.reset_mock()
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
        self.assertFalse(self.session.reveal_round_active or self.session.busy)
        self.assertEqual(self.session.join(interaction(4).user)[0], JoinResult.CLOSED)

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
        await self.click(3, "join")
        await self.click(4, "join")
        panel = await self.click(1, "panel")
        response = panel.response.send_message.await_args.kwargs
        self.assertTrue(response["ephemeral"])
        self.assertEqual(
            [b.custom_id for b in response["components"]],
            ["bunker:start", "bunker:end"],
        )
        self.assertIsNone(self.session.get(1))
        for action in ("panel", "start", "round", "vote", "end", "confirm", "cancel"):
            click = await self.click(2, action)
            self.assertIn("создатель", click.response.send_message.await_args.args[0])
            self.assertTrue(click.response.send_message.await_args.kwargs["ephemeral"])
        self.channel.send.assert_not_awaited()
        self.channel.delete.assert_not_awaited()
        await self.click(1, "start")
        self.assertIsNone(self.session.get(1))
        with patch("bot.cogs.bunker.asyncio.sleep", new=AsyncMock()):
            await self.click(1, "round")
        self.assertEqual(self.session.get(2).revealed_count, 1)

    async def test_end_requires_same_panel_confirmation_and_honours_cancel(self):
        await self.click(1, "confirm", message_id=50)
        request = await self.click(1, "end", message_id=55)
        self.assertIn(
            "удалится", request.response.edit_message.await_args.kwargs["embed"].description
        )
        await self.click(1, "confirm", message_id=50)
        await self.click(1, "cancel", message_id=55)
        await self.click(1, "confirm", message_id=55)
        self.channel.delete.assert_not_awaited()
        await self.click(1, "end", message_id=55)
        with patch("bot.cogs.bunker.asyncio.sleep", new=AsyncMock()) as wait:
            await self.click(1, "confirm", message_id=55)
        wait.assert_awaited_once_with(30)
        notice = self.channel.send.await_args.kwargs["embed"]
        self.assertIn("Игра отменена", notice.title)
        self.assertIn("Победителей нет", notice.description)
        self.assertIn("30 секунд", notice.fields[0].value)
        self.channel.delete.assert_awaited_once()
        self.assertFalse(self.bunker._sessions)
        self.assertFalse(self.bunker.idle.entries)

    async def test_vote_dossier_is_private_and_eliminated_host_keeps_controls(self):
        await self.start(4)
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
        result = self.channel.send.return_value.edit.await_args
        self.assertNotIn(hidden.value, str(result.kwargs["embed"].to_dict()))
        button = result.kwargs["components"][0]
        self.assertEqual(button.custom_id, "bunker:dossier:1")
        self.assertEqual(button.label, "Открыть досье")
        roster = self.invitation.edit.await_args.kwargs["embeds"][-1]
        self.assertIn("3 из 4", roster.title)
        self.assertIn("~~<@1>~~", roster.description)
        click = await self.click(3, "dossier:1", message_id=89)
        response = click.response.send_message.await_args.kwargs
        self.assertTrue(response["ephemeral"])
        self.assertIn(hidden.value, str(response["embed"].to_dict()))
        panel = await self.click(1, "panel")
        self.assertTrue(panel.response.send_message.await_args.kwargs["components"])

    async def test_slow_lobby_edit_cannot_delay_closure_after_notice_retry(self):
        await self.click(1, "end", message_id=55)
        deleted = asyncio.Event()

        async def hold_edit(**kwargs):
            await deleted.wait()

        async def delete(**kwargs):
            deleted.set()

        self.channel.send.side_effect = [TimeoutError("temporary network issue"), self.invitation]
        self.invitation.edit.side_effect = hold_edit
        self.channel.delete.side_effect = delete
        with (
            patch("bot.cogs.bunker.asyncio.sleep", new=AsyncMock()) as wait,
            self.assertLogs("bot.cogs.bunker", level="WARNING") as logs,
        ):
            await asyncio.wait_for(self.click(1, "confirm", message_id=55), timeout=2)
        self.assertIn("attempt=1/2", logs.output[0])
        self.assertEqual([x.args[0] for x in wait.await_args_list], [2, 30])
        self.channel.delete.assert_awaited_once()

    async def test_auto_win_after_exact_eliminations_keeps_dossier_until_deletion(self):
        self.assertEqual(CLOSE_DELAY, 30)
        await self.start(5)
        self.assertEqual(self.session.seats, 3)
        other = GameSession(10, SimpleNamespace(id=21, delete=AsyncMock()), 1, number=2)
        self.bunker._sessions[21] = other
        waits = []

        async def vote_or_countdown(seconds):
            waits.append(seconds)
            if seconds == 43:
                view = self.channel.send.await_args.kwargs["view"]
                await view.children[-1].callback(interaction(1))
                return
            self.assertEqual(seconds, 30)
            self.channel.delete.assert_not_awaited()
            self.assertTrue(self.session.ending)
            dossier = await self.click(2, "dossier:4", message_id=89)
            response = dossier.response.send_message.await_args.kwargs
            self.assertTrue(response["ephemeral"])
            self.assertIn("Досье выбывшего", response["embed"].title)
            for action in ("round", "vote", "start", "end", "join"):
                click = await self.click(1, action)
                self.assertIn("завершена", click.response.send_message.await_args.args[0])

        with patch("bot.cogs.bunker.asyncio.sleep", side_effect=vote_or_countdown):
            await self.click(1, "vote")
            self.assertFalse(self.session.won)
            self.assertEqual(self.session.seats, 3)
            self.channel.delete.assert_not_awaited()
            await self.click(1, "vote")
        self.assertEqual(waits, [43, 43, 30])
        self.assertTrue(self.session.won)
        result = self.channel.send.await_args.kwargs["embed"]
        self.assertIn("Победа", result.title)
        self.assertIn("30 секунд", result.fields[0].value)
        for uid in (1, 2, 3):
            self.assertIn(f"<@{uid}>", result.description)
        for uid in (4, 5):
            self.assertNotIn(f"<@{uid}>", result.description)
        self.channel.delete.assert_awaited_once()
        other.channel.delete.assert_not_awaited()
        self.assertEqual(self.bunker._sessions, {21: other})
        self.assertNotIn(20, self.bunker.idle.entries)

    async def test_capacity_is_rounded_up_and_fixed(self):
        for count, expected in ((3, 2), (4, 2), (5, 3), (6, 3), (7, 4), (8, 4), (21, 11)):
            session = GameSession(10, self.channel, 1)
            for uid in range(count):
                session.join(SimpleNamespace(id=uid))
            session.begin()
            self.assertEqual(session.seats, expected)
            for uid in range(count - 1, expected - 1, -1):
                self.assertFalse(session.won)
                session.start_voting()
                session.register_vote(0, uid)
                self.assertEqual(session.finish_voting().id, uid)
            self.assertTrue(session.won)
            self.assertEqual(session.seats, expected)
            with self.assertRaises(ValueError):
                session.start_voting()

    async def test_double_start_and_cross_channel_buttons_cannot_mix_games(self):
        from bot.bunker.views import RevealView

        for uid in (1, 2, 3):
            await self.click(uid, "join")
        gate = asyncio.Event()
        active = asyncio.Event()

        async def hold(**kwargs):
            active.set()
            await gate.wait()

        self.channel.send.side_effect = hold
        task = asyncio.create_task(self.click(1, "start"))
        await asyncio.wait_for(active.wait(), timeout=2)
        try:
            for action in ("start", "round", "vote"):
                click = await self.click(1, action)
                self.assertIn("Дождись", click.response.send_message.await_args.args[0])
            self.assertEqual(self.session.join(interaction(4).user)[0], JoinResult.CLOSED)
        finally:
            gate.set()
            await task
        self.channel.send.assert_awaited_once()
        self.session.start_reveal_round()
        view = RevealView(self.session, timeout=30)
        wrong = interaction(1, channel_id=21)
        await view.children[0].callback(wrong)
        self.assertTrue(wrong.response.send_message.await_args.kwargs["ephemeral"])
        self.assertEqual(self.session.get(1).revealed_count, 0)
        right = interaction(1)
        await view.children[0].callback(right)
        card = right.response.send_message.await_args.kwargs["embed"]
        self.assertIn("Пол", card.title)
        self.assertEqual(card.author.name, "Player1")
        self.assertNotIn("║", str(card.to_dict()))
        self.assertEqual(self.session.get(1).revealed_count, 1)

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
        self.session.begin()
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

    async def test_five_per_server_including_concurrent_requests_and_reuse(self):
        self.assertEqual(MAX_SESSIONS, 5)
        await self.bunker._forget(10, 20)
        created = []
        gate = asyncio.Event()
        all_pending = asyncio.Event()

        async def create(name, **kwargs):
            cid = 100 + len(created)
            invitation = SimpleNamespace(id=cid + 100, edit=AsyncMock())
            channel = SimpleNamespace(
                id=cid,
                name=name,
                mention=f"<#{cid}>",
                guild=SimpleNamespace(id=10),
                send=AsyncMock(return_value=invitation),
            )
            created.append(channel)
            if len(created) == 5:
                all_pending.set()
            await gate.wait()
            return channel

        async def request(guild_id=10):
            host = interaction(1)
            host.guild_id = guild_id
            host.guild = MagicMock(id=guild_id)
            host.guild.me.guild_permissions.manage_channels = True
            host.guild.create_text_channel = AsyncMock(side_effect=create)
            await Bunker.start_game.callback(self.bunker, host)
            return host

        story = Scenario("Тест", "Описание", 123)
        with patch("bot.cogs.bunker.random_scenario", return_value=story):
            pending = [asyncio.create_task(request()) for _ in range(5)]
            try:
                await asyncio.wait_for(all_pending.wait(), timeout=2)
                sixth = await asyncio.wait_for(request(), timeout=2)
                self.assertIn("заняты все 5", sixth.response.send_message.await_args.args[0])
                sixth.guild.create_text_channel.assert_not_awaited()
            finally:
                gate.set()
                await asyncio.gather(*pending)
            self.assertEqual([c.name for c in created], [f"game-{n}" for n in range(1, 6)])
            self.assertEqual(len(self.bunker._sessions), 5)
            self.assertFalse(self.bunker._starting)
            again = await request()
            again.guild.create_text_channel.assert_not_awaited()
            await request(11)
            self.assertEqual(created[-1].name, "game-1")
            self.assertEqual(self.bunker._sessions[105].guild_id, 11)

            await self.click(7, "join", channel_id=100, message_id=200)
            await self.click(8, "join", channel_id=101, message_id=201)
            wrong = await self.click(7, "join", channel_id=101, message_id=200)
            self.assertIn("не действует", wrong.response.send_message.await_args.args[0])
            self.assertEqual(set(self.bunker._sessions[100].players), {7})
            self.assertEqual(set(self.bunker._sessions[101].players), {8})
            await self.bunker.on_guild_channel_delete(created[1])
            self.assertNotIn(101, self.bunker.idle.entries)
            await request()
            self.assertEqual(created[-1].name, "game-2")
            self.assertEqual(len(self.bunker._sessions), 6)
            self.assertEqual(set(self.bunker._sessions[100].players), {7})

    async def test_failed_creation_releases_reservation(self):
        host = interaction(1)
        host.guild = MagicMock(id=10)
        host.guild.me.guild_permissions.manage_channels = True
        host.guild.create_text_channel = AsyncMock(side_effect=TimeoutError("test creation"))
        with self.assertLogs("bot.cogs.bunker", level="ERROR"), self.assertRaises(TimeoutError):
            await Bunker.start_game.callback(self.bunker, host)
        self.assertFalse(self.bunker._starting)
        self.assertEqual(self.bunker._sessions, {20: self.session})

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
