# CLAUDE.md

This file provides guidance to Claude Code when working with this repository.

> **Keep this lean and current.** Point at code and docs; don't restate them — paraphrased
> code is the #1 source of drift. Behavior changes update this file in the **same commit**.
> History → `CHANGELOG.md`; full designs → `docs/`; exhaustive endpoint/flag reference →
> [`docs/api.md`](docs/api.md) & each script's `--help`. If a section outgrows its job,
> relocate the detail and leave a pointer.

## What This Is

A Python 3 pipeline + web app that exports a Plex library, **composes curated themed
virtual TV channels** in a deterministic Planner (with an optional AI layer on top),
and deploys them to [Tunarr](https://github.com/chrisbenincasa/tunarr). Channels can
be marked **live** to auto-update as the library grows.

The web app's channel-creation experience is a single **Planner** (`Run.tsx`): pick
genres/decades "in play," then check exact curated candidates — per-show marathons,
genre×decade cuts, named sub-genres, studio/director/actor channels, **TV network channels**
(from the `Studio` CSV column for TV rows), **classic programming blocks** (matched from
`programming_blocks.json`), and **franchise channels** (detected from TMDB
`belongs_to_collection` + Wikidata series/franchise membership, on-demand + cached, with per-member checkboxes) — built
deterministically via `/pipeline/compose`. An optional "✨ Bring in AI" layer adds
*discovery* (themed channels filters miss) and *tonal curation* (split a broad pool by
vibe), merged on top.

Two entry points: a **Docker web app** (primary — FastAPI + React on port 7979) and
an interactive **CLI** (`python programmarr.py`, for power users — first-run config
setup, always probes before deploying, offers Plex sync at the end).

> **Audience:** user-facing docs (install, quick start, screenshots) live in
> [`README.md`](README.md). **This file is the developer/agent reference** —
> architecture, conventions, the rules an agent must not break. It describes **what
> exists today**; planned/unbuilt ideas go in [`docs/ideas.md`](docs/ideas.md).

## Web UI Architecture

**Stack:** FastAPI (Python) + React + Mantine v7 — served as a single Docker container on port 7979.

**Directory layout:**
```
backend/          FastAPI app + routers
  main.py         Entry point — auth middleware, SPA fallback, lifespan, scheduler start
  scheduler.py    In-process asyncio loop for live channels (see Live Channels)
  routers/        config / status / channels / pipeline / recipes / logs routers
frontend/         React + Mantine SPA (built to backend/static/)
  src/pages/      Onboarding, Dashboard, Run (the Planner stepper), Channels, Settings, Logs
data/             Bind-mounted volume — config.json, channels.json, library.csv, logs/
```

**Environment variables (Docker):**
- `PROGRAMMARR_DATA` — path where data files live (default: `/data`)
- `PROGRAMMARR_SCRIPTS` — path where Python scripts live (default: `/app`)

**Key design decisions (non-obvious — don't undo these):**
- Pipeline scripts (`export.py`, `create.py`, etc.) run as subprocesses with `cwd=DATA_DIR` so their relative file opens work unmodified.
- SSE (Server-Sent Events) streams subprocess stdout line-by-line to the browser inline terminal. `_stream` **must always end in a `done` event** — the UI spins until it sees one, so a failed subprocess launch, a dead pipe, or an unwritable log each yield `done` (with `returncode: -1` for the first two) rather than killing the generator mid-response.
- Auth middleware reads `config.json` on every request — no restart needed to enable/disable auth. A missing file means no auth (first run); a file that exists but can't be parsed **fails closed** (503), so config writes go through `config_router.write_config` (atomic replace). Credentials are compared with `hmac.compare_digest`.
- **No CORS, CSRF-guarded.** The SPA is same-origin (Vite proxies `/api` in dev), so there is deliberately no CORS middleware. `main.is_cross_site` refuses (403) any non-GET request a browser labels as coming from another site (`Sec-Fetch-Site`, falling back to `Origin` vs `Host`); clients without those headers (curl, scripts) pass. Don't add CORS back, and keep every state-changing route a non-GET.
- **Masked secrets (`••••••••`) are only swapped back in for their own URL** (trailing `/` and spaces ignored). `test-connection` and `save_config` resolve a masked Plex token / Tunarr password / Jellyfin API key via `config_router.saved_plex_token_for` / `saved_tunarr_password_for` / `saved_jellyfin_key_for` (also per `plex_servers` entry); a different URL must bring its own secret (save → 400, test → "Re-enter…"). A blank URL names no host and keeps the stored secret. Never substitute a stored secret into a request aimed at a caller-supplied URL, never put a secret in a URL whose error text reaches the client (status checks send `X-Plex-Token` as a header), and never send `tunarr_headers()` to a third party (`icon_engine.http_get` attaches them only with `tunarr=True`). Plex requests whose errors can reach the browser (status checks, the Planner's `_plex_get`, collection posters) send the token as a header; printed errors and anything returned to the client go through `channel_engine.redact_secrets`.
- Onboarding shows automatically when `config_status.configured` is false (no Tunarr/Plex/token set). It offers **Test connections** (`POST /api/test-connection`), which validates the typed-but-unsaved values — saving alone never contacts Tunarr or Plex, so without this a typo'd URL produced a green "Setup complete". A failed test warns but still lets the user continue ("Continue anyway") — never trap someone behind a probe.
- **Dashboard** shows an EPG guide grid (fetched via `GET /api/guide` → Tunarr XMLTV). Clicking a channel navigates to its editor.
- **Channels page** lists channels from the live Tunarr API (`GET /api/tunarr/channels`); clicking a row fetches the full `channels.json` entry and opens the editor. Channels in Tunarr with no `channels.json` entry show as **"Not managed by Programmarr"** (read-only orphans).
- **Save and Apply** (`POST /api/channels/{number}/apply`) saves a channel edit to `channels.json` and pushes it to Tunarr in place — preserving the Tunarr id and Plex DVR mapping. This is the Channels-page equivalent of the scheduler's per-channel update, but available for any channel (not just live ones).
- `asyncio.WindowsProactorEventLoopPolicy` is set at startup in `main.py` — **required** on Windows for `asyncio.create_subprocess_exec`; no-op on Linux/Docker. (This is the one place it's stated; don't duplicate it.)
- **Deferred (Tier 3):** drag-to-reorder channels, autocomplete from library.csv, inline Plex validation.

## Local Development

Two loops: the **fast loop** for iterating, the **parity loop** (Docker) for the final
check before shipping. Always run the parity loop before a release.

**One-time setup (Linux/WSL — fresh machine):**
```bash
# Python venv (requires python3-venv: sudo apt install python3.14-venv)
python3 -m venv .venv && .venv/bin/pip install -r backend/requirements.txt -c backend/constraints.txt
# Frontend — must reinstall on Linux even if node_modules exists from Windows
# (Windows-built native binaries don't work cross-platform)
cd frontend && npm install && cd ..
```

**Fast loop — hot reload:**
```bash
# Linux/WSL:
./dev.sh           # Vite (:5173) + uvicorn --reload (:7979) in one terminal; Ctrl+C stops both
# Windows:
.\dev.ps1          # opens two PowerShell windows (uses watchfiles; required on Windows)
```
Open **http://localhost:5173** (not 7979). Vite serves the SPA with HMR and proxies `/api`
→ the reload backend. Both read/write the real `./data` files, so behavior matches Docker.

**Parity loop — Docker (run before shipping):**
```powershell
docker build -t programmarr:local .
docker run --rm -p 7979:7979 -v ${PWD}/data:/data programmarr:local   # localhost:7979
```
**Not `docker compose build`** — the committed `docker-compose.yml` is the *user-facing* file
(it pulls `ghcr.io/.../programmarr:latest` and has no `build:` section), so `compose build`
reports "No services to build" and silently tests nothing. It matches what README tells users
to paste; keep it that way. `./data` is mounted as a volume so config/channels/csv persist.
Rebuild to pick up code changes. `backend/static/` is **gitignored** — the Dockerfile builds the frontend
inside the image (`npm run build` during `docker build`); **never commit files under `backend/static/`.**

**Tests:**
```powershell
pip install -r backend/requirements-dev.txt -c backend/constraints.txt   # one-time (pytest; dev-only, not in the image)
pytest                                         # reads pytest.ini -> backend/tests
```
**Package versions are pinned** in `backend/constraints.txt` (the Dockerfile and CI install with
`-c` it); `requirements.txt` lists only the direct deps. Bump a pin deliberately: tests, then build and check the image.
Each test seeds a temp `DATA_DIR` with a synthetic `library.csv` (the `seed` fixture in
`conftest.py`) — nothing touches a real Plex/Tunarr. Covers `library_facets`, `compose_channels`,
`validate(append=True)`, `discover_prompt`, and `generate_no_ai`.

**Environments:** test builds run on Aquaman (the dev PC has no Docker): a `git archive` of
the branch, `docker build` there, before pushing. Production runs
`ghcr.io/fatman032/programmarr:latest`, which moves on every push to `main` of this fork;
production only changes when the owner pulls the new image.

**Demo dataset:** `python scripts/make_demo_data.py` (re)generates the committed `demo/` dir
(synthetic `library.csv` + `channels.json` + safe `config.json`) used for deterministic doc
screenshots. See the script's header for usage and which pages render offline.

## Workflow

```
export.py  ->  LLM (Gemini/Claude/ChatGPT)  ->  create.py
               or
export.py  ->  generate_no_ai.py             ->  create.py
```

Plex collections (managed by Kometa/Trakt/Letterboxd) can become channels directly,
skipping the export/LLM step:

```
generate_from_collections.py --apply  ->  create.py
```

For direct CLI use of any script (flags, dry-run/probe, scoping), see its `--help`.

## Configuration

All config lives in `config.json` (gitignored — in `data/` for Docker, project root for CLI).
See `config.json.example` for the full shape. Keys:

- `tunarr_url`, `plex_url`, `plex_token` — required connection settings.
- `tmdb_api_key` — optional; used by `fetch_images.py` for verified TMDB logo lookups.
  Without it, every channel gets a generated badge instead (icons still work). Free key at
  https://www.themoviedb.org/settings/api
- `auth_username` / `auth_password` — optional HTTP Basic Auth **for Programmarr itself**. **Both blank = auth disabled.** When set, every backend request requires them.
- `tunarr_username` / `tunarr_password` — optional credentials for **Tunarr's own** basic auth (Tunarr #1865). Blank = Tunarr is open. Editable in Settings → Connections; the password masks like other secrets. Every Tunarr call in every module goes through `channel_engine.tunarr_headers()` — **never hand-roll headers for a Tunarr request**, or auth works in some code paths and not others (`test_tunarr_auth.py` guards this). The one exception is `status_router.check_tunarr` (Test connections), which builds its header from the given values with `channel_engine.tunarr_basic_auth`: `set_tunarr_auth` is shared by the whole process, so only ever set it to the **saved** login, never to values from a request.
- `recipes_enabled` (bool, default `false`), `recipe_interval_hours` (number, default `12`) — live-channel scheduler (see Live Channels).
- `tunarr_channel_group` (string, optional) — Tunarr `groupTitle` for all created channels (default `"tunarr"`).
- `tunarr_stream_mode` (string, optional) — Tunarr `streamMode`, lowercase enum: `hls`|`hls_slower`|`mpegts`|`hls_direct`|`hls_direct_v2` (default `"hls"`). Applied by `create.py` at channel creation; **not** exposed in the UI.
- `channel_order` (array, optional) — ordered list of category keys controlling channel numbering, e.g. `["marathon","tv_block","movie","franchise","specialty"]`. Omit for the canonical default order. **Editable in Settings → Channel Numbering.** See Channel Numbering Scheme. (Old `channel_blocks` size key is silently ignored.)

> `config_router.save_config` **merge-writes** `config.json`, so editing these (or the `recipes_*`) keys
> by hand survives a Settings save — the UI form only overwrites the keys it manages. (`channel_order`
> is preserved on an empty save, never wiped — see `save_config`.)

## Architecture

Each script's role and the gotcha worth knowing. Flags and exact behavior live in `--help`
and the code — don't restate them here.

- **`programmarr.py`** — CLI entry point. Flat menu (AI / No-AI / Collections / images / sync / quit). Walks first-run config setup, **always probes before deploying**, and pre-deploy asks whether to wipe-and-rebuild or preserve channels below a number (so manual/lower channels and their custom images survive). Accepts JSONL or bare-array LLM output and normalizes to the internal `{"channels":[...]}` dict.
- **`export.py`** — pulls full metadata from the Plex API. Includes **studio** + top-3 billed **actors** plus **Country / Mood / Style** tags (all from the `/all` response, via `_join_tags`) which power the Planner's entity/country/mood/style channels. Auto-detects all movie+TV sections (or scope with `--movie-sections`/`--tv-sections`); cross-references Tunarr to flag unsynced content. Output: `library.csv` + `export_summary.json`.
- **`generate_no_ai.py`** — builds a starter `channels.json` from CSV metadata (decade + genre movie channels, 50+ episode TV marathons; placeholders for franchise/specialty). Numbers channels sequentially using `channel_blocks.assign_numbers` + `channel_blocks.resolve_order`; `--order KEY,KEY,…` overrides category order; `--start N` sets the first number.
- **`channel_blocks.py`** — shared, **pure, importable** channel-numbering logic (no `config.json`/argv). `assign_numbers(order, counts, start)` packs categories tight sequentially; `resolve_order(configured)` validates/fills the configured order against `CANONICAL_ORDER`. Single source of truth for compose, the LLM prompt, and `generate_no_ai`. **Must stay in the Dockerfile `COPY` line.**
- **`generate_from_collections.py`** — one channel per Plex collection via `{"collection":"Name"}`. Manages the collection block (default ch 80+): keeps everything below `--base`, regenerates from `--base` up. Re-run any time Kometa changes collections.
- **`channel_engine.py`** — shared, **pure, importable** resolution engine (no `config.json`/argv/`sys.exit`), so it's safe to import into the long-lived FastAPI process. Holds the resolution helpers, franchise `match_titles` (word-boundary), and the in-place live-channel updaters (`read_channel_programming`, `update_channel_in_place`). Imported by `create.py` at runtime and in-process by `recipes_router.py` — **must stay in the Dockerfile `COPY` line**. `build_library_index` indexes **all** enabled movie and shows libraries (not just the first — a Plex server can expose several, e.g. `TV Shows` + `Cartoons`), and indexes a show that appears in more than one library **once**, preferring the copy with the most playable (non-`missing`) episodes so a dead duplicate can't shadow the real one or inflate the live-diff into churn. **Movies play from a custom show** (Tunarr 2026.10.4 removed the random-slot `movie` slot): `program_channel` → `ensure_movie_show` keeps the channel's "<channel> Movies" custom show current. Shows are only ever found through the channel's **own** schedule (never by name alone) and must be not synced and not missing; then two rules. **Delete** (`deletable_movie_show` — the show deleted with the channel, dropped once a channel no longer plays movies — no movies left, or timeline/list/airdate — after Tunarr confirms the new programming, or replaced after the stale-id fallback): only a show named exactly "<n> Movies" (any case) for the channel's Tunarr name or its guard names; any other show is never deleted. **Reuse** (`reusable_movie_show`, writing the movie list into it and renaming it with the channel): an exact "<n> Movies" wins, the Apply's new name first; otherwise a show ending in " Movies" (left under an old name after a failed show rename) is adopted only when it's the schedule's **only** custom-show slot and isn't "<another Tunarr channel's name> Movies" (checked against the channel list `find_channel_by_number` already read — its `.listing` — no extra request). A non-exact show the stale-id fallback replaces is left in Tunarr. `build_schedule(movie_show_id=…)` emits one `custom-show` slot (`shuffle`, or `next` with the show in release order — **never `chronological`/`alphanumeric`, which crash Tunarr's scheduler for custom shows**), and a refused programming POST raises (deleting a show it just created). Custom-show requests go through `custom_show_api` (compact JSON: 1 MB cap). Minimum Tunarr for movie channels: 1.3.4. Tunarr auth lives here as module state (`set_tunarr_auth` / `set_tunarr_auth_from_config` / `tunarr_headers`) rather than a parameter on ~20 functions — callers pass the values in, so the no-`config.json` rule still holds; **every** caller that loads a config must call `set_tunarr_auth_from_config(cfg)` before hitting Tunarr. `build_library_index` distinguishes a **failed** library fetch from an **empty** one: all libraries failing raises rather than returning an empty index (which would otherwise deploy channels with no content); a partial failure warns and continues. Library reads go through `get_library_programs`, which reads every page of Tunarr 2026.11's paged `{total, result}` reply (Tunarr #2423) and returns older Tunarr's bare-list reply unchanged; if any page fails it returns `None` for the whole library (a failed library), never a partial one — **never call `/media-libraries/{id}/programs` directly** (`export.py` uses it too).
- **`create.py`** — thin CLI wrapper around `channel_engine`. Reads `channels.json`, indexes the Tunarr library (case-insensitive exact title match), and deploys (delete-then-create; `--from N` scopes, `--protect N1,N2` preserves specific channels, `--delete-only N1,N2` deletes only those numbers and keeps everything else — given empty (`--delete-only=`) it deletes nothing; absent = delete everything not protected). Builds 30-day rolling random schedules (no dead air) via `channel_engine.program_channel`. The delete/recreate path is **initial-deploy only** — never for live channels. Before any destructive delete it writes a timestamped **gzipped** `tunarr_backup_<ts>.json.gz` (`backup_channels`: channel + raw `/programming` payload + the custom shows its schedule plays) — the only way back from a wipe of a lineup Programmarr didn't create. Build Channels (surgical) deletes call the same `backup_channels` (into the data dir, `kind="surgical"` → `tunarr_backup_surgical_<ts>.json.gz`). Retention is the last **3 per kind** (each kind's glob matches only its own files), so small Build Channels deletes never rotate out a Nuke backup. In Build Channels, a delete Tunarr refuses — or one that errors, or can't run because Tunarr's channel list can't be read (`channel_engine.read_channels` → None, unlike "not in Tunarr") — is reported as an error and the channel stays in `channels.json`/`managed_names`; an unreadable list also means no backup, which is warned. Probe runs never write one. Deletes go through `channel_engine.delete_channel` (the channel, then its own movie show). **Measured on a real 156-channel Tunarr: 151 MB raw, 12 MB gzipped, ~20s** — that measurement is why it's compressed and why retention is 3 per kind, not 10; don't raise either without re-measuring.
- **`fetch_images.py`** — sets every channel's Tunarr icon. Verified TMDB logos for
  solo-title/marathon/franchise/network/studio channels (the result's name must match the
  query after normalization — never `results[0]`); generated badge art for every other kind
  and any TMDB miss. Badges upload via Tunarr `POST /api/upload/image`. Channels pinned from
  the Channels editor (`"icon": {"pinned": true}` in channels.json) are skipped; the script
  never writes channels.json. `tmdb_api_key` is optional — without it everything badges.
  Dry-run by default; `--apply` to commit.
- **`icon_engine.py`** — shared, **pure, importable** icon policy + verified TMDB searches +
  Tunarr upload/icon helpers (no `config.json`/argv/`sys.exit`). Imported by `fetch_images.py`
  and in-process by `channels_router.py`. **Must stay in the Dockerfile `COPY` line.**
- **`badge_renderer.py`** — shared, **pure** Pillow badge rendering from committed
  `badge_assets/` (Tabler glyphs MIT, Anton font OFL; regenerate via
  `scripts/make_badge_assets.py`). Badges carry the channel name because Plex hides text
  labels once an icon is set. **Module + `badge_assets/` must stay in the Dockerfile `COPY` lines.**
- **`sync_plex.py`** — reconciles Tunarr's XMLTV channel list into Plex's DVR mapping (read-then-update; **never deletes** the DVR). Falls back to printing the XMLTV URL + manual steps.
- **`sync_jellyfin.py`** (beta) — the Jellyfin counterpart: finds Tunarr's M3U tuner + XMLTV guide in Jellyfin's Live TV settings, runs Jellyfin's `RefreshGuide` scheduled task, then checks every Tunarr channel number is in `/LiveTv/Channels`. Exit 2 (deploy screen shows the one-time steps) when the tuner/guide is missing or channels are still missing; exit 1 when Jellyfin/Tunarr can't be read.

## Channel Numbering Scheme

Channels are numbered **sequentially from 1, tight-packed in category order** — no fixed block
sizes, no gaps. 15 marathons → channels 1–15; next category starts at 16. Empty categories
consume no numbers. The only configurable knob is **the order of categories**, stored as
`channel_order` (list of category keys) in `config.json`.

Canonical category order and labels are defined in `channel_blocks.py` (`CANONICAL_ORDER`,
`BLOCK_LABELS`). The full set (in default order):

| Category key | Label | Content |
|---|---|---|
| `marathon` | TV Marathons | 24/7 single-show loops (50+ episodes) |
| `tv_block` | TV Blocks | Themed multi-show rotations |
| `tv_movie_mix` | TV & Movie Mix | Mixed-genre channels spanning shows + films |
| `movie` | Movie Channels | Genre and decade channels |
| `entity` | Studios / Directors / Actors | Curated by creator or studio |
| `network` | Networks | All shows from a single network |
| `programming_block` | Classic TV Blocks | Historical lineups (TGIF, Must See TV…) |
| `franchise` | Franchise & Series | Ordered collections (MCU, Star Wars, etc.) |
| `specialty` | Specialty | Single-movie loops, holiday, niche themes |

**`channel_order` is configurable** via Settings → Channel Numbering (drag up/down) or directly
in `config.json`. An absent or empty `channel_order` key falls back to the canonical order.
Old configs with `channel_blocks` (sizes) are silently ignored — no crash.

**Fresh deploys** start at channel 1; keeping existing channels rounds the start up above the
highest kept one. A Nuke starts one past the highest channel it keeps (channels not managed by
Programmarr, plus the other server's when both are connected), else 1 (see Run.tsx below). All three generators (`/pipeline/compose`, the LLM prompt, `generate_no_ai`)
call `channel_blocks.resolve_order` + `channel_blocks.assign_numbers` — single source of truth.

## channels.json Schema

```json
{
  "channels": [
    {
      "number": 10,
      "name": "Channel Name",
      "shuffle": "ordered",
      "content": ["Exact Title From Plex"]
    }
  ],
  "orphaned": [],
  "suggested_channels": []
}
```

**shuffle values:** `ordered` | `shuffle` | `block`

Content items can be plain title strings **or** Plex collection references
(`{"collection": "Name"}`), freely mixed. Collection refs are expanded to member titles at
deploy time via the Plex API; a not-found collection is warned and skipped. Plain titles must
match Plex names exactly (case-insensitive). A title may appear on multiple channels —
intentional. A title that exists as **both a movie and a show** resolves to whichever has
more playable programs (a series beats a lone film) — pin it with a typed ref
`{"movie": "Title"}` / `{"show": "Title"}` (editor syntax `{movie: Title}`). `/pipeline/compose`
emits typed refs automatically for exactly those colliding titles (#39). Live channels add one more content-ref type (`{"match": "title_contains", …}`),
documented under Live Channels.

**channels.json invariant.** `channels.json` is Programmarr's record of its channels. Planner
builders never write it; only the writers listed below do. Editor Save and the script endpoints
can leave it ahead of Tunarr until Apply or a deploy. Two rules:

1. **Planner-flow builders** (`compose`, `validate`, `discover-prompt`, `apply_collections`)
   read/write **`channels.draft.json`** only — never the deployed record. Abandoning a creation
   can at worst leave a stale draft.
2. **`channels.json` writers in the data dir** (the full list — a new writer must be added
   here; the CLI's `programmarr.py` also rewrites the project-root file when normalizing LLM
   output):
   - `deploy-selective` (`pipeline_router.py`: `_reconcile_channels_json`) — on a successful
     `create.py` exit (Nuke mode), writes the deployed set then clears `channels.draft.json`
     and `deploy_temp.json`.
   - `POST /api/pipeline/surgical-deploy` — Add/Edit mode: diffs draft vs deployed using
     `channel_engine.classify_channels`, executes the minimum Tunarr ops (create/delete/
     update-in-place/skip), then writes the merged managed set to `channels.json` (atomically)
     and clears the draft. The create step passes `--no-delete` to `create.py` so it never wipes existing
     Tunarr channels — it only adds the new ones. Never touches orphan channels; never
     delete-recreates live channels.
   - `POST /api/channels/{number}/apply` — saves one entry and immediately patches Tunarr in
     place; they are always written together.
   - Channels-editor record edits that don't touch Tunarr (`channels_router.save`):
     `PUT /api/channels/{number}` (Save — a rename waits for Apply via `tunarr_name`; the
     URL's number always wins, since an existing channel keeps its number (owner rule 12), and
     a missing `server`/`icon` keeps the old one), `PUT /api/channels` (whole file; renames
     tracked per number like Save), `DELETE /api/channels/{number}` (the Channels-page
     "Stop managing" button; the Tunarr channel stays and shows as an orphan).
   - `POST /api/channels/{number}/icon` — under `deploy_lock`, sets or clears the channel's
     Tunarr icon (uploading a badge if needed), then writes or removes the `icon` pin.
   - Startup server tagging (`channel_tags.tag_files`, from `main.py`) — adds a missing
     `"server"` tag to each channel; changes nothing else.
   - The script endpoints `POST /api/pipeline/no-ai` and `POST /api/pipeline/collections` run
     `generate_no_ai.py` / `generate_from_collections.py --apply`, which write `channels.json`
     in the data dir. The UI doesn't call them.

**Surgical deploy invariants (Add/Edit mode — never relax these):**
- `classify_channels(desired, deployed, prior_managed)` in `channel_engine.py` is the pure,
  testable diff function. Signature:
  `(desired: list[dict], deployed: list[dict], prior_managed: set[str] | None) -> dict`
  with keys `create | delete | update | unchanged | foreign`.
- **Provenance (`prior_managed`):** only channels whose lowercased name appears in
  `prior_managed` (the set of names the planner deployed last time, persisted in
  `planner_state.json["managed_names"]`) are eligible for deletion. Channels NOT in
  `prior_managed` (hand-authored on the Channels page, never built by the planner) go to
  the `foreign` bucket and are **never auto-deleted, created, or updated** by a surgical
  deploy. `channels.json` always includes foreign channels in its output.
- `managed_names` is written into `planner_state.json` on every successful deploy — both the
  surgical path and `_reconcile_channels_json` (the nuke/deploy-selective path). Bootstrapping:
  if `managed_names` is absent, `prior_managed` is empty → nothing is deleted (safe default).
- A changed **live** channel always lands in `update` (update-in-place) — its Tunarr id and
  Plex DVR mapping are preserved. A planner-managed live channel the user **removes** from the
  planner (name in `prior_managed`, absent from `desired`) IS deleted — intent wins. This is
  distinct from delete-RECREATE (which is always forbidden for live channels).
- **Orphan** channels (in Tunarr but absent from channels.json) are never passed into
  `classify_channels` and therefore cannot appear in any bucket.
- **Delete name guard:** a delete targets a number, so the Tunarr channel there must still
  carry one of the record's names (`channel_engine.name_matches(…, guard_names(entry))` — its
  `name` or any pending `tunarr_name`; the same guard updates use). A **different** channel on
  that number isn't ours: nothing is deleted (neither the channel nor its movie show), it isn't
  backed up, the run reports it as an error ("Skipped deleting … left alone"), and the record is
  **dropped** from `channels.json` and `managed_names` (keeping it would refuse on every later
  run). No channel at the number → reported as "already gone" (not counted as a delete) and the
  record is dropped. A refused/errored delete or
  an unreadable channel list keeps the record (see `create.py` above).
- Deletes are backed up first (`create.backup_channels`, same as Nuke — only the channels that
  pass the name guard) and remove the channel's own movie custom show after the channel
  (`channel_engine.delete_channel`).
- **Failures end the run cleanly:** every update and delete catches any exception as that
  channel's error. A failure reading the library or the franchise data (step 0, before Tunarr is
  touched) ends the run with nothing written and the draft kept. A new channel is left out of
  `channels.json` and `managed_names` only when it certainly wasn't made: `create.py` couldn't
  start, or printed `SKIP #N` (skipped before asking Tunarr). Everything else — including
  `FAIL` (a timed-out create may still have made it) — is recorded, so the next run can't make a
  second copy. If the final write fails after Tunarr was changed, the log says so and tells the
  user not to run Build Channels again until it's fixed. The stream body sits inside one try/except so there is **exactly one** final
  `done` (`-1` + redacted error on an unexpected exception); `create.py`'s own `done` is passed
  on as a line.
- **Atomic writes:** the surgical write and `_reconcile_channels_json` write `channels.json` via
  `pipeline_router._write_json_atomic` (temp file in the same dir + `os.replace`), and remove the
  draft (and `deploy_temp.json`) only after that write succeeds — a failed write leaves the old
  file whole and the draft in place.
- The route holds `scheduler.deploy_lock` for the full surgical operation and releases it before
  the final `done` (also on error or a dropped connection).

Channels in Tunarr without a `channels.json` entry are "orphans" — visible on the Channels
page as read-only ("Not managed by Programmarr"). We deliberately do not reconstruct intent
(shuffle/live/franchise rules) from a deployed lineup.

**Commercials (optional).** A channel may carry
`"commercials": {"filler_list_id": "…", "filler_list_name": "…", "pad_minutes": 5}`. At deploy,
`create.py` attaches that Tunarr filler list to the channel (`fillerCollections`) and pads each
show up to the next `pad_minutes` boundary (`build_schedule(pad_ms=…)`), opening a gap that
Tunarr's FillerPicker fills with the clips **between shows** at playback. Absent = off. Applies to
**every** channel type (TV and movie) — density self-adjusts since the gap is per-program (a break
between movies vs. between episodes). The filler list itself is created/managed in Tunarr; the
picker is fed by `GET /api/tunarr/filler-lists`. The field is **per-channel by design**: the
Planner toggle is a blanket convenience that writes the same list onto every channel in a batch,
but each channel can point at a different filler list (the Channels editor already allows this) —
the basis for future era-matched pooling (90s ads → 90s channel; see `docs/ideas.md`).
**Mid-roll (ads inside a show) is deliberately not used — it doesn't stream on hardware-accelerated
(QSV) Tunarr; see [`docs/tunarr-commercials-findings.md`](docs/tunarr-commercials-findings.md).**

**Pending rename (`tunarr_name`).** A rename saved in the Channels editor reaches Tunarr only
on Apply, so until then the entry carries `"tunarr_name"`: a list of every name Tunarr might
still have since its last confirmed one (a timed-out rename may have landed), newest last
(no cap); an older string value reads as a one-item list. Set by
`PUT /api/channels/{number}` and, per number, by `PUT /api/channels` (`channel_engine.note_rename`;
a blank name is refused with 400);
cleared by Apply, or by a Build Channels update, once Tunarr confirms the entry's `name` (set
to just the applied name if another Save renamed it meanwhile). The name-match guard (see Live
Channels) accepts any of those names or `name` (`channel_engine.guard_names`), and still
refuses a name the record never had.

**Icon pin (optional).** A channel may carry `"icon": {"mode": "badge"|"tmdb"|"custom",
"url": "…", "pinned": true}` — written only by `POST /api/channels/{number}/icon` (the
Channels-editor icon control); an editor Save without `icon` keeps it. `fetch_images.py`
skips pinned channels and never writes this field; removing it (the editor's "Reset to
automatic") returns the channel to the automatic art pass.

**Playback structure (optional).** `"playback": {"structure": "interleaved"|"timeline"|"list"|"airdate",
"episodes_per_block": 4}` controls cross-media scheduling: *interleaved* keeps movies in
watch order (the channel's movie custom show in release order, played `next`) with ~N-episode
blocks between (random-slot weights); *timeline* posts a manual
Tunarr lineup in strict release order (show runs air at their premiere position; commercials
padding is a no-op there); *list* (beta) posts a manual lineup in the order the items are listed
(each show's whole run, season/episode order, specials after); *airdate* (beta) posts every
episode and movie by release date, all mixed (undated episodes follow the episode before them;
specials go by their own date). Absent = today's shuffle behavior. Live franchise channels compose
with interleaved/4 by default; editable per channel in the Channels editor.

## API Endpoints

All endpoint tables — **Pipeline**, **Recipe**, **Tunarr**, **TMDB**, **Plex** — live in
[`docs/api.md`](docs/api.md). The router source (`backend/routers/`) is the source of truth.

## Run.tsx — Pipeline Stepper UI

`frontend/src/pages/Run.tsx` is a **single unified stepper** (no tabs). The generation
method is a question on the first screen; the step list is built from the user's choices.

**Flow:** `Setup → Export → Planner → [AI Extras] → [Collections] → Deploy`. Export/Planner
are skipped for *Collections-only*; **AI Extras** appears only when the Planner's "✨ Bring in
AI" toggle is on; Collections only if opted in.

**Durable rules (these outlive any refactor of the step components):**
- **Deploy mode is a binary chosen on the Setup screen:**
  - **🧨 Nuke** — wipe all managed channels (those in `channels.json`) and build fresh. Uses the
    `deploy-selective` path (create.py wipe+rebuild). **Choosing Nuke also starts the Planner over** (see
    "Planner picks are always sticky" below). What it keeps (passed to create.py as `--protect`; the CLI itself is
    unchanged): **channels not managed by Programmarr** always — `_unmanaged_channels`, one read of
    Tunarr's channel list: a Tunarr channel is managed only if a `channels.json` entry on its number
    carries its name (`guard_names`, so a pending rename counts); a number holding an unmanaged
    channel is kept whole (create.py deletes by number), and this run's server's out-of-date record on such a
    number (Tunarr has a different channel there) is dropped by reconcile with a warning (the other
    server's record is never dropped while both are connected); the Setup and
    Deploy steps read the same list from `GET /pipeline/unmanaged-channels` — and **the other server's channels**
    (`_other_server_numbers`) only when Plex and Jellyfin are both connected. With one server
    connected, every managed channel is wiped, the disconnected server's too (their records drop
    out of `channels.json`; the Nuke preview lists them under delete). The start is one past the
    highest kept number (never fills gaps), else 1 — recalculated when the server is switched,
    feeding both the Planner and Collections. The card says what's wiped and kept; "Which
    server?" (both connected) is asked above the Nuke/Edit cards. The probe and `deploy-selective`
    protect the kept numbers (`--protect`) and pass create.py the exact list it may delete
    (`--delete-only`, from `_nuke_delete_numbers`: Tunarr channels that carry their record's name, for
    this server's records — every record's with one server connected — minus kept numbers; one
    `_nuke_scan` read), so a channel created in Tunarr while create.py indexes the library survives; the Deploy screen counts them as kept and disables Deploy while a new
    channel uses one; `deploy-selective` refuses that with 409, with 400 when Tunarr isn't set up,
    and with 502 (nothing deleted) when Tunarr's channel list can't be read (the probe reports the
    same and ends with `done` 1). The Nuke preview (`deploy-preview` mode `nuke`) lists every record
    it deletes (also ones the Planner didn't build — `foreign` is empty) and the kept unmanaged
    channels (`unmanaged`), with a warning flag when Tunarr can't be read. The raw
    `POST /pipeline/deploy` (not used by the UI) still deletes everything not in `protected`. `_reconcile_channels_json` never overwrites a kept record (a new channel on a kept
    number is left out of `channels.json`/`managed_names` and warned).
  - **✏️ Add/Edit** — keep existing channels, numbers continue above the highest existing managed
    channel + 1 (no rounding). Uses the surgical diff deploy path. Defaults to Edit when channels
    exist.
  - An **Advanced** disclosure under Edit mode lets a power user force-wipe specific channels.
- **Planner picks are always sticky** (`data/planner_state.json`):
  - **Saved on every change** via a debounced (~500ms) PUT in `PlannerStep` (guarded by
    `restoredRef` so the first-mount restore never overwrites the file) — except after a Nuke
    click (below).
  - **Restored when the Planner loads** (`plannerStateForMode`), unless the user chose Nuke.
    The restore is cancelled if the Planner unmounts before it finishes. Picks in memory carry
    `loadedFor` (`plannerLoadKey`: Nuke-or-Edit + server); `Run` keys `PlannerStep` on it, so a
    mode or server change remounts and restores afresh, and the autosave never writes picks
    that weren't restored for the current key (no blanks, no leftover Nuke picks). Setup's
    Continue waits for its Tunarr read, and that read is ignored once Setup unmounts, so its
    default mode can't flip under an open Planner.
  - **Choosing Nuke starts over, but saves nothing until the Nuke succeeds** — only a click on
    the Nuke card counts (`handleNuke` sets `nukeChosen`; the Planner and Deploy only see it
    while `setup.mode` is still `nuke`). Setup's automatic Nuke on an empty Tunarr doesn't
    count: the saved picks restore and autosave as usual then. With `nukeChosen` the Planner
    opens with `plannerDefaults` (picks, `curate`, AI, genres/decades, commercials and
    auto-update — the same defaults "Clear all" uses) and **writes nothing**: no autosave, no
    save on build, no DELETE. Its build hands the picks (with the server they were built for —
    the draft's) up to `Run` as `nukePicks`, held in memory, so they survive moving between
    steps. `DeployStep` PUTs them only after `deploy-selective` ends with `done` 0 — that PUT
    keeps the `managed_names` the reconcile just wrote (the PUT keeps them when the body omits
    them); a failed or refused Nuke saves nothing. Backing out changes nothing: leaving Nuke
    (`leaveNuke` — a click on Add/Edit, or Setup switching the mode back to Edit when the user
    returns to it) drops `nukeChosen`, `nukePicks` and the in-memory picks so Edit restores the
    saved picks; changing the server or method drops `nukePicks`; leaving the Run page drops
    everything.
  - **"Clear all"** in the Planner build bar does a full reset to `plannerDefaults`, then calls
    `DELETE /pipeline/planner-state` (which also drops `managed_names`) — except in Nuke mode,
    where it resets in memory only.
  Contains: `activeGenres, activeDecades, selected, curate, aiExtras, commEnabled, commListId,
  commPad, autoUpdate`. API: `GET/PUT/DELETE /api/pipeline/planner-state`.
- **The Planner is deterministic:** selected candidates post as `CandidateSpec[]` to
  `POST /pipeline/compose`, which writes `channels.draft.json` (the AI and collections steps
  append to the same draft; the Deploy step's probe and `deploy-selective`/surgical-deploy both
  read it). Candidates are unchecked by default.
- **The AI layer merges on top** via `POST /pipeline/validate` with `append=true` (collisions
  renumbered, name-duplicates skipped) — it never overwrites the deterministic lineup.
- **Deploy runs a cascade that always completes:**
  - Nuke: `deploy-selective` → (art) → `sync`.
  - Edit: `surgical-deploy` → (art) → `sync`.
  Both stream inline, ending in a per-stage summary. In Edit mode no probe is run — the
  surgical deploy handles all diff logic.
- **The Planner body is a three-section accordion** (`AccordionSection` component, single-open
  at a time, `openSection` index state, Section 0 open initially):
  - **Section 0 — TV:** Marathons + Genre-blocks + **Networks** (from TV `Studio` values above `NETWORK_MIN=3`, via `EntitySection`) + **Classic TV Blocks** (from `programming_blocks.json` matched against library, `BLOCK_MIN=3`; spec carries `titles` field with present shows).
  - **Section 1 — Movies:** genre×decade, sub-genres, broad genres, Studios/Directors/Actors.
  - **Section 2 — TV + Movies:** mixed-genre candidates from `tv_movie_genres` facet (genres
    present in both libraries above `TV_MOVIE_MIX_MIN`) + **Franchises** (expandable cards with
    per-member checkboxes; **detected from TMDB + Wikidata** (P179 "part of the series" / P8345
    "media franchise", conservative label+year match, keyless-friendly) — Plex collections live
    in the separate Collections feature, not here. `data/wikidata_cache.json` alongside the TMDB cache). A background TMDB enrichment scan (`POST /pipeline/tmdb-scan`,
    `GET /pipeline/tmdb-scan/status`) runs each library movie through TMDB once with
    `append_to_response=keywords` (bounded concurrency), caching `belongs_to_collection` **and**
    `keywords` to `data/tmdb_enrichment.json` (keyed by library signature; shared with the themed
    channels). The Planner kicks the scan on mount and shows a progress bar; `GET /pipeline/franchises`
    reads the cache.
  Each section header opens/closes it (collapsing the other). A "Done — continue" footer
  button collapses the current and opens the next. The genres/decades chips and toggle cards
  (AI/commercials/auto-update) sit above the sections; the build bar sits below.

The blow-by-blow of each step's components and props is the code's job — read the `.tsx`.

## Known Limitations

**Plex guide shows channel icons, not text names.** When Plex receives a channel with any icon
in the XMLTV feed, it renders only the icon and suppresses the text label — a Plex design
decision, not a Programmarr bug. Tunarr injects a default icon for every channel, so without
custom icons the guide is a wall of identical icons. `fetch_images.py` now gives **every**
channel an icon: verified TMDB logos where trustworthy, generated name-stamped badges
everywhere else — so the guide is readable even though Plex hides the text labels.
Refreshing/restarting Plex does not change the icon-suppression behavior itself.

## Git Workflow

**Two branches, two images** (`.github/workflows/docker.yml`): `main` → `:latest` (stable) and
`beta` → `:beta` (testing). Every build is also tagged `sha-<short commit>` for pinning. A push
to either branch builds and publishes its image immediately — **pushing is releasing**, so
nothing is pushed without the owner's approval. Features go on `beta` and reach `main` only when
the owner says they're ready. Bug fixes go on `main` as batched patch releases, tested before
pushing; after each bug-fix release, `main` is merged into `beta`.

**Every release commit sets the version** in `frontend/package.json` and `frontend/package-lock.json`
(the version the app shows and the update banner compares comes from `package.json`) and dates its
`CHANGELOG.md` entry.

**GitHub Releases are notes only** — they build nothing. The in-app update banner
(`GET /api/update-check`) reads this fork's releases (`Fatman032/programmarr`, the
newest 100). A pre-release install is offered the highest one, including
pre-releases, so `1.2.0-beta.2` sees `1.2.0-beta.3` and then `1.2.0`. A stable
install is offered only non-pre-releases, so `:latest` is not pointed at a beta.

**SemVer:** patch = fixes/tweaks; minor = new features/UI/flags/endpoints; major = breaking
pipeline/schema/API changes.

**Always:** commit in small focused chunks with verbose what+why messages; **never commit
secrets or personal data** (`config*.json`, `channels*.json`, `*.csv`, `PROMPT.personal.md`
stay gitignored); **keep this file in sync in the same commit** as any behavior change.

## Live Channels (Auto-Updating Channels)

A **live channel** (`"live": true` in `channels.json`) is re-resolved against the Tunarr library
on a schedule and patched **in place**, so it stays fresh as the library grows. Ships **off** by
default (`recipes_enabled: false`).

**Two rules that must never be broken:**
1. **Update in place.** Look the channel up by number and `set_programming` on the existing
   Tunarr id. **Never** delete-and-recreate a live channel — that changes the Tunarr id and
   breaks the Plex DVR mapping. (`create.py`'s delete/recreate path is for *initial* deploy
   only; the scheduler must never use it.) A refused programming update raises — it's never
   reported or recorded as applied. **Name-match guard:** `update_channel_in_place`
   takes `expected_name` (one name, or the entry's `guard_names` — its `tunarr_name` and
   `name`) and refuses to patch (raises) if the Tunarr channel at that number carries any
   other name — so a `channels.json` that has drifted out of sync with Tunarr's
   numbering (two writers on one Tunarr; an orphan shifting numbers) can never silently
   overwrite the wrong channel. The scheduler skips + logs such mismatches instead of scrambling.
2. **Tunarr is the source of truth.** Each cycle diffs freshly-resolved program ids against the
   channel's *current* Tunarr programming and patches **only on a difference**. No state file
   drives correctness — `data/recipe_state.json` is cosmetic UI-only metadata (last-synced
   badges), never read by the diff.

**Title-match content-ref** — word-boundary name matching:
```json
{"match": "title_contains", "value": "Bad Boys", "order": "release_date", "exclude": []}
```
Word-boundary match (so "It" does not match "Little Women"); `order: "release_date"` sorts by the
Tunarr program's `releaseDate`; `exclude` drops false positives. Author-time preview
(`POST /api/recipes/preview`) requires human confirmation before saving — the LLM never auto-authors these.

**Franchise content-ref** — identity-based, for franchises whose members don't share a name:
```json
{"match": "franchise", "name": "Die Hard Collection", "order": "release_date", "exclude": []}
```
Members come from the Planner's cached TMDB (`belongs_to_collection`) + Wikidata franchise
data (`channel_engine.load_franchise_index` / `match_franchise`) — never name matching, so
new sequels join by membership once the scans have seen them (cache refresh stays on the
Planner's scan triggers). Authored by the Planner's per-franchise **"Keep updated"** switch
(`/pipeline/compose` computes `exclude` from unchecked members — the card's member list is
the author-time preview). Cache-miss at compose time falls back to a static channel; at
resolve time it counts as matched-nothing, and the refuse-to-wipe guards keep the channel
intact. Live franchise channels carry `playback: interleaved` by default (see channels.json schema).

**Moving parts** (scheduler loop, `channel_engine` updaters, `recipes_router`, the `Channels.tsx`
authoring UI and status cards), full rationale, rejected alternatives, and history:
[`docs/live-channels-design.md`](docs/live-channels-design.md).

## Issues

Tracked in GitHub Issues (`Fatman032/programmarr`) via the `gh` CLI, using the repo's
default labels (`bug`, `documentation`, `enhancement`, `question`, `duplicate`, `invalid`,
`wontfix`, `accessibility`, `good first issue`, `help wanted`). Draft each issue and get the
owner's OK before posting it.
Bug reports come in through `.github/ISSUE_TEMPLATE/`, which requires the Programmarr and
Tunarr versions and the media-source type — the three fields that explain most reports.
