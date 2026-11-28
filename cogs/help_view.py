"""Discord controls for category pages and private command details."""

from __future__ import annotations

from contextlib import suppress

import discord

from services.help_catalog import HelpEntry
from services.help_embeds import command_options, detail_embed, page_embed


class HelpSelect(discord.ui.Select):
    def __init__(self, owner: HelpView) -> None:
        self.owner = owner
        super().__init__(
            placeholder="Select a command for more info…",
            options=command_options(owner.pages[owner.index]),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        command = next(
            (
                command
                for page in self.owner.pages
                for command in page.commands
                if command.name == self.values[0]
            ),
            None,
        )
        if command is None:
            await interaction.response.send_message(
                "That command is no longer available; open help again.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=detail_embed(command, self.owner.prefix), ephemeral=True
        )


class HelpView(discord.ui.View):
    def __init__(
        self,
        pages: tuple[HelpEntry, ...],
        index: int,
        prefix: str,
        author: discord.abc.User,
    ) -> None:
        super().__init__(timeout=180)
        self.pages, self.index, self.prefix, self.author = pages, index, prefix, author
        self.message: discord.Message | None = None
        self.select = HelpSelect(self)
        self.add_item(self.select)
        self._sync_controls()

    def _sync_controls(self) -> None:
        self.first.disabled = self.previous.disabled = self.index == 0
        self.next.disabled = self.last.disabled = self.index == len(self.pages) - 1
        options = command_options(self.pages[self.index])
        self.select.disabled = not options
        self.select.options = options or [
            discord.SelectOption(label="No commands available", value="none")
        ]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (
            isinstance(interaction.data, dict)
            and interaction.data.get("component_type")
            == discord.ComponentType.select.value
        ):
            return True
        if interaction.user.id == self.author.id:
            return True
        name = discord.utils.escape_markdown(self.author.display_name)
        denial = f"Only {name} can use these controls; "
        denial += f"run {self.prefix}help to open your own."
        await interaction.response.send_message(
            denial,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False

    async def _move(self, interaction: discord.Interaction, index: int) -> None:
        self.index = max(0, min(index, len(self.pages) - 1))
        self._sync_controls()
        await interaction.response.edit_message(
            embed=page_embed(self.pages, self.index, self.prefix), view=self
        )

    @discord.ui.button(label="<<", style=discord.ButtonStyle.secondary, row=0)
    async def first(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._move(interaction, 0)

    @discord.ui.button(label="<", style=discord.ButtonStyle.secondary, row=0)
    async def previous(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._move(interaction, self.index - 1)

    @discord.ui.button(label=">", style=discord.ButtonStyle.secondary, row=0)
    async def next(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._move(interaction, self.index + 1)

    @discord.ui.button(label=">>", style=discord.ButtonStyle.secondary, row=0)
    async def last(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._move(interaction, len(self.pages) - 1)

    @discord.ui.button(label="✖", style=discord.ButtonStyle.danger, row=0)
    async def close(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer()
        if self.message is not None:
            with suppress(discord.HTTPException):
                await self.message.delete()
        self.stop()

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            with suppress(discord.HTTPException):
                await self.message.edit(view=self)
