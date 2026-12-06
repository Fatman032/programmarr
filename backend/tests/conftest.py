"""Shared pytest fixtures for the backend smoke suite.

Points the pipeline router at a temp data dir seeded with a synthetic
library.csv, so the deterministic units (facets / compose / validate /
discover-prompt) can be exercised in isolation without a real Plex export.
"""

import csv
import sys
from pathlib import Path

import pytest

# The router imports `scheduler` (backend/) which imports `channel_engine` (repo
# root) — both must be importable the same way main.py wires them.
ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
for _p in (str(BACKEND), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

@pytest.fixture(autouse=True)
def _no_jellyfin_left_over():
    """The engine remembers the Jellyfin connection (set from config, like the Tunarr login).
    A test that loads a config with Jellyfin must not make later tests talk to that address."""
    import channel_engine
    channel_engine.set_jellyfin()
    yield
    channel_engine.set_jellyfin()


@pytest.fixture(autouse=True)
def _no_library_read_left_over():
    """Save and Apply reuses the channels page's recent library read; a read one test made must
    never be handed to the next."""
    from routers import channels_router
    channels_router._index_cache.clear()
    channels_router._rebuilding.clear()
    channels_router._rebuild_failed.clear()
    yield
    channels_router._index_cache.clear()
    channels_router._rebuilding.clear()
    channels_router._rebuild_failed.clear()


@pytest.fixture(autouse=True)
def _no_real_tunarr_ping(monkeypatch):
    """A stale library read is served only after a quick check that Tunarr answers. That check
    goes straight to the network, so tests say Tunarr is up unless they fake it themselves."""
    from routers import channels_router
    monkeypatch.setattr(channels_router, "_tunarr_reachable", lambda url: True)


# Exact header export.py writes (see export.py fieldnames). Multi-valued columns
# (Genres / Director / Actors / Country / Mood / Style) are pipe-separated.
CSV_FIELDS = ["Title", "Year", "Type", "Rating", "Genres",
              "Director", "Studio", "Actors", "Seasons", "Episodes",
              "Country", "Mood", "Style"]


def movie(title, year=2000, genres="", studio="", director="", actors="", rating="PG",
          country="", mood="", style=""):
    return {"Title": title, "Year": str(year), "Type": "Movie", "Rating": rating,
            "Genres": genres, "Director": director, "Studio": studio, "Actors": actors,
            "Country": country, "Mood": mood, "Style": style}


def show(title, genres="", seasons=1, episodes=10, studio=""):
    return {"Title": title, "Type": "TV", "Genres": genres,
            "Studio": studio, "Seasons": str(seasons), "Episodes": str(episodes)}


@pytest.fixture
def pr(tmp_path, monkeypatch):
    """The pipeline_router module with DATA_DIR redirected to a temp dir."""
    from routers import pipeline_router as module
    monkeypatch.setattr(module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(module, "SCRIPTS_DIR", ROOT)
    monkeypatch.setattr(module, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setenv("PROGRAMMARR_DATA", str(tmp_path))
    module._test_data_dir = tmp_path  # convenience handle for assertions
    return module


@pytest.fixture
def seed(pr):
    """Write a synthetic library.csv into the router's temp DATA_DIR."""
    def _seed(rows):
        path = pr._test_data_dir / "library.csv"
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in CSV_FIELDS})
        return path
    return _seed


class FakeMovieShows:
    """Tunarr's custom shows, in memory (see the `movie_shows` fixture).

    .shows      id -> {"id", "name", "programs"}
    .calls      every (method, path, body) sent through channel_engine.custom_show_api
    .slots      channel id -> the slots GET /api/channels/{id}/schedule returns
    .refuse     set of methods ("POST", "PUT", "DELETE") Tunarr refuses
    """

    def __init__(self):
        self.shows, self.calls, self.slots, self.refuse = {}, [], {}, set()
        self._next = 0

    def add(self, name, channel_id=None, **extra):
        """A show already in Tunarr; with channel_id, that channel's schedule plays it."""
        self._next += 1
        show = {"id": f"cs-{self._next}", "name": name, "programs": [], **extra}
        self.shows[show["id"]] = show
        if channel_id:
            self.slots.setdefault(channel_id, []).append(
                {"type": "custom-show", "customShowId": show["id"], "customShow": dict(show),
                 "isMissing": False})
        return show["id"]

    def api(self, url, method, path, body=None, timeout=120):
        self.calls.append((method, path, body))
        if method in self.refuse:
            return None, f"HTTP 400: refused {method}"
        if method == "POST" and path == "/api/custom-shows":
            self._next += 1
            show = {"id": f"cs-{self._next}", "name": body["name"], "programs": body["programs"]}
            self.shows[show["id"]] = show
            return dict(show), None
        show_id = path.rsplit("/", 1)[1]
        if show_id not in self.shows:
            return None, "HTTP 404"
        if method == "PUT":
            if "programs" in body:
                self.shows[show_id]["programs"] = body["programs"]
            if body.get("name"):
                self.shows[show_id]["name"] = body["name"]
            return dict(self.shows[show_id]), None
        if method == "DELETE":
            del self.shows[show_id]
            return {"id": show_id}, None
        raise AssertionError(f"unexpected custom-show call: {method} {path}")


@pytest.fixture
def movie_shows(monkeypatch):
    """Stand in for Tunarr's custom shows, where movie channels keep their movies: the
    custom-show requests and the channel schedule reads. Everything else still goes
    through the test's own fake channel_engine.api."""
    import channel_engine
    rec = FakeMovieShows()
    monkeypatch.setattr(channel_engine, "custom_show_api", rec.api)
    monkeypatch.setattr(channel_engine, "read_channel_schedule",
                        lambda url, cid: [dict(s) for s in rec.slots.get(cid, [])])
    return rec
