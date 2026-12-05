"""Message rules shared by the two configured servers."""

import logging
import re

from discord import HTTPException, Message, NotFound
from discord.ext.commands import Bot

from config import db, orleans, vhf

logger = logging.getLogger(__name__)


class AutoMod:
    # Bound the hostname so lookalikes, email addresses and paths on other
    # websites cannot be mistaken for Discord invitations.
    INVITE_PATTERN = re.compile(
        r"(?<![\w./@-])(?:https?://)?(?:www\.)?"
        r"(?:discord\.gg/|discord(?:app)?\.com/invite/)"
        r"(?P<code>[A-Za-z0-9-]+)(?![\w-])",
        re.IGNORECASE,
    )
    GUILD_IDS = frozenset({orleans, vhf})
    ADVERTISING_CHANNEL_IDS = frozenset(
        {
            925790259160166460,
            1040380792406298645,
            1101129617017950288,
            1003576509858058290,
            1086733654476197978,
        }
    )
    ATTACHMENTS_ONLY_CHANNEL_ID = 1041309643449827360

    def __init__(self, bot: Bot, message: Message):
        self.bot = bot
        self.message = message

    async def process_automod(self) -> bool:
        """Return whether a message was removed (or was already gone)."""
        if (
            self.message.guild is None
            or self.message.guild.id not in self.GUILD_IDS
            or self.message.author.bot
        ):
            return False

        invite_urls = dict.fromkeys(
            f"https://discord.gg/{match.group('code')}"
            for match in self.INVITE_PATTERN.finditer(self.message.content or "")
        )
        if invite_urls:
            # An allowed advertising channel does not override the blacklist.
            if self.get_blacklisted_servers:
                for invite_url in invite_urls:
                    if await self.check_invite(invite_url, check_blacklist=True):
                        return True

            if self.message.channel.id not in self.ADVERTISING_CHANNEL_IDS:
                return await self.handle_advertising()

        if (
            self.message.channel.id == self.ATTACHMENTS_ONLY_CHANNEL_ID
            and not self.message.attachments
        ):
            return await self.delete_message()
        return False

    def log_http_failure(self, action: str, error: HTTPException):
        logger.warning(
            "%s failed guild=%s channel=%s message=%s status=%s code=%s",
            action,
            self.message.guild.id if self.message.guild else None,
            self.message.channel.id,
            self.message.id,
            error.status,
            error.code,
        )

    async def delete_message(self) -> bool:
        try:
            await self.message.delete()
        except NotFound:
            return True
        except HTTPException as error:
            self.log_http_failure("Moderation deletion", error)
            return False
        return True

    async def handle_advertising(self) -> bool:
        return await self.delete_message()

    async def check_invite(self, invite_url: str, check_blacklist=False) -> bool:
        try:
            invite = await self.bot.fetch_invite(invite_url)
        except NotFound:
            # Expired invitations still count as advertising outside the
            # configured advertising channels, but have no resolvable guild.
            return False
        except HTTPException as error:
            self.log_http_failure("Invite lookup", error)
            return False

        if (
            check_blacklist
            and invite.guild
            and invite.guild.id in self.get_blacklisted_servers
        ):
            return await self.handle_blacklisted_server()
        return False

    async def handle_blacklisted_server(self) -> bool:
        return await self.delete_message()

    @property
    def get_blacklisted_servers(self):
        return [
            record[0]
            for record in db.execute(
                "SELECT server_id FROM blacklistedServersData"
            ).fetchall()
        ]
