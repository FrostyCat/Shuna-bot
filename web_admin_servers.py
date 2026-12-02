"""Owner panel → "Serwery" tab: every server the bot is in, with configuration health.

Uses the bot token for metadata only (names, counts, permissions, configuration). It never
reads members' conversations: the only messages shown are the bot's OWN posts in a server's
configured log channel. Registered on the same blueprint as web_admin (owner-only, 404 otherwise).
"""
import os
import threading
import time
from collections import defaultdict
from datetime import datetime, UTC

import requests
from flask import abort, current_app, flash, redirect, render_template, request, session, url_for
from sqlalchemy import func

from db import Session as DBSession
from models import (ClanMember, CwlSignupPanel, DiscordUser, GuildClan, GuildConfig, LegendDayRolePanel,
                    LegendFollow, Player, SubscriptionGroup, XGuildConfig, XSubscription)
from web_admin import DISCORD_API, _require_owner, admin_bp

P_ADMIN = 1 << 3
P_VIEW = 1 << 10
P_SEND = 1 << 11
P_EMBED = 1 << 14
P_HISTORY = 1 << 16
P_MANAGE_ROLES = 1 << 28
P_MANAGE_WEBHOOKS = 1 << 29
ALL_PERMS = (1 << 53) - 1
POST_PERMS = (("wyświetlanie kanału", P_VIEW), ("wysyłanie wiadomości", P_SEND),
              ("embedy", P_EMBED), ("czytanie historii", P_HISTORY))
GUILD_PERMS = (("Administrator", P_ADMIN), ("Wyświetlanie kanałów", P_VIEW), ("Wysyłanie wiadomości", P_SEND),
               ("Embedy", P_EMBED), ("Czytanie historii", P_HISTORY), ("Zarządzanie rolami", P_MANAGE_ROLES),
               ("Zarządzanie webhookami", P_MANAGE_WEBHOOKS))
TEXT_TYPES = (0, 5)   # text, announcement
CATEGORY = 4


class DiscordError(Exception):
    pass


_dc_cache: dict[str, tuple[float, object]] = {}
_dc_lock = threading.Lock()


def _bot_headers() -> dict:
    return {"Authorization": f"Bot {os.getenv('DISCORD_TOKEN')}"}


def _dc_get(path: str, ttl: float = 120, params: dict | None = None, allow_404: bool = False):
    """GET the Discord API with the bot token, cached for `ttl` seconds."""
    key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
    with _dc_lock:
        hit = _dc_cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    try:
        r = requests.get(f"{DISCORD_API}{path}", params=params, timeout=10, headers=_bot_headers())
    except requests.RequestException as e:
        raise DiscordError(f"{path}: {type(e).__name__}") from e
    if r.status_code == 404 and allow_404:
        val = None
    elif not r.ok:
        raise DiscordError(f"{path}: HTTP {r.status_code}")
    else:
        val = r.json()
    with _dc_lock:
        if len(_dc_cache) > 2000:
            _dc_cache.clear()
        _dc_cache[key] = (time.time(), val)
    return val


def _dc_forget():
    with _dc_lock:
        _dc_cache.clear()


def _bot_guilds() -> list[dict]:
    """All servers of the bot (the endpoint pages at 200)."""
    out, after = [], None
    while True:
        params = {"with_counts": "true", "limit": 200}
        if after:
            params["after"] = after
        page = _dc_get("/users/@me/guilds", ttl=60, params=params)
        out += page
        if len(page) < 200:
            return out
        after = page[-1]["id"]


def _bot_id() -> str:
    return _dc_get("/users/@me", ttl=86400)["id"]


_owner_guilds_cache: dict[str, tuple[float, dict]] = {}


def _owner_guild_access() -> dict:
    """{guild_id: 'owner'|'admin'|'member'} for the logged-in owner, from their OAuth token."""
    token = session.get("access_token")
    uid = session.get("user", {}).get("id", "")
    hit = _owner_guilds_cache.get(uid)
    if hit and time.time() - hit[0] < 120:
        return hit[1]
    if not token:
        return {}
    try:
        r = requests.get(f"{DISCORD_API}/users/@me/guilds", timeout=10,
                         headers={"Authorization": f"Bearer {token}"})
        data = r.json() if r.ok else None
    except (requests.RequestException, ValueError):
        data = None
    if not isinstance(data, list):
        return hit[1] if hit else {}
    out = {}
    for g in data:
        if g.get("owner"):
            out[g["id"]] = "owner"
        elif int(g.get("permissions", 0)) & P_ADMIN:
            out[g["id"]] = "admin"
        else:
            out[g["id"]] = "member"
    _owner_guilds_cache[uid] = (time.time(), out)
    return out


def _icon(g: dict) -> str | None:
    return f"https://cdn.discordapp.com/icons/{g['id']}/{g['icon']}.png?size=64" if g.get("icon") else None


def _snowflake_time(sid: str) -> datetime:
    return datetime.fromtimestamp(((int(sid) >> 22) + 1420070400000) / 1000, UTC)


def _base_perms(guild: dict, role_ids: list[str], user_id: str) -> int:
    if guild.get("owner_id") == user_id:
        return ALL_PERMS
    roles = {r["id"]: r for r in guild.get("roles", [])}
    perms = int(roles.get(guild["id"], {}).get("permissions", 0))   # @everyone role id == guild id
    for rid in role_ids:
        perms |= int(roles.get(rid, {}).get("permissions", 0))
    return ALL_PERMS if perms & P_ADMIN else perms


def _channel_perms(base: int, guild_id: str, channel: dict, role_ids: list[str], user_id: str) -> int:
    """Discord's permission-overwrite order: @everyone, then all roles together, then the member."""
    if base & P_ADMIN:
        return ALL_PERMS
    perms = base
    ows = channel.get("permission_overwrites", [])
    for ow in ows:
        if ow["id"] == guild_id:
            perms = (perms & ~int(ow["deny"])) | int(ow["allow"])
    allow = deny = 0
    for ow in ows:
        if ow.get("type") == 0 and ow["id"] in role_ids:
            allow |= int(ow["allow"])
            deny |= int(ow["deny"])
    perms = (perms & ~deny) | allow
    for ow in ows:
        if ow.get("type") == 1 and ow["id"] == user_id:
            perms = (perms & ~int(ow["deny"])) | int(ow["allow"])
    return perms if perms & P_VIEW else 0


def _missing(perms: int, needed=POST_PERMS) -> list[str]:
    return [name for name, bit in needed if not perms & bit]


@admin_bp.route("/admin/servers")
def admin_servers():
    _require_owner()
    errors = []
    try:
        guilds = _bot_guilds()
    except DiscordError as e:
        guilds, errors = [], [str(e)]
    access = _owner_guild_access()
    ids = [g["id"] for g in guilds]
    clans, roster, xsubs, configured = {}, {}, {}, set()
    if ids:
        db = DBSession()
        try:
            clans = dict(db.query(GuildClan.guild_id, func.count(GuildClan.id))
                         .filter(GuildClan.guild_id.in_(ids)).group_by(GuildClan.guild_id).all())
            roster = dict(db.query(GuildClan.guild_id, func.count(ClanMember.id))
                          .join(ClanMember, ClanMember.guild_clan_id == GuildClan.id)
                          .filter(GuildClan.guild_id.in_(ids)).group_by(GuildClan.guild_id).all())
            xsubs = dict(db.query(XSubscription.guild_id, func.count(XSubscription.id))
                         .filter(XSubscription.guild_id.in_(ids)).group_by(XSubscription.guild_id).all())
            configured = {gid for (gid,) in db.query(GuildConfig.guild_id).filter(GuildConfig.guild_id.in_(ids))}
        finally:
            db.close()
    rows = [{
        "id": g["id"], "name": g["name"], "icon": _icon(g),
        "members": g.get("approximate_member_count"), "online": g.get("approximate_presence_count"),
        "access": access.get(g["id"], "none"), "clans": clans.get(g["id"], 0), "roster": roster.get(g["id"], 0),
        "configured": g["id"] in configured, "xsubs": xsubs.get(g["id"], 0),
    } for g in guilds]
    rows.sort(key=lambda r: -(r["members"] or 0))
    return render_template("admin_servers.html", user=session["user"], rows=rows, errors=errors,
                           total_members=sum(r["members"] or 0 for r in rows))


@admin_bp.route("/admin/servers/<guild_id>")
def admin_server(guild_id):
    _require_owner()
    try:
        if not guild_id.isdigit() or guild_id not in {g["id"] for g in _bot_guilds()}:
            abort(404)
        guild = _dc_get(f"/guilds/{guild_id}", ttl=120, params={"with_counts": "true"})
        channels = _dc_get(f"/guilds/{guild_id}/channels", ttl=120)
        bot_id = _bot_id()
        bot_member = _dc_get(f"/guilds/{guild_id}/members/{bot_id}", ttl=120)
        owner = _dc_get(f"/users/{guild['owner_id']}", ttl=3600, allow_404=True) if guild.get("owner_id") else None
    except DiscordError as e:
        flash(f"Discord nie odpowiedział: {e}", "danger")
        return redirect(url_for("admin.admin_servers"))

    bot_roles = bot_member.get("roles", [])
    base = _base_perms(guild, bot_roles, bot_id)
    timeout_until = bot_member.get("communication_disabled_until")
    timed_out = bool(timeout_until) and datetime.fromisoformat(timeout_until) > datetime.now(UTC) \
        and not base & P_ADMIN
    if timed_out:   # a timed-out member keeps only view + read history
        base &= P_VIEW | P_HISTORY
    roles = {r["id"]: r for r in guild.get("roles", [])}
    bot_top = max((roles[r]["position"] for r in bot_roles if r in roles), default=0)
    ch_by_id = {c["id"]: c for c in channels}

    def ch_perms(cid):
        ch = ch_by_id.get(str(cid)) if cid else None
        return ch, (_channel_perms(base, guild_id, ch, bot_roles, bot_id) if ch else 0)

    def ch_check(label, cid, extra=""):
        ch, perms = ch_perms(cid)
        if not ch:
            return {"label": label, "target": f"#{cid}", "ok": False, "note": "kanał nie istnieje (usunięty?)", "extra": extra}
        miss = _missing(perms)
        return {"label": label, "target": "#" + ch["name"], "ok": not miss,
                "note": ("brak uprawnień: " + ", ".join(miss)) if miss else "ok", "extra": extra}

    def role_check(label, rid, extra=""):
        role = roles.get(str(rid))
        if not role:
            return {"label": label, "target": f"@{rid}", "ok": False, "note": "rola nie istnieje (usunięta?)", "extra": extra}
        return {"label": label, "target": "@" + role["name"], "ok": True, "note": "ok", "extra": extra}

    try:
        member_ids = [m["id"] for m in current_app.config["GUILD_MEMBERS"](guild_id)]
    except requests.RequestException:
        member_ids = []
    db = DBSession()
    try:
        cfg = db.query(GuildConfig).filter_by(guild_id=guild_id).first()
        xcfg = db.query(XGuildConfig).filter_by(guild_id=guild_id).first()
        xsubs = db.query(XSubscription).filter_by(guild_id=guild_id).order_by(XSubscription.username).all()
        season = datetime.now(UTC).strftime("%Y-%m")
        cwl_panels = db.query(CwlSignupPanel).filter_by(guild_id=guild_id, season=season).all()
        ld_panels = db.query(LegendDayRolePanel).filter_by(guild_id=guild_id).all()
        sub_groups = db.query(func.count(SubscriptionGroup.id)).filter_by(guild_id=guild_id).scalar()
        gclans = db.query(GuildClan).filter_by(guild_id=guild_id).order_by(GuildClan.sort_order).all()
        gc_ids = [c.id for c in gclans]
        roster_counts = dict(db.query(ClanMember.guild_clan_id, func.count(ClanMember.id))
                             .filter(ClanMember.guild_clan_id.in_(gc_ids))
                             .group_by(ClanMember.guild_clan_id).all()) if gc_ids else {}
        roster_tags = [t for (t,) in db.query(ClanMember.player_tag)
                       .filter(ClanMember.guild_clan_id.in_(gc_ids)).distinct()] if gc_ids else []
        roster_linked = db.query(func.count(Player.id)).filter(
            Player.tag.in_(roster_tags), Player.discord_user_id.isnot(None)).scalar() if roster_tags else 0
        linked_accounts = db.query(func.count(Player.id)).join(DiscordUser, Player.discord_user_id == DiscordUser.id) \
            .filter(DiscordUser.discord_id.in_(member_ids)).scalar() if member_ids else 0
        linked_people = db.query(func.count(func.distinct(DiscordUser.id))) \
            .join(Player, Player.discord_user_id == DiscordUser.id) \
            .filter(DiscordUser.discord_id.in_(member_ids)).scalar() if member_ids else 0
        follows = db.query(func.count(LegendFollow.id)).filter(LegendFollow.discord_id.in_(member_ids)).scalar() \
            if member_ids else 0
    finally:
        db.close()

    checks = []
    if cfg and cfg.log_channel_id:
        checks.append(ch_check("Kanał logów", cfg.log_channel_id))
    if cfg and cfg.stats_channel_id:
        checks.append(ch_check("Kanał statystyk", cfg.stats_channel_id))
    if cfg and cfg.clan_member_role_id:
        checks.append(role_check("Rola członka klanu", cfg.clan_member_role_id))
    if cfg and cfg.staff_role_id:
        checks.append(role_check("Rola staff", cfg.staff_role_id))
    if xcfg and xcfg.mention_role_id:
        checks.append(role_check("X feed: rola do pingowania", xcfg.mention_role_id))
    for s in xsubs:
        checks.append(ch_check("X feed", s.channel_id, extra="@" + s.username))
    for p in cwl_panels:
        checks.append(ch_check("Panel zapisów CWL", p.channel_id,
                               extra=("otwarty" if p.is_open else "zamknięty") + (f" · {p.embed_title}" if p.embed_title else "")))
    for p in ld_panels:
        r = role_check("Legend Day: rola", p.role_id)
        checks.append(r)
        checks.append(ch_check("Legend Day: kanał panelu", p.channel_id, extra=r["target"]))
    warnings = [f"{c['label']} {c['target']}: {c['note']}" for c in checks if not c["ok"]]
    if timed_out:
        warnings.append(f"Bot ma timeout do {timeout_until[:16].replace('T', ' ')} UTC — nie może nic wysyłać.")
    member_count = guild.get("approximate_member_count") or 0
    if not member_ids and member_count:
        warnings.append("Nie udało się pobrać listy członków — statystyki aktywności pokazują 0.")
    activity_note = "Statystyki członków liczone z pierwszych 1000 osób na serwerze." if member_count > 1000 else ""

    # Channel overview: names and what the bot can do there, grouped by category.
    cats = {c["id"]: c for c in channels if c["type"] == CATEGORY}
    groups: dict[str, list] = defaultdict(list)
    for c in sorted((c for c in channels if c["type"] in TEXT_TYPES), key=lambda c: c.get("position", 0)):
        perms = _channel_perms(base, guild_id, c, bot_roles, bot_id)
        cat = cats.get(c.get("parent_id") or "")
        groups[cat["name"] if cat else "—"].append({
            "name": c["name"], "view": bool(perms & P_VIEW),
            "send": bool(perms & P_SEND) and bool(perms & P_EMBED),
        })
    cat_pos = {c["name"]: c.get("position", 0) for c in cats.values()}
    group_list = sorted(groups.items(), key=lambda kv: cat_pos.get(kv[0], -1))

    # The bot's own posts in the log channel (never anyone else's messages).
    log_posts, log_note = [], None
    log_id = cfg.log_channel_id if cfg else None
    if not log_id:
        log_note = "Serwer nie ma ustawionego kanału logów."
    else:
        ch, perms = ch_perms(log_id)
        if not ch:
            log_note = "Kanał logów nie istnieje."
        elif not (perms & P_VIEW and perms & P_HISTORY):
            log_note = "Bot nie może czytać historii kanału logów."
        else:
            try:
                for m in _dc_get(f"/channels/{log_id}/messages", ttl=60, params={"limit": 50}) or []:
                    if m.get("author", {}).get("id") != bot_id:
                        continue
                    log_posts.append({
                        "time": datetime.fromisoformat(m["timestamp"]).strftime("%Y-%m-%d %H:%M"),
                        "content": m.get("content", ""),
                        "embeds": [{"title": e.get("title", ""), "description": e.get("description", "")}
                                   for e in m.get("embeds", [])],
                    })
                    if len(log_posts) >= 20:
                        break
                if not log_posts:
                    log_note = "Brak wpisów bota wśród ostatnich 50 wiadomości kanału."
            except DiscordError as e:
                log_note = f"Nie udało się pobrać: {e}"

    info = {
        "id": guild_id, "name": guild["name"], "icon": _icon(guild),
        "members": guild.get("approximate_member_count"), "online": guild.get("approximate_presence_count"),
        "owner": (owner or {}).get("global_name") or (owner or {}).get("username") or guild.get("owner_id"),
        "owner_id": guild.get("owner_id"),
        "created": _snowflake_time(guild_id).strftime("%Y-%m-%d"),
        "joined": datetime.fromisoformat(bot_member["joined_at"]).strftime("%Y-%m-%d %H:%M")
        if bot_member.get("joined_at") else "—",
        "access": _owner_guild_access().get(guild_id, "none"),
        "bot_top_role": bot_top, "roles_count": len(roles),
        "channels_count": sum(1 for c in channels if c["type"] in TEXT_TYPES),
        "webhook": bool(cfg and cfg.notify_webhook_url), "notify_new": bool(cfg and cfg.notify_new_players),
        "sub_groups": sub_groups,
    }
    return render_template(
        "admin_server.html", user=session["user"], g=info, warnings=warnings, checks=checks,
        guild_perms=[(name, bool(base & bit)) for name, bit in GUILD_PERMS],
        clans=[{"name": c.clan_name or c.clan_tag, "tag": c.clan_tag, "category": c.category,
                "roster": roster_counts.get(c.id, 0)} for c in gclans],
        activity={"roster": len(roster_tags), "roster_linked": roster_linked, "linked_accounts": linked_accounts,
                  "linked_people": linked_people, "follows": follows, "sampled": len(member_ids)},
        groups=group_list, log_posts=log_posts, log_note=log_note, activity_note=activity_note,
    )


@admin_bp.route("/admin/servers/<guild_id>/leave", methods=["POST"])
def admin_server_leave(guild_id):
    _require_owner()
    if not guild_id.isdigit():
        abort(404)
    try:
        guild = _dc_get(f"/guilds/{guild_id}", ttl=0)
    except DiscordError as e:
        flash(f"Discord nie odpowiedział: {e}", "danger")
        return redirect(url_for("admin.admin_servers"))
    # Typed confirmation (exact server name), so a stray click can't remove the bot.
    if request.form.get("confirm_name", "").strip() != guild["name"].strip():
        flash("Nazwa serwera się nie zgadza — bot NIE opuścił serwera.", "danger")
        return redirect(url_for("admin.admin_server", guild_id=guild_id))
    try:
        r = requests.delete(f"{DISCORD_API}/users/@me/guilds/{guild_id}", timeout=10, headers=_bot_headers())
    except requests.RequestException as e:
        flash(f"Nie udało się opuścić serwera: {type(e).__name__}", "danger")
        return redirect(url_for("admin.admin_server", guild_id=guild_id))
    if r.status_code not in (200, 204):
        flash(f"Nie udało się opuścić serwera: HTTP {r.status_code}", "danger")
        return redirect(url_for("admin.admin_server", guild_id=guild_id))
    print(f"[admin] {session['user'].get('username', '?')} made the bot leave {guild['name']} ({guild_id})")
    _dc_forget()
    current_app.config["BOT_GUILD_IDS_RESET"]()
    flash(f"Bot opuścił serwer {guild['name']}. Jego dane w bazie (klany, konfiguracja) zostały.", "success")
    return redirect(url_for("admin.admin_servers"))
