from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Boolean, Text, UniqueConstraint
from sqlalchemy.orm import declarative_base, relationship
from datetime import datetime, UTC

Base = declarative_base()

class DiscordUser(Base):
    __tablename__ = "discord_users"

    id = Column(Integer, primary_key=True)
    discord_id = Column(String, unique=True)

    players = relationship("Player", back_populates="discord_user")


class Player(Base):
    __tablename__ = "players"

    id = Column(Integer, primary_key=True)
    tag = Column(String, unique=True)
    name = Column(String)
    initial_rank = Column(Integer, nullable=True)
    current_rank = Column(Integer, nullable=True)
    discord_user_id = Column(Integer, ForeignKey("discord_users.id"), nullable=True)
    tracked_since = Column(DateTime, nullable=True)
    th_level = Column(Integer, nullable=True)
    league_tier = Column(String, nullable=True)
    season_trophies = Column(Integer, nullable=True)
    trophies_at = Column(DateTime, nullable=True)     # when season_trophies was read from the API (UTC)
    is_verified = Column(Boolean, default=False, nullable=False, server_default="false")
    verified_at = Column(DateTime, nullable=True)
    # Consecutive 404s from /players (deleted or banned account); reset on success.
    not_found_count = Column(Integer, default=0, nullable=False, server_default="0")

    attacks = relationship("Attack", back_populates="player")
    discord_user = relationship("DiscordUser", back_populates="players")


class Attack(Base):
    __tablename__ = "attacks"

    id = Column(Integer, primary_key=True)
    player_id = Column(Integer, ForeignKey("players.id"))
    defender = Column(String)
    stars = Column(Integer)
    destruction = Column(Integer)
    trophies = Column(Integer)
    is_attack = Column(Boolean)
    army_share_code = Column(String, nullable=True)
    # "legend" (Legend League I) or "ranked" (Legend League II/III); NULL = legend (rows before 2026-12-01)
    battle_type = Column(String, nullable=True)
    # opponentName from the battlelog (NULL for rows stored before 2026-12-02)
    opponent_name = Column(String, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(UTC))
    player = relationship("Player", back_populates="attacks")

    __table_args__ = (
        # The API has no battle id; battleTimestamp makes repeat results vs one opponent distinct.
        UniqueConstraint("player_id", "created_at", "defender", "is_attack", name="uq_attack_battle"),
    )


class Clan(Base):
    __tablename__ = "clans"

    id = Column(Integer, primary_key=True)
    tag = Column(String, unique=True)
    name = Column(String)
    tracked_since = Column(DateTime, nullable=True)


class GuildClan(Base):
    __tablename__ = "guild_clans"

    id = Column(Integer, primary_key=True)
    guild_id = Column(String)
    clan_tag = Column(String)
    clan_name = Column(String, nullable=True)
    category = Column(String, nullable=False, server_default="other")
    sort_order = Column(Integer, nullable=False, server_default="0")

    __table_args__ = (
        UniqueConstraint("guild_id", "clan_tag", name="uq_guild_clan"),
    )


class WarAttack(Base):
    __tablename__ = "war_attacks"

    id = Column(Integer, primary_key=True)
    clan_tag = Column(String)
    attacker_tag = Column(String)
    defender_tag = Column(String)
    stars = Column(Integer)
    destruction = Column(Integer)
    war_type = Column(String)  # "war" | "cwl"
    war_id = Column(String)    # startTime for regular wars, warTag for CWL
    league = Column(String, nullable=True)  # CWL league name, e.g. "Champion League I"
    created_at = Column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (
        UniqueConstraint("attacker_tag", "defender_tag", "war_id", name="uq_war_attack"),
    )


class ClanMember(Base):
    __tablename__ = "clan_members"

    id = Column(Integer, primary_key=True)
    guild_clan_id = Column(Integer, ForeignKey("guild_clans.id", ondelete="CASCADE"))
    player_tag = Column(String)

    __table_args__ = (
        UniqueConstraint("guild_clan_id", "player_tag", name="uq_clan_member"),
    )


class CwlSignup(Base):
    __tablename__ = "cwl_signups"

    id = Column(Integer, primary_key=True)
    panel_id = Column(Integer, ForeignKey("cwl_signup_panels.id", ondelete="CASCADE"), nullable=False)
    guild_id = Column(String, nullable=False)
    season = Column(String, nullable=False)
    discord_id = Column(String, nullable=False)
    player_tag = Column(String, nullable=False)
    signed_up_at = Column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (
        UniqueConstraint("panel_id", "player_tag", name="uq_cwl_signup"),
    )


class CwlSignupPanel(Base):
    __tablename__ = "cwl_signup_panels"

    id = Column(Integer, primary_key=True)
    guild_id = Column(String)
    season = Column(String)
    message_id = Column(String, unique=True)
    channel_id = Column(String)
    embed_title = Column(String, nullable=True)
    embed_description = Column(Text, nullable=True)
    is_open = Column(Boolean, default=True, nullable=False, server_default="true")


class LegendDayRolePanel(Base):
    __tablename__ = "legend_day_role_panels"

    id = Column(Integer, primary_key=True)
    guild_id = Column(String, nullable=False)
    role_id = Column(String, nullable=False)
    channel_id = Column(String, nullable=False)
    message_id = Column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("guild_id", "role_id", name="uq_legend_day_role_panel"),
    )


class LegendFollow(Base):
    """A Discord user following a Legend League player: the bot DMs them each new battle."""
    __tablename__ = "legend_follows"

    id = Column(Integer, primary_key=True)
    discord_id = Column(String, nullable=False, index=True)
    player_tag = Column(String, nullable=False, index=True)
    events = Column(String, nullable=False, default="both")   # "defense" | "attack" | "both"
    # battleTimestamp (UTC) of the newest battle already handled for this follow
    last_notified_at = Column(DateTime, nullable=False)
    # JSON list of battle keys handled within the lookback window. battleTimestamp is the
    # battle START, but a battle enters the battlelog when it ENDS, so an older battle can
    # appear after a newer one: a timestamp cursor alone would skip it.
    recent_keys = Column(Text, nullable=False, default="[]", server_default="[]")
    created_at = Column(DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (
        UniqueConstraint("discord_id", "player_tag", name="uq_legend_follow"),
    )


class SubscriptionGroup(Base):
    __tablename__ = "subscription_groups"

    id = Column(Integer, primary_key=True)
    guild_id = Column(String, nullable=False)
    name = Column(String, nullable=False)

    __table_args__ = (
        UniqueConstraint("guild_id", "name", name="uq_subscription_group"),
    )


class CwlParticipantClan(Base):
    __tablename__ = "cwl_participant_clans"

    id = Column(Integer, primary_key=True)
    guild_id = Column(String, nullable=False)
    season = Column(String, nullable=False)
    gc_id = Column(Integer, ForeignKey("guild_clans.id", ondelete="CASCADE"), nullable=False)

    __table_args__ = (
        UniqueConstraint("guild_id", "season", "gc_id", name="uq_cwl_participant_clan"),
    )


class CwlRosterSlot(Base):
    __tablename__ = "cwl_roster_slots"

    id = Column(Integer, primary_key=True)
    guild_id = Column(String, nullable=False)
    season = Column(String, nullable=False)
    player_tag = Column(String, nullable=False)
    gc_id = Column(Integer, ForeignKey("guild_clans.id"), nullable=False)

    __table_args__ = (
        UniqueConstraint("guild_id", "season", "player_tag", name="uq_cwl_roster_slot"),
    )


class XGuildConfig(Base):
    __tablename__ = "x_guild_configs"

    guild_id = Column(String, primary_key=True)
    mention_role_id = Column(String, nullable=True)


class XSubscription(Base):
    __tablename__ = "x_subscriptions"

    id = Column(Integer, primary_key=True)
    guild_id = Column(String, nullable=False)
    channel_id = Column(String, nullable=False)
    username = Column(String, nullable=False)
    user_id = Column(String, nullable=True)
    display_name = Column(String, nullable=True)
    avatar_url = Column(String, nullable=True)
    last_tweet_id = Column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("guild_id", "username", name="uq_x_subscription"),
    )


class GuildConfig(Base):
    __tablename__ = "guild_configs"

    guild_id = Column(String, primary_key=True)
    staff_role_id = Column(String, nullable=True)
    clan_member_role_id = Column(String, nullable=True)
    log_channel_id = Column(String, nullable=True)
    stats_channel_id = Column(String, nullable=True)
    notify_new_players = Column(Boolean, default=False, nullable=False, server_default="false")
    notify_webhook_url = Column(String, nullable=True)


class CommandUse(Base):
    """One slash command run, for usage statistics in the owner panel. Deliberately no user id:
    only which command, on which server, when, and whether it worked."""
    __tablename__ = "command_uses"

    id = Column(Integer, primary_key=True)
    created_at = Column(DateTime, nullable=False, index=True)     # UTC, naive
    command = Column(String(100), nullable=False, index=True)     # e.g. "legendday", "clan add"
    guild_id = Column(String(25), nullable=True)                  # None = DM
    ok = Column(Boolean, nullable=False, default=True)
    error = Column(String(120), nullable=True)                    # exception type when it failed
