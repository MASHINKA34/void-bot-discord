from __future__ import annotations

import datetime as dt
import logging
import random
import time
from typing import Literal

import disnake
from disnake.ext import commands, tasks

from bot.autorole import NETWORK_ERRORS, Autoroles, role_issue
from bot.client import VoidBot
from bot.config import DATA_DIR
from bot.diagnostics import log_interaction
from bot.welcome_editor import (
    DESCRIPTION_LIMIT,
    FORM_PREFIX,
    PREVIEW_PREFIX,
    WelcomeEditor,
    render_text,
)
from bot.welcome_panel import admin_panel, channel_issue, settings_embed

logger = logging.getLogger(__name__)


def _load_gifs() -> tuple[str, ...]:
    path = DATA_DIR / "welcome_gifs.txt"
    started = time.monotonic()
    logger.debug("Loading welcome GIFs path=%s", path)
    if not path.is_file():
        logger.warning("Welcome GIFs missing path=%s, using plain welcome embeds", path)
        return ()
    lines = path.read_text(encoding="utf-8").splitlines()
    gifs = tuple(line.strip() for line in lines if line.strip())
    logger.info(
        "Welcome GIFs loaded path=%s count=%d elapsed_ms=%.0f",
        path, len(gifs), (time.monotonic() - started) * 1000,
    )
    return gifs


class Greetings(commands.Cog):
    def __init__(self, bot: VoidBot) -> None:
        self.bot = bot
        self.gifs = _load_gifs()
        self.roles = Autoroles(bot.guild_config)
        self.editor = WelcomeEditor(bot.guild_config, self._build_embed, self._announce)

    async def cog_load(self) -> None:
        if self.bot.is_ready():
            await self.on_ready()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.role_checks.is_running():
            logger.info("Starting member role checks interval_s=3600")
            self.role_checks.start()
        else:
            logger.debug("Member role checks already running after reconnect")

    def cog_unload(self) -> None:
        logger.info("Stopping member role checks")
        self.role_checks.cancel()

    @tasks.loop(hours=1)
    async def role_checks(self) -> None:
        if not self.bot.is_ready():
            logger.warning("Skipping role checks while Discord is disconnected")
            return
        started = time.monotonic()
        job_id = time.time_ns()
        source = "hourly" if self.role_checks.current_loop else "startup"
        logger.info(
            "Checking server roles job_id=%d source=%s guilds=%d",
            job_id, source, len(self.bot.guilds),
        )
        checked = skipped = errors = 0
        for guild in self.bot.guilds:
            config = self.bot.guild_config.get(guild.id)
            if guild.unavailable or not config.autorole_sync_enabled or not config.autorole_id:
                skipped += 1
                logger.debug(
                    "Skipping role scan job_id=%d guild=%d unavailable=%s enabled=%s role=%s",
                    job_id, guild.id, guild.unavailable,
                    config.autorole_sync_enabled, config.autorole_id,
                )
                continue
            try:
                result = await self.roles.scan(guild, job_id, source)
                checked += 1
                if result.failed or result.issue:
                    errors += 1
            except Exception:
                errors += 1
                logger.exception("Server role scan failed job_id=%d guild=%d", job_id, guild.id)
        logger.info(
            "Server role checks finished job_id=%d checked=%d skipped=%d errors=%d elapsed_ms=%.0f",
            job_id, checked, skipped, errors, (time.monotonic() - started) * 1000,
        )

    def _random_gif(self) -> str | None:
        return random.choice(self.gifs) if self.gifs else None

    def _build_embed(self, member: disnake.Member, template: str) -> disnake.Embed:
        description = render_text(template, member)
        if len(description) > DESCRIPTION_LIMIT:
            # A future member's display name can be longer than the preview author's.
            logger.warning(
                "Trimming expanded welcome guild=%d user=%d length=%d limit=%d",
                member.guild.id, member.id, len(description), DESCRIPTION_LIMIT,
            )
            description = description[:DESCRIPTION_LIMIT - 1] + "…"
        embed = disnake.Embed(
            title="Новый участник!?",
            description=description,
            color=disnake.Colour.random(),
            timestamp=dt.datetime.now(dt.timezone.utc),
        )
        embed.set_author(name="Приветствуем на сервере", icon_url=self._random_gif())
        embed.set_footer(text="Время прибытия", icon_url=self._random_gif())
        return embed

    @commands.Cog.listener()
    async def on_member_join(self, member: disnake.Member) -> None:
        request_id = time.time_ns()
        started = time.monotonic()
        logger.info(
            "Member joined request_id=%d guild=%d user=%d bot=%s",
            request_id, member.guild.id, member.id, member.bot,
        )
        if member.bot:
            logger.info(
                "Ignoring bot join request_id=%d elapsed_ms=%.0f",
                request_id, (time.monotonic() - started) * 1000,
            )
            return
        status = await self.roles.assign(member, request_id, joined=True)
        welcome = await self._announce(member, request_id)
        logger.info(
            "Member join processed request_id=%d role=%s welcome=%s elapsed_ms=%.0f",
            request_id, status, welcome, (time.monotonic() - started) * 1000,
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: disnake.Member, after: disnake.Member) -> None:
        if after.bot:
            return
        previous, current = before.roles, after.roles
        if previous == current:
            return
        request_id = time.time_ns()
        started = time.monotonic()
        logger.debug(
            "Member roles changed request_id=%d guild=%d user=%d before=%s after=%s",
            request_id, after.guild.id, after.id, [r.id for r in previous], [r.id for r in current],
        )
        status = await self.roles.assign(after, request_id)
        logger.debug(
            "Member role check finished request_id=%d status=%s elapsed_ms=%.0f",
            request_id, status, (time.monotonic() - started) * 1000,
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: disnake.Role) -> None:
        # A guild-wide deletion may not produce individual member updates.
        config = self.bot.guild_config.get(role.guild.id)
        if not config.autorole_sync_enabled:
            return
        request_id = time.time_ns()
        if role.id == config.autorole_id:
            logger.warning(
                "Autorole deleted, select a new role request_id=%d guild=%d role=%d",
                request_id, role.guild.id, role.id,
            )
            return
        logger.info(
            "Checking members after role deletion request_id=%d guild=%d deleted_role=%d",
            request_id, role.guild.id, role.id,
        )
        await self.roles.scan(role.guild, request_id, "role_deleted")

    async def _announce(
        self, member: disnake.Member, request_id: int, example: disnake.Embed | None = None
    ) -> str:
        guild = member.guild
        config = self.bot.guild_config.get(guild.id)
        channel_id = config.welcome_channel_id
        if channel_id is None:
            return "Сначала выберите канал приветствий."
        channel = guild.get_channel(channel_id)
        issue = channel_issue(guild, channel)
        if issue:
            logger.warning(
                "Welcome unavailable request_id=%d guild=%d channel=%d reason=%s",
                request_id, guild.id, channel_id, issue,
            )
            return issue
        started = time.monotonic()
        logger.debug(
            "Sending welcome request_id=%d guild=%d channel=%d user=%d example=%s",
            request_id, guild.id, channel_id, member.id, example is not None,
        )
        try:
            await channel.send(
                embed=example if example is not None else self._build_embed(member, config.welcome_text),
                allowed_mentions=disnake.AllowedMentions.none(),
            )
        except NETWORK_ERRORS:
            logger.exception(
                "Welcome failed request_id=%d guild=%d channel=%d user=%d elapsed_ms=%.0f",
                request_id, guild.id, channel_id, member.id, (time.monotonic() - started) * 1000,
            )
            return f"Не удалось отправить приветствие в {channel.mention}. Проверьте права бота."
        logger.info(
            "Welcome sent request_id=%d guild=%d channel=%d user=%d elapsed_ms=%.0f",
            request_id, guild.id, channel_id, member.id, (time.monotonic() - started) * 1000,
        )
        return f"Приветствие отправлено в {channel.mention}."

    async def _admin_access(self, inter: disnake.Interaction) -> bool:
        if inter.guild is not None and inter.permissions.administrator:
            return True
        log_interaction(inter, "admin.access", "denied")
        await inter.response.send_message(
            "Настройки доступны только администраторам сервера.", ephemeral=True
        )
        return False

    async def cog_slash_command_check(self, inter: disnake.ApplicationCommandInteraction) -> bool:
        return await self._admin_access(inter)

    @commands.slash_command(
        name="admin",
        description="Открыть панель приветствий и ролей в этом канале",
        default_member_permissions=disnake.Permissions(administrator=True),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    @commands.guild_only()
    async def admin(self, inter: disnake.ApplicationCommandInteraction) -> None:
        config = self.bot.guild_config.get(inter.guild_id)
        await inter.response.send_message(**admin_panel(inter.guild, config))

    @commands.Cog.listener()
    async def on_message_interaction(self, inter: disnake.MessageInteraction) -> None:
        custom_id = inter.data.custom_id
        if not custom_id.startswith("admin:"):
            return
        log_interaction(inter, custom_id, "received")
        try:
            if not await self._admin_access(inter):
                return
            action = custom_id.removeprefix("admin:")
            if action == "refresh":
                config = self.bot.guild_config.get(inter.guild_id)
                await inter.response.edit_message(**admin_panel(inter.guild, config))
            elif action in ("edit", "preview", "test"):
                # Previously posted panels still use admin:test.
                await self.editor.open(inter, edit=action == "edit")
            elif custom_id.startswith(PREVIEW_PREFIX):
                await self.editor.click(inter)
            elif action == "scan":
                await inter.response.defer(with_message=True, ephemeral=True)
                result = await self.roles.scan(inter.guild, inter.id, "manual")
                await inter.edit_original_response(result.summary())
            else:
                values = inter.values or []
                value = int(values[0]) if len(values) == 1 and values[0].isdecimal() else None
                await self._configure(inter, action, value)
        except Exception as error:
            log_interaction(inter, custom_id, "failed", error)
            raise
        log_interaction(inter, custom_id, "completed")

    @commands.Cog.listener()
    async def on_modal_submit(self, inter: disnake.ModalInteraction) -> None:
        if not inter.custom_id.startswith(FORM_PREFIX):
            return
        log_interaction(inter, "admin:welcome_form", "received")
        try:
            if not await self._admin_access(inter):
                return
            await self.editor.submit(inter)
        except Exception as error:
            log_interaction(inter, "admin:welcome_form", "failed", error)
            raise
        log_interaction(inter, "admin:welcome_form", "completed")

    async def _configure(
        self, inter: disnake.Interaction, action: str, value: int | None = None
    ) -> None:
        guild = inter.guild
        logger.info(
            "Admin setting request_id=%d guild=%d user=%d action=%s value=%s",
            inter.id, guild.id, inter.user.id, action, value,
        )
        changes: dict[str, int | bool | None] = {}
        issue = None
        if action == "channel" and value:
            issue = channel_issue(guild, guild.get_channel(value))
            changes["welcome_channel_id"] = value
            text = f"Приветствия будут приходить в <#{value}>."
        elif action == "role" and value:
            issue = role_issue(guild, guild.get_role(value))
            changes.update(autorole_id=value, autorole_sync_enabled=True)
            text = f"Роль при входе и для участников без ролей - <@&{value}>."
        elif action in ("channel_off", "role_off", "all_off"):
            if action in ("channel_off", "all_off"):
                changes["welcome_channel_id"] = None
            if action in ("role_off", "all_off"):
                changes.update(autorole_id=None, autorole_sync_enabled=False)
            text = {
                "channel_off": "Приветствия отключены.",
                "role_off": "Автовыдача роли и проверка участников отключены.",
                "all_off": "Приветствия, автовыдача роли и проверка участников отключены.",
            }[action]
        else:
            issue = "Действие недоступно. Откройте панель заново через /admin."
        if issue:
            logger.warning("Setting rejected request_id=%d reason=%s", inter.id, issue)
            await inter.response.send_message(issue, ephemeral=True)
            return

        panel = isinstance(inter, disnake.MessageInteraction)
        await inter.response.defer(with_message=not panel, ephemeral=not panel)
        try:
            config = await self.bot.guild_config.update(guild.id, request_id=inter.id, **changes)
        except OSError:
            logger.exception("Admin settings unchanged request_id=%d guild=%d", inter.id, guild.id)
            text = "Не удалось сохранить настройки. Изменения не применены."
        else:
            if panel:
                try:
                    await inter.edit_original_response(**admin_panel(guild, config))
                except NETWORK_ERRORS:
                    logger.exception("Cannot refresh admin panel request_id=%d", inter.id)
                    text += "\nПанель не обновилась. Нажмите «Обновить»."
            if action == "role":
                current = self.bot.guild_config.get(guild.id)
                if current.autorole_id == value and current.autorole_sync_enabled:
                    result = await self.roles.scan(guild, inter.id, "selection")
                    text += f"\n{result.summary()}"
                else:
                    logger.info("Role selection superseded request_id=%d guild=%d", inter.id, guild.id)
                    text = "Настройки роли уже изменились. Обновите панель."

        mentions = disnake.AllowedMentions.none()
        if panel:
            await inter.followup.send(text, ephemeral=True, allowed_mentions=mentions)
        else:
            await inter.edit_original_response(text, allowed_mentions=mentions)

    @commands.slash_command(
        name="welcome",
        description="Настройка приветствия новичков",
        default_member_permissions=disnake.Permissions(administrator=True),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    @commands.guild_only()
    async def welcome(self, inter: disnake.ApplicationCommandInteraction) -> None:
        pass

    @welcome.sub_command(name="show", description="Показать текущие настройки приветствия")
    async def welcome_show(self, inter: disnake.ApplicationCommandInteraction) -> None:
        config = self.bot.guild_config.get(inter.guild_id)
        embed = settings_embed(inter.guild, config)
        if not self.bot.guild_config.is_configured(inter.guild_id):
            embed.set_footer(text="Значения по умолчанию из .env")
        await inter.response.send_message(embed=embed, ephemeral=True)

    @welcome.sub_command(name="channel", description="Выбрать канал для приветствий")
    async def welcome_channel(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.TextChannel = commands.Param(description="Канал, куда писать приветствие"),
    ) -> None:
        await self._configure(inter, "channel", channel.id)

    @welcome.sub_command(name="role", description="Выдать роль новичкам и участникам без ролей")
    async def welcome_role(
        self,
        inter: disnake.ApplicationCommandInteraction,
        role: disnake.Role = commands.Param(description="Роль для автовыдачи и проверки участников"),
    ) -> None:
        await self._configure(inter, "role", role.id)

    @welcome.sub_command(name="off", description="Отключить приветствие или автовыдачу роли")
    async def welcome_off(
        self,
        inter: disnake.ApplicationCommandInteraction,
        target: Literal["канал", "роль", "всё"] = commands.Param(
            description="Что отключить", name="что"
        ),
    ) -> None:
        actions = {"канал": "channel_off", "роль": "role_off", "всё": "all_off"}
        await self._configure(inter, actions[target])

    @welcome.sub_command(name="test", description="Посмотреть приветствие перед отправкой в канал")
    async def welcome_test(self, inter: disnake.ApplicationCommandInteraction) -> None:
        await self.editor.open(inter)


def setup(bot: VoidBot) -> None:
    bot.add_cog(Greetings(bot))
