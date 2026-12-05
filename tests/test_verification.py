"""Verification regressions with mocked Discord I/O and a disposable database."""

import tests  # Configure the disposable database before importing bot modules.

import asyncio
import sqlite3
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from discord import File, Forbidden, HTTPException, Member, NotFound, PermissionOverwrite, Role, TextChannel

from assets.functions import Verification, VerificationRoleError
from config import db, vhf
from VHF.verification import VerificationCog


def http_error(kind=HTTPException, status=500):
    return kind(SimpleNamespace(status=status, reason="test"), "test failure")


class FakeRole:
    def __init__(self, role_id, position=1, *, managed=False):
        self.id = role_id
        self.position = position
        self.managed = managed
        self.name = f"role-{role_id}"
        self.permissions = SimpleNamespace(administrator=False)

    def is_default(self):
        return self.id == 0

    def __lt__(self, other):
        return self.position < other.position

    def __ge__(self, other):
        return self.position >= other.position


class VerificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        db.execute("DELETE FROM verificationLog")
        db.commit()
        self.verification = Verification()
        self.default_role = FakeRole(0, 0)
        self.verify_role = FakeRole(Verification.VERIFY_ROLE_ID, 3)
        self.member_role = FakeRole(Verification.MEMBER_ROLE_ID, 2)
        self.untrusted_role = FakeRole(Verification.UNTRUSTED_ROLE_ID, 1)
        self.bot_member = SimpleNamespace(
            id=500,
            top_role=FakeRole(500, 10),
            guild_permissions=SimpleNamespace(manage_roles=True),
            roles=[FakeRole(500, 10)],
        )
        roles = {r.id: r for r in [self.verify_role, self.member_role, self.untrusted_role]}
        self.guild = SimpleNamespace(
            id=vhf,
            name="VHF",
            owner_id=9999,
            me=self.bot_member,
            default_role=self.default_role,
            filesize_limit=1024 * 1024,
            get_role=roles.get,
            fetch_channel=AsyncMock(),
        )
        self.member = MagicMock(spec=Member)
        self.member.id = 123
        self.member.guild = self.guild
        self.member.top_role = self.member_role
        self.member.roles = [self.default_role, self.member_role]
        self.member.send = AsyncMock()
        self.member.add_roles = AsyncMock()
        self.member.remove_roles = AsyncMock()
        self.guild.get_member = lambda user_id: self.member if user_id == self.member.id else None
        self.guild.fetch_member = AsyncMock(return_value=self.member)
        self.message = SimpleNamespace(
            id=456,
            guild=self.guild,
            channel=SimpleNamespace(id=VerificationCog.REVIEW_CHANNEL_ID),
            jump_url="https://discord.com/channels/test/review/456",
            delete=AsyncMock(),
        )
        self.permissions = SimpleNamespace(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            embed_links=True,
            attach_files=True,
        )
        self.channel = MagicMock(spec=TextChannel)
        self.channel.guild = self.guild
        self.channel.overwrites = {}
        self.channel.overwrites_for.return_value = PermissionOverwrite(view_channel=False)
        self.channel.permissions_for = lambda target: SimpleNamespace(view_channel=False) if target is self.default_role else self.permissions
        self.channel.fetch_message = AsyncMock(return_value=self.message)
        self.channel.send = AsyncMock(return_value=self.message)
        self.bot = SimpleNamespace(
            tree=MagicMock(),
            fetch_channel=AsyncMock(return_value=self.channel),
            wait_for=AsyncMock(),
        )
        self.cog = VerificationCog(self.bot)
        self.ctx = self.interaction()
        self.prompt = SimpleNamespace(
            channel=SimpleNamespace(id=777),
            edit=AsyncMock(),
        )

    def interaction(self):
        return SimpleNamespace(
            guild=self.guild,
            user=self.member,
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            edit_original_response=AsyncMock(),
        )

    async def add_request(self):
        self.assertTrue(await self.verification.add_request(self.member, self.message))

    async def run_start(self, ctx=None):
        await VerificationCog.start_verification.callback(self.cog, ctx or self.ctx)

    def confirmed_view(self):
        return SimpleNamespace(value=True, wait=AsyncMock(), stop=MagicMock())

    def prepare_dm(self):
        self.member.send.side_effect = [SimpleNamespace(jump_url="https://discord.com/channels/@me/intro"), self.prompt]

    async def test_database_rejects_duplicate_pending_requests(self):
        await self.add_request()
        self.assertFalse(await self.verification.add_request(self.member, SimpleNamespace(id=457)))
        self.assertEqual(self.verification.get_request_message_id(self.member), self.message.id)

    async def test_approval_preflight_keeps_request_and_roles_unchanged(self):
        await self.add_request()
        self.verify_role.managed = True
        with self.assertRaises(VerificationRoleError):
            await self.verification.approve(self.message, self.member)
        self.member.add_roles.assert_not_awaited()
        self.assertTrue(self.verification.has_request_for_member(self.member))

    async def test_failed_approval_keeps_request_pending(self):
        await self.add_request()
        self.member.add_roles.side_effect = http_error(Forbidden, 403)
        with self.assertRaisesRegex(VerificationRoleError, "still pending"):
            await self.verification.approve(self.message, self.member)
        self.assertTrue(self.verification.has_request_for_member(self.member))

    async def test_failed_untrusted_removal_keeps_approval_pending(self):
        await self.add_request()
        self.member.roles.append(self.untrusted_role)
        self.member.remove_roles.side_effect = http_error(Forbidden, 403)
        with self.assertRaisesRegex(VerificationRoleError, "still pending"):
            await self.verification.approve(self.message, self.member)
        self.member.add_roles.assert_awaited_once()
        self.assertTrue(self.verification.has_request_for_member(self.member))

    async def test_approval_can_grant_lower_roles_to_a_member_with_a_higher_role(self):
        await self.add_request()
        self.member.top_role = FakeRole(777, 20)
        await self.verification.approve(self.message, self.member)
        self.member.add_roles.assert_awaited_once_with(
            self.verify_role, self.member_role, reason="Successfully verified"
        )
        self.assertFalse(self.verification.has_request_for_member(self.member))

    async def test_force_refuses_higher_member_before_any_role_changes(self):
        self.member.top_role = FakeRole(777, 20)
        with self.assertRaisesRegex(VerificationRoleError, "cannot safely force"):
            await self.verification.force(self.member)
        self.member.add_roles.assert_not_awaited()
        self.member.remove_roles.assert_not_awaited()

    async def test_force_command_preserves_pending_and_verified_exclusions(self):
        await self.add_request()
        await self.cog.force_verification(self.ctx, self.member)
        self.guild.fetch_channel.assert_not_awaited()
        self.member.add_roles.assert_not_awaited()
        self.verification.remove_request(self.message)
        self.member.roles.append(self.verify_role)
        await self.cog.force_verification(self.interaction(), self.member)
        self.guild.fetch_channel.assert_not_awaited()
        self.member.add_roles.assert_not_awaited()

    async def test_force_adds_restriction_first_and_excludes_managed_roles(self):
        managed = FakeRole(900, 4, managed=True)
        self.member.roles.append(managed)
        calls = []
        self.member.add_roles.side_effect = lambda *a, **k: calls.append(("add", a))
        self.member.remove_roles.side_effect = lambda *a, **k: calls.append(("remove", a))
        self.assertTrue(await self.verification.force(self.member))
        self.assertEqual(calls, [("add", (self.untrusted_role,)), ("remove", (self.member_role,))])

    async def test_force_add_failure_does_not_strip_roles(self):
        self.member.add_roles.side_effect = http_error(Forbidden, 403)
        with self.assertRaisesRegex(VerificationRoleError, "No other roles"):
            await self.verification.force(self.member)
        self.member.remove_roles.assert_not_awaited()

    async def test_force_remove_failure_reports_partial_restriction(self):
        self.member.remove_roles.side_effect = http_error(Forbidden, 403)
        with self.assertRaisesRegex(VerificationRoleError, "Restriction may be incomplete"):
            await self.verification.force(self.member)
        self.member.add_roles.assert_awaited_once()

    async def test_departed_member_request_can_be_denied(self):
        await self.add_request()
        self.guild.get_member = lambda _: None
        self.guild.fetch_member.side_effect = http_error(NotFound, 404)
        await self.cog.approve_deny_common(self.ctx, self.message, approved=False)
        self.assertFalse(self.verification.has_request_for_message(self.message))
        self.message.delete.assert_awaited_once()

    async def test_decisions_are_serialized_and_only_one_succeeds(self):
        await self.add_request()
        first = self.interaction()
        second = self.interaction()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def update_roles(*args, **kwargs):
            entered.set()
            await release.wait()

        self.member.add_roles.side_effect = update_roles
        approving = asyncio.create_task(
            self.cog.approve_deny_common(first, self.message, approved=True)
        )
        await entered.wait()
        denying = asyncio.create_task(
            self.cog.approve_deny_common(second, self.message, approved=False)
        )
        await asyncio.sleep(0)
        second.followup.send.assert_not_awaited()
        self.assertTrue(self.verification.has_request_for_message(self.message))
        release.set()
        await asyncio.gather(approving, denying)
        self.member.add_roles.assert_awaited_once()
        self.message.delete.assert_awaited_once()
        descriptions = [str(c) for ctx in (first, second) for c in ctx.followup.send.call_args_list]
        self.assertTrue(any("no longer pending" in item for item in descriptions))
        self.assertEqual(self.cog._decision_locks, {})

    async def test_cleanup_failure_is_visible_to_moderator(self):
        await self.add_request()
        self.message.delete.side_effect = http_error(Forbidden, 403)
        with self.assertLogs("VHF.verification", level="WARNING"):
            await self.cog.approve_deny_common(self.ctx, self.message, approved=False)
        embed = self.ctx.followup.send.call_args.kwargs["embed"]
        self.assertIn("manually", embed.description)
        self.assertIn(self.message.jump_url, embed.description)
        self.assertFalse(self.verification.has_request_for_message(self.message))

    async def test_raw_delete_only_clears_review_channel_requests(self):
        await self.add_request()
        await self.cog.on_raw_message_delete(SimpleNamespace(guild_id=vhf, channel_id=1, message_id=456))
        self.assertTrue(self.verification.has_request_for_message(self.message))
        await self.cog.on_raw_message_delete(SimpleNamespace(guild_id=vhf, channel_id=self.cog.REVIEW_CHANNEL_ID, message_id=456))
        self.assertFalse(self.verification.has_request_for_message(self.message))

    async def test_bulk_review_deletion_clears_requests(self):
        await self.add_request()
        await self.cog.on_raw_bulk_message_delete(SimpleNamespace(guild_id=vhf, channel_id=self.cog.REVIEW_CHANNEL_ID, message_ids={456, 999}))
        self.assertFalse(self.verification.has_request_for_message(self.message))

    async def test_missing_review_reconciliation_clears_only_not_found(self):
        await self.add_request()
        self.channel.fetch_message.side_effect = http_error(Forbidden, 403)
        with self.assertRaises(Forbidden):
            await self.cog.reconcile_request(self.member, self.verification)
        self.assertTrue(self.verification.has_request_for_member(self.member))
        self.channel.fetch_message.side_effect = http_error(NotFound, 404)
        await self.cog.reconcile_request(self.member, self.verification)
        self.assertFalse(self.verification.has_request_for_member(self.member))

    async def test_invalid_and_oversized_images_retry_without_resetting_timeout(self):
        too_large = SimpleNamespace(size=self.guild.filesize_limit + 1, read=AsyncMock())
        invalid = SimpleNamespace(size=20, read=AsyncMock(return_value=b"not an image"))
        valid = SimpleNamespace(size=12, read=AsyncMock(return_value=b"\x89PNG\r\n\x1a\nimage"))
        self.bot.wait_for.side_effect = [
            SimpleNamespace(attachments=[too_large, invalid]),
            SimpleNamespace(attachments=[valid]),
        ]
        image = await self.cog.collect_image(self.member, self.prompt, "Send image", 1)
        try:
            self.assertEqual(image.filename, "verification-1.png")
            too_large.read.assert_not_awaited()
            self.assertEqual(self.bot.wait_for.await_count, 2)
            first, second = self.bot.wait_for.await_args_list
            self.assertLess(second.kwargs["timeout"], first.kwargs["timeout"])
            check = first.kwargs["check"]
            self.assertFalse(check(SimpleNamespace(author=SimpleNamespace(id=999), channel=self.prompt.channel)))
        finally:
            image.close()
            image.fp.close()

    async def test_public_or_unapproved_role_access_blocks_image_submission(self):
        self.channel.permissions_for = lambda _: self.permissions
        with self.assertRaisesRegex(VerificationRoleError, "@everyone"):
            await self.cog.review_channel()
        self.channel.permissions_for = lambda target: SimpleNamespace(view_channel=False) if target is self.default_role else self.permissions
        role = MagicMock(spec=Role)
        role.id = 444
        role.permissions = SimpleNamespace(administrator=False)
        self.channel.overwrites = {role: PermissionOverwrite(view_channel=True)}
        with self.assertRaisesRegex(VerificationRoleError, "outside"):
            await self.cog.review_channel()
        self.channel.send.assert_not_awaited()

    async def test_attachment_read_errors_do_not_log_signed_urls(self):
        secret_url = "https://cdn.discordapp.com/attachments/private?signature=secret"
        error = HTTPException(SimpleNamespace(status=500, reason="test"), secret_url)
        unreadable = SimpleNamespace(size=10, read=AsyncMock(side_effect=error))
        valid = SimpleNamespace(size=12, read=AsyncMock(return_value=b"\x89PNG\r\n\x1a\nimage"))
        self.bot.wait_for.side_effect = [SimpleNamespace(attachments=[unreadable]), SimpleNamespace(attachments=[valid])]
        with self.assertLogs("VHF.verification", level="WARNING") as logs:
            image = await self.cog.collect_image(self.member, self.prompt, "Send image", 1)
        try:
            self.assertNotIn("signature=secret", "\n".join(logs.output))
        finally:
            image.close()
            image.fp.close()

    async def test_reviewer_and_bot_overwrites_are_accepted(self):
        role = MagicMock(spec=Role)
        role.id = next(iter(self.cog.REVIEWER_ROLE_IDS))
        role.permissions = SimpleNamespace(administrator=False)
        self.channel.overwrites = {role: PermissionOverwrite(view_channel=True)}
        self.assertIs(await self.cog.review_channel(), self.channel)

    async def test_review_privacy_requires_explicit_everyone_deny(self):
        self.channel.overwrites_for.return_value = PermissionOverwrite()
        with self.assertRaisesRegex(VerificationRoleError, "explicitly deny"):
            await self.cog.review_channel()
        self.channel.send.assert_not_awaited()

    async def test_shared_bot_role_does_not_bypass_review_privacy(self):
        shared = MagicMock(spec=Role)
        shared.id = self.bot_member.roles[0].id
        shared.permissions = SimpleNamespace(administrator=False)
        shared.managed = False
        shared.tags = None
        self.channel.overwrites = {shared: PermissionOverwrite(view_channel=True)}
        with self.assertRaisesRegex(VerificationRoleError, "outside"):
            await self.cog.review_channel()

    async def test_only_this_bots_managed_role_bypasses_reviewer_ids(self):
        bot_role = MagicMock(spec=Role)
        bot_role.id = 800
        bot_role.permissions = SimpleNamespace(administrator=False)
        bot_role.managed = True
        bot_role.tags = SimpleNamespace(bot_id=self.bot_member.id)
        self.channel.overwrites = {bot_role: PermissionOverwrite(view_channel=True)}
        self.assertIs(await self.cog.review_channel(), self.channel)
        bot_role.tags.bot_id = 999
        with self.assertRaisesRegex(VerificationRoleError, "outside"):
            await self.cog.review_channel()

    async def test_wrong_review_channel_type_is_actionable(self):
        self.bot.fetch_channel.return_value = SimpleNamespace(id=123)
        with self.assertRaisesRegex(VerificationRoleError, "VHF text channel"):
            await self.cog.review_channel()

    async def test_database_failure_deletes_uploaded_review_message(self):
        image = File(BytesIO(b"example"), filename="verification-1.png")
        try:
            with patch.object(Verification, "add_request", new=AsyncMock(side_effect=sqlite3.OperationalError("disk full"))):
                with self.assertRaises(sqlite3.OperationalError):
                    await self.cog.submit_request(self.member, [image])
            self.message.delete.assert_awaited_once()
            sent = self.channel.send.call_args.kwargs
            self.assertEqual(sent["files"], [image])
            self.assertEqual(sent["embed"].fields, [])
        finally:
            image.close()
            image.fp.close()

    async def test_commit_failure_rolls_back_request(self):
        fake_db = MagicMock()
        fake_db.commit.side_effect = sqlite3.OperationalError("disk full")
        with patch("assets.functions.db", fake_db):
            with self.assertRaises(sqlite3.OperationalError):
                await self.verification.add_request(self.member, self.message)
        fake_db.rollback.assert_called_once()

    async def test_one_active_session_reserved_before_reconciliation(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def reconcile(*args):
            entered.set()
            await release.wait()

        self.cog.reconcile_request = reconcile
        first = asyncio.create_task(self.run_start())
        await entered.wait()
        second_ctx = self.interaction()
        await self.run_start(second_ctx)
        self.assertIn("already have", second_ctx.edit_original_response.call_args.kwargs["content"])
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertEqual(self.cog.active_sessions, set())
        self.assertEqual(self.cog._session_tasks, {})

    async def test_closed_dms_release_active_session(self):
        self.member.send.side_effect = http_error(Forbidden, 403)
        with self.assertLogs("VHF.verification", level="WARNING"):
            await self.run_start()
        self.assertEqual(self.cog.active_sessions, set())
        self.assertIn("open your DMs", self.ctx.edit_original_response.call_args.kwargs["content"])

    async def test_handoff_uses_no_later_interaction_edits_and_closes_files(self):
        self.prepare_dm()
        view = self.confirmed_view()
        images = [File(BytesIO(b"image"), filename=f"verification-{i}.png") for i in (1, 2)]
        self.cog.collect_image = AsyncMock(side_effect=images)
        self.cog.submit_request = AsyncMock(return_value=True)
        with patch("VHF.verification.YesNoButtons", return_value=view):
            await self.run_start()
        self.ctx.edit_original_response.assert_awaited_once()
        self.assertIn("Continue verification", self.ctx.edit_original_response.call_args.kwargs["content"])
        self.assertIn("sent to authorized staff", self.prompt.edit.call_args.kwargs["embed"].description)
        self.assertTrue(all(image.fp.closed for image in images))
        self.assertEqual(self.cog.active_sessions, set())

    async def test_post_submission_dm_failure_does_not_claim_submission_failed(self):
        self.prepare_dm()
        view = self.confirmed_view()
        self.cog.collect_image = AsyncMock(side_effect=[File(BytesIO(b"a"), filename="one.png"), File(BytesIO(b"b"), filename="two.png")])
        self.cog.submit_request = AsyncMock(return_value=True)
        self.prompt.edit.side_effect = [None, http_error()]
        self.member.send.side_effect = [SimpleNamespace(jump_url="dm"), self.prompt, SimpleNamespace()]
        with patch("VHF.verification.YesNoButtons", return_value=view), self.assertLogs("VHF.verification", level="WARNING"):
            await self.run_start()
        self.ctx.edit_original_response.assert_awaited_once()
        self.assertIn("pending with staff", self.member.send.call_args.kwargs["embed"].description)

    async def test_upload_timeout_only_updates_dm(self):
        self.prepare_dm()
        self.cog.collect_image = AsyncMock(side_effect=asyncio.TimeoutError)
        with patch("VHF.verification.YesNoButtons", return_value=self.confirmed_view()):
            await self.run_start()
        self.ctx.edit_original_response.assert_awaited_once()
        self.assertIn("Timed out", self.prompt.edit.call_args.kwargs["embed"].description)
        self.assertEqual(self.cog.active_sessions, set())

    async def test_unload_cancels_waiting_session(self):
        entered = asyncio.Event()

        async def reconcile(*args):
            entered.set()
            await asyncio.Event().wait()

        self.cog.reconcile_request = reconcile
        task = asyncio.create_task(self.run_start())
        await entered.wait()
        self.cog.cog_unload()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.cog.active_sessions, set())


if __name__ == "__main__":
    unittest.main()
