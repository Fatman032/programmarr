"""test_nuke_other_server.py — a Nuke only wipes Programmarr's own channels (#24).

A Nuke (full rebuild) wipes the managed channels (those in channels.json) of the server it's for.
It keeps:
- channels made directly in Tunarr ("Not managed by Programmarr": in Tunarr, not in
  channels.json) — always;
- the other server's channels — only when Plex and Jellyfin are BOTH connected. With one server
  connected, the disconnected server's channels are wiped like any other managed channel.
Kept channels are protected in the probe and in deploy-selective (create.py --protect), a new
channel can't take one of their numbers (409 before anything is written), and channels.json never
loses a kept record to a new channel on the same number. If Tunarr's channel list can't be read,
nobody can tell which channels are Programmarr's, so the deploy is refused.
"""

import asyncio
import json

import pytest
from fastapi import HTTPException

import channel_engine

PLEX_CFG = {"plex_url": "http://p", "plex_token": "x"}
JF_CFG = {"jellyfin_url": "http://jf", "jellyfin_api_key": "K"}


RECORDS = {1: "Plex One", 3: "Jelly Three", 5: "Plex Five"}


def _setup(pr, monkeypatch, cfg, tunarr=None, records=None):
    """Plex channels #1 and #5 and Jellyfin #3 in channels.json; Tunarr has those (same names) plus
    `tunarr` extras — a number (named "Extra N") or a (number, name) pair. None = Tunarr's channel
    list can't be read."""
    d = pr._test_data_dir
    (d / "config.json").write_text(json.dumps({"tunarr_url": "http://t", **cfg}), encoding="utf-8")
    (d / "channels.json").write_text(json.dumps({"channels": [
        {"number": 1, "name": "Plex One", "server": "plex", "content": ["A"]},
        {"number": 3, "name": "Jelly Three", "server": "jellyfin", "content": ["C"]},
        {"number": 5, "name": "Plex Five", "server": "plex", "content": ["B"]}]}), encoding="utf-8")
    extras = [x if isinstance(x, tuple) else (x, f"Extra {x}") for x in (tunarr or [])]
    live = None if tunarr is None else [{"number": n, "name": name} for n, name in [*RECORDS.items(), *extras]]
    monkeypatch.setattr(channel_engine, "read_channels", lambda url: live)
    return pr


@pytest.fixture
def both(pr, monkeypatch):
    """Both servers connected; Tunarr has no channels outside Programmarr."""
    return _setup(pr, monkeypatch, {**PLEX_CFG, **JF_CFG}, tunarr=[])


def _draft(pr, server, channels):
    (pr._test_data_dir / "channels.draft.json").write_text(
        json.dumps({"server": server, "channels": channels}), encoding="utf-8")


def _probe(pr, **kwargs):
    """Run the probe; returns (create.py args or None, streamed events)."""
    captured = {}

    async def fake_locked_stream(script, args, tag):
        captured["args"] = args
        return
        yield  # pragma: no cover

    pr._locked_stream = fake_locked_stream

    async def run():
        resp = await pr.run_probe(**kwargs)
        return [c async for c in resp.body_iterator]
    chunks = asyncio.run(run())
    events = [json.loads(c[6:]) for c in chunks if isinstance(c, str) and c.startswith("data: ")]
    return captured.get("args"), events


def _protect(args):
    return args[args.index("--protect") + 1] if "--protect" in args else None


def _deploy(pr, monkeypatch, selections):
    seen = {}

    async def fake_deploy(args, protected, server=None, stale_numbers=None):
        seen.update(args=args, protected=protected, server=server, stale=stale_numbers)
        yield ""
    monkeypatch.setattr(pr, "_deploy_and_reconcile", fake_deploy)
    resp = asyncio.run(pr.run_deploy_selective(pr.DeployRequest(
        selections=[pr.DeploySelection(original_number=o, deploy_number=n, include=True) for o, n in selections])))

    async def drain():
        async for _ in resp.body_iterator:
            pass
    asyncio.run(drain())
    return seen


# ── the helpers ─────────────────────────────────────────────────────────────────────

def test_other_server_numbers_with_both_connected(both):
    assert both._other_server_numbers("jellyfin") == {1, 5}
    assert both._other_server_numbers("plex") == {3}


def test_other_server_numbers_with_one_server_connected(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[])
    assert pr._other_server_numbers("plex") == set()


def test_other_server_numbers_without_channels_json(pr):
    (pr._test_data_dir / "config.json").write_text(json.dumps({**PLEX_CFG, **JF_CFG}), encoding="utf-8")
    assert pr._other_server_numbers("jellyfin") == set()


def test_unmanaged_channels(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[7, 9])
    assert pr._unmanaged_channels() == ("ok", [{"number": 7, "name": "Extra 7"}, {"number": 9, "name": "Extra 9"}], set())


def test_unmanaged_channels_unreadable_or_not_set_up(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=None)
    assert pr._unmanaged_channels()[0] == "unreadable"
    (pr._test_data_dir / "config.json").write_text(json.dumps(PLEX_CFG), encoding="utf-8")
    assert pr._unmanaged_channels()[0] == "not_set_up"


def test_a_channel_renamed_in_tunarr_is_not_managed(pr, monkeypatch):
    """Drift: channels.json says #5 is 'Plex Five', Tunarr has 'Something Else' there."""
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[])
    monkeypatch.setattr(channel_engine, "read_channels", lambda url: [
        {"number": 1, "name": "Plex One"}, {"number": 3, "name": "Jelly Three"}, {"number": 5, "name": "Something Else"}])
    assert pr._unmanaged_channels() == ("ok", [{"number": 5, "name": "Something Else"}], {5})


def test_a_pending_rename_still_counts_as_managed(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[])
    d = pr._test_data_dir
    saved = json.loads((d / "channels.json").read_text(encoding="utf-8"))
    saved["channels"][2].update(name="New Five", tunarr_name=["Plex Five"])   # saved, not applied yet
    (d / "channels.json").write_text(json.dumps(saved), encoding="utf-8")
    assert pr._unmanaged_channels() == ("ok", [], set())


def test_two_channels_on_one_number_keep_the_number(pr, monkeypatch):
    """Tunarr has Programmarr's #5 and a hand-made #5: the number is kept (create.py deletes by
    number), and the record stays because its channel is still there."""
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[(5, "Hand Made")])
    assert pr._unmanaged_channels() == ("ok", [{"number": 5, "name": "Hand Made"}], set())


# ── the probe ───────────────────────────────────────────────────────────────────────

def test_the_probe_protects_the_other_servers_channels(both):
    _draft(both, "jellyfin", [{"number": 6, "name": "Fish", "server": "jellyfin", "content": ["X"]}])
    assert _protect(_probe(both)[0]) == "1,5"


def test_the_probe_merges_the_ticked_protected_numbers(both):
    _draft(both, "jellyfin", [{"number": 6, "name": "Fish", "server": "jellyfin", "content": ["X"]}])
    assert _protect(_probe(both, protected="9,1")[0]) == "1,5,9"


def test_the_probe_protects_channels_not_managed_by_programmarr(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[8])
    _draft(pr, "plex", [{"number": 1, "name": "New Plex", "server": "plex", "content": ["X"]}])
    assert _protect(_probe(pr)[0]) == "8"


def test_with_one_server_the_probe_does_not_protect_the_disconnected_servers_channels(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[])
    _draft(pr, "plex", [{"number": 1, "name": "New Plex", "server": "plex", "content": ["X"]}])
    assert _protect(_probe(pr)[0]) is None


def test_the_probe_reports_an_unreadable_tunarr_list(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=None)
    _draft(pr, "plex", [{"number": 1, "name": "New Plex", "server": "plex", "content": ["X"]}])
    args, events = _probe(pr)
    assert args is None, "create.py isn't run"
    assert "channel list" in events[0]["text"]
    assert [e["type"] for e in events].count("done") == 1 and events[-1]["returncode"] == 1


# ── deploy-selective ────────────────────────────────────────────────────────────────

def test_deploy_selective_refuses_a_new_channel_on_the_other_servers_number(both, monkeypatch):
    _draft(both, "jellyfin", [{"number": 5, "name": "Fish", "server": "jellyfin", "content": ["X"]}])
    with pytest.raises(HTTPException) as exc:
        _deploy(both, monkeypatch, [(5, 5)])
    assert exc.value.status_code == 409
    assert "#5" in exc.value.detail and "Plex" in exc.value.detail
    assert not (both._test_data_dir / "deploy_temp.json").exists(), "nothing is written on a refusal"


def test_deploy_selective_checks_the_renumbered_number(both, monkeypatch):
    """The number that counts is the one picked on the Deploy screen, not the draft's."""
    _draft(both, "jellyfin", [{"number": 1, "name": "Fish", "server": "jellyfin", "content": ["X"]}])
    seen = _deploy(both, monkeypatch, [(1, 6)])
    assert seen["protected"] == [1, 5] and seen["server"] == "jellyfin" and seen["stale"] == set()


def test_deploy_selective_protects_channels_not_managed_by_programmarr(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[8, 12])
    _draft(pr, "plex", [{"number": 13, "name": "New Plex", "server": "plex", "content": ["X"]}])
    seen = _deploy(pr, monkeypatch, [(13, 13)])
    assert seen["protected"] == [8, 12] and _protect(seen["args"]) == "8,12"


def test_deploy_selective_refuses_a_new_channel_on_an_unmanaged_number(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[8])
    _draft(pr, "plex", [{"number": 8, "name": "New Plex", "server": "plex", "content": ["X"]}])
    with pytest.raises(HTTPException) as exc:
        _deploy(pr, monkeypatch, [(8, 8)])
    assert exc.value.status_code == 409
    assert "#8" in exc.value.detail and "not managed by Programmarr" in exc.value.detail
    assert not (pr._test_data_dir / "deploy_temp.json").exists()


def test_deploy_selective_refuses_when_tunarr_isnt_set_up(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[])
    (pr._test_data_dir / "config.json").write_text(json.dumps(PLEX_CFG), encoding="utf-8")
    _draft(pr, "plex", [{"number": 1, "name": "New Plex", "server": "plex", "content": ["X"]}])
    with pytest.raises(HTTPException) as exc:
        _deploy(pr, monkeypatch, [(1, 1)])
    assert exc.value.status_code == 400 and "isn't set up" in exc.value.detail


def test_drift_keeps_tunarrs_channel_and_drops_the_stale_record(pr, monkeypatch):
    """channels.json says #7 is 'X'; Tunarr has 'Y' on #7. A Nuke keeps Tunarr's #7 (protected)
    and drops the out-of-date record."""
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[(7, "Y")])
    d = pr._test_data_dir
    saved = json.loads((d / "channels.json").read_text(encoding="utf-8"))
    saved["channels"].append({"number": 7, "name": "X", "server": "plex", "content": ["Z"]})
    (d / "channels.json").write_text(json.dumps(saved), encoding="utf-8")
    _draft(pr, "plex", [{"number": 8, "name": "New Plex", "server": "plex", "content": ["N"]}])
    seen = _deploy(pr, monkeypatch, [(8, 8)])
    assert seen["protected"] == [7] and seen["stale"] == {7}
    preview = pr.deploy_preview(pr.DeployPreviewRequest(mode="nuke"))
    assert {"number": 7, "name": "Y"} in preview["unmanaged"]
    assert {"number": 7, "name": "X"} not in preview["delete"], "nothing on a kept number is deleted"
    # create.py ran (faked); its deploy_temp.json is what reconcile reads.
    warnings = pr._reconcile_channels_json(seen["protected"], "plex", seen["stale"])
    after = json.loads((d / "channels.json").read_text(encoding="utf-8"))["channels"]
    assert [(c["number"], c["name"]) for c in after] == [(8, "New Plex")]
    assert len(warnings) == 1 and "#7 'X'" in warnings[0]


def test_deploy_selective_refuses_when_tunarrs_list_cant_be_read(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=None)
    _draft(pr, "plex", [{"number": 1, "name": "New Plex", "server": "plex", "content": ["X"]}])
    with pytest.raises(HTTPException) as exc:
        _deploy(pr, monkeypatch, [(1, 1)])
    assert exc.value.status_code == 502 and "nothing was changed" in exc.value.detail
    assert not (pr._test_data_dir / "deploy_temp.json").exists()


def test_with_one_server_deploy_selective_wipes_the_disconnected_servers_channels(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[])
    _draft(pr, "plex", [{"number": 3, "name": "New Plex", "server": "plex", "content": ["X"]}])
    seen = _deploy(pr, monkeypatch, [(3, 3)])   # #3 was Jellyfin's: free to reuse
    assert seen["protected"] == [] and "--protect" not in seen["args"]


def test_with_one_server_the_disconnected_servers_records_are_dropped(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[])
    d = pr._test_data_dir
    (d / "deploy_temp.json").write_text(json.dumps({"server": "plex", "channels": [
        {"number": 1, "name": "New Plex", "server": "plex", "content": ["X"]}]}), encoding="utf-8")
    assert pr._reconcile_channels_json([], "plex") == []
    saved = json.loads((d / "channels.json").read_text(encoding="utf-8"))["channels"]
    assert [(c["number"], c["name"]) for c in saved] == [(1, "New Plex")]


def test_deploy_selective_with_no_kept_channels_is_unchanged(both, monkeypatch):
    _draft(both, "plex", [{"number": 6, "name": "New Plex", "server": "plex", "content": ["X"]}])
    seen = _deploy(both, monkeypatch, [(6, 6)])
    assert seen["protected"] == [3]   # only the Jellyfin channel, as before


# ── reconcile: a kept record is never overwritten ──────────────────────────────────

def test_reconcile_never_overwrites_a_kept_record(both):
    d = both._test_data_dir
    (d / "deploy_temp.json").write_text(json.dumps({"server": "jellyfin", "channels": [
        {"number": 5, "name": "Fish", "server": "jellyfin", "content": ["X"]},
        {"number": 6, "name": "Chips", "server": "jellyfin", "content": ["Y"]}]}), encoding="utf-8")
    skipped = both._reconcile_channels_json([1, 5], "jellyfin")
    saved = {c["number"]: c["name"] for c in json.loads((d / "channels.json").read_text(encoding="utf-8"))["channels"]}
    assert saved == {1: "Plex One", 5: "Plex Five", 6: "Chips"}
    assert len(skipped) == 1 and skipped[0].startswith("#5 Fish is on a kept channel number")
    names = json.loads((d / "planner_state.jellyfin.json").read_text(encoding="utf-8"))["managed_names"]
    assert names == ["Chips"]


def test_reconcile_writes_no_record_for_an_unmanaged_channel(pr, monkeypatch):
    """An orphan's number is protected but it has no channels.json entry, so none is written."""
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[8])
    d = pr._test_data_dir
    (d / "deploy_temp.json").write_text(json.dumps({"server": "plex", "channels": [
        {"number": 9, "name": "New Plex", "server": "plex", "content": ["X"]}]}), encoding="utf-8")
    pr._reconcile_channels_json([8], "plex")
    saved = json.loads((d / "channels.json").read_text(encoding="utf-8"))["channels"]
    assert [c["number"] for c in saved] == [9]


def test_a_left_out_channel_is_warned_in_the_deploy_log(both, monkeypatch):
    async def fake_locked_stream(script, args, tag):
        yield f"data: {json.dumps({'type': 'done', 'returncode': 0})}\n\n"
    monkeypatch.setattr(both, "_locked_stream", fake_locked_stream)
    monkeypatch.setattr(both, "_reconcile_channels_json", lambda protected, server=None, stale=None:
                        ["#5 Fish is on a kept channel number, so it was not saved to channels.json "
                         "(it may still be in Tunarr — check the Channels page)"])

    async def run():
        return [c async for c in both._deploy_and_reconcile([], [1, 5], "jellyfin")]
    chunks = asyncio.run(run())
    events = [json.loads(c[6:]) for c in chunks if c.startswith("data: ")]
    assert events[-1]["type"] == "done" and sum(e["type"] == "done" for e in events) == 1
    warning = events[0]["text"]
    assert "#5 Fish" in warning and "may still be in Tunarr" in warning


# ── the Nuke preview ────────────────────────────────────────────────────────────────

def test_with_one_server_the_nuke_preview_lists_the_disconnected_servers_channels_as_deleted(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[])
    _draft(pr, "plex", [{"number": 1, "name": "New Plex", "server": "plex", "content": ["X"]}])
    got = pr.deploy_preview(pr.DeployPreviewRequest(mode="nuke"))
    assert got["other_server"] == [] and {"number": 3, "name": "Jelly Three"} in got["delete"]


def test_the_nuke_preview_lists_unmanaged_channels_as_kept(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[(9, "Hand Made")])
    _draft(pr, "plex", [{"number": 10, "name": "New Plex", "server": "plex", "content": ["X"]}])
    got = pr.deploy_preview(pr.DeployPreviewRequest(mode="nuke"))
    assert got["unmanaged"] == [{"number": 9, "name": "Hand Made"}] and got["unmanaged_unreadable"] is False
    assert got["foreign"] == []


def test_the_unmanaged_channels_endpoint(pr, monkeypatch):
    _setup(pr, monkeypatch, PLEX_CFG, tunarr=[(9, "Hand Made")])
    assert pr.unmanaged_channels() == {"readable": True, "channels": [{"number": 9, "name": "Hand Made"}]}
    monkeypatch.setattr(channel_engine, "read_channels", lambda url: None)
    assert pr.unmanaged_channels() == {"readable": False, "channels": []}


def test_with_both_servers_a_stale_drop_never_touches_the_other_servers_record(pr, monkeypatch):
    """Rule 11: a Jellyfin Nuke drops its OWN out-of-date record (#3) but keeps Plex's (#5),
    even though Tunarr has a different channel on both numbers."""
    _setup(pr, monkeypatch, {**PLEX_CFG, **JF_CFG}, tunarr=[])
    monkeypatch.setattr(channel_engine, "read_channels", lambda url: [
        {"number": 1, "name": "Plex One"}, {"number": 3, "name": "Y"}, {"number": 5, "name": "Changed"}])
    status, unmanaged, stale = pr._unmanaged_channels()
    assert stale == {3, 5}
    d = pr._test_data_dir
    (d / "deploy_temp.json").write_text(json.dumps({"server": "jellyfin", "channels": [
        {"number": 6, "name": "Fish", "server": "jellyfin", "content": ["X"]}]}), encoding="utf-8")
    protected = sorted(pr._other_server_numbers("jellyfin") | {c["number"] for c in unmanaged})
    warnings = pr._reconcile_channels_json(protected, "jellyfin", stale)
    saved = {c["number"]: c["name"] for c in json.loads((d / "channels.json").read_text(encoding="utf-8"))["channels"]}
    assert saved == {1: "Plex One", 5: "Plex Five", 6: "Fish"}
    assert len(warnings) == 1 and "#3 'Jelly Three'" in warnings[0]
