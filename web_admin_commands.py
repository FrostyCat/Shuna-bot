"""Owner panel tab: how often each slash command is used (from the command_uses table,
filled by bot.py). No user ids are stored, only command, server, time and success."""
from datetime import UTC, datetime, timedelta

from flask import render_template, request, session
from sqlalchemy import case, func

from db import Session as DBSession
from models import CommandUse
from web_admin import _require_owner, admin_bp

PERIODS = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30), "all": None}
PERIOD_LABELS = {"24h": "24 godziny", "7d": "7 dni", "30d": "30 dni", "all": "od początku"}


def _guild_names() -> dict[str, str]:
    try:
        from web_admin_servers import _bot_guilds
        return {g["id"]: g["name"] for g in _bot_guilds()}
    except Exception:
        return {}


def _guild_filter(guild: str):
    return CommandUse.guild_id.is_(None) if guild == "dm" else CommandUse.guild_id == guild


@admin_bp.route("/admin/commands")
def admin_commands():
    _require_owner()
    period = request.args.get("p", "7d")
    if period not in PERIODS:
        period = "7d"
    guild = (request.args.get("guild") or "").strip() or None
    now = datetime.now(UTC).replace(tzinfo=None)
    since = now - PERIODS[period] if PERIODS[period] else None

    db = DBSession()
    try:
        def scoped(q):
            if since is not None:
                q = q.filter(CommandUse.created_at >= since)
            if guild:
                q = q.filter(_guild_filter(guild))
            return q

        fails = func.sum(case((CommandUse.ok.is_(False), 1), else_=0))
        rows = (scoped(db.query(CommandUse.command, func.count(CommandUse.id), fails,
                                func.count(func.distinct(CommandUse.guild_id)), func.max(CommandUse.created_at)))
                .group_by(CommandUse.command).order_by(func.count(CommandUse.id).desc()).all())
        commands = [{"name": c, "uses": int(n), "errors": int(e or 0), "servers": int(g), "last": last}
                    for c, n, e, g, last in rows]
        total = sum(c["uses"] for c in commands)
        top = max((c["uses"] for c in commands), default=0)

        by_guild = (scoped(db.query(CommandUse.guild_id, func.count(CommandUse.id)))
                    .group_by(CommandUse.guild_id).order_by(func.count(CommandUse.id).desc()).limit(25).all())

        days = 14
        start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        day_q = db.query(func.date(CommandUse.created_at), func.count(CommandUse.id)).filter(CommandUse.created_at >= start)
        if guild:
            day_q = day_q.filter(_guild_filter(guild))
        per_day = {str(d): int(n) for d, n in day_q.group_by(func.date(CommandUse.created_at)).all()}
        daily = [{"day": (start + timedelta(days=i)).date(), "uses": per_day.get(str((start + timedelta(days=i)).date()), 0)}
                 for i in range(days)]
        first = db.query(func.min(CommandUse.created_at)).scalar()
    finally:
        db.close()

    names = _guild_names() if by_guild or guild else {}
    servers = [{"id": gid or "dm", "name": ("DM" if not gid else names.get(gid, gid)), "uses": int(n)} for gid, n in by_guild]
    return render_template(
        "admin_commands.html", user=session["user"], period=period, periods=PERIOD_LABELS, commands=commands,
        total=total, top=top, servers=servers, daily=daily, daily_top=max((d["uses"] for d in daily), default=0),
        guild=guild, guild_name=("DM" if guild == "dm" else names.get(guild, guild)) if guild else None,
        first=first,
    )
