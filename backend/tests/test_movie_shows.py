"""test_movie_shows.py — movie channels on Tunarr without the "movie" slot.

Tunarr 2026.10.4 removed the random-slot "movie" slot (it answers 400). A channel's movies
now live in a custom show named "<channel> Movies", played by one custom-show slot. The
channel's show is found through its own schedule, never by name alone. Only a show named
exactly "<channel> Movies" (not synced, still there) is ever deleted; a show under another
" Movies" name is reused only when it's the channel's only custom show and isn't named for
another channel. A refused programming update is an error, never "ok".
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

REAL_READ_SCHEDULE = channel_engine.read_channel_schedule

def movie(title, pid, release_ms=None, year=1990):
    return {"type": "Movie", "title": title, "programs": [
        {"id": pid, "program": {"title": title, "releaseDate": release_ms,
                                "duration": 5400000, "year": year}}]}


def show(title, show_id, pids):
    return {"type": "TV", "title": title, "showId": show_id, "programs": [
        {"id": pid, "program": {"title": title, "duration": 1800000,
                                "season": {"index": 1}, "episodeNumber": i + 1}}
        for i, pid in enumerate(pids)]}


def slots(schedule):
    return schedule["schedule"]["slots"]


MOVIES = [movie("Late", "m2", 900), movie("Early", "m1", 100)]
MIXED = MOVIES + [show("Show X", "sx", ["e1", "e2"]), show("Show Y", "sy", ["e3"])]


# ── the schedule builder ────────────────────────────────────────────────────────

def test_movies_play_through_one_custom_show_slot():
    sched = channel_engine.build_schedule("shuffle", MOVIES, movie_show_id="cs-9")
    (slot,) = slots(sched)
    assert slot["type"] == "custom-show" and slot["customShowId"] == "cs-9"
    assert slot["order"] == "shuffle" and slot["weight"] == 1 and slot["cooldownMs"] == 0
    assert slot["id"]
    # The channel's programs still list every movie (the live-update diff reads them back).
    assert set(sched["programs"]) == {"m1", "m2"}


def test_mixed_channel_has_show_slots_and_one_custom_show_slot():
    sched = channel_engine.build_schedule("shuffle", MIXED, movie_show_id="cs-9")
    kinds = [s["type"] for s in slots(sched)]
    assert kinds.count("show") == 2 and kinds.count("custom-show") == 1
    assert {s["showId"] for s in slots(sched) if s["type"] == "show"} == {"sx", "sy"}


@pytest.mark.parametrize("shuffle,playback", [("ordered", None),
                                              ("shuffle", {"structure": "interleaved"}),
                                              ("ordered", {"structure": "interleaved"})])
def test_ordered_and_interleaved_play_the_show_next(shuffle, playback):
    sched = channel_engine.build_schedule(shuffle, MIXED, playback=playback, movie_show_id="cs-9")
    (slot,) = [s for s in slots(sched) if s["type"] == "custom-show"]
    assert slot["order"] == "next"


@pytest.mark.parametrize("shuffle", ["shuffle", "ordered", "block"])
@pytest.mark.parametrize("playback", [None, {"structure": "interleaved", "episodes_per_block": 2}])
def test_no_movie_slot_and_no_crashing_custom_show_order(shuffle, playback):
    sched = channel_engine.build_schedule(shuffle, MIXED, playback=playback, movie_show_id="cs-9")
    assert not [s for s in slots(sched) if s["type"] == "movie"]
    for s in slots(sched):
        if s["type"] == "custom-show":
            assert s["order"] not in ("chronological", "alphanumeric")


def test_movies_without_their_show_are_refused():
    with pytest.raises(channel_engine.ChannelEngineError):
        channel_engine.build_schedule("shuffle", MOVIES)


def test_tv_only_needs_no_show():
    items = [show("Show X", "sx", ["e1"])]
    assert not channel_engine.needs_movie_show(items)
    sched = channel_engine.build_schedule("shuffle", items)
    assert [s["type"] for s in slots(sched)] == ["show"]


@pytest.mark.parametrize("structure", ["timeline", "list", "airdate"])
def test_manual_lineups_list_movies_directly(structure):
    assert not channel_engine.needs_movie_show(MIXED, {"structure": structure})
    sched = channel_engine.build_schedule("ordered", MIXED, playback={"structure": structure})
    assert sched["type"] == "manual"


def test_show_holds_release_order_for_ordered_channels():
    ordered = channel_engine.movie_show_programs(MOVIES + [movie("Early", "m1", 100)], ordered=True)
    assert [p["id"] for p in ordered] == ["m1", "m2"]          # by release date, once each
    assert ordered[0] == {"type": "content", "id": "m1", "duration": 5400000}
    listed = channel_engine.movie_show_programs(MOVIES, ordered=False)
    assert [p["id"] for p in listed] == ["m2", "m1"]           # shuffle: as listed


# ── which show is the channel's ──────────────────────────────────────────────────

@pytest.fixture
def tunarr(monkeypatch, movie_shows):
    """Channel #7 'Action' (id tid) in a fake Tunarr, plus the custom shows."""
    rec = movie_shows
    rec.channel = {"id": "tid", "number": 7, "name": "Action"}
    rec.programmed, rec.programming_ok, rec.puts, rec.others = [], True, [], []

    def fake_api(url, method, path, body=None, timeout=60):
        if method == "GET" and path == "/api/channels":
            return [dict(rec.channel)] + [dict(c) for c in rec.others]
        if method == "GET" and path == "/api/channels/tid":
            return dict(rec.channel)
        if method == "PUT" and path == "/api/channels/tid":
            rec.puts.append(body)
            rec.channel = dict(body)
            return body
        raise AssertionError(f"unexpected api call: {method} {path}")

    def fake_set_programming(url, cid, payload):
        rec.programmed.append(payload)
        if rec.programming_ok == "no answer":
            raise channel_engine.TunarrNoAnswer("Tunarr didn't answer")
        return {"ok": True} if rec.programming_ok else None

    monkeypatch.setattr(channel_engine, "api", fake_api)
    monkeypatch.setattr(channel_engine, "set_programming", fake_set_programming)
    return rec


def update(**kw):
    kw.setdefault("expected_name", "Action")
    return channel_engine.update_channel_in_place("http://t", 7, "shuffle", MOVIES, **kw)


def played_show(rec):
    (slot,) = [s for s in slots(rec.programmed[-1]) if s["type"] == "custom-show"]
    return slot["customShowId"]


def test_a_new_movie_channel_gets_its_own_show(tunarr):
    update()
    (show_id,) = tunarr.shows
    assert tunarr.shows[show_id]["name"] == "Action Movies"
    assert [p["id"] for p in tunarr.shows[show_id]["programs"]] == ["m2", "m1"]
    assert played_show(tunarr) == show_id
    post = next(c for c in tunarr.calls if c[0] == "POST")
    assert post[2]["syncExternalPlaylistId"] is None


def test_the_channels_show_is_updated_not_made_again(tunarr):
    sid = tunarr.add("Action Movies", channel_id="tid")
    update()
    assert [c[0] for c in tunarr.calls] == ["PUT"]
    assert [p["id"] for p in tunarr.shows[sid]["programs"]] == ["m2", "m1"]
    assert tunarr.calls[0][2]["enableSync"] is False
    assert played_show(tunarr) == sid and len(tunarr.shows) == 1


def test_tunarrs_upgraded_show_is_reused_whatever_its_case(tunarr):
    sid = tunarr.add("ACTION movies", channel_id="tid")
    update()
    assert played_show(tunarr) == sid and len(tunarr.shows) == 1
    assert tunarr.shows[sid]["name"] == "Action Movies"           # tidied to the channel's name


def test_a_show_named_for_a_pending_name_is_reused(tunarr):
    tunarr.channel["name"] = "Action Flicks"
    sid = tunarr.add("Action Movies", channel_id="tid")
    update(expected_name=["Action", "Action Flicks"])
    assert played_show(tunarr) == sid


@pytest.mark.parametrize("name,extra,missing", [
    ("My Favourites", {}, False),                                  # someone's own show
    ("Action Movies", {"syncExternalPlaylistId": "pl-1", "syncMediaSourceId": "plex-1"}, False),
    ("Old Name Movies", {"syncExternalPlaylistId": "pl-1", "syncMediaSourceId": "plex-1"}, False),
    ("Action Movies", {}, True),                                   # no longer in Tunarr
])
def test_a_show_that_isnt_ours_is_left_alone(tunarr, name, extra, missing):
    sid = tunarr.add(name, channel_id="tid", **extra)
    if missing:
        tunarr.slots["tid"][0].update(customShow=None, isMissing=True)
    update()
    assert played_show(tunarr) != sid
    assert tunarr.shows[sid]["programs"] == []                      # untouched
    assert [c[0] for c in tunarr.calls] == ["POST"]


def test_a_show_left_under_an_old_name_is_still_reused(tunarr):
    """A failed show rename only warns, and tunarr_name then settles on the new name — the
    next Apply must still find the show by the channel's own schedule, not make a second."""
    tunarr.channel["name"] = "Explosions"
    sid = tunarr.add("Action Movies", channel_id="tid")
    update(expected_name="Explosions")
    assert played_show(tunarr) == sid and len(tunarr.shows) == 1
    assert "POST" not in [c[0] for c in tunarr.calls]
    assert tunarr.shows[sid]["name"] == "Explosions Movies"        # renamed to fit


def test_a_show_under_another_name_is_not_adopted_beside_another_custom_show(tunarr):
    """Two custom-show slots: neither non-exact show is plainly the channel's movie list."""
    tunarr.channel["name"] = "Explosions"
    first = tunarr.add("Action Movies", channel_id="tid")
    second = tunarr.add("Picks Movies", channel_id="tid")
    update(expected_name="Explosions")
    new = played_show(tunarr)
    assert new not in (first, second) and tunarr.shows[new]["name"] == "Explosions Movies"
    assert tunarr.shows[first]["programs"] == [] and tunarr.shows[second]["programs"] == []
    assert [c[0] for c in tunarr.calls] == ["POST"]                # nothing renamed or deleted


def test_a_show_named_for_another_channel_is_not_adopted(tunarr):
    """'Action Movies' is channel #8 'Action''s name for its list, so #7 leaves it."""
    tunarr.channel["name"] = "Explosions"
    tunarr.others = [{"id": "o8", "number": 8, "name": "Action"}]
    sid = tunarr.add("Action Movies", channel_id="tid")
    update(expected_name="Explosions")
    assert played_show(tunarr) != sid
    assert tunarr.shows[sid] == {"id": sid, "name": "Action Movies", "programs": []}
    assert [c[0] for c in tunarr.calls] == ["POST"]


def test_the_new_name_is_preferred_when_several_shows_match(tunarr):
    old = tunarr.add("Action Movies", channel_id="tid")
    new = tunarr.add("Explosions Movies", channel_id="tid")
    update(new_name="Explosions")
    assert played_show(tunarr) == new
    assert tunarr.shows[old] == {"id": old, "name": "Action Movies", "programs": []}
    assert [c[0] for c in tunarr.calls] == ["PUT"]                 # no show rename needed


def test_a_refused_update_of_an_adopted_show_leaves_the_old_one(tunarr, capsys):
    """Stale-id fallback: the adopted show isn't "<channel> Movies", so it isn't deleted."""
    tunarr.channel["name"] = "Explosions"
    sid = tunarr.add("Action Movies", channel_id="tid")
    tunarr.refuse.add("PUT")
    update(expected_name="Explosions")
    assert played_show(tunarr) != sid and sid in tunarr.shows
    assert [c[0] for c in tunarr.calls] == ["PUT", "POST"]
    assert "left in Tunarr" in capsys.readouterr().out


def test_delete_rule_is_exact_names_only():
    def slot(name, **extra):
        return {"type": "custom-show", "customShowId": name, "isMissing": False,
                "customShow": {"id": name, "name": name, **extra}}
    sched = [slot("Old Name Movies"), slot("ACTION movies")]
    assert channel_engine.deletable_movie_show(sched, ["Action"])["id"] == "ACTION movies"
    assert channel_engine.deletable_movie_show(sched, ["Comedy"]) is None
    assert channel_engine.deletable_movie_show(
        [slot("Action Movies", syncExternalPlaylistId="pl")], ["Action"]) is None
    assert channel_engine.deletable_movie_show(
        [dict(slot("Action Movies"), isMissing=True)], ["Action"]) is None
    # Reuse without Tunarr's channel list adopts no non-exact show.
    assert channel_engine.reusable_movie_show([slot("Old Name Movies")], ["Action"]) is None


def test_the_exact_name_wins_when_several_shows_qualify(tunarr):
    other = tunarr.add("Older Movies", channel_id="tid")
    sid = tunarr.add("Action Movies", channel_id="tid")
    update()
    assert played_show(tunarr) == sid
    assert tunarr.shows[other]["programs"] == []                    # untouched


def test_a_refused_update_makes_a_fresh_show_and_drops_the_old_one(tunarr):
    """Tunarr refuses the whole list if one movie was removed from the library moments ago."""
    sid = tunarr.add("Action Movies", channel_id="tid")
    tunarr.refuse.add("PUT")
    update()
    new = played_show(tunarr)
    assert new != sid and tunarr.shows[new]["name"] == "Action Movies"
    assert sid not in tunarr.shows                                  # deleted after the switch
    assert [c[0] for c in tunarr.calls] == ["PUT", "POST", "DELETE"]


def test_refused_programming_is_an_error_and_drops_the_new_show(tunarr):
    tunarr.programming_ok = False
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        update()
    assert "refused" in str(e.value) and "movie list" not in str(e.value)
    assert tunarr.shows == {}                                       # the show it made is gone


def test_refused_programming_keeps_a_reused_show(tunarr):
    sid = tunarr.add("Action Movies", channel_id="tid")
    tunarr.programming_ok = False
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        update()
    assert sid in tunarr.shows
    # The reused show's movies were already replaced; only the schedule stayed as it was.
    assert "its movie list was already updated" in str(e.value)


def test_no_answer_keeps_the_new_show(tunarr):
    """A timeout may mean Tunarr saved the schedule, so the channel may play the new show."""
    tunarr.programming_ok = "no answer"
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        update()
    assert "didn't answer" in str(e.value) and "unknown" in str(e.value)
    assert len(tunarr.shows) == 1
    assert "DELETE" not in [c[0] for c in tunarr.calls]


def test_no_answer_after_a_fresh_show_keeps_both_shows(tunarr):
    sid = tunarr.add("Action Movies", channel_id="tid")
    tunarr.refuse.add("PUT")                                        # stale id: a fresh show is made
    tunarr.programming_ok = "no answer"
    with pytest.raises(channel_engine.ChannelEngineError):
        update()
    assert sid in tunarr.shows and len(tunarr.shows) == 2
    assert [c[0] for c in tunarr.calls] == ["PUT", "POST"]


@pytest.mark.parametrize("answer,expect", [
    (({"ok": True}, 200), {"ok": True}),
    ((None, 400), None),                                            # refused
])
def test_set_programming_tells_a_refusal_from_no_answer(monkeypatch, answer, expect):
    monkeypatch.setattr(channel_engine, "api_status", lambda *a, **k: answer)
    assert channel_engine.set_programming("http://t", "c", {}) == expect


def test_set_programming_raises_when_tunarr_doesnt_answer(monkeypatch):
    monkeypatch.setattr(channel_engine, "api_status", lambda *a, **k: (None, None))
    with pytest.raises(channel_engine.TunarrNoAnswer):
        channel_engine.set_programming("http://t", "c", {})


def test_refused_programming_of_a_tv_channel_is_an_error_too(tunarr):
    tunarr.programming_ok = False
    with pytest.raises(channel_engine.ChannelEngineError):
        channel_engine.update_channel_in_place("http://t", 7, "shuffle", [show("S", "sx", ["e1"])],
                                               expected_name="Action")
    assert tunarr.calls == []                                       # TV-only: no show at all


def test_old_tunarr_says_what_movie_channels_need(tunarr):
    tunarr.refuse.add("POST")
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        update()
    assert "Tunarr 1.3.4 or newer" in str(e.value) and "HTTP 400" in str(e.value)
    assert tunarr.programmed == []


def test_an_unreadable_schedule_stops_the_update(tunarr, monkeypatch):
    monkeypatch.setattr(channel_engine, "read_channel_schedule", lambda url, cid: None)
    with pytest.raises(channel_engine.ChannelEngineError):
        update()
    assert tunarr.calls == [] and tunarr.programmed == []


def test_rename_renames_the_show_after_the_channel(tunarr):
    sid = tunarr.add("Action Movies", channel_id="tid")
    update(new_name="Explosions")
    assert tunarr.channel["name"] == "Explosions"
    assert tunarr.shows[sid]["name"] == "Explosions Movies"
    assert [c[0] for c in tunarr.calls] == ["PUT", "PUT"]           # movies, then the name
    assert tunarr.calls[1][2] == {"name": "Explosions Movies", "enableSync": False}


def test_a_failed_channel_rename_leaves_the_show_name(tunarr, monkeypatch):
    sid = tunarr.add("Action Movies", channel_id="tid")

    def refuse(*a, **k):
        raise channel_engine.ChannelEngineError("no")
    monkeypatch.setattr(channel_engine, "rename_channel", refuse)
    with pytest.raises(channel_engine.ChannelEngineError):
        update(new_name="Explosions")
    assert tunarr.shows[sid]["name"] == "Action Movies"


def test_a_failed_show_rename_warns_and_the_update_succeeds(tunarr, monkeypatch, capsys):
    sid = tunarr.add("Action Movies", channel_id="tid")

    def refuse(*a, **k):
        raise channel_engine.ChannelEngineError("Tunarr did not rename the movie list (HTTP 500)")
    monkeypatch.setattr(channel_engine, "rename_movie_show", refuse)
    outcome = {}
    assert update(new_name="Explosions", outcome=outcome) == {"ok": True}
    assert tunarr.channel["name"] == "Explosions"
    assert outcome["name"] == "Explosions"                          # so tunarr_name settles
    assert tunarr.shows[sid]["name"] == "Action Movies"
    assert "could not be renamed to 'Explosions Movies'" in capsys.readouterr().out


def test_no_rename_when_the_names_already_match(tunarr):
    tunarr.add("Action Movies", channel_id="tid")
    update(new_name="Action")
    assert [c[0] for c in tunarr.calls] == ["PUT"]


# ── a channel that stops playing movies ───────────────────────────────────────────

TV_ONLY = [show("Show X", "sx", ["e1", "e2"])]


def test_movies_removed_drops_the_show_after_success(tunarr):
    sid = tunarr.add("Action Movies", channel_id="tid")
    channel_engine.update_channel_in_place("http://t", 7, "shuffle", TV_ONLY, expected_name="Action")
    assert not [s for s in slots(tunarr.programmed[-1]) if s["type"] == "custom-show"]
    assert sid not in tunarr.shows
    assert [c[:2] for c in tunarr.calls] == [("DELETE", f"/api/custom-shows/{sid}")]


@pytest.mark.parametrize("structure", ["timeline", "list", "airdate"])
def test_switching_to_a_manual_order_drops_the_show(tunarr, structure):
    sid = tunarr.add("Action Movies", channel_id="tid")
    update(playback={"structure": structure})
    assert tunarr.programmed[-1]["type"] == "manual"
    assert sid not in tunarr.shows
    assert [c[0] for c in tunarr.calls] == ["DELETE"]


def test_a_show_under_another_name_is_not_dropped(tunarr):
    """Only "<channel> Movies" is ever deleted — an older name may be another channel's."""
    sid = tunarr.add("Old Name Movies", channel_id="tid")
    channel_engine.update_channel_in_place("http://t", 7, "shuffle", TV_ONLY, expected_name="Action")
    assert sid in tunarr.shows and tunarr.calls == []


@pytest.mark.parametrize("answer", [False, "no answer"])
def test_refused_or_unanswered_programming_keeps_the_show(tunarr, answer):
    sid = tunarr.add("Action Movies", channel_id="tid")
    tunarr.programming_ok = answer
    with pytest.raises(channel_engine.ChannelEngineError):
        channel_engine.update_channel_in_place("http://t", 7, "shuffle", TV_ONLY, expected_name="Action")
    assert sid in tunarr.shows and tunarr.calls == []


def test_a_users_show_is_not_dropped(tunarr):
    sid = tunarr.add("My Favourites", channel_id="tid")
    channel_engine.update_channel_in_place("http://t", 7, "shuffle", TV_ONLY, expected_name="Action")
    assert sid in tunarr.shows and tunarr.calls == []


def test_tv_only_channel_without_a_show_calls_nothing(tunarr):
    channel_engine.update_channel_in_place("http://t", 7, "shuffle", TV_ONLY, expected_name="Action")
    assert tunarr.calls == [] and tunarr.shows == {}


def test_an_unreadable_schedule_doesnt_stop_a_tv_update(tunarr, monkeypatch):
    monkeypatch.setattr(channel_engine, "read_channel_schedule", lambda url, cid: None)
    channel_engine.update_channel_in_place("http://t", 7, "shuffle", TV_ONLY, expected_name="Action")
    assert len(tunarr.programmed) == 1 and tunarr.calls == []


def test_a_new_channel_never_looks_for_a_show(tunarr, monkeypatch):
    def no_read(*a):
        raise AssertionError("a brand-new channel has nothing to reuse")
    monkeypatch.setattr(channel_engine, "read_channel_schedule", no_read)
    channel_engine.program_channel("http://t", "tid", "shuffle", MOVIES, ["Action"], new_channel=True)
    assert [c[0] for c in tunarr.calls] == ["POST"]


# ── reading the schedule ──────────────────────────────────────────────────────────

def test_schedule_read(monkeypatch):
    replies, asked = {}, []

    def fake_api(url, method, path, body=None, timeout=60):
        asked.append(path)
        return replies.get(path)
    monkeypatch.setattr(channel_engine, "api", fake_api)

    replies["/api/channels/c/schedule"] = {"schedule": {"slots": [{"type": "show"}]}}
    assert channel_engine.read_channel_schedule("http://t", "c") == [{"type": "show"}]

    replies["/api/channels/c/schedule"] = {}                       # no slot schedule
    assert channel_engine.read_channel_schedule("http://t", "c") == []

    replies.clear()                                                 # /schedule failed
    asked.clear()
    assert channel_engine.read_channel_schedule("http://t", "c") is None
    assert asked == ["/api/channels/c/schedule"]                    # nothing else is tried


def test_a_failed_schedule_read_raises_and_makes_no_show(monkeypatch, movie_shows):
    # The real read_channel_schedule (the fixture stubs it), with GET /schedule failing.
    monkeypatch.setattr(channel_engine, "read_channel_schedule", REAL_READ_SCHEDULE)
    monkeypatch.setattr(channel_engine, "api", lambda *a, **k: None)
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        channel_engine.ensure_movie_show("http://t", "tid", ["Action"], [{"id": "m1"}])
    assert "could not read the channel's schedule" in str(e.value)
    assert movie_shows.calls == [] and movie_shows.shows == {}


def test_programming_read_counts_custom_lineup_items(monkeypatch):
    monkeypatch.setattr(channel_engine, "api", lambda *a, **k: {"lineup": [
        {"type": "content", "id": "e1"}, {"type": "custom", "id": "m1"}, {"type": "flex"}]})
    assert channel_engine.read_channel_programming("http://t", "c") == {"e1", "m1"}


def test_custom_show_requests_are_compact(monkeypatch):
    sent = {}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"id": "new"}'

    def fake_urlopen(req, timeout=None):
        sent["data"] = req.data
        return Reply()
    monkeypatch.setattr(channel_engine.urllib.request, "urlopen", fake_urlopen)
    reply, why = channel_engine.custom_show_api("http://t", "POST", "/api/custom-shows",
                                                {"name": "A Movies", "programs": [{"id": "x"}]})
    assert reply == {"id": "new"} and why is None
    assert b" " not in sent["data"].replace(b"A Movies", b"")


# ── deleting a channel ───────────────────────────────────────────────────────────

CHANNELS = [{"id": "a1", "number": 1, "name": "Action"},
            {"id": "b2", "number": 2, "name": "Mine"}]


@pytest.fixture
def wipe(tmp_path, monkeypatch, movie_shows):
    """A fake Tunarr with two channels for create.delete_channels, sharing one call log."""
    monkeypatch.chdir(tmp_path)
    rec = movie_shows
    rec.log, rec.delete_ok = [], True

    def fake_api(url, method, path, body=None, timeout=60):
        rec.log.append((method, path))
        if method == "GET" and path == "/api/channels":
            return list(CHANNELS)
        if method == "GET" and path.endswith("/programming"):
            return {"lineup": [], "programs": {}}
        if method == "GET" and path.startswith("/api/custom-shows/") and path.endswith("/programs"):
            return [{"type": "custom", "id": "m1"}]
        if method == "DELETE":
            return {} if rec.delete_ok else None
        raise AssertionError(f"unexpected api call: {method} {path}")

    real_custom = rec.api

    def logged_custom(url, method, path, body=None, timeout=120):
        rec.log.append(("custom-show " + method, path))
        return real_custom(url, method, path, body, timeout)

    monkeypatch.setattr(create, "api", fake_api)
    monkeypatch.setattr(channel_engine, "api", fake_api)
    monkeypatch.setattr(channel_engine, "custom_show_api", logged_custom)
    monkeypatch.setattr(create, "read_channel_schedule", channel_engine.read_channel_schedule)
    return rec


def test_deleting_a_channel_deletes_its_own_show_after_it(wipe):
    ours = wipe.add("Action Movies", channel_id="a1")
    theirs = wipe.add("My Picks", channel_id="b2")       # a show someone made: stays
    create.delete_channels("http://t", probe=False)
    assert ours not in wipe.shows and theirs in wipe.shows
    order = [m for m, _ in wipe.log]
    assert order.index("DELETE") < order.index("custom-show DELETE")


def test_deleting_a_channel_keeps_a_show_under_another_name(wipe):
    """Only exactly "<channel> Movies" is deleted with the channel."""
    older = wipe.add("Older Name Movies", channel_id="a1")
    create.delete_channels("http://t", probe=False)
    assert older in wipe.shows
    assert "custom-show DELETE" not in [m for m, _ in wipe.log]


def test_a_failed_channel_delete_keeps_its_show(wipe):
    ours = wipe.add("Action Movies", channel_id="a1")
    wipe.delete_ok = False
    create.delete_channels("http://t", probe=False)
    assert ours in wipe.shows


def test_a_show_named_like_ours_on_another_channel_is_not_deleted(wipe):
    """Never by name alone: Nuke wipes both channels, and the 'Action Movies' someone made
    for their hand-built channel 'Mine' survives (it isn't 'Mine Movies')."""
    other = wipe.add("Action Movies", channel_id="b2")
    create.delete_channels("http://t", probe=False)
    assert other in wipe.shows
    deleted = sorted(p for m, p in wipe.log if m == "DELETE")
    assert deleted == ["/api/channels/a1", "/api/channels/b2"]


def test_the_backup_holds_the_channels_shows(wipe, tmp_path):
    wipe.add("Action Movies", channel_id="a1")
    create.delete_channels("http://t", probe=False)
    (path,) = tmp_path.glob("tunarr_backup_*.json.gz")
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        data = json.load(fh)
    by_name = {c["channel"]["name"]: c for c in data["channels"]}
    (saved,) = by_name["Action"]["custom_shows"]
    assert saved["show"]["name"] == "Action Movies"
    assert saved["programs"] == [{"type": "custom", "id": "m1"}]
    assert "custom_shows" not in by_name["Mine"]


# ── Build Channels deletes ──────────────────────────────────────────────────────

@pytest.fixture
def build_delete(pr, monkeypatch, movie_shows):
    """Build Channels with one planner channel removed: #4 'Gone' is deleted."""
    d = pr._test_data_dir
    (d / "config.json").write_text(json.dumps({"tunarr_url": "http://t"}))
    (d / "channels.json").write_text(json.dumps({"channels": [
        {"number": 1, "name": "Keep", "server": "plex", "shuffle": "shuffle", "content": ["A"]},
        {"number": 4, "name": "Gone", "server": "plex", "shuffle": "shuffle", "content": ["B"]}]}))
    (d / "planner_state.json").write_text(json.dumps({"managed_names": ["Keep", "Gone"]}))
    (d / "channels.draft.json").write_text(json.dumps({"server": "plex", "channels": [
        {"number": 1, "name": "Keep", "server": "plex", "shuffle": "shuffle", "content": ["A"]}]}))
    rec = movie_shows
    rec.log, rec.delete_ok, rec.list_ok = [], True, True
    live = [{"id": "t-keep", "number": 1, "name": "Keep"}, {"id": "t-gone", "number": 4, "name": "Gone"}]

    def fake_api(url, method, path, body=None, timeout=60):
        rec.log.append((method, path))
        if method == "GET" and path == "/api/channels":
            return list(live) if rec.list_ok else None
        if method == "GET" and path == "/api/channels/t-gone/programming":
            return {"lineup": [{"type": "content", "id": "p1"}], "programs": {}}
        if method == "GET" and path.endswith("/programs"):
            return []
        if method == "DELETE" and path == "/api/channels/t-gone":
            return {} if rec.delete_ok else None
        raise AssertionError(f"unexpected api call: {method} {path}")

    monkeypatch.setattr(channel_engine, "api", fake_api)
    monkeypatch.setattr(create, "api", fake_api)
    monkeypatch.setattr(create, "read_channel_schedule", channel_engine.read_channel_schedule)
    monkeypatch.setattr(scheduler, "record_applied", lambda *a, **k: None)
    return pr


def _run_build(pr):
    resp = asyncio.run(pr.run_surgical_deploy(pr.SurgicalDeployRequest()))
    lines = []

    async def drain():
        async for chunk in resp.body_iterator:
            lines.append(chunk)
    asyncio.run(drain())
    return "".join(lines)


def test_build_channels_delete_backs_up_first_then_deletes_the_show(build_delete, movie_shows):
    sid = movie_shows.add("Gone Movies", channel_id="t-gone")
    out = _run_build(build_delete)
    (path,) = build_delete._test_data_dir.glob("tunarr_backup_*.json.gz")
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        data = json.load(fh)
    (entry,) = data["channels"]
    assert entry["channel"]["name"] == "Gone" and "programming" in entry
    assert entry["custom_shows"][0]["show"]["name"] == "Gone Movies"
    order = [m + " " + p for m, p in movie_shows.log]
    assert order.index("GET /api/channels/t-gone/programming") < order.index("DELETE /api/channels/t-gone")
    assert sid not in movie_shows.shows
    assert "Backed up" in out
    kept = json.loads((build_delete._test_data_dir / "channels.json").read_text())
    assert [c["name"] for c in kept["channels"]] == ["Keep"]


def test_build_channels_backup_is_a_surgical_one(build_delete):
    _run_build(build_delete)
    (path,) = build_delete._test_data_dir.glob("tunarr_backup_*.json.gz")
    assert path.name.startswith("tunarr_backup_surgical_")


def test_build_channels_reports_a_refused_delete_and_keeps_the_record(build_delete, movie_shows):
    sid = movie_shows.add("Gone Movies", channel_id="t-gone")
    movie_shows.delete_ok = False
    out = _run_build(build_delete)
    assert "✓ Deleted #4" not in out
    assert "Error deleting #4 Gone" in out and '"returncode": 1' in out
    assert sid in movie_shows.shows                                  # the channel still plays it
    d = build_delete._test_data_dir
    kept = json.loads((d / "channels.json").read_text())
    assert [c["name"] for c in kept["channels"]] == ["Keep", "Gone"]
    state = json.loads((d / "planner_state.json").read_text())
    assert set(state["managed_names"]) == {"Keep", "Gone"}


def _assert_gone_kept(build_delete):
    d = build_delete._test_data_dir
    kept = json.loads((d / "channels.json").read_text())
    assert [c["name"] for c in kept["channels"]] == ["Keep", "Gone"]
    state = json.loads((d / "planner_state.json").read_text())
    assert set(state["managed_names"]) == {"Keep", "Gone"}


def test_build_channels_keeps_a_channel_when_tunarrs_list_cant_be_read(build_delete, movie_shows):
    """An unreadable channel list isn't "not in Tunarr": nothing is reported deleted."""
    sid = movie_shows.add("Gone Movies", channel_id="t-gone")
    movie_shows.list_ok = False
    out = _run_build(build_delete)
    assert "✓ Deleted #4" not in out and "not in Tunarr" not in out
    assert "Error deleting #4 Gone" in out and "could not be read" in out
    assert '"returncode": 1' in out
    assert "no backup was written" in out                            # the backup said so too
    assert not list(build_delete._test_data_dir.glob("tunarr_backup_*.json.gz"))
    assert ("DELETE", "/api/channels/t-gone") not in movie_shows.log
    assert sid in movie_shows.shows
    _assert_gone_kept(build_delete)


def test_build_channels_keeps_the_record_when_a_delete_errors(build_delete, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("connection reset")
    monkeypatch.setattr(channel_engine, "delete_channel", boom)
    out = _run_build(build_delete)
    assert "✓ Deleted #4" not in out
    assert "Error deleting #4 Gone: connection reset" in out and '"returncode": 1' in out
    _assert_gone_kept(build_delete)
