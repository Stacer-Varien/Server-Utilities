# Server Utilities

Server Utilities is a custom Discord bot for Orleans and Varien's Homework
Folder. It provides message moderation, reaction roles, a starboard, bot status
commands, and a staff-reviewed verification workflow. VHF is an NSFW server;
the bot permits adult media and respects channel access and age restrictions.

## Setup

1. Install Python 3.11 or newer.
2. Create and activate a virtual environment.
3. Install dependencies:

   ```powershell
   python -m pip install -r requirements.txt
   ```

4. Copy `.env.example` to `.env` and set `DISCORD_TOKEN`.
5. Enable the **Server Members Intent** and **Message Content Intent** for the bot
   in the Discord Developer Portal.
6. Run the bot:

   ```powershell
   python server_utilities.py
   ```

The SQLite database and its required tables are created automatically on first
run. Optionally set `SERVER_UTILITIES_DB_PATH` in `.env` to choose its location.
Relative paths are resolved from this repository, `~` is expanded, and missing
parent directories are created. The owner-only `senddb` command sends a
consistent SQLite backup by DM.

## Permissions and configuration

Server, role, and channel IDs remain configured in the Python modules. Shared
media categories, excluded channels, publishing channels, and the custom heart
emoji are configured in `assets/media.py`. Review the configured IDs before
running the bot on a different server.

Grant the bot View Channels, Read Message History, Send Messages, Embed Links,
Attach Files, and Add Reactions in the channels it uses. The custom heart may
also require Use External Emojis. Moderation and publishing other members'
announcements need Manage Messages. Verification and reaction roles need Manage
Roles, with the bot's highest role above every role it must assign or remove.
The verification review and log channels must be private to authorized staff.
The review channel must explicitly deny View Channel to `@everyone`. Explicit
access grants are limited to the configured reviewer roles, administrators, and
the bot itself (including its own managed role). Other staff roles must be added
to the configured reviewer role IDs before collecting images.

Invite moderation operates in Orleans and VHF, including edited messages.
Advertising-channel exceptions do not override blacklisted-server checks.
Automatic media reactions and announcement publishing run only on new messages.

The VHF starboard uses the existing media categories and exclusions. Its
threshold is **three total heart reactions**, including the bot's automatic
reaction. It excludes bots, its own posts, private threads, and verification
channels. Public threads use their parent's access settings. Source and
destination must have matching explicit View Channel and Read Message History
overrides, including member-specific overrides; otherwise the post is skipped
with a diagnostic. This deliberately also skips equivalent audiences configured
through different overrides. NSFW sources require an age-restricted starboard
channel.

New starboard posts containing video attachments use an inline media gallery,
including any supported images in the same post. The gallery preserves media
order, spoiler concealment, attribution, the timestamp, and the Jump to message
button. Videos are identified by a video MIME type or an `.mp4`, `.webm`, or
`.mov` filename. The bot references the original attachment URLs without
downloading or re-uploading files. Playback depends on Discord's supported
codecs and the viewer's client; the jump button remains available if a video
cannot play. Deleting the original media can also make its preview unavailable.

Image-only posts retain their existing embed layout, where spoiler attachments
are linked without inline previews. If Discord rejects a video gallery payload,
the bot tries the embed/link layout once. Existing starboard entries are not
rewritten by this update.

## YouTube webhook notifications

Adapted from the [webhook-method branch](https://github.com/Stacer-Varien/NextCord-Youtube-Notification-Bot/tree/webhook-method)
of Stacer-Varien's notifier, originally based on work by AdvicSaha443.
Use a Discord webhook created in the intended destination channel. Put these
settings in the private `.env` file and restart Server Utilities.

```dotenv
YOUTUBE_CHANNEL_ID=UCxxxxxxxxxxxxxxxxxxxxxx
YOUTUBE_WEBHOOK_URL=https://discord.com/api/webhooks/REPLACE_ID/REPLACE_TOKEN
# Optional display name and Discord role to notify
YOUTUBE_CHANNEL_NAME=My channel
YOUTUBE_ROLE_ID=123456789012345678
```

Use the 24-character YouTube channel ID beginning with `UC`. Leave the name
unset to use the feed title. Omit the role ID for silent mentions. Only the
specified role can be pinged and Discord must allow that role to be mentioned.
Keep webhook URLs out of Git. To add another subscription, repeat the settings
with a matching suffix, such as `YOUTUBE_CHANNEL_ID_ORLEANS` and
`YOUTUBE_WEBHOOK_URL_ORLEANS`. Remove the corresponding channel ID and restart
to disable a subscription. No channels are enabled by default.

The bot checks public YouTube feeds when ready and every five minutes after
that. No YouTube API key or separate bot is needed. The first successful check
for each channel and webhook records the latest upload silently. Later checks
announce newer entries in order, including Shorts or streams if they appear
in the feed. Catch-up after downtime is limited to entries still in the feed.
SQLite stores the channel ID, webhook ID and last confirmed upload details.
Failed sends retry on the next check. If Discord delivered a message but the
confirmation was lost, a retry may duplicate it.

## Verification

ID verification remains optional trusted status and does not automatically
grant NSFW access. A member can have one active DM session or one pending
request. Each confirmation or upload step has a ten-minute timeout; invalid
attachments can be retried within that step's remaining time. Interrupted DM
sessions can be restarted after a bot restart; submitted requests remain in
SQLite for staff review.

Uploads must be PNG, JPEG, GIF, or WebP, with a recognized image header, and no
larger than 10 MiB or the server's upload limit, whichever is smaller.

Images are transferred in memory to attachments on the private staff-review
message so staff do not depend on expiring links in embed text. The bot does
not save image files locally. Review messages are deleted after an outcome;
staff receive a warning if cleanup fails. Members can delete their own DM
uploads once submission is confirmed. Logs contain action identifiers and outcomes,
not submitted images or their URLs.

Forced verification retains its existing exclusions for verified members and
members with pending requests. It adds the untrusted role before removing
editable roles; managed roles are excluded. Errors and partial changes are
reported to the moderator. The 48-hour notice remains a manual staff decision,
with no automatic ban.

## Checks

The offline checks do not connect to Discord or require a token:

```powershell
python -m unittest discover -v
python -m compileall -q server_utilities.py config.py requirements.py shared VHF assets tests
```

Tests use disposable SQLite databases and mocked Discord calls. They do not
start the bot, sync commands to Discord, or read the production database. CI
runs these checks on Python 3.11 and 3.14. Runtime dependencies are pinned to the
versions used by the offline checks.

## License

This project is licensed under the MIT License with the Commons Clause License
Condition. See [LICENSE](LICENSE) and [COMMON CLAUSE](COMMON%20CLAUSE).
