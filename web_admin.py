"""Owner-only management panel (/admin) for the web dashboard.

Shows the health of the bot/worker services, worker pass timings, CoC API errors, recent
logs and database stats, and can restart services. Only the Discord application owner
(or IDs in OWNER_DISCORD_IDS) can open it; everyone else gets a 404.

Reads systemd/journald state with `systemctl`/`journalctl`, so the web service must run on
the same host as the bot (it does: all units live on the VPS).
"""
import os
import re
import shutil
import subprocess
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, UTC

import requests
from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import func, text

from db import Session as DBSession
from models import Attack, LegendFollow, Player

# Same as helpers.LEGEND_I_TIERS (not imported: helpers pulls in the async CoC API client).
LEGEND_I_TIERS = ("Legend I", "Legend League I")

admin_bp = Blueprint("admin", __name__)

DISCORD_API = "https://discord.com/api/v10"

# Units the panel shows; only the RESTARTABLE ones get a button (never postgres from a web click).
SERVICES = ["bot", "worker", "web", "cloudflared", "postgresql"]
RESTARTABLE = {"bot", "worker", "web"}
LOG_UNITS = ["bot", "worker", "web", "cloudflared"]

# Worker windows where a restart loses work (see worker.py): pre-reset sweep + snapshot,
# and the daily "rest" pass.
BUSY_WINDOWS_UTC = [((4, 30), (5, 0), "pre-reset sweep + rank snapshot (05:00 reset)"),
                    ((5, 30), (7, 0), "daily rest pass")]
PRIORITY_HOURS_UTC = (1, 7, 10, 13, 16, 19, 22)


# ── Owner check ────────────────────────────────────────────────────────────────

_owner_cache: tuple[set, float] = (set(), 0.0)
_owner_lock = threading.Lock()


def owner_ids() -> set:
    """Discord IDs allowed into /admin: OWNER_DISCORD_IDS env, else the application owner/team."""
    env = {x.strip() for x in os.getenv("OWNER_DISCORD_IDS", "").split(",") if x.strip()}
    if env:
        return env
    global _owner_cache
    with _owner_lock:
        ids, ts = _owner_cache
        if ids and time.time() - ts < 3600:
            return ids
    try:
        r = requests.get(f"{DISCORD_API}/oauth2/applications/@me",
                         headers={"Authorization": f"Bot {os.getenv('DISCORD_TOKEN')}"}, timeout=10)
        if r.ok:
            app_info = r.json()
            team = app_info.get("team")
            if team:
                new = {m["user"]["id"] for m in team.get("members", [])}
            else:
                new = {app_info["owner"]["id"]}
            with _owner_lock:
                _owner_cache = (new, time.time())
            return new
    except requests.RequestException:
        pass
    return ids   # last known (possibly empty: then nobody gets in)


def is_owner() -> bool:
    user = session.get("user")
    return bool(user) and user.get("id") in owner_ids()


def _require_owner():
    if not is_owner():
        abort(404)   # don't advertise that the page exists


@admin_bp.app_context_processor
def _inject_owner_flag():
    try:
        return {"is_bot_owner": is_owner()}
    except Exception:
        return {"is_bot_owner": False}


# ── Helpers: systemd / journald ────────────────────────────────────────────────

def _run(cmd: list[str], timeout: float = 15) -> tuple[int, str]:
    if not shutil.which(cmd[0]):
        return 127, f"{cmd[0]} not available on this host"
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
        return p.returncode, p.stdout if p.returncode == 0 or p.stdout else p.stderr
    except subprocess.TimeoutExpired:
        return 124, "timed out"


def _service_status(unit: str) -> dict:
    code, out = _run(["systemctl", "show", unit, "--no-pager", "-p",
                      "LoadState,ActiveState,SubState,ActiveEnterTimestamp,MainPID,MemoryCurrent,NRestarts"])
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line) if code == 0 else {}
    started = None
    ts = props.get("ActiveEnterTimestamp", "")
    if ts:
        try:   # e.g. "Wed 2026-12-02 19:20:45 UTC"
            started = datetime.strptime(" ".join(ts.split()[1:3]), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        except ValueError:
            started = None
    mem = props.get("MemoryCurrent", "")
    return {
        "unit": unit,
        "installed": props.get("LoadState") == "loaded",
        "active": props.get("ActiveState", "unknown"),
        "sub": props.get("SubState", ""),
        "pid": props.get("MainPID", ""),
        "memory_mb": round(int(mem) / 1048576) if mem.isdigit() else None,
        "restarts": props.get("NRestarts", ""),
        "started": started,
        "uptime": _ago(started) if started else "",
        "restartable": unit in RESTARTABLE,
    }


def _journal(unit: str, since: str, grep: str | None = None, lines: int | None = None) -> list[str]:
    cmd = ["journalctl", "-u", unit, "--since", since, "--no-pager", "-o", "short-iso", "-q"]
    if lines:
        cmd += ["-n", str(lines)]
    if grep:
        cmd += ["-g", grep]
    code, out = _run(cmd, timeout=20)
    if code == 1 and grep:      # journalctl exits 1 when --grep matched nothing
        return []
    if code != 0:
        return [out.strip()] if out.strip() else []
    return out.splitlines()


_LINE_RE = re.compile(r"^(\S+)\s+\S+\s+[^:]+:\s?(.*)$")   # 2026-12-02T16:44:08+00:00 host python[pid]: msg


def _split(line: str) -> tuple[datetime | None, str]:
    m = _LINE_RE.match(line)
    if not m:
        return None, line
    try:
        return datetime.fromisoformat(m.group(1)), m.group(2)
    except ValueError:
        return None, m.group(2)


def _ago(dt: datetime | None) -> str:
    if not dt:
        return "—"
    secs = int((datetime.now(UTC) - dt).total_seconds())
    if secs < 0:
        return "teraz"
    if secs < 90:
        return f"{secs}s temu"
    if secs < 5400:
        return f"{secs // 60} min temu"
    if secs < 172800:
        return f"{secs // 3600} h {secs % 3600 // 60} min temu"
    return f"{secs // 86400} dni temu"


def _fmt_secs(s: float) -> str:
    s = int(s)
    return f"{s // 60} min {s % 60:02d} s" if s >= 60 else f"{s} s"


# "[label] starting ..." / "[label] done in 12.3s (...)" / "[pre_reset_sweep] done" (no duration)
_DONE_RE = re.compile(r"^\[([\w:]+)\] done(?: in ([\d.]+)s)?(.*)$")
_START_RE = re.compile(r"^\[([\w:]+)\] starting\b ?(.*)$")
_PID_RE = re.compile(r"\[(\d+)\]:")


def _worker_passes() -> list[dict]:
    """Last runs of each worker job, parsed from its "[label] starting/done" lines."""
    lines = _journal("worker", "-50h", grep=r"\] (starting|done)|Rank snapshot")
    current_pid = _service_status("worker").get("pid", "")
    runs: dict[str, list[dict]] = defaultdict(list)
    # Keyed by (pid, label): a pass cut off by a restart never logs "done", and must not
    # show as running forever.
    running: dict[tuple, dict] = {}
    for line in lines:
        ts, msg = _split(line)
        pm = _PID_RE.search(line)
        pid = pm.group(1) if pm else ""
        if m := _START_RE.match(msg):
            running[(pid, m.group(1))] = {"label": m.group(1), "started": ts, "info": m.group(2)}
        elif m := _DONE_RE.match(msg):
            label = m.group(1)
            run = running.pop((pid, label), {"label": label, "started": None, "info": ""})
            if m.group(2):
                secs = float(m.group(2))
            elif run["started"] and ts:
                secs = (ts - run["started"]).total_seconds()
            else:
                secs = 0.0
            run.update(finished=ts, seconds=secs, extra=m.group(3).strip(" ()"))
            runs[label].append(run)
        elif msg.startswith("Rank snapshot saved"):
            runs["rank_snapshot"].append({"label": "rank_snapshot", "started": ts, "finished": ts,
                                          "seconds": 0.0, "info": msg, "extra": ""})
    running_now = {label: r for (pid, label), r in running.items() if pid == current_pid}
    out = []
    for label in sorted(set(runs) | set(running_now)):
        history = runs.get(label, [])
        last = history[-1] if history else None
        cur = running_now.get(label)
        out.append({
            "label": label,
            "running_since": _ago(cur["started"]) if cur else None,
            "running_info": cur["info"] if cur else "",
            "last_finished": _ago(last["finished"]) if last else "—",
            "last_finished_at": last["finished"] if last else None,
            "last_duration": _fmt_secs(last["seconds"]) if last else "—",
            "last_info": (last.get("info") or "") if last else "",
            "last_extra": (last.get("extra") or "") if last else "",
            "count": len(history),
            "avg_duration": _fmt_secs(sum(r["seconds"] for r in history) / len(history)) if history else "—",
        })
    return out


# coc_api._request prints "API 404 /path", "API 429 /path — pausing…" and "API error 500 /path: body".
_API_RE = re.compile(r"API (?:error )?(\d{3}) (/[^\s:]*)")


def _api_errors(hours: int = 24) -> dict:
    lines = []
    for unit in ("worker", "bot"):
        lines += [(unit, l) for l in _journal(unit, f"-{hours}h", grep=r"API (\d{3}|error|network error)")]
    by_status: Counter = Counter()
    by_kind: Counter = Counter()
    pauses = 0
    network = 0
    last_samples: list[str] = []
    for unit, line in lines:
        _ts, msg = _split(line)
        if "network error" in msg:
            network += 1
            last_samples.append(f"[{unit}] {msg}")
            continue
        if m := _API_RE.search(msg):
            status = m.group(1)
            by_status[status] += 1
            path = m.group(2)
            kind = re.sub(r"%23[0-9A-Z]+", "<tag>", path)
            by_kind[f"{status} {kind}"] += 1
            if status == "429":
                pauses += 1
            if status not in ("404", "403"):
                last_samples.append(f"[{unit}] {msg}")
    return {
        "hours": hours,
        "total": sum(by_status.values()) + network,
        "by_status": sorted(by_status.items()),
        "top_kinds": by_kind.most_common(8),
        "pauses_429": pauses,
        "network": network,
        "samples": last_samples[-15:],
    }


def _recent_errors(hours: int = 24) -> list[str]:
    out = []
    for unit in ("bot", "worker", "web"):
        for line in _journal(unit, f"-{hours}h", grep=r"(?i)(traceback|exception|error)", lines=40):
            if re.search(r"API (error )?(404|403)\b", line):   # deleted accounts / private war logs
                continue
            out.append((unit, line))
    out.sort(key=lambda x: x[1][:25])
    return [f"[{u}] {l}" for u, l in out[-40:]]


# ── Helpers: DB / host ─────────────────────────────────────────────────────────

def _db_stats() -> dict:
    db = DBSession()
    try:
        size = db.execute(text("SELECT pg_size_pretty(pg_database_size(current_database()))")).scalar()
        tables = db.execute(text("""
            SELECT relname, n_live_tup, pg_size_pretty(pg_total_relation_size(relid))
            FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 10
        """)).all()
        conns = db.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()")).scalar()
        day_ago = datetime.now(UTC) - timedelta(hours=24)
        players = db.query(func.count(Player.id)).scalar()
        legend1 = db.query(func.count(Player.id)).filter(Player.league_tier.in_(LEGEND_I_TIERS)).scalar()
        dead = db.query(func.count(Player.id)).filter(Player.not_found_count >= 3).scalar()
        battles_24h = db.query(func.count(Attack.id)).filter(Attack.created_at >= day_ago).scalar()
        follows = db.query(func.count(LegendFollow.id)).scalar()
        followers = db.query(func.count(func.distinct(LegendFollow.discord_id))).scalar()
        followed = db.query(func.count(func.distinct(LegendFollow.player_tag))).scalar()
        top_followed = db.query(LegendFollow.player_tag, func.count(LegendFollow.id).label("n"), Player.name) \
            .outerjoin(Player, Player.tag == LegendFollow.player_tag) \
            .group_by(LegendFollow.player_tag, Player.name).order_by(text("n DESC")).limit(5).all()
        return {
            "size": size, "tables": tables, "connections": conns,
            "players": players, "legend1": legend1, "dead": dead, "battles_24h": battles_24h,
            "follows": follows, "followers": followers, "followed": followed,
            "top_followed": top_followed,
        }
    finally:
        db.close()


def _host_stats() -> dict:
    out: dict = {}
    try:
        out["load"] = " / ".join(f"{x:.2f}" for x in os.getloadavg())
    except (OSError, AttributeError):
        out["load"] = "—"
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k] = int(v.split()[0])
        total, avail = info["MemTotal"] // 1024, info["MemAvailable"] // 1024
        out["mem"] = f"{total - avail} / {total} MB"
        out["mem_pct"] = round((total - avail) / total * 100)
    except (OSError, KeyError, ValueError):
        out["mem"], out["mem_pct"] = "—", None
    try:
        du = shutil.disk_usage("/")
        out["disk"] = f"{du.used // 2**30} / {du.total // 2**30} GB"
        out["disk_pct"] = round(du.used / du.total * 100)
    except OSError:
        out["disk"], out["disk_pct"] = "—", None
    try:
        with open("/proc/uptime") as f:
            secs = float(f.read().split()[0])
        out["uptime"] = f"{int(secs // 86400)} d {int(secs % 86400 // 3600)} h"
    except OSError:
        out["uptime"] = "—"
    return out


def busy_window(now: datetime | None = None) -> str | None:
    now = now or datetime.now(UTC)
    minutes = now.hour * 60 + now.minute
    for (h1, m1), (h2, m2), what in BUSY_WINDOWS_UTC:
        if h1 * 60 + m1 <= minutes < h2 * 60 + m2:
            return what
    return None


def _next_priority(now: datetime) -> datetime:
    for day in (0, 1):
        for h in PRIORITY_HOURS_UTC:
            t = (now + timedelta(days=day)).replace(hour=h, minute=30, second=0, microsecond=0)
            if t > now:
                return t
    return now


# ── Routes ─────────────────────────────────────────────────────────────────────

_cache: dict[str, tuple[float, object]] = {}


def _cached(key: str, ttl: float, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


@admin_bp.route("/admin")
def admin_home():
    _require_owner()
    now = datetime.now(UTC)
    errors: list[str] = []

    def safe(name, fn, default):
        try:
            return fn()
        except Exception as e:   # one broken widget must not take the whole page down
            errors.append(f"{name}: {type(e).__name__}: {e}")
            return default

    services = [safe(f"status {u}", lambda u=u: _service_status(u), {"unit": u, "active": "unknown"})
                for u in SERVICES]
    passes = safe("passes", lambda: _cached("passes", 30, _worker_passes), [])
    api = safe("api", lambda: _cached("api", 60, _api_errors), None)
    recent = safe("errors", lambda: _cached("recent_errors", 30, _recent_errors), [])
    dbs = safe("db", lambda: _cached("db", 60, _db_stats), None)
    host = safe("host", _host_stats, {})
    guild_count = safe("guilds", lambda: len(_bot_guilds()), None)

    nxt = _next_priority(now)
    return render_template(
        "admin.html", user=session["user"], services=services, passes=passes, api=api,
        recent_errors=recent, db=dbs, host=host, guild_count=guild_count, widget_errors=errors,
        busy=busy_window(now) or ", ".join(
            f"{p['label']} (od {p['running_since']})" for p in passes if p.get("running_since")) or None,
        now=now.strftime("%H:%M"),
        next_priority=f"{nxt.strftime('%H:%M')} UTC (za {int((nxt - now).total_seconds() // 60)} min)",
        log_units=LOG_UNITS,
    )


def _bot_guilds():
    from flask import current_app
    return current_app.config["BOT_GUILD_IDS"]()   # set by web.py (avoids a circular import)


@admin_bp.route("/admin/logs")
def admin_logs():
    _require_owner()
    unit = request.args.get("unit", "bot")
    if unit not in LOG_UNITS:
        abort(400)
    try:
        n = max(50, min(int(request.args.get("n", 300)), 3000))
    except ValueError:
        n = 300
    grep = request.args.get("q", "").strip()[:100] or None
    hide_watchdog = request.args.get("watchdog") != "1"
    cmd = ["journalctl", "-u", unit, "--no-pager", "-o", "short-iso", "-q", "-n", str(n)]
    if grep:
        cmd += ["-g", grep, "--case-sensitive=false"]
    code, out = _run(cmd, timeout=20)
    lines = out.splitlines() if code in (0, 1) else [out]
    # With -g, journalctl may return newest-first; short-iso timestamps sort chronologically.
    lines.sort(key=lambda l: l[:25])
    if hide_watchdog:
        lines = [l for l in lines if "[watchdog]" not in l]
    return jsonify(unit=unit, lines=lines[-n:])


@admin_bp.route("/admin/restart", methods=["POST"])
def admin_restart():
    _require_owner()
    unit = request.form.get("unit", "")
    if unit not in RESTARTABLE:
        abort(400)
    who = session["user"].get("username", "?")
    print(f"[admin] {who} restarted {unit}")
    # --no-block: return at once (restarting "web" kills this very process).
    code, out = _run(["systemctl", "--no-block", "restart", unit], timeout=15)
    if code == 0:
        flash(f"Restart {unit} zlecony.", "success")
    else:
        flash(f"Restart {unit} nie powiódł się: {out.strip()[:300]}", "danger")
    return redirect(url_for("admin.admin_home"))
