from __future__ import annotations

import asyncio
import logging
import time

import disnake
from disnake.ext import commands, tasks

from bot.bunker.cleanup import IDLE_SECONDS, IdleChannels, human_message
from bot.bunker.presentation import guide, player_page, private_card, roster
from bot.bunker.session import GameSession, JoinResult
from bot.bunker.story import random_scenario
from bot.bunker.views import LOBBY_BUTTONS, RevealView, VotingView, host_panel, lobby_buttons
from bot.client import VoidBot
from bot.diagnostics import log_interaction

logger = logging.getLogger(__name__)


def _box(title: str, rows: list[str]) -> str:
    body = "\n".join(f"║{row}" for row in rows)
    return f">>> ╔═══════════╗\n║{title}\n╠═══════════╣\n{body}\n╚═══════════╝"


class Bunker(commands.Cog):
    def __init__(self, bot: VoidBot) -> None:
        self.bot = bot
        self._sessions: dict[int, GameSession] = {}
        self._starting: set[int] = set()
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
        session = self._sessions.get(guild_id)
        if session is not None and session.channel.id == channel_id:
            self._sessions.pop(guild_id)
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

    @commands.slash_command(name="start-game", description="Начать игру «Бункер»")
    @commands.guild_only()
    async def start_game(self, inter: disnake.ApplicationCommandInteraction) -> None:
        if inter.guild_id in self._sessions or inter.guild_id in self._starting:
            await inter.response.send_message("Игра уже идёт", ephemeral=True)
            return

        guild = inter.guild
        assert guild is not None

        if not guild.me.guild_permissions.manage_channels:
            await inter.response.send_message(
                "Мне нужно право «Управление каналами», чтобы создать игровой канал",
                ephemeral=True,
            )
            return

        self._starting.add(guild.id)
        try:
            await self._create_game(inter, guild)
        finally:
            self._starting.discard(guild.id)

    async def _create_game(
        self,
        inter: disnake.ApplicationCommandInteraction,
        guild: disnake.Guild,
    ) -> None:
        await inter.response.defer()
        category = (
            inter.channel.category if isinstance(inter.channel, disnake.TextChannel) else None
        )
        started = time.monotonic()
        logger.info("Creating bunker channel request_id=%d guild=%d", inter.id, guild.id)
        channel = await guild.create_text_channel(
            self.bot.settings.bunker_channel_name,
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
        session = GameSession(guild.id, channel, inter.user.id)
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
        session.lobby_state = (0, 0, False)
        self._sessions[guild.id] = session
        logger.info(
            "Bunker invitation sent request_id=%d channel=%d message=%d image=%s elapsed_ms=%.0f",
            inter.id,
            channel.id,
            session.invitation.id,
            file is not None,
            (time.monotonic() - started) * 1000,
        )
        await inter.edit_original_response(
            f"Бункер открыт в {channel.mention}. Нажмите **«Присоединиться к игре»** под историей. "
            "Создателю доступна **«Панель ведущего»**."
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
        session = self._sessions.get(inter.guild_id)
        if (
            session is None
            or session.ending
            or session.channel.id != inter.channel_id
            or session.invitation is None
            or (custom_id in LOBBY_BUTTONS and session.invitation.id != inter.message.id)
        ):
            await inter.response.send_message(
                "Это приглашение больше не действует. Создай игру через /start-game.",
                ephemeral=True,
            )
            return "expired"

        _, action, *params = custom_id.split(":")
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
            await inter.response.send_message(**host_panel(), ephemeral=True)
            return "host_panel"
        if session.voting_active or session.reveal_round_active:
            await inter.response.send_message("Дождись завершения текущего этапа.", ephemeral=True)
            return "busy"
        if action == "round":
            if not session.alive_players:
                await inter.response.send_message("Сначала дождись игроков.", ephemeral=True)
                return "no_players"
            await self.open_round(inter, session)
        elif action == "vote":
            if len(session.alive_players) < 2:
                await inter.response.send_message(
                    "Для голосования нужно минимум два живых игрока.", ephemeral=True
                )
                return "too_few_players"
            await self.voting(inter, session)
        elif action == "end":
            session.end_confirmation = inter.message.id
            await inter.response.edit_message(**host_panel(confirm=True))
            return "confirmation_requested"
        elif action == "cancel":
            session.end_confirmation = None
            await inter.response.edit_message(**host_panel())
            return "cancelled"
        elif action == "confirm" and session.end_confirmation == inter.message.id:
            session.end_confirmation = None
            await self.end_game(inter, session)
        else:
            await inter.response.send_message("Открой панель заново.", ephemeral=True)
            return "expired"
        return "completed"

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
            state = (len(session.players), len(session.alive_players), session.join_closed)
            if invitation is None or state == session.lobby_state:
                return
            started = time.monotonic()
            try:
                await invitation.edit(
                    embeds=[*session.intro, roster(session)],
                    components=lobby_buttons(session.join_closed),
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
                    "Lobby updated request_id=%d message=%d total=%d alive=%d closed=%s elapsed_ms=%.0f",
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
        confirmation: str,
        prompt: str,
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
            await inter.response.send_message(confirmation, ephemeral=True)
            message = await session.channel.send(prompt, view=view)
        except Exception:
            logger.exception(
                "Round could not start, restoring previous entry state request_id=%d", inter.id
            )
            if view_type is RevealView:
                session.finish_reveal_round()
            else:
                session.finish_voting()
            raise

        logger.info(
            "Round published request_id=%d message=%d elapsed_ms=%.0f",
            inter.id,
            message.id,
            (time.monotonic() - started) * 1000,
        )
        # Close entry before the network call. The edit runs alongside the round timer.
        session.join_closed = True
        started = time.monotonic()
        try:
            await asyncio.gather(self._update_lobby(session, inter.id), asyncio.sleep(duration))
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
        title: str,
        rows: list[str],
        request_id: int,
    ) -> None:
        started = time.monotonic()
        logger.info(
            "Posting results request_id=%d channel=%d rows=%d",
            request_id,
            session.channel.id,
            len(rows),
        )
        batch: list[str] = []
        size = 0
        for row in rows:
            length = len(row.encode("utf-16-le")) // 2 + 2
            if batch and size + length > 1800:
                await session.channel.send(
                    _box(title, batch), allowed_mentions=disnake.AllowedMentions.none()
                )
                batch = []
                size = 0
            batch.append(row)
            size += length
        if batch:
            await session.channel.send(
                _box(title, batch), allowed_mentions=disnake.AllowedMentions.none()
            )
        logger.info(
            "Results posted request_id=%d elapsed_ms=%.0f",
            request_id,
            (time.monotonic() - started) * 1000,
        )

    async def open_round(self, inter: disnake.MessageInteraction, session: GameSession) -> None:
        duration = self.bot.settings.reveal_duration
        message = await self._run_round(
            inter,
            session,
            RevealView,
            duration,
            "Раунд открытия начат",
            f"Откройте одну из своих характеристик.\n"
            f"На это даётся {duration} секунд, иначе характеристика откроется случайно.",
        )

        rows: list[str] = []
        for player in session.finish_reveal_round():
            character = player.reveal_random()
            if character is not None:
                rows.append(
                    f"<@{player.id}> · **{character.title.removeprefix('║')}** · {character.value}"
                )
        try:
            await message.delete()
        except (disnake.HTTPException, OSError):
            logger.warning(
                "Cannot remove round prompt request_id=%d message=%d",
                inter.id,
                message.id,
                exc_info=True,
            )
        if rows:
            await self._announce(session, "Открыто по таймауту", rows, inter.id)

    async def voting(self, inter: disnake.MessageInteraction, session: GameSession) -> None:
        duration = self.bot.settings.voting_duration
        message = await self._run_round(
            inter,
            session,
            VotingView,
            duration,
            "Голосование начато",
            f"Начинаем голосование, отведено {duration} секунд.\nКто же не попадёт в бункер?",
        )
        loser = session.finish_voting()
        try:
            await message.edit(content="Голосование окончено", view=None)
        except (disnake.HTTPException, OSError):
            logger.warning(
                "Cannot remove voting buttons request_id=%d message=%d",
                inter.id,
                message.id,
                exc_info=True,
            )

        logger.info(
            "Voting finished request_id=%d channel=%d eliminated=%s alive=%d",
            inter.id,
            session.channel.id,
            loser.id if loser else None,
            len(session.alive_players),
        )
        if loser is None:
            await session.channel.send("Никто не проголосовал, никто не исключён")
        else:
            await asyncio.gather(
                session.channel.send(
                    f"🚪 <@{loser.id}> выбывает. Оставшиеся характеристики можно посмотреть в досье.",
                    components=[
                        disnake.ui.Button(
                            label="Открыть досье",
                            emoji="📂",
                            custom_id=f"bunker:dossier:{loser.id}",
                        )
                    ],
                    allowed_mentions=disnake.AllowedMentions.none(),
                ),
                self._update_lobby(session, inter.id),
            )

    async def end_game(self, inter: disnake.MessageInteraction, session: GameSession) -> None:
        session.ending = True
        survivors = [f"🥳 <@{player.id}>" for player in session.alive_players]
        try:
            await inter.response.edit_message(
                content="Игра завершена. Закрываю канал через 5 секунд.", components=[]
            )
            await self._announce(
                session, "Игра закончилась! Победили", survivors or ["никто"], inter.id
            )
        except Exception:
            session.ending = False
            logger.exception("Could not announce winners, keeping game request_id=%d", inter.id)
            raise
        self._sessions.pop(session.guild_id, None)
        logger.info(
            "Closing bunker request_id=%d channel=%d delay_s=5", inter.id, session.channel.id
        )
        await asyncio.sleep(5)
        try:
            await session.channel.delete(reason="Игра «Бункер» завершена")
        except (disnake.HTTPException, OSError):
            logger.warning(
                "Cannot close bunker, keeping cleanup timer request_id=%d channel=%d",
                inter.id,
                session.channel.id,
                exc_info=True,
            )
        else:
            await self.idle.forget(session.channel.id)
            logger.info("Bunker closed request_id=%d channel=%d", inter.id, session.channel.id)


def setup(bot: VoidBot) -> None:
    bot.add_cog(Bunker(bot))
