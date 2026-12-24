"""Read-only Discord inventory rendered as an in-memory workbook."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import tempfile
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

import discord
import xlsxwriter

from bot.channels import fetch_channels

LOGGER = logging.getLogger(__name__)

type Row = tuple[str | int, ...]


def save_inventory(data: bytes, guild_id: int, export_dir: Path | None = None) -> Path:
    """Save a private workbook without overwriting an earlier export."""
    directory = export_dir or Path(__file__).resolve().parents[2] / "server_exports"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    fd, filename = tempfile.mkstemp(
        prefix=f"gdg-{guild_id}-{stamp}-", suffix=".xlsx", dir=directory
    )
    path = Path(filename)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def flags(permissions: discord.Permissions) -> str:
    return ", ".join(
        "view_channel" if name == "read_messages" else name
        for name, enabled in permissions
        if enabled
    )


def workbook(
    guild: discord.Guild,
    roles: list[discord.Role],
    channels: list[discord.abc.GuildChannel],
    members: list[discord.Member] | None,
    status: str,
) -> bytes:
    output = io.BytesIO()
    options = {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False}
    with xlsxwriter.Workbook(output, options) as book:
        header = book.add_format({"bold": True, "bg_color": "#174EA6", "font_color": "white"})

        def sheet(name: str, columns: str, rows: Iterable[Row]) -> None:
            tab = book.add_worksheet(name)
            titles = columns.split("|")
            tab.freeze_panes(1, 1)
            tab.write_row(0, 0, titles, header)
            widths = [max(len(t) + 4, 16) for t in titles]
            n = 0
            for n, row in enumerate(rows, 1):
                for index, value in enumerate(row):
                    if isinstance(value, str):
                        tab.write_string(n, index, value)
                    else:
                        tab.write_number(n, index, value)
                    widths[index] = min(65, max(widths[index], len(str(value)) + 2))
            for col, width in enumerate(widths):
                tab.set_column(col, col, width)
            tab.autofilter(0, 0, max(1, n), len(titles) - 1)

        categories = {c.id: c for c in channels if isinstance(c, discord.CategoryChannel)}
        others = [c for c in channels if c.id not in categories]
        children = Counter(c.category_id for c in others)
        roster = sorted(members or [], key=lambda m: m.id)
        users = {m.id: m.display_name for m in roster}
        role_names = {r.id: r.name for r in roles}
        memberships = Counter(r.id for m in roster for r in m.roles)
        overrides = []
        sync = {}
        for c in channels:
            parent = categories.get(c.category_id)
            sync[c.id] = ("Yes" if c.overwrites == parent.overwrites else "No") if parent else ""
            # PermissionOverwrite.pair() drops flags unknown to this discord.py release.
            raw = {(ow.is_role(), ow.id): ow for ow in getattr(c, "_overwrites", ())}
            for target, overwrite in c.overwrites.items():
                is_role = (
                    isinstance(target, discord.Role)
                    or getattr(target, "type", None) is discord.Role
                )
                names = role_names if is_role else users
                allow, deny = overwrite.pair()
                if original := raw.get((is_role, target.id)):
                    allow = discord.Permissions(original.allow)
                    deny = discord.Permissions(original.deny)
                overrides.append(
                    (
                        c.name,
                        str(c.id),
                        str(c.type),
                        "Role" if is_role else "Member",
                        names.get(target.id, "Unresolved"),
                        str(target.id),
                        flags(allow),
                        flags(deny),
                        str(allow.value),
                        str(deny.value),
                    )
                )
        sheet(
            "Overview",
            "Item|Value",
            [
                ("Server", guild.name),
                ("Server ID", str(guild.id)),
                ("Owner ID", str(guild.owner_id)),
                ("Exported UTC", datetime.now(UTC).isoformat(timespec="seconds")),
                ("Roster status", status),
                ("Members including bots", len(roster) if members is not None else "Unavailable"),
                ("Categories", len(categories)),
                ("Channels excluding threads", len(others)),
                ("Roles including @everyone", len(roles)),
                ("Permission overrides", len(overrides)),
                ("Unsynced channels", list(sync.values()).count("No")),
                ("Uncategorized channels", children[None]),
                ("Administrator roles", sum(r.permissions.administrator for r in roles)),
                ("Access model", "Roles give base permissions. Overrides show explicit changes."),
                ("Scope", "No threads, messages or calculated per-member channel access."),
            ],
        )
        sheet(
            "Members",
            "Display name|Username|User ID|Bot|Joined UTC|Roles excluding @everyone|Administrator",
            (
                (
                    m.display_name,
                    m.name,
                    str(m.id),
                    "Yes" if m.bot else "No",
                    m.joined_at.isoformat() if m.joined_at else "",
                    ", ".join(r.name for r in m.roles if r.id != guild.id),
                    "Yes" if m.guild_permissions.administrator else "No",
                )
                for m in roster
            ),
        )
        sheet(
            "Categories",
            "Category|Category ID|Position|Channels|Overrides",
            (
                (c.name, str(c.id), c.position, children[c.id], len(c.overwrites))
                for c in sorted(categories.values(), key=lambda c: c.position)
            ),
        )
        sheet(
            "Channels",
            "Channel|Channel ID|Type|Category|Category ID|Position|Synced|Overrides",
            (
                (
                    c.name,
                    str(c.id),
                    str(c.type),
                    categories[c.category_id].name if c.category_id in categories else "",
                    str(c.category_id or ""),
                    c.position,
                    sync[c.id],
                    len(c.overwrites),
                )
                for c in sorted(others, key=lambda c: (c.category_id or 0, c.position))
            ),
        )
        sheet(
            "Roles",
            "Role|Role ID|Position|Managed|Members|Administrator|Server permissions|"
            "Permission bits",
            (
                (
                    r.name,
                    str(r.id),
                    r.position,
                    "Yes" if r.managed else "No",
                    memberships[r.id] if members is not None else "",
                    "Yes" if r.permissions.administrator else "No",
                    flags(r.permissions),
                    str(r.permissions.value),
                )
                for r in sorted(roles, key=lambda r: -r.position)
            ),
        )
        sheet(
            "Permissions",
            "Channel or category|Channel ID|Type|Target type|Target|Target ID|"
            "Allow|Deny|Allow bits|Deny bits",
            overrides,
        )
        sheet(
            "Role assignments",
            "Member|User ID|Role|Role ID",
            (
                (m.display_name, str(m.id), r.name, str(r.id))
                for m in roster
                for r in m.roles
                if r.id != guild.id
            ),
        )
    return output.getvalue()


async def export_inventory(guild: discord.Guild, include_members: bool) -> tuple[bytes, str]:
    LOGGER.info("[EXPORT] Fetching server roles (guild %s)", guild.id)
    roles = await guild.fetch_roles()
    LOGGER.info("[EXPORT] Fetching channels (%s roles)", len(roles))
    channels = await fetch_channels(guild)
    LOGGER.info("[EXPORT] Fetched %s channels", len(channels))
    members = None
    status = "Roster omitted. Enable Server Members Intent and ENABLE_MEMBER_EXPORT=true."
    if include_members:
        try:
            LOGGER.info("[EXPORT] Fetching member roster")
            members = [m async for m in guild.fetch_members(limit=None)]
            if (isinstance(guild.member_count, int) and guild.member_count != len(members)) or len(
                {m.id for m in members}
            ) != len(members):
                raise discord.ClientException("Incomplete or changing member list")
            status = f"Members including bots: {len(members)}."
            LOGGER.info("[EXPORT] Fetched %s members", len(members))
        except (discord.HTTPException, discord.ClientException):
            members = None
            LOGGER.exception("Roster unavailable for guild %s", guild.id)
            status = "Roster omitted. Member fetch failed. Check Server Members Intent and retry."
    LOGGER.info("[EXPORT] Building workbook")
    data = await asyncio.to_thread(workbook, guild, roles, channels, members, status)
    LOGGER.info("[EXPORT] Workbook ready (%s bytes)", len(data))
    return data, status
