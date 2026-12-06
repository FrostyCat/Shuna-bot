import os
import time
import secrets
import threading
from datetime import timedelta
from urllib.parse import urlencode, urlparse

import requests as _requests
from dotenv import load_dotenv
from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

from db import Session as DBSession
from models import GuildConfig

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY")

WEB_URL = os.getenv("WEB_URL", "")
# Behind Cloudflare Tunnel: TLS ends at Cloudflare, cloudflared forwards plain HTTP and
# sets X-Forwarded-For / X-Forwarded-Proto. Trust exactly one proxy hop.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    # Lax: the cookie is not sent on cross-site POSTs (first line of CSRF defence).
    SESSION_COOKIE_SAMESITE="Lax",
    # Secure only when served over https, so local http dev still works.
    SESSION_COOKIE_SECURE=WEB_URL.startswith("https://"),
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)

DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID")
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET")
DISCORD_REDIRECT_URI = os.getenv("DISCORD_REDIRECT_URI", "https://shuna-bot.com/callback")
DISCORD_API = "https://discord.com/api/v10"
BOT_TOKEN = os.getenv("DISCORD_TOKEN")

HTTP_TIMEOUT = 10


class _TimeoutRequests:
    """`requests` with a default timeout, so a hung Discord/CoC call can't pin a gunicorn worker."""
    utils = _requests.utils

    def __getattr__(self, method):
        fn = getattr(_requests, method)

        def call(*args, **kwargs):
            kwargs.setdefault("timeout", HTTP_TIMEOUT)
            return fn(*args, **kwargs)
        return call


requests = _TimeoutRequests()

@app.before_request
def _csrf_origin_check():
    """Reject state-changing requests that did not come from our own pages.

    Browsers always send Origin on cross-origin POSTs (form or fetch) and an attacker page cannot
    forge it, so Origin (or Referer as a fallback) must match the host we are served on.
    """
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    source = request.headers.get("Origin") or request.headers.get("Referer")
    if not source or urlparse(source).netloc != request.host:
        abort(403)
    return None


# ── Small in-process rate limiter (per user, per bucket) ───────────────────────
_rate_hits: dict[tuple, list[float]] = {}
_rate_lock = threading.Lock()


def rate_limited(bucket: str, limit: int, window: float) -> bool:
    """True if the current user (or IP when logged out) exceeded `limit` hits per `window` s."""
    who = session.get("user", {}).get("id") or request.remote_addr or "?"
    key = (bucket, who)
    now = time.monotonic()
    with _rate_lock:
        hits = [t for t in _rate_hits.get(key, []) if now - t < window]
        if len(hits) >= limit:
            _rate_hits[key] = hits
            return True
        hits.append(now)
        _rate_hits[key] = hits
        if len(_rate_hits) > 5000:   # drop stale keys now and then
            for k in [k for k, v in _rate_hits.items() if not v or now - v[-1] > 3600]:
                _rate_hits.pop(k, None)
    return False


@app.before_request
def _rate_limit_writes():
    if request.method == "POST" and rate_limited("post", 60, 60):
        abort(429)
    return None


# Per-guild cache of Discord lookups made with the bot token (roles/channels/members):
# every dashboard page used to hit Discord uncached, sharing rate limits with the bot itself.
_GUILD_CACHE_TTL = 120
_guild_api_cache: dict[tuple, tuple[float, list]] = {}
_guild_api_lock = threading.Lock()


def _cached_guild_call(kind: str, guild_id: str, fetch):
    key = (kind, guild_id)
    with _guild_api_lock:
        hit = _guild_api_cache.get(key)
        if hit and time.time() - hit[0] < _GUILD_CACHE_TTL:
            return hit[1]
    value = fetch()
    if value:   # don't cache failures
        with _guild_api_lock:
            _guild_api_cache[key] = (time.time(), value)
    return value

ADMINISTRATOR = 0x8

_bot_guild_cache: tuple[set, float] = (set(), 0.0)

def bot_guild_ids() -> set:
    global _bot_guild_cache
    cached_ids, ts = _bot_guild_cache
    if time.time() - ts < 60 and cached_ids:
        return cached_ids
    r = requests.get(f"{DISCORD_API}/users/@me/guilds", headers={"Authorization": f"Bot {BOT_TOKEN}"})
    if r.ok:
        ids = {g["id"] for g in r.json()}
        _bot_guild_cache = (ids, time.time())
        return ids
    return cached_ids or set()


def guild_members(guild_id: str) -> list:
    def fetch():
        r = requests.get(f"{DISCORD_API}/guilds/{guild_id}/members",
                         params={"limit": 1000},
                         headers={"Authorization": f"Bot {BOT_TOKEN}"})
        if not r.ok:
            return []
        return sorted(
            [{"id": m["user"]["id"],
              "username": m["nick"] or m["user"]["username"],
              "roles": m.get("roles", [])}
             for m in r.json() if not m["user"].get("bot")],
            key=lambda u: u["username"].lower()
        )
    return _cached_guild_call("members", guild_id, fetch)


def guild_text_channels(guild_id: str) -> list:
    def fetch():
        r = requests.get(f"{DISCORD_API}/guilds/{guild_id}/channels",
                         headers={"Authorization": f"Bot {BOT_TOKEN}"})
        if not r.ok:
            return []
        return sorted([c for c in r.json() if c["type"] == 0], key=lambda c: c["position"])
    return _cached_guild_call("channels", guild_id, fetch)


def guild_icon_url(guild: dict) -> str | None:
    if guild.get("icon"):
        return f"https://cdn.discordapp.com/icons/{guild['id']}/{guild['icon']}.png"
    return None


def require_guild(guild_id: str):
    if "user" not in session:
        return None, redirect(url_for("index"))

    # Check session cache (valid for 5 minutes per guild)
    cache_key = f"guild_cache_{guild_id}"
    cached = session.get(cache_key)
    if cached and time.time() - cached["ts"] < 300:
        return cached["guild"], None

    bot_ids = bot_guild_ids()
    if guild_id not in bot_ids:
        return None, abort(403)
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    resp = requests.get(f"{DISCORD_API}/users/@me/guilds", headers=headers)
    if resp.status_code == 401:
        session.clear()
        return None, redirect(url_for("index"))
    if not resp.ok:
        # Use cached guild if available, otherwise fail
        if cached:
            return cached["guild"], None
        return None, abort(503)
    user_guilds = resp.json()
    if not isinstance(user_guilds, list):
        if cached:
            return cached["guild"], None
        return None, abort(503)
    match = next((g for g in user_guilds if g["id"] == guild_id and (int(g["permissions"]) & ADMINISTRATOR)), None)
    if not match:
        return None, abort(403)
    # Keep only what templates use: the session lives in a cookie (4 KB limit).
    guild = {"id": match["id"], "name": match["name"], "icon": match.get("icon"),
             "icon_url": guild_icon_url(match)}
    for k in [k for k in session if k.startswith("guild_cache_") and k != cache_key]:
        session.pop(k, None)
    session[cache_key] = {"guild": guild, "ts": time.time()}
    session.modified = True
    return guild, None


from web_admin import admin_bp  # noqa: E402  (registered after `app` is configured)
import web_admin_servers  # noqa: E402,F401  (adds the /admin/servers routes to admin_bp)
import web_admin_commands  # noqa: E402,F401  (adds /admin/commands: slash command usage stats)

def reset_bot_guild_cache():
    global _bot_guild_cache
    _bot_guild_cache = (set(), 0.0)


app.config["BOT_GUILD_IDS"] = bot_guild_ids
app.config["BOT_GUILD_IDS_RESET"] = reset_bot_guild_cache
app.config["GUILD_MEMBERS"] = guild_members
app.register_blueprint(admin_bp)


@app.route("/")
def index():
    if "user" in session:
        return redirect(url_for("guilds"))
    return render_template("login.html")


@app.route("/terms-of-service/")
def tos():
    return render_template("tos.html")


@app.route("/privacy-policy/")
def privacy_policy():
    return render_template("privacy_policy.html")


@app.route("/login")
def login():
    if rate_limited("login", 10, 60):
        abort(429)
    state = secrets.token_hex(16)
    session["oauth_state"] = state
    params = urlencode({
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": "identify guilds",
        "state": state,
    })
    return redirect(f"https://discord.com/oauth2/authorize?{params}")


@app.route("/callback")
def callback():
    if rate_limited("login", 10, 60):
        abort(429)
    if request.args.get("error"):
        return redirect(url_for("index"))
    expected = session.pop("oauth_state", None)
    if not expected or not secrets.compare_digest(request.args.get("state", ""), expected):
        abort(403)
    token_resp = requests.post(f"{DISCORD_API}/oauth2/token", data={
        "client_id": DISCORD_CLIENT_ID,
        "client_secret": DISCORD_CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": request.args.get("code", ""),
        "redirect_uri": DISCORD_REDIRECT_URI,
    })
    access_token = token_resp.json().get("access_token") if token_resp.ok else None
    if not access_token:
        return redirect(url_for("index"))
    headers = {"Authorization": f"Bearer {access_token}"}
    user_resp = requests.get(f"{DISCORD_API}/users/@me", headers=headers)
    if not user_resp.ok:
        return redirect(url_for("index"))
    user = user_resp.json()
    session.clear()   # no state from before the login survives (session fixation)
    session.permanent = True
    session["user"] = {"id": user["id"], "username": user["username"], "avatar": user.get("avatar")}
    session["access_token"] = access_token
    return redirect(url_for("guilds"))


@app.route("/guilds")
def guilds():
    if "user" not in session:
        return redirect(url_for("index"))
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    resp = requests.get(f"{DISCORD_API}/users/@me/guilds", headers=headers)
    if resp.status_code == 401:
        session.clear()
        return redirect(url_for("index"))
    user_guilds = resp.json() if resp.ok else None
    if not isinstance(user_guilds, list):
        flash("Discord is rate-limiting us right now. Try again in a moment.", "danger")
        user_guilds = []
    bot_ids = bot_guild_ids()
    manageable = [g for g in user_guilds if (int(g["permissions"]) & ADMINISTRATOR) and g["id"] in bot_ids]
    for g in manageable:
        g["icon_url"] = guild_icon_url(g)
    return render_template("guilds.html", user=session["user"], guilds=manageable)


@app.route("/dashboard/<guild_id>")
def dashboard(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    return render_template("dashboard.html", user=session["user"], guild=guild)


@app.route("/dashboard/<guild_id>/settings", methods=["GET", "POST"])
def settings(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err

    channels = guild_text_channels(guild_id)

    db = DBSession()
    config = db.query(GuildConfig).filter_by(guild_id=guild_id).first()

    if request.method == "POST":
        if not config:
            config = GuildConfig(guild_id=guild_id)
            db.add(config)
        channel_id = request.form.get("log_channel_id") or None
        # Only IDs that belong to this guild: the bot would otherwise act on another server's objects.
        if channel_id and channel_id not in {c["id"] for c in channels}:
            db.close()
            flash("That channel is not in this server.", "danger")
            return redirect(url_for("settings", guild_id=guild_id))
        config.log_channel_id = channel_id
        db.commit()
        db.close()
        flash("Settings saved!", "success")
        return redirect(url_for("settings", guild_id=guild_id))

    db.close()
    return render_template("settings.html", user=session["user"], guild=guild,
                           config=config, channels=channels)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
