from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import disnake

from bot.storage import MAX_WELCOME_TEXT, GuildConfigStore, WelcomeTextChanged

logger = logging.getLogger(__name__)
FORM_PREFIX = "admin:welcome_form:"
PREVIEW_PREFIX = "admin:welcome:"
DESCRIPTION_LIMIT = 4096
PREVIEW_LIFETIME = 15 * 60
_TOKENS = re.compile(r"\{(user|name|server|count)\}")
_EXPIRED = "Этот просмотр уже закрыт. Откройте приветствие заново в /admin."


def render_text(text: str, member: disnake.Member) -> str:
    def plain(value: str) -> str:
        return disnake.utils.escape_markdown(disnake.utils.escape_mentions(value))

    values = {
        "user": member.mention,
        "name": plain(member.display_name),
        "server": plain(member.guild.name),
        "count": str(member.guild.member_count),
    }
    # A name containing another placeholder is literal text, never a second template.
    return _TOKENS.sub(lambda match: values[match[1]], text)


@dataclass(slots=True)
class _Preview:
    original: str
    text: str
    channel_id: int | None
    saved: bool = False
    card: disnake.Embed | None = None

    def message(self, token: str, notice: str = "") -> dict:
        def button(action: str, label: str, style=disnake.ButtonStyle.secondary):
            return disnake.ui.Button(
                custom_id=f"{PREVIEW_PREFIX}{token}:{action}", label=label, style=style
            )

        buttons = [button("edit", "Изменить")]
        if self.saved:
            title = "Сохранённое приветствие"
            if self.channel_id:
                hint = f"Пример можно отправить в <#{self.channel_id}>."
                buttons.append(button("send", "Отправить пример в канал", disnake.ButtonStyle.primary))
            else:
                hint = "Для отправки выберите канал приветствий в /admin."
        else:
            title = "Черновик приветствия"
            hint = "Сохраните текст для следующих новичков. В канал сейчас ничего не отправится."
            if self.card is not None:
                buttons.insert(0, button("save", "Сохранить", disnake.ButtonStyle.success))
        buttons.append(button("close", "Закрыть" if self.saved else "Отмена"))
        return {
            "content": f"**{title}**\n{notice or hint}",
            "embeds": [self.card] if self.card is not None else [],
            "components": buttons,
            "allowed_mentions": disnake.AllowedMentions.none(),
        }


class WelcomeEditor:
    def __init__(
        self,
        store: GuildConfigStore,
        build: Callable[[disnake.Member, str], disnake.Embed],
        announce: Callable[[disnake.Member, int, disnake.Embed], Awaitable[str]],
    ) -> None:
        self.store = store
        self.build = build
        self.announce = announce
        self._sessions: dict[tuple[int, int, str], _Preview] = {}

    def _remember(self, inter: disnake.Interaction, preview: _Preview) -> str:
        token = str(inter.id)
        key = (inter.guild_id, inter.user.id, token)
        self._sessions[key] = preview
        asyncio.get_running_loop().call_later(PREVIEW_LIFETIME, self._expire, key)
        logger.debug(
            "Welcome editor opened request_id=%d guild=%d user=%d saved=%s length=%d ttl_s=%d",
            inter.id, inter.guild_id, inter.user.id, preview.saved, len(preview.text), PREVIEW_LIFETIME,
        )
        return token

    def _expire(self, key: tuple[int, int, str]) -> None:
        if self._sessions.pop(key, None) is not None:
            logger.debug("Welcome preview expired guild=%d user=%d request_id=%s", *key)

    async def _form(self, inter: disnake.Interaction, token: str, text: str) -> None:
        field = disnake.ui.TextInput(
            custom_id="text", style=disnake.TextInputStyle.paragraph,
            value=text[:MAX_WELCOME_TEXT], max_length=MAX_WELCOME_TEXT, required=True,
            placeholder="Привет, {user}! Добро пожаловать на {server}!",
        )
        await inter.response.send_modal(
            title="Текст приветствия · личный просмотр", custom_id=FORM_PREFIX + token,
            components=[disnake.ui.Label(
                "Основной текст", field,
                description="{user} - упоминание · {name} - имя · {server} - сервер · {count} - число участников",
            )],
        )

    async def open(self, inter: disnake.Interaction, *, edit: bool = False) -> None:
        config = self.store.get(inter.guild_id)
        text = config.welcome_text
        preview = _Preview(text, text, config.welcome_channel_id, saved=not edit)
        token = self._remember(inter, preview)
        if edit:
            await self._form(inter, token, text)
            return
        preview.card = self.build(inter.author, text)
        await inter.response.send_message(**preview.message(token), ephemeral=True)

    async def submit(self, inter: disnake.ModalInteraction) -> None:
        old_token = inter.custom_id.removeprefix(FORM_PREFIX)
        old = self._sessions.pop((inter.guild_id, inter.user.id, old_token), None)
        if old is None:
            logger.info("Expired welcome form request_id=%d", inter.id)
            await inter.response.send_message(_EXPIRED, ephemeral=True)
            return
        text = inter.text_values.get("text", "").strip()
        preview = _Preview(old.original, text, old.channel_id)
        issue = ""
        if not text:
            issue = "Введите текст приветствия. Одних пробелов недостаточно."
        elif len(text) > MAX_WELCOME_TEXT or len(render_text(text, inter.author)) > DESCRIPTION_LIMIT:
            issue = "После подстановки текст слишком длинный. Сократите его и проверьте снова."
        else:
            preview.card = self.build(inter.author, text)
        logger.info(
            "Welcome draft checked request_id=%d guild=%d length=%d valid=%s",
            inter.id, inter.guild_id, len(text), not issue,
        )
        token = self._remember(inter, preview)
        data = preview.message(token, issue)
        # Only replace an existing private preview, never the public admin panel.
        if inter.message and inter.message.flags.ephemeral:
            await inter.response.edit_message(**data)
        else:
            await inter.response.send_message(**data, ephemeral=True)

    async def click(self, inter: disnake.MessageInteraction) -> None:
        token, _, action = inter.data.custom_id.removeprefix(PREVIEW_PREFIX).partition(":")
        key = (inter.guild_id, inter.user.id, token)
        preview = self._sessions.get(key)
        if preview is None or not inter.message.flags.ephemeral:
            logger.info("Unavailable private welcome preview request_id=%d", inter.id)
            await inter.response.send_message(_EXPIRED, ephemeral=True)
            return
        if action == "edit":
            await self._form(inter, token, preview.text)
            return
        if action == "close":
            self._sessions.pop(key)
            text = "Просмотр закрыт." if preview.saved else "Изменения отменены."
            await inter.response.edit_message(content=text, embed=None, components=[])
            return
        expected = "send" if preview.saved else "save"
        if action != expected or preview.card is None:
            logger.warning("Rejected welcome action request_id=%d expected=%s", inter.id, expected)
            await inter.response.send_message(_EXPIRED, ephemeral=True)
            return

        # Consume the button before the first await to prevent duplicate sends.
        self._sessions.pop(key)
        await inter.response.defer()
        if action == "send":
            current = self.store.get(inter.guild_id)
            if (
                not preview.channel_id or current.welcome_channel_id != preview.channel_id
                or current.welcome_text != preview.text
            ):
                logger.warning("Welcome test target changed request_id=%d", inter.id)
                text = "Канал или текст изменился. Откройте предпросмотр заново."
            else:
                text = await self.announce(inter.author, inter.id, preview.card)
            await inter.edit_original_response(content=text, components=[])
            return

        try:
            config = await self.store.update(
                inter.guild_id, request_id=inter.id, welcome_text=preview.text,
                expected_welcome_text=preview.original,
            )
        except WelcomeTextChanged:
            logger.warning("Welcome save conflict request_id=%d", inter.id, exc_info=True)
            await inter.edit_original_response(
                content="Другой администратор уже изменил текст. Откройте редактор заново.",
                components=[],
            )
            return
        except OSError:
            logger.exception("Welcome save failed, keeping draft request_id=%d", inter.id)
            notice = "Не удалось записать настройки. Черновик сохранён в этом окне, попробуйте ещё раз."
        else:
            preview.saved = True
            preview.original = config.welcome_text
            preview.channel_id = config.welcome_channel_id
            notice = ""
        token = self._remember(inter, preview)
        await inter.edit_original_response(**preview.message(token, notice))
