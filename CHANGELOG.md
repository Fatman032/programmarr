# Changelog

All notable changes to Programmarr are documented here. This project follows
[Semantic Versioning](https://semver.org/) and the spirit of
[Keep a Changelog](https://keepachangelog.com/).

## [1.2.5] — 2026-12-16

### Fixed

- **A beta install now sees newer beta releases** (#13, thanks Yurii201811). The update check now
  orders beta versions properly (`1.2.0-beta.2` before `beta.10` before `1.2.0`). A beta install is
  offered the newest release, betas included; a stable install the highest version that isn't a
  pre-release (a `-beta` tag counts as one even if it wasn't marked). Drafts are skipped. The
  release list is read from GitHub at most once every 6 hours.

## [1.2.4] — 2026-12-05

### Added

- **`create.py --delete-only N1,N2`** (#24). For CLI users: only the listed channel numbers are
  deleted, and every other channel is kept. The web app's Nuke uses it. Without it, `create.py`
  works as before.

### Fixed

- **Nuke no longer deletes channels made directly in Tunarr** (#24). A Nuke deleted every channel
  in Tunarr, including ones you made there yourself (shown as "Not managed by Programmarr"). It
  now deletes only Programmarr's own channels and keeps the rest:
  - a channel counts as Programmarr's only if its number and name match Programmarr's record (or
    a rename saved in the editor but not applied yet). A channel that was replaced or renamed in
    Tunarr is kept, and Programmarr drops its out-of-date record (the log says so). With Plex and
    Jellyfin both set up, only this server's records are dropped; the other server's wait for
    that server's own run;
  - a Nuke deletes only the exact channels it listed before starting, so a channel you create in
    Tunarr while the Nuke runs is kept too;
  - if Tunarr's channel list can't be read, the Nuke is refused and nothing is deleted, because
    Programmarr can't tell which channels are its own. The Nuke card warns about this before you
    start;
  - the preview before a Nuke lists every channel it deletes (it used to call channels the
    Planner hadn't built "untouched", though a Nuke deleted them) and the channels it keeps.

- **Nuke numbers new channels above the ones it keeps** (#24). A Nuke numbered from #1, on top
  of any channel it kept. With Plex and Jellyfin both set up it numbered on top of the other
  server's channels, and the card said "Wipe all". Now:
  - the Nuke starts one past the highest channel it keeps (channels not managed by Programmarr,
    plus the other server's when both are set up), or #1 if it keeps none. Gaps aren't filled. The
    start changes when you switch the server, and it's used by the Planner lineup and by "Just my
    collections";
  - the card says what's wiped and what's kept, e.g. "Wipe your 9 Programmarr channels and build
    fresh from #11. 1 channel not managed by Programmarr is kept." With both servers set up:
    "Wipe this server's (Plex) channels and build fresh from #N. Your Jellyfin channels are
    kept.";
  - "Which server?" is asked first, above the Nuke / Add-edit choice;
  - the deploy screen counts kept channels, marks a new channel on one of their numbers as a
    conflict, and greys out Deploy until it's renumbered;
  - the check before deploying no longer lists kept channels as "Would delete";
  - if a new channel still uses a kept number, the deploy is refused before anything changes,
    and Programmarr's record of a kept channel is never replaced by a new one.
  With only one server set up, a Nuke wipes all of Programmarr's channels, including any made
  for a server that's no longer set up (the card says how many, e.g. "including 4 Jellyfin
  channels"). The other server's channels are only kept while both servers are set up.

- **Choosing Nuke starts the Planner from scratch.** Choosing Nuke on the Setup screen left the
  Planner showing your old picks the next time it opened. It now opens with nothing ticked, the
  genres and decades back to their defaults, and AI, commercials and auto-update off (the same as
  "Clear all"). Your old picks are kept until the Nuke deploy succeeds, and only then replaced by
  the picks you made for it: backing out (going back to Setup, choosing Add/Edit, or leaving the
  page) or a Nuke that fails changes nothing, and Add/Edit still brings your saved picks back.

- **Build Channels only deletes its own channel** (#6). When you untick a channel in the Planner,
  Build Channels deleted whatever channel was on that number in Tunarr, even one that had been
  renamed or replaced there. It now checks the name first (the channel's name, or a rename saved
  in the editor but not applied yet). If Tunarr has a different channel on that number, it's left
  alone, the log says so ("Skipped deleting #N 'X': Tunarr has 'Y' there — left alone") and the
  run counts it as an error. Programmarr also forgets the channel it had there (removed from its
  channel list and from the Planner's list of channels it built), because keeping the record
  would make every later Build Channels refuse again. The channel that is in Tunarr shows on the
  Channels page as "Not managed by Programmarr".

- **Build Channels can't get stuck or half-save** (#21). If something went wrong partway through
  Build Channels, the deploy screen could keep spinning forever, and Programmarr's channel list
  (channels.json) could be left half-written. Now:
  - the deploy screen always finishes, and shows what went wrong in its log (also when the
    connection drops, or when the run is refused before it starts);
  - a failed channel update is reported for that channel and the others still go ahead;
  - if the library can't be read from Tunarr, nothing is changed and your Planner picks are kept
    for another try;
  - the channel list is saved all at once, so it's either the old one or the new one, never half
    of each, and your Planner picks are only cleared once it's saved. Nuke saves it the same way;
  - a new channel that was skipped because none of its content was found in Tunarr isn't added
    to the channel list, so the next Build Channels tries it again;
  - if the channel list can't be saved after Tunarr was changed, the log says so and asks you not
    to run Build Channels again until it's fixed;
  - a removed channel that was already gone from Tunarr is reported as "already gone" instead of
    "Deleted".

- **Saving in the channel editor keeps a pinned icon** (#4). Save dropped the icon picked with the
  editor's icon control, so the next art pass could replace it. It now stays until you change it
  there or click "Reset to automatic".

- **The bulk channel save remembers renames** (#9). `PUT /api/channels` now tracks a renamed
  channel's old name the way the editor's Save does, so Save and Apply can still find it in
  Tunarr. A blank channel name is refused. Nothing in the app uses this route today.

- **The channel editor warns about a blank name** (#10). The Name field now says "A channel needs a
  name" while it's empty, and Save and Apply stays greyed out until it's filled.

- **Names with accents save correctly on Windows** (#12). Programmarr read some of its files
  (channels.json, config.json, the live-channel state files) in Windows' own text encoding instead
  of UTF-8, so saving a channel in the editor could turn "Café" into "CafÃ©". Every text file is
  now read and written as UTF-8. Docker installs were not affected.

- **The Add box follows a changed Tunarr** (#20). After changing the Tunarr address in Settings,
  the channel editor's Add box kept showing the old Tunarr's library for up to five minutes. It now
  reads the new Tunarr straight away. The rule pick-lists (genres, studios and so on) do the same
  when the Plex or Jellyfin address changes. Repeat lookups on the same server still reuse the
  last read, so Tunarr isn't read any more often than before.

- **Error messages are plain text** (#14). A red error pop-up showed the server's raw reply, like
  `{"detail":"A channel needs a name"}`. It now shows just the message. Errors when starting a
  deploy or other streamed step now say what went wrong instead of only an HTTP code.

- **The Dashboard guide has one scrollbar** (#25). The row of times above the guide drew its own
  horizontal scrollbar, so the guide showed two. The time row still scrolls along with the guide,
  but only the guide's own scrollbar is shown.

- **The Dashboard guide's times run the whole length of the guide.** On a wide screen the times
  stopped six hours in while the shows kept going. The guide now shows up to the next 24 hours,
  with times all the way along; Tunarr's own guide has the rest.

- **The update banner checks this fork's releases** (part of #13). It was checking the original
  project's releases, so it never offered this fork's updates.

### Changed

- **An existing channel's number can't be changed**, in the channel editor or through
  `PUT /api/channels/{number}` (#3). The editor let you type a new number for a channel that
  already exists, which put Programmarr's record out of step with Tunarr and the Plex guide. The
  number now shows as plain text, with no box to type in, and the save ignores any other
  number. Only a new channel asks for a number.
- **The Channels page's trash button says what it does** (#17). It's now "Stop managing": it
  removes the channel from Programmarr only, and the channel keeps playing in Tunarr and Plex
  (shown as "Not managed by Programmarr"). The confirm explains that to delete it from Tunarr
  instead, you click Cancel, then untick it in the Planner and run Build Channels; once it's no
  longer managed, it can only be deleted in Tunarr itself. If the Planner still has it ticked,
  the next Build Channels will try to make a second copy. What the button does is unchanged.
- **`docker-compose.yml` pulls `ghcr.io/fatman032/programmarr:latest`** (#11). README, the CLI guide,
  the issue-form links and the Wikidata User-Agent now point at this fork too. The CLI guide no
  longer says the scripts need nothing beyond Python itself: install
  `backend/requirements.txt` first (Pillow draws the channel badges).
- Internal: the GitHub Actions workflows moved to the Node 24 versions of their actions.

### Notes

- **If you copied an older `docker-compose.yml`**, change its `image:` line to
  `ghcr.io/fatman032/programmarr:latest`, then run `docker compose pull` and
  `docker compose up -d`.

## [1.2.3] — 2026-12-04

### Fixed

- **Reads Tunarr 2026.11's library list** (#22). Tunarr 2026.11 sends its library list in pages
  instead of all at once, and Programmarr crashed reading it: deploys, Save and Apply, live-channel
  updates, the Add box and exports all failed. Programmarr now reads every page, and still works
  with older Tunarr. If a page can't be read, that library counts as unreadable (the existing
  warning) rather than being used half-read. Ported from the upstream fix by jamesmattson
  (upstream #43).

- **Movie and mixed channels work with Tunarr 2026.10.4 and newer.** Tunarr 2026.10.4 removed the
  schedule slot Programmarr used for a channel's movies, so creating a movie or mixed TV + movie
  channel failed, and Save and Apply or a live update of one changed nothing. A channel's movies
  now play from a Tunarr custom show (see Changed). TV-only channels and the timeline, list and
  air-date play orders were not affected.

- **A failed Tunarr update is reported.** Save and Apply, Build Channels and live-channel updates
  said a channel was updated even when Tunarr refused the new programming. They now show it as
  failed, and the channel keeps its old schedule (a movie channel's movie list may already be
  updated).

- **Build Channels backs up before deleting.** Removing a channel in Build Channels now writes a
  `tunarr_backup_surgical_*.json.gz` first, like Nuke always did (the README already said every
  delete was backed up).

- **Build Channels reports a delete Tunarr refused.** It used to say "Deleted" and drop the channel
  from Programmarr's list even when Tunarr kept it. It now shows the delete as failed and keeps the
  channel, so Programmarr and Tunarr still agree. The same goes when Tunarr's channel list can't be
  read or the delete hits an error, and a backup that couldn't be written says so.

- **The version number is right again** (#15). The version Programmarr shows, and the one the
  update banner compares, now matches the release. 1.2.1 and 1.2.2 still called themselves 1.2.0,
  and the frontend lock file said 0.7.0.

- **The image installs the exact package versions it was tested with**, so a new release of a
  library can't break it. One did: every page failed to load.

### Changed

- **Programmarr makes a custom show for each movie or mixed channel**, named "<channel> Movies"
  (it appears on Tunarr's Custom Shows page). Programmarr keeps its movie list current, renames it
  with the channel and deletes it when it deletes the channel. Ordered and interleaved channels
  keep the movies in release order. Tunarr's own upgraded "<channel> Movies" shows are taken over.
  The only show Programmarr ever deletes is "<channel> Movies" on that channel's own schedule. A
  show synced from a playlist, or a show with any other name, is never deleted: it may be one you
  made or one another channel uses. It writes its movie list into a show the channel already plays, never a synced
  one: "<channel> Movies", or — when that's the channel's only custom show and it isn't named for
  another channel — a "… Movies" list left under the channel's old name after a rename (reused,
  not doubled). Backups now include the deleted channels' custom shows.

- **A channel that stops playing movies drops its movie list.** When a channel no longer has
  movies, or switches to the timeline, list or air-date play order, Programmarr deletes its
  "<channel> Movies" custom show once Tunarr has taken the new schedule.

- **Nuke and Build Channels backups are kept separately.** Each keeps its own 3 most recent, so
  a few small Build Channels deletes no longer push out your last Nuke backup.

### Notes

- **Movie channels need Tunarr 1.3.4 or newer.** On older Tunarr, creating a movie channel stops
  with "movie channels need Tunarr 1.3.4 or newer".
- **After updating Tunarr to 2026.10.4 or newer**, existing movie channels keep playing, but Tunarr's
  upgrade only copies the movies that fit the channel's current month into their new list. Save
  and Apply each movie channel once to bring back its full list; live channels fix themselves at
  their next refresh.

## [1.2.2] — 2026-12-04

### Security

- **Test connections uses only the login typed on the screen.** It no longer changes the Tunarr
  login the rest of Programmarr uses.
- **Error messages and the run log no longer include the Plex token.** The collection list and
  collection posters send the Plex token as a header, and a failed poster fetch shows a plain
  "Could not fetch poster" with the details kept in the server log. Plex errors printed by
  export, collections, Live TV sync and channel building hide the token, and channel-art lookups
  hide the TMDB key in the errors they log.

## [1.2.1] — 2026-12-01

Security fixes (#23). The problems were reported privately to upstream Programmarr by
NateAtOrgTech and fixed there by jamesmattson; this release ports that fix and extends it to
the Jellyfin API key.
Upgrade promptly if port 7979 is reachable by anyone you don't fully trust, and consider
changing your Plex token, Jellyfin API key and Tunarr password.

### Security

- **Saved secrets can no longer be sent to another server** (critical). Settings shows saved
  secrets as `••••••••`, and Programmarr swapped the real secret back in even when the request
  named a different URL, so anyone who could reach Programmarr could receive your Plex token,
  Jellyfin API key or Tunarr password. A saved secret is now used only for the URL it was saved
  with: changing a Plex, Jellyfin or Tunarr URL in Settings means re-typing its token, key or
  password (Save shows an error until you do). The connection checks (**Test connections** on
  the setup screen and the Dashboard status) send the Plex token as a header instead of in the
  URL, and their error messages no longer repeat the URL.
- **Other websites can no longer drive Programmarr** (high). The wildcard CORS policy is removed
  (the web app is same-origin and never needed it), and requests that change something are
  refused (403) when a browser says they came from another site. Scripts and `curl` are not
  affected.
- **Your Tunarr login is no longer sent to TMDB** (low). The channel-art lookups also hide the
  TMDB API key (and any Plex token) in the request errors they log.
- The login check uses a constant-time comparison, and an unreadable `config.json` now refuses
  requests (503) instead of silently turning the login off. Config saves are atomic.

### Fixed

- **Export and channel art now work when Tunarr has a login** (upstream #46). `export.py` and
  `fetch_images.py` never applied the Tunarr credentials, so the export quietly skipped its Tunarr
  check and the art stage couldn't set icons.

## [1.2.0] — 2026-11-19

The stable release of the 1.2.0 betas. The code is the same as 1.2.0-beta.3 — nothing has changed
since. If you're coming from 1.1.x, here is what's new (details in the beta sections below):

### Highlights

- **Jellyfin support.** Use Plex, Jellyfin, or both. Setup, Export/Scan, the library picker,
  collections, live rules and Live TV sync all work with Jellyfin. Jellyfin has no Mood/Style tags,
  so those Planner channels stay Plex-only.
- **One server per channel.** Every channel is tagged with the one server its content plays from and
  never mixes Plex and Jellyfin copies. With both servers set up, Build Channels asks which server a
  run is for, and a run only touches that server's channels. On upgrade, existing channels are
  tagged Plex.
- **Better matching.** Items are matched by TMDB, then IMDB, then the server's own id, then Tunarr's
  id, and only then by exact title + year when that names exactly one item.
- **Two new play orders** in the Channels editor's Playback structure: **List order** and
  **Air-date order**.
- **Programmarr goes easy on Tunarr.** Library reads ask only for the servers they need, only one
  runs at a time, and Save and Apply reuses the editor's recent read — a save takes seconds.
- **Add/update improvements.** Choose the channel number for new channels, see existing channels'
  real numbers in the preview, and deploy with one click instead of two. The Planner no longer
  forgets which channels it built.
- **The export file is now `library.csv`** (it was `plex_library.csv`).
- **Fixed:** renaming a channel in the Channels editor now works; the browser no longer keeps
  showing old screens after an update.

### Notes

- **Known issues:** the play order is set in two places in the channel editor — *Shuffle mode* at
  the top and *Playback structure* further down (List order, Air-date order and Timeline are in
  Playback structure, and they ignore Shuffle mode); renaming a channel the Planner built can make
  the next Build Channels add a second copy under the Planner's name; a channel deleted directly in
  Tunarr stays in Programmarr's list.
- After installing this update, press Ctrl+F5 once in the browser so it loads the new screens
  (needed when coming from 1.1.x or an earlier beta; after that it always loads the current version).

## [1.2.0-beta.3] — 2026-10-27 (BETA — Jellyfin support and the new play orders are beta)

### Fixed

- **The browser could keep showing the old screens after an update.** Until you pressed Ctrl+F5, the
  browser could hold on to the previous version of Programmarr. It now always loads the current one
  (press Ctrl+F5 one last time after installing this update).
- **Renaming a channel in the Channels editor works.** Changing a channel's name and clicking
  **Save and Apply** failed with a name-mismatch error, and afterwards live auto-update and Build
  Channels could skip that channel. The new name now reaches Tunarr. Programmarr still refuses to
  change a Tunarr channel whose name it doesn't recognize, so it never edits the wrong channel.

### Changed

- Saving a channel with a blank name now shows an error. Before, the blank name was saved, **Save
  and Apply** failed with a confusing name-mismatch error, and live auto-update then skipped the
  channel.
- When Build Channels updates a channel, it now also fixes the channel's name in Tunarr if it
  differs from the Planner's only in capital letters.

### Notes

- **Known issues in this beta:** the play order is set in two places in the channel editor —
  *Shuffle mode* at the top and *Playback structure* further down (List order, Air-date order and
  Timeline are in Playback structure, and they ignore Shuffle mode); renaming a channel the Planner
  built can make the next Build Channels add a second copy under the Planner's name; a channel
  deleted directly in Tunarr stays in Programmarr's list.

## [1.2.0-beta.2] — 2026-10-25 (BETA — Jellyfin support and the new play orders are beta)

### Added

- **Two new play orders (Channels editor → Playback structure).** Both play the channel straight
  through, then start over:
  - **List order** — the items in the order they're listed: each show's whole run in episode order
    where it's listed (specials after the run), each movie where it's listed. A hand-built marathon
    (all of one show, then its movie, then the next show) can now be made in Programmarr.
  - **Air-date order** — every episode and movie by the date it came out, all mixed together, like
    watching TV as it aired: a show's movie lands between the episodes around its release date.
    A show's episodes always stay in episode order; an episode with no date follows the one before
    it, and specials go by their own date.
  Like Timeline, they don't use the shuffle setting or commercial padding, and every Apply or live
  refresh starts the channel from the top (the editor says so; turn Live off to keep its place).

### Notes

- Air-date order checked on a real 1,668-program channel (The Simpsons, Bob's Burgers, King of the
  Hill, Futurama, Rick and Morty and their movies): each movie lands between the episodes that aired
  around it, and every show keeps its episode order.
- 1.2.0-beta.1 has run on a Plex + Jellyfin setup (both in one Tunarr) since 2026-10-24.
- **Known issues in this beta:** the play order is set in two places in the channel editor —
  *Shuffle mode* at the top and *Playback structure* further down (List order, Air-date order and
  Timeline are in Playback structure, and they ignore Shuffle mode); renaming a channel in the
  channel editor fails on Save and Apply (rename it in Tunarr to match instead); a channel deleted
  directly in Tunarr stays in Programmarr's list; after updating, press Ctrl+F5 once so the browser
  loads the new screens.

## [1.2.0-beta.1] — 2026-10-18 (BETA — Jellyfin support is beta; being tested)

### Added

- **Jellyfin as a Tunarr source (BETA).** Tunarr describes a movie or show the same way whether it
  came from Plex or Jellyfin, so channel building (library index, pinned entries, the Add box,
  notices, live updates) now works on a Tunarr that has a Jellyfin source. A Tunarr with only an
  unsupported source (Emby, local) still gets a clear error.
- **IMDB numbers are kept and used.** An item is now matched by TMDB, then IMDB, then the server's
  own id (`plex` or `jellyfin`), then Tunarr's id, and as a last resort by exact title + year when
  that names exactly one item. The order is the same on every server. A pin made on one server
  finds the same movie on another through its TMDB/IMDB numbers, and a movie TMDB doesn't list but
  IMDB does is now matched by IMDB.

- **Set up Plex, Jellyfin (BETA), or both.** The setup wizard counted you as set up only with a Tunarr URL
  AND a Plex URL + token, which left anyone on Jellyfin stuck. The Connect step now has **I use Plex** and
  **I use Jellyfin (beta)**: tick one or both. Jellyfin asks for a **Jellyfin URL + API key** the way Plex
  asks for a URL + token, and the test checks it against Jellyfin itself (`/System/Info`, which needs a
  valid key). You're set up once Tunarr and at least one server are filled in. Settings shows both
  sections (fill in either or both; the key is hidden like the Plex token), and the Dashboard shows a
  card for each server you've set up. Plex-only setups are unchanged. Stored as `jellyfin_url` and
  `jellyfin_api_key` in config.json.
- **Export/Scan and the library picker read Jellyfin (BETA)** — one server per scan (the one picked in
  Build Channels when both are set up; never both at once, so a scan never mixes them) — the
  same four steps as with Plex: list each server's movie and TV libraries, read every movie and show with the same details (genres, studios,
  director, top-billed cast, rating, country, seasons and episodes), keep what Tunarr has synced, and
  add what only Tunarr has. The CSV and the Planner work as before. Jellyfin has no Mood/Style tags, so
  those Planner channels stay Plex-only.
- **The screens name your server (BETA).** On a Jellyfin setup the library scan, the channel editor, the
  collections step and the deploy steps say Jellyfin instead of Plex. Features that aren't built for
  Jellyfin yet (collections, live rules) are shown but say "not on Jellyfin yet" instead of failing, and
  the deploy skips the Plex sync on a Jellyfin-only setup.
- **Jellyfin Live TV sync (BETA)**, the same way as the Plex DVR sync. You add Tunarr to Jellyfin's Live
  TV once by hand (an M3U tuner and an XMLTV guide). After that, every deploy has Jellyfin refresh its
  guide (its own Refresh Guide task), so new channels appear right away, and checks that every Tunarr
  channel made it. Only when Tunarr isn't set up in Jellyfin yet, or channels are still missing, does
  the deploy end with the one-time steps (the M3U and XMLTV addresses with copy buttons, using
  Jellyfin's own labels) and the sync log. New script `sync_jellyfin.py` (`--probe` shows the state
  without changing anything). Jellyfin reuses its downloaded guide for an hour, so a channel added
  within that hour got no listings and Jellyfin's guide hid it; the sync now saves the XMLTV guide
  entry again unchanged (what Save does in Jellyfin's dashboard), which makes Jellyfin download
  Tunarr's guide fresh, and then checks every channel has listings.
- **Jellyfin collections (BETA)**, the same as Plex collections. The Collections step ("Just my
  collections" and "Also add channels from my collections") lists your Jellyfin collections with their
  posters, next to Plex's when you use both. The Add box's **Collection** type works on Jellyfin. A
  `{collection: Name}` entry is asked again on every refresh, so the channel follows the collection:
  Plex first, then Jellyfin, or only the server it was picked from (`"server": "jellyfin"`).
- **Collection members are matched the same way on both servers:** TMDB, then IMDB, then the server's
  own id, then title + year. Plex members now carry their TMDB/IMDB numbers too (Plex `includeGuids`),
  so a Plex collection also finds a movie Tunarr holds from another server.
- **Live rules on Jellyfin (BETA)** — `{genre: ..}`, studio, director, actor and decade, movies or TV,
  the same as on Plex: the rule is asked of Jellyfin again on every refresh, so a new movie with that
  genre joins the channel on its own. The Add box's rule types and their pick-lists (with counts) work
  on Jellyfin. A rule asks Plex when Plex is set up, else Jellyfin (`"server": "jellyfin"` pins it).
  Matches are found in Tunarr by TMDB, IMDB, the server's own id, then title + year — Plex rule
  matches now carry their TMDB/IMDB numbers too. Something Jellyfin has but Tunarr hasn't scanned yet
  is reported, and if Jellyfin can't be read the rule isn't checked and the channel is left alone.
  Jellyfin tags genres its own way, so the same rule can find a different number of titles than on Plex.
  Jellyfin is slow to hand over every movie's cast and crew (~1 minute for ~1,600 movies), so rules
  never ask for it: an actor / director rule asks Jellyfin for that one person's movies (about a
  second, any capitalisation), other rules skip cast and crew. Only the Actor / Director pick-list
  needs everyone's cast; it's read in parallel pages (~25 s, then kept 5 minutes) and the box says so
  while it loads.
- **One server per channel (BETA).** A Tunarr with both Plex and Jellyfin holds the same movie twice,
  and a channel used to pick a copy from either. Now every channel is tagged with the ONE server its
  content plays from, and only that server's copies, rules and collections are used for it — a
  channel never mixes the two, and never borrows the other server's copies: if Tunarr has none of
  its server, Save and Apply says so ("add your Plex server to Tunarr") and leaves the channel as it is. The tag is set when a channel is made, even with only one server set
  up, so adding the other server later changes nothing about existing channels. Upgrading: every
  channel saved before this is tagged Plex at the first start (no earlier version could use
  Jellyfin). A fresh install has no channels to tag. With both servers set up, Build Channels asks which
  server the new channels are for (the library scan, Planner and collections then use only that one),
  and the channel list and editor show each channel's server; the editor's Add box, pick-lists and
  "which one?" lookups use the channel's server. With one server set up nothing new is shown.
  Where you WATCH is separate: every channel still shows up in both Plex and Jellyfin Live TV.
- **Programmarr goes easy on Tunarr.** Reading Tunarr's library makes Tunarr build every program of
  every library into one answer — a big Plex TV library took ~50 s and ~2.5 GB of Tunarr's memory —
  and on a Tunarr holding both Plex and Jellyfin, a save that overlapped the channel list's checks ran
  Tunarr out of memory and it restarted. Now a read asks only for the servers it's for (a Plex
  channel reads only Tunarr's Plex libraries), only one read runs at a time across the app (the web
  server, the auto-update and deploys), and Save and Apply reuses the read the editor did when it
  opened (kept 5 minutes) instead of reading everything again — a save takes seconds, not a minute.
  Something added to the library in those few minutes joins at the next refresh.
- **A Build Channels run only touches its own server's channels.** With both servers set up, a
  Jellyfin run used to restore your Plex Planner picks, treat a pick named like an existing Plex
  channel as an *update* to it (turning it into a Jellyfin channel), and a full rebuild deleted every
  channel not ticked to keep — Plex's included. Now the Planner remembers picks per server
  (`planner_state.json` is Plex's, `planner_state.jellyfin.json` Jellyfin's), the deploy preview and
  Add/update compare only against the run's server's channels (the other server's are listed as
  "on your other server (untouched)" and kept), and a full rebuild always keeps the other server's
  channels.
- **The Planner no longer forgets which channels it built.** Each deploy records the channels the
  Planner made, but the Planner's autosave (on every pick) rewrote its memory without that list, so
  the next Add/update preview called the Planner's own channels "not managed by Programmarr" — and
  could neither update nor remove them. The autosave now keeps the list.
- **Choose the channel number for new channels in Add/update.** The deploy preview's "new (create)"
  list has a number box per channel, prefilled with the automatic number — like the full rebuild's.
  A number already used by any channel in Tunarr (either server's, or hand-made), or picked twice, is
  flagged and Apply Changes waits until it's fixed; the deploy checks Tunarr again before creating.
- **The Add/update preview shows existing channels' real numbers.** "Unchanged" channels were listed
  under the draft's numbers (the Planner numbers everything from the start number while composing;
  the deploy maps existing channels back), so #1 showed as #9. A new channel whose draft number is
  already taken is offered the next free one.
- **A scan reads ONE server.** With Plex and Jellyfin both set up, Export/Scan reads only the server
  picked in Build Channels (`--server plex|jellyfin` on the command line, Plex by default) — its
  libraries, its "is it in Tunarr?" check (a Plex title doesn't count as synced because Tunarr has
  Jellyfin's copy) and its extra titles from Tunarr. The scan summary records which server it read.
  The library picker lists only that server's libraries — never the other media server's, not even
  Tunarr's copy of a Jellyfin (or Plex) that Programmarr isn't connected to. Tunarr's other kinds of
  source (local folders) are still offered.
- **A Jellyfin collection no longer hides its movies from Export/Scan.** Jellyfin lists a collection in
  place of its members unless asked not to, so once a "Fish" collection existed the export lost its
  10 movies and reported "Fish" as a movie not in Tunarr. It now asks for every movie and show
  (`CollapseBoxSetItems=false`) and keeps only movies and shows.
- **The export file is now `library.csv`** (it was `plex_library.csv`), since it can come from Plex,
  Jellyfin, or both. An install that hasn't run Export since still reads its old `plex_library.csv`
  until the next Export, and the old file is left in place so an older version still finds it.
- **The library picker says "Plex"** next to your Plex libraries instead of "Your Library".

### Fixed

- **One click to deploy, not two.** The Deploy step showed what would change, then **Confirm deploy**
  only swapped the preview for a second button (**Apply Changes** / **Deploy N Channels**) that did
  the actual deploy. The preview's button now deploys straight away. After a failed deploy,
  **Back to review** shows a fresh preview.

### Notes

- Existing saved entries (TMDB / Plex / Tunarr numbers) keep working unchanged.
- Still Plex-only: the command-line `generate_from_collections.py`, and the Planner's Mood/Style channels (Jellyfin has no such tags).
- Checked on a Jellyfin library of 1,629 movies and 113 shows through Tunarr 2026.10.1, and with Plex
  and Jellyfin both in one Tunarr.
- **Upgrading:** on the first start every existing channel is tagged a Plex channel (no earlier
  version could use Jellyfin). Nothing about how it plays changes.
- **Known issues in this beta:** renaming a channel in the channel editor fails on Save and Apply
  (rename it in Tunarr to match instead); a channel deleted directly in Tunarr stays in Programmarr's
  list; after updating, press Ctrl+F5 once so the browser loads the new screens.

## [1.1.2] — 2026-10-15

### Fixed

- **The "One more step — add your channels to Plex" box now shows when it should.** When Plex had no
  DVR set up yet, or didn't take the new channels, the Plex sync printed the manual steps in its log
  but still reported success, so the deploy screen said the Plex sync was complete and never showed
  the box. It now reports that manual steps are needed, and the box appears with the XMLTV address.

## [1.1.1] — 2026-10-10

### Fixed

- **A live channel is no longer rebuilt on every check.** Tunarr plays a channel as one fixed list
  of about 31 days, so a big channel's list holds only the titles that fit (a 605-movie channel
  holds ~365). The auto-update decided "did anything change?" by comparing everything the channel
  resolves to against that smaller list, which are never equal, so every check "added" a couple of
  hundred movies and rebuilt the channel with a new random pick, restarting what was playing. It
  now compares against what it applied last time (kept in `recipe_applied.json`), so an unchanged
  channel is left alone however big it is.
- **Big channels still rotate through all their titles.** A channel whose titles didn't all fit gets a
  fresh pick when fewer than 3 days are left on its list. Each rebuild also moves the channel's start
  time to now, so the new list gets a full 31 days (before, posting a new list kept the old start
  time, so the "31 days" kept ending 31 days after the channel was first built, then looped).
- **A small channel whose titles all fit is left to loop,** instead of being rebuilt.
- Manual Save and Apply, and the Planner's edit deploy, also start the schedule from now and record
  what they applied, so the next automatic check doesn't mistake it for a change.
- The log and the Dashboard say why a channel was rebuilt when nothing in it changed ("schedule
  nearly used up, picking a fresh set").

### Notes

- Run for six days as a beta on a 12-channel library before this release: 13 of the 14 automatic
  checks rebuilt nothing, and the one that did was a new movie joining a genre-rule channel.
- The first automatic check after upgrading rebuilds each big channel once, to learn its baseline.
  Restarting Programmarr runs a check; after this release that no longer reshuffles unchanged channels.

## [1.1.0] — 2026-10-04

Based on upstream v0.8.1, on top of my v1.0.

### Added

- **Live rules** (upstream issue #41). A channel can now follow a genre, studio, director, actor
  or decade instead of a frozen list of titles. Add one from the channel editor's Add box: pick
  the kind in the dropdown, then the value. (Typing works too: `{genre: Animation}`,
  `{studio: Pixar}`, `{director: John Lasseter}`, `{actor: Tom Hanks}`, `{decade: 1980}`; put
  `tv ` first for shows, e.g. `{tv genre: Comedy}`.) Every refresh asks Plex
  for the current matches and finds each one in Tunarr by its Plex id, so a new movie in Plex
  joins a Live channel on its own.
- **An Add box with a type dropdown.** Choose Movie, TV Show, Collection, Genre, Studio, Director,
  Actor or Decade (or leave it blank for a plain title), then give the value. For a rule the value
  is a searchable pick-list read from your Plex, with counts ("Animation (213)"), so a typo can't
  get in; a Movies / TV shows switch picks which kind of item the rule is about. If Plex can't be
  read you can still type the value. New server call: `GET /api/library/rule-values`.
- **Not in Tunarr yet is reported, not lost.** A match Plex has but Tunarr hasn't scanned in is
  listed with the channel's notices ("N in Plex but not in Tunarr yet") and joins after Tunarr's
  next scan.
- **Plex trouble never shrinks a channel.** If Plex can't be read, Apply and the auto-update
  leave the channel exactly as it is.
- **"Remove the N fixed titles"** button in the editor, for converting an old channel: add the
  rule, remove the frozen list, Save and Apply. Collections and rules stay.

### Known limits

- The Planner still saves a plain list of titles when you pick a genre/studio/etc. For now,
  convert a channel in the editor. (A rule match uses the same top-3 cast cut as the Planner.)
- Each refresh reads the whole Plex movie (and, for show rules, TV) listing once, shared by
  every rule channel in that cycle.
- Plex only.

## [1.0] — 2026-10-03 (my build)

Based on upstream v0.8.1. Everything in v0.8.1 is still here.

### Fixed

- **Two things with the same title no longer get mixed up.** Every library in Tunarr
  (including "Other Videos") is now indexed by unique id (TMDB number first, then Plex id,
  then Tunarr id), never merged by title. Remakes (Aladdin 1992 / 2019), the Office US / UK
  problem, and same-named movies and shows stay separate.
- **Collections match by Plex id.** A movie in a `{collection: ...}` could turn into a
  same-titled TV show; now it can't.
- **Home videos in "Other Videos" libraries are found** (they were invisible before).
- **A skipped item is no longer silent.** A title that can't be found used to vanish from
  its channel with no message. Now it is reported with the reason.
- **Commercials now actually reach Tunarr.** A filler list was only attached when a channel
  was first created, so a list chosen later in the editor was saved but never sent, and the
  break had nothing to play. Apply and the live auto-update now attach the lists.

### Added

- **Pinned entries.** A channel entry can carry the item's own numbers, e.g.
  `{"movie": "Aladdin", "year": 2019, "ids": {"tmdb": "...", "plex": "...", "tunarr": "..."}}`.
  If the main number goes stale, the item is found through a backup number and refreshed
  (Save and Apply writes the new numbers back; the auto-update only reports it). It never guesses.
- **The Add box pins the exact item** and shows a picker when several match.
- **Ambiguous titles are flagged** in the channel editor, with `[year] [year] [Both]` buttons.
  Nothing changes until you Save and Apply.
- **Notices:** after Apply, a channel row shows "⚠ N skipped" or "N to review"; the editor
  lists each item and why. The list is checked live, so it also covers channels nobody applied.
- **Several commercial filler lists per channel** (Channels editor and Planner), mixed evenly.
  Tuned weights in Tunarr are kept.

### Upgrade notes

- Existing channels keep working untouched. Back up `channels.json` before your first Save and Apply.
- Older Programmarr versions can still read the new entries (extra fields are ignored).
- 506 tests (368 upstream + 138 new).

### Known limits

- Live channels built from a studio, director, actor or genre pick still don't pick up newly
  added titles (see upstream #41).
- Plex only. No Jellyfin or Emby yet (see upstream #36).

### Build

- Pushing to `main` builds an image at `ghcr.io/fatman032/programmarr`, tagged
  `sha-<short>`, and runs a TypeScript check. To roll back, use an older tag.
- Built with Claude Code, checked on a real Plex + Tunarr library.

## [0.8.1] — 2026-09-10

### Fixed

- **A movie and a show with the same title resolve to the right one** (#39). With both the
  *Wonder Woman* film and the 1975 series in the library, a channel listing "Wonder Woman"
  always got the series. Channel content can now pin a media type — `{"movie": "Title"}` or
  `{"show": "Title"}` (type `{movie: Title}` in the Channels editor) — and the Planner writes
  these automatically for any title that is both a movie and a show. Plain titles behave as
  before.

## [0.8.0] — 2026-08-19

Hardening release ahead of going public. Programmarr had only ever run against its
author's Plex and Tunarr; this release is the result of auditing it for everything that
breaks, misleads, or silently does nothing on *somebody else's* setup.

### Added

- **Tunarr basic auth support.** Tunarr gained optional HTTP basic auth on its API;
  Programmarr sent no credentials at all, so a locked-down Tunarr failed everywhere.
  New `tunarr_username` / `tunarr_password` config keys, editable in
  Settings → Connections (and in onboarding). Every Tunarr call in every module now
  goes through one shared header builder, so enabling auth can't half-work.
- **Test connections in onboarding** (`POST /api/test-connection`). Saving config never
  contacted Tunarr or Plex, so a typo'd URL produced a green "Setup complete" and a
  broken install. The wizard now validates what you typed *before* writing it. A failed
  test warns but still lets you continue — it informs, it doesn't gatekeep.
- **Pre-delete lineup backups.** Deploy can delete Tunarr channels, which is
  irreversible. Programmarr now writes a gzipped snapshot of everything it's about to
  remove — each channel plus its full programming — to `tunarr_backup_*.json.gz` in your
  data directory before the first delete. The 3 most recent are kept; dry runs write
  nothing. See the new **Backups** section in the README.
- **Tunarr version reporting.** The Dashboard's connection status now includes Tunarr's
  self-reported version, so bug reports can state it without digging.
- **Issue templates and Discussions**, so bug reports arrive with the version and log
  information needed to actually act on them.

### Fixed

- **Channel numbering order was ignored by the AI path.** `PROMPT.md` had been rewritten
  to a numbered list while the code still matched the old wording, so the function that
  rewrites the numbering scheme was silently doing nothing — the LLM always received the
  *default* category order regardless of Settings → Channel Numbering. A non-match now
  warns loudly instead of passing the content through unchanged.
- **Pre-1970 films were invisible to the decade facet.** Decade buckets started at 1970,
  so a classic-film collection contributed nothing at all. Buckets now run from the
  1920s. (On the author's library this made 132 previously-unreachable films eligible for
  decade channels.) New labels are spelled in full — "1950s", not "50s", which would be
  ambiguous beside "2020s". Existing 70s/80s/90s labels are unchanged, so current channel
  names and saved planner state keep matching.
- **A failed library fetch looked like an empty library.** Every API error collapsed to
  "no results", so an outage reported "Indexed 0 movies" and would deploy channels with
  nothing on them. Failures are now distinguished from genuinely empty libraries: all
  libraries failing raises, a partial failure warns and continues.
- **Misleading errors for unsupported setups.** "No Plex source found in Tunarr" covered
  four unrelated situations and sent Jellyfin users off debugging Plex. Now each is named
  specifically: an unreachable Tunarr, a Tunarr with no media sources, a non-Plex source
  ("Found: jellyfin"), a Tunarr too old to have the required endpoint, and — separately —
  credentials that are missing versus credentials that are wrong.
- **A broken pipeline run hung the UI forever.** The progress stream ends on a completion
  event; anything failing after the response started (a subprocess that won't launch, a
  dead pipe, an unwritable log) killed the stream with no error and no exit code, leaving
  a spinner. Every failure path now terminates properly.
- **An empty library picker with no explanation.** A Plex failure while listing libraries
  was swallowed by a comment claiming the UI showed the error elsewhere. It didn't.
- **A wrong Plex token could pass the connection test.** Many self-hosted Plex servers
  allow unauthenticated access on the local network, so *every* local request succeeds —
  even with no token. That result is now flagged as unverified rather than reported as a
  validated token.
- **Empty Planner sections now say why.** "No TV channels available — run Export" was
  shown for three different situations, including to users who had already exported. A
  movies-only library is now told plainly there are no TV channels to build; a library
  with shows that don't qualify gets the actual thresholds named.

### Changed

- Deploy-time backups are gzipped and retention is 3 rather than 10. Measured on a real
  156-channel server: 151 MB raw, 12 MB compressed — at the old retention that was 1.5 GB
  quietly accumulating in a data directory.
- README quick start now includes the compose file inline; previously only the TrueNAS
  section had one, so anyone who hadn't cloned the repo had nothing to run. Requirements
  now state Tunarr 1.x + Plex explicitly, and that Jellyfin/Emby are not supported.

### Notes

Plex remains required. If you'd like Jellyfin or Emby support, add a reaction to
[#36](https://github.com/AlpineArchitecture/programmarr/issues/36) — demand decides
priority.

## [0.7.1] — 2026-06-20

### Fixed

- **Title-collision resolution.** When a library holds a movie and a TV series with the
  exact same title (e.g. the 2017 *Baywatch* film and the 1989 series), `resolve_title`
  picked the movie first and returned unconditionally — so a marathon channel could loop
  a single film instead of the series. Resolution now prefers whichever copy has more
  *playable* programs (the same tie-break `build_library_index` uses for duplicate shows):
  a real series beats a lone movie; an all-missing series still yields to the movie.
  Applies to every path that resolves titles (initial deploy, live re-resolve,
  surgical/apply).

### Changed

- **Dependency cleanup.** Dropped unused `@mantine/code-highlight` (frontend) and
  `aiofiles` (backend) — neither was imported anywhere.

## [0.7.0] — 2026-06-11

### Added

- **Playback structure (per-channel).** Channels can carry
  `"playback": {"structure": "interleaved"|"timeline", "episodes_per_block": N}`.
  *Interleaved* keeps movies in watch order with ~N-episode blocks between them;
  *timeline* posts a manual Tunarr lineup in strict release order (show runs air at
  their premiere position). The field is plumbed through every deploy path (compose,
  surgical deploy, nuke, apply) and editable per channel in the Channels editor.
  Live franchise channels default to interleaved/4.
- **Franchise live content-refs.** A new identity-based ref
  `{"match": "franchise", "name": "…", "order": "release_date", "exclude": []}`
  lets live channels auto-add franchise members that don't share a name (resolved from
  the cached TMDB `belongs_to_collection` + Wikidata franchise index, never name
  matching). Authored by the Planner's per-franchise **"Keep updated"** switch; the
  scheduler, surgical deploy, and `apply` all resolve it; recipes preview supports it.
- **Channel icon overhaul.** Every channel now gets an icon: verified TMDB logos where
  trustworthy (kind-gated, name-must-match-query) and generated name-stamped badges
  everywhere else (`badge_renderer` + committed `badge_assets/`). New Channels-editor
  icon control (badge / TMDB / custom upload / reset-to-automatic) via
  `POST /api/channels/{number}/icon`, with pin support so manual icons survive the
  automatic art pass. `tmdb_api_key` is now optional — without it everything badges.
- **Multi-source / multi-server library support.** Export auto-supplements from all
  Tunarr media sources; the Export-step library picker shows every source grouped by
  server. Multi-Plex-server support across export, deploy, and Settings.
- **Planner refinements.** Deselect-all on entity dropdowns, a reset confirmation,
  Nuke now clears candidate selections, and auto search+scroll for large candidate
  lists.

### Fixed

- **Icons never use SVG logos.** Plex guide icons must be raster — SVG TMDB logos are
  now rejected so the guide renders.
- **Export-step library labels.** Divider labels group library checkboxes by source
  server; redundant per-label server suffix removed.

### Changed

- **Self-healing dev loop.** `dev.ps1` kills stale instances before starting.

## [0.6.0] — 2026-06-10

### Added

- **Multi-title channel logos.** `fetch_images.py` now fetches real TMDB logos for
  network, franchise, entity (director/actor), and generic multi-title channels — not
  just solo-title channels. Kind-aware search strategies: network channels try
  company/network search first; franchise channels try the cleaned name then the first
  content item; director/actor channels use the cleaned name; everything else falls
  back through TV → movie → company. Kind hints are read from `planner_state.json`;
  missing file is a safe no-op. Solo-title path is unchanged.
- **In-app update banner.** When a new GitHub release is available, a dismissible
  banner appears in the app linking to the release notes. Backed by
  `GET /api/update-check`, which polls the GitHub Releases API and caches the result.
- **"Check for updates" toggle in Settings.** Update polling is on by default; users
  can opt out without rebuilding the container. Persisted to `config.json` as
  `update_check_enabled`.

### Fixed

- **Live-channel name-match guard.** `update_channel_in_place` now takes an
  `expected_name` and refuses to patch (raises, then skips + logs) if the Tunarr
  channel at that number carries a different name. Prevents silent content scrambling
  when two Programmarr instances share one Tunarr server — or when `channels.json`
  drifts out of sync with Tunarr's numbering. Wired into the scheduler, the
  Channels-page "Save and Apply," and the surgical deploy.
- **Live-channel indexing now covers all Plex libraries.** `build_library_index`
  previously indexed only the first enabled movie and first enabled TV library, silently
  dropping entire secondary libraries (e.g. a "Cartoons" section alongside "TV Shows").
  It now aggregates every enabled library of each kind.
- **Live-channel dedup across libraries.** A show that appears in more than one Plex
  library is indexed once, preferring the copy with the most playable (non-`missing`)
  episodes. Without this, a dead duplicate could shadow the real copy, or doubled
  episode counts caused a permanent diff mismatch that churned the channel every cycle.
- **Light mode theming.** Introduced semantic CSS surface/border tokens
  (`--app-bg`, `--surface-panel`, `--surface-sunken`, `--border-subtle`) defined
  per color scheme, replacing 40+ hardcoded dark values across 7 components that never
  flipped in light mode. Warm off-white page background replaces blinding gray-0.
  Terminal surfaces (SSE output, Logs, AI prompt) stay dark in both modes by design.
  Dark mode is visually unchanged.
- **Logs page readable in light mode.** The log code block forces a dark terminal
  background but text was inheriting Mantine's default dark color — dark-on-dark,
  unreadable. Text is now pinned to the same light terminal value used by the SSE
  terminal and AI prompt preview.

## [0.5.0] — 2026-06-09

A large Planner overhaul: smarter channel discovery from new data sources, a guided
three-section Planner, sticky picks, and a safe surgical add/edit deploy.

### Added

- **Three-section Planner (TV / Movies / TV+Movies).** A single-open accordion replaces the
  long candidate list. Categories open by default with a per-category **Done** collapse; a new
  **TV+Movies** section builds mixed-genre channels that interleave episodes and films of a
  shared genre.
- **Sticky Planner picks.** Your selections persist to `planner_state.json` (saved on every
  change, restored every run) — reopen the Planner and your last lineup is already checked.
  **Nuke** keeps your picks (it only wipes Tunarr); **Clear all** is the sole reset.
- **Add / Edit vs Nuke.** A top-of-Run choice. **Add/Edit** does a *surgical* deploy — creates
  new channels, deletes unchecked ones, updates changed ones **in place** (preserving the Tunarr
  id + Plex DVR mapping), and never touches live or hand-authored channels. **Nuke** wipes and
  rebuilds from channel 1.
- **Deploy diff preview.** Before anything touches Tunarr, see exactly what will change —
  + new / ~ changed / − removed / = unchanged / · not-managed — then **Confirm**.
- **Real networks from TVmaze** (HBO, NBC, Apple TV+…) — replaces the unreliable Plex "studio"
  field, no API key needed.
- **Franchise detection** spanning TV + film, from **TMDB + Wikidata** (per-member checkboxes —
  pick your favorite entries). Runs as a cached background scan with a progress bar.
- **Themed channels** from a curated TMDB-keyword catalog (Heist, Time Travel, Christmas,
  Dystopian, Superhero, …) — deterministic, no AI step needed.
- **Classic TV programming blocks** (TGIF, Must See TV, Saturday Morning Cartoons, …) matched
  against your library from a built-in catalog.
- **Country / Mood / Style channels** from Plex metadata (e.g. French Cinema, Film Noir).
- **Dashboard:** open-in-new-tab buttons for Tunarr and Plex.
- **Settings:** drag-and-drop reordering of the channel-numbering categories.

### Changed

- **Channel numbering is now sequential from 1, grouped by category.** No fixed block sizes or
  caps — the lineup is exactly as long as what you pick, and the category order is configurable
  (Settings + first-run onboarding). Replaces the old `channel_blocks` sizes with `channel_order`.
- Collections stay in their own dedicated feature — they're no longer pulled into the Franchise step.

### Fixed

- **Surgical deploy now records the right channel numbers.** Editing an existing channel updates
  it in place at its real Tunarr number instead of mislabeling it in `channels.json`.
- **Dev loop export works on Windows.** The dev backend reloads at the process level (watchfiles)
  instead of `uvicorn --reload`, which forced the Selector event loop and broke pipeline
  subprocesses (`export.py` etc.). No-op on Docker.
- Dashboard guide no longer repeats the channel number; the auto-update card is trimmed to status
  + last-run.

## [0.4.4] — 2026-06-08

### Fixed

- **Planner now deploys what you built — AI channels and collections no longer vanish.**
  The Planner assembles its lineup in `channels.draft.json` (compose + the AI "Bring in AI"
  step + the Collections step all write it), but the Deploy step was reviewing/deploying the
  wrong file. Two bugs, both fixed:
  - The Deploy review was built from `create.py --probe`, which read the **deployed**
    `channels.json` instead of the draft — so AI-discovered channels and added collections
    never showed up and never deployed. The probe now targets the draft (and forwards kept
    channels as `--protect` for an accurate delete preview).
  - The Collections step sized its channel numbers from the deployed record, not the draft,
    so collections landed on top of the AI channels and `apply_collections` deleted them.
    A new `GET /pipeline/draft` lets the Collections step place itself **above** the full
    built lineup, preserving every channel.
- **Export no longer crashes on a Windows host.** Pipeline subprocess output is now forced to
  UTF-8 (`PYTHONIOENCODING`), so a title containing a non-cp1252 character (e.g. `⧸`) in the
  unsynced-titles list no longer kills `export.py` with `UnicodeEncodeError`. No-op on Docker.

## [0.4.3] — 2026-06-08

### Fixed

- **Dashboard guide now has a single unified vertical scroll.** The EPG guide grid previously
  showed two independent vertical scrollbars — one for the channel rail (number/name) and one
  for the programme grid — so scrolling one left the other behind. The rail's scroll is now
  driven by the programme grid via the existing scroll-sync mechanism, so the two move together
  as one. The mousewheel still works while hovering the channel names.
- **AI Extras "Copy" button works over plain HTTP.** Copying the AI prompt silently did nothing
  on non-secure origins (e.g. the production box over HTTP), because `navigator.clipboard` is
  undefined outside a secure context and the call threw with no fallback. Added a clipboard
  helper with a `textarea` + `execCommand('copy')` fallback and success/failure notifications,
  used by both the prompt copy and the XMLTV-URL copy.

## [0.4.2] — 2026-06-08

### Added

- **EPG Guide grid on the Dashboard.** The Dashboard now shows a real TV-guide grid
  (scrollable, 3-hour window, now-line) sourced from Tunarr's XMLTV feed. Clicking any
  channel in the left rail navigates to its editor on the Channels page.
- **Channels page sourced from live Tunarr.** The Channels list now pulls from the live
  Tunarr API so the list always reflects what's actually deployed — no more stale data.
  Tunarr channels with no `channels.json` entry show as **"Not managed by Programmarr"**
  (read-only orphans).
- **Save and Apply** (`POST /api/channels/{number}/apply`). Edit any managed channel and
  push the change to Tunarr in a single click — updates in place, preserving the Tunarr
  channel id and Plex DVR mapping. Acquires the same lock as the live-channel scheduler
  to avoid races.
- **Configurable block sizes.** Each channel category (Marathons, TV Blocks, Movies,
  Franchise, Specialty) now has a configurable size in Settings, so large libraries can
  scale a block without colliding into the next. Channel numbering now defaults to starting
  at 1 (previously 10). `channel_blocks.py` is the new single source of truth, shared by
  the Planner and `generate_no_ai.py`.

### Changed

- **Anti-drift deploy model.** Planner-flow operations (Compose, Validate, AI Extras,
  Collections) now write to `channels.draft.json` instead of `channels.json`. The deployed
  record (`channels.json`) is written only on a successful `deploy-selective` run, keeping
  it in sync with what's actually in Tunarr. Abandoning a creation can at worst leave a
  stale draft, never corrupt the deployed record.

## [0.4.0] — 2026-06-07

### Added

- **Commercials.** Any channel can play commercials in the gap between shows — real-TV
  style. Turn it on with the new **📺 Add commercials** toggle in the Planner (applies to
  every channel you build) or per-channel in the channel editor, and pick which Tunarr
  **filler list** to pull clips from. A short pad after each program opens the gap; Tunarr's
  filler picker fills it (varied selection, no back-to-back repeats). Density self-adjusts —
  a break between movies on a movie channel, between episodes on a TV channel. `channels.json`
  gains an optional per-channel `commercials` object. (Mid-roll ads *inside* a show were
  investigated and deliberately left out — they don't stream on hardware-accelerated Tunarr;
  see [`docs/tunarr-commercials-findings.md`](docs/tunarr-commercials-findings.md).)
- **Auto-update toggle in the Planner.** A **🔄 Keep channels fresh** switch marks the
  channels you build as live, so new episodes and matching films appear on their own as your
  library grows (runs on the live-channel schedule).
- **Advanced config (optional, `config.json`).** `tunarr_channel_group` and
  `tunarr_stream_mode` set the Tunarr group/folder and streaming mode for generated channels.
  See README → Advanced Configuration.
- **Filler-list picker endpoint** — `GET /api/tunarr/filler-lists`.

### Fixed

- **Settings saves no longer clobber config-file-only keys.** `config.json` is now
  merge-written, so hand-edited keys (the advanced ones above, and the live-channel
  `recipes_*` keys) survive a save from the Settings form instead of being dropped.

### Changed

- **Export step warns about filler libraries.** A clearer, more visible note to leave
  commercials / trailers / bumper libraries out of the content scan — Plex labels them as
  "movies," so they'd otherwise sneak into your channel candidates.

## [0.3.1] — 2026-06-05

### Fixed

- **Multi-library exports no longer silently drop content.** Two related bugs in
  `export.py` where content vanished from `plex_library.csv` without any error:
  - **Tunarr cross-reference checked only the first library of each type.** With more
    than one enabled Tunarr movie (or TV) library — e.g. a main "Movies HD" plus a
    "Crossovers HD" — only the first was loaded, so everything in the rest failed the
    cross-ref check and was skipped. It now unions **all** enabled libraries of each
    type, and prints per-library counts plus a combined total.
  - **CLI auto-detect picked only the first Plex section of each type.** Running
    `export.py` without `--movie-sections`/`--tv-sections` and with multiple Plex
    libraries (e.g. "TV Shows" + "Cartoons") silently ignored the extras. Auto-detect
    now collects **every** matching section. The explicit `--*-sections` flags and the
    UI (which always passes keys) were unaffected.

  No CSV schema or downstream changes — a single-library export is byte-identical.

## [0.3.0] — 2026-06-05

### The Planner — a ground-up rebuild of how you create channels

The biggest release since the web app shipped. The old three-tab Run pipeline
(AI / No-AI / Collections) is **gone**, replaced by a single unified **Planner**
that composes curated, hand-programmed-feeling channels from your library —
**deterministically** — with AI demoted from "the engine" to an optional layer on
top. The result feels like a TV lineup a person with taste assembled, not a wall
of `Comedy Movies (140)` blocks.

### Added

- **The Planner: ingredients → curated candidates.** Pick which genres and decades
  are "in play," then check the exact channels you want from a live, **counted**
  candidate list. Everything is built by precise filters — no AI required, no
  guesswork:
  - **Per-show TV Marathons** — one 24/7 channel per show; every show in your
    library is offered, sorted by episode count.
  - **TV genre Blocks** — themed multi-show channels (Comedy TV, Crime TV…).
  - **Genre × Decade** — tight era cuts like "90s Comedy" and "80s Horror," nested
    under each decade.
  - **Named Sub-genres** — a curated, recognizable set (Rom-Coms, Dark Comedies,
    Horror Comedies, Crime Thrillers…) instead of arbitrary genre pairs.
  - **Studio / Director / Actor channels** — A24, "Directed by Tarantino," "Adam
    Sandler Movies" — the most curated-TV channels there are.
  - **Bulk picking** — "Top 10" and "Add all" on every section, and sections that
    fold away once handled so the list never becomes a wall of checkboxes.
- **Optional AI layer (✨ Bring in AI).** Two things filters can't do, both seeded
  with your built lineup and **merged on top** via a copy-prompt / paste-back
  hand-off:
  - **Discovery** — the AI suggests themed channels your filters miss (Heist Films,
    Courtroom Dramas, Time Travel, Sports Underdogs…), and is told what you already
    have so it never duplicates it.
  - **Tonal curation** — flag a broad pool (a ✨ on any genre or decade pick) and
    the AI splits it by *tone* (Feel-Good vs Raunchy vs Dark Comedies) — the "one
    comedy doesn't blend into the next" fix that genre tags alone can't make.
- **New library metadata for entity channels.** `export.py` now captures **Studio**
  and the top-3 billed **actors** per title (both already present in Plex's
  response), so studio/director/actor channels work out of the box.
- **Facets API.** One pass over your library powers the entire candidate list with
  live counts — genres, decades, the genre×decade matrix, sub-genre blends, and
  the studio/director/actor/marathon lists.

### Changed

- **One unified flow:** Setup → Export → Planner → [AI Extras] → [Collections] →
  Deploy. The generation "method" is no longer three separate tabs; it's a single
  Planner, with **Collections-only** kept as a quick path.
- **Every decision is up front.** Keep-vs-wipe of existing channels, whether to add
  collections, and whether to fetch art are all answered on the first screen — the
  rest of the flow is review-and-go.
- **Deploy is one cascade.** It auto-probes on entry, you review/renumber, hit
  **Deploy** once, and channel art + Plex sync run automatically — with an
  always-completes status summary.
- **Soft-block channel numbering.** Marathons ~10s, TV blocks ~20s, movie channels
  ~30s+, entity channels ~50s+ — assigned sequentially and spilling gracefully
  instead of overflowing fixed 20-slot blocks.
- **Clearer AI hand-off.** The walkthrough now spells out "paste the JSON only,"
  and the prompt is generated from your exact picks.

### Fixed

- **Merge dedup.** Pasting AI suggestions skips any channel whose name already
  exists, so re-running the AI step can no longer stack duplicate channels.
- **Collections numbering.** Collections now append *above* your composed lineup
  rather than at a fixed ~80 block, so they never overwrite the channels you just
  built.
- **Prominent Plex-sync fallback.** When Plex can't auto-add the DVR (common in
  many setups), the end-of-run summary now shows exactly what to do — with a
  one-click-copy XMLTV URL — instead of a quiet status line.

### Notes

- The deterministic Planner is a strict superset of the old No-AI path. The
  standalone scripts (`generate_no_ai.py`, `generate_from_collections.py`) and the
  `programmarr.py` CLI remain for power users.
- Live Channels (v0.2.x) is unchanged and fully compatible — channels built in the
  Planner can still be marked "live" to auto-update as your library grows.

## [0.2.3] — 2026-06-04

Follow-up to the Live Channels release: per-channel visibility and control that the
original plan called for but v0.2.2 only partly delivered.

### Added

- **Per-channel "last synced" badge.** Each live channel row on the Channels page
  shows when it was last checked ("synced 2h ago" / "never"). Backed by a new
  cosmetic `data/recipe_state.json` — written by the scheduler, read by the UI. It
  is **not** correctness state (the change-detection diff still reads live Tunarr);
  it lives in its own file so it never races with `channels.json` edits or deploys.
- **Per-channel "Save & Sync now".** The channel editor (for live channels) gains a
  button that saves the channel and immediately runs a scheduler cycle scoped to
  just that channel (`/api/recipes/run?only=N`), applying the recipe to Tunarr in
  place without leaving the editor.
- **"Next run" on the Dashboard.** The Auto-Updates card now shows when the next
  automatic check will run (e.g. "next ~in 11h"), alongside the last check.

### Changed

- `/api/recipes/status` now returns `next_run_seconds` and a per-channel `channels`
  map. The scheduler's last-run timestamp moved to wall-clock time so the status
  endpoint can compute the next run without touching the event loop.

### Notes

- Documentation reconciled against the full original plan: source/target
  agnosticism (Jellyfin source, ErsatzTV target) is captured as an explicit
  **future** goal with the in-place-update contract noted, but intentionally not
  built yet — there's no second source/target to validate an adapter layer against.

## [0.2.2] — 2026-06-04

### Added — Live Channels (auto-updating channels)

The headline feature of this release. Channels can now be **self-maintaining**:
mark one "live" and Programmarr re-checks it against your library on a schedule
and patches it **in place** as the library grows — no redeploy, no manual edits.

- **Live toggle per channel.** In the channel editor, an "Auto-update on a
  schedule" switch marks a channel live. Live channels show an orange badge in
  the list. A channel without the flag behaves exactly as before.
- **Franchise auto-match.** A new content rule, `title_contains`, pulls in every
  library title matching a phrase (e.g. `Bad Boys` → all four films, in release
  order) and auto-adds new sequels as they appear. Matching is **word-boundary**,
  not raw substring, so `It` matches "It Follows" but never "Little Women". The
  editor shows a **live preview** of exactly what matches before you save, with
  per-title checkboxes to exclude false positives.
- **In-place updates — the critical guarantee.** Updates reuse the existing
  Tunarr channel via its id (same channel number, same internal id), so Plex's
  Live TV / HDHomeRun DVR mapping is never disturbed. Channels are **never**
  deleted and recreated for an update. Verified end-to-end: a live Batman channel
  grew from 162 to 254 programs with its channel id byte-for-byte unchanged.
- **Change-detection, not blind re-posting.** Each cycle diffs the freshly
  resolved program set against the channel's *current* Tunarr programming and
  patches only on a real difference. An unchanged channel is a cheap no-op —
  idempotent, with no needless Plex guide churn. There is no state file; Tunarr
  is the source of truth, so the scheduler survives container restarts for free.
- **Background scheduler.** A lightweight asyncio loop runs inside the existing
  FastAPI app (no extra process). It re-reads config every minute, so enabling,
  pausing, or changing the interval takes effect without a restart. Ships **off**.
- **Controls & visibility.**
  - *Settings → Live Channels*: master enable switch + check interval (hours).
  - *Dashboard → Auto-Updates* card: on/paused state, live count, last-cycle
    summary with per-channel changes, a **Pause/Resume** toggle, and a
    **"Check now"** button that runs a cycle on demand.
  - A rolling diff log is written to `data/logs/recipes.log`.
- **New API endpoints** (`/api/recipes/*`): `preview` (author-time match preview),
  `status`, `run` (`apply=false` for a safe dry run), `pause`, and `config`
  (merge-writes the enable flag + interval without clobbering connection settings).

### Changed

- **`create.py` refactor.** The Tunarr resolution logic (library indexing, title/
  collection/franchise resolution, schedule building, in-place programming
  updates) was extracted into a new, dependency-free, importable
  `channel_engine.py`. `create.py` is now a thin CLI wrapper around it, and the
  scheduler and preview endpoint share the exact same resolver. No behavior change
  to existing deploys.
- **Deploy/scheduler safety.** Manual deploys and the scheduler now share a lock
  so a deploy and an auto-update can never touch Tunarr at the same time.

### Fixed

- **Channel editor "bounce" on Save.** Saving a channel could re-open the modal
  instead of closing it (and fire the "saved" notification twice) because the
  list reload re-triggered the deep-link open. The deep-link logic is now guarded
  so a reload never re-opens a modal you just closed.

### Misc

- Added a favicon (orange broadcast icon matching the navbar logo).

## [0.2.1] — 2025

### Added

- **Channel protection** — choose which existing Tunarr channels to keep before a
  deploy; protected channels (and their custom logos) are preserved while the rest
  are rebuilt.
- **Channel offset** — set a starting channel number so new channels don't collide
  with ones you keep; auto-calculated from the highest protected channel.

## [0.2.0] — 2025

### Added

- **Library picker** on the Export step — choose which Plex libraries to scan, and
  mix multiple libraries of the same type.
- **Run pipeline UI rewrite** — a premium stepper with export stats, probe review,
  and selective deploy across the AI / No-AI / Collections paths.
- UI screenshots in the README.

## [0.1.x] — 2025

### Added

- Initial **web app**: FastAPI + React + Mantine, served as a single Docker
  container on port 7979, with a first-run onboarding wizard.
- AI / No-AI / Collections pipeline paths with live streamed terminal output.
- TMDB channel-logo fetching, Plex DVR sync, optional HTTP basic auth.
- Dark / light / auto theme switching.
- GitHub Actions CI publishing to GHCR; Watchtower auto-update support
  (including the `DOCKER_API_VERSION` fix for newer Docker engines).

[0.6.0]: https://github.com/AlpineArchitecture/programmarr/releases/tag/v0.6.0
[0.2.3]: https://github.com/AlpineArchitecture/programmarr/releases/tag/v0.2.3
[0.2.2]: https://github.com/AlpineArchitecture/programmarr/releases/tag/v0.2.2
[0.2.1]: https://github.com/AlpineArchitecture/programmarr/releases/tag/v0.2.1
[0.2.0]: https://github.com/AlpineArchitecture/programmarr/releases/tag/v0.2.0
