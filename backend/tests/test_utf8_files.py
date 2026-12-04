"""test_utf8_files.py — data files are read and written as UTF-8 (#12).

Before: the Planner writes channels.json as UTF-8 (`ensure_ascii=False`), but
`channels_router.load` read it in the system encoding, so on Windows a Save in the
Channels editor read "Café" back as "CafÃ©" and wrote the garbled name back.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from routers import channels_router


def test_a_non_ascii_name_saves_and_reloads_intact(tmp_path, monkeypatch):
    monkeypatch.setattr(channels_router, "DATA_DIR", tmp_path)
    # Written the way the Planner writes it: raw UTF-8, not \u escapes.
    (tmp_path / "channels.json").write_text(json.dumps({"channels": [
        {"number": 1, "name": "Comedy TV", "shuffle": "shuffle", "content": ["Amélie"]},
        {"number": 2, "name": "Señor Movies", "shuffle": "shuffle", "content": ["Léon"]},
    ]}, ensure_ascii=False), encoding="utf-8")

    assert channels_router.update_channel(
        1, {"number": 1, "name": "Café", "shuffle": "shuffle", "content": ["Amélie"]}) == {"ok": True}

    assert channels_router.get_channel(1)["name"] == "Café"
    assert channels_router.get_channel(1)["content"] == ["Amélie"]
    assert channels_router.get_channel(2)["name"] == "Señor Movies"   # the untouched one too
    on_disk = json.loads((tmp_path / "channels.json").read_text(encoding="utf-8"))
    assert [c["name"] for c in on_disk["channels"]] == ["Café", "Señor Movies"]
