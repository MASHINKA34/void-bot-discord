from __future__ import annotations

import logging
from math import ceil

import disnake

from bot.bunker.character import Character
from bot.bunker.player import Player
from bot.bunker.session import CLOSE_DELAY, MIN_PLAYERS, GameSession

logger = logging.getLogger(__name__)

GOLD = 0xFFB547
TEAL = 0x32C5A2
RED = 0xE56B62
VIOLET = 0xA18AEF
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
            f"**«Панель ведущего»**. Когда соберутся хотя бы {MIN_PLAYERS} игрока, "
            "ведущий нажимает **«Начать игру»** и закрывает набор. "
            "Играет по желанию и сохраняет управление после выбывания."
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
            "Досье выбывшего можно открыть под итогом."
        ),
        inline=False,
    )
    embed.add_field(
        name="🏆 Как победить",
        value=(
            "Мест в бункере хватит на половину участников с округлением вверх. "
            "Например, из пяти спасутся трое. Когда мест хватит на всех оставшихся, они победят."
        ),
        inline=False,
    )
    embed.set_footer(
        text=f"Канал удалится через {CLOSE_DELAY} секунд после победы или отмены "
        "либо через 2 часа без сообщений людей и игровых действий."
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
    if session.ending:
        title = "Игра окончена" if session.won else "Игра отменена"
    # Reserve room for the heading and the overflow hint in a three-embed message.
    budget = min(3900, 6000 - sum(len(embed) for embed in session.intro) - 230)
    rows = []
    for player in players:
        row = f"<@{player.id}>" if player.alive else f"~~<@{player.id}>~~"
        budget -= len(row) + 5
        if budget < 0:
            break
        rows.append(row)
    if len(players) > len(rows):
        rows.append(f"ещё {len(players) - len(rows)} в «Игроках»")
    embed = disnake.Embed(
        title=f"👥 {title}",
        description="  ·  ".join(rows) or "Здесь появятся участники. Займи первое место!",
        color=GOLD if session.join_closed else TEAL,
    )
    if session.seats:
        embed.set_footer(
            text=f"Бункер №{session.number}  •  Мест {session.seats}  •  Осталось игроков {alive}"
        )
    elif not session.ending:
        embed.set_footer(
            text=f"Минимум для старта · {MIN_PLAYERS} игрока"
            if len(players) < MIN_PLAYERS
            else "Ведущий может начать игру"
        )
    return embed


def start_card(session: GameSession) -> disnake.Embed:
    embed = disnake.Embed(
        title=f"☢️ Бункер №{session.number} · Игра началась",
        description="Набор закрыт. Убеди остальных, что именно тебе стоит отдать место.",
        color=TEAL,
    )
    embed.add_field(name="👥 Участники", value=f"**{len(session.players)}**")
    embed.add_field(name="🚪 Места в бункере", value=f"**{session.seats}**")
    embed.set_footer(text="Ведущий выбирает следующий этап в своей панели")
    return embed


def trait_label(title: str) -> str:
    return title.removeprefix("║").replace("Професcия", "Профессия")


def reveal_card(player: Player, character: Character, round_number: int) -> disnake.Embed:
    embed = disnake.Embed(
        title=trait_label(character.title),
        description=f"**{character.value}**",
        color=TEAL,
    )
    avatar = getattr(player.user, "display_avatar", None)
    embed.set_author(name=player.name, icon_url=avatar.url if avatar else None)
    embed.set_footer(
        text=f"Раунд {round_number}  •  Открыто {player.revealed_count} из {len(player.characters)}"
    )
    return embed


def phase_card(session: GameSession, duration: int, *, voting: bool) -> disnake.Embed:
    if voting:
        title = f"🗳️ Голосование {session.vote_number} · {duration} с"
        description = (
            "Кто останется за дверью бункера? Выбери одного игрока. За себя голосовать нельзя."
        )
    else:
        title = f"⏱️ Раунд {session.round_number} · {duration} с"
        description = (
            "Выбери одну характеристику, которую увидят все. Если не успеешь, её откроет бот."
        )
    embed = disnake.Embed(title=title, description=description, color=VIOLET if voting else GOLD)
    embed.set_footer(text=f"В игре {len(session.alive_players)}  •  Мест в бункере {session.seats}")
    return embed


def vote_result(session: GameSession, loser: Player | None) -> disnake.Embed:
    if loser is None:
        return disnake.Embed(
            title="🗳️ Никто не выбыл",
            description="Голосов нет. Все остаются в игре.",
            color=VIOLET,
        )
    embed = disnake.Embed(
        title="🚪 Решение принято",
        description=f"<@{loser.id}> выбывает. Нажми **«Открыть досье»**, чтобы увидеть все характеристики.",
        color=RED,
    )
    embed.set_footer(text=f"В игре {len(session.alive_players)}  •  Мест в бункере {session.seats}")
    return embed


def final_card(session: GameSession, winners: str = "") -> disnake.Embed:
    if session.won:
        embed = disnake.Embed(
            title=f"🏆 Бункер №{session.number} · Победа!",
            description=f"**В бункере спаслись**\n{winners}",
            color=GOLD,
        )
        embed.set_footer(text=f"Спаслись {session.seats} из {len(session.players)} участников")
    else:
        embed = disnake.Embed(
            title=f"🛑 Бункер №{session.number} · Игра отменена",
            description="Ведущий остановил партию. Победителей нет.",
            color=RED,
        )
    embed.add_field(
        name="⏳ Закрытие канала",
        value=f"Канал удалится через **{CLOSE_DELAY} секунд** вместе с перепиской.",
        inline=False,
    )
    return embed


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
        values = [
            f"{trait_label(c.title)} · {c.value}" for c in player.characters.values() if c.revealed
        ]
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
