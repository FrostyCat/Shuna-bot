import asyncio
from datetime import datetime, timedelta, timezone, time as dt_time
from io import BytesIO

import discord
from discord.ext import tasks
from sqlalchemy import or_

from coc_api import get_top_players
from db import Session
from helpers import legend_day_start
from models import Attack, GuildConfig, Player
from cogs.army import (categorize_ml as categorize, category_troops, category_equips, troop_icon_path,
                       equip_icon_path, TROOP_DATA, EQUIPMENT_DATA)
from utils.army_chart import ArmyRow, render_army_chart

UNCLASSIFIED = ("Unknown", "Other")


def _build_single_chart(data: list, name: str, date_label: str) -> BytesIO:
    """Chart for one group (Top 200 or Others). data = [(category, attacks, avg_stars, three_star_pct)].
    Shares are of ALL attacks; unclassified ones get no row but count in the total (shown in the subtitle)."""
    total = sum(d[1] for d in data)
    unclassified = sum(d[1] for d in data if d[0] in UNCLASSIFIED)
    rows = []
    for cat, n, avg, tri in data:
        if cat in UNCLASSIFIED:
            continue
        rows.append(ArmyRow(
            label=cat, attacks=n, avg_stars=avg, three_star_pct=tri,
            troop_icons=[(troop_icon_path(u), TROOP_DATA[u][0]) for u in category_troops(cat)],
            equip_icons=[(equip_icon_path(u), EQUIPMENT_DATA[u]) for u in category_equips(cat)],
        ))
    pct = unclassified / total * 100 if total else 0
    subtitle = f"{date_label}  ·  {total:,} attacks  ·  {pct:.0f}% unclassified"
    return render_army_chart(f"{name} — Army Meta", subtitle, rows, total)


MIN_ATTACKS = 300  # below this the chart is not meaningful (e.g. data collection outage)


def _closed_legend_day():
    """(start, end) in UTC of the last fully finished legend day."""
    end = legend_day_start(datetime.now(timezone.utc))
    return end - timedelta(days=1), end


async def _collect_stats(top200_tags: set[str], start: datetime, end: datetime):
    loop = asyncio.get_running_loop()

    def _query():
        session = Session()
        try:
            rows = (
                session.query(Attack.army_share_code, Attack.stars, Player.tag)
                .join(Player, Attack.player_id == Player.id)
                .filter(
                    Attack.is_attack == True,
                    Attack.army_share_code.isnot(None),
                    Attack.created_at >= start,
                    Attack.created_at < end,
                    # Legend League I only; NULL = rows stored before battle_type existed (all legend)
                    or_(Attack.battle_type.is_(None), Attack.battle_type == "legend"),
                )
                .all()
            )
            return [(code, stars or 0, tag) for code, stars, tag in rows]
        finally:
            session.close()

    rows = await loop.run_in_executor(None, _query)

    # {cat: [count, stars_sum, three_star_count]}
    top200: dict[str, list] = {}
    others: dict[str, list] = {}

    for code, stars, tag in rows:
        cat    = categorize(code)
        bucket = top200 if tag in top200_tags else others
        if cat not in bucket:
            bucket[cat] = [0, 0, 0]
        bucket[cat][0] += 1
        bucket[cat][1] += stars
        bucket[cat][2] += 1 if stars == 3 else 0

    def to_list(d):
        return [
            (cat, v[0], v[1] / v[0], v[2] / v[0] * 100)
            for cat, v in d.items()
        ]

    return to_list(top200), to_list(others)


class StatsCog(discord.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot
        # one stats post at a time (a second /stats_now would post everything twice)
        self._post_lock = asyncio.Lock()
        self.daily_stats.start()

    def cog_unload(self):
        self.daily_stats.cancel()

    async def _post_stats(self, ctx=None):
        async def _abort(msg: str):
            print(f"[stats] {msg}")
            if ctx:
                await ctx.followup.send(f"❌ {msg}")

        print("[stats] fetching top 200 players...")
        top_players = await get_top_players(200)
        top200_tags = {p["tag"] for p in top_players}
        print(f"[stats] got {len(top200_tags)} top players")
        if len(top200_tags) < 150:
            # API failure would silently move every top player into "Others".
            await _abort(f"Top 200 ranking unavailable ({len(top200_tags)} tags) — stats not posted.")
            return

        start, end = _closed_legend_day()
        print(f"[stats] collecting attack stats for {start:%Y-%m-%d %H:%M} – {end:%H:%M} UTC...")
        top200_data, other_data = await _collect_stats(top200_tags, start, end)
        print(f"[stats] top200={len(top200_data)} categories, others={len(other_data)} categories")

        date_label = f"Legend day {start:%Y-%m-%d}"
        n_top = sum(d[1] for d in top200_data) if top200_data else 0
        n_oth = sum(d[1] for d in other_data)  if other_data  else 0
        if n_top + n_oth < MIN_ATTACKS:
            await _abort(f"Only {n_top + n_oth} attacks with army data for {start:%Y-%m-%d} "
                         f"(minimum {MIN_ATTACKS}) — stats not posted.")
            return

        print("[stats] building charts...")
        loop = asyncio.get_running_loop()
        buf_top = await loop.run_in_executor(None, _build_single_chart, top200_data, "Top 200 Global", date_label)
        buf_oth = await loop.run_in_executor(None, _build_single_chart, other_data, "Others", date_label)
        print("[stats] charts built")

        session = Session()
        try:
            configs = await loop.run_in_executor(
                None,
                lambda: session.query(GuildConfig)
                               .filter(GuildConfig.stats_channel_id.isnot(None))
                               .all()
            )
        finally:
            session.close()

        sent = 0
        for config in configs:
            ch = self.bot.get_channel(int(config.stats_channel_id))
            if not ch:
                continue
            try:
                buf_top.seek(0)
                await ch.send(file=discord.File(buf_top, filename=f"top200_{start:%Y-%m-%d}.png"))
                buf_oth.seek(0)
                await ch.send(file=discord.File(buf_oth, filename=f"others_{start:%Y-%m-%d}.png"))
                sent += 1
            except Exception as e:
                print(f"[stats] failed to post to guild {config.guild_id}: {e}")

        if ctx:
            await ctx.followup.send(f"✅ Stats posted to {sent} channel(s).")

    # Charts cover the legend day that ended at 05:00 UTC; posting a few hours later lets the
    # worker finish pulling that day's last battles (a full refresh pass takes several hours).
    @tasks.loop(time=dt_time(hour=10, minute=5, tzinfo=timezone.utc))
    async def daily_stats(self):
        print("[stats] posting daily army stats...")
        # Never let one failure stop the loop for good.
        try:
            async with self._post_lock:
                await self._post_stats()
        except Exception:
            import traceback
            traceback.print_exc()

    @daily_stats.before_loop
    async def before_daily_stats(self):
        await self.bot.wait_until_ready()

    @discord.slash_command(
        name="set_stats_channel",
        description="Set channel for daily Legend League army stats",
        default_member_permissions=discord.Permissions(administrator=True),
    )
    async def set_stats_channel(self, ctx: discord.ApplicationContext):
        await ctx.defer(ephemeral=True)
        loop    = asyncio.get_running_loop()
        session = Session()
        try:
            def _set():
                config = session.query(GuildConfig).filter_by(guild_id=str(ctx.guild_id)).first()
                if not config:
                    config = GuildConfig(guild_id=str(ctx.guild_id))
                    session.add(config)
                config.stats_channel_id = str(ctx.channel_id)
                session.commit()
            await loop.run_in_executor(None, _set)
        finally:
            session.close()
        await ctx.followup.send(
            f"✅ Daily army stats will be posted in <#{ctx.channel_id}>.", ephemeral=True
        )

    @discord.slash_command(
        name="unset_stats_channel",
        description="Stop posting daily Legend League army stats on this server",
        default_member_permissions=discord.Permissions(administrator=True),
    )
    async def unset_stats_channel(self, ctx: discord.ApplicationContext):
        await ctx.defer(ephemeral=True)

        def _unset() -> str | None:
            session = Session()
            try:
                config = session.query(GuildConfig).filter_by(guild_id=str(ctx.guild_id)).first()
                if not config or not config.stats_channel_id:
                    return None
                old = config.stats_channel_id
                config.stats_channel_id = None
                session.commit()
                return old
            finally:
                session.close()

        old_channel = await asyncio.to_thread(_unset)
        if old_channel is None:
            await ctx.followup.send("ℹ️ No stats channel was set on this server.", ephemeral=True)
        else:
            await ctx.followup.send(
                f"✅ Daily army stats disabled (was posting in <#{old_channel}>).", ephemeral=True
            )

    @discord.slash_command(
        name="stats_now",
        description="Post Legend League army stats now (bot owner only)",
        default_member_permissions=discord.Permissions(administrator=True),
    )
    async def stats_now(self, ctx: discord.ApplicationContext):
        # Posts to every guild's stats channel, so only the bot owner may trigger it.
        if not await self.bot.is_owner(ctx.author):
            await ctx.respond("❌ Only the bot owner can use this command.", ephemeral=True)
            return
        if self._post_lock.locked():
            await ctx.respond("⏳ Stats are already being generated, try again in a moment.", ephemeral=True)
            return
        await ctx.defer()
        try:
            async with self._post_lock:
                await self._post_stats(ctx=ctx)
        except Exception as e:
            import traceback
            traceback.print_exc()
            await ctx.followup.send(f"❌ Error: `{e}`")


def setup(bot: discord.Bot):
    bot.add_cog(StatsCog(bot))
