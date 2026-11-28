"""Custom discord.py help command with category resolution."""

from __future__ import annotations

from collections.abc import Mapping

from discord.ext import commands

from cogs.help_view import HelpView
from services.help_catalog import GETTING_STARTED, HelpEntry, group_commands
from services.help_embeds import detail_embed, page_embed
from services.track_embeds import error


class FutabaHelpCommand(commands.HelpCommand):
    def __init__(self) -> None:
        super().__init__(
            command_attrs={
                "help": "Show interactive help for commands and categories.",
                "extras": {"category": GETTING_STARTED.name},
            }
        )

    async def _pages(self) -> tuple[HelpEntry, ...]:
        visible = await self.filter_commands(self.context.bot.commands)
        return group_commands(visible)

    async def _send_page(self, pages: tuple[HelpEntry, ...], index: int) -> None:
        view = HelpView(pages, index, self.context.clean_prefix, self.context.author)
        view.message = await self.get_destination().send(
            embed=page_embed(pages, index, self.context.clean_prefix), view=view
        )

    async def command_callback(
        self, ctx: commands.Context, /, *, command: str | None = None
    ) -> None:
        await self.prepare_help_command(ctx, command)
        if command is None or not command.strip():
            await self.send_bot_help(self.get_bot_mapping())
            return
        command = command.strip()
        pages = await self._pages()
        available = {item for page in pages for item in page.commands}
        found = ctx.bot.all_commands.get(command.lower())
        if found in available:
            await self.send_command_help(found)
            return
        for index, page in enumerate(pages):
            if page.category.name.casefold() == command.casefold():
                await self._send_page(pages, index)
                return
        await self.send_error_message(self.command_not_found(command))

    async def send_bot_help(
        self, mapping: Mapping[commands.Cog | None, list[commands.Command]]
    ) -> None:
        await self._send_page(await self._pages(), 0)

    async def send_command_help(self, command: commands.Command) -> None:
        await self.get_destination().send(
            embed=detail_embed(command, self.context.clean_prefix)
        )

    async def send_cog_help(self, cog: commands.Cog) -> None:
        await self.send_bot_help(self.get_bot_mapping())

    async def send_error_message(self, error_message: str) -> None:
        await self.get_destination().send(embed=error(error_message))

    def command_not_found(self, string: str) -> str:
        return f"No command or category named '{string}'."
