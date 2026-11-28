"""Custom discord.py help command with category resolution."""

from __future__ import annotations

from collections.abc import Mapping

from discord.ext import commands

from cogs.help_view import HelpView
from services.help_catalog import group_commands
from services.help_embeds import detail_embed, page_embed
from services.track_embeds import error


class FutabaHelpCommand(commands.HelpCommand):
    def __init__(self) -> None:
        super().__init__(
            command_attrs={
                "help": "Show interactive help for commands and categories.",
                "extras": {"category": "Getting Started"},
            }
        )

    async def _pages(self):
        visible = await self.filter_commands(self.context.bot.commands)
        return group_commands(visible)

    async def _send_page(self, index: int) -> None:
        pages = await self._pages()
        view = HelpView(pages, index, self.context.clean_prefix, self.context.author)
        view.message = await self.get_destination().send(
            embed=page_embed(pages, index, self.context.clean_prefix), view=view
        )

    async def command_callback(
        self, ctx: commands.Context, /, *, command: str | None = None
    ) -> None:
        await self.prepare_help_command(ctx, command)
        if command is None:
            await self._send_page(0)
            return
        found = ctx.bot.all_commands.get(command.lower())
        if found is not None and not found.hidden:
            await self.send_command_help(found)
            return
        pages = await self._pages()
        for index, page in enumerate(pages):
            if page.category.name.casefold() == command.casefold():
                await self._send_page(index)
                return
        await self.send_error_message(self.command_not_found(command))

    async def send_bot_help(self, mapping: Mapping) -> None:
        await self._send_page(0)

    async def send_command_help(self, command: commands.Command) -> None:
        await self.get_destination().send(
            embed=detail_embed(command, self.context.clean_prefix)
        )

    async def send_cog_help(self, cog: commands.Cog) -> None:
        await self.send_bot_help({})

    async def send_error_message(self, error_message: str) -> None:
        await self.get_destination().send(embed=error(error_message))

    def command_not_found(self, string: str) -> str:
        return f"No command or category named '{string}'."
