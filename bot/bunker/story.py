from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass
from typing import Final

import disnake

from bot.config import DATA_DIR, IMAGES_DIR

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Scenario:
    title: str
    description: str
    color: int
    image: str | None = None

    def to_message(self) -> tuple[disnake.Embed, disnake.File | None]:
        embed = disnake.Embed(
            title=self.title,
            description=self.description,
            color=self.color,
        )
        if not self.image:
            return embed, None

        path = (IMAGES_DIR / self.image).resolve()
        if not path.is_relative_to(IMAGES_DIR.resolve()) or not path.is_file():
            logger.warning("Scenario image unavailable title=%s image=%s", self.title, self.image)
            return embed, None

        started = time.monotonic()
        file = disnake.File(path, filename=path.name)
        logger.debug(
            "Opened scenario image path=%s elapsed_ms=%.0f",
            path,
            (time.monotonic() - started) * 1000,
        )
        embed.set_image(url=f"attachment://{path.name}")
        return embed, file


def _load_scenarios() -> tuple[Scenario, ...]:
    path = DATA_DIR / "scenarios.json"
    started = time.monotonic()
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    scenarios = []
    for number, item in enumerate(raw, 1):
        try:
            title, description = item["title"], item["description"]
            if not isinstance(title, str) or not title.strip() or len(title) > 256:
                raise ValueError("Invalid scenario title")
            if (
                not isinstance(description, str)
                or not description.strip()
                or len(description) > 4096
            ):
                raise ValueError("Invalid scenario description")
            color = int(str(item.get("color", "#2F3136")).lstrip("#"), 16)
            image = item.get("image")
            if not 0 <= color <= 0xFFFFFF or (image is not None and not isinstance(image, str)):
                raise ValueError("Invalid scenario color or image")
            scenarios.append(Scenario(title, description, color, image))
        except (KeyError, TypeError, ValueError):
            logger.exception("Skipping invalid scenario path=%s item=%d", path, number)
    if not scenarios:
        raise ValueError(f"No valid scenarios in {path}")
    logger.info(
        "Loaded scenarios path=%s count=%d elapsed_ms=%.0f",
        path,
        len(scenarios),
        (time.monotonic() - started) * 1000,
    )
    return tuple(scenarios)


SCENARIOS: Final[tuple[Scenario, ...]] = _load_scenarios()


def random_scenario() -> Scenario:
    scenario = random.choice(SCENARIOS)
    logger.info("Selected scenario title=%s", scenario.title)
    return scenario
