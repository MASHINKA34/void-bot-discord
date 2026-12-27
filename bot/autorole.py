from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Literal

import aiohttp
import disnake

from bot.storage import GuildConfigStore

logger = logging.getLogger(__name__)
NETWORK_ERRORS = (disnake.HTTPException, aiohttp.ClientError, OSError)


def role_issue(guild: disnake.Guild, role: disnake.Role | None) -> str | None:
    if role is None:
        return "Роль не найдена. Выберите другую роль на этом сервере."
    if role.is_default() or role.managed:
        return "Нельзя выдавать @everyone или роль, которой управляет интеграция."
    if role.permissions.administrator:
        return "Для автовыдачи выберите роль без права «Администратор»."
    if not guild.me or not guild.me.guild_permissions.manage_roles:
        return "Мне нужно право «Управление ролями»."
    if role >= guild.me.top_role:
        return "Поднимите мою роль выше выбранной в настройках сервера."
    return None


@dataclass(slots=True)
class ScanResult:
    checked: int = 0
    assigned: int = 0
    failed: int = 0
    issue: str | None = None

    @property
    def skipped(self) -> int:
        return self.checked - self.assigned - self.failed

    def summary(self) -> str:
        if self.issue and not self.checked:
            return self.issue
        counts = (
            f"Проверено **{self.checked}** · Выдано **{self.assigned}** · "
            f"Пропущено **{self.skipped}** · Ошибок **{self.failed}**"
        )
        return f"{self.issue}\n{counts}" if self.issue else counts


async def _members(guild: disnake.Guild, request_id: int) -> AsyncIterator[disnake.Member]:
    if guild.chunked:
        for member in guild.members:
            yield member
        return
    started = time.monotonic()
    logger.info(
        "Incomplete member cache, fetching all members request_id=%d guild=%d expected=%s",
        request_id, guild.id, guild.member_count,
    )
    fetched = 0
    async for member in guild.fetch_members(limit=None):
        fetched += 1
        # A role can be added while earlier members of this page are processed.
        current = guild.get_member(member.id)
        yield current if current and len(current.roles) > 1 else member
    logger.debug(
        "Member listing completed request_id=%d guild=%d fetched=%d elapsed_ms=%.0f",
        request_id, guild.id, fetched, (time.monotonic() - started) * 1000,
    )


class Autoroles:
    def __init__(self, store: GuildConfigStore) -> None:
        self.store = store
        self._scans: set[tuple[int, int]] = set()
        self._pending: set[tuple[int, int]] = set()

    async def assign(
        self, member: disnake.Member, request_id: int, *, joined: bool = False
    ) -> Literal["assigned", "skipped", "failed"]:
        guild = member.guild
        config = self.store.get(guild.id)
        role_id = config.autorole_id
        if member.bot or role_id is None or (not joined and not config.autorole_sync_enabled):
            return "skipped"
        if joined:
            if member.get_role(role_id) is not None:
                return "skipped"
        elif any(not role.is_default() for role in member.roles):
            return "skipped"

        key = (guild.id, member.id)
        if key in self._pending:
            logger.debug(
                "Role grant already in progress request_id=%d guild=%d user=%d", request_id, *key
            )
            return "skipped"
        role = guild.get_role(role_id)
        issue = role_issue(guild, role)
        if issue:
            logger.warning(
                "Role unavailable request_id=%d guild=%d user=%d role=%d reason=%s",
                request_id, guild.id, member.id, role_id, issue,
            )
            return "failed"

        self._pending.add(key)
        started = time.monotonic()
        reason = "Автовыдача при входе" if joined else "У участника нет ролей, кроме @everyone"
        logger.debug(
            "Adding role request_id=%d guild=%d user=%d role=%d joined=%s",
            request_id, guild.id, member.id, role_id, joined,
        )
        try:
            await member.add_roles(role, reason=reason)
        except NETWORK_ERRORS:
            logger.exception(
                "Role grant failed request_id=%d guild=%d user=%d role=%d elapsed_ms=%.0f",
                request_id, guild.id, member.id, role_id, (time.monotonic() - started) * 1000,
            )
            return "failed"
        finally:
            self._pending.discard(key)
        logger.info(
            "Role added request_id=%d guild=%d user=%d role=%d joined=%s elapsed_ms=%.0f",
            request_id, guild.id, member.id, role_id, joined, (time.monotonic() - started) * 1000,
        )
        return "assigned"

    async def scan(self, guild: disnake.Guild, request_id: int, source: str) -> ScanResult:
        config = self.store.get(guild.id)
        role_id = config.autorole_id
        if role_id is None or not config.autorole_sync_enabled:
            logger.info("Role scan disabled request_id=%d guild=%d", request_id, guild.id)
            return ScanResult(issue="Сначала выберите роль для автовыдачи.")
        key = (guild.id, role_id)
        if key in self._scans:
            logger.info("Role scan already active request_id=%d guild=%d role=%d", request_id, *key)
            return ScanResult(issue="Участников уже проверяю. Дождитесь окончания проверки.")
        issue = role_issue(guild, guild.get_role(role_id))
        if issue:
            logger.warning(
                "Cannot start role scan request_id=%d guild=%d role=%d reason=%s",
                request_id, *key, issue,
            )
            return ScanResult(issue=issue)

        started = time.monotonic()
        result = ScanResult()
        self._scans.add(key)
        logger.info(
            "Role scan started request_id=%d guild=%d role=%d source=%s members=%s cached=%s",
            request_id, *key, source, guild.member_count, guild.chunked,
        )
        try:
            async for member in _members(guild, request_id):
                current = self.store.get(guild.id)
                if current.autorole_id != role_id or not current.autorole_sync_enabled:
                    result.issue = "Проверка остановлена. Настройки роли изменились."
                    break
                status = await self.assign(member, request_id)
                result.checked += 1
                if status == "assigned":
                    result.assigned += 1
                elif status == "failed":
                    result.failed += 1
                    result.issue = role_issue(guild, guild.get_role(role_id))
                    if result.issue:
                        break
                if result.checked % 250 == 0:
                    logger.info(
                        "Role scan progress request_id=%d guild=%d checked=%d assigned=%d errors=%d",
                        request_id, guild.id, result.checked, result.assigned, result.failed,
                    )
                    await asyncio.sleep(0)
        except NETWORK_ERRORS:
            logger.exception("Cannot list members request_id=%d guild=%d", request_id, guild.id)
            result.issue = "Не удалось получить весь список участников. Повторите проверку позже."
        finally:
            self._scans.discard(key)
            logger.info(
                "Role scan stopped request_id=%d guild=%d role=%d checked=%d assigned=%d "
                "skipped=%d errors=%d issue=%s elapsed_ms=%.0f",
                request_id, *key, result.checked, result.assigned, result.skipped, result.failed,
                result.issue, (time.monotonic() - started) * 1000,
            )
        return result
