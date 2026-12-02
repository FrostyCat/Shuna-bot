import discord
from discord.ext import commands
from datetime import datetime


def parse_color(hex_str: str) -> discord.Color:
    try:
        return discord.Color(int(hex_str.lstrip("#"), 16) & 0xFFFFFF)
    except (ValueError, AttributeError):
        return discord.Color.blurple()


class EmbedModal(discord.ui.Modal):
    def __init__(self, color, channel, footer, thumbnail, image):
        super().__init__(title="Create Embed")
        self.color = color
        self.channel = channel
        self.footer = footer
        self.thumbnail = thumbnail
        self.image = image

        self.add_item(discord.ui.InputText(
            label="Title",
            placeholder="Embed title...",
            max_length=256,
        ))
        self.add_item(discord.ui.InputText(
            label="Description",
            placeholder="Embed content...",
            style=discord.InputTextStyle.long,
            max_length=4000,
        ))

    async def callback(self, interaction: discord.Interaction):
        title = self.children[0].value
        description = self.children[1].value

        embed = discord.Embed(
            title=title,
            description=description,
            color=parse_color(self.color),
            timestamp=datetime.utcnow(),
        )
        if self.footer:
            embed.set_footer(text=self.footer)
        else:
            embed.set_footer(text=f"Sent by {interaction.user}", icon_url=interaction.user.display_avatar.url)
        if self.thumbnail:
            embed.set_thumbnail(url=self.thumbnail)
        if self.image:
            embed.set_image(url=self.image)

        target = self.channel or interaction.channel
        perms = target.permissions_for(interaction.guild.me)
        if not perms.send_messages or not perms.embed_links:
            await interaction.response.send_message(
                f"❌ I don't have permission to send messages in {target.mention}.", ephemeral=True
            )
            return
        await target.send(embed=embed)
        await interaction.response.send_message("Embed sent!", ephemeral=True)


class EmbedEditModal(discord.ui.Modal):
    def __init__(self, msg, existing, color, thumbnail, image):
        super().__init__(title="Edit Embed")
        self.msg = msg
        self.existing = existing
        self.color = color
        self.thumbnail = thumbnail
        self.image = image

        self.add_item(discord.ui.InputText(
            label="Title",
            placeholder="Embed title...",
            value=existing.title or "",
            max_length=256,
        ))
        self.add_item(discord.ui.InputText(
            label="Description",
            placeholder="Embed content...",
            style=discord.InputTextStyle.long,
            value=existing.description or "",
            max_length=4000,
        ))

    async def callback(self, interaction: discord.Interaction):
        embed = self.existing
        embed.title = self.children[0].value
        embed.description = self.children[1].value
        if self.color:
            embed.color = parse_color(self.color)
        if self.thumbnail:
            embed.set_thumbnail(url=self.thumbnail)
        if self.image:
            embed.set_image(url=self.image)

        await self.msg.edit(embed=embed)
        await interaction.response.send_message("Embed updated!", ephemeral=True)


class Embeds(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    embed_group = discord.SlashCommandGroup(
        "embed", "Embed tools",
        default_member_permissions=discord.Permissions(administrator=True),
    )

    @embed_group.command(name="send", description="Creates and sends a custom embed")
    async def send_embed(
        self,
        ctx: discord.ApplicationContext,
        color: discord.Option(str, "Hex color, e.g. #ff0000", required=False, default="#5865F2"),
        channel: discord.Option(discord.TextChannel, "Target channel (default: current)", required=False, default=None),
        footer: discord.Option(str, "Footer text", required=False, default=None),
        thumbnail: discord.Option(str, "Small image URL (top right corner)", required=False, default=None),
        image: discord.Option(str, "Large image URL (bottom of embed)", required=False, default=None),
    ):
        await ctx.send_modal(EmbedModal(color, channel, footer, thumbnail, image))

    @embed_group.command(name="edit", description="Edits an embed from a message (by ID)")
    async def edit_embed(
        self,
        ctx: discord.ApplicationContext,
        message_id: discord.Option(str, "Message ID containing the embed"),
        color: discord.Option(str, "New hex color", required=False, default=None),
        thumbnail: discord.Option(str, "New small image URL (top right)", required=False, default=None),
        image: discord.Option(str, "New large image URL (bottom)", required=False, default=None),
    ):
        try:
            msg = await ctx.channel.fetch_message(int(message_id))
        except (discord.NotFound, ValueError):
            await ctx.respond("Message not found.", ephemeral=True)
            return

        if not msg.embeds:
            await ctx.respond("That message does not contain an embed.", ephemeral=True)
            return

        existing = msg.embeds[0]
        await ctx.send_modal(EmbedEditModal(msg, existing, color, thumbnail, image))

    @discord.slash_command(name="help", description="Shows all available commands")
    async def help_command(self, ctx: discord.ApplicationContext):
        embed = discord.Embed(
            title="📋 Command List",
            color=discord.Color.blurple(),
            timestamp=datetime.utcnow(),
        )
        embed.add_field(
            name="🏆 Legend League",
            value=(
                "`/legendday` — legend day card for a player (🔄 refresh button)\n"
                "`/ranked` — weekly ranked tournament (Legend League II/III)\n"
                "`/legend_day_user` — all linked accounts of a user\n"
                "`/legend_day_role` — accounts of members with a role\n"
                "`/legend_day_clan` — all members of a clan\n"
                "`/legend_stats_clan` / `/legend_stats_role` — 3⭐ hit rate"
            ),
            inline=False,
        )
        embed.add_field(
            name="⚔️ Armies & CWL",
            value=(
                "`/army` — army composition from a CoC army link\n"
                "`/army_stats` — most used armies in Legend League\n"
                "`/cwl_check` — who got 21 stars in CWL"
            ),
            inline=False,
        )
        embed.add_field(
            name="👤 Accounts",
            value=(
                "`/verify` — link and verify your CoC account\n"
                "`/profile` — accounts linked to a user\n"
                "`/player` — player profile"
            ),
            inline=False,
        )
        if ctx.guild and ctx.guild.icon:
            embed.set_footer(text=ctx.guild.name, icon_url=ctx.guild.icon.url)
        await ctx.respond(embed=embed)


def setup(bot: commands.Bot):
    bot.add_cog(Embeds(bot))
