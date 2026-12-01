"""test_security.py — regression guards for the 1.2.1 security fixes (#23).

Ported from upstream 639632f and extended for this fork's Jellyfin and plex_servers.

1. A masked secret ("••••••••") is only swapped for the real one when the request
   targets the server that secret is saved for; it never leaks to another host.
2. No CORS; a state-changing request from another website is refused (CSRF).
3. Tunarr credentials never go to TMDB, and secrets are redacted from log lines.
"""

import asyncio
import base64
import json
import stat
import sys

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

import channel_engine
import icon_engine
import main
from routers import config_router as cr, recipes_router as rr, status_router as sr

MASK = cr.MASK
SAVED = {
    "tunarr_url": "http://tunarr:8000", "tunarr_username": "u", "tunarr_password": "TUNARR-SECRET",
    "plex_url": "http://plex:32400", "plex_token": "PLEX-SECRET",
    "plex_servers": [{"name": "Plex", "url": "http://plex:32400", "token": "PLEX-SECRET"}],
    "jellyfin_url": "http://jf:8096", "jellyfin_api_key": "JF-SECRET",
}


class _Client:
    """Calls the route functions directly (no httpx/TestClient in the dev deps)."""

    def test_connection(self, **body):
        return sr.test_connection(sr.ConnectionTest(**body))

    def save(self, **body):
        try:
            cr.save_config(cr.ConfigModel(**body))
            return 200
        except HTTPException as e:
            return e.status_code


@pytest.fixture
def client(tmp_path, monkeypatch):
    for mod in (main, cr, sr, rr):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    prior = channel_engine._TUNARR_AUTH
    (tmp_path / "config.json").write_text(json.dumps(SAVED))
    yield _Client()
    channel_engine._TUNARR_AUTH = prior


def _through_middleware(method, path, headers=None):
    """Run one request through main.auth_middleware; returns the status code."""
    scope = {"type": "http", "method": method, "path": path, "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}

    async def call_next(_req):
        return Response("ok")

    return asyncio.run(main.auth_middleware(Request(scope), call_next)).status_code


@pytest.fixture
def outbound(monkeypatch):
    """Record every request status_router sends; answer 404 (the leak-by-error case)."""
    sent = []

    def _urlopen(req, timeout=None):
        sent.append((req.full_url, dict(req.header_items())))
        raise sr.urllib.error.HTTPError(req.full_url, 404, "nf", {}, None)

    monkeypatch.setattr(sr.urllib.request, "urlopen", _urlopen)
    return sent


def _leaked(sent, result):
    blob = json.dumps(sent) + json.dumps(result)
    basic = base64.b64encode(b"u:TUNARR-SECRET").decode()
    return any(s in blob for s in ("PLEX-SECRET", "TUNARR-SECRET", "JF-SECRET", basic))


def _saved(tmp_path):
    return json.loads((tmp_path / "config.json").read_text())


# ── 1. masked-secret substitution: test connection ─────────────────────────────

def test_masked_plex_token_is_not_sent_to_another_host(client, outbound):
    out = client.test_connection(plex_url="http://attacker", plex_token=MASK)
    assert not _leaked(outbound, out)
    assert "Re-enter" in out["plex"]["error"]


def test_masked_tunarr_password_is_not_sent_to_another_host(client, outbound):
    out = client.test_connection(tunarr_url="http://attacker", tunarr_username="u",
                                 tunarr_password=MASK)
    assert not _leaked(outbound, out)
    assert "Re-enter" in out["tunarr"]["error"]


def test_masked_jellyfin_key_is_not_sent_to_another_host(client, outbound):
    out = client.test_connection(jellyfin_url="http://attacker", jellyfin_api_key=MASK)
    assert not _leaked(outbound, out)
    assert outbound == []  # nothing reached the new host at all
    assert out["jellyfin"]["error"] == ("Re-enter the Jellyfin API key to test a different "
                                        "URL than the saved one.")


def test_masked_secret_still_tests_the_saved_server(client, outbound):
    """The Settings 'Test connections' button must keep working without retyping."""
    client.test_connection(plex_url="http://plex:32400/", plex_token=MASK)
    url, headers = outbound[0]
    assert "PLEX-SECRET" not in url  # token is a header, never in the URL
    assert headers.get("X-plex-token") == "PLEX-SECRET"


def test_masked_jellyfin_key_still_tests_the_saved_server(client, outbound):
    client.test_connection(jellyfin_url="http://jf:8096/", jellyfin_api_key=MASK)
    url, headers = outbound[0]
    assert url == "http://jf:8096/System/Info"
    assert headers.get("X-emby-token") == "JF-SECRET"


def test_masked_tunarr_password_still_tests_the_saved_server(client, outbound):
    client.test_connection(tunarr_url="http://tunarr:8000/", tunarr_username="u",
                           tunarr_password=MASK)
    _, headers = outbound[0]
    assert headers.get("Authorization") == "Basic " + base64.b64encode(b"u:TUNARR-SECRET").decode()


def test_error_text_never_echoes_the_url(client, outbound):
    out = client.test_connection(plex_url="http://plex:32400", plex_token=MASK)
    assert out["plex"]["error"] == "HTTP 404"
    assert "PLEX-SECRET" not in json.dumps(sr.get_status())


def test_status_sends_the_plex_token_as_a_header(client, outbound, monkeypatch):
    monkeypatch.setattr(channel_engine, "get_tunarr_version", lambda url: None)
    sr.get_status()
    plex = [(u, h) for u, h in outbound if u.startswith("http://plex:32400")]
    assert plex and all("PLEX-SECRET" not in u for u, _ in plex)
    assert all(h.get("X-plex-token") == "PLEX-SECRET" for _, h in plex)


# ── 1b. masked-secret substitution: save ───────────────────────────────────────

def test_save_refuses_masked_secret_with_a_new_url(client, tmp_path):
    for body in ({"plex_url": "http://attacker", "plex_token": MASK},
                 {"tunarr_url": "http://attacker", "tunarr_password": MASK},
                 {"jellyfin_url": "http://attacker", "jellyfin_api_key": MASK}):
        assert client.save(**body) == 400
    assert _saved(tmp_path) == SAVED


def test_save_refusal_names_the_secret_to_retype(client):
    with pytest.raises(HTTPException) as e:
        cr.save_config(cr.ConfigModel(jellyfin_url="http://other:8096", jellyfin_api_key=MASK))
    assert e.value.detail == "Re-enter the Jellyfin API key to change the Jellyfin URL."


def test_save_refuses_a_masked_plex_server_token_with_an_unsaved_url(client, tmp_path):
    """The plex_servers list path: a masked token for a URL that isn't saved resolves to
    nothing and is refused — never saved empty, never another server's token."""
    body = {"tunarr_url": SAVED["tunarr_url"],
            "plex_servers": [{"name": "Plex", "url": "http://plex:32400", "token": MASK},
                             {"name": "Evil", "url": "http://attacker", "token": MASK}]}
    assert client.save(**body) == 400
    assert _saved(tmp_path) == SAVED


def test_save_restores_a_masked_plex_server_token_for_its_own_url(client, tmp_path):
    body = {"tunarr_url": SAVED["tunarr_url"],
            "plex_servers": [{"name": "Plex", "url": "http://plex:32400/", "token": MASK},
                             {"name": "Two", "url": "http://plex2:32400", "token": "TWO"}]}
    assert client.save(**body) == 200
    servers = _saved(tmp_path)["plex_servers"]
    assert [s["token"] for s in servers] == ["PLEX-SECRET", "TWO"]


def test_save_with_new_plex_url_and_no_token_drops_the_old_token(client, tmp_path):
    client.save(tunarr_url=SAVED["tunarr_url"], plex_url="http://new:32400")
    assert "PLEX-SECRET" not in json.dumps(_saved(tmp_path))


def test_unchanged_settings_save_keeps_secrets(client, tmp_path):
    body = {**SAVED, "plex_servers": [], "tunarr_password": MASK, "plex_token": MASK,
            "jellyfin_api_key": MASK}
    assert client.save(**body) == 200
    cfg = _saved(tmp_path)
    assert cfg["plex_servers"][0]["token"] == "PLEX-SECRET"
    assert cfg["tunarr_password"] == "TUNARR-SECRET"
    assert cfg["jellyfin_api_key"] == "JF-SECRET"


def test_trailing_slash_counts_as_the_same_url(client, tmp_path):
    body = {**SAVED, "plex_servers": [], "tunarr_url": "http://tunarr:8000/",
            "plex_url": "http://plex:32400/", "jellyfin_url": " http://jf:8096/",
            "tunarr_password": MASK, "plex_token": MASK, "jellyfin_api_key": MASK}
    assert client.save(**body) == 200
    cfg = _saved(tmp_path)
    assert (cfg["plex_token"], cfg["tunarr_password"], cfg["jellyfin_api_key"]) == \
           ("PLEX-SECRET", "TUNARR-SECRET", "JF-SECRET")


def test_new_url_with_a_retyped_secret_saves(client, tmp_path):
    assert client.save(**{**SAVED, "plex_servers": [], "jellyfin_url": "http://jf2:8096",
                          "jellyfin_api_key": "NEW-KEY", "tunarr_password": MASK,
                          "plex_token": MASK}) == 200
    cfg = _saved(tmp_path)
    assert cfg["jellyfin_url"] == "http://jf2:8096" and cfg["jellyfin_api_key"] == "NEW-KEY"


def test_config_writes_are_atomic(client, tmp_path, monkeypatch):
    """save_config and the live-channel switch both go through write_config."""
    calls = []
    real = cr.write_config
    monkeypatch.setattr(cr, "write_config", lambda cfg, path=None: (calls.append(path), real(cfg, path)))
    assert client.save(**{**SAVED, "plex_servers": [], "tunarr_password": MASK,
                          "plex_token": MASK, "jellyfin_api_key": MASK}) == 200
    rr.set_recipe_config(rr.RecipeConfigRequest(enabled=False, interval_hours=12))
    assert len(calls) == 2
    assert _temp_files(tmp_path) == []
    assert _saved(tmp_path)["recipe_interval_hours"] == 12


def _temp_files(folder):
    return [p.name for p in folder.iterdir() if p.name != "config.json"]


@pytest.mark.skipif(sys.platform == "win32", reason="chmod bits aren't meaningful on Windows")
def test_write_config_keeps_the_file_permissions(client, tmp_path):
    (tmp_path / "config.json").chmod(0o600)
    cr.write_config({"tunarr_url": "http://t"})
    assert stat.S_IMODE((tmp_path / "config.json").stat().st_mode) == 0o600


def test_write_config_leaves_no_temp_file_when_replace_keeps_failing(client, tmp_path, monkeypatch):
    def _locked(src, dst):
        raise PermissionError("config.json is open elsewhere")
    monkeypatch.setattr(cr.os, "replace", _locked)
    monkeypatch.setattr(cr.time, "sleep", lambda s: None)
    with pytest.raises(PermissionError):
        cr.write_config({"tunarr_url": "http://new"})
    assert _temp_files(tmp_path) == []
    assert _saved(tmp_path) == SAVED  # the old file is untouched


def test_write_config_retries_a_briefly_locked_file(client, tmp_path, monkeypatch):
    real, tries = cr.os.replace, []

    def _flaky(src, dst):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("busy")
        real(src, dst)
    monkeypatch.setattr(cr.os, "replace", _flaky)
    monkeypatch.setattr(cr.time, "sleep", lambda s: None)
    cr.write_config({"tunarr_url": "http://new"})
    assert len(tries) == 3 and _saved(tmp_path) == {"tunarr_url": "http://new"}
    assert _temp_files(tmp_path) == []


def test_write_config_leaves_no_temp_file_when_writing_fails(client, tmp_path):
    with pytest.raises(TypeError):
        cr.write_config({"bad": object()})  # not JSON-serializable
    assert _temp_files(tmp_path) == []
    assert _saved(tmp_path) == SAVED


# ── deviation 1: a blank URL keeps the secret, but can't be a stepping stone ──

@pytest.mark.parametrize("secret, url_field, stored", [
    ("plex_token", "plex_url", "PLEX-SECRET"),
    ("tunarr_password", "tunarr_url", "TUNARR-SECRET"),
    ("jellyfin_api_key", "jellyfin_url", "JF-SECRET"),
])
def test_blank_url_keeps_the_secret_but_a_later_new_url_is_refused(client, tmp_path, outbound,
                                                                    secret, url_field, stored):
    everything_masked = {**SAVED, "plex_servers": [], "tunarr_password": MASK,
                         "plex_token": MASK, "jellyfin_api_key": MASK}
    # Step 1: blank the URL, leave the secret masked (the UI can't clear a masked field).
    assert client.save(**{**everything_masked, url_field: ""}) == 200
    assert _saved(tmp_path)[secret] == stored
    # Step 2: point the now-blank URL at another host, secret still masked.
    assert client.save(**{**everything_masked, url_field: "http://attacker"}) == 400
    cfg = _saved(tmp_path)
    assert cfg[secret] == stored and "attacker" not in json.dumps(cfg)
    # ...and Test connections won't send it there either.
    out = client.test_connection(**{url_field: "http://attacker", secret: MASK,
                                    **({"tunarr_username": "u"} if secret == "tunarr_password" else {})})
    assert not _leaked(outbound, out)


# ── deviation 2: any saved Plex server's URL gets that server's own token ─────

def test_legacy_plex_url_on_a_secondary_server_gets_that_servers_token(client, tmp_path):
    two = {**SAVED, "plex_servers": [{"name": "One", "url": "http://plex:32400", "token": "PLEX-SECRET"},
                                     {"name": "Two", "url": "http://plex2:32400", "token": "TWO-SECRET"}]}
    (tmp_path / "config.json").write_text(json.dumps(two))
    assert client.save(**{**SAVED, "plex_servers": [], "plex_url": "http://plex2:32400",
                          "plex_token": MASK, "tunarr_password": MASK, "jellyfin_api_key": MASK}) == 200
    cfg = _saved(tmp_path)
    assert cfg["plex_token"] == "TWO-SECRET"
    for s in cfg["plex_servers"]:  # the primary's token is never paired with plex2's URL
        if s["url"] == "http://plex2:32400":
            assert s["token"] == "TWO-SECRET"


# ── 2. CORS / CSRF ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("headers, blocked", [
    ({"sec-fetch-site": "cross-site"}, True),
    ({"sec-fetch-site": "same-site"}, True),
    ({"sec-fetch-site": "same-origin"}, False),
    ({"sec-fetch-site": "none"}, False),
    ({"origin": "http://evil.example", "host": "nas:7979"}, True),
    ({"origin": "null", "host": "nas:7979"}, True),
    ({"origin": "http://nas:7979", "host": "nas:7979"}, False),
    ({"host": "nas:7979"}, False),  # curl / scripts: not a browser, not CSRF
])
def test_is_cross_site(headers, blocked):
    assert main.is_cross_site(headers) is blocked


def test_cross_site_post_is_refused_and_cors_is_gone(client):
    evil = {"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"}
    assert _through_middleware("POST", "/api/pipeline/deploy", evil) == 403
    assert _through_middleware("GET", "/api/config/status", evil) == 200  # reads: no CORS, so unreadable
    assert _through_middleware("POST", "/api/config", {"Sec-Fetch-Site": "same-origin"}) == 200
    assert not any("CORS" in m.cls.__name__ for m in main.app.user_middleware)


def test_unreadable_config_fails_closed(client, tmp_path):
    (tmp_path / "config.json").write_text("{not json")
    assert _through_middleware("GET", "/api/config") == 503


def test_missing_config_means_no_auth(client, tmp_path):
    (tmp_path / "config.json").unlink()
    assert _through_middleware("GET", "/api/config") == 200


def test_auth_still_checks_the_login(client, tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({**SAVED, "auth_username": "me",
                                                      "auth_password": "pw"}))

    def basic(u, p):
        return {"Authorization": "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()}

    assert _through_middleware("GET", "/api/config", basic("me", "pw")) == 200
    assert _through_middleware("GET", "/api/config", basic("me", "nope")) == 401
    assert _through_middleware("GET", "/api/config", basic("you", "pw")) == 401
    assert _through_middleware("GET", "/api/config") == 401


# ── 3. TMDB gets no Tunarr credentials; logs get no secrets ───────────────────

def test_tmdb_requests_carry_no_tunarr_auth(monkeypatch, capsys):
    sent = []

    def _urlopen(req, timeout=None):
        sent.append(dict(req.header_items()))
        raise icon_engine.urllib.error.HTTPError(req.full_url, 500, "x", {}, None)

    monkeypatch.setattr(icon_engine.urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(channel_engine, "_TUNARR_AUTH", None)
    channel_engine.set_tunarr_auth("u", "p")
    icon_engine.search_movie_verified("Heat", "TMDB-KEY")
    icon_engine.http_get("http://tunarr/api/channels", tunarr=True)
    assert not any("Authorization" in h for h in sent[:-1])  # every TMDB call
    assert "Authorization" in sent[-1]                       # the Tunarr call
    assert "TMDB-KEY" not in capsys.readouterr().out


def test_redact_url_hides_query_secrets():
    out = icon_engine.redact_url("http://x/?query=a&api_key=K1&X-Plex-Token=T1&b=2")
    assert "K1" not in out and "T1" not in out and "query=a" in out and "b=2" in out


def test_every_script_that_loads_config_sets_tunarr_auth():
    """#46: export.py and fetch_images.py never set the auth, so their Tunarr calls
    went out with no credentials."""
    import export, fetch_images  # noqa: E401
    from pathlib import Path
    for mod in (export, fetch_images):
        assert "channel_engine.set_tunarr_auth_from_config(cfg)" in Path(mod.__file__).read_text(encoding="utf-8")


# ── 4. Test connections never touches the shared Tunarr login ─────────────────

def _basic(u, p):
    return "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()


@pytest.mark.parametrize("user, pw, expected", [
    ("tester", "guess", _basic("tester", "guess")),
    ("", "", None),
])
def test_check_tunarr_sends_only_the_callers_login(monkeypatch, user, pw, expected):
    """The saved login sits in shared state. If another request re-applies it while a
    test is running (simulated: every set_tunarr_auth call ends with the saved login),
    the test must still send only the caller's login, and shared state never changes."""
    sent = []

    def _urlopen(req, timeout=None):
        sent.append(dict(req.header_items()))
        raise sr.urllib.error.HTTPError(req.full_url, 401, "no", {}, None)

    monkeypatch.setattr(sr.urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(channel_engine, "_TUNARR_AUTH", None)
    channel_engine.set_tunarr_auth("u", "TUNARR-SECRET")
    saved = channel_engine._TUNARR_AUTH
    real_set, calls = channel_engine.set_tunarr_auth, []

    def _racing_set(username="", password=""):
        calls.append((username, password))
        real_set("u", "TUNARR-SECRET")  # another request applied the saved login
    monkeypatch.setattr(channel_engine, "set_tunarr_auth", _racing_set)

    out = sr.check_tunarr("http://other:8000", user, pw)

    assert sent[0].get("Authorization") == expected
    assert "TUNARR-SECRET" not in json.dumps(sent) and saved not in json.dumps(sent)
    assert calls == [] and channel_engine._TUNARR_AUTH == saved
    assert "Tunarr requires a username and password" in out["error"]


# ── 5. Error messages never carry the Plex token ──────────────────────────────

def test_poster_error_does_not_return_the_plex_token(pr, capsys):
    (pr._test_data_dir / "config.json").write_text(json.dumps(
        {"plex_url": "http://127.0.0.1:9", "plex_token": "PLEX-SECRET"}))
    with pytest.raises(HTTPException) as e:
        pr.collection_poster("a b")  # GET /api/pipeline/collections/a%20b/poster
    assert e.value.status_code == 502
    assert "PLEX-SECRET" not in json.dumps(e.value.detail)
    assert "PLEX-SECRET" not in capsys.readouterr().out


def test_poster_sends_the_plex_token_as_a_header(pr, monkeypatch):
    (pr._test_data_dir / "config.json").write_text(json.dumps(
        {"plex_url": "http://plex:32400", "plex_token": "PLEX-SECRET"}))
    seen = {}

    class _Resp:
        headers = {"Content-Type": "image/png"}
        def read(self): return b"png"
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _urlopen(req, timeout=None):
        seen["url"], seen["headers"] = req.full_url, dict(req.header_items())
        return _Resp()
    monkeypatch.setattr(pr.urllib.request, "urlopen", _urlopen)
    assert pr.collection_poster("123").body == b"png"
    assert "PLEX-SECRET" not in seen["url"]
    assert seen["headers"].get("X-plex-token") == "PLEX-SECRET"


def test_collection_list_errors_do_not_carry_the_plex_token(pr, monkeypatch):
    def _boom(req, timeout=None):
        raise ValueError(f"bad url {req.full_url}")
    monkeypatch.setattr(pr.urllib.request, "urlopen", _boom)
    with pytest.raises(ValueError) as e:
        pr._plex_get("http://plex:32400", "PLEX-SECRET", "/library/sections")
    assert "PLEX-SECRET" not in str(e.value)  # the token isn't in the URL any more


def test_redact_secrets():
    msg = "URL can't contain control characters. '/x?X-Plex-Token=T1' api_key=K1&q=1"
    out = channel_engine.redact_secrets(msg)
    assert "T1" not in out and "K1" not in out and "q=1" in out


@pytest.mark.parametrize("modname", ["channel_engine", "export", "generate_from_collections", "sync_plex"])
def test_printed_plex_errors_hide_the_token(modname, capsys):
    """These print to the run log, which /api/logs shows in the browser."""
    import importlib
    mod = importlib.import_module(modname)
    assert mod.plex_get("http://127.0.0.1:9", "PLEX-SECRET", "/library/metadata/a b") is None
    out = capsys.readouterr().out
    assert "Plex" in out and "PLEX-SECRET" not in out


# ── 6. Last round: owner kept on root saves, more redacted errors ─────────────

def test_write_config_as_root_keeps_the_old_owner(client, tmp_path, monkeypatch):
    """Mocked geteuid/chown, so this runs on any OS (Windows has neither function)."""
    old = (tmp_path / "config.json").stat()
    calls = []
    monkeypatch.setattr(cr.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(cr.os, "chown", lambda p, uid, gid: calls.append((uid, gid)), raising=False)
    cr.write_config({"tunarr_url": "http://t"})
    assert calls == [(old.st_uid, old.st_gid)]


def test_write_config_not_root_or_chown_failing_still_saves(client, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cr.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(cr.os, "chown", lambda *a: calls.append(a), raising=False)
    cr.write_config({"tunarr_url": "http://a"})
    assert calls == []

    def _denied(*a):
        raise PermissionError("no")
    monkeypatch.setattr(cr.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(cr.os, "chown", _denied, raising=False)
    cr.write_config({"tunarr_url": "http://b"})
    assert _saved(tmp_path) == {"tunarr_url": "http://b"} and _temp_files(tmp_path) == []


def test_icon_http_get_error_hides_secrets(monkeypatch, capsys):
    def _boom(req, timeout=None):
        raise ValueError(f"bad {req.full_url}")
    monkeypatch.setattr(icon_engine.urllib.request, "urlopen", _boom)
    assert icon_engine.http_get("https://api.themoviedb.org/3/x?api_key=TMDB-KEY") is None
    out = capsys.readouterr().out
    assert "Error fetching" in out and "TMDB-KEY" not in out


def test_sync_plex_put_error_hides_the_token(monkeypatch):
    import sync_plex

    def _boom(req, timeout=None):
        raise ValueError(f"bad {req.full_url}")
    monkeypatch.setattr(sync_plex.urllib.request, "urlopen", _boom)
    with pytest.raises(RuntimeError) as e:
        sync_plex.plex_put("http://plex:32400", "PLEX-SECRET", "/livetv/dvrs/1", {"a": "1"})
    assert "PLEX-SECRET" not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_sync_plex_put_http_error_still_returns_the_status(monkeypatch):
    import sync_plex

    def _nope(req, timeout=None):
        raise sync_plex.urllib.error.HTTPError(req.full_url, 500, "x", {}, None)
    monkeypatch.setattr(sync_plex.urllib.request, "urlopen", _nope)
    assert sync_plex.plex_put("http://plex:32400", "T", "/p", {}) == (500, {})
