import tests  # Isolate the database before importing bot modules.

from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from discord import Forbidden, NotFound, TextChannel

from assets.media import HEART_EMOJI_ID, MEDIA_CATEGORY_IDS, PUBLISH_CHANNEL_IDS
from config import orleans, vhf
from shared.on_message import OnMessageCog


class MessageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.channel = MagicMock(spec=TextChannel)
        self.channel.id = next(iter(PUBLISH_CHANNEL_IDS))
        self.channel.category_id = next(iter(MEDIA_CATEGORY_IDS))
        self.channel.is_news.return_value = True
        self.channel.fetch_message = AsyncMock()
        self.message = SimpleNamespace(
            id=300, guild=SimpleNamespace(id=vhf), channel=self.channel,
            author=SimpleNamespace(bot=False), attachments=[object()],
            add_reaction=AsyncMock(), publish=AsyncMock(),
        )
        self.channel.fetch_message.return_value = self.message
        self.bot = SimpleNamespace(get_channel=MagicMock(return_value=self.channel), fetch_channel=AsyncMock(return_value=self.channel))
        self.cog = OnMessageCog(self.bot)
        self.process = AsyncMock(return_value=False)
        self.automod_patch = patch("shared.on_message.AutoMod", return_value=SimpleNamespace(process_automod=self.process))
        self.automod = self.automod_patch.start()
        self.addCleanup(self.automod_patch.stop)

    async def test_media_creation_moderates_reacts_and_publishes(self):
        await self.cog.on_message(self.message)
        self.process.assert_awaited_once()
        self.assertEqual(self.message.add_reaction.await_args.args[0].id, HEART_EMOJI_ID)
        self.message.publish.assert_awaited_once()

    async def test_deleted_messages_have_no_media_side_effects(self):
        self.process.return_value = True
        await self.cog.on_message(self.message)
        self.message.add_reaction.assert_not_awaited()
        self.message.publish.assert_not_awaited()

    async def test_scope_excludes_dms_bots_and_other_guilds(self):
        for guild, is_bot in ((None, False), (SimpleNamespace(id=999), False), (SimpleNamespace(id=vhf), True)):
            self.message.guild = guild
            self.message.author.bot = is_bot
            await self.cog.on_message(self.message)
        self.automod.assert_not_called()

    async def test_orleans_is_moderated_without_vhf_media_actions(self):
        self.message.guild.id = orleans
        await self.cog.on_message(self.message)
        self.process.assert_awaited_once()
        self.message.add_reaction.assert_not_awaited()
        self.message.publish.assert_not_awaited()

    async def test_media_action_failures_are_logged_without_stopping_publish(self):
        self.message.add_reaction.side_effect = Forbidden(SimpleNamespace(status=403, reason="test"), "test")
        self.message.publish.side_effect = Forbidden(SimpleNamespace(status=403, reason="test"), "test")
        with self.assertLogs("shared.on_message", level="WARNING") as logs:
            await self.cog.on_message(self.message)
        self.assertEqual(len(logs.output), 2)
        self.message.publish.assert_awaited_once()

    def payload(self, *, data=None):
        return SimpleNamespace(
            guild_id=vhf, channel_id=self.channel.id, message_id=self.message.id,
            data={"content": "edited invite"} if data is None else data,
            cached_message=None,
        )

    async def test_uncached_edit_fetches_latest_message_and_only_moderates(self):
        self.bot.get_channel.return_value = None
        await self.cog.on_raw_message_edit(self.payload())
        self.bot.fetch_channel.assert_awaited_once_with(self.channel.id)
        self.channel.fetch_message.assert_awaited_once_with(self.message.id)
        self.process.assert_awaited_once()
        self.message.add_reaction.assert_not_awaited()
        self.message.publish.assert_not_awaited()

    async def test_cached_raw_edit_uses_fresh_message_and_single_listener(self):
        payload = self.payload(data={"attachments": []})
        payload.cached_message = SimpleNamespace(content="old content")
        await self.cog.on_raw_message_edit(payload)
        self.channel.fetch_message.assert_awaited_once_with(self.message.id)
        self.automod.assert_called_once_with(self.bot, self.message)
        self.assertFalse(hasattr(self.cog, "on_message_edit"))

    async def test_embed_only_and_out_of_scope_edits_do_not_fetch(self):
        await self.cog.on_raw_message_edit(self.payload(data={"embeds": []}))
        payload = self.payload()
        payload.guild_id = 999
        await self.cog.on_raw_message_edit(payload)
        self.channel.fetch_message.assert_not_awaited()

    async def test_edit_of_deleted_message_is_harmless(self):
        self.channel.fetch_message.side_effect = NotFound(SimpleNamespace(status=404, reason="test"), "test")
        await self.cog.on_raw_message_edit(self.payload())
        self.process.assert_not_awaited()

    async def test_bot_edits_are_ignored(self):
        self.message.author.bot = True
        await self.cog.on_raw_message_edit(self.payload())
        self.process.assert_not_awaited()
