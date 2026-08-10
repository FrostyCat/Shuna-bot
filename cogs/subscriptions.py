import os

import discord
from dotenv import load_dotenv

import sheets
from utils import subscription_groups

load_dotenv()

_SUB_ALLOWED_GUILD_ID = os.getenv("SUB_ALLOWED_GUILD_ID", "")
_SUB_GUILD_IDS = [int(_SUB_ALLOWED_GUILD_ID)] if _SUB_ALLOWED_GUILD_ID else None


async def group_autocomplete(ctx: discord.AutocompleteContext):
    groups = subscription_groups.list_groups(ctx.interaction.guild_id)
    current = ctx.value.lower()
    return [g for g in groups if current in g.lower()][:25]


class SubscriptionsCog(discord.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot

    sub = discord.SlashCommandGroup(
        "sub", "Manage subscriptions",
        default_member_permissions=discord.Permissions(administrator=True),
        guild_ids=_SUB_GUILD_IDS,
    )
    sub_group = sub.create_subgroup("group", "Manage subscription groups")

    @sub_group.command(name="add", description="Create a new subscription group")
    async def group_add(
        self,
        ctx: discord.ApplicationContext,
        name: discord.Option(str, "Group name, e.g. Premium"),
    ):
        ok = subscription_groups.add_group(ctx.guild_id, name)
        if not ok:
            await ctx.respond(f"❌ Group **{name}** already exists.", ephemeral=True)
            return
        await ctx.respond(f"✅ Group **{name}** created.", ephemeral=True)

    @sub_group.command(name="remove", description="Delete a subscription group")
    async def group_remove(
        self,
        ctx: discord.ApplicationContext,
        name: discord.Option(str, "Group name", autocomplete=group_autocomplete),
    ):
        ok = subscription_groups.remove_group(ctx.guild_id, name)
        if not ok:
            await ctx.respond(f"❌ Group **{name}** not found.", ephemeral=True)
            return
        await ctx.respond(f"✅ Group **{name}** deleted.", ephemeral=True)

    @sub_group.command(name="list", description="List subscription groups")
    async def group_list(self, ctx: discord.ApplicationContext):
        groups = subscription_groups.list_groups(ctx.guild_id)
        if not groups:
            await ctx.respond("No groups configured yet. Use `/sub group add` to create one.", ephemeral=True)
            return
        await ctx.respond("**Groups:**\n" + "\n".join(f"• {g}" for g in groups), ephemeral=True)

    @sub.command(name="add", description="Add a subscriber to a group in the sheet")
    async def sub_add(
        self,
        ctx: discord.ApplicationContext,
        user: discord.Option(discord.Member, "Discord user"),
        group: discord.Option(str, "Subscription group", autocomplete=group_autocomplete),
    ):
        await ctx.defer(ephemeral=True)
        try:
            await sheets.add_subscriber(
                discord_id=str(user.id),
                discord_name=str(user),
                group=group,
                added_by=str(ctx.author),
            )
        except Exception as e:
            await ctx.followup.send(f"❌ Failed to add to sheet: {e}", ephemeral=True)
            return
        await ctx.followup.send(f"✅ Added {user.mention} to **{group}**.", ephemeral=True)

    @sub.command(name="remove", description="Remove a subscriber's row from the sheet")
    async def sub_remove(
        self,
        ctx: discord.ApplicationContext,
        user: discord.Option(discord.Member, "Discord user"),
    ):
        await ctx.defer(ephemeral=True)
        try:
            found = await sheets.remove_subscriber(str(user.id))
        except Exception as e:
            await ctx.followup.send(f"❌ Failed to update sheet: {e}", ephemeral=True)
            return
        if not found:
            await ctx.followup.send(f"❌ {user.mention} was not found in the sheet.", ephemeral=True)
            return
        await ctx.followup.send(f"✅ Removed {user.mention} from the sheet.", ephemeral=True)

    @sub.command(name="list", description="List active subscribers, optionally filtered by group")
    async def sub_list(
        self,
        ctx: discord.ApplicationContext,
        group: discord.Option(str, "Filter by group", autocomplete=group_autocomplete, required=False, default=None),
    ):
        await ctx.defer(ephemeral=True)
        try:
            rows = await sheets.list_subscribers(group)
        except Exception as e:
            await ctx.followup.send(f"❌ Failed to read sheet: {e}", ephemeral=True)
            return
        if not rows:
            await ctx.followup.send("No active subscribers found.", ephemeral=True)
            return
        lines = [
            f"• <@{r['Discord ID']}> — {r['Group']}" + (f" *({r['Tag']})*" if r.get("Tag") else "")
            for r in rows[:50]
        ]
        title = f"**Active subscribers{f' — {group}' if group else ''} ({len(rows)}):**\n"
        await ctx.followup.send(title + "\n".join(lines), ephemeral=True)


def setup(bot: discord.Bot):
    bot.add_cog(SubscriptionsCog(bot))
