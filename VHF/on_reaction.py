import asyncio
import logging

from discord import (
    AllowedMentions,
    ButtonStyle,
    Color,
    Embed,
    HTTPException,
    MediaGalleryItem,
    NotFound,
    Object,
    RawReactionActionEvent,
    TextChannel,
    ui,
)
from discord.ext.commands import Bot, Cog
from discord.utils import escape_markdown

from assets.media import (
    HEART_EMOJI_ID,
    HEART_EMOJI_NAME,
    ROLE_CHANNEL_ID,
    STARBOARD_CHANNEL_ID,
    audience_signature,
    media_parent,
)
from config import BASE_DIR, db, vhf

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = (".png", ".jpeg", ".gif", ".jpg", ".webp")
VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov")


def is_video_attachment(attachment) -> bool:
    content_type = getattr(attachment, "content_type", None)
    return (
        isinstance(content_type, str)
        and content_type.lower().startswith("video/")
    ) or attachment.filename.lower().endswith(VIDEO_EXTENSIONS)


def starboard_description(message) -> str:
    """Share the same attribution and spoiler-safe snippet across layouts."""
    description = (
        f"{message.channel.mention} by *{escape_markdown(str(message.author))[:200]}*"
    )
    content = (message.content or "").strip()
    if content:
        # Cutting a spoiler delimiter or its closing half exposes its contents.
        snippet = (
            "[Long spoiler text omitted; view the original message.]"
            if len(content) > 1000 and "||" in content
            else content[:1000]
        )
        description += f"\n\n{snippet}"
    return description


def build_starboard_gallery(message) -> ui.LayoutView:
    """Let Discord render videos directly from their source attachment URLs."""
    media = [
        attachment
        for attachment in message.attachments
        if is_video_attachment(attachment)
        or attachment.filename.lower().endswith(IMAGE_EXTENSIONS)
    ][:10]
    gallery = ui.MediaGallery(
        *(
            MediaGalleryItem(
                attachment.url,
                description=attachment.filename[:256],
                spoiler=attachment.is_spoiler(),
            )
            for attachment in media
        )
    )
    view = ui.LayoutView(timeout=None)
    view.add_item(
        ui.Container(
            ui.TextDisplay(starboard_description(message)),
            gallery,
            ui.TextDisplay(
                message.created_at.strftime("-# %d/%m/%Y %H:%M UTC")
            ),
            ui.ActionRow(
                ui.Button(
                    label="Jump to message",
                    style=ButtonStyle.url,
                    url=message.jump_url,
                )
            ),
            accent_color=Color.pink(),
        )
    )
    return view


def build_starboard_embeds(message):
    """Keep media spoilers intact and leave ample room below Discord limits."""

    primary = Embed(description=starboard_description(message), color=Color.pink())
    primary.set_footer(text=message.created_at.strftime("%d/%m/%Y %H:%M UTC"))
    embeds = [primary]
    image_count = 0
    for attachment in message.attachments:
        filename = attachment.filename.lower()
        is_image = filename.endswith(IMAGE_EXTENSIONS)
        is_video = is_video_attachment(attachment)
        if not (is_image or is_video):
            continue
        if attachment.is_spoiler():
            # Embed descriptions do not unfurl links; spoiler markup also hides
            # the label. Never set an image URL for a spoiler attachment.
            link = f"\n\n||[Spoiler attachment]({attachment.url})||"
        elif is_video:
            link = f"\n\n[Video]({attachment.url})"
        else:
            if image_count == 0:
                primary.set_image(url=attachment.url)
            elif len(embeds) < 10:
                embed = Embed(color=Color.pink())
                embed.set_image(url=attachment.url)
                embeds.append(embed)
            image_count += 1
            continue
        if len(primary.description) + len(link) <= 3900:
            primary.description += link

    # Only the first embed carries text (<=3900 plus its short footer), so ten
    # images stay comfortably below the aggregate 6000-character embed limit.
    return embeds


class ReactionCog(Cog):
    LOVE_EMOJI_NAME = HEART_EMOJI_NAME
    LOVE_EMOJI_ID = HEART_EMOJI_ID
    STARBOARD_THRESHOLD = 3  # Total reactions, including the bot's media seed.

    def __init__(self, bot: Bot):
        self.bot = bot
        self.role_channel_id = ROLE_CHANNEL_ID
        self.starboard_channel_id = STARBOARD_CHANNEL_ID
        self.emoji_roles = {
            "🌈": 1115726474318729257,
            "🎃": 1153989722327228486,
            "🧝": None,
            "🖐️": 1200443228395147295,
            "🎄": 1311776856432836648,
        }
        self.starboard_lock = asyncio.Lock()
        self.migrate_starboard_ids()

    def migrate_starboard_ids(self):
        legacy_path = BASE_DIR / "message_ids.txt"
        if legacy_path.exists():
            message_ids = [
                int(value.strip())
                for value in legacy_path.read_text(encoding="utf-8").splitlines()
                if value.strip().isdigit()
            ]
            db.executemany(
                """
                INSERT OR IGNORE INTO legacyStarboardPosts (message_id)
                VALUES (?)
                """,
                ((message_id,) for message_id in message_ids),
            )

        # Older versions used starboard_message_id=0 as a placeholder because
        # message_ids.txt only contains source-message IDs. Preserve those IDs
        # without pretending that 0 is a real Discord message ID.
        db.execute(
            """
            INSERT OR IGNORE INTO legacyStarboardPosts (message_id)
            SELECT message_id FROM starboardPosts WHERE starboard_message_id = 0
            """
        )
        db.execute("DELETE FROM starboardPosts WHERE starboard_message_id = 0")
        db.commit()

    async def handle_role_reaction(self, payload: RawReactionActionEvent):
        if (
            payload.guild_id != vhf
            or payload.channel_id != self.role_channel_id
            or (self.bot.user and payload.user_id == self.bot.user.id)
        ):
            return

        role_id = self.emoji_roles.get(str(payload.emoji))
        if not role_id:
            return

        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return

        member = payload.member or guild.get_member(payload.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(payload.user_id)
            except HTTPException as error:
                logger.warning(
                    "Could not fetch reaction-role member guild=%s member=%s status=%s",
                    payload.guild_id, payload.user_id, error.status,
                )
                return

        if member.bot:
            return
        role = guild.get_role(role_id)
        if role is None:
            logger.warning("Configured reaction role missing guild=%s role=%s", guild.id, role_id)
            return
        bot_member = guild.me
        if (
            bot_member is None
            or not bot_member.guild_permissions.manage_roles
            or role.is_default()
            or role.managed
            or role >= bot_member.top_role
        ):
            logger.warning(
                "Reaction role is not assignable guild=%s role=%s member=%s",
                guild.id, role_id, member.id,
            )
            return

        try:
            if payload.event_type == "REACTION_ADD":
                await member.add_roles(role, reason="Reaction role added")
            elif payload.event_type == "REACTION_REMOVE":
                await member.remove_roles(role, reason="Reaction role removed")
        except HTTPException as error:
            logger.warning(
                "Could not update reaction role guild=%s role=%s member=%s status=%s",
                guild.id, role_id, member.id, error.status,
            )

    async def handle_starboard_reaction(self, payload: RawReactionActionEvent):
        if (
            payload.guild_id != vhf
            or payload.channel_id in {self.role_channel_id, self.starboard_channel_id}
            or payload.emoji.id != self.LOVE_EMOJI_ID
            or (self.bot.user and payload.user_id == self.bot.user.id)
        ):
            return

        async with self.starboard_lock:
            already_posted = db.execute(
                "SELECT 1 FROM starboardPosts WHERE message_id = ?",
                (payload.message_id,),
            ).fetchone()
            if not already_posted:
                already_posted = db.execute(
                    "SELECT 1 FROM legacyStarboardPosts WHERE message_id = ?",
                    (payload.message_id,),
                ).fetchone()
            if already_posted:
                return

            try:
                channel = self.bot.get_channel(payload.channel_id)
                if channel is None:
                    channel = await self.bot.fetch_channel(payload.channel_id)
                source = media_parent(channel)
                if source is None:
                    logger.debug(
                        "Skipped ineligible starboard source guild=%s channel=%s message=%s",
                        payload.guild_id, payload.channel_id, payload.message_id,
                    )
                    return
                message = await channel.fetch_message(payload.message_id)
            except NotFound:
                return
            except HTTPException as error:
                logger.warning(
                    "Could not fetch starboard source guild=%s channel=%s message=%s status=%s",
                    payload.guild_id, payload.channel_id, payload.message_id, error.status,
                )
                return

            if message.author.bot or message.guild is None or message.guild.id != vhf:
                return

            reaction = next(
                (
                    item
                    for item in message.reactions
                    if getattr(item.emoji, "id", None) == self.LOVE_EMOJI_ID
                ),
                None,
            )
            if reaction is None or reaction.count < self.STARBOARD_THRESHOLD:
                return

            try:
                starboard = self.bot.get_channel(self.starboard_channel_id)
                if starboard is None:
                    starboard = await self.bot.fetch_channel(self.starboard_channel_id)
            except HTTPException as error:
                logger.warning(
                    "Could not fetch starboard guild=%s channel=%s status=%s",
                    payload.guild_id, self.starboard_channel_id, error.status,
                )
                return
            if not isinstance(starboard, TextChannel) or starboard.guild.id != vhf:
                logger.warning("Configured starboard is not a VHF text channel")
                return
            if source.is_nsfw() and not starboard.is_nsfw():
                logger.warning(
                    "Skipped NSFW starboard source channel=%s destination=%s message=%s",
                    source.id, starboard.id, message.id,
                )
                return
            if audience_signature(source) != audience_signature(starboard):
                logger.warning(
                    "Skipped starboard source with different reading audience channel=%s destination=%s message=%s",
                    source.id, starboard.id, message.id,
                )
                return

            try:
                if any(is_video_attachment(item) for item in message.attachments):
                    try:
                        starboard_message = await starboard.send(
                            view=build_starboard_gallery(message),
                            allowed_mentions=AllowedMentions.none(),
                        )
                    except HTTPException as error:
                        # A definitive rejection cannot have created a post.
                        # Never retry an ambiguous failure with a second layout.
                        if error.status != 400:
                            raise
                        logger.warning(
                            "Starboard gallery rejected; using links guild=%s channel=%s message=%s status=%s",
                            payload.guild_id, self.starboard_channel_id,
                            message.id, error.status,
                        )
                        starboard_message = await self.send_legacy_starboard(
                            starboard, message
                        )
                else:
                    starboard_message = await self.send_legacy_starboard(
                        starboard, message
                    )
            except HTTPException as error:
                logger.warning(
                    "Could not send starboard message guild=%s channel=%s message=%s status=%s",
                    payload.guild_id, self.starboard_channel_id, message.id, error.status,
                )
                return

            db.execute(
                """
                INSERT INTO starboardPosts (message_id, starboard_message_id)
                VALUES (?, ?)
                """,
                (message.id, starboard_message.id),
            )
            db.commit()

    async def send_legacy_starboard(self, starboard, message):
        view = ui.View(timeout=None)
        view.add_item(
            ui.Button(
                label="Jump to message",
                style=ButtonStyle.url,
                url=message.jump_url,
            )
        )
        return await starboard.send(
            embeds=build_starboard_embeds(message),
            view=view,
            allowed_mentions=AllowedMentions.none(),
        )

    @Cog.listener()
    async def on_raw_reaction_add(self, payload: RawReactionActionEvent):
        await self.handle_role_reaction(payload)
        await self.handle_starboard_reaction(payload)

    @Cog.listener()
    async def on_raw_reaction_remove(self, payload: RawReactionActionEvent):
        await self.handle_role_reaction(payload)


async def setup(bot: Bot):
    await bot.add_cog(ReactionCog(bot), guild=Object(vhf))
