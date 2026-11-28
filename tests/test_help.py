"""Interactive help catalog, embeds, routing, and controls."""

from __future__ import annotations

import asyncio

import discord
from discord.ext import commands

from bot import _build_bot
from cogs.help_view import HelpView
from services.help_catalog import HelpCategory, HelpEntry, group_commands
from services.help_embeds import command_options, detail_embed, page_embed


def make_command(
    name: str,
    category: str | None = None,
    *,
    hidden: bool = False,
    aliases: tuple[str, ...] = (),
) -> commands.Command:
    async def callback(ctx: commands.Context, value: str) -> None:
        """Describe a fake command for help tests."""

    extras = {"category": category} if category else {}
    return commands.Command(
        callback, name=name, aliases=list(aliases), hidden=hidden, extras=extras
    )


class FakeAuthor:
    def __init__(self, user_id: int = 1, name: str = "Listener") -> None:
        self.id, self.display_name = user_id, name


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[tuple[object, ...], dict[str, object]]] = []
        self.edited: list[dict[str, object]] = []
        self.deferred = False

    async def send_message(self, *args: object, **kwargs: object) -> None:
        self.sent.append((args, kwargs))

    async def edit_message(self, **kwargs: object) -> None:
        self.edited.append(kwargs)

    async def defer(self) -> None:
        self.deferred = True


class FakeInteraction:
    def __init__(self, user_id: int = 1, component_type: int = 2) -> None:
        self.user = FakeAuthor(user_id)
        self.data = {"component_type": component_type}
        self.response = FakeResponse()


class FakeMessage:
    def __init__(self, missing: bool = False) -> None:
        self.deleted = False
        self.edited = False
        self.missing = missing

    async def delete(self) -> None:
        if self.missing:
            raise discord.NotFound(FakeHTTPResponse(), "missing")
        self.deleted = True

    async def edit(self, **kwargs: object) -> None:
        if self.missing:
            raise discord.NotFound(FakeHTTPResponse(), "missing")
        self.edited = True


class FakeHTTPResponse:
    status = 404
    reason = "Not Found"


class FakeHelpContext:
    clean_prefix = "!"

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.channel = self
        self.command: commands.Command | None = None
        self.author = FakeAuthor()
        self.sent: list[dict[str, object]] = []

    async def send(self, **kwargs: object) -> FakeMessage:
        self.sent.append(kwargs)
        return FakeMessage()


def sample_pages() -> tuple[HelpEntry, ...]:
    return (
        HelpEntry(HelpCategory("Getting Started", "Begin"), (make_command("help"),)),
        HelpEntry(
            HelpCategory("Playback", "Play"), (make_command("play", "Playback"),)
        ),
        HelpEntry(
            HelpCategory("Queue", "Queue"),
            (make_command("queue", "Queue", aliases=("q",)),),
        ),
    )


def test_catalog_groups_orders_and_excludes_hidden() -> None:
    pages = group_commands(
        (
            make_command("queue", "Queue", aliases=("q",)),
            make_command("extra"),
            make_command("secret", "Playback", hidden=True),
        )
    )
    assert [page.category.name for page in pages] == [
        "Getting Started",
        "Playback",
        "Queue",
        "Voice & Settings",
        "Other",
    ]
    assert [command.name for command in pages[2].commands] == ["queue"]
    assert [command.name for command in pages[-1].commands] == ["extra"]
    assert not pages[1].commands


def test_catalog_uses_defined_command_order() -> None:
    pages = group_commands(
        (make_command("skip", "Playback"), make_command("play", "Playback"))
    )
    assert [command.name for command in pages[1].commands] == ["play", "skip"]


def test_page_and_detail_embeds_use_prefix_and_aliases() -> None:
    pages = sample_pages()
    page = page_embed(pages, 2, "?")
    assert page.author.name == "Page 3/3"
    assert "**queue** (q): *Describe" in page.fields[0].value
    assert "?help <command>" in page.footer.text
    command = make_command("play", "Playback", aliases=("p",))
    command.extras["examples"] = ["!play song"]
    detail = detail_embed(command, "?")
    assert "?play <value>" in detail.fields[0].value
    assert detail.fields[1].name == "Aliases"
    assert "?play song" in detail.fields[2].value
    assert len(detail_embed(make_command("plain"), "!").fields) == 1


def test_embed_and_options_limits() -> None:
    many = tuple(make_command(f"command{i}", "Queue") for i in range(30))
    for command in many:
        command.help = "x" * 5000
        command.extras["examples"] = ["!" + "a" * 2000]
    page = HelpEntry(HelpCategory("Queue", "Queue"), many)
    assert len(command_options(page)) == 25
    assert all(len(option.description) <= 100 for option in command_options(page))
    assert all(len(field.value) <= 1024 for field in page_embed((page,), 0, "!").fields)
    assert len(detail_embed(many[0], "!").description) <= 4096
    assert len(detail_embed(many[0], "!").fields[-1].value) <= 1024
    assert detail_embed(many[0], "!").fields[-1].value.endswith("```")
    assert len(page_embed((page,), 0, "!")) <= 6000
    assert len(detail_embed(many[0], "!")) <= 6000


def test_stale_select_value_returns_private_error() -> None:
    async def scenario() -> None:
        view = HelpView(sample_pages(), 0, "!", FakeAuthor())
        view.select._values = ["not-here"]
        interaction = FakeInteraction(2, 3)
        await view.select.callback(interaction)
        assert interaction.response.sent[0][1]["ephemeral"] is True

    asyncio.run(scenario())


def test_stale_select_value_resolves_previous_page_command() -> None:
    async def scenario() -> None:
        view = HelpView(sample_pages(), 0, "!", FakeAuthor())
        view.select._values = ["help"]
        await view.next.callback(FakeInteraction())
        interaction = FakeInteraction(2, 3)
        await view.select.callback(interaction)
        assert (
            interaction.response.sent[0][1]["embed"].title == "Help for command: help"
        )

    asyncio.run(scenario())


def test_close_survives_deleted_message() -> None:
    async def scenario() -> None:
        view = HelpView(sample_pages(), 0, "!", FakeAuthor())
        view.message = FakeMessage(missing=True)
        await view.close.callback(FakeInteraction())
        assert view.is_finished()

    asyncio.run(scenario())


def test_view_navigation_updates_options_and_edges() -> None:
    async def scenario() -> None:
        view = HelpView(sample_pages(), 0, "!", FakeAuthor())
        assert [button.disabled for button in view.children[:2]] == [True, True]
        await view.next.callback(FakeInteraction())
        assert view.index == 1 and view.select.options[0].label == "play"
        await view.previous.callback(FakeInteraction())
        assert view.index == 0
        await view.last.callback(FakeInteraction())
        assert view.index == 2 and view.select.options[0].label == "queue"
        assert [button.disabled for button in view.children[2:4]] == [True, True]
        await view.first.callback(FakeInteraction())
        assert view.index == 0 and view.select.options[0].label == "help"

    asyncio.run(scenario())


def test_empty_category_disables_select() -> None:
    view = HelpView(
        (HelpEntry(HelpCategory("Empty", "Empty"), ()),), 0, "!", FakeAuthor()
    )
    assert view.select.disabled
    assert view.select.options[0].label == "No commands available"


def test_view_restricts_buttons_but_allows_private_select() -> None:
    async def scenario() -> None:
        view = HelpView(sample_pages(), 0, "!", FakeAuthor())
        outsider = FakeInteraction(2)
        assert not await view.interaction_check(outsider)
        assert outsider.response.sent[0][1]["ephemeral"] is True
        assert view.index == 0
        menu = FakeInteraction(2, 3)
        assert await view.interaction_check(menu)
        view.select._values = ["help"]
        await view.select.callback(menu)
        assert menu.response.sent[0][1]["ephemeral"] is True

    asyncio.run(scenario())


def test_view_close_and_timeout() -> None:
    async def scenario() -> None:
        view = HelpView(sample_pages(), 0, "!", FakeAuthor())
        message = FakeMessage()
        view.message = message
        await view.close.callback(FakeInteraction())
        assert message.deleted
        await view.on_timeout()
        assert message.edited and all(item.disabled for item in view.children)
        view.message = FakeMessage(missing=True)
        await view.on_timeout()

    asyncio.run(scenario())


def test_argument_resolution_prefers_commands_then_categories() -> None:
    async def scenario() -> None:
        bot = _build_bot()
        try:
            ctx = FakeHelpContext(bot)
            help_command = bot.help_command
            help_command.context = ctx
            bot.add_command(make_command("queue", "Queue", aliases=("q",)))
            bot.add_command(make_command("nowplaying", "Playback", aliases=("np",)))
            for argument, expected in (
                ("queue", "Help for command: queue"),
                ("Queue", "Help for command: queue"),
                ("np", "Help for command: nowplaying"),
            ):
                await help_command.command_callback(ctx, command=argument)
                assert ctx.sent[-1]["embed"].title == expected
        finally:
            await bot.close()

    asyncio.run(scenario())


def test_category_argument_is_case_insensitive_and_stripped() -> None:
    async def scenario() -> None:
        bot = _build_bot()
        try:
            ctx = FakeHelpContext(bot)
            bot.help_command.context = ctx
            for argument in ("playback", " Playback "):
                await bot.help_command.command_callback(ctx, command=argument)
                assert ctx.sent[-1]["embed"].title == "Playback"
        finally:
            await bot.close()

    asyncio.run(scenario())


def test_help_landing_methods() -> None:
    async def scenario() -> None:
        bot = _build_bot()
        try:
            ctx = FakeHelpContext(bot)
            help_command = bot.help_command
            help_command.context = ctx
            await help_command.command_callback(ctx, command=None)
            assert ctx.sent[-1]["embed"].title == "Getting Started"
            await help_command.send_bot_help(help_command.get_bot_mapping())
            assert ctx.sent[-1]["embed"].title == "Getting Started"
            await help_command.send_cog_help(commands.Cog())
            assert ctx.sent[-1]["embed"].title == "Getting Started"
        finally:
            await bot.close()

    asyncio.run(scenario())


def test_missing_command_shows_error_card() -> None:
    async def scenario() -> None:
        bot = _build_bot()
        try:
            ctx = FakeHelpContext(bot)
            bot.help_command.context = ctx
            await bot.help_command.command_callback(ctx, command="absent")
            assert (
                "No command or category named 'absent'."
                in ctx.sent[-1]["embed"].description
            )
        finally:
            await bot.close()

    asyncio.run(scenario())


async def deny_command(_ctx: commands.Context) -> bool:
    """Reject a fake command; e.g. help should then hide it."""
    return False


def test_checked_command_is_not_shown_in_direct_help() -> None:
    async def scenario() -> None:
        bot = _build_bot()
        try:
            command = make_command("restricted", "Playback")

            command.add_check(deny_command)
            bot.add_command(command)
            ctx = FakeHelpContext(bot)
            bot.help_command.context = ctx
            await bot.help_command.command_callback(ctx, command="restricted")
            assert (
                "No command or category named 'restricted'."
                in ctx.sent[-1]["embed"].description
            )
        finally:
            await bot.close()

    asyncio.run(scenario())


def test_registered_commands_have_short_docs() -> None:
    async def scenario() -> None:
        from cogs.music import setup

        bot = _build_bot()
        try:
            await setup(bot)
            for command in bot.commands:
                assert command.help, command.name
                assert command.short_doc and len(command.short_doc) <= 100, command.name
        finally:
            await bot.close()

    asyncio.run(scenario())
