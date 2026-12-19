"""Keep new Discord channel types visible without treating them as editable."""

from __future__ import annotations

import logging
from typing import Any

import discord
from discord.channel import _guild_channel_factory

LOGGER = logging.getLogger(__name__)


class UnknownChannel(discord.abc.GuildChannel):
    """Inventory fields and overwrite decoding only for unsupported channel types."""

    def __init__(self, guild: discord.Guild, data: dict[str, Any]) -> None:
        self.guild = guild
        self.id = int(data["id"])
        self.type = f"Unknown ({data['type']})"
        self.name = data.get("name") or self.type
        self.position = data.get("position", 0)
        self.category_id = int(data["parent_id"]) if data.get("parent_id") else None
        self._fill_overwrites(data)


async def fetch_channels(
    guild: discord.Guild, *, strict: bool = False
) -> list[discord.abc.GuildChannel]:
    if not strict:
        try:
            return list(await guild.fetch_channels())
        except discord.InvalidData:
            pass
    # Mirror discord.py's decoder for unknown types and for policy reads where an
    # omitted overwrite array must never be interpreted as an empty one.
    state = guild._state
    payload = await state.http.get_all_guild_channels(guild.id)
    result = []
    seen = set()
    for data in payload:
        if strict and (
            data["id"] in seen
            or not isinstance(data.get("permission_overwrites"), list)
            or str(data.get("guild_id", guild.id)) != str(guild.id)
            or any(
                not {"allow", "deny", "id", "type"} <= ow.keys()
                for ow in data["permission_overwrites"]
            )
        ):
            raise discord.InvalidData("Incomplete channel permission payload.")
        seen.add(data["id"])
        factory, kind = _guild_channel_factory(data["type"])
        if factory is None:
            LOGGER.warning("Including unsupported channel type %s as read-only", kind)
            result.append(UnknownChannel(guild, data))
        else:
            result.append(factory(guild=guild, state=state, data=data))
    return result
