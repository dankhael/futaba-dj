"""Ordered help categories and command grouping."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from discord.ext import commands


@dataclass(frozen=True)
class HelpCategory:
    name: str
    description: str
    order: tuple[str, ...] = ()


@dataclass(frozen=True)
class HelpEntry:
    category: HelpCategory
    commands: tuple[commands.Command, ...]


GETTING_STARTED = HelpCategory("Getting Started", "How to start listening", ("help",))
PLAYBACK = HelpCategory(
    "Playback",
    "Control what is playing",
    ("play", "playnext", "pause", "resume", "skip", "stop", "nowplaying"),
)
QUEUE = HelpCategory(
    "Queue",
    "Inspect and edit the queue",
    ("queue", "remove", "clear", "shuffle", "loop"),
)
VOICE_SETTINGS = HelpCategory(
    "Voice & Settings", "Voice connection and volume", ("join", "leave", "volume")
)
CATEGORIES = (GETTING_STARTED, PLAYBACK, QUEUE, VOICE_SETTINGS)
OTHER = HelpCategory("Other", "More commands")


def _category_commands(
    visible: list[commands.Command], category: HelpCategory
) -> tuple[commands.Command, ...]:
    selected = (
        command
        for command in visible
        if command.extras.get("category") == category.name
    )
    return tuple(
        sorted(
            selected,
            key=lambda command: _command_order(command, category),
        )
    )


def _command_order(
    command: commands.Command, category: HelpCategory
) -> tuple[int, str]:
    if command.name in category.order:
        return category.order.index(command.name), command.name
    return len(category.order), command.name


def _other_commands(visible: list[commands.Command]) -> tuple[commands.Command, ...]:
    category_names = {category.name for category in CATEGORIES}
    return tuple(
        sorted(
            (
                command
                for command in visible
                if command.extras.get("category") not in category_names
            ),
            key=lambda command: command.name,
        )
    )


def group_commands(available: Sequence[commands.Command]) -> tuple[HelpEntry, ...]:
    """Group visible commands; e.g. uncategorized commands land in Other."""
    visible = [command for command in available if not command.hidden]
    pages = [
        HelpEntry(category, _category_commands(visible, category))
        for category in CATEGORIES
    ]
    other = _other_commands(visible)
    if other:
        pages.append(HelpEntry(OTHER, other))
    return tuple(pages)
