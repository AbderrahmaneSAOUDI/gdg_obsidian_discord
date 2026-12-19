from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import replace
from functools import partial
from typing import Any

import discord
from discord import ui

from bot.checks import require_staff
from bot.config import DEPARTMENTS, Settings
from bot.workspaces import Plan, Preset, Problem, Request, category_for, preview, role

LOGGER = logging.getLogger(__name__)
type Interaction = discord.Interaction
type Handler = Callable[[Interaction], Coroutine[Any, Any, None]]
LOCK = asyncio.Lock()
NO_PINGS = discord.AllowedMentions.none()


async def reply(i: Interaction, text: str, view: ui.View | None = None) -> None:
    send = i.followup.send if i.response.is_done() else i.response.send_message
    if view is None:
        await send(text, ephemeral=True, allowed_mentions=NO_PINGS)
    else:
        await send(text, view=view, ephemeral=True, allowed_mentions=NO_PINGS)


async def error_reply(i: Interaction, exc: Exception) -> None:
    if isinstance(exc, Problem):
        await reply(i, str(exc))
    else:
        LOGGER.error("Panel action failed", exc_info=exc)
        await reply(i, "Action failed. Check bot permissions and try again.")


class Menu(ui.View):
    def __init__(
        self, settings: Settings, *, persistent: bool = False, public: bool = False
    ) -> None:
        super().__init__(timeout=None if persistent else 120)
        self.settings = settings
        self.public = public

    async def interaction_check(self, i: Interaction) -> bool:
        if not i.guild or (self.settings.guild_id and i.guild.id != self.settings.guild_id):
            await reply(i, "Use this panel in the configured server.")
            return False
        return self.public or await require_staff(i, self.settings.staff_role_ids)

    async def on_error(self, i: Interaction, error: Exception, item: ui.Item) -> None:
        await error_reply(i, error)

    def button(self, label: str, handler: Handler, key: str | None = None) -> None:
        button = ui.Button(label=label, custom_id=key, style=discord.ButtonStyle.primary)
        button.callback = handler
        self.add_item(button)


class Directory(Menu):
    def __init__(self, settings: Settings, *, staff: bool = False) -> None:
        super().__init__(settings, persistent=not staff, public=not staff)
        for team in settings.departments:
            key = f"gdg:directory:{team.name.lower()}" if not staff else None
            self.button(team.name, partial(self.show, name=team.name), key)

    async def show(self, i: Interaction, *, name: str) -> None:
        team = next(t for t in self.settings.departments if t.name == name)
        lines = [f"**{name}** — {DEPARTMENTS[name]}"]
        try:
            cat = category_for(team, i.guild.categories)
        except Problem:
            if not self.public:
                raise
            cat = None
        if cat:
            lines.extend(c.mention for c in cat.channels if c.permissions_for(i.user).view_channel)
        if self.public:
            await reply(i, "\n".join(lines))
            return
        try:
            group = role(i.guild, team.role_id).mention
        except Problem:
            group = "Missing or invalid"
        lines.append(f"Role: {group} • Category: {cat.id if cat else 'Missing'}")
        if cat:
            lines.append(
                f"Unsynced channels: {sum(not c.permissions_synced for c in cat.channels)}"
            )
        menu = Menu(self.settings)
        request = Request("workspace", preset=Preset.DEPARTMENT, teams=(name,))
        menu.button(
            "Create missing workspace items", partial(review, settings=self.settings, req=request)
        )
        await reply(i, "\n".join(lines), menu)


async def review(i: Interaction, *, settings: Settings, req: Request) -> None:
    await i.response.defer(ephemeral=True, thinking=True)
    plan = await preview(i.guild, settings, req)
    await reply(i, plan.summary, Confirmation(settings, plan, i.user.id))


class Confirmation(Menu):
    def __init__(self, settings: Settings, plan: Plan, owner: int) -> None:
        super().__init__(settings)
        self.plan = plan
        self.owner = owner
        self.deadline = time.monotonic() + 90
        self.used = False
        self.button("Confirm", partial(self.finish, apply=True))
        self.button("Cancel", partial(self.finish, apply=False))

    async def finish(self, i: Interaction, *, apply: bool) -> None:
        if i.user.id != self.owner or self.used or time.monotonic() >= self.deadline:
            raise Problem("Invalid or expired confirmation. Preview again.")
        self.used = True
        if not apply:
            await reply(i, "Cancelled.")
            return
        await i.response.defer(ephemeral=True, thinking=True)
        async with LOCK:
            if time.monotonic() >= self.deadline:
                raise Problem("Expired. Preview again.")
            current = await preview(i.guild, self.settings, self.plan.request)
            if current.snapshot != self.plan.snapshot:
                raise Problem("Discord changed. Preview again.")
            result = await current.apply(i.guild, i.user.id)
        await reply(i, result)


async def choose_preset(i: Interaction, settings: Settings, req: Request) -> None:
    menu = Menu(settings)

    async def selected(interaction: Interaction, *, preset: Preset) -> None:
        request = replace(req, preset=preset)
        if preset in (Preset.DEPARTMENT, Preset.COLLABORATION, Preset.ANNOUNCEMENT):
            teams = Menu(settings)
            select = ui.Select(
                options=[discord.SelectOption(label=t.name) for t in settings.departments],
                min_values=2 if preset == Preset.COLLABORATION else 1,
                max_values=1 if preset == Preset.DEPARTMENT else len(settings.departments),
            )

            async def pick(event: Interaction) -> None:
                await review(
                    event, settings=settings, req=replace(request, teams=tuple(select.values))
                )

            select.callback = pick
            teams.add_item(select)
            await reply(interaction, "Choose the department audience.", teams)
        else:
            await review(interaction, settings=settings, req=request)

    for preset in Preset:
        menu.button(preset.value, partial(selected, preset=preset))
    await reply(i, "Choose an access preset.", menu)


class NameModal(ui.Modal):
    name = ui.TextInput(label="Name (letters, digits, hyphens, underscores)", max_length=80)

    def __init__(self, settings: Settings, req: Request) -> None:
        super().__init__(title=f"Create {req.action}", timeout=120)
        self.settings = settings
        self.req = req

    async def on_submit(self, i: Interaction) -> None:
        if not await require_staff(i, self.settings.staff_role_ids):
            return
        name = self.name.value.strip()
        request = replace(self.req, name=name.lower() if self.req.action == "text" else name)
        if request.action == "category":
            await choose_preset(i, self.settings, request)
        else:
            await review(i, settings=self.settings, req=request)

    async def on_error(self, i: Interaction, error: Exception) -> None:
        await error_reply(i, error)


class ControlPanel(Menu):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings, persistent=True)
        for action in ("departments", "categories", "channels", "permissions"):
            self.button(action.title(), partial(self.open, action=action), f"gdg:control:{action}")

    async def open(self, i: Interaction, *, action: str) -> None:
        if action == "departments":
            await reply(i, "Select a department.", Directory(self.settings, staff=True))
            return
        if action == "categories":
            await i.response.send_modal(NameModal(self.settings, Request("category")))
            return
        menu = Menu(self.settings)
        types = [discord.ChannelType.category]
        if action == "permissions":
            types.extend([discord.ChannelType.text, discord.ChannelType.voice])
        select = ui.ChannelSelect(channel_types=types)

        async def pick(event: Interaction) -> None:
            target = select.values[0].id
            if action == "permissions":
                await choose_preset(event, self.settings, Request("permissions", target=target))
                return
            kinds = Menu(self.settings)

            async def create(click: Interaction, *, kind: str) -> None:
                await click.response.send_modal(
                    NameModal(self.settings, Request(kind, target=target))
                )

            for kind in ("text", "voice"):
                kinds.button(kind.title(), partial(create, kind=kind))
            await reply(event, "Choose channel type.", kinds)

        select.callback = pick
        menu.add_item(select)
        await reply(
            i,
            "Choose a category or channel."
            if action == "permissions"
            else "Choose a parent category.",
            menu,
        )
