---
name: discord-staff-security
description: >-
  Use this skill when adding or modifying staff-only Discord commands, buttons,
  modals, role checks, environment configuration, or secrets handling in this bot.
---

# Discord Staff Access & Security

Follow this checklist whenever adding or editing a management action, panel trigger, or config option.

## 1. Double-Gate Management Commands

Every staff-only slash command that posts or manages a panel must apply both Discord-level and runtime checks:

```python
@bot.tree.command(name="example", description="Staff-only panel setup.")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def example_command(interaction: discord.Interaction) -> None:
    if not await require_staff(interaction, bot.settings.staff_role_ids):
        return
    ...
```

Note: `@app_commands.default_permissions(...)` hides the command from regular members by default, while `require_staff(...)` enforces `Administrator`, `Manage Server`, or configured `STAFF_ROLE_IDS` even if Discord command overrides change or a user runs a button callback directly.

## 2. Gate Every Staff-Only Button / Modal Callback

Never assume only staff can click a button posted in a staff channel. Always run `require_staff(...)` at the top of the callback (or inside `interaction_check`):

```python
if not await require_staff(interaction, self.staff_role_ids):
    return
```

Wait to check permissions *before* mutating state or sending any external request.

## 3. Ephemeral Responses & Safe Errors

- Send permission denials, admin confirmations, form validation errors, and unexpected error notices with `ephemeral=True`.
- Check `interaction.response.is_done()` before deciding between `interaction.response.send_message(...)` and `interaction.followup.send(...)` (already handled in `bot.checks.require_staff`).
- Log exceptions with `LOGGER.exception(...)` without dumping tokens, headers, or private user payloads. Send a short generic message to the user.

## 4. Validate Inputs & Config

- Add any new env variable to `.env.example` with comments and no real values, and parse/validate it in `src/bot/config.py`.
- Reject missing required values, malformed IDs, and non-positive integers with `ValueError`.
- Keep `.env` untracked (already in `.gitignore`). Never commit, print, or log `DISCORD_TOKEN` or API keys.

## 5. Minimal Intents & Permissions

- Keep `discord.Intents.default()`. Only request privileged intents (`members`, `message_content`, `presences`) when a feature explicitly requires them and document why in `README.md`.
- Validate guild context (`interaction.guild is not None` and `isinstance(interaction.user, discord.Member)`) before accessing `guild_permissions` or `roles`.
- Avoid `eval`, dynamic imports of untrusted input, or shell execution driven by Discord user text.

## 6. Verification

Add unit tests in `tests/` verifying that:

1. Non-staff members are denied with `ephemeral=True`.
2. Staff (`administrator`, `manage_guild`, or configured `STAFF_ROLE_IDS`) are allowed.
3. Invalid env config raises `ValueError`.
4. DMs (`guild=None`) are rejected for guild-only actions.
