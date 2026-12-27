from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_WELCOME_TEXT = "{user}"
MAX_WELCOME_TEXT = 4000


class WelcomeTextChanged(Exception):
    """Another administrator saved a different greeting while the editor was open."""


@dataclass(frozen=True, slots=True)
class GuildConfig:
    welcome_channel_id: int | None = None
    autorole_id: int | None = None
    # A default role copied from .env is not consent to change existing members.
    autorole_sync_enabled: bool = False
    welcome_text: str = DEFAULT_WELCOME_TEXT


class GuildConfigStore:
    def __init__(self, path: Path, defaults: GuildConfig) -> None:
        self._path = path
        self._defaults = defaults
        self._lock = asyncio.Lock()
        self._cache: dict[int, GuildConfig] = self._read()

    def get(self, guild_id: int) -> GuildConfig:
        return self._cache.get(guild_id, self._defaults)

    def is_configured(self, guild_id: int) -> bool:
        return guild_id in self._cache

    def __len__(self) -> int:
        return len(self._cache)

    @property
    def path(self) -> Path:
        return self._path

    def dumps(self) -> str:
        return json.dumps(self._as_payload(self._cache), ensure_ascii=False, indent=2)

    async def update(
        self, guild_id: int, *, request_id: int | None = None,
        expected_welcome_text: str | None = None, **changes: Any
    ) -> GuildConfig:
        async with self._lock:
            current = self.get(guild_id)
            if expected_welcome_text is not None and current.welcome_text != expected_welcome_text:
                logger.warning("Stale welcome draft request_id=%s guild=%d", request_id, guild_id)
                raise WelcomeTextChanged("Saved greeting changed")
            config = replace(current, **changes)
            details = changes.copy()
            if "welcome_text" in details:
                details["welcome_text_length"] = len(details.pop("welcome_text"))
            logger.info(
                "Updating guild settings request_id=%s guild=%d changes=%s",
                request_id, guild_id, details,
            )
            await self._save({**self._cache, guild_id: config}, request_id)
            return config

    async def load_dump(self, text: str) -> int:
        raw = json.loads(text)
        if not isinstance(raw, dict):
            raise ValueError("Ожидается JSON-объект вида {\"id сервера\": {...}}")

        parsed = self._parse(raw)
        if not parsed:
            raise ValueError("В файле нет ни одной корректной записи")

        async with self._lock:
            await self._save(parsed, None)
        return len(parsed)

    async def _save(self, configs: dict[int, GuildConfig], request_id: int | None) -> None:
        started = time.monotonic()
        logger.debug(
            "Writing guild settings request_id=%s path=%s guilds=%d",
            request_id, self._path, len(configs),
        )
        try:
            await asyncio.to_thread(self._write, configs)
        except OSError:
            logger.exception(
                "Cannot save guild settings request_id=%s path=%s elapsed_ms=%.0f",
                request_id, self._path, (time.monotonic() - started) * 1000,
            )
            raise
        # A failed disk write must never enable a role scan in memory.
        self._cache = configs
        logger.info(
            "Guild settings saved request_id=%s path=%s guilds=%d elapsed_ms=%.0f",
            request_id, self._path, len(configs), (time.monotonic() - started) * 1000,
        )

    @staticmethod
    def _as_payload(configs: dict[int, GuildConfig]) -> dict[str, dict[str, Any]]:
        return {str(gid): asdict(cfg) for gid, cfg in configs.items()}

    def _read(self) -> dict[int, GuildConfig]:
        if not self._path.is_file():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.exception("Не удалось прочитать %s, настройки серверов сброшены", self._path)
            return {}
        if not isinstance(raw, dict):
            logger.error("Неверный формат %s, настройки серверов сброшены", self._path)
            return {}
        return self._parse(raw)

    @staticmethod
    def _parse(raw: dict[str, Any]) -> dict[int, GuildConfig]:
        result: dict[int, GuildConfig] = {}
        for key, value in raw.items():
            if not isinstance(value, dict):
                continue
            try:
                text = value.get("welcome_text", DEFAULT_WELCOME_TEXT)
                if not isinstance(text, str) or not text.strip() or len(text) > MAX_WELCOME_TEXT:
                    logger.warning("Invalid welcome text, using default guild=%s", key)
                    text = DEFAULT_WELCOME_TEXT
                result[int(key)] = GuildConfig(
                    welcome_channel_id=_as_optional_int(value.get("welcome_channel_id")),
                    autorole_id=_as_optional_int(value.get("autorole_id")),
                    autorole_sync_enabled=value.get("autorole_sync_enabled") is True,
                    welcome_text=text,
                )
            except (TypeError, ValueError):
                logger.warning("Пропущена некорректная запись настроек для %r", key, exc_info=True)
        return result

    def _write(self, configs: dict[int, GuildConfig]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self._path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._as_payload(configs), handle, ensure_ascii=False, indent=2)
            os.replace(tmp_name, self._path)
        except BaseException:
            logger.exception("Guild settings write interrupted path=%s temp=%s", self._path, tmp_name)
            Path(tmp_name).unlink(missing_ok=True)
            raise


def _as_optional_int(value: Any) -> int | None:
    return None if value is None else int(value)
