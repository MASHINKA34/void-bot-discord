from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

import disnake

from bot.bunker.character import CHARACTER_POOL
from bot.bunker.presentation import GOLD, RED, TEAL, reveal_card, trait_label
from bot.bunker.session import CLOSE_DELAY, MIN_PLAYERS, GameSession, VoteResult
from bot.diagnostics import log_interaction

JOIN_BUTTON_ID = "bunker:join"
LOBBY_BUTTONS = {JOIN_BUTTON_ID, "bunker:card", "bunker:players", "bunker:panel"}


def join_button(*, closed: bool = False) -> disnake.ui.Button:
    return disnake.ui.Button(
        custom_id=JOIN_BUTTON_ID,
        label="Набор закрыт" if closed else "Присоединиться к игре",
        emoji="🔒" if closed else "🚪",
        style=disnake.ButtonStyle.danger if closed else disnake.ButtonStyle.success,
        disabled=closed,
    )


def lobby_buttons(closed: bool, *, ending: bool = False) -> list[list[disnake.ui.Button]]:
    return [
        [
            join_button(closed=closed),
            disnake.ui.Button(custom_id="bunker:card", label="Моя карточка", emoji="🪪"),
        ],
        [
            disnake.ui.Button(custom_id="bunker:players", label="Игроки", emoji="👥"),
            disnake.ui.Button(
                custom_id="bunker:panel",
                label="Панель ведущего",
                emoji="🔑",
                style=disnake.ButtonStyle.primary,
                disabled=ending,
            ),
        ],
    ]


def host_panel(session: GameSession, *, confirm: bool = False) -> dict:
    if confirm:
        return {
            "embed": disnake.Embed(
                title="🛑 Отменить игру?",
                description=(
                    "Победителей не будет. Канал со всей перепиской удалится "
                    f"через **{CLOSE_DELAY} секунд**."
                ),
                color=RED,
            ),
            "components": [
                disnake.ui.Button(
                    custom_id="bunker:confirm",
                    label="Да, отменить игру",
                    style=disnake.ButtonStyle.danger,
                ),
                disnake.ui.Button(custom_id="bunker:cancel", label="Вернуться"),
            ],
        }
    if session.seats:
        description = (
            f"Мест в бункере **{session.seats}**. Выбери следующий этап, когда все будут готовы."
        )
        controls = [
            disnake.ui.Button(
                custom_id="bunker:round",
                label="Открыть раунд",
                emoji="⏱️",
                style=disnake.ButtonStyle.success,
            ),
            disnake.ui.Button(
                custom_id="bunker:vote",
                label="Голосование",
                emoji="🗳️",
                style=disnake.ButtonStyle.primary,
            ),
        ]
    else:
        description = (
            f"Для старта нужны минимум **{MIN_PLAYERS} игрока**. "
            "Начни игру, когда все присоединятся. Это закроет набор."
        )
        controls = [
            disnake.ui.Button(
                custom_id="bunker:start",
                label="Начать игру",
                emoji="▶️",
                style=disnake.ButtonStyle.success,
            )
        ]
    controls.append(
        disnake.ui.Button(
            custom_id="bunker:end",
            label="Отменить игру",
            style=disnake.ButtonStyle.danger,
        )
    )
    return {
        "embed": disnake.Embed(
            title=f"🔑 Панель ведущего · Бункер №{session.number}",
            description=description,
            color=TEAL if session.seats else GOLD,
        ),
        "components": controls,
    }


_VOTE_MESSAGES = {
    VoteResult.NOT_IN_GAME: "Вы не в игре или выбыли",
    VoteResult.ALREADY_VOTED: "Вы уже проголосовали",
    VoteResult.SELF_VOTE: "Нельзя голосовать за себя",
    VoteResult.INVALID_TARGET: "Этот игрок не участвует в голосовании",
}

Callback = Callable[[disnake.MessageInteraction], Coroutine[Any, Any, None]]


class _GameView(disnake.ui.View):
    session: GameSession

    def _add_button(self, button: disnake.ui.Button, callback: Callback) -> None:
        async def handle(inter: disnake.MessageInteraction) -> None:
            log_interaction(inter, type(self).__name__, "received")
            if (
                self.session.ending
                or not self.session.seats
                or inter.channel_id != self.session.channel.id
                or inter.guild_id != self.session.guild_id
            ):
                await inter.response.send_message("Этот этап недоступен.", ephemeral=True)
                log_interaction(inter, type(self).__name__, "inactive")
                return
            await callback(inter)
            log_interaction(inter, type(self).__name__, "completed")

        button.callback = handle
        self.add_item(button)

    async def on_error(
        self, error: Exception, item: disnake.ui.Item, interaction: disnake.MessageInteraction
    ) -> None:
        log_interaction(interaction, type(self).__name__, "failed", error)


class RevealView(_GameView):
    def __init__(self, session: GameSession, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.session = session
        for title in CHARACTER_POOL:
            button = disnake.ui.Button(
                label=trait_label(title),
                style=disnake.ButtonStyle.success,
            )
            self._add_button(button, self._make_callback(title))

    def _make_callback(self, title: str) -> Callback:
        async def callback(interaction: disnake.MessageInteraction) -> None:
            if self.is_finished() or not self.session.reveal_round_active:
                await interaction.response.send_message("Раунд уже окончен.", ephemeral=True)
                return
            player = self.session.get(interaction.user.id)
            if player is None or not player.alive:
                await interaction.response.send_message(
                    "Ты не в игре или уже выбыл.", ephemeral=True
                )
                return
            if self.session.has_revealed_this_round(player):
                await interaction.response.send_message(
                    "В этом раунде вы уже открыли характеристику", ephemeral=True
                )
                return

            character = player.reveal(title)
            if character is None:
                await interaction.response.send_message(
                    embed=disnake.Embed(
                        title=trait_label(title),
                        description="Характеристика уже открыта. Выбери другую.",
                        color=GOLD,
                    ),
                    ephemeral=True,
                )
                return

            self.session.mark_revealed(player)
            await interaction.response.send_message(
                embed=reveal_card(player, character, self.session.round_number),
                allowed_mentions=disnake.AllowedMentions.none(),
            )

        return callback


class VotingView(_GameView):
    def __init__(self, session: GameSession, timeout: float, offset: int = 0) -> None:
        super().__init__(timeout=timeout)
        self.session = session
        self.vote_number = session.vote_number
        players = session.alive_players
        more = len(players) > offset + 25
        for player in players[offset : offset + (24 if more else 25)]:
            button = disnake.ui.Button(
                label=player.name[:80],
                style=disnake.ButtonStyle.secondary,
            )
            self._add_button(button, self._make_callback(player.id))
        if more:

            async def next_page(inter: disnake.MessageInteraction) -> None:
                if await self._expired(inter):
                    return
                await inter.response.send_message(
                    f"Кандидаты с места №{offset + 25}",
                    view=VotingView(session, timeout, offset + 24),
                    ephemeral=True,
                )

            self._add_button(
                disnake.ui.Button(label="Ещё кандидаты", style=disnake.ButtonStyle.primary),
                next_page,
            )

    async def _expired(self, inter: disnake.MessageInteraction) -> bool:
        if (
            self.is_finished()
            or not self.session.voting_active
            or self.session.vote_number != self.vote_number
        ):
            await inter.response.send_message("Голосование окончено.", ephemeral=True)
            return True
        return False

    def _make_callback(self, target_id: int) -> Callback:
        async def callback(interaction: disnake.MessageInteraction) -> None:
            if await self._expired(interaction):
                return
            result = self.session.register_vote(interaction.user.id, target_id)
            if result is not VoteResult.ACCEPTED:
                await interaction.response.send_message(_VOTE_MESSAGES[result], ephemeral=True)
                return
            target = self.session.get(target_id)
            name = target.name if target else "игрока"
            await interaction.response.send_message(f"Вы проголосовали за {name}", ephemeral=True)

        return callback
