import asyncio
import concurrent.futures
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import AsyncGenerator, Optional

from fastapi import APIRouter, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

import channel_engine  # noqa: E402
import jellyfin_api    # noqa: E402  (Jellyfin beta: the library picker, collections)
import channel_tags    # noqa: E402  (one server per channel)
import scheduler  # noqa: E402  (backend/ on sys.path) — shared deploy_lock

# scheduler's import added SCRIPTS_DIR to sys.path, so the pure pipeline modules
# at the repo root (e.g. channel_blocks) are importable in-process here.
if str(Path(os.environ.get("PROGRAMMARR_SCRIPTS", Path(__file__).parent.parent.parent))) not in sys.path:
    sys.path.insert(0, str(Path(os.environ.get("PROGRAMMARR_SCRIPTS", Path(__file__).parent.parent.parent))))
import channel_blocks  # noqa: E402

router = APIRouter()
DATA_DIR = Path(os.environ.get("PROGRAMMARR_DATA", Path(__file__).parent.parent.parent))
SCRIPTS_DIR = Path(os.environ.get("PROGRAMMARR_SCRIPTS", Path(__file__).parent.parent.parent))
LOGS_DIR = DATA_DIR / "logs"

# ── TMDB enrichment scan state ────────────────────────────────────────────────
# Module-level, shared across all requests.  A threading.Lock guards all reads
# and writes so concurrent HTTP calls never see a half-updated dict.
_tmdb_scan_lock = threading.Lock()
_tmdb_scan_state: dict = {
    "running": False,
    "scanned": 0,
    "total": 0,
    "done": False,
    "sig": None,          # library signature the last scan was for
}

# ── TVmaze network scan state ─────────────────────────────────────────────────
# Mirrors the TMDB scan pattern.  Keyed by library signature so stale caches
# are never reused after a new export.
_tvmaze_scan_lock = threading.Lock()
_tvmaze_scan_state: dict = {
    "running": False,
    "scanned": 0,
    "total": 0,
    "done": False,
    "sig": None,
}

# ── Wikidata franchise scan state ─────────────────────────────────────────────
# Mirrors the TMDB scan pattern.  Keyed by library signature.
# Wikidata is the lowest-certainty source; failures degrade to TMDB-only.
_wikidata_scan_lock = threading.Lock()
_wikidata_scan_state: dict = {
    "running": False,
    "done": False,
    "sig": None,
}


def _load_config() -> dict:
    try:
        with open(DATA_DIR / "config.json", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _plex_get(base_url: str, token: str, path: str, timeout: int = 30):
    # The token travels as a header, never in the URL, so an error message that
    # quotes the URL can't carry it to the browser.
    req = urllib.request.Request(f"{base_url}{path}",
                                 headers={"Accept": "application/json", "X-Plex-Token": token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


class CollectionSelection(BaseModel):
    name: str
    channel_number: int
    include: bool
    server: str = ""   # "plex" / "jellyfin": which server the collection was picked from


class DeploySelection(BaseModel):
    original_number: int
    deploy_number: int
    include: bool


def _env():
    env = os.environ.copy()
    env["PROGRAMMARR_DATA"] = str(DATA_DIR)
    # Force the child's stdout/stderr to UTF-8. On a Windows host the default is the
    # locale codec (cp1252), so a script printing a non-cp1252 title (e.g. a "⧸" in an
    # unsynced-title list) dies with UnicodeEncodeError. _stream decodes as UTF-8, so
    # this makes the pipe round-trip cleanly. No-op on Linux/Docker (already UTF-8).
    env["PYTHONIOENCODING"] = "utf-8"
    return env


async def _stream(script: str, args: list[str], tag: str) -> AsyncGenerator[str, None]:
    LOGS_DIR.mkdir(exist_ok=True)
    cmd = [sys.executable, str(SCRIPTS_DIR / script)] + args
    log_path = LOGS_DIR / f"{tag}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

    yield f"data: {json.dumps({'type': 'start', 'cmd': ' '.join(cmd), 'log': log_path.name})}\n\n"

    lines: list[str] = []

    # The browser waits for a 'done' event to stop showing a running job. Anything
    # that raises AFTER the response has started (a missing interpreter, a bad
    # SCRIPTS_DIR, an unwritable log dir) kills the generator mid-stream and the UI
    # hangs forever with no error and no return code — so every failure below must
    # still end in 'done'.
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(DATA_DIR),
            env=_env(),
        )
    except Exception as e:
        msg = f"Could not start {script}: {e}"
        yield f"data: {json.dumps({'type': 'line', 'text': msg})}\n\n"
        yield f"data: {json.dumps({'type': 'done', 'returncode': -1, 'error': msg})}\n\n"
        return

    try:
        async for raw in proc.stdout:  # type: ignore[union-attr]
            line = raw.decode("utf-8", errors="replace").rstrip()
            lines.append(line)
            yield f"data: {json.dumps({'type': 'line', 'text': line})}\n\n"
        await proc.wait()
    except Exception as e:
        msg = f"{script} stream failed: {e}"
        yield f"data: {json.dumps({'type': 'line', 'text': msg})}\n\n"
        yield f"data: {json.dumps({'type': 'done', 'returncode': -1, 'error': msg})}\n\n"
        return

    log_name = log_path.name
    try:
        with open(log_path, "w", encoding="utf-8") as f:
            f.write(f"# {tag} — {datetime.now().isoformat()}\n")
            f.write(f"# {' '.join(cmd)}\n\n")
            f.write("\n".join(lines))
    except Exception as e:
        # A log we couldn't write must not sink a run that actually succeeded.
        log_name = ""
        yield f"data: {json.dumps({'type': 'line', 'text': f'! Could not write log: {e}'})}\n\n"

    yield f"data: {json.dumps({'type': 'done', 'returncode': proc.returncode, 'log': log_name})}\n\n"


def _sse(gen: AsyncGenerator[str, None]) -> StreamingResponse:
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _locked_stream(script: str, args: list[str], tag: str) -> AsyncGenerator[str, None]:
    """Stream a subprocess while holding the shared deploy_lock for its full duration.

    Used for create.py runs (probe/deploy) so the live-channel scheduler can't patch
    a channel in the middle of a deploy deleting/recreating it (and vice versa).
    """
    async with scheduler.deploy_lock:
        async for chunk in _stream(script, args, tag):
            yield chunk


class ExportOptions(BaseModel):
    no_crossref: bool = False
    movie_sections: Optional[list[str]] = None   # main library keys (Plex sections / Jellyfin libraries); None = auto, [] = skip
    tv_sections: Optional[list[str]] = None
    tunarr_movie_libs: Optional[list[str]] = None  # Tunarr library UUIDs for extra sources
    tunarr_tv_libs: Optional[list[str]] = None
    server: str = ""   # "plex" / "jellyfin": the ONE server this scan reads (Build Channels' choice)


@router.get("/pipeline/libraries")
def list_libraries(server: str = ""):
    """The libraries a scan of ONE server can read: that server's own movie and TV libraries —
    Plex sections ("plex:{key}") or Jellyfin libraries ("jellyfin:{id}", beta) — then the libraries
    of Tunarr's other non-media-server sources ("tunarr:{id}"). `server`: the one being scanned
    (Build Channels' choice); default Plex if set up, else Jellyfin. The other media server's
    libraries are never listed — not even Tunarr's copy of a Jellyfin Programmarr isn't connected to."""
    cfg = _load_config()
    tunarr_url = cfg.get("tunarr_url", "").rstrip("/")
    channel_engine.set_tunarr_auth_from_config(cfg)
    plex_url   = cfg.get("plex_url", "").rstrip("/")
    plex_token = cfg.get("plex_token", "")
    jf_url     = cfg.get("jellyfin_url", "").rstrip("/")
    jf_key     = cfg.get("jellyfin_api_key", "")
    has_plex, has_jf = bool(plex_url and plex_token), bool(jf_url and jf_key)
    if not has_plex and not has_jf:
        raise HTTPException(400, "No Plex or Jellyfin server configured")
    scan = server if server in channel_engine.SERVERS else ("plex" if has_plex else "jellyfin")
    if scan == "plex" and not has_plex or scan == "jellyfin" and not has_jf:
        raise HTTPException(400, f"{'Plex' if scan == 'plex' else 'Jellyfin'} isn't set up — add it in Settings")
    has_plex, has_jf = scan == "plex", scan == "jellyfin"   # one server per scan

    result = []
    errors = []

    # ── Plex sections (via Plex API, key prefixed "plex:") ─────────────────────
    if has_plex:
        srv_name = (cfg.get("plex_servers") or [{}])[0].get("name", "Plex")
        try:
            data = _plex_get(plex_url, plex_token, "/library/sections")
            for s in data["MediaContainer"].get("Directory", []):
                if s.get("type") not in ("movie", "show"):
                    continue
                result.append({"key": f"plex:{s['key']}", "title": s["title"],
                                "type": s["type"], "server": srv_name})
        except urllib.error.HTTPError as e:
            errors.append(f"Plex rejected the token ({e.code}) — check plex_token in Settings."
                          if e.code in (401, 403) else f"Plex returned HTTP {e.code}.")
        except Exception as e:
            # Was `pass` with a comment claiming the UI shows the error elsewhere; it
            # doesn't — the user just got an empty picker with no explanation.
            errors.append(f"Could not reach Plex at {plex_url}: {channel_engine.redact_secrets(e)}")

    # ── Jellyfin libraries (BETA, via Jellyfin API, key prefixed "jellyfin:") ──
    if has_jf:
        libs = jellyfin_api.libraries(jf_url, jf_key)
        if libs is None:
            errors.append(f"Could not read Jellyfin at {jf_url} — check the Jellyfin URL and API key in Settings.")
        else:
            result += [{"key": f"jellyfin:{lib['id']}", "title": lib["name"], "type": lib["type"], "server": "Jellyfin"}
                       for lib in libs if lib["type"]]

    # ── All other Tunarr-connected sources (key prefixed "tunarr:") ────────────
    if tunarr_url:
        sources = channel_engine.api(tunarr_url, "GET", "/api/media-sources") or []
        jellyfin_sources = [s for s in sources if s.get("type") == "jellyfin"]

        def already_listed(source):
            uri = source.get("uri", "").rstrip("/").lower()
            if source.get("type") in channel_engine.SERVERS and source.get("type") != scan:
                return True   # the other media server: a scan reads one server
            if source.get("type") == "plex":
                return has_plex and uri == plex_url.lower()
            # Tunarr may know the same Jellyfin by a different address than Programmarr does,
            # so a lone Jellyfin source counts as the one listed above too.
            if source.get("type") == "jellyfin":
                return has_jf and (uri == jf_url.lower() or len(jellyfin_sources) == 1)
            return False
        result += _other_tunarr_libraries(tunarr_url, already_listed)

    # Nothing to show AND a known reason: say the reason instead of rendering an
    # empty picker the user can't act on.
    if not result and errors:
        raise HTTPException(502, " ".join(errors))
    return result


def _other_tunarr_libraries(tunarr_url, skip):
    """The libraries of every Tunarr source `skip(source)` doesn't exclude, keyed "tunarr:{id}"."""
    result = []
    for source in (channel_engine.api(tunarr_url, "GET", "/api/media-sources") or []):
        if skip(source):
            continue
        source_name = source.get("name", source.get("type", "Unknown"))
        for lib in source.get("libraries", []):
            if not lib.get("enabled"):
                continue
            media_type = lib.get("mediaType", "")
            lib_type = ("movie" if media_type in ("movie", "movies")
                        else "show" if media_type == "shows" else None)
            if lib_type:
                result.append({"key": f"tunarr:{lib['id']}", "title": lib.get("name", lib["id"]),
                               "type": lib_type, "server": source_name})
    return result


@router.post("/pipeline/export")
async def run_export(opts: ExportOptions = ExportOptions()):
    args = []
    if opts.no_crossref:
        args.append("--no-crossref")
    if opts.movie_sections is not None:
        args += ["--movie-sections", ",".join(opts.movie_sections)]
    if opts.tv_sections is not None:
        args += ["--tv-sections", ",".join(opts.tv_sections)]
    if opts.tunarr_movie_libs is not None:
        args += ["--tunarr-movie-libs", ",".join(opts.tunarr_movie_libs)]
    if opts.tunarr_tv_libs is not None:
        args += ["--tunarr-tv-libs", ",".join(opts.tunarr_tv_libs)]
    if opts.server in channel_engine.SERVERS:
        args += ["--server", opts.server]
    return _sse(_stream("export.py", args, "export"))


@router.get("/pipeline/csv")
def download_csv():
    p = channel_engine.library_csv(DATA_DIR)
    if not p.exists():
        raise HTTPException(404, "Run Export first")
    return FileResponse(str(p), filename=channel_engine.LIBRARY_CSV, media_type="text/csv")


@router.get("/pipeline/csv/info")
def csv_info():
    import csv as _csv
    p = channel_engine.library_csv(DATA_DIR)
    if not p.exists():
        return {"exists": False}
    stat = p.stat()
    rows, movies, tv_shows, preview = 0, 0, 0, []
    try:
        with open(p, encoding="utf-8") as f:
            for i, line in enumerate(f):
                if i < 21:
                    preview.append(line.rstrip())
        with open(p, encoding="utf-8") as f:
            reader = _csv.DictReader(f)
            for row in reader:
                rows += 1
                t = row.get("Type", "")
                if t == "Movie":
                    movies += 1
                elif t == "TV":
                    tv_shows += 1
    except Exception:
        pass
    result: dict = {
        "exists": True,
        "size": stat.st_size,
        "rows": rows,
        "movies": movies,
        "tv_shows": tv_shows,
        "modified": stat.st_mtime,
        "preview": preview,
    }
    summary_p = DATA_DIR / "export_summary.json"
    if summary_p.exists():
        try:
            with open(summary_p, encoding="utf-8") as f:
                s = json.load(f)
                result["skipped_movies"] = s.get("skipped_movies", 0)
                result["skipped_shows"] = s.get("skipped_shows", 0)
                result["server"] = s.get("server")   # which server the last scan read
        except Exception:
            pass
    return result


# Canonical movie genres (display, Plex tag) and decade buckets.
# KEEP IN SYNC with generate_no_ai.py CANONICAL_GENRES / DECADE_RANGES.
CANONICAL_GENRES = [
    ("Comedy", "Comedy"), ("Action", "Action"), ("Horror", "Horror"),
    ("Sci-Fi", "Science Fiction"), ("Drama", "Drama"),
    ("Animation", "Animation"), ("Documentary", "Documentary"),
]
# Buckets start in the 1920s: a classic-film library contributed NOTHING to the
# decade facet when this began at 1970 — every pre-1970 title silently fell out of
# _decade_start and the user saw no decade channels for half their collection.
# Only decades that actually have titles are offered, so the extra buckets are free.
# Pre-1970 labels are spelled in full ("1950s") rather than "50s" — "20s" next to
# "2020s" would be genuinely ambiguous in a channel name. The 70s/80s/90s labels
# are left exactly as they were so existing channel names and saved planner state
# keep matching.
DECADE_BUCKETS = [
    ("1920s", 1920, 1929), ("1930s", 1930, 1939), ("1940s", 1940, 1949),
    ("1950s", 1950, 1959), ("1960s", 1960, 1969),
    ("70s", 1970, 1979), ("80s", 1980, 1989), ("90s", 1990, 1999),
    ("2000s", 2000, 2009), ("2010s", 2010, 2019), ("2020s", 2020, 2029),
]


# Planner v2 surface thresholds (min titles for a candidate to be offered).
COMBO_MIN = 6      # genre × decade
BLEND_MIN = 6      # genre ∩ genre
STUDIO_MIN = 4
DIRECTOR_MIN = 3
ACTOR_MIN = 4
TV_GENRE_MIN = 3
TV_MOVIE_MIX_MIN = 3  # minimum on each side for a cross-library mixed-genre candidate
NETWORK_MIN = 3    # minimum TV shows from a network for it to be offered
BLOCK_MIN = 3      # minimum programming-block members present in library
FRANCHISE_MIN = 2  # minimum library members for a TMDB collection to be offered
THEME_MIN = 4      # minimum library movies matching a themed keyword for it to be offered
COUNTRY_MIN = 3    # minimum movies for a country to appear in the facet
MOOD_MIN = 3       # minimum movies for a mood tag to appear in the facet
STYLE_MIN = 3      # minimum movies for a style tag to appear in the facet
ENTITY_CAP = 60    # cap each entity list; UI searches for the long tail


def _safe_int(val):
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _multi(val):
    return [x.strip() for x in (val or "").split("|") if x.strip()]


def _decade_start(year):
    for _, start, end in DECADE_BUCKETS:
        if year is not None and start <= year <= end:
            return start
    return None


@router.get("/pipeline/facets")
def library_facets(min_items: int = 5):
    """Library facets that drive the Planner v2 candidate list.

    One pass over the library file yields: genre counts (canonical always returned,
    'more' above min_items), decades present, genre×decade matrix and genre∩genre
    blend counts (movies, above COMBO_MIN/BLEND_MIN), stand-alone entity lists
    (studio/director/actor above their thresholds, capped), TV genre counts for
    blocks, and the marathon-eligible show count.
    """
    import csv as _csv
    from itertools import combinations
    p = channel_engine.library_csv(DATA_DIR)
    if not p.exists():
        return {"exists": False}

    DECADE_LABEL = {start: label for label, start, _ in DECADE_BUCKETS}
    genre_counts: dict[str, int] = {}
    decade_counts = {start: 0 for _, start, _ in DECADE_BUCKETS}
    studio_counts: dict[str, int] = {}
    director_counts: dict[str, int] = {}
    actor_counts: dict[str, int] = {}
    country_counts: dict[str, int] = {}
    mood_counts: dict[str, int] = {}
    style_counts: dict[str, int] = {}
    tv_genre_counts: dict[str, int] = {}
    movie_recs: list[tuple[list[str], int | None]] = []  # (genres, decade_start) for matrix/blends
    show_recs: list[dict] = []  # per-show marathon candidates
    tv_show_titles: list[str] = []  # TV show titles for TVmaze network lookup
    movies = tv = marathon = 0

    with open(p, encoding="utf-8") as f:
        for row in _csv.DictReader(f):
            t = row.get("Type", "")
            if t == "Movie":
                movies += 1
                genres = _multi(row.get("Genres"))
                for g in genres:
                    genre_counts[g] = genre_counts.get(g, 0) + 1
                ds = _decade_start(_safe_int(row.get("Year")))
                if ds is not None:
                    decade_counts[ds] += 1
                for s in _multi(row.get("Studio")):
                    studio_counts[s] = studio_counts.get(s, 0) + 1
                for d in _multi(row.get("Director")):
                    director_counts[d] = director_counts.get(d, 0) + 1
                for a in _multi(row.get("Actors")):
                    actor_counts[a] = actor_counts.get(a, 0) + 1
                for c in _multi(row.get("Country")):
                    country_counts[c] = country_counts.get(c, 0) + 1
                for m in _multi(row.get("Mood")):
                    mood_counts[m] = mood_counts.get(m, 0) + 1
                for st in _multi(row.get("Style")):
                    style_counts[st] = style_counts.get(st, 0) + 1
                movie_recs.append((genres, ds))
            elif t == "TV":
                tv += 1
                for g in _multi(row.get("Genres")):
                    tv_genre_counts[g] = tv_genre_counts.get(g, 0) + 1
                eps = _safe_int(row.get("Episodes")) or 0
                if eps >= 50:
                    marathon += 1
                title = row.get("Title", "")
                if title:
                    tv_show_titles.append(title)
                if title and eps >= 2:
                    show_recs.append({"title": title, "episodes": eps, "seasons": _safe_int(row.get("Seasons")) or 0})

    # Networks facet: derive from TVmaze cache (keyed by library signature).
    # If the cache is absent/stale (scan not done yet), return empty — the frontend
    # kicks the scan on Planner mount and shows a progress hint while it runs.
    sig = _library_signature()
    tvmaze_networks = _load_tvmaze_cache(DATA_DIR, sig)
    network_counts: dict[str, int] = {}
    if tvmaze_networks is not None:
        for title in tv_show_titles:
            net = tvmaze_networks.get(title)
            if net:
                network_counts[net] = network_counts.get(net, 0) + 1

    # Themes facet: derived from the F9 TMDB enrichment cache (no new TMDB calls).
    # Returns [] while the scan is running or if no cache exists yet — the frontend
    # reloads facets after the TMDB scan completes (same pattern as networks).
    enrichment_cache = _load_enrichment_cache(DATA_DIR, sig)
    themed_catalog = _load_themed_keywords()
    themes_facet: list[dict] = []
    if enrichment_cache is not None and themed_catalog:
        themes_facet = _themes_from_enrichment(enrichment_cache, themed_catalog)

    # Genre chips the UI offers: canonical (always) + 'more' above min_items.
    canonical_tags = {tag.lower() for _, tag in CANONICAL_GENRES}
    ci_counts = {tag.lower(): n for tag, n in genre_counts.items()}
    canonical = [
        {"display": disp, "tag": tag, "count": ci_counts.get(tag.lower(), 0)}
        for disp, tag in CANONICAL_GENRES
    ]
    more = sorted(
        ({"display": tag, "tag": tag, "count": n}
         for tag, n in genre_counts.items()
         if tag.lower() not in canonical_tags and n >= min_items),
        key=lambda x: (-x["count"], x["tag"].lower()),
    )
    shown = canonical + more
    display_of = {g["tag"]: g["display"] for g in shown}
    shown_tags = set(display_of)

    # Genre × decade matrix and genre ∩ genre blends, restricted to shown genres.
    gd_counts: dict[tuple[str, int], int] = {}
    pair_counts: dict[tuple[str, str], int] = {}
    for genres, ds in movie_recs:
        present = sorted({g for g in genres if g in shown_tags})
        if ds is not None:
            for g in present:
                gd_counts[(g, ds)] = gd_counts.get((g, ds), 0) + 1
        for a, b in combinations(present, 2):
            pair_counts[(a, b)] = pair_counts.get((a, b), 0) + 1

    genre_decade = sorted(
        ({"genre": g, "display": display_of[g], "decade_start": ds,
          "decade_label": DECADE_LABEL[ds], "count": n}
         for (g, ds), n in gd_counts.items() if n >= COMBO_MIN),
        key=lambda x: (x["decade_start"], -x["count"]),
    )
    blends = sorted(
        ({"genres": [a, b], "displays": [display_of[a], display_of[b]], "count": n}
         for (a, b), n in pair_counts.items() if n >= BLEND_MIN),
        key=lambda x: -x["count"],
    )

    def entity_list(counts, floor):
        return sorted(
            ({"value": v, "count": n} for v, n in counts.items() if v and n >= floor),
            key=lambda x: (-x["count"], x["value"].lower()),
        )[:ENTITY_CAP]

    decades = [
        {"label": label, "start": start, "end": end, "count": decade_counts[start]}
        for label, start, end in DECADE_BUCKETS if decade_counts[start] > 0
    ]
    tv_genres = sorted(
        ({"genre": g, "count": n} for g, n in tv_genre_counts.items() if n >= TV_GENRE_MIN),
        key=lambda x: (-x["count"], x["genre"].lower()),
    )
    marathons = sorted(show_recs, key=lambda s: -s["episodes"])

    # Cross-library genres: genres present in BOTH movies and TV above their respective floors.
    # Shape: [{"genre": "Comedy", "tv_count": N, "movie_count": M}] sorted by tv_count+movie_count desc.
    tv_movie_genres = sorted(
        (
            {"genre": g, "tv_count": tv_genre_counts[g], "movie_count": genre_counts.get(g, 0)}
            for g in tv_genre_counts
            if tv_genre_counts[g] >= TV_MOVIE_MIX_MIN and genre_counts.get(g, 0) >= TV_MOVIE_MIX_MIN
        ),
        key=lambda x: -(x["tv_count"] + x["movie_count"]),
    )

    return {
        "exists": True,
        "movies": movies,
        "tv_shows": tv,
        "marathon_count": marathon,
        "min_items": min_items,
        "genres": {"canonical": canonical, "more": more},
        "decades": decades,
        "genre_decade": genre_decade,
        "blends": blends,
        "studios": entity_list(studio_counts, STUDIO_MIN),
        "directors": entity_list(director_counts, DIRECTOR_MIN),
        "actors": entity_list(actor_counts, ACTOR_MIN),
        "tv_genres": tv_genres,
        "marathons": marathons,
        "tv_movie_genres": tv_movie_genres,
        "networks": entity_list(network_counts, NETWORK_MIN),
        "themes": themes_facet,
        "countries": entity_list(country_counts, COUNTRY_MIN),
        "moods": entity_list(mood_counts, MOOD_MIN),
        "styles": entity_list(style_counts, STYLE_MIN),
    }


@router.get("/pipeline/programming-blocks")
def get_programming_blocks():
    """Return programming-block catalog entries that have >= BLOCK_MIN shows in the library.

    Each returned block includes the subset of its `shows` list that are present
    in the TV library (case-insensitive title match) and a `present_count`.
    Blocks with fewer than BLOCK_MIN matches are omitted.

    The catalog is read from SCRIPTS_DIR/programming_blocks.json (repo root in dev,
    /app in Docker), matching how other root-level pure-data files are located.
    """
    import csv as _csv
    catalog_path = SCRIPTS_DIR / "programming_blocks.json"
    if not catalog_path.exists():
        raise HTTPException(404, "programming_blocks.json not found")
    with open(catalog_path, encoding="utf-8") as f:
        catalog = json.load(f)

    # Build a lower-cased set of TV show titles from the library.
    csv_path = channel_engine.library_csv(DATA_DIR)
    if not csv_path.exists():
        return []
    show_titles: dict[str, str] = {}  # lower → canonical title
    with open(csv_path, encoding="utf-8") as f:
        for row in _csv.DictReader(f):
            if row.get("Type") == "TV":
                t = row.get("Title", "")
                if t:
                    show_titles[t.lower()] = t

    results = []
    for block in catalog:
        present = [show_titles[s.lower()] for s in block.get("shows", []) if s.lower() in show_titles]
        if len(present) >= BLOCK_MIN:
            results.append({
                "name": block["name"],
                "era": block.get("era", ""),
                "network": block.get("network", ""),
                "shows": block.get("shows", []),
                "present_shows": present,
                "present_count": len(present),
            })
    return results


def _normalize_name(name: str) -> str:
    """Lower-case, strip punctuation/articles for de-dupe comparisons."""
    n = name.lower().strip()
    n = re.sub(r"['\"\-:,.]", "", n)
    for prefix in ("the ", "a ", "an "):
        if n.startswith(prefix):
            n = n[len(prefix):]
    return n.strip()


def _library_title_set(movies: list[dict], shows: list[dict]) -> dict[str, dict]:
    """Lower-cased title → row, for fast membership checks."""
    index: dict[str, dict] = {}
    for row in movies + shows:
        t = row.get("Title", "")
        if t:
            index[t.lower()] = row
    return index


def _library_signature() -> str:
    """Return a cheap fingerprint of the library file (mtime + size) for cache keying."""
    p = channel_engine.library_csv(DATA_DIR)
    try:
        st = p.stat()
        return f"{st.st_mtime:.0f}-{st.st_size}"
    except Exception:
        return "missing"


def _tmdb_get(path: str, api_key: str, timeout: int = 10):
    """Single TMDB API call. Raises on network / non-200 errors."""
    sep = "&" if "?" in path else "?"
    url = f"https://api.themoviedb.org/3{path}{sep}api_key={api_key}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _enrich_movie(movie_row: dict, tmdb_key: str) -> dict | None:
    """Fetch TMDB details (collection + keywords) for one library movie.

    Returns a dict:
        {"title": str, "year": int|None,
         "collection": {"id": int, "name": str} | None,
         "keywords": [{"id": int, "name": str}]}

    Returns None on any TMDB failure (caller skips the movie).
    """
    title = movie_row.get("Title", "")
    year = _safe_int(movie_row.get("Year"))
    if not title:
        return None
    try:
        params = urllib.parse.urlencode({"query": title})
        if year:
            params += f"&year={year}"
        search = _tmdb_get(f"/search/movie?{params}", tmdb_key, timeout=8)
        hits = search.get("results", [])
        if not hits:
            return {"title": title, "year": year, "collection": None, "keywords": []}
        movie_id = hits[0]["id"]
        detail = _tmdb_get(
            f"/movie/{movie_id}?append_to_response=keywords", tmdb_key, timeout=8
        )
        coll_raw = detail.get("belongs_to_collection")
        collection = (
            {"id": coll_raw["id"], "name": (coll_raw.get("name") or "").strip()}
            if coll_raw
            else None
        )
        kw_list = detail.get("keywords", {}).get("keywords", [])
        keywords = [{"id": kw["id"], "name": kw["name"]} for kw in kw_list if kw.get("id")]
        return {"title": title, "year": year, "collection": collection, "keywords": keywords}
    except Exception:
        return None


def _run_tmdb_enrichment_scan(data_dir: Path, movies: list[dict], tmdb_key: str, sig: str) -> None:
    """Background thread: enrich all library movies via TMDB with bounded concurrency.

    Writes data_dir/tmdb_enrichment.json when done (or partially on progress).
    Updates the module-level _tmdb_scan_state throughout.
    """
    global _tmdb_scan_state

    total = len(movies)
    with _tmdb_scan_lock:
        _tmdb_scan_state.update({"running": True, "scanned": 0, "total": total, "done": False, "sig": sig})

    enrichment: dict[str, dict] = {}  # title → enrichment record

    def _enrich_one(movie_row: dict) -> dict | None:
        return _enrich_movie(movie_row, tmdb_key)

    scanned = 0
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            futures = {pool.submit(_enrich_one, row): row for row in movies}
            for future in concurrent.futures.as_completed(futures):
                scanned += 1
                result = future.result()
                if result and result.get("title"):
                    enrichment[result["title"]] = result
                with _tmdb_scan_lock:
                    _tmdb_scan_state["scanned"] = scanned
    except Exception:
        pass

    # Write the enrichment cache.
    cache = {"sig": sig, "enrichment": enrichment}
    try:
        enrichment_path = data_dir / "tmdb_enrichment.json"
        enrichment_path.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass

    with _tmdb_scan_lock:
        _tmdb_scan_state.update({"running": False, "done": True, "scanned": scanned})


def _load_enrichment_cache(data_dir: Path, sig: str) -> dict[str, dict] | None:
    """Return the enrichment dict if the cache exists and matches sig; else None."""
    try:
        p = data_dir / "tmdb_enrichment.json"
        if not p.exists():
            return None
        cached = json.loads(p.read_text(encoding="utf-8"))
        if cached.get("sig") != sig:
            return None
        return cached.get("enrichment", {})
    except Exception:
        return None


# ── TVmaze per-show network helpers ──────────────────────────────────────────

def _tvmaze_get(path: str, timeout: int = 8):
    """Single TVmaze API call. Free, no API key required. Raises on network / non-200 errors."""
    url = f"https://api.tvmaze.com{path}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "Programmarr/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _lookup_show_network(title: str) -> str | None:
    """Look up a single TV show's network name from TVmaze.

    Returns the network name string (from network.name or webChannel.name),
    or None on any failure or if the show is not found.
    """
    try:
        encoded = urllib.parse.quote(title, safe="")
        data = _tvmaze_get(f"/singlesearch/shows?q={encoded}")
        # Prefer cable/broadcast network; fall back to streaming (webChannel).
        network = data.get("network") or {}
        web = data.get("webChannel") or {}
        name = (network.get("name") or web.get("name") or "").strip()
        return name if name else None
    except Exception:
        return None


def _run_tvmaze_scan(data_dir: Path, shows: list[dict], sig: str) -> None:
    """Background thread: look up every TV show's network from TVmaze with bounded concurrency.

    Writes data_dir/tvmaze_cache.json when done.
    Updates the module-level _tvmaze_scan_state throughout.
    """
    global _tvmaze_scan_state

    total = len(shows)
    with _tvmaze_scan_lock:
        _tvmaze_scan_state.update({"running": True, "scanned": 0, "total": total, "done": False, "sig": sig})

    networks: dict[str, str | None] = {}  # title → network name or null

    scanned = 0
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            futures = {pool.submit(_lookup_show_network, row.get("Title", "")): row for row in shows}
            for future in concurrent.futures.as_completed(futures):
                row = futures[future]
                title = row.get("Title", "")
                scanned += 1
                try:
                    result = future.result()
                except Exception:
                    result = None
                if title:
                    networks[title] = result
                with _tvmaze_scan_lock:
                    _tvmaze_scan_state["scanned"] = scanned
    except Exception:
        pass

    cache = {"sig": sig, "networks": networks}
    try:
        cache_path = data_dir / "tvmaze_cache.json"
        cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

    with _tvmaze_scan_lock:
        _tvmaze_scan_state.update({"running": False, "done": True, "scanned": scanned})


def _load_tvmaze_cache(data_dir: Path, sig: str) -> dict[str, str | None] | None:
    """Return the networks dict if the cache exists and matches sig; else None."""
    try:
        p = data_dir / "tvmaze_cache.json"
        if not p.exists():
            return None
        cached = json.loads(p.read_text(encoding="utf-8"))
        if cached.get("sig") != sig:
            return None
        return cached.get("networks", {})
    except Exception:
        return None


def _start_tvmaze_scan_impl(refresh: bool = False) -> dict:
    """Business logic for starting the TVmaze network scan.

    Mirrors _start_tmdb_scan_impl.  Returns immediately with {"running", "cached"}.
    """
    import csv as _csv

    csv_path = channel_engine.library_csv(DATA_DIR)
    if not csv_path.exists():
        return {"running": False, "cached": False, "reason": "no_csv"}

    sig = _library_signature()

    with _tvmaze_scan_lock:
        already_running = _tvmaze_scan_state["running"]
        scan_sig = _tvmaze_scan_state.get("sig")

    if already_running and scan_sig == sig and not refresh:
        return {"running": True, "cached": False}

    if not refresh and _load_tvmaze_cache(DATA_DIR, sig) is not None:
        with _tvmaze_scan_lock:
            _tvmaze_scan_state.update({"running": False, "done": True, "sig": sig})
        return {"running": False, "cached": True}

    # Load TV shows to scan.
    shows: list[dict] = []
    with open(csv_path, encoding="utf-8") as f:
        for row in _csv.DictReader(f):
            if row.get("Type") == "TV":
                shows.append(row)

    with _tvmaze_scan_lock:
        _tvmaze_scan_state.update({
            "running": True, "scanned": 0, "total": len(shows), "done": False, "sig": sig,
        })

    data_dir = DATA_DIR  # capture for the thread
    t = threading.Thread(
        target=_run_tvmaze_scan,
        args=(data_dir, shows, sig),
        daemon=True,
        name="tvmaze-network-scan",
    )
    t.start()

    return {"running": True, "cached": False}


@router.post("/pipeline/tvmaze-scan")
def start_tvmaze_scan(refresh: bool = Query(False)):
    """Start the TVmaze network scan in the background if not already cached/running.

    Returns immediately with {"running": bool, "cached": bool}.
    Pass ?refresh=1 to force a rescan even if the cache is valid.

    The scan fetches each TV show's network from TVmaze (free, no API key) using
    bounded concurrency (12 workers).  Progress is readable via
    GET /pipeline/tvmaze-scan/status.  The result is cached to data/tvmaze_cache.json
    keyed by the library signature.
    """
    return _start_tvmaze_scan_impl(refresh=bool(refresh))


@router.get("/pipeline/tvmaze-scan/status")
def tvmaze_scan_status():
    """Return the current TVmaze network scan progress.

    Response: {"running": bool, "scanned": int, "total": int, "done": bool}
    """
    with _tvmaze_scan_lock:
        return {
            "running": _tvmaze_scan_state["running"],
            "scanned": _tvmaze_scan_state["scanned"],
            "total": _tvmaze_scan_state["total"],
            "done": _tvmaze_scan_state["done"],
        }


# ── End TVmaze helpers ─────────────────────────────────────────────────────────


# ── Wikidata franchise helpers ────────────────────────────────────────────────
# Wikidata is the second franchise source, merged with TMDB.  It is the
# lowest-certainty source — all matching is conservative and every failure
# path degrades to TMDB-only results with no exception propagation.
#
# SPARQL approach:
#   1. Build a label→title map from all library titles (movies + TV shows).
#   2. Query Wikidata for items that carry wdt:P179 ("part of the series") or
#      wdt:P8345 ("media franchise"), filtering to films (wd:Q11424) and TV
#      series (wd:Q5398426).  The query is VALUES-driven so only labels that
#      exist in the library are sent — no full-dump scan.
#   3. Group results by (series/franchise entity, series label).
#   4. Accept a group ONLY when ≥ FRANCHISE_MIN distinct library titles match
#      AND each matched title maps unambiguously (1-to-1) to that series.
#      A title that matches multiple series is rejected for all of them.
#   5. Shape each accepted group as a franchise dict compatible with the TMDB
#      format: {"name", "source": "wikidata", "members": [{title, year, type}]}.
#
# Limitations acknowledged:
#   - Label matching is case-insensitive exact; variant titles (subtitles, "The"
#     placement) will miss.  This is intentional — precision over recall.
#   - Year matching is used when available to reduce false positives on common
#     short titles (e.g. "It").
#   - The SPARQL query has a hard 20-second timeout and is wrapped in try/except;
#     any failure returns an empty list immediately.

_WIKIDATA_SPARQL_URL = "https://query.wikidata.org/sparql"
_WIKIDATA_USER_AGENT = (
    "Programmarr/1.0 (https://github.com/Fatman032/programmarr; "
    "franchise enrichment; contact via GitHub issues)"
)
# Wikidata SPARQL batch size: send at most this many VALUES per query to avoid
# hitting the query-complexity limit or 30s query timeout.
_WIKIDATA_BATCH_SIZE = 50


def _wikidata_sparql(query: str, timeout: int = 20) -> dict:
    """Execute a Wikidata SPARQL query and return the parsed JSON response.

    Raises on any network or HTTP error — callers must catch.
    Wikidata requires a descriptive User-Agent; we set one.
    """
    params = urllib.parse.urlencode({"query": query, "format": "json"})
    url = f"{_WIKIDATA_SPARQL_URL}?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/sparql-results+json",
            "User-Agent": _WIKIDATA_USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _wikidata_franchise_batch(
    labels: list[str],
    label_to_rows: dict[str, list[dict]],
) -> dict[str, dict]:
    """Query Wikidata for franchise/series membership for a batch of title labels.

    Returns: series_name → {"name": str, "member_titles": set[str]}
    where member_titles are library titles (canonical case from label_to_rows)
    that Wikidata grouped into the same series/franchise.

    Conservative matching rules applied here:
      - Only films (wd:Q11424) and TV series (wd:Q5398426) are considered.
      - A library title is accepted for a series only when it maps 1-to-1
        (same label appearing in multiple series is rejected for all).
      - Year cross-check: when the Wikidata item has a year and the library
        row has a year, they must match within ±1 to guard against title
        collisions on common short names.
    """
    if not labels:
        return {}

    # Build a VALUES clause with quoted, escaped labels.
    def _esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"')

    values_list = " ".join(f'"{_esc(lbl)}"@en' for lbl in labels)
    query = f"""
SELECT ?item ?itemLabel ?seriesLabel ?seriesYear ?itemYear WHERE {{
  VALUES ?titleLabel {{ {values_list} }}
  ?item rdfs:label ?titleLabel .
  ?item wikibase:sitelinks/schema:about ?_ .
  {{
    ?item wdt:P31 wd:Q11424 .
  }} UNION {{
    ?item wdt:P31 wd:Q5398426 .
  }}
  {{
    ?item wdt:P179 ?series .
  }} UNION {{
    ?item wdt:P8345 ?series .
  }}
  ?series rdfs:label ?seriesLabel .
  FILTER(LANG(?seriesLabel) = "en")
  OPTIONAL {{ ?series wdt:P571 ?seriesYear . }}
  OPTIONAL {{ ?item  wdt:P577 ?itemDate  . }}
  BIND(SUBSTR(STR(?itemDate), 1, 4) AS ?itemYear)
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en" . }}
}}
LIMIT 500
"""
    try:
        data = _wikidata_sparql(query, timeout=20)
    except Exception:
        return {}

    bindings = data.get("results", {}).get("bindings", [])

    # label_lower → set of series labels it appeared in
    # used to detect ambiguous titles (one label → multiple series → reject)
    label_to_series: dict[str, set[str]] = {}
    series_to_members: dict[str, dict] = {}  # series_label → {name, members: {label: year_ok}}

    for b in bindings:
        item_label_raw = b.get("itemLabel", {}).get("value", "")
        series_label = b.get("seriesLabel", {}).get("value", "").strip()
        item_year_str = b.get("itemYear", {}).get("value", "")
        if not item_label_raw or not series_label:
            continue

        item_label_lower = item_label_raw.lower()
        # Only process labels that appear in our library set
        if item_label_lower not in {lbl.lower() for lbl in labels}:
            continue

        # Year cross-check: if both Wikidata and library have a year, they must
        # be within ±1 (handles films released near year-end on different sides).
        wd_year = None
        try:
            wd_year = int(item_year_str[:4]) if len(item_year_str) >= 4 else None
        except (ValueError, TypeError):
            pass

        lib_rows = label_to_rows.get(item_label_lower, [])
        if wd_year is not None and lib_rows:
            lib_year = None
            for row in lib_rows:
                y = _safe_int(row.get("Year"))
                if y is not None:
                    lib_year = y
                    break
            if lib_year is not None and abs(wd_year - lib_year) > 1:
                continue  # year mismatch — reject this pairing

        if item_label_lower not in label_to_series:
            label_to_series[item_label_lower] = set()
        label_to_series[item_label_lower].add(series_label)

        if series_label not in series_to_members:
            series_to_members[series_label] = {"name": series_label, "members": {}}
        series_to_members[series_label]["members"][item_label_lower] = item_label_raw

    # Reject any label that maps to multiple series (ambiguous).
    ambiguous = {lbl for lbl, series_set in label_to_series.items() if len(series_set) > 1}
    for series_info in series_to_members.values():
        for amb in ambiguous:
            series_info["members"].pop(amb, None)

    return series_to_members


def _run_wikidata_franchise_scan(
    data_dir: Path,
    movies: list[dict],
    shows: list[dict],
    sig: str,
) -> None:
    """Background thread: query Wikidata for franchise memberships.

    Writes data_dir/wikidata_cache.json when done (or on any error — writes
    empty/partial result so the cache key is set and we don't re-scan on every
    request).  Always defensive: never raises.
    """
    global _wikidata_scan_state

    with _wikidata_scan_lock:
        _wikidata_scan_state.update({"running": True, "done": False, "sig": sig})

    franchises: list[dict] = []
    try:
        # Build label → list of library rows map (lower-cased key).
        # Includes both movies and TV shows — Wikidata franchises span both.
        label_to_rows: dict[str, list[dict]] = {}
        for row in movies + shows:
            t = row.get("Title", "").strip()
            if t:
                key = t.lower()
                if key not in label_to_rows:
                    label_to_rows[key] = []
                label_to_rows[key].append(row)

        all_labels = list(label_to_rows.keys())  # unique lower-cased titles

        # Process in batches to avoid SPARQL complexity limits.
        # Use canonical (original-case) labels from the first matching row.
        canonical_label: dict[str, str] = {
            lbl: label_to_rows[lbl][0].get("Title", lbl) for lbl in all_labels
        }

        merged_series: dict[str, dict] = {}  # series_label → {name, members: {lbl: raw_label}}
        # Track globally which labels appear in multiple series across all batches,
        # so cross-batch ambiguity is also rejected.
        global_label_to_series: dict[str, set[str]] = {}

        for i in range(0, len(all_labels), _WIKIDATA_BATCH_SIZE):
            batch = all_labels[i: i + _WIKIDATA_BATCH_SIZE]
            batch_canonical = [canonical_label[lbl] for lbl in batch]
            batch_result = _wikidata_franchise_batch(batch_canonical, label_to_rows)
            for series_label, series_info in batch_result.items():
                if series_label not in merged_series:
                    merged_series[series_label] = {
                        "name": series_info["name"],
                        "members": {},
                    }
                for lbl, raw in series_info["members"].items():
                    merged_series[series_label]["members"][lbl] = raw
                    if lbl not in global_label_to_series:
                        global_label_to_series[lbl] = set()
                    global_label_to_series[lbl].add(series_label)

        # Global ambiguity pass: a label found in 2+ series → reject from all.
        globally_ambiguous = {
            lbl for lbl, series_set in global_label_to_series.items() if len(series_set) > 1
        }
        for series_info in merged_series.values():
            for amb in globally_ambiguous:
                series_info["members"].pop(amb, None)

        # Build franchise list: series with >= FRANCHISE_MIN library members.
        for series_label, series_info in merged_series.items():
            member_map = series_info["members"]
            if len(member_map) < FRANCHISE_MIN:
                continue
            members: list[dict] = []
            for lbl, raw_title in member_map.items():
                # Use canonical library title (prefer original case from library).
                lib_title = canonical_label.get(lbl, raw_title)
                # Find year from library row.
                year = None
                for row in label_to_rows.get(lbl, []):
                    y = _safe_int(row.get("Year"))
                    if y is not None:
                        year = y
                        break
                # Determine type from library.
                row_type = "Movie"
                for row in label_to_rows.get(lbl, []):
                    if row.get("Type") == "TV":
                        row_type = "TV"
                        break
                members.append({"title": lib_title, "year": year, "type": row_type})

            members.sort(key=lambda m: (m["year"] or 9999, m["title"]))
            franchises.append({
                "name": series_info["name"],
                "source": "wikidata",
                "members": members,
            })

        franchises.sort(key=lambda fr: -len(fr["members"]))
    except Exception as exc:
        # Any unexpected failure → log and return empty; never crash.
        print(f"[wikidata] franchise scan error: {exc}", flush=True)
        franchises = []

    cache = {"sig": sig, "franchises": franchises}
    try:
        cache_path = data_dir / "wikidata_cache.json"
        cache_path.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass

    with _wikidata_scan_lock:
        _wikidata_scan_state.update({"running": False, "done": True})


def _load_wikidata_cache(data_dir: Path, sig: str) -> list[dict] | None:
    """Return the Wikidata franchise list if the cache exists and matches sig; else None."""
    try:
        p = data_dir / "wikidata_cache.json"
        if not p.exists():
            return None
        cached = json.loads(p.read_text(encoding="utf-8"))
        if cached.get("sig") != sig:
            return None
        return cached.get("franchises", [])
    except Exception:
        return None


def _start_wikidata_scan_impl(
    data_dir: Path,
    movies: list[dict],
    shows: list[dict],
    sig: str,
    refresh: bool = False,
) -> None:
    """Kick off a background Wikidata franchise scan if needed.

    Called from _start_tmdb_scan_impl (after TMDB finishes) and from
    get_franchises when no cache exists.  No-ops when already running,
    cache valid, or library is empty.  Never raises.
    """
    try:
        with _wikidata_scan_lock:
            already_running = _wikidata_scan_state["running"]
            scan_sig = _wikidata_scan_state.get("sig")

        if already_running and scan_sig == sig and not refresh:
            return
        if not refresh and _load_wikidata_cache(data_dir, sig) is not None:
            with _wikidata_scan_lock:
                _wikidata_scan_state.update({"running": False, "done": True, "sig": sig})
            return
        if not movies and not shows:
            return

        with _wikidata_scan_lock:
            _wikidata_scan_state.update({"running": True, "done": False, "sig": sig})

        t = threading.Thread(
            target=_run_wikidata_franchise_scan,
            args=(data_dir, movies, shows, sig),
            daemon=True,
            name="wikidata-franchise-scan",
        )
        t.start()
    except Exception:
        pass  # defensive — never let a scan-start failure propagate


def _merge_franchises(tmdb: list[dict], wikidata: list[dict]) -> list[dict]:
    """Merge TMDB and Wikidata franchise lists, de-duplicating by normalized name.

    TMDB is authoritative: if a name normalizes to the same key as a TMDB franchise,
    the TMDB entry wins (members from Wikidata are NOT merged in — TMDB's collection
    data is more precise).  Wikidata-only entries are appended after TMDB entries.
    Final sort: by member count descending.
    """
    seen: set[str] = set()
    result: list[dict] = []

    for fr in tmdb:
        norm = _normalize_name(fr["name"])
        if norm not in seen:
            seen.add(norm)
            result.append(fr)

    for fr in wikidata:
        norm = _normalize_name(fr["name"])
        if norm not in seen:
            seen.add(norm)
            result.append(fr)

    result.sort(key=lambda fr: -len(fr["members"]))
    return result


# ── End Wikidata helpers ───────────────────────────────────────────────────────


def _load_themed_keywords() -> list[dict]:
    """Load the curated themed-keyword catalog from SCRIPTS_DIR/themed_keywords.json.

    Each entry: {"name": str, "keyword_ids": [int, ...]}
    Returns [] if the file is absent or malformed.
    """
    try:
        p = SCRIPTS_DIR / "themed_keywords.json"
        if not p.exists():
            return []
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []


def _themes_from_enrichment(enrichment: dict[str, dict], catalog: list[dict]) -> list[dict]:
    """Compute theme facets from the TMDB enrichment cache.

    For each catalog theme, count library movies whose enrichment keywords contain
    ANY of the theme's keyword_ids.  Returns themes with count >= THEME_MIN,
    sorted by count descending, each entry {"name": str, "count": int,
    "keyword_ids": [int, ...], "titles": [str, ...]}.

    No TMDB calls — reads only the local enrichment cache built by F9.
    """
    results: list[dict] = []
    for theme in catalog:
        name = theme.get("name", "")
        kw_ids = set(theme.get("keyword_ids", []))
        if not name or not kw_ids:
            continue
        matched_titles: list[str] = []
        for title, record in enrichment.items():
            movie_kw_ids = {kw["id"] for kw in record.get("keywords", []) if kw.get("id")}
            if movie_kw_ids & kw_ids:
                matched_titles.append(title)
        if len(matched_titles) >= THEME_MIN:
            results.append({
                "name": name,
                "count": len(matched_titles),
                "keyword_ids": list(kw_ids),
                "titles": sorted(matched_titles),
            })
    results.sort(key=lambda t: (-t["count"], t["name"].lower()))
    return results


def _franchises_from_enrichment(enrichment: dict[str, dict]) -> list[dict]:
    """Derive franchise candidates from the TMDB enrichment cache.

    Groups library movies by TMDB belongs_to_collection, filters to
    FRANCHISE_MIN members, de-dupes by normalized name, sorts by member count desc.
    """
    collection_buckets: dict[int, dict] = {}  # collection_id → {name, members}

    for title, record in enrichment.items():
        coll = record.get("collection")
        if not coll:
            continue
        coll_id = coll.get("id")
        coll_name = (coll.get("name") or "").strip()
        if not coll_id or not coll_name:
            continue
        year = record.get("year")
        if coll_id not in collection_buckets:
            collection_buckets[coll_id] = {"name": coll_name, "members": []}
        collection_buckets[coll_id]["members"].append({
            "title": title,
            "year": year,
            "type": "Movie",
        })

    franchises: list[dict] = []
    seen_norm: set[str] = set()
    for coll_info in collection_buckets.values():
        members = coll_info["members"]
        if len(members) < FRANCHISE_MIN:
            continue
        norm = _normalize_name(coll_info["name"])
        if norm in seen_norm:
            continue
        seen_norm.add(norm)
        members.sort(key=lambda m: (m["year"] or 9999, m["title"]))
        franchises.append({"name": coll_info["name"], "source": "tmdb", "members": members})

    franchises.sort(key=lambda fr: -len(fr["members"]))
    return franchises


def _start_tmdb_scan_impl(refresh: bool = False) -> dict:
    """Business logic for starting the TMDB enrichment scan.

    Separated from the FastAPI route so it can be called directly in tests without
    FastAPI's Query(...) wrapping the default parameter value.

    Also kicks off the Wikidata franchise scan in parallel (it runs independently of
    the TMDB key requirement, so keyless users still get Wikidata franchises).
    """
    import csv as _csv

    csv_path = channel_engine.library_csv(DATA_DIR)
    if not csv_path.exists():
        return {"running": False, "cached": False, "reason": "no_csv"}

    sig = _library_signature()

    # Load all library rows once; TMDB needs movies, Wikidata needs both.
    movies: list[dict] = []
    shows: list[dict] = []
    with open(csv_path, encoding="utf-8") as f:
        for row in _csv.DictReader(f):
            if row.get("Type") == "Movie":
                movies.append(row)
            elif row.get("Type") == "TV":
                shows.append(row)

    data_dir = DATA_DIR  # capture for threads (DATA_DIR may be monkeypatched in tests)

    # ── Wikidata: always kick off regardless of TMDB key ──────────────────────
    _start_wikidata_scan_impl(data_dir, movies, shows, sig, refresh=refresh)

    # ── TMDB: requires an API key ─────────────────────────────────────────────
    cfg = _load_config()
    tmdb_key = cfg.get("tmdb_api_key", "").strip()
    if not tmdb_key:
        return {"running": False, "cached": False, "reason": "no_tmdb_key"}

    with _tmdb_scan_lock:
        already_running = _tmdb_scan_state["running"]
        scan_sig = _tmdb_scan_state.get("sig")

    if already_running and scan_sig == sig and not refresh:
        return {"running": True, "cached": False}

    # Check cache validity.
    if not refresh and _load_enrichment_cache(data_dir, sig) is not None:
        with _tmdb_scan_lock:
            _tmdb_scan_state.update({"running": False, "done": True, "sig": sig})
        return {"running": False, "cached": True}

    # Reset state and kick off the background TMDB scan.
    with _tmdb_scan_lock:
        _tmdb_scan_state.update({
            "running": True, "scanned": 0, "total": len(movies), "done": False, "sig": sig,
        })

    t = threading.Thread(
        target=_run_tmdb_enrichment_scan,
        args=(data_dir, movies, tmdb_key, sig),
        daemon=True,
        name="tmdb-enrichment-scan",
    )
    t.start()

    return {"running": True, "cached": False}


@router.post("/pipeline/tmdb-scan")
def start_tmdb_scan(refresh: bool = Query(False)):
    """Start the TMDB enrichment scan in the background if not already cached/running.

    Returns immediately with {"running": bool, "cached": bool}.
    Pass ?refresh=1 to force a rescan even if the cache is valid.

    The scan fetches TMDB movie details (belongs_to_collection + keywords) for every
    movie in the library file using bounded concurrency (12 workers).  Progress is
    readable via GET /pipeline/tmdb-scan/status.  The result is cached to
    data/tmdb_enrichment.json keyed by the library signature.
    """
    return _start_tmdb_scan_impl(refresh=bool(refresh))


@router.get("/pipeline/tmdb-scan/status")
def tmdb_scan_status():
    """Return the current TMDB enrichment scan progress.

    Response: {"running": bool, "scanned": int, "total": int, "done": bool}
    """
    with _tmdb_scan_lock:
        return {
            "running": _tmdb_scan_state["running"],
            "scanned": _tmdb_scan_state["scanned"],
            "total": _tmdb_scan_state["total"],
            "done": _tmdb_scan_state["done"],
        }


@router.get("/pipeline/franchises")
def get_franchises(refresh: bool = False):
    """Return franchise candidates from TMDB (F9) and Wikidata (F13), merged.

    Each entry: {"name", "source": "tmdb"|"wikidata", "members": [{"title","year","type"}]}

    TMDB entries derive from belongs_to_collection via the enrichment scan
    (requires tmdb_api_key).  Wikidata entries come from P179/P8345 SPARQL queries
    (no key required) — keyless users still see Wikidata franchises.

    This endpoint is FAST — both sources read from their respective caches.
    Returns [] only when BOTH caches are absent (scans not yet done).

    Pass ?refresh=1 to trigger a fresh rescan of both sources.
    """
    csv_path = channel_engine.library_csv(DATA_DIR)
    if not csv_path.exists():
        return []

    sig = _library_signature()

    if refresh:
        # Delegate to the combined scan impl (fire and forget); don't block here.
        _start_tmdb_scan_impl(refresh=True)

    # ── TMDB franchises (requires API key + enrichment cache) ─────────────────
    cfg = _load_config()
    tmdb_key = cfg.get("tmdb_api_key", "").strip()
    tmdb_franchises: list[dict] = []
    if tmdb_key:
        enrichment = _load_enrichment_cache(DATA_DIR, sig)
        if enrichment is not None:
            tmdb_franchises = _franchises_from_enrichment(enrichment)

    # ── Wikidata franchises (no key required) ─────────────────────────────────
    # On first call without a Wikidata cache, kick off the scan lazily.
    # (Normally started by POST /pipeline/tmdb-scan on Planner mount, but this
    # covers the keyless path where tmdb-scan returns early without starting it.)
    wikidata_franchises = _load_wikidata_cache(DATA_DIR, sig)
    if wikidata_franchises is None:
        # No cache yet — try to start a scan if not already running.
        import csv as _csv
        movies: list[dict] = []
        shows: list[dict] = []
        try:
            with open(csv_path, encoding="utf-8") as f:
                for row in _csv.DictReader(f):
                    if row.get("Type") == "Movie":
                        movies.append(row)
                    elif row.get("Type") == "TV":
                        shows.append(row)
        except Exception:
            pass
        _start_wikidata_scan_impl(DATA_DIR, movies, shows, sig)
        wikidata_franchises = []

    return _merge_franchises(tmdb_franchises, wikidata_franchises)


ANCHOR = "## Channel Numbering Scheme"
TYPE_LABELS = {
    "marathons": "TV Marathons", "tv_blocks": "TV Blocks", "movies": "Movie channels",
    "franchise": "Franchise series", "specialty": "Specialty channels",
}

# Per-category prose for the LLM prompt's numbering guidance section.
_BLOCK_DESC = {
    "marathon":          "TV Marathons — 24/7 single-show loops (needs 50+ episodes to qualify)",
    "tv_block":          "TV Blocks — themed multi-show rotations (era blocks, genre blocks, etc.)",
    "tv_movie_mix":      "TV & Movie Mix — mixed-genre channels spanning both shows and films",
    "movie":             "Movie Channels — genre and decade-based pools",
    "entity":            "Studios / Directors / Actors — curated by creator or studio",
    "network":           "Networks — all shows from a single network (HBO, NBC, etc.)",
    "programming_block": "Classic TV Blocks — historical programming lineups (TGIF, Must See TV, etc.)",
    "franchise":         "Franchise & Curated Series — ordered collections (film series in release order, etc.)",
    "specialty":         "Specialty — single-movie loops, holiday, niche themes",
}
# Matches the ordered category list under "## Channel Numbering Scheme" in PROMPT.md,
# regardless of the numbers/labels in it. PROMPT.md's static list is only the default;
# this is what rewrites it to the user's configured channel_order.
_SCHEME_BULLETS_RE = re.compile(
    r"^(?:\d+\. \*\*[^\n]*\n)+", re.MULTILINE
)


def _read_prompt_source() -> str:
    for candidate in [DATA_DIR / "PROMPT.md", SCRIPTS_DIR / "PROMPT.md"]:
        if candidate.exists():
            return candidate.read_text(encoding="utf-8")
    raise HTTPException(404, "PROMPT.md not found")


def _strip_meta(content: str) -> str:
    """Drop the human-facing meta header above the first '---' separator line.

    Those lines (model recommendation, attach-vs-paste guidance) belong in the UI
    walkthrough, not the copied prompt. The CLI still reads the full file directly.
    """
    lines = content.splitlines()
    for i, ln in enumerate(lines):
        if ln.strip() == "---":
            return "\n".join(lines[i + 1:]).lstrip("\n")
    return content


def _regen_numbering_scheme(content: str, start: int) -> str:
    """Rewrite PROMPT.md's numbering bullets + example numbers from the live layout.

    Channel numbers are assigned sequentially tight-packed in category order (no
    fixed sizes).  We produce a representative example using one channel per
    non-empty category so the LLM sees realistic numbers.  PROMPT.md's static text
    is only the default (used verbatim by the CLI).
    """
    cfg_order = channel_blocks.resolve_order(_load_config().get("channel_order"))
    # One representative channel per category to show the packing.
    example_counts = {k: 1 for k in cfg_order}
    numbers = channel_blocks.assign_numbers(cfg_order, example_counts, start)
    bullets = "\n".join(
        f"- **{numbers[k][0]}+**: {_BLOCK_DESC.get(k, channel_blocks.BLOCK_LABELS.get(k, k))}"
        for k in cfg_order if k in numbers
    )
    content, _n = _SCHEME_BULLETS_RE.subn(bullets + "\n", content, count=1)
    if not _n:
        # A silent no-op here means the LLM is told the DEFAULT order while the user
        # configured a different one - exactly the drift this function exists to stop.
        print("WARNING: PROMPT.md numbering-scheme list not found; "
              "channel_order is not being reflected in the prompt.")
    # Update JSONL example numbers using the first three occupied positions.
    occupied = [numbers[k][0] for k in cfg_order if k in numbers]
    if len(occupied) >= 1:
        content = content.replace('"number": 10,', f'"number": {occupied[0]},')
    if len(occupied) >= 2:
        content = content.replace('"number": 20,', f'"number": {occupied[1]},')
    if len(occupied) >= 3:
        content = content.replace('"number": 30,', f'"number": {occupied[2]},')
    return content


def _apply_target_prefs_start(content: str, target: str, preferences: str, start: int) -> str:
    if target:
        content = content.replace("{TARGET}", target)
    if preferences:
        inj = (
            "\n## User Preferences\n\n"
            "The user has specifically requested the following channels or themes. "
            "Treat these as high-priority — if the library has enough content to support them, "
            "they must appear in the output:\n\n"
            f"{preferences}\n"
        )
        content = content.replace(ANCHOR, inj + "\n" + ANCHOR)
    return _regen_numbering_scheme(content, start)


@router.get("/pipeline/prompt")
def get_prompt(target: str = "", preferences: str = "", start: int = 10):
    # Legacy GET: full file (meta included), used by the current Run UI. Kept
    # intact so the live UI isn't degraded before the new flow (PR2) ships.
    content = _apply_target_prefs_start(_read_prompt_source(), target, preferences, start)
    return {"content": content}


class PromptOptions(BaseModel):
    target: str = ""
    preferences: str = ""
    start: int = 10
    include_genres: list[str] = []
    exclude_genres: list[str] = []
    include_decades: list[str] = []   # labels, e.g. "90s"
    exclude_decades: list[str] = []
    include_types: list[str] = []     # marathons, tv_blocks, movies, franchise, specialty
    exclude_types: list[str] = []


def _what_to_build(opts: "PromptOptions") -> str:
    def line(prefix, items, labels=None):
        if not items:
            return None
        names = [labels.get(i, i) if labels else i for i in items]
        return f"- {prefix}: {', '.join(names)}"

    inc = [x for x in (
        line("Channel types", opts.include_types, TYPE_LABELS),
        line("Movie genres", opts.include_genres),
        line("Decades", opts.include_decades),
    ) if x]
    exc = [x for x in (
        line("Channel types", opts.exclude_types, TYPE_LABELS),
        line("Movie genres", opts.exclude_genres),
        line("Decades", opts.exclude_decades),
    ) if x]
    if not inc and not exc:
        return ""

    s = "\n## What To Build\n\n"
    if inc:
        s += "Definitely include channels for these when the library has enough content:\n"
        s += "\n".join(inc) + "\n\n"
    if exc:
        s += "Do NOT create any channels for these:\n"
        s += "\n".join(exc) + "\n\n"
    s += (
        "Beyond the must-include list above, you are encouraged to create additional "
        "themed channels you discover in the library — franchises, directors, sub-genres, "
        "holiday blocks, and other clusters. Surprising, well-curated channels are welcome, "
        "as long as they don't fall under the 'do not create' list.\n"
    )
    return s


@router.post("/pipeline/prompt")
def build_prompt(opts: PromptOptions = PromptOptions()):
    # New flow: meta stripped (UI carries that guidance) + toggle-driven What To Build.
    content = _strip_meta(_read_prompt_source())
    wtb = _what_to_build(opts)
    if wtb:
        content = content.replace(ANCHOR, wtb + "\n" + ANCHOR)
    content = _apply_target_prefs_start(content, opts.target, opts.preferences, opts.start)
    return {"content": content}


@router.post("/pipeline/validate")
async def validate(
    file: Optional[UploadFile] = File(None),
    content: Optional[str] = Form(None),
    append: bool = Form(False),
):
    if file:
        raw = (await file.read()).decode("utf-8", errors="replace")
    elif content:
        raw = content
    else:
        raise HTTPException(400, "Provide file or content")

    try:
        data = json.loads(raw)
        if isinstance(data, list):
            data = {"channels": data, "orphaned": [], "suggested_channels": []}
        elif not (isinstance(data, dict) and "channels" in data):
            raise ValueError("not a channel dict")
    except Exception:
        channels = []
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                    if "number" in obj:
                        channels.append(obj)
                except Exception:
                    pass
        if not channels:
            return {"ok": False, "error": "No valid channel objects found"}
        data = {"channels": channels, "orphaned": [], "suggested_channels": []}

    new_channels = data.get("channels", [])
    if append:
        # Merge AI-discovered channels on top of the in-progress draft lineup,
        # renumbering any collisions to the next free slot so nothing is overwritten.
        existing = {"channels": [], "orphaned": [], "suggested_channels": []}
        cpath = DATA_DIR / "channels.draft.json"
        if cpath.exists():
            with open(cpath, encoding="utf-8") as f:
                existing = json.load(f)
        kept = existing.get("channels", [])
        used = {c.get("number") for c in kept}
        seen_names = {(c.get("name") or "").strip().lower() for c in kept}
        next_free = (max(used) + 1) if used else 1
        added = 0
        skipped_dupes = 0
        for ch in new_channels:
            # Skip anything we already have by name (case-insensitive) — re-running the
            # AI step shouldn't stack a second "Time Travel" channel.
            nm = (ch.get("name") or "").strip().lower()
            if nm and nm in seen_names:
                skipped_dupes += 1
                continue
            n = ch.get("number")
            if n in used or n is None:
                while next_free in used:
                    next_free += 1
                ch["number"] = next_free
            used.add(ch["number"])
            seen_names.add(nm)
            next_free = max(next_free, ch["number"] + 1)
            kept.append(ch)
            added += 1
        existing["channels"] = sorted(kept, key=lambda c: c.get("number", 0))
        data = existing
        channel_tags.tag(data, _load_config())
        with open(cpath, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        return {"ok": True, "count": len(data["channels"]), "added": added,
                "skipped_dupes": skipped_dupes, "channels": data["channels"]}

    channel_tags.tag(data, _load_config())
    with open(DATA_DIR / "channels.draft.json", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

    return {"ok": True, "count": len(new_channels), "channels": new_channels}


class DiscoverOptions(BaseModel):
    discover: bool = True
    curate_pools: list[str] = []  # human descriptions of broad pools to split by tone


@router.post("/pipeline/discover-prompt")
def discover_prompt(opts: DiscoverOptions = DiscoverOptions()):
    """Build the AI-extras prompt, seeded with the existing (deterministic) lineup.

    Two jobs the AI can be asked to do, depending on `opts`:
      - curate_pools: replace a broad pool (e.g. "Comedy") with several tonally-coherent
        channels, or trim to a best-of — what genre tags can't express.
      - discover: suggest ADDITIONAL themed channels that don't duplicate the lineup.
    New channels are numbered from the next free channel up; the merge step renumbers
    any collisions anyway.
    """
    existing: list[dict] = []
    cpath = DATA_DIR / "channels.draft.json"
    if cpath.exists():
        try:
            with open(cpath, encoding="utf-8") as f:
                existing = json.load(f).get("channels", [])
        except Exception:
            existing = []
    maxnum = max((c.get("number", 0) for c in existing), default=9)
    start = maxnum + 1
    listing = "\n".join(
        f'- #{c.get("number")} {c.get("name")}'
        for c in sorted(existing, key=lambda c: c.get("number", 0))
    ) or "(none yet)"

    parts = [
        "You are a TV channel programmer. The user has a self-hosted media library "
        "(attached as library.csv) and has ALREADY built these channels:\n\n"
        f"{listing}",
        "Use ONLY exact titles from the attached library.csv. Do not invent titles "
        "or duplicate the channels above. Each channel you output needs at least 4 fitting titles.",
    ]

    if opts.curate_pools:
        pool_lines = "\n".join(f"- {p}" for p in opts.curate_pools)
        parts.append(
            "## Curate these pools by tone\n\n"
            "Each pool below is too broad to feel hand-programmed — a single 'Comedy' channel "
            "lurches from gross-out to rom-com. For EACH pool, replace it with 2–4 tighter "
            "channels grouped by tone/mood/vibe so titles flow without jarring transitions "
            "(e.g. split Comedy into 'Feel-Good Comedies', 'Raunchy Comedies', 'Dark Comedies'; "
            "or trim to a tight best-of). Only use titles that match that pool's described filter.\n\n"
            f"{pool_lines}"
        )

    if opts.discover:
        parts.append(
            "## Discover additional channels\n\n"
            "Suggest ADDITIONAL themed channels that plain genre/decade filters miss — e.g. "
            "Heist Films, Courtroom Dramas, Road Trip Movies, Time Travel, Mind-Benders, "
            "Feel-Good Rainy Day, Whodunits, Coming-of-Age, Holiday/Christmas, Sports Underdogs."
        )

    parts.append(
        f"Number every new channel sequentially starting at {start}. Output one channel per "
        "line as a JSON object (JSONL) — no commentary, no markdown fences, just one {...} per line:\n"
        f'{{"number": {start}, "name": "Feel-Good Comedies", "shuffle": "shuffle", "content": ["Groundhog Day", "Elf", "School of Rock"]}}'
    )

    return {"content": "\n\n".join(parts) + "\n", "start": start, "existing_count": len(existing)}


# ── Planner v2: deterministic candidate composition ──────────────────────────────

class CandidateSpec(BaseModel):
    kind: str  # genre | genre_decade | blend | studio | director | actor | tv_genre | marathon | network | programming_block | theme | country | mood | style
    name: Optional[str] = None
    genre: Optional[str] = None
    genres: Optional[list[str]] = None
    decade_start: Optional[int] = None
    value: Optional[str] = None        # studio/director/actor/network name, or marathon show title
    titles: Optional[list[str]] = None  # programming_block: resolved member titles present in library
    shuffle: Optional[str] = None      # override; else category default
    live: bool = False                 # franchise only: emit identity ref instead of static titles


class ComposeRequest(BaseModel):
    specs: list[CandidateSpec]
    start: int = 1
    # Applied to every channel built in this batch (surfaced as Planner toggles):
    live: bool = False                      # mark channels auto-updating
    commercials: dict | None = None         # {filler_list_ids, filler_list_id (= first), filler_list_name(s)?, pad_minutes?}
    server: str = ""                        # "plex" / "jellyfin": the server these channels play from


# Which compose category (bucket) each candidate kind maps to, and its shuffle default.
# Buckets align with channel_blocks.CANONICAL_ORDER keys.
_CATEGORY = {
    "marathon":          ("marathon",          "ordered"),
    "tv_genre":          ("tv_block",          "block"),
    "genre":             ("movie",             "shuffle"),
    "genre_decade":      ("movie",             "shuffle"),
    "blend":             ("movie",             "shuffle"),
    "studio":            ("entity",            "shuffle"),
    "director":          ("entity",            "shuffle"),
    "actor":             ("entity",            "shuffle"),
    "tv_movie_mix":      ("tv_movie_mix",      "shuffle"),
    "network":           ("network",           "shuffle"),
    "programming_block": ("programming_block", "ordered"),
    "franchise":         ("franchise",         "ordered"),
    "theme":             ("specialty",         "shuffle"),
    "country":           ("movie",             "shuffle"),
    "mood":              ("movie",             "shuffle"),
    "style":             ("movie",             "shuffle"),
}
# Compose categories in the order they appear in CANONICAL_ORDER (subset).
_CATEGORY_ORDER = ["marathon", "tv_block", "network", "programming_block", "tv_movie_mix", "movie", "entity", "franchise", "specialty"]
_DECADE_LABEL = {start: label for label, start, _ in DECADE_BUCKETS}


def _load_library():
    import csv as _csv
    p = channel_engine.library_csv(DATA_DIR)
    if not p.exists():
        return [], []
    movies, shows = [], []
    with open(p, encoding="utf-8") as f:
        for row in _csv.DictReader(f):
            (movies if row.get("Type") == "Movie" else shows if row.get("Type") == "TV" else []).append(row)
    return movies, shows


def _resolve_spec(spec: CandidateSpec, movies: list[dict], shows: list[dict]) -> list:
    """Return the sorted, de-duplicated content list a candidate spec selects.

    Titles are plain strings, except a title that is BOTH a movie and a show in the
    library: that one becomes a typed ref ({"movie": t} / {"show": t}) so deploy can't
    resolve it to the wrong media type (issue #39).
    """
    collide = {m["Title"].lower() for m in movies} & {s["Title"].lower() for s in shows}

    def tag(t, typ):
        return {typ: t} if t.lower() in collide else t

    def has_genre(row, g):
        gl = g.lower()
        return any(x.lower() == gl for x in _multi(row.get("Genres")))

    titles: list[str] = []
    if spec.kind == "genre" and spec.genre:
        titles = [m["Title"] for m in movies if has_genre(m, spec.genre)]
    elif spec.kind == "genre_decade" and spec.genre and spec.decade_start is not None:
        titles = [m["Title"] for m in movies
                  if has_genre(m, spec.genre) and _decade_start(_safe_int(m.get("Year"))) == spec.decade_start]
    elif spec.kind == "blend" and spec.genres:
        titles = [m["Title"] for m in movies if all(has_genre(m, g) for g in spec.genres)]
    elif spec.kind == "studio" and spec.value:
        v = spec.value.lower()
        titles = [m["Title"] for m in movies if any(s.lower() == v for s in _multi(m.get("Studio")))]
    elif spec.kind == "director" and spec.value:
        v = spec.value.lower()
        titles = [m["Title"] for m in movies if any(d.lower() == v for d in _multi(m.get("Director")))]
    elif spec.kind == "actor" and spec.value:
        v = spec.value.lower()
        titles = [m["Title"] for m in movies if any(a.lower() == v for a in _multi(m.get("Actors")))]
    elif spec.kind == "tv_genre" and spec.genre:
        titles = [s["Title"] for s in shows if has_genre(s, spec.genre)]
    elif spec.kind == "marathon" and spec.value:
        titles = [s["Title"] for s in shows if s["Title"] == spec.value]
    elif spec.kind == "tv_movie_mix" and spec.genre:
        # Mixed channel: both TV shows AND movies that share this genre, shuffled together.
        # A shared title keeps both copies (one per media type) — both match the genre.
        pairs = {(m["Title"], "movie") for m in movies if m["Title"] and has_genre(m, spec.genre)}
        pairs |= {(s["Title"], "show") for s in shows if s["Title"] and has_genre(s, spec.genre)}
        return [tag(t, typ) for t, typ in sorted(pairs)]
    elif spec.kind == "network" and spec.value:
        # Resolve TV shows whose TVmaze network matches the value (case-insensitive).
        # Load the TVmaze cache once; fall back to Studio column if cache is absent.
        sig = _library_signature()
        tvmaze = _load_tvmaze_cache(DATA_DIR, sig)
        v = spec.value.lower()
        if tvmaze is not None:
            titles = [
                s["Title"] for s in shows
                if (tvmaze.get(s.get("Title", "")) or "").lower() == v
            ]
        else:
            # Cache not available yet — fall back to Studio column as a best-effort.
            titles = [s["Title"] for s in shows if any(n.lower() == v for n in _multi(s.get("Studio")))]
    elif spec.kind == "programming_block" and spec.titles:
        # Intersect the block's pre-resolved member titles against the library TV show titles.
        show_title_set = {s["Title"].lower(): s["Title"] for s in shows}
        titles = [show_title_set[t.lower()] for t in spec.titles if t.lower() in show_title_set]
    elif spec.kind == "theme" and spec.titles:
        # Theme: intersect the pre-resolved movie titles (from the facets query) against
        # the library movie titles.  The facets endpoint already resolved which movies match
        # the theme's keyword ids — we just need to intersect with what's currently in the
        # library (in case the library was re-exported since the facet was computed).
        movie_title_set = {m["Title"].lower(): m["Title"] for m in movies}
        titles = [movie_title_set[t.lower()] for t in spec.titles if t.lower() in movie_title_set]
    elif spec.kind == "country" and spec.value:
        v = spec.value.lower()
        titles = [m["Title"] for m in movies if any(c.lower() == v for c in _multi(m.get("Country")))]
    elif spec.kind == "mood" and spec.value:
        v = spec.value.lower()
        titles = [m["Title"] for m in movies if any(mo.lower() == v for mo in _multi(m.get("Mood")))]
    elif spec.kind == "style" and spec.value:
        v = spec.value.lower()
        titles = [m["Title"] for m in movies if any(s.lower() == v for s in _multi(m.get("Style")))]
    elif spec.kind == "franchise" and spec.titles:
        # Franchise: intersect the checked member titles against both movies AND TV shows,
        # then sort by year ascending (so content plays in release order).
        # A title that is both a movie and a show resolves to the movie (movies are
        # indexed last so they win) — the same default as channel_engine.match_franchise.
        row_by_title = {}
        for typ, rows in (("show", shows), ("movie", movies)):
            for row in rows:
                if row.get("Title"):
                    row_by_title[row["Title"].lower()] = (row, typ)
        matched = [row_by_title[t.lower()] for t in spec.titles if t.lower() in row_by_title]
        # Sort by Year ascending; rows without a year go to the end.
        matched.sort(key=lambda rt: (_safe_int(rt[0].get("Year")) or 9999, rt[0]["Title"]))
        return [tag(r["Title"], typ) for r, typ in matched]
    typ = "show" if spec.kind in ("marathon", "tv_genre", "network", "programming_block") else "movie"
    return [tag(t, typ) for t in sorted({t for t in titles if t})]


def _auto_name(spec: CandidateSpec) -> str:
    if spec.kind == "genre":
        return f"{spec.genre} Movies"
    if spec.kind == "genre_decade":
        return f"{_DECADE_LABEL.get(spec.decade_start, '')} {spec.genre}".strip()
    if spec.kind == "blend":
        return " & ".join(spec.genres or [])
    if spec.kind == "studio":
        return spec.value or "Studio"
    if spec.kind == "director":
        return f"Directed by {spec.value}"
    if spec.kind == "actor":
        return f"{spec.value} Movies"
    if spec.kind == "tv_genre":
        return f"{spec.genre} TV"
    if spec.kind == "marathon":
        return f"{spec.value} 24/7"
    if spec.kind == "tv_movie_mix":
        return spec.genre or "Mixed"
    if spec.kind == "network":
        return spec.value or "Network"
    if spec.kind == "programming_block":
        return spec.name or "Programming Block"
    if spec.kind == "franchise":
        return spec.name or "Franchise"
    if spec.kind == "theme":
        return spec.name or "Themed Channel"
    if spec.kind == "country":
        return f"{spec.value} Cinema" if spec.value else "World Cinema"
    if spec.kind == "mood":
        return spec.value or "Mood Channel"
    if spec.kind == "style":
        return spec.value or "Style Channel"
    return spec.name or "Channel"


@router.post("/pipeline/compose")
def compose_channels(req: ComposeRequest):
    """Deterministically build channels.json from picked Planner candidate specs.

    Each spec is resolved against the library file into a title list; empties are
    skipped and reported.  Numbers are assigned sequentially tight-packed in the
    configured category order (channel_order config key), starting from req.start.
    Empty categories consume no numbers; input order within a category is preserved.
    """
    movies, shows = _load_library()
    if not movies and not shows:
        raise HTTPException(404, "Run Export first — library.csv not found")

    # Resolve + bucket by category, preserving input order within each.
    buckets: dict[str, list[dict]] = {c: [] for c in _CATEGORY_ORDER}
    skipped: list[dict] = []
    for spec in req.specs:
        meta = _CATEGORY.get(spec.kind)
        if not meta:
            skipped.append({"name": spec.name or spec.kind, "reason": f"unknown kind '{spec.kind}'"})
            continue
        category, default_shuffle = meta
        name = spec.name or _auto_name(spec)

        # Live franchise: emit an identity content-ref instead of a static title list.
        # Cache miss → fall back to static so we never create a live channel that would
        # resolve from nothing (the scheduler would refuse to wipe it every cycle).
        per_channel_extras: dict = {}
        if spec.kind == "franchise" and spec.live and spec.titles and spec.name:
            fr_index = channel_engine.load_franchise_index(DATA_DIR)
            entry = fr_index.get(channel_engine._norm_franchise_name(spec.name))
            if entry:
                checked = {t.lower().strip() for t in spec.titles}
                exclude = [t for t in entry["titles"] if t.lower().strip() not in checked]
                content = [{"match": "franchise", "name": entry["name"],
                            "order": "release_date", "exclude": exclude}]
                per_channel_extras["live"] = True
                per_channel_extras["playback"] = {"structure": "interleaved", "episodes_per_block": 4}
                shuffle = spec.shuffle if spec.shuffle in ("ordered", "shuffle", "block") else "ordered"
            else:
                # Cache miss: static fallback (plain titles, not live).
                content = _resolve_spec(spec, movies, shows)
                shuffle = spec.shuffle if spec.shuffle in ("ordered", "shuffle", "block") else default_shuffle
        else:
            content = _resolve_spec(spec, movies, shows)
            shuffle = spec.shuffle if spec.shuffle in ("ordered", "shuffle", "block") else default_shuffle

        if not content:
            skipped.append({"name": name, "reason": "no matching titles"})
            continue
        buckets[category].append({"name": name, "shuffle": shuffle, "content": content,
                                   **per_channel_extras})

    # Batch-wide extras from the Planner toggles, applied to every built channel.
    extras: dict = {}
    if req.live:
        extras["live"] = True
    if req.commercials and channel_engine.commercial_list_ids(req.commercials):
        extras["commercials"] = req.commercials

    # Sequential tight-packed numbering: categories in configured order, no fixed sizes,
    # empty categories skip entirely.  req.start is the first number (1 for a fresh deploy).
    cfg_order = channel_blocks.resolve_order(_load_config().get("channel_order"))
    counts = {cat: len(buckets.get(cat, [])) for cat in cfg_order}
    numbers = channel_blocks.assign_numbers(cfg_order, counts, req.start)

    channels: list[dict] = []
    for cat in cfg_order:
        items = buckets.get(cat, [])
        cat_numbers = numbers.get(cat, [])
        for num, ch in zip(cat_numbers, items):
            channels.append({"number": num, **ch, **extras})

    data = {"channels": channels, "orphaned": [], "suggested_channels": []}
    if req.server in channel_engine.SERVERS:
        data["server"] = req.server   # later additions to this draft (AI extras, collections) follow it
    channel_tags.tag(data, _load_config(), req.server)
    with open(DATA_DIR / "channels.draft.json", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    return {
        "ok": True,
        "count": len(channels),
        "channels": [{"number": c["number"], "name": c["name"], "items": len(c["content"])} for c in channels],
        "skipped": skipped,
    }


@router.post("/pipeline/no-ai")
async def run_no_ai(
    start: int = Query(1),
    genres: Optional[str] = Query(None),
    decades: Optional[str] = Query(None),
    types: Optional[str] = Query(None),
    min_items: Optional[int] = Query(None),
):
    args = []
    if start != 1:
        args += ["--start", str(start)]
    if genres is not None:
        args += ["--genres", genres]
    if decades is not None:
        args += ["--decades", decades]
    if types is not None:
        args += ["--types", types]
    if min_items is not None:
        args += ["--min-items", str(min_items)]
    # Pass the configured category order so the CLI generator matches the Planner.
    order = channel_blocks.resolve_order(_load_config().get("channel_order"))
    args += ["--order", ",".join(order)]
    return _sse(_stream("generate_no_ai.py", args, "no_ai"))


@router.post("/pipeline/collections")
async def run_collections(
    base: str = Query("80"),
    min_items: str = Query("3"),
    condense: bool = Query(False),
):
    args = ["--apply", "--base", base, "--min-items", min_items]
    if condense:
        args.append("--condense")
    return _sse(_stream("generate_from_collections.py", args, "collections"))


@router.post("/pipeline/probe")
async def run_probe(from_channel: Optional[str] = Query(None), protected: str = Query("")):
    # Review the in-progress Planner lineup (compose + AI extras + collections all write
    # channels.draft.json), NOT the already-deployed channels.json. The draft is what
    # deploy-selective pushes, so the probe must read the same file. Fall back to
    # create.py's default (channels.json) when there's no draft.
    args = ["--probe"]
    probe_file = "channels.json"
    if (DATA_DIR / "channels.draft.json").exists():
        probe_file = "channels.draft.json"
        args += ["--json", probe_file]
    if from_channel:
        args += ["--from", from_channel]
    # Keep the "would delete" preview honest: protected channels survive, and so do the other
    # server's channels when both are connected (deploy-selective protects them the same way).
    # Channels not managed by Programmarr survive a Nuke too (see _nuke_scan), and create.py gets
    # the exact list it may delete, so the preview matches deploy-selective.
    status, unmanaged, _stale, matched = await asyncio.to_thread(_nuke_scan)
    if status != "ok":
        reason = _TUNARR_NOT_SET_UP if status == "not_set_up" else _TUNARR_LIST_UNREADABLE

        async def refused():
            yield f"data: {json.dumps({'type': 'line', 'text': 'ERROR: ' + reason})}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'returncode': 1})}\n\n"
        return _sse(refused())
    orphans = {c["number"] for c in unmanaged}
    try:
        with open(DATA_DIR / probe_file, encoding="utf-8") as f:
            probe_data = json.load(f)
    except (OSError, ValueError):
        probe_data = {}
    probe_server = _run_server(probe_data if isinstance(probe_data, dict) else {})
    keep: set[int] = _other_server_numbers(probe_server) | orphans
    for n in (protected if isinstance(protected, str) else "").split(","):
        try:
            keep.add(int(n.strip()))
        except ValueError:
            pass
    if keep:
        args += ["--protect", ",".join(str(n) for n in sorted(keep))]
    args.append(_delete_only_arg(_nuke_delete_numbers(matched, probe_server, keep)))
    return _sse(_locked_stream("create.py", args, "probe"))


@router.post("/pipeline/deploy")
async def run_deploy(from_channel: Optional[str] = Query(None), protected: str = Query(""), no_delete: bool = Query(False)):
    args = []
    if no_delete:
        args.append("--no-delete")
    if from_channel:
        args += ["--from", from_channel]
    if protected:
        args += ["--protect", protected]
    return _sse(_locked_stream("create.py", args, "deploy"))


class DeployRequest(BaseModel):
    selections: list[DeploySelection]
    protected_numbers: list[int] = []
    no_delete: bool = False


# ── One server per run (beta) ──────────────────────────────────────────────────────
# With Plex and Jellyfin both set up, each Build Channels run is for ONE of them. A run only
# ever creates, updates or deletes its own server's channels; the other server's are left alone
# (listed, kept in channels.json, protected from a full rebuild), and the Planner remembers
# picks per server.

def _planner_state_path(server: str | None = None) -> Path:
    """Planner memory per server: planner_state.json is Plex's (every install before Jellyfin
    support only had Plex), planner_state.jellyfin.json is Jellyfin's."""
    if server not in channel_engine.SERVERS:
        server = channel_tags.default_for(_load_config())
    return DATA_DIR / ("planner_state.jellyfin.json" if server == "jellyfin" else "planner_state.json")


def _run_server(draft_data: dict) -> str:
    """The server a draft (one Build Channels run) is for: its own "server", else the one its
    channels are tagged with, else the default for what's set up."""
    own = (draft_data or {}).get("server")
    if own in channel_engine.SERVERS:
        return own
    tags = {c.get("server") for c in (draft_data or {}).get("channels", []) if c.get("server") in channel_engine.SERVERS}
    return tags.pop() if len(tags) == 1 else channel_tags.default_for(_load_config())


def _split_by_server(channels: list[dict], server: str) -> tuple[list[dict], list[dict]]:
    """(this server's channels, the other server's) — an untagged channel counts as the default's."""
    default = channel_tags.default_for(_load_config())
    mine = [c for c in channels if (c.get("server") if c.get("server") in channel_engine.SERVERS else default) == server]
    return mine, [c for c in channels if c not in mine]


def _saved_channels() -> list[dict]:
    """channels.json's channels ([] when it's missing or can't be read)."""
    try:
        with open(DATA_DIR / "channels.json", encoding="utf-8") as f:
            saved = json.load(f).get("channels", [])
    except (OSError, ValueError, AttributeError):
        saved = []
    return [c for c in saved if isinstance(c, dict)] if isinstance(saved, list) else []


def _both_servers_connected(cfg: dict | None = None) -> bool:
    """Plex and Jellyfin both set up — the same test as /config/status's "servers"."""
    cfg = _load_config() if cfg is None else cfg
    has_plex = bool(cfg.get("plex_servers") or (cfg.get("plex_url") and cfg.get("plex_token")))
    has_jellyfin = bool(cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key"))
    return has_plex and has_jellyfin


def _other_server_numbers(server: str) -> set[int]:
    """The channel numbers of the OTHER server's channels in channels.json — with both servers
    connected, a run for `server` keeps them: never deleted (probe and deploy-selective protect
    them), never reused by a new channel (deploy-selective refuses with 409). Empty when only one
    server is connected: then a Nuke wipes every managed channel, the disconnected server's too."""
    if not _both_servers_connected():
        return set()
    _, other = _split_by_server(_saved_channels(), server)
    return {c["number"] for c in other if isinstance(c.get("number"), int)}


def _unmanaged_channels() -> tuple[str, list[dict], set[int]]:
    """(status, unmanaged, stale) from _nuke_scan — for callers that don't delete."""
    status, unmanaged, stale, _matched = _nuke_scan()
    return status, unmanaged, stale


def _nuke_scan() -> tuple[str, list[dict], set[int], list[tuple[int, dict]]]:
    """Tunarr's channels sorted into Programmarr's and not, from ONE read of Tunarr's channel list.

    Returns (status, unmanaged, stale, matched):
      status    "ok", "not_set_up" (no Tunarr address) or "unreadable" (the list can't be read —
                then nobody can tell which channels are Programmarr's, so a Nuke must not run).
      unmanaged [{"number", "name"}] — Tunarr channels not managed by Programmarr: no channels.json
                entry on that number carries the channel's name (channel_engine.guard_names: its
                name or a pending rename). A Nuke keeps them, and so every channel on their numbers
                (create.py deletes by number).
      stale     numbers that hold an unmanaged channel and no channel matching a record — the
                channels.json record there is out of date (Tunarr has a different channel), so a
                Nuke's reconcile drops it, like Build Channels drops a mismatched record.
      matched   [(number, record)] — each Tunarr channel that carries its record's name, with the
                channels.json record it matched: what a Nuke may delete (_nuke_delete_numbers).
    """
    cfg = _load_config()
    tunarr_url = (cfg.get("tunarr_url") or "").rstrip("/")
    if not tunarr_url:
        return "not_set_up", [], set(), []
    channel_engine.set_tunarr_auth_from_config(cfg)
    live = channel_engine.read_channels(tunarr_url)
    if live is None:
        return "unreadable", [], set(), []
    records: dict[int, list[dict]] = {}
    for entry in _saved_channels():
        if isinstance(entry.get("number"), int):
            records.setdefault(entry["number"], []).append(entry)
    unmanaged, matched = [], []
    for ch in live:
        n = ch.get("number") if isinstance(ch, dict) else None
        if not isinstance(n, int):
            continue
        hit = next((e for e in records.get(n, [])
                    if channel_engine.name_matches(ch.get("name"), channel_engine.guard_names(e))), None)
        if hit is not None:
            matched.append((n, hit))
        else:
            unmanaged.append({"number": n, "name": ch.get("name", "")})
    unmanaged.sort(key=lambda c: c["number"])
    matched_numbers = {n for n, _ in matched}
    stale = {c["number"] for c in unmanaged if c["number"] in records and c["number"] not in matched_numbers}
    return "ok", unmanaged, stale, matched


def _nuke_delete_numbers(matched: list[tuple[int, dict]], server: str, keep: set[int]) -> list[int]:
    """The exact channel numbers a Nuke for `server` may delete: Tunarr channels that carry their
    channels.json record's name (`matched` from _nuke_scan), for this server's records — every
    record's when only one server is connected — minus every kept number. Handed to create.py as
    --delete-only, so a channel created in Tunarr during the deploy is never deleted."""
    if _both_servers_connected():
        mine = {id(rec) for rec in _split_by_server([rec for _, rec in matched], server)[0]}
        numbers = {n for n, rec in matched if id(rec) in mine}
    else:
        numbers = {n for n, _ in matched}
    return sorted(numbers - set(keep))


def _delete_only_arg(numbers: list[int]) -> str:
    """create.py's --delete-only as ONE argument, so an empty list stays "delete nothing"."""
    return "--delete-only=" + ",".join(str(n) for n in numbers)


_TUNARR_NOT_SET_UP = "Tunarr isn't set up. Add its address in Settings, then try again."
_TUNARR_LIST_UNREADABLE = ("Couldn't read Tunarr's channel list, so nothing was changed. A Nuke keeps the "
                           "channels not managed by Programmarr and needs that list to find them. Check that "
                           "Tunarr is running and reachable, then try again.")


@router.get("/pipeline/unmanaged-channels")
def unmanaged_channels():
    """The Tunarr channels a Nuke keeps because Programmarr doesn't manage them (see
    _unmanaged_channels). {"readable": false} when Tunarr isn't set up or its list can't be read."""
    status, unmanaged, _stale = _unmanaged_channels()
    return {"readable": status == "ok", "channels": unmanaged}


def _write_json_atomic(path: Path, data) -> None:
    """Write JSON to `path` all at once: a temp file in the same folder, then os.replace.

    A crash or a full disk mid-write leaves the old file whole instead of half a file.
    The temp file is removed if anything fails; the error is raised to the caller."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # Windows: another reader can hold the file for a moment. Retry briefly.
                if attempt == 4:
                    raise
                time.sleep(0.1 * (attempt + 1))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _reconcile_channels_json(protected_numbers: list[int], server: str | None = None,
                             stale_numbers: set[int] | None = None) -> list[str]:
    """Write channels.json to mirror what create.py ACTUALLY pushed, then clear staging files.

    The deployed set is deploy_temp.json — the selected, number-remapped subset that
    deploy-selective built and create.py read.  Do NOT read channels.draft.json here:
    the draft may still contain channels the user DESELECTED and pre-remap numbers.
      wipe (no protected) -> channels.json = deployed set.
      keep (protected)    -> channels.json = existing protected entries merged with deployed set.
    A kept entry is never overwritten: a new channel on a kept number (deploy-selective refuses
    that with 409; this is the backstop) is left out of channels.json and managed_names.
    `stale_numbers`: protected only because Tunarr has a channel there that isn't the record's
    (_unmanaged_channels) — this run's server's out-of-date record on such a number is dropped,
    not kept (with both servers connected, the other server's record is kept).
    Returns one warning message per channel left out or record dropped.
    Called ONLY after a successful create.py run.
    """
    deployed_path = DATA_DIR / "deploy_temp.json"
    canon_path = DATA_DIR / "channels.json"
    draft_path = DATA_DIR / "channels.draft.json"

    with open(deployed_path, encoding="utf-8") as f:
        deployed = json.load(f)
    deployed_channels = deployed.get("channels", [])
    warnings: list[str] = []
    stale = set(stale_numbers or ())

    if protected_numbers:
        protected = set(protected_numbers)
        try:
            with open(canon_path, encoding="utf-8") as f:
                existing = json.load(f).get("channels", [])
        except FileNotFoundError:
            existing = []
        by_num = {}
        # Only this run's server's out-of-date records are dropped: with both servers connected,
        # the other server's records are never touched by this run (owner rule 11) and stay kept.
        # With one server connected, every managed record is this run's to wipe.
        run_server = server if server in channel_engine.SERVERS else channel_tags.default_for(_load_config())
        if _both_servers_connected():
            droppable = _split_by_server([c for c in existing if isinstance(c, dict)], run_server)[0]
        else:
            droppable = existing
        droppable_ids = {id(c) for c in droppable}
        for c in existing:
            n = c.get("number")
            if n in stale and id(c) in droppable_ids:
                warnings.append(f"Dropped Programmarr's record of #{n} '{c.get('name', '')}': Tunarr has a "
                                "different channel there (not managed by Programmarr), which was kept")
            elif n in protected:
                by_num[n] = c
        written = []
        for c in deployed_channels:
            if c.get("number") in by_num or c.get("number") in stale:
                # A kept channel's record wins: never overwrite it with a new one on its number.
                warnings.append(f"#{c.get('number')} {c.get('name', '')} is on a kept channel number, so it was "
                                "not saved to channels.json (it may still be in Tunarr — check the Channels page)")
                continue
            by_num[c["number"]] = c
            written.append(c)
        deployed_channels = written
        out = {**deployed, "channels": sorted(by_num.values(), key=lambda c: c["number"])}
    else:
        out = deployed

    channel_tags.tag(out, _load_config())
    _write_json_atomic(canon_path, out)   # raises (staging files kept) if it can't be written

    # Persist managed_names so surgical-deploy knows which channels the planner owns.
    deployed_names = [(c.get("name") or "").strip() for c in deployed_channels if c.get("name")]
    planner_state_path = _planner_state_path(server)
    existing_ps: dict = {}
    if planner_state_path.exists():
        try:
            with open(planner_state_path, encoding="utf-8") as f:
                existing_ps = json.load(f)
        except Exception:
            existing_ps = {}
    updated_ps = {**existing_ps, "managed_names": deployed_names}
    try:
        tmp = planner_state_path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(updated_ps, f, indent=2, ensure_ascii=False)
        tmp.replace(planner_state_path)
    except Exception:
        pass  # Non-fatal — deploy already succeeded

    for p in (draft_path, deployed_path):
        if p.exists():
            p.unlink()
    return warnings


async def _deploy_and_reconcile(args: list[str], protected_numbers: list[int], server: str | None = None,
                                stale_numbers: set[int] | None = None):
    """Stream create.py; reconcile channels.json from the deployed set on success.

    Reconcile runs BEFORE forwarding the terminal 'done' event so any client
    acting on 'done' already sees a consistent channels.json.  A failed deploy
    never writes channels.json.
    """
    async for chunk in _locked_stream("create.py", args, "deploy"):
        if chunk.startswith("data: "):
            try:
                payload = json.loads(chunk[6:].strip())
            except Exception:
                payload = None
            if payload and payload.get("type") == "done" and payload.get("returncode") == 0:
                try:
                    for warning in _reconcile_channels_json(protected_numbers, server, stale_numbers):
                        yield f"data: {json.dumps({'type': 'line', 'text': 'WARNING: ' + warning})}\n\n"
                except Exception as e:
                    yield f"data: {json.dumps({'type': 'line', 'text': f'WARNING: reconcile failed: {e}'})}\n\n"
        yield chunk


def _numbers_text(numbers: list[int]) -> str:
    return f"Channel number{'s' if len(numbers) > 1 else ''} " + ", ".join(f"#{n}" for n in numbers)


@router.post("/pipeline/deploy-selective")
async def run_deploy_selective(req: DeployRequest):
    draft_path = DATA_DIR / "channels.draft.json"
    if not draft_path.exists():
        raise HTTPException(404, "channels.draft.json not found — compose a lineup first")

    with open(draft_path, encoding="utf-8") as f:
        data = json.load(f)

    sel_map = {s.original_number: s for s in req.selections if s.include}
    new_channels = [
        {**ch, "number": sel_map[ch["number"]].deploy_number}
        for ch in data.get("channels", [])
        if ch.get("number") in sel_map
    ]
    run_server = _run_server(data)
    data["channels"] = new_channels

    # A Nuke only wipes Programmarr's own channels: channels made directly in Tunarr (no
    # channels.json entry) are kept, and so are the other server's when both are connected. A new
    # channel can't take one of their numbers (Tunarr would have two on it, and a kept channel's
    # record would be lost). Without Tunarr's channel list the orphans are unknown: refuse.
    status, unmanaged, stale, matched = await asyncio.to_thread(_nuke_scan)
    if status == "not_set_up":
        raise HTTPException(400, _TUNARR_NOT_SET_UP)
    if status != "ok":
        raise HTTPException(502, _TUNARR_LIST_UNREADABLE)
    orphans = {c["number"] for c in unmanaged}
    other_numbers = _other_server_numbers(run_server)
    new_numbers = {ch.get("number") for ch in new_channels}
    problems = []
    other_clash = sorted(n for n in new_numbers & other_numbers)
    if other_clash:
        other_name = "Plex" if run_server == "jellyfin" else "Jellyfin"
        problems.append(f"{_numbers_text(other_clash)} {'are' if len(other_clash) > 1 else 'is'} "
                        f"kept for your {other_name} channels.")
    orphan_clash = sorted(n for n in new_numbers & orphans if n not in other_numbers)
    if orphan_clash:
        problems.append(f"{_numbers_text(orphan_clash)} {'are channels' if len(orphan_clash) > 1 else 'is a channel'} "
                        "in Tunarr not managed by Programmarr, which a Nuke keeps.")
    if problems:
        raise HTTPException(409, " ".join(problems) + " Pick different numbers for the new channels.")
    protected = sorted(set(req.protected_numbers) | other_numbers | orphans)

    temp_path = DATA_DIR / "deploy_temp.json"
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    args = ["--json", "deploy_temp.json"]
    if req.no_delete:
        args.append("--no-delete")
    if protected:
        args += ["--protect", ",".join(str(n) for n in protected)]   # belt and braces with --delete-only
    # The exact list create.py may delete — anything else in Tunarr, including a channel made
    # there while create.py reads the library, is left alone.
    args.append(_delete_only_arg(_nuke_delete_numbers(matched, run_server, set(protected))))
    return _sse(_deploy_and_reconcile(args, protected, run_server, stale_numbers=stale))


@router.get("/pipeline/draft")
def get_draft():
    """The in-progress Planner lineup (channels.draft.json): compose + AI extras so far.

    Distinct from GET /channels, which is the DEPLOYED record. The Collections step needs
    this so it places collections ABOVE the freshly-built lineup (including AI extras), not
    above the stale deployed set — otherwise apply_collections clobbers the AI channels.
    """
    p = DATA_DIR / "channels.draft.json"
    if not p.exists():
        return {"channels": [], "orphaned": [], "suggested_channels": []}
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"channels": [], "orphaned": [], "suggested_channels": []}


@router.get("/pipeline/planner-state")
def get_planner_state(server: str = ""):
    """Return the persisted Planner intent (data/planner_state.json), or {} if absent.

    Autosaved as the user changes the Planner; restored when it opens. After the user clicks
    the Nuke card (and the mode is still Nuke) the Planner instead opens with its defaults and
    writes nothing; the screen PUTs the Nuke's picks only after deploy-selective succeeds (the
    PUT keeps "managed_names"), so backing out or a failed Nuke leaves this file as it was. It
    is never deleted for a Nuke. Setup's automatic Nuke on an empty Tunarr restores and
    autosaves the picks as usual. Kept per server (`server`).
    """
    p = _planner_state_path(server)
    if not p.exists():
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


@router.put("/pipeline/planner-state")
def save_planner_state(state: dict, server: str = ""):
    """Persist the full Planner intent so Add/Edit mode can restore prior selections (per server).

    The screen autosaves only the picks and settings. The list of channels the Planner built
    ("managed_names", written by each deploy) is kept from the saved file unless sent — the
    autosave used to drop it, so channels the Planner made looked hand-made in the next preview."""
    p = _planner_state_path(server)
    if "managed_names" not in state and p.exists():
        try:
            with open(p, encoding="utf-8") as f:
                kept = json.load(f).get("managed_names")
            if kept is not None:
                state = {**state, "managed_names": kept}
        except (OSError, ValueError):
            pass
    try:
        tmp = p.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
        tmp.replace(p)
    except Exception as e:
        raise HTTPException(500, f"Could not save planner state: {e}")
    return {"ok": True}


@router.delete("/pipeline/planner-state")
def delete_planner_state(server: str = ""):
    """Clear the Planner memory for one server, "managed_names" included (the Planner's
    "Clear all" button, outside Nuke mode — in Nuke mode Clear all is in memory only). A Nuke
    never calls this — see get_planner_state."""
    p = _planner_state_path(server)
    if p.exists():
        p.unlink()
    return {"ok": True}


def _load_deploy_inputs() -> tuple[list[dict], list[dict], set[str], list[dict], str]:
    """Load the inputs shared by deploy-preview and surgical-deploy.

    Returns (desired, deployed, prior_managed, other_server, server) where:
      desired       — channels from channels.draft.json
      deployed      — channels from channels.json for THIS run's server (managed set only)
      prior_managed — lowercased name set from that server's Planner memory ["managed_names"]
      other_server  — the other server's channels: never created, updated or deleted by this run
      server        — the server this run is for (see _run_server)
    """
    draft_path = DATA_DIR / "channels.draft.json"
    canon_path = DATA_DIR / "channels.json"

    if not draft_path.exists():
        raise HTTPException(404, "channels.draft.json not found — compose a lineup first")

    with open(draft_path, encoding="utf-8") as f:
        draft_data = json.load(f)
    desired: list[dict] = draft_data.get("channels", [])
    server = _run_server(draft_data)
    planner_state_path = _planner_state_path(server)

    if canon_path.exists():
        with open(canon_path, encoding="utf-8") as f:
            canon_data = json.load(f)
        deployed: list[dict] = canon_data.get("channels", []) if isinstance(canon_data, dict) else canon_data
    else:
        deployed = []
    deployed, other_server = _split_by_server(deployed, server)

    planner_state: dict = {}
    if planner_state_path.exists():
        try:
            with open(planner_state_path, encoding="utf-8") as f:
                planner_state = json.load(f)
        except Exception:
            planner_state = {}
    prior_managed: set[str] = {
        n.strip().lower() for n in planner_state.get("managed_names", []) if n
    }

    return desired, deployed, prior_managed, other_server, server


class DeployPreviewRequest(BaseModel):
    mode: str = "edit"  # "edit" | "nuke"


@router.post("/pipeline/deploy-preview")
def deploy_preview(req: DeployPreviewRequest = DeployPreviewRequest()):
    """Return a diff preview of what the next deploy would do — NO Tunarr writes.

    Reads channels.draft.json (desired), channels.json (deployed managed set), and
    planner_state.json managed_names (prior_managed).

    For **edit** mode: runs channel_engine.classify_channels and returns the five
    named buckets (create / update / delete / unchanged / foreign), each as a list
    of {number, name}.  Update uses the DEPLOYED number (the real Tunarr channel),
    consistent with how surgical-deploy actually targets updates.

    For **nuke** mode: reflects what a wipe-and-rebuild would do — everything in the
    draft is in the "create" bucket; every channels.json record of this run's server (and,
    with one server connected, the disconnected server's) is in "delete", except on a number
    that holds a channel not managed by Programmarr. "foreign" is empty; "unmanaged" lists
    the Tunarr channels not managed by Programmarr (kept), and "unmanaged_unreadable" is true
    when Tunarr's channel list couldn't be read (the Nuke itself will then refuse).
    """
    desired, deployed, prior_managed, other_server, _server = _load_deploy_inputs()

    def _entry(ch: dict) -> dict:
        return {"number": ch.get("number"), "name": ch.get("name", "")}

    if req.mode == "nuke":
        # Nuke preview: honest about what wipe-and-rebuild does.
        # All draft channels will be (re)created; the managed channels are deleted first.
        create_items = [_entry(ch) for ch in desired]
        foreign_items: list[dict] = []
        # A Nuke wipes every managed channel (every channels.json record of this server — whether
        # or not the Planner built it), except on a number that holds a channel not managed by
        # Programmarr: that number is kept whole.
        status, unmanaged, _stale = _unmanaged_channels()
        kept_numbers = {c["number"] for c in unmanaged}
        if not _both_servers_connected():
            # One server connected: a Nuke wipes the disconnected server's channels too.
            deployed = deployed + other_server
            other_server = []
        delete_items = [_entry(ch) for ch in deployed if ch.get("number") not in kept_numbers]
        return {
            "create": create_items,
            "update": [],
            "delete": delete_items,
            "unchanged": [],
            "foreign": foreign_items,   # always empty for a Nuke: unmanaged channels are listed below
            "other_server": [_entry(ch) for ch in other_server],   # kept: the other server's channels
            "unmanaged": unmanaged,   # kept: in Tunarr, not managed by Programmarr
            "unmanaged_unreadable": status != "ok",   # Tunarr's list couldn't be read: the Nuke will refuse
        }

    # Edit mode: surgical classify.
    diff = channel_engine.classify_channels(desired, deployed, prior_managed)

    # For updates, return the DEPLOYED number (the real Tunarr channel number),
    # not the draft number.  This is consistent with how surgical-deploy targets them.
    update_items = [
        {"number": item["deployed"].get("number"), "name": item["desired"].get("name", "")}
        for item in diff["update"]
    ]

    # Existing channels keep their REAL number (the draft renumbers them from the start number while
    # composing; the deploy maps them back) — so show that one, as for updates.
    deployed_by_name = {(ch.get("name") or "").strip().lower(): ch for ch in deployed}
    unchanged_items = [
        {"number": deployed_by_name.get((ch.get("name") or "").strip().lower(), ch).get("number"), "name": ch.get("name", "")}
        for ch in diff["unchanged"]
    ]
    # A new channel keeps its draft number (it may be one the person chose, e.g. in the Collections
    # step) unless that number is already a channel (either server's, or hand-made) or taken by
    # another new channel — then it's offered the next free number after every channel there is.
    used = {ch.get("number") for ch in deployed + other_server + diff["foreign"] if isinstance(ch.get("number"), int)}
    next_free = max(used, default=0) + 1
    create_items = []
    for ch in diff["create"]:
        n = ch.get("number")
        if not isinstance(n, int) or n < 1 or n in used:
            while next_free in used:
                next_free += 1
            n = next_free
        create_items.append({"number": n, "name": ch.get("name", "")})
        used.add(n)
    return {
        "create": create_items,
        "update": update_items,
        "delete": [_entry(ch) for ch in diff["delete"]],
        "unchanged": unchanged_items,
        "foreign": [_entry(ch) for ch in diff["foreign"]],
        "other_server": [_entry(ch) for ch in other_server],   # untouched: the other server's channels
    }


class SurgicalDeployRequest(BaseModel):
    # desired = draft, deployed = channels.json. `numbers`: the channel number the person chose for
    # each NEW channel in the preview, by name (empty = the Planner's automatic numbers).
    numbers: dict[str, int] = {}


def _choose_numbers(desired: list[dict], numbers: dict[str, int]) -> None:
    """Put the chosen numbers on the draft's channels (by name, any case)."""
    chosen = {k.strip().lower(): v for k, v in (numbers or {}).items() if isinstance(v, int)}
    for ch in desired:
        n = chosen.get((ch.get("name") or "").strip().lower())
        if n is not None:
            ch["number"] = n


def _number_clashes(new_channels: list[dict], tunarr_numbers: set[int]) -> list[str]:
    """Why these new channels' numbers can't be used: below 1, already a channel in Tunarr (any
    server's, or hand-made), or the same number twice. [] when they're all fine."""
    problems, seen = [], {}
    for ch in new_channels:
        n, name = ch.get("number"), ch.get("name", "")
        if not isinstance(n, int) or n < 1:
            problems.append(f"'{name}' needs a channel number of 1 or more")
        elif n in tunarr_numbers:
            problems.append(f"#{n} ('{name}') is already a channel in Tunarr")
        elif n in seen:
            problems.append(f"#{n} is picked for both '{seen[n]}' and '{name}'")
        else:
            seen[n] = name
    return problems


@router.post("/pipeline/surgical-deploy")
async def run_surgical_deploy(req: SurgicalDeployRequest = SurgicalDeployRequest()):
    """Surgical diff deploy for Add/Edit mode.

    Desired state  = channels.draft.json  (the planner's fresh output).
    Current state  = channels.json        (managed channels only — no orphans).

    Classifies each channel as create / delete / update-in-place / unchanged
    using channel_engine.classify_channels, then executes the minimum set of
    Tunarr operations:
      - create  → create.py deploys just those channels (via a temp file); one it
                  couldn't start for, or SKIPped (no content), is left out of channels.json.
      - delete  → removed from Tunarr and from channels.json — only when the Tunarr
                  channel at that number still carries one of the record's names
                  (guard_names). A different channel there is left alone and the
                  record is dropped; a refused/failed delete keeps the record.
      - update  → update_channel_in_place (preserves Tunarr id + Plex DVR mapping).
      - unchanged → no Tunarr calls.
    channels.json is written once, at the end, all at once (temp file + replace); the
    draft is removed only after that write. The stream always ends in exactly one 'done'.

    Invariants (enforced by classify_channels + route):
      1. Live channels are NEVER in the delete bucket — they land in update-in-place.
      2. Orphan channels (in Tunarr but absent from channels.json) are outside both
         input sets and are never touched.

    Holds scheduler.deploy_lock for the full operation.
    """
    # Load draft_data separately (we need the full structure for the create step).
    draft_path = DATA_DIR / "channels.draft.json"
    if not draft_path.exists():
        raise HTTPException(404, "channels.draft.json not found — compose a lineup first")
    with open(draft_path, encoding="utf-8") as f:
        draft_data = json.load(f)

    desired, deployed, prior_managed, other_server, run_server = _load_deploy_inputs()
    _choose_numbers(desired, req.numbers)   # the numbers picked for new channels in the preview
    canon_path = DATA_DIR / "channels.json"

    # Also reload this server's Planner memory for the managed_names merge after deploy.
    planner_state_path = _planner_state_path(run_server)
    planner_state: dict = {}
    if planner_state_path.exists():
        try:
            with open(planner_state_path, encoding="utf-8") as f:
                planner_state = json.load(f)
        except Exception:
            planner_state = {}

    diff = channel_engine.classify_channels(desired, deployed, prior_managed)

    cfg = _load_config()
    tunarr_url = cfg.get("tunarr_url", "").rstrip("/")
    channel_engine.set_tunarr_auth_from_config(cfg)
    plex_url = cfg.get("plex_url", "").rstrip("/")
    plex_token = cfg.get("plex_token", "")
    if not tunarr_url:
        raise HTTPException(400, "Tunarr not configured")
    if req.numbers and diff["create"]:
        # Checked against Tunarr itself before anything is created — never two channels on one number.
        live = channel_engine.api(tunarr_url, "GET", "/api/channels") or []
        clashes = _number_clashes(diff["create"], {c.get("number") for c in live if isinstance(c.get("number"), int)})
        if clashes:
            raise HTTPException(409, "Pick different channel numbers: " + "; ".join(clashes))

    def _emit(text: str) -> str:
        return f"data: {json.dumps({'type': 'line', 'text': text})}\n\n"

    def _why(e: BaseException) -> str:
        """An exception as text the browser may see (no tokens, passwords or keys)."""
        return channel_engine.redact_secrets(str(e) or type(e).__name__)

    async def _surgical_body(result: dict) -> AsyncGenerator[str, None]:
        """The deploy itself. Sets result["rc"] (and result["error"]); the caller sends the
        one final 'done'. Anything raised here ends the run as a failure (rc -1)."""
        yield _emit(f"Surgical deploy: {len(diff['create'])} create, {len(diff['delete'])} delete, "
                    f"{len(diff['update'])} update, {len(diff['unchanged'])} unchanged, "
                    f"{len(diff['foreign'])} foreign (untouched)")

        errors: list[str] = []
        renamed: set[str] = set()   # updated channels whose name is now the same in Tunarr

        async with scheduler.deploy_lock:
            # ── 0. Build Tunarr library index once for all updates ────────────
            # Hoisted out of the per-channel closure so the index is fetched only once
            # regardless of how many channels need updating. Nothing in Tunarr has been
            # changed yet, so a failure here stops the run: no writes, the draft is kept.
            try:
                if diff["update"]:
                    library_index = await asyncio.to_thread(
                        channel_engine.build_library_index_with_ids, tunarr_url,
                        channel_engine.channel_servers([it["desired"] for it in diff["update"]], plex_url, plex_token),
                    )   # only the servers these channels play from
                    movie_map_shared, show_map_shared, id_index_shared = library_index
                else:
                    movie_map_shared, show_map_shared, id_index_shared = {}, {}, None
            except Exception as e:
                why = _why(e)
                yield _emit(f"! Could not read the library from Tunarr: {why}")
                yield _emit("Nothing was changed in Tunarr or in Programmarr's channel list.")
                result["rc"], result["error"] = 1, why
                return
            try:
                franchise_index_shared = channel_engine.load_franchise_index(DATA_DIR)
            except Exception as e:
                why = _why(e)
                yield _emit(f"! Could not read the franchise data: {why}")
                yield _emit("Nothing was changed in Tunarr or in Programmarr's channel list.")
                result["rc"], result["error"] = 1, why
                return

            # ── 1. Updates in place ───────────────────────────────────────────
            for item in diff["update"]:
                desired_ch = item["desired"]
                # Target the DEPLOYED channel's number — update-in-place preserves the real
                # Tunarr channel (id + DVR). The draft renumbers existing channels (Add/Edit
                # numbers from highest+1), so desired_ch's number is a fresh high number that
                # does NOT exist in Tunarr; using it would target a missing channel.
                num = item["deployed"].get("number") or desired_ch.get("number")
                name = desired_ch.get("name", "")
                yield _emit(f"  Updating #{num} {name} in place…")

                def _do_update(ch=desired_ch, n=num, mv=movie_map_shared, sh=show_map_shared,
                               fi=franchise_index_shared, ix=id_index_shared,
                               in_tunarr=channel_engine.guard_names(item["deployed"]) or [""]):
                    plex_sections, collection_cache = [], {}
                    if any(isinstance(it, dict) and "collection" in it for it in ch.get("content", [])):
                        if plex_url and plex_token:
                            plex_sections = channel_engine.get_plex_sections(plex_url, plex_token)
                    rule_report = {}
                    resolved, missing = channel_engine.resolve_content(
                        ch.get("content", []), mv, sh,
                        plex_url=plex_url, plex_token=plex_token,
                        plex_sections=plex_sections, collection_cache=collection_cache,
                        franchise_index=fi, id_index=ix, report=rule_report,
                        server=channel_engine.channel_server(ch, plex_url, plex_token),
                    )
                    if rule_report.get("blocked"):
                        raise channel_engine.ChannelEngineError(
                            f"Channel #{n}: left as it is — " + "; ".join(rule_report["blocked"]))
                    if not resolved:
                        raise channel_engine.ChannelEngineError(
                            f"Channel #{n}: resolved to empty — refusing to update")
                    pad_ms, filler_ids = channel_engine.commercial_settings(ch.get("commercials"))
                    outcome = {}
                    channel_engine.update_channel_in_place(
                        tunarr_url, n, ch.get("shuffle", "shuffle"), resolved, pad_ms=pad_ms,
                        expected_name=in_tunarr, playback=ch.get("playback"),
                        filler_list_ids=filler_ids, restart=True, new_name=ch.get("name"),
                        outcome=outcome)
                    scheduler.record_applied(DATA_DIR, n, scheduler._program_ids(resolved))
                    return missing, outcome.get("name")

                try:
                    missing, now_named = await asyncio.to_thread(_do_update)
                    if now_named and now_named == name.strip():
                        renamed.add(name.strip().lower())
                    if missing:
                        yield _emit(f"    WARNING: {len(missing)} titles not found in library: {', '.join(missing[:5])}")
                    yield _emit(f"  ✓ Updated #{num} {name}")
                except Exception as e:
                    # Any failure is this channel's error; the other channels still go ahead.
                    why = _why(e)
                    errors.append(f"#{num} {name}: {why}")
                    yield _emit(f"  ! Error updating #{num} {name}: {why}")

            # ── 2. Deletes ────────────────────────────────────────────────────
            # Only a channel that still carries one of the record's names (guard_names: its
            # name and any pending tunarr_name — the same guard updates use) is deleted. A
            # different channel on that number isn't ours: it's left alone, not backed up,
            # and the record is dropped (it points at a channel that isn't there any more).
            delete_by_number = {d.get("number"): d for d in diff["delete"]}

            def _ours(tunarr_ch: dict) -> bool:
                dep = delete_by_number.get(tunarr_ch.get("number"))
                return dep is not None and channel_engine.name_matches(
                    tunarr_ch.get("name"), channel_engine.guard_names(dep))

            # Back up first, like Nuke (create.backup_channels: the channels, their
            # programming and their custom shows). A backup failure warns, never blocks.
            if diff["delete"]:
                def _backup():
                    import create   # the CLI's own backup helper; SCRIPTS_DIR is on sys.path
                    live = channel_engine.read_channels(tunarr_url)
                    if live is None:
                        return None, "Tunarr's channel list could not be read, so no backup was written"
                    targets = [c for c in live if _ours(c)]
                    if not targets:
                        return None, ""
                    path = create.backup_channels(tunarr_url, targets, directory=str(DATA_DIR),
                                                  kind="surgical")
                    return path, "" if path else "see the log"
                try:
                    backup_path, why = await asyncio.to_thread(_backup)
                except Exception as e:
                    backup_path, why = None, _why(e)
                if backup_path:
                    yield _emit(f"  Backed up the channels being deleted -> {Path(backup_path).name}")
                elif why:
                    yield _emit(f"  ! WARNING: could not write the pre-delete backup ({why}) — deleting anyway")

            kept_after_failed_delete: list[dict] = []
            deleted_count = 0
            for dep_ch in diff["delete"]:
                num = dep_ch.get("number")
                name = dep_ch.get("name", "")
                yield _emit(f"  Deleting #{num} {name}…")

                def _do_delete(n=num, also=channel_engine.guard_names(dep_ch)):
                    """("gone" | "deleted" | "refused" | "other", Tunarr's name at that number)."""
                    live = channel_engine.read_channels(tunarr_url)
                    if live is None:
                        # Not the same as "not in Tunarr": the channel may well still be
                        # there, so it must not be reported deleted or dropped from the record.
                        raise channel_engine.ChannelEngineError(
                            "Tunarr's channel list could not be read, so the channel was not deleted")
                    tunarr_ch = next((c for c in live if c.get("number") == n), None)
                    if not tunarr_ch:
                        return "gone", None
                    if not channel_engine.name_matches(tunarr_ch.get("name"), also):
                        return "other", tunarr_ch.get("name")   # not ours: touch nothing
                    # The channel, then its own "<name> Movies" custom show.
                    ok = channel_engine.delete_channel(tunarr_url, tunarr_ch, also)
                    return ("deleted" if ok else "refused"), tunarr_ch.get("name")

                try:
                    status, in_tunarr = await asyncio.to_thread(_do_delete)
                except Exception as e:
                    # Unknown whether Tunarr still has it: keep the record, like a refusal.
                    why = _why(e)
                    kept_after_failed_delete.append(dep_ch)
                    errors.append(f"delete #{num} {name}: {why}")
                    yield _emit(f"  ! Error deleting #{num} {name}: {why} "
                                f"— kept in Programmarr's channel list")
                    continue
                if status == "other":
                    # Tunarr has a different channel on this number (renamed or replaced
                    # there). Leave it alone and drop our record of it, or every later Build
                    # Channels would refuse again.
                    errors.append(f"delete #{num} {name}: Tunarr has '{in_tunarr}' there")
                    yield _emit(f"  ! Skipped deleting #{num} '{name}': Tunarr has '{in_tunarr}' there — left alone")
                    yield _emit(f"    Removed #{num} '{name}' from Programmarr's channel list "
                                f"(Tunarr's '{in_tunarr}' is not managed by Programmarr)")
                    continue
                if status == "refused":
                    # Tunarr refused (or didn't answer): treat the channel as still
                    # there, so it stays in channels.json (and managed_names) and
                    # Programmarr and Tunarr agree.
                    kept_after_failed_delete.append(dep_ch)
                    errors.append(f"delete #{num} {name}: Tunarr did not delete it")
                    yield _emit(f"  ! Error deleting #{num} {name}: Tunarr did not delete it "
                                f"— kept in Programmarr's channel list")
                    continue
                if status == "gone":
                    # Nothing to delete; the record is dropped all the same.
                    yield _emit(f"  ✓ #{num} '{name}' was already gone from Tunarr")
                    continue
                deleted_count += 1
                yield _emit(f"  ✓ Deleted #{num} {name}")

            # ── 3. Creates — run via create.py on a temp file ─────────────────
            # not_created: new channels create.py certainly did NOT make (it couldn't start,
            # or it skipped one for having no content before asking Tunarr). They stay out of
            # channels.json so the next Build Channels tries them again.
            not_created: set[str] = set()
            if diff["create"]:
                create_temp = DATA_DIR / "surgical_create_temp.json"
                yield _emit(f"  Creating {len(diff['create'])} new channel(s) via create.py…")
                create_rc = None
                launch_failed = False
                collected: list[str] = []
                try:
                    create_data = {**draft_data, "channels": diff["create"]}
                    with open(create_temp, "w", encoding="utf-8") as f:
                        json.dump(create_data, f, indent=2, ensure_ascii=False)
                    async for chunk in _stream("create.py", ["--json", "surgical_create_temp.json", "--no-delete"], "surgical_create"):
                        try:
                            payload = json.loads(chunk[6:].strip()) if chunk.startswith("data: ") else None
                        except Exception:
                            payload = None
                        if not isinstance(payload, dict):
                            continue
                        if payload.get("type") == "line":
                            collected.append(payload.get("text", ""))
                            yield chunk
                        elif payload.get("type") == "done":
                            # create.py's own end is one step of this run — passed on as a
                            # line; this stream sends its single 'done' at the very end.
                            create_rc = payload.get("returncode")
                            launch_failed = str(payload.get("error", "")).startswith("Could not start")
                            yield _emit(f"  create.py finished (exit code {create_rc})")
                except Exception as e:
                    why = _why(e)
                    yield _emit(f"  ! Error running create.py: {why}")
                    if create_rc is None and not collected:
                        launch_failed = True   # it never ran: nothing was created
                finally:
                    try:
                        if create_temp.exists():
                            create_temp.unlink()
                    except OSError:
                        pass

                if launch_failed:
                    not_created = {(c.get("name") or "").strip().lower() for c in diff["create"]}
                else:
                    for c in diff["create"]:
                        n, nm = c.get("number"), (c.get("name") or "").strip()
                        # Only SKIP is certain: nothing was sent to Tunarr. A FAIL may still
                        # have made the channel (a timed-out create), so it's recorded.
                        if any(line.strip().startswith(f"SKIP #{n} {nm} ") for line in collected):
                            not_created.add(nm.lower())
                if create_rc != 0:
                    errors.append("create.py failed for new channels")
                if not_created:
                    yield _emit(f"  {len(not_created)} new channel(s) were not created — "
                                f"left out of Programmarr's channel list")

            # ── 4. Write channels.json — merge all buckets ────────────────────
            # The new channels.json contains:
            #   • the desired channels (create + update + unchanged — from the draft),
            #     less any new channel create.py didn't make
            #   • all foreign channels (hand-authored, absent from desired, NOT in
            #     prior_managed — must be preserved untouched)
            # Channels in diff["delete"] are intentionally excluded (they're not in desired),
            # except those whose delete failed (kept_after_failed_delete).
            #
            # Existing channels (update + unchanged) keep their DEPLOYED number; only genuine
            # new (create) channels use their draft number. (See merge_deployed_numbers.)
            kept_desired = [c for c in desired if (c.get("name") or "").strip().lower() not in not_created]
            new_managed = channel_engine.merge_deployed_numbers(kept_desired, deployed)
            # A rename saved in the editor but not applied yet: unless this run updated the
            # channel (which set the name in Tunarr), keep the names Tunarr might still have.
            pending = {(c.get("name") or "").strip().lower(): channel_engine.pending_names(c)
                       for c in deployed if channel_engine.pending_names(c)}
            for c in new_managed:
                key = (c.get("name") or "").strip().lower()
                if key in pending and key not in renamed:
                    c["tunarr_name"] = pending[key]

            # Append foreign channels — they were not in desired but must be kept — and the
            # other server's channels, which this run never touches.
            new_managed.extend(diff["foreign"])
            new_managed.extend(other_server)
            # Channels Tunarr refused to delete are still there: keep their records.
            new_managed.extend(kept_after_failed_delete)

            new_managed.sort(key=lambda c: c.get("number", 0))
            out_data = {
                "channels": new_managed,
                "orphaned": [],
                "suggested_channels": [],
            }
            channel_tags.tag(out_data, _load_config())
            # All at once (temp file + replace). If this raises, channels.json is left as it
            # was and the draft is kept (the error ends the run).
            try:
                _write_json_atomic(canon_path, out_data)
            except Exception:
                touched = bool(diff["update"] or diff["delete"] or diff["create"])
                if touched:
                    yield _emit("! Tunarr was changed, but Programmarr's channel list (channels.json) "
                                "could not be saved. Don't run Build Channels again until this is "
                                "fixed — your Planner picks (the draft) are kept.")
                raise

            # Persist managed_names so future surgical deploys know which channels
            # were planner-built (provenance for delete safety).
            new_managed_names = [(ch.get("name") or "").strip()
                                 for ch in kept_desired + kept_after_failed_delete if ch.get("name")]
            updated_planner_state = {**planner_state, "managed_names": new_managed_names}
            try:
                _write_json_atomic(planner_state_path, updated_planner_state)
            except Exception as e:
                # Non-fatal — log but don't fail the deploy.
                yield _emit(f"  WARNING: could not update planner_state.json managed_names: {_why(e)}")

            # Clear the draft — only now that channels.json is written.
            try:
                if draft_path.exists():
                    draft_path.unlink()
            except OSError as e:
                yield _emit(f"  WARNING: could not remove the draft: {_why(e)}")

        if errors:
            yield _emit(f"Completed with {len(errors)} error(s): {'; '.join(errors)}")
            result["rc"] = 1
        else:
            yield _emit(f"Done: {len(diff['create']) - len(not_created)} created, {deleted_count} deleted, "
                        f"{len(diff['update'])} updated, {len(diff['unchanged'])} unchanged, "
                        f"{len(diff['foreign'])} foreign kept")
            result["rc"] = 0

    async def _stream_surgical() -> AsyncGenerator[str, None]:
        # Exactly ONE 'done', always last: the browser keeps the run spinning until it sees
        # it. Anything unexpected becomes an error line + done(-1). deploy_lock is released
        # when the body's `async with` unwinds, before the 'done' goes out.
        yield f"data: {json.dumps({'type': 'start', 'cmd': 'surgical-deploy', 'log': 'surgical'})}\n\n"
        result: dict = {"rc": -1}
        body = _surgical_body(result)
        try:
            try:
                async for chunk in body:
                    yield chunk
            finally:
                await body.aclose()   # a dropped connection still unwinds the lock at once
        except Exception as e:
            why = _why(e)
            result["rc"], result["error"] = -1, why
            yield _emit(f"! Build Channels stopped: {why}")
        done = {"type": "done", "returncode": result["rc"], "log": "surgical"}
        if result.get("error"):
            done["error"] = result["error"]
        yield f"data: {json.dumps(done)}\n\n"

    return _sse(_stream_surgical())


@router.post("/pipeline/images")
async def run_images():
    return _sse(_stream("fetch_images.py", ["--apply"], "images"))


@router.post("/pipeline/sync")
async def run_sync():
    return _sse(_stream("sync_plex.py", [], "sync"))


@router.post("/pipeline/sync-jellyfin")
async def run_sync_jellyfin():
    """Refresh Jellyfin's Live TV guide after a deploy (BETA) — the Jellyfin side of the Plex sync."""
    return _sse(_stream("sync_jellyfin.py", [], "sync_jellyfin"))


@router.get("/pipeline/collections")
def list_collections():
    """The collections of every connected server — Plex and/or Jellyfin (beta) — each with the
    server it's on. A Jellyfin collection's id is "jellyfin:{id}" (for its poster)."""
    cfg = _load_config()
    plex_url = cfg.get("plex_url", "").rstrip("/")
    plex_token = cfg.get("plex_token", "")
    jf_url, jf_key = cfg.get("jellyfin_url", "").rstrip("/"), cfg.get("jellyfin_api_key", "")
    has_plex, has_jf = bool(plex_url and plex_token), bool(jf_url and jf_key)
    if not has_plex and not has_jf:
        raise HTTPException(400, "No Plex or Jellyfin server configured")

    results = []
    errors = []
    if has_plex:
        try:
            sections_data = _plex_get(plex_url, plex_token, "/library/sections")
            sections = sections_data["MediaContainer"].get("Directory", [])
        except Exception as e:
            sections = []
            errors.append(f"Could not reach Plex: {channel_engine.redact_secrets(e)}")
        seen: set[str] = set()
        for section in sections:
            try:
                col_data = _plex_get(plex_url, plex_token, f"/library/sections/{section['key']}/collections")
                for c in col_data.get("MediaContainer", {}).get("Metadata", []):
                    name = c.get("title", "").strip()
                    if not name or name in seen:
                        continue
                    seen.add(name)
                    results.append({
                        "id": c.get("ratingKey", ""),
                        "name": name,
                        "count": int(c.get("childCount", 0)),
                        "section": f"Plex · {section.get('title', '')}" if has_jf else section.get("title", ""),
                        "summary": c.get("summary", ""),
                        "has_poster": bool(c.get("thumb", "")),
                        "server": "plex",
                    })
            except Exception:
                continue
    if has_jf:
        cols = jellyfin_api.collections(jf_url, jf_key)
        if cols is None:
            errors.append(f"Could not read Jellyfin at {jf_url} — check the Jellyfin URL and API key in Settings.")
        for c in cols or []:
            results.append({**c, "id": f"jellyfin:{c['id']}", "section": "Jellyfin", "server": "jellyfin"})

    if not results and errors:
        raise HTTPException(502, " ".join(errors))
    return results


@router.get("/pipeline/collections/{collection_id}/poster")
def collection_poster(collection_id: str):
    cfg = _load_config()
    if collection_id.startswith("jellyfin:"):
        jf_url, jf_key = cfg.get("jellyfin_url", "").rstrip("/"), cfg.get("jellyfin_api_key", "")
        if not jf_url or not jf_key:
            raise HTTPException(400, "Jellyfin not configured")
        got = jellyfin_api.image(jf_url, jf_key, collection_id.split(":", 1)[1])
        if not got:
            raise HTTPException(502, "Could not fetch poster")
        return Response(content=got[0], media_type=got[1])
    plex_url = cfg.get("plex_url", "").rstrip("/")
    plex_token = cfg.get("plex_token", "")
    if not plex_url or not plex_token:
        raise HTTPException(400, "Plex not configured")
    # The token travels as a header, and error details stay in the server log
    # (redacted) rather than going back to the browser.
    try:
        req = urllib.request.Request(f"{plex_url}/library/metadata/{collection_id}/thumb",
                                     headers={"X-Plex-Token": plex_token})
        with urllib.request.urlopen(req, timeout=10) as r:
            content = r.read()
            content_type = r.headers.get("Content-Type", "image/jpeg")
        return Response(content=content, media_type=content_type)
    except Exception as e:
        print(f"Could not fetch Plex poster {collection_id!r}: {channel_engine.redact_secrets(e)}",
              flush=True)
        raise HTTPException(502, "Could not fetch poster")


@router.post("/pipeline/collections/apply")
def apply_collections(selections: list[CollectionSelection]):
    channels_path = DATA_DIR / "channels.draft.json"
    if channels_path.exists():
        with open(channels_path, encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = {"channels": [], "orphaned": [], "suggested_channels": []}

    included = [s for s in selections if s.include]
    if not included:
        return {"ok": True, "added": 0}

    min_ch = min(s.channel_number for s in included)
    kept = [ch for ch in data.get("channels", []) if ch.get("number", 0) < min_ch]
    new_channels = [
        {
            "number": s.channel_number,
            "name": s.name,
            "shuffle": "shuffle",
            "content": [{"collection": s.name, **({"server": s.server} if s.server in ("plex", "jellyfin") else {})}],
            **({"server": s.server} if s.server in ("plex", "jellyfin") else {}),
        }
        for s in sorted(included, key=lambda x: x.channel_number)
    ]
    data["channels"] = kept + new_channels
    channel_tags.tag(data, _load_config())
    with open(channels_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    return {"ok": True, "added": len(new_channels)}
