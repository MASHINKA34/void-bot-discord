from __future__ import annotations

import logging
import os
import re
import sys

import disnake

logger = logging.getLogger(__name__)


class SafeFormatter(logging.Formatter):
    """Redact credentials in the formatted message, including exception chains."""

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        token = os.getenv("DISCORD_TOKEN", "").strip()
        if token:
            message = message.replace(token, "[hidden]")
        message = re.sub(
            r"(?i)(/(?:interactions|webhooks)/\d+/)[^/?\s'\"]+", r"\1[hidden]", message
        )
        message = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1[hidden]@", message)
        return re.sub(r"(?i)((?:session id: |resumed session ))[\w-]+", r"\1[hidden]", message)


def _fatal(kind: type[BaseException], error: BaseException, trace) -> None:
    logger.critical("Unhandled exception, bot exiting", exc_info=(kind, error, trace))
    logging.shutdown()


def configure_logging() -> None:
    output = logging.StreamHandler()
    output.setFormatter(
        SafeFormatter("%(asctime)s %(levelname)s %(name)s pid=%(process)d %(message)s")
    )
    logging.basicConfig(level=logging.INFO, handlers=[output])
    sys.excepthook = _fatal


def log_interaction(
    inter: disnake.Interaction, action: str, status: str, error: Exception | None = None
) -> None:
    logger.log(
        logging.ERROR if error else logging.INFO,
        "Discord action=%s status=%s request_id=%d guild=%s channel=%s user=%d "
        "acknowledged=%s age_ms=%.0f",
        action,
        status,
        inter.id,
        inter.guild_id,
        inter.channel_id,
        inter.user.id,
        inter.response.is_done(),
        (disnake.utils.utcnow() - inter.created_at).total_seconds() * 1000,
        exc_info=error,
    )
