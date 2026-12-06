# API Reference

Exhaustive endpoint and external-API tables, relocated out of `CLAUDE.md` (which
keeps only a pointer here). The **router source** is the real source of truth — if a
table here disagrees with the code, the code wins. Keep this in sync when endpoints
change; don't restate it back into `CLAUDE.md`.

## Status / Guide API Endpoints (`backend/routers/status_router.py`)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/status` | Connection status: `{tunarr:{ok,url,error?}, plex:{ok,url,error?}}` for the **saved** config. An HTTP error is `ok:false` — a 401 from an auth-protected Tunarr is a failure, not a healthy server |
| POST | `/api/test-connection` | Body `{tunarr_url, tunarr_username, tunarr_password, plex_url, plex_token}`. Tests credentials the user has typed but has **not saved** — this is what lets Onboarding refuse to green-light a typo. Only the sides supplied are tested. A secret sent as the mask falls back to the stored value. Never leaves the tested credential applied to the process. Plex results may carry `token_unverified: true` + a `note` when the server allows unauthenticated local access — the library is readable but the token itself was not proven |
| GET | `/api/guide` | Fetch and parse Tunarr's XMLTV feed. Returns `{channels:[{number,name,icon?}], programmes:[{number,start,stop,title,episode?}], error?}`. Channels sorted by number; timestamps as ISO 8601. Never throws — returns `error` field on failure. |
| GET | `/api/tunarr/channels` | Live channel list from Tunarr: `[{number,name,id?}]` |
| GET | `/api/tunarr/filler-lists` | Filler lists in Tunarr: `[{id,name,contentCount}]` — powers the Commercials picker |
| GET | `/api/update-check?current=<semver>` | Compares the newest published GitHub release against the running version (passed as `current`). Cached server-side ~6 h. Honors the `update_check_enabled` config flag — returns `{"enabled":false}` when off. Returns `{enabled, update_available, current, latest, name, url}`. |

## Channels API Endpoints (`backend/routers/channels_router.py`)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/channels` | Full `channels.json`: `{channels, orphaned, suggested_channels}` |
| PUT | `/api/channels` | Overwrite entire `channels.json`. Each entry is paired with the old entry of the same number and a rename is tracked in `tunarr_name` (like the one-channel PUT); an entry with a new number gets no tracking. 400 if any name is blank. That's all it adds: it does **not** apply the one-channel PUT's number lock or keep an old `server`/`icon` — the body is written as sent |
| GET | `/api/channels/{number}` | Single channel by number; 404 if not found |
| PUT | `/api/channels/{number}` | In-place update of one channel; 404 if not found, 400 if the name is blank. The number in the URL is kept: a different `number` in the body is ignored (an existing channel can't be renumbered). Keeps the old `server` and pinned `icon` when the body doesn't send them; unpin with `POST …/icon` mode `clear`. A rename is tracked in `tunarr_name` until Apply |
| DELETE | `/api/channels/{number}` | **Stop managing** one channel: removes its `channels.json` entry only. The Tunarr channel keeps playing and shows as "Not managed by Programmarr". 404 if not found |
| POST | `/api/channels/{number}/apply` | **Save-and-Apply**: push one channel to Tunarr **in place** (preserves Tunarr id/Plex mapping). The channel must already exist in Tunarr and in `channels.json`. Acquires `deploy_lock` to avoid racing the scheduler. Returns `{ok,number,program_count}`; 404 if not in `channels.json`, 400 if Tunarr isn't set up, 409 on engine error — including Tunarr refusing the new programming (never reported as ok). A movie or mixed channel's movies go in its "<channel> Movies" Tunarr custom show, created or refreshed here and renamed with the channel. |
| POST | `/api/channels/{number}/icon` | Set/pin the channel's Tunarr icon. Body `{"mode": "badge"\|"tmdb"\|"custom"\|"clear", "url"?}`. badge/tmdb/custom pin the choice in channels.json (skipped by automatic art passes); clear resets to the Tunarr default and unpins. 409 if the channel isn't deployed or no verified TMDB logo exists. |
| GET | `/api/library/titles` | Titles from `library.csv` (for autocomplete) |
| GET | `/api/library/lookup` | **The editor's Add box.** `?title=&kind=movie\|show&server=plex\|jellyfin&refresh=`. Every movie/show in the Tunarr library with exactly this title: `{matches:[{kind,title,year,entry}]}` (empty when none — the Add box then refuses the title and adds nothing). Uses the cached library read (`channels_router._cached_library`): a read older than ~5 min is stale; it is served after a quick `/api/version` check (2 s) while one background re-read replaces it (not started while `deploy_lock` is held). The channel reviews use the cache the same way; Save and Apply never uses a stale read (it reads now). 400 if Tunarr isn't set up; 503 if Tunarr can't be reached or its library can't be read — the Add box then adds nothing |

## Pipeline API Endpoints (`backend/routers/pipeline_router.py`)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/pipeline/libraries` | List Plex library sections filtered to `movie` and `show` types (`{key, title, type}`) |
| POST | `/api/pipeline/export` | SSE-stream `export.py`; JSON body `{"no_crossref": bool, "movie_sections": ["1","2"], "tv_sections": ["3"]}` — sections are Plex section keys; `null` = auto-detect, `[]` = skip that type |
| GET | `/api/pipeline/csv` | Download `library.csv` |
| GET | `/api/pipeline/csv/info` | Stats: rows, movies, tv_shows, skipped counts, preview lines |
| GET | `/api/pipeline/facets` | **Facets v2** — one CSV pass returning everything the Planner candidate list needs: `genres:{canonical,more}` (canonical always present; `more` ≥ `min_items`), `decades`, `genre_decade` matrix (≥6), `blends` genre-pairs (≥6), entity lists `studios`(≥4)/`directors`(≥3)/`actors`(≥4, capped 60), `tv_genres`(≥3), `marathons` (every show with ≥2 episodes, `{title,episodes,seasons}` sorted desc — drives the per-show marathon candidates), `networks` (TV Studio values ≥ `NETWORK_MIN=3`, same `{value,count}` shape as studios), `tv_movie_genres`, plus `movies`/`tv_shows`/`marathon_count`. Thresholds are module constants in `pipeline_router.py`. |
| GET | `/api/pipeline/programming-blocks` | **Classic TV Blocks catalog.** Reads `programming_blocks.json` (repo root / `/app` in Docker), intersects each block's `shows` against the library TV titles (case-insensitive), returns blocks with `present_count ≥ BLOCK_MIN=3`. Shape: `[{name, era, network, shows, present_shows, present_count}]`. |
| GET | `/api/pipeline/franchises` | **Franchise candidates** — on-demand, cached. Returns `[{name, source, members:[{title,year,type}]}]` where members are filtered to titles present in `library.csv`. Source 1 (`source="plex"`): fetches all Plex collection children via `/library/metadata/{ratingKey}/children`. Source 2 (`source="tmdb"`, only if `tmdb_api_key` configured): looks up `belongs_to_collection` per movie, groups by collection, keeps collections with ≥ `FRANCHISE_MIN=2` library members not already covered by a Plex collection. Results cached to `data/franchise_cache.json` keyed by CSV mtime+size. Pass `?refresh=1` to force re-scan. Network/TMDB failures return Plex-only results — never 500s. |
| POST | `/api/pipeline/compose` | **Planner v2 deterministic resolver.** Body `ComposeRequest{specs:[CandidateSpec], start}`. Each `CandidateSpec{kind, …}` (`kind` ∈ genre / genre_decade / blend / studio / director / actor / tv_genre / marathon / tv_movie_mix / **network** / **programming_block** / **franchise**) is resolved against `library.csv` into a title list; empties skipped + reported. `network` matches TV show `Studio` values; `programming_block` intersects spec's `titles` field with library TV show titles; `franchise` intersects spec's `titles` against both movies + TV, sorted by year ascending. Writes **`channels.draft.json`** with sequential tight-packed numbering. Returns `{count, channels:[{number,name,items}], skipped}`. |
| GET | `/api/pipeline/prompt` | **Legacy** — fetch full `PROMPT.md` (meta header included) with `{TARGET}`, preferences, and `start` (block offset) injected; query params: `target`, `preferences`, `start`. |
| POST | `/api/pipeline/prompt` | Body `PromptOptions{target, preferences, start, include_genres, exclude_genres, include_decades, exclude_decades, include_types, exclude_types}`. Strips the meta header above the first `---` and injects a `## What To Build` section. |
| POST | `/api/pipeline/validate` | Parse/validate LLM output (file upload or raw text), write **`channels.draft.json`**. With form field `append=true`, **merges** on top of the existing draft — colliding numbers bumped to next free slot, name dupes skipped; returns `added` + `skipped_dupes`. |
| POST | `/api/pipeline/discover-prompt` | Build the AI-extras prompt, seeded with **`channels.draft.json`** lineup and numbering from `max+1`. Body `DiscoverOptions{discover, curate_pools}`. Returns `{content, start, existing_count}`. |
| POST | `/api/pipeline/no-ai` | SSE-stream `generate_no_ai.py`; query params `start`, `genres`, `decades`, `types`, `min_items` passed through as the matching `--` flags |
| GET | `/api/pipeline/collections` | Fetch all Plex collections (id, name, count, section, summary, has_poster) |
| GET | `/api/pipeline/collections/{id}/poster` | Proxy Plex collection poster image |
| POST | `/api/pipeline/collections/apply` | Append selected collections into **`channels.draft.json`** |
| POST | `/api/pipeline/probe` | SSE-stream `create.py --probe` on **`channels.draft.json`** (else `channels.json`); query params `from_channel`, `protected` (comma-separated numbers to preserve). Channels not managed by Programmarr (`_unmanaged_channels`: Tunarr channels with no `channels.json` entry on that number carrying their name — `channel_engine.guard_names`, so a pending rename still counts as managed) and, when Plex and Jellyfin are both connected, the other server's channels (`_other_server_numbers`: channels in `channels.json` tagged for the server this draft isn't for) are added to `--protect`, so the preview never lists them as "Would delete". It also passes `--delete-only` with the same exact delete list deploy-selective uses, so the preview matches. If Tunarr isn't set up or its channel list can't be read, create.py isn't run: the stream is one `ERROR:` line and `done` with `returncode` 1. |
| POST | `/api/pipeline/deploy` | SSE-stream `create.py`; query params: `protected` (comma-separated channel numbers to preserve), `no_delete` (bool). **Raw endpoint (the UI doesn't call it): unless `no_delete`, it deletes every Tunarr channel not in `protected` — including channels not managed by Programmarr and the other server's.** Use `deploy-selective` for a Nuke that keeps them. |
| POST | `/api/pipeline/deploy-selective` | JSON body `DeployRequest{selections, protected_numbers, no_delete}`; reads **`channels.draft.json`**, filters to selected entries, writes `deploy_temp.json`, SSE-streams `create.py`. A Nuke only wipes managed channels: channels not managed by Programmarr (`_unmanaged_channels`, by number and name; a number holding one is kept whole) and, when both servers are connected, the other server's channels (`_other_server_numbers`) are protected; with one server connected the disconnected server's channels are wiped like the rest. create.py gets `--protect` (kept numbers) plus `--delete-only` — the exact numbers it may delete (Tunarr channels carrying their `channels.json` record's name, for this run's server — every record's with one server connected — minus kept numbers; possibly empty = delete nothing), so a channel created in Tunarr during the deploy is never deleted. A selected channel whose `deploy_number` is one of those kept numbers is refused with **409** (readable `detail` naming the numbers) before anything is written; if Tunarr isn't set up it's refused with **400**, and if its channel list can't be read with **502** (nothing written or deleted). A `channels.json` record on a number kept only because Tunarr has a different channel there is out of date: reconcile drops it and logs a `WARNING` line (only this run's server's records; with both servers connected the other server's record is kept). On `returncode=0`, runs `_reconcile_channels_json` to write `channels.json` from the deployed set and clean up staging files; a kept (protected) record is never overwritten — a new channel on a kept number is left out of `channels.json`/`managed_names` and reported as a `WARNING` line. |
| GET | `/api/pipeline/unmanaged-channels` | The Tunarr channels a Nuke keeps because Programmarr doesn't manage them (`_unmanaged_channels`): `{readable, channels: [{number, name}]}`; `readable: false` when Tunarr isn't set up or its list can't be read. Used by the Build Channels Setup and Deploy steps. |
| POST | `/api/pipeline/deploy-preview` | Body `{mode}` (`"edit"` or `"nuke"`); no Tunarr writes. Edit: the surgical diff buckets (`create`/`update`/`delete`/`unchanged`/`foreign`/`other_server`). Nuke: draft → `create`; every `channels.json` record of this server (plus the disconnected server's when only one is connected) → `delete`, except on a number holding a channel not managed by Programmarr; `foreign` is empty; `unmanaged` lists the kept unmanaged channels and `unmanaged_unreadable` is true when Tunarr's list couldn't be read. |
| POST | `/api/pipeline/surgical-deploy` | **Build Channels (Add/Edit).** Diffs `channels.draft.json` against `channels.json` (`channel_engine.classify_channels`): updates in place, deletes, then creates via `create.py --no-delete`; writes `channels.json`. Deletes first write a `tunarr_backup_surgical_*.json.gz` (same helper as Nuke; last 3 kept, separately from Nuke's) and remove each deleted channel's own "<channel> Movies" custom show after the channel. A delete first checks the name: the Tunarr channel at that number must still carry the record's name or a pending `tunarr_name` (the guard updates use). A different channel there is left alone (not deleted, not backed up, its movie show untouched), reported as an error, and the record is dropped from `channels.json` and `managed_names`. A refused update or delete is reported as an error; a channel Tunarr refused to delete (or that couldn't be deleted because the delete errored or Tunarr's channel list couldn't be read) stays in `channels.json`. A failure reading the library or the franchise data ends the run before Tunarr is touched, with nothing written and the draft kept. A new channel is left out of `channels.json` only when `create.py` couldn't start or skipped it (`SKIP`, no content); a `FAIL` is still recorded (Tunarr may have made it). `channels.json` is written all at once (temp file + replace, retried briefly on a Windows file lock) and the draft removed only after that; if that write fails after Tunarr was changed, the log says not to run Build Channels again until it's fixed. SSE stream; always ends in exactly one `done` (`returncode` 0 = clean, 1 = finished with errors, -1 = stopped by an unexpected error, with `error`). |
| POST | `/api/pipeline/images` | SSE-stream `fetch_images.py --apply` |
| POST | `/api/pipeline/sync` | SSE-stream `sync_plex.py` |

## Recipe API Endpoints (`backend/routers/recipes_router.py`)

Live-channel endpoints. Unlike the pipeline router (which spawns scripts as subprocesses), this
router imports `channel_engine` **in-process** — it adds `PROGRAMMARR_SCRIPTS` to `sys.path` so the
engine module (which lives at `/app`, not `/app/backend`) is importable. This is the same wiring the
scheduler reuses.

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/recipes/preview` | JSON body `{value, exclude?, order?, match?}`; previews the resolved titles for a live ref before saving. `match` is `"title_contains"` (default, word-boundary name match via `match_titles`) or `"franchise"` (cached-membership identity resolution via `match_franchise`, backed by the same TMDB/Wikidata data the Planner uses — `value` is the collection/franchise name). Returns `{value, match, order, count, matches:[{title, year}]}` |
| GET | `/api/recipes/status` | Scheduler state: `{enabled, paused, running, interval_hours, next_run_seconds, live_count, last_cycle, channels}`. `next_run_seconds` = seconds to next auto cycle (null if disabled/paused); `channels` = per-channel sync metadata from `recipe_state.json` |
| POST | `/api/recipes/run` | Run one cycle on demand. `apply=true` (default) patches; `apply=false` is a dry run (detect + log, no Tunarr writes). `only=<number>` scopes the cycle to one live channel. Same code path the background loop uses |
| POST | `/api/recipes/pause` | `paused=true\|false` — runtime kill switch; halts/resumes the loop without a restart |
| POST | `/api/recipes/config` | JSON body `{enabled, interval_hours}`; **merge-writes** config.json (`recipes_enabled`, `recipe_interval_hours`) so it never clobbers connection/auth keys. Returns the new status |

## Tunarr API Endpoints Used

- `GET /api/media-sources` — discover Plex source and library IDs
- `GET /api/media-libraries/{id}/programs` — all episodes/movies in a library (paged since Tunarr 2026.11; read via `channel_engine.get_library_programs`)
- `GET /api/transcode_configs` — fetch transcode config ID at runtime
- `GET /api/channels` — list existing channels
- `POST /api/channels` — create channel
- `DELETE /api/channels/{id}` — delete channel
- `POST /api/channels/{id}/programming` — set rolling schedule (body: `{"type":"random","programs":[...],"schedule":{...}}`; schedule requires `padStyle` and `randomDistribution` as of current Tunarr version)
- `PUT /api/channels/{id}` — update channel settings (used by `fetch_images.py` to set `icon.path`)

## TMDB API Endpoints Used

- `GET /3/search/tv?query=...` — search for TV show by title
- `GET /3/search/movie?query=...` — search for movie by title
- `GET /3/tv/{id}/images?include_image_language=en,null` — fetch logo images for a TV show
- `GET /3/movie/{id}/images?include_image_language=en,null` — fetch logo images for a movie
- Images served from `https://image.tmdb.org/t/p/original/{file_path}`

## Plex API Endpoints Used

- `GET /library/sections` — discover library section keys
- `GET /library/sections/{key}/all?type=1` — all movies with full metadata
- `GET /library/sections/{key}/all?type=2` — all TV shows with full metadata

No dependencies beyond the Python standard library.
