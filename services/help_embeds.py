"""Embed and select-option builders for the interactive help menu."""

from __future__ import annotations

from collections.abc import Sequence

import discord
from discord.ext import commands

from services.help_catalog import HelpEntry


def _clip(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _command_line(command: commands.Command) -> str:
    aliases = f" ({', '.join(command.aliases)})" if command.aliases else ""
    return f"**{command.name}**{aliases}: *{command.short_doc}*"


def _page_intro(pages: tuple[HelpEntry, ...], index: int, prefix: str) -> str:
    page = pages[index]
    rule = "------------------------------"
    intro = f"{rule}\n{page.category.description}\n{rule}"
    if index != 0:
        return intro
    steps = (
        f"Start with `{prefix}join` or `{prefix}play <url or search>`. "
        f"Try `{prefix}help <command>`."
    )
    categories = "\n".join(
        f"{n}. {item.category.name}" for n, item in enumerate(pages, 1)
    )
    return f"{intro}\n{steps}\n\n{categories}"


def _add_command_fields(embed: discord.Embed, page: HelpEntry) -> None:
    lines = [_command_line(command) for command in page.commands]
    while lines and len(embed.fields) < 25:
        budget = min(1024, 6000 - len(embed) - len("Commands"))
        if budget <= 0:
            break
        chunk = []
        while lines and len("\n".join([*chunk, lines[0]])) <= budget:
            chunk.append(lines.pop(0))
        if not chunk:
            chunk.append(_clip(lines.pop(0), budget))
        embed.add_field(name="Commands", value="\n".join(chunk), inline=False)


def page_embed(pages: tuple[HelpEntry, ...], index: int, prefix: str) -> discord.Embed:
    """Build one category page; e.g. index zero is Getting Started."""
    page = pages[index]
    embed = discord.Embed(
        title=page.category.name,
        description=_clip(_page_intro(pages, index, prefix), 4096),
        color=discord.Color.blurple(),
    )
    embed.set_author(name=f"Page {index + 1}/{len(pages)}")
    embed.set_footer(
        text=(
            f"Use {prefix}help <command> for details · "
            f"{prefix}help <category> jumps to a page"
        )
    )
    _add_command_fields(embed, page)
    return embed


def _example_blocks(examples: Sequence[str], prefix: str) -> str:
    blocks: list[str] = []
    used = 0
    for example in examples:
        remaining = 1024 - used - int(bool(blocks))
        if remaining < 8:
            break
        value = prefix + (example[1:] if example.startswith("!") else example)
        block = f"```{_clip(value, remaining - 6)}```"
        blocks.append(block)
        used += len(block) + int(len(blocks) > 1)
    return "\n".join(blocks)


def _add_detail_fields(
    embed: discord.Embed, command: commands.Command, prefix: str
) -> None:
    signature = f" {command.signature}" if command.signature else ""
    embed.add_field(
        name="Usage",
        value=f"```{_clip(f'{prefix}{command.name}{signature}', 1018)}```",
        inline=False,
    )
    if command.aliases:
        embed.add_field(
            name="Aliases", value=_clip(", ".join(command.aliases), 1024), inline=False
        )
    examples = command.extras.get("examples", ())
    if examples:
        embed.add_field(
            name="Examples", value=_example_blocks(examples, prefix), inline=False
        )


def detail_embed(command: commands.Command, prefix: str) -> discord.Embed:
    """Build a command card; e.g. a play card includes usage and examples."""
    help_text = (command.help or command.short_doc).strip()
    embed = discord.Embed(
        title=f"Help for command: {command.name}",
        description=_clip(help_text, 4096),
        color=discord.Color.blurple(),
    )
    _add_detail_fields(embed, command, prefix)
    embed.description = _clip(
        embed.description, 6000 - len(embed) + len(embed.description)
    )
    return embed


def command_options(page: HelpEntry) -> list[discord.SelectOption]:
    """Build current options; e.g. a page with 30 commands shows the first 25."""
    return [
        discord.SelectOption(
            label=_clip(command.name, 100),
            description=_clip(command.short_doc or "No description", 100),
            value=command.name,
        )
        for command in page.commands[:25]
    ]
