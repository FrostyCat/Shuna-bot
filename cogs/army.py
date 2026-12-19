import re
import os
import json
import asyncio
import discord
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse, parse_qs

from sqlalchemy import or_

from db import Session
from models import Attack

# (name, housing_space, exclude_from_category)
# IDs from clashofclans.js raw.json — match CoC army link format
TROOP_DATA = {
    # Elixir troops
    0:   ("Barbarian",          1,   True),
    1:   ("Archer",             1,   True),
    3:   ("Giant",              5,   True),
    2:   ("Goblin",             1,   True),
    4:   ("Wall Breaker",       2,   True),
    5:   ("Balloon",            5,   False),
    6:   ("Wizard",             4,   True),
    7:   ("Healer",             14,  True),
    8:   ("Dragon",             20,  False),
    9:   ("P.E.K.K.A",          25,  True),
    23:  ("Baby Dragon",        10,  True),
    24:  ("Miner",              6,   False),
    59:  ("Electro Dragon",     30,  False),
    53:  ("Yeti",               18,  False),
    65:  ("Dragon Rider",       25,  False),
    95:  ("Electro Titan",      32,  False),
    110: ("Root Rider",         20,  False),
    132: ("Thrower",            16,  False),
    177: ("Meteor Golem",       40,  False),
    208: ("Frost Yeti",         26,  False),
    210: ("Bash Buck",          28,  False),
    # Dark Elixir troops
    10:  ("Minion",             2,   True),
    11:  ("Hog Rider",          5,   False),
    12:  ("Valkyrie",           8,   True),
    13:  ("Golem",              30,  True),
    15:  ("Witch",              12,  True),
    17:  ("Lava Hound",         30,  True),
    22:  ("Bowler",             6,   True),
    58:  ("Ice Golem",          15,  True),
    82:  ("Headhunter",         6,   True),
    97:  ("Apprentice Warden",  20,  True),
    109: ("Ruin Witch",         26,  False),
    123: ("Druid",              16,  False),
    150: ("Furnace",            18,  False),
    # Super troops
    26:  ("Super Barbarian",    5,   True),
    27:  ("Super Archer",       12,  False),
    29:  ("Super Giant",        10,  True),
    55:  ("Sneaky Goblin",      3,   True),
    28:  ("Super Wall Breaker", 8,   True),
    57:  ("Rocket Balloon",     8,   False),
    83:  ("Super Wizard",       10,  True),
    81:  ("Super Dragon",       40,  False),
    63:  ("Inferno Dragon",     15,  False),
    56:  ("Super Miner",        24,  False),
    147: ("Super Yeti",         35,  False),
    84:  ("Super Minion",       12,  True),
    98:  ("Super Hog Rider",    12,  False),
    64:  ("Super Valkyrie",     20,  True),
    66:  ("Super Witch",        40,  False),
    76:  ("Ice Hound",          40,  True),
    80:  ("Super Bowler",       30,  False),
    # Siege machines
    51:  ("Wall Wrecker",       1,   False),
    52:  ("Battle Blimp",       1,   False),
    62:  ("Stone Slammer",      1,   False),
    75:  ("Siege Barracks",     1,   False),
    87:  ("Log Launcher",       1,   False),
    91:  ("Flame Flinger",      1,   False),
    92:  ("Battle Drill",       1,   False),
    135: ("Troop Launcher",     1,   False),
    188: ("Sky Wagon",          1,   False),
    # Squads (Squad Barracks, added in the late-November 2026 update).
    # Support squads are excluded from the heuristic category like their base troops.
    195: ("Barch Squad",            15,  True),
    196: ("Giant Wizard Squad",     25,  False),
    197: ("Wall Breaker Squad",     8,   True),
    198: ("Minion Squad",           12,  True),
    199: ("Balloon Squad",          16,  False),
    200: ("Golem Witch Squad",      55,  False),
    201: ("Hog Rider Squad",        48,  False),
    202: ("Miner Squad",            48,  False),
    203: ("Healer Squad",           70,  True),
    # PEKKA Titan / Baby Dragon squads get cheaper with level (46->44, 26->24); army codes carry no
    # levels, so these are the values most Legend players have (checked against full 352 armies).
    204: ("P.E.K.K.A Titan Squad",  44,  False),
    205: ("Dragons Squad",          85,  False),
    206: ("Baby Dragon Squad",      24,  False),
}

SPELL_DATA = {
    0:   ("Lightning",     1),
    1:   ("Healing",       2),
    2:   ("Rage",          2),
    3:   ("Jump",          2),
    5:   ("Freeze",        1),
    16:  ("Clone",         3),
    35:  ("Invisibility",  1),
    53:  ("Recall",        2),
    98:  ("Revive",        2),
    120: ("Totem",         1),
    123: ("Angry",         1),
    153: ("Heroic",        2),
    9:   ("Poison",        1),
    10:  ("Earthquake",    1),
    11:  ("Haste",         1),
    17:  ("Skeleton",      1),
    28:  ("Bat",           1),
    70:  ("Overgrowth",    2),
    109: ("Ice Block",     1),
}

HERO_DATA = {
    0: "Barbarian King",
    1: "Archer Queen",
    2: "Grand Warden",
    4: "Royal Champion",
    6: "Minion Prince",
    7: "Dragon Duke",
}

PET_DATA = {
    0:  "L.A.S.S.I",
    1:  "Mighty Yak",
    2:  "Electro Owl",
    3:  "Unicorn",
    4:  "Phoenix",
    7:  "Poison Lizard",
    8:  "Diggy",
    9:  "Frosty",
    10: "Spirit Fox",
    11: "Angry Jelly",
    16: "Sneezy",
    17: "Greedy Raven",
}

EQUIPMENT_DATA = {
    0:  "Barbarian Puppet",
    1:  "Rage Vial",
    2:  "Archer Puppet",
    3:  "Invisibility Vial",
    4:  "Eternal Tome",
    5:  "Life Gem",
    6:  "Seeking Shield",
    7:  "Royal Gem",
    8:  "Earthquake Boots",
    9:  "Hog Rider Puppet",
    10: "Giant Gauntlet",
    11: "Vampstache",
    12: "Haste Vial",
    13: "Rocket Spear",
    14: "Spiky Ball",
    15: "Frozen Arrow",
    16: "Monolith Arrow",
    17: "Giant Arrow",
    18: "Eternal Spark",
    19: "Heroic Torch",
    20: "Healer Puppet",
    22: "Fireball",
    24: "Rage Gem",
    32: "Snake Bracelet",
    34: "Healing Tome",
    35: "Dark Crown",
    39: "Magic Mirror",
    40: "Electro Boots",
    41: "Lavaloon Puppet",
    42: "Henchmen Puppet",
    43: "Dark Orb",
    44: "Metal Pants",
    47: "Noble Iron",
    48: "Action Figure",
    49: "Meteor Staff",
    50: "Frost Flake",
    51: "Stick Horse",
    52: "Fire Heart",
    53: "Rocket Backpack",
    56: "Stun Blaster",
    57: "Flame Blower",
    59: "Electro Fangs",
    60: "Revenge Deck",
    61: "Portal Pendant",
    63: "Blizzard Axe",
}


TROOP_IDS = sorted(TROOP_DATA.keys())
SPELL_IDS = sorted(SPELL_DATA.keys())
EQUIP_IDS = sorted(EQUIPMENT_DATA.keys())

# Reverse lookups (parse_army_link yields names); names are unique within each table.
_TROOP_ID_BY_NAME = {v[0]: k for k, v in TROOP_DATA.items()}
_SPELL_ID_BY_NAME = {v[0]: k for k, v in SPELL_DATA.items()}
_EQUIP_ID_BY_NAME = {v: k for k, v in EQUIPMENT_DATA.items()}
_TROOP_POS = {uid: i for i, uid in enumerate(TROOP_IDS)}
_SPELL_POS = {uid: i for i, uid in enumerate(SPELL_IDS)}
_EQUIP_POS = {uid: i for i, uid in enumerate(EQUIP_IDS)}

_CLUSTERS_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "army_clusters.json")

# Loaded cluster centroids: list of {"label", "centroid", "troops": [troop ids], "equips": [equipment ids]}
_clusters: list[dict] | None = None

_ASSETS = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets")
ICON_DIR = os.path.join(_ASSETS, "units")
EQUIP_ICON_DIR = os.path.join(_ASSETS, "equipment")
ICON_MIN_SHARE = 0.15   # a troop gets an icon when it fills at least this share of the army
ICON_MAX = 3
EQUIP_MIN_USE = 0.45    # equipment shown when at least ~45% of the cluster's armies bring it ...
EQUIP_MIN_LIFT = 1.5    # ... and it is used clearly more often than across all armies
EQUIP_MAX = 3


def centroid_troops(centroid) -> list[int]:
    """Main troop ids of a cluster centroid (largest housing share first)."""
    shares = [(centroid[_TROOP_POS[uid]] / 0.65, uid) for uid in TROOP_IDS]
    shares.sort(reverse=True)
    main = [uid for share, uid in shares if share >= ICON_MIN_SHARE][:ICON_MAX]
    return main or [shares[0][1]]


def centroid_equips(centroid, overall) -> list[int]:
    """Equipment that sets a cluster apart: common in it and much more common than overall.
    `overall` is the mean equipment part of all vectors (same layout as the centroid)."""
    start = len(TROOP_IDS) + len(SPELL_IDS)
    picks = []
    for j, uid in enumerate(EQUIP_IDS):
        use = centroid[start + j] / 0.20 * 8          # share of 8 equipment slots -> fraction of armies
        base = overall[start + j]
        lift = centroid[start + j] / base if base > 0 else 0
        if use >= EQUIP_MIN_USE and lift >= EQUIP_MIN_LIFT:
            picks.append((lift, uid))
    picks.sort(reverse=True)
    return [uid for _, uid in picks[:EQUIP_MAX]]


def category_equips(label: str) -> list[int]:
    for c in _clusters or []:
        if c["label"] == label:
            return c.get("equips") or []
    return []


def equip_icon_path(uid: int) -> str | None:
    path = os.path.join(EQUIP_ICON_DIR, f"{uid}.png")
    return path if os.path.exists(path) else None


def category_troops(label: str) -> list[int]:
    """Troop ids that represent a category label (for icons); [] if unknown."""
    for c in _clusters or []:
        if c["label"] == label:
            return c.get("troops") or centroid_troops(c["centroid"])
    uid = _TROOP_ID_BY_NAME.get(label)       # heuristic categories are troop names
    return [uid] if uid is not None else []


def troop_icon_path(uid: int) -> str | None:
    path = os.path.join(ICON_DIR, f"{uid}.png")
    return path if os.path.exists(path) else None


def load_clusters() -> bool:
    global _clusters
    if not os.path.exists(_CLUSTERS_PATH):
        return False
    try:
        with open(_CLUSTERS_PATH, "r") as f:
            data = json.load(f)
        # Centroids are only valid for the exact unit tables they were trained on.
        if (data.get("troop_ids") != TROOP_IDS or data.get("spell_ids") != SPELL_IDS
                or data.get("equip_ids") != EQUIP_IDS):
            _clusters = None
            print("[army] army_clusters.json was trained on different unit tables — "
                  "ignoring it (heuristic categories only). Re-run analyze_armies.py --save.")
            return False
        _clusters = data["clusters"]
        print(f"[army] loaded {len(_clusters)} clusters from army_clusters.json")
        return True
    except Exception as e:
        print(f"[army] failed to load army_clusters.json: {e}")
        return False


def army_to_vector(code: str):
    """Convert army code to feature vector (troops 65% + spells 15% + equipment 20%)."""
    try:
        import numpy as np
    except ImportError:
        return None
    try:
        parsed = parse_army_link(code)
    except Exception:
        return None

    troop_vec = np.zeros(len(TROOP_IDS))
    total_troop = 0
    for qty, name in parsed["troops"]:
        uid = _TROOP_ID_BY_NAME.get(name)
        if uid is None:
            continue
        space = qty * TROOP_DATA[uid][1]
        troop_vec[_TROOP_POS[uid]] += space
        total_troop += space

    spell_vec = np.zeros(len(SPELL_IDS))
    total_spell = 0
    for qty, name in parsed["spells"]:
        uid = _SPELL_ID_BY_NAME.get(name)
        if uid is None:
            continue
        slots = qty * SPELL_DATA[uid][1]
        spell_vec[_SPELL_POS[uid]] += slots
        total_spell += slots

    equip_vec = np.zeros(len(EQUIP_IDS))
    total_equip = 0
    for hero in parsed["heroes"]:
        for equip_name in hero["equip"]:
            uid = _EQUIP_ID_BY_NAME.get(equip_name)
            if uid is None:
                continue
            equip_vec[_EQUIP_POS[uid]] += 1
            total_equip += 1

    if total_troop == 0:
        return None

    troop_norm = troop_vec / total_troop
    spell_norm = spell_vec / total_spell if total_spell > 0 else spell_vec
    equip_norm = equip_vec / total_equip if total_equip > 0 else equip_vec

    return np.concatenate([troop_norm * 0.65, spell_norm * 0.15, equip_norm * 0.20])


_MIN_SIM = 0.70  # minimum cosine similarity to assign a known cluster label


def categorize_ml(code: str) -> str:
    """Classify army using K-means centroids if loaded, else fall back to heuristic."""
    if _clusters:
        try:
            import numpy as np
            vec = army_to_vector(code)
            if vec is not None:
                centroids = [np.array(c["centroid"]) for c in _clusters]
                sims = [
                    np.dot(vec, c) / (np.linalg.norm(vec) * np.linalg.norm(c) + 1e-9)
                    for c in centroids
                ]
                best_sim = max(sims)
                if best_sim < _MIN_SIM:
                    return "Other"
                return _clusters[int(np.argmax(sims))]["label"]
        except Exception:
            pass
    return categorize(code)


def _parse_entries(section: str) -> list[tuple[int, int]]:
    """Parse '{qty}x{id}-{qty}x{id}' into list of (qty, id)."""
    result = []
    for entry in section.split("-"):
        if "x" not in entry:
            continue
        try:
            qty, uid = map(int, entry.split("x", 1))
            result.append((qty, uid))
        except ValueError:
            continue
    return result


def _parse_heroes(section: str) -> list[dict]:
    """
    Parse hero section like '1p9e17_48-2m1p16e4_34-6p17e43_49-7p4e59_52'
    Each hero: {hero_id}[m{mastery}]p{pet_id}e{equip1}_{equip2}
    """
    heroes = []
    for part in re.split(r"(?<=[0-9])-(?=[0-9])", section):
        m = re.match(r"(\d+)(?:m\d+)?p(\d+)e(\d+)_(\d+)", part)
        if not m:
            continue
        hero_id, pet_id, eq1, eq2 = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
        heroes.append({
            "hero":  HERO_DATA.get(hero_id, f"Hero#{hero_id}"),
            "pet":   PET_DATA.get(pet_id, f"Pet#{pet_id}"),
            "equip": [
                EQUIPMENT_DATA.get(eq1, f"Equipment#{eq1}"),
                EQUIPMENT_DATA.get(eq2, f"Equipment#{eq2}"),
            ],
        })
    return heroes


def parse_army_link(text: str) -> dict:
    """
    Accepts a full army link URL or just the army code string.
    Returns dict with keys: troops, spells, heroes, cc_troops, cc_spells.
    """
    if text.startswith("http"):
        qs = parse_qs(urlparse(text).query)
        army_str = qs.get("army", [""])[0]
    else:
        army_str = text

    result = {
        "troops":    [],
        "spells":    [],
        "heroes":    [],
        "cc_troops": [],
        "cc_spells": [],
    }

    if not army_str:
        return result

    # Split into labelled sections: h, u, s, i, d
    sections = re.findall(r"([husidc])([^husidc]+)", army_str)

    for section_type, content in sections:
        if section_type == "h":
            result["heroes"] = _parse_heroes(content)
        elif section_type == "u":
            for qty, uid in _parse_entries(content):
                result["troops"].append((qty, TROOP_DATA.get(uid, (f"Troop#{uid}", 1, False))[0]))
        elif section_type == "s":
            for qty, uid in _parse_entries(content):
                result["spells"].append((qty, SPELL_DATA.get(uid, (f"Spell#{uid}", 1))[0]))
        elif section_type == "i":
            for qty, uid in _parse_entries(content):
                result["cc_troops"].append((qty, TROOP_DATA.get(uid, (f"Troop#{uid}", 1, False))[0]))
        elif section_type == "d":
            for qty, uid in _parse_entries(content):
                result["cc_spells"].append((qty, SPELL_DATA.get(uid, (f"Spell#{uid}", 1))[0]))

    return result


def parse_army_code(code: str) -> dict[str, int]:
    """Returns {category_name: total_housing_space} for the army (troops only)."""
    parsed = parse_army_link(code)
    result: dict[str, int] = {}
    for qty, name in parsed["troops"]:
        uid = _TROOP_ID_BY_NAME.get(name)
        if uid is None:
            continue
        _, space, excluded = TROOP_DATA[uid]
        if not excluded:
            result[name] = result.get(name, 0) + qty * space
    return result


def categorize(code: str) -> str:
    troops = parse_army_code(code)
    if not troops:
        return "Unknown"
    return max(troops, key=troops.get)


class ArmyCog(discord.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot

    @discord.slash_command(name="army", description="Show army composition from a CoC army link")
    async def army(
        self,
        ctx: discord.ApplicationContext,
        link: discord.Option(str, "CoC army link or army code"),
    ):
        await ctx.defer()

        parsed = parse_army_link(link.strip())
        has_data = any([parsed["troops"], parsed["spells"], parsed["heroes"], parsed["cc_troops"], parsed["cc_spells"]])
        if not has_data:
            await ctx.followup.send("❌ Could not parse this army link.")
            return

        embed = discord.Embed(title="⚔️ Army Composition", color=0x8B4513)

        if parsed["troops"]:
            embed.add_field(
                name="🗡️ Troops",
                value="\n".join(f"`{q}x` {n}" for q, n in parsed["troops"]),
                inline=True,
            )

        if parsed["spells"]:
            embed.add_field(
                name="🧪 Spells",
                value="\n".join(f"`{q}x` {n}" for q, n in parsed["spells"]),
                inline=True,
            )

        if parsed["heroes"]:
            lines = []
            for h in parsed["heroes"]:
                lines.append(f"**{h['hero']}** — {h['pet']}")
                lines.append(f"  {h['equip'][0]} · {h['equip'][1]}")
            embed.add_field(name="👑 Heroes", value="\n".join(lines), inline=False)

        if parsed["cc_troops"] or parsed["cc_spells"]:
            cc_lines = [f"`{q}x` {n}" for q, n in parsed["cc_troops"]]
            cc_lines += [f"`{q}x` {n}" for q, n in parsed["cc_spells"]]
            embed.add_field(name="🏰 Clan Castle", value="\n".join(cc_lines), inline=False)

        await ctx.followup.send(embed=embed)

    @discord.slash_command(
        name="reload_clusters",
        description="Reload army_clusters.json without restarting the bot",
        default_member_permissions=discord.Permissions(administrator=True),
    )
    async def reload_clusters_cmd(self, ctx: discord.ApplicationContext):
        await ctx.defer(ephemeral=True)
        ok = load_clusters()
        if ok:
            await ctx.followup.send(f"✅ Loaded {len(_clusters)} clusters.", ephemeral=True)
        else:
            await ctx.followup.send("❌ `army_clusters.json` not found.", ephemeral=True)

    @discord.slash_command(name="army_stats", description="Army composition stats across all players")
    async def army_stats(
        self,
        ctx: discord.ApplicationContext,
        days: discord.Option(int, "How many days back (default 3)", min_value=1, max_value=14, default=3),
    ):
        await ctx.defer()
        cutoff = datetime.now(UTC) - timedelta(days=days)

        def _load_and_group():
            # Only the needed columns, bounded by time; runs off the event loop.
            session = Session()
            try:
                rows = (
                    session.query(Attack.army_share_code, Attack.stars, Attack.trophies, Attack.is_attack)
                    .filter(
                        Attack.army_share_code.isnot(None),
                        Attack.created_at >= cutoff,
                        or_(Attack.battle_type.is_(None), Attack.battle_type == "legend"),
                    )
                    .all()
                )
            finally:
                session.close()
            atk, dfn = [], []
            for code, st, tr, is_atk in rows:
                (atk if is_atk else dfn).append((categorize_ml(code), st or 0, tr or 0))
            return atk, dfn

        attacks, defenses = await asyncio.to_thread(_load_and_group)

        if not attacks and not defenses:
            await ctx.followup.send(f"❌ No army data in the last {days} day(s).")
            return

        def build_rows(entries):
            counts: dict[str, int] = defaultdict(int)
            stars: dict[str, int] = defaultdict(int)
            trophies: dict[str, int] = defaultdict(int)
            for cat, st, tr in entries:
                counts[cat] += 1
                stars[cat] += st
                trophies[cat] += tr
            total = len(entries)
            rows = sorted(counts.items(), key=lambda x: x[1], reverse=True)
            header = f"‎`{'#':>3} {'COUNT':>6} {'%':>5} {'AVG⭐':>6} {'AVG+':>5} `  **CATEGORY**"
            lines = [header]
            for i, (cat, count) in enumerate(rows, 1):
                pct = count / total * 100
                avg_stars = stars[cat] / count
                avg_trophies = trophies[cat] / count
                nums = f"{i:>3} {count:>6} {pct:>4.1f}% {avg_stars:>5.2f}⭐ {avg_trophies:>+5.1f} "
                line = f"‎`{nums}` ‎{cat}"
                if sum(len(l) + 1 for l in lines) + len(line) > 1000:
                    lines.append(f"‎*...and {len(rows) - i + 1} more*")
                    break
                lines.append(line)
            return "\n".join(lines), total

        embed = discord.Embed(title=f"⚔️ Army Stats — All Players — last {days} day(s)", color=0x8B4513)

        if attacks:
            atk_text, atk_total = build_rows(attacks)
            embed.add_field(name=f"⚔️ Attacks ({atk_total})", value=atk_text, inline=False)

        if defenses:
            def_text, def_total = build_rows(defenses)
            embed.add_field(name=f"🛡️ Defenses ({def_total})", value=def_text, inline=False)

        embed.set_footer(text=f"{len(attacks) + len(defenses)} entries with army data")
        await ctx.followup.send(embed=embed)


def setup(bot: discord.Bot):
    bot.add_cog(ArmyCog(bot))
