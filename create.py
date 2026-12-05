#!/usr/bin/env python3
"""
create.py — Create Tunarr channels from channels.json.

Reads channels.json (output from LLM or generate_no_ai.py), deletes all
existing Tunarr channels, and creates fresh ones with rolling-loop schedules.

Usage:
    python create.py                        # reads channels.json
    python create.py --json myfile.json     # use alternate file
    python create.py --probe                # dry run, no changes
    python create.py --no-delete            # create without deleting existing
"""

import argparse
import glob
import gzip
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone

from channel_engine import (
    ChannelEngineError,
    set_tunarr_auth_from_config,
    SHUFFLE_MAP,
    api,
    build_library_index_with_ids,
    channel_server,
    commercial_settings,
    delete_channel,
    filler_collection,
    get_plex_sections,
    get_transcode_config,
    load_franchise_index,
    program_channel,
    read_channel_schedule,
    resolve_content,
)

CONFIG_FILE = "config.json"
DEFAULT_CHANNELS_FILE = "channels.json"


# ── Config ─────────────────────────────────────────────────────────────────────

def load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"ERROR: {CONFIG_FILE} not found.")
        sys.exit(1)


# ── Destructive-op backup ──────────────────────────────────────────────────────

# Measured on a real 156-channel Tunarr: the uncompressed snapshot was 151 MB
# (full program metadata for ~1000 programs per channel). Ten of those would put
# 1.5 GB in a user's data directory, so backups are gzipped (10x, ~1.4s) and we
# keep fewer of them. 3 x ~15 MB is a safety net; 10 x 151 MB is a disk problem.
BACKUP_KEEP = 3
# Two kinds, each keeping its own last BACKUP_KEEP, so a run of small Build Channels deletes
# never rotates a Nuke backup out (and vice versa). Nuke files are
# tunarr_backup_<timestamp>.json.gz; Build Channels files tunarr_backup_surgical_<timestamp>.json.gz.
# Each glob matches only its own kind: Nuke's needs the digit right after the prefix.
BACKUP_PREFIX = {"nuke": "tunarr_backup_", "surgical": "tunarr_backup_surgical_"}
BACKUP_GLOB = {"nuke": "tunarr_backup_[0-9]*.json.gz", "surgical": "tunarr_backup_surgical_*.json.gz"}


def backup_channels(tunarr_url, channels, directory=".", kind="nuke"):
    """Dump channels + their raw programming to a timestamped file before deleting.

    This is the only safety net for an irreversible wipe: a user who points
    Programmarr at a Tunarr with a hand-built lineup and hits Deploy would
    otherwise lose it with no way back. We store the raw
    /api/channels/{id}/programming payload (not just program ids) so the file is
    actually enough to rebuild from, plus every custom show the channel's schedule
    plays (its details and program list) — a movie channel's movies live in one, and
    deleting the channel deletes its own.

    `directory` is where the file goes (create.py runs in the data dir; the Build
    Channels delete passes it). Used by both Nuke and Build Channels deletes; `kind`
    ("nuke" or "surgical") picks the filename and which files the retention prunes.

    Never raises — a backup failure must not be the thing that blocks a deploy,
    but it IS reported loudly so the user can decide to stop.
    """
    try:
        snapshot = []
        for ch in channels:
            entry = {"channel": ch}
            prog = api(tunarr_url, "GET", f"/api/channels/{ch['id']}/programming")
            if prog is not None:
                entry["programming"] = prog
            shows = []
            for slot in read_channel_schedule(tunarr_url, ch["id"]) or []:
                show_id = slot.get("customShowId")
                if slot.get("type") != "custom-show" or not show_id or slot.get("isMissing"):
                    continue
                shows.append({"show": slot.get("customShow"),
                              "programs": api(tunarr_url, "GET", f"/api/custom-shows/{show_id}/programs")})
            if shows:
                entry["custom_shows"] = shows
            snapshot.append(entry)

        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = os.path.join(directory, f"{BACKUP_PREFIX[kind]}{ts}.json.gz")
        # No indent: this file is read by a restore, not by a human, and pretty
        # printing 150 MB of JSON buys nothing.
        with gzip.open(path, "wt", encoding="utf-8") as f:
            json.dump({"saved_at": ts, "tunarr_url": tunarr_url,
                       "channels": snapshot}, f)

        # ponytail: keep the last N of this kind by filename (timestamps sort lexically);
        # no rotation config until someone asks for one.
        for stale in sorted(glob.glob(os.path.join(glob.escape(directory), BACKUP_GLOB[kind])))[:-BACKUP_KEEP]:
            try:
                os.remove(stale)
            except OSError:
                pass

        size_mb = os.path.getsize(path) / 1e6
        print(f"  Backed up {len(snapshot)} channels ({size_mb:.1f} MB) -> {os.path.abspath(path)}")
        return path
    except Exception as e:
        print(f"  ! WARNING: could not write pre-delete backup: {e}")
        print("  ! Deleting anyway — stop now (Ctrl-C) if you need these channels.")
        return None


# ── Channel operations ─────────────────────────────────────────────────────────

def delete_channels(tunarr_url, probe, from_ch=None, protect=None, only=None):
    """Delete Tunarr's channels (numbered >= from_ch, if given), except protected numbers.

    `only`: when not None, the exact set of numbers that may be deleted. Every other channel
    is preserved, including one created in Tunarr after the caller made the list; an empty set
    deletes nothing. None = delete everything not protected (the CLI default)."""
    protect = protect or set()
    existing = api(tunarr_url, "GET", "/api/channels") or []
    if not existing:
        print("  No existing channels to delete")
        return
    in_scope = [ch for ch in existing if from_ch is None or ch.get("number", 0) >= from_ch]
    preserved = [ch for ch in in_scope if ch.get("number", 0) in protect]
    unlisted = [ch for ch in in_scope if ch.get("number", 0) not in protect
                and only is not None and ch.get("number", 0) not in only]
    targets = [ch for ch in in_scope if ch not in preserved and ch not in unlisted]
    if not targets and not preserved and not unlisted:
        print(f"  No channels >= {from_ch} to delete")
        return
    scope = f">= #{from_ch}" if from_ch is not None else "all"
    if targets:
        print(f"  Deleting {len(targets)} channels ({scope})...")
        if not probe:
            backup_channels(tunarr_url, targets)
        for ch in targets:
            if probe:
                print(f"    [PROBE] Would delete #{ch['number']} {ch['name']}")
            else:
                # The channel, then its own "<name> Movies" custom show (backed up above).
                if delete_channel(tunarr_url, ch):
                    print(f"    Deleted #{ch['number']} {ch['name']}")
                time.sleep(0.1)
    for ch in preserved:
        print(f"    {'[PROBE] ' if probe else ''}Preserving #{ch['number']} {ch['name']} (protected)")
    for ch in unlisted:
        print(f"    {'[PROBE] ' if probe else ''}Preserving #{ch['number']} {ch['name']} (not in the delete list)")


def create_channel(tunarr_url, number, name, transcode_id, filler_list_ids=None,
                   channel_group=None, stream_mode=None):
    channel_id = str(uuid.uuid4())
    # Commercials: attach the filler lists at the channel level. Tunarr's FillerPicker
    # fills the schedule's flex gaps (opened by build_schedule's pad_ms) with clips from
    # these lists at playback. No lists = no commercials (default).
    filler_collections = [filler_collection(i) for i in (filler_list_ids or [])]
    body = {
        "type": "new",
        "channel": {
            "id": channel_id,
            "number": number,
            "name": name,
            "startTime": int(datetime.now(timezone.utc).timestamp() * 1000),
            "duration": 0,
            "groupTitle": channel_group or "tunarr",
            "guideMinimumDuration": 30000,
            "fillerRepeatCooldown": 30000,
            "fillerCollections": filler_collections,
            "disableFillerOverlay": False,
            "transcodeConfigId": transcode_id,
            "streamMode": stream_mode or "hls",
            "stealth": False,
            "subtitlesEnabled": False,
            "icon": {"path": "", "width": 0, "duration": 0, "position": "bottom-right"},
            "offline": {"mode": "pic", "picture": "", "soundtrack": ""},
            "watermark": {
                "enabled": False,
                "width": 10,
                "verticalMargin": 1,
                "horizontalMargin": 1,
                "position": "bottom-right",
                "opacity": 100,
                "animated": False,
                "fixedSize": False,
                "duration": 0,
                "url": "",
            },
            "onDemand": {"enabled": False},
        },
    }
    result = api(tunarr_url, "POST", "/api/channels", body=body)
    if result and "id" not in result:
        result["id"] = channel_id
    return result


# ── Main ───────────────────────────────────────────────────────────────────────

def collection_lookup_sections(uses_collections, plex_url, plex_token, has_jellyfin):
    """The Plex sections a {"collection": ..} lookup searches — [] when Plex isn't set up (a
    Jellyfin collection, beta, needs none). Exits when the lineup uses collections but neither
    Plex nor Jellyfin is set up."""
    if not uses_collections:
        return []
    has_plex = bool(plex_url and plex_token)
    if not has_plex and not has_jellyfin:
        print("ERROR: collections need a media server — set up Plex (URL + token) or Jellyfin "
              "(URL + API key) in Settings")
        sys.exit(1)
    if not has_plex:
        return []
    print("\nDiscovering Plex sections for collection lookup...")
    sections = get_plex_sections(plex_url, plex_token)
    print(f"  Found {len(sections)} sections")
    return sections


def parse_delete_only(value):
    """--delete-only's value -> the set of numbers that may be deleted, or None when the flag
    wasn't given. Given but empty ("") is an empty set: delete nothing."""
    if value is None:
        return None
    numbers = set()
    for n in value.split(","):
        try:
            numbers.add(int(n.strip()))
        except ValueError:
            pass
    return numbers


def build_parser():
    parser = argparse.ArgumentParser(description="Create Tunarr channels from channels.json")
    parser.add_argument("--json", default=DEFAULT_CHANNELS_FILE, help="Channel definition JSON file")
    parser.add_argument("--probe", action="store_true", help="Dry run — show what would be created")
    parser.add_argument("--no-delete", action="store_true", help="Skip deleting existing channels")
    parser.add_argument("--from", dest="from_ch", type=int, default=None, metavar="N",
                        help="Only operate on channels numbered N and above (preserves lower channels)")
    parser.add_argument("--protect", dest="protect", default="", metavar="NUMS",
                        help="Comma-separated channel numbers to protect from deletion")
    parser.add_argument("--delete-only", dest="delete_only", default=None, metavar="NUMS",
                        help="Comma-separated channel numbers that MAY be deleted; every other channel is "
                             "kept (--protect and --from still apply). An empty list (--delete-only=) "
                             "deletes nothing. Omit to delete everything not protected.")
    return parser


def main():
    args = build_parser().parse_args()

    cfg = load_config()
    set_tunarr_auth_from_config(cfg)
    tunarr_url = cfg["tunarr_url"].rstrip("/")
    plex_url = cfg.get("plex_url", "").rstrip("/")
    plex_token = cfg.get("plex_token", "")
    # Optional advanced config (absent = Tunarr defaults). streamMode is a lowercase
    # enum (hls|hls_slower|mpegts|hls_direct|hls_direct_v2); normalize user input.
    channel_group = cfg.get("tunarr_channel_group") or None
    stream_mode = (cfg.get("tunarr_stream_mode") or "").strip().lower() or None

    # ── Load channel definitions ───────────────────────────────────────────────
    try:
        with open(args.json, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        print(f"ERROR: {args.json} not found. Run the LLM step first.")
        sys.exit(1)

    channels = data.get("channels", [])
    if not channels:
        print("ERROR: No channels found in JSON")
        sys.exit(1)

    channels.sort(key=lambda c: c.get("number", 999))
    if args.from_ch is not None:
        channels = [c for c in channels if c.get("number", 0) >= args.from_ch]
        print(f"Loaded {len(channels)} channels from {args.json} (filtered to #{args.from_ch}+)")
    else:
        print(f"Loaded {len(channels)} channels from {args.json}")

    # ── Set up collection lookup if needed (Plex and/or Jellyfin) ──────────────
    uses_collections = any(
        isinstance(item, dict) and "collection" in item
        for ch in channels
        for item in ch.get("content", [])
    )
    franchise_index = load_franchise_index(".")
    collection_cache = {}
    plex_sections = collection_lookup_sections(
        uses_collections, plex_url, plex_token,
        has_jellyfin=bool(cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key")))

    # ── Build library index ────────────────────────────────────────────────────
    print("\nIndexing Tunarr library...")
    try:
        movie_map, show_map, id_index = build_library_index_with_ids(
            tunarr_url, {channel_server(ch, plex_url, plex_token) for ch in channels})
    except ChannelEngineError as e:
        print(f"ERROR: {e}")
        sys.exit(1)

    transcode_id = get_transcode_config(tunarr_url)
    if not transcode_id and not args.probe:
        print("ERROR: No transcode config found in Tunarr")
        sys.exit(1)

    # ── Delete existing channels ───────────────────────────────────────────────
    protect_set: set[int] = set()
    if args.protect:
        for n in args.protect.split(","):
            try:
                protect_set.add(int(n.strip()))
            except ValueError:
                pass

    delete_only = parse_delete_only(args.delete_only)   # given, even empty: only these may be deleted

    if not args.no_delete:
        print("\nDeleting existing channels...")
        delete_channels(tunarr_url, args.probe, from_ch=args.from_ch, protect=protect_set, only=delete_only)

    # ── Create channels ────────────────────────────────────────────────────────
    print(f"\n{'[PROBE] ' if args.probe else ''}Creating {len(channels)} channels...")
    stats = {"created": 0, "skipped": 0, "missing_titles": []}

    for ch in channels:
        number = ch.get("number")
        name = ch.get("name", "Unnamed")
        shuffle = SHUFFLE_MAP.get(ch.get("shuffle", "shuffle"), "shuffle")
        content_list = ch.get("content", [])

        # Commercials (optional): attach the filler lists + pad episodes to open the gap.
        comm = ch.get("commercials") or {}
        comm_pad_ms, comm_filler = commercial_settings(comm)

        resolved, missing = resolve_content(
            content_list, movie_map, show_map,
            plex_url=plex_url, plex_token=plex_token,
            plex_sections=plex_sections, collection_cache=collection_cache,
            franchise_index=franchise_index, id_index=id_index,
            server=channel_server(ch, plex_url, plex_token),
        )

        if not resolved:
            print(f"  SKIP #{number} {name} — no content found in library")
            stats["skipped"] += 1
            if missing:
                stats["missing_titles"].extend([(name, t) for t in missing])
            continue

        if probe := args.probe:
            tv_count = sum(1 for r in resolved if r["type"] == "TV")
            movie_count = sum(1 for r in resolved if r["type"] == "Movie")
            ep_count = sum(len(r["programs"]) for r in resolved if r["type"] == "TV")
            comm_note = f" | commercials ({comm.get('pad_minutes', 5)}m gaps)" if comm_filler else ""
            print(f"  [PROBE] #{number} {name} | shuffle={shuffle} | "
                  f"{tv_count} shows ({ep_count} eps) + {movie_count} movies{comm_note}")
            if missing:
                print(f"    Missing: {', '.join(missing[:5])}{'...' if len(missing) > 5 else ''}")
            stats["created"] += 1
            continue

        # Create channel
        ch_result = create_channel(tunarr_url, number, name, transcode_id, filler_list_ids=comm_filler,
                                   channel_group=channel_group, stream_mode=stream_mode)
        if not ch_result:
            print(f"  FAIL #{number} {name} — channel creation failed")
            stats["skipped"] += 1
            continue

        channel_id = ch_result.get("id")

        # Build and post schedule (pad opens the commercial gap when enabled). Movies go
        # in the channel's new "<name> Movies" custom show; it's deleted again if Tunarr
        # refuses the programming.
        try:
            program_channel(tunarr_url, channel_id, shuffle, resolved, [name],
                            pad_ms=comm_pad_ms, playback=ch.get("playback"), new_channel=True)
        except ChannelEngineError as e:
            print(f"  FAIL #{number} {name} — programming failed: {e}")
            stats["skipped"] += 1
        else:
            ep_count = sum(len(r["programs"]) for r in resolved)
            print(f"  Created #{number} {name} ({ep_count} programs, shuffle={shuffle})")
            if missing:
                print(f"    Not found: {', '.join(missing[:5])}{'...' if len(missing) > 5 else ''}")
            stats["created"] += 1

        time.sleep(0.2)

    # ── Summary ────────────────────────────────────────────────────────────────
    print(f"\n{'[PROBE] ' if args.probe else ''}Done: {stats['created']} created, {stats['skipped']} skipped")

    if stats["missing_titles"]:
        print(f"\nTitles not found in Tunarr library ({len(stats['missing_titles'])} total):")
        for channel_name, title in stats["missing_titles"][:20]:
            print(f"  [{channel_name}] {title}")
        if len(stats["missing_titles"]) > 20:
            print(f"  ... and {len(stats['missing_titles']) - 20} more")


if __name__ == "__main__":
    main()
