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


CATEGORIES = (
    HelpCategory("Getting Started", "How to start listening", ("help",)),
    HelpCategory(
        "Playback",
        "Control what is playing",
        ("play", "playnext", "pause", "resume", "skip", "stop", "nowplaying"),
    ),
    HelpCategory(
        "Queue",
        "Inspect and edit the queue",
        ("queue", "remove", "clear", "shuffle", "loop"),
    ),
    HelpCategory(
        "Voice & Settings", "Voice connection and volume", ("join", "leave", "volume")
    ),
)
OTHER = HelpCategory("Other", "More commands")


def group_commands(available: Sequence[commands.Command]) -> tuple[HelpEntry, ...]:
    """Group visible commands; e.g. uncategorized commands land in Other."""
    visible = [command for command in available if not command.hidden]
    pages = []
    for category in CATEGORIES:
        selected = tuple(
            sorted(
                (
                    command
                    for command in visible
                    if command.extras.get("category") == category.name
                ),
                key=lambda command: (
                    (
                        category.order.index(command.name)
                        if command.name in category.order
                        else len(category.order)
                    ),
                    command.name,
                ),
            )
        )
        pages.append(HelpEntry(category, selected))
    other = tuple(
        sorted(
            (
                command
                for command in visible
                if command.extras.get("category") not in {c.name for c in CATEGORIES}
            ),
            key=lambda command: command.name,
        )
    )
    if other:
        pages.append(HelpEntry(OTHER, other))
    return tuple(pages)
