# Project Rules — GDG Ghardaia Discord Bot

These rules apply to the entire repository. Keep changes simple, minimal, and easy for server staff to run and manage.

## Core Design Principles

- **Button-first UX**: Prefer Discord UI buttons (and modals/select menus only when a button flow needs input) over text/prefix commands or complex slash-command trees.
- **Staff-managed**: Only authorized staff may post, configure, or trigger management panels.
- **Simplicity & strict scope**: Do not add unrequested commands, databases, external API integrations, Obsidian logic, or privileged intents until explicitly asked.
- **No privileged intents by default**: Keep `discord.Intents.default()` unless a requested feature strictly requires `message_content`, `members`, or `presences` (and document why).

## Architecture & File Layout

- `src/bot/__main__.py` — Bot class (`GdgBot`), `setup_hook()`, slash command registration, error handler, and entrypoint.
- `src/bot/config.py` — Environment-based `Settings` dataclass and validation (`load_settings()`).
- `src/bot/checks.py` — Reusable guild staff permission helpers (`is_staff()`, `require_staff()`).
- `src/bot/views/` — Persistent Discord UI views (one module per feature panel).
- `tests/` — Offline unit tests using `unittest` / `pytest` (no live Discord token required).

When a feature grows beyond a simple view callback, extract its state/business logic into a separate module under `src/bot/` instead of packing logic into UI classes.

## Discord UI & Interaction Rules

- Every panel meant to survive bot restarts must use `timeout=None`, stable `custom_id` values formatted `gdg:<feature>:<action>` (max 100 characters), and be registered inside `GdgBot.setup_hook()` via `self.add_view(...)` (or `self.add_dynamic_items(...)` for dynamic ID templates).
- Acknowledge every interaction within 3 seconds. If work may take longer (HTTP, disk, DB), call `await interaction.response.defer(ephemeral=True)` first and respond via `interaction.followup.send(...)`.
- Never execute blocking I/O (e.g., `requests`, `time.sleep`, heavy sync disk reads) inside async Discord callbacks.
- Keep user-facing errors short, clear, and ephemeral; log full tracebacks with `logging`.

## Security & Staff Access Rules

- Enforce staff checks on **both** Discord and Python layers for every management command:
  1. `@app_commands.guild_only()` + `@app_commands.default_permissions(manage_guild=True)`
  2. Runtime `if not await require_staff(interaction, bot.settings.staff_role_ids): return`
- Enforce runtime `require_staff(...)` inside every staff-only button/modal callback (never rely on channel visibility alone).
- Send denials, setup confirmations, and errors with `ephemeral=True` unless the message is explicitly meant for the channel.
- Never hardcode, print, log, or commit `DISCORD_TOKEN` or `.env` values. Document all env vars in `.env.example`.

## Code Style & Tooling

- Python `>=3.12`, managed with `uv`.
- Add `from __future__ import annotations` and type annotations on functions and methods.
- Follow `pyproject.toml` Ruff rules (`E`, `F`, `I`, `UP`, `B`, `ASYNC`, `SIM`, `RUF`).
- Never auto-commit, push, or modify git history unless explicitly asked.

## Relevant Workspace Skills

Read the matching skill under `.agents/skills/` before working on these areas:

- `discord-button-ui` — Adding or modifying persistent buttons, views, modals, or Components V2 layouts.
- `discord-staff-security` — Adding staff-only actions, permissions, roles, or configuration/secrets handling.
- `bot-verify` — Running checks and tests before finishing any code change.
