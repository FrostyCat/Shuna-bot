import asyncio
import time
import traceback
from datetime import UTC, datetime, timedelta

import discord
from discord.ext import commands, tasks
from sqlalchemy import case, func

from coc_api import get_clan, get_clan_members, get_player, get_player_profile
from db import Session
from models import Attack, Clan, GuildClan, LegendDayRolePanel, Player
from helpers import (WARSAW, add_player_to_db, fetch_player_attacks, is_active_legend, is_legend, is_legend_i,
                     legend_day_start)
from utils.legend_card import LegendCardData, LegendCardRow, render_legend_card
from utils.table_embeds import fit_one_message, send_embeds, table_embeds

def player_profile_url(tag: str) -> str:
    return f"https://link.clashofclans.com/en?action=OpenPlayerProfile&tag={tag.replace('#', '%23')}"


def _send_file_kwargs(file: "discord.File | None") -> dict:
    """kwargs for a new message: only pass `file` when there is one (py-cord rejects file=None)."""
    return {"file": file} if file is not None else {}


async def _report_view_error(interaction: discord.Interaction, error: Exception) -> None:
    """Ephemeral error for a button/select handler, whether or not it already deferred."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(f"❌ Error: {error}", ephemeral=True)
        else:
            await interaction.response.send_message(f"❌ Error: {error}", ephemeral=True)
    except Exception:
        traceback.print_exc()


def _edit_file_kwargs(file: "discord.File | None") -> dict:
    """kwargs for editing a message: replace (or drop) the previous card image instead of stacking it."""
    kwargs = {"attachments": []}
    if file is not None:
        kwargs["file"] = file
    return kwargs


def normalize_tag(tag: str) -> str:
    tag = tag.strip().upper().replace("O", "0")
    return tag if tag.startswith("#") else "#" + tag


async def resolve_player(session, tag: str):
    """(player, error): the tracked player for a tag, added (with its battlelog) when new;
    an existing player's battlelog is pulled now so the view is current."""
    tag = normalize_tag(tag)
    player = session.query(Player).filter_by(tag=tag).first()
    if not player:
        # add_player_to_db already pulls the battlelog for a new player
        result = await add_player_to_db(tag, session)
        if not result["success"]:
            return None, "❌ " + result["error"]
        return session.query(Player).filter_by(tag=result["tag"]).first(), None
    await refresh_battles(session, player, force=True)
    return player, None


async def render_legend_day_for_tag(
    tag: str,
) -> tuple["discord.Embed | None", "discord.File | None", "discord.ui.View | None", str | None]:
    """Returns (embed, card_file, view, error). Legend League II/III players get the
    weekly ranked view instead (their battles are tournament battles, not legend days)."""
    session = Session()
    try:
        player, error = await resolve_player(session, tag)
        if error:
            return None, None, None, error

        player_data = await get_player(player.tag)
        if player_data and is_legend(player_data[5]) and not is_legend_i(player_data[5]):
            from cogs.ranked import build_ranked_message
            return await build_ranked_message(session, player, 0, player_data) + (None,)

        if is_first_day(player):
            return build_first_day_embed(player), None, None, None

        if not player_data or not is_legend(player_data[5]):
            return None, None, None, "❌ This player is not currently in Legend League."

        embed, card_file, opponents = await build_legend_embed(
            player, session, day_offset=0, season_trophies=player_data[2], rank=player_data[3],
            initial_rank=player.initial_rank)
        return embed, card_file, legend_day_view(player.tag, opponents=opponents), None
    finally:
        session.close()


SEASON_EPOCH = datetime(2026, 5, 18, 5, 0, 0, tzinfo=UTC)  # = 7:00 Warsaw (CEST)
SEASON_DURATION = timedelta(days=28)
MONTHS_EN = ["January", "February", "March", "April", "May", "June",
             "July", "August", "September", "October", "November", "December"]



def is_first_day(player, day_offset: int = 0) -> bool:
    if not player.tracked_since:
        return False
    start, end = get_day_window(day_offset)
    ts = player.tracked_since.replace(tzinfo=UTC)
    return start <= ts < end


def build_first_day_embed(player) -> discord.Embed:
    ts = player.tracked_since.replace(tzinfo=UTC).astimezone(WARSAW).strftime("%Y-%m-%d")
    embed = discord.Embed(
        title="New Player Tracking Started",
        description=(
            f"**{player.name}** (`{player.tag}`) has been added to the tracking system.\n"
            f"Stats collection starts now — first-day data will be skipped to ensure accuracy."
        ),
        color=0xf472b6,
    )
    embed.set_footer(text=f"Tracked since: {ts}")
    return embed


def current_season_epoch() -> datetime:
    now = datetime.now(UTC)
    if now < SEASON_EPOCH:
        return SEASON_EPOCH
    n = int((now - SEASON_EPOCH) / SEASON_DURATION)
    return SEASON_EPOCH + SEASON_DURATION * n


def season_label(season: int) -> str:
    epoch = current_season_epoch()
    end = epoch - SEASON_DURATION * (season - 1) + SEASON_DURATION
    return f"{MONTHS_EN[end.month - 1]} {end.year}"


def get_day_window(day_offset: int):
    start = legend_day_start(datetime.now(UTC)) + timedelta(days=day_offset)
    end = start + timedelta(days=1)
    return start, end


def get_season_window(season: int):
    epoch = current_season_epoch()
    start = epoch - SEASON_DURATION * (season - 1)
    end = start + SEASON_DURATION
    return start, end


# Per-slot fill used when a finished day has attacks but no defenses at all (no same-day
# average exists). PROVISIONAL: two observed cases were about -40 per slot; not confirmed.
ZERO_DEFENSE_FILL_PER_SLOT = -40


def get_filled_defenses(defense_trophies: list[int], day_offset: int, attack_count: int) -> tuple[int, int]:
    """Defenses the game auto-fills when a legend day ENDS.

    Since every attack guarantees a defense, a finished day is topped up only for the
    defenses the player was owed and did not get: missing = attacks - defenses (attacks
    capped at 8). Days where defenses >= attacks (e.g. 7/7, 6/6, 0/1) get no fill. Each
    filled slot uses that same day's average defense loss truncated toward zero
    (provisional: matches roughly half of the checked 8/7 days exactly); with no defenses
    that day ZERO_DEFENSE_FILL_PER_SLOT is used (provisional).

    Returns (missing_count, trophies_per_filled_slot). Today (day_offset >= 0) is never filled."""
    if day_offset >= 0:
        return 0, 0
    n = len(defense_trophies)
    missing = max(0, min(attack_count, 8) - n)
    missing = min(missing, max(0, 8 - n))
    if missing == 0:
        return 0, 0
    per_slot = int(sum(defense_trophies) / n) if n else ZERO_DEFENSE_FILL_PER_SLOT
    return missing, per_slot


def _day_rows(session, player, day_offset: int):
    """(attacks, defenses) of one legend day, chronological, last 8 of each."""
    start, end = get_day_window(day_offset)
    rows = session.query(Attack).filter(
        Attack.player_id == player.id,
        Attack.created_at >= start,
        Attack.created_at < end,
    ).order_by(Attack.created_at.asc()).all()
    attacks = [a for a in rows if a.is_attack][-8:]
    defenses = [d for d in rows if not d.is_attack][-8:]
    return attacks, defenses


def _day_net(session, player, day_offset: int) -> int:
    attacks, defenses = _day_rows(session, player, day_offset)
    def_trophies = [d.trophies for d in defenses]
    filled_count, filled_per = get_filled_defenses(def_trophies, day_offset, len(attacks))
    return sum(a.trophies for a in attacks) + sum(def_trophies) + filled_count * filled_per


def _trophies_after_day(session, player, day_offset: int, season_trophies: int | None) -> int | None:
    """Trophies at the end of a past legend day (or now, for today), walking back from the
    current trophy count. None when unknown, when the day lies before the current season, or
    when the player was not tracked for the whole day (untracked days would count as net 0)."""
    if season_trophies is None:
        return None
    if day_offset == 0:
        return season_trophies
    start, _ = get_day_window(day_offset)
    if start < current_season_epoch():
        return None
    if player.tracked_since is not None and player.tracked_since.replace(tzinfo=UTC) > start:
        return None
    return season_trophies - sum(_day_net(session, player, o) for o in range(day_offset + 1, 1))


async def _live_stats(player) -> tuple[int | None, int | None]:
    """(season_trophies, rank) from the API, falling back to the DB copy of the trophies."""
    try:
        data = await get_player(player.tag)
    except Exception:
        data = None
    if data:
        return data[2], data[3]
    return player.season_trophies, None


_NAME_CACHE_TTL = 3600.0
_name_cache: dict[str, tuple[float, str]] = {}   # tag -> (monotonic time, name)
_name_fetch_sem = asyncio.Semaphore(4)


async def _api_name(tag: str) -> str | None:
    async with _name_fetch_sem:
        data = await get_player_profile(tag)
    return data.get("name") if isinstance(data, dict) else None


async def _fetch_opponent_names(session, rows) -> dict[str, str]:
    """Opponent names for battle rows: stored opponent_name (battlelog), then the players
    table, then a short-lived cache, and only then the API (bounded concurrency).
    Previously every render/navigation click made one /players call per opponent."""
    names: dict[str, str] = {}
    for r in rows:
        if r.opponent_name:
            names.setdefault(r.defender, r.opponent_name)
    missing = list(dict.fromkeys(r.defender for r in rows if r.defender not in names))
    if missing:
        for tag, name in session.query(Player.tag, Player.name).filter(Player.tag.in_(missing)):
            if name:
                names[tag] = name
    now = time.monotonic()
    to_fetch = []
    for tag in missing:
        if tag in names:
            continue
        cached = _name_cache.get(tag)
        if cached and now - cached[0] < _NAME_CACHE_TTL:
            names[tag] = cached[1]
        else:
            to_fetch.append(tag)
    if to_fetch:
        results = await asyncio.gather(*[_api_name(t) for t in to_fetch], return_exceptions=True)
        for tag, name in zip(to_fetch, results):
            if isinstance(name, str) and name:
                names[tag] = name
                _name_cache[tag] = (now, name)
    return names


def _format_opponent_line(tag: str, name: str | None, icon: str, stars: int, destruction: int, trophies: int) -> str:
    label = name or tag
    return f"{icon} `{stars}⭐ {destruction:>3}% {trophies:>+4}` [{label}]({player_profile_url(tag)})"


LEGEND_CARD_FILENAME = "legend_day.png"


def _day_label(day_offset: int) -> str:
    if day_offset == 0:
        return "Today"
    if day_offset == -1:
        return "Yesterday"
    return f"{abs(day_offset)} days ago"


async def build_legend_embed(player, session, day_offset: int, season_trophies=None, rank=None, initial_rank=None):
    """Gathers one legend day and returns (embed, file, opponents).

    `file` is the rendered image card (discord.File, referenced by the embed image) or None
    when rendering failed and the embed carries the classic text fields instead.
    `season_trophies` is the player's CURRENT trophy count; past days walk back from it.
    `rank` / `initial_rank` are only shown for today."""
    start, _end = get_day_window(day_offset)
    attacks, defenses = _day_rows(session, player, day_offset)

    total = len(attacks)
    total_trophies = sum(a.trophies for a in attacks)
    avg_stars = sum(a.stars for a in attacks) / total if total else 0

    def_trophies = [d.trophies for d in defenses]
    total_trophies_def = sum(def_trophies)
    filled_count, filled_per = get_filled_defenses(def_trophies, day_offset, total)
    filled_trophies = filled_count * filled_per
    total_trophies_def_net = total_trophies_def + filled_trophies
    net = total_trophies + total_trophies_def_net

    end_trophies = _trophies_after_day(session, player, day_offset, season_trophies)
    start_trophies = end_trophies - net if end_trophies is not None else None
    if day_offset != 0:
        rank = initial_rank = None

    day_label = _day_label(day_offset)
    opponent_names = await _fetch_opponent_names(session, list(attacks) + list(defenses))

    tracked_str = None
    if player.tracked_since:
        tracked_str = player.tracked_since.replace(tzinfo=UTC).astimezone(WARSAW).strftime("%Y-%m-%d")

    # ---- image card
    card_file = None
    try:
        card = LegendCardData(
            name=player.name or player.tag,
            tag=player.tag,
            day_label=day_label,
            day_date=f"{start:%a}, {start:%b} {start.day}, {start.year}",
            is_finished=day_offset < 0,
            attacks=[LegendCardRow(opponent_names.get(a.defender) or a.defender, a.stars, a.destruction, a.trophies,
                                   tag=a.defender)
                     for a in attacks],
            defenses=[LegendCardRow(opponent_names.get(d.defender) or d.defender, d.stars, d.destruction, d.trophies,
                                    tag=d.defender)
                      for d in defenses],
            filled_count=filled_count,
            filled_per_slot=filled_per,
            rank=rank,
            rank_start=initial_rank if rank is not None else None,
            start_trophies=start_trophies,
            end_trophies=end_trophies,
            tracked_since=tracked_str,
        )
        buf = await asyncio.to_thread(render_legend_card, card)
        card_file = discord.File(buf, filename=LEGEND_CARD_FILENAME)
    except Exception as e:
        print(f"[legend_day] card render failed for {player.tag}, falling back to text embed: {e!r}")
        traceback.print_exc()

    embed = discord.Embed(
        title=f"📊 {player.name} ({player.tag}) — {day_label}",
        url=player_profile_url(player.tag),
        color=0x8B4513,
    )

    if card_file is not None:
        filled_str = f" (+{filled_count} filled)" if filled_count else ""
        lines = [
            f"**Net {net:+}** · ⚔️ {total}/8 {total_trophies:+} · 🛡️ {len(defenses)}/8{filled_str} {total_trophies_def_net:+}",
        ]
        if start_trophies is not None:
            end_label = "End" if day_offset < 0 else "Now"
            lines.append(f"Start {start_trophies} → {end_label} {end_trophies} 🏆")
        if rank is not None:
            lines.append(f"Rank #{rank}")
        embed.description = "\n".join(lines)
        embed.set_image(url=f"attachment://{LEGEND_CARD_FILENAME}")
    else:
        last_8 = attacks[::-1]
        last_8_def = defenses[::-1]
        attacks_text = "\n".join(
            _format_opponent_line(a.defender, opponent_names.get(a.defender), "⚔️", a.stars, a.destruction, a.trophies)
            for a in last_8
        ) or "—"
        def_lines = [
            _format_opponent_line(d.defender, opponent_names.get(d.defender), "🛡️", d.stars, d.destruction, d.trophies)
            for d in last_8_def
        ]
        if filled_count > 0:
            def_lines.append(f"🛡️ `{filled_per:>+4} x{filled_count}` (filled)")
        defenses_text = "\n".join(def_lines) or "—"

        if rank is not None and initial_rank is not None:
            diff_str = f" ({initial_rank - rank:+})" if initial_rank != rank else ""
            rank_line = f"Rank: #{rank}{diff_str} (start: #{initial_rank})\n"
        elif rank is not None:
            rank_line = f"Rank: #{rank}\n"
        else:
            rank_line = ""

        end_label = "End of day" if day_offset < 0 else "Current"
        trophy_line = f"{end_label}: {end_trophies} 🏆\n" if end_trophies is not None else ""
        reset_line = f"Reset: {start_trophies} 🏆\n" if start_trophies is not None else ""
        tracked_line = f"Tracked since: {tracked_str}\n" if tracked_str else ""

        embed.add_field(
            name="🏆 Overview",
            value=(
                f"{rank_line}{trophy_line}{reset_line}"
                f"⚔️ {total} / 🛡️ {len(defenses)}{f' (+{filled_count} filled)' if filled_count else ''}\n"
                f"Avg ⭐: {avg_stars:.2f}\n"
                f"Trophies: {total_trophies:+}\n"
                f"Defenses: {total_trophies_def_net:+}\n"
                f"Net: {net:+}\n"
                f"{tracked_line}"
            ),
            inline=False,
        )
        embed.add_field(name="⚔️ Last Attacks", value=attacks_text, inline=False)
        embed.add_field(name="🛡️ Last Defenses", value=defenses_text, inline=False)

    opponents = []
    seen_tags = set()
    for a in attacks[::-1]:
        if a.defender not in seen_tags:
            seen_tags.add(a.defender)
            label = opponent_names.get(a.defender, a.defender)
            opponents.append((a.defender, label, f"⚔️ {a.stars}⭐ {a.destruction}% {a.trophies:+} ({a.defender})"))
    for d in defenses[::-1]:
        if d.defender not in seen_tags:
            seen_tags.add(d.defender)
            label = opponent_names.get(d.defender, d.defender)
            opponents.append((d.defender, label, f"🛡️ {d.stars}⭐ {d.destruction}% {d.trophies:+} ({d.defender})"))

    return embed, card_file, opponents


def build_season_embed(player, session, season_trophies: int | None) -> discord.Embed:
    season_start, season_end = get_season_window(1)

    all_attacks = session.query(Attack).filter(
        Attack.player_id == player.id,
        Attack.created_at >= season_start,
        Attack.created_at < season_end,
    ).order_by(Attack.created_at.asc()).all()

    days: dict[int, dict] = {}
    for a in all_attacks:
        day_start = legend_day_start(a.created_at)
        day_num = (day_start - season_start).days + 1
        if day_num not in days:
            days[day_num] = {"atk": 0, "def": 0}
        if a.is_attack:
            days[day_num]["atk"] += a.trophies
        else:
            days[day_num]["def"] += a.trophies

    total_net = sum(d["atk"] + d["def"] for d in days.values())
    starting = (season_trophies - total_net) if season_trophies is not None else None

    header = f"\u200E`{'DAY':>3} {'ATK':>5} {'DEF':>5} {'+/-':>5}  {'INIT':>5}  {'FINAL':>5} `"
    lines = [header]
    cumulative = 0
    for day_num in sorted(days.keys()):
        d = days[day_num]
        net = d["atk"] + d["def"]
        init = (starting + cumulative) if starting is not None else None
        final = (init + net) if init is not None else None
        init_str = str(init) if init is not None else "—"
        final_str = str(final) if final is not None else "—"
        nums = f"{day_num:>3} {d['atk']:>+5} {d['def']:>+5} {net:>+5}  {init_str:>5}  {final_str:>5} "
        lines.append(f"\u200E`{nums}`")
        cumulative += net

    now = datetime.now(WARSAW)
    month = MONTHS_EN[now.month - 1]
    embed = discord.Embed(
        title=f"📅 Season Log — {player.name}",
        description="\n".join(lines),
        color=0x8B4513,
    )
    embed.set_footer(text=f"{month} {now.year} • {len(days)} days played")
    return embed


def build_legend_table_embeds(title: str, rows: list) -> list[discord.Embed]:
    header = f"‎`{'A/D':<5} {'ATK':>4} {'DEF':>4} {'NET':>4}  {'Reset':>5}  {'Curr':>5} `  **NAME**"
    lines = [header]
    for name, _tag, atk, deff, net, init, final, _rank, atk_n, def_n in rows:
        init_str = str(init) if init is not None else "—"
        final_str = str(final) if final is not None else "—"
        ad_str = f"{atk_n}/{def_n}"
        nums = f"{ad_str:<5} {atk:>+4} {deff:>+4} {net:>+4}  {init_str:>5}  {final_str:>5} "
        safe_name = name or "?"
        clean_name = "".join(c for c in safe_name if c.isascii() or "Ā" <= c <= "ɏ").strip() or safe_name
        lines.append(f"‎`{nums}` ‎{clean_name}")

    # Several embeds for big roles/clans; send with send_embeds (6000 chars per message).
    return table_embeds(title, header, lines[1:])


# ── Legend day buttons ──────────────────────────────────────────────────────
# Stateless: everything a click needs (player tag, day) is in the component's custom_id,
# and clicks are handled by LegendCog.on_interaction. So the buttons never expire and keep
# working after a bot restart (in-memory views died after 1 h or on restart).
# custom_ids:  ld:day:<tag>:<offset>   ld:ref:<tag>:<offset> (refresh: pulls the battlelog first)
#              ld:season:<tag>         ld:opp:<tag>:<offset> (select)
LD_PREFIX = "ld"


def legend_day_view(player_tag: str, day_offset: int = 0, opponents: list | None = None) -> discord.ui.View:
    view = discord.ui.View(timeout=None, store=False)
    view.add_item(discord.ui.Button(label="◀", style=discord.ButtonStyle.secondary,
                                    custom_id=f"{LD_PREFIX}:day:{player_tag}:{day_offset - 1}"))
    view.add_item(discord.ui.Button(label="▶", style=discord.ButtonStyle.secondary,
                                    custom_id=f"{LD_PREFIX}:day:{player_tag}:{day_offset + 1}",
                                    disabled=day_offset >= 0))
    view.add_item(discord.ui.Button(label="📅 Season", style=discord.ButtonStyle.primary,
                                    custom_id=f"{LD_PREFIX}:season:{player_tag}"))
    view.add_item(discord.ui.Button(label="🔄", style=discord.ButtonStyle.secondary,
                                    custom_id=f"{LD_PREFIX}:ref:{player_tag}:{day_offset}"))
    if opponents:
        view.add_item(discord.ui.Select(
            custom_id=f"{LD_PREFIX}:opp:{player_tag}:{day_offset}",
            placeholder="🔍 Check an opponent...", min_values=1, max_values=1,
            options=[discord.SelectOption(label=label[:100], value=tag, description=desc[:100])
                     for tag, label, desc in opponents[:25]],
        ))
    return view


def season_view(player_tag: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None, store=False)
    view.add_item(discord.ui.Button(label="◀ Back", style=discord.ButtonStyle.secondary,
                                    custom_id=f"{LD_PREFIX}:day:{player_tag}:0"))
    return view


REFRESH_COOLDOWN = 15.0                 # seconds between battlelog pulls for one tag via buttons
_last_refresh: dict[str, float] = {}


async def refresh_battles(session, player, force: bool = False) -> None:
    """Pull the latest battlelog into the DB now (the worker only does it every few minutes).
    Button clicks within REFRESH_COOLDOWN of the last pull reuse the stored data."""
    now = time.monotonic()
    if not force and now - _last_refresh.get(player.tag, 0.0) < REFRESH_COOLDOWN:
        return
    _last_refresh[player.tag] = now
    if len(_last_refresh) > 5000:
        _last_refresh.clear()
    try:
        await fetch_player_attacks(session, player)
        await asyncio.to_thread(session.commit)
    except Exception as e:
        print(f"[refresh] battlelog fetch failed for {player.tag}: {str(e)[:200]}")
        await asyncio.to_thread(session.rollback)


async def _ld_show_day(interaction: discord.Interaction, player_tag: str, day_offset: int, refresh: bool = False):
    await interaction.response.defer()
    session = Session()
    try:
        player = session.query(Player).filter_by(tag=player_tag).first()
        if not player:
            await interaction.followup.send(f"❌ Player `{player_tag}` is not tracked.", ephemeral=True)
            return
        if refresh:
            await refresh_battles(session, player)
        season_trophies, rank = await _live_stats(player)
        embed, card_file, opponents = await build_legend_embed(
            player, session, day_offset,
            season_trophies=season_trophies, rank=rank, initial_rank=player.initial_rank,
        )
    finally:
        session.close()
    await interaction.edit_original_response(
        embed=embed, view=legend_day_view(player_tag, day_offset, opponents), **_edit_file_kwargs(card_file))


async def _ld_show_season(interaction: discord.Interaction, player_tag: str):
    await interaction.response.defer()
    session = Session()
    try:
        player = session.query(Player).filter_by(tag=player_tag).first()
        if not player:
            await interaction.followup.send(f"❌ Player `{player_tag}` is not tracked.", ephemeral=True)
            return
        player_data = await get_player(player.tag)
        season_trophies = player_data[2] if player_data else None
        embed = build_season_embed(player, session, season_trophies)
    finally:
        session.close()
    # attachments=[] drops the day card image, which would otherwise linger under the season embed
    await interaction.edit_original_response(embed=embed, view=season_view(player_tag), attachments=[])


async def _ld_show_opponent(interaction: discord.Interaction, opponent_tag: str):
    await interaction.response.defer(ephemeral=True)
    embed, card_file, view, error = await render_legend_day_for_tag(opponent_tag)
    if error:
        await interaction.followup.send(error, ephemeral=True)
        return
    kwargs = {"view": view} if view else {}
    await interaction.followup.send(embed=embed, ephemeral=True, **kwargs, **_send_file_kwargs(card_file))


async def handle_legend_component(interaction: discord.Interaction) -> bool:
    """Handles ld:* component clicks. Returns False when the interaction is not ours."""
    if interaction.type != discord.InteractionType.component:
        return False
    data = interaction.data or {}
    custom_id = data.get("custom_id", "")
    if not custom_id.startswith(f"{LD_PREFIX}:"):
        return False
    try:
        parts = custom_id.split(":")
        action, tag = parts[1], parts[2]
        if action == "day":
            await _ld_show_day(interaction, tag, min(int(parts[3]), 0))
        elif action == "ref":
            await _ld_show_day(interaction, tag, min(int(parts[3]), 0), refresh=True)
        elif action == "season":
            await _ld_show_season(interaction, tag)
        elif action == "opp":
            values = data.get("values") or []
            if values:
                await _ld_show_opponent(interaction, values[0])
    except Exception as e:
        print(f"[legend_day buttons] {custom_id}: {e}")
        traceback.print_exc()
        await _report_view_error(interaction, e)
    return True


async def tag_autocomplete(ctx: discord.AutocompleteContext):
    session = Session()
    current = f"%{ctx.value}%"
    players = (
        session.query(Player)
        .filter(Player.name.ilike(current) | Player.tag.ilike(current))
        .limit(25)
        .all()
    )
    choices = [discord.OptionChoice(name=f"{p.name} ({p.tag})", value=p.tag) for p in players]
    session.close()
    return choices


async def clan_tag_autocomplete(ctx: discord.AutocompleteContext):
    session = Session()
    guild_id = str(ctx.interaction.guild_id) if ctx.interaction.guild_id else None
    current = f"%{ctx.value}%"

    clans = []
    if guild_id:
        clans = (
            session.query(Clan)
            .join(GuildClan, GuildClan.clan_tag == Clan.tag)
            .filter(
                GuildClan.guild_id == guild_id,
                Clan.name.ilike(current) | Clan.tag.ilike(current),
            )
            .order_by(GuildClan.sort_order)
            .limit(25)
            .all()
        )

    if not clans:
        clans = (
            session.query(Clan)
            .filter(Clan.name.ilike(current) | Clan.tag.ilike(current))
            .limit(25)
            .all()
        )

    choices = [discord.OptionChoice(name=f"{c.name} ({c.tag})", value=c.tag) for c in clans]
    session.close()
    return choices


async def season_autocomplete(ctx: discord.AutocompleteContext):
    session = Session()
    oldest = session.query(func.min(Attack.created_at)).scalar()
    session.close()

    if not oldest:
        return []
    if oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=UTC)

    max_seasons = max(1, int((current_season_epoch() - oldest) / SEASON_DURATION) + 2)
    current = ctx.value.lower()
    choices = []
    for i in range(1, max_seasons + 1):
        label = season_label(i)
        if not current or current in label.lower():
            choices.append(discord.OptionChoice(name=label, value=i))
    return choices[:25]


def _legend_day_role_rows(discord_ids: list[str], start, end):
    from models import DiscordUser

    session = Session()
    try:
        if not discord_ids:
            return [], set()

        existing = session.query(DiscordUser).filter(DiscordUser.discord_id.in_(discord_ids)).all()
        existing_ids = {du.discord_id for du in existing}
        for discord_id in discord_ids:
            if discord_id not in existing_ids:
                session.add(DiscordUser(discord_id=discord_id))
        session.commit()

        discord_users = (
            session.query(DiscordUser)
            .filter(DiscordUser.discord_id.in_(discord_ids))
            .all()
        )

        unlinked_ids = set()
        legend_players = []
        for du in discord_users:
            if not du.players:
                unlinked_ids.add(du.discord_id)
                continue
            for player in du.players:
                if is_active_legend(player):     # banned / deleted accounts keep a frozen Legend tier
                    legend_players.append(player)

        player_ids = [p.id for p in legend_players]
        attacks_by_player = {}
        if player_ids:
            all_attacks = (
                session.query(Attack)
                .filter(
                    Attack.player_id.in_(player_ids),
                    Attack.created_at >= start,
                    Attack.created_at < end,
                )
                .order_by(Attack.created_at.asc())
                .all()
            )
            for a in all_attacks:
                attacks_by_player.setdefault(a.player_id, []).append(a)

        rows = []
        for player in legend_players:
            player_attacks = attacks_by_player.get(player.id, [])
            attacks = [a for a in player_attacks if a.is_attack][-8:]
            defenses = [a for a in player_attacks if not a.is_attack][-8:]
            atk = sum(a.trophies for a in attacks)
            deff = sum(d.trophies for d in defenses)
            net = atk + deff
            init, cur = _row_trophies(player, attacks + defenses, session, start)
            rows.append((player.name, player.tag, atk, deff, net, init, cur, player.initial_rank, len(attacks), len(defenses)))

        return rows, unlinked_ids
    finally:
        session.close()


def _filter_sort_rows(rows: list) -> list:
    """Drop rows without trophies; highest CURRENT trophies first (then today's net)."""
    rows = [r for r in rows if r[6] is not None and r[6] > 0]
    rows.sort(key=lambda r: (r[6], r[4]), reverse=True)
    return rows


def _row_trophies(player, battles, session=None, day_start=None) -> tuple[int | None, int | None]:
    """(start of day, now) trophies for a table row. season_trophies is the profile value read at
    player.trophies_at; battles pulled after that (button refreshes, /follow) aren't in it yet,
    so they are added on top. Start = now - today's net. If the profile was read before today's
    reset, yesterday's battles after that read are added too (looked up with session)."""
    cur = player.season_trophies
    if cur is None:
        return None, None
    at = _aware(player.trophies_at)
    if at is not None:
        cur += sum(b.trophies or 0 for b in battles if _aware(b.created_at) > at)
        if session is not None and day_start is not None and at < _aware(day_start):
            earlier = (session.query(func.coalesce(func.sum(Attack.trophies), 0))
                       .filter(Attack.player_id == player.id, Attack.created_at > at.replace(tzinfo=None),
                               Attack.created_at < _aware(day_start).replace(tzinfo=None))
                       .scalar())
            cur += int(earlier or 0)
    net = sum(b.trophies or 0 for b in battles)
    return cur - net, cur


def _aware(ts):
    return ts.replace(tzinfo=UTC) if ts is not None and ts.tzinfo is None else ts


def _get_panels(guild_id: str | None = None) -> list[dict]:
    session = Session()
    try:
        q = session.query(LegendDayRolePanel)
        if guild_id is not None:
            q = q.filter_by(guild_id=guild_id)
        return [
            {"id": p.id, "guild_id": p.guild_id, "role_id": p.role_id,
             "channel_id": p.channel_id, "message_id": p.message_id}
            for p in q.all()
        ]
    finally:
        session.close()


def _add_panel(guild_id: str, role_id: str, channel_id: str) -> tuple[bool, str]:
    session = Session()
    try:
        existing = session.query(LegendDayRolePanel).filter_by(guild_id=guild_id, role_id=role_id).first()
        if existing:
            return False, "A panel for this role already exists."
        session.add(LegendDayRolePanel(guild_id=guild_id, role_id=role_id, channel_id=channel_id))
        session.commit()
        return True, ""
    finally:
        session.close()


def _remove_panel(guild_id: str, role_id: str) -> bool:
    session = Session()
    try:
        existing = session.query(LegendDayRolePanel).filter_by(guild_id=guild_id, role_id=role_id).first()
        if not existing:
            return False
        session.delete(existing)
        session.commit()
        return True
    finally:
        session.close()


def _set_panel_message_id(panel_id: int, message_id: str | None):
    session = Session()
    try:
        panel = session.query(LegendDayRolePanel).filter_by(id=panel_id).first()
        if panel:
            panel.message_id = message_id
            session.commit()
    finally:
        session.close()


class LegendCog(discord.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot
        self.update_legend_day_role_panels.start()

    def cog_unload(self):
        self.update_legend_day_role_panels.cancel()

    @discord.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        await handle_legend_component(interaction)

    @discord.slash_command(
        name="legendday",
        description="Legend day card for a player (Legend League II/III: weekly ranked view)",
        integration_types={
            discord.IntegrationType.guild_install,
            discord.IntegrationType.user_install,
        },
        contexts={
            discord.InteractionContextType.guild,
            discord.InteractionContextType.bot_dm,
            discord.InteractionContextType.private_channel,
        },
    )
    async def legend_day(
        self,
        ctx: discord.ApplicationContext,
        tag: discord.Option(str, "Player tag, e.g. #ABC123", autocomplete=tag_autocomplete),
    ):
        await ctx.defer()
        embed, card_file, view, error = await render_legend_day_for_tag(tag)
        if error:
            await ctx.followup.send(error)
            return
        kwargs = {"view": view} if view else {}
        message = await ctx.followup.send(embed=embed, **kwargs, **_send_file_kwargs(card_file))
        if view:
            view.message = message

    @discord.slash_command(name="legend_day_user", description="Legend day stats for all linked accounts of a user")
    async def legend_day_user(
        self,
        ctx: discord.ApplicationContext,
        user: discord.Option(discord.Member, "Discord user (defaults to you)", required=False, default=None),
    ):
        await ctx.defer()
        target = user or ctx.author
        session = Session()

        from models import DiscordUser
        discord_user = session.query(DiscordUser).filter_by(discord_id=str(target.id)).first()
        if not discord_user or not discord_user.players:
            await ctx.followup.send(f"❌ {target.mention} has no linked CoC accounts.")
            session.close()
            return

        start, end = get_day_window(0)
        rows = []
        for player in discord_user.players:
            if not is_active_legend(player):
                continue
            attacks = session.query(Attack).filter(
                Attack.player_id == player.id,
                Attack.created_at >= start,
                Attack.created_at < end,
                Attack.is_attack == True,
            ).order_by(Attack.created_at.asc()).all()[-8:]
            defenses = session.query(Attack).filter(
                Attack.player_id == player.id,
                Attack.created_at >= start,
                Attack.created_at < end,
                Attack.is_attack == False,
            ).order_by(Attack.created_at.asc()).all()[-8:]
            atk = sum(a.trophies for a in attacks)
            deff = sum(d.trophies for d in defenses)
            net = atk + deff
            init, cur = _row_trophies(player, attacks + defenses, session, start)
            rows.append((player.name, player.tag, atk, deff, net, init, cur, player.initial_rank, len(attacks), len(defenses)))

        session.close()
        if not rows:
            await ctx.followup.send(f"❌ {target.mention} has no accounts in Legend League (I–III).")
            return
        embeds = build_legend_table_embeds(f"📊 Legend Day — {target.display_name}", rows)
        await send_embeds(ctx.followup.send, embeds)

    @discord.slash_command(name="legend_day_role", description="Legend day stats for all accounts of users with a role")
    async def legend_day_role(
        self,
        ctx: discord.ApplicationContext,
        role: discord.Option(discord.Role, "Discord role"),
    ):
        await ctx.defer()
        start, end = get_day_window(0)

        discord_ids = [str(m.id) for m in role.members]
        rows, unlinked_ids = await asyncio.to_thread(_legend_day_role_rows, discord_ids, start, end)
        unlinked = [m.display_name for m in role.members if str(m.id) in unlinked_ids]

        if not rows:
            await ctx.followup.send(f"❌ No linked CoC accounts found for role {role.mention}.")
            return

        rows = _filter_sort_rows(rows)

        embeds = build_legend_table_embeds(f"📊 Legend Day — {role.name}", rows)
        await send_embeds(ctx.followup.send, embeds)

        if unlinked:
            await ctx.followup.send(f"⚠️ No linked accounts: {', '.join(unlinked)}")

    legend_day_role_panel = discord.SlashCommandGroup(
        "legend_day_role_panel", "Auto-updating Legend Day embed for a role (refreshes every 30 min)",
        default_member_permissions=discord.Permissions(administrator=True),
    )

    @legend_day_role_panel.command(name="add", description="Post an auto-updating Legend Day panel for a role in a channel")
    async def panel_add(
        self,
        ctx: discord.ApplicationContext,
        role: discord.Option(discord.Role, "Discord role"),
        channel: discord.Option(discord.TextChannel, "Channel to post the panel in"),
    ):
        await ctx.defer(ephemeral=True)
        ok, error = await asyncio.to_thread(_add_panel, str(ctx.guild_id), str(role.id), str(channel.id))
        if not ok:
            await ctx.followup.send(f"❌ {error}", ephemeral=True)
            return
        await ctx.followup.send(
            f"✅ Panel created for {role.mention} in {channel.mention}. It will post shortly and refresh every 30 minutes.",
            ephemeral=True,
        )
        await self._refresh_panels(guild_id=str(ctx.guild_id))

    @legend_day_role_panel.command(name="remove", description="Remove an auto-updating Legend Day panel for a role")
    async def panel_remove(
        self,
        ctx: discord.ApplicationContext,
        role: discord.Option(discord.Role, "Discord role"),
    ):
        await ctx.defer(ephemeral=True)
        removed = await asyncio.to_thread(_remove_panel, str(ctx.guild_id), str(role.id))
        if removed:
            await ctx.followup.send(f"✅ Panel for {role.mention} removed.", ephemeral=True)
        else:
            await ctx.followup.send(f"❌ No panel found for {role.mention}.", ephemeral=True)

    @legend_day_role_panel.command(name="list", description="List auto-updating Legend Day panels on this server")
    async def panel_list(self, ctx: discord.ApplicationContext):
        await ctx.defer(ephemeral=True)
        panels = await asyncio.to_thread(_get_panels, str(ctx.guild_id))
        if not panels:
            await ctx.followup.send("No panels configured on this server.", ephemeral=True)
            return
        lines = [f"<@&{p['role_id']}> — <#{p['channel_id']}>" for p in panels]
        await ctx.followup.send("\n".join(lines), ephemeral=True)

    async def _refresh_panels(self, guild_id: str | None = None):
        panels = await asyncio.to_thread(_get_panels, guild_id)
        if not panels:
            return
        start, end = get_day_window(0)

        for panel in panels:
            guild = self.bot.get_guild(int(panel["guild_id"]))
            if not guild:
                continue
            role = guild.get_role(int(panel["role_id"]))
            channel = guild.get_channel(int(panel["channel_id"]))
            if not role or not channel:
                continue

            discord_ids = [str(m.id) for m in role.members]
            rows, _unlinked_ids = await asyncio.to_thread(_legend_day_role_rows, discord_ids, start, end)
            rows = _filter_sort_rows(rows)

            if rows:
                embeds = build_legend_table_embeds(f"📊 Legend Day — {role.name}", rows)
            else:
                embeds = [discord.Embed(
                    title=f"📊 Legend Day — {role.name}",
                    description="No Legend League accounts with attacks yet today.",
                    color=0x8B4513,
                )]

            message = None
            if panel["message_id"]:
                try:
                    message = await channel.fetch_message(int(panel["message_id"]))
                except (discord.NotFound, discord.Forbidden):
                    message = None

            try:
                embeds = fit_one_message(embeds)   # a panel is one message that gets edited
                if message:
                    await message.edit(embeds=embeds)
                else:
                    new_message = await channel.send(embeds=embeds)
                    await asyncio.to_thread(_set_panel_message_id, panel["id"], str(new_message.id))
            except discord.HTTPException as e:
                print(f"[legend_day_role_panel] failed to update panel {panel['id']}: {e}")

    @tasks.loop(minutes=30)
    async def update_legend_day_role_panels(self):
        # An uncaught exception stops a tasks.loop for good (it died this way on 2026-12-01).
        try:
            await self._refresh_panels()
        except Exception:
            import traceback
            traceback.print_exc()

    @update_legend_day_role_panels.before_loop
    async def before_update_legend_day_role_panels(self):
        await self.bot.wait_until_ready()

    @discord.slash_command(name="legend_day_clan", description="Legend day stats for all members of a clan")
    async def legend_day_clan(
        self,
        ctx: discord.ApplicationContext,
        tag: discord.Option(str, "Clan tag, e.g. #ABC123", autocomplete=clan_tag_autocomplete),
    ):
        await ctx.defer()

        tag = tag.upper().replace("O", "0")
        if not tag.startswith("#"):
            tag = "#" + tag

        session = Session()
        clan = session.query(Clan).filter_by(tag=tag).first()
        if not clan:
            data = await get_clan(tag)
            if not data:
                await ctx.followup.send("❌ Clan with the given tag was not found.")
                session.close()
                return
            clan_tag, name = data
            clan = Clan(tag=clan_tag, name=name, tracked_since=datetime.now(UTC))
            session.add(clan)
            session.commit()

        members = await get_clan_members(clan.tag)
        member_tags = {m["tag"] if isinstance(m, dict) else m for m in members}
        start, end = get_day_window(0)

        rows = []
        first_day_players = []
        for member_tag in member_tags:
            player = session.query(Player).filter_by(tag=member_tag).first()
            if not player:
                continue
            if is_first_day(player):
                first_day_players.append(player.name)
                continue
            if not is_active_legend(player):
                continue
            attacks = session.query(Attack).filter(
                Attack.player_id == player.id,
                Attack.created_at >= start,
                Attack.created_at < end,
                Attack.is_attack == True,
            ).order_by(Attack.created_at.asc()).all()[-8:]
            defenses = session.query(Attack).filter(
                Attack.player_id == player.id,
                Attack.created_at >= start,
                Attack.created_at < end,
                Attack.is_attack == False,
            ).order_by(Attack.created_at.asc()).all()[-8:]
            atk = sum(a.trophies for a in attacks)
            deff = sum(d.trophies for d in defenses)
            net = atk + deff
            init, cur = _row_trophies(player, attacks + defenses, session, start)
            rows.append((player.name, player.tag, atk, deff, net, init, cur, player.initial_rank, len(attacks), len(defenses)))

        session.close()

        if not rows:
            await ctx.followup.send("❌ No data for this clan's members.")
            return

        rows = _filter_sort_rows(rows)

        embeds = build_legend_table_embeds(f"📊 Legend Day — {clan.name}", rows)
        if first_day_players and embeds:
            embeds[0].add_field(
                name="🆕 New to tracking",
                value=("\n".join(f"• {n}" for n in first_day_players[:40])
                       + (f"\n… +{len(first_day_players) - 40} more" if len(first_day_players) > 40 else "")
                       + "\n*First-day data skipped.*")[-1024:],
                inline=False,
            )
        if clan.tracked_since and embeds:
            ts = clan.tracked_since.replace(tzinfo=UTC).astimezone(WARSAW)
            embeds[0].set_footer(text=f"{clan.tag} • tracked since {ts.strftime('%Y-%m-%d')}")
        await send_embeds(ctx.followup.send, embeds)

    @discord.slash_command(name="legend_stats_clan", description="3⭐ hit rate for clan members in legend league")
    async def legend_stats_clan(
        self,
        ctx: discord.ApplicationContext,
        tag: discord.Option(str, "Clan tag, e.g. #ABC123", autocomplete=clan_tag_autocomplete),
        season: discord.Option(int, "Season number (1=current, 2=previous...). 0 = all time", required=False, autocomplete=season_autocomplete, default=1),
    ):
        await ctx.defer()
        session = Session()

        tag = tag.upper().replace("O", "0")
        if not tag.startswith("#"):
            tag = "#" + tag

        clan = session.query(Clan).filter_by(tag=tag).first()
        is_new = not clan
        if not clan:
            data = await get_clan(tag)
            if not data:
                await ctx.followup.send("❌ Clan with the given tag was not found.")
                session.close()
                return
            clan_tag, name = data
            clan = Clan(tag=clan_tag, name=name, tracked_since=datetime.now(UTC))
            session.add(clan)
            session.commit()

        members = await get_clan_members(clan.tag)
        member_tags = {m["tag"] if isinstance(m, dict) else m for m in members}

        if is_new:
            await ctx.followup.send(f"⏳ New clan — registering {len(member_tags)} members...")
            for member_tag in member_tags:
                await add_player_to_db(member_tag, session, commit=False)
                await asyncio.sleep(0.3)
            session.commit()

        season_start, season_end = get_season_window(season) if season else (None, None)

        rows = []
        for member_tag in member_tags:
            player = session.query(Player).filter_by(tag=member_tag).first()
            if not player:
                continue
            q = session.query(Attack).filter(Attack.player_id == player.id, Attack.is_attack == True)
            if season_start:
                q = q.filter(Attack.created_at >= season_start, Attack.created_at < season_end)
            total = q.count()
            triples = q.filter(Attack.stars == 3).count()
            if total == 0:
                continue
            rows.append((player.name, triples, total, triples / total * 100))

        session.close()

        if not rows:
            await ctx.followup.send("No data for this clan's members.")
            return

        rows.sort(key=lambda r: r[3], reverse=True)

        season_label_str = season_label(season) if season else "All time"
        header = f"‎`{'#':>3} {'RATE':>6} {'HITS':>7} `  **NAME**"
        lines = [header]
        for i, (name, triples, total, rate) in enumerate(rows, 1):
            fraction = f"{triples}/{total}"
            nums = f"{i:>3} {rate:>5.1f}% {fraction:>7} "
            safe_name = name or "?"
            clean_name = "".join(c for c in safe_name if c.isascii() or "Ā" <= c <= "ɏ").strip() or safe_name
            lines.append(f"‎`{nums}` ‎{clean_name}")

        tracked_str = f" • tracked since {clan.tracked_since.replace(tzinfo=UTC).astimezone(WARSAW).strftime('%Y-%m-%d')}" if clan.tracked_since else ""
        embeds = table_embeds(f"⚔️ Legend Stats — {clan.name} — {season_label_str}", header, lines[1:],
                              footer=f"{clan.tag} • {len(rows)} players{tracked_str}")
        await send_embeds(ctx.followup.send, embeds)

    @discord.slash_command(name="legend_stats_role", description="3⭐ hit rate for all linked accounts of members with a role")
    async def legend_stats_role(
        self,
        ctx: discord.ApplicationContext,
        role: discord.Option(discord.Role, "Discord role"),
        season: discord.Option(int, "Season number (1=current, 2=previous...). Empty = all time", required=False, autocomplete=season_autocomplete, default=None),
    ):
        await ctx.defer()
        session = Session()

        from models import DiscordUser
        season_start, season_end = get_season_window(season) if season else (None, None)
        season_label_str = season_label(season) if season else "All time"

        import time
        discord_ids = [str(m.id) for m in role.members]
        print(f"[legend_stats_role] {len(discord_ids)} members, season={season}")
        t0 = time.time()

        q = session.query(
            Player.name,
            func.sum(case((Attack.stars == 3, 1), else_=0)).label("triples"),
            func.count().label("total"),
        ).join(Attack, Attack.player_id == Player.id)\
         .join(DiscordUser, DiscordUser.id == Player.discord_user_id)\
         .filter(
             DiscordUser.discord_id.in_(discord_ids),
             Attack.is_attack == True,
             Player.not_found_count == 0,     # skip banned / deleted accounts (see helpers.is_gone)
         )
        if season_start:
            q = q.filter(Attack.created_at >= season_start, Attack.created_at < season_end)
        q = q.group_by(Player.id, Player.name).having(func.count() > 0)

        rows = [
            (name, int(triples), int(total), int(triples) / int(total) * 100)
            for name, triples, total in q.all()
        ]
        print(f"[legend_stats_role] query took {time.time() - t0:.2f}s, {len(rows)} rows")

        session.close()

        if not rows:
            await ctx.followup.send(f"❌ No attack data found for role {role.mention}.")
            return

        rows.sort(key=lambda r: r[3], reverse=True)

        header = f"‎`{'#':>3} {'RATE':>6} {'HITS':>7} `  **NAME**"
        data_lines = []
        for i, (name, triples, total, rate) in enumerate(rows, 1):
            fraction = f"{triples}/{total}"
            nums = f"{i:>3} {rate:>5.1f}% {fraction:>7} "
            safe_name = name or "?"
            clean_name = "".join(c for c in safe_name if c.isascii() or "Ā" <= c <= "ɏ").strip() or safe_name
            data_lines.append(f"‎`{nums}` ‎{clean_name}")

        embeds = []
        chunk = header
        for line in data_lines:
            if len(chunk) + len(line) + 1 > 3800:
                embeds.append(chunk)
                chunk = header + "\n" + line
            else:
                chunk += "\n" + line
        if chunk:
            embeds.append(chunk)

        for i, desc in enumerate(embeds):
            e = discord.Embed(color=0x8B4513, description=desc)
            if i == 0:
                e.title = f"⚔️ Legend Stats — {role.name} — {season_label_str}"
            if i == len(embeds) - 1:
                e.set_footer(text=f"{role.name} • {len(rows)} accounts")
            await ctx.followup.send(embed=e)


def setup(bot: discord.Bot):
    bot.add_cog(LegendCog(bot))
