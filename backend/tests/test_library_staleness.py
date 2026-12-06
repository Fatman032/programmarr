"""test_library_staleness.py — the editor's cached Tunarr library goes stale with age, not cleared.

The Add box used to add the typed title anyway when Tunarr couldn't be reached, claiming content
nobody checked. Now:
  - a lookup that can't reach Tunarr fails (503) and the box adds nothing;
  - after a few minutes the cached read is stale. Readers (the Add box, the checks) still get it
    at once — after a quick check that Tunarr answers — while ONE background re-read replaces it;
    a read is heavy (rule 6), so never several, and never while a build/Nuke/Apply holds deploy_lock;
  - Save and Apply writes to Tunarr, so it never uses a stale read: it reads now.
Nothing here touches a real Tunarr: the library read and the quick check are faked.
"""

import asyncio
import json
import sys
import threading
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import channel_engine
from routers import channels_router


URL = "http://tunarr:8000"


@pytest.fixture
def tunarr(monkeypatch):
    """A fake Tunarr: counts library reads, can be made to fail or go quiet; background
    re-reads are collected so a test can run them when it chooses."""
    state = type("S", (), {})()
    state.reads, state.pings, state.up, state.fail, state.version = [], [], True, False, 1
    state.spawned = []

    def build(url, servers=None):
        state.reads.append(url)
        if state.fail:
            raise channel_engine.ChannelEngineError("Could not read media sources from Tunarr")
        return ({"v": state.version}, {}, {"url": url, "v": state.version, "all": {}})

    def ping(url):
        state.pings.append(url)
        return state.up

    monkeypatch.setattr(channel_engine, "build_library_index_with_ids", build)
    monkeypatch.setattr(channels_router, "_tunarr_reachable", ping)
    monkeypatch.setattr(channels_router, "_deploy_running", lambda: False)
    monkeypatch.setattr(channels_router, "_spawn", lambda target, *args: state.spawned.append((target, args)))

    def run_background():
        jobs, state.spawned[:] = list(state.spawned), []
        for target, args in jobs:
            target(*args)
    state.run_background = run_background
    return state


def _age():
    """Make every cached read older than the few minutes it stays fresh."""
    for entry in channels_router._index_cache.values():
        entry["at"] -= channels_router._INDEX_TTL_SECONDS + 1


def _get(**kw):
    return channels_router._cached_library(URL, servers={"plex"}, **kw)


def test_a_fresh_list_skips_the_check(tunarr):
    _get(); _get()
    assert tunarr.reads == [URL] and tunarr.pings == [] and tunarr.spawned == []


def test_a_stale_list_is_served_at_once_with_one_background_reread(tunarr):
    first = _get()
    _age()
    tunarr.version = 2
    assert _get() is first                  # the old list, served straight away
    assert _get() is first                  # ...again: still only one re-read queued
    assert len(tunarr.spawned) == 1 and tunarr.reads == [URL]
    tunarr.run_background()
    assert tunarr.reads == [URL, URL]
    assert _get()[0] == {"v": 2}            # the re-read replaced it and it's fresh again
    assert tunarr.spawned == []


def test_a_failed_reread_keeps_the_old_list_still_stale(tunarr):
    first = _get()
    _age()
    _get()
    tunarr.fail = True
    tunarr.run_background()                 # fails quietly
    assert channels_router._rebuilding == set()
    assert _get() is first                  # old list still there, still served


def test_after_a_failed_reread_the_next_waits_a_minute(tunarr, monkeypatch):
    first = _get()
    _age()
    _get()
    tunarr.fail = True
    tunarr.run_background()
    assert _get() is first and tunarr.spawned == []          # within 60 s: no new read
    assert len(tunarr.pings) == 2                           # but still the quick check each time
    for key in channels_router._rebuild_failed:
        channels_router._rebuild_failed[key] -= channels_router._RETRY_AFTER_FAILURE_SECONDS + 1
    tunarr.fail = False
    _get()
    assert len(tunarr.spawned) == 1                          # a minute on, it tries again
    tunarr.run_background()
    assert channels_router._rebuild_failed == {}


def test_stale_and_unreachable_fails(tunarr):
    _get()
    _age()
    tunarr.up = False
    with pytest.raises(channels_router.TunarrUnreachable) as e:
        _get()
    assert str(e.value) == channels_router.TUNARR_UNREACHABLE
    assert tunarr.spawned == []             # no re-read thrown at a Tunarr that's down


def test_no_cache_and_unreachable_fails(tunarr):
    tunarr.fail = True
    with pytest.raises(channel_engine.ChannelEngineError):
        _get()
    assert channels_router._index_cache == {}


def test_a_changed_tunarr_url_still_discards_the_old_list(tunarr):
    _get()
    _age()
    new = channels_router._cached_library("http://other:8000", servers={"plex"})
    assert tunarr.reads == [URL, "http://other:8000"] and tunarr.pings == []
    assert new[2]["url"] == "http://other:8000"
    assert {k[0] for k in channels_router._index_cache} == {"http://other:8000"}


def test_a_reread_of_the_old_tunarr_never_replaces_the_new_one(tunarr):
    _get()
    _age()
    _get()                                   # queues a re-read of the old Tunarr
    channels_router._cached_library("http://other:8000", servers={"plex"})
    tunarr.run_background()
    assert {k[0] for k in channels_router._index_cache} == {"http://other:8000"}
    assert tunarr.reads == [URL, "http://other:8000"]   # the queued one didn't read at all


def test_refresh_reads_now(tunarr):
    _get()
    _age()
    channels_router._cached_library(URL, refresh=True, servers={"plex"})
    assert tunarr.reads == [URL, URL] and tunarr.spawned == [] and tunarr.pings == []


def test_refresh_reuses_a_read_that_finished_while_it_waited(tunarr, monkeypatch):
    """Two refreshes back to back would be two ~50 s reads; the one that waited uses the first."""
    entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
    real = channel_engine.build_library_index_with_ids

    def slow(url, servers=None):
        entered.set()
        release.wait(5)
        return real(url, servers)
    monkeypatch.setattr(channel_engine, "build_library_index_with_ids", slow)

    class SeenLock:
        """_read_lock, noting when a second caller starts waiting on it."""
        def __init__(self):
            self._lock = threading.Lock()
        def __enter__(self):
            if not self._lock.acquire(blocking=False):
                waiting.set()
                self._lock.acquire()
            return self
        def __exit__(self, *exc):
            self._lock.release()
    monkeypatch.setattr(channels_router, "_read_lock", SeenLock())

    first = threading.Thread(target=lambda: _get(refresh=True))
    first.start()
    assert entered.wait(5)
    second = threading.Thread(target=lambda: _get(refresh=True))
    second.start()
    assert waiting.wait(5)                  # the second has asked and is blocked behind the first
    release.set()
    first.join(); second.join()
    assert tunarr.reads == [URL]


def test_only_one_background_reread_under_concurrent_lookups(tunarr):
    _get()
    _age()
    threads = [threading.Thread(target=_get) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(tunarr.spawned) == 1


def test_no_background_reread_while_a_deploy_holds_the_lock(tunarr, monkeypatch):
    first = _get()
    _age()
    monkeypatch.setattr(channels_router, "_deploy_running", lambda: True)
    assert _get() is first                  # stale list still served...
    assert tunarr.spawned == [] and tunarr.reads == [URL]   # ...but no read piled on the deploy
    monkeypatch.setattr(channels_router, "_deploy_running", lambda: False)
    _get()
    assert len(tunarr.spawned) == 1         # a later lookup starts it


def test_the_real_deploy_lock_is_what_counts(monkeypatch):
    lock = asyncio.Lock()
    monkeypatch.setattr(channels_router.scheduler, "deploy_lock", lock)
    assert channels_router._deploy_running() is False

    async def held():
        async with lock:
            return channels_router._deploy_running()
    assert asyncio.run(held()) is True


def test_a_background_reread_that_cant_start_serves_the_stale_list(tunarr, monkeypatch):
    first = _get()
    _age()

    def no_threads(target, *args):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(channels_router, "_spawn", no_threads)
    assert _get() is first
    assert channels_router._rebuilding == set()   # so a later lookup can try again


# ── the endpoints ──────────────────────────────────────────────────────────────────

@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(channels_router, "DATA_DIR", tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({"tunarr_url": URL}))
    return tmp_path


def _lookup():
    return asyncio.run(channels_router.library_lookup("Aladdin", kind="", refresh=False, server="plex"))


def test_lookup_on_a_stale_list_with_tunarr_down_is_a_503(tunarr, data):
    _lookup()
    _age()
    tunarr.up = False
    with pytest.raises(HTTPException) as e:
        _lookup()
    assert e.value.status_code == 503 and e.value.detail == channels_router.TUNARR_UNREACHABLE


def test_lookup_with_no_list_and_tunarr_down_is_a_503(tunarr, data):
    tunarr.fail = True
    with pytest.raises(HTTPException) as e:
        _lookup()
    assert e.value.status_code == 503


def test_lookup_with_tunarr_not_set_up_is_a_400_with_a_plain_sentence(tunarr, tmp_path, monkeypatch):
    monkeypatch.setattr(channels_router, "DATA_DIR", tmp_path)
    (tmp_path / "config.json").write_text("{}")
    with pytest.raises(HTTPException) as e:
        _lookup()
    assert e.value.status_code == 400 and e.value.detail == channels_router.TUNARR_NOT_SET_UP


def _apply_setup(data, monkeypatch):
    (data / "channels.json").write_text(json.dumps({"channels": [
        {"number": 1, "name": "Test", "server": "plex", "content": ["Aladdin"]}]}))
    monkeypatch.setattr(channel_engine, "resolve_content", lambda *a, **k: (["p"], []))
    monkeypatch.setattr(channel_engine, "find_channel_by_number", lambda url, n: {"id": "t", "number": n, "name": "Test"})
    monkeypatch.setattr(channel_engine, "update_channel_in_place", lambda *a, **k: None)
    monkeypatch.setattr(channels_router.scheduler, "record_applied", lambda *a, **k: None)
    monkeypatch.setattr(channels_router.scheduler, "_program_ids", lambda r: [])


def test_apply_reads_now_when_the_list_is_stale(tunarr, data, monkeypatch):
    """Apply writes to Tunarr: programming built from a list of any age could be out of date."""
    _apply_setup(data, monkeypatch)
    _get()
    _age()
    asyncio.run(channels_router.apply_channel(1))
    assert tunarr.reads == [URL, URL] and tunarr.spawned == [] and tunarr.pings == []


def test_apply_reuses_a_fresh_list_and_leaves_it_fresh(tunarr, data, monkeypatch):
    _apply_setup(data, monkeypatch)
    _get()
    asyncio.run(channels_router.apply_channel(1))
    _get()
    assert tunarr.reads == [URL] and tunarr.pings == []    # Apply doesn't mark anything stale


def test_apply_with_tunarr_not_set_up_says_the_same_as_the_add_box(tmp_path, monkeypatch):
    monkeypatch.setattr(channels_router, "DATA_DIR", tmp_path)
    (tmp_path / "config.json").write_text("{}")
    (tmp_path / "channels.json").write_text(json.dumps({"channels": [{"number": 1, "name": "Test"}]}))
    with pytest.raises(HTTPException) as e:
        asyncio.run(channels_router.apply_channel(1))
    assert e.value.status_code == 400 and e.value.detail == channels_router.TUNARR_NOT_SET_UP
