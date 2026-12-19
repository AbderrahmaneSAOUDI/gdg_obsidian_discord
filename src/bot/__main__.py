from __future__ import annotations

import logging
import sys
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from bot.checks import require_staff
from bot.config import Settings, load_settings
from bot.views import ControlPanel, Directory, HiView

LOGGER = logging.getLogger("gdg_bot")
HI_PANEL_TEXT = "Hi! Click the button below to say hi! 👋"


class GdgBot(commands.Bot):
    """Minimal button-driven Discord bot for GDG Ghardaia."""

    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self.settings = settings
        self._welcome_sent = False

    async def setup_hook(self) -> None:
        self.add_view(HiView())
        self.add_view(ControlPanel(self.settings))
        self.add_view(Directory(self.settings))
        if self.settings.guild_id is not None:
            guild = discord.Object(id=self.settings.guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            LOGGER.info("Synced %d command(s) to guild %s", len(synced), self.settings.guild_id)
        else:
            synced = await self.tree.sync()
            LOGGER.info("Synced %d global command(s)", len(synced))

    async def _send_welcome_hi(self, channel_id: int) -> None:
        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                LOGGER.exception("Failed to fetch WELCOME_CHANNEL_ID=%s", channel_id)
                return

        if not isinstance(channel, discord.abc.Messageable):
            LOGGER.warning("WELCOME_CHANNEL_ID=%s is not a messageable channel", channel_id)
            return

        try:
            await channel.send(HI_PANEL_TEXT, view=HiView())
        except (discord.Forbidden, discord.HTTPException):
            LOGGER.exception("Failed to send hi message to WELCOME_CHANNEL_ID=%s", channel_id)
            return

        LOGGER.info("Posted Hi button panel to WELCOME_CHANNEL_ID=%s", channel_id)

    async def on_ready(self) -> None:
        user_id = self.user.id if self.user is not None else "unknown"
        LOGGER.info("Logged in as %s (id=%s)", self.user, user_id)

        if self.settings.welcome_channel_id is not None and not self._welcome_sent:
            self._welcome_sent = True
            await self._send_welcome_hi(self.settings.welcome_channel_id)


def build_bot(settings: Settings) -> GdgBot:
    """Create the bot instance and register its starter commands."""
    bot = GdgBot(settings)

    @bot.tree.command(name="hi", description="Post the GDG Ghardaia Hi button panel.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def hi_command(interaction: discord.Interaction) -> None:
        if not await require_staff(interaction, bot.settings.staff_role_ids):
            return
        await interaction.response.send_message(
            HI_PANEL_TEXT,
            view=HiView(),
        )

    @bot.tree.command(name="panel", description="Post the staff controls or member directory.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def panel(
        interaction: discord.Interaction, kind: Literal["staff", "directory"] = "staff"
    ) -> None:
        if not await require_staff(interaction, bot.settings.staff_role_ids):
            return
        if bot.settings.guild_id and interaction.guild_id != bot.settings.guild_id:
            await interaction.response.send_message("Wrong server.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if kind == "staff":
            await interaction.channel.send(
                "**GDG Ghardaia • Staff controls**", view=ControlPanel(bot.settings)
            )
        else:
            await interaction.channel.send(
                "**GDG Ghardaia • Departments**", view=Directory(bot.settings)
            )
        await interaction.followup.send("Panel posted.", ephemeral=True)

    @bot.tree.error
    async def on_app_command_error(
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        LOGGER.exception("App command error: %s", error)
        message = "Something went wrong while running this action."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    return bot


def main() -> None:
    """Configure logging, load settings, and run the bot."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        settings = load_settings()
    except ValueError as exc:
        LOGGER.error("Configuration error: %s", exc)
        sys.exit(1)

    bot = build_bot(settings)
    bot.run(settings.token, log_handler=None)


if __name__ == "__main__":
    main()
