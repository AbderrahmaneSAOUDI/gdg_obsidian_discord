from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Callable, Coroutine
from contextlib import closing
from dataclasses import replace
from functools import partial
from typing import Any

import discord
from discord import ui

from bot.checks import can_manage, require_staff
from bot.config import DEPARTMENTS, Settings
from bot.inventory import export_inventory, save_inventory
from bot.policy.model import GUILD, ROLES, TECH
from bot.views.access import AccessMenu
from bot.views.clear_messages import CLEAR_BUTTON_CUSTOM_ID, MemberSelectView
from bot.workspaces import Preset, Problem, Request, category_for, preview, role

LOGGER = logging.getLogger(__name__)
type Interaction = discord.Interaction
type Handler = Callable[[Interaction], Coroutine[Any, Any, None]]
EXPORT_LOCK = asyncio.Lock()
EXPORT_TIMEOUT_SECONDS = 720
NO_PINGS = discord.AllowedMentions.none()


async def reply(i: Interaction, text: str, view: ui.View | None = None) -> None:
    send = i.followup.send if i.response.is_done() else i.response.send_message
    if view is None:
        await send(text, ephemeral=True, allowed_mentions=NO_PINGS)
    else:
        await send(text, view=view, ephemeral=True, allowed_mentions=NO_PINGS)


async def error_reply(i: Interaction, exc: Exception) -> None:
    if isinstance(exc, discord.InteractionResponded) or (
        isinstance(exc, discord.HTTPException) and exc.code in {10062, 40060, 50027}
    ):
        # A lost acknowledgement race cannot be retried, even if is_done() is false.
        LOGGER.warning("Interaction expired or already acknowledged. Check for duplicate bots.")
        return
    if isinstance(exc, Problem):
        message = str(exc)
    else:
        LOGGER.error("Panel action failed", exc_info=exc)
        message = "Action failed. Check bot permissions and try again."
    try:
        await reply(i, message)
    except (discord.HTTPException, discord.InteractionResponded):
        LOGGER.exception("Could not deliver the private panel error")


class Menu(ui.View):
    def __init__(
        self, settings: Settings, *, persistent: bool = False, public: bool = False
    ) -> None:
        super().__init__(timeout=None if persistent else 120)
        self.settings = settings
        self.public = public

    async def interaction_check(self, i: Interaction) -> bool:
        if not i.guild or str(i.guild.id) != GUILD or not isinstance(i.user, discord.Member):
            await reply(i, "Use this panel in the configured server.")
            return False
        if self.public:
            return True
        if not await require_staff(i, self.settings.staff_role_ids):
            return False
        if (
            self.settings.enable_policy
            and i.data
            and i.data.get("custom_id") == "gdg:control:access"
        ):
            return True
        if any(str(r.id) == ROLES[TECH] for r in i.user.roles):
            await reply(i, "Private reports are restricted.")
            return False
        return True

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
        menu.button("Preview workspace", partial(review, settings=self.settings, req=request))
        await reply(i, "\n".join(lines), menu)


async def review(i: Interaction, *, settings: Settings, req: Request) -> None:
    await i.response.defer(ephemeral=True, thinking=True)
    plan = await preview(i.guild, settings, req)
    await reply(i, "Legacy preview only. Use /gdg plan for approved scopes.\n" + plan.summary)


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
        if not await Menu(self.settings).interaction_check(i):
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
        from bot.views.departments import open_departments

        update = ui.Button(
            label="Update Departments", emoji="🔄", custom_id="gdg:departments:update"
        )
        update.callback = partial(open_departments, settings=settings)
        self.add_item(update)
        self.button("Export server", self.export, "gdg:control:export")

        clear_btn: ui.Button[ControlPanel] = ui.Button(
            label="Clear user messages",
            style=discord.ButtonStyle.danger,
            custom_id=CLEAR_BUTTON_CUSTOM_ID,
        )
        clear_btn.callback = self.clear_messages
        self.add_item(clear_btn)

        if settings.enable_policy:
            self.button("مراجعة الوصول", self.access, "gdg:control:access")

    async def clear_messages(self, i: Interaction) -> None:
        if not await self.interaction_check(i):
            return
        await reply(
            i,
            "Choose the member whose messages you want to scan and clear.",
            MemberSelectView(self.settings),
        )

    async def access(self, i: Interaction) -> None:
        if not self.settings.enable_policy or not await require_staff(
            i, self.settings.staff_role_ids
        ):
            return
        group = i.client.tree.get_command("gdg", guild=i.guild)
        label = "معاينة فقط" if self.settings.dry_run else "راجع فرق الخطة قبل اعتمادها"
        await reply(i, label + " · تتطلب صيانة مسؤول ديسكورد اعتماد IR-HR.", AccessMenu(group))

    async def export(self, i: Interaction) -> None:
        if not await self.interaction_check(i):
            return
        if EXPORT_LOCK.locked():
            await reply(i, "Another export is running. Try again shortly.")
            return
        async with EXPORT_LOCK:
            await i.response.defer(ephemeral=True, thinking=True)
            LOGGER.info("[EXPORT] Starting inventory (guild %s, staff %s)", i.guild.id, i.user.id)
            try:
                data, status = await asyncio.wait_for(
                    export_inventory(i.guild, self.settings.enable_member_export),
                    timeout=EXPORT_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                LOGGER.error("[EXPORT] Inventory timed out (guild %s)", i.guild.id)
                await reply(i, "Export timed out. Check the bot logs and try again.")
                return
            # Recheck staff membership after the potentially long roster fetch.
            LOGGER.info("[EXPORT] Checking staff access before delivery")
            member = await i.guild.fetch_member(i.user.id)
            if not can_manage(member, self.settings.staff_role_ids) or any(
                str(r.id) == ROLES[TECH] for r in member.roles
            ):
                await reply(i, "Staff access is required to download this export.")
                return
            saved = await asyncio.to_thread(save_inventory, data, i.guild.id)
            LOGGER.info("[EXPORT] Saved workbook to %s", saved)
            if len(data) > i.filesize_limit:
                await reply(
                    i, "Workbook saved in server_exports, but exceeds Discord's upload limit."
                )
                return
            with closing(
                discord.File(io.BytesIO(data), filename=f"gdg-{i.guild.id}.xlsx")
            ) as attachment:
                LOGGER.info("[EXPORT] Uploading workbook")
                await i.followup.send(
                    f"Private server inventory saved in server_exports. {status}",
                    file=attachment,
                    ephemeral=True,
                    allowed_mentions=NO_PINGS,
                )
            LOGGER.info("[EXPORT] Delivered inventory (guild %s, staff %s)", i.guild.id, i.user.id)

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
        if action == "permissions" and self.settings.enable_policy:
            menu.button("مراجعة الوصول", self.access)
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
