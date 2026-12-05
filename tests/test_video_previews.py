import tests  # Configure a disposable database before importing bot modules.

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock

from discord import (
    AllowedMentions, Color, Forbidden, HTTPException, NotFound,
    PermissionOverwrite, ui,
)
from discord.http import handle_message_parameters

from config import db
from tests import test_reactions as reaction_fixtures
from VHF.on_reaction import build_starboard_gallery, is_video_attachment


def media_attachment(index=0, *, extension="mp4", content_type=None, spoiler=False):
    item = reaction_fixtures.attachment(index, extension=extension, spoiler=spoiler)
    item.content_type = content_type
    item.read = AsyncMock()
    item.to_file = AsyncMock()
    return item


def all_components(components):
    for component in components:
        yield component
        yield from all_components(component.get("components", []))


def components_of_type(view, component_type):
    return [item for item in all_components(view.to_components()) if item["type"] == component_type]


class VideoDetectionTests(unittest.TestCase):
    def test_video_mime_types_and_existing_extensions_are_detected(self):
        for extension, mime in (
            ("bin", "video/mp4"),
            ("bin", "video/webm"),
            ("bin", "Video/MP4"),
            ("mp4", None),
            ("WEBM", "application/octet-stream"),
            ("MOV", "application/octet-stream"),
        ):
            with self.subTest(extension=extension, mime=mime):
                self.assertTrue(is_video_attachment(media_attachment(extension=extension, content_type=mime)))

    def test_images_documents_and_missing_mime_are_not_video(self):
        for extension, mime in (("png", "image/png"), ("pdf", "application/pdf"), ("txt", None)):
            with self.subTest(extension=extension, mime=mime):
                self.assertFalse(is_video_attachment(media_attachment(extension=extension, content_type=mime)))
        self.assertFalse(is_video_attachment(reaction_fixtures.attachment()))


class GalleryLayoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.message = reaction_fixtures.source_message(reaction_fixtures.text_channel())
        self.message.attachments = [media_attachment()]

    async def test_single_video_has_pink_container_attribution_timestamp_and_jump_button(self):
        view = build_starboard_gallery(self.message)
        self.assertIsInstance(view, ui.LayoutView)
        containers = components_of_type(view, 17)
        self.assertEqual(len(containers), 1)
        self.assertEqual(containers[0]["accent_color"], Color.pink().value)
        texts = components_of_type(view, 10)
        self.assertIn(self.message.channel.mention, texts[0]["content"])
        self.assertIn(str(self.message.author), texts[0]["content"])
        self.assertIn(self.message.content, texts[0]["content"])
        self.assertIn("05/12/2026", texts[-1]["content"])
        self.assertIn("UTC", texts[-1]["content"])
        galleries = components_of_type(view, 12)
        self.assertEqual(len(galleries), 1)
        self.assertEqual(galleries[0]["items"][0]["media"]["url"], self.message.attachments[0].url)
        buttons = components_of_type(view, 2)
        self.assertEqual(len(buttons), 1)
        self.assertEqual(buttons[0]["url"], self.message.jump_url)
        self.assertEqual(buttons[0]["label"], "Jump to message")
        self.assertEqual(buttons[0]["style"], 5)

    async def test_multiple_videos_and_mixed_images_keep_attachment_order(self):
        self.message.attachments = [
            media_attachment(0, extension="png"),
            media_attachment(1, extension="webm"),
            media_attachment(2, extension="pdf"),
            media_attachment(3, extension="JPG"),
            media_attachment(4, extension="mov"),
            media_attachment(5, extension="gif"),
        ]
        items = components_of_type(build_starboard_gallery(self.message), 12)[0]["items"]
        expected = [self.message.attachments[index].url for index in (0, 1, 3, 4, 5)]
        self.assertEqual([item["media"]["url"] for item in items], expected)

    async def test_gallery_caps_supported_items_at_ten(self):
        self.message.attachments = [media_attachment(index) for index in range(12)]
        items = components_of_type(build_starboard_gallery(self.message), 12)[0]["items"]
        self.assertEqual(len(items), 10)
        self.assertEqual([item["media"]["url"] for item in items], [item.url for item in self.message.attachments[:10]])

    async def test_spoiler_video_and_image_flags_are_preserved(self):
        self.message.attachments = [
            media_attachment(0, spoiler=True),
            media_attachment(1, extension="png", spoiler=True),
            media_attachment(2),
        ]
        items = components_of_type(build_starboard_gallery(self.message), 12)[0]["items"]
        self.assertEqual([item.get("spoiler", False) for item in items], [True, True, False])

    async def test_serialization_uses_components_v2_without_embeds_or_content(self):
        self.message.content = "@everyone <@123> media post"
        view = build_starboard_gallery(self.message)
        payload = handle_message_parameters(view=view, allowed_mentions=AllowedMentions.none()).payload
        self.assertEqual(payload["flags"] & 32768, 32768)
        self.assertNotIn("content", payload)
        self.assertNotIn("embeds", payload)
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertLessEqual(view.content_length(), 4000)

    async def test_long_text_is_bounded_and_spoiler_boundaries_are_preserved(self):
        self.message.content = "x" * 2000
        view = build_starboard_gallery(self.message)
        text = "\n".join(item["content"] for item in components_of_type(view, 10))
        self.assertIn("x" * 1000, text)
        self.assertNotIn("x" * 1001, text)
        self.assertLessEqual(view.content_length(), 4000)
        self.message.content = "||private-spoiler" + "x" * 1500 + "||"
        text = "\n".join(item["content"] for item in components_of_type(build_starboard_gallery(self.message), 10))
        self.assertNotIn("private-spoiler", text)
        self.message.content = "||short secret||"
        text = "\n".join(item["content"] for item in components_of_type(build_starboard_gallery(self.message), 10))
        self.assertIn("||short secret||", text)

    async def test_gallery_uses_urls_without_downloading_or_reuploading(self):
        build_starboard_gallery(self.message)
        for item in self.message.attachments:
            item.read.assert_not_awaited()
            item.to_file.assert_not_awaited()


class VideoStarboardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reaction_fixtures.StarboardTests.setUp(self)
        self.message.attachments = [media_attachment()]

    def assert_mentions_disabled(self, kwargs):
        self.assertEqual(kwargs["allowed_mentions"].to_dict(), {"parse": []})

    def records(self):
        return db.execute("SELECT message_id, starboard_message_id FROM starboardPosts").fetchall()

    async def test_video_sends_one_gallery_and_saves_its_message_id(self):
        await self.cog.handle_starboard_reaction(self.payload)
        self.target.send.assert_awaited_once()
        kwargs = self.target.send.await_args.kwargs
        self.assertIsInstance(kwargs["view"], ui.LayoutView)
        self.assertNotIn("content", kwargs)
        self.assertNotIn("embeds", kwargs)
        self.assert_mentions_disabled(kwargs)
        self.assertEqual(self.records(), [(300, 400)])
        self.message.attachments[0].read.assert_not_awaited()
        self.message.attachments[0].to_file.assert_not_awaited()

    async def test_mime_only_video_selects_gallery(self):
        self.message.attachments = [media_attachment(extension="bin", content_type="video/mp4")]
        await self.cog.handle_starboard_reaction(self.payload)
        self.assertIsInstance(self.target.send.await_args.kwargs["view"], ui.LayoutView)

    async def test_image_only_posts_keep_legacy_embed_and_jump_button(self):
        self.message.attachments = [media_attachment(extension="png")]
        await self.cog.handle_starboard_reaction(self.payload)
        kwargs = self.target.send.await_args.kwargs
        self.assertIn("embeds", kwargs)
        self.assertIsInstance(kwargs["view"], ui.View)
        self.assertNotIsInstance(kwargs["view"], ui.LayoutView)
        self.assertEqual(kwargs["view"].children[0].url, self.message.jump_url)
        self.assert_mentions_disabled(kwargs)

    async def test_video_still_requires_three_total_reactions(self):
        self.message.reactions[0].count = 2
        await self.cog.handle_starboard_reaction(self.payload)
        self.target.send.assert_not_awaited()
        self.message.reactions[0].count = 3
        await self.cog.handle_starboard_reaction(self.payload)
        self.target.send.assert_awaited_once()

    async def test_video_nsfw_source_cannot_be_reposted_to_sfw_destination(self):
        self.target.is_nsfw.return_value = False
        with self.assertLogs("VHF.on_reaction", level="WARNING"):
            await self.cog.handle_starboard_reaction(self.payload)
        self.target.send.assert_not_awaited()
        self.assertEqual(self.records(), [])

    async def test_video_reading_audience_mismatch_is_rejected(self):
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
        self.assertEqual(self.records(), [])

    async def test_http_400_gallery_rejection_falls_back_once_and_saves_fallback_id(self):
        self.target.send.side_effect = [
            HTTPException(SimpleNamespace(status=400, reason="test"), "test"),
            SimpleNamespace(id=401),
        ]
        with self.assertLogs("VHF.on_reaction", level="WARNING"):
            await self.cog.handle_starboard_reaction(self.payload)
        self.assertEqual(self.target.send.await_count, 2)
        first, fallback = [call.kwargs for call in self.target.send.await_args_list]
        self.assertIsInstance(first["view"], ui.LayoutView)
        self.assertNotIn("embeds", first)
        self.assertIn("embeds", fallback)
        self.assertIsInstance(fallback["view"], ui.View)
        self.assertNotIsInstance(fallback["view"], ui.LayoutView)
        self.assert_mentions_disabled(first)
        self.assert_mentions_disabled(fallback)
        self.assertEqual(self.records(), [(300, 401)])

    async def test_non_400_errors_do_not_fallback_or_save_a_record(self):
        for status, error_type in ((403, Forbidden), (404, NotFound), (429, HTTPException), (500, HTTPException)):
            with self.subTest(status=status):
                self.target.send.reset_mock()
                self.target.send.side_effect = error_type(
                    SimpleNamespace(status=status, reason="test"), "private signed URL"
                )
                with self.assertLogs("VHF.on_reaction", level="WARNING") as logs:
                    await self.cog.handle_starboard_reaction(self.payload)
                self.target.send.assert_awaited_once()
                self.assertEqual(self.records(), [])
                self.assertNotIn("private signed URL", " ".join(logs.output))

    async def test_failed_fallback_stops_after_two_attempts_and_saves_no_record(self):
        for fallback_status in (400, 403, 500):
            with self.subTest(fallback_status=fallback_status):
                self.target.send.reset_mock()
                self.target.send.side_effect = [
                    HTTPException(SimpleNamespace(status=400, reason="test"), "test"),
                    HTTPException(SimpleNamespace(status=fallback_status, reason="test"), "test"),
                ]
                with self.assertLogs("VHF.on_reaction", level="WARNING"):
                    await self.cog.handle_starboard_reaction(self.payload)
                self.assertEqual(self.target.send.await_count, 2)
                self.assertEqual(self.records(), [])

    async def test_image_only_http_400_does_not_retry_as_gallery(self):
        self.message.attachments = [media_attachment(extension="jpg")]
        self.target.send.side_effect = HTTPException(SimpleNamespace(status=400, reason="test"), "test")
        with self.assertLogs("VHF.on_reaction", level="WARNING"):
            await self.cog.handle_starboard_reaction(self.payload)
        self.target.send.assert_awaited_once()
        self.assertEqual(self.records(), [])

    async def test_concurrent_video_events_post_and_record_once(self):
        async def delayed_send(**kwargs):
            await asyncio.sleep(0)
            return SimpleNamespace(id=400)

        self.target.send.side_effect = delayed_send
        await asyncio.gather(
            self.cog.handle_starboard_reaction(self.payload),
            self.cog.handle_starboard_reaction(self.payload),
        )
        self.target.send.assert_awaited_once()
        self.assertEqual(self.records(), [(300, 400)])

    async def test_previously_posted_video_is_not_sent_again(self):
        db.execute("INSERT INTO starboardPosts VALUES (?, ?)", (self.message.id, 401))
        db.commit()
        await self.cog.handle_starboard_reaction(self.payload)
        self.target.send.assert_not_awaited()
        self.assertEqual(self.records(), [(300, 401)])
