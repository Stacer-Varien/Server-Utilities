"""Shared VHF media settings and conservative channel eligibility checks."""

from discord import ForumChannel, TextChannel, Thread

HEART_EMOJI_NAME = "mhxaLove"
HEART_EMOJI_ID = 1174261737697050625
ROLE_CHANNEL_ID = 1115725010649235608
STARBOARD_CHANNEL_ID = 1173932523764600882
VERIFICATION_CHANNEL_IDS = frozenset(
    {991655158930997358, 1059903781552267294, 1055487338500857946}
)
MEDIA_CATEGORY_IDS = frozenset(
    {
        1054090810800472154,
        985976523607650415,
        1194627560294842399,
        1194629375207952505,
        1165684137735241840,
        1194632735453630565,
    }
)
MEDIA_EXCLUDED_CHANNEL_IDS = frozenset(
    {
        1194722939342426306,
        1194723009563476089,
        1181566295540518992,
        ROLE_CHANNEL_ID,
        STARBOARD_CHANNEL_ID,
        *VERIFICATION_CHANNEL_IDS,
    }
)
PUBLISH_CHANNEL_IDS = frozenset(
    {
        1115726593457926294,
        1003589695910973480,
        1110173625778196581,
        1054091901852209252,
        1054091728816181328,
        1054091953433747539,
        1082393894190321835,
        1179067756918882386,
    }
)


def media_parent(channel):
    """Return an eligible media channel, resolving public threads to parents."""
    source = channel
    if isinstance(channel, Thread):
        if channel.is_private():
            return None
        source = channel.parent
    elif not isinstance(channel, TextChannel):
        return None

    if not isinstance(source, (TextChannel, ForumChannel)):
        return None
    if channel.id in MEDIA_EXCLUDED_CHANNEL_IDS:
        return None
    if source.id in MEDIA_EXCLUDED_CHANNEL_IDS:
        return None
    if source.category_id not in MEDIA_CATEGORY_IDS:
        return None
    return source


def audience_signature(channel):
    """Normalize explicit visibility/history overwrites, including members.

    Equal signatures within one guild imply the same reading audience. Requiring
    equality deliberately rejects differently configured channels even when their
    current members happen to have equivalent access.
    """
    signature = {}
    for target, overwrite in channel.overwrites.items():
        reading = (overwrite.view_channel, overwrite.read_message_history)
        if reading != (None, None):
            signature[target.id] = reading
    return signature
