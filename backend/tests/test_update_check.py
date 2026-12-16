"""Update-notifier unit tests.

`is_newer` must do NUMERIC semver comparison (0.10.0 > 0.9.0, not lexical),
tolerate a leading 'v', order a pre-release before its stable release
(1.2.0-beta.2 < 1.2.0-beta.3 < 1.2.0), and never raise on junk input — a
broken check must degrade to "no update", never crash the footer.
"""

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
for _p in (str(BACKEND), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from routers import status_router as sr


def test_is_newer_basic():
    assert sr.is_newer("0.6.0", "0.5.0") is True
    assert sr.is_newer("0.5.1", "0.5.0") is True
    assert sr.is_newer("1.0.0", "0.9.9") is True


def test_is_newer_equal_or_older():
    assert sr.is_newer("0.5.0", "0.5.0") is False
    assert sr.is_newer("0.5.0", "0.6.0") is False


def test_is_newer_numeric_not_lexical():
    # The classic bug: "0.10.0" < "0.9.0" lexically but is NEWER numerically.
    assert sr.is_newer("0.10.0", "0.9.0") is True


def test_is_newer_tolerates_v_prefix():
    assert sr.is_newer("v0.6.0", "0.5.0") is True


def test_is_newer_no_current_is_false():
    assert sr.is_newer("0.6.0", "") is False


def test_is_newer_junk_is_false():
    assert sr.is_newer("not-a-version", "0.5.0") is False
    assert sr.is_newer("", "0.5.0") is False
    assert sr.is_newer("0.5.0", "not-a-version") is False


def test_is_newer_orders_beta_identifiers():
    # #13: dropping "-beta.N" made every beta of a version compare equal.
    assert sr.is_newer("1.2.0-beta.3", "1.2.0-beta.2") is True
    assert sr.is_newer("1.2.0-beta.2", "1.2.0-beta.3") is False
    assert sr.is_newer("1.2.0-beta.2", "1.2.0-beta.2") is False
    assert sr.is_newer("v1.2.0-beta.10", "1.2.0-beta.2") is True
    assert sr.is_newer("1.2.0", "1.2.0-beta.3") is True
    assert sr.is_newer("1.2.0-beta.1", "1.2.0") is False
    assert sr.is_newer("1.3.0-beta.1", "1.2.4") is True
    assert sr.is_newer("1.2.4", "1.3.0-beta.1") is False


@pytest.fixture(autouse=True)
def _reset_update_cache():
    """Each test starts with an empty notifier cache."""
    sr._update_cache["at"] = 0.0
    sr._update_cache["releases"] = None
    yield


def test_update_check_disabled_returns_enabled_false(monkeypatch):
    monkeypatch.setattr(sr, "load_config", lambda: {"update_check_enabled": False})
    # Even if a fetch would succeed, disabled short-circuits before any network call.
    monkeypatch.setattr(sr, "_fetch_releases", lambda: (_ for _ in ()).throw(AssertionError("must not fetch")))
    out = sr.update_check(current="0.5.0")
    assert out == {"enabled": False}


def test_update_check_reports_available(monkeypatch):
    monkeypatch.setattr(sr, "load_config", lambda: {})  # absent key => enabled by default
    monkeypatch.setattr(sr, "_fetch_releases", lambda: [
        _release("v0.6.0", "https://example/releases/v0.6.0"),
    ])
    out = sr.update_check(current="0.5.0")
    assert out["enabled"] is True
    assert out["update_available"] is True
    assert out["latest"] == "0.6.0"
    assert out["url"] == "https://example/releases/v0.6.0"


def test_update_check_up_to_date(monkeypatch):
    monkeypatch.setattr(sr, "load_config", lambda: {})
    monkeypatch.setattr(sr, "_fetch_releases", lambda: [
        _release("v0.5.0", "x"),
    ])
    out = sr.update_check(current="0.5.0")
    assert out["update_available"] is False


def test_update_check_caches_within_ttl(monkeypatch):
    monkeypatch.setattr(sr, "load_config", lambda: {})
    calls = {"n": 0}

    def fake_fetch():
        calls["n"] += 1
        return [_release("v0.6.0", "x")]

    monkeypatch.setattr(sr, "_fetch_releases", fake_fetch)
    sr.update_check(current="0.5.0")
    sr.update_check(current="0.5.0")
    assert calls["n"] == 1, "second call within TTL must use the cache, not refetch"


def test_update_check_fetch_failure_is_safe(monkeypatch):
    monkeypatch.setattr(sr, "load_config", lambda: {})
    monkeypatch.setattr(sr, "_fetch_releases", lambda: None)  # network down
    out = sr.update_check(current="0.5.0")
    assert out["enabled"] is True
    assert out["update_available"] is False
    assert out["latest"] is None


def test_update_check_refetches_after_ttl(monkeypatch):
    monkeypatch.setattr(sr, "load_config", lambda: {})
    calls = {"n": 0}

    def fake_fetch():
        calls["n"] += 1
        return [_release("v0.6.0", "x")]

    monkeypatch.setattr(sr, "_fetch_releases", fake_fetch)
    sr._update_cache["at"] = time.time() - sr._UPDATE_TTL - 1  # force-expire
    sr.update_check(current="0.5.0")   # first call re-stamps + fetches
    sr.update_check(current="0.5.0")   # second is within fresh TTL → cached
    assert calls["n"] == 1


import json as _json
import importlib


def test_update_check_enabled_persists_false(tmp_path, monkeypatch):
    """A False toggle must survive save_config's falsy-prune."""
    monkeypatch.setenv("PROGRAMMARR_DATA", str(tmp_path))
    from routers import config_router as cr
    importlib.reload(cr)  # re-bind DATA_DIR to the temp dir

    cr.save_config(cr.ConfigModel(update_check_enabled=False))
    saved = _json.loads((tmp_path / "config.json").read_text())
    assert saved["update_check_enabled"] is False

    cr.save_config(cr.ConfigModel(update_check_enabled=True))
    saved = _json.loads((tmp_path / "config.json").read_text())
    assert saved["update_check_enabled"] is True


class _ReleaseBody:
    """urllib response stand-in: urlopen is used as a context manager."""

    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _release(tag, url, prerelease=False, draft=False):
    return {
        "tag_name": tag,
        "name": tag,
        "html_url": url,
        "prerelease": prerelease,
        "draft": draft,
    }


def _mock_releases(monkeypatch, releases):
    requested = []

    def fake_urlopen(req, timeout=5):
        requested.append(req.full_url)
        return _ReleaseBody(_json.dumps(releases).encode())

    monkeypatch.setattr(sr.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(sr, "load_config", lambda: {})
    return requested


def test_beta_install_is_offered_a_newer_beta(monkeypatch):
    """#13: /releases/latest skips pre-releases, so a beta install never saw
    the next beta while stable was still behind it."""
    requested = _mock_releases(monkeypatch, [
        _release("v1.2.4", "https://example/1.2.4"),
        _release("v1.3.0-beta.2", "https://example/b2", prerelease=True),
        _release("v1.3.0-beta.1", "https://example/b1", prerelease=True),
    ])
    out = sr.update_check(current="1.3.0-beta.1")
    assert requested, "the check must ask GitHub"
    assert "/releases/latest" not in requested[0]
    assert out["update_available"] is True
    assert out["latest"] == "1.3.0-beta.2"
    assert out["url"] == "https://example/b2"


def test_beta_install_prefers_the_stable_release(monkeypatch):
    requested = _mock_releases(monkeypatch, [
        _release("v1.2.0-beta.3", "https://example/b3", prerelease=True),
        _release("v1.2.0", "https://example/1.2.0"),
        _release("v1.1.2", "https://example/1.1.2"),
    ])
    out = sr.update_check(current="1.2.0-beta.2")
    assert "/releases/latest" not in requested[0]
    assert out["update_available"] is True
    assert out["latest"] == "1.2.0"


def test_stable_install_is_not_offered_a_beta(monkeypatch):
    _mock_releases(monkeypatch, [
        _release("v1.3.0-beta.1", "https://example/b1", prerelease=True),
        _release("v1.2.5", "https://example/draft", draft=True),
        _release("v1.2.4", "https://example/1.2.4"),
    ])
    out = sr.update_check(current="1.2.3")
    assert out["update_available"] is True
    assert out["latest"] == "1.2.4"


def test_stable_install_ignores_a_beta_tag_even_if_unmarked(monkeypatch):
    """A beta tag is a pre-release even when the GitHub checkbox was left off."""
    _mock_releases(monkeypatch, [
        _release("v1.3.0-beta.1", "https://example/b1", prerelease=False),
        _release("v1.2.4", "https://example/1.2.4"),
    ])
    out = sr.update_check(current="1.2.4")
    assert out["update_available"] is False
    assert out["latest"] == "1.2.4"


def test_update_check_cache_follows_the_running_version(monkeypatch):
    requested = _mock_releases(monkeypatch, [
        _release("v1.3.0-beta.2", "https://example/b2", prerelease=True),
        _release("v1.2.4", "https://example/1.2.4"),
    ])
    beta = sr.update_check(current="1.3.0-beta.1")
    stable = sr.update_check(current="1.2.3")
    stale_tab = sr.update_check(current="1.2.2")
    assert len(requested) == 1, "different running versions within TTL must share one GitHub fetch"
    assert beta["latest"] == "1.3.0-beta.2"
    assert beta["update_available"] is True
    assert stable["latest"] == "1.2.4"
    assert stable["update_available"] is True
    assert stale_tab["latest"] == "1.2.4"
    assert stale_tab["update_available"] is True


def test_update_check_keeps_cached_releases_on_refresh_failure(monkeypatch):
    monkeypatch.setattr(sr, "load_config", lambda: {})
    calls = {"n": 0}

    def ok_fetch():
        calls["n"] += 1
        return [
            _release("v1.3.0-beta.2", "https://example/b2", prerelease=True),
            _release("v1.2.4", "https://example/1.2.4"),
        ]

    monkeypatch.setattr(sr, "_fetch_releases", ok_fetch)
    assert sr.update_check(current="1.2.3")["latest"] == "1.2.4"
    assert calls["n"] == 1

    # Force TTL expiry and simulate an outage: keep prior release list and back off for TTL.
    sr._update_cache["at"] = time.time() - sr._UPDATE_TTL - 1

    def failing_fetch():
        calls["n"] += 1
        return None

    monkeypatch.setattr(sr, "_fetch_releases", failing_fetch)
    beta = sr.update_check(current="1.3.0-beta.1")
    stable = sr.update_check(current="1.2.3")
    assert calls["n"] == 2
    assert beta["latest"] == "1.3.0-beta.2"
    assert beta["update_available"] is True
    assert stable["latest"] == "1.2.4"
    assert stable["update_available"] is True
