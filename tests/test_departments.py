from bot.departments import (
    CHANNEL_KEYS,
    COLORS,
    DEPARTMENT_MAP,
    expected_channel_name,
    inspect_department,
)
from bot.policy.model import Channel, State


def test_update_button_is_available_on_control_panel():
    import asyncio

    from bot.config import Settings
    from bot.views.control import ControlPanel

    async def check():
        panel = ControlPanel(Settings("dummy"))
        button = next((item for item in panel.children if item.label == "Update Departments"), None)
        assert button is not None
        assert button.custom_id == "gdg:departments:update"

    asyncio.run(check())


def test_channel_names_match_templates():
    rows = {
        "Relations": ("🟡", "🟨", "rel", "relations"),
        "Logistics": ("🟤", "🟫", "logistics", "logistics"),
        "Media": ("🔵", "🟦", "media", "media"),
        "Design": ("🟢", "🟩", "design", "design"),
        "Dev": ("🟣", "🟪", "dev", "dev"),
    }
    for department, (text, voice, prefix, voice_prefix) in rows.items():
        expected = [
            f"{text}💭・{prefix}・advisor",
            f"{text}📢・{prefix}・announcements",
            f"{text}💭・{prefix}・chat",
            f"{text}📂・{prefix}・resources",
            f"{voice}🎧・{voice_prefix}・advisor・room",
            f"{voice}🎧・{voice_prefix}・room",
        ]
        assert [expected_channel_name(department, key) for key in CHANNEL_KEYS] == expected
    assert set(rows) == set(COLORS)


def test_reference_inventory_and_conflict_detection():
    channels = {}
    for department, info in DEPARTMENT_MAP["departments"].items():
        parent = info["category"]
        channels[parent] = Channel(department, "category")
        for key, cid in info["channels"].items():
            if cid:
                kind = "voice" if key in ("room", "advisor_room") else "text"
                name = expected_channel_name(department, key)
                if cid == "1585376793811091669":
                    name = "🟦🎧・media・advidor・room"
                if cid == "1314584762047922206":
                    name = "🟣📂・resources"
                channels[cid] = Channel(name, kind, parent)
    state = State(DEPARTMENT_MAP["guild_id"], "owner", None, {}, {}, channels)
    matches = [m for department in COLORS for m in inspect_department(state, department)]
    assert sum(m.channel_id is None for m in matches) == 7
    assert sum(m.current is not None and m.current != m.expected for m in matches) == 2
    info = DEPARTMENT_MAP["departments"]["Dev"]
    state.channels["duplicate"] = Channel(
        expected_channel_name("Dev", "resources"), "text", info["category"]
    )
    assert inspect_department(state, "Dev")[3].conflict


def test_supplied_fixture_inventory():
    import json
    from pathlib import Path

    fixture = json.loads(Path("GDG-Departments-Fixture-2026-12-24.json").read_text())
    channels = {
        cid: Channel(
            data["name"],
            data["kind"],
            data["parent"],
            {rid: tuple(map(int, pair)) for rid, pair in data["overwrites"].items()},
        )
        for cid, data in fixture["channels"].items()
    }
    state = State(fixture["guild_id"], "owner", None, {}, {}, channels)
    matches = [m for name in COLORS for m in inspect_department(state, name)]
    assert not any(m.conflict for m in matches)
    assert {m.expected for m in matches if m.channel_id is None} == set(
        fixture["expected"]["create"]
    )
    assert {
        m.channel_id: m.expected for m in matches if m.current and m.current != m.expected
    } == fixture["expected"]["rename_by_id"]
    assert all(cid in state.channels for cid in fixture["expected"]["extra_keep_ids"])
