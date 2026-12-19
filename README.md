# GDG Ghardaia Discord Bot

Manage GDG Ghardaia department workspaces, channels and access through persistent Discord buttons.

## What's Included

- Staff controls for department setup, category and channel creation, and permission changes.
- Read-only department directory with private replies filtered by the viewer's access.

- Persistent **Say Hi** button panel (`src/bot/views/hi_view.py`) that replies ephemerally to members.
- Staff-only `/hi` command to post the panel in a guild channel (`src/bot/__main__.py`).
- Staff permission helper supporting `Administrator`, `Manage Server`, and optional `STAFF_ROLE_IDS` (`src/bot/checks.py`).
- Environment configuration via `.env.local` (`src/bot/config.py`, `.env.example`).
- Workspace rules (`AGENTS.md`) and agent skills (`.agents/skills/`) for building button UIs, enforcing staff security, and verifying changes.

## Setup

1. Install dependencies with [`uv`](https://docs.astral.sh/uv/):

   ```bash
   uv sync
   ```

2. Keep the shared `.env` blank. Copy the example to `.env.local` and fill in your bot token there. Process environment variables take priority over `.env.local`, followed by `.env`.

   ```bash
   cp -n .env.example .env.local
   ```

   - `DISCORD_TOKEN` (required): Bot token from the Discord Developer Portal.
   - `GUILD_ID` (optional): Server ID for instant slash-command syncing during testing.
   - `STAFF_ROLE_IDS` (optional): Comma-separated role IDs allowed to manage panels (users with `Administrator` or `Manage Server` are always allowed).
   - `WELCOME_CHANNEL_ID` (optional): Channel ID where the bot posts the **Say Hi** button panel once on startup.

3. In the Discord Developer Portal:
   - Invite the bot with scopes `bot` and `applications.commands`.
   - Give the bot View Channels, Send Messages, Manage Channels and Manage Roles. Place its role above the configured roles. Leave Administrator off.
   - Presets also set Read Message History, Send Messages in Threads, Create Public Threads, Create Private Threads, Connect and Speak. Grant those capabilities to the bot so it can set the corresponding overrides.
   - No privileged gateway intents are required.

## Run

```bash
uv run python -m bot
```

## Staff quick start

1. Set `GUILD_ID` to the test server ID and run one bot process. Leave `WELCOME_CHANNEL_ID` blank to disable the startup greeting.
2. Create or identify the staff and department roles in Discord. Assign them manually. Set `STAFF_ROLE_IDS` to trusted central staff roles only. These roles can change access for the whole server through the panel. Manage Server allows control access but does not itself grant access to private channels. Discord administrators always retain access.
3. Set `DEV_ROLE_ID` for the pilot. Repeat for Relations, Logistics, Media and Design using the keys in `.env.example`. Set `MEMBER_ROLE_ID` for Members Only. Restart after configuration changes.
4. For existing categories set the corresponding category ID, such as `DEV_CATEGORY_ID`. Otherwise the bot matches a unique department name ignoring case, or offers to create the category. Invalid pinned IDs and ambiguous names block setup.
5. Post `/panel kind:staff` in a staff channel and `/panel kind:directory` in a member channel. Both survive restarts. Discord defaults command access to Manage Server. Use server integration settings for trusted role exceptions. The original `/hi` remains available.
6. Choose **Departments → Dev → Create missing workspace items**. Check the preview and confirm within 90 seconds. The template creates announcements, general, tasks, resources and a Meeting Room. New announcements are read-only for department members. Existing channels are skipped. Check their access manually.
7. Test with staff, a Dev member and a non-Dev member. Verify the public directory only returns visible links, that outsiders cannot see private channels and that Dev members cannot post announcements. Repeat setup to check for duplicates before rolling out to the members server.

## Daily management

- **Categories** creates a category with an access preset. **Channels** adds a text or voice channel with the selected category's permissions. Use letters, digits, hyphens and underscores for custom names.
- **Permissions** previews a replacement of all channel or category overrides, including custom role and member exceptions. Review the target ID and affected synced channels carefully. Unsynced channels keep their own access. Changing a single channel can break synchronization. Cancel to preserve the current configuration.
- For an existing workspace the category must match the Department preset exactly. If it differs, inspect it in Discord before considering a separate permission change. To preserve custom rules, use **Channels** individually.
- If setup stops, inspect the completed changes and preview again. The bot logs operations locally and records the confirming staff ID in Discord audit reasons. It never rolls back by deleting channels. Avoid concurrent manual edits while changes are being applied.

| Preset | Audience in addition to staff and the bot |
| --- | --- |
| Everyone | All server users |
| Members Only | Configured member role |
| Department | One department |
| Staff Only | No additional roles |
| Announcement | Selected departments can read and listen only |
| Collaboration | Two or more departments |

Without staff role IDs, only administrators and the bot get automatic private access alongside the selected audience. The directory lists departments and channel links, without member rosters.

## Checks & Tests

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest
```
