import asyncio
import os
import time
from zoneinfo import ZoneInfo
from datetime import UTC, datetime, time as dt_time, timedelta

import aiohttp
from sqlalchemy import or_
from sqlalchemy.dialects.postgresql import insert as pg_insert

from coc_api import (
    get_battlelog, get_player, get_current_war, get_cwl_group, get_cwl_war,
    get_clan_war_league, get_clan_members, get_top_clans,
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


async def fetch_player_attacks(session, player):
    battles = await get_battlelog(player.tag)

    def _insert_all():
        count = 0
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
            stars = b.get("stars", 0)
            destruction = b.get("destructionPercentage", 0)
            trophies = calculate_trophies(stars, destruction)
            if not is_attack:
                trophies = -trophies
            stmt = pg_insert(Attack).values(
                player_id=player.id,
                defender=b.get("opponentPlayerTag"),
                stars=stars,
                destruction=destruction,
                trophies=trophies,
                is_attack=is_attack,
                created_at=created_at,
                army_share_code=b.get("armyShareCode"),
                battle_type=battle_type,
            ).on_conflict_do_nothing(
                # The API has no battle id; (player, time, opponent, side) identifies a battle.
                # The old key without time dropped repeat results vs the same opponent.
                index_elements=["player_id", "created_at", "defender", "is_attack"]
            )
            result = session.execute(stmt)
            count += result.rowcount
        return count

    return await asyncio.get_running_loop().run_in_executor(None, _insert_all)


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


async def fetch_war_attacks(session, clan_tag: str) -> int:
    data = await get_current_war(clan_tag)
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


async def fetch_cwl_attacks(session, clan_tag: str) -> int:
    group = await get_cwl_group(clan_tag)
    if not group or "rounds" not in group:
        return 0

    league = await get_clan_war_league(clan_tag)

    war_attacks = []
    for round_data in group.get("rounds", []):
        for war_tag in round_data.get("warTags", []):
            if war_tag == "#0":
                continue
            war = await get_cwl_war(war_tag)
            if not war or war.get("state") not in ("inWar", "warEnded"):
                continue
            if war.get("clan", {}).get("tag") == clan_tag:
                our_side = war["clan"]
            elif war.get("opponent", {}).get("tag") == clan_tag:
                our_side = war["opponent"]
            else:
                continue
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

    return await asyncio.get_running_loop().run_in_executor(None, _insert_all)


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
                             own_tags: set[str] | frozenset = frozenset()):
    async with sem:
        session = Session()
        try:
            data = await get_player(tag)
            if not data:
                return
            player = await asyncio.to_thread(session.query(Player).filter_by(tag=tag).first)
            if not player:
                return
            player.current_rank = data[3]
            if data[2] is not None:
                player.season_trophies = data[2]
            if data[4] is not None:
                player.th_level = data[4]
            if len(data) > 5:
                player.league_tier = data[5]
            # Legend I: everyone (army stats). Legend II/III: only our own players, to keep
            # API load and table growth small (~50k L2/L3 players vs a few hundred of ours).
            if is_legend_i(player.league_tier) or (is_legend(player.league_tier) and tag in own_tags):
                await fetch_player_attacks(session, player)
            await asyncio.to_thread(session.commit)
        except Exception as e:
            await asyncio.to_thread(session.rollback)
            print(f"Error for {tag}: {e}")
        finally:
            await asyncio.to_thread(session.close)
        if sleep:
            await asyncio.sleep(sleep)


async def refresh_all_players(concurrency: int = 10, sleep: float = 0.0, priority_only: bool = False,
                              run_while: asyncio.Event | None = None):
    """Refresh profiles (and battlelogs where needed). Request pacing comes from the
    rate limiter in coc_api. priority_only = Legend I players + our own players only.
    run_while: if given, each player waits until the event is set (lets a running
    full refresh pause while the pre-reset sweep has the whole request budget)."""
    label = "refresh_players:priority" if priority_only else "refresh_players"

    def _load():
        session = Session()
        try:
            own = load_own_player_tags(session)
            q = session.query(Player.tag)
            if priority_only:
                q = q.filter(or_(Player.league_tier.in_(LEGEND_I_TIERS), Player.tag.in_(own)))
            return [t for (t,) in q.all()], own
        finally:
            session.close()

    tags, own_tags = await asyncio.to_thread(_load)
    sem = asyncio.Semaphore(concurrency)
    print(f"[{label}] starting {len(tags)} players ({len(own_tags)} own)")
    t0 = time.monotonic()

    async def _one(tag):
        if run_while is not None:
            await run_while.wait()
        await refresh_one_player(tag, sem, sleep, own_tags)

    await asyncio.gather(*[_one(tag) for tag in tags])
    print(f"[{label}] done in {time.monotonic() - t0:.1f}s")


async def snapshot_ranks():
    def _do_snapshot():
        session = Session()
        try:
            count = (session.query(Player)
                     .filter(Player.current_rank.isnot(None))
                     .update({Player.initial_rank: Player.current_rank}, synchronize_session=False))
            session.commit()
            return count
        finally:
            session.close()

    count = await asyncio.to_thread(_do_snapshot)
    print(f"Rank snapshot saved for {count} players.")


async def refresh_all_clans():
    session = Session()
    try:
        clans = await asyncio.to_thread(session.query(Clan).all)
    except Exception as e:
        print(f"DB error loading clans: {e}")
        await asyncio.to_thread(session.close)
        return

    print(f"[refresh_clans] starting {len(clans)} clans")
    t0 = time.monotonic()
    for clan in clans:
        try:
            members = await get_clan_members(clan.tag)
            for member in members:
                tag = member if isinstance(member, str) else member["tag"]
                result = await add_player_to_db(tag, session, commit=False, fetch_attacks=False)
                if result.get("is_new"):
                    await notify_new_player_via_webhook(session, clan.tag, result["name"], result["tag"])
                await asyncio.sleep(0.1)
        except Exception as e:
            await asyncio.to_thread(session.rollback)
            print(f"Error for clan {clan.tag}: {e}")

    await asyncio.to_thread(session.commit)
    await asyncio.to_thread(session.close)
    print(f"[refresh_clans] done in {time.monotonic() - t0:.1f}s")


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
            war_count = await fetch_war_attacks(session, tag)
            cwl_count = await fetch_cwl_attacks(session, tag)
            if war_count or cwl_count:
                print(f"War attacks saved for {tag}: {war_count} war, {cwl_count} CWL")
        except Exception as e:
            await asyncio.to_thread(session.rollback)
            print(f"War fetch error for {tag}: {e}")
        finally:
            await asyncio.to_thread(session.close)
        await asyncio.sleep(1.0)
    print(f"[refresh_wars] done in {time.monotonic() - t0:.1f}s")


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
