from typing import Optional
from sqlite3 import Error as DatabaseError

from discord import (
    HTTPException,
    Member,
    Message,
)
from discord.ext.commands import Bot
from assets.moderation import AutoMod
from config import db


class VerificationRoleError(RuntimeError):
    """An actionable failure before or during a verification role change."""


class Verification:
    VERIFY_ROLE_ID = 974760640742825984
    MEMBER_ROLE_ID = 974760599487647815
    UNTRUSTED_ROLE_ID = 974760534102650950

    async def add_request(self, member: Member, message: Message) -> bool:
        try:
            cursor = db.execute(
                "INSERT OR IGNORE INTO verificationLog (user, message_id) VALUES (?, ?)",
                (member.id, message.id),
            )
            db.commit()
        except DatabaseError:
            db.rollback()
            raise
        return cursor.rowcount == 1

    def get_request_member(self, message: Message) -> Optional[Member]:
        if message.guild is None:
            return None
        user_id = self.get_request_user_id(message)
        return message.guild.get_member(user_id) if user_id else None

    def get_request_user_id(self, message: Message) -> Optional[int]:
        data = db.execute(
            "SELECT user FROM verificationLog WHERE message_id = ?", (message.id,)
        ).fetchone()
        return data[0] if data else None

    def check_user(self, message: Message) -> Optional[Member]:
        return self.get_request_member(message)

    def has_request_for_message(self, message: Message) -> bool:
        data = db.execute(
            "SELECT 1 FROM verificationLog WHERE message_id = ?", (message.id,)
        ).fetchone()
        return data is not None

    def has_request_for_member(self, member: Member) -> bool:
        return self.get_request_message_id(member) is not None

    def get_request_message_id(self, member: Member) -> Optional[int]:
        data = db.execute(
            "SELECT message_id FROM verificationLog WHERE user = ?", (member.id,)
        ).fetchone()
        return data[0] if data else None

    def is_verified(self, member: Member) -> bool:
        verify_role = member.guild.get_role(self.VERIFY_ROLE_ID)
        return bool(verify_role and verify_role in member.roles)

    def check(self, message: Message) -> bool:
        return self.has_request_for_message(message)

    def preflight_roles(self, member: Member, roles):
        bot_member = member.guild.me
        if bot_member is None or not bot_member.guild_permissions.manage_roles:
            raise VerificationRoleError("The bot needs the Manage Roles permission.")
        for role in roles:
            if role is None:
                raise VerificationRoleError("A configured verification role is missing.")
            if role.is_default() or role.managed or role >= bot_member.top_role:
                raise VerificationRoleError(
                    f"The bot cannot manage the configured role {role.name}. "
                    "Check its role hierarchy and whether the role is managed."
                )

    async def approve(self, message: Message, member: Optional[Member] = None):
        member = member or self.get_request_member(message)
        if not member:
            raise VerificationRoleError("The member is no longer in the server.")

        verify_role = member.guild.get_role(self.VERIFY_ROLE_ID)
        member_role = member.guild.get_role(self.MEMBER_ROLE_ID)
        untrusted = member.guild.get_role(self.UNTRUSTED_ROLE_ID)

        roles = [verify_role, member_role]
        if untrusted and untrusted in member.roles:
            roles.append(untrusted)
        self.preflight_roles(member, roles)

        try:
            await member.add_roles(
                verify_role, member_role, reason="Successfully verified"
            )
            if untrusted and untrusted in member.roles:
                await member.remove_roles(
                    untrusted, reason="Successful forced verification"
                )
        except HTTPException as error:
            raise VerificationRoleError(
                "The role update failed. Some roles may have changed; "
                "the verification request is still pending. Check the member's roles and retry."
            ) from error

        self.remove_request(message)

    async def deny(self, message: Message):
        self.remove_request(message)

    def remove_request(self, message: Message):
        self.remove_request_id(message.id)

    def remove_request_id(self, message_id: int):
        try:
            db.execute(
                "DELETE FROM verificationLog WHERE message_id = ?",
                (message_id,),
            )
            db.commit()
        except DatabaseError:
            db.rollback()
            raise

    async def force(self, member: Member) -> bool:
        untrusted = member.guild.get_role(self.UNTRUSTED_ROLE_ID)
        if not untrusted:
            return False

        self.preflight_roles(member, [untrusted])
        bot_member = member.guild.me
        if member.id == member.guild.owner_id or member.top_role >= bot_member.top_role:
            raise VerificationRoleError(
                "The bot cannot safely force verification for the server owner or "
                "a member whose highest role is at or above its own."
            )
        removable_roles = [
            role
            for role in member.roles
            if not role.is_default()
            and not role.managed
            and role.id != untrusted.id
            and bot_member is not None
            and role < bot_member.top_role
        ]
        try:
            await member.add_roles(untrusted, reason="Force verification")
        except HTTPException as error:
            raise VerificationRoleError(
                "The untrusted role could not be added. No other roles were removed."
            ) from error
        if removable_roles:
            try:
                await member.remove_roles(
                    *removable_roles, reason="Removed due to forced verification"
                )
            except HTTPException as error:
                raise VerificationRoleError(
                    "The untrusted role was added, but some other roles could not be "
                    "removed. Restriction may be incomplete; check this member's roles."
                ) from error
        return True


class Blacklist:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    def get_blacklisted_servers(self):
        data = db.execute("SELECT server_id FROM blacklistedServersData").fetchall()
        return [record[0] for record in data]

    async def add(self, server_id: str, reason: str):
        db.execute(
            "INSERT OR IGNORE INTO blacklistedServersData (server_id, reason) VALUES (?, ?)",
            (server_id, reason),
        )
        db.commit()

    async def remove(self, server_id: str):
        db.execute(
            "DELETE FROM blacklistedServersData WHERE server_id = ?", (server_id,)
        )
        db.commit()
