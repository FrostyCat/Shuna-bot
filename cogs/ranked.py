"""/ranked — weekly ranked tournament view for Legend League II/III players.

Legend League II/III play weekly ranked tournaments instead of legend days: a tournament
runs Monday 05:00 UTC -> next Monday 05:00 UTC (the API's currentLeagueSeasonId is that
start), trophies count only for the tournament, and there is no 8-per-day attack limit.
Battles come from the battlelog with battleType "ranked" (attacks.battle_type = 'ranked');
the worker stores them for players linked to Discord or in a clan added on a server, and
this command pulls the battlelog itself for anyone else.
"""
import asyncio
import math
import traceback
from datetime import UTC, datetime, timedelta

import discord

from coc_api import get_player
from db import Session
from helpers import WARSAW, is_legend, is_legend_i, legend_day_start
from models import Attack, Player
from cogs.legend import (
    LD_PREFIX, _fetch_opponent_names, _format_opponent_line, _report_view_error,
    _edit_file_kwargs, _send_file_kwargs, player_profile_url, refresh_battles, resolve_player,
    tag_autocomplete,
)
from utils.legend_card import RankedCardData, RankedCardRow, render_ranked_card

# A Monday 05:00 UTC tournament start (currentLeagueSeasonId 1796014800).
TOURNAMENT_EPOCH = datetime(2026, 11, 30, 5, 0, tzinfo=UTC)
TOURNAMENT_LENGTH = timedelta(days=7)
MAX_WEEKS_BACK = 8
RK_PREFIX = "rk"
COLOR = 0x6D28D9
RANKED_CARD_FILENAME = "ranked.png"
# Attacks per tournament (observed: Legend League II players reach 30, III players 24).
ATTACK_LIMITS = {"Legend League II": 30, "Legend II": 30, "Legend League III": 24, "Legend III": 24}


def attack_limit(tier: str | None) -> int | None:
    return ATTACK_LIMITS.get(tier or "")


def tournament_window(week_offset: int = 0, now: datetime | None = None) -> tuple[datetime, datetime]:
    """(start, end) UTC of the tournament `week_offset` weeks from the current one."""
    now = now or datetime.now(UTC)
    n = math.floor((now - TOURNAMENT_EPOCH) / TOURNAMENT_LENGTH)
    start = TOURNAMENT_EPOCH + TOURNAMENT_LENGTH * (n + week_offset)
    return start, start + TOURNAMENT_LENGTH


def _ranked_rows(session, player, start, end) -> list[Attack]:
    return (session.query(Attack)
            .filter(Attack.player_id == player.id, Attack.battle_type == "ranked",
                    Attack.created_at >= start, Attack.created_at < end)
            .order_by(Attack.created_at.asc())
            .all())


def _week_label(week_offset: int) -> str:
    if week_offset == 0:
        return "This tournament"
    if week_offset == -1:
        return "Last tournament"
    return f"{abs(week_offset)} tournaments ago"


def _fmt_day(ts: datetime) -> str:
    return f"{ts:%a} {ts.day:02d}.{ts.month:02d}"


def _field_blocks(lines: list[str], max_fields: int = 2, limit: int = 1024) -> tuple[list[str], int]:
    """Spread lines over up to `max_fields` embed fields; returns (blocks, lines shown)."""
    blocks: list[list[str]] = [[]]
    size = 0
    for line in lines:
        if size + len(line) + 1 > limit:
            if len(blocks) >= max_fields:
                break
            blocks.append([])
            size = 0
        blocks[-1].append(line)
        size += len(line) + 1
    blocks = [b for b in blocks if b]
    return ["\n".join(b) for b in blocks], sum(len(b) for b in blocks)


async def build_ranked_embed(session, player, week_offset: int, player_data=None):
    """(embed, card_file, opponents) for one tournament week of a player; card_file is None
    when the image could not be rendered (the embed then lists the battles as text).
    player_data: get_player() tuple for the live trophies/league (current week only)."""
    start, end = tournament_window(week_offset)
    rows = _ranked_rows(session, player, start, end)
    attacks = [r for r in rows if r.is_attack]
    defenses = [r for r in rows if not r.is_attack]

    atk_sum = sum(a.trophies for a in attacks)
    def_sum = sum(d.trophies for d in defenses)
    net = atk_sum + def_sum
    triples = sum(1 for a in attacks if a.stars == 3)
    avg_stars = sum(a.stars for a in attacks) / len(attacks) if attacks else 0.0

    tier = player_data[5] if player_data else player.league_tier
    now_trophies = player_data[2] if player_data else None
    tracked = player.tracked_since.replace(tzinfo=UTC) if player.tracked_since else None
    tracked_whole_week = tracked is None or tracked <= start

    league = f"**{tier}** · " if week_offset == 0 and tier else ""
    lines = [
        f"{league}{_week_label(week_offset)} ({_fmt_day(start)} → {_fmt_day(end)})",
        f"**Net {net:+}** · ⚔️ {len(attacks)} {atk_sum:+} · 🛡️ {len(defenses)} {def_sum:+}",
    ]
    if attacks:
        lines.append(f"Avg ⭐ {avg_stars:.2f} · 3⭐ {triples}/{len(attacks)} ({triples / len(attacks) * 100:.0f}%)")
    if week_offset == 0 and now_trophies is not None and is_legend(tier) and not is_legend_i(tier):
        if tracked_whole_week:
            lines.append(f"Start {now_trophies - net} → Now {now_trophies} 🏆")
        else:
            lines.append(f"Now {now_trophies} 🏆")
    if week_offset == 0:
        lines.append(f"Ends <t:{int(end.timestamp())}:R>")

    embed = discord.Embed(
        title=f"🏅 Ranked — {player.name} ({player.tag})",
        url=player_profile_url(player.tag),
        description="\n".join(lines),
        color=COLOR,
    )

    names: dict[str, str] = {}
    if rows:
        # Per legend day (05:00 UTC) of the tournament.
        days: dict[datetime, list[int]] = {}
        for r in rows:
            d = days.setdefault(legend_day_start(r.created_at), [0, 0, 0, 0])
            if r.is_attack:
                d[0] += 1
                d[1] += r.trophies
            else:
                d[2] += 1
                d[3] += r.trophies
        table = [f"{'DAY':<9} {'A':>2} {'ATK':>5} {'D':>2} {'DEF':>5} {'NET':>5}"]
        for day in sorted(days):
            a_n, a_t, d_n, d_t = days[day]
            table.append(f"{_fmt_day(day):<9} {a_n:>2} {a_t:>+5} {d_n:>2} {d_t:>+5} {a_t + d_t:>+5}")
        embed.add_field(name="📆 Days", value="```\n" + "\n".join(table) + "\n```", inline=False)

        names = await _fetch_opponent_names(session, rows)

    # ---- image card (all battles as tiles); text lists only if rendering fails
    show_live = week_offset == 0 and now_trophies is not None and is_legend(tier) and not is_legend_i(tier)
    card_file = None
    try:
        card = RankedCardData(
            name=player.name or player.tag,
            tag=player.tag,
            league=tier if week_offset == 0 else None,
            week_label=_week_label(week_offset),
            week_dates=f"{_fmt_day(start)} → {_fmt_day(end)}",
            is_finished=week_offset < 0,
            attacks=[RankedCardRow(a.stars, a.destruction, a.trophies) for a in attacks],
            defenses=[RankedCardRow(d.stars, d.destruction, d.trophies) for d in defenses],
            attack_slots=attack_limit(tier) if week_offset == 0 else None,
            start_trophies=now_trophies - net if show_live and tracked_whole_week else None,
            end_trophies=now_trophies if show_live else None,
            tracked_since=(tracked.astimezone(WARSAW).strftime("%Y-%m-%d")
                           if tracked and not tracked_whole_week and tracked < end else None),
        )
        buf = await asyncio.to_thread(render_ranked_card, card)
        card_file = discord.File(buf, filename=RANKED_CARD_FILENAME)
        embed.set_image(url=f"attachment://{RANKED_CARD_FILENAME}")
    except Exception as e:
        print(f"[ranked] card render failed for {player.tag}, falling back to text: {e!r}")
        traceback.print_exc()

    if card_file is None and rows:
        atk_lines = [_format_opponent_line(a.defender, names.get(a.defender), "⚔️", a.stars, a.destruction, a.trophies)
                     for a in reversed(attacks)]
        def_lines = [_format_opponent_line(d.defender, names.get(d.defender), "🛡️", d.stars, d.destruction, d.trophies)
                     for d in reversed(defenses)]
        for title, battle_lines in (("⚔️ Attacks", atk_lines), ("🛡️ Defenses", def_lines)):
            if not battle_lines:
                continue
            blocks, shown = _field_blocks(battle_lines)
            label = f"{title} (latest {shown} of {len(battle_lines)})" if shown < len(battle_lines) else title
            for i, block in enumerate(blocks):
                embed.add_field(name=label if i == 0 else "​", value=block, inline=False)
    elif card_file is None:
        embed.add_field(name="No ranked battles", value="No ranked battles stored for this tournament.", inline=False)

    footer = "Tournament: Monday 05:00 UTC → Monday 05:00 UTC"
    if tracked and not tracked_whole_week and tracked < end:
        footer += f" · tracked since {tracked.astimezone(WARSAW):%Y-%m-%d %H:%M}"
    embed.set_footer(text=footer)

    opponents = []
    seen = set()
    for r in reversed(rows):
        if r.defender in seen:
            continue
        seen.add(r.defender)
        icon = "⚔️" if r.is_attack else "🛡️"
        label = names.get(r.defender, r.defender)
        opponents.append((r.defender, label, f"{icon} {r.stars}⭐ {r.destruction}% {r.trophies:+} ({r.defender})"))
    return embed, card_file, opponents


def ranked_view(player_tag: str, week_offset: int = 0, opponents: list | None = None) -> discord.ui.View:
    """Stateless buttons (see the legend day buttons): never expire, survive restarts."""
    view = discord.ui.View(timeout=None, store=False)
    view.add_item(discord.ui.Button(label="◀ Week", style=discord.ButtonStyle.secondary,
                                    custom_id=f"{RK_PREFIX}:week:{player_tag}:{week_offset - 1}",
                                    disabled=week_offset <= -MAX_WEEKS_BACK))
    view.add_item(discord.ui.Button(label="Week ▶", style=discord.ButtonStyle.secondary,
                                    custom_id=f"{RK_PREFIX}:week:{player_tag}:{week_offset + 1}",
                                    disabled=week_offset >= 0))
    view.add_item(discord.ui.Button(label="🔄", style=discord.ButtonStyle.secondary,
                                    custom_id=f"{RK_PREFIX}:ref:{player_tag}:{week_offset}"))
    if opponents:
        # Handled by the legend day component handler (ld:opp), which shows the opponent's
        # legend day, or their ranked week when they are in Legend League II/III.
        view.add_item(discord.ui.Select(
            custom_id=f"{LD_PREFIX}:opp:{player_tag}:0",
            placeholder="🔍 Check an opponent...", min_values=1, max_values=1,
            options=[discord.SelectOption(label=label[:100], value=tag, description=desc[:100])
                     for tag, label, desc in opponents[:25]],
        ))
    return view


async def build_ranked_message(session, player, week_offset: int, player_data=None):
    """(embed, card_file, view) for a player's tournament week."""
    embed, card_file, opponents = await build_ranked_embed(session, player, week_offset, player_data)
    return embed, card_file, ranked_view(player.tag, week_offset, opponents)


async def _rk_show_week(interaction: discord.Interaction, player_tag: str, week_offset: int, refresh: bool):
    await interaction.response.defer()
    week_offset = max(-MAX_WEEKS_BACK, min(week_offset, 0))
    session = Session()
    try:
        player = session.query(Player).filter_by(tag=player_tag).first()
        if not player:
            await interaction.followup.send(f"❌ Player `{player_tag}` is not tracked.", ephemeral=True)
            return
        if refresh:
            await refresh_battles(session, player)
        player_data = await get_player(player.tag) if week_offset == 0 else None
        embed, card_file, view = await build_ranked_message(session, player, week_offset, player_data)
    finally:
        session.close()
    # replaces the previous card image (or a legend day card) instead of stacking it
    await interaction.edit_original_response(embed=embed, view=view, **_edit_file_kwargs(card_file))


async def handle_ranked_component(interaction: discord.Interaction) -> bool:
    if interaction.type != discord.InteractionType.component:
        return False
    custom_id = (interaction.data or {}).get("custom_id", "")
    if not custom_id.startswith(f"{RK_PREFIX}:"):
        return False
    try:
        _, action, tag, offset = custom_id.split(":")
        if action in ("week", "ref"):
            await _rk_show_week(interaction, tag, int(offset), refresh=action == "ref")
    except Exception as e:
        print(f"[ranked buttons] {custom_id}: {e}")
        traceback.print_exc()
        await _report_view_error(interaction, e)
    return True


async def render_ranked_for_tag(tag: str):
    """(embed, card_file, view, error) for /ranked."""
    session = Session()
    try:
        player, error = await resolve_player(session, tag)
        if error:
            return None, None, None, error
        player_data = await get_player(player.tag)
        tier = player_data[5] if player_data else None
        if is_legend_i(tier):
            return None, None, None, (f"ℹ️ **{player.name}** is in {tier} — legend days, not ranked tournaments. "
                                f"Use `/legendday`.")
        if not is_legend(tier):
            return None, None, None, f"❌ **{player.name}** is not in Legend League II or III (now: {tier or 'unknown'})."
        embed, card_file, view = await build_ranked_message(session, player, 0, player_data)
        return embed, card_file, view, None
    finally:
        session.close()


class RankedCog(discord.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot

    @discord.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        await handle_ranked_component(interaction)

    @discord.slash_command(
        name="ranked",
        description="Weekly ranked tournament for a Legend League II/III player",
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
    async def ranked(
        self,
        ctx: discord.ApplicationContext,
        tag: discord.Option(str, "Player tag, e.g. #ABC123", autocomplete=tag_autocomplete),
    ):
        await ctx.defer()
        embed, card_file, view, error = await render_ranked_for_tag(tag)
        if error:
            await ctx.followup.send(error)
            return
        await ctx.followup.send(embed=embed, view=view, **_send_file_kwargs(card_file))


def setup(bot: discord.Bot):
    bot.add_cog(RankedCog(bot))
