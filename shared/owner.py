from os import execv
from contextlib import closing
from pathlib import Path
from sqlite3 import connect, Error as SQLiteError
from sys import executable, argv
from tempfile import TemporaryDirectory
from typing import Literal, Optional
import asyncio
import logging

from discord import Embed, File, Activity, Object, ActivityType, HTTPException
from discord.ext.commands import (
    Cog,
    Bot,
    group,
    is_owner,
    guild_only,
    Context,
    Greedy,
    command,
)

from config import DATABASE_PATH, db

logger = logging.getLogger(__name__)


def restart_bot():
    execv(executable, [executable] + argv)


class OwnerCog(Cog):
    def __init__(self, bot: Bot):
        self.bot = bot

    @group(aliases=["act", "pressence"], invoke_without_command=True)
    @is_owner()
    async def activity(self, ctx: Context):
        embed = Embed(
            title="This is a group command. However, the available commands for this is:",
            description="`activity play ACTIVITY`\n`activity listen ACTIVITY`\n`activity clear`",
        )
        await ctx.send(embed=embed)

    async def set_activity(
        self, ctx: Context, activity_type: ActivityType, activity: str
    ):
        await self.bot.change_presence(
            activity=Activity(type=activity_type, name=activity)
        )
        await ctx.send(f"I am now {activity_type.name.lower()} `{activity}`")

    @activity.command(aliases=["playing"])
    @is_owner()
    async def play(self, ctx: Context, *, activity: str):
        await self.set_activity(ctx, ActivityType.playing, activity)

    @activity.command(aliases=["listening"])
    @is_owner()
    async def listen(self, ctx: Context, *, activity: str):
        await self.set_activity(ctx, ActivityType.listening, activity)

    @activity.command(aliases=["remove", "clean", "stop"])
    @is_owner()
    async def clear(self, ctx: Context):
        await self.bot.change_presence(activity=None)
        await ctx.send("I have cleared my activity")

    @command(name="restart", aliases=["update", "refresh"])
    @is_owner()
    async def restart(self, ctx: Context):
        await ctx.send("Restarting")
        await asyncio.sleep(1)
        restart_bot()

    @command()
    @guild_only()
    @is_owner()
    async def sync(
        self,
        ctx: Context,
        guilds: Greedy[Object],
        spec: Optional[Literal["~", "*", "^"]] = None,
    ) -> None:
        if not guilds:
            if spec == "~":
                synced = await self.bot.tree.sync(guild=ctx.guild)
            elif spec == "*":
                self.bot.tree.copy_global_to(guild=ctx.guild)
                synced = await self.bot.tree.sync(guild=ctx.guild)
            elif spec == "^":
                self.bot.tree.clear_commands(guild=ctx.guild)
                await self.bot.tree.sync(guild=ctx.guild)
                synced = []
            else:
                synced = await self.bot.tree.sync()

            await ctx.send(
                f"Synced {len(synced)} commands {'globally' if spec is None else 'to the current guild.'}"
            )
            return

        ret = 0
        for guild in guilds:
            try:
                await self.bot.tree.sync(guild=guild)
            except HTTPException:
                pass
            else:
                ret += 1

        await ctx.send(f"Synced the tree to {ret}/{len(guilds)}.")

    @command(aliases=["db", "database"])
    @is_owner()
    async def senddb(self, ctx: Context):
        try:
            with TemporaryDirectory(prefix="server-utilities-backup-") as directory:
                snapshot_path = Path(directory) / "database.db"
                with closing(connect(snapshot_path)) as snapshot:
                    db.backup(snapshot)

                attachment = File(snapshot_path, filename=DATABASE_PATH.name)
                try:
                    await ctx.author.send(file=attachment)
                finally:
                    attachment.close()
        except HTTPException:
            await ctx.send(
                "Could not send the database backup. Please temporarily enable DMs "
                "from this server and try again.",
                delete_after=10,
            )
        except (OSError, SQLiteError):
            logger.exception("Could not create or clean up the database backup")
            await ctx.send(
                "Could not create the database backup. The error was logged.",
                delete_after=10,
            )


async def setup(bot: Bot):
    await bot.add_cog(OwnerCog(bot))
