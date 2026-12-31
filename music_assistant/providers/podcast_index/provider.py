"""Podcast Index provider implementation."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from typing import Any, cast

import aiohttp
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, ContentType, MediaType, StreamType
from music_assistant_models.errors import (
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    ProviderUnavailableError,
)
from music_assistant_models.media_items import (
    AudioFormat,
    BrowseFolder,
    MediaItemTranscriptCue,
    MediaItemType,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    SearchResults,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import VERBOSE_LOG_LEVEL
from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.podcast_parsers import (
    apply_episode_podcasting_2_0_tags,
    enrich_episode_chapters,
    get_episode_transcript,
    parse_podcast_episode,
    rank_episodes_by_date,
    refresh_cached_podcast,
)
from music_assistant.models.music_provider import MusicProvider

from .constants import (
    BROWSE_CATEGORIES,
    BROWSE_RECENT,
    BROWSE_TRENDING,
    CONF_API_KEY,
    CONF_API_SECRET,
    CONF_STORED_PODCASTS,
)
from .helpers import (
    enrich_podcast_from_rss,
    get_episode_transcripts_from_data,
    make_api_request,
    parse_episode_from_data,
    parse_podcast_from_feed,
)


class PodcastIndexProvider(MusicProvider):
    """Podcast Index provider for Music Assistant."""

    api_key: str = ""
    api_secret: str = ""

    @property
    def max_concurrent_streams(self) -> None:
        """Allow unlimited concurrent upstream source streams."""
        return None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to setup this provider."""
        return (
            ConfigEntry(
                key=CONF_STORED_PODCASTS,
                type=ConfigEntryType.STRING,
                multi_value=True,
                default_value=[],
                required=False,
                hidden=True,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self.api_key = str(self.get_setup_value(CONF_API_KEY))
        self.api_secret = str(self.get_setup_value(CONF_API_SECRET))

        if not self.api_key or not self.api_secret:
            raise LoginFailed("API key and secret are required")

        # Test API connection
        try:
            await self._api_request("stats/current")
        except LoginFailed, ProviderUnavailableError:
            # Re-raise these specific errors as they have proper context
            raise
        except aiohttp.ClientConnectorError as err:
            raise ProviderUnavailableError(
                f"Failed to connect to Podcast Index API: {err}"
            ) from err
        except aiohttp.ServerTimeoutError as err:
            raise ProviderUnavailableError(f"Podcast Index API timeout: {err}") from err
        except Exception as err:
            raise LoginFailed(f"Failed to connect to API: {err}") from err

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 10
    ) -> SearchResults:
        """
        Perform search on Podcast Index.

        Searches for podcasts by term. Future enhancement could include
        category search if needed.
        """
        result = SearchResults()
        if MediaType.PODCAST not in media_types:
            return result

        response = await self._api_request(
            "search/byterm", params={"q": search_query, "max": limit}
        )

        podcasts = []
        for feed_data in response.get("feeds", []):
            podcast = parse_podcast_from_feed(feed_data, self.instance_id, self.domain)
            if podcast:
                podcasts.append(podcast)

        result.podcasts = podcasts
        return result

    async def browse(self, path: str) -> Sequence[BrowseFolder | Podcast | PodcastEpisode]:
        """Browse this provider's items."""
        base = f"{self.instance_id}://"

        if path == base:
            # Return main browse categories
            return [
                BrowseFolder(
                    item_id=BROWSE_TRENDING,
                    provider=self.domain,
                    path=f"{base}{BROWSE_TRENDING}",
                    name="Trending Podcasts",
                    translation_key="trending_podcasts",
                ),
                BrowseFolder(
                    item_id=BROWSE_RECENT,
                    provider=self.domain,
                    path=f"{base}{BROWSE_RECENT}",
                    name="Recent Episodes",
                    translation_key="recent_episodes",
                ),
                BrowseFolder(
                    item_id=BROWSE_CATEGORIES,
                    provider=self.domain,
                    path=f"{base}{BROWSE_CATEGORIES}",
                    name="Categories",
                    translation_key="categories",
                ),
            ]

        # Parse path after base
        if path.startswith(base):
            subpath_parts = path[len(base) :].split("/")
            subpath = subpath_parts[0] if subpath_parts else ""

            if subpath == BROWSE_TRENDING:
                return await self._browse_trending()
            if subpath == BROWSE_RECENT:
                return await self._browse_recent_episodes()
            if subpath == BROWSE_CATEGORIES:
                if len(subpath_parts) > 1:
                    # Browse specific category - category name is directly in path
                    category_name = subpath_parts[1]
                    return await self._browse_category_podcasts(category_name)
                # Browse categories
                return await self._browse_categories()

        return []

    async def library_add(self, item: MediaItemType) -> bool:
        """
        Add podcast to library.

        Retrieves the RSS feed URL for the podcast and adds it to the stored
        podcasts configuration. Returns True if successfully added, False if
        the podcast was already in the library or if the feed URL couldn't be found.
        """
        # Only handle podcasts - delegate others to base class
        if not isinstance(item, Podcast):
            return await super().library_add(item)

        # Get the RSS URL from the podcast via API
        try:
            feed_url = await self._get_feed_url_for_podcast(item.item_id)
        except Exception as err:
            self.logger.warning(
                "Failed to retrieve feed URL for podcast %s: %s", item.name, err, exc_info=True
            )
            return False

        if not feed_url:
            self.logger.warning(
                "No feed URL found for podcast %s (ID: %s)", item.name, item.item_id
            )
            return False

        stored_podcasts = cast("list[str]", self.get_config_value(CONF_STORED_PODCASTS))
        if feed_url in stored_podcasts:
            return False

        self.logger.debug("Adding podcast %s to library", item.name)
        self._update_config_value(CONF_STORED_PODCASTS, [*stored_podcasts, feed_url])
        return True

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """
        Remove podcast from library.

        Removes the podcast's RSS feed URL from the stored podcasts configuration.
        Always returns True for idempotent operation. If feed URL retrieval fails,
        logs a warning but still returns True to maintain the idempotent contract
        as required by MA convention.
        """
        # Get the RSS URL for this podcast
        try:
            feed_url = await self._get_feed_url_for_podcast(prov_item_id)
        except Exception as err:
            self.logger.warning(
                "Failed to retrieve feed URL for podcast removal %s: %s",
                prov_item_id,
                err,
                exc_info=True,
            )
            # Still return True for idempotent operation
            return True

        if not feed_url:
            return True

        stored_podcasts = cast("list[str]", self.get_config_value(CONF_STORED_PODCASTS))
        if feed_url not in stored_podcasts:
            return True

        self.logger.debug("Removing podcast %s from library", prov_item_id)
        stored_podcasts = [x for x in stored_podcasts if x != feed_url]
        self._update_config_value(CONF_STORED_PODCASTS, stored_podcasts)
        return True

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """
        Yield library podcasts the provider tracks, enriched with Podcasting 2.0 fields.

        Two sources are unioned:
          * feed URLs the user explicitly added via library_add (CONF_STORED_PODCASTS)
          * feed URLs attached to existing library podcasts whose provider_mapping points
            at this PI instance — a backfill for items added before the stored-podcasts
            config existed, so a one-time sync hydrates their P2.0 metadata too.

        Each URL is looked up on Podcast Index (for the stable numeric id + the JSON P2.0
        fields: podcastGuid, funding, value, location) and then overlaid with the RSS feed
        for the show-level P2.0 tags PI's JSON does not expose (podroll, publisher,
        license, license_url).
        """
        stored_urls = cast("list[str]", self.get_config_value(CONF_STORED_PODCASTS)) or []
        urls: list[str] = list(stored_urls)
        seen = set(urls)
        try:
            library = await self.mass.music.podcasts.library_items(
                provider=self.instance_id, limit=10000, summary=False
            )
            for lp in library:
                for pm in lp.provider_mappings:
                    if pm.provider_instance == self.instance_id and pm.url and pm.url not in seen:
                        urls.append(pm.url)
                        seen.add(pm.url)
        except Exception as err:  # noqa: BLE001 - backfill is best-effort
            self.logger.debug("library-podcasts backfill failed: %s", err)
        self.logger.debug(
            "get_library_podcasts yielding %d urls (%d stored + %d backfilled from library)",
            len(urls),
            len(stored_urls),
            len(urls) - len(stored_urls),
        )
        for feed_url in urls:
            podcast = await self._load_library_podcast(feed_url)
            if podcast:
                yield podcast

    @use_cache(3600 * 24 * 14)  # Cache for 14 days
    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get podcast details."""
        try:
            # Try by ID first
            response = await self._api_request("podcasts/byfeedid", params={"id": prov_podcast_id})
            if response.get("feed"):
                podcast = parse_podcast_from_feed(response["feed"], self.instance_id, self.domain)
                if podcast:
                    # enrich with RSS (podroll/publisher/license/full location) when possible
                    feed_url = response["feed"].get("url")
                    if feed_url:
                        try:
                            parsed_feed = await refresh_cached_podcast(
                                mass=self.mass,
                                provider_instance_id=self.instance_id,
                                feed_url=feed_url,
                            )
                            enrich_podcast_from_rss(podcast, parsed_feed)
                        except Exception as err:  # noqa: BLE001 - enrichment is best-effort
                            self.logger.debug(
                                "RSS enrichment failed for %s: %s", prov_podcast_id, err
                            )
                    return podcast
        except ProviderUnavailableError, InvalidDataError, LoginFailed:
            raise
        except Exception as err:  # noqa: BLE001 - anything else ends as not found
            self.logger.debug("Unexpected error getting podcast %s: %s", prov_podcast_id, err)

        raise MediaNotFoundError(f"Podcast {prov_podcast_id} not found")

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """Get episodes for a podcast."""
        self.logger.debug("Getting episodes for podcast ID: %s", prov_podcast_id)

        podcast_name = await self._resolve_podcast_name(prov_podcast_id)

        try:
            response = await self._api_request(
                "episodes/byfeedid", params={"id": prov_podcast_id, "max": 1000}
            )
        except ProviderUnavailableError, InvalidDataError, LoginFailed:
            raise
        except Exception as err:  # noqa: BLE001 - anything else ends the listing
            self.logger.warning(
                "Unexpected error getting episodes for %s: %s", prov_podcast_id, err
            )
            return

        episodes = response.get("items", [])
        feed_url = (
            response.get("feed", {}).get("url") if isinstance(response.get("feed"), dict) else None
        )
        if not feed_url:
            feed_url = await self._get_feed_url_for_podcast(prov_podcast_id)

        rss_by_guid, rss_by_url, live_only_items = await self._build_rss_enrichment_indexes(
            prov_podcast_id, feed_url, episodes
        )

        # rank on the publication date rather than trusting the listing order, so a feed
        # that numbers only part of its episodes cannot mix two incompatible scales
        positions = rank_episodes_by_date([ep.get("datePublished") or None for ep in episodes])
        max_position = max(positions, default=0)
        for position, episode_data in zip(positions, episodes, strict=True):
            episode = parse_episode_from_data(
                episode_data,
                prov_podcast_id,
                self.instance_id,
                self.domain,
                podcast_name,
                position=position,
            )
            if not episode:
                continue
            rss_match = None
            if (ep_guid := episode_data.get("guid")) and ep_guid in rss_by_guid:
                rss_match = rss_by_guid[ep_guid]
            elif (ep_url := episode_data.get("enclosureUrl")) and ep_url in rss_by_url:
                rss_match = rss_by_url[ep_url]
            if rss_match:
                apply_episode_podcasting_2_0_tags(rss_match, episode)
            yield episode

        # surface RSS-only liveItems (not present in PI JSON) so live notifications work
        for extra_position, live_ep in enumerate(live_only_items, start=1):
            live_guid = live_ep.get("guid") or ""
            live_item_id = f"{prov_podcast_id}|live:{live_guid or id(live_ep)}"
            ep_obj = parse_podcast_episode(
                episode=live_ep,
                prov_podcast_id=prov_podcast_id,
                position=max_position + extra_position,
                podcast_cover=None,
                podcast_name=podcast_name,
                instance_id=self.instance_id,
                domain=self.domain,
                mass_item_id=live_item_id,
            )
            if ep_obj:
                # parse_podcast_episode populates episode body only; the liveItem-only
                # Podcasting 2.0 fields (live_status, live_*_time, content_links, nested
                # value/location/license) ride the same overlay regular episodes use.
                apply_episode_podcasting_2_0_tags(live_ep, ep_obj)
                yield ep_obj

    @use_cache(43200)  # Cache for 12 hours
    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """
        Get podcast episode details using direct API lookup.

        Uses the efficient episodes/byid endpoint for direct episode retrieval, or the
        RSS feed for liveItem episodes that Podcast Index's episode index does not cover.
        """
        try:
            podcast_id, _, episode_ref = prov_episode_id.partition("|")
            if not episode_ref:
                raise InvalidDataError(f"Invalid episode ID format: {prov_episode_id}")
        except ValueError as err:
            raise InvalidDataError(f"Invalid episode ID format: {prov_episode_id}") from err

        if episode_ref.startswith("live:"):
            live_episode = await self._get_live_episode(podcast_id, episode_ref[len("live:") :])
            if live_episode is None:
                raise MediaNotFoundError(f"Live episode {prov_episode_id} not found")
            return live_episode

        episode_data: dict[str, Any] | None = None
        episode: PodcastEpisode | None = None
        try:
            response = await self._api_request("episodes/byid", params={"id": episode_ref})
            episode_data = response.get("episode")
            if episode_data:
                episode = parse_episode_from_data(
                    episode_data, podcast_id, self.instance_id, self.domain
                )
        except ProviderUnavailableError, InvalidDataError, LoginFailed:
            raise
        except Exception as err:  # noqa: BLE001 - anything else ends as not found
            self.logger.warning("Unexpected error getting episode %s: %s", prov_episode_id, err)

        if episode is None or episode_data is None:
            raise MediaNotFoundError(f"Episode {prov_episode_id} not found")

        # single-episode path only: fetch external podcast:chapters JSON (Podcasting 2.0)
        # when present, to avoid a request per episode during full-podcast listing. Runs
        # outside the resolution try so a best-effort chapter failure can never surface as
        # the episode itself being not found.
        await enrich_episode_chapters(
            session=self.mass.http_session,
            chapters_json_url=episode_data.get("chaptersUrl"),
            mass_episode=episode,
        )
        return episode

    async def get_podcast_episode_transcript(
        self, prov_episode_id: str
    ) -> tuple[str | None, list[MediaItemTranscriptCue] | None]:
        """Get the transcript for a podcast episode."""
        try:
            _, episode_id = prov_episode_id.split("|", 1)
            transcripts = await self._get_episode_transcripts(episode_id)
        except ValueError, ProviderUnavailableError, InvalidDataError:
            return None, None
        return await get_episode_transcript(
            mass=self.mass,
            provider_instance_id=self.instance_id,
            transcripts=transcripts,
        )

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Get stream details for a podcast episode.

        Uses the Podcast Index episodes/byid endpoint for efficient direct lookup
        rather than fetching all episodes for a podcast. Falls back to the RSS feed
        for liveItem episodes that are not indexed by Podcast Index.
        """
        if media_type != MediaType.PODCAST_EPISODE:
            raise MediaNotFoundError("Stream details only available for episodes")

        podcast_id, _, episode_ref = item_id.partition("|")
        if not episode_ref:
            raise InvalidDataError(f"Invalid episode ID format: {item_id}")

        if episode_ref.startswith("live:"):
            stream = await self._get_live_stream_details(
                podcast_id, episode_ref[len("live:") :], item_id
            )
            if stream is not None:
                return stream
            raise MediaNotFoundError(f"Live stream not found for {item_id}")

        try:
            # Use direct episode lookup for efficiency
            response = await self._api_request("episodes/byid", params={"id": episode_ref})
            if not (episode_data := response.get("episode")):
                self.logger.debug(
                    "Podcast Index has no episode %s, it may have left the index", episode_ref
                )
            elif not (stream_url := episode_data.get("enclosureUrl")):
                self.logger.debug(
                    "Episode %s carries no audio url, so there is nothing to play", episode_ref
                )
            else:
                content_type = episode_data.get("enclosureType") or "audio/mpeg"
                self.logger.debug("Streaming episode %s as %s", episode_ref, content_type)
                return StreamDetails(
                    provider=self.instance_id,
                    item_id=item_id,
                    audio_format=AudioFormat(content_type=ContentType.try_parse(content_type)),
                    media_type=MediaType.PODCAST_EPISODE,
                    stream_type=StreamType.HTTP,
                    path=stream_url,
                    allow_seek=True,
                )

        except ProviderUnavailableError, InvalidDataError, LoginFailed:
            raise
        except Exception as err:  # noqa: BLE001 - anything else ends as not found
            self.logger.warning("Unexpected error getting stream for %s: %s", item_id, err)

        raise MediaNotFoundError(f"Stream not found for {item_id}")

    async def _load_library_podcast(self, feed_url: str) -> Podcast | None:
        """
        Build a library-grade Podcast for a stored feed URL.

        Fetches PI's byfeedurl JSON for the id + fast P2.0 fields, then overlays RSS-sourced
        P2.0 fields. Returns None if neither source can produce a usable Podcast.
        """
        feed_data: dict[str, Any] | None = None
        try:
            response = await self._api_request("podcasts/byfeedurl", params={"url": feed_url})
            feed_data = response.get("feed")
        except Exception as err:  # noqa: BLE001 - fall back to RSS below
            self.logger.debug("PI lookup for %s failed, will try RSS alone: %s", feed_url, err)

        podcast: Podcast | None = None
        if isinstance(feed_data, dict) and feed_data:
            podcast = parse_podcast_from_feed(feed_data, self.instance_id, self.domain)

        parsed_feed: dict[str, Any] | None = None
        try:
            parsed_feed = await refresh_cached_podcast(
                mass=self.mass,
                provider_instance_id=self.instance_id,
                feed_url=feed_url,
            )
        except Exception as err:  # noqa: BLE001 - RSS enrichment is best-effort
            self.logger.debug("RSS enrichment skipped for %s: %s", feed_url, err)

        if podcast is None and parsed_feed is not None:
            # PI didn't return a feed id — fabricate one from the URL so the library row stays
            # usable. The podcast_guid in parsed_feed (if any) still dedups via external_ids.
            podcast = Podcast(
                item_id=feed_url,
                name=parsed_feed.get("title") or "Unknown Podcast",
                publisher=parsed_feed.get("author") or "Unknown",
                provider=self.instance_id,
                provider_mappings={
                    ProviderMapping(
                        item_id=feed_url,
                        provider_domain=self.domain,
                        provider_instance=self.instance_id,
                        url=feed_url,
                    )
                },
            )

        if podcast is None:
            self.logger.warning("Could not load library podcast for %s", feed_url)
            return None

        if parsed_feed is not None:
            enrich_podcast_from_rss(podcast, parsed_feed)
        return podcast

    async def _resolve_podcast_name(self, prov_podcast_id: str) -> str | None:
        """Return the podcast's display name, falling back from library to API lookup."""
        podcast_name: str | None = None
        try:
            podcast = await self.mass.music.podcasts.get_provider_item(
                prov_podcast_id, self.instance_id
            )
            if podcast:
                podcast_name = podcast.name
        except Exception as err:  # noqa: BLE001 - the podcast name is optional
            self.logger.debug("Could not get podcast from MA context: %s", err)
        if podcast_name:
            return podcast_name
        try:
            podcast_response = await self._api_request(
                "podcasts/byfeedid", params={"id": prov_podcast_id}
            )
            if feed := podcast_response.get("feed"):
                title = feed.get("title")
                return str(title) if title else None
        except Exception as err:  # noqa: BLE001 - the podcast name is optional
            self.logger.warning("Could not get podcast name from API: %s", err)
        return None

    async def _build_rss_enrichment_indexes(
        self,
        prov_podcast_id: str,
        feed_url: str | None,
        pi_episodes: list[dict[str, Any]],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
        """
        Index RSS episodes by guid and enclosure url for GUID-matched P2.0 enrichment.

        Also pulls out liveItems that PI's JSON does not list (they have no PI episode id),
        so get_podcast_episodes can surface them separately with a "|live:<guid>" item_id.
        """
        rss_by_guid: dict[str, dict[str, Any]] = {}
        rss_by_url: dict[str, dict[str, Any]] = {}
        live_only_items: list[dict[str, Any]] = []
        if not feed_url:
            return rss_by_guid, rss_by_url, live_only_items
        try:
            parsed = await refresh_cached_podcast(
                mass=self.mass,
                provider_instance_id=self.instance_id,
                feed_url=feed_url,
            )
        except Exception as err:  # noqa: BLE001 - enrichment is best-effort
            self.logger.debug("RSS P2.0 enrichment failed for %s: %s", prov_podcast_id, err)
            return rss_by_guid, rss_by_url, live_only_items
        pi_guid_set = {ep.get("guid") for ep in pi_episodes if ep.get("guid")}
        for rss_ep in parsed.get("episodes") or ():
            guid = rss_ep.get("guid")
            if guid:
                rss_by_guid[guid] = rss_ep
            for enc in rss_ep.get("enclosures") or ():
                if url := enc.get("url"):
                    rss_by_url[url] = rss_ep
            if rss_ep.get("live_status") and (not guid or guid not in pi_guid_set):
                live_only_items.append(rss_ep)
        return rss_by_guid, rss_by_url, live_only_items

    async def _get_live_episode(self, podcast_id: str, guid: str) -> PodcastEpisode | None:
        """Resolve a liveItem episode by looking it up in the podcast's RSS feed."""
        feed_url = await self._get_feed_url_for_podcast(podcast_id)
        if not feed_url:
            return None
        try:
            parsed = await refresh_cached_podcast(
                mass=self.mass, provider_instance_id=self.instance_id, feed_url=feed_url
            )
        except Exception as err:  # noqa: BLE001
            self.logger.debug("Live episode RSS fetch failed for %s: %s", podcast_id, err)
            return None
        for rss_ep in parsed.get("episodes") or ():
            if not rss_ep.get("live_status"):
                continue
            if guid and rss_ep.get("guid") == guid:
                return parse_podcast_episode(
                    episode=rss_ep,
                    prov_podcast_id=podcast_id,
                    position=0,
                    podcast_cover=parsed.get("cover_url"),
                    podcast_name=parsed.get("title"),
                    instance_id=self.instance_id,
                    domain=self.domain,
                    mass_item_id=f"{podcast_id}|live:{guid}",
                )
        return None

    async def _get_live_stream_details(
        self, podcast_id: str, guid: str, item_id: str
    ) -> StreamDetails | None:
        """Resolve stream details for a liveItem via the podcast's RSS feed."""
        episode = await self._get_live_episode(podcast_id, guid)
        if not episode:
            return None
        pm = next(iter(episode.provider_mappings), None)
        if pm is None or not pm.url:
            return None
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=pm.audio_format or AudioFormat(content_type=ContentType.try_parse(pm.url)),
            media_type=MediaType.PODCAST_EPISODE,
            stream_type=StreamType.HTTP,
            path=pm.url,
            allow_seek=False,  # live streams do not support seeking
        )

    async def _fetch_podcasts(
        self, endpoint: str, params: dict[str, Any] | None = None
    ) -> list[Podcast]:
        """Fetch and parse podcasts from API endpoint."""
        response = await self._api_request(endpoint, params)
        podcasts = []
        for feed_data in response.get("feeds", []):
            podcast = parse_podcast_from_feed(feed_data, self.instance_id, self.domain)
            if podcast:
                podcasts.append(podcast)
        return podcasts

    async def _api_request(
        self, endpoint: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Make authenticated request to Podcast Index API."""
        self.logger.log(
            VERBOSE_LOG_LEVEL, "Making API request to %s with params: %s", endpoint, params
        )
        return await make_api_request(
            self.mass, self.api_key, self.api_secret, endpoint, params, logger=self.logger
        )

    @use_cache(43200)  # Cache for 12 hours
    async def _get_episode_transcripts(self, episode_id: str) -> list[dict[str, Any]]:
        """Return the transcript entries of an episode, empty when it has none."""
        response = await self._api_request("episodes/byid", params={"id": episode_id})
        return get_episode_transcripts_from_data(response.get("episode") or {}) or []

    async def _get_feed_url_for_podcast(self, podcast_id: str) -> str | None:
        """Get RSS feed URL for a podcast ID."""
        try:
            response = await self._api_request("podcasts/byfeedid", params={"id": podcast_id})
            feed_data: dict[str, Any] = response.get("feed", {})
            return feed_data.get("url")
        except ProviderUnavailableError, InvalidDataError, LoginFailed:
            raise
        except Exception as err:
            self.logger.warning(
                "Unexpected error getting feed URL for podcast %s: %s",
                podcast_id,
                err,
                exc_info=True,
            )
            return None

    @use_cache(7200)  # Cache for 2 hours
    async def _browse_trending(self) -> list[Podcast]:
        """Browse trending podcasts."""
        try:
            return await self._fetch_podcasts("podcasts/trending", {"max": 200})
        except ProviderUnavailableError, InvalidDataError, LoginFailed:
            raise
        except Exception as err:
            self.logger.warning(
                "Unexpected error getting trending podcasts: %s", err, exc_info=True
            )
            return []

    @use_cache(14400)  # Cache for 4 hours
    async def _browse_recent_episodes(self) -> list[PodcastEpisode]:
        """Browse recent episodes."""
        try:
            response = await self._api_request("recent/episodes", params={"max": 200})

            episodes = []
            for episode_data in response.get("items", []):
                # Extract podcast ID from episode data
                podcast_id = str(episode_data.get("feedId", ""))
                # Pass feedTitle to avoid unnecessary API calls
                podcast_name = episode_data.get("feedTitle")
                episode = parse_episode_from_data(
                    episode_data,
                    podcast_id,
                    self.instance_id,
                    self.domain,
                    podcast_name,
                )
                if episode:
                    episodes.append(episode)

            return episodes

        except ProviderUnavailableError, InvalidDataError, LoginFailed:
            raise
        except Exception as err:
            self.logger.warning("Unexpected error getting recent episodes: %s", err, exc_info=True)
            return []

    @use_cache(86400)  # Cache for 24 hours
    async def _browse_categories(self) -> list[BrowseFolder]:
        """Browse podcast categories."""
        try:
            response = await self._api_request("categories/list")

            categories = []
            # Categories API returns feeds array with {id, name} objects
            categories_data = response.get("feeds", [])

            for category in categories_data:
                cat_name = category.get("name", "Unknown Category")

                categories.append(
                    BrowseFolder(
                        item_id=cat_name,  # Use name as ID
                        provider=self.domain,
                        path=f"{self.instance_id}://{BROWSE_CATEGORIES}/{cat_name}",
                        name=cat_name,
                    )
                )

            # Sort by name
            return sorted(categories, key=lambda x: x.name)

        except ProviderUnavailableError, InvalidDataError, LoginFailed:
            raise
        except Exception as err:
            self.logger.warning("Unexpected error getting categories: %s", err, exc_info=True)
            return []

    @use_cache(43200)  # Cache for 12 hours
    async def _browse_category_podcasts(self, category_name: str) -> list[Podcast]:
        """Browse podcasts in a specific category using PI's category filter."""
        try:
            # `trending?cat=<name>` filters *by category membership* (what the user
            # actually wants when picking "Christianity" out of the category list).
            # The previous implementation did a free-text `byterm` search for the
            # category name, which only returned podcasts whose name contained
            # that word — a show like "We Get To Do This" (categorized as
            # Christianity) wouldn't appear because its title doesn't say
            # "Christianity".
            search_response = await self._api_request(
                "podcasts/trending",
                params={"cat": category_name, "max": 500},
            )

            podcasts = []
            for feed_data in search_response.get("feeds", []):
                podcast = parse_podcast_from_feed(feed_data, self.instance_id, self.domain)
                if podcast:
                    podcasts.append(podcast)

            return podcasts

        except ProviderUnavailableError, InvalidDataError, LoginFailed:
            raise
        except Exception as err:
            self.logger.warning(
                "Unexpected error getting category podcasts: %s", err, exc_info=True
            )
            return []
