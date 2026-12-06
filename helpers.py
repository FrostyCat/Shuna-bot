import asyncio
import os
import time
from zoneinfo import ZoneInfo
from datetime import UTC, datetime, time as dt_time, timedelta

import aiohttp
from sqlalchemy import func, literal_column, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert

from coc_api import (
    get_battlelog, get_player, get_player_status, get_current_war_status, get_cwl_group_status,
    get_cwl_war, get_clan_war_league, get_clan_members, get_top_clans, ranks_known,
)
from db import Session
from models import Attack, Clan, GuildClan, GuildConfig, Player, WarAttack

WARSAW = ZoneInfo("Europe/Warsaw")

# CoC API renamed the top tier from "Legend I" to "Legend League I"; old rows keep the old name.
LEGEND_I_TIERS = ("Legend I", "Legend League I")


def is_legend_i(league_tier: str | None) -> bool:
    return league_tier in LEGEND_I_TIERS


LEGEND_TIERS = LEGEND_I_TIERS + ("Legend II", "Legend League II", "Legend III", "Legend League III")


def is_legend(league_tier: str | None) -> bool:
    """Any Legend League tier (I, II or III)."""
    return league_tier in LEGEND_TIERS


def is_gone(player) -> bool:
    """The CoC API answered 404 for this tag since its last successful refresh: the account was
    banned or deleted. Its stored league / trophies are frozen from before that, so stats skip it."""
    return (player.not_found_count or 0) > 0


def is_active_legend(player) -> bool:
    """In a Legend League tier according to the last refresh, and the account still exists."""
    return is_legend(player.league_tier) and not is_gone(player)


# Battle types stored from the battlelog: Legend League I fights are "legend",
# Legend League II/III fights are "ranked". Army stats use "legend" only.
STORED_BATTLE_TYPES = ("legend", "ranked")


def load_own_player_tags(session) -> set[str]:
    """Tags of players the bot's users care about: linked to Discord or in a clan added on a server."""
    from models import ClanMember
    linked = session.query(Player.tag).filter(Player.discord_user_id.isnot(None)).all()
    in_clans = session.query(ClanMember.player_tag).distinct().all()
    return {t for (t,) in linked} | {t for (t,) in in_clans}


# Legend day resets at 05:00 UTC all year (7:00 Warsaw in summer, 6:00 in winter).
LEGEND_RESET_UTC = dt_time(hour=5, minute=0, tzinfo=UTC)


def legend_day_start(ts: datetime) -> datetime:
    """Start (UTC) of the legend day containing ts. Naive datetimes are treated as UTC."""
    ts = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
    start = ts.replace(hour=LEGEND_RESET_UTC.hour, minute=LEGEND_RESET_UTC.minute, second=0, microsecond=0)
    return start - timedelta(days=1) if ts < start else start

_NOTIFY_GUILD_ID = os.getenv("NOTIFY_GUILD_ID", "")


async def notify_new_player_via_webhook(session, clan_tag: str, name: str, tag: str):
    def _get_webhook_urls():
        guild_clans = session.query(GuildClan).filter_by(clan_tag=clan_tag).all()
        urls = []
        for gc in guild_clans:
            if _NOTIFY_GUILD_ID and str(gc.guild_id) != _NOTIFY_GUILD_ID:
                continue
            config = session.query(GuildConfig).filter_by(guild_id=gc.guild_id).first()
            if config and config.notify_webhook_url:
                urls.append(config.notify_webhook_url)
        return urls

    webhook_urls = await asyncio.to_thread(_get_webhook_urls)
    if not webhook_urls:
        return

    embed = {
        "title": "New Player Tracking Started",
        "description": (
            f"**{name}** (`{tag}`) has been added to the tracking system.\n"
            f"Stats collection starts now — first-day data will be skipped to ensure accuracy."
        ),
        "color": 0xf472b6,
    }
    async with aiohttp.ClientSession() as http:
        for url in webhook_urls:
            try:
                await http.post(url, json={"embeds": [embed]})
            except Exception as e:
                print(f"Webhook notify error for {tag}: {e}")


def calculate_trophies(stars, destruction):
    if stars == 0:
        return 0
    if stars == 1:
        return min(15, 5 + destruction // 9)
    if stars == 2:
        if destruction < 50:
            return 0
        return min(32, 16 + (destruction - 50) // 3)
    if stars == 3:
        return 40
    return 0


def _battle_rows(player_id: int, battles: list[dict]) -> list[dict]:
    """Attack rows for the stored battle types of one battlelog."""
    rows, seen = [], set()
    for b in battles:
        battle_type = b.get("battleType")
        if battle_type not in STORED_BATTLE_TYPES:
            continue
        if not b.get("opponentPlayerTag"):
            continue
        # battleTimestamp is part of the dedup key: without it every refetch would insert
        # the battle again under a new now() timestamp, so skip such entries.
        created_at = _parse_battle_time(b.get("battleTimestamp"))
        if created_at is None:
            continue
        is_attack = b.get("attack", False)
        key = (created_at, b["opponentPlayerTag"], is_attack)
        if key in seen:   # one multi-row INSERT cannot touch the same key twice
            continue
        seen.add(key)
        stars = b.get("stars", 0)
        destruction = b.get("destructionPercentage", 0)
        trophies = calculate_trophies(stars, destruction)
        if not is_attack:
            trophies = -trophies
        rows.append(dict(
            player_id=player_id,
            defender=b["opponentPlayerTag"],
            opponent_name=b.get("opponentName"),
            stars=stars,
            destruction=destruction,
            trophies=trophies,
            is_attack=is_attack,
            created_at=created_at,
            army_share_code=b.get("armyShareCode"),
            battle_type=battle_type,
        ))
    return rows


def _insert_attack_rows(session, rows: list[dict]) -> int:
    """One multi-row INSERT per battlelog instead of one statement per battle.
    Returns the number of NEW battles. An existing row without opponent_name (stored
    before that column existed) gets the name filled in once; nothing else is touched."""
    if not rows:
        return 0
    stmt = pg_insert(Attack).values(rows)
    stmt = stmt.on_conflict_do_update(
        # The API has no battle id; (player, time, opponent, side) identifies a battle.
        # The old key without time dropped repeat results vs the same opponent.
        index_elements=["player_id", "created_at", "defender", "is_attack"],
        set_={"opponent_name": stmt.excluded.opponent_name},
        where=Attack.opponent_name.is_(None) & stmt.excluded.opponent_name.isnot(None),
    ).returning(literal_column("(xmax = 0)"))
    return sum(1 for (inserted,) in session.execute(stmt) if inserted)


async def fetch_player_attacks(session, player):
    battles = await get_battlelog(player.tag)
    rows = _battle_rows(player.id, battles)
    return await asyncio.to_thread(_insert_attack_rows, session, rows)


def _parse_battle_time(s) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def _parse_coc_time(s):
    return _parse_battle_time(s) or datetime.now(UTC)


def _insert_war_attack(session, clan_tag, attack, war_type, war_id, league=None, created_at=None) -> int:
    stmt = pg_insert(WarAttack).values(
        clan_tag=clan_tag,
        attacker_tag=attack["attackerTag"],
        defender_tag=attack["defenderTag"],
        stars=attack["stars"],
        destruction=attack["destructionPercentage"],
        war_type=war_type,
        war_id=war_id,
        league=league,
        created_at=created_at or datetime.now(UTC),
    ).on_conflict_do_nothing(
        index_elements=["attacker_tag", "defender_tag", "war_id"]
    )
    return session.execute(stmt).rowcount


# In-memory polling state for the worker's war loop (lost on restart, which only costs
# one extra round of requests). Keyed by clan tag / war tag.
WAR_PRIVATE_BACKOFF = 4 * 3600    # /currentwar 403: war log is private (short: it can go public)
CWL_ABSENT_BACKOFF = 6 * 3600     # /leaguegroup 404: clan not in CWL right now
_war_skip_until: dict[str, float] = {}
_cwl_skip_until: dict[str, float] = {}
# (clan_tag, warTag) pairs this clan never needs to fetch again: its own wars once stored in
# warEnded state, and the group's wars it is not part of. Per clan, because several tracked
# clans share a CWL group and each stores only its own side.
_cwl_done: set[tuple[str, str]] = set()
_war_league_cache: dict[str, tuple[str, str | None]] = {}   # clan -> (YYYY-MM, league)


async def fetch_war_attacks(session, clan_tag: str, backoff: bool = False) -> int:
    if backoff and _war_skip_until.get(clan_tag, 0) > time.monotonic():
        return 0
    status, data = await get_current_war_status(clan_tag)
    if status == 403 and backoff:
        _war_skip_until[clan_tag] = time.monotonic() + WAR_PRIVATE_BACKOFF
    if not data or data.get("state") not in ("inWar", "warEnded"):
        return 0

    war_id = data.get("startTime", "unknown")
    war_date = _parse_coc_time(data.get("endTime") or data.get("startTime"))
    attacks = [
        attack
        for member in data.get("clan", {}).get("members", [])
        for attack in member.get("attacks", [])
    ]

    def _insert_all():
        count = 0
        for attack in attacks:
            count += _insert_war_attack(session, clan_tag, attack, "war", war_id, created_at=war_date)
        session.commit()
        return count

    return await asyncio.get_running_loop().run_in_executor(None, _insert_all)


async def _cwl_league(clan_tag: str) -> str | None:
    """Clan's CWL league; it only changes between CWL seasons, so cache it per month."""
    month = datetime.now(UTC).strftime("%Y-%m")
    cached = _war_league_cache.get(clan_tag)
    if cached and cached[0] == month:
        return cached[1]
    league = await get_clan_war_league(clan_tag)
    if league is not None:
        _war_league_cache[clan_tag] = (month, league)
    return league


async def fetch_cwl_attacks(session, clan_tag: str, backoff: bool = False) -> int:
    """backoff=True (worker loop): skip clans recently seen outside CWL and CWL wars already
    stored in their final state. Explicit callers (e.g. /clan add) always fetch everything."""
    if backoff and _cwl_skip_until.get(clan_tag, 0) > time.monotonic():
        return 0
    status, group = await get_cwl_group_status(clan_tag)
    if status in (403, 404) and backoff:
        _cwl_skip_until[clan_tag] = time.monotonic() + (CWL_ABSENT_BACKOFF if status == 404 else WAR_PRIVATE_BACKOFF)
    if not group or "rounds" not in group:
        return 0

    league = await _cwl_league(clan_tag)

    war_attacks = []
    finished = []
    for round_data in group.get("rounds", []):
        for war_tag in round_data.get("warTags", []):
            if war_tag == "#0":
                continue
            if backoff and (clan_tag, war_tag) in _cwl_done:
                continue
            war = await get_cwl_war(war_tag)
            if not war:
                continue
            if war.get("clan", {}).get("tag") == clan_tag:
                our_side = war["clan"]
            elif war.get("opponent", {}).get("tag") == clan_tag:
                our_side = war["opponent"]
            else:
                if war.get("clan", {}).get("tag"):   # sides known: never this clan's war
                    _cwl_done.add((clan_tag, war_tag))
                continue
            if war.get("state") not in ("inWar", "warEnded"):
                continue
            if war.get("state") == "warEnded":
                finished.append((clan_tag, war_tag))
            war_date = _parse_coc_time(war.get("endTime") or war.get("startTime"))
            for member in our_side.get("members", []):
                for attack in member.get("attacks", []):
                    war_attacks.append((attack, war_tag, war_date))

    def _insert_all():
        count = 0
        for attack, war_tag, war_date in war_attacks:
            count += _insert_war_attack(session, clan_tag, attack, "cwl", war_tag, league=league, created_at=war_date)
        session.commit()
        return count

    count = await asyncio.to_thread(_insert_all)
    # Only after a successful commit: a finished war's attacks are final.
    _cwl_done.update(finished)
    return count


async def add_player_to_db(tag: str, session, commit=True, fetch_attacks=True):
    tag = tag.upper().replace("O", "0")
    if not tag.startswith("#"):
        tag = "#" + tag

    data = await get_player(tag)
    if not data:
        return {"success": False, "error": "Player not found"}

    tag_api, name, _trophies, _rank, th_level = data[0], data[1], data[2] if len(data) > 2 else None, data[3] if len(data) > 3 else None, data[4] if len(data) > 4 else None

    is_new = False

    def _get_or_create():
        nonlocal is_new
        p = session.query(Player).filter_by(tag=tag_api).first()
        if not p:
            p = Player(tag=tag_api, name=name, tracked_since=datetime.now(UTC), th_level=th_level)
            session.add(p)
            session.flush()
            is_new = True
        else:
            p.name = name
            if th_level is not None:
                p.th_level = th_level
        if commit:
            session.commit()
        return p

    player = await asyncio.get_running_loop().run_in_executor(None, _get_or_create)

    added = 0
    if fetch_attacks:
        added = await fetch_player_attacks(session, player)
        if commit:
            await asyncio.get_running_loop().run_in_executor(None, session.commit)

    return {"success": True, "name": name, "tag": tag_api, "added_attacks": added, "is_new": is_new}


async def refresh_one_player(tag: str, sem: asyncio.Semaphore, sleep: float = 0.0,
                             own_tags: set[str] | frozenset = frozenset(),
                             run_while: asyncio.Event | None = None):
    async with sem:
        if run_while is not None:   # checked per player, inside the semaphore, so it really pauses
            await run_while.wait()
        try:
            # All API calls first; the DB transaction below then lasts milliseconds instead
            # of spanning HTTP round trips (long transactions caused lock timeouts).
            read_at = datetime.now(UTC).replace(tzinfo=None)   # season_trophies are as of (at most) now
            status, data = await get_player_status(tag)
            if status == 404:
                await asyncio.to_thread(_mark_not_found, tag)
                return
            if not data:
                return
            tier = data[5]
            # Legend I: everyone (army stats). Legend II/III: only our own players, to keep
            # API load and table growth small (~50k L2/L3 players vs a few hundred of ours).
            battles = None
            if is_legend_i(tier) or (is_legend(tier) and tag in own_tags):
                battles = await get_battlelog(tag)
            await asyncio.to_thread(_store_player_refresh, tag, data, battles, read_at, ranks_known())
        except Exception as e:
            print(f"Error for {tag}: {e}")
        if sleep:
            await asyncio.sleep(sleep)


def _mark_not_found(tag: str):
    session = Session()
    try:
        session.query(Player).filter_by(tag=tag).update(
            {Player.not_found_count: Player.not_found_count + 1}, synchronize_session=False)
        session.commit()
    finally:
        session.close()


def _store_player_refresh(tag: str, data: tuple, battles: list[dict] | None,
                          read_at: datetime | None = None, rank_known: bool = True):
    session = Session()
    try:
        player = session.query(Player).filter_by(tag=tag).first()
        if not player:
            return
        if rank_known:      # while the ranking can't be fetched, keep the last known rank
            player.current_rank = data[3]
        if data[2] is not None:
            player.season_trophies = data[2]
            # battles after this moment may not be in season_trophies yet (tables add them)
            player.trophies_at = read_at or datetime.now(UTC).replace(tzinfo=None)
        if data[4] is not None:
            player.th_level = data[4]
        player.league_tier = data[5]
        player.not_found_count = 0
        if battles:
            _insert_attack_rows(session, _battle_rows(player.id, battles))
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


NOT_FOUND_SKIP_AFTER = 3   # consecutive 404s before a tag is only re-checked weekly


async def refresh_all_players(concurrency: int = 10, sleep: float = 0.0, mode: str = "all",
                              run_while: asyncio.Event | None = None, recheck_dead: bool = False):
    """Refresh profiles (and battlelogs where needed). Request pacing comes from the
    rate limiter in coc_api.
    mode: "priority" = Legend I + our own players (they need battlelogs);
          "rest"     = everyone else (profile only: league / TH / trophies);
          "all"      = both.
    Tags with NOT_FOUND_SKIP_AFTER consecutive 404s are skipped unless recheck_dead
    (with mode="rest", recheck_dead also re-checks dead tags of the priority set).
    run_while: if given, each player waits until the event is set (lets a running
    long pass pause while a priority pass has the whole request budget)."""
    label = "refresh_players" if mode == "all" else f"refresh_players:{mode}"

    def _load():
        session = Session()
        try:
            own = load_own_player_tags(session)
            q = session.query(Player.tag)
            # coalesce: with a NULL tier, NOT(... IN ...) is NULL and the row would be in neither set
            priority = or_(func.coalesce(Player.league_tier, "").in_(LEGEND_I_TIERS), Player.tag.in_(own))
            if mode == "priority":
                q = q.filter(priority)
            elif mode == "rest":
                # The priority pass never re-checks dead tags, so the weekly re-check covers them here.
                q = q.filter(or_(~priority, Player.not_found_count >= NOT_FOUND_SKIP_AFTER)
                             if recheck_dead else ~priority)
            if not recheck_dead:
                q = q.filter(Player.not_found_count < NOT_FOUND_SKIP_AFTER)
            return [t for (t,) in q.all()], own
        finally:
            session.close()

    tags, own_tags = await asyncio.to_thread(_load)
    sem = asyncio.Semaphore(concurrency)
    print(f"[{label}] starting {len(tags)} players ({len(own_tags)} own)")
    t0 = time.monotonic()

    async def _one(tag):
        await refresh_one_player(tag, sem, sleep, own_tags, run_while)

    await asyncio.gather(*[_one(tag) for tag in tags])
    print(f"[{label}] done in {time.monotonic() - t0:.1f}s")


async def snapshot_ranks():
    def _do_snapshot():
        session = Session()
        try:
            count = (session.query(Player)
                     # also copies None: a player who fell out of the top 200 must not keep
                     # an old start rank (the card would compare against it for days)
                     .filter(Player.initial_rank.is_distinct_from(Player.current_rank))
                     .update({Player.initial_rank: Player.current_rank}, synchronize_session=False))
            session.commit()
            return count
        finally:
            session.close()

    count = await asyncio.to_thread(_do_snapshot)
    print(f"Rank snapshot saved for {count} players.")


def _upsert_clan_members(members: list[dict]) -> list[tuple[str, str]]:
    """Insert/update players from a /clans/{tag}/members payload (name, TH, league tier)
    in one statement and commit. Returns (tag, name) of players that were new."""
    now = datetime.now(UTC)
    rows = {}
    for m in members:
        if not isinstance(m, dict) or not m.get("tag"):
            continue
        rows[m["tag"]] = dict(
            tag=m["tag"],
            name=m.get("name"),
            th_level=m.get("townHallLevel"),
            league_tier=(m.get("leagueTier") or {}).get("name") or None,
            tracked_since=now,
        )
    if not rows:
        return []
    stmt = pg_insert(Player).values(list(rows.values()))
    stmt = stmt.on_conflict_do_update(
        index_elements=["tag"],
        set_={
            "name": stmt.excluded.name,
            "th_level": func.coalesce(stmt.excluded.th_level, Player.th_level),
            "league_tier": func.coalesce(stmt.excluded.league_tier, Player.league_tier),
            "not_found_count": 0,   # seen in a live member list, so the account exists
        },
    ).returning(Player.tag, Player.name, literal_column("(xmax = 0)").label("inserted"))
    session = Session()
    try:
        result = session.execute(stmt).all()
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    return [(tag, name) for tag, name, inserted in result if inserted]


async def refresh_all_clans():
    """Player names / TH / league tier for every member of every tracked clan, from one
    /members call per clan (previously one /players call per member). Commits per clan."""
    def _load():
        session = Session()
        try:
            return [c.tag for c in session.query(Clan).all()]
        finally:
            session.close()

    clan_tags = await asyncio.to_thread(_load)
    print(f"[refresh_clans] starting {len(clan_tags)} clans")
    t0 = time.monotonic()
    new_total = 0
    for clan_tag in clan_tags:
        try:
            members = await get_clan_members(clan_tag)
            if not members:
                continue
            new_players = await asyncio.to_thread(_upsert_clan_members, members)
            new_total += len(new_players)
            if new_players:
                session = Session()
                try:
                    for tag, name in new_players:
                        await notify_new_player_via_webhook(session, clan_tag, name, tag)
                finally:
                    await asyncio.to_thread(session.close)
        except Exception as e:
            print(f"Error for clan {clan_tag}: {e}")
    print(f"[refresh_clans] done in {time.monotonic() - t0:.1f}s ({new_total} new players)")


async def refresh_all_wars():
    session = Session()
    try:
        clan_tags = await asyncio.to_thread(lambda: [c.tag for c in session.query(Clan).all()])
    finally:
        await asyncio.to_thread(session.close)

    print(f"[refresh_wars] starting {len(clan_tags)} clans")
    t0 = time.monotonic()
    for tag in clan_tags:
        session = Session()
        try:
            war_count = await fetch_war_attacks(session, tag, backoff=True)
            cwl_count = await fetch_cwl_attacks(session, tag, backoff=True)
            if war_count or cwl_count:
                print(f"War attacks saved for {tag}: {war_count} war, {cwl_count} CWL")
        except Exception as e:
            await asyncio.to_thread(session.rollback)
            print(f"War fetch error for {tag}: {e}")
        finally:
            await asyncio.to_thread(session.close)
    now = time.monotonic()
    print(f"[refresh_wars] done in {now - t0:.1f}s "
          f"(skipping {sum(1 for t in _war_skip_until.values() if t > now)} private war logs, "
          f"{sum(1 for t in _cwl_skip_until.values() if t > now)} clans outside CWL, "
          f"{len(_cwl_done)} done clan/CWL-war pairs)")


async def sync_top_clans() -> int:
    clans = await get_top_clans(200)
    if not clans:
        return 0
    session = Session()
    added = 0
    try:
        def _insert():
            nonlocal added
            for c in clans:
                tag = c.get("tag")
                name = c.get("name", "")
                if not tag:
                    continue
                existing = session.query(Clan).filter_by(tag=tag).first()
                if not existing:
                    session.add(Clan(tag=tag, name=name, tracked_since=datetime.now(UTC)))
                    added += 1
                else:
                    existing.name = name
            session.commit()
        await asyncio.to_thread(_insert)
    except Exception as e:
        await asyncio.to_thread(session.rollback)
        print(f"[sync_top_clans] error: {e}")
    finally:
        await asyncio.to_thread(session.close)
    return added
