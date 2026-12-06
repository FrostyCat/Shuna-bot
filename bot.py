import asyncio
import os
from datetime import UTC, datetime

import discord
from discord.ext import commands
from dotenv import load_dotenv

import coc_api
from db import Session, init_db
from models import Player
from helpers import fetch_player_attacks

load_dotenv()

intents = discord.Intents.default()
intents.message_content = True
intents.members = True


class ShunaBot(commands.Bot):
    async def close(self):
        x_feed = self.get_cog("XFeedCog")
        if x_feed is not None and x_feed._http is not None and not x_feed._http.closed:
            await x_feed._http.close()
        await coc_api.close_session()
        await super().close()


# Commands are guild-only by default: Discord does not enforce default_member_permissions
# in DMs, so admin commands must never be reachable there. Commands that should work in DMs
# (e.g. /legendday) declare their own contexts explicitly.
bot = ShunaBot(
    command_prefix="!",
    intents=intents,
    default_command_contexts={discord.InteractionContextType.guild},
    default_command_integration_types={discord.IntegrationType.guild_install},
)

COGS = [
    "cogs.legend",
    "cogs.legend_follow",
    "cogs.ranked",
    "cogs.link",
    "cogs.player",
    "cogs.army",
    "cogs.embeds",
    "cogs.config",
    "cogs.cwl_signup",
    "cogs.x_feed",
    "cogs.stats",
    "cogs.frosty",
    "cogs.cwl_check",
    "cogs.clans",
    "cogs.status",
    "cogs.setup_server",
    "cogs.subscriptions",
]


async def watchdog():
    while True:
        print(f"[watchdog] {datetime.now().strftime('%H:%M:%S')} alive", flush=True)
        await asyncio.sleep(30)


@bot.event
async def on_ready():
    if not hasattr(bot, "launch_time"):
        bot.launch_time = datetime.now()
    print(f"Logged in as {bot.user}")
    for guild in bot.guilds:
        print(f"  - {guild.name} ({guild.id})")
    asyncio.create_task(watchdog())


@bot.event
async def on_disconnect():
    print("WARNING: Bot disconnected from Discord")


@bot.event
async def on_resumed():
    print("INFO: Bot reconnected to Discord")


def _save_command_use(name: str, guild_id: int | None, ok: bool, error: str | None = None):
    from models import CommandUse
    session = Session()
    try:
        session.add(CommandUse(created_at=datetime.now(UTC).replace(tzinfo=None), command=name[:100],
                               guild_id=str(guild_id) if guild_id else None, ok=ok,
                               error=(error or None) and error[:120]))
        session.commit()
    except Exception as e:      # statistics must never break a command
        session.rollback()
        print(f"[command_use] not saved: {e!r}"[:300])
    finally:
        session.close()


def _record_command(ctx, ok: bool, error: BaseException | None = None):
    cmd = getattr(ctx, "command", None)
    name = getattr(cmd, "qualified_name", None) or getattr(cmd, "name", None)
    if not name:
        return
    err = None
    if error is not None:
        inner = getattr(error, "original", None) or error   # ApplicationCommandInvokeError wraps the real one
        err = type(inner).__name__
    task = asyncio.create_task(asyncio.to_thread(_save_command_use, name, getattr(ctx, "guild_id", None), ok, err))
    _pending_saves.add(task)
    task.add_done_callback(_pending_saves.discard)


_pending_saves: set = set()


@bot.event
async def on_application_command_completion(ctx):
    _record_command(ctx, ok=True)


@bot.event
async def on_application_command_error(ctx, error):
    _record_command(ctx, ok=False, error=error)
    if isinstance(error, discord.errors.NotFound) and getattr(error, 'code', None) == 10062:
        return  # interaction expired (autocomplete timeout) — harmless
    raise error


@bot.command()
@commands.is_owner()
async def fetch(ctx):
    session = Session()
    players = session.query(Player).all()

    if not players:
        await ctx.send("No accounts in database ❗ Add via /legendday")
        session.close()
        return

    total_count = 0
    for p in players:
        total_count += await fetch_player_attacks(session, p)

    session.commit()
    session.close()
    await ctx.send(f"Added {total_count} new attacks 🚀")


if __name__ == "__main__":
    init_db()
    for cog in COGS:
        bot.load_extension(cog)
    from cogs.army import load_clusters
    load_clusters()
    bot.run(os.getenv("DISCORD_TOKEN"))
