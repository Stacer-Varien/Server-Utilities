import tests  # Select the disposable database before importing config.

import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from config import db
from shared.youtube import (
    Subscription, YouTubeNotifications, notify, parse_feed, subscriptions,
)

CHANNEL = "UC" + "x" * 22
URL = "https://discord.com/api/webhooks/123456789012345678/" + "a" * 68


class YouTubeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with db:
            db.execute("DELETE FROM youtubeNotifications")
        self.hook = SimpleNamespace(id=100, send=AsyncMock())
        self.sub = Subscription(CHANNEL, "", self.hook, None)

    def test_channel_id_formats_and_upload_order(self):
        for header in (CHANNEL, CHANNEL[2:]):
            feed = f"""<feed xmlns="http://www.w3.org/2005/Atom"
                xmlns:yt="http://www.youtube.com/xml/schemas/2015">
                <yt:channelId>{header}</yt:channelId><title>Creator</title>
                <entry><yt:videoId>22222222222</yt:videoId>
                <published>2026-01-02T00:00:00Z</published></entry>
                <entry><yt:videoId>11111111111</yt:videoId>
                <published>2026-01-01T00:00:00Z</published></entry></feed>"""
            title, entries = parse_feed(feed, CHANNEL)
            self.assertEqual(title, "Creator")
            self.assertEqual([item[1] for item in entries], ["11111111111", "22222222222"])
            with self.assertRaises(ValueError):
                parse_feed(feed, "UC" + "z" * 22)

    async def test_initial_silence_catchup_and_deleted_latest(self):
        old, first, second = (1, "old"), (2, "first"), (3, "second")
        await notify(self.sub, ("Creator", [old]))
        self.hook.send.assert_not_awaited()
        for entries in ([old, first, second], [old, first], [old, first, second]):
            await notify(self.sub, ("Creator", entries))
        calls = self.hook.send.await_args_list
        self.assertEqual([c.args[0].split("=")[-1] for c in calls], ["first", "second"])
        self.assertEqual(calls[0].kwargs["allowed_mentions"].to_dict(), {"parse": []})
        self.assertTrue(calls[0].kwargs["wait"])

    async def test_retry_only_unconfirmed_upload(self):
        await notify(self.sub, ("Creator", []))
        self.hook.send.side_effect = [None, TimeoutError(), None]
        feed = ("Creator", [(1, "first"), (2, "second")])
        with self.assertRaises(TimeoutError):
            await notify(self.sub, feed)
        await notify(self.sub, feed)
        self.assertEqual([c.args[0].split("=")[-1] for c in self.hook.send.await_args_list],
                         ["first", "second", "second"])

    async def test_role_and_override_are_destination_specific(self):
        other = SimpleNamespace(id=101, send=AsyncMock())
        sub = Subscription(CHANNEL, "Custom", other, 123)
        await notify(self.sub, ("Creator", [(1, "old")]))
        await notify(sub, ("Creator", []))
        await notify(sub, ("Creator", [(1, "old")]))
        call = other.send.await_args
        self.assertTrue(call.args[0].startswith("<@&123>\nCustom just uploaded"))
        self.assertEqual(call.kwargs["allowed_mentions"].to_dict(), {"parse": [], "roles": [123]})

    async def test_invalid_configuration_and_duplicate_destinations(self):
        settings = {
            "YOUTUBE_CHANNEL_ID": CHANNEL, "YOUTUBE_WEBHOOK_URL": URL,
            "YOUTUBE_CHANNEL_ID_TWO": CHANNEL, "YOUTUBE_WEBHOOK_URL_TWO": URL,
            "YOUTUBE_CHANNEL_ID_BAD": CHANNEL, "YOUTUBE_WEBHOOK_URL_BAD": "private",
        }
        with patch.dict(os.environ, settings, clear=True), self.assertLogs("shared.youtube") as logs:
            configured = list(subscriptions(object()))
        self.assertEqual(len(configured), 1)
        self.assertNotIn("private", str(logs.output))

    async def test_one_failed_feed_does_not_stop_other_channels(self):
        cog = YouTubeNotifications(AsyncMock())
        other = Subscription("UC" + "y" * 22, "", self.hook, None)
        with (
            patch("shared.youtube.subscriptions", return_value=[self.sub, other]),
            patch("shared.youtube.fetch_feed", side_effect=[TimeoutError("secret"), ("Creator", [])]),
            self.assertLogs("shared.youtube") as logs,
        ):
            await cog.poll()
        self.assertNotIn("secret", str(logs.output))
        self.assertEqual(db.execute("SELECT channel_id FROM youtubeNotifications").fetchall(),
                         [(other.channel_id,)])
