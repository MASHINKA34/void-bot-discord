from __future__ import annotations

import asyncio
import logging
import time

import aiohttp
import disnake
from disnake.ext import commands, tasks

from bot.bunker.cleanup import IDLE_SECONDS, IdleChannels, human_message
from bot.bunker.presentation import (
    GOLD,
    RED,
    final_card,
    guide,
    phase_card,
    player_page,
    private_card,
    roster,
    start_card,
    trait_label,
    vote_result,
)
from bot.bunker.session import CLOSE_DELAY, MAX_SESSIONS, MIN_PLAYERS, GameSession, JoinResult
from bot.bunker.story import random_scenario
from bot.bunker.views import LOBBY_BUTTONS, RevealView, VotingView, host_panel, lobby_buttons
from bot.client import VoidBot
from bot.diagnostics import log_interaction

logger = logging.getLogger(__name__)

NETWORK_ERRORS = (disnake.HTTPException, aiohttp.ClientError, OSError)


class Bunker(commands.Cog):
    def __init__(self, bot: VoidBot) -> None:
        self.bot = bot
        self._sessions: dict[int, GameSession] = {}
        self._starting: set[tuple[int, int]] = set()
        self.idle = IdleChannels(bot.settings.storage_path.with_suffix(".bunker.json"))

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.cleanup.is_running():
            logger.info("Starting bunker cleanup interval_s=60")
            self.cleanup.start()

    def cog_unload(self) -> None:
        logger.info("Stopping bunker cleanup")
        self.cleanup.cancel()

    @commands.Cog.listener()
    async def on_message(self, message: disnake.Message) -> None:
        if message.channel.id in self.idle.entries and human_message(message):
            await self.idle.touch(
                message.channel.id,
                message.author.id,
                message.id,
                "message",
                message.created_at.timestamp(),
            )

    @commands.Cog.listener()
    async def on_message_interaction(self, inter: disnake.MessageInteraction) -> None:
        # disnake dispatches this for lobby controls and for every View button.
        if inter.channel_id in self.idle.entries and not inter.user.bot:
            await self.idle.touch(
                inter.channel_id,
                inter.user.id,
                inter.id,
                "button",
                inter.created_at.timestamp(),
            )

    async def _forget(self, guild_id: int, channel_id: int) -> None:
        session = self._sessions.get(channel_id)
        if session is not None and session.guild_id == guild_id:
            session.ending = True
            self._sessions.pop(channel_id)
            logger.info(
                "Released bunker guild=%d channel=%d number=%d",
                guild_id,
                channel_id,
                session.number,
            )
        await self.idle.forget(channel_id)

    @tasks.loop(minutes=1)
    async def cleanup(self) -> None:
        if not self.bot.is_ready():
            logger.debug("Postponing idle check until Discord is ready")
            return
        started = time.monotonic()
        cutoff = time.time() - IDLE_SECONDS
        entries = list(self.idle.entries.values())
        logger.debug("Scanning bunker timers channels=%d cutoff=%d", len(entries), cutoff)
        for entry in entries:
            try:
                try:
                    removed = await self.idle.delete_if_idle(self.bot, entry, cutoff)
                except disnake.NotFound as error:
                    if error.code != 10003:
                        raise
                    logger.info(
                        "Tracked bunker already gone channel=%d", entry.channel_id, exc_info=True
                    )
                    removed = True
                if removed:
                    await self._forget(entry.guild_id, entry.channel_id)
            except Exception:
                logger.exception(
                    "Idle check failed, retry next minute guild=%d channel=%d",
                    entry.guild_id,
                    entry.channel_id,
                )
        logger.debug(
            "Bunker scan finished channels=%d elapsed_ms=%.0f",
            len(entries),
            (time.monotonic() - started) * 1000,
        )
        for session in list(self._sessions.values()):
            if session.lobby_state is None and session.invitation is not None:
                logger.info("Retrying pending lobby update channel=%d", session.channel.id)
                await self._update_lobby(session, session.invitation.id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: disnake.abc.GuildChannel) -> None:
        await self._forget(channel.guild.id, channel.id)

    @commands.slash_command(name="start-game", description="Создать лобби для игры «Бункер»")
    @commands.guild_only()
    async def start_game(self, inter: disnake.ApplicationCommandInteraction) -> None:
        guild = inter.guild
        assert guild is not None

        if not guild.me.guild_permissions.manage_channels:
            await inter.response.send_message(
                "Мне нужно право «Управление каналами», чтобы создать игровой канал",
                ephemeral=True,
            )
            return

        # Reserve a room before the first await so concurrent requests cannot take the same one.
        used = {s.number for s in self._sessions.values() if s.guild_id == guild.id}
        used.update(number for gid, number in self._starting if gid == guild.id)
        number = next((n for n in range(1, MAX_SESSIONS + 1) if n not in used), None)
        if number is None:
            logger.info(
                "Bunker limit reached request_id=%d guild=%d limit=%d",
                inter.id,
                guild.id,
                MAX_SESSIONS,
            )
            await inter.response.send_message(
                f"На сервере заняты все {MAX_SESSIONS} бункеров. Дождись закрытия одного из каналов.",
                ephemeral=True,
            )
            return
        self._starting.add((guild.id, number))
        try:
            await self._create_game(inter, guild, number)
        except Exception:
            logger.exception(
                "Could not create or confirm bunker request_id=%d guild=%d number=%d",
                inter.id,
                guild.id,
                number,
            )
            raise
        finally:
            self._starting.discard((guild.id, number))

    async def _create_game(
        self,
        inter: disnake.ApplicationCommandInteraction,
        guild: disnake.Guild,
        number: int,
    ) -> None:
        await inter.response.defer()
        category = (
            inter.channel.category if isinstance(inter.channel, disnake.TextChannel) else None
        )
        started = time.monotonic()
        logger.info(
            "Creating bunker channel request_id=%d guild=%d number=%d", inter.id, guild.id, number
        )
        channel = await guild.create_text_channel(
            f"{self.bot.settings.bunker_channel_name[:98]}-{number}",
            category=category,
            reason=f"Игра «Бункер», запустил {inter.user}",
        )

        logger.info(
            "Channel created, sending guide and invitation request_id=%d channel=%d elapsed_ms=%.0f",
            inter.id,
            channel.id,
            (time.monotonic() - started) * 1000,
        )
        await self.idle.register(guild.id, channel.id, inter.application_id, inter.id)
        session = GameSession(guild.id, channel, inter.user.id, number)
        settings = self.bot.settings
        scenario, file = random_scenario().to_message()
        session.intro = [
            guide(session.host_id, settings.reveal_duration, settings.voting_duration),
            scenario,
        ]
        started = time.monotonic()
        session.invitation = await channel.send(
            embeds=[*session.intro, roster(session)],
            file=file,
            components=lobby_buttons(False),
            allowed_mentions=disnake.AllowedMentions.none(),
        )
        session.lobby_state = (0, 0, 0, False)
        self._sessions[channel.id] = session
        logger.info(
            "Bunker invitation sent request_id=%d channel=%d message=%d image=%s elapsed_ms=%.0f",
            inter.id,
            channel.id,
            session.invitation.id,
            file is not None,
            (time.monotonic() - started) * 1000,
        )
        await inter.edit_original_response(
            f"Бункер №{number} открыт в {channel.mention}. Нажми **«Присоединиться к игре»** под историей. "
            f"Когда соберутся хотя бы {MIN_PLAYERS} игрока, ведущий сможет начать игру."
        )

    @commands.Cog.listener()
    async def on_button_click(self, inter: disnake.MessageInteraction) -> None:
        custom_id = inter.data.custom_id
        if not custom_id.startswith("bunker:"):
            return
        log_interaction(inter, custom_id, "received")
        try:
            result = await self._handle_button(inter, custom_id)
        except Exception as error:
            log_interaction(inter, custom_id, "failed", error)
            raise
        log_interaction(inter, custom_id, result)

    async def _handle_button(self, inter: disnake.MessageInteraction, custom_id: str) -> str:
        session = self._sessions.get(inter.channel_id)
        if (
            session is None
            or session.guild_id != inter.guild_id
            or session.invitation is None
            or (custom_id in LOBBY_BUTTONS and session.invitation.id != inter.message.id)
        ):
            await inter.response.send_message(
                "Это приглашение больше не действует. Создай игру через /start-game.",
                ephemeral=True,
            )
            return "expired"

        _, action, *params = custom_id.split(":")
        if session.ending and action not in {"card", "players", "page", "dossier"}:
            await inter.response.send_message(
                "Игра завершена. Канал скоро удалится.", ephemeral=True
            )
            return "finished"
        if action == "join":
            return await self._join(inter, session)
        if action in ("card", "dossier"):
            if action == "dossier":
                player = session.get(int(params[0])) if params and params[0].isdigit() else None
                if player is None or player.alive:
                    await inter.response.send_message("Досье недоступно.", ephemeral=True)
                    return "unavailable"
            else:
                player = session.get(inter.user.id)
                if player is None:
                    await inter.response.send_message(
                        "Сначала присоединись к игре.", ephemeral=True
                    )
                    return "not_joined"
            await inter.response.send_message(
                **private_card(player, text=self.bot.settings.text_cards), ephemeral=True
            )
            return "private_card"
        if action == "players":
            await inter.response.send_message(**player_page(session, 0), ephemeral=True)
            return "players"
        if action == "page" and params and params[0].isdigit():
            await inter.response.edit_message(**player_page(session, int(params[0])))
            return "page"

        if session.host_id != inter.user.id:
            await inter.response.send_message(
                f"Управлять игрой может только её создатель <@{session.host_id}>.", ephemeral=True
            )
            return "not_host"
        if action == "panel":
            await inter.response.send_message(**host_panel(session), ephemeral=True)
            return "host_panel"
        if session.busy or session.voting_active or session.reveal_round_active:
            await inter.response.send_message("Дождись завершения текущего этапа.", ephemeral=True)
            return "busy"

        # Claim the stage before acknowledging the click, including clicks from older panels.
        session.busy = True
        try:
            if session.won:
                # Only reachable when the previous winner announcement failed.
                await inter.response.defer(with_message=False)
                await self.end_game(inter, session)
                return "victory_republished"
            if action == "start":
                return await self._begin(inter, session)
            if action in ("round", "vote") and not session.seats:
                await inter.response.send_message(
                    "Сначала нажми «Начать игру» в панели ведущего.", ephemeral=True
                )
                return "not_started"
            if action == "round":
                await self.open_round(inter, session)
            elif action == "vote":
                await self.voting(inter, session)
            elif action == "end":
                session.end_confirmation = inter.message.id
                await inter.response.edit_message(**host_panel(session, confirm=True))
                return "confirmation_requested"
            elif action == "cancel":
                session.end_confirmation = None
                await inter.response.edit_message(**host_panel(session))
                return "confirmation_dismissed"
            elif action == "confirm" and session.end_confirmation == inter.message.id:
                session.end_confirmation = None
                await inter.response.edit_message(
                    embed=disnake.Embed(title="Игра отменена", color=RED), components=[]
                )
                await self.end_game(inter, session)
                return "cancelled"
            else:
                await inter.response.send_message("Открой панель заново.", ephemeral=True)
                return "expired"
            return "completed"
        finally:
            session.busy = False

    async def _begin(self, inter: disnake.MessageInteraction, session: GameSession) -> str:
        if session.seats:
            await inter.response.edit_message(**host_panel(session))
            return "already_started"
        count = len(session.players)
        if count < MIN_PLAYERS:
            await inter.response.send_message(
                f"Для старта нужны минимум {MIN_PLAYERS} игрока. Сейчас в лобби {count}.",
                ephemeral=True,
            )
            return "too_few_players"

        started = time.monotonic()
        session.begin()
        logger.info(
            "Starting bunker request_id=%d channel=%d players=%d seats=%d",
            inter.id,
            session.channel.id,
            count,
            session.seats,
        )
        try:
            await inter.response.defer(with_message=False)
            await session.channel.send(embed=start_card(session))
        except Exception:
            session.seats = 0
            logger.exception(
                "Game start failed, reopening lobby request_id=%d channel=%d",
                inter.id,
                session.channel.id,
            )
            await self._update_lobby(session, inter.id)
            if inter.response.is_done():
                await inter.edit_original_response(
                    content="Не удалось объявить старт. Набор открыт. Попробуй ещё раз.",
                    **host_panel(session),
                )
            raise
        logger.info(
            "Bunker started request_id=%d channel=%d players=%d seats=%d elapsed_ms=%.0f",
            inter.id,
            session.channel.id,
            count,
            session.seats,
            (time.monotonic() - started) * 1000,
        )
        await asyncio.gather(
            self._update_lobby(session, inter.id),
            inter.edit_original_response(content=None, **host_panel(session)),
        )
        return "started"

    async def _join(self, inter: disnake.MessageInteraction, session: GameSession) -> str:
        result, player = session.join(inter.user)
        if result is JoinResult.ALREADY_JOINED:
            await inter.response.send_message(
                "Ты уже в игре. Нажми «Моя карточка», чтобы посмотреть характеристики.",
                ephemeral=True,
            )
            return "already_joined"
        if result is JoinResult.CLOSED:
            await inter.response.send_message(
                "Набор закрыт. Дождись следующей партии.", ephemeral=True
            )
            return "closed"

        assert player is not None
        try:
            await inter.response.send_message(
                **private_card(player, text=self.bot.settings.text_cards), ephemeral=True
            )
        finally:
            await self._update_lobby(session, inter.id)
        return "joined"

    async def _update_lobby(self, session: GameSession, request_id: int) -> None:
        # Serialize edits and collapse bursts of simultaneous joins into one current roster.
        async with session.lobby_lock:
            invitation = session.invitation
            state = (
                len(session.players),
                len(session.alive_players),
                session.seats,
                session.ending,
            )
            if invitation is None or state == session.lobby_state:
                return
            started = time.monotonic()
            try:
                await invitation.edit(
                    embeds=[*session.intro, roster(session)],
                    components=lobby_buttons(session.join_closed, ending=session.ending),
                    allowed_mentions=disnake.AllowedMentions.none(),
                )
            except Exception:
                session.lobby_state = None
                logger.exception(
                    "Lobby update failed, retry next minute request_id=%d message=%d state=%s",
                    request_id,
                    invitation.id,
                    state,
                )
            else:
                session.lobby_state = state
                logger.info(
                    "Lobby updated request_id=%d message=%d total=%d alive=%d seats=%d ending=%s elapsed_ms=%.0f",
                    request_id,
                    invitation.id,
                    *state,
                    (time.monotonic() - started) * 1000,
                )

    async def _run_round(
        self,
        inter: disnake.MessageInteraction,
        session: GameSession,
        view_type: type[RevealView] | type[VotingView],
        duration: int,
    ) -> disnake.Message:
        started = time.monotonic()
        logger.info(
            "Starting %s request_id=%d channel=%d players=%d",
            view_type.__name__,
            inter.id,
            session.channel.id,
            len(session.alive_players),
        )
        session.end_confirmation = None
        if view_type is RevealView:
            session.start_reveal_round()
        else:
            session.start_voting()
        try:
            view = view_type(session, timeout=duration)
            await inter.response.defer(with_message=False)
            message = await session.channel.send(
                embed=phase_card(session, duration, voting=view_type is VotingView), view=view
            )
        except Exception:
            logger.exception("Round could not start, keeping roster locked request_id=%d", inter.id)
            if view_type is RevealView:
                session.finish_reveal_round()
                session.round_number -= 1
            else:
                session.finish_voting()
            if inter.response.is_done():
                await inter.edit_original_response(
                    content="Не удалось объявить этап. Попробуй ещё раз.", **host_panel(session)
                )
            raise

        logger.info(
            "Round published request_id=%d message=%d elapsed_ms=%.0f",
            inter.id,
            message.id,
            (time.monotonic() - started) * 1000,
        )
        started = time.monotonic()
        try:
            await asyncio.sleep(duration)
        finally:
            view.stop()
        logger.info(
            "Round timer finished request_id=%d elapsed_ms=%.0f",
            inter.id,
            (time.monotonic() - started) * 1000,
        )
        return message

    async def _announce(
        self,
        session: GameSession,
        rows: list[str],
        request_id: int,
        *,
        final: bool = False,
    ) -> None:
        started = time.monotonic()
        logger.info(
            "Posting results request_id=%d channel=%d rows=%d final=%s",
            request_id,
            session.channel.id,
            len(rows),
            final,
        )
        batches: list[list[str]] = [[]]
        separator = "  ·  " if final else "\n\n"
        size = 0
        for row in rows:
            length = len(row.encode("utf-16-le")) // 2 + len(separator)
            if size + length > 3600:
                batches.append([])
                size = 0
            batches[-1].append(row)
            size += length
        for index, batch in enumerate(batches, 1):
            if final:
                embed = final_card(session, separator.join(batch))
            else:
                embed = disnake.Embed(
                    title=f"⏳ Время вышло · Раунд {session.round_number}",
                    description=separator.join(batch),
                    color=GOLD,
                )
                embed.set_footer(text="Бот открыл по одной характеристике за тех, кто не успел")
            for attempt in (1, 2):
                try:
                    await session.channel.send(
                        embed=embed, allowed_mentions=disnake.AllowedMentions.none()
                    )
                    break
                except (aiohttp.ClientConnectionError, OSError):
                    if attempt == 2:
                        logger.exception(
                            "Results unavailable request_id=%d page=%d attempt=2/2",
                            request_id,
                            index,
                        )
                        raise
                    logger.warning(
                        "Could not post results request_id=%d page=%d attempt=1/2 retry_s=2",
                        request_id,
                        index,
                        exc_info=True,
                    )
                    await asyncio.sleep(2)
            logger.debug("Results sent request_id=%d page=%d/%d", request_id, index, len(batches))
        logger.info(
            "Results posted request_id=%d elapsed_ms=%.0f",
            request_id,
            (time.monotonic() - started) * 1000,
        )

    async def open_round(self, inter: disnake.MessageInteraction, session: GameSession) -> None:
        message = await self._run_round(
            inter, session, RevealView, self.bot.settings.reveal_duration
        )
        rows: list[str] = []
        for player in session.finish_reveal_round():
            character = player.reveal_random()
            if character is not None:
                rows.append(
                    f"<@{player.id}>\n{trait_label(character.title)} · **{character.value}**"
                )
        if session.ending:
            return
        try:
            await message.delete()
        except NETWORK_ERRORS:
            logger.warning(
                "Cannot remove round prompt request_id=%d message=%d",
                inter.id,
                message.id,
                exc_info=True,
            )
        if rows:
            await self._announce(session, rows, inter.id)

    async def voting(self, inter: disnake.MessageInteraction, session: GameSession) -> None:
        message = await self._run_round(
            inter, session, VotingView, self.bot.settings.voting_duration
        )
        loser = session.finish_voting()
        if session.ending:
            return
        logger.info(
            "Voting finished request_id=%d channel=%d eliminated=%s alive=%d seats=%d won=%s",
            inter.id,
            session.channel.id,
            loser.id if loser else None,
            len(session.alive_players),
            session.seats,
            session.won,
        )
        buttons = []
        if loser is not None:
            buttons.append(
                disnake.ui.Button(
                    label="Открыть досье",
                    emoji="📂",
                    custom_id=f"bunker:dossier:{loser.id}",
                )
            )
        result = vote_result(session, loser)
        try:
            try:
                await message.edit(embed=result, components=buttons)
            except NETWORK_ERRORS:
                logger.warning(
                    "Cannot update voting prompt, publishing result separately request_id=%d message=%d",
                    inter.id,
                    message.id,
                    exc_info=True,
                )
                await session.channel.send(embed=result, components=buttons)
        finally:
            if session.won:
                await self.end_game(inter, session)
            elif loser is not None:
                await self._update_lobby(session, inter.id)

    async def end_game(self, inter: disnake.MessageInteraction, session: GameSession) -> None:
        session.ending = True
        channel_id = session.channel.id
        winners = [f"<@{player.id}>" for player in session.alive_players] if session.won else []
        try:
            await self._announce(session, winners, inter.id, final=True)
        except Exception:
            session.ending = False
            logger.exception(
                "Cannot post closing notice, keeping channel request_id=%d channel=%d",
                inter.id,
                channel_id,
            )
            raise
        logger.info(
            "Closing bunker request_id=%d channel=%d winners=%d delay_s=%d",
            inter.id,
            channel_id,
            len(winners),
            CLOSE_DELAY,
        )
        # A slow lobby edit must not delay the announced countdown.
        await asyncio.gather(
            self._update_lobby(session, inter.id), self._close_after_delay(session, inter.id)
        )

    async def _close_after_delay(self, session: GameSession, request_id: int) -> None:
        started = time.monotonic()
        channel_id = session.channel.id
        await asyncio.sleep(CLOSE_DELAY)
        if self._sessions.get(channel_id) is not session:
            logger.info("Bunker already removed request_id=%d channel=%d", request_id, channel_id)
            return
        try:
            reason = "Победа в «Бункере»" if session.won else "Игра «Бункер» отменена ведущим"
            await session.channel.delete(reason=reason)
        except NETWORK_ERRORS:
            logger.warning(
                "Cannot close bunker, keeping cleanup timer request_id=%d channel=%d",
                request_id,
                channel_id,
                exc_info=True,
            )
            self._sessions.pop(channel_id, None)
        else:
            await self._forget(session.guild_id, channel_id)
            logger.info(
                "Bunker closed request_id=%d channel=%d elapsed_ms=%.0f",
                request_id,
                channel_id,
                (time.monotonic() - started) * 1000,
            )


def setup(bot: VoidBot) -> None:
    bot.add_cog(Bunker(bot))
