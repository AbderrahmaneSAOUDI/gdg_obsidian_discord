# GDG Ghardaia Members Discord bot

One Python 3.12+ client using discord.py. All interactions are restricted to guild `1037696683330506802`. Existing staff, directory and greeting buttons survive restarts. Old workspace presets are previews only. The former full overwrite replacement and automatic startup posting, editing and command cleanup are disabled.

## Offline checks and preview

Run these from the repository. No token, bot login or test server is needed. The simulator accepts this project's full Excel inventory, keeps IDs as text and reads integer permission masks. It cannot issue an executable plan.

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest -v

export GDG_TEST_EXPORT="$PWD/gdg-1037696683330506802.xlsx"
uv run --with openpyxl pytest -v
uv run --with openpyxl python -m bot.policy "$GDG_TEST_EXPORT" pilot
mkdir -p -m 700 .gdg-private
uv run --with openpyxl python -m bot.policy "$GDG_TEST_EXPORT" departments --private-report ".gdg-private/preview-$(date +%s).txt"
```

Only set `GDG_TEST_EXPORT` for the 19 December 2026 reference workbook. The optional regression checks historical counts. The remaining tests use fictional accounts and simulated REST responses. Keep private exports out of Git. The report option creates a new owner-readable file and refuses to overwrite an existing one.

## Read-only review against Discord

The default `POLICY_DRY_RUN=true` blocks command registration, approval, executable plan creation, apply, rollback, membership changes and automatic NEW assignments. An empty or missing setting also means preview only. The standalone audit below always uses read-only REST, even when that switch is off. It needs the official bot credentials and Server Members Intent. It opens no gateway connection and sends no messages.

```bash
mkdir -p -m 700 .gdg-private
uv run --with openpyxl python -m bot.policy --live gdg-1037696683330506802.xlsx departments --private-report ".gdg-private/live-$(date -u +%Y%m%dT%H%M%SZ).txt"
```

The workbook is optional with `--live`. It supplies a historical comparison only. The audit checks two REST snapshots for equality and compares the complete paginated roster with Discord's approximate member count. Any mismatch stops the audit. Executable plans still require a gateway member count. Each scope in the file starts from the same snapshot. Rerun the preview after each approved stage. History counts show who gains or loses the ability to read existing messages, without fetching any content.

## Production setup after authorization

1. Copy `.env.example` to `.env.local` with `cp -n .env.example .env.local` and restrict it with `chmod 600 .env.local`. Use an official bot token only. Environment variables take precedence over the local file. Never put credentials in the shared tracked `.env`.
2. Enable Server Members Intent in the Discord application before setting `ENABLE_ACCESS_POLICY=true`. This is required to enumerate role combinations and check exceptions. Member export has a separate switch, `ENABLE_MEMBER_EXPORT`. Message content stays disabled by default; only enable Message Content Intent in Discord and set `ENABLE_MESSAGE_EXPORT=true` if you want the **Clear user messages** Markdown export to include message bodies. Presence stays disabled.
3. Only trusted central staff may use `STAFF_ROLE_IDS`. Administrator and Manage Server also pass the staff check. The guild command defaults to Manage Server. If required, allow the appropriate CORE and IR-HR staff access in Discord's integration settings and configure their staff roles. Do not grant management permissions to resolve a failed check. The owner may set a protected `DELEGATED_PRESIDENT_ID` for one current President. Neither CORE nor the Discord role authorizes execution.
4. Review `src/bot/policy/map.json`. The policy uses its own fixed map. Legacy workspace role and category settings only affect old previews when policy mode is off. If `WELCOME_CHANNEL_ID` is set, the bot posts `ControlPanel` to that channel once on startup (skipped on gateway reconnects).
5. Use one process and one protected state directory. Leave preview mode on during review. Only after approval to enable writes, set `POLICY_DRY_RUN=false` in the protected production configuration. Leave NEW off until the separate automation review is complete. The first command below changes Discord's command registration and is optional for button users. Only run it with authorization. The second starts the gateway and registers local handlers only.

```bash
uv run python -m bot register-gdg
uv run python -m bot
```

## Staff workflow

Open **Permissions → مراجعة الوصول** from existing controls. Newly rendered controls also offer **مراجعة الوصول** directly. Choose **تدقيق خاص** or select a scope to preview it. In production, plan actions ask for the exact ID. **قرار عضوية IR-HR** asks for one person and an explicit decision. Membership checks run again on submission. The existing command equivalents remain available.

| Action | Outcome |
| --- | --- |
| `/gdg audit` | Private Arabic reports, map conflicts, unchanged areas and staff controls |
| `/gdg plan scope:pilot` | Live preview for Relations and Logistics, with a 15-minute ID if applicable |
| `/gdg verify plan_id:…` | Fresh read, difference from policy and status of the selected plan |
| `/gdg approve plan_id:… role:IR-HR` | Records maintenance approval for that plan |
| `/gdg approve plan_id:… role:CORE` | Confirms the specific event and appointments, or closure and saved deliverables for archive plans |
| `/gdg apply plan_id:…` | Owner or delegated President approves the exact changes and executes them |
| `/gdg rollback plan_id:…` | Same authority, reverse confirmed changes if live state still matches |

Review every exception, inherited change and expansion of history before approving. A Discord manager using plan receives only a maintenance request ID. Set `maintenance:true` when relaying such a request. IR-HR must approve it. Use verify to inspect the ID before approval. Other staff may click **Export server** on the existing controls or private audit reply. The Excel file includes roles, assignments, categories, channels and overrides. With member export disabled or unavailable the workbook flags the omitted roster. The Discord role cannot download reports or inventories.

Start with `pilot`, verify, then `remaining`. The aggregate alternative is `departments`. Review `governance`, `community`, `technical-role` and `bin` separately. The technical role review identifies lost and retained privileges per account. General Manage Roles cannot be limited to technical work alone. Prefer time-limited delegation under IR-HR supervision and let administrators handle broader work. No automatic permission escalation occurs.

For polls and ask-your-question, the simulator matches ALUMNI to the current MEMBER posting, thread and voice-message permissions. It keeps knowledge read-only. The admin-hr preview stops if it would change current publishing rights. Review each proposed history expansion separately.

The `polygon`, `5arja` and `drawing` scopes each have a corresponding `archive-` scope. Confirm status and assignments with CORE first. For missing bindings, record approved existing role names and IDs in the map, add the dedicated channel under MANAGERS and fill in that activity's manager, participant and coordination entries. Do not reuse a departmental channel. The mountain emoji and personal overrides do not establish appointments. The drawing scope never renames or applies rules to the shared EVENTS category. The bot does not create missing activity infrastructure. Archive review keeps achievement roles and history, changes only the selected work and coordination areas, and stops for shared role use. Other historical categories stay read-only pending identification.

## Membership and Ticket Tool

No form integration or other join automation exists in this codebase. Check the server's integrations manually. Only after confirming no other bot assigns NEW, set both `EXTERNAL_AUTOROLE_DISABLED=true` and `ENABLE_NEW_ROLE=true`. This affects new human join events only. Review failed joins with IR-HR. No startup backfill runs.

IR-HR uses `/gdg membership` with a single member and `confirmed:true`. Choose `verify` after manually checking registration, including returning alumni. Choose `primary` for the first department. A `second` or `transfer` requires the manually verified ticket reference. A transfer also requires the previous department. Discord role IDs are never accepted as membership input. Check the actual roles after any interruption. Each role operation is separate.

Keep Ticket Tool in charge. Test suggestion, question and concern with NEW, the opener, another member, CORE and the Discord manager. Confirm the opener can reply and cannot close, others cannot read, CORE retains reply and close access after referral, and the bot can log. Check that Claim and delete confirmation are absent. Verify existing reactions manually because preventing new reactions does not disable all existing ones. Button settings, form data, outside automations and ticket ownership cannot be established from channel permissions. No ticket is edited or closed.

## Recovery and limits

The service account owns `~/.local/state/gdg-ghardaia/1037696683330506802/` with mode 0700. Plans, approvals, pre-write JSON snapshots and progress journals have mode 0600. Protect that directory and its backups. The process lock and execution lock are local. Do not run another host or edit the guild concurrently.

Every step has a Discord audit reason. A full fingerprint includes the roster, roles, ordering, bot identity, channel structure and overrides. Even an unrelated change can invalidate a plan or stop rollback. Re-read after each write. Discord has no multi-step transaction. A pending request or mismatched state requires manual reconciliation against the backup and audit log. After a partial failure use verify, then rollback if safe. A new room is isolated for review, never deleted. If the interaction expires, check verify before doing anything else. A successful second preview should have zero steps.

The adapter uses discord.py's HTTP client for single-target masks, preserving unknown bits. Test compatibility on library upgrades. See [permission precedence and syncing](https://docs.discord.com/developers/topics/permissions), [channel permissions](https://docs.discord.com/developers/resources/channel#edit-channel-permissions), [rate limits](https://docs.discord.com/developers/topics/rate-limits) and [role hierarchy](https://support.discord.com/hc/en-us/articles/214836687).
