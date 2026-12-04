"""test_cache_server_keys.py — the editor's library caches follow the server they were read from (#20).

Before: the Add box's library read (`_index_cache`) and the rule pick-lists (`_values_cache`)
weren't keyed by URL, so after changing Tunarr (or Plex/Jellyfin) in Settings they kept
showing the old server's library for up to five minutes. Reads for the same server must still
come from the cache — Tunarr's library read is heavy (rule 6).
"""

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import channel_engine
from routers import channels_router


# ── Tunarr library read (_index_cache) ─────────────────────────────────────────────

def _fake_reads(monkeypatch):
    reads = []

    def build(url, servers=None):
        reads.append(url)
        return ({"from": url}, {}, {})

    monkeypatch.setattr(channel_engine, "build_library_index_with_ids", build)
    return reads


def test_the_same_tunarr_reuses_the_read(monkeypatch):
    reads = _fake_reads(monkeypatch)
    first = channels_router._cached_library("http://tunarr-a:8000", servers={"plex"})
    again = channels_router._cached_library("http://tunarr-a:8000/", servers={"plex"})
    assert reads == ["http://tunarr-a:8000"]
    assert again is first


def test_a_changed_tunarr_url_reads_again(monkeypatch):
    reads = _fake_reads(monkeypatch)
    channels_router._cached_library("http://tunarr-a:8000", servers={"plex"})
    new = channels_router._cached_library("http://tunarr-b:8000", servers={"plex"})
    assert reads == ["http://tunarr-a:8000", "http://tunarr-b:8000"]
    assert new[0] == {"from": "http://tunarr-b:8000"}


def test_a_read_for_a_new_tunarr_drops_the_old_one(monkeypatch):
    reads = _fake_reads(monkeypatch)
    channels_router._cached_library("http://tunarr-a:8000", servers={"plex"})
    channels_router._cached_library("http://tunarr-b:8000", servers={"plex"})
    assert {url for url, _ in channels_router._index_cache} == {"http://tunarr-b:8000"}
    channels_router._cached_library("http://tunarr-a:8000", servers={"plex"})   # switched back
    assert reads == ["http://tunarr-a:8000", "http://tunarr-b:8000", "http://tunarr-a:8000"]


# ── rule pick-lists (_values_cache) ───────────────────────────────────────────────

def _values_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(channels_router, "DATA_DIR", tmp_path)
    monkeypatch.setattr(channels_router, "_values_cache", {"at": 0.0, "plex": {}, "key": None})
    monkeypatch.setattr(channel_engine, "rule_server", lambda ch, url, token: "plex")
    reads = []

    def rule_values(rule, kind, plex_url, token, sections, cache, server=None):
        if "listing" not in cache:   # the real one fills `cache` with the server's listing
            reads.append(plex_url)
            cache["listing"] = plex_url
        return [{"value": cache["listing"], "label": cache["listing"], "count": 1}]

    monkeypatch.setattr(channel_engine, "rule_values", rule_values)
    return reads


def _config(tmp_path, **cfg):
    (tmp_path / "config.json").write_text(json.dumps({"plex_token": "t", **cfg}))


def _pick(rule="genre"):
    return asyncio.run(channels_router.library_rule_values(rule, "movie"))["values"][0]["value"]


def test_the_same_plex_reuses_the_pick_list_read(tmp_path, monkeypatch):
    reads = _values_setup(tmp_path, monkeypatch)
    _config(tmp_path, plex_url="http://plex-a")
    _pick("genre")
    _pick("studio")
    assert reads == ["http://plex-a"]


def test_a_changed_plex_url_reads_the_pick_list_again(tmp_path, monkeypatch):
    reads = _values_setup(tmp_path, monkeypatch)
    _config(tmp_path, plex_url="http://plex-a")
    assert _pick() == "http://plex-a"
    _config(tmp_path, plex_url="http://plex-b")
    assert _pick() == "http://plex-b"
    assert reads == ["http://plex-a", "http://plex-b"]


def test_a_changed_jellyfin_url_reads_the_pick_list_again(tmp_path, monkeypatch):
    reads = _values_setup(tmp_path, monkeypatch)
    _config(tmp_path, plex_url="http://plex-a", jellyfin_url="http://jf-a:8096")
    _pick()
    _config(tmp_path, plex_url="http://plex-a", jellyfin_url="http://jf-b:8096")
    _pick()
    assert len(reads) == 2
