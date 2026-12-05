import tests  # Configure a disposable database before importing the bot.

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from discord import Forbidden, HTTPException, NotFound

from assets.moderation import AutoMod
from config import db, vhf


def http_error(kind=HTTPException, status=500):
    return kind(SimpleNamespace(status=status, reason="test"), {"code": 0, "message": "test"})


class InvitePatternTests(unittest.TestCase):
    def test_supported_invite_forms(self):
        for text in (
            "discord.gg/Example",
            "<https://discord.gg/Example>",
            "HTTP://WWW.DISCORD.COM/invite/Example?event=123",
            "www.discordapp.com/invite/Example",
            "https://discordapp.com/invite/Example",
        ):
            with self.subTest(text=text):
                self.assertEqual(AutoMod.INVITE_PATTERN.search(text).group("code"), "Example")

    def test_lookalikes_are_not_invites(self):
        for text in (
            "notdiscord.gg/Example",
            "https://evil-discord.gg/Example",
            "https://example.com/discord.gg/Example",
            "https://discord.gg.evil.com/Example",
            "user@discord.gg/Example",
            "https://discord.com.evil/invite/Example",
        ):
            with self.subTest(text=text):
                self.assertIsNone(AutoMod.INVITE_PATTERN.search(text))


class ModerationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        db.execute("DELETE FROM blacklistedServersData")
        db.commit()
        self.message = SimpleNamespace(
            id=100,
            guild=SimpleNamespace(id=vhf),
            channel=SimpleNamespace(id=200),
            author=SimpleNamespace(bot=False),
            content="https://discord.gg/Example",
            attachments=[],
            delete=AsyncMock(),
        )
        self.bot = SimpleNamespace(fetch_invite=AsyncMock())
        self.automod = AutoMod(self.bot, self.message)

    async def test_advertising_is_deleted_without_lookup_when_blacklist_empty(self):
        self.assertTrue(await self.automod.process_automod())
        self.message.delete.assert_awaited_once()
        self.bot.fetch_invite.assert_not_awaited()

    async def test_allowed_advertising_channel(self):
        self.message.channel.id = next(iter(AutoMod.ADVERTISING_CHANNEL_IDS))
        self.assertFalse(await self.automod.process_automod())
        self.message.delete.assert_not_awaited()

    async def test_blacklist_overrides_advertising_exception(self):
        db.execute("INSERT INTO blacklistedServersData VALUES (?, ?)", (300, "test"))
        db.commit()
        self.message.channel.id = next(iter(AutoMod.ADVERTISING_CHANNEL_IDS))
        self.bot.fetch_invite.return_value = SimpleNamespace(guild=SimpleNamespace(id=300))
        self.message.content = "www.discordapp.com/invite/Example"
        self.assertTrue(await self.automod.process_automod())
        self.bot.fetch_invite.assert_awaited_once_with("https://discord.gg/Example")

    async def test_duplicate_invites_are_only_resolved_once(self):
        db.execute("INSERT INTO blacklistedServersData VALUES (?, ?)", (300, "test"))
        db.commit()
        self.message.channel.id = next(iter(AutoMod.ADVERTISING_CHANNEL_IDS))
        self.message.content = "discord.gg/Example discord.com/invite/Example"
        self.bot.fetch_invite.return_value = SimpleNamespace(guild=SimpleNamespace(id=301))
        self.assertFalse(await self.automod.process_automod())
        self.bot.fetch_invite.assert_awaited_once()

    async def test_invalid_invite_is_still_advertising(self):
        db.execute("INSERT INTO blacklistedServersData VALUES (?, ?)", (300, "test"))
        db.commit()
        self.bot.fetch_invite.side_effect = http_error(NotFound, 404)
        self.assertTrue(await self.automod.process_automod())
        self.message.delete.assert_awaited_once()

    async def test_lookup_failure_does_not_disable_advertising_rule(self):
        db.execute("INSERT INTO blacklistedServersData VALUES (?, ?)", (300, "test"))
        db.commit()
        self.bot.fetch_invite.side_effect = http_error()
        with self.assertLogs("assets.moderation", level="WARNING") as captured:
            self.assertTrue(await self.automod.process_automod())
        self.assertNotIn("discord.gg", " ".join(captured.output))

    async def test_failed_deletion_is_logged_without_content(self):
        self.message.delete.side_effect = http_error(Forbidden, 403)
        with self.assertLogs("assets.moderation", level="WARNING") as captured:
            self.assertFalse(await self.automod.process_automod())
        self.assertIn("message=100", " ".join(captured.output))
        self.assertNotIn("discord.gg", " ".join(captured.output))

    async def test_already_deleted_message_is_handled(self):
        self.message.delete.side_effect = http_error(NotFound, 404)
        self.assertTrue(await self.automod.process_automod())

    async def test_scope_excludes_dms_other_guilds_and_bots(self):
        for guild, bot in ((None, False), (SimpleNamespace(id=999), False), (SimpleNamespace(id=vhf), True)):
            self.message.guild = guild
            self.message.author.bot = bot
            self.assertFalse(await self.automod.process_automod())
        self.message.delete.assert_not_awaited()

    async def test_attachments_only_channel(self):
        self.message.content = "no image"
        self.message.channel.id = AutoMod.ATTACHMENTS_ONLY_CHANNEL_ID
        self.assertTrue(await self.automod.process_automod())
        self.message.delete.reset_mock()
        self.message.attachments = [object()]
        self.assertFalse(await self.automod.process_automod())
        self.message.delete.assert_not_awaited()
