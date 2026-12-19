---
name: discord-button-ui
description: >-
  Use this skill when adding or modifying Discord UI buttons, persistent views,
  modals, select menus, DynamicItems, or Components V2 LayoutViews in discord.py.
---

# Discord Button UI Patterns (`discord.py` 2.7+)

This bot is button-first and meant to stay simple for both members and staff.

## 1. Naming & Persistence Rules

- Format every `custom_id` as `gdg:<feature>:<action>` (max 100 chars; no spaces).
- Any view that must keep working after a bot restart requires:
  1. `super().__init__(timeout=None)`
  2. A stable `custom_id` on every interactive component (button/select)
  3. Registration inside `GdgBot.setup_hook()` via `self.add_view(MyView())`
- Put each feature panel in its own module under `src/bot/views/` and export it from `src/bot/views/__init__.py`.

## 2. Default Pattern: Persistent `ui.View`

Use `discord.ui.View` for straightforward panels (like `HiView` in `src/bot/views/hi_view.py`):

```python
from __future__ import annotations

import discord

EXAMPLE_BUTTON_ID = "gdg:example:confirm"


class ExampleView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Confirm",
        style=discord.ButtonStyle.primary,
        custom_id=EXAMPLE_BUTTON_ID,
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[ExampleView],
    ) -> None:
        del button
        await interaction.response.send_message("Done.", ephemeral=True)
```

Register in `GdgBot.setup_hook()`:

```python
self.add_view(ExampleView())
```

## 3. Buttons Carrying IDs: `ui.DynamicItem`

When a button must encode an entity ID (e.g., an event or request ID) and still survive restarts, use `discord.ui.DynamicItem`:

```python
from __future__ import annotations

import re

import discord


class ItemActionButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.View]],
    template=r"gdg:item:approve:(?P<id>[0-9]+)",
):
    def __init__(self, item_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Approve",
                style=discord.ButtonStyle.success,
                custom_id=f"gdg:item:approve:{item_id}",
            )
        )
        self.item_id = item_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
        /,
    ) -> ItemActionButton:
        del interaction, item
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(f"Approved #{self.item_id}.", ephemeral=True)
```

Register in `GdgBot.setup_hook()` via `self.add_dynamic_items(ItemActionButton)`.

## 4. Rich Card Layouts: Components V2 (`ui.LayoutView`)

Only use `discord.ui.LayoutView` when a feature actually benefits from structured containers, sections, and separators:

- A `LayoutView` message cannot mix legacy `content`/`embeds` with V2 layout components; put text in `discord.ui.TextDisplay`.
- Place buttons inside a `discord.ui.ActionRow` (attach callbacks on a `ui.Button` subclass, assign `button.callback`, or wrap with `ui.DynamicItem`; do not attach bare `@ui.button` decorators directly on a `LayoutView` subclass).
- Keep `timeout=None`, assign stable `custom_id`s, confirm `view.is_persistent()` in tests, and register in `setup_hook()` with `self.add_view(...)` (or `self.add_dynamic_items(...)`).

## 5. Modals & Slow Operations

- Open a `discord.ui.Modal` directly with `await interaction.response.send_modal(modal)` — **never** call `defer()` before sending a modal.
- For slow async work inside a button or modal callback (HTTP requests, disk/DB calls), call `await interaction.response.defer(ephemeral=True)` first, then reply via `await interaction.followup.send(..., ephemeral=True)`.
- Keep non-trivial business logic out of view classes; put it in a dedicated helper/service module.

## 6. Verification

Add unit tests in `tests/` asserting:

1. `view.timeout is None` and `view.is_persistent() is True`.
2. Each interactive item has the expected `custom_id` (`<= 100` chars).
3. Callback behavior sends the expected response (including ephemeral denial for staff-only buttons).
