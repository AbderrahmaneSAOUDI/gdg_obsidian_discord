from __future__ import annotations

import discord

HI_BUTTON_CUSTOM_ID = "gdg:hi:greet"


class HiView(discord.ui.View):
    """Minimal persistent button panel that greets members who click it."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Say Hi",
        style=discord.ButtonStyle.primary,
        emoji="👋",
        custom_id=HI_BUTTON_CUSTOM_ID,
    )
    async def say_hi(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[HiView],
    ) -> None:
        del button
        await interaction.response.send_message(
            f"Hi, {interaction.user.mention}! 👋 Welcome to GDG Ghardaia.",
            ephemeral=True,
        )
