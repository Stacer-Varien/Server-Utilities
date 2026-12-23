"""YouTube upload notifications adapted from the webhook-method branch."""

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from xml.etree import ElementTree as ET

import aiohttp
import discord
from discord.ext import commands, tasks

from config import db

logger = logging.getLogger(__name__)
FEED_URL = "https://www.youtube.com/feeds/videos.xml"
ATOM = "{http://www.w3.org/2005/Atom}"
YT = "{http://www.youtube.com/xml/schemas/2015}"


@dataclass(frozen=True)
class Subscription:
    channel_id: str
    name: str
    webhook: discord.Webhook
    role_id: int | None


def subscriptions(session):
    seen = set()
    for key in sorted(os.environ):
        match = re.fullmatch(r"YOUTUBE_CHANNEL_ID(_[A-Z0-9_]+)?", key)
        if not match or not os.environ[key].strip():
            continue
        suffix = match[1] or ""
        channel_id = os.environ[key].strip()
        name = os.getenv("YOUTUBE_CHANNEL_NAME" + suffix, "").strip()
        role = os.getenv("YOUTUBE_ROLE_ID" + suffix, "").strip()
        url = os.getenv("YOUTUBE_WEBHOOK_URL" + suffix, "").strip()
        if not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel_id):
            logger.warning("Invalid YouTube channel ID in %s", key)
            continue
        if role and not re.fullmatch(r"[1-9][0-9]{0,19}", role):
            logger.warning("Invalid YOUTUBE_ROLE_ID%s", suffix)
            continue
        try:
            webhook = discord.Webhook.from_url(url, session=session)
        except ValueError:
            logger.warning("Missing or invalid YOUTUBE_WEBHOOK_URL%s", suffix)
            continue
        destination = (channel_id, webhook.id)
        if destination not in seen:
            seen.add(destination)
            yield Subscription(channel_id, name, webhook, int(role) if role else None)


def parse_feed(data, channel_id):
    root = ET.fromstring(data)
    if root.tag != ATOM + "feed" or root.findtext(YT + "channelId") not in (
        channel_id, channel_id[2:]
    ):
        raise ValueError("Unexpected YouTube feed")
    name = root.findtext(ATOM + "title") or channel_id
    entries = []
    for entry in root.findall(ATOM + "entry"):
        video_id = entry.findtext(YT + "videoId", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            raise ValueError("Invalid video ID")
        published = datetime.fromisoformat(entry.findtext(ATOM + "published", ""))
        entries.append((published.timestamp(), video_id))
    return name, sorted(set(entries))


async def fetch_feed(session, channel_id):
    # YouTube's channel feed includes Shorts. UULF is the channel's generated
    # long-form uploads playlist, which excludes Shorts from notifications.
    uploads_playlist = "UULF" + channel_id[2:]
    async with session.get(FEED_URL, params={"playlist_id": uploads_playlist}) as response:
        response.raise_for_status()
        return parse_feed(await response.read(), channel_id)


async def notify(subscription, feed):
    title, videos = feed
    key = (subscription.channel_id, str(subscription.webhook.id))
    row = db.execute(
        "SELECT published, latest_video FROM youtubeNotifications WHERE channel_id=? AND webhook_id=?",
        key,
    ).fetchone()

    def remember(video):
        with db:
            db.execute(
                """INSERT OR REPLACE INTO youtubeNotifications
                   (channel_id, webhook_id, published, latest_video) VALUES (?, ?, ?, ?)""",
                (*key, *video),
            )

    if row is None:
        remember(videos[-1] if videos else (None, None))
        return
    if not videos:
        return
    role = discord.Object(subscription.role_id) if subscription.role_id else None
    mentions = discord.AllowedMentions.none()
    if role:
        mentions.roles = [role]
    prefix = f"<@&{role.id}>\n" if role else ""
    name = discord.utils.escape_markdown((subscription.name or title)[:200])
    for published, video_id in videos:
        if row[0] is not None and (published, video_id) <= row:
            continue
        await subscription.webhook.send(
            f"{prefix}{name} just uploaded a new video!\n"
            f"Check it out: https://www.youtube.com/watch?v={video_id}",
            allowed_mentions=mentions,
            wait=True,
        )
        remember((published, video_id))


class YouTubeNotifications(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.poll.start()

    async def cog_unload(self):
        task = self.poll.get_task()
        self.poll.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)

    @tasks.loop(minutes=5)
    async def poll(self):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            feeds = {}
            for sub in subscriptions(session):
                try:
                    if sub.channel_id not in feeds:
                        feeds[sub.channel_id] = await fetch_feed(session, sub.channel_id)
                    await notify(sub, feeds[sub.channel_id])
                except Exception as error:
                    # Network errors may contain a webhook token in their URL.
                    logger.warning(
                        "YouTube check failed channel=%s error=%s status=%s",
                        sub.channel_id, type(error).__name__, getattr(error, "status", None),
                    )

    @poll.before_loop
    async def before_poll(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(YouTubeNotifications(bot))
