import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
from json import load
from sqlite3 import Error as DatabaseError

from discord import (
    AllowedMentions,
    Color,
    Embed,
    File,
    Forbidden,
    HTTPException,
    Interaction,
    Member,
    Message,
    NotFound,
    Object,
    RawBulkMessageDeleteEvent,
    RawMessageDeleteEvent,
    Role,
    TextChannel,
    app_commands as Serverutil,
)
from discord.ext.commands import Bot, Cog, GroupCog

from assets.components import YesNoButtons
from assets.functions import Verification, VerificationRoleError
from config import BASE_DIR, vhf

logger = logging.getLogger(__name__)


class VerificationCog(GroupCog, name="verification"):
    REVIEW_CHANNEL_ID = 1055487338500857946
    LOG_CHANNEL_ID = 991655158930997358
    START_CHANNEL_ID = 1059903781552267294
    REVIEWER_ROLE_IDS = {977127630518226944, 1003586650498146344}
    STEP_TIMEOUT = 600
    MAX_IMAGE_BYTES = 10 * 1024 * 1024

    def __init__(self, bot: Bot):
        self.bot = bot
        self.active_sessions: set[int] = set()
        self._session_tasks: dict[int, asyncio.Task] = {}
        self._decision_locks: dict[int, tuple[asyncio.Lock, int]] = {}
        self.context_menus = [
            Serverutil.ContextMenu(
                name="Approve Verification", callback=self.approve_verification
            ),
            Serverutil.ContextMenu(
                name="Deny Verification", callback=self.deny_verification
            ),
            Serverutil.ContextMenu(
                name="Force Verification", callback=self.force_verification
            ),
        ]
        for command in self.context_menus:
            self.bot.tree.add_command(command, guild=Object(vhf))

    def cog_unload(self) -> None:
        for task in tuple(self._session_tasks.values()):
            task.cancel()
        for command in self.context_menus:
            self.bot.tree.remove_command(
                command.name, guild=Object(vhf), type=command.type
            )

    @asynccontextmanager
    async def request_lock(self, message_id: int):
        # Count waiting moderators too, so the lock cannot disappear while a
        # second decision is waiting for the first one.
        lock, users = self._decision_locks.get(message_id, (asyncio.Lock(), 0))
        self._decision_locks[message_id] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            _, users = self._decision_locks[message_id]
            if users == 1:
                del self._decision_locks[message_id]
            else:
                self._decision_locks[message_id] = (lock, users - 1)

    async def get_request_member(
        self, message: Message, verification: Verification
    ) -> Member | None:
        if message.guild is None:
            return None
        user_id = verification.get_request_user_id(message)
        if user_id is None:
            return None
        member = message.guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await message.guild.fetch_member(user_id)
        except NotFound:
            return None

    async def reconcile_request(self, member: Member, verification: Verification):
        message_id = verification.get_request_message_id(member)
        if message_id is None:
            return
        async with self.request_lock(message_id):
            if verification.get_request_message_id(member) != message_id:
                return
            channel = await self.review_channel()
            try:
                await channel.fetch_message(message_id)
            except NotFound:
                verification.remove_request_id(message_id)

    @Cog.listener()
    async def on_raw_message_delete(self, payload: RawMessageDeleteEvent):
        if payload.guild_id == vhf and payload.channel_id == self.REVIEW_CHANNEL_ID:
            async with self.request_lock(payload.message_id):
                Verification().remove_request_id(payload.message_id)

    @Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: RawBulkMessageDeleteEvent):
        if payload.guild_id == vhf and payload.channel_id == self.REVIEW_CHANNEL_ID:
            for message_id in payload.message_ids:
                async with self.request_lock(message_id):
                    Verification().remove_request_id(message_id)

    async def delete_review_message(self, message: Message) -> bool:
        try:
            await message.delete()
        except NotFound:
            return True
        except HTTPException:
            logger.warning("Could not delete verification review %s", message.id)
            try:
                channel = await self.bot.fetch_channel(self.LOG_CHANNEL_ID)
                await channel.send(
                    embed=Embed(
                        title="Verification images need manual cleanup",
                        description=(
                            "The bot could not delete a private review message. "
                            f"Authorized staff must remove it: {message.jump_url}"
                        ),
                        color=Color.red(),
                    ),
                    allowed_mentions=AllowedMentions.none(),
                )
            except HTTPException:
                logger.warning("Could not report cleanup failure for %s", message.id)
            return False
        return True

    async def approve_deny_common(
        self, ctx: Interaction, message: Message, approved: bool
    ):
        await ctx.response.defer(ephemeral=True)
        if (
            ctx.guild is None
            or ctx.guild.id != vhf
            or message.guild is None
            or message.guild.id != vhf
            or message.channel.id != self.REVIEW_CHANNEL_ID
        ):
            await ctx.followup.send(
                "Choose a verification request in the staff review channel.",
                ephemeral=True,
            )
            return
        async with self.request_lock(message.id):
            verification = Verification()
            user_id = verification.get_request_user_id(message)
            if user_id is None:
                await ctx.followup.send(
                    "This request is no longer pending.", ephemeral=True
                )
                return
            try:
                member = await self.get_request_member(message, verification)
                if approved:
                    if member is None:
                        await ctx.followup.send(
                            "This member has left the server. Deny the request to clear it.",
                            ephemeral=True,
                        )
                        return
                    await verification.approve(message, member)
                else:
                    await verification.deny(message)
            except (VerificationRoleError, HTTPException, DatabaseError) as error:
                logger.warning("Verification decision failed for review %s (%s)", message.id, type(error).__name__)
                description = (
                    str(error)
                    if isinstance(error, VerificationRoleError)
                    else "The action could not be saved or completed. The request is still pending; check the member's roles before retrying."
                )
                await ctx.followup.send(description, ephemeral=True)
                return

            outcome = "approved" if approved else "denied"
            cleaned = await self.delete_review_message(message)
            if member is not None:
                dm_embed = Embed(
                    description=(
                        f"Hi {member}\nYour verification has been {outcome} "
                        f"in {ctx.guild.name}! You can delete your verification DM uploads."
                    ),
                    color=Color.green() if approved else Color.red(),
                )
                dm_embed.set_footer(
                    text="Verification does not grant NSFW access automatically."
                )
                try:
                    await member.send(embed=dm_embed)
                except HTTPException:
                    pass
            await self.send_verification_log(
                title=f"Verification Log ({outcome.title()})",
                member=member,
                moderator=ctx.user,
                user_id=user_id,
            )
            description = f"{member or f'User {user_id} (left server)'} has been {outcome}."
            if not cleaned:
                description += f" Delete the remaining private review message manually: {message.jump_url}"
            await ctx.followup.send(
                embed=Embed(description=description, color=Color.green() if cleaned else Color.orange()),
                ephemeral=True,
            )

    async def send_verification_log(
        self, title: str, member: Member | None, moderator: Member, user_id: int
    ):
        embed = Embed(title=title)
        embed.add_field(name="Member", value=str(member or "Left server"), inline=False)
        embed.add_field(name="ID", value=str(user_id), inline=False)
        embed.add_field(name="Moderator", value=str(moderator), inline=False)
        embed.add_field(name="Moderator ID", value=str(moderator.id), inline=False)
        embed.add_field(
            name="Date and Time",
            value=f"<t:{int(datetime.now(timezone.utc).timestamp())}:F>",
            inline=False,
        )
        try:
            channel = await self.bot.fetch_channel(self.LOG_CHANNEL_ID)
            await channel.send(embed=embed, allowed_mentions=AllowedMentions.none())
        except HTTPException:
            logger.warning("Could not send verification log for member %s", user_id)

    @Serverutil.checks.has_any_role(*REVIEWER_ROLE_IDS)
    async def approve_verification(self, ctx: Interaction, message: Message):
        await self.approve_deny_common(ctx, message, approved=True)

    @Serverutil.checks.has_any_role(*REVIEWER_ROLE_IDS)
    async def deny_verification(self, ctx: Interaction, message: Message):
        await self.approve_deny_common(ctx, message, approved=False)

    @Serverutil.checks.has_any_role(*REVIEWER_ROLE_IDS)
    async def force_verification(self, ctx: Interaction, member: Member):
        await ctx.response.defer(ephemeral=True)
        verification = Verification()
        if verification.has_request_for_member(member):
            await ctx.followup.send(f"{member} already requested an ID verification.", ephemeral=True)
            return
        if verification.is_verified(member):
            await ctx.followup.send(f"{member} is already verified.", ephemeral=True)
            return
        try:
            # Resolve the notice destination before making any role changes.
            verify_here = await member.guild.fetch_channel(self.START_CHANNEL_ID)
            if not isinstance(verify_here, TextChannel) or verify_here.guild.id != vhf:
                raise VerificationRoleError(
                    "The configured verification start channel is not a VHF text channel. No roles were changed."
                )
            if not await verification.force(member):
                raise VerificationRoleError("The configured untrusted role could not be found.")
        except (VerificationRoleError, HTTPException) as error:
            description = str(error) if isinstance(error, VerificationRoleError) else "The verification channel could not be reached. No roles were changed."
            await ctx.followup.send(description, ephemeral=True)
            return

        notice = Embed(
            description=(
                "Staff require you to verify due to a concern about your age, identity, "
                "or account automation. The untrusted role has been added and removable "
                "roles have been removed. Managed roles cannot be removed by this bot."
            ),
            color=Color.red(),
        )
        notice.add_field(
            name="How to start verification?",
            value=f"Type `/verification start` in {verify_here.jump_url}. Make sure your DMs are temporarily open.",
            inline=False,
        )
        notice.add_field(
            name="What happens if I don't verify?",
            value="You have 48 hours to successfully verify, or staff may ban you. This applies only to forced verification; staff review the deadline manually.",
            inline=False,
        )
        notice.add_field(
            name="What happens after verification?",
            value="The untrusted role will be removed and the verified member roles will be added. Other roles must be selected again.",
            inline=False,
        )
        delivered = True
        try:
            await member.send(embed=notice)
        except HTTPException:
            try:
                await verify_here.send(content=member.mention, embed=notice, allowed_mentions=AllowedMentions(users=[member]))
            except HTTPException:
                delivered = False
                logger.warning("Forced-verification notice failed for %s", member.id)

        log_embed = Embed(title="Notice of Force Verification")
        log_embed.add_field(name="Member", value=f"{member} ({member.id})", inline=False)
        log_embed.add_field(name="Moderator", value=f"{ctx.user} ({ctx.user.id})", inline=False)
        log_embed.add_field(
            name="Manual staff review due",
            value=f"<t:{int((datetime.now(timezone.utc) + timedelta(hours=48)).timestamp())}:R>",
            inline=False,
        )
        try:
            channel = await self.bot.fetch_channel(self.LOG_CHANNEL_ID)
            await channel.send(embed=log_embed, allowed_mentions=AllowedMentions.none())
        except HTTPException:
            logger.warning("Could not log forced verification for %s", member.id)
        description = f"Forced-verification roles updated for {member}."
        description += " The notice was sent." if delivered else " The notice could not be delivered; contact the member manually."
        await ctx.followup.send(description, ephemeral=True)

    @staticmethod
    def image_extension(data: bytes) -> str | None:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return ".png"
        if data.startswith(b"\xff\xd8\xff"):
            return ".jpg"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return ".gif"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return ".webp"
        return None

    async def collect_image(
        self, member: Member, prompt: Message, step: str, index: int
    ) -> File:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.STEP_TIMEOUT
        maximum = min(self.MAX_IMAGE_BYTES, member.guild.filesize_limit)

        def is_member_message(message: Message):
            return message.author.id == member.id and message.channel.id == prompt.channel.id

        await prompt.edit(embed=Embed(description=step))
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            message = await self.bot.wait_for("message", check=is_member_message, timeout=remaining)
            error = f"Send one PNG, JPEG, GIF, or WebP image, up to {maximum // (1024 * 1024)} MB."
            for attachment in message.attachments:
                if attachment.size > maximum:
                    continue
                # Download into memory only; untrusted filenames never become paths.
                try:
                    data = await asyncio.wait_for(
                        attachment.read(), timeout=max(0, deadline - loop.time())
                    )
                except HTTPException:
                    logger.warning("Could not read verification upload for member %s", member.id)
                    continue
                extension = self.image_extension(data)
                if extension and len(data) <= maximum:
                    return File(BytesIO(data), filename=f"verification-{index}{extension}")
            await prompt.edit(embed=Embed(description=f"{error}\n\n{step}", color=Color.red()))

    async def review_channel(self):
        channel = await self.bot.fetch_channel(self.REVIEW_CHANNEL_ID)
        if not isinstance(channel, TextChannel) or channel.guild.id != vhf:
            raise VerificationRoleError(
                "The configured staff review channel must be a VHF text channel."
            )
        if (
            channel.overwrites_for(channel.guild.default_role).view_channel is not False
            or channel.permissions_for(channel.guild.default_role).view_channel
        ):
            raise VerificationRoleError(
                "The staff review channel must explicitly deny View Channel to @everyone. Ask staff to fix its permissions."
            )
        bot_member = channel.guild.me
        if bot_member is None:
            raise VerificationRoleError("The bot's server membership could not be resolved.")
        for target, overwrite in channel.overwrites.items():
            if overwrite.view_channel is not True:
                continue
            if isinstance(target, Role):
                authorized = (
                    target.id in self.REVIEWER_ROLE_IDS
                    or (
                        target.managed
                        and target.tags is not None
                        and target.tags.bot_id == bot_member.id
                    )
                    or target.permissions.administrator
                )
            else:
                member = channel.guild.get_member(target.id)
                authorized = target.id == bot_member.id or (
                    member is not None
                    and (
                        member.guild_permissions.administrator
                        or any(role.id in self.REVIEWER_ROLE_IDS for role in member.roles)
                    )
                )
            if not authorized:
                raise VerificationRoleError(
                    "The review channel grants access outside the configured reviewer "
                    f"roles (overwrite {target.id}). Ask staff to restrict that access "
                    "or configure the authorized reviewer role IDs before collecting images."
                )
        permissions = channel.permissions_for(bot_member)
        if not (
            permissions.view_channel
            and permissions.send_messages
            and permissions.attach_files
            and permissions.read_message_history
            and permissions.embed_links
        ):
            raise VerificationRoleError(
                "The bot needs View Channel, Read Message History, Send Messages, "
                "Embed Links, and Attach Files in the private staff review channel."
            )
        return channel

    async def submit_request(self, member: Member, files: list[File]) -> bool:
        channel = await self.review_channel()
        request = await channel.send(
            content=f"New request from {member} `{member.id}`",
            embed=Embed(title="Verification images", description="Review the attached images privately.", color=Color.random()),
            files=files,
            allowed_mentions=AllowedMentions.none(),
        )
        try:
            added = await Verification().add_request(member, request)
        except DatabaseError:
            await self.delete_review_message(request)
            raise
        if not added:
            await self.delete_review_message(request)
        return added

    @Serverutil.command(name="start", description="Start the verification process")
    async def start_verification(self, ctx: Interaction):
        await ctx.response.defer(ephemeral=True)
        if ctx.guild is None or ctx.guild.id != vhf or not isinstance(ctx.user, Member):
            await ctx.edit_original_response(content="This command can only be used in VHF.")
            return
        member = ctx.user
        if member.id in self.active_sessions:
            await ctx.edit_original_response(content="You already have a verification session open in your DMs.")
            return
        self.active_sessions.add(member.id)
        self._session_tasks[member.id] = asyncio.current_task()
        files: list[File] = []
        view = None
        prompt = None
        handed_off = False
        pending = False
        try:
            verification = Verification()
            await self.reconcile_request(member, verification)
            if verification.has_request_for_member(member):
                await ctx.edit_original_response(content="You already have a verification request pending. Please wait for staff.")
                return
            if verification.is_verified(member):
                await ctx.edit_original_response(content="You are already verified.")
                return
            await self.review_channel()
            with (BASE_DIR / "assets" / "verification_process.json").open(encoding="utf-8") as file:
                instructions = load(file)
            intro = await member.send(embed=Embed.from_dict(instructions["embeds"][0]))
            view = YesNoButtons(author=member, timeout=self.STEP_TIMEOUT)
            prompt = await member.send(
                embed=Embed(description="Have you read the steps and met the requirements? Choose No if you need more time. These buttons expire after 10 minutes."),
                view=view,
            )
            await ctx.edit_original_response(content=f"Continue verification in your DMs: {intro.jump_url}")
            handed_off = True
            # The interaction token may expire during collection. All remaining
            # progress and outcomes are ordinary DM message updates.
            await view.wait()
            await prompt.edit(view=None)
            if view.value is not True:
                await prompt.edit(embed=Embed(description="Verification was cancelled or timed out. Please try again."))
                return
            try:
                for index, step in enumerate(instructions["steps"], start=1):
                    files.append(await self.collect_image(member, prompt, step, index))
            except asyncio.TimeoutError:
                await prompt.edit(embed=Embed(description="Timed out waiting for an image. Please restart verification.", color=Color.red()))
                return
            added = await self.submit_request(member, files)
            pending = True
            text = (
                "Your verification request was sent to authorized staff. "
                "You can now delete your original DM uploads. Staff delete the review copies after an outcome."
                if added else "You already have a verification request pending. Please wait for staff."
            )
            await prompt.edit(embed=Embed(description=text, color=Color.green()))
        except (HTTPException, DatabaseError, VerificationRoleError, OSError, ValueError) as error:
            # HTTP error text from attachment downloads can contain signed image
            # URLs. Never put exception text or traceback into session logs.
            logger.warning("Verification session failed for member %s (%s)", member.id, type(error).__name__)
            text = (
                "Your verification request is pending with staff. Its final DM update could not be shown."
                if pending
                else str(error) if isinstance(error, VerificationRoleError)
                else "Please temporarily open your DMs to start verification."
                if isinstance(error, Forbidden) and not handed_off
                else "Verification could not be completed. Please try again later or contact staff."
            )
            try:
                if handed_off:
                    await member.send(embed=Embed(description=text, color=Color.red()))
                else:
                    await ctx.edit_original_response(content=text)
            except HTTPException:
                logger.warning("Could not deliver verification failure for %s", member.id)
        finally:
            if view is not None:
                view.stop()
            for file in files:
                file.close()
                file.fp.close()
            self.active_sessions.discard(member.id)
            self._session_tasks.pop(member.id, None)


async def setup(bot: Bot):
    await bot.add_cog(VerificationCog(bot), guild=Object(vhf))
