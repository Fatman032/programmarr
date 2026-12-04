"""test_editor_save.py — the Channels editor's Save and the bulk save (#3, #4, #9).

An existing channel keeps its number whatever the body says (owner rule 12), a pinned
icon survives a Save that doesn't send one, and the bulk PUT /channels tracks renames
by number the way the one-channel Save does.
"""

import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import channel_engine
from routers import channels_router

PIN = {"mode": "badge", "url": "http://tunarr/images/x.png", "pinned": True}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(channels_router, "DATA_DIR", tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({"tunarr_url": "http://tunarr:8000"}))
    chans = [
        {"number": 1, "name": "Comedy TV", "shuffle": "shuffle", "content": ["2 Guns"], "icon": PIN},
        {"number": 2, "name": "Drama TV", "shuffle": "shuffle", "content": ["Cheers"]},
    ]
    (tmp_path / "channels.json").write_text(json.dumps({"channels": chans}))
    return tmp_path


def _channels(tmp_path):
    return json.loads((tmp_path / "channels.json").read_text(encoding="utf-8"))["channels"]


def _by_number(tmp_path):
    return {c["number"]: c for c in _channels(tmp_path)}


# ── #3: the URL's number wins ──────────────────────────────────────────────────────

def test_save_ignores_a_new_number_in_the_body(data):
    channels_router.update_channel(1, {"number": 7, "name": "Comedy TV", "shuffle": "shuffle",
                                       "content": ["2 Guns"]})
    nums = [c["number"] for c in _channels(data)]
    assert sorted(nums) == [1, 2]          # no #7, and no duplicate
    assert _by_number(data)[1]["content"] == ["2 Guns"]


def test_save_cannot_take_another_channels_number(data):
    channels_router.update_channel(1, {"number": 2, "name": "Comedy TV", "shuffle": "shuffle",
                                       "content": []})
    by = _by_number(data)
    assert sorted(c["number"] for c in _channels(data)) == [1, 2]
    assert by[2]["name"] == "Drama TV"


# ── #4: a pinned icon survives a Save ──────────────────────────────────────────────

def test_pinned_icon_survives_a_save_without_icon(data):
    channels_router.update_channel(1, {"number": 1, "name": "Comedy TV", "shuffle": "ordered",
                                       "content": ["2 Guns"]})
    saved = _by_number(data)[1]
    assert saved["icon"] == PIN
    assert saved["shuffle"] == "ordered"


def test_save_without_icon_adds_none(data):
    channels_router.update_channel(2, {"number": 2, "name": "Drama TV", "shuffle": "shuffle",
                                       "content": []})
    assert "icon" not in _by_number(data)[2]


# ── #9: the bulk save tracks renames ───────────────────────────────────────────────

def test_bulk_rename_sets_tunarr_name(data):
    chans = _channels(data)
    chans[0]["name"] = "Laughs"
    channels_router.replace_channels({"channels": chans})
    saved = _by_number(data)[1]
    assert saved["tunarr_name"] == ["Comedy TV"]
    # Apply's guard still accepts the name Tunarr has.
    assert channel_engine.name_matches("Comedy TV", channel_engine.guard_names(saved))
    assert channel_engine.name_matches("Laughs", channel_engine.guard_names(saved))
    assert "tunarr_name" not in _by_number(data)[2]   # unchanged name, nothing pending


def test_bulk_new_entry_gets_no_tracking(data):
    chans = _channels(data) + [{"number": 9, "name": "Brand New", "shuffle": "shuffle", "content": []}]
    channels_router.replace_channels({"channels": chans})
    assert "tunarr_name" not in _by_number(data)[9]


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_bulk_refuses_a_blank_name(data, blank):
    before = _channels(data)
    chans = json.loads(json.dumps(before))
    chans[1]["name"] = blank
    with pytest.raises(HTTPException) as e:
        channels_router.replace_channels({"channels": chans})
    assert e.value.status_code == 400
    assert _channels(data) == before


def test_bulk_rename_keeps_earlier_pending_names(data):
    chans = _channels(data)
    chans[0]["name"] = "Laughs"
    channels_router.replace_channels({"channels": chans})
    chans = _channels(data)
    chans[0]["name"] = "Big Laughs"
    channels_router.replace_channels({"channels": chans})
    saved = _by_number(data)[1]
    assert saved["tunarr_name"] == ["Comedy TV", "Laughs"]
    for n in ("Comedy TV", "Laughs", "Big Laughs"):
        assert channel_engine.name_matches(n, channel_engine.guard_names(saved))
