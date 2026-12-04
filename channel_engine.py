#!/usr/bin/env python3
"""
channel_engine.py — Shared Tunarr channel resolution engine.

Pure, importable building blocks shared by create.py (CLI deploy), the live-channel
scheduler, and the recipe-preview endpoint. Every function is parameterized by
tunarr_url / plex_url / token — nothing here reads config.json or touches argv, so
it is safe to import into the FastAPI process. CLI-only concerns (config loading,
delete/create, argparse) stay in create.py.

No dependencies beyond the Python standard library.
"""

import base64
import contextlib
import pathlib
import threading
import json
import os
import time
import re
import uuid
import urllib.error
import urllib.request

import jellyfin_api


class ChannelEngineError(Exception):
    """Raised for unrecoverable engine conditions (e.g. no Plex source in Tunarr).

    Engine code must never call sys.exit() — it can run inside the long-lived
    FastAPI process. Callers (create.py main()) translate this into an exit.
    """


class TunarrNoAnswer(ChannelEngineError):
    """Tunarr didn't answer a change (timeout, connection error): it may have made it."""


SHUFFLE_MAP = {
    "ordered": "ordered",
    "shuffle": "shuffle",
    "block":   "block",
}


# ── HTTP helpers ───────────────────────────────────────────────────────────────

_SECRET_PARAM = re.compile(r"(api_key|X-Plex-Token|X-Emby-Token)=[^&\s'\"]+", re.IGNORECASE)


def redact_secrets(text):
    """Hide secrets carried in a query string (Plex token, API keys) before a URL or
    an error message that quotes one reaches a log line or a client."""
    return _SECRET_PARAM.sub(lambda m: m.group(1) + "=***", str(text))


def plex_get(base_url, token, path, timeout=60):
    sep = "&" if "?" in path else "?"
    url = base_url + path + sep + f"X-Plex-Token={token}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"  ! Plex HTTP {e.code} [{path[:60]}]")
        return None
    except Exception as e:
        print(f"  ! Plex error [{path[:60]}]: {redact_secrets(e)}")
        return None


# ── Tunarr auth ────────────────────────────────────────────────────────────────
# Tunarr gained optional HTTP basic auth on its API (tunarr #1865). Threading a
# credential parameter through every engine function that takes tunarr_url would
# touch ~20 signatures, so it lives here as module state instead — still no
# config.json read inside the engine (callers pass the values in).
# ponytail: one Tunarr per process. If Programmarr ever drives two at once, this
# becomes a per-url dict.
_TUNARR_AUTH = None


def tunarr_basic_auth(username="", password=""):
    """The Authorization value for these Tunarr credentials, or None when both are blank.
    Pure: touches no module state, so a connection test can build its own header."""
    if username or password:
        return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()
    return None


def set_tunarr_auth(username="", password=""):
    """Set (or clear, with blanks) the basic-auth credential for Tunarr calls.

    Shared by the whole process, so only ever set it to the SAVED credentials. A
    connection test builds its own header with tunarr_basic_auth instead."""
    global _TUNARR_AUTH
    _TUNARR_AUTH = tunarr_basic_auth(username, password)


def set_tunarr_auth_from_config(cfg):
    """Convenience for callers that already hold a loaded config dict. Also remembers the
    Jellyfin connection (beta), which channel building needs for Jellyfin collections."""
    set_tunarr_auth(cfg.get("tunarr_username", ""), cfg.get("tunarr_password", ""))
    set_jellyfin(cfg.get("jellyfin_url", ""), cfg.get("jellyfin_api_key", ""))


# The Jellyfin server (BETA) a {"collection": ..} entry may come from. Module state for the
# same reason as the Tunarr credential above.
_JELLYFIN = None


def set_jellyfin(url="", api_key=""):
    """Set (or clear, with blanks) the Jellyfin connection used for Jellyfin collections."""
    global _JELLYFIN
    _JELLYFIN = (url.rstrip("/"), api_key) if url and api_key else None


def tunarr_headers(extra=None):
    """Standard headers for any Tunarr request, including auth when configured.

    Every module that talks to Tunarr (engine, export, icons, status routes)
    goes through this so enabling auth can't half-work.
    """
    headers = {"Accept": "application/json", "User-Agent": "Programmarr"}
    if _TUNARR_AUTH:
        headers["Authorization"] = _TUNARR_AUTH
    if extra:
        headers.update(extra)
    return headers


def api(tunarr_url, method, path, body=None, timeout=60):
    return api_status(tunarr_url, method, path, body, timeout)[0]


def api_status(tunarr_url, method, path, body=None, timeout=60):
    """api(), plus how it ended: (reply, HTTP status) when Tunarr answered — reply is None
    for an error status — or (None, None) when it didn't answer (timeout, connection
    error), so the request may or may not have taken effect."""
    url = tunarr_url + path
    data = json.dumps(body).encode() if body is not None else None
    headers = tunarr_headers()
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return (json.loads(raw) if raw.strip() else {}), getattr(r, "status", 200)
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        print(f"  ! HTTP {e.code} [{method} {path}]: {raw[:200]}")
        return None, e.code
    except Exception as e:
        print(f"  ! Error [{method} {path}]: {e}")
        return None, None


def get_library_programs(tunarr_url, lib_id, timeout=120):
    """All programs in a Tunarr library. Handles both response shapes: a bare list
    (Tunarr before 2026.11) and the paged {total, result} wrapper (Tunarr #2423).
    Returns None on any failure — never a partial library, which would deploy
    half-empty channels — so callers keep their failed-library handling."""
    path = f"/api/media-libraries/{lib_id}/programs"
    first = api(tunarr_url, "GET", path, timeout=timeout)
    if first is None or isinstance(first, list):
        return first
    programs = list(first.get("result") or [])
    total = first.get("total", len(programs))
    while len(programs) < total:
        page = api(tunarr_url, "GET", f"{path}?offset={len(programs)}&limit=1000", timeout=timeout)
        if page is None:
            return None
        batch = page.get("result") or []
        if not batch:
            break
        programs.extend(batch)
    return programs

# ── Library indexing ───────────────────────────────────────────────────────────

def get_transcode_config(tunarr_url):
    configs = api(tunarr_url, "GET", "/api/transcode_configs") or []
    if not configs:
        return None
    # ponytail: index 0 unless config.json names one. Tunarr 1.3+ users commonly
    # have several (a 4K profile, a hardware profile) and silently picking the
    # wrong one produces channels their box can't play — so at minimum, say which.
    chosen = configs[0]
    if len(configs) > 1:
        print(f"  Note: {len(configs)} transcode configs in Tunarr; using "
              f"'{chosen.get('name', chosen.get('id'))}'")
    return chosen["id"]


def get_plex_source(tunarr_url):
    sources = api(tunarr_url, "GET", "/api/media-sources") or []
    return next((s for s in sources if s.get("type") == "plex"), None)


def get_plex_sources(tunarr_url):
    sources = api(tunarr_url, "GET", "/api/media-sources") or []
    return [s for s in sources if s.get("type") == "plex"]


# The Tunarr media sources whose libraries Programmarr can read. Tunarr describes a movie or
# show the same way whichever server it came from (outside ids + the server's own id), so
# channel building works on any of them. Jellyfin support is BETA.
# The exported library file. It was called plex_library.csv before Jellyfin, so an install that
# hasn't run Export since still has the old name — read that until the next Export writes the new
# one. (The old file is left alone, so going back to an older version still finds it.)
LIBRARY_CSV = "library.csv"
OLD_LIBRARY_CSV = "plex_library.csv"


def library_csv(data_dir):
    """The exported library file in `data_dir`: library.csv, or an older install's plex_library.csv."""
    new, old = pathlib.Path(data_dir) / LIBRARY_CSV, pathlib.Path(data_dir) / OLD_LIBRARY_CSV
    return old if old.exists() and not new.exists() else new


LIBRARY_SOURCE_TYPES = ("plex", "jellyfin")


def get_library_sources(tunarr_url):
    sources = api(tunarr_url, "GET", "/api/media-sources") or []
    return [s for s in sources if s.get("type") in LIBRARY_SOURCE_TYPES]


def get_tunarr_version(tunarr_url):
    """Tunarr's self-reported version string, or None if it won't say.

    Diagnostics only — never gate on this. See _endpoint_status for why.
    """
    v = api(tunarr_url, "GET", "/api/version")
    if isinstance(v, dict):
        return v.get("tunarr") or None
    return None


def _endpoint_status(tunarr_url, path, timeout=10):
    """HTTP status code for a bare GET, or None if the host didn't answer.

    Used only on error paths, to tell "this Tunarr does not HAVE this endpoint"
    (404) from "the call failed" — which api() flattens into the same None.
    """
    try:
        req = urllib.request.Request(tunarr_url + path, headers=tunarr_headers())
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return None


def _version_suffix(tunarr_url):
    v = get_tunarr_version(tunarr_url)
    return f" (Tunarr reports version {v}.)" if v else ""


def _no_plex_source_error(tunarr_url):
    """Build an honest error for a Tunarr with no Plex media source.

    Tunarr also supports emby/local sources, which Programmarr can't read (Plex and,
    in beta, Jellyfin are supported) — but telling them "No Plex source found" reads like
    a broken connection and sends them debugging the wrong thing. Name what was
    actually there.
    """
    sources = api(tunarr_url, "GET", "/api/media-sources")
    if sources is None:
        # Capability detection rather than a version gate: a missing endpoint is
        # the thing that actually breaks us, and it's directly observable —
        # guessing a minimum version number would be less accurate, not more.
        status = _endpoint_status(tunarr_url, "/api/media-sources")
        if status == 404:
            return ChannelEngineError(
                "This Tunarr does not have the /api/media-sources endpoint, which "
                "Programmarr needs to read your libraries. That endpoint arrived in "
                "Tunarr 1.x, so this server is most likely too old — please update "
                "Tunarr." + _version_suffix(tunarr_url)
            )
        if status in (401, 403):
            # We know exactly what's wrong here, so don't make them check three
            # things. Distinguish "you set no credentials" from "yours are wrong".
            if _TUNARR_AUTH:
                return ChannelEngineError(
                    f"Tunarr rejected the username and password ({status}). Check "
                    "tunarr_username / tunarr_password in Settings -> Connections."
                )
            return ChannelEngineError(
                f"This Tunarr requires a username and password ({status}), and none "
                "are configured. Set tunarr_username / tunarr_password in "
                "Settings -> Connections."
            )
        return ChannelEngineError(
            "Could not read media sources from Tunarr — check that tunarr_url is "
            "correct and Tunarr is reachable (and that Tunarr basic auth, if you "
            "enabled it, is configured in Programmarr's settings)."
            + _version_suffix(tunarr_url)
        )
    if not sources:
        return ChannelEngineError(
            "Tunarr has no media sources configured. Add your Plex (or Jellyfin) server in "
            "Tunarr first (Settings -> Media Sources), then run Programmarr."
        )
    found = sorted({s.get("type", "unknown") for s in sources})
    return ChannelEngineError(
        "Programmarr needs a Plex or Jellyfin (beta) source in Tunarr. "
        f"Found: {', '.join(found)}. Emby is not supported yet."
    )


# ── Library index ──────────────────────────────────────────────────────────────
#
# Two views of the same scan:
#   - movie_map / show_map: keyed by TITLE (what a person types). One entry per title,
#     so two things sharing a title collapse into one — fine for typing, useless for
#     telling The Office US from UK, or the two Aladdins, apart.
#   - id_index: keyed by each item's own unique numbers. Nothing collapses, because
#     no two different movies/shows share a number. This is what saved channels use.
#
# An item's numbers ("ids"), tried in this order and the same whichever server it came from:
#   1. TMDB, 2. IMDB    — outside databases: survive a rename, a re-add, and a move from
#                         one server to another
#   3. the server's own id — "plex" or "jellyfin", whichever server the item is on
#   4. Tunarr's own id
# and, as a last resort, the exact title + year if that names exactly one item. Items no
# outside database knows about (family videos) have only the last two numbers.

_SERVER_ID_TYPES = ("plex", "jellyfin")
_ID_PRIORITY = ("tmdb", "imdb") + _SERVER_ID_TYPES + ("tunarr",)


def _identifier_map(obj):
    """{'tmdb': '2316', 'plex': '110865', ...} from a Tunarr item's `identifiers` list.
    A Tunarr that doesn't send the list (older versions) just yields {}."""
    out = {}
    for ident in (obj or {}).get("identifiers") or []:
        kind, value = ident.get("type"), ident.get("id")
        if kind and value and kind not in out:
            out[kind] = str(value)
    return out


def _ids_for(obj, tunarr_id):
    ids = _identifier_map(obj)
    for server_type in _SERVER_ID_TYPES:
        if ids.get(server_type):
            # A server's ids are only unique within that server; two servers can reuse a number.
            ids[server_type] = f"{(obj or {}).get('mediaSourceId', '')}:{ids[server_type]}"
    if tunarr_id:
        ids["tunarr"] = str(tunarr_id)
    # Keep only the numbers we actually look things up by, so what gets saved into a
    # channel stays small.
    return {s: ids[s] for s in _ID_PRIORITY if s in ids}


def _movie_item(p):
    prog = p.get("program", {})
    return {"type": "Movie", "title": prog.get("title", ""), "programs": [p],
            "ids": _ids_for(prog, p.get("id") or prog.get("uuid")), "year": prog.get("year")}


def _show_item(show, show_id):
    return {"type": "TV", "title": show.get("title", ""), "showId": show_id, "programs": [],
            "ids": _ids_for(show, show_id), "year": show.get("year")}


def _best_copy(items):
    """Several library copies of the SAME thing (an HD and a 4K library, say): keep the
    one with the most playable programs, so a dead copy never shadows the real one."""
    return max(items, key=lambda it: _playable_count(it["programs"]))


def _build_id_index(movie_items, show_items):
    kinds = {"movie": movie_items, "show": show_items}
    by_id = {"movie": {}, "show": {}}
    for kind, items in kinds.items():
        for item in items:
            for source in _ID_PRIORITY:
                value = item["ids"].get(source)
                if value:
                    by_id[kind].setdefault((source, value), []).append(item)
        for key, items_for_key in by_id[kind].items():
            by_id[kind][key] = _best_copy(items_for_key)

    # A server's own answer about a collection carries a bare id (Plex's ratingKey, Jellyfin's
    # item id), with no idea which Tunarr media source it belongs to — so also index server ids
    # without that prefix.
    by_server_bare = {server: {"movie": {}, "show": {}} for server in _SERVER_ID_TYPES}
    for kind in by_id:
        for (source, value), item in by_id[kind].items():
            if source in by_server_bare:
                by_server_bare[source][kind].setdefault(value.split(":", 1)[-1], []).append(item)
    by_plex_rating = by_server_bare["plex"]
    by_title = {"movie": {}, "show": {}}
    for kind, items in kinds.items():
        for item in items:
            key = item["title"].lower().strip()
            if key:
                by_title[kind].setdefault(key, []).append(item)
    return {"by_id": by_id, "all": kinds, "by_plex_rating": by_plex_rating, "by_server_bare": by_server_bare,
            "by_title": by_title}


def find_by_server_id(server, kind, server_id, id_index):
    """The library item with this bare Plex / Jellyfin id, or None — also None when two
    different servers of that type both have that id (the caller falls back to title + year)."""
    bare = id_index.get("by_server_bare") or {"plex": id_index.get("by_plex_rating", {})}
    found = bare.get(server, {}).get(kind, {}).get(str(server_id), [])
    return found[0] if len(found) == 1 else None


def find_by_plex_id(kind, plex_id, id_index):
    """The library item with this bare Plex ratingKey, or None. Also None when two
    different Plex servers both have that number — better to say "don't know" than to
    pick one; the caller falls back to title + year."""
    found = id_index["by_plex_rating"].get(kind, {}).get(str(plex_id), [])
    return found[0] if len(found) == 1 else None


# ── Go easy on Tunarr ──────────────────────────────────────────────────────────────
# A library read asks Tunarr for EVERY program in each library (in one answer on older Tunarr,
# or page after page on 2026.11+), which Tunarr builds in memory. Several of those at once —
# saving a channel while the Channels page checks
# every channel and the auto-update runs, on a Tunarr holding both Plex and Jellyfin — ran
# Tunarr out of memory and it restarted. So only one library read runs at a time across the
# whole app (the web server and the deploy scripts it starts, via a lock file next to the data),
# and a read asks only for the servers it needs.

_READ_LOCK = threading.Lock()


@contextlib.contextmanager
def _one_library_read_at_a_time():
    with _READ_LOCK:
        handle = None
        try:
            import fcntl   # not on Windows (development) — there the in-process lock is enough
            path = pathlib.Path(os.environ.get("PROGRAMMARR_DATA", ".")) / ".library-read.lock"
            handle = open(path, "a")
            fcntl.flock(handle, fcntl.LOCK_EX)
        except (ImportError, OSError):
            handle = None
        try:
            yield
        finally:
            if handle is not None:
                handle.close()   # closing releases the lock


def _wanted_servers(servers):
    """None (every server) or a set of "plex" / "jellyfin" from a name or a list of names."""
    if not servers:
        return None
    names = {servers} if isinstance(servers, str) else set(servers)
    return {s for s in names if s in LIBRARY_SOURCE_TYPES} or None


def _scan_tunarr_library(tunarr_url, servers=None):
    """One pass over every enabled library Tunarr has from a Plex or Jellyfin (beta) source —
    movies, TV shows, and "Other Videos" (family videos and the like). Builds the raw structures that
    build_library_index (titles only, the original contract) and
    build_library_index_with_ids (titles + ids) each shape into their own return, so a
    library is fetched once whichever a caller uses.

    `servers` ("plex", "jellyfin", or a list): read only those sources' libraries — a channel only
    ever plays from its own server, never another's copies. If Tunarr has none of them, that's an
    error saying so (add that server to Tunarr), not a read of something else."""
    with _one_library_read_at_a_time():
        return _scan_tunarr_library_locked(tunarr_url, servers)


def _scan_tunarr_library_locked(tunarr_url, servers):
    plex_sources = get_library_sources(tunarr_url)
    if not plex_sources:
        raise _no_plex_source_error(tunarr_url)
    wanted = _wanted_servers(servers)
    if wanted:
        # (a source that doesn't say which server it is can't be ruled out, so it's kept)
        plex_sources = [s for s in plex_sources if s.get("type") in wanted or not s.get("type")]
        if not plex_sources:
            names = " or ".join(_SERVER_NAMES[s] for s in sorted(wanted))
            raise ChannelEngineError(
                f"Tunarr has no {names} library — add your {names} server to Tunarr as a media source. "
                f"These channels play only from {names}.")

    movie_map = {}
    movie_items = []      # every movie / other video, one entry each — never merged by title
    # title-key -> {title, by_lib: {lib_id: {showId, programs}}}
    # Collected across ALL Plex sources before picking the best copy per show.
    tv_candidates = {}
    shows_by_uuid = {}    # every distinct show by its own Tunarr id — never merged by title
    other_libs = []       # "Other Videos" libraries, read after the real movie libraries
    # api() reports every failure as None, and treating that as "no programs"
    # turns an outage into a silent empty index — which downstream looks like a
    # library with no content and would deploy channels with nothing on them.
    failed_libs = []
    attempted_libs = 0

    def _fetch(lib, source_name):
        nonlocal attempted_libs
        programs = get_library_programs(tunarr_url, lib["id"])
        if programs is None:
            failed_libs.append(f"{source_name}/{lib.get('name', lib['id'])}")
            return None
        attempted_libs += 1
        return programs

    def _index_movies(programs, server):
        for p in programs:
            title = p.get("program", {}).get("title", "")
            if title:
                key = title.lower().strip()
                if key not in movie_map:
                    movie_map[key] = p
            item = _movie_item(p)
            item["server"] = server   # the server this copy plays from
            movie_items.append(item)

    for source in plex_sources:
        source_name = source.get("name", "Plex")
        server = source.get("type")   # "plex" / "jellyfin"
        libs = source.get("libraries", [])
        # A Plex server can expose MULTIPLE movie or shows libraries (e.g. 'TV Shows' AND
        # 'Cartoons'). Index every enabled one of each kind across all sources — picking only
        # the first source/library silently drops whole libraries.
        movie_libs = [l for l in libs if l.get("mediaType") in ("movie", "movies") and l.get("enabled")]
        tv_libs    = [l for l in libs if l.get("mediaType") == "shows"              and l.get("enabled")]
        other_libs += [(source_name, server, l) for l in libs
                       if l.get("mediaType") == "other_videos" and l.get("enabled")]

        if movie_libs:
            print(f"  Indexing movies ({source_name})...")
            for lib in movie_libs:
                programs = _fetch(lib, source_name)
                if programs is not None:
                    _index_movies(programs, server)

        if tv_libs:
            print(f"  Indexing TV shows ({source_name})...")
            for lib in tv_libs:
                programs = _fetch(lib, source_name)
                if programs is None:
                    continue
                for p in programs:
                    prog = p.get("program", {})
                    show = prog.get("show", {})
                    show_id = show.get("uuid") or prog.get("showId")
                    title = show.get("title", "")
                    if not show_id or not title:
                        continue
                    key = title.lower().strip()
                    c = tv_candidates.setdefault(key, {"title": title, "by_lib": {}})
                    entry = c["by_lib"].setdefault(lib["id"], {"showId": show_id, "programs": [], "server": server})
                    entry["programs"].append(p)

                    item = shows_by_uuid.get(show_id)
                    if item is None:
                        item = shows_by_uuid[show_id] = _show_item(show, show_id)
                        item["server"] = server
                    item["programs"].append(p)

    # Family videos and the like: Tunarr files them as "other_videos", and a movie slot
    # schedules them like movies. Read after the real movie libraries so that, in the
    # by-title view (first one wins), a home video can never displace a same-named movie.
    for source_name, server, lib in other_libs:
        print(f"  Indexing other videos ({source_name}/{lib.get('name', lib['id'])})...")
        programs = _fetch(lib, source_name)
        if programs is not None:
            _index_movies(programs, server)

    return movie_map, movie_items, tv_candidates, list(shows_by_uuid.values()), failed_libs, attempted_libs


def _check_failed_libs(failed_libs, attempted_libs):
    if failed_libs and attempted_libs == 0:
        raise ChannelEngineError(
            "Could not read any library from Tunarr (" + ", ".join(failed_libs) + "). "
            "Tunarr answered, but every library request failed — check that Tunarr is "
            "healthy and finished scanning. Refusing to continue with an empty index."
        )
    if failed_libs:
        print(f"  ! WARNING: {len(failed_libs)} librar"
              f"{'y' if len(failed_libs) == 1 else 'ies'} could not be read and "
              f"{'is' if len(failed_libs) == 1 else 'are'} missing from this index: "
              + ", ".join(failed_libs))
        print("  ! Channels built now may be missing content from those libraries.")


def _collapse_show_map(tv_candidates):
    """For each show TITLE pick the single copy (across all sources/libraries) with the
    most PLAYABLE episodes, so a dead duplicate never shadows the real one or inflates
    the live-channel diff into churn. Two different shows sharing a title collapse into
    one here — use the id index (build_library_index_with_ids) when that matters."""
    show_map = {}
    def _playable(entry):
        return sum(1 for p in entry["programs"] if p.get("program", {}).get("state") != "missing")
    for key, c in tv_candidates.items():
        best = max(c["by_lib"].values(), key=_playable)
        show_map[key] = {"title": c["title"], "showId": best["showId"], "programs": best["programs"]}
    return show_map


def build_library_index(tunarr_url, servers=None):
    movie_map, _movie_items, tv_candidates, _show_items, failed_libs, attempted_libs = \
        _scan_tunarr_library(tunarr_url, servers)
    _check_failed_libs(failed_libs, attempted_libs)
    print(f"  Indexed {len(movie_map)} movies")
    show_map = _collapse_show_map(tv_candidates)
    print(f"  Indexed {len(show_map)} TV shows")
    return movie_map, show_map


def build_library_index_with_ids(tunarr_url, servers=None):
    """Like build_library_index, plus the id index (see the note above) built from the
    same scan. Returns (movie_map, show_map, id_index). `servers`: only those servers' libraries."""
    movie_map, movie_items, tv_candidates, show_items, failed_libs, attempted_libs = \
        _scan_tunarr_library(tunarr_url, servers)
    _check_failed_libs(failed_libs, attempted_libs)
    print(f"  Indexed {len(movie_map)} movies")
    show_map = _collapse_show_map(tv_candidates)
    print(f"  Indexed {len(show_map)} TV shows")
    id_index = _build_id_index(movie_items, show_items)
    id_index["_scan"] = (movie_items, tv_candidates, show_items)   # for library_for_server
    return movie_map, show_map, id_index


# ── One server per channel ─────────────────────────────────────────────────────────
# A Tunarr can hold the same movie twice — once from Plex, once from Jellyfin (beta). Each
# channel is tagged with the ONE server its content plays from ("server": "plex" / "jellyfin"),
# and only that server's copies are used for it, so a channel never mixes the two.

SERVERS = ("plex", "jellyfin")


def default_server(has_plex, has_jellyfin):
    """The server an untagged channel belongs to: Plex if it's set up (every version before
    Jellyfin support could only use Plex), else Jellyfin."""
    return "jellyfin" if has_jellyfin and not has_plex else "plex"


def tag_channels(channels, server):
    """Tag every channel that has no valid "server" yet with `server`. Returns how many changed."""
    changed = 0
    for ch in channels or []:
        if isinstance(ch, dict) and ch.get("server") not in SERVERS:
            ch["server"] = server
            changed += 1
    return changed


def channel_servers(channels, plex_url=None, token=None):
    """The set of servers these channels play from — what a library read for them needs."""
    return {channel_server(ch, plex_url, token) for ch in channels or []}


def channel_server(ch, plex_url=None, token=None):
    """The server a channel's content plays from: its tag, else the default for what's set up."""
    if isinstance(ch, dict) and ch.get("server") in SERVERS:
        return ch["server"]
    return default_server(bool(plex_url and token), _JELLYFIN is not None)


def library_for_server(movie_map, show_map, id_index, server):
    """(movie_map, show_map, id_index) limited to the copies Tunarr plays from `server`.
    Unchanged when every copy is that server's (the usual case) or the index doesn't know where
    its copies come from; EMPTY when Tunarr has none of that server's copies — a channel never
    borrows another server's."""
    scan = (id_index or {}).get("_scan")
    if not server or not scan:
        return movie_map, show_map, id_index
    cached = id_index.setdefault("_by_server", {})
    if server in cached:
        return cached[server]
    movie_items, tv_candidates, show_items = scan
    present = {it.get("server") for it in movie_items + show_items}
    if present <= {server} or None in present:
        # Nothing to narrow, or copies whose server isn't known (never cached: callers pass their own maps)
        return movie_map, show_map, id_index
    m_items = [it for it in movie_items if it.get("server") == server]
    s_items = [it for it in show_items if it.get("server") == server]
    m_map = {}
    for it in m_items:
        key = it["title"].lower().strip()
        if key and key not in m_map:
            m_map[key] = it["programs"][0]
    tvc = {}
    for key, c in tv_candidates.items():
        by_lib = {lid: e for lid, e in c["by_lib"].items() if e.get("server") == server}
        if by_lib:
            tvc[key] = {"title": c["title"], "by_lib": by_lib}
    idx = _build_id_index(m_items, s_items)
    idx["_scan"] = (m_items, tvc, s_items)
    cached[server] = (m_map, _collapse_show_map(tvc), idx)
    return cached[server]


def find_by_title(title, id_index, kind=None):
    """Every distinct movie/show whose title is exactly `title` (case-insensitive) —
    for the Add box, which has to ask "which one?" when there is more than one.

    Two library copies of the same thing (an HD and a 4K library) count as one; the
    playable copy is returned. Movies first, then shows, oldest first."""
    want = (title or "").lower().strip()
    if not want:
        return []
    found = []
    for k in ((kind,) if kind else ("movie", "show")):
        groups = {}
        by_title = id_index.get("by_title")
        pool = (by_title[k].get(want, []) if by_title is not None
                else [it for it in id_index["all"].get(k, []) if it["title"].lower().strip() == want])
        for item in pool:
            identity = item["ids"].get("tmdb") or item["ids"].get("tunarr") or id(item)
            groups.setdefault(identity, []).append(item)
        picked = [_best_copy(items) for items in groups.values()]
        found += sorted(picked, key=lambda it: (it.get("year") or 0, it["title"]))
    return found


def entry_for_item(item):
    """The channel entry that pins exactly this item: the developer's own typed ref plus
    the item's year and numbers."""
    kind = "movie" if item["type"] == "Movie" else "show"
    entry = {kind: item["title"], "ids": item["ids"]}
    if item.get("year"):
        entry["year"] = item["year"]
    return entry


def _find_ambiguity(title, kind, movie_map, show_map, id_index):
    """If `title` (optionally limited to a movie/show) names more than one thing in the
    library, describe the choice: the options — each with its ready-to-save pinned entry —
    and which one the channel plays right now (title lookups keep only one)."""
    options = find_by_title(title, id_index, kind)
    if len(options) < 2:
        return None
    playing = resolve_title(title, movie_map, show_map, kind=kind)
    current = None
    if playing:
        playing_id = playing["showId"] if playing["type"] == "TV" else playing["programs"][0].get("id")
        current = next((i for i, o in enumerate(options) if o["ids"].get("tunarr") == str(playing_id)), None)
    return {
        "label": title, "kind": kind, "current": current,
        "options": [{"kind": "movie" if o["type"] == "Movie" else "show", "title": o["title"],
                     "year": o.get("year"), "entry": entry_for_item(o)} for o in options],
    }


def apply_healed(content, healed):
    """A channel's content with each entry that resolve_content re-found through a backup
    number (report["healed"]) refreshed to the item's current numbers, year and title —
    so the next resolve matches on the first number again instead of healing every time.
    An entry that is no longer exactly what was resolved (the person edited the channel in
    between) is left alone."""
    by_entry = {json.dumps(h["entry"], sort_keys=True): h for h in healed}
    out = []
    for entry in content:
        h = by_entry.get(json.dumps(entry, sort_keys=True)) if isinstance(entry, dict) else None
        if h is None:
            out.append(entry)
            continue
        new = dict(entry)
        new[h["kind"]] = h["title"]
        new["ids"] = h["ids"]
        if h.get("year"):
            new["year"] = h["year"]
        out.append(new)
    return out


def resolve_by_ids(kind, ids, title, year, id_index):
    """Find the exact movie/show a saved channel entry means — without guessing.

    `kind` is "movie" or "show"; `ids` is the entry's saved numbers ({'tmdb': ..,
    'imdb': .., 'plex'|'jellyfin': .., 'tunarr': ..}). Numbers are tried in priority order
    (TMDB, IMDB, the server's own id, Tunarr).
    If the first one stopped matching (a re-match changed it) but a spare still finds
    the item, that's a heal: the caller gets the item's current numbers to re-save.
    As a last resort the saved title + year may name exactly one item of that kind.

    Returns (item, status, current_ids):
      "ok"        the first saved number matched
      "healed"    a spare number, or title + year, matched — re-save current_ids
      "ambiguous" title + year fit more than one different item — ask the person
      "missing"   nothing matched
    """
    by_id = id_index["by_id"].get(kind, {})
    tried = [s for s in _ID_PRIORITY if ids.get(s)]
    for n, source in enumerate(tried):
        item = by_id.get((source, str(ids[source])))
        if item is not None:
            return item, ("ok" if n == 0 else "healed"), item["ids"]

    if title:
        want = title.lower().strip()
        hits = [it for it in id_index["all"].get(kind, [])
                if it["title"].lower().strip() == want and (year is None or it.get("year") == year)]
        # Two library copies of the same movie share a TMDB number: still one item.
        identities = {it["ids"].get("tmdb") or it["ids"].get("tunarr") or id(it) for it in hits}
        if len(identities) == 1:
            best = _best_copy(hits)
            return best, "healed", best["ids"]
        if len(identities) > 1:
            return None, "ambiguous", None
    return None, "missing", None


# ── Title resolution ───────────────────────────────────────────────────────────

def _playable_count(programs):
    return sum(1 for p in programs if p.get("program", {}).get("state") != "missing")


def resolve_title(title, movie_map, show_map, kind=None):
    key = title.lower().strip()
    movie = movie_map.get(key) if kind != "show" else None
    show = show_map.get(key) if kind != "movie" else None
    # Same exact title for a movie AND a series (e.g. the 2017 "Baywatch" film vs the
    # 1989 series). A plain title can't disambiguate, so prefer whichever has more
    # PLAYABLE programs — the same tie-break build_library_index uses for dupes. A real
    # series (many episodes) beats a lone movie; an all-missing series yields to it.
    # A typed ref ({"movie": t} / {"show": t}, passed as `kind`) skips the tie-break.
    if movie and show:
        if _playable_count(show["programs"]) >= _playable_count([movie]):
            movie = None
        else:
            show = None
    if movie is not None:
        return {"type": "Movie", "title": title, "programs": [movie]}
    if show is not None:
        return {"type": "TV", "title": show["title"], "showId": show["showId"], "programs": show["programs"]}
    return None


# ── Franchise matching (live recipes) ──────────────────────────────────────────

def _word_boundary_match(value, title):
    """True if `value` appears in `title` on word boundaries (case-insensitive).

    Word-boundary, not raw substring: "It" matches "It Follows" but NOT
    "Little Women". Multi-word values work too ("Bad Boys" matches "Bad Boys II").
    """
    if not value:
        return False
    return re.search(r"\b" + re.escape(value) + r"\b", title, re.IGNORECASE) is not None


def match_titles(value, movie_map, show_map, order=None, exclude=None):
    """Franchise matcher for {"match": "title_contains"} content refs.

    Scans the Tunarr library for titles containing `value` on word boundaries and
    returns (resolved_items, preview). `resolved_items` are ready for build_schedule;
    `preview` is a [{title, year}] list (same order) for the author-time confirm UI.

    order="release_date" sorts movies by releaseDate ascending (unknown dates last);
    any other value sorts alphabetically. `exclude` is a case-insensitive list of
    titles to drop (the per-recipe false-positive escape hatch).
    """
    exclude_set = {e.lower().strip() for e in (exclude or [])}
    matched = []  # (sort_release_ms, year, title, item)

    for key, p in movie_map.items():
        if key in exclude_set:
            continue
        prog = p.get("program", {})
        title = prog.get("title", "")
        if _word_boundary_match(value, title):
            release_ms = prog.get("releaseDate")
            matched.append((
                release_ms if release_ms is not None else float("inf"),
                prog.get("year"),
                title,
                {"type": "Movie", "title": title, "programs": [p]},
            ))

    for key, s in show_map.items():
        if key in exclude_set:
            continue
        title = s["title"]
        if _word_boundary_match(value, title):
            first_prog = s["programs"][0].get("program", {}) if s.get("programs") else {}
            matched.append((
                float("inf"),  # shows have no single release date — sort to the end
                first_prog.get("year"),
                title,
                {"type": "TV", "title": title, "showId": s["showId"], "programs": s["programs"]},
            ))

    if order == "release_date":
        matched.sort(key=lambda t: (t[0], t[2].lower()))
    else:
        matched.sort(key=lambda t: t[2].lower())

    resolved = [t[3] for t in matched]
    preview = [{"title": t[2], "year": t[1]} for t in matched]
    return resolved, preview


def _norm_franchise_name(name):
    return " ".join((name or "").lower().split())


def load_franchise_index(data_dir):
    """Franchise membership from the Planner's caches, keyed by normalized name.

    {norm_name: {"name": display_name, "titles": [member title, ...]}}
    Sources: data_dir/wikidata_cache.json (series/franchise members, spans movies
    and TV) and data_dir/tmdb_enrichment.json (belongs_to_collection groups).
    TMDB wins name collisions (its collection data is more precise — same rule as
    the Planner's _merge_franchises). Best-effort: a missing/corrupt cache simply
    contributes nothing; worst case is {}.
    """
    index = {}

    try:
        with open(os.path.join(str(data_dir), "wikidata_cache.json"), encoding="utf-8") as f:
            for fr in (json.load(f).get("franchises") or []):
                name = (fr.get("name") or "").strip()
                titles = [m.get("title") for m in fr.get("members") or [] if m.get("title")]
                if name and titles:
                    index[_norm_franchise_name(name)] = {"name": name, "titles": titles}
    except (OSError, ValueError):
        pass

    try:
        with open(os.path.join(str(data_dir), "tmdb_enrichment.json"), encoding="utf-8") as f:
            enrichment = json.load(f).get("enrichment") or {}
        buckets = {}
        for title, rec in enrichment.items():
            coll = rec.get("collection") or {}
            coll_id, coll_name = coll.get("id"), (coll.get("name") or "").strip()
            if coll_id and coll_name:
                buckets.setdefault(coll_id, {"name": coll_name, "titles": []})["titles"].append(title)
        for b in buckets.values():
            index[_norm_franchise_name(b["name"])] = b  # TMDB overwrites → wins
    except (OSError, ValueError):
        pass

    return index


def match_franchise(name, franchise_index, movie_map, show_map, order=None, exclude=None):
    """Resolver for {"match": "franchise"} content refs.

    Identity-based: members come from the cached TMDB/Wikidata franchise data
    (load_franchise_index), NOT from name matching — so a franchise channel works
    even when members share no words with the franchise name (MCU → "Iron Man").
    Returns (resolved_items, preview) exactly like match_titles. Unknown
    franchise or missing index → ([], []) — callers treat that as "matched
    nothing" and refuse to wipe live channels downstream.
    """
    entry = (franchise_index or {}).get(_norm_franchise_name(name))
    if not entry:
        return [], []

    exclude_set = {e.lower().strip() for e in (exclude or [])}
    matched = []  # (sort_release_ms, year, title, item) — same shape as match_titles

    for member_title in entry["titles"]:
        key = (member_title or "").lower().strip()
        if not key or key in exclude_set:
            continue
        p = movie_map.get(key)
        if p is not None:
            prog = p.get("program", {})
            release_ms = prog.get("releaseDate")
            title = prog.get("title", member_title)
            matched.append((
                release_ms if release_ms is not None else float("inf"),
                prog.get("year"), title,
                {"type": "Movie", "title": title, "programs": [p]},
            ))
            continue
        s = show_map.get(key)
        if s is not None:
            first_prog = s["programs"][0].get("program", {}) if s.get("programs") else {}
            matched.append((
                float("inf"),  # shows have no single release date — sort to the end
                first_prog.get("year"), s["title"],
                {"type": "TV", "title": s["title"], "showId": s["showId"], "programs": s["programs"]},
            ))

    if order == "release_date":
        matched.sort(key=lambda t: (t[0], t[2].lower()))
    else:
        matched.sort(key=lambda t: t[2].lower())

    return [t[3] for t in matched], [{"title": t[2], "year": t[1]} for t in matched]


# ── Plex collection resolution ─────────────────────────────────────────────────

def get_plex_sections(plex_url, token):
    data = plex_get(plex_url, token, "/library/sections")
    if not data:
        return []
    return data["MediaContainer"].get("Directory", [])


_PLEX_KIND = {"movie": "movie", "show": "show"}


class _Resolved(dict):
    """An item resolve_content has already matched (a saved entry that carries ids),
    waiting in the ordered list so it keeps its place among the other entries."""


def resolve_collection_members(plex_url, token, name, sections, cache):
    """The members of a named Plex collection (cached), as dicts:
    {"title", "kind" ("movie" / "show" / None for anything else), "plex_id", "year"}.

    Plex already says what each member IS and gives its own id in this same answer —
    a title alone loses both, and then a movie and a same-named show can't be told apart.
    """
    key = name.lower().strip()
    if key in cache:
        return cache[key]

    members = []
    for section in sections:
        section_key = section.get("key")
        data = plex_get(plex_url, token, f"/library/sections/{section_key}/collections")
        if not data:
            continue
        collections = data["MediaContainer"].get("Metadata", [])
        match = next((c for c in collections if c.get("title", "").lower().strip() == key), None)
        if match:
            rating_key = match["ratingKey"]
            # Some Plex collection types (e.g. Kometa smart collections) return
            # size=0 from /library/metadata/{id}/children but work correctly via
            # /library/collections/{id}/children — try collections endpoint first.
            for children_path in (
                f"/library/collections/{rating_key}/children?includeGuids=1",
                f"/library/metadata/{rating_key}/children?includeGuids=1",
            ):
                items_data = plex_get(plex_url, token, children_path)
                if items_data:
                    items = items_data["MediaContainer"].get("Metadata", [])
                    members = [
                        {"title": item["title"],
                         "kind": _PLEX_KIND.get(item.get("type")),
                         "plex_id": str(item["ratingKey"]) if item.get("ratingKey") is not None else None,
                         "year": item.get("year"),
                         "ids": _plex_guid_ids(item)}
                        for item in items if item.get("title")
                    ]
                    if members:
                        break
            break

    cache[key] = members
    return members


def _plex_guid_ids(item):
    """{"tmdb", "imdb"} from a Plex item's Guid list ("tmdb://278", "imdb://tt0111161")."""
    ids = {}
    for g in item.get("Guid") or []:
        scheme, _, value = str(g.get("id") or "").partition("://")
        if scheme in ("tmdb", "imdb") and value and scheme not in ids:
            ids[scheme] = value
    return ids


def resolve_jellyfin_collection_members(name, cache):
    """The members of a named Jellyfin collection (BETA, cached), as the same dicts a Plex
    collection gives, with "ids": {"tmdb", "imdb", "jellyfin"}. [] when there's no such
    collection, or Jellyfin isn't set up or couldn't be read."""
    if _JELLYFIN is None:
        return []
    key = ("jellyfin-collection", name.lower().strip())
    if key in cache:
        return cache[key]
    url, api_key = _JELLYFIN
    if ("jellyfin-collections",) not in cache:
        cache[("jellyfin-collections",)] = jellyfin_api.collections(url, api_key) or []
    match = next((c for c in cache[("jellyfin-collections",)] if c["name"].lower() == key[1]), None)
    members = (jellyfin_api.collection_members(url, api_key, match["id"]) or []) if match else []
    cache[key] = members
    return members


def resolve_collection(plex_url, token, name, sections, cache):
    """Return a list of titles from a named Plex collection (cached)."""
    return [m["title"] for m in resolve_collection_members(plex_url, token, name, sections, cache)]


def _resolve_collection_member(member, movie_map, show_map, id_index):
    """Find the library item for one Plex collection member — by Plex's own id when we
    have the id index, never by a bare title that could also be a different thing.

    1. Plex's id (and whether it's a movie or a show) → the exact item.
    2. Tunarr hasn't caught up (Plex gave it a new id, say): the title + year, but only
       if that names exactly one item of that kind.
    Without the id index (older callers) it still uses the movie/show label, which is
    enough to stop a movie and a same-named show being mixed up."""
    kind = member.get("kind")
    if id_index is None or kind is None:
        return resolve_title(member["title"], movie_map, show_map, kind=kind)
    # The same order on every server: TMDB, IMDB, the server's own id, then title + year.
    ids = member.get("ids") or {}
    by_id = id_index["by_id"].get(kind, {})
    for source in ("tmdb", "imdb"):
        if ids.get(source) and (source, ids[source]) in by_id:
            return by_id[(source, ids[source])]
    if member.get("plex_id"):
        item = find_by_plex_id(kind, member["plex_id"], id_index)
        if item is not None:
            return item
    if ids.get("jellyfin"):
        item = find_by_server_id("jellyfin", kind, ids["jellyfin"], id_index)
        if item is not None:
            return item
    item, _status, _ids = resolve_by_ids(kind, {}, member["title"], member.get("year"), id_index)
    return item


# ── Live rules: genre / studio / director / actor / decade ──────────────────────────
# A channel entry like {"rule": "genre", "value": "Animation"} is asked of the media server
# (Plex, or Jellyfin — beta) again on every refresh, so the channel keeps finding new matches.
# Before this, picking a genre in the Planner froze the matches into a plain list of titles
# and forgot the rule.

RULE_KINDS = ("genre", "studio", "director", "actor", "decade")
RULE_LEAD_CAST = 3   # same cut as the Planner's export: only the top-billed actors count


def _rule_label(entry):
    prefix = "tv " if entry.get("kind") == "show" else ""
    return f"[{prefix}{entry.get('rule')}:{entry.get('value')}]"


def _plex_tags(item, key, keep_case=False):
    tags = [t["tag"].strip() for t in item.get(key, []) if isinstance(t, dict) and t.get("tag")]
    return tags if keep_case else [t.lower() for t in tags]


def _plex_listing(plex_url, token, kind, sections, cache):
    """Every movie (kind="movie") or show (kind="show") Plex has, kept light, fetched once
    per cycle (cached). None when Plex could not be read — callers must treat that as
    "don't know", never as "nothing matches"."""
    ck = ("plex-listing", kind)
    if ck in cache:
        return cache[ck]
    sections = sections or get_plex_sections(plex_url, token)
    plex_type, number = ("movie", 1) if kind == "movie" else ("show", 2)
    listing, ok = [], bool(sections)
    for section in sections:
        if section.get("type") != plex_type:
            continue
        data = plex_get(plex_url, token, f"/library/sections/{section.get('key')}/all?type={number}&includeGuids=1",
                        timeout=120)
        if not data:
            ok = False
            continue
        for it in data["MediaContainer"].get("Metadata", []):
            if not it.get("title"):
                continue
            raw = {
                "genre": _plex_tags(it, "Genre", keep_case=True),
                "director": _plex_tags(it, "Director", keep_case=True),
                "studio": [s.strip() for s in str(it.get("studio") or "").split("|") if s.strip()],
                "actor": [t["tag"].strip() for t in it.get("Role", [])[:RULE_LEAD_CAST]
                          if isinstance(t, dict) and t.get("tag")],
            }
            listing.append({
                "title": it["title"], "kind": kind, "year": it.get("year"),
                "plex_id": str(it["ratingKey"]) if it.get("ratingKey") is not None else None,
                "ids": _plex_guid_ids(it),
                "raw": raw,   # as Plex spells them: what a pick-list shows
                "genres": [v.lower() for v in raw["genre"]],
                "directors": [v.lower() for v in raw["director"]],
                "studios": [v.lower() for v in raw["studio"]],
                "actors": [v.lower() for v in raw["actor"]],
            })
    cache[ck] = listing if ok else None
    return cache[ck]


# Jellyfin answers a list of every movie in well under a second — but asking for each item's
# cast and crew (People) makes the same list take nearly a minute for ~1,600 movies. So People is
# only asked for when it's needed: an actor / director RULE asks Jellyfin for that one person's
# items (under a second); only the actor / director PICK-LIST reads everyone's cast.
_JF_LISTING_FIELDS = "Genres,Studios,ProviderIds"
_PEOPLE_RULES = ("actor", "director")
_JF_ROLES = {"actor": "Actor", "director": "Director"}


def _jf_libraries(cache):
    if ("jellyfin-libraries",) not in cache:
        url, api_key = _JELLYFIN
        cache[("jellyfin-libraries",)] = jellyfin_api.libraries(url, api_key)
    return cache[("jellyfin-libraries",)]


def _jf_listing_item(it, kind):
    """One Jellyfin movie / show in the shape _plex_listing gives (top-billed actors only)."""
    people = [p for p in it.get("People") or [] if isinstance(p, dict) and (p.get("Name") or "").strip()]
    raw = {
        "genre": [g.strip() for g in it.get("Genres") or [] if isinstance(g, str) and g.strip()],
        "director": [p["Name"].strip() for p in people if p.get("Type") == "Director"],
        "studio": [s["Name"].strip() for s in it.get("Studios") or []
                   if isinstance(s, dict) and (s.get("Name") or "").strip()],
        "actor": [p["Name"].strip() for p in people if p.get("Type") == "Actor"][:RULE_LEAD_CAST],
    }
    providers = {k.lower(): str(v) for k, v in (it.get("ProviderIds") or {}).items() if v}
    ids = {"tmdb": providers.get("tmdb"), "imdb": providers.get("imdb"), "jellyfin": it.get("Id")}
    return {
        "title": it["Name"], "kind": kind, "year": it.get("ProductionYear"), "plex_id": None,
        "ids": {k: v for k, v in ids.items() if v},
        "raw": raw,   # as Jellyfin spells them: what a pick-list shows
        "genres": [v.lower() for v in raw["genre"]],
        "directors": [v.lower() for v in raw["director"]],
        "studios": [v.lower() for v in raw["studio"]],
        "actors": [v.lower() for v in raw["actor"]],
    }


def _jellyfin_person_listing(kind, rule, value, cache):
    """The Jellyfin movies / shows one person is credited on for an actor / director rule (BETA),
    in listing shape — asked of Jellyfin directly, in well under a second. The rule's own match
    (top-billed actors only, any case) is applied afterwards as usual. None if unreadable."""
    ck = ("jellyfin-person", kind, rule, str(value).strip().lower())
    if ck in cache:
        return cache[ck]
    url, api_key = _JELLYFIN
    libs = _jf_libraries(cache)
    name = jellyfin_api.person_name(url, api_key, str(value).strip()) if libs is not None else None
    listing, ok = [], libs is not None and name is not None
    for lib in libs or [] if ok else []:
        if lib["type"] != kind:
            continue
        found = jellyfin_api.person_items(url, api_key, lib["id"], "Movie" if kind == "movie" else "Series",
                                          name, _JF_ROLES[rule], fields=_JF_LISTING_FIELDS + ",People")
        if found is None:
            ok = False
            continue
        listing += [_jf_listing_item(it, kind) for it in found if it.get("Name")]
    cache[ck] = listing if ok else None
    return cache[ck]


def _jellyfin_listing(kind, cache, people=False):
    """Every movie or show Jellyfin has (BETA), in the same shape as _plex_listing and with the
    same cut (top-billed actors only), fetched once per cycle (cached). Cast and crew are only
    read with `people` (a listing read with them serves the other rules too). None when Jellyfin
    isn't set up or could not be read — "don't know", never "nothing matches"."""
    full = ("jellyfin-listing", kind, True)
    if full in cache:
        return cache[full]
    ck = ("jellyfin-listing", kind, bool(people))
    if ck in cache:
        return cache[ck]
    if _JELLYFIN is None:
        return None
    url, api_key = _JELLYFIN
    libs = _jf_libraries(cache)
    listing, ok = [], libs is not None
    for lib in libs or []:
        if lib["type"] != kind:
            continue
        found = jellyfin_api.items(url, api_key, lib["id"], "Movie" if kind == "movie" else "Series",
                                   fields=_JF_LISTING_FIELDS + (",People" if people else ""))
        if found is None:
            ok = False
            continue
        listing += [_jf_listing_item(it, kind) for it in found if it.get("Name")]
    cache[ck] = listing if ok else None
    return cache[ck]


def rule_server(entry, plex_url, token):
    """Which server a rule asks: the one it names ("server": "plex" / "jellyfin"), else Plex when
    Plex is set up, else Jellyfin. None when that server isn't set up."""
    server = (entry or {}).get("server")
    has_plex = bool(plex_url and token)
    if server == "jellyfin" or (server != "plex" and not has_plex):
        return "jellyfin" if _JELLYFIN is not None else None
    return "plex" if has_plex else None


_SERVER_NAMES = {"plex": "Plex", "jellyfin": "Jellyfin"}


def _rule_listing(server, kind, plex_url, token, sections, cache, rule=None):
    if server == "plex":
        return _plex_listing(plex_url, token, kind, sections, cache)
    if server == "jellyfin":
        return _jellyfin_listing(kind, cache, people=rule in _PEOPLE_RULES)
    return None


def _rule_matches(rule, value, item):
    v = str(value).strip().lower()
    if rule == "genre":
        return v in item["genres"]
    if rule == "studio":
        return v in item["studios"]
    if rule == "director":
        return v in item["directors"]
    if rule == "actor":
        return v in item["actors"]
    if rule == "decade":  # "1980" or "1980s": any year in that decade
        digits = "".join(ch for ch in str(value) if ch.isdigit())[:4]
        year = item.get("year")
        return len(digits) == 4 and isinstance(year, int) and year // 10 == int(digits) // 10
    return False


def resolve_rule_members(entry, plex_url, token, sections, cache):
    """The media server's items matching one {"rule": .., "value": ..} entry (Plex, or Jellyfin —
    see rule_server), as the same dicts a collection gives ({"title", "kind", "plex_id", "year",
    "ids"}), so they are matched to Tunarr the same way: TMDB, IMDB, the server's own id, then
    title + year. None when the server could not be read."""
    kind = "show" if entry.get("kind") == "show" else "movie"
    server = rule_server(entry, plex_url, token)
    if (server == "jellyfin" and entry.get("rule") in _PEOPLE_RULES
            and ("jellyfin-listing", kind, True) not in cache):
        # One person's items, not everyone's cast (unless a full listing is already at hand).
        listing = _jellyfin_person_listing(kind, entry["rule"], entry.get("value", ""), cache)
    else:
        listing = _rule_listing(server, kind, plex_url, token, sections, cache, rule=entry.get("rule"))
    if listing is None:
        return None
    label = _rule_label(entry)
    return [{"title": it["title"], "kind": kind, "plex_id": it["plex_id"], "year": it["year"],
             "ids": it.get("ids") or {}, "_rule": label, "_server": _SERVER_NAMES[server]}
            for it in listing if _rule_matches(entry["rule"], entry["value"], it)]


def rule_values(rule, kind, plex_url, token, sections, cache, server=None):
    """What a rule can be set to, for a pick-list: [{"value", "label", "count"}] — the genres /
    studios / directors / actors (as the server spells them, with how many items have each) or
    the decades. Asks the server a rule would (rule_server), or `server` if given. The same cut
    as the rule itself, so every choice finds at least one item. None when it could not be read."""
    if rule not in RULE_KINDS:
        return []
    server = rule_server({"server": server}, plex_url, token)
    listing = _rule_listing(server, "show" if kind == "show" else "movie", plex_url, token, sections, cache, rule=rule)
    if listing is None:
        return None
    counts = {}   # lowercased -> [as the server spells it, count]
    for it in listing:
        if rule == "decade":
            year = it.get("year")
            values = [str(year // 10 * 10)] if isinstance(year, int) else []
        else:
            values = it["raw"][rule]
        for v in {x.lower(): x for x in values}.values():  # one count per item, however often listed
            entry = counts.setdefault(v.lower(), [v, 0])
            entry[1] += 1
    out = [{"value": v, "label": f"{v}s" if rule == "decade" else v, "count": n} for v, n in counts.values()]
    if rule == "decade":
        return sorted(out, key=lambda o: o["value"])
    return sorted(out, key=lambda o: (-o["count"], o["value"].lower()))


def _item_keys(item):
    keys = {(item.get("type"), item.get("title"))}
    tunarr = (item.get("ids") or {}).get("tunarr")
    if tunarr:
        keys.add(("tunarr", tunarr))
    return keys


# ── Content resolution ─────────────────────────────────────────────────────────

def resolve_content(content_list, movie_map, show_map,
                    plex_url=None, plex_token=None, plex_sections=None, collection_cache=None,
                    franchise_index=None, id_index=None, report=None, server=None):
    """Resolve a channel's content list into (resolved_items, missing).

    Each entry is one of:
    - A plain title string — matched against the Tunarr library index by exact title.
    - A {"movie": "Title"} or {"show": "Title"} ref — exact title, restricted to that
      media type (disambiguates a movie and a show that share a title).
    - The same ref with saved numbers — {"movie": "Aladdin", "year": 2019, "ids":
      {"tmdb": .., "plex": .., "tunarr": ..}} — finds that exact item by its numbers
      through `id_index` (see resolve_by_ids), so two things sharing a title can't be
      mixed up. A stale number heals from a spare; if nothing fits it is reported as
      missing and never guessed. Without `id_index` the title and type are used.
    - A {"collection": "Name"} ref — expanded to its members via Plex or Jellyfin (beta), asked
      again on every call. With "server": "plex" / "jellyfin" only that server is asked; without
      it Plex is asked first, then Jellyfin. Each member is matched through `id_index` by TMDB,
      IMDB, the server's own id, then title + year — never by a bare title alone, so a
      collection's "Wonder Woman" the movie can't turn into the show.
    - A {"rule": "genre"|"studio"|"director"|"actor"|"decade", "value": "..."} entry
      (optionally "kind": "show", "server": "plex"|"jellyfin") — the media server is asked for
      the current matches on every call (Plex when set up, else Jellyfin — beta), and each one
      is matched to Tunarr by TMDB, IMDB, the server's id, then title + year. A match Tunarr
      hasn't scanned in yet is reported (and joins on its own once Tunarr has it). If the
      server can't be read the rule is NOT evaluated and report["blocked"] says so — callers
      must then leave the channel alone, or it would lose everything the rule brought.
    - A {"match": "title_contains", "value": "..."} ref — word-boundary scan of the
      Tunarr library; order/exclude supported.
    - A {"match": "franchise", "name": "..."} ref — identity-based resolution via the
      franchise index (load_franchise_index). Requires franchise_index to be passed;
      a missing index or unknown franchise name degrades to a missing-entry warning so
      downstream refuse-to-wipe guards keep live channels safe.

    Returns (resolved_items, missing): resolved_items are ready for build_schedule;
    missing is a list of titles/ref labels that could not be found.

    Pass a dict as `report` to also learn WHY, so a screen can tell the person instead of
    the item vanishing silently. It is filled with:
      report["missing"] = [{"label": .., "why": ..}]   — what was skipped, and the reason
      report["ambiguous"] = [{"label", "kind", "current", "options"}]
    a plain title that names more than one movie/show, with each option's ready-to-save
    entry and which one plays now (needs `id_index`),
      report["healed"]  = [{"entry", "kind", "title", "year", "ids"}]
    a saved entry whose main number went stale but was found again through a spare
    (`entry` is the entry as saved, `ids`/`year`/`title` are the item's current ones).
    """
    plex_sections = plex_sections or []
    collection_cache = collection_cache if collection_cache is not None else {}
    # One server per channel: only that server's copies, and its rules / collections ask it.
    if server in SERVERS:
        movie_map, show_map, id_index = library_for_server(movie_map, show_map, id_index, server)

    # Expand {"collection": "Name"} → member titles; {"match": ...} → resolved items
    expanded_titles = []
    matched_items = []
    missing = []

    def _miss(label, why):
        missing.append(label)
        if report is not None:
            report.setdefault("missing", []).append({"label": label, "why": why})

    flagged = set()

    def _flag_ambiguous(title, kind):
        """A plain title (or a typed one without numbers) that names more than one thing
        is played as ONE of them, chosen arbitrarily — so say so, and let the person pick."""
        if report is None or id_index is None:
            return
        key = (title.lower().strip(), kind)
        if key in flagged:
            return
        flagged.add(key)
        found = _find_ambiguity(title, kind, movie_map, show_map, id_index)
        if found:
            report.setdefault("ambiguous", []).append(found)

    for entry in content_list:
        if isinstance(entry, dict) and ("movie" in entry or "show" in entry):
            kind = "movie" if "movie" in entry else "show"
            if entry.get("ids") and id_index is not None:
                item, status, _ids = resolve_by_ids(kind, entry["ids"], entry[kind], entry.get("year"), id_index)
                if item is not None:
                    expanded_titles.append(_Resolved(item))  # keeps its place in the order
                    if status == "healed":
                        print(f"    Note: '{entry[kind]}' was found again through a backup number")
                        if report is not None:
                            report.setdefault("healed", []).append({
                                "entry": dict(entry), "kind": kind, "title": item["title"],
                                "year": item.get("year"), "ids": dict(item["ids"])})
                else:
                    why = "matches more than one item" if status == "ambiguous" else "was not found"
                    print(f"    WARNING: '{entry[kind]}' {why} (by its saved numbers, or by title + year)")
                    _miss(entry[kind], "matches more than one item — open the channel and pick which"
                          if status == "ambiguous" else "not found in your library")
            else:
                _flag_ambiguous(entry[kind], kind)
                expanded_titles.append((entry[kind], kind))  # resolved in order below
        elif isinstance(entry, dict) and "collection" in entry:
            col_name = entry["collection"]
            col_server = entry.get("server") if entry.get("server") in SERVERS else server
            asked, col_members = [], []
            if col_server in (None, "plex") and plex_url and plex_token:
                asked.append("Plex")
                col_members = resolve_collection_members(plex_url, plex_token, col_name, plex_sections, collection_cache)
            if not col_members and col_server in (None, "jellyfin") and _JELLYFIN is not None:
                asked.append("Jellyfin")
                col_members = resolve_jellyfin_collection_members(col_name, collection_cache)
            where = " or ".join(asked) or ("Jellyfin" if col_server == "jellyfin" else "Plex")
            if col_members:
                expanded_titles.extend(col_members)  # dicts: matched by their ids below
                print(f"    Collection '{col_name}': {len(col_members)} titles")
            else:
                print(f"    WARNING: Collection '{col_name}' not found in {where}")
                _miss(f"[collection:{col_name}]", f"collection not found in {where}")
        elif isinstance(entry, dict) and "rule" in entry:
            if server in SERVERS and entry.get("server") not in SERVERS:
                entry = {**entry, "server": server}   # a rule asks its channel's server
            label = _rule_label(entry)
            if entry.get("rule") not in RULE_KINDS or not str(entry.get("value") or "").strip():
                print(f"    WARNING: unsupported rule: {entry}")
                _miss(label, "unsupported rule")
            else:
                server = _SERVER_NAMES.get(rule_server(entry, plex_url, plex_token), "No media server")
                rule_members = resolve_rule_members(entry, plex_url, plex_token, plex_sections, collection_cache)
                if rule_members is None:
                    why = (f"{server} could not be read, so this rule was not checked"
                           if server != "No media server" else
                           "no media server is set up for it (Plex or Jellyfin), so this rule was not checked")
                    print(f"    WARNING: {label}: {why}")
                    _miss(label, why)
                    if report is not None:
                        report.setdefault("blocked", []).append(f"{label}: {why}")
                elif not rule_members:
                    print(f"    WARNING: rule {label} matched nothing in {server}")
                    _miss(label, f"matched nothing in {server}")
                else:
                    expanded_titles.extend(rule_members)  # dicts: matched by their ids below
                    print(f"    Rule {label}: {len(rule_members)} titles in {server}")
        elif isinstance(entry, dict) and "match" in entry:
            if entry["match"] == "franchise" and entry.get("name"):
                fr_name = entry["name"]
                items, _ = match_franchise(fr_name, franchise_index, movie_map, show_map,
                                           order=entry.get("order"), exclude=entry.get("exclude"))
                if items:
                    matched_items.extend(items)
                    print(f"    Franchise '{fr_name}': {len(items)} titles")
                else:
                    print(f"    WARNING: franchise '{fr_name}' matched nothing (cache missing or no library members)")
                    _miss(f"[franchise:{fr_name}]", "franchise matched nothing in your library")
            elif entry["match"] == "title_contains" and entry.get("value"):
                value = entry["value"]
                items, _ = match_titles(value, movie_map, show_map,
                                        order=entry.get("order"), exclude=entry.get("exclude"))
                if items:
                    matched_items.extend(items)
                    print(f"    Match '{value}': {len(items)} titles")
                else:
                    print(f"    WARNING: match '{value}' matched nothing in library")
                    _miss(f"[match:{value}]", "matched nothing in your library")
            else:
                value = entry.get("value", "")
                print(f"    WARNING: unsupported match ref: {entry}")
                _miss(f"[match:{value or entry.get('match')}]", "unsupported reference")
        else:
            if isinstance(entry, str):
                _flag_ambiguous(entry, None)
            expanded_titles.append(entry)

    resolved = []
    seen = set()      # lets a rule's item that is also listed by hand count once
    waiting = {}      # rule label -> titles the server has that Tunarr hasn't scanned in yet
    waiting_on = {}   # rule label -> that server's name
    for entry in expanded_titles:
        if isinstance(entry, _Resolved):
            resolved.append(dict(entry))
            seen |= _item_keys(entry)
            continue
        rule_label = None
        if isinstance(entry, dict):  # a collection (or rule) member, from Plex or Jellyfin
            title = entry["title"]
            rule_label = entry.get("_rule")
            if rule_label:
                waiting_on[rule_label] = entry.get("_server", "Plex")
            item = _resolve_collection_member(entry, movie_map, show_map, id_index)
        else:
            title, kind = entry if isinstance(entry, tuple) else (entry, None)
            item = resolve_title(title, movie_map, show_map, kind=kind)
        if item:
            if rule_label and _item_keys(item) & seen:
                continue
            resolved.append(item)
            seen |= _item_keys(item)
        elif rule_label:
            waiting.setdefault(rule_label, []).append(title)
        else:
            _miss(title, "not found in your library")

    for label, titles in waiting.items():
        first = ", ".join(titles[:3]) + ("…" if len(titles) > 3 else "")
        _miss(label, f"{len(titles)} in {waiting_on.get(label, 'Plex')} but not in Tunarr yet — it adds them "
                     f"after its next scan, and they join then ({first})")

    resolved.extend(matched_items)
    return resolved, missing


# ── Schedule builder ───────────────────────────────────────────────────────────

def _episode_sort_key(p):
    """Sort key for a show's episode programs in season/episode order.
    Uses real Tunarr field names: season={index: N} and episodeNumber.
    """
    prog = p.get("program", {})
    season_obj = prog.get("season") or {}
    season_num = season_obj.get("index") or 0 if isinstance(season_obj, dict) else 0
    return (season_num, prog.get("episodeNumber") or 0)


def _item_premiere_ms(item):
    """Premiere timestamp for timeline ordering: a movie's releaseDate; a show's
    earliest episode releaseDate (fallback: Jan 1 of its year). Unknown → +inf
    (sorts to the end, deterministically by title)."""
    progs = item.get("programs") or []
    dates = [p.get("program", {}).get("releaseDate") for p in progs]
    dates = [d for d in dates if d is not None]
    if dates:
        return min(dates)
    years = [p.get("program", {}).get("year") for p in progs]
    years = [y for y in years if y]
    if years:
        from datetime import datetime, timezone
        return datetime(min(years), 1, 1, tzinfo=timezone.utc).timestamp() * 1000
    return float("inf")


def _season_index(p):
    season = p.get("program", {}).get("season")
    return (season.get("index") or 0) if isinstance(season, dict) else 0


def _straight_lineup(programs):
    """A Tunarr manual lineup that plays `programs` straight through, then loops. A program listed
    twice (e.g. a show added by hand and by a rule) plays once, at its first spot."""
    lineup, seen = [], set()
    for p in programs:
        if p["id"] in seen:
            continue
        seen.add(p["id"])
        lineup.append({"type": "content", "id": p["id"],
                       "duration": int(p.get("program", {}).get("duration") or 0) or 1})
    return {"type": "manual", "lineup": lineup, "append": False}


def _list_order(resolved_items):
    """The channel's items in the order they're listed; a show plays its whole run in
    season/episode order where it's listed, with its specials (season 0) after the run."""
    programs = []
    for item in resolved_items:
        progs = item.get("programs") or []
        if item["type"] == "TV":
            progs = sorted(progs, key=lambda p: (_season_index(p) == 0, _episode_sort_key(p)))
        programs.extend(progs)
    return programs


def _airdate_order(resolved_items):
    """Every episode and movie by the date it came out, all items mixed together (TV as it aired).

    A show's episodes always keep their season/episode order: an episode without a date (or with
    one earlier than the episode before it) sits right after the episode before it, and episodes
    before the first dated one sit just ahead of it. Specials (season 0) go by their own date --
    they're often dated years after the show began, so they never move the regular episodes.
    A movie or show with no dates at all falls back to Jan 1 of its year, else the end.
    Ties (same day) keep the list order, then episode order."""
    rows = []
    for idx, item in enumerate(resolved_items):
        progs = item.get("programs") or []
        fallback = _item_premiere_ms(item)
        if item["type"] != "TV":
            for pos, p in enumerate(progs):
                d = p.get("program", {}).get("releaseDate")
                rows.append((d if d is not None else fallback, idx, pos, p))
            continue
        regular = sorted((p for p in progs if _season_index(p) != 0), key=_episode_sort_key)
        dates = [p.get("program", {}).get("releaseDate") for p in regular]
        first = next((d for d in dates if d is not None), fallback)
        current = None
        for pos, (p, d) in enumerate(zip(regular, dates)):
            if d is not None and (current is None or d >= current):
                current = d
            elif current is None:
                current = first
            rows.append((current, idx, pos, p))
        last = current if current is not None else fallback
        specials = sorted((p for p in progs if _season_index(p) == 0), key=_episode_sort_key)
        for pos, p in enumerate(specials):
            d = p.get("program", {}).get("releaseDate")
            rows.append((d if d is not None else last, idx, len(regular) + pos, p))
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    return [r[3] for r in rows]


def build_schedule(shuffle_type, resolved_items, pad_ms=0, playback=None, movie_show_id=None):
    """Build a rolling random schedule.

    pad_ms > 0 rounds each program up to the next pad_ms boundary, opening a flex
    gap after it (flexPreference="end"). That gap is what the channel's attached
    filler list ("commercials") fills at playback — see the Commercials feature.
    pad_ms == 0 (default) keeps episodes back-to-back, unchanged from before.

    playback is the optional per-channel structure dict:
    - {"structure": "interleaved", "episodes_per_block": N} reweights the random
      slots so movies play in release order at weight n_shows and show slots use "next"
      at weight N — on average N episodes air between consecutive movies.
    - {"structure": "timeline"} posts a Tunarr manual lineup in strict release order:
      items sorted by premiere (movie releaseDate; show's earliest episode date, year
      fallback, unknown → +inf); shows flattened in season/episode order at their
      premiere position. Commercials padding is a no-op in v1 (manual lineups
      don't auto-pad).
    - {"structure": "list"} posts a manual lineup in the order the items are listed: each
      show's whole run (season/episode order) where it's listed, each movie where it's listed.
    - {"structure": "airdate"} posts a manual lineup of every episode and movie by the date it
      came out, all items mixed together (see _airdate_order).
      Like timeline, both are straight-through lineups that loop; commercials padding is a
      no-op there.
    - None (default) = unchanged legacy behavior (all weights 1).

    movie_show_id is the channel's movie custom show (ensure_movie_show). It's required when
    the channel has movies and plays random slots: its movies are one custom-show slot. The
    manual lineups above list movies directly and don't use it. This function never talks
    to Tunarr.
    """
    all_programs = [p for item in resolved_items for p in item["programs"]]
    if not all_programs:
        return None

    if (playback or {}).get("structure") == "list":
        return _straight_lineup(_list_order(resolved_items))
    if (playback or {}).get("structure") == "airdate":
        return _straight_lineup(_airdate_order(resolved_items))

    if (playback or {}).get("structure") == "timeline":
        # Strict release order as ONE looping manual lineup: each item at its
        # premiere position; a show's full run plays there in season/episode order.
        # Manual lineups don't auto-pad, so commercials padding is ignored here (v1).
        lineup = []
        for item in sorted(resolved_items,
                           key=lambda it: (_item_premiere_ms(it),
                                           (it.get("title") or "").lower())):
            programs = item["programs"]
            if item["type"] == "TV":
                programs = sorted(programs, key=_episode_sort_key)
            for p in programs:
                lineup.append({"type": "content", "id": p["id"],
                               "duration": int(p.get("program", {}).get("duration") or 0) or 1})
        return {"type": "manual", "lineup": lineup, "append": False}

    is_ordered = shuffle_type == "ordered"
    is_block = shuffle_type == "block"

    slots = []
    seen_show_ids = set()
    has_movies = False

    for item in resolved_items:
        if item["type"] == "TV":
            show_id = item.get("showId")
            if show_id and show_id not in seen_show_ids:
                seen_show_ids.add(show_id)
                slots.append({
                    "type": "show",
                    "id": str(uuid.uuid4()),
                    "cooldownMs": 0,
                    "weight": 1,
                    "order": "next" if (is_ordered or is_block) else "shuffle",
                    "showId": show_id,
                })
        elif item["programs"]:
            has_movies = True

    if has_movies:
        # Tunarr 2026.10.4 removed the "movie" slot; the channel's movies live in its own
        # custom show (see ensure_movie_show), played by one custom-show slot. Ordered
        # channels keep that show in release order and play it "next" — "chronological"
        # passes Tunarr's check but crashes its scheduler for custom shows.
        if not movie_show_id:
            raise ChannelEngineError("this channel has movies, so it needs its movie list "
                                     "(custom show) before its schedule can be built")
        slots.append({
            "type": "custom-show",
            "id": str(uuid.uuid4()),
            "cooldownMs": 0,
            "weight": 1,
            "order": "next" if is_ordered else "shuffle",
            "customShowId": movie_show_id,
        })

    structure = (playback or {}).get("structure")
    if structure == "interleaved":
        episodes_per_block = max(1, int((playback or {}).get("episodes_per_block") or 4))
        show_slots = [s for s in slots if s["type"] == "show"]
        for s in show_slots:
            s["order"] = "next"
            s["weight"] = episodes_per_block
        for s in slots:
            if s["type"] == "custom-show":
                s["order"] = "next"
                s["weight"] = max(1, len(show_slots))

    return {
        "type": "random",
        "programs": [p["id"] for p in all_programs],
        "schedule": {
            "type": "random",
            "flexPreference": "end",
            "maxDays": 30,
            "padMs": pad_ms,
            "padStyle": "episode",
            "randomDistribution": "uniform",
            "slots": slots,
        },
    }


def set_programming(tunarr_url, channel_id, schedule_payload):
    """POST a channel's programming. Returns Tunarr's reply, or None when Tunarr refused it
    (an HTTP error status). Raises TunarrNoAnswer when Tunarr didn't answer — it may have
    saved the programming anyway."""
    reply, status = api_status(tunarr_url, "POST", f"/api/channels/{channel_id}/programming",
                               body=schedule_payload, timeout=120)
    if reply is None and status is None:
        raise TunarrNoAnswer("Tunarr didn't answer")
    return reply


# ── Movie custom shows ─────────────────────────────────────────────────────────
#
# Tunarr 2026.10.4 removed the random-slot "movie" slot. A channel's movies now live in a
# custom show named "<channel> Movies" (the name Tunarr's own upgrade gives them), played
# by one custom-show slot. Programmarr finds the channel's show through the channel's own
# schedule — never by name alone — so a show someone made or synced by hand is never
# overwritten or deleted.

_MANUAL_STRUCTURES = ("timeline", "list", "airdate")


def custom_show_api(tunarr_url, method, path, body=None, timeout=120):
    """One custom-show request. Returns (reply, None), or (None, Tunarr's reason).

    Sent as compact JSON: Tunarr caps custom-show requests at 1 MB (~14,000 movies with
    compact JSON, noticeably fewer with spaces). The reason is returned, not just printed,
    so a refusal can be reported in the user's error.
    """
    data = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
    headers = tunarr_headers()
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(tunarr_url + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return (json.loads(raw) if raw.strip() else {}), None
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace").strip()
        reason = f"HTTP {e.code}" + (f": {raw[:200]}" if raw else "")
        print(f"  ! {reason} [{method} {path}]")
        return None, reason
    except Exception as e:
        print(f"  ! Error [{method} {path}]: {e}")
        return None, str(e)


def movie_show_name(channel_name):
    """The custom show that holds a channel's movies: "<channel> Movies", like Tunarr's own."""
    return f"{(channel_name or '').strip()} Movies"


def needs_movie_show(resolved_items, playback=None):
    """True when the channel's schedule plays movies through a custom-show slot: it has
    movies and plays random slots (timeline/list/airdate list movies directly)."""
    if (playback or {}).get("structure") in _MANUAL_STRUCTURES:
        return False
    return any(it.get("type") != "TV" and it.get("programs") for it in resolved_items)


def movie_show_programs(resolved_items, ordered):
    """The channel's movies as a custom show's program list. Ordered channels get release
    order (the same key as the timeline: releaseDate, else Jan 1 of the year, unknown last,
    ties by title); shuffled ones keep the listed order. A movie listed twice appears once."""
    movies = [it for it in resolved_items if it.get("type") != "TV"]
    if ordered:
        movies = sorted(movies, key=lambda it: (_item_premiere_ms(it), (it.get("title") or "").lower()))
    out, seen = [], set()
    for it in movies:
        for p in it.get("programs") or []:
            if p["id"] in seen:
                continue
            seen.add(p["id"])
            out.append({"type": "content", "id": p["id"],
                        "duration": int(p.get("program", {}).get("duration") or 0) or 1})
    return out


def read_channel_schedule(tunarr_url, channel_id):
    """The channel's slot-schedule slots, with each custom-show slot carrying `customShow`
    (its id, name and sync fields, or None) and `isMissing`. [] when the channel has no slot
    schedule; None when Tunarr can't be read.

    GET /api/channels/{id}/schedule is small (slots only, not the month-long lineup).
    """
    sched = api(tunarr_url, "GET", f"/api/channels/{channel_id}/schedule")
    if not isinstance(sched, dict):
        return None
    return list((sched.get("schedule") or {}).get("slots") or [])


def _movie_show_key(channel_name):
    """"<name> Movies" lowercased, for comparing; "" for a blank name."""
    if not isinstance(channel_name, str) or not channel_name.strip():
        return ""
    return movie_show_name(channel_name).lower()


def _plain_custom_shows(slots):
    """The custom shows these slots play that are still in Tunarr and not synced to a
    playlist, as {"id", "name"}, in schedule order."""
    found = []
    for s in slots or []:
        if s.get("type") != "custom-show" or s.get("isMissing"):
            continue
        cs = s.get("customShow")
        if not isinstance(cs, dict):
            continue
        if cs.get("syncExternalPlaylistId") or cs.get("syncMediaSourceId"):
            continue
        show_id = s.get("customShowId") or cs.get("id")
        if show_id:
            found.append({"id": show_id, "name": (cs.get("name") or "").strip()})
    return found


def deletable_movie_show(slots, names=()):
    """The custom show Programmarr may DELETE for this channel, as {"id", "name"}, or None.

    `slots` must be THIS channel's own schedule (read_channel_schedule) — a show is never
    found by name alone. Only a show named exactly "<n> Movies" (any case) for one of
    `names` (the channel's Tunarr name and its current/pending names) counts, and only when
    it's still in Tunarr and not synced to a playlist. A show with any other name may be
    someone's own, or one other channels play, so it's never deleted.
    """
    wanted = {_movie_show_key(n) for n in names or ()} - {""}
    for show in _plain_custom_shows(slots):
        if show["name"].lower() in wanted:
            return show
    return None


def reusable_movie_show(slots, names=(), channels=None, channel_id=None):
    """The custom show this channel's movies may be written INTO, as {"id", "name"}, or None.

    "<n> Movies" for one of `names` wins, in `names` order (so put the name the channel is
    going to first). Otherwise a show ending in " Movies" (a show left under an older name
    when a rename's show rename failed) is adopted only when all of these hold: it is the
    ONLY custom-show slot in the channel's schedule, it's still in Tunarr and not synced,
    and its name isn't "<name> Movies" for another channel in `channels` (Tunarr's channel
    list, which the caller already has). Without `channels` nothing is adopted that way.
    """
    plain = _plain_custom_shows(slots)
    for n in names or ():
        key = _movie_show_key(n)
        for show in plain:
            if key and show["name"].lower() == key:
                return show
    if channels is None:
        return None
    if len([s for s in slots or [] if s.get("type") == "custom-show"]) != 1 or len(plain) != 1:
        return None
    (show,) = plain
    if not show["name"].lower().endswith(" movies"):
        return None
    others = {_movie_show_key(c.get("name")) for c in channels
              if isinstance(c, dict) and (channel_id is None or c.get("id") != channel_id)}
    if show["name"].lower() in others:
        return None
    return show


def find_movie_show(tunarr_url, channel_id, names):
    """The channel's movie show that may be deleted (deletable_movie_show) read from its
    schedule, or None (also when the schedule can't be read)."""
    return deletable_movie_show(read_channel_schedule(tunarr_url, channel_id), names)


def delete_movie_show(tunarr_url, show_id):
    """Delete a custom show. True when Tunarr confirmed it; never raises."""
    reply, _ = custom_show_api(tunarr_url, "DELETE", f"/api/custom-shows/{show_id}")
    return reply is not None


def rename_movie_show(tunarr_url, show_id, new_name):
    """Rename a custom show without touching its movies. Raises ChannelEngineError."""
    reply, why = custom_show_api(tunarr_url, "PUT", f"/api/custom-shows/{show_id}",
                                 {"name": new_name, "enableSync": False})
    if reply is None:
        raise ChannelEngineError(f"Tunarr did not rename the movie list ({why})")


def ensure_movie_show(tunarr_url, channel_id, names, programs, channels=None, new_name=None):
    """Make the channel's movie custom show hold exactly `programs` (movie_show_programs).

    `names` are the names the channel may carry: its Tunarr name, then its current/pending
    names (the first names a new show). channel_id None means a brand-new channel: nothing
    to reuse. `channels` is Tunarr's channel list (see reusable_movie_show); `new_name` is
    the name an Apply is about to give the channel, preferred when picking the show.

    Reuses the show the channel's schedule plays when reusable_movie_show accepts it,
    replacing its movie list in one request. Otherwise — or when Tunarr refuses the update
    (it rejects ids of movies removed from the library moments ago) — creates a fresh one.
    Returns {"id", "name", "created", "replaced"}: `created` when this call made the show
    (delete it if the channel's programming is then refused), `replaced` the old show to
    delete once the channel plays the new one — only when it passes the delete rule
    (deletable_movie_show); any other old show is left in Tunarr.
    Raises ChannelEngineError when the schedule can't be read or no show can be made.
    """
    show = None
    replaced = None
    if channel_id:
        slots = read_channel_schedule(tunarr_url, channel_id)
        if slots is None:
            raise ChannelEngineError("could not read the channel's schedule from Tunarr")
        show = reusable_movie_show(slots, ([new_name] if new_name else []) + list(names or []),
                                   channels=channels, channel_id=channel_id)
        if show:
            ours = deletable_movie_show(slots, names)
            replaced = show["id"] if ours and ours["id"] == show["id"] else None
    if show:
        reply, why = custom_show_api(tunarr_url, "PUT", f"/api/custom-shows/{show['id']}",
                                     {"programs": programs, "enableSync": False})
        if reply is not None:
            return {"id": show["id"], "name": show["name"], "created": False, "replaced": None}
        print(f"  ! Tunarr would not update the movie list '{show['name']}' ({why}) "
              f"— making a fresh one")
        if not replaced:
            print(f"  ! The old movie list '{show['name']}' is left in Tunarr (Programmarr "
                  f"only deletes a list named for the channel)")
    first = next((n for n in names if isinstance(n, str) and n.strip()), "")
    new_name = movie_show_name(first)
    reply, why = custom_show_api(tunarr_url, "POST", "/api/custom-shows", {
        "name": new_name, "programs": programs,
        "syncMediaSourceId": None, "syncMediaSourceType": None, "syncExternalPlaylistId": None,
    })
    new_id = reply.get("id") if isinstance(reply, dict) else None
    if not new_id:
        raise ChannelEngineError(
            f"Tunarr would not create the movie list '{new_name}' — movie channels need "
            f"Tunarr 1.3.4 or newer ({why or 'no id in its reply'})")
    return {"id": new_id, "name": new_name, "created": True, "replaced": replaced}


def program_channel(tunarr_url, channel_id, shuffle_type, resolved, names, pad_ms=0,
                    playback=None, new_channel=False, channels=None, new_name=None):
    """Set a channel's programming, its movies through its movie custom show.

    Makes or refreshes the show when needed (ensure_movie_show; `channels` and `new_name`
    are passed on to it), builds the schedule, posts it, then tidies up: a show this call
    created is deleted again if Tunarr refuses the programming (an HTTP error); a show it
    replaced is deleted once the channel plays the new one. A channel that no longer needs
    a movie show (no movies left, or a manual play order: timeline/list/airdate) has its
    own show (deletable_movie_show, read from its schedule before the new programming
    replaces it) deleted once Tunarr confirms the new programming. When Tunarr doesn't
    answer, nothing is deleted: it may have saved the programming. new_channel=True skips
    looking for a show to reuse. Returns (Tunarr's reply, the movie show dict or None).
    Raises ChannelEngineError when anything is refused.
    """
    show = None
    dropped = None   # the channel's own show, when its new schedule no longer plays one
    if needs_movie_show(resolved, playback):
        ordered = shuffle_type == "ordered" or (playback or {}).get("structure") == "interleaved"
        show = ensure_movie_show(tunarr_url, None if new_channel else channel_id, names,
                                 movie_show_programs(resolved, ordered),
                                 channels=channels, new_name=new_name)
    elif not new_channel:
        # Unreadable schedule: nothing to drop (the update itself goes ahead).
        dropped = find_movie_show(tunarr_url, channel_id, names)
    schedule = build_schedule(shuffle_type, resolved, pad_ms=pad_ms, playback=playback,
                              movie_show_id=show["id"] if show else None)
    if not schedule:
        if show and show["created"]:
            delete_movie_show(tunarr_url, show["id"])
        raise ChannelEngineError("no schedule could be built (no content resolved)")
    try:
        result = set_programming(tunarr_url, channel_id, schedule)
    except TunarrNoAnswer:
        # Tunarr may have saved it, so the channel may already play the new show: keep it
        # (and any show it replaced).
        raise ChannelEngineError(
            "Tunarr didn't answer when sent the new schedule, so whether the channel has it "
            "is unknown — try again")
    if result is None:
        if show and show["created"]:
            delete_movie_show(tunarr_url, show["id"])
        if show and not show["created"]:
            raise ChannelEngineError(
                "Tunarr refused the new schedule; the channel keeps its old schedule "
                "(its movie list was already updated)")
        if new_channel:
            raise ChannelEngineError("Tunarr refused the channel's schedule")
        raise ChannelEngineError("Tunarr refused the new schedule; the channel keeps its old schedule")
    if show and show["replaced"] and not delete_movie_show(tunarr_url, show["replaced"]):
        print(f"  ! The old movie list ({show['replaced']}) could not be deleted from Tunarr")
    if dropped and not delete_movie_show(tunarr_url, dropped["id"]):
        print(f"  ! The channel no longer plays its movie list '{dropped['name']}', but it "
              f"could not be deleted from Tunarr")
    return result, show


def delete_channel(tunarr_url, channel, names=()):
    """Delete a Tunarr channel, then its own movie custom show (deletable_movie_show: exactly
    "<name> Movies", read from the channel's schedule first — never found by name alone).

    The show goes only after the channel DELETE succeeded. `names` are extra names the
    channel may carry besides Tunarr's own. Returns True when the channel was deleted.
    Callers take the backup first (create.backup_channels).
    """
    show = find_movie_show(tunarr_url, channel["id"], [channel.get("name")] + list(names or []))
    if api(tunarr_url, "DELETE", f"/api/channels/{channel['id']}") is None:
        return False
    if show and not delete_movie_show(tunarr_url, show["id"]):
        print(f"  ! Deleted the channel, but its movie list '{show['name']}' could not be "
              f"deleted from Tunarr")
    return True


# ── Surgical diff deploy (Add/Edit mode) ───────────────────────────────────────

def classify_channels(
    desired: list[dict],
    deployed: list[dict],
    prior_managed: set[str] | None = None,
) -> dict:
    """Classify channels for a surgical diff deploy (Add/Edit mode).

    Pure function — no Tunarr or file I/O; fully unit-testable.

    Parameters
    ----------
    desired       : list of channel dicts from channels.draft.json (the planner's output).
    deployed      : list of channel dicts from channels.json (the currently-deployed managed set).
    prior_managed : set of lowercased channel names the planner built/deployed last time
                    (from ``planner_state.json["managed_names"]``).  When ``None`` or empty,
                    defaults to an empty set — no channels are deleted (safe, conservative
                    bootstrapping behaviour for installs that have no planner history yet).

    Returns a dict with five keys:
        create    — channels in desired but NOT in deployed (by name, case-insensitive).
        delete    — channels in deployed, absent from desired, AND whose name is in
                    ``prior_managed`` (i.e. the planner previously owned them and the user
                    intentionally removed them).
        update    — channels in both desired and deployed whose content, shuffle, or live
                    flag differs.  A ``live`` channel whose content changed always lands here
                    (update-in-place) — its Tunarr id is preserved.
        unchanged — channels present in both sets where nothing changed.
        foreign   — channels in deployed, absent from desired, whose name is NOT in
                    ``prior_managed``.  These are hand-authored channels (created outside
                    the planner) and are NEVER touched — not deleted, not created, not
                    updated.

    Identity = channel name (case-insensitive, stripped).  Names are deterministic
    in the Planner, so they are a stable key.

    Invariant enforcement (HARD — never relaxed):
    1. The ``delete`` bucket only ever contains planner-managed channels (prior_managed).
       Hand-authored / foreign channels land in ``foreign`` and are never auto-deleted.
    2. A ``live`` channel in the ``update`` bucket is always patched in place (never
       delete-and-recreated) — the caller's update loop preserves the Tunarr id and
       Plex DVR mapping.  A planner-managed live channel that the user explicitly removes
       (absent from desired, name in prior_managed) IS eligible for deletion — removing a
       channel from the planner is an intentional act and does not violate invariant 2
       (delete-RECREATE is what's forbidden; a plain delete is fine).
    3. Orphan channels (those in Tunarr but absent from channels.json) are not part of
       either input list and therefore cannot appear in any output bucket.
    """
    if prior_managed is None:
        prior_managed = set()

    def _key(ch):
        return (ch.get("name") or "").strip().lower()

    def _content_sig(ch):
        """Canonical content + shuffle + playback signature for change-detection."""
        return (
            json.dumps(ch.get("content", []), sort_keys=True),
            ch.get("shuffle", ""),
            bool(ch.get("live")),
            json.dumps(ch.get("playback") or {}, sort_keys=True),
        )

    desired_by_name: dict[str, dict] = {}
    for ch in desired:
        k = _key(ch)
        if k:
            desired_by_name[k] = ch

    deployed_by_name: dict[str, dict] = {}
    for ch in deployed:
        k = _key(ch)
        if k:
            deployed_by_name[k] = ch

    result: dict[str, list] = {"create": [], "delete": [], "update": [], "unchanged": [], "foreign": []}

    # desired channels: new or changed vs deployed
    for name, d_ch in desired_by_name.items():
        if name not in deployed_by_name:
            result["create"].append(d_ch)
        else:
            dep_ch = deployed_by_name[name]
            if _content_sig(d_ch) != _content_sig(dep_ch):
                result["update"].append({"desired": d_ch, "deployed": dep_ch})
            else:
                result["unchanged"].append(d_ch)

    # deployed channels not in desired: delete only if planner-managed; otherwise foreign
    for name, dep_ch in deployed_by_name.items():
        if name not in desired_by_name:
            if name in prior_managed:
                # Planner previously owned this channel and the user removed it — delete it.
                result["delete"].append(dep_ch)
            else:
                # Hand-authored or foreign — never auto-delete.
                result["foreign"].append(dep_ch)

    return result


def merge_deployed_numbers(desired: list[dict], deployed: list[dict]) -> list[dict]:
    """Return ``desired`` with each EXISTING channel's number set to its deployed number.

    Match is by name (case-insensitive, stripped).  A channel present in ``deployed``
    keeps the deployed number; a channel absent from ``deployed`` (a genuinely new
    channel) keeps its own number.

    Why: in Add/Edit mode ``compose`` renumbers the whole selection from ``highest+1``,
    so an already-deployed channel carries a throwaway high number in the draft.  The
    surgical deploy updates it IN PLACE (preserving the real Tunarr channel), so the
    written record must mirror the deployed number, not the draft number — otherwise
    channels.json desyncs from Tunarr.  New channels keep their draft number (which is
    above the existing set, so it can't collide).
    """
    dep_by_name = {(c.get("name") or "").strip().lower(): c.get("number") for c in deployed}
    out: list[dict] = []
    for ch in desired:
        dep_num = dep_by_name.get((ch.get("name") or "").strip().lower())
        out.append({**ch, "number": dep_num} if dep_num is not None else ch)
    return out


# ── In-place channel updates (live recipes) ────────────────────────────────────

def _dedupe_names(names):
    """Non-blank names, first spelling of each kept (case/space-insensitive), in order."""
    out, seen = [], set()
    for n in names:
        if isinstance(n, str) and n.strip() and n.strip().lower() not in seen:
            seen.add(n.strip().lower())
            out.append(n)
    return out


def pending_names(ch):
    """The names Tunarr might still have for this channel besides its `name`, oldest first.

    A rename in the Channels editor is saved to channels.json first and only reaches
    Tunarr on the next Apply. Until Tunarr confirms a name, the entry's `tunarr_name`
    lists every name it has had since the last confirmed one (a rename PUT can time out
    after Tunarr applied it, so an unconfirmed name may be live too). An entry written
    before this was a list has `tunarr_name` as one string; that reads as a one-item list.
    """
    raw = ch.get("tunarr_name")
    if isinstance(raw, str):
        raw = [raw]
    return _dedupe_names(raw if isinstance(raw, list) else [])


def guard_names(ch):
    """The names the name-match guard accepts for this entry's Tunarr channel.

    Every name Tunarr might still have (`pending_names`) and the entry's own name. Accepting
    all of them means a rename made in Tunarr's own UI, or a rename PUT that timed out after
    Tunarr applied it, can't lock the channel out — while a name the record never had is
    still refused.
    """
    return _dedupe_names(pending_names(ch) + [ch.get("name")])


def name_matches(actual, expected):
    """True when Tunarr's channel name `actual` equals `expected` (one name or a list),
    ignoring case and surrounding spaces."""
    if isinstance(expected, str):
        expected = [expected]
    have = (actual or "").strip().lower()
    return any(have == (e or "").strip().lower() for e in expected)


def note_rename(old_entry, new_entry):
    """Set or clear `tunarr_name` on `new_entry` when a save changes the channel's name.

    The outgoing name joins the names Tunarr might still have (it may be live in Tunarr:
    confirmed, renamed there by hand, or sent by an Apply that timed out). The new name
    leaves that list, since the guard accepts it anyway. There's no cap: dropping a name
    could drop the one Tunarr really has and lock the channel out. The list only grows
    with this entry's own renames and a confirmed Apply or Build Channels update resets
    it. The field is dropped when nothing is pending. Returns `new_entry`.
    """
    new_name = (new_entry.get("name") or "").strip().lower()
    names = pending_names(old_entry)
    old_name = old_entry.get("name")
    if isinstance(old_name, str) and old_name.strip():
        # Re-adding moves it to the end, so the list stays oldest first.
        names = [n for n in names if n.strip().lower() != old_name.strip().lower()] + [old_name]
    names = [n for n in names if n.strip().lower() != new_name]
    new_entry.pop("tunarr_name", None)
    if names:
        new_entry["tunarr_name"] = names
    return new_entry


def rename_channel(tunarr_url, channel_id, new_name):
    """Give the Tunarr channel a new name (same id, number and DVR mapping).
    Raises ChannelEngineError when Tunarr can't be read or refuses the change."""
    full = api(tunarr_url, "GET", f"/api/channels/{channel_id}")
    if not isinstance(full, dict) or not full.get("id"):
        raise ChannelEngineError("could not read the channel from Tunarr")
    updated = dict(full)
    updated["name"] = new_name
    if api(tunarr_url, "PUT", f"/api/channels/{channel_id}", body=updated, timeout=30) is None:
        raise ChannelEngineError("Tunarr did not accept the new name")


def read_channels(tunarr_url):
    """Tunarr's channel list, or None when it can't be read (unlike an empty list)."""
    channels = api(tunarr_url, "GET", "/api/channels")
    return channels if isinstance(channels, list) else None


class ListedChannel(dict):
    """A Tunarr channel (a plain dict to every caller) that also carries `.listing`, the
    channel list it was found in, so the other channels' names can be checked without
    asking Tunarr again."""
    listing = None


def find_channel_by_number(tunarr_url, number):
    """Return the live Tunarr channel dict (incl. id) for a channel number, or None (also
    when the channel list can't be read). The dict's `.listing` is the whole list."""
    channels = read_channels(tunarr_url) or []
    for ch in channels:
        if ch.get("number") == number:
            found = ListedChannel(ch)
            found.listing = channels
            return found
    return None


def read_channel_programming(tunarr_url, channel_id):
    """Return the set of program IDs currently scheduled on a channel, or None on error.

    Uses GET /api/channels/{id}/programming. The `programs` field is a dict keyed by
    program ID (the same id-space as build_library_index's p["id"]), so its keys are
    the current content set. Falls back to distinct content/custom lineup ids if absent.
    This set is the "current" side of the scheduler's change-detection diff.
    """
    pr = api(tunarr_url, "GET", f"/api/channels/{channel_id}/programming")
    if not pr:
        return None
    programs = pr.get("programs")
    if isinstance(programs, dict):
        return set(programs.keys())
    # A movie channel's lineup lists its custom show's movies as "custom" items (same ids).
    return {i["id"] for i in pr.get("lineup", [])
            if i.get("type") in ("content", "custom") and i.get("id")}


# ── Commercials: which filler lists a channel pulls its breaks from ─────────────

FILLER_WEIGHT = 100        # equal weights = an even mix of the lists
FILLER_COOLDOWN_S = 30


def commercial_list_ids(commercials):
    """The filler-list ids a channel's `commercials` setting names, in order, no repeats.

    Current settings carry `filler_list_ids`. A channels.json written before that only has
    the single `filler_list_id`, which still counts. (New saves keep `filler_list_id` equal
    to the first id, so a Programmarr that only knows one list keeps working.)
    """
    comm = commercials or {}
    ids = comm.get("filler_list_ids")
    if not isinstance(ids, list) or not ids:
        ids = [comm.get("filler_list_id")]
    out = []
    for i in ids:
        if isinstance(i, str) and i and i not in out:
            out.append(i)
    return out


def commercial_settings(commercials):
    """(pad_ms, filler_list_ids) for a channel's `commercials` setting; (0, []) when off."""
    ids = commercial_list_ids(commercials)
    if not ids:
        return 0, []
    return int((commercials or {}).get("pad_minutes", 5)) * 60000, ids


def filler_collection(list_id):
    return {"id": list_id, "weight": FILLER_WEIGHT, "cooldownSeconds": FILLER_COOLDOWN_S}


def sync_channel_fillers(tunarr_url, channel_id, list_ids):
    """Make the channel's attached filler lists match `list_ids` in Tunarr.

    Attaching a list used to happen only when a channel was first created, so a list chosen
    later in the editor was saved in Programmarr but never reached Tunarr. Returns True if
    it changed anything, False if Tunarr already had exactly these lists. Lists that stay
    keep their weight and cooldown (someone may have tuned them in Tunarr), and nothing is
    sent when they already match. An empty `list_ids` changes nothing: turning commercials
    off never strips lists someone attached by hand. Raises ChannelEngineError when Tunarr
    can't be read or refuses the change.
    """
    if not list_ids:
        return False
    full = api(tunarr_url, "GET", f"/api/channels/{channel_id}")
    if not isinstance(full, dict) or not full.get("id"):
        raise ChannelEngineError("could not read the channel from Tunarr")
    current = full.get("fillerCollections") or []
    if {c.get("id") for c in current} == set(list_ids) and len(current) == len(list_ids):
        return False
    keep = {c.get("id"): c for c in current if c.get("id")}
    updated = dict(full)
    updated["fillerCollections"] = [keep.get(i) or filler_collection(i) for i in list_ids]
    if api(tunarr_url, "PUT", f"/api/channels/{channel_id}", body=updated, timeout=30) is None:
        raise ChannelEngineError("Tunarr did not accept the commercial lists")
    return True


def restart_channel_schedule(tunarr_url, channel_id, now_ms=None):
    """Start the channel's schedule from now.

    Tunarr plays a channel as ONE fixed list (about 31 days long) measured from the channel's
    start time. Posting new programming swaps the list but leaves the start time where it was,
    so the new list's 31 days still end 31 days after the channel was first built — and then
    it loops. Moving the start time to now gives the new list a full window. Raises
    ChannelEngineError when Tunarr can't be read or refuses the change.
    """
    full = api(tunarr_url, "GET", f"/api/channels/{channel_id}")
    if not isinstance(full, dict) or not full.get("id"):
        raise ChannelEngineError("could not read the channel from Tunarr")
    updated = dict(full)
    updated["startTime"] = int(now_ms if now_ms is not None else time.time() * 1000)
    if api(tunarr_url, "PUT", f"/api/channels/{channel_id}", body=updated, timeout=30) is None:
        raise ChannelEngineError("Tunarr did not accept the new start time")
    return updated["startTime"]


def update_channel_in_place(tunarr_url, number, shuffle, resolved, pad_ms=0, expected_name=None, playback=None,
                            filler_list_ids=None, restart=False, new_name=None, outcome=None):
    """Patch an existing channel's programming in place — never delete/recreate.

    new_name renames the Tunarr channel after the programming is set. A name that already
    matches sends nothing; a blank one is ignored. If `outcome` (a dict) is given, it gets
    `outcome["name"]` = the name the Tunarr channel has once this returns.

    Looks the channel up by number (preserving its Tunarr id and Plex DVR mapping),
    rebuilds the schedule from `resolved`, and POSTs it (program_channel: the movies go
    through the channel's "<name> Movies" custom show, renamed along with the channel).
    This is the primitive the live-channel scheduler calls after detecting a content
    change. Raises ChannelEngineError if the channel is missing, no schedule can be built,
    or Tunarr refuses the programming — a refusal is never reported as success.

    pad_ms preserves a commercials channel's gap on live updates (the pad must be
    re-applied or the gap, and thus the commercials, would vanish after a cycle).
    filler_list_ids are the lists that fill those gaps: they are attached to the Tunarr
    channel here too (see sync_channel_fillers), so a list picked in the editor takes
    effect on Apply instead of only being remembered. None/empty leaves the channel's
    attached lists alone. restart=True also moves the channel's start time to now (see
    restart_channel_schedule) so the new schedule gets a full window. Similarly, playback
    (the per-channel structure dict) must be re-applied on live updates for the same
    reason as pad_ms — omitting it would silently revert an interleaved or timeline
    channel to the default shuffle behavior after each cycle.

    expected_name guards against the by-number scramble: if given, the Tunarr channel
    found at `number` must carry that name — or one of them, when it's a list such as
    guard_names(entry) — (case/space-insensitive) or we refuse to patch. channels.json
    can drift out of sync with Tunarr's numbering (two Programmarr instances writing one
    Tunarr; an orphan channel shifting numbers), in which case
    blind by-number patching overwrites the wrong channel. Mismatch ⇒ skip, never scramble.
    """
    ch = find_channel_by_number(tunarr_url, number)
    if not ch:
        raise ChannelEngineError(f"Channel #{number} not found in Tunarr")
    if expected_name is not None:
        if not name_matches(ch.get("name"), expected_name):
            shown = expected_name if isinstance(expected_name, str) else "' or '".join(expected_name)
            raise ChannelEngineError(
                f"Channel #{number} name mismatch: Tunarr has '{ch.get('name')}', "
                f"expected '{shown}' — refusing to overwrite "
                f"(channels.json out of sync with Tunarr)")
    if not any(it.get("programs") for it in resolved):
        raise ChannelEngineError(f"Channel #{number}: no schedule could be built (no content resolved)")
    # The names this channel's movie show may carry: Tunarr's own, then the guard's. The
    # new name (Apply) is preferred when picking the show to reuse, never used to delete.
    names = [ch.get("name")] + ([expected_name] if isinstance(expected_name, str)
                                else list(expected_name or []))
    try:
        result, movie_show = program_channel(
            tunarr_url, ch["id"], SHUFFLE_MAP.get(shuffle, "shuffle"), resolved, names,
            pad_ms=pad_ms, playback=playback, channels=getattr(ch, "listing", None),
            new_name=(new_name or "").strip() or None)
    except ChannelEngineError as e:
        raise ChannelEngineError(f"Channel #{number}: {e}")
    if filler_list_ids:
        try:
            sync_channel_fillers(tunarr_url, ch["id"], filler_list_ids)
        except ChannelEngineError as e:
            raise ChannelEngineError(
                f"Channel #{number}: the schedule was updated, but the commercial lists "
                f"could not be attached ({e})")
    if restart:
        try:
            restart_channel_schedule(tunarr_url, ch["id"])
        except ChannelEngineError as e:
            raise ChannelEngineError(
                f"Channel #{number}: the schedule was updated, but its start time could not be "
                f"reset ({e})")
    now_named = (ch.get("name") or "").strip()
    if new_name and new_name.strip() and new_name.strip() != now_named:
        try:
            rename_channel(tunarr_url, ch["id"], new_name.strip())
        except ChannelEngineError as e:
            raise ChannelEngineError(
                f"Channel #{number}: the schedule was updated, but the new name could not be "
                f"set in Tunarr ({e})")
        now_named = new_name.strip()
    # The movie show follows the channel's name (after a rename, or a show reused under
    # an older name).
    if movie_show and now_named and movie_show["name"] != movie_show_name(now_named):
        # A failed rename only leaves the show's old name; the channel itself is done.
        try:
            rename_movie_show(tunarr_url, movie_show["id"], movie_show_name(now_named))
        except ChannelEngineError as e:
            print(f"  ! Channel #{number}: its movie list '{movie_show['name']}' could not be "
                  f"renamed to '{movie_show_name(now_named)}' ({e})")
    if outcome is not None:
        outcome["name"] = now_named
    return result
