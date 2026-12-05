"""test_surgical_safety.py — Build Channels (surgical deploy) deletes only its own channel,
and always ends with exactly one 'done' (#6, #21).

#6: a delete goes by number, so it must first check that the Tunarr channel there still
carries one of the record's names (guard_names: the name or a pending tunarr_name). A
different channel on that number isn't ours: nothing is deleted or backed up, the run
reports it as an error, and the record is dropped from channels.json and managed_names.

#21: whatever fails — the library read before Tunarr is touched, one update, the final
write — the browser gets one 'done' and channels.json is either untouched or fully written.
"""

import asyncio
import gzip
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import channel_engine
import create
import scheduler


CHANNELS = [
    {"number": 1, "name": "Keep", "server": "plex", "shuffle": "shuffle", "content": ["A"]},
    {"number": 4, "name": "Gone", "server": "plex", "shuffle": "shuffle", "content": ["B"]},
]


@pytest.fixture
def build(pr, monkeypatch, movie_shows):
    """Build Channels with planner channel #4 'Gone' unticked. `build.live` is Tunarr's
    channel list; tests rename or replace #4 there."""
    d = pr._test_data_dir
    (d / "config.json").write_text(json.dumps({"tunarr_url": "http://t"}))
    (d / "channels.json").write_text(json.dumps({"channels": [dict(c) for c in CHANNELS]}))
    (d / "planner_state.json").write_text(json.dumps({"managed_names": ["Keep", "Gone"]}))
    (d / "channels.draft.json").write_text(json.dumps({"server": "plex", "channels": [dict(CHANNELS[0])]}))
    rec = movie_shows
    rec.log = []
    rec.live = [{"id": "t-keep", "number": 1, "name": "Keep"}, {"id": "t-gone", "number": 4, "name": "Gone"}]

    def fake_api(url, method, path, body=None, timeout=60):
        rec.log.append((method, path))
        if method == "GET" and path == "/api/channels":
            return [dict(c) for c in rec.live]
        if method == "GET" and path.endswith("/programming"):
            return {"lineup": [{"type": "content", "id": "p1"}], "programs": {}}
        if method == "GET" and path.endswith("/programs"):
            return []
        if method == "DELETE" and path.startswith("/api/channels/"):
            return {}
        raise AssertionError(f"unexpected api call: {method} {path}")

    monkeypatch.setattr(channel_engine, "api", fake_api)
    monkeypatch.setattr(create, "api", fake_api)
    monkeypatch.setattr(create, "read_channel_schedule", channel_engine.read_channel_schedule)
    monkeypatch.setattr(scheduler, "record_applied", lambda *a, **k: None)
    pr.rec = rec
    return pr


def _run(pr, **req):
    resp = asyncio.run(pr.run_surgical_deploy(pr.SurgicalDeployRequest(**req)))
    chunks = []

    async def drain():
        async for chunk in resp.body_iterator:
            chunks.append(chunk)
    asyncio.run(drain())
    events = []
    for c in chunks:
        for line in c.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


def _text(events):
    return "\n".join(e.get("text", "") for e in events if e["type"] == "line")


def _one_done(events):
    dones = [e for e in events if e["type"] == "done"]
    assert len(dones) == 1, f"expected exactly one 'done', got {len(dones)}"
    assert events[-1]["type"] == "done", "'done' must be the last event"
    return dones[0]


def _saved(pr, name):
    return json.loads((pr._test_data_dir / name).read_text(encoding="utf-8"))


def _channel_deletes(pr):
    return [p for m, p in pr.rec.log if m == "DELETE"]


# ── #6: the delete name guard ────────────────────────────────────────────────────

def test_a_different_channel_on_the_number_is_left_alone_and_the_record_dropped(build, movie_shows):
    build.rec.live[1] = {"id": "t-other", "number": 4, "name": "Someone Else"}
    show = movie_shows.add("Someone Else Movies", channel_id="t-other")
    events = _run(build)
    out = _text(events)

    assert _channel_deletes(build) == []                               # no channel DELETE
    assert not [c for c in movie_shows.calls if c[0] == "DELETE"]      # no custom-show DELETE
    assert show in movie_shows.shows
    assert not list(build._test_data_dir.glob("tunarr_backup_*.json.gz"))   # not backed up
    assert "! Skipped deleting #4 'Gone': Tunarr has 'Someone Else' there — left alone" in out
    assert "✓ Deleted #4" not in out
    assert "Completed with 1 error(s)" in out
    assert _one_done(events)["returncode"] == 1
    # Q1: the record is dropped, or every later Build Channels would refuse again.
    assert [c["name"] for c in _saved(build, "channels.json")["channels"]] == ["Keep"]
    assert _saved(build, "planner_state.json")["managed_names"] == ["Keep"]


def test_the_backup_holds_only_channels_that_pass_the_check(build, monkeypatch):
    """Two deletes: one ours, one replaced in Tunarr — only ours is backed up and deleted."""
    d = build._test_data_dir
    chans = [dict(c) for c in CHANNELS] + [
        {"number": 5, "name": "Also Gone", "server": "plex", "shuffle": "shuffle", "content": ["C"]}]
    (d / "channels.json").write_text(json.dumps({"channels": chans}))
    (d / "planner_state.json").write_text(json.dumps({"managed_names": ["Keep", "Gone", "Also Gone"]}))
    build.rec.live.append({"id": "t-five", "number": 5, "name": "Not Ours"})
    events = _run(build)

    (path,) = d.glob("tunarr_backup_surgical_*.json.gz")
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        backed_up = [c["channel"]["name"] for c in json.load(fh)["channels"]]
    assert backed_up == ["Gone"]
    assert _channel_deletes(build) == ["/api/channels/t-gone"]
    assert _one_done(events)["returncode"] == 1
    assert [c["name"] for c in _saved(build, "channels.json")["channels"]] == ["Keep"]


def test_a_pending_tunarr_name_still_matches_and_the_channel_is_deleted(build):
    """Renamed in the editor but never applied: Tunarr still has the old name — it's ours."""
    d = build._test_data_dir
    chans = [dict(c) for c in CHANNELS]
    chans[1]["tunarr_name"] = ["Old Gone"]
    (d / "channels.json").write_text(json.dumps({"channels": chans}))
    build.rec.live[1] = {"id": "t-gone", "number": 4, "name": "  old gone "}   # any case/spaces
    events = _run(build)

    assert _channel_deletes(build) == ["/api/channels/t-gone"]
    assert "✓ Deleted #4 Gone" in _text(events)
    assert _one_done(events)["returncode"] == 0
    assert [c["name"] for c in _saved(build, "channels.json")["channels"]] == ["Keep"]


def test_no_channel_at_the_number_is_unchanged_behaviour(build):
    build.rec.live.pop()
    events = _run(build)
    assert _channel_deletes(build) == []
    out = _text(events)
    assert "✓ #4 'Gone' was already gone from Tunarr" in out
    assert "✓ Deleted #4" not in out
    assert "0 deleted" in out                                           # not counted as a delete
    assert _one_done(events)["returncode"] == 0
    assert [c["name"] for c in _saved(build, "channels.json")["channels"]] == ["Keep"]


# ── #21: always one 'done', channels.json whole ─────────────────────────────────

def _with_an_update(pr):
    """The draft changes 'Keep' so this run has an update (and so a library read)."""
    d = pr._test_data_dir
    changed = {**CHANNELS[0], "content": ["A", "Z"]}
    (d / "channels.draft.json").write_text(json.dumps({"server": "plex", "channels": [changed]}))


def test_a_library_read_failure_stops_before_tunarr_and_writes_nothing(build, monkeypatch):
    _with_an_update(build)
    before = (build._test_data_dir / "channels.json").read_text()

    def boom(*a, **k):
        raise RuntimeError("Tunarr went away")
    monkeypatch.setattr(channel_engine, "build_library_index_with_ids", boom)
    events = _run(build)

    done = _one_done(events)
    assert done["returncode"] != 0
    assert "Could not read the library from Tunarr: Tunarr went away" in _text(events)
    assert _channel_deletes(build) == []                               # Tunarr untouched
    assert (build._test_data_dir / "channels.json").read_text() == before
    assert (build._test_data_dir / "channels.draft.json").exists()     # draft kept
    assert not scheduler.deploy_lock.locked()


def test_any_exception_in_an_update_is_that_channels_error(build, monkeypatch):
    _with_an_update(build)
    monkeypatch.setattr(channel_engine, "build_library_index_with_ids", lambda *a, **k: ({}, {}, None))

    def boom(*a, **k):
        raise KeyError("programs")          # not a ChannelEngineError
    monkeypatch.setattr(channel_engine, "resolve_content", boom)
    events = _run(build)

    out = _text(events)
    assert "! Error updating #1 Keep:" in out
    assert "✓ Deleted #4 Gone" in out                                   # the rest still ran
    assert _one_done(events)["returncode"] == 1
    saved = _saved(build, "channels.json")["channels"]
    assert [c["name"] for c in saved] == ["Keep"]                       # fully written


def test_a_failed_final_write_leaves_channels_json_and_the_draft(build, monkeypatch):
    d = build._test_data_dir
    before = (d / "channels.json").read_text()

    def refuse(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(build.os, "replace", refuse)
    events = _run(build)

    done = _one_done(events)
    assert done["returncode"] == -1 and "disk full" in done["error"]
    assert "! Build Channels stopped: disk full" in _text(events)
    assert (d / "channels.json").read_text() == before                  # unchanged, not half-written
    assert (d / "channels.draft.json").exists()                         # draft kept
    assert not list(d.glob("*.tmp"))                                    # no temp file left
    assert not scheduler.deploy_lock.locked()                           # lock released
    # Tunarr was changed (#4 deleted): the user is told not to build again yet.
    assert "Tunarr was changed, but Programmarr's channel list (channels.json) could not be saved" in _text(events)


def test_a_briefly_locked_file_is_retried(pr, monkeypatch):
    """Windows: a reader holding channels.json for a moment mustn't fail the write."""
    d = pr._test_data_dir
    target = d / "channels.json"
    real, tries = pr.os.replace, []

    def flaky(a, b):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("locked")
        return real(a, b)
    monkeypatch.setattr(pr.os, "replace", flaky)
    monkeypatch.setattr(pr.time, "sleep", lambda s: None)
    pr._write_json_atomic(target, {"channels": []})
    assert len(tries) == 3 and json.loads(target.read_text()) == {"channels": []}
    assert sorted(p.name for p in d.iterdir()) == ["channels.json"]


def test_a_lasting_lock_still_raises(pr, monkeypatch):
    d = pr._test_data_dir

    def locked(a, b):
        raise PermissionError("locked")
    monkeypatch.setattr(pr.os, "replace", locked)
    monkeypatch.setattr(pr.time, "sleep", lambda s: None)
    with pytest.raises(PermissionError):
        pr._write_json_atomic(d / "channels.json", {"channels": []})
    assert not list(d.iterdir())


def test_a_franchise_data_failure_says_so(build, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("http://plex:32400/?X-Plex-Token=SECRET123 refused")
    monkeypatch.setattr(channel_engine, "load_franchise_index", boom)
    events = _run(build)
    out = _text(events)
    assert "Could not read the franchise data" in out
    assert "Could not read the library" not in out
    assert "SECRET123" not in json.dumps(events)
    assert _one_done(events)["returncode"] != 0
    assert _channel_deletes(build) == []


def test_an_unexpected_error_after_tunarr_changed_is_redacted(build, monkeypatch):
    """The -1 path: raised after step 1 (here, while merging the new record)."""
    before = (build._test_data_dir / "channels.json").read_text()

    def boom(*a, **k):
        raise RuntimeError("GET http://plex:32400/library?X-Plex-Token=SECRET123 failed")
    monkeypatch.setattr(channel_engine, "merge_deployed_numbers", boom)
    events = _run(build)
    done = _one_done(events)
    assert done["returncode"] == -1
    assert "SECRET123" not in json.dumps(events)
    assert "! Build Channels stopped:" in _text(events)
    assert (build._test_data_dir / "channels.json").read_text() == before
    assert (build._test_data_dir / "channels.draft.json").exists()


def _fake_create(pr, monkeypatch, lines, returncode=0, error=None):
    async def fake_stream(script, args, tag):
        yield f"data: {json.dumps({'type': 'start', 'cmd': script, 'log': 'x'})}\n\n"
        for text in lines:
            yield f"data: {json.dumps({'type': 'line', 'text': text})}\n\n"
        done = {"type": "done", "returncode": returncode, "log": "x"}
        if error:
            done["error"] = error
        yield f"data: {json.dumps(done)}\n\n"
    monkeypatch.setattr(pr, "_stream", fake_stream)


def _with_a_create(pr):
    d = pr._test_data_dir
    new = {"number": 9, "name": "Brand New", "server": "plex", "shuffle": "shuffle", "content": ["N"]}
    (d / "channels.draft.json").write_text(json.dumps({"server": "plex", "channels": [dict(CHANNELS[0]), new]}))


def test_create_pys_own_done_is_a_line_not_the_final_done(build, monkeypatch):
    _with_a_create(build)
    _fake_create(build, monkeypatch, ["  Created #9 Brand New (3 programs, shuffle=shuffle)",
                                      "Done: 1 created, 0 skipped"])
    events = _run(build)
    assert _one_done(events)["returncode"] == 0
    assert "create.py finished (exit code 0)" in _text(events)
    assert [c["name"] for c in _saved(build, "channels.json")["channels"]] == ["Keep", "Brand New"]


def test_a_create_py_that_never_started_adds_no_records(build, monkeypatch):
    _with_a_create(build)
    _fake_create(build, monkeypatch, ["Could not start create.py: no python"], returncode=-1,
                 error="Could not start create.py: no python")
    events = _run(build)
    assert _one_done(events)["returncode"] == 1
    assert [c["name"] for c in _saved(build, "channels.json")["channels"]] == ["Keep"]
    assert "Brand New" not in _saved(build, "planner_state.json")["managed_names"]


def test_a_channel_create_py_skipped_is_not_recorded(build, monkeypatch):
    _with_a_create(build)
    _fake_create(build, monkeypatch, ["  SKIP #9 Brand New — no content found in library",
                                      "Done: 0 created, 1 skipped"])
    events = _run(build)
    assert _one_done(events)["returncode"] == 0
    assert [c["name"] for c in _saved(build, "channels.json")["channels"]] == ["Keep"]


def test_a_channel_create_py_failed_to_create_is_still_recorded(build, monkeypatch):
    """A FAIL may be a timed-out create that Tunarr did make: leaving it out would make the
    next Build Channels create it a second time."""
    _with_a_create(build)
    _fake_create(build, monkeypatch, ["  FAIL #9 Brand New — channel creation failed",
                                      "Done: 0 created, 1 skipped"])
    events = _run(build)
    assert _one_done(events)["returncode"] == 0
    assert [c["name"] for c in _saved(build, "channels.json")["channels"]] == ["Keep", "Brand New"]
    assert "Brand New" in _saved(build, "planner_state.json")["managed_names"]


def test_create_py_exiting_early_is_an_error_and_its_channels_are_recorded(build, monkeypatch):
    """create.py ran but stopped (e.g. no transcode config): unknown, so recorded as 1.2.3 did."""
    _with_a_create(build)
    _fake_create(build, monkeypatch, ["ERROR: No transcode config found in Tunarr"], returncode=1)
    events = _run(build)
    assert _one_done(events)["returncode"] == 1
    out = _text(events)
    assert "create.py finished (exit code 1)" in out and "create.py failed for new channels" in out
    assert [c["name"] for c in _saved(build, "channels.json")["channels"]] == ["Keep", "Brand New"]


# ── the atomic write helper ─────────────────────────────────────────────────────

def test_atomic_write_leaves_no_temp_file(pr):
    d = pr._test_data_dir
    target = d / "channels.json"
    target.write_text("old")
    pr._write_json_atomic(target, {"channels": [{"name": "Café"}]})
    assert json.loads(target.read_text(encoding="utf-8")) == {"channels": [{"name": "Café"}]}
    assert sorted(p.name for p in d.iterdir()) == ["channels.json"]


def test_nuke_reconcile_keeps_the_staging_files_when_the_write_fails(pr, monkeypatch):
    d = pr._test_data_dir
    (d / "channels.json").write_text('{"channels": []}')
    (d / "deploy_temp.json").write_text(json.dumps({"channels": [{"number": 1, "name": "A"}]}))
    (d / "channels.draft.json").write_text("{}")

    def refuse(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(pr.os, "replace", refuse)
    with pytest.raises(OSError):
        pr._reconcile_channels_json([])
    assert (d / "channels.json").read_text() == '{"channels": []}'
    assert (d / "deploy_temp.json").exists() and (d / "channels.draft.json").exists()
    assert not list(d.glob("*.tmp"))
