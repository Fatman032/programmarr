import json
import os
import stat
import tempfile
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter()
DATA_DIR = Path(os.environ.get("PROGRAMMARR_DATA", Path(__file__).parent.parent.parent))

MASK = "••••••••"


class ConfigModel(BaseModel):
    tunarr_url: str = ""
    plex_url: str = ""
    plex_token: str = ""
    # List of {name, url, token} Plex server entries. Replaces the legacy scalar
    # plex_url/plex_token pair; both are kept for CLI backward compat.
    plex_servers: list = []
    tmdb_api_key: str = ""
    auth_username: str = ""
    auth_password: str = ""
    # Tunarr's own optional HTTP basic auth (tunarr #1865). Blank = Tunarr is open.
    # Distinct from auth_username/auth_password, which guard Programmarr itself.
    tunarr_username: str = ""
    tunarr_password: str = ""
    # Ordered list of category keys controlling channel numbering order.
    # Empty ⇒ canonical default from channel_blocks.CANONICAL_ORDER at use time.
    channel_order: list = []
    # Whether the app polls GitHub for a newer release (the in-app update banner).
    # Default on; stored explicitly so the falsy-prune below can't drop a False.
    update_check_enabled: bool = True
    # Jellyfin (BETA), next to Plex: a URL + API key the way Plex has a URL + token. Use Plex,
    # Jellyfin, or both — whichever pairs are filled in are the servers Programmarr talks to.
    jellyfin_url: str = ""
    jellyfin_api_key: str = ""


def _norm_url(u) -> str:
    return (u or "").strip().rstrip("/")


def saved_plex_token_for(cfg: dict, url: str) -> str:
    """The stored token for exactly this Plex URL, or "" if no saved server has it.

    SECURITY: the UI sends MASK for a secret it didn't retype, and we swap the real
    secret back in. That swap must only ever target the server the secret belongs
    to; otherwise anyone can point the URL at their own host and receive the token.
    """
    url = _norm_url(url)
    if not url:
        return ""
    for s in cfg.get("plex_servers") or []:
        if _norm_url(s.get("url")) == url:
            return s.get("token", "")
    if _norm_url(cfg.get("plex_url")) == url:
        return cfg.get("plex_token", "")
    return ""


def saved_tunarr_password_for(cfg: dict, url: str) -> str:
    """The stored Tunarr password, only if `url` is the saved Tunarr URL (see above)."""
    if _norm_url(url) and _norm_url(url) == _norm_url(cfg.get("tunarr_url")):
        return cfg.get("tunarr_password", "")
    return ""


def saved_jellyfin_key_for(cfg: dict, url: str) -> str:
    """The stored Jellyfin API key, only if `url` is the saved Jellyfin URL (see above)."""
    if _norm_url(url) and _norm_url(url) == _norm_url(cfg.get("jellyfin_url")):
        return cfg.get("jellyfin_api_key", "")
    return ""


def _path() -> Path:
    return DATA_DIR / "config.json"


def _umask() -> int:
    """The process umask, read without changing it (os.umask() would race other threads)."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("Umask:"):
                return int(line.split()[1], 8)
    except Exception:
        pass
    return 0o022


def write_config(cfg: dict, path: Path | None = None) -> None:
    """Atomic write (unique temp file in the same folder + replace): the auth middleware
    fails closed on an unreadable config, so a request must never see a half-written file.

    The temp file takes the existing config's permission bits (a user's chmod 600
    survives), or the usual new-file mode when there is no config yet. Running as
    root, it also takes the old file's owner (best effort), so a config a host user
    edits by hand keeps belonging to them. On Windows os.replace fails while another
    thread has config.json open, so it is retried briefly. The temp file never
    outlives this call."""
    path = Path(path or _path())
    try:
        old = os.stat(path)
        mode = stat.S_IMODE(old.st_mode)
    except FileNotFoundError:
        old = None
        mode = 0o666 & ~_umask()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=4)
        os.chmod(tmp, mode)
        if old is not None and hasattr(os, "geteuid") and os.geteuid() == 0:
            try:
                os.chown(tmp, old.st_uid, old.st_gid)
            except OSError:
                pass
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_config() -> dict:
    try:
        with open(_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


@router.get("/config")
def get_config():
    config = load_config()
    if config.get("auth_password"):
        config["auth_password"] = MASK
    if config.get("plex_token"):
        config["plex_token"] = MASK
    if config.get("jellyfin_api_key"):
        config["jellyfin_api_key"] = MASK
    if config.get("tmdb_api_key"):
        config["tmdb_api_key"] = MASK
    if config.get("tunarr_password"):
        config["tunarr_password"] = MASK
    if config.get("plex_servers"):
        config["plex_servers"] = [
            {**s, "token": MASK} if s.get("token") else s
            for s in config["plex_servers"]
        ]
    return config


@router.post("/config")
def save_config(config: ConfigModel):
    existing = load_config()
    data = config.model_dump()
    # SECURITY: a masked secret is kept only while it stays pointed at its own
    # server. Changing the URL means re-typing the secret, or the real one would
    # be sent to whatever host the new URL names. A blank URL names no host, so
    # it keeps the old behavior (the UI can't clear a masked field).
    for secret, url_field, saved_for, label in (
        ("plex_token", "plex_url", saved_plex_token_for, ("Plex token", "Plex")),
        ("tunarr_password", "tunarr_url", saved_tunarr_password_for, ("Tunarr password", "Tunarr")),
        ("jellyfin_api_key", "jellyfin_url", saved_jellyfin_key_for, ("Jellyfin API key", "Jellyfin")),
    ):
        if data.get(secret) != MASK or not _norm_url(data.get(url_field)):
            continue
        stored = saved_for(existing, data[url_field])
        if not stored:
            raise HTTPException(400, f"Re-enter the {label[0]} to change the {label[1]} URL.")
        data[secret] = stored
    for field in ("auth_password", "plex_token", "tmdb_api_key", "tunarr_password", "jellyfin_api_key"):
        if data.get(field) == MASK:
            data[field] = existing.get(field, "")
    # Lists must bypass the falsy-prune below ([] is falsy but meaningful as "no change").
    # channel_order: only overwrite when non-empty so an Onboarding save can't wipe it.
    order = data.pop("channel_order", None) or []
    # plex_servers: restore masked tokens by matching on URL, then write if non-empty.
    plex_servers = data.pop("plex_servers", None) or []
    if plex_servers:
        restored = []
        for srv in plex_servers:
            if srv.get("token") == MASK:
                # Only the token saved for this exact URL (see saved_plex_token_for);
                # a new or changed URL must bring its own token.
                token = saved_plex_token_for(existing, srv.get("url", ""))
                if not token:
                    raise HTTPException(400, "Re-enter the Plex token to change the Plex URL.")
                srv = {**srv, "token": token}
            restored.append(srv)
        plex_servers = restored
    # Booleans must bypass the falsy-prune below (False is falsy → would be deleted).
    update_check = bool(data.pop("update_check_enabled", True))
    # Merge onto existing so keys the UI form doesn't manage are preserved — e.g.
    # the live-channel keys (recipes_enabled, recipe_interval_hours) and the advanced
    # config keys (tunarr_channel_group, tunarr_stream_mode), which are edited directly
    # in config.json and must survive a Settings save. UI fields left empty are removed.
    merged = dict(existing)
    for k, v in data.items():
        if v:
            merged[k] = v
        else:
            merged.pop(k, None)
    if order:
        merged["channel_order"] = order
    if plex_servers:
        merged["plex_servers"] = plex_servers
        # Keep legacy scalar fields in sync with the primary server for CLI compat.
        merged["plex_url"]   = plex_servers[0].get("url", "")
        merged["plex_token"] = plex_servers[0].get("token", "")
    elif merged.get("plex_servers"):
        # Legacy-format save (plex_url/plex_token fields) — sync plex_servers[0] to match
        # so both representations stay consistent.
        url   = merged.get("plex_url", "")
        token = merged.get("plex_token", "")
        primary = dict(merged["plex_servers"][0])
        if url and _norm_url(url) != _norm_url(primary.get("url")):
            # New server: never carry the old server's token over to it.
            primary["token"] = token
        if url:
            primary["url"] = url
        if token:
            primary["token"] = token
        if not primary.get("token"):
            primary.pop("token", None)
        merged["plex_servers"] = [primary] + merged["plex_servers"][1:]
    merged["update_check_enabled"] = update_check
    # The old one-or-the-other switch: replaced by "whichever servers are filled in".
    merged.pop("media_server", None)
    # Preserve old channel_blocks key silently (don't crash; just ignore it).
    write_config(merged)
    return {"ok": True}


@router.get("/config/status")
def config_status():
    config = load_config()
    has_plex = bool(config.get("plex_servers")) or bool(
        config.get("plex_url") and config.get("plex_token")
    )
    has_jellyfin = bool(config.get("jellyfin_url") and config.get("jellyfin_api_key"))
    return {
        # Tunarr plus at least one media server (Plex, Jellyfin, or both) with its address + key.
        "configured": bool(config.get("tunarr_url") and (has_plex or has_jellyfin)),
        "servers": [name for name, on in (("plex", has_plex), ("jellyfin", has_jellyfin)) if on],
        "has_tmdb": bool(config.get("tmdb_api_key")),
        "has_auth": bool(config.get("auth_username") and config.get("auth_password")),
    }
