from __future__ import annotations

import logging
from math import ceil

import disnake

from bot.bunker.player import Player
from bot.bunker.session import GameSession

logger = logging.getLogger(__name__)

GOLD = 0xFFB547
TEAL = 0x32C5A2
RED = 0xE56B62
PAGE_SIZE = 4


def guide(host_id: int, reveal_seconds: int, vote_seconds: int) -> disnake.Embed:
    embed = disnake.Embed(
        title="☢️ Бункер · Памятка игрока",
        description=(
            "Мест на всех не хватит. Убеди остальных, что без тебя группе не выжить.\n\n"
            "Нажми **«Присоединиться к игре»** под историей. "
            "**«Моя карточка»** покажет твои данные только тебе. "
            "Кнопка **«Игроки»** покажет, кто что уже раскрыл."
        ),
        color=GOLD,
    )
    embed.add_field(
        name="🔑 Ведущий",
        value=(
            f"Партию создал <@{host_id}>. Только создатель управляет игрой через "
            "**«Панель ведущего»**. Он может играть или только вести. "
            "Выбывание не лишает его управления."
        ),
        inline=False,
    )
    embed.add_field(
        name="⏱️ Как проходит игра",
        value=(
            f"**Раунд · {reveal_seconds} с** - открой одну характеристику. "
            "Если не успеешь, её выберет бот.\n"
            f"**Голосование · {vote_seconds} с** - выбери, кто выбывает. "
            "У каждого один голос, за себя голосовать нельзя. "
            "Досье выбывшего можно открыть под итогом.\n"
            "**Завершить игру** - ведущий объявляет победителей и закрывает канал."
        ),
        inline=False,
    )
    embed.set_footer(
        text="Набор закроется с первым раундом или голосованием. "
        "Через 2 часа без сообщений людей и игровых действий канал удалится."
    )
    return embed


def roster(session: GameSession) -> disnake.Embed:
    players = list(session.players.values())
    alive = len(session.alive_players)
    title = (
        f"В игре {alive} из {len(players)} · Набор закрыт"
        if session.join_closed
        else f"Игроки · {len(players)}  |  Набор открыт"
    )
    # Reserve room for the heading and the overflow hint in a three-embed message.
    budget = min(3900, 6000 - sum(len(embed) for embed in session.intro) - 160)
    rows = []
    for player in players:
        row = f"<@{player.id}>" if player.alive else f"~~<@{player.id}>~~"
        budget -= len(row) + 5
        if budget < 0:
            break
        rows.append(row)
    if len(players) > len(rows):
        rows.append(f"ещё {len(players) - len(rows)} в «Игроках»")
    return disnake.Embed(
        title=f"👥 {title}",
        description="  ·  ".join(rows) or "Здесь появятся участники. Займи первое место!",
        color=GOLD if session.join_closed else TEAL,
    )


def private_card(player: Player, *, text: bool = False) -> dict:
    logger.debug(
        "Rendering private card player=%d alive=%s revealed=%d text=%s",
        player.id,
        player.alive,
        player.revealed_count,
        text,
    )
    if text:
        return {"content": player.card(full=True)}

    title = "Личная карточка" if player.alive else "Досье выбывшего"
    embed = disnake.Embed(
        title=f"{title} · {disnake.utils.escape_markdown(player.name)}",
        color=TEAL if player.alive else RED,
    )
    avatar = getattr(player.user, "display_avatar", None)
    if avatar:
        embed.set_thumbnail(url=avatar.url)

    profile, skills, supplies = [], [], []
    for character in player.characters.values():
        label = character.title.split(" ", 1)[-1].replace("Професcия", "Профессия")
        if "багаж" in label.lower():
            group = supplies
        elif label in {"Пол", "Гендер", "Ориентация", "Характер"}:
            group = profile
        else:
            group = skills
        marker = "🟢" if character.revealed else "▫️"
        group.append(f"{marker} **{label}**  ·  {character.value}")

    for heading, lines in (
        ("🛠️ Навыки и состояние", skills),
        ("🪪 О персонаже", profile),
        ("🎒 Снаряжение", supplies),
    ):
        if lines:
            embed.add_field(name=heading, value="\n".join(lines), inline=False)
    count = f"{player.revealed_count} из {len(player.characters)}"
    embed.set_footer(
        text=f"Открыто {count}  •  🟢 видят все  •  ▫️ скрыто"
        if player.alive
        else f"До выбывания открыто {count}  •  Всё досье видно только тебе"
    )
    return {"embed": embed}


def player_page(session: GameSession, page: int) -> dict:
    players = list(session.players.values())
    pages = max(1, ceil(len(players) / PAGE_SIZE))
    page = min(max(0, page), pages - 1)
    start = page * PAGE_SIZE
    embed = disnake.Embed(
        title=f"👥 Игроки · {len(session.alive_players)} из {len(players)} в игре",
        description="Раскрытые характеристики" if players else "Ещё никто не присоединился.",
        color=GOLD,
    )
    for number, player in enumerate(players[start : start + PAGE_SIZE], start + 1):
        values = [str(c).removeprefix("║") for c in player.characters.values() if c.revealed]
        name = disnake.utils.escape_markdown(player.name)
        embed.add_field(
            name=f"{number:02} · {name}" + ("" if player.alive else " · выбыл"),
            value="\n".join(values) or "Пока ничего не открыто",
            inline=False,
        )
    buttons = []
    if pages > 1:
        embed.set_footer(text=f"Страница {page + 1} из {pages}")
        for target, label in ((page - 1, "Назад"), (page + 1, "Дальше")):
            if 0 <= target < pages:
                buttons.append(disnake.ui.Button(label=label, custom_id=f"bunker:page:{target}"))
    return {"embed": embed, "components": buttons}
