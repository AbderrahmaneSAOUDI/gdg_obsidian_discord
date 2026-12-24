from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

import discord
from filelock import FileLock, Timeout

from bot.config import Settings, load_settings
from bot.logging_utils import configure_logging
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
        self._panel_posted = False
        if settings.enable_policy:
            self.tree = discord.app_commands.CommandTree(self)
            self.tree.add_command(Management(settings), guild=discord.Object(int(GUILD)))

    async def setup_hook(self) -> None:
        self.add_view(HiView())
        self.add_view(ControlPanel(self.settings))
        self.add_view(Directory(self.settings))

    async def on_ready(self) -> None:
        LOGGER.info("Gateway ready.")
        await self._post_welcome_panel()

    async def _post_welcome_panel(self) -> None:
        channel_id = self.settings.welcome_channel_id
        if self._panel_posted or channel_id is None:
            return
        try:
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        except discord.HTTPException:
            LOGGER.exception("Could not fetch WELCOME_CHANNEL_ID (%s).", channel_id)
            return
        if not isinstance(channel, discord.TextChannel) or str(channel.guild.id) != GUILD:
            LOGGER.warning(
                "WELCOME_CHANNEL_ID (%s) is not a text channel in this server.", channel_id
            )
            self._panel_posted = True
            return
        try:
            await channel.send(
                "**GDG Ghardaia • Staff controls**\nChoose a management action.",
                view=ControlPanel(self.settings),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self._panel_posted = True
            LOGGER.info("Posted ControlPanel to WELCOME_CHANNEL_ID (%s).", channel_id)
        except discord.HTTPException:
            LOGGER.exception("Could not post ControlPanel to WELCOME_CHANNEL_ID (%s).", channel_id)

    def _channel_label(self, channel_id: int | None) -> str:
        if channel_id is None:
            return "unknown"
        channel = self.get_channel(channel_id)
        name = getattr(channel, "name", None)
        return f"#{name}" if name else str(channel_id)

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or str(interaction.guild.id) != GUILD:
            return
        data = interaction.data or {}
        action = data.get("custom_id") or data.get("name") or interaction.type.name
        user = interaction.user
        LOGGER.info(
            "[INTERACTION] %s by @%s (%s) in %s",
            action,
            user.name,
            user.id,
            self._channel_label(interaction.channel_id),
        )

    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or str(message.guild.id) != GUILD:
            return
        if self.user is not None and message.author.id == self.user.id:
            return
        attachments = len(message.attachments)
        att_text = f", {attachments} attachment(s)" if attachments else ""
        LOGGER.info(
            "[MESSAGE] %s @%s (%s): id=%s, %s char(s)%s",
            self._channel_label(message.channel.id),
            message.author.name,
            message.author.id,
            message.id,
            len(message.content or ""),
            att_text,
        )

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if payload.guild_id is None or str(payload.guild_id) != GUILD:
            return
        LOGGER.info(
            "[EDIT] %s message id=%s",
            self._channel_label(payload.channel_id),
            payload.message_id,
        )

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.guild_id is None or str(payload.guild_id) != GUILD:
            return
        LOGGER.info(
            "[DELETE] %s message id=%s",
            self._channel_label(payload.channel_id),
            payload.message_id,
        )

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        if payload.guild_id is None or str(payload.guild_id) != GUILD:
            return
        LOGGER.info(
            "[BULK DELETE] %s deleted %s message(s)",
            self._channel_label(payload.channel_id),
            len(payload.message_ids),
        )

    async def on_member_join(self, member: discord.Member) -> None:
        if str(member.guild.id) != GUILD:
            return
        LOGGER.info(
            "[JOIN] @%s (%s) joined %s (bot=%s)",
            member.name,
            member.id,
            member.guild.name,
            member.bot,
        )
        if (
            self.settings.dry_run
            or not self.settings.enable_new_role
            or not self.settings.enable_policy
            or member.bot
        ):
            return
        try:
            await change(Live(self, member.guild), str(self.user.id), str(member.id), "join")
        except Exception:
            LOGGER.exception("NEW assignment failed. IR-HR review needed.")

    async def on_member_remove(self, member: discord.Member) -> None:
        if str(member.guild.id) != GUILD:
            return
        LOGGER.info("[LEAVE] @%s (%s) left %s", member.name, member.id, member.guild.name)

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if str(after.guild.id) != GUILD:
            return
        changes: list[str] = []
        if before.nick != after.nick:
            changes.append(f"nick {before.nick!r} -> {after.nick!r}")
        before_roles = {r.id: r.name for r in before.roles}
        after_roles = {r.id: r.name for r in after.roles}
        added = [name for rid, name in after_roles.items() if rid not in before_roles]
        removed = [name for rid, name in before_roles.items() if rid not in after_roles]
        if added:
            changes.append(f"+roles: {', '.join(added)}")
        if removed:
            changes.append(f"-roles: {', '.join(removed)}")
        if changes:
            LOGGER.info("[MEMBER] @%s (%s): %s", after.name, after.id, "; ".join(changes))

    async def on_member_ban(self, guild: discord.Guild, user: discord.User) -> None:
        if str(guild.id) != GUILD:
            return
        LOGGER.warning("[BAN] @%s (%s) banned from %s", user.name, user.id, guild.name)

    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        if str(guild.id) != GUILD:
            return
        LOGGER.info("[UNBAN] @%s (%s) unbanned from %s", user.name, user.id, guild.name)

    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        if str(channel.guild.id) != GUILD:
            return
        LOGGER.info("[CHANNEL] created #%s (%s, %s)", channel.name, channel.id, channel.type)

    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if str(channel.guild.id) != GUILD:
            return
        LOGGER.warning("[CHANNEL] deleted #%s (%s, %s)", channel.name, channel.id, channel.type)

    async def on_guild_channel_update(
        self,
        before: discord.abc.GuildChannel,
        after: discord.abc.GuildChannel,
    ) -> None:
        if str(after.guild.id) != GUILD:
            return
        changes: list[str] = []
        if before.name != after.name:
            changes.append(f"name {before.name!r} -> {after.name!r}")
        if before.category_id != after.category_id:
            changes.append(f"category {before.category_id} -> {after.category_id}")
        if before.overwrites != after.overwrites:
            changes.append("overwrites updated")
        if changes:
            LOGGER.info("[CHANNEL] updated #%s (%s): %s", after.name, after.id, "; ".join(changes))

    async def on_guild_role_create(self, role: discord.Role) -> None:
        if str(role.guild.id) != GUILD:
            return
        LOGGER.info("[ROLE] created @%s (%s)", role.name, role.id)

    async def on_guild_role_delete(self, role: discord.Role) -> None:
        if str(role.guild.id) != GUILD:
            return
        LOGGER.warning("[ROLE] deleted @%s (%s)", role.name, role.id)

    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        if str(after.guild.id) != GUILD:
            return
        changes: list[str] = []
        if before.name != after.name:
            changes.append(f"name {before.name!r} -> {after.name!r}")
        if before.permissions != after.permissions:
            changes.append("permissions updated")
        if before.color != after.color:
            changes.append(f"color {before.color} -> {after.color}")
        if changes:
            LOGGER.info("[ROLE] updated @%s (%s): %s", after.name, after.id, "; ".join(changes))

    async def on_thread_create(self, thread: discord.Thread) -> None:
        if str(thread.guild.id) != GUILD:
            return
        LOGGER.info("[THREAD] created #%s (%s)", thread.name, thread.id)

    async def on_thread_delete(self, thread: discord.Thread) -> None:
        if str(thread.guild.id) != GUILD:
            return
        LOGGER.warning("[THREAD] deleted #%s (%s)", thread.name, thread.id)

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if str(member.guild.id) != GUILD:
            return
        if before.channel != after.channel:
            if before.channel is None and after.channel is not None:
                LOGGER.info("[VOICE] @%s joined #%s", member.name, after.channel.name)
            elif after.channel is None and before.channel is not None:
                LOGGER.info("[VOICE] @%s left #%s", member.name, before.channel.name)
            elif before.channel is not None and after.channel is not None:
                LOGGER.info(
                    "[VOICE] @%s moved #%s -> #%s",
                    member.name,
                    before.channel.name,
                    after.channel.name,
                )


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
    configure_logging()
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
