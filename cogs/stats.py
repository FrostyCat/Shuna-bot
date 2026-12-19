import asyncio
from datetime import datetime, timedelta, timezone, time as dt_time
from io import BytesIO

import discord
from discord.ext import tasks
from sqlalchemy import or_

try:
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import matplotlib.patches as mpatches
    from matplotlib.offsetbox import AnnotationBbox, OffsetImage, TextArea
    HAS_MATPLOTLIB = True
except ImportError:
    HAS_MATPLOTLIB = False

from coc_api import get_top_players
from db import Session
from helpers import legend_day_start
from models import Attack, GuildConfig, Player
from cogs.army import (categorize_ml as categorize, category_troops, category_equips, troop_icon_path,
                       equip_icon_path, TROOP_DATA, EQUIPMENT_DATA, EQUIP_MAX, ICON_MAX)

_ICON_PX = 30          # troop icon size in points
_EQUIP_PX = 22         # equipment icon size in points
_EQUIP_W = EQUIP_MAX * (_EQUIP_PX + 3) + 8     # width of the equipment column next to the axis
_icon_cache: dict = {}


def _img(path):
    if path not in _icon_cache:
        _icon_cache[path] = plt.imread(path) if path else None
    return _icon_cache[path]


def _short(name: str) -> str:
    return "".join(w[0] for w in name.split())[:3]


def _place(ax, row: int, box, x: float):
    ax.add_artist(AnnotationBbox(box, (0, row), xycoords=("axes fraction", "data"), xybox=(x, 0),
                                 boxcoords="offset points", frameon=False, box_alignment=(0.5, 0.5),
                                 annotation_clip=False))


def _icon_box(path, size: int, fallback: str, fontsize: int):
    img = _img(path)
    if img is not None:
        return OffsetImage(img, zoom=size / img.shape[1])
    # no picture yet: short name instead
    return TextArea(_short(fallback), textprops={"color": "white", "fontsize": fontsize, "fontweight": "bold"})


def _draw_category_icons(ax, row: int, label: str, equip_w: float) -> bool:
    """Left of the bar: the category's main troops, then its signature equipment (smaller).
    False = no icons (the text label is kept). equip_w = width of the equipment column (0 = none on the chart)."""
    troops = category_troops(label)
    if not troops:
        return False
    equips = category_equips(label)
    # troops: main troop leftmost, the group ends where the equipment column starts
    for k, uid in enumerate(troops):
        x = -equip_w - (len(troops) - k - 0.5) * (_ICON_PX + 4)
        _place(ax, row, _icon_box(troop_icon_path(uid), _ICON_PX, TROOP_DATA[uid][0], 9), x)
    # equipment: left-aligned in its own column so the columns line up across rows
    for k, uid in enumerate(equips):
        x = -equip_w + 2 + (k + 0.5) * (_EQUIP_PX + 3)
        _place(ax, row, _icon_box(equip_icon_path(uid), _EQUIP_PX, EQUIPMENT_DATA[uid], 7), x)
    return True


def _build_single_chart(data: list, title: str, date_label: str) -> BytesIO:
    """Build a chart for one group (Top 200 or Others) and return as BytesIO."""
    fig, ax = plt.subplots(figsize=(12, 8))
    fig.patch.set_facecolor('#2b2d31')
    ax.set_facecolor('#383a40')
    ax.set_title(f'{title}\n{date_label}', color='white', fontsize=13, fontweight='bold', pad=12)
    for spine in ('top', 'right'):
        ax.spines[spine].set_visible(False)
    for spine in ('bottom', 'left'):
        ax.spines[spine].set_color('#4e5058')

    # Percentages are shares of ALL attacks; unclassified ones are not drawn as a bar
    # but still count in the denominator (their share is shown in the title).
    total = sum(d[1] for d in data)
    data = [d for d in data if d[0] not in ('Unknown', 'Other')]
    if not data:
        ax.text(0.5, 0.5, 'No data', ha='center', va='center',
                color='#b5bac1', transform=ax.transAxes, fontsize=13)
        ax.set_xticks([])
        ax.set_yticks([])
    else:
        data   = sorted(data, key=lambda x: x[1], reverse=True)[:15]
        cats   = [d[0] for d in data]
        counts = [d[1] for d in data]
        pcts   = [c / total * 100 for c in counts]
        stars  = [d[2] for d in data]
        tri    = [d[3] for d in data]

        # Legend attacks average ~2.2*, so fixed thresholds paint everything red.
        # Colour relative to this chart's attack-weighted average instead.
        mean_s = sum(s * n for s, n in zip(stars, counts)) / sum(counts)
        band = 0.03
        colors = [
            '#57f287' if s >= mean_s + band else
            '#ed4245' if s <= mean_s - band else
            '#fee75c'
            for s in stars
        ]

        ax.barh(range(len(cats)), pcts, color=colors,
                edgecolor='#1e1f22', linewidth=0.5, height=0.7)
        ax.set_yticks(range(len(cats)))
        # Icons of the main troops instead of the category name (name stays if no icon is known).
        # the equipment column is only reserved when some row has equipment icons
        equip_w = _EQUIP_W if any(category_equips(c) for c in cats) else 0
        shown = [_draw_category_icons(ax, i, c, equip_w) for i, c in enumerate(cats)]
        ax.set_yticklabels(['' if has else c for has, c in zip(shown, cats)], color='white', fontsize=10)
        if any(shown):
            ax.tick_params(axis='y', pad=4 + ICON_MAX * (_ICON_PX + 4) + equip_w)
        ax.set_xlabel('% of attacks', color='#b5bac1', fontsize=10)
        ax.tick_params(colors='#b5bac1', length=0)
        ax.invert_yaxis()
        ax.set_xlim(0, max(pcts) * 1.75)

        for i, (pct, n, s, t) in enumerate(zip(pcts, counts, stars, tri)):
            ax.text(pct + 0.3, i, f'{pct:.1f}%  ({n})   avg {s:.2f}*   3* {t:.0f}%',
                    va='center', color='#dcddde', fontsize=9)

        patches = [
            mpatches.Patch(color='#57f287', label=f'avg >= {mean_s + band:.2f}*'),
            mpatches.Patch(color='#fee75c', label=f'avg ~ {mean_s:.2f}* (chart avg)'),
            mpatches.Patch(color='#ed4245', label=f'avg <= {mean_s - band:.2f}*'),
        ]
        ax.legend(handles=patches, loc='lower right', fontsize=9,
                  facecolor='#2b2d31', edgecolor='#4e5058',
                  labelcolor='white', framealpha=0.8)

    plt.tight_layout()
    buf = BytesIO()
    plt.savefig(buf, format='png', dpi=130, bbox_inches='tight',
                facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf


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
        # pyplot is global state: two concurrent chart builds corrupt each other.
        self._post_lock = asyncio.Lock()
        self.daily_stats.start()

    def cog_unload(self):
        self.daily_stats.cancel()

    async def _post_stats(self, ctx=None):
        if not HAS_MATPLOTLIB:
            msg = "❌ matplotlib is not installed. Run: `pip install matplotlib`"
            if ctx:
                await ctx.followup.send(msg)
            else:
                print(f"[stats] {msg}")
            return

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

        def _title(name, data, n):
            unclassified = sum(d[1] for d in data if d[0] in ('Unknown', 'Other'))
            pct = unclassified / n * 100 if n else 0
            return f"{name}  ({n:,} attacks, {pct:.0f}% unclassified)"

        print("[stats] building charts...")
        loop = asyncio.get_running_loop()
        buf_top = await loop.run_in_executor(
            None, _build_single_chart, top200_data,
            _title("Top 200 Global", top200_data, n_top), date_label
        )
        buf_oth = await loop.run_in_executor(
            None, _build_single_chart, other_data,
            _title("Others", other_data, n_oth), date_label
        )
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
