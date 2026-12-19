"""Build a reviewable change from live Discord state before applying it."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from enum import StrEnum

import discord

from bot.config import Department, Settings

LOGGER = logging.getLogger(__name__)
type Channel = discord.CategoryChannel | discord.TextChannel | discord.VoiceChannel
type Access = dict[discord.Role | discord.Member, discord.PermissionOverwrite]


class Problem(Exception):
    """Safe validation feedback for the requesting staff member."""


class Preset(StrEnum):
    EVERYONE = "Everyone"
    MEMBERS = "Members Only"
    DEPARTMENT = "Department"
    STAFF = "Staff Only"
    ANNOUNCEMENT = "Announcement"
    COLLABORATION = "Collaboration"


@dataclass(frozen=True)
class Request:
    action: str
    name: str = ""
    target: int | None = None
    preset: Preset = Preset.STAFF
    teams: tuple[str, ...] = ()


def category_for(team: Department, channels: list[Channel]) -> discord.CategoryChannel | None:
    matches = [
        c
        for c in channels
        if isinstance(c, discord.CategoryChannel)
        and (
            c.id == team.category_id
            if team.category_id
            else c.name.casefold() == team.name.casefold()
        )
    ]
    if len(matches) > 1 or (team.category_id and not matches):
        raise Problem(f"Check {team.name.upper()}_CATEGORY_ID. Category missing or ambiguous.")
    return matches[0] if matches else None


def role(guild: discord.Guild, rid: int | None) -> discord.Role:
    result = guild.get_role(rid) if rid else None
    if not result or result.is_default() or result.managed:
        raise Problem("Configure a valid existing role for this audience.")
    return result


def access(guild: discord.Guild, settings: Settings, req: Request) -> Access:
    staff = [role(guild, r) for r in sorted(settings.staff_role_ids)]
    audience = []
    if req.preset == Preset.MEMBERS:
        audience.append(role(guild, settings.member_role_id))
    elif req.preset in (Preset.DEPARTMENT, Preset.COLLABORATION, Preset.ANNOUNCEMENT):
        teams = [t for t in settings.departments if t.name in req.teams]
        if len(teams) != len(req.teams) or not teams:
            raise Problem("Choose a department.")
        if req.preset == Preset.DEPARTMENT and len(teams) != 1:
            raise Problem("Choose one department.")
        if req.preset == Preset.COLLABORATION and len(teams) < 2:
            raise Problem("Choose at least two departments.")
        audience = [role(guild, t.role_id) for t in teams]

    def rights(write: bool) -> discord.PermissionOverwrite:
        return discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=write,
            send_messages_in_threads=write,
            create_public_threads=write,
            create_private_threads=write,
            connect=True,
            speak=write,
        )

    public = req.preset == Preset.EVERYONE
    result: Access = {
        guild.default_role: rights(True)
        if public
        else discord.PermissionOverwrite(view_channel=False)
    }
    for r in audience:
        result[r] = rights(req.preset != Preset.ANNOUNCEMENT)
    for r in staff:
        result[r] = rights(True)
    result[guild.me] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
    return result


def signature(overwrites: Access) -> tuple:
    return tuple(
        sorted(
            (t.id, allow.value, deny.value)
            for t, ow in overwrites.items()
            for allow, deny in [ow.pair()]
        )
    )


def describe(overwrites: Access) -> str:
    lines = []
    for t, ow in overwrites.items():
        label = f"ID {t.id}"
        if isinstance(t, discord.Role):
            label = "@everyone" if t.is_default() else t.mention
        if ow.view_channel is False:
            mode = "hidden"
        elif ow.send_messages is False:
            mode = "read only"
        elif ow.send_messages:
            mode = "write"
        else:
            mode = "custom"
        lines.append(f"{label} ({mode})")
    return ", ".join(lines) or "Server defaults"


@dataclass
class Plan:
    request: Request
    target: Channel | None
    rules: Access
    create: list[tuple[str, str]]
    summary: str
    snapshot: tuple
    announcements: Access | None

    async def apply(self, guild: discord.Guild, actor: int) -> str:
        reason = f"GDG {self.request.action} confirmed by {actor}"
        done = []
        parent = self.target
        try:
            if self.request.action == "permissions" and parent:
                await parent.edit(overwrites=self.rules, reason=reason)
                LOGGER.info("%s updated %s", reason, parent.id)
                return f"Updated permissions for {parent.mention}."
            for kind, name in self.create:
                if kind == "category":
                    parent = await guild.create_category(name, overwrites=self.rules, reason=reason)
                    created = parent
                else:
                    create = (
                        guild.create_voice_channel if kind == "voice" else guild.create_text_channel
                    )
                    rules = self.rules
                    if self.request.action == "workspace" and name == "announcements":
                        rules = self.announcements
                    created = await create(name, category=parent, overwrites=rules, reason=reason)
                done.append(created.mention)
                LOGGER.info("%s created %s", reason, created.id)
        except discord.HTTPException:
            LOGGER.exception("%s failed", reason)
            return (
                "Stopped. Confirmed changes: "
                + (", ".join(done) or "none")
                + ". Check Discord and bot permissions, then preview again."
            )
        return "Created " + ", ".join(done)


async def preview(guild: discord.Guild, settings: Settings, req: Request) -> Plan:
    channels = await guild.fetch_channels()
    target = next((c for c in channels if c.id == req.target), None)
    create = []
    notes = []
    if req.action == "workspace":
        team = next(t for t in settings.departments if t.name == req.teams[0])
        target = category_for(team, channels)
        if not target:
            create.append(("category", team.name))
        elif any(t.category_id == target.id and t != team for t in settings.departments):
            raise Problem("That category belongs to another department.")
    elif req.action == "category":
        if any(
            isinstance(c, discord.CategoryChannel) and c.name.casefold() == req.name.casefold()
            for c in channels
        ):
            raise Problem("That category already exists.")
        create.append(("category", req.name))
    elif req.action == "permissions":
        if not isinstance(
            target, (discord.CategoryChannel, discord.TextChannel, discord.VoiceChannel)
        ):
            raise Problem("Select an existing category, text or voice channel.")
    elif req.action not in ("text", "voice") or not isinstance(target, discord.CategoryChannel):
        raise Problem("Select an existing category.")

    if req.action in ("text", "voice", "category") and not re.fullmatch(r"[\w-]{1,80}", req.name):
        raise Problem("Use 1-80 letters, digits, underscores or hyphens.")
    perms = target.permissions_for(guild.me) if target else guild.me.guild_permissions
    if not (perms.manage_channels and perms.manage_roles and perms.view_channel):
        raise Problem("Bot needs View Channel, Manage Channels and Manage Roles.")
    children = [c for c in channels if target and c.category_id == target.id]
    if req.action in ("text", "voice"):
        if any(c.name.casefold() == req.name.casefold() for c in children):
            raise Problem("That channel already exists here.")
        rules = target.overwrites
        if any(isinstance(t, discord.Object) for t in rules):
            raise Problem("Category has uncached overwrites. Review it in Discord first.")
        create.append((req.action, req.name))
        notes.append("Copy category permissions exactly.")
    else:
        rules = access(guild, settings, req)
    if req.action == "workspace":
        if target and signature(target.overwrites) != signature(rules):
            raise Problem("Category differs from the department preset. Review Permissions first.")
        for name in ("announcements", "general", "tasks", "resources", "Meeting Room"):
            if any(c.name.casefold() == name.casefold() for c in children):
                notes.append(f"Keep existing {name} unchanged. Check its access separately.")
            else:
                create.append(("voice" if name == "Meeting Room" else "text", name))
        if not create:
            raise Problem("Workspace already exists. No changes needed.")
        notes.append("New announcements channel is read-only for the department.")
    if req.action == "permissions":
        notes.append("Replace ALL existing overrides, including individual exceptions.")
        notes.append("Current: " + describe(target.overwrites))
        if target.category_id:
            notes.append("Channel may stop syncing with its category.")
    if target:
        notes.insert(0, f"Target: {discord.utils.escape_markdown(target.name)} ({target.id})")
        for c in children:
            synced = signature(c.overwrites) == signature(target.overwrites)
            if req.action == "permissions" or not synced:
                notes.append(
                    f"{c.mention} " + ("synced, affected" if synced else "unsynced, unchanged")
                )
    notes.extend(f"Create {kind}: {name}" for kind, name in create)
    label = "Category copy" if req.action in ("text", "voice") else req.preset.value
    notes.append(label + ": " + describe(rules))
    notes.append("Administrators retain access. Confirm within 90 seconds.")
    summary = "\n".join(notes)
    if len(summary) > 1900:
        raise Problem("Too many overrides or channels to review safely here.")
    snapshot = (
        summary,
        signature(rules),
        signature(target.overwrites) if target else (),
        target.category_id if target else None,
        sorted((c.id, c.name, signature(c.overwrites)) for c in children),
    )
    announcements = (
        access(guild, settings, replace(req, preset=Preset.ANNOUNCEMENT))
        if req.action == "workspace"
        else None
    )
    return Plan(req, target, rules, create, summary, snapshot, announcements)
