from datetime import date

import poe2mcp.patch as patch


def test_live_patch_uses_launch_date_not_note_date(monkeypatch):
    monkeypatch.setattr(patch, "game_data_version", lambda: "0.5.5.10")
    # 1.0 notes exist from 12-07, but servers launch 12-11.
    assert patch.live_patch(date(2026, 12, 8))[0] == "0.5"
    assert patch.live_patch(date(2026, 12, 11)) == ("1.0", "2026-12-11")
    # crafting stays on the installed data's rules until 1.0 data is ingested
    assert patch.active_patch() == "0.5"


def test_ingested_newer_data_wins(monkeypatch):
    monkeypatch.setattr(patch, "game_data_version", lambda: "1.0.0.2")
    assert patch.live_patch(date(2026, 12, 1))[0] == "1.0"
    assert patch.active_patch() == "1.0"
