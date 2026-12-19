---
name: bot-verify
description: >-
  Use this skill after editing bot code, UI views, checks, or config to run
  static checks, formatting checks, and offline unit tests for this repository.
---

# Verify GDG Ghardaia Discord Bot

Run these checks locally before declaring code changes complete. No live Discord token is required.

## Steps

1. Lint with Ruff:

   ```bash
   uv run ruff check .
   ```

2. Check formatting with Ruff:

   ```bash
   uv run ruff format --check .
   ```

   If formatting fails, run `uv run ruff format .` and re-check.

3. Run offline unit tests:

   ```bash
   uv run pytest -v
   ```

4. Run an import and missing-token startup smoke check (optional when changing `src/bot/__main__.py` or `src/bot/config.py`):

   ```bash
   uv run python -c "from bot.__main__ import build_bot; from bot.config import Settings; bot = build_bot(Settings(token='dry-run')); print([c.name for c in bot.tree.get_commands()])"
   ```

## Reporting

- Fix all lint, format, and test failures introduced by your changes before finishing.
- Clearly distinguish offline verification (lint, tests, dry-run bot construction) from live Discord verification (connecting with a real `DISCORD_TOKEN`, syncing commands, clicking buttons in a guild).
