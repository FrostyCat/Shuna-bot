import discord
from discord.ext import commands
from utils import guild_config


class Config(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    config_group = discord.SlashCommandGroup(
        "config", "Server configuration (admin only)",
        default_member_permissions=discord.Permissions(administrator=True),
    )

    @config_group.command(name="log_channel", description="Set the channel for bot logs")
    async def set_log_channel(
        self,
        ctx: discord.ApplicationContext,
        channel: discord.Option(discord.TextChannel, "Log channel"),
    ):
        guild_config.set_value(ctx.guild_id, "log_channel_id", channel.id)
        await ctx.respond(f"✅ Log channel set to {channel.mention}.", ephemeral=True)

    @config_group.command(name="notify_webhook", description="Set the channel for new-player tracking notifications")
    async def set_notify_webhook(
        self,
        ctx: discord.ApplicationContext,
        channel: discord.Option(discord.TextChannel, "Notification channel"),
    ):
        await ctx.defer(ephemeral=True)
        webhook = await channel.create_webhook(name="Shuna Tracking")
        guild_config.set_value(ctx.guild_id, "notify_webhook_url", webhook.url)
        await ctx.followup.send(f"✅ New-player notifications will be sent to {channel.mention}.", ephemeral=True)

    @config_group.command(name="show", description="Show current server configuration")
    async def show_config(self, ctx: discord.ApplicationContext):
        settings = guild_config.get_all(ctx.guild_id)
        guild = ctx.guild

        def fmt_channel(cid):
            c = guild.get_channel(int(cid)) if cid else None
            return c.mention if c else "Not set"

        embed = discord.Embed(title=f"⚙️ Config — {guild.name}", color=0x8B4513)
        embed.add_field(name="Log Channel", value=fmt_channel(settings["log_channel_id"]), inline=False)
        embed.add_field(name="Notify Webhook", value="Set" if settings["notify_webhook_url"] else "Not set", inline=False)
        await ctx.respond(embed=embed, ephemeral=True)


def setup(bot: commands.Bot):
    bot.add_cog(Config(bot))
