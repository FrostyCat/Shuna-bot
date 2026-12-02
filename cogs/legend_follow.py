"""Follow a Legend League player and get a DM for each new battle (defense / attack / both)."""
import asyncio
import json
import os
import traceback
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import discord
from discord.ext import tasks
from sqlalchemy.exc import IntegrityError

from coc_api import get_battlelog, get_player
from db import Session
from helpers import (
    STORED_BATTLE_TYPES, _battle_rows, _insert_attack_rows, _parse_battle_time,
    add_player_to_db, calculate_trophies, is_legend, legend_day_start,
)
from models import LegendFollow, Player
from cogs.legend import (
    _day_rows, _send_file_kwargs, _trophies_after_day, player_profile_url,
    render_legend_day_for_tag, tag_autocomplete,
)

MAX_FOLLOWS_PER_USER = 10
POLL_MINUTES = 2
MAX_DMS_PER_FOLLOW_PER_POLL = 5   # catch-up after downtime: only the newest few battles
# A battle shows up in the battlelog when it ends but carries its START time, so it can
# appear after a newer battle. Battles this far behind the cursor are still considered.
LOOKBACK = timedelta(minutes=30)
# Only the production bot polls (set in bot.service); a local dev bot pointed at the
# production DB must not send DMs or delete follows.
POLL_ENABLED = os.getenv("FOLLOW_POLL") == "1"
DM_BLOCKED_CODE = 50007   # Discord: "Cannot send messages to this user"
EVENT_CHOICES = {
    "Defenses": "defense",
    "Attacks": "attack",
    "Attacks and defenses": "both",
}
EVENT_LABELS = {"defense": "defenses", "attack": "attacks", "both": "attacks + defenses"}
CUSTOM_ID_PREFIX = "lfw"

# Same scope as /legend_day: usable in servers and in DMs with the bot.
_CONTEXTS = {
    discord.InteractionContextType.guild,
    discord.InteractionContextType.bot_dm,
    discord.InteractionContextType.private_channel,
}
_INTEGRATIONS = {discord.IntegrationType.guild_install, discord.IntegrationType.user_install}


def _normalize_tag(tag: str) -> str:
    tag = tag.strip().upper().replace("O", "0")
    return tag if tag.startswith("#") else "#" + tag


def _naive_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


def _army_link(code: str | None) -> str | None:
    if not code:
        return None
    return f"https://link.clashofclans.com/en?action=CopyArmy&army={quote(code, safe='')}"


def _stars(n: int) -> str:
    return "⭐" * n + "☆" * (3 - n)


def _legend_battles(battles: list[dict]) -> list[tuple[datetime, str, dict]]:
    """(naive UTC start time, battle key, battle) for stored battle types, oldest first."""
    out = []
    for b in battles:
        ts = _parse_battle_time(b.get("battleTimestamp"))
        if ts and b.get("battleType") in STORED_BATTLE_TYPES and b.get("opponentPlayerTag"):
            ts = _naive_utc(ts)
            key = f"{ts.isoformat()}|{b['opponentPlayerTag']}|{'A' if b.get('attack') else 'D'}"
            out.append((ts, key, b))
    out.sort(key=lambda x: x[0])
    return out


def _key_time(key: str) -> datetime:
    return datetime.fromisoformat(key.split("|", 1)[0])


def _prune_keys(keys: set[str], cursor: datetime) -> list[str]:
    return sorted(k for k in keys if _key_time(k) > cursor - LOOKBACK)


# ── DB helpers (run in threads) ─────────────────────────────────────────────

def _user_follows(discord_id: str) -> list[LegendFollow]:
    session = Session()
    try:
        return session.query(LegendFollow).filter_by(discord_id=discord_id).order_by(LegendFollow.id).all()
    finally:
        session.close()


def _add_follow(discord_id: str, tag: str, events: str, current_keys: list[str]) -> str:
    """'added' | 'updated' | 'limit'. current_keys = battles already in the battlelog,
    so following never DMs past battles."""
    session = Session()
    try:
        existing = session.query(LegendFollow).filter_by(discord_id=discord_id, player_tag=tag).first()
        if existing:
            existing.events = events
            session.commit()
            return "updated"
        if session.query(LegendFollow).filter_by(discord_id=discord_id).count() >= MAX_FOLLOWS_PER_USER:
            return "limit"
        now = _naive_utc(datetime.now(UTC))
        session.add(LegendFollow(discord_id=discord_id, player_tag=tag, events=events,
                                 last_notified_at=now,
                                 recent_keys=json.dumps(_prune_keys(set(current_keys), now))))
        session.commit()
        return "added"
    except IntegrityError:   # the same /follow twice at once
        session.rollback()
        return "updated"
    finally:
        session.close()


def _remove_follow(discord_id: str, tag: str) -> bool:
    session = Session()
    try:
        n = session.query(LegendFollow).filter_by(discord_id=discord_id, player_tag=tag).delete()
        session.commit()
        return n > 0
    finally:
        session.close()


def _remove_all_follows(discord_id: str) -> int:
    session = Session()
    try:
        n = session.query(LegendFollow).filter_by(discord_id=discord_id).delete()
        session.commit()
        return n
    finally:
        session.close()


def _all_follows() -> list[LegendFollow]:
    session = Session()
    try:
        return session.query(LegendFollow).all()
    finally:
        session.close()


def _save_follow_state(follow_id: int, cursor: datetime, keys: set[str]):
    session = Session()
    try:
        session.query(LegendFollow).filter_by(id=follow_id).update({
            LegendFollow.last_notified_at: cursor,
            LegendFollow.recent_keys: json.dumps(_prune_keys(keys, cursor)),
        })
        session.commit()
    finally:
        session.close()


def _player_name(tag: str) -> str | None:
    session = Session()
    try:
        row = session.query(Player.name).filter_by(tag=tag).first()
        return row[0] if row else None
    finally:
        session.close()


def _store_battles(tag: str, battles: list[dict]) -> int | None:
    """Store the battlelog so the day stats include the new battle. Returns player id."""
    session = Session()
    try:
        player = session.query(Player).filter_by(tag=tag).first()
        if not player:
            return None
        _insert_attack_rows(session, _battle_rows(player.id, battles))
        session.commit()
        return player.id
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _day_summary(tag: str, battle_ts: datetime, season_trophies: int | None) -> dict:
    """Off/Def/Net of the battle's legend day up to and including that battle, and the
    trophies at the start of the day."""
    session = Session()
    try:
        player = session.query(Player).filter_by(tag=tag).first()
        if not player:
            return {}
        today = legend_day_start(datetime.now(UTC))
        day_offset = (legend_day_start(battle_ts) - today).days
        attacks, defenses = _day_rows(session, player, day_offset)
        upto = _naive_utc(battle_ts)
        attacks = [a for a in attacks if _naive_utc(a.created_at) <= upto]
        defenses = [d for d in defenses if _naive_utc(d.created_at) <= upto]
        off = sum(a.trophies for a in attacks)
        dfn = sum(d.trophies for d in defenses)
        start = _trophies_after_day(session, player, day_offset - 1, season_trophies) if day_offset == 0 else None
        return {"name": player.name, "off": off, "off_n": len(attacks), "def": dfn,
                "def_n": len(defenses), "net": off + dfn, "start": start}
    finally:
        session.close()


# ── message ────────────────────────────────────────────────────────────────

def _build_battle_embed(tag: str, battle: dict, summary: dict, trophies: int | None,
                        rank: int | None) -> discord.Embed:
    is_attack = battle.get("attack", False)
    stars = battle.get("stars", 0)
    destruction = battle.get("destructionPercentage", 0)
    change = calculate_trophies(stars, destruction)
    change = change if is_attack else -change
    name = summary.get("name") or tag

    embed = discord.Embed(
        title=f"{'⚔️ Attack' if is_attack else '🛡️ Defense'} • {name}",
        color=0x2ECC71 if change > 0 else 0xE74C3C if change < 0 else 0x95A5A6,
        timestamp=_parse_battle_time(battle.get("battleTimestamp")),
    )
    lines = [f"{_stars(stars)} {destruction}% **{change:+d}**"]
    trophy_line = []
    if trophies is not None:
        trophy_line.append(f"🏆 **{trophies:,}**")
    if summary.get("start") is not None:
        trophy_line.append(f"start of day {summary['start']:,}")
    if rank:
        trophy_line.append(f"#{rank:,}")
    if trophy_line:
        lines.append(" • ".join(trophy_line))
    if summary:
        lines.append(f"⚔️ Off: `{summary['off']:+d}/{summary['off_n']}`")
        lines.append(f"🛡️ Def: `{summary['def']:+d}/{summary['def_n']}`")
        lines.append(f"📊 Net: `{summary['net']:+d}`")
    lines.append("")
    opp_tag = battle.get("opponentPlayerTag", "")
    opp_name = battle.get("opponentName") or opp_tag
    lines.append(f"Opponent: [{opp_name}]({player_profile_url(opp_tag)}) (`{opp_tag}`)")
    link = _army_link(battle.get("armyShareCode"))
    if link:
        lines.append(f"Army: [Copy army]({link})")
    embed.description = "\n".join(lines)
    embed.set_footer(text=f"Following {tag} • /unfollow to stop")
    return embed


def _battle_view(tag: str, opponent_tag: str) -> discord.ui.View:
    """Buttons with fixed custom_ids, handled by the cog's on_interaction listener, so they
    keep working after a bot restart (no in-memory view needed)."""
    # store=False: nothing is kept in py-cord's ViewStore per DM (it would grow forever).
    view = discord.ui.View(timeout=None, store=False)
    view.add_item(discord.ui.Button(label="Legend Day", style=discord.ButtonStyle.primary,
                                    custom_id=f"{CUSTOM_ID_PREFIX}:day:{tag}"))
    view.add_item(discord.ui.Button(label="Opponent Day", style=discord.ButtonStyle.secondary,
                                    custom_id=f"{CUSTOM_ID_PREFIX}:day:{opponent_tag}"))
    view.add_item(discord.ui.Button(label="Unfollow", style=discord.ButtonStyle.danger,
                                    custom_id=f"{CUSTOM_ID_PREFIX}:unf:{tag}"))
    return view


async def _follows_autocomplete(ctx: discord.AutocompleteContext):
    follows = await asyncio.to_thread(_user_follows, str(ctx.interaction.user.id))
    out = []
    for f in follows:
        name = await asyncio.to_thread(_player_name, f.player_tag)
        label = f"{name} ({f.player_tag})" if name else f.player_tag
        if ctx.value.lower() in label.lower():
            out.append(discord.OptionChoice(name=label[:100], value=f.player_tag))
    return out[:25]


class LegendFollowCog(discord.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot
        self._poll_sem = asyncio.Semaphore(5)
        if POLL_ENABLED:
            self.poll_follows.start()
        else:
            print("[follow] FOLLOW_POLL!=1: not polling followed players (commands still work)")

    def cog_unload(self):
        if self.poll_follows.is_running():
            self.poll_follows.cancel()

    # ── commands ───────────────────────────────────────────────────────────

    @discord.slash_command(
        name="follow", description="Get a DM for each new legend battle of a player",
        integration_types=_INTEGRATIONS, contexts=_CONTEXTS,
    )
    async def follow(
        self,
        ctx: discord.ApplicationContext,
        tag: discord.Option(str, "Player tag, e.g. #ABC123", autocomplete=tag_autocomplete),
        events: discord.Option(str, "Which battles to notify about", choices=list(EVENT_CHOICES),
                               default="Attacks and defenses"),
    ):
        await ctx.defer(ephemeral=True)
        tag = _normalize_tag(tag)
        data = await get_player(tag)
        if not data:
            await ctx.followup.send(f"❌ Player `{tag}` not found.", ephemeral=True)
            return
        tag, name, tier = data[0], data[1], data[5]
        if not is_legend(tier):
            await ctx.followup.send(f"❌ **{name}** is not in Legend League (now: {tier or 'unranked'}).",
                                    ephemeral=True)
            return

        def _ensure_player():
            session = Session()
            try:
                return session.query(Player.id).filter_by(tag=tag).first() is not None
            finally:
                session.close()
        if not await asyncio.to_thread(_ensure_player):
            session = Session()
            try:
                await add_player_to_db(tag, session)
            finally:
                await asyncio.to_thread(session.close)

        kind = EVENT_CHOICES.get(events, "both")
        current_keys = [k for _ts, k, _b in _legend_battles(await get_battlelog(tag))]
        result = await asyncio.to_thread(_add_follow, str(ctx.author.id), tag, kind, current_keys)
        if result == "limit":
            await ctx.followup.send(f"❌ You can follow up to {MAX_FOLLOWS_PER_USER} players. "
                                    "Use /unfollow first.", ephemeral=True)
            return

        if result == "added":
            # Notifications only work if the bot can DM the user: check now, not at the first battle.
            try:
                await ctx.author.send(f"🔔 You are now following **{name}** (`{tag}`) — "
                                      f"I'll DM you their {EVENT_LABELS[kind]}.")
            except (discord.Forbidden, discord.HTTPException):
                await asyncio.to_thread(_remove_follow, str(ctx.author.id), tag)
                await ctx.followup.send("❌ I can't send you direct messages. Allow DMs from server "
                                        "members (or from this app) and try again.", ephemeral=True)
                return
            await ctx.followup.send(f"✅ Following **{name}** (`{tag}`): {EVENT_LABELS[kind]}. "
                                    "Check your DMs.", ephemeral=True)
        else:
            await ctx.followup.send(f"✅ Updated **{name}** (`{tag}`): now {EVENT_LABELS[kind]}.",
                                    ephemeral=True)

    @discord.slash_command(
        name="unfollow", description="Stop legend battle DMs for a player",
        integration_types=_INTEGRATIONS, contexts=_CONTEXTS,
    )
    async def unfollow(
        self,
        ctx: discord.ApplicationContext,
        tag: discord.Option(str, "Followed player", autocomplete=_follows_autocomplete),
    ):
        tag = _normalize_tag(tag)
        removed = await asyncio.to_thread(_remove_follow, str(ctx.author.id), tag)
        await ctx.respond(f"✅ Unfollowed `{tag}`." if removed else f"ℹ️ You were not following `{tag}`.",
                          ephemeral=True)

    @discord.slash_command(
        name="following", description="List the players you follow",
        integration_types=_INTEGRATIONS, contexts=_CONTEXTS,
    )
    async def following(self, ctx: discord.ApplicationContext):
        follows = await asyncio.to_thread(_user_follows, str(ctx.author.id))
        if not follows:
            await ctx.respond("You are not following anyone. Use `/follow`.", ephemeral=True)
            return
        lines = []
        for f in follows:
            name = await asyncio.to_thread(_player_name, f.player_tag)
            lines.append(f"• **{name or '?'}** (`{f.player_tag}`) — {EVENT_LABELS.get(f.events, f.events)}")
        embed = discord.Embed(title=f"🔔 Following ({len(follows)}/{MAX_FOLLOWS_PER_USER})",
                              description="\n".join(lines), color=0x8B4513)
        await ctx.respond(embed=embed, ephemeral=True)

    # ── buttons ────────────────────────────────────────────────────────────

    @discord.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id", "")
        if not custom_id.startswith(f"{CUSTOM_ID_PREFIX}:"):
            return
        try:
            _, action, tag = custom_id.split(":", 2)
            if action == "unf":
                removed = await asyncio.to_thread(_remove_follow, str(interaction.user.id), tag)
                await interaction.response.send_message(
                    f"✅ Unfollowed `{tag}`." if removed else f"ℹ️ You were not following `{tag}`.")
            elif action == "day":
                await interaction.response.defer()
                embed, card_file, view, error = await render_legend_day_for_tag(tag)
                if error:
                    await interaction.followup.send(error)
                    return
                kwargs = {"view": view} if view else {}
                message = await interaction.followup.send(embed=embed, **kwargs, **_send_file_kwargs(card_file))
                if view:
                    view.message = message
        except Exception as e:
            traceback.print_exc()
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(f"❌ Error: {e}")
                else:
                    await interaction.response.send_message(f"❌ Error: {e}")
            except Exception:
                pass

    # ── polling ────────────────────────────────────────────────────────────

    @tasks.loop(minutes=POLL_MINUTES)
    async def poll_follows(self):
        try:
            follows = await asyncio.to_thread(_all_follows)
            by_tag: dict[str, list[LegendFollow]] = {}
            for f in follows:
                by_tag.setdefault(f.player_tag, []).append(f)
            await asyncio.gather(*[self._poll_tag(tag, fs) for tag, fs in by_tag.items()])
        except Exception:
            traceback.print_exc()

    @poll_follows.before_loop
    async def before_poll_follows(self):
        await self.bot.wait_until_ready()

    async def _poll_tag(self, tag: str, follows: list[LegendFollow]):
        async with self._poll_sem:
            try:
                await self._poll_tag_inner(tag, follows)
            except Exception as e:
                print(f"[follow] poll failed for {tag}: {e}")

    async def _poll_tag_inner(self, tag: str, follows: list[LegendFollow]):
        battles = await get_battlelog(tag)
        legend = _legend_battles(battles)
        if not legend:
            return

        pending = {}   # follow id -> (follow, handled keys, new battles)
        for f in follows:
            handled = set(json.loads(f.recent_keys or "[]"))
            window = f.last_notified_at - LOOKBACK
            new = [(ts, k, b) for ts, k, b in legend if ts > window and k not in handled]
            if new:
                pending[f.id] = (f, handled, new)
        if not pending:
            return   # nothing new for anyone

        await asyncio.to_thread(_store_battles, tag, battles)
        data = await get_player(tag)
        trophies, rank = (data[2], data[3]) if data else (None, None)

        for f, handled, new in pending.values():
            wanted = [(ts, k, b) for ts, k, b in new
                      if f.events == "both" or (f.events == "attack") == bool(b.get("attack"))]
            to_send = wanted[-MAX_DMS_PER_FOLLOW_PER_POLL:]
            send_keys = {k for _ts, k, _b in to_send}
            # Battles we deliberately skip (other event type, catch-up cap) count as handled.
            for ts, k, _b in new:
                if k not in send_keys:
                    handled.add(k)
            cursor = max([f.last_notified_at] + [ts for ts, k, _b in new if k in handled])
            await self._notify(f, tag, to_send, handled, cursor, trophies, rank)

    async def _notify(self, follow: LegendFollow, tag: str, battles: list, handled: set[str],
                      cursor: datetime, trophies, rank):
        """DM the follower; state is saved after every DM so a failure mid-batch neither
        loses nor repeats battles (unsent ones are retried next poll)."""
        user = None
        if battles:
            try:
                user = self.bot.get_user(int(follow.discord_id)) or await self.bot.fetch_user(int(follow.discord_id))
            except discord.NotFound:
                await asyncio.to_thread(_remove_all_follows, follow.discord_id)
                return
            except discord.HTTPException:
                await asyncio.to_thread(_save_follow_state, follow.id, cursor, handled)
                return

        summaries: dict[str, dict] = {}
        for i, (ts, key, b) in enumerate(battles):
            if key not in summaries:
                summaries[key] = await asyncio.to_thread(_day_summary, tag, ts.replace(tzinfo=UTC), trophies)
            # Current trophies/rank describe "now": only meaningful on the newest battle.
            latest = i == len(battles) - 1
            embed = _build_battle_embed(tag, b, summaries[key], trophies if latest else None,
                                        rank if latest else None)
            try:
                await user.send(embed=embed, view=_battle_view(tag, b.get("opponentPlayerTag", "")))
            except discord.Forbidden as e:
                if getattr(e, "code", None) == DM_BLOCKED_CODE:
                    n = await asyncio.to_thread(_remove_all_follows, follow.discord_id)
                    print(f"[follow] DMs closed for {follow.discord_id}; removed {n} follows")
                    return
                print(f"[follow] DM forbidden for {follow.discord_id} (code {getattr(e, 'code', '?')}); skipping")
                handled.add(key)   # do not retry this battle forever
                continue
            except discord.HTTPException as e:
                print(f"[follow] DM failed for {follow.discord_id}: {e}")
                break   # transient: retry the rest next poll
            handled.add(key)
            cursor = max(cursor, ts)
            await asyncio.to_thread(_save_follow_state, follow.id, cursor, handled)
        await asyncio.to_thread(_save_follow_state, follow.id, cursor, handled)


def setup(bot: discord.Bot):
    bot.add_cog(LegendFollowCog(bot))
