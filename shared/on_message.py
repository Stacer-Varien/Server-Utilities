import logging

from discord import HTTPException, Message, NotFound, PartialEmoji, TextChannel
from discord.ext.commands import Cog, Bot

from assets.media import (
    HEART_EMOJI_ID,
    HEART_EMOJI_NAME,
    MEDIA_CATEGORY_IDS,
    MEDIA_EXCLUDED_CHANNEL_IDS,
    PUBLISH_CHANNEL_IDS,
    media_parent,
)
from assets.moderation import AutoMod
from config import orleans, vhf

logger = logging.getLogger(__name__)


class OnMessageCog(Cog):
    CATEGORY_IDS = MEDIA_CATEGORY_IDS
    EXCLUDED_CHANNEL_IDS = MEDIA_EXCLUDED_CHANNEL_IDS
    PUBLISH_CHANNEL_IDS = PUBLISH_CHANNEL_IDS

    def __init__(self, bot: Bot):
        self.bot = bot

    @Cog.listener()
    async def on_message(self, message: Message):
        if (
            message.author.bot
            or message.guild is None
            or message.guild.id not in {orleans, vhf}
        ):
            return

        if await AutoMod(self.bot, message).process_automod():
            return

        if message.guild.id != vhf or media_parent(message.channel) is None:
            return
        if not message.attachments:
            return

        try:
            await message.add_reaction(
                PartialEmoji(name=HEART_EMOJI_NAME, id=HEART_EMOJI_ID)
            )
        except HTTPException as error:
            logger.warning(
                "Could not react to media message guild=%s channel=%s message=%s status=%s",
                message.guild.id, message.channel.id, message.id, error.status,
            )

        if (
            message.channel.id in self.PUBLISH_CHANNEL_IDS
            and isinstance(message.channel, TextChannel)
            and message.channel.is_news()
        ):
            try:
                await message.publish()
            except HTTPException as error:
                logger.warning(
                    "Could not publish media message guild=%s channel=%s message=%s status=%s",
                    message.guild.id, message.channel.id, message.id, error.status,
                )

    @Cog.listener()
    async def on_raw_message_edit(self, payload):
        # Raw events also cover uncached messages. Listening only here avoids
        # processing the same edit through both raw and cached edit events.
        if payload.guild_id not in {orleans, vhf}:
            return
        if not {"content", "attachments"}.intersection(payload.data):
            return
        try:
            channel = self.bot.get_channel(payload.channel_id)
            if channel is None:
                channel = await self.bot.fetch_channel(payload.channel_id)
            message = await channel.fetch_message(payload.message_id)
        except NotFound:
            return
        except HTTPException as error:
            logger.warning(
                "Could not moderate edited message guild=%s channel=%s message=%s status=%s",
                payload.guild_id, payload.channel_id, payload.message_id, error.status,
            )
            return

        if (
            not message.author.bot
            and message.guild is not None
            and message.guild.id in {orleans, vhf}
        ):
            await AutoMod(self.bot, message).process_automod()


async def setup(bot: Bot):
    await bot.add_cog(OnMessageCog(bot))
