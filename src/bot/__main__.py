from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

import discord
from filelock import FileLock, Timeout

from bot.config import Settings, load_settings
from bot.policy.commands import Management
from bot.policy.live import Live, prevent_duplicate_creation
from bot.policy.membership import change
from bot.policy.model import GUILD
from bot.views import ControlPanel, Directory, HiView

LOGGER = logging.getLogger("gdg_bot")


class GdgBot(discord.Client):
    """Button panels and opt-in guild commands. Startup performs no server writes."""

    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.default()
        intents.members = settings.enable_member_export or settings.enable_policy
        intents.message_content = settings.enable_message_export
        super().__init__(
            intents=intents, chunk_guilds_at_startup=False, http_trace=prevent_duplicate_creation()
        )
        self.settings = settings
        if settings.enable_policy:
            self.tree = discord.app_commands.CommandTree(self)
            self.tree.add_command(Management(settings), guild=discord.Object(int(GUILD)))

    async def setup_hook(self) -> None:
        self.add_view(HiView())
        self.add_view(ControlPanel(self.settings))
        self.add_view(Directory(self.settings))

    async def on_ready(self) -> None:
        LOGGER.info("Gateway ready. No server changes on connect.")

    async def on_member_join(self, member: discord.Member) -> None:
        if (
            self.settings.dry_run
            or not self.settings.enable_new_role
            or not self.settings.enable_policy
            or member.bot
            or str(member.guild.id) != GUILD
        ):
            return
        try:
            await change(Live(self, member.guild), str(self.user.id), str(member.id), "join")
        except Exception:
            LOGGER.exception("NEW assignment failed. IR-HR review needed.")


async def register(bot: GdgBot) -> None:
    """Explicit installation only. Upsert our guild group, preserving other commands."""
    if not bot.settings.enable_policy or bot.settings.dry_run:
        raise ValueError("Command registration is disabled in preview mode.")
    async with bot:
        await bot.login(bot.settings.token)
        command = bot.tree.get_command("gdg", guild=discord.Object(int(GUILD)))
        await bot.http.upsert_guild_command(
            bot.application_id, int(GUILD), command.to_dict(bot.tree)
        )


def build_bot(settings: Settings) -> GdgBot:
    return GdgBot(settings)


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

    # The Discord gateway can deliver one click to multiple connected processes.
    # Hold the OS lock for the whole session, including reconnects.
    lock = FileLock(Path.home() / ".cache" / "gdg-ghardaia" / "bot.lock")
    try:
        with lock.acquire(timeout=0):
            bot = build_bot(settings)
            if sys.argv[1:] == ["register-gdg"]:
                asyncio.run(register(bot))
            else:
                bot.run(settings.token, log_handler=None)
    except Timeout:
        LOGGER.error("GDG bot is already running. Stop the existing instance before restarting.")
        sys.exit(1)


if __name__ == "__main__":
    main()
