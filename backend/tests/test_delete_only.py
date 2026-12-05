"""test_delete_only.py — a Nuke hands create.py the exact list of channels it may delete (#24).

create.py indexes the library for minutes before it reads Tunarr's channel list and deletes. A
channel created in Tunarr in that window isn't on deploy-selective's list, so with --delete-only
it survives. Without the flag (the CLI, the raw /pipeline/deploy) nothing changes.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import channel_engine
import create

PLEX_CFG = {"plex_url": "http://p", "plex_token": "x"}
JF_CFG = {"jellyfin_url": "http://jf", "jellyfin_api_key": "K"}


# ── create.py ───────────────────────────────────────────────────────────────────────

@pytest.fixture
def tunarr(tmp_path, monkeypatch):
    """A fake Tunarr: Programmarr's #1 and #2, plus #9 that 'appeared' during the deploy."""
    monkeypatch.chdir(tmp_path)   # backups land here
    channels = [{"id": "a", "number": 1, "name": "One"}, {"id": "b", "number": 2, "name": "Two"},
                {"id": "z", "number": 9, "name": "Made Just Now"}]
    deleted = []

    def api(url, method, path, body=None, timeout=60):
        if method == "GET" and path == "/api/channels":
            return list(channels)
        if method == "GET" and path.endswith("/programming"):
            return {"lineup": [], "programs": {}}
        if method == "GET" and path.endswith("/schedule"):
            return {}
        if method == "DELETE":
            deleted.append(path)
            return {}
        return None
    monkeypatch.setattr(create, "api", api)
    monkeypatch.setattr(channel_engine, "api", api)
    return deleted


def _deleted_ids(deleted):
    return sorted(p.split("/")[3] for p in deleted if p.startswith("/api/channels/"))


def test_only_listed_numbers_are_deleted(tunarr, capsys):
    create.delete_channels("http://t", probe=False, only={1, 2})
    assert _deleted_ids(tunarr) == ["a", "b"]
    assert "Preserving #9 Made Just Now (not in the delete list)" in capsys.readouterr().out


def test_an_empty_list_deletes_nothing(tunarr):
    create.delete_channels("http://t", probe=False, only=set())
    assert tunarr == []


def test_protect_still_applies_inside_the_list(tunarr):
    create.delete_channels("http://t", probe=False, protect={2}, only={1, 2})
    assert _deleted_ids(tunarr) == ["a"]


def test_without_the_flag_everything_unprotected_is_deleted(tunarr):
    create.delete_channels("http://t", probe=False)
    assert _deleted_ids(tunarr) == ["a", "b", "z"]


def test_the_probe_shows_the_same_split(tunarr, capsys):
    create.delete_channels("http://t", probe=True, only={1})
    out = capsys.readouterr().out
    assert "[PROBE] Would delete #1 One" in out and "Would delete #9" not in out
    assert "[PROBE] Preserving #9 Made Just Now (not in the delete list)" in out
    assert tunarr == []


def test_the_flag_given_empty_is_not_the_flag_absent():
    parser = create.build_parser()
    assert create.parse_delete_only(parser.parse_args([]).delete_only) is None
    assert create.parse_delete_only(parser.parse_args(["--delete-only="]).delete_only) == set()
    assert create.parse_delete_only(parser.parse_args(["--delete-only=3, 5"]).delete_only) == {3, 5}


# ── deploy-selective and the probe pass the list ───────────────────────────────────

def _setup(pr, monkeypatch, cfg, live):
    d = pr._test_data_dir
    (d / "config.json").write_text(json.dumps({"tunarr_url": "http://t", **cfg}), encoding="utf-8")
    (d / "channels.json").write_text(json.dumps({"channels": [
        {"number": 1, "name": "Plex One", "server": "plex", "content": ["A"]},
        {"number": 3, "name": "Jelly Three", "server": "jellyfin", "content": ["C"]},
        {"number": 5, "name": "Plex Five", "server": "plex", "content": ["B"]},
        {"number": 7, "name": "X", "server": "plex", "content": ["D"]}]}), encoding="utf-8")
    monkeypatch.setattr(channel_engine, "read_channels", lambda url: live)


LIVE = [{"number": 1, "name": "Plex One"}, {"number": 3, "name": "Jelly Three"},
        {"number": 5, "name": "Plex Five"}, {"number": 7, "name": "Y"},   # #7 drifted: not ours
        {"number": 8, "name": "Hand Made"}]


def _draft(pr, server, number):
    (pr._test_data_dir / "channels.draft.json").write_text(json.dumps({"server": server, "channels": [
        {"number": number, "name": "New", "server": server, "content": ["N"]}]}), encoding="utf-8")


def _delete_only(args):
    found = [a for a in args if a.startswith("--delete-only=")]
    assert len(found) == 1, args
    return found[0][len("--delete-only="):]


def _deploy_args(pr, monkeypatch, number):
    seen = {}

    async def fake_deploy(args, protected, server=None, stale_numbers=None):
        seen["args"] = args
        yield ""
    monkeypatch.setattr(pr, "_deploy_and_reconcile", fake_deploy)
    resp = asyncio.run(pr.run_deploy_selective(pr.DeployRequest(
        selections=[pr.DeploySelection(original_number=number, deploy_number=number, include=True)])))

    async def drain():
        async for _ in resp.body_iterator:
            pass
    asyncio.run(drain())
    return seen["args"]


def _probe_args(pr):
    captured = {}

    async def fake_locked_stream(script, args, tag):
        captured["args"] = args
        return
        yield  # pragma: no cover
    pr._locked_stream = fake_locked_stream

    async def run():
        resp = await pr.run_probe(from_channel=None, protected="")
        async for _ in resp.body_iterator:
            pass
    asyncio.run(run())
    return captured["args"]


def test_one_server_deletes_every_matching_record_and_nothing_else(pr, monkeypatch):
    """Plex only: #1, #3 (Jellyfin's, disconnected) and #5 match their records; #7 drifted and
    #8 is hand-made — neither is on the list."""
    _setup(pr, monkeypatch, PLEX_CFG, LIVE)
    _draft(pr, "plex", 10)
    assert _delete_only(_deploy_args(pr, monkeypatch, 10)) == "1,3,5"
    _draft(pr, "plex", 10)
    assert _delete_only(_probe_args(pr)) == "1,3,5", "the probe's preview matches the deploy"


def test_both_servers_delete_only_this_servers_channels(pr, monkeypatch):
    _setup(pr, monkeypatch, {**PLEX_CFG, **JF_CFG}, LIVE)
    _draft(pr, "jellyfin", 10)
    assert _delete_only(_deploy_args(pr, monkeypatch, 10)) == "3"
    _draft(pr, "jellyfin", 10)
    assert _delete_only(_probe_args(pr)) == "3"


def test_an_empty_delete_list_is_passed_as_empty(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, [{"number": 8, "name": "Hand Made"}])
    _draft(pr, "plex", 10)
    assert _delete_only(_deploy_args(pr, monkeypatch, 10)) == ""
