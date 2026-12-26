from __future__ import annotations

import logging
import os
import sys
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent
DATA_DIR = PACKAGE_DIR / "data"
IMAGES_DIR = DATA_DIR / "images"
logger = logging.getLogger(__name__)


class ConfigError(RuntimeError):
    pass


def _get_str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _get_int(name: str) -> int | None:
    raw = _get_str(name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} должен быть числом, получено: {raw!r}") from exc


def _get_int_list(name: str) -> list[int]:
    raw = _get_str(name).replace(",", " ")
    try:
        return [int(part) for part in raw.split()]
    except ValueError as exc:
        raise ConfigError(f"{name} должен быть списком чисел, получено: {raw!r}") from exc


def _get_positive_int(name: str, default: int) -> int:
    value = _get_int(name)
    if value is None:
        return default
    if value <= 0:
        raise ConfigError(f"{name} должен быть больше нуля")
    return value


def _windows_proxy() -> str:
    if sys.platform != "win32":
        return ""
    # getproxies() can omit the Windows registry if only NO_PROXY is set.
    if any(
        urllib.request.proxy_bypass_registry(host) for host in ("discord.com", "gateway.discord.gg")
    ):
        logger.info("Windows excludes Discord from proxy use")
        return ""
    return urllib.request.getproxies_registry().get("https", "")


def _discord_proxy() -> str | None:
    value = _get_str("DISCORD_PROXY", "auto") or "auto"
    if value.lower() == "off":
        logger.info("Direct Discord connection requested")
        return None
    automatic = value.lower() == "auto"
    if automatic:
        value = _windows_proxy()
        if not value:
            logger.info("No Windows proxy for Discord, using a direct connection")
            return None
    try:
        proxy = urlsplit(value)
        port = proxy.port
    except ValueError as exc:
        raise ConfigError("Некорректный адрес прокси Discord") from exc
    if (
        proxy.scheme != "http"
        or not proxy.hostname
        or not port
        or proxy.path not in ("", "/")
        or proxy.query
        or proxy.fragment
    ):
        raise ConfigError("Для DISCORD_PROXY укажите auto, off или http://хост:порт")
    logger.info(
        "Discord HTTP proxy source=%s host=%s port=%d",
        "Windows" if automatic else "DISCORD_PROXY",
        proxy.hostname,
        port,
    )
    return value


@dataclass(frozen=True, slots=True)
class Settings:
    token: str = field(repr=False)
    command_prefix: str
    test_guilds: list[int] | None
    welcome_channel_id: int | None
    autorole_id: int | None
    bunker_channel_name: str
    reveal_duration: int
    voting_duration: int
    storage_path: Path
    discord_proxy: str | None = field(default=None, repr=False)
    text_cards: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(PROJECT_DIR / ".env")

        token = _get_str("DISCORD_TOKEN")
        if not token:
            raise ConfigError(
                "DISCORD_TOKEN не задан. Скопируйте .env.example в .env и укажите токен бота."
            )

        test_guilds = _get_int_list("TEST_GUILD_IDS")

        return cls(
            token=token,
            command_prefix=_get_str("COMMAND_PREFIX", "!"),
            test_guilds=test_guilds or None,
            welcome_channel_id=_get_int("WELCOME_CHANNEL_ID"),
            autorole_id=_get_int("AUTOROLE_ID"),
            bunker_channel_name=_get_str("BUNKER_CHANNEL_NAME", "🎮bunker-game"),
            reveal_duration=_get_positive_int("REVEAL_DURATION", 30),
            voting_duration=_get_positive_int("VOTING_DURATION", 30),
            storage_path=Path(_get_str("STORAGE_PATH") or PROJECT_DIR / "storage" / "guilds.json"),
            discord_proxy=_discord_proxy(),
            text_cards=_get_str("BUNKER_CARD_STYLE", "embed").lower() == "text",
        )
