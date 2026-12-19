from __future__ import annotations

import discord


def is_staff(interaction: discord.Interaction, staff_role_ids: frozenset[int]) -> bool:
    """Return True if the interacting member is staff in the current guild."""
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        return False

    permissions = interaction.user.guild_permissions
    if permissions.administrator or permissions.manage_guild:
        return True

    return any(role.id in staff_role_ids for role in interaction.user.roles)


async def require_staff(interaction: discord.Interaction, staff_role_ids: frozenset[int]) -> bool:
    """Check staff access and send an ephemeral denial when unauthorized."""
    if is_staff(interaction, staff_role_ids):
        return True

    message = "Only server staff can use this action."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)
    return False
