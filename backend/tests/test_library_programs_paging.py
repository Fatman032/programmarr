"""test_library_programs_paging.py — Tunarr 2026.11 pages /media-libraries/{id}/programs (#22).

Tunarr #2423 changed the endpoint from a bare list to {total, result, size, offset}
(default limit 100). Iterating the dict crashed the library index; reading only the
first page would silently deploy channels with 100 items. Both shapes must work, and
a failed page must fail the whole library rather than return a partial one.
Ported from upstream jamesmattson/programmarr ba10d81 (upstream #43).
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import channel_engine
import export


def _movie(i, server="plex"):
    return {"type": "content", "id": f"{server}-{i}", "program": {
        "title": f"Movie {i}", "year": 2000, "state": "ok", "mediaSourceId": server,
        "identifiers": [{"type": "tmdb", "id": f"tm{i}"}, {"type": server, "id": f"{server}{i}"}]}}


def _page(items, path):
    offset = int(path.split("offset=")[1].split("&")[0]) if "offset=" in path else 0
    limit = int(path.split("limit=")[1].split("&")[0]) if "limit=" in path else 100  # Tunarr's default
    page = items[offset:offset + limit]
    return {"total": len(items), "result": page, "size": len(page), "offset": offset}


def _paged_api(items, calls, fail_offset=None):
    def fake_api(url, method, path, body=None, timeout=60):
        calls.append(path)
        offset = int(path.split("offset=")[1].split("&")[0]) if "offset=" in path else 0
        if offset == fail_offset:
            return None
        return _page(items, path)
    return fake_api


def _paged_libraries(libs, calls):
    """A fake paged Tunarr serving several libraries: {lib_id: items}."""
    def fake_api(url, method, path, body=None, timeout=60):
        calls.append(path)
        lid = path.split("/media-libraries/")[1].split("/")[0]
        return _page(libs[lid], path)
    return fake_api


def _plex_movies_source(lib_id="mv1"):
    return {"name": "Plex", "type": "plex",
            "libraries": [{"id": lib_id, "name": "Movies", "mediaType": "movies", "enabled": True}]}


# ── get_library_programs ─────────────────────────────────────────────────────────

def test_old_bare_list_returned_as_is(monkeypatch):
    items = [_movie(i) for i in range(3)]
    calls = []

    def fake_api(url, method, path, body=None, timeout=60):
        calls.append(path)
        return items
    monkeypatch.setattr(channel_engine, "api", fake_api)
    assert channel_engine.get_library_programs("http://t", "lib") == items
    assert calls == ["/api/media-libraries/lib/programs"]   # older Tunarr: one request, as before


def test_paged_result_fetches_every_page(monkeypatch):
    items = [_movie(i) for i in range(2500)]
    calls = []
    monkeypatch.setattr(channel_engine, "api", _paged_api(items, calls))
    assert channel_engine.get_library_programs("http://t", "lib") == items
    assert len(calls) == 4   # default 100, then 1000 + 1000 + 400
    assert calls[0] == "/api/media-libraries/lib/programs"
    assert calls[1] == "/api/media-libraries/lib/programs?offset=100&limit=1000"


def test_failed_page_fails_whole_library(monkeypatch):
    items = [_movie(i) for i in range(2500)]
    monkeypatch.setattr(channel_engine, "api", _paged_api(items, [], fail_offset=1100))
    assert channel_engine.get_library_programs("http://t", "lib") is None


def test_failed_first_request_is_none(monkeypatch):
    monkeypatch.setattr(channel_engine, "api", lambda *a, **k: None)
    assert channel_engine.get_library_programs("http://t", "lib") is None


# ── the library index on the paged shape (the crash) ─────────────────────────────

def test_build_library_index_on_paged_tunarr(monkeypatch):
    items = [_movie(i) for i in range(250)]
    monkeypatch.setattr(channel_engine, "get_library_sources", lambda url: [_plex_movies_source()])
    monkeypatch.setattr(channel_engine, "api", _paged_api(items, []))
    movie_map, _ = channel_engine.build_library_index("http://t")
    assert len(movie_map) == 250


def test_a_failed_page_counts_as_a_failed_library(monkeypatch):
    """Every library failing a page → the existing 'refuse an empty index' error, not 100 items."""
    items = [_movie(i) for i in range(2500)]
    monkeypatch.setattr(channel_engine, "get_library_sources", lambda url: [_plex_movies_source()])
    monkeypatch.setattr(channel_engine, "api", _paged_api(items, [], fail_offset=1100))
    try:
        channel_engine.build_library_index("http://t")
    except channel_engine.ChannelEngineError as e:
        assert "Could not read any library" in str(e)
    else:
        raise AssertionError("a half-read library must not build an index")


def test_a_paged_jellyfin_library_reads_in_full(monkeypatch):
    """A Jellyfin source (beta) pages the same way; a Jellyfin-only read gets every item
    and never touches the Plex source's libraries."""
    jf_movies = [_movie(i, server="jellyfin") for i in range(1250)]
    sources = [
        _plex_movies_source("pm"),
        {"name": "Jellyfin", "type": "jellyfin",
         "libraries": [{"id": "jm", "name": "Movies", "mediaType": "movies", "enabled": True}]},
    ]
    calls = []
    monkeypatch.setattr(channel_engine, "get_library_sources", lambda url: sources)
    monkeypatch.setattr(channel_engine, "api", _paged_libraries({"jm": jf_movies}, calls))
    movie_map, _, idx = channel_engine.build_library_index_with_ids("http://t", servers="jellyfin")
    assert len(movie_map) == 1250
    assert idx["by_id"]["movie"][("tmdb", "tm1249")]["ids"]["tunarr"] == "jellyfin-1249"   # last page
    assert all("/jm/programs" in c for c in calls)
    assert len(calls) == 3   # 100, then 1000, then 150


# ── export reads every page too ──────────────────────────────────────────────────

def test_export_cross_reference_reads_every_page(monkeypatch):
    movies = [_movie(i) for i in range(1500)]
    monkeypatch.setattr(export, "tunarr_get", lambda url, path, timeout=60: [_plex_movies_source()])
    monkeypatch.setattr(channel_engine, "api", _paged_libraries({"mv1": movies}, []))
    movie_titles, _ = export.build_tunarr_title_sets("http://t")
    assert len(movie_titles) == 1500 and "movie 1499" in movie_titles
