"""Helper functions for Podcast Index provider."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiohttp
from music_assistant_models.enums import ContentType, ExternalID, ImageType, LinkType, MediaType
from music_assistant_models.errors import (
    InvalidDataError,
    LoginFailed,
    ProviderUnavailableError,
)
from music_assistant_models.media_items import (
    AudioFormat,
    ItemMapping,
    MediaItemImage,
    MediaItemLink,
    Podcast,
    PodcastEpisode,
    PodcastLocation,
    PodcastRemoteFeed,
    PodcastValueInfo,
    PodcastValueRecipient,
    ProviderMapping,
    UniqueList,
)

from music_assistant.constants import DEFAULT_AUDIOBOOK_PODCAST_GENRE
from music_assistant.helpers.podcast_parsers import get_publisher_number, parse_podcast_persons

from .constants import (
    API_BASE_URL,
    HTTP_STATUS_ERROR,
    HTTP_STATUS_UNAUTHORIZED,
    MAX_ERROR_DETAIL_LENGTH,
)

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


async def make_api_request(
    mass: MusicAssistant,
    api_key: str,
    api_secret: str,
    endpoint: str,
    params: dict[str, Any] | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """
    Make an authenticated request to the Podcast Index API and return its payload.

    :param mass: The Music Assistant instance whose http session is used.
    :param api_key: The API key issued by Podcast Index.
    :param api_secret: The API secret issued by Podcast Index.
    :param endpoint: The API endpoint to call, without a leading slash.
    :param params: Optional query parameters for the endpoint.
    :param logger: Optional logger, used to record the outcome of the call.
    :raises LoginFailed: The credentials were rejected.
    :raises ProviderUnavailableError: The API could not be reached or refused the call.
    :raises InvalidDataError: The API answered with something unusable.
    """
    auth_date = str(int(time.time()))
    auth_string = api_key + api_secret + auth_date
    auth_hash = hashlib.sha1(auth_string.encode()).hexdigest()

    headers = {
        "X-Auth-Key": api_key,
        "X-Auth-Date": auth_date,
        "Authorization": auth_hash,
    }

    url = f"{API_BASE_URL}/{endpoint}"

    try:
        async with mass.http_session.get(url, headers=headers, params=params or {}) as response:
            if response.status >= HTTP_STATUS_ERROR:
                # the body says why a key was refused, which the bare status never does
                detail = _response_detail(await response.text(), api_key, api_secret)
                if logger:
                    logger.debug("%s failed with HTTP %s%s", endpoint, response.status, detail)
                if response.status == HTTP_STATUS_UNAUTHORIZED:
                    raise LoginFailed(f"Authentication failed (HTTP {response.status}){detail}")
                raise ProviderUnavailableError(
                    f"API request failed (HTTP {response.status}){detail}"
                )

            try:
                data: dict[str, Any] = await response.json()
            except aiohttp.ContentTypeError as err:
                raise InvalidDataError("Invalid JSON response from API") from err

            if str(data.get("status")).lower() != "true":
                description = data.get("description") or "API error"
                if logger:
                    logger.debug("%s was refused by the API: %s", endpoint, description)
                raise InvalidDataError(description)

            if logger:
                # the single item endpoints report no count, so do not invent one for them
                if (count := data.get("count")) is None:
                    logger.debug("%s succeeded", endpoint)
                else:
                    logger.debug("%s returned %s items", endpoint, count)
            return data

    except aiohttp.ClientConnectorError as err:
        raise ProviderUnavailableError(f"Failed to connect to Podcast Index API: {err}") from err
    except aiohttp.ServerTimeoutError as err:
        raise ProviderUnavailableError(f"Podcast Index API timeout: {err}") from err


def parse_podcast_from_feed(
    feed_data: dict[str, Any], instance_id: str, domain: str
) -> Podcast | None:
    """Parse podcast from API feed data."""
    feed_url = feed_data.get("url")
    podcast_id = feed_data.get("id")

    if not feed_url or not podcast_id:
        return None

    podcast = Podcast(
        item_id=str(podcast_id),
        name=feed_data.get("title", "Unknown Podcast"),
        publisher=feed_data.get("author") or feed_data.get("ownerName", "Unknown"),
        provider=instance_id,
        provider_mappings={
            ProviderMapping(
                item_id=str(podcast_id),
                provider_domain=domain,
                provider_instance=instance_id,
                url=feed_url,
            )
        },
    )

    # Add metadata
    podcast.metadata.description = feed_data.get("description", "")
    podcast.metadata.explicit = bool(feed_data.get("explicit", False))

    # Set episode count only if provided
    episode_count = feed_data.get("episodeCount")
    if episode_count is not None:
        podcast.total_episodes = int(episode_count) or 0

    # Add image - prefer 'image' field, fallback to 'artwork'
    image_url = feed_data.get("image") or feed_data.get("artwork")
    if image_url:
        podcast.metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=image_url,
                provider=instance_id,
                remotely_accessible=True,
            )
        )

    # Add categories as genres - categories is a dict {id: name}
    categories = feed_data.get("categories", {})
    if categories and isinstance(categories, dict):
        podcast.metadata.genres = set(categories.values())
    else:
        podcast.metadata.genres = {DEFAULT_AUDIOBOOK_PODCAST_GENRE}

    # Add language
    language = feed_data.get("language", "")
    if language:
        podcast.metadata.languages = UniqueList([language])

    _apply_p2_fields(podcast, feed_data)

    return podcast


def _apply_p2_fields(podcast: Podcast, feed_data: dict[str, Any]) -> None:
    """
    Populate Podcasting 2.0 fields from a Podcast Index feed JSON object.

    Covers podcastGuid, funding, value and location. podroll / publisher / podcast:license
    are not in the feed API response and are enriched by parsing the feed's RSS XML
    separately when a library item is loaded.
    """
    # Route podcast:guid through add_external_id so uniqueness enforcement runs
    if (guid := feed_data.get("podcastGuid")) and isinstance(guid, str):
        podcast.add_external_id(ExternalID.PODCAST_GUID, guid)

    # podcast:funding entries — the API may return either a dict or a list of dicts
    links: set[MediaItemLink] = set(podcast.metadata.links or ())
    raw_funding = feed_data.get("funding")
    if isinstance(raw_funding, dict):
        raw_funding = [raw_funding]
    for entry in raw_funding or ():
        if not isinstance(entry, dict):
            continue
        url = entry.get("url")
        if not url:
            continue
        links.add(
            MediaItemLink(
                type=LinkType.FUNDING,
                url=url,
                name=entry.get("message") or None,
            )
        )
    if links:
        podcast.metadata.links = links

    # Value-for-value split (podcast:value)
    raw_value = feed_data.get("value")
    if isinstance(raw_value, dict):
        model = raw_value.get("model") or {}
        destinations = raw_value.get("destinations") or []
        value_type = model.get("type")
        value_method = model.get("method")
        recipients = []
        for d in destinations:
            if not isinstance(d, dict):
                continue
            name = d.get("name")
            address = d.get("address")
            rtype = d.get("type")
            split = d.get("split")
            if name is None or address is None or rtype is None or split is None:
                continue
            try:
                split_f = float(split)
            except TypeError, ValueError:
                continue
            recipients.append(
                PodcastValueRecipient(
                    name=str(name),
                    type=str(rtype),
                    address=str(address),
                    split=split_f,
                    fee=bool(d.get("fee", False)),
                    custom_key=str(d["customKey"]) if d.get("customKey") else None,
                    custom_value=str(d["customValue"]) if d.get("customValue") else None,
                )
            )
        if value_type and value_method and recipients:
            podcast.metadata.value = PodcastValueInfo(
                type=str(value_type),
                method=str(value_method),
                suggested=str(model["suggested"]) if model.get("suggested") else None,
                recipients=recipients,
            )

    # podcast:location (not always provided by the API, but map when present)
    raw_loc = feed_data.get("location")
    if isinstance(raw_loc, dict):
        loc_name = raw_loc.get("name")
        if loc_name:
            podcast.metadata.location = PodcastLocation(
                name=str(loc_name),
                geo=str(raw_loc["geo"]) if raw_loc.get("geo") else None,
                osm=str(raw_loc["osm"]) if raw_loc.get("osm") else None,
            )


def enrich_podcast_from_rss(podcast: Podcast, parsed_feed: dict[str, Any]) -> None:
    """
    Merge Podcasting 2.0 fields from a parsed RSS feed into a Podcast object.

    The parsed_feed is the dict produced by podcastparser (same shape used by the
    podcastfeed provider). Only fields the Podcast Index JSON API cannot provide are
    overlaid: podroll, publisher_feed, license, license_url, location, soundbite-free
    show-level metadata. P2.0 fields already set from the PI JSON (funding, value,
    podcast_guid) are left in place; they match RSS anyway for well-formed feeds.
    """
    md = podcast.metadata

    # List of related shows (podcast:podroll)
    if podroll := parsed_feed.get("podroll"):
        with contextlib.suppress(TypeError):
            md.podroll = [
                PodcastRemoteFeed(**entry) for entry in podroll if isinstance(entry, dict)
            ]

    # Publisher feed reference (podcast:publisher)
    if (publisher_feed := parsed_feed.get("publisher_feed")) and isinstance(publisher_feed, dict):
        with contextlib.suppress(TypeError):
            md.publisher_feed = PodcastRemoteFeed(**publisher_feed)

    # License tag (podcast:license)
    if (license_info := parsed_feed.get("license")) and isinstance(license_info, dict):
        md.license = license_info.get("identifier") or md.license
        md.license_url = license_info.get("url") or md.license_url

    # Fill the geographic location (podcast:location) only when PI did not already provide one
    if not md.location and (location := parsed_feed.get("location")) and isinstance(location, dict):
        with contextlib.suppress(TypeError):
            md.location = PodcastLocation(**location)

    # total_episodes: trust RSS over PI's possibly-stale count
    episodes = parsed_feed.get("episodes") or []
    if episodes:
        podcast.total_episodes = len(episodes)


def parse_episode_from_data(
    episode_data: dict[str, Any],
    podcast_id: str,
    instance_id: str,
    domain: str,
    podcast_name: str | None = None,
    position: int = 0,
) -> PodcastEpisode | None:
    """
    Parse episode from API episode data.

    :param position: The episode's listing position. Defaults to 0 (unknown).
    """
    episode_api_id = episode_data.get("id")
    if not episode_api_id:
        return None

    episode_id = f"{podcast_id}|{episode_api_id}"

    if podcast_name is None:
        podcast_name = episode_data.get("feedTitle") or "Unknown Podcast"

    raw_duration = episode_data.get("duration")
    try:
        duration = int(raw_duration) if raw_duration is not None else 0
    except ValueError, TypeError:
        duration = 0

    episode = PodcastEpisode(
        item_id=episode_id,
        provider=instance_id,
        name=episode_data.get("title", "Unknown Episode"),
        duration=duration,
        position=position,
        episode_number=get_publisher_number(episode_data.get("episode")),
        season=get_publisher_number(episode_data.get("season")),
        podcast=ItemMapping(
            item_id=podcast_id,
            provider=instance_id,
            name=podcast_name,
            media_type=MediaType.PODCAST,
        ),
        provider_mappings={
            ProviderMapping(
                item_id=episode_id,
                provider_domain=domain,
                provider_instance=instance_id,
                available=True,
                audio_format=AudioFormat(
                    content_type=ContentType.try_parse(
                        episode_data.get("enclosureType") or "audio/mpeg"
                    ),
                ),
                url=episode_data.get("enclosureUrl"),
            )
        },
    )

    # Add metadata
    episode.metadata.description = episode_data.get("description", "")
    episode.metadata.explicit = bool(episode_data.get("explicit", 0))

    # hosts/guests (Podcast Index persons array), mapped to performer names
    if performers := parse_podcast_persons(episode_data.get("persons")):
        episode.metadata.performers = set(performers)

    # episode webpage
    if link := episode_data.get("link"):
        episode.metadata.links = {MediaItemLink(type=LinkType.WEBSITE, url=link)}

    date_published = episode_data.get("datePublished")
    if date_published:
        episode.metadata.release_date = datetime.fromtimestamp(date_published, tz=UTC)

    image_url = episode_data.get("image") or episode_data.get("feedImage")
    if image_url:
        episode.metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=image_url,
                provider=instance_id,
                remotely_accessible=True,
            )
        )

    # transcript availability from the Podcast Index API
    episode.metadata.has_transcript = bool(
        episode_data.get("transcripts") or episode_data.get("transcriptUrl")
    )

    return episode


def get_episode_transcripts_from_data(episode_data: dict[str, Any]) -> list[dict[str, Any]] | None:
    """
    Extract the transcript entries from a Podcast Index API episode response.

    :param episode_data: The raw episode dict from the API.
    """
    if transcripts := episode_data.get("transcripts"):
        if isinstance(transcripts, list):
            return transcripts
    if transcript_url := episode_data.get("transcriptUrl"):
        return [{"url": transcript_url}]
    return None


def _response_detail(body: str, *secrets: str) -> str:
    """
    Return an error body condensed into a readable suffix, empty when it says nothing.

    :param body: The raw response body.
    :param secrets: Values to mask, as the body is quoted back to the user.
    """
    detail = " ".join(body.split())
    if not detail:
        return ""
    for secret in secrets:
        if secret:
            detail = detail.replace(secret, "***")
    if len(detail) > MAX_ERROR_DETAIL_LENGTH:
        detail = f"{detail[:MAX_ERROR_DETAIL_LENGTH]}..."
    return f": {detail}"
