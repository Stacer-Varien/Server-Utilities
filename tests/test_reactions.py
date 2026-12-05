import tests  # Isolate the database before importing bot modules.

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from discord import (
    Forbidden, ForumChannel, NotFound, PartialEmoji, PermissionOverwrite, Role,
    TextChannel, Thread,
)

from assets.media import (
    HEART_EMOJI_ID, MEDIA_CATEGORY_IDS, MEDIA_EXCLUDED_CHANNEL_IDS,
    STARBOARD_CHANNEL_ID, audience_signature, media_parent,
)
from config import db, vhf
from VHF.on_reaction import ReactionCog, build_starboard_embeds


def text_channel(channel_id=200, *, nsfw=True):
    channel = MagicMock(spec=TextChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    channel.guild = SimpleNamespace(id=vhf)
    channel.category_id = next(iter(MEDIA_CATEGORY_IDS))
    channel.overwrites = {}
    channel.is_nsfw.return_value = nsfw
    channel.fetch_message = AsyncMock()
    channel.send = AsyncMock(return_value=SimpleNamespace(id=400))
    return channel


def attachment(index=0, *, spoiler=False, extension="png", url_length=0):
    return SimpleNamespace(
        filename=f"{'SPOILER_' if spoiler else ''}image{index}.{extension}",
        url=f"https://cdn.example/{index}.{extension}" + "x" * url_length,
        is_spoiler=lambda: spoiler,
    )


def source_message(channel, message_id=300):
    return SimpleNamespace(
        id=message_id, channel=channel, guild=channel.guild,
        author=SimpleNamespace(bot=False), content="media post",
        attachments=[attachment()],
        reactions=[SimpleNamespace(emoji=PartialEmoji(name="renamed", id=HEART_EMOJI_ID), count=3)],
        created_at=datetime(2026, 12, 5, tzinfo=timezone.utc),
        jump_url=f"https://discord.com/channels/{vhf}/{channel.id}/{message_id}",
    )


class MediaPrivacyTests(unittest.TestCase):
    def test_only_allowed_media_channels_are_eligible(self):
        channel = text_channel()
        self.assertIs(media_parent(channel), channel)
        channel.category_id = 999
        self.assertIsNone(media_parent(channel))
        channel.category_id = next(iter(MEDIA_CATEGORY_IDS))
        for excluded in MEDIA_EXCLUDED_CHANNEL_IDS:
            channel.id = excluded
            self.assertIsNone(media_parent(channel))

    def test_public_threads_in_text_or_forum_media_use_parent(self):
        thread = MagicMock(spec=Thread)
        thread.id = 500
        thread.is_private.return_value = False
        for parent_type in (TextChannel, ForumChannel):
            parent = MagicMock(spec=parent_type)
            parent.id = 200
            parent.category_id = next(iter(MEDIA_CATEGORY_IDS))
            thread.parent = parent
            self.assertIs(media_parent(thread), parent)
        thread.is_private.return_value = True
        self.assertIsNone(media_parent(thread))
        thread.is_private.return_value = False
        thread.parent = None
        self.assertIsNone(media_parent(thread))

    def test_signature_compares_reading_permissions_and_member_overwrites(self):
        source = text_channel()
        target = text_channel(STARBOARD_CHANNEL_ID)
        member = MagicMock()
        member.id = 123
        source.overwrites = {member: PermissionOverwrite(send_messages=False)}
        self.assertEqual(audience_signature(source), audience_signature(target))
        source.overwrites = {member: PermissionOverwrite(view_channel=False)}
        self.assertNotEqual(audience_signature(source), audience_signature(target))
        source.overwrites = {member: PermissionOverwrite(read_message_history=False)}
        self.assertNotEqual(audience_signature(source), audience_signature(target))

    def test_ten_images_and_long_text_fit_discord_limits(self):
        message = source_message(text_channel())
        message.content = "a" * 2000
        message.attachments = [attachment(index) for index in range(10)]
        embeds = build_starboard_embeds(message)
        self.assertEqual(len(embeds), 10)
        self.assertLessEqual(sum(len(embed) for embed in embeds), 6000)
        self.assertTrue(all(len(embed.description or "") <= 4096 for embed in embeds))
        self.assertEqual(sum(bool(embed.description) for embed in embeds), 1)

    def test_spoiler_images_are_links_without_inline_previews(self):
        message = source_message(text_channel())
        message.attachments = [attachment(spoiler=True), attachment(1)]
        embeds = build_starboard_embeds(message)
        self.assertIn("||[Spoiler attachment]", embeds[0].description)
        self.assertEqual(embeds[0].image.url, message.attachments[1].url)
        self.assertFalse(any(embed.image.url == message.attachments[0].url for embed in embeds))

    def test_truncation_does_not_expose_spoiler_text(self):
        message = source_message(text_channel())
        message.content = "||secret" + "x" * 1500 + "||"
        description = build_starboard_embeds(message)[0].description
        self.assertNotIn("secret", description)
        message.content = "||short secret||"
        self.assertIn("||short secret||", build_starboard_embeds(message)[0].description)

    def test_many_long_video_links_stay_within_description_limit(self):
        message = source_message(text_channel())
        message.attachments = [attachment(index, extension="mp4", url_length=900) for index in range(10)]
        embeds = build_starboard_embeds(message)
        self.assertLessEqual(len(embeds[0].description), 4096)
        self.assertLessEqual(sum(len(embed) for embed in embeds), 6000)


class StarboardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        db.execute("DELETE FROM starboardPosts")
        db.execute("DELETE FROM legacyStarboardPosts")
        db.commit()
        self.source = text_channel()
        self.target = text_channel(STARBOARD_CHANNEL_ID)
        self.message = source_message(self.source)
        self.source.fetch_message.return_value = self.message
        self.bot = SimpleNamespace(
            user=SimpleNamespace(id=1),
            get_channel=MagicMock(side_effect=lambda channel_id: self.target if channel_id == self.target.id else self.source),
            fetch_channel=AsyncMock(),
        )
        with patch.object(ReactionCog, "migrate_starboard_ids"):
            self.cog = ReactionCog(self.bot)
        self.payload = SimpleNamespace(
            guild_id=vhf, channel_id=self.source.id, message_id=self.message.id,
            user_id=2, emoji=PartialEmoji(name="mhxaLove", id=HEART_EMOJI_ID),
        )

    async def test_three_total_votes_post_once_even_for_concurrent_events(self):
        await asyncio.gather(
            self.cog.handle_starboard_reaction(self.payload),
            self.cog.handle_starboard_reaction(self.payload),
        )
        self.target.send.assert_awaited_once()
        self.assertEqual(db.execute("SELECT * FROM starboardPosts").fetchall(), [(300, 400)])

    async def test_two_total_votes_do_not_post(self):
        self.message.reactions[0].count = 2
        await self.cog.handle_starboard_reaction(self.payload)
        self.target.send.assert_not_awaited()

    async def test_wrong_id_with_correct_emoji_name_does_not_post(self):
        self.payload.emoji = PartialEmoji(name="mhxaLove", id=999)
        await self.cog.handle_starboard_reaction(self.payload)
        self.source.fetch_message.assert_not_awaited()

    async def test_wrong_reaction_emoji_id_does_not_meet_threshold(self):
        self.message.reactions[0].emoji = PartialEmoji(name="mhxaLove", id=999)
        await self.cog.handle_starboard_reaction(self.payload)
        self.target.send.assert_not_awaited()

    async def test_bot_sources_and_starboard_sources_do_not_post(self):
        self.message.author.bot = True
        await self.cog.handle_starboard_reaction(self.payload)
        self.message.author.bot = False
        self.payload.channel_id = self.target.id
        await self.cog.handle_starboard_reaction(self.payload)
        self.target.send.assert_not_awaited()

    async def test_nsfw_requires_nsfw_destination(self):
        self.target.is_nsfw.return_value = False
        with self.assertLogs("VHF.on_reaction", level="WARNING"):
            await self.cog.handle_starboard_reaction(self.payload)
        self.target.send.assert_not_awaited()

    async def test_different_source_reading_audience_is_skipped(self):
        member = MagicMock()
        member.id = 123
        for overwrite in (
            PermissionOverwrite(view_channel=False),
            PermissionOverwrite(read_message_history=False),
        ):
            self.source.overwrites = {member: overwrite}
            with self.assertLogs("VHF.on_reaction", level="WARNING"):
                await self.cog.handle_starboard_reaction(self.payload)
        self.target.send.assert_not_awaited()

    async def test_legacy_posts_remain_deduplicated(self):
        db.execute("INSERT INTO legacyStarboardPosts VALUES (?)", (self.message.id,))
        db.commit()
        await self.cog.handle_starboard_reaction(self.payload)
        self.source.fetch_message.assert_not_awaited()

    async def test_send_failure_is_not_saved_and_does_not_log_content(self):
        self.target.send.side_effect = Forbidden(SimpleNamespace(status=403, reason="test"), "test")
        with self.assertLogs("VHF.on_reaction", level="WARNING") as logs:
            await self.cog.handle_starboard_reaction(self.payload)
        self.assertEqual(db.execute("SELECT * FROM starboardPosts").fetchall(), [])
        self.assertNotIn(self.message.content, " ".join(logs.output))

    async def test_uncached_source_and_destination_are_fetched(self):
        self.bot.get_channel.return_value = None
        self.bot.get_channel.side_effect = None
        self.bot.fetch_channel.side_effect = [self.source, self.target]
        await self.cog.handle_starboard_reaction(self.payload)
        self.assertEqual(self.bot.fetch_channel.await_count, 2)
        self.target.send.assert_awaited_once()

    def test_legacy_file_and_zero_placeholder_migration_are_preserved(self):
        with TemporaryDirectory() as directory:
            Path(directory, "message_ids.txt").write_text("50\ninvalid\n51\n", encoding="utf-8")
            db.execute("INSERT INTO starboardPosts VALUES (52, 0)")
            db.commit()
            with patch("VHF.on_reaction.BASE_DIR", Path(directory)):
                self.cog.migrate_starboard_ids()
                self.cog.migrate_starboard_ids()
        self.assertEqual(db.execute("SELECT message_id FROM legacyStarboardPosts ORDER BY message_id").fetchall(), [(50,), (51,), (52,)])
        self.assertEqual(db.execute("SELECT * FROM starboardPosts").fetchall(), [])


class ReactionRoleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.member = SimpleNamespace(id=2, bot=False, add_roles=AsyncMock(), remove_roles=AsyncMock())
        self.role = MagicMock(spec=Role)
        self.role.id = 1115726474318729257
        self.role.managed = False
        self.role.is_default.return_value = False
        self.role.__ge__.return_value = False
        self.guild = SimpleNamespace(
            id=vhf, get_member=MagicMock(return_value=None),
            fetch_member=AsyncMock(return_value=self.member),
            get_role=MagicMock(return_value=self.role),
            me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_roles=True), top_role=object()),
        )
        bot = SimpleNamespace(user=SimpleNamespace(id=1), get_guild=MagicMock(return_value=self.guild))
        with patch.object(ReactionCog, "migrate_starboard_ids"):
            self.cog = ReactionCog(bot)
        self.payload = SimpleNamespace(
            guild_id=vhf, channel_id=self.cog.role_channel_id, user_id=2,
            member=self.member, emoji=PartialEmoji(name="🌈"), event_type="REACTION_ADD",
        )

    async def test_add_and_uncached_remove_keep_existing_channel_behavior(self):
        await self.cog.handle_role_reaction(self.payload)
        self.member.add_roles.assert_awaited_once_with(self.role, reason="Reaction role added")
        self.payload.member = None
        self.payload.event_type = "REACTION_REMOVE"
        await self.cog.handle_role_reaction(self.payload)
        self.guild.fetch_member.assert_awaited_once_with(2)
        self.member.remove_roles.assert_awaited_once_with(self.role, reason="Reaction role removed")

    async def test_unassignable_role_or_missing_manage_permission_is_skipped(self):
        self.role.managed = True
        with self.assertLogs("VHF.on_reaction", level="WARNING"):
            await self.cog.handle_role_reaction(self.payload)
        self.role.managed = False
        self.guild.me.guild_permissions.manage_roles = False
        with self.assertLogs("VHF.on_reaction", level="WARNING"):
            await self.cog.handle_role_reaction(self.payload)
        self.member.add_roles.assert_not_awaited()

    async def test_missing_role_and_role_hierarchy_are_handled(self):
        self.guild.get_role.return_value = None
        with self.assertLogs("VHF.on_reaction", level="WARNING"):
            await self.cog.handle_role_reaction(self.payload)
        self.guild.get_role.return_value = self.role
        self.role.__ge__.return_value = True
        with self.assertLogs("VHF.on_reaction", level="WARNING"):
            await self.cog.handle_role_reaction(self.payload)
        self.member.add_roles.assert_not_awaited()

    async def test_role_update_http_failure_is_logged_without_raising(self):
        self.member.add_roles.side_effect = Forbidden(
            SimpleNamespace(status=403, reason="test"), "private failure detail"
        )
        with self.assertLogs("VHF.on_reaction", level="WARNING") as logs:
            await self.cog.handle_role_reaction(self.payload)
        self.assertIn("member=2 status=403", " ".join(logs.output))
        self.assertNotIn("private failure detail", " ".join(logs.output))

    async def test_missing_member_fetch_is_handled(self):
        self.payload.member = None
        self.guild.fetch_member.side_effect = NotFound(
            SimpleNamespace(status=404, reason="test"), "test"
        )
        with self.assertLogs("VHF.on_reaction", level="WARNING"):
            await self.cog.handle_role_reaction(self.payload)
        self.member.add_roles.assert_not_awaited()
        self.member.remove_roles.assert_not_awaited()
