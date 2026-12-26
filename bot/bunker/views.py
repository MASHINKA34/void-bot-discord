from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

import disnake

from bot.bunker.character import CHARACTER_POOL
from bot.bunker.session import GameSession, VoteResult
from bot.diagnostics import log_interaction

JOIN_BUTTON_ID = "bunker:join"
LOBBY_BUTTONS = {JOIN_BUTTON_ID, "bunker:card", "bunker:players", "bunker:panel"}


def join_button(*, closed: bool = False) -> disnake.ui.Button:
    return disnake.ui.Button(
        custom_id=JOIN_BUTTON_ID,
        label="Набор закрыт" if closed else "Присоединиться к игре",
        emoji="🔒" if closed else "🚪",
        style=disnake.ButtonStyle.secondary if closed else disnake.ButtonStyle.success,
        disabled=closed,
    )


def lobby_buttons(closed: bool) -> list[list[disnake.ui.Button]]:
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
            ),
        ],
    ]


def host_panel(*, confirm: bool = False) -> dict:
    if confirm:
        return {
            "content": "Завершить игру? Через 5 секунд канал удалится со всей перепиской.",
            "components": [
                disnake.ui.Button(
                    custom_id="bunker:confirm",
                    label="Да, завершить и удалить канал",
                    style=disnake.ButtonStyle.danger,
                ),
                disnake.ui.Button(custom_id="bunker:cancel", label="Отмена"),
            ],
        }
    return {
        "content": "**🔑 Панель ведущего**\nВыбери следующий этап, когда все будут готовы.",
        "components": [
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
            disnake.ui.Button(
                custom_id="bunker:end",
                label="Завершить игру",
                style=disnake.ButtonStyle.danger,
            ),
        ],
    }


_VOTE_MESSAGES = {
    VoteResult.NOT_IN_GAME: "Вы не в игре или выбыли",
    VoteResult.ALREADY_VOTED: "Вы уже проголосовали",
    VoteResult.SELF_VOTE: "Нельзя голосовать за себя",
    VoteResult.INVALID_TARGET: "Этот игрок не участвует в голосовании",
}

Callback = Callable[[disnake.MessageInteraction], Coroutine[Any, Any, None]]


def _frame(text: str) -> str:
    return f">>> ╔══════════╗\n║{text}\n╚══════════╝"


class _GameView(disnake.ui.View):
    def _add_button(self, button: disnake.ui.Button, callback: Callback) -> None:
        async def handle(inter: disnake.MessageInteraction) -> None:
            log_interaction(inter, type(self).__name__, "received")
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
                label=title.removeprefix("║"),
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
                await interaction.response.send_message("__**Вы не в игре**__", ephemeral=True)
                return
            if self.session.has_revealed_this_round(player):
                await interaction.response.send_message(
                    "В этом раунде вы уже открыли характеристику", ephemeral=True
                )
                return

            character = player.reveal(title)
            if character is None:
                await interaction.response.send_message(
                    _frame(f"***{player.name}*** ══➧ {title} __**уже открыто**__"),
                    ephemeral=True,
                )
                return

            self.session.mark_revealed(player)
            await interaction.response.send_message(
                _frame(f"***{player.name}*** ══➧ {character.title}: __**{character.value}**__")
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
