"""Podcastfeed -> Mass."""

import asyncio
import logging
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from io import BytesIO
from math import isfinite
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin
from xml.etree.ElementTree import ParseError as XMLParseError

import podcastparser
from aiohttp import hdrs
from aiohttp.client import ClientError, ClientResponseError, ClientTimeout
from defusedxml.ElementTree import fromstring as parse_xml
from music_assistant_models.enums import (
    ContentType,
    EventType,
    ExternalID,
    ImageType,
    LinkType,
    MediaType,
    PodcastLiveStatus,
)
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    ProviderUnavailableError,
)
from music_assistant_models.media_items import (
    AudioFormat,
    ItemMapping,
    MediaItemChapter,
    MediaItemImage,
    MediaItemLink,
    MediaItemTranscriptCue,
    Podcast,
    PodcastEpisode,
    PodcastLocation,
    PodcastRemoteFeed,
    PodcastSoundbite,
    PodcastValueInfo,
    PodcastValueRecipient,
    ProviderMapping,
    UniqueList,
)
from yarl import URL

from music_assistant.constants import DEFAULT_AUDIOBOOK_PODCAST_GENRE
from music_assistant.helpers.transcripts import (
    cues_to_text,
    document_to_text,
    parse_transcript_cues,
)

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

    import aiohttp

    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(__name__)

# best-effort enrichment must never stall episode resolution, so cap the chapter fetch
_CHAPTERS_FETCH_TIMEOUT = ClientTimeout(total=10)
_TRANSCRIPT_FETCH_TIMEOUT = ClientTimeout(total=15)
# a publisher's transcript link is untrusted and may point at the audio itself, so the
# document is read up to a cap that still leaves ample room for the longest real transcript
_MAX_TRANSCRIPT_BYTES = 5 * 1024 * 1024
_TRANSCRIPT_READ_CHUNK = 64 * 1024

# some podcast hosts and CDNs reject anything that does not look like a browser, so these
# fetches override the Music Assistant user agent that the session sends by default
# https://github.com/music-assistant/support/issues/3596
_BROWSER_UA_HEADERS = {"User-Agent": "Mozilla/5.0"}
# HTTP statuses that mean a feed no longer exists, as opposed to a host that is down
_FEED_GONE_STATUSES = frozenset({404, 410})

# transcript formats carrying timings, most preferred first. Anything else is still
# usable, but only as untimed text.
_TIMED_TRANSCRIPT_TYPES = (
    "text/vtt",
    "application/x-subrip",
    "application/srt",
    "text/srt",
    "application/json",
)

# the current Podcasting 2.0 namespace address and the older ones that feeds still declare
_PODCAST_NAMESPACES = (
    "https://podcastindex.org/namespace/1.0",
    "https://github.com/Podcastindex-org/podcast-namespace/blob/main/docs/1.0.md",
    "https://github.com/podcastindex-org/podcast-namespace/blob/main/docs/1.0.md",
)
_TRANSCRIPT_TAGS = frozenset(f"{{{namespace}}}transcript" for namespace in _PODCAST_NAMESPACES)
_CHAPTERS_TAGS = frozenset(f"{{{namespace}}}chapters" for namespace in _PODCAST_NAMESPACES)
_FUNDING_TAGS = frozenset(f"{{{namespace}}}funding" for namespace in _PODCAST_NAMESPACES)
_GUID_TAGS = frozenset(f"{{{namespace}}}guid" for namespace in _PODCAST_NAMESPACES)
_LOCATION_TAGS = frozenset(f"{{{namespace}}}location" for namespace in _PODCAST_NAMESPACES)
_SOUNDBITE_TAGS = frozenset(f"{{{namespace}}}soundbite" for namespace in _PODCAST_NAMESPACES)
_LICENSE_TAGS = frozenset(f"{{{namespace}}}license" for namespace in _PODCAST_NAMESPACES)
_PUBLISHER_TAGS = frozenset(f"{{{namespace}}}publisher" for namespace in _PODCAST_NAMESPACES)
_PODROLL_TAGS = frozenset(f"{{{namespace}}}podroll" for namespace in _PODCAST_NAMESPACES)
_REMOTE_ITEM_TAGS = frozenset(f"{{{namespace}}}remoteItem" for namespace in _PODCAST_NAMESPACES)
_VALUE_TAGS = frozenset(f"{{{namespace}}}value" for namespace in _PODCAST_NAMESPACES)
_VALUE_RECIPIENT_TAGS = frozenset(
    f"{{{namespace}}}valueRecipient" for namespace in _PODCAST_NAMESPACES
)
_LIVE_ITEM_TAGS = frozenset(f"{{{namespace}}}liveItem" for namespace in _PODCAST_NAMESPACES)
_CONTENT_LINK_TAGS = frozenset(f"{{{namespace}}}contentLink" for namespace in _PODCAST_NAMESPACES)

# defaults for the parsed-feed cache shared by the podcast providers
CACHE_CATEGORY_PODCAST_FEED = 0
PODCAST_FEED_CACHE_EXPIRATION = 24 * 3600

# a published transcript does not change, so it is cached far longer than the feed to keep
# repeat views of an episode off the publisher's server
CACHE_CATEGORY_PODCAST_TRANSCRIPT = 1
PODCAST_TRANSCRIPT_CACHE_EXPIRATION = 3600 * 24 * 180


def may_receive_feed_login(url: str | URL, feed_url: str) -> bool:
    """
    Return whether a host that asks for a podcast's login may receive it.

    Only the feed's own site and hosts reached over https may.

    :param url: The address that asks for the login.
    :param feed_url: The podcast's feed url, as entered by the user.
    """
    url = URL(url)
    return url.scheme == "https" or url.origin() == URL(feed_url).origin()


async def get_podcastparser_dict(
    *,
    session: aiohttp.ClientSession,
    feed_url: str,
    max_episodes: int = 0,
    authorization: str | None = None,
) -> dict[str, Any]:
    """
    Get feed parsed by podcastparser by providing the url.

    max_episodes = 0 does not limit the returned episodes.

    :param authorization: Authorization header value for a feed that needs a login.
    :raises LoginFailed: The feed rejected the given login.
    :raises MediaNotFoundError: The feed is gone or returns invalid RSS data.
    :raises ProviderUnavailableError: The feed could not be retrieved right now.
    """
    feed_data: bytes | None = None
    feed_gone = False
    last_error: ClientError | TimeoutError | None = None
    # reports on discord show that some feeds need the opposite, so also try without any UA
    for headers in [_BROWSER_UA_HEADERS, {}]:
        # raises ClientError on status failure
        # ClientError is the base class of all possible Error, i.e. not authorized,
        # url doesn't exist etc. The body is read inside the context manager, so a
        # connection is never left open when a feed fails midway. TimeoutError (raised on
        # total-timeout) is not a ClientError, so it is caught explicitly.
        try:
            if authorization is None:
                async with session.get(
                    feed_url, headers=headers, raise_for_status=True
                ) as response:
                    feed_data = await response.read()
            else:
                feed_data = await _read_feed_with_login(session, feed_url, headers, authorization)
        except (ClientError, TimeoutError) as err:
            last_error = err
            if isinstance(err, ClientResponseError) and err.status in _FEED_GONE_STATUSES:
                feed_gone = True
            continue
        break
    if feed_data is None:
        # only the host saying the feed is gone counts as not found, so an outage or a
        # refused user agent does not mark the podcast unavailable
        if feed_gone:
            raise MediaNotFoundError(f"The feed at {feed_url} no longer exists.")
        raise ProviderUnavailableError(
            f"Did not get acceptable response while trying to access {feed_url}."
        ) from last_error
    try:
        # a feed with thousands of episodes takes seconds to parse
        return await asyncio.to_thread(_parse_feed, feed_url, feed_data, max_episodes)
    except podcastparser.FeedParseError:
        raise MediaNotFoundError(f"The url at {feed_url} returns invalid RSS data.")


async def get_cached_podcast(
    *,
    mass: MusicAssistant,
    provider_instance_id: str,
    feed_url: str,
    max_episodes: int = 0,
    cache_category: int = CACHE_CATEGORY_PODCAST_FEED,
    cache_expiration: int = PODCAST_FEED_CACHE_EXPIRATION,
    authorization: str | None = None,
) -> dict[str, Any]:
    """
    Return a podcast's parsed feed, retrieving and caching it when not cached yet.

    :param mass: The MusicAssistant instance holding the cache.
    :param provider_instance_id: Provider instance the cache entry belongs to.
    :param feed_url: The podcast's feed url, also used as the cache key.
    :param max_episodes: Maximum number of episodes to parse, 0 for unlimited.
    :param cache_category: Cache category to store the parsed feed under.
    :param cache_expiration: Time in seconds the cached feed stays valid.
    :param authorization: Authorization header value for a feed that needs a login.
    :raises LoginFailed: The feed rejected the given login.
    :raises MediaNotFoundError: The feed is gone or returns invalid RSS data.
    :raises ProviderUnavailableError: The feed could not be retrieved right now.
    """
    parsed_feed = await mass.cache.get(
        key=feed_url,
        provider=provider_instance_id,
        category=cache_category,
        default=None,
    )
    if parsed_feed is None:
        return await refresh_cached_podcast(
            mass=mass,
            provider_instance_id=provider_instance_id,
            feed_url=feed_url,
            max_episodes=max_episodes,
            cache_category=cache_category,
            cache_expiration=cache_expiration,
            authorization=authorization,
        )
    # this is a dictionary from podcastparser
    return parsed_feed  # type: ignore[no-any-return]


async def refresh_cached_podcast(
    *,
    mass: MusicAssistant,
    provider_instance_id: str,
    feed_url: str,
    max_episodes: int = 0,
    cache_category: int = CACHE_CATEGORY_PODCAST_FEED,
    cache_expiration: int = PODCAST_FEED_CACHE_EXPIRATION,
    authorization: str | None = None,
) -> dict[str, Any]:
    """
    Retrieve a podcast's feed and store it in the cache, replacing any cached copy.

    Use this on the library sync path: the sync must always refresh the cached feed,
    regardless of whether a (still valid) cache entry exists.

    :param mass: The MusicAssistant instance holding the cache.
    :param provider_instance_id: Provider instance the cache entry belongs to.
    :param feed_url: The podcast's feed url, also used as the cache key.
    :param max_episodes: Maximum number of episodes to parse, 0 for unlimited.
    :param cache_category: Cache category to store the parsed feed under.
    :param cache_expiration: Time in seconds the cached feed stays valid.
    :param authorization: Authorization header value for a feed that needs a login.
    :raises LoginFailed: The feed rejected the given login.
    :raises MediaNotFoundError: The feed is gone or returns invalid RSS data.
    :raises ProviderUnavailableError: The feed could not be retrieved right now.
    """
    parsed_feed = await get_podcastparser_dict(
        session=mass.http_session,
        feed_url=feed_url,
        max_episodes=max_episodes,
        authorization=authorization,
    )
    await mass.cache.set(
        key=feed_url,
        provider=provider_instance_id,
        category=cache_category,
        data=parsed_feed,
        expiration=cache_expiration,
    )
    return parsed_feed


def parse_podcast(
    *,
    feed_url: str,
    parsed_feed: dict[str, Any],
    instance_id: str,
    domain: str,
    mass_item_id: str | None = None,
) -> Podcast:
    """
    Podcast -> Mass Podcast.

    The item_id is the feed url by default, or the optional mass_item_id instead.
    """
    publisher = parsed_feed.get("author") or parsed_feed.get("itunes_author", "NO_AUTHOR")
    item_id = feed_url if mass_item_id is None else mass_item_id
    mass_podcast = Podcast(
        item_id=item_id,
        name=parsed_feed.get("title", "NO_TITLE"),
        publisher=publisher,
        provider=instance_id,
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain=domain,
                provider_instance=instance_id,
            )
        },
    )
    genres: list[str] = []
    if _genres := parsed_feed.get("itunes_categories"):
        for _sub_genre in _genres:
            if isinstance(_sub_genre, list):
                genres.extend(x for x in _sub_genre if isinstance(x, str))
            elif isinstance(_sub_genre, str):
                genres.append(_sub_genre)

    mass_podcast.metadata.genres = set(genres) or {DEFAULT_AUDIOBOOK_PODCAST_GENRE}
    mass_podcast.metadata.description = parsed_feed.get("description", "")
    mass_podcast.metadata.explicit = parsed_feed.get("explicit", False)
    # the show's webpage (the channel <link>) plus Podcasting 2.0 podcast:funding entries
    links: set[MediaItemLink] = set()
    if link := parsed_feed.get("link"):
        links.add(MediaItemLink(type=LinkType.WEBSITE, url=link))
    for funding_entry in parsed_feed.get("funding", []):
        links.add(
            MediaItemLink(
                type=LinkType.FUNDING,
                url=funding_entry["url"],
                name=funding_entry.get("label"),
            )
        )
    if links:
        mass_podcast.metadata.links = links
    # Podcasting 2.0 podcast:guid is a UUIDv5 that stays stable across feed URLs
    if podcast_guid := parsed_feed.get("podcast_guid"):
        mass_podcast.add_external_id(ExternalID.PODCAST_GUID, podcast_guid)
    if location := parsed_feed.get("location"):
        mass_podcast.metadata.location = PodcastLocation(**location)
    if license_info := parsed_feed.get("license"):
        mass_podcast.metadata.license = license_info["identifier"]
        mass_podcast.metadata.license_url = license_info.get("url")
    if publisher_feed := parsed_feed.get("publisher_feed"):
        mass_podcast.metadata.publisher_feed = PodcastRemoteFeed(**publisher_feed)
    if podroll := parsed_feed.get("podroll"):
        mass_podcast.metadata.podroll = [PodcastRemoteFeed(**entry) for entry in podroll]
    if value_info := parsed_feed.get("value"):
        mass_podcast.metadata.value = _hydrate_value(value_info)
    language = parsed_feed.get("language")
    if language is not None:
        mass_podcast.metadata.languages = UniqueList([language])
    episodes = parsed_feed.get("episodes", [])
    mass_podcast.total_episodes = len(episodes)
    podcast_cover = parsed_feed.get("cover_url")
    if podcast_cover is not None:
        mass_podcast.metadata.images = UniqueList(
            [
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=podcast_cover,
                    provider=instance_id,
                    remotely_accessible=True,
                )
            ]
        )
    return mass_podcast


def get_stream_url_from_episode(*, episode: dict[str, Any]) -> str | None:
    """
    Give the url of the episode's playable enclosure, or None if the episode has none.

    Prefers the first audio or video enclosure, falling back to any non-image one.

    :param episode: A single episode dict as returned by podcastparser.
    """
    fallback: str | None = None
    for enclosure in episode.get("enclosures", []):
        url = enclosure.get("url")
        if not url:
            continue
        mime_type = str(enclosure.get("mime_type") or "")
        if mime_type.startswith(("audio/", "video/")):
            return str(url)
        # feeds do declare bogus mime types (e.g. type="file") for real audio, so anything
        # that is not an image stays a candidate in case no audio enclosure is declared
        if fallback is None and not mime_type.startswith("image/"):
            fallback = str(url)
    return fallback


def get_stream_url_and_guid_from_episode(*, episode: dict[str, Any]) -> tuple[str, str | None]:
    """Give episode's stream url and guid, if it exists."""
    stream_url = get_stream_url_from_episode(episode=episode)
    if stream_url is None:
        raise ValueError("Episode has no playable enclosure")
    guid = episode.get("guid")
    if guid is not None:
        # The media's item_id is {prov_podcast_id} {guid_or_stream_url}
        # see parse_podcast_episode.
        # However, the guid must not contain a space, otherwise it is invalid.
        # We cannot check, if it is a proper guid (uuid.UUID4(...)), as some podcast feeds
        # do not follow the standard.
        guid = None if len(guid.split(" ")) > 1 else guid
    return stream_url, guid


def find_episode_stream_url(*, parsed_feed: dict[str, Any], guid_or_stream_url: str) -> str | None:
    """
    Return the stream url of the episode identified by the item_id's episode part.

    :param parsed_feed: The podcastparser dict of the feed holding the episode.
    :param guid_or_stream_url: Episode part of the item_id, see parse_podcast_episode.
    """
    for episode in parsed_feed.get("episodes", []):
        try:
            stream_url, guid = get_stream_url_and_guid_from_episode(episode=episode)
        except ValueError:
            # episode without a playable enclosure carries no stream; skip it instead of
            # aborting the lookup for the (potentially later) requested episode
            continue
        # only a guid rejected as unusable (None) falls back to the stream url, so an
        # empty guid resolves the same way it was turned into an item_id
        if guid_or_stream_url == (stream_url if guid is None else guid):
            return stream_url
    return None


def find_episode_transcripts(
    *, parsed_feed: dict[str, Any], guid_or_stream_url: str
) -> list[dict[str, Any]] | None:
    """
    Return the transcript entries for an episode in a parsed feed, or None.

    :param parsed_feed: The parsed podcast feed.
    :param guid_or_stream_url: Episode part of the item_id, see parse_podcast_episode.
    """
    for episode in parsed_feed.get("episodes", []):
        try:
            stream_url, guid = get_stream_url_and_guid_from_episode(episode=episode)
        except ValueError:
            continue
        if guid_or_stream_url == (stream_url if guid is None else guid):
            return episode.get("transcripts") or None
    return None


def rank_episodes_by_date(dates: list[Any]) -> list[int]:
    """
    Return the position of every episode, in the order the provider lists them.

    Positions run oldest to newest, so the newest episode has the highest one. Episodes
    without a date rank as the oldest, and when none of them has one the provider is
    assumed to list its episodes newest-first.

    :param dates: The publication dates in listing order, None where an episode has none.
        Any comparable type will do as long as the provider reports them all the same way.
    """
    total = len(dates)
    dated = [idx for idx, date in enumerate(dates) if date is not None]
    if not dated:
        return [total - idx for idx in range(total)]
    undated = [idx for idx, date in enumerate(dates) if date is None]
    positions = [0] * total
    for position, idx in enumerate(undated + sorted(dated, key=lambda idx: dates[idx]), 1):
        positions[idx] = position
    return positions


def get_episode_positions(episodes: list[dict[str, Any]]) -> list[int]:
    """
    Return the position of every episode, in the order the feed lists them.

    Positions run oldest to newest, so the newest episode has the highest one.

    :param episodes: The episodes of a single feed, as parsed by podcastparser.
    """
    # a feed that numbers only part of its episodes, or restarts its numbering every
    # season, mixes incompatible scales, so its numbers are only used when unique
    numbered = all(isinstance(ep.get("number"), int) and ep["number"] > 0 for ep in episodes)
    if numbered and len({ep.get("season") or 0 for ep in episodes}) == 1:
        return [ep["number"] for ep in episodes]
    # podcastparser lists serial feeds oldest-first and all others newest-first,
    # so rank on the publication date instead of the feed order
    return rank_episodes_by_date([ep.get("published") or None for ep in episodes])


def get_publisher_number(value: Any) -> int | None:
    """
    Return a publisher's episode or season number, or None if it is not a positive integer.

    :param value: The raw episode or season number from the source data.
    """
    return value if isinstance(value, int) and value > 0 else None


def parse_podcast_episode(
    *,
    episode: dict[str, Any],
    prov_podcast_id: str,
    position: int,
    podcast_cover: str | None = None,
    podcast_name: str | None = None,
    instance_id: str,
    domain: str,
    mass_item_id: str | None = None,
) -> PodcastEpisode | None:
    """
    Podcast Episode -> Mass Podcast Episode.

    The item_id is {prov_podcast_id} {guid_or_stream_url} by default, or the optional mass_item_id
    instead. The podcast_cover is used, if the episode should not have its own cover. The
    podcast_name names the parent podcast reference (falls back to the episode title if unset).

    The function returns None, if the episode enclosure is missing, i.e. there is no stream
    information present.

    :param position: The episode's listing position, oldest to newest.
    """
    episode_duration = episode.get("total_time", 0.0)
    episode_title = episode.get("title", "NO_EPISODE_TITLE")
    episode_cover = episode.get("episode_art_url", podcast_cover)

    # this is unix epoch in s, and 0 if unknown
    episode_published: int | None = episode.get("published")
    if episode_published == 0:
        episode_published = None

    try:
        stream_url, guid = get_stream_url_and_guid_from_episode(episode=episode)
    except ValueError:
        # we are missing the episode enclosure or stream information
        return None
    # We treat a guid as invalid if contains a space.
    guid_or_stream_url = guid if guid is not None and len(guid.split(" ")) == 1 else stream_url

    # Default episode id. A guid is preferred as identification.
    episode_id = f"{prov_podcast_id} {guid_or_stream_url}" if mass_item_id is None else mass_item_id
    mass_episode = PodcastEpisode(
        item_id=episode_id,
        provider=instance_id,
        name=episode_title,
        duration=int(episode_duration),
        position=position,
        episode_number=get_publisher_number(episode.get("number")),
        season=get_publisher_number(episode.get("season")),
        podcast=ItemMapping(
            item_id=prov_podcast_id,
            provider=instance_id,
            name=podcast_name or episode_title,
            media_type=MediaType.PODCAST,
        ),
        provider_mappings={
            ProviderMapping(
                item_id=episode_id,
                provider_domain=domain,
                provider_instance=instance_id,
                audio_format=AudioFormat(
                    content_type=ContentType.try_parse(stream_url),
                ),
                url=stream_url,
            )
        },
    )
    if episode_published is not None:
        mass_episode.metadata.release_date = datetime.fromtimestamp(episode_published, tz=UTC)

    # prefer the full show notes: feeds often cut the plain-text summary short
    if description := episode.get("description_html") or episode.get("description"):
        mass_episode.metadata.description = description

    # explicit flag (itunes:explicit); only set when the feed actually declared it
    explicit = episode.get("explicit")
    if explicit is not None:
        mass_episode.metadata.explicit = bool(explicit)

    # episode webpage (the item <link>)
    if link := episode.get("link"):
        mass_episode.metadata.links = {MediaItemLink(type=LinkType.WEBSITE, url=link)}

    # hosts/guests (podcast:person), mapped to performer names
    if performers := parse_podcast_persons(episode.get("persons")):
        mass_episode.metadata.performers = set(performers)

    apply_episode_podcasting_2_0_tags(episode, mass_episode)

    # inline chapters (Podlove Simple Chapters, parsed by podcastparser)
    if chapters := episode.get("chapters"):
        _chapters: list[MediaItemChapter] = []
        for chapter in chapters:
            if not isinstance(chapter, dict):
                continue
            title = chapter.get("title")
            start = chapter.get("start")
            # start may legitimately be 0 (opening chapter), so test against None
            if title and start is not None:
                _chapters.append(
                    MediaItemChapter(position=len(_chapters) + 1, name=title, start=start)
                )
        if _chapters:
            mass_episode.metadata.chapters = _chapters

    mass_episode.metadata.has_transcript = bool(episode.get("transcripts"))

    # cover image
    if episode_cover is not None:
        mass_episode.metadata.images = UniqueList(
            [
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=episode_cover,
                    provider=instance_id,
                    remotely_accessible=True,
                )
            ]
        )

    return mass_episode


def detect_live_status_transitions(
    previous_episodes: Iterable[PodcastEpisode],
    current_episodes: Iterable[PodcastEpisode],
) -> Iterator[tuple[EventType, PodcastEpisode]]:
    """
    Yield lifecycle events for every <podcast:liveItem> that changed between two refreshes.

    Providers that cache parsed feeds call this with the previous and the newly-parsed
    PodcastEpisode lists; the returned tuples are ``(EventType, episode)`` pairs ready to
    hand to ``mass.signal_event`` (object_id = episode.uri, data = episode).

    Three transitions fire:
    * ``PODCAST_LIVE_SCHEDULED`` — a liveItem that is pending now and was not pending in
      the previous feed (new announcement, or an organizer that reset a live/ended stream
      back to pending).
    * ``PODCAST_LIVE_STARTED`` — an item that was pending (or unknown) and is now live.
    * ``PODCAST_LIVE_ENDED`` — an item that was pending or live and is now ended.
    An item that has stayed in the same status yields nothing. An item missing a stable
    identity (both guid and uri empty) is ignored: without it we cannot tell whether it is
    the same stream across refreshes.
    """
    previous_by_id = {_live_identity(ep): ep for ep in previous_episodes if _live_identity(ep)}
    for episode in current_episodes:
        if episode.live_status is None:
            continue
        identity = _live_identity(episode)
        if not identity:
            continue
        before = previous_by_id.get(identity)
        before_status = before.live_status if before is not None else None
        if episode.live_status is before_status:
            continue
        if episode.live_status is PodcastLiveStatus.LIVE:
            yield EventType.PODCAST_LIVE_STARTED, episode
            continue
        if episode.live_status is PodcastLiveStatus.ENDED:
            yield EventType.PODCAST_LIVE_ENDED, episode
            continue
        if episode.live_status is PodcastLiveStatus.PENDING:
            # Covers a new announcement (before is None) as well as a LIVE / ENDED stream
            # that was reset back to pending; same-status case was filtered above.
            yield EventType.PODCAST_LIVE_SCHEDULED, episode


def next_live_refresh(
    episodes: Iterable[PodcastEpisode], *, now: datetime, lead: timedelta = timedelta(minutes=2)
) -> datetime | None:
    """
    Return the nearest moment this feed is worth polling again for a live-status change.

    An adaptive refresh scheduler can call this after each feed parse to decide when to
    wake up next. Returns None when there is no reason to poll on a live-specific schedule
    (the usual feed poll interval still applies). The lead gives the scheduler a small
    head-start so the poll resolves before the start_time passes.

    The chosen time is the earliest of:
    * ``start_time - lead`` for every pending episode whose start is still in the future;
    * ``start_time`` for every pending episode whose start has already passed (publishers
      sometimes forget to flip the status on the hour, so a quick re-poll catches that);
    * ``end_time`` for every live episode that advertised an end.
    """
    candidates: list[datetime] = []
    for episode in episodes:
        if episode.live_status is PodcastLiveStatus.PENDING and (start := episode.live_start_time):
            candidates.append(max(start - lead, now) if start > now else start)
        elif episode.live_status is PodcastLiveStatus.LIVE and (end := episode.live_end_time):
            if end > now:
                candidates.append(end)
    return min(candidates) if candidates else None


def _live_identity(episode: PodcastEpisode) -> str:
    """
    Return the stable identifier for a liveItem across refreshes.

    The uri is preferred because a provider that hands back ItemMapping references needs
    the same key the UI uses; item_id is the fallback for episodes before the uri has
    been populated. Returns an empty string when neither is set.
    """
    if episode.uri:
        return episode.uri
    return episode.item_id or ""


def parse_podcast_persons(persons: Any) -> list[str]:
    """
    Extract performer names from a Podcasting 2.0 ``podcast:person`` collection.

    Accepts the persons list as produced by podcastparser (feeds) or by the Podcast
    Index API. Returns the display names de-duplicated (case-insensitive) in feed
    order; any non-list input yields no names, so callers can pass a raw
    ``.get("persons")`` without guarding.

    :param persons: The raw persons collection, or any value (non-lists yield []).
    """
    names: list[str] = []
    seen: set[str] = set()
    if not isinstance(persons, list):
        return names
    for person in persons:
        name = person.get("name") if isinstance(person, dict) else person
        if not isinstance(name, str) or not (name := name.strip()):
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        names.append(name)
    return names


def _coerce_seconds(value: Any) -> float | None:
    """Coerce a chapter time value to float seconds, or None if not parseable."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except TypeError, ValueError:
        return None
    return seconds if isfinite(seconds) else None


def parse_chapters_from_json(data: dict[str, Any]) -> list[MediaItemChapter]:
    """
    Parse a Podcasting 2.0 ``podcast:chapters`` JSON document into chapters.

    Spec: https://github.com/Podcastindex-org/podcast-namespace/blob/main/docs/1.0.md#chapters
    Entries without a usable ``startTime``/``title`` are skipped, as are entries
    explicitly hidden from the table of contents (``toc: false``).
    """
    chapters: list[MediaItemChapter] = []
    raw_chapters = data.get("chapters")
    if not isinstance(raw_chapters, list):
        return chapters
    for raw_chapter in raw_chapters:
        if not isinstance(raw_chapter, dict):
            continue
        if raw_chapter.get("toc") is False:
            continue
        title = raw_chapter.get("title")
        start = _coerce_seconds(raw_chapter.get("startTime"))
        if not isinstance(title, str) or not title or start is None:
            continue
        chapters.append(
            MediaItemChapter(
                position=len(chapters) + 1,
                name=title,
                start=start,
                end=_coerce_seconds(raw_chapter.get("endTime")),
            )
        )
    return chapters


async def enrich_episode_chapters(
    *,
    session: aiohttp.ClientSession,
    chapters_json_url: str | None,
    mass_episode: PodcastEpisode,
) -> None:
    """
    Attach ``podcast:chapters`` (external JSON) to an episode lacking inline chapters.

    Transport-agnostic: the caller supplies the chapters JSON URL directly (e.g.
    podcastparser's ``chapters_json_url`` or the Podcast Index API ``chaptersUrl``),
    so any podcast provider can reuse it. Chapter data is supplementary: any
    fetch/parse failure is logged and ignored so it can never break episode
    resolution or playback. Intended for the single-episode path only, to avoid a
    network request per episode when listing a whole podcast.

    :param session: The aiohttp session used for the best-effort fetch.
    :param chapters_json_url: The Podcasting 2.0 chapters JSON URL, or None to skip.
    :param mass_episode: The episode to enrich; untouched if it already has chapters.
    """
    if mass_episode.metadata.chapters:
        return
    url = chapters_json_url
    if not url:
        return
    # chapter data is supplementary, so unlike get_podcastparser_dict this is a single
    # attempt with no UA-less retry.
    # TimeoutError (raised on total-timeout) is not a ClientError, so catch it explicitly
    # to keep this enrichment best-effort. The parse stays inside the try so a malformed
    # document can never break episode resolution either.
    try:
        async with session.get(
            url,
            headers=_BROWSER_UA_HEADERS,
            raise_for_status=True,
            timeout=_CHAPTERS_FETCH_TIMEOUT,
        ) as response:
            data = await response.json(content_type=None)
        if isinstance(data, dict) and (chapters := parse_chapters_from_json(data)):
            mass_episode.metadata.chapters = chapters
    except (ClientError, TimeoutError, ValueError, TypeError) as err:
        LOGGER.warning("Failed to fetch podcast chapters from %s: %s", url, err)


async def get_episode_transcript(
    *,
    mass: MusicAssistant,
    provider_instance_id: str,
    transcripts: list[dict[str, Any]] | None,
) -> tuple[str | None, list[MediaItemTranscriptCue] | None]:
    """
    Return an episode's transcript as (readable text, timed cues).

    Never raises: a transcript is supplementary, so a failure yields (None, None). The
    document is fetched once and cached, so repeat views cost nothing.

    :param mass: The MusicAssistant instance holding the cache.
    :param provider_instance_id: Provider instance the cache entry belongs to.
    :param transcripts: The available transcripts as dicts with a url and optional type,
        or None. The one carrying timings is preferred.
    """
    if not (url := _select_transcript_url(transcripts)):
        return None, None
    raw = await mass.cache.get(
        key=url,
        provider=provider_instance_id,
        category=CACHE_CATEGORY_PODCAST_TRANSCRIPT,
        default=None,
    )
    if raw is None:
        if (raw := await _fetch_transcript(session=mass.http_session, url=url)) is None:
            return None, None
        await mass.cache.set(
            key=url,
            provider=provider_instance_id,
            category=CACHE_CATEGORY_PODCAST_TRANSCRIPT,
            data=raw,
            expiration=PODCAST_TRANSCRIPT_CACHE_EXPIRATION,
        )
    if cues := parse_transcript_cues(raw):
        return cues_to_text(cues), cues
    return document_to_text(raw) or None, None


def _select_transcript_url(transcripts: list[dict[str, Any]] | None) -> str | None:
    """Return the url of the most useful transcript, preferring the formats with timings."""

    def preference(transcript: dict[str, Any]) -> int:
        media_type = str(transcript.get("type") or "").lower().split(";", 1)[0].strip()
        if media_type in _TIMED_TRANSCRIPT_TYPES:
            return _TIMED_TRANSCRIPT_TYPES.index(media_type)
        return len(_TIMED_TRANSCRIPT_TYPES)

    if not (candidates := [entry for entry in transcripts or [] if entry.get("url")]):
        return None
    return str(min(candidates, key=preference)["url"])


async def _fetch_transcript(*, session: aiohttp.ClientSession, url: str) -> str | None:
    """Fetch a transcript document, returning None when it cannot be retrieved."""
    # TimeoutError (raised on total-timeout) is not a ClientError, so catch it explicitly.
    try:
        async with session.get(
            url,
            headers=_BROWSER_UA_HEADERS,
            raise_for_status=True,
            timeout=_TRANSCRIPT_FETCH_TIMEOUT,
        ) as response:
            if (response.content_length or 0) > _MAX_TRANSCRIPT_BYTES:
                LOGGER.warning("Skipping podcast transcript from %s: it is too large", url)
                return None
            # a single read may return less than asked before the end of the body, so read
            # to the end in chunks and stop as soon as the cap is passed
            raw = bytearray()
            while chunk := await response.content.read(_TRANSCRIPT_READ_CHUNK):
                raw.extend(chunk)
                if len(raw) > _MAX_TRANSCRIPT_BYTES:
                    LOGGER.warning("Skipping podcast transcript from %s: it is too large", url)
                    return None
            # hosts commonly serve these without a charset (or as octet-stream), so decode
            # explicitly rather than letting aiohttp guess at the encoding
            return raw.decode("utf-8", errors="replace")
    except (ClientError, TimeoutError) as err:
        LOGGER.warning("Failed to fetch podcast transcript from %s: %s", url, err)
        return None


def _parse_feed(feed_url: str, feed_data: bytes, max_episodes: int) -> dict[str, Any]:
    """
    Parse a raw feed with podcastparser, with the transcripts and chapters it does not capture.

    :param feed_url: The url the feed was retrieved from.
    :param feed_data: The raw feed.
    :param max_episodes: Maximum number of episodes to parse, 0 for unlimited.
    :raises podcastparser.FeedParseError: The feed is not valid RSS.
    """
    parsed: dict[str, Any] = podcastparser.parse(
        feed_url, BytesIO(feed_data), max_episodes=max_episodes
    )
    _inject_podcast_namespace_tags(feed_url, feed_data, parsed)
    return parsed


def _inject_podcast_namespace_tags(feed_url: str, feed_data: bytes, parsed: dict[str, Any]) -> None:
    """
    Add podcast-namespace tags from the raw feed to the parsed feed.

    Picks up Podcasting 2.0 tags that podcastparser does not read on the current namespace
    address: channel-level show identity and funding links, per-episode transcripts and
    chapters URLs, and <podcast:liveItem> blocks which podcastparser skips entirely.
    """
    try:
        root = parse_xml(feed_data)
    except XMLParseError, ValueError:
        return

    channel = root.find("channel")
    if channel is None:
        return

    _extract_channel_namespace_tags(feed_url, channel, parsed)
    _extract_episode_namespace_tags(feed_url, channel, parsed)
    _extract_live_items(feed_url, channel, parsed)


def _extract_channel_namespace_tags(
    feed_url: str, channel: Element, parsed: dict[str, Any]
) -> None:
    """Pull channel-level podcast-namespace tags into the parsed feed."""
    funding: list[dict[str, str]] = []
    for child in channel:
        if child.tag in _GUID_TAGS:
            if guid_text := (child.text or "").strip():
                parsed["podcast_guid"] = guid_text
            continue
        if child.tag in _LOCATION_TAGS:
            if location := _location_from_element(child):
                parsed["location"] = location
            continue
        if child.tag in _LICENSE_TAGS:
            if license_info := _license_from_element(child):
                parsed["license"] = license_info
            continue
        if child.tag in _PUBLISHER_TAGS:
            if publisher_feed := _publisher_feed_from_element(child):
                parsed["publisher_feed"] = publisher_feed
            continue
        if child.tag in _PODROLL_TAGS:
            if podroll := _podroll_from_element(child):
                parsed["podroll"] = podroll
            continue
        if child.tag in _VALUE_TAGS:
            if value_info := _value_from_element(child):
                parsed["value"] = value_info
            continue
        if child.tag not in _FUNDING_TAGS:
            continue
        url = (child.get("url") or "").strip()
        if not url:
            continue
        funding_entry: dict[str, str] = {"url": urljoin(feed_url, url)}
        if label := (child.text or "").strip():
            funding_entry["label"] = label
        funding.append(funding_entry)
    if funding:
        parsed["funding"] = funding


def _publisher_feed_from_element(element: Element) -> dict[str, str] | None:
    """
    Return the <podcast:publisher> payload, resolved from its inner <podcast:remoteItem>.

    The spec wraps the actual reference in a child remoteItem (so future revisions can add
    siblings); the feedGuid attribute on that remoteItem is required and is what makes a
    stable match across clients.
    """
    for child in element:
        if child.tag not in _REMOTE_ITEM_TAGS:
            continue
        if remote := _remote_feed_from_element(child):
            return remote
    return None


def _remote_feed_from_element(element: Element) -> dict[str, str] | None:
    """Return the <podcast:remoteItem> payload as a dict, or None if it has no feedGuid."""
    feed_guid = (element.get("feedGuid") or "").strip()
    if not feed_guid:
        return None
    payload: dict[str, str] = {"feed_guid": feed_guid}
    if feed_url := (element.get("feedUrl") or "").strip():
        payload["feed_url"] = feed_url
    if medium := (element.get("medium") or "").strip():
        payload["medium"] = medium
    return payload


def _podroll_from_element(element: Element) -> list[dict[str, str]]:
    """
    Return the <podcast:podroll> payload as a list of remoteItem dicts (in feed order).

    An element with no usable children returns an empty list; the caller skips storage when
    empty. Order is preserved because many publishers put their primary recommendation first.
    """
    feeds: list[dict[str, str]] = []
    for child in element:
        if child.tag not in _REMOTE_ITEM_TAGS:
            continue
        if remote := _remote_feed_from_element(child):
            feeds.append(remote)
    return feeds


def apply_episode_podcasting_2_0_tags(
    episode: dict[str, Any], mass_episode: PodcastEpisode
) -> None:
    """
    Hydrate the Podcasting 2.0 tags we parsed off the raw feed onto mass_episode.

    Keeps parse_podcast_episode within its complexity budget as new P2.0 tags are added.
    Each tag is item-level; an item-level license or value overrides the show-level default
    for this episode.
    """
    if episode_location := episode.get("location"):
        mass_episode.metadata.location = PodcastLocation(**episode_location)
    if episode_soundbites := episode.get("soundbites"):
        mass_episode.metadata.soundbites = sorted(
            (PodcastSoundbite(**entry) for entry in episode_soundbites),
            key=lambda s: s.start_time,
        )
    if episode_license := episode.get("license"):
        mass_episode.metadata.license = episode_license["identifier"]
        mass_episode.metadata.license_url = episode_license.get("url")
    if episode_value := episode.get("value"):
        mass_episode.metadata.value = _hydrate_value(episode_value)
    if live_status := episode.get("live_status"):
        mass_episode.live_status = PodcastLiveStatus(live_status)
    # live_* times round-trip through the podcastparser-dict cache as ISO strings; keep the
    # coercion here so a fresh parse (datetime) and a cache hit (str) both produce a
    # datetime on mass_episode, which mashumaro's to_dict needs when it isoformats the value.
    if (live_start_time := episode.get("live_start_time")) is not None:
        mass_episode.live_start_time = _coerce_to_datetime(live_start_time)
    if (live_end_time := episode.get("live_end_time")) is not None:
        mass_episode.live_end_time = _coerce_to_datetime(live_end_time)
    # <podcast:contentLink> alternate streams land on metadata.links so clients can offer a
    # "watch on YouTube" button during the stream
    if content_links := episode.get("content_links"):
        live_links = {
            MediaItemLink(type=LinkType.LIVE_STREAM, url=entry["url"], name=entry.get("label"))
            for entry in content_links
        }
        if existing := mass_episode.metadata.links:
            mass_episode.metadata.links = existing | live_links
        else:
            mass_episode.metadata.links = live_links


def _extract_live_items(feed_url: str, channel: Element, parsed: dict[str, Any]) -> None:
    """
    Parse channel-level <podcast:liveItem> blocks and prepend them to parsed['episodes'].

    liveItem mirrors a regular <item> but is namespaced so podcastparser skips it. We give
    the same shape podcastparser produces (title / guid / enclosures / description / cover
    image / published) plus live_* fields and any <podcast:contentLink> alternate streams.
    liveItems are prepended because publishers typically want listeners to see upcoming and
    in-progress shows above historical episodes.
    """
    live_episodes: list[dict[str, Any]] = []
    for element in channel:
        if element.tag not in _LIVE_ITEM_TAGS:
            continue
        if live_episode := _live_item_to_episode(feed_url, element):
            live_episodes.append(live_episode)
    if live_episodes:
        existing = parsed.get("episodes") or []
        parsed["episodes"] = [*live_episodes, *existing]


def _live_item_to_episode(feed_url: str, element: Element) -> dict[str, Any] | None:
    """
    Convert one <podcast:liveItem> to an episode-shaped dict, or None if unusable.

    The spec requires status plus start. A liveItem without either carries no information
    the UI can act on, so it is dropped. The inner enclosures mirror RSS <enclosure> so
    the same stream-url picker that handles recorded episodes can play a live stream.

    Nested Podcasting 2.0 tags (location, license, value, and so on) on a liveItem land
    on the resulting episode the same way they land on a regular item, so a live show can
    carry geographic context or a per-stream value split just like a recorded one.
    """
    status = (element.get("status") or "").strip().lower()
    start_raw = (element.get("start") or "").strip()
    if not status or not start_raw:
        return None
    start_dt = _parse_iso_datetime(start_raw)
    if start_dt is None:
        return None
    end_dt = _parse_iso_datetime((element.get("end") or "").strip())

    episode: dict[str, Any] = {
        "live_status": status,
        "live_start_time": start_dt,
        "enclosures": [],
    }
    if end_dt is not None:
        episode["live_end_time"] = end_dt
    # inner elements reuse the same bare-tag names as a regular RSS <item>
    content_links: list[dict[str, str]] = []
    for child in element:
        tag = child.tag
        if tag == "title":
            if title := (child.text or "").strip():
                episode["title"] = title
        elif tag == "description":
            if description := (child.text or "").strip():
                episode["description"] = description
        elif tag == "guid":
            if guid := (child.text or "").strip():
                episode["guid"] = (
                    urljoin(feed_url, guid)
                    if child.get("isPermaLink", "true").lower() == "true"
                    else guid
                )
        elif tag == "link":
            if link := (child.text or "").strip():
                episode["link"] = urljoin(feed_url, link)
        elif tag == "enclosure":
            if url := (child.get("url") or "").strip():
                enclosure: dict[str, Any] = {"url": urljoin(feed_url, url)}
                if mime_type := (child.get("type") or "").strip():
                    enclosure["mime_type"] = mime_type
                episode["enclosures"].append(enclosure)
        elif tag in _CONTENT_LINK_TAGS:
            if content_link := _content_link_from_element(child):
                content_links.append(content_link)
    # a liveItem must point at playable media; without any enclosure or contentLink it
    # cannot stream, so drop it
    if not episode["enclosures"] and not content_links:
        return None
    if content_links:
        episode["content_links"] = content_links
    # pull nested P2.0 tags (location, license, value, soundbites, transcripts, chapters)
    # off the liveItem exactly as the regular item path does
    nested = _extract_item_namespace_tags(feed_url, element)
    for key in ("transcripts", "location", "soundbites", "license", "value"):
        if nested[key]:
            episode[key] = nested[key]
    if nested["chapters_url"]:
        episode["chapters_json_url"] = nested["chapters_url"]
    return episode


def _content_link_from_element(element: Element) -> dict[str, str] | None:
    """Return the <podcast:contentLink> payload (url plus optional label), or None."""
    url = (element.get("href") or "").strip()
    if not url:
        return None
    payload: dict[str, str] = {"url": url}
    if label := (element.text or "").strip():
        payload["label"] = label
    return payload


def _parse_iso_datetime(value: str) -> datetime | None:
    """
    Parse an ISO-8601 datetime string the way the podcast:liveItem spec publishes it.

    Accepts a trailing Z (UTC shorthand) by substituting +00:00; otherwise defers to the
    stdlib. Returns None on anything unparsable so one bad timestamp does not drop the rest
    of the feed.
    """
    if not value:
        return None
    normalized = value.replace("Z", "+00:00") if value.endswith("Z") else value
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def _coerce_to_datetime(value: Any) -> datetime | None:
    """Return a datetime for value (datetime, or ISO string from the feed cache), or None."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return _parse_iso_datetime(value)
    return None


def _hydrate_value(payload: dict[str, Any]) -> PodcastValueInfo:
    """Turn a parsed value dict into a PodcastValueInfo (recipients included)."""
    return PodcastValueInfo(
        type=payload["type"],
        method=payload["method"],
        suggested=payload.get("suggested"),
        recipients=[PodcastValueRecipient(**recipient) for recipient in payload["recipients"]],
    )


def _value_from_element(element: Element) -> dict[str, Any] | None:
    """
    Return the <podcast:value> payload as a dict, or None if it has no valid recipients.

    The spec requires type and method on the outer element and at least one valueRecipient
    with name, type, address, and split. A value declaration with no valid recipients cannot
    actually pay anyone, so it is dropped.
    """
    value_type = (element.get("type") or "").strip()
    method = (element.get("method") or "").strip()
    if not value_type or not method:
        return None
    recipients: list[dict[str, Any]] = []
    for child in element:
        if child.tag not in _VALUE_RECIPIENT_TAGS:
            continue
        if recipient := _value_recipient_from_element(child):
            recipients.append(recipient)
    if not recipients:
        return None
    payload: dict[str, Any] = {
        "type": value_type,
        "method": method,
        "recipients": recipients,
    }
    if suggested := (element.get("suggested") or "").strip():
        payload["suggested"] = suggested
    return payload


def _value_recipient_from_element(element: Element) -> dict[str, Any] | None:
    """
    Return the <podcast:valueRecipient> payload as a dict, or None if unusable.

    The spec requires name, type, address, and split. split is a numeric string the feed
    publisher chose (integers that sum to 100 is the convention, but the spec allows any
    real number); a non-numeric or negative split cannot be used as a weight, so the
    recipient is dropped. custom_key/custom_value are a payment-method-specific pair.
    """
    name = (element.get("name") or "").strip()
    recipient_type = (element.get("type") or "").strip()
    address = (element.get("address") or "").strip()
    raw_split = (element.get("split") or "").strip()
    if not (name and recipient_type and address and raw_split):
        return None
    try:
        split = float(raw_split)
    except ValueError:
        return None
    if split < 0:
        return None
    payload: dict[str, Any] = {
        "name": name,
        "type": recipient_type,
        "address": address,
        "split": split,
    }
    if (element.get("fee") or "").strip().lower() == "true":
        payload["fee"] = True
    if custom_key := (element.get("customKey") or "").strip():
        payload["custom_key"] = custom_key
    if custom_value := (element.get("customValue") or "").strip():
        payload["custom_value"] = custom_value
    return payload


def _license_from_element(element: Element) -> dict[str, str] | None:
    """
    Return the <podcast:license> payload (identifier plus optional url), or None.

    The spec requires a non-empty inner text (an SPDX id or a publisher-defined name). The
    url attribute is optional and points at the full license text.
    """
    identifier = (element.text or "").strip()
    if not identifier:
        return None
    payload: dict[str, str] = {"identifier": identifier}
    if url := (element.get("url") or "").strip():
        payload["url"] = url
    return payload


def _location_from_element(element: Element) -> dict[str, str] | None:
    """
    Return the <podcast:location> payload (name, geo, osm) as a dict, or None.

    The spec requires non-empty inner text (the display name); the geo and osm attributes
    are optional structured hints for geocoding. An element with only whitespace text
    carries nothing useful, so it is dropped.
    """
    name = (element.text or "").strip()
    if not name:
        return None
    payload: dict[str, str] = {"name": name}
    if geo := (element.get("geo") or "").strip():
        payload["geo"] = geo
    if osm := (element.get("osm") or "").strip():
        payload["osm"] = osm
    return payload


def _extract_episode_namespace_tags(
    feed_url: str, channel: Element, parsed: dict[str, Any]
) -> None:
    """Pull per-episode podcast-namespace tags from the raw feed and attach them to episodes."""
    # podcastparser reorders and filters the items, so they are matched on its guid
    tags_by_guid: dict[str, dict[str, Any]] = {}
    for item in channel.iter("item"):
        tags = _extract_item_namespace_tags(feed_url, item)
        if not any(tags.values()) or not (guid := _podcastparser_guid(feed_url, item)):
            continue
        tags_by_guid[guid] = tags

    for episode in parsed.get("episodes", []):
        episode_tags = tags_by_guid.get(episode.get("guid", ""))
        if not episode_tags:
            continue
        if episode_tags["transcripts"]:
            episode["transcripts"] = episode_tags["transcripts"]
        # chapters_json_url from an Atom-style extension still wins over the raw-feed path
        if episode_tags["chapters_url"] and not episode.get("chapters_json_url"):
            episode["chapters_json_url"] = episode_tags["chapters_url"]
        if episode_tags["location"]:
            episode["location"] = episode_tags["location"]
        if episode_tags["soundbites"]:
            episode["soundbites"] = episode_tags["soundbites"]
        if episode_tags["license"]:
            episode["license"] = episode_tags["license"]
        if episode_tags["value"]:
            episode["value"] = episode_tags["value"]


def _extract_item_namespace_tags(feed_url: str, item: Element) -> dict[str, Any]:
    """
    Pull every podcast-namespace tag we care about out of a single <item>.

    Returns a dict keyed by the field names the attach loop uses. Each value is None/empty
    when the item did not declare that tag. The caller decides what to do with the bundle
    and whether to pair it with the podcastparser guid.
    """
    transcripts: list[dict[str, str]] = []
    chapters_url: str | None = None
    location: dict[str, str] | None = None
    soundbites: list[dict[str, Any]] = []
    license_info: dict[str, str] | None = None
    item_value: dict[str, Any] | None = None
    for child in item:
        if child.tag in _LOCATION_TAGS:
            if loc := _location_from_element(child):
                location = loc
            continue
        if child.tag in _SOUNDBITE_TAGS:
            if soundbite := _soundbite_from_element(child):
                soundbites.append(soundbite)
            continue
        if child.tag in _LICENSE_TAGS:
            if lic := _license_from_element(child):
                license_info = lic
            continue
        if child.tag in _VALUE_TAGS:
            if value_info := _value_from_element(child):
                item_value = value_info
            continue
        url = child.get("url")
        if not url:
            continue
        if child.tag in _CHAPTERS_TAGS:
            chapters_url = urljoin(feed_url, url)
            continue
        if child.tag not in _TRANSCRIPT_TAGS:
            continue
        entry: dict[str, str] = {"url": url}
        if mime_type := child.get("type"):
            entry["type"] = mime_type
        if language := child.get("language"):
            entry["language"] = language
        transcripts.append(entry)
    return {
        "transcripts": transcripts,
        "chapters_url": chapters_url,
        "location": location,
        "soundbites": soundbites,
        "license": license_info,
        "value": item_value,
    }


def _soundbite_from_element(element: Element) -> dict[str, Any] | None:
    """
    Return the <podcast:soundbite> payload as a dict, or None.

    The spec requires both startTime and duration as seconds; a tag missing or malforming
    either is skipped (it cannot address a usable slice of audio). The inner text is an
    optional display title.
    """
    try:
        start_time = float(element.get("startTime") or "")
        duration = float(element.get("duration") or "")
    except ValueError:
        return None
    if duration <= 0 or start_time < 0:
        return None
    payload: dict[str, Any] = {"start_time": start_time, "duration": duration}
    if title := (element.text or "").strip():
        payload["title"] = title
    return payload


def _podcastparser_guid(feed_url: str, item: Element) -> str | None:
    """Return the guid podcastparser gives an RSS item, or None."""
    guid_tag = item.find("guid")
    if guid_tag is not None and (guid := (guid_tag.text or "").strip()):
        if guid_tag.get("isPermaLink", "true").lower() == "true":
            return urljoin(feed_url, guid)
        return guid
    if link := (item.findtext("link") or "").strip():
        return urljoin(feed_url, link)
    enclosure = item.find("enclosure")
    if enclosure is not None and (url := enclosure.get("url")):
        return str(podcastparser.parse_url(urljoin(feed_url, url.lstrip())))
    return None


async def _read_feed_with_login(
    session: aiohttp.ClientSession, feed_url: str, headers: dict[str, str], authorization: str
) -> bytes:
    """Return the body of a feed behind a login, raising LoginFailed when the login is rejected."""
    request_url = URL(feed_url, encoded="%" in feed_url)
    request_headers = {**headers, hdrs.AUTHORIZATION: authorization}
    try:
        async with session.get(
            request_url, headers=request_headers, raise_for_status=True
        ) as response:
            return await response.read()
    except ClientResponseError as err:
        if err.status != 401:
            raise
        moved_url = err.request_info.real_url
        challenge = err.headers.get(hdrs.WWW_AUTHENTICATE, "") if err.headers else ""
        if moved_url.origin() == request_url.origin() or not challenge.lower().startswith("basic"):
            raise LoginFailed("The podcast feed rejected the username or password.") from err
        if not may_receive_feed_login(moved_url, feed_url):
            raise LoginFailed(
                "The podcast feed moved to a host that asks for the login without https.",
                translation_key="login_needs_https",
            ) from err
    # aiohttp drops the login when a redirect leaves the feed's origin, so the address the
    # feed moved to is asked once more with the login
    try:
        async with session.get(
            moved_url, headers=request_headers, raise_for_status=True
        ) as response:
            return await response.read()
    except ClientResponseError as err:
        if err.status == 401:
            raise LoginFailed("The podcast feed rejected the username or password.") from err
        raise
