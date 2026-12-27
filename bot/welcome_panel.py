from __future__ import annotations

import logging

import disnake

from bot.autorole import role_issue
from bot.storage import GuildConfig

logger = logging.getLogger(__name__)


def channel_issue(guild: disnake.Guild, channel: object) -> str | None:
    if not isinstance(channel, disnake.TextChannel):
        return "Выберите существующий текстовый канал на этом сервере."
    if not guild.me:
        return "Не удалось проверить мои права на сервере. Попробуйте позже."
    permissions = channel.permissions_for(guild.me)
    if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
        return (
            f"В {channel.mention} мне нужны права «Просмотр канала», "
            "«Отправлять сообщения» и «Встраивать ссылки»."
        )
    return None


def settings_embed(guild: disnake.Guild, config: GuildConfig) -> disnake.Embed:
    channel_id, role_id = config.welcome_channel_id, config.autorole_id
    channel = guild.get_channel(channel_id) if channel_id else None
    role = guild.get_role(role_id) if role_id else None
    channel_error = channel_issue(guild, channel) if channel_id else None
    role_error = role_issue(guild, role) if role_id else None
    embed = disnake.Embed(
        title="Настройки сервера",
        description=(
            "Канал и роль сохраняются сразу. Новый текст приветствия "
            "можно сначала посмотреть и затем сохранить."
        ),
        color=0xE6A23C if channel_error or role_error else 0x5865F2,
    )
    embed.add_field(
        name="👋 Канал приветствий",
        value=channel_error or (channel.mention if channel else "Приветствия отключены"),
        inline=False,
    )
    role_text = role.mention if role else "Автовыдача отключена"
    if role_error:
        role_text = f"{role.mention} · {role_error}" if role else role_error
    embed.add_field(name="🎟️ Роль при входе", value=role_text, inline=False)
    if role_error:
        check = "Проверка недоступна. Исправьте настройки роли и нажмите «Обновить» в /admin."
    elif role and config.autorole_sync_enabled:
        check = (
            "При входе роль получает каждый новичок. При проверке - только участники "
            "без ролей, кроме @everyone. Ботов пропускаю.\n"
            "**Автопроверка включена** · При запуске, при смене ролей и раз в час."
        )
    elif role:
        check = (
            "Пока роль получают только новички. Выберите роль в /admin, чтобы "
            "сразу проверить участников без ролей и включить автопроверку."
        )
    else:
        check = (
            "Выбор роли запустит проверку всех участников без ролей "
            "и включит автовыдачу новичкам. Ботов пропускаю."
        )
    embed.add_field(name="Проверка участников", value=check, inline=False)
    embed.set_footer(text="Только для администраторов · При смене роли прежнюю не снимаю")
    return embed


def admin_panel(guild: disnake.Guild, config: GuildConfig) -> dict:
    channel = guild.get_channel(config.welcome_channel_id) if config.welcome_channel_id else None
    # Keep an inherited role selectable until an admin explicitly enables the first scan.
    role = (
        guild.get_role(config.autorole_id)
        if config.autorole_id and config.autorole_sync_enabled
        else None
    )
    logger.debug(
        "Rendering admin selections guild=%d channel=%s role=%s sync_enabled=%s",
        guild.id, channel.id if channel else None, role.id if role else None,
        config.autorole_sync_enabled,
    )
    # Stable component IDs route clicks on old messages to the cog after a restart.
    return {
        "embed": settings_embed(guild, config),
        "allowed_mentions": disnake.AllowedMentions.none(),
        "components": [
            [
                disnake.ui.ChannelSelect(
                    custom_id="admin:channel",
                    placeholder="Выбрать канал для приветствий",
                    channel_types=[disnake.ChannelType.text, disnake.ChannelType.news],
                    default_values=[channel] if isinstance(channel, disnake.TextChannel) else None,
                ),
            ],
            [
                disnake.ui.RoleSelect(
                    custom_id="admin:role",
                    placeholder="Выбрать роль и проверить участников",
                    default_values=[role] if role else None,
                ),
            ],
            [
                disnake.ui.Button(
                    custom_id="admin:edit", label="Изменить текст", emoji="✏️",
                    style=disnake.ButtonStyle.primary,
                ),
                disnake.ui.Button(
                    custom_id="admin:preview", label="Предпросмотр", emoji="👁️",
                ),
            ],
            [
                disnake.ui.Button(
                    custom_id="admin:scan", label="Проверить участников",
                    style=disnake.ButtonStyle.success,
                    disabled=not (config.autorole_id and config.autorole_sync_enabled),
                ),
                disnake.ui.Button(custom_id="admin:refresh", label="Обновить", emoji="🔄"),
            ],
            [
                disnake.ui.Button(
                    custom_id="admin:channel_off", label="Отключить приветствия",
                    style=disnake.ButtonStyle.danger, disabled=config.welcome_channel_id is None,
                ),
                disnake.ui.Button(
                    custom_id="admin:role_off", label="Отключить роль",
                    style=disnake.ButtonStyle.danger, disabled=config.autorole_id is None,
                ),
            ],
        ],
    }
