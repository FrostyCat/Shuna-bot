import asyncio
import os
import re
import time
import secrets
import threading
from datetime import datetime, timedelta, UTC
from urllib.parse import urlencode, urlparse

import requests as _requests
from dotenv import load_dotenv
from flask import Flask, abort, flash, jsonify, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

from sqlalchemy import and_, or_, func
from db import Session as DBSession
from models import GuildConfig, GuildClan, Player, Attack, WarAttack, Clan, DiscordUser, ClanMember, CwlSignup, CwlSignupPanel, CwlRosterSlot, CwlParticipantClan
from backfill_cwl import backfill_clan, past_seasons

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

PLAYER_TAG_RE = re.compile(r"^#[0289PYLQGRJCUV]{3,12}$")
SNOWFLAKE_RE = re.compile(r"^\d{15,21}$")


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

COC_API_KEY = os.getenv("COC_API_KEY")

LEAGUE_ORDER = {
    "Bronze League III": 1,  "Bronze League II": 2,  "Bronze League I": 3,
    "Silver League III": 4,  "Silver League II": 5,  "Silver League I": 6,
    "Gold League III": 7,    "Gold League II": 8,    "Gold League I": 9,
    "Crystal League III": 10, "Crystal League II": 11, "Crystal League I": 12,
    "Master League III": 13, "Master League II": 14, "Master League I": 15,
    "Champion League III": 16, "Champion League II": 17, "Champion League I": 18,
    "Titan League III": 19,  "Titan League II": 20,  "Titan League I": 21,
    "Legend League": 22,
}
COC_BASE_URL = "https://api.clashofclans.com/v1"


def coc_get(path: str):
    r = requests.get(f"{COC_BASE_URL}{path}",
                     headers={"Authorization": f"Bearer {COC_API_KEY}"})
    return r.json() if r.ok else None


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


def guild_roles(guild_id: str) -> list:
    def fetch():
        r = requests.get(f"{DISCORD_API}/guilds/{guild_id}/roles",
                         headers={"Authorization": f"Bot {BOT_TOKEN}"})
        if not r.ok:
            return []
        return sorted([ro for ro in r.json() if ro["name"] != "@everyone"],
                      key=lambda ro: -ro["position"])
    return _cached_guild_call("roles", guild_id, fetch)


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

    roles = guild_roles(guild_id)
    channels = guild_text_channels(guild_id)

    db = DBSession()
    config = db.query(GuildConfig).filter_by(guild_id=guild_id).first()

    if request.method == "POST":
        if not config:
            config = GuildConfig(guild_id=guild_id)
            db.add(config)
        role_id = request.form.get("clan_member_role_id") or None
        channel_id = request.form.get("log_channel_id") or None
        # Only IDs that belong to this guild: the bot would otherwise act on another server's objects.
        if (role_id and role_id not in {r["id"] for r in roles}) or \
           (channel_id and channel_id not in {c["id"] for c in channels}):
            db.close()
            flash("That role or channel is not in this server.", "danger")
            return redirect(url_for("settings", guild_id=guild_id))
        config.clan_member_role_id = role_id
        config.log_channel_id = channel_id
        db.commit()
        db.close()
        flash("Settings saved!", "success")
        return redirect(url_for("settings", guild_id=guild_id))

    db.close()
    return render_template("settings.html", user=session["user"], guild=guild,
                           config=config, roles=roles, channels=channels)


@app.route("/dashboard/<guild_id>/coc")
def coc_manager(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    db = DBSession()
    clans = db.query(GuildClan).filter_by(guild_id=guild_id).all()
    config = db.query(GuildConfig).filter_by(guild_id=guild_id).first()
    clan_member_role_id = config.clan_member_role_id if config else None
    db.close()
    roles = guild_roles(guild_id)
    return render_template("coc.html", user=session["user"], guild=guild, clans=clans,
                           clan_member_role_id=clan_member_role_id, roles=roles)


@app.route("/dashboard/<guild_id>/coc/set-role", methods=["POST"])
def coc_set_role(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    role_id = request.form.get("role_id") or None
    if role_id and role_id not in {r["id"] for r in guild_roles(guild_id)}:
        flash("That role is not in this server.", "danger")
        return redirect(url_for("coc_manager", guild_id=guild_id))
    db = DBSession()
    config = db.query(GuildConfig).filter_by(guild_id=guild_id).first()
    if not config:
        config = GuildConfig(guild_id=guild_id)
        db.add(config)
    config.clan_member_role_id = role_id
    db.commit()
    db.close()
    flash("Clan member role saved!", "success")
    return redirect(url_for("coc_manager", guild_id=guild_id))


@app.route("/dashboard/<guild_id>/coc/role")
def coc_role_stats(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err

    role_id = request.args.get("role_id", "").strip()
    roles = guild_roles(guild_id)
    role = next((r for r in roles if r["id"] == role_id), None)
    if not role_id or not role:
        return redirect(url_for("coc_manager", guild_id=guild_id))

    all_members = guild_members(guild_id)
    role_members = [m for m in all_members if role_id in m["roles"]]

    now = datetime.now(UTC)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    three_months_ago = now - timedelta(days=90)

    db = DBSession()
    stats = []

    for member in role_members:
        discord_id = member["id"]
        discord_username = member["username"]

        db_user = db.query(DiscordUser).filter_by(discord_id=discord_id).first()
        players = db_user.players if db_user else []

        if not players:
            stats.append({
                "discord_id": discord_id,
                "discord_username": discord_username,
                "tag": None,
                "name": None,
                "in_db": False,
                "war_month": 0, "cwl_month": 0,
                "war_3mo": 0,   "cwl_3mo": 0,
                "cwl_league": None, "legend_month": 0,
                "war_month_3star": 0, "war_clean_total": 0,
                "legend_month_3star": 0, "war_loot": 0,
            })
        else:
            for player in players:
                war_month = db.query(WarAttack).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == "war",
                    WarAttack.created_at >= month_start,
                ).count()
                cwl_month = db.query(WarAttack).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == "cwl",
                    WarAttack.created_at >= month_start,
                ).count()
                war_3mo = db.query(WarAttack).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == "war",
                    WarAttack.created_at >= three_months_ago,
                ).count()
                cwl_3mo = db.query(WarAttack).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == "cwl",
                    WarAttack.created_at >= three_months_ago,
                ).count()
                legend_cutoff = (
                    max(month_start, player.tracked_since + timedelta(days=1))
                    if player.tracked_since else month_start
                )
                legend_month = db.query(Attack).filter(
                    Attack.player_id == player.id,
                    Attack.is_attack == True,
                    Attack.created_at >= legend_cutoff,
                ).count()
                war_month_3star = db.query(WarAttack).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == "war",
                    WarAttack.stars == 3,
                    WarAttack.created_at >= month_start,
                ).count()
                war_clean_total = db.query(WarAttack).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == "war",
                    WarAttack.created_at >= month_start,
                    WarAttack.stars == 3,
                ).count()
                legend_month_3star = db.query(Attack).filter(
                    Attack.player_id == player.id,
                    Attack.is_attack == True,
                    Attack.stars == 3,
                    Attack.created_at >= legend_cutoff,
                ).count()
                war_loot = db.query(WarAttack).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == "war",
                    WarAttack.stars == 1,
                    WarAttack.destruction < 50,
                    WarAttack.created_at >= month_start,
                ).count()
                cwl_league = (
                    db.query(WarAttack.league)
                    .filter(
                        WarAttack.attacker_tag == player.tag,
                        WarAttack.war_type == "cwl",
                        WarAttack.league.isnot(None),
                    )
                    .order_by(WarAttack.created_at.desc())
                    .limit(1)
                    .scalar()
                )
                stats.append({
                    "discord_id": discord_id,
                    "discord_username": discord_username,
                    "tag": player.tag,
                    "name": player.name,
                    "in_db": True,
                    "war_month": war_month, "cwl_month": cwl_month,
                    "war_3mo": war_3mo,     "cwl_3mo": cwl_3mo,
                    "cwl_league": cwl_league, "legend_month": legend_month,
                    "war_month_3star": war_month_3star,
                    "war_clean_total": war_clean_total,
                    "legend_month_3star": legend_month_3star,
                    "war_loot": war_loot,
                })

    db.close()
    return render_template("coc_role.html", user=session["user"], guild=guild,
                           role=role, stats=stats, roles=roles)


@app.route("/dashboard/<guild_id>/coc/members")
def coc_members(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err

    db = DBSession()
    config = db.query(GuildConfig).filter_by(guild_id=guild_id).first()
    role_id = config.clan_member_role_id if config else None
    if not role_id:
        db.close()
        flash("Set the clan member role in Settings first.", "danger")
        return redirect(url_for("coc_manager", guild_id=guild_id))

    guild_clans = db.query(GuildClan).filter_by(guild_id=guild_id).order_by(GuildClan.sort_order).all()
    guild_clan_ids = [gc.id for gc in guild_clans]

    assignments = {}
    if guild_clan_ids:
        for cm in db.query(ClanMember).filter(ClanMember.guild_clan_id.in_(guild_clan_ids)).all():
            assignments[cm.player_tag] = cm.guild_clan_id

    all_guild_members = guild_members(guild_id)
    role_members = [m for m in all_guild_members if role_id in m.get("roles", [])]

    month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    three_months_ago = month_start - timedelta(days=90)

    rows = []
    no_account_rows = []

    for member in role_members:
        disc_id = member["id"]
        discord_username = member["username"]

        db_user = db.query(DiscordUser).filter_by(discord_id=disc_id).first()
        players = db_user.players if db_user else []

        if not players:
            no_account_rows.append({
                "discord_id": disc_id,
                "discord_username": discord_username,
                "linked": False,
            })
            continue

        for player in players:
            tag = player.tag

            def _wc(since, *extra, _tag=tag):
                return db.query(WarAttack).filter(
                    WarAttack.attacker_tag == _tag,
                    WarAttack.war_type == "war",
                    WarAttack.created_at >= since,
                    *extra,
                ).count()

            total_mo  = _wc(month_start)
            loot_mo   = _wc(month_start, WarAttack.stars == 1, WarAttack.destruction < 50)
            clean_mo  = _wc(month_start, WarAttack.stars == 3)
            total_3mo = _wc(three_months_ago)
            loot_3mo  = _wc(three_months_ago, WarAttack.stars == 1, WarAttack.destruction < 50)
            clean_3mo = _wc(three_months_ago, WarAttack.stars == 3)

            eff_mo   = total_mo  - loot_mo
            eff_3mo  = total_3mo - loot_3mo
            rate_mo  = round(clean_mo  / eff_mo  * 100) if eff_mo  > 0 else None
            rate_3mo = round(clean_3mo / eff_3mo * 100) if eff_3mo > 0 else None

            eff_prev   = eff_3mo - eff_mo
            clean_prev = clean_3mo - clean_mo
            rate_prev  = round(clean_prev / eff_prev * 100) if eff_prev > 0 else None
            trend = (rate_mo - rate_prev) if (rate_mo is not None and rate_prev is not None) else None

            rows.append({
                "tag": tag, "name": player.name,
                "th": player.th_level or 0,
                "discord_id": disc_id, "discord_username": discord_username,
                "assigned_gc_id": assignments.get(tag),
                "total_mo": total_mo, "loot_mo": loot_mo,
                "rate_mo": rate_mo, "eff_mo": eff_mo,
                "rate_3mo": rate_3mo, "eff_3mo": eff_3mo, "total_3mo": total_3mo,
                "trend": trend,
                "linked": True,
            })

    # Sort linked rows: hit rate desc (None last), then TH desc
    rows.sort(key=lambda x: (
        x["rate_mo"] is None,
        -(x["rate_mo"] or 0),
        -(x["th"] or 0),
    ))

    db.close()
    return render_template("coc_members.html", user=session["user"], guild=guild,
                           rows=rows, no_account_rows=no_account_rows,
                           guild_clans=guild_clans,
                           month_label=month_start.strftime("%B %Y"))


@app.route("/dashboard/<guild_id>/coc/members/assign", methods=["POST"])
def coc_members_assign(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return jsonify({"error": "unauthorized"}), 403
    data = request.get_json(silent=True, force=True) or {}
    player_tag = data.get("player_tag", "").strip()
    gc_id_raw  = data.get("gc_id")

    if not PLAYER_TAG_RE.match(player_tag):
        return jsonify({"error": "invalid player_tag"}), 400

    db = DBSession()
    guild_clan_ids = [
        gc.id for gc in db.query(GuildClan).filter_by(guild_id=guild_id).all()
    ]
    # Remove from all clans in this guild
    db.query(ClanMember).filter(
        ClanMember.player_tag == player_tag,
        ClanMember.guild_clan_id.in_(guild_clan_ids),
    ).delete(synchronize_session=False)

    if gc_id_raw:
        try:
            gc_id = int(gc_id_raw)
        except (TypeError, ValueError):
            gc_id = None
        if gc_id in guild_clan_ids:
            # The members page only lists accounts linked to members of this server; anything
            # else would let a server put strangers in its roster (and then re-link them).
            if not _linked_to_guild_member(db, guild_id, player_tag):
                db.rollback()
                db.close()
                return jsonify({"error": "player is not linked to a member of this server"}), 403
            if not db.query(Player).filter_by(tag=player_tag).first():
                db.add(Player(tag=player_tag, name=player_tag))
            db.add(ClanMember(guild_clan_id=gc_id, player_tag=player_tag))

    db.commit()
    db.close()
    return jsonify({"ok": True})


@app.route("/dashboard/<guild_id>/coc/family")
def coc_cwl_hub(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    db = DBSession()
    config = db.query(GuildConfig).filter_by(guild_id=guild_id).first()
    role_id = config.clan_member_role_id if config else None
    season = f"{datetime.now(UTC).year}-{datetime.now(UTC).month:02d}"
    from sqlalchemy import distinct as sa_distinct
    signup_count = db.query(func.count(sa_distinct(CwlSignup.player_tag))).filter(
        CwlSignup.guild_id == guild_id, CwlSignup.season == season
    ).scalar() or 0
    panel = db.query(CwlSignupPanel).filter_by(guild_id=guild_id, season=season).order_by(CwlSignupPanel.id.desc()).first()
    db.close()
    return render_template("coc_cwl_hub.html", user=session["user"], guild=guild,
                           clan_member_role_id=role_id, signup_count=signup_count,
                           has_panel=panel is not None,
                           season_label=datetime.now(UTC).strftime("%B %Y"))


@app.route("/dashboard/<guild_id>/coc/family/stats")
def coc_family_stats(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err

    db = DBSession()
    config = db.query(GuildConfig).filter_by(guild_id=guild_id).first()
    role_id = config.clan_member_role_id if config else None
    if not role_id:
        db.close()
        return redirect(url_for("coc_manager", guild_id=guild_id))

    roles = guild_roles(guild_id)
    role = next((r for r in roles if r["id"] == role_id), None)

    all_members = guild_members(guild_id)
    role_members = [m for m in all_members if role_id in m["roles"]]

    now = datetime.now(UTC)

    # Last 3 calendar months including current
    cwl_months = []
    for i in range(3):
        m = now.month - i
        y = now.year
        while m <= 0:
            m += 12
            y -= 1
        cwl_months.append((y, m))

    month_labels = [datetime(y, m, 1).strftime("%b %Y") for y, m in cwl_months]
    oldest = datetime(cwl_months[-1][0], cwl_months[-1][1], 1, tzinfo=UTC)
    current_month_start = datetime(cwl_months[0][0], cwl_months[0][1], 1, tzinfo=UTC)

    yr_expr = func.extract('year', WarAttack.created_at)
    mo_expr = func.extract('month', WarAttack.created_at)

    season = f"{now.year}-{now.month:02d}"
    roster_slots = db.query(CwlRosterSlot, GuildClan).join(
        GuildClan, CwlRosterSlot.gc_id == GuildClan.id
    ).filter(CwlRosterSlot.guild_id == guild_id, CwlRosterSlot.season == season).all()
    roster_map = {slot.player_tag: gc.clan_name or gc.clan_tag for slot, gc in roster_slots}

    signups_q = db.query(CwlSignup, CwlSignupPanel).join(
        CwlSignupPanel, CwlSignup.panel_id == CwlSignupPanel.id
    ).filter(CwlSignup.guild_id == guild_id, CwlSignup.season == season).all()
    signup_panel_map = {s.player_tag: (p.embed_title or "CWL Sign Up") for s, p in signups_q}

    stats = []
    for member in role_members:
        discord_id = member["id"]
        discord_username = member["username"]

        db_user = db.query(DiscordUser).filter_by(discord_id=discord_id).first()
        players = db_user.players if db_user else []

        if not players:
            stats.append({
                "discord_id": discord_id,
                "discord_username": discord_username,
                "tag": None, "name": None, "in_db": False,
                "cwl_league": None, "cwl_roster": None, "cwl_signup_via": None,
                "legend_total": 0, "legend_3star": 0,
                "months": [{"stars_3": 0, "stars_2": 0, "stars_1": 0, "stars_0": 0,
                            "total": 0, "league": None, "war_3star": 0, "war_clean": 0}
                           for _ in cwl_months],
            })
        else:
            for player in players:
                cwl_rows = db.query(
                    yr_expr.label('yr'),
                    mo_expr.label('mo'),
                    WarAttack.stars,
                    func.count().label('cnt'),
                ).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == 'cwl',
                    WarAttack.created_at >= oldest,
                ).group_by(yr_expr, mo_expr, WarAttack.stars).all()

                league_rows = db.query(
                    yr_expr.label('yr'),
                    mo_expr.label('mo'),
                    func.max(WarAttack.league).label('league'),
                ).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == 'cwl',
                    WarAttack.created_at >= oldest,
                    WarAttack.league.isnot(None),
                ).group_by(yr_expr, mo_expr).all()

                war_3star_rows = db.query(
                    yr_expr.label('yr'),
                    mo_expr.label('mo'),
                    func.count().label('cnt'),
                ).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == 'war',
                    WarAttack.stars == 3,
                    WarAttack.created_at >= oldest,
                ).group_by(yr_expr, mo_expr).all()

                war_total_rows = db.query(
                    yr_expr.label('yr'),
                    mo_expr.label('mo'),
                    func.count().label('cnt'),
                ).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == 'war',
                    WarAttack.created_at >= oldest,
                ).group_by(yr_expr, mo_expr).all()

                war_loot_rows = db.query(
                    yr_expr.label('yr'),
                    mo_expr.label('mo'),
                    func.count().label('cnt'),
                ).filter(
                    WarAttack.attacker_tag == player.tag,
                    WarAttack.war_type == 'war',
                    WarAttack.created_at >= oldest,
                    WarAttack.stars == 1,
                    WarAttack.destruction < 50,
                ).group_by(yr_expr, mo_expr).all()

                legend_cutoff = (
                    max(current_month_start, player.tracked_since + timedelta(days=1))
                    if player.tracked_since else current_month_start
                )
                legend_total = db.query(Attack).filter(
                    Attack.player_id == player.id,
                    Attack.is_attack == True,
                    Attack.created_at >= legend_cutoff,
                ).count()
                legend_3star = db.query(Attack).filter(
                    Attack.player_id == player.id,
                    Attack.is_attack == True,
                    Attack.stars == 3,
                    Attack.created_at >= legend_cutoff,
                ).count()

                month_map = {}
                for row in cwl_rows:
                    key = (int(row.yr), int(row.mo))
                    month_map.setdefault(key, {0: 0, 1: 0, 2: 0, 3: 0})[row.stars] = row.cnt

                league_by_month = {(int(r.yr), int(r.mo)): r.league for r in league_rows}
                war_3star_map = {(int(r.yr), int(r.mo)): r.cnt for r in war_3star_rows}
                war_total_map  = {(int(r.yr), int(r.mo)): r.cnt for r in war_total_rows}
                war_loot_map   = {(int(r.yr), int(r.mo)): r.cnt for r in war_loot_rows}

                months = []
                for y, m in cwl_months:
                    d = month_map.get((y, m), {})
                    wt = war_total_map.get((y, m), 0)
                    wl = war_loot_map.get((y, m), 0)
                    w3 = war_3star_map.get((y, m), 0)
                    eff = wt - wl
                    months.append({
                        "stars_3": d.get(3, 0),
                        "stars_2": d.get(2, 0),
                        "stars_1": d.get(1, 0),
                        "stars_0": d.get(0, 0),
                        "total": sum(d.values()),
                        "league": league_by_month.get((y, m)),
                        "war_3star": w3,
                        "war_eff": eff,
                    })

                cwl_league = (
                    db.query(WarAttack.league)
                    .filter(
                        WarAttack.attacker_tag == player.tag,
                        WarAttack.war_type == "cwl",
                        WarAttack.league.isnot(None),
                    )
                    .order_by(WarAttack.created_at.desc())
                    .limit(1)
                    .scalar()
                )
                stats.append({
                    "discord_id": discord_id,
                    "discord_username": discord_username,
                    "tag": player.tag,
                    "name": player.name,
                    "in_db": True,
                    "cwl_league": cwl_league,
                    "cwl_roster": roster_map.get(player.tag),
                    "cwl_signup_via": signup_panel_map.get(player.tag),
                    "legend_total": legend_total,
                    "legend_3star": legend_3star,
                    "months": months,
                })

    db.close()

    leagues = {}
    for s in stats:
        key = s["cwl_league"] or "Unknown"
        leagues.setdefault(key, []).append(s)

    sorted_leagues = sorted(
        leagues.items(),
        key=lambda x: -LEAGUE_ORDER.get(x[0], 0)
    )

    return render_template("coc_family.html", user=session["user"], guild=guild,
                           role=role, leagues=sorted_leagues, month_labels=month_labels)


# ── CWL Sign Up ────────────────────────────────────────────────────────────────

_CWL_BUTTON_INSTRUCTIONS = (
    "Click **✅ Sign Up** to register for this month's CWL.\n"
    "Click **❌ Remove** to withdraw your signup.\n\n"
    "If you have multiple accounts linked, you'll be asked to choose one."
)
# Note: this must match _BUTTON_INSTRUCTIONS in cogs/cwl_signup.py


@app.route("/dashboard/<guild_id>/coc/family/signup")
def coc_cwl_signup(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err

    now = datetime.now(UTC)
    season = f"{now.year}-{now.month:02d}"
    season_label = now.strftime("%B %Y")

    db = DBSession()
    panels_raw = db.query(CwlSignupPanel).filter_by(guild_id=guild_id, season=season).order_by(CwlSignupPanel.id).all()

    channels_list = guild_text_channels(guild_id)
    channels_map = {c["id"]: c["name"] for c in channels_list}

    panel_ids = [p.id for p in panels_raw]
    signups_raw = db.query(CwlSignup).filter(CwlSignup.panel_id.in_(panel_ids)).all() if panel_ids else []

    members_map = {m["id"]: m["username"] for m in guild_members(guild_id)}
    player_tags = [s.player_tag for s in signups_raw]
    players_map = {p.tag: p for p in db.query(Player).filter(Player.tag.in_(player_tags)).all()} if player_tags else {}

    signups_by_panel = {p_id: [] for p_id in panel_ids}
    for s in signups_raw:
        pl = players_map.get(s.player_tag)
        signups_by_panel[s.panel_id].append({
            "id": s.id,
            "discord_username": members_map.get(s.discord_id, s.discord_id),
            "player_name": pl.name if pl else s.player_tag,
            "player_tag": s.player_tag,
            "th": pl.th_level if pl else None,
            "signed_up_at": s.signed_up_at,
        })

    panels = [
        {
            "id": p.id,
            "channel_name": channels_map.get(p.channel_id, p.channel_id),
            "channel_id": p.channel_id,
            "message_id": p.message_id,
            "embed_title": p.embed_title or f"CWL Roster Sign Up — {season_label}",
            "signup_count": len(signups_by_panel.get(p.id, [])),
            "is_open": p.is_open,
        }
        for p in panels_raw
    ]

    db.close()

    return render_template("coc_cwl_signup.html", user=session["user"], guild=guild,
                           season=season, season_label=season_label,
                           signups_by_panel=signups_by_panel, panels=panels,
                           channels=channels_list,
                           can_add=len(panels) < 5,
                           button_instructions=_CWL_BUTTON_INSTRUCTIONS)


@app.route("/dashboard/<guild_id>/coc/family/signup/send", methods=["POST"])
def coc_cwl_signup_send(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err

    channel_id = request.form.get("channel_id")
    if not channel_id:
        flash("Select a channel.", "danger")
        return redirect(url_for("coc_cwl_signup", guild_id=guild_id))
    # The bot posts there with its own token: the channel must belong to this guild.
    if channel_id not in {c["id"] for c in guild_text_channels(guild_id)}:
        flash("That channel is not in this server.", "danger")
        return redirect(url_for("coc_cwl_signup", guild_id=guild_id))

    now = datetime.now(UTC)
    season = f"{now.year}-{now.month:02d}"
    season_label = now.strftime("%B %Y")

    db = DBSession()
    panel_count = db.query(CwlSignupPanel).filter_by(guild_id=guild_id, season=season).count()
    if panel_count >= 5:
        db.close()
        flash("Maximum 5 sign-up posts per season.", "danger")
        return redirect(url_for("coc_cwl_signup", guild_id=guild_id))

    # Discord limits: title 256, description 4096 (instructions are appended to the description).
    embed_title = (request.form.get("embed_title") or f"CWL Roster Sign Up — {season_label}").strip()[:240]
    embed_description = (request.form.get("embed_description") or "").strip()[:3000]

    # Insert panel first to get its ID for use in Discord custom_ids
    panel = CwlSignupPanel(
        guild_id=guild_id, season=season,
        message_id=f"pending_{secrets.token_hex(8)}",
        channel_id=channel_id,
        embed_title=embed_title, embed_description=embed_description,
    )
    db.add(panel)
    db.flush()
    panel_id = panel.id

    full_description = (embed_description + "\n\n" if embed_description else "") + _CWL_BUTTON_INSTRUCTIONS

    embed = {
        "title": f"🏆 {embed_title}",
        "description": full_description,
        "color": 0xf472b6,
        "footer": {"text": "Signed up: 0"},
    }
    components = [{
        "type": 1,
        "components": [
            {
                "type": 2, "style": 3, "label": "Sign Up",
                "emoji": {"name": "✅"},
                "custom_id": f"cwl:signup:{guild_id}:{panel_id}",
            },
            {
                "type": 2, "style": 4, "label": "Remove",
                "emoji": {"name": "❌"},
                "custom_id": f"cwl:remove:{guild_id}:{panel_id}",
            },
        ],
    }]

    r = requests.post(
        f"{DISCORD_API}/channels/{channel_id}/messages",
        headers={"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"},
        json={"embeds": [embed], "components": components},
    )
    if not r.ok:
        db.delete(panel)
        db.commit()
        db.close()
        flash("Failed to send embed to Discord.", "danger")
        return redirect(url_for("coc_cwl_signup", guild_id=guild_id))

    panel.message_id = r.json()["id"]
    db.commit()
    db.close()

    flash("Sign-up post sent!", "success")
    return redirect(url_for("coc_cwl_signup", guild_id=guild_id))


@app.route("/dashboard/<guild_id>/coc/family/signup/panel/delete", methods=["POST"])
def coc_cwl_signup_panel_delete(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    data = request.get_json()
    panel_id = data.get("panel_id")
    db = DBSession()
    panel = db.query(CwlSignupPanel).filter_by(id=panel_id, guild_id=guild_id).first()
    if panel:
        # Find players signed up via this panel that have no other signup this season
        panel_tags = [s.player_tag for s in db.query(CwlSignup).filter_by(panel_id=panel_id).all()]
        orphaned = []
        for tag in panel_tags:
            other = db.query(CwlSignup).filter(
                CwlSignup.guild_id == guild_id,
                CwlSignup.season == panel.season,
                CwlSignup.player_tag == tag,
                CwlSignup.panel_id != panel_id,
            ).first()
            if not other:
                orphaned.append(tag)
        if orphaned:
            db.query(CwlRosterSlot).filter(
                CwlRosterSlot.guild_id == guild_id,
                CwlRosterSlot.season == panel.season,
                CwlRosterSlot.player_tag.in_(orphaned),
            ).delete(synchronize_session=False)
        requests.delete(
            f"{DISCORD_API}/channels/{panel.channel_id}/messages/{panel.message_id}",
            headers={"Authorization": f"Bot {BOT_TOKEN}"},
        )
        db.delete(panel)
        db.commit()
    db.close()
    return jsonify(ok=True)


@app.route("/dashboard/<guild_id>/coc/family/signup/panel/toggle", methods=["POST"])
def coc_cwl_signup_panel_toggle(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    data = request.get_json()
    panel_id = data.get("panel_id")
    db = DBSession()
    panel = db.query(CwlSignupPanel).filter_by(id=panel_id, guild_id=guild_id).first()
    if not panel:
        db.close()
        return jsonify(ok=False), 404
    panel.is_open = not panel.is_open
    db.commit()
    if panel.is_open:
        components = [{
            "type": 1,
            "components": [
                {"type": 2, "style": 3, "label": "Sign Up", "emoji": {"name": "✅"},
                 "custom_id": f"cwl:signup:{guild_id}:{panel_id}"},
                {"type": 2, "style": 4, "label": "Remove", "emoji": {"name": "❌"},
                 "custom_id": f"cwl:remove:{guild_id}:{panel_id}"},
            ],
        }]
    else:
        components = []
    requests.patch(
        f"{DISCORD_API}/channels/{panel.channel_id}/messages/{panel.message_id}",
        headers={"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"},
        json={"components": components},
    )
    db.close()
    return jsonify(ok=True, is_open=panel.is_open)


@app.route("/dashboard/<guild_id>/coc/family/signup/remove", methods=["POST"])
def coc_cwl_signup_remove(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    data = request.get_json()
    signup_id = data.get("signup_id")
    db = DBSession()
    row = db.query(CwlSignup).filter_by(id=signup_id, guild_id=guild_id).first()
    if row:
        db.delete(row)
        db.commit()
    db.close()
    return jsonify(ok=True)


# ── CWL Roster Maker ───────────────────────────────────────────────────────────

@app.route("/dashboard/<guild_id>/coc/family/roster")
def coc_cwl_roster(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err

    now = datetime.now(UTC)
    season = f"{now.year}-{now.month:02d}"
    season_label = now.strftime("%B %Y")
    month_start = datetime(now.year, now.month, 1, tzinfo=UTC)

    db = DBSession()
    # All signups deduped by player_tag (first signup per tag)
    all_signups = db.query(CwlSignup).filter_by(guild_id=guild_id, season=season).all()
    seen_tags: dict = {}
    for s in all_signups:
        if s.player_tag not in seen_tags:
            seen_tags[s.player_tag] = s
    signups_raw = list(seen_tags.values())

    roster_map = {
        r.player_tag: r.gc_id
        for r in db.query(CwlRosterSlot).filter_by(guild_id=guild_id, season=season).all()
    }
    all_clans = db.query(GuildClan).filter_by(guild_id=guild_id).order_by(GuildClan.sort_order).all()
    active_clan_ids = {
        r.gc_id for r in db.query(CwlParticipantClan).filter_by(guild_id=guild_id, season=season).all()
    }
    panels_map = {
        p.id: (p.embed_title or "CWL Sign Up")
        for p in db.query(CwlSignupPanel).filter_by(guild_id=guild_id, season=season).all()
    }
    members_map = {m["id"]: m["username"] for m in guild_members(guild_id)}

    player_tags = [s.player_tag for s in signups_raw]
    players_map = {p.tag: p for p in db.query(Player).filter(Player.tag.in_(player_tags)).all()} if player_tags else {}

    def _war_count(tag, since, *extra):
        return db.query(WarAttack).filter(
            WarAttack.attacker_tag == tag,
            WarAttack.war_type == "war",
            WarAttack.created_at >= since,
            *extra,
        ).count()

    roster = []
    for s in signups_raw:
        p = players_map.get(s.player_tag)
        total_mo = _war_count(s.player_tag, month_start)
        loot_mo = _war_count(s.player_tag, month_start, WarAttack.stars == 1, WarAttack.destruction < 50)
        clean_mo = _war_count(s.player_tag, month_start, WarAttack.stars == 3)
        eff_mo = total_mo - loot_mo
        rate_mo = round(clean_mo / eff_mo * 100) if eff_mo > 0 else None
        roster.append({
            "discord_username": members_map.get(s.discord_id, s.discord_id),
            "player_name": p.name if p else s.player_tag,
            "player_tag": s.player_tag,
            "th": p.th_level if p else None,
            "rate_mo": rate_mo,
            "eff_mo": eff_mo,
            "assigned_gc_id": roster_map.get(s.player_tag),
            "panel_title": panels_map.get(s.panel_id, "—"),
        })

    roster.sort(key=lambda x: (-(x["th"] or 0), -(x["rate_mo"] or -1)))
    db.close()

    # Rendered with |tojson in the template (escapes <, >, & inside the <script>).
    all_clans_json = {str(gc.id): (gc.clan_name or gc.clan_tag) for gc in all_clans}

    return render_template("coc_cwl_roster.html", user=session["user"], guild=guild,
                           season=season, season_label=season_label,
                           roster=roster,
                           all_clans=all_clans,
                           active_clan_ids=active_clan_ids,
                           all_clans_json=all_clans_json)


@app.route("/dashboard/<guild_id>/coc/family/roster/assign", methods=["POST"])
def coc_cwl_roster_assign(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    player_tag = data.get("player_tag")
    try:
        gc_id = int(data["gc_id"]) if data.get("gc_id") else None
    except (TypeError, ValueError):
        return jsonify(ok=False), 400
    now = datetime.now(UTC)
    season = f"{now.year}-{now.month:02d}"

    db = DBSession()
    if gc_id and not db.query(GuildClan).filter_by(id=gc_id, guild_id=guild_id).first():
        db.close()
        return jsonify(ok=False), 404
    existing = db.query(CwlRosterSlot).filter_by(guild_id=guild_id, season=season, player_tag=player_tag).first()
    if gc_id:
        if existing:
            existing.gc_id = int(gc_id)
        else:
            db.add(CwlRosterSlot(guild_id=guild_id, season=season, player_tag=player_tag, gc_id=int(gc_id)))
    else:
        if existing:
            db.delete(existing)
    db.commit()
    db.close()
    return jsonify(ok=True)


@app.route("/dashboard/<guild_id>/coc/family/roster/clan/toggle", methods=["POST"])
def coc_cwl_roster_clan_toggle(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    data = request.get_json()
    gc_id = int(data.get("gc_id"))
    now = datetime.now(UTC)
    season = f"{now.year}-{now.month:02d}"

    db = DBSession()
    gc = db.query(GuildClan).filter_by(id=gc_id, guild_id=guild_id).first()
    if not gc:
        db.close()
        return jsonify(ok=False), 404
    existing = db.query(CwlParticipantClan).filter_by(guild_id=guild_id, season=season, gc_id=gc_id).first()
    if existing:
        db.delete(existing)
        is_active = False
    else:
        db.add(CwlParticipantClan(guild_id=guild_id, season=season, gc_id=gc_id))
        is_active = True
    db.commit()
    active_ids = [r.gc_id for r in db.query(CwlParticipantClan).filter_by(guild_id=guild_id, season=season).all()]
    db.close()
    return jsonify(ok=True, is_active=is_active, active_clan_ids=active_ids)


@app.route("/dashboard/<guild_id>/coc/clans")
def coc_clans(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    db = DBSession()
    clans = db.query(GuildClan).filter_by(guild_id=guild_id).order_by(GuildClan.sort_order).all()
    db.close()
    return render_template("coc_clans.html", user=session["user"], guild=guild, clans=clans)


@app.route("/dashboard/<guild_id>/coc/<int:gc_id>/category", methods=["POST"])
def coc_clan_set_category(guild_id, gc_id):
    guild, err = require_guild(guild_id)
    if err:
        return jsonify({"error": "unauthorized"}), 403
    category = request.get_json(silent=True, force=True) or {}
    cat = category.get("category", "other")
    if cat not in ("war", "other"):
        cat = "other"
    db = DBSession()
    gc = db.query(GuildClan).filter_by(id=gc_id, guild_id=guild_id).first()
    if gc:
        gc.category = cat
        db.commit()
    db.close()
    return jsonify({"ok": True})


@app.route("/dashboard/<guild_id>/coc/reorder", methods=["POST"])
def coc_clans_reorder(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return jsonify({"error": "unauthorized"}), 403
    ids = (request.get_json(silent=True, force=True) or {}).get("ids", [])
    db = DBSession()
    for i, gc_id in enumerate(ids):
        gc = db.query(GuildClan).filter_by(id=int(gc_id), guild_id=guild_id).first()
        if gc:
            gc.sort_order = i
    db.commit()
    db.close()
    return jsonify({"ok": True})


@app.route("/dashboard/<guild_id>/coc/search")
def coc_clan_search(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return {"results": []}
    q = request.args.get("q", "").strip()
    if len(q) < 2 or len(q) > 50 or rate_limited("coc_search", 30, 60):
        return {"results": []}
    data = coc_get(f"/clans?name={requests.utils.quote(q)}&limit=8")
    if not data:
        return {"results": []}
    return {"results": [
        {"tag": c["tag"], "name": c["name"], "members": c.get("members", 0)}
        for c in data.get("items", [])
    ]}


MAX_CLANS_PER_GUILD = 50
_backfill_slots = threading.BoundedSemaphore(2)
_backfill_lock = threading.Lock()
_backfill_running: set[str] = set()


@app.route("/dashboard/<guild_id>/coc/add", methods=["POST"])
def coc_clan_add(guild_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    tag = request.form.get("clan_tag", "").strip().upper().replace("O", "0")
    if not tag.startswith("#"):
        tag = "#" + tag
    if not PLAYER_TAG_RE.match(tag):   # clan tags use the same alphabet
        flash("Invalid clan tag.", "danger")
        return redirect(url_for("coc_clans", guild_id=guild_id))

    data = coc_get(f"/clans/{tag.replace('#', '%23')}")
    if not data or "tag" not in data:
        flash("Clan not found. Check the tag.", "danger")
        return redirect(url_for("coc_clans", guild_id=guild_id))

    clan_name = data.get("name", "")
    db = DBSession()
    if db.query(GuildClan).filter_by(guild_id=guild_id, clan_tag=tag).first():
        flash("This clan is already added.", "danger")
        db.close()
        return redirect(url_for("coc_clans", guild_id=guild_id))
    if db.query(GuildClan).filter_by(guild_id=guild_id).count() >= MAX_CLANS_PER_GUILD:
        flash(f"A server can track at most {MAX_CLANS_PER_GUILD} clans.", "danger")
        db.close()
        return redirect(url_for("coc_clans", guild_id=guild_id))

    db.add(GuildClan(guild_id=guild_id, clan_tag=tag, clan_name=clan_name))
    if not db.query(Clan).filter_by(tag=tag).first():
        db.add(Clan(tag=tag, name=clan_name))
    db.commit()
    db.close()

    def _backfill():
        # At most BACKFILL_CONCURRENCY backfills at once per web worker; the rest wait their turn.
        with _backfill_slots:
            asyncio.run(backfill_clan(tag, past_seasons(3)))

    with _backfill_lock:
        if tag in _backfill_running:
            start = False
        else:
            _backfill_running.add(tag)
            start = True
    if start:
        def _run():
            try:
                _backfill()
            except Exception as e:
                print(f"[web] backfill {tag} failed: {e}")
            finally:
                with _backfill_lock:
                    _backfill_running.discard(tag)
        threading.Thread(target=_run, daemon=True).start()

    flash(f"Clan {clan_name} added! Fetching last 3 months of CWL data in background.", "success")
    return redirect(url_for("coc_clans", guild_id=guild_id))


@app.route("/dashboard/<guild_id>/coc/<int:gc_id>")
def coc_clan(guild_id, gc_id):
    guild, err = require_guild(guild_id)
    if err:
        return err

    db = DBSession()
    gc = db.query(GuildClan).filter_by(id=gc_id, guild_id=guild_id).first()
    if not gc:
        db.close()
        abort(404)

    clan_data = coc_get(f"/clans/{gc.clan_tag.replace('#', '%23')}/members")
    members_api = clan_data.get("items", []) if clan_data else []

    # Ensure every current clan member exists in the players table
    new_players = False
    for m in members_api:
        if not db.query(Player).filter_by(tag=m["tag"]).first():
            db.add(Player(tag=m["tag"], name=m["name"]))
            new_players = True
    if new_players:
        db.commit()

    now = datetime.now(UTC)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    three_months_ago = now - timedelta(days=90)

    stats = []
    for m in members_api:
        member_tag = m.get("tag")
        member_name = m.get("name")

        player = db.query(Player).filter_by(tag=member_tag).first()

        discord_id = None
        war_month = 0
        war_3mo = 0
        legend_month = 0

        war_month = cwl_month = war_3mo = cwl_3mo = legend_month = 0
        cwl_league = None

        if player:
            if player.discord_user:
                discord_id = player.discord_user.discord_id
            war_month = db.query(WarAttack).filter(
                WarAttack.attacker_tag == member_tag,
                WarAttack.war_type == "war",
                WarAttack.created_at >= month_start,
            ).count()
            cwl_month = db.query(WarAttack).filter(
                WarAttack.attacker_tag == member_tag,
                WarAttack.war_type == "cwl",
                WarAttack.created_at >= month_start,
            ).count()
            war_3mo = db.query(WarAttack).filter(
                WarAttack.attacker_tag == member_tag,
                WarAttack.war_type == "war",
                WarAttack.created_at >= three_months_ago,
            ).count()
            cwl_3mo = db.query(WarAttack).filter(
                WarAttack.attacker_tag == member_tag,
                WarAttack.war_type == "cwl",
                WarAttack.created_at >= three_months_ago,
            ).count()
            legend_cutoff = (
                max(month_start, player.tracked_since + timedelta(days=1))
                if player.tracked_since else month_start
            )
            legend_month = db.query(Attack).filter(
                Attack.player_id == player.id,
                Attack.is_attack == True,
                Attack.created_at >= legend_cutoff,
            ).count()
            war_month_3star = db.query(WarAttack).filter(
                WarAttack.attacker_tag == member_tag,
                WarAttack.war_type == "war",
                WarAttack.stars == 3,
                WarAttack.created_at >= month_start,
            ).count()
            war_clean_total = db.query(WarAttack).filter(
                WarAttack.attacker_tag == member_tag,
                WarAttack.war_type == "war",
                WarAttack.created_at >= month_start,
                WarAttack.stars == 3,
            ).count()
            legend_month_3star = db.query(Attack).filter(
                Attack.player_id == player.id,
                Attack.is_attack == True,
                Attack.stars == 3,
                Attack.created_at >= legend_cutoff,
            ).count()
            war_loot = db.query(WarAttack).filter(
                WarAttack.attacker_tag == member_tag,
                WarAttack.war_type == "war",
                WarAttack.stars == 1,
                WarAttack.destruction < 50,
                WarAttack.created_at >= month_start,
            ).count()
            cwl_league = (
                db.query(WarAttack.league)
                .filter(
                    WarAttack.attacker_tag == member_tag,
                    WarAttack.war_type == "cwl",
                    WarAttack.league.isnot(None),
                )
                .order_by(WarAttack.created_at.desc())
                .limit(1)
                .scalar()
            )

        stats.append({
            "tag": member_tag,
            "name": member_name,
            "discord_id": discord_id,
            "war_month": war_month,
            "cwl_month": cwl_month,
            "war_3mo": war_3mo,
            "cwl_3mo": cwl_3mo,
            "cwl_league": cwl_league,
            "legend_month": legend_month,
            "war_month_3star": war_month_3star if player else 0,
            "war_clean_total": war_clean_total if player else 0,
            "legend_month_3star": legend_month_3star if player else 0,
            "war_loot": war_loot if player else 0,
            "in_db": player is not None,
        })

    # Build discord_id → username map from guild members
    members_list = guild_members(guild_id)
    member_map = {m["id"]: m["username"] for m in members_list}

    for s in stats:
        if s["discord_id"]:
            s["discord_username"] = member_map.get(s["discord_id"], s["discord_id"])
        else:
            s["discord_username"] = None

    db.close()
    return render_template("coc_clan.html", user=session["user"], guild=guild, gc=gc,
                           stats=stats, members=members_list)


@app.route("/dashboard/<guild_id>/coc/<int:gc_id>/manage")
def coc_clan_manage(guild_id, gc_id):
    guild, err = require_guild(guild_id)
    if err:
        return err

    db = DBSession()
    gc = db.query(GuildClan).filter_by(id=gc_id, guild_id=guild_id).first()
    if not gc:
        db.close()
        abort(404)

    # Live clan data from CoC API
    clan_data = coc_get(f"/clans/{gc.clan_tag.replace('#', '%23')}")
    api_member_tags = set()
    api_members_map = {}  # tag -> {name, role, townhall_level}
    clan_capacity = 50
    clan_member_count = 0
    if clan_data:
        clan_capacity = clan_data.get("memberLimit", 50)
        clan_member_count = clan_data.get("members", 0)
        for m in clan_data.get("memberList", []):
            tag = m.get("tag")
            api_member_tags.add(tag)
            api_members_map[tag] = {
                "name": m.get("name"),
                "role": m.get("role", "member"),
                "th": m.get("townHallLevel", 0),
            }

    # Fetch guild members once
    all_guild_members = guild_members(guild_id)
    member_id_to_name = {m["id"]: m["username"] for m in all_guild_members}
    guild_discord_ids = [m["id"] for m in all_guild_members]

    # Assigned roster from DB
    assigned = db.query(ClanMember).filter_by(guild_clan_id=gc_id).all()
    assigned_tags = {cm.player_tag for cm in assigned}

    roster = []
    for cm in assigned:
        player = db.query(Player).filter_by(tag=cm.player_tag).first()
        linked_discord_id = None
        discord_username = None
        if player and player.discord_user:
            linked_discord_id = player.discord_user.discord_id
            discord_username = member_id_to_name.get(linked_discord_id, linked_discord_id)

        in_clan = cm.player_tag in api_member_tags
        api_info = api_members_map.get(cm.player_tag, {})
        roster.append({
            "tag": cm.player_tag,
            "name": player.name if player else cm.player_tag,
            "discord_id": linked_discord_id,
            "discord_username": discord_username,
            "in_clan": in_clan,
            "role": api_info.get("role", "—"),
            "th": api_info.get("th", 0),
        })

    # API members not in roster (unassigned, currently in clan)
    unassigned_api = []
    for tag, info in api_members_map.items():
        if tag not in assigned_tags:
            player = db.query(Player).filter_by(tag=tag).first()
            linked_discord_id = None
            discord_username = None
            if player and player.discord_user:
                linked_discord_id = player.discord_user.discord_id
                discord_username = member_id_to_name.get(linked_discord_id, linked_discord_id)
            unassigned_api.append({
                "tag": tag,
                "name": info["name"],
                "role": info["role"],
                "th": info["th"],
                "discord_id": linked_discord_id,
                "discord_username": discord_username,
            })

    # Guild Discord members with linked CoC accounts (for the add dropdown)
    discord_users = db.query(DiscordUser).filter(DiscordUser.discord_id.in_(guild_discord_ids)).all()

    addable = []
    for du in discord_users:
        for player in db.query(Player).filter_by(discord_user_id=du.id).all():
            if player.tag not in assigned_tags:
                addable.append({
                    "tag": player.tag,
                    "name": player.name,
                    "discord_username": member_id_to_name.get(du.discord_id, du.discord_id),
                })

    month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    three_months_ago = month_start - timedelta(days=90)

    for m in roster:
        tag = m["tag"]
        player = db.query(Player).filter_by(tag=tag).first()
        m["war_month"] = db.query(WarAttack).filter(
            WarAttack.attacker_tag == tag,
            WarAttack.war_type == "war",
            WarAttack.created_at >= month_start,
        ).count()
        m["cwl_month"] = db.query(WarAttack).filter(
            WarAttack.attacker_tag == tag,
            WarAttack.war_type == "cwl",
            WarAttack.created_at >= month_start,
        ).count()
        m["war_3star"] = db.query(WarAttack).filter(
            WarAttack.attacker_tag == tag,
            WarAttack.war_type == "war",
            WarAttack.stars == 3,
            WarAttack.created_at >= month_start,
        ).count()
        m["war_3mo"] = db.query(WarAttack).filter(
            WarAttack.attacker_tag == tag,
            WarAttack.war_type == "war",
            WarAttack.created_at >= three_months_ago,
        ).count()
        if player:
            legend_cutoff = (
                max(month_start, player.tracked_since + timedelta(days=1))
                if player.tracked_since else month_start
            )
            m["legend_month"] = db.query(Attack).filter(
                Attack.player_id == player.id,
                Attack.is_attack == True,
                Attack.created_at >= legend_cutoff,
            ).count()
        else:
            m["legend_month"] = 0

    db.close()
    return render_template("coc_clan_manage.html", user=session["user"], guild=guild, gc=gc,
                           roster=roster, unassigned_api=unassigned_api, addable=addable,
                           clan_capacity=clan_capacity, clan_member_count=clan_member_count,
                           all_guild_members=all_guild_members, clan_data=clan_data)


class DiscordUnavailable(Exception):
    """Discord didn't answer a check we can't safely skip (rate limit / outage)."""


_member_cache: dict[tuple, tuple[float, bool]] = {}


def is_guild_member(guild_id: str, user_id: str) -> bool:
    """Exact membership check (works past the 1000-member page of guild_members())."""
    key = (guild_id, user_id)
    hit = _member_cache.get(key)
    if hit and time.time() - hit[0] < _GUILD_CACHE_TTL:
        return hit[1]
    try:
        r = requests.get(f"{DISCORD_API}/guilds/{guild_id}/members/{user_id}",
                         headers={"Authorization": f"Bot {BOT_TOKEN}"})
    except _requests.RequestException as e:
        raise DiscordUnavailable() from e
    if r.status_code == 404:
        result = False
    elif r.ok:
        result = True
    else:
        raise DiscordUnavailable()
    if len(_member_cache) > 10000:
        _member_cache.clear()
    _member_cache[key] = (time.time(), result)
    return result


@app.errorhandler(DiscordUnavailable)
def _discord_unavailable(_e):
    flash("Discord did not answer (rate limit?). Nothing was changed - try again in a moment.", "danger")
    back = request.referrer or ""
    return redirect(back if urlparse(back).netloc == request.host else url_for("guilds"))


def _live_clan_tags(clan_tag: str) -> set:
    data = coc_get(f"/clans/{clan_tag.replace('#', '%23')}")
    return {m.get("tag") for m in (data or {}).get("memberList", [])}


def _linked_to_guild_member(db, guild_id: str, player_tag: str) -> bool:
    player = db.query(Player).filter_by(tag=player_tag).first()
    if not player or not player.discord_user:
        return False
    return is_guild_member(guild_id, player.discord_user.discord_id)


def _link_change_problem(db, guild_id: str, gc, player) -> str | None:
    """Why this server's admin may NOT change `player`'s Discord link (None = allowed).

    Links are global (one row per player, used by every server and by /legend_day, /follow...),
    so a server may only touch players of its own clan, and never take a link away from
    someone outside the server or from an account its owner verified with the API token.
    """
    in_roster = db.query(ClanMember).filter_by(guild_clan_id=gc.id, player_tag=player.tag).first()
    if not in_roster and player.tag not in _live_clan_tags(gc.clan_tag):
        return "That player is not in this clan."
    if player.discord_user:
        if player.is_verified:
            return "This account was verified by its owner with /verify; only they can change the link."
        if not is_guild_member(guild_id, player.discord_user.discord_id):
            return "This account is linked to someone who is not in this server."
    return None


@app.route("/dashboard/<guild_id>/coc/<int:gc_id>/manage/add", methods=["POST"])
def coc_clan_manage_add(guild_id, gc_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    player_tag = request.form.get("player_tag", "").strip()
    if not PLAYER_TAG_RE.match(player_tag):
        flash("No player selected.", "danger")
        return redirect(url_for("coc_clan_manage", guild_id=guild_id, gc_id=gc_id))
    db = DBSession()
    gc = db.query(GuildClan).filter_by(id=gc_id, guild_id=guild_id).first()
    if not gc:
        db.close()
        abort(404)
    # Same choices the page offers: accounts linked to a member of this server, or players
    # currently in the clan. Anything else would let one server claim other people's accounts.
    if not (_linked_to_guild_member(db, guild_id, player_tag) or player_tag in _live_clan_tags(gc.clan_tag)):
        db.close()
        flash("That player is not in this clan or linked to a member of this server.", "danger")
        return redirect(url_for("coc_clan_manage", guild_id=guild_id, gc_id=gc_id))
    if not db.query(ClanMember).filter_by(guild_clan_id=gc_id, player_tag=player_tag).first():
        # Ensure player exists
        if not db.query(Player).filter_by(tag=player_tag).first():
            db.add(Player(tag=player_tag, name=player_tag))
        db.add(ClanMember(guild_clan_id=gc_id, player_tag=player_tag))
        db.commit()
        flash("Member added to roster.", "success")
    else:
        flash("Already in roster.", "danger")
    db.close()
    return redirect(url_for("coc_clan_manage", guild_id=guild_id, gc_id=gc_id))


@app.route("/dashboard/<guild_id>/coc/<int:gc_id>/manage/remove", methods=["POST"])
def coc_clan_manage_remove(guild_id, gc_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    player_tag = request.form.get("player_tag", "").strip()
    db = DBSession()
    if not db.query(GuildClan).filter_by(id=gc_id, guild_id=guild_id).first():
        db.close()
        abort(404)
    cm = db.query(ClanMember).filter_by(guild_clan_id=gc_id, player_tag=player_tag).first()
    if cm:
        db.delete(cm)
        db.commit()
        flash("Member removed from roster.", "success")
    db.close()
    return redirect(url_for("coc_clan_manage", guild_id=guild_id, gc_id=gc_id))


@app.route("/dashboard/<guild_id>/coc/<int:gc_id>/link", methods=["POST"])
def coc_link_player(guild_id, gc_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    player_tag = request.form.get("player_tag", "").strip()
    discord_id = request.form.get("discord_id", "").strip()
    if not player_tag or not discord_id:
        flash("Select a Discord user.", "danger")
        return redirect(url_for("coc_clan_manage", guild_id=guild_id, gc_id=gc_id))
    db = DBSession()
    gc = db.query(GuildClan).filter_by(id=gc_id, guild_id=guild_id).first()
    if not gc:
        db.close()
        abort(404)
    player = db.query(Player).filter_by(tag=player_tag).first()
    if not player:
        flash("Player not found.", "danger")
        db.close()
        return redirect(url_for("coc_clan_manage", guild_id=guild_id, gc_id=gc_id))
    problem = _link_change_problem(db, guild_id, gc, player)
    if not problem and not (SNOWFLAKE_RE.match(discord_id) and is_guild_member(guild_id, discord_id)):
        problem = "That Discord user is not a member of this server."
    if problem:
        db.close()
        flash(problem, "danger")
        return redirect(url_for("coc_clan_manage", guild_id=guild_id, gc_id=gc_id))
    discord_user = db.query(DiscordUser).filter_by(discord_id=discord_id).first()
    if not discord_user:
        discord_user = DiscordUser(discord_id=discord_id)
        db.add(discord_user)
        db.flush()
    player.discord_user_id = discord_user.id
    db.commit()
    db.close()
    flash("Player linked!", "success")
    return redirect(url_for("coc_clan_manage", guild_id=guild_id, gc_id=gc_id))


@app.route("/dashboard/<guild_id>/coc/<int:gc_id>/unlink", methods=["POST"])
def coc_unlink_player(guild_id, gc_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    player_tag = request.form.get("player_tag", "").strip()
    db = DBSession()
    gc = db.query(GuildClan).filter_by(id=gc_id, guild_id=guild_id).first()
    if not gc:
        db.close()
        abort(404)
    player = db.query(Player).filter_by(tag=player_tag).first()
    problem = _link_change_problem(db, guild_id, gc, player) if player else None
    if problem:
        db.close()
        flash(problem, "danger")
        return redirect(url_for("coc_clan_manage", guild_id=guild_id, gc_id=gc_id))
    if player:
        player.discord_user_id = None
        db.commit()
        flash("Player unlinked.", "success")
    db.close()
    return redirect(url_for("coc_clan_manage", guild_id=guild_id, gc_id=gc_id))


@app.route("/dashboard/<guild_id>/coc/<int:gc_id>/war-stats")
def coc_clan_war_stats(guild_id, gc_id):
    guild, err = require_guild(guild_id)
    if err:
        return err

    db = DBSession()
    gc = db.query(GuildClan).filter_by(id=gc_id, guild_id=guild_id).first()
    if not gc:
        db.close()
        abort(404)

    month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    three_months_ago = month_start - timedelta(days=90)

    assigned = db.query(ClanMember).filter_by(guild_clan_id=gc_id).all()
    stats = []
    for cm in assigned:
        tag = cm.player_tag
        player = db.query(Player).filter_by(tag=tag).first()
        name = player.name if player else tag

        def _war_count(since, extra_filters=()):
            q = db.query(WarAttack).filter(
                WarAttack.attacker_tag == tag,
                WarAttack.war_type == "war",
                WarAttack.created_at >= since,
                *extra_filters,
            )
            return q.count()

        total_mo   = _war_count(month_start)
        loot_mo    = _war_count(month_start, (WarAttack.stars == 1, WarAttack.destruction < 50))
        clean_mo   = _war_count(month_start, (WarAttack.stars == 3,))
        total_3mo  = _war_count(three_months_ago)
        loot_3mo   = _war_count(three_months_ago, (WarAttack.stars == 1, WarAttack.destruction < 50))
        clean_3mo  = _war_count(three_months_ago, (WarAttack.stars == 3,))

        eff_mo    = total_mo  - loot_mo
        eff_3mo   = total_3mo - loot_3mo
        rate_mo   = round(clean_mo  / eff_mo   * 100) if eff_mo   > 0 else None
        rate_3mo  = round(clean_3mo / eff_3mo  * 100) if eff_3mo  > 0 else None

        eff_prev   = eff_3mo  - eff_mo
        clean_prev = clean_3mo - clean_mo
        rate_prev  = round(clean_prev / eff_prev * 100) if eff_prev > 0 else None
        trend = (rate_mo - rate_prev) if (rate_mo is not None and rate_prev is not None) else None

        stats.append({
            "tag": tag, "name": name,
            "total_mo": total_mo, "loot_mo": loot_mo,
            "rate_mo": rate_mo, "eff_mo": eff_mo,
            "rate_3mo": rate_3mo, "eff_3mo": eff_3mo, "total_3mo": total_3mo,
            "trend": trend,
        })

    stats.sort(key=lambda x: (x["rate_3mo"] is not None, x["rate_3mo"] or 0), reverse=True)
    db.close()
    return render_template("coc_clan_war_stats.html", user=session["user"], guild=guild, gc=gc,
                           stats=stats, month_label=month_start.strftime("%B %Y"))


@app.route("/dashboard/<guild_id>/coc/<int:gc_id>/remove", methods=["POST"])
def coc_clan_remove(guild_id, gc_id):
    guild, err = require_guild(guild_id)
    if err:
        return err
    db = DBSession()
    gc = db.query(GuildClan).filter_by(id=gc_id, guild_id=guild_id).first()
    if gc:
        db.delete(gc)
        db.commit()
        flash("Clan removed.", "success")
    db.close()
    return redirect(url_for("coc_clans", guild_id=guild_id))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
