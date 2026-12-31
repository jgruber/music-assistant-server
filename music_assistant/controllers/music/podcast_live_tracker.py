"""
Background tracker for Podcasting 2.0 liveItem state transitions.

Walks the library's podcasts at an adaptive cadence driven by ``next_live_refresh`` and
emits ``PODCAST_LIVE_*`` events as liveItems transition pending → live → ended. Clients
subscribed to mass events (the HA integration, websocket subscribers, the frontend
notification channel) decide what to do with the transitions; the tracker itself has no
UI opinions.

The tracker only polls podcasts that currently expose a liveItem. A podcast whose feed
carries no liveItem is skipped until the next regular library sync finds one.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import EventType, PodcastLiveStatus
from music_assistant_models.media_items import ItemMapping

from music_assistant.controllers.music.listing_cache import invalidate_listings
from music_assistant.helpers.datetime import utc
from music_assistant.helpers.podcast_parsers import (
    apply_episode_podcasting_2_0_tags,
    detect_live_status_transitions,
    next_live_refresh,
    parse_podcast_episode,
    refresh_cached_podcast,
)
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from datetime import datetime

    from music_assistant_models.media_items import Podcast, PodcastEpisode

    from music_assistant.mass import MusicAssistant


IDLE_POLL_INTERVAL = timedelta(minutes=10)  # when no liveItem is near, still re-walk now and then
MIN_POLL_DELAY = timedelta(seconds=30)
MAX_POLL_DELAY = timedelta(minutes=15)


class PodcastLiveTracker:
    """Poll library podcasts for liveItem transitions and signal mass events on each one."""

    def __init__(self, mass: MusicAssistant) -> None:
        """Bind to the MusicAssistant instance; no I/O happens until start()."""
        self.mass = mass
        self.logger = mass.logger.getChild("podcast_live_tracker")
        self._task: asyncio.Task[None] | None = None
        # previous live-status snapshots keyed by podcast uri → list[PodcastEpisode]
        self._prev: dict[str, list[PodcastEpisode]] = {}
        self._wake_event = asyncio.Event()
        # First pass primes the cache silently; without this every pending liveItem
        # already in the feed on server start would fire PODCAST_LIVE_SCHEDULED again.
        self._primed = False

    def start(self) -> None:
        """Start the tracker loop. Safe to call more than once; a running loop is left alone."""
        if self._task is not None and not self._task.done():
            return
        self._task = self.mass.loop.create_task(self._run(), name="podcast_live_tracker")
        # a newly-added podcast or a fresh library sync may surface a pending liveItem
        # before the tracker's idle 10-minute tick fires; wake on either of those
        self._unsub_added = self.mass.subscribe(
            self._on_media_item_added, EventType.MEDIA_ITEM_ADDED
        )
        self._unsub_sync = self.mass.subscribe(self._on_sync_done, EventType.MUSIC_SYNC_COMPLETED)
        self.logger.debug("tracker started")

    async def stop(self) -> None:
        """Cancel the tracker loop and wait for it to clean up."""
        if self._task is None:
            return
        for unsub in (getattr(self, "_unsub_added", None), getattr(self, "_unsub_sync", None)):
            if unsub is not None:
                with contextlib.suppress(Exception):
                    unsub()
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        except Exception as err:  # noqa: BLE001 - cleanup must not raise
            self.logger.debug("tracker shutdown raised: %s", err)
        self._task = None

    def wake(self) -> None:
        """Ask the loop to run a new pass immediately, e.g. after a provider sync adds podcasts."""
        self._wake_event.set()

    def live_summary(self) -> dict[str, dict[str, Any]]:
        """
        Return the podcasts with a currently-known pending/live liveItem.

        Keyed by podcast uri; each value carries the live episode's status, uri, name and
        timing, so frontends can decorate their podcast listings without having to fetch
        episode lists for every library podcast.
        """
        out: dict[str, dict[str, Any]] = {}
        for podcast_uri, episodes in self._prev.items():
            picked: PodcastEpisode | None = None
            for ep in episodes:
                if ep.live_status is PodcastLiveStatus.LIVE:
                    picked = ep
                    break
                if ep.live_status is PodcastLiveStatus.PENDING and picked is None:
                    picked = ep
            if picked is None:
                continue
            out[podcast_uri] = {
                "status": picked.live_status.value if picked.live_status else None,
                "episode_uri": picked.uri,
                "episode_name": picked.name,
                "start_time": (
                    picked.live_start_time.isoformat() if picked.live_start_time else None
                ),
                "end_time": (picked.live_end_time.isoformat() if picked.live_end_time else None),
            }
        return out

    def _on_media_item_added(self, event: Any) -> None:
        """Wake the loop when a podcast is added to the library."""
        data = event.data
        if getattr(data, "media_type", None) and str(data.media_type) in {
            "podcast",
            "MediaType.PODCAST",
        }:
            self.wake()

    def _on_sync_done(self, _event: Any) -> None:
        """Wake the loop when any provider sync completes; a new liveItem may have appeared."""
        self.wake()

    async def _run(self) -> None:
        while True:
            now = utc()
            try:
                earliest_wake = await self._check_all(now)
            except Exception as err:
                self.logger.warning("tracker pass failed: %s", err, exc_info=True)
                earliest_wake = now + IDLE_POLL_INTERVAL
            wake_at = earliest_wake or (utc() + IDLE_POLL_INTERVAL)
            delay = (wake_at - utc()).total_seconds()
            delay = max(MIN_POLL_DELAY.total_seconds(), min(delay, MAX_POLL_DELAY.total_seconds()))
            self.logger.debug("sleeping %.0fs until %s", delay, wake_at.isoformat())
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=delay)
                self._wake_event.clear()
            except TimeoutError:
                pass

    async def _check_all(self, now: datetime) -> datetime | None:
        """Walk library podcasts once, emit transition events, return next deadline."""
        earliest: datetime | None = None
        # library_items returns a flat list; cap at a reasonable ceiling for a home install.
        # summary=False yields full provider_mappings, which we need to route to providers.
        podcasts: list[Podcast] = await self.mass.music.podcasts.library_items(
            limit=10000, summary=False
        )
        self.logger.debug("checking %d library podcasts", len(podcasts))
        for podcast in podcasts:
            # the uri is the stable key for this podcast across refreshes; a library podcast
            # always has one, but mypy sees the general PodcastLibrary type as uri: str | None
            podcast_uri = podcast.uri
            if not podcast_uri:
                continue
            try:
                episodes = await self._fetch_episodes(podcast)
            except Exception as err:  # noqa: BLE001 - one podcast must not break the pass
                self.logger.debug("episode fetch for %s failed: %s", podcast.name, err)
                continue
            if not episodes:
                continue
            live_now = [ep for ep in episodes if ep.live_status is not None]
            if not live_now:
                # no liveItems means nothing to track; clear any residue from a prior refresh
                self._prev.pop(podcast_uri, None)
                continue
            if self._primed:
                prev = self._prev.get(podcast_uri, [])
                for event_type, episode in detect_live_status_transitions(prev, episodes):
                    self.logger.info(
                        "liveItem transition %s for %s (%s)",
                        event_type.value,
                        podcast.name,
                        episode.name,
                    )
                    # Point episode.podcast at the library mapping so WS subscribers that
                    # index by library uri can match this event.
                    episode.podcast = ItemMapping(
                        item_id=str(podcast.item_id),
                        provider=podcast.provider,
                        name=podcast.name,
                        media_type=podcast.media_type,
                    )
                    self.mass.signal_event(event_type, object_id=episode.uri, data=episode)
                    # Evict cached PODCAST_EPISODES so the next fetch reads the new live_status.
                    await invalidate_listings(self.mass, podcast)
            self._prev[podcast_uri] = live_now
            podcast_earliest = next_live_refresh(live_now, now=now)
            if podcast_earliest is not None and (earliest is None or podcast_earliest < earliest):
                earliest = podcast_earliest
        self._primed = True
        return earliest

    async def _fetch_episodes(self, podcast: Podcast) -> list[PodcastEpisode]:
        """
        Fetch episodes for one podcast via its primary provider mapping.

        The first provider mapping is used; a library podcast with multiple mappings (e.g. a
        PodcastIndex-sourced show that also has a podcastfeed subscription for the same feed)
        returns liveItems from either path.

        If the podcast carried a liveItem on the previous tracker pass, pull the RSS feed
        directly instead of going through the provider's cached episode list; providers hold
        the parsed feed in memory across sync cycles and would otherwise miss a liveItem's
        status transition until the next library sync (~12h).
        """
        had_live = podcast.uri in self._prev
        for pm in podcast.provider_mappings:
            provider = self.mass.get_provider(pm.provider_instance)
            if not isinstance(provider, MusicProvider):
                continue
            feed_url = pm.url or getattr(provider, "feed_url", None)
            if had_live and feed_url:
                try:
                    fresh = await self._live_items_from_feed(
                        feed_url=feed_url,
                        provider_instance=pm.provider_instance,
                        provider_domain=pm.provider_domain,
                        provider_item_id=pm.item_id,
                        podcast_name=podcast.name,
                    )
                except Exception as err:  # noqa: BLE001 - one bad feed must not stall the loop
                    self.logger.debug(
                        "fresh feed pull for %s failed, falling back to cached episodes: %s",
                        podcast.name,
                        err,
                    )
                else:
                    if fresh:
                        return fresh
            episodes: list[PodcastEpisode] = []
            async for episode in provider.get_podcast_episodes(pm.item_id):
                episodes.append(episode)
            return episodes
        return []

    async def _live_items_from_feed(
        self,
        *,
        feed_url: str,
        provider_instance: str,
        provider_domain: str,
        provider_item_id: str,
        podcast_name: str,
    ) -> list[PodcastEpisode]:
        """Pull the RSS feed now and return just its liveItem episodes as PodcastEpisodes."""
        parsed = await refresh_cached_podcast(
            mass=self.mass,
            provider_instance_id=provider_instance,
            feed_url=feed_url,
        )
        out: list[PodcastEpisode] = []
        for position, ep_dict in enumerate(parsed.get("episodes") or (), start=1):
            if not ep_dict.get("live_status"):
                continue
            ep = parse_podcast_episode(
                episode=ep_dict,
                prov_podcast_id=provider_item_id,
                position=position,
                podcast_cover=None,
                podcast_name=podcast_name,
                instance_id=provider_instance,
                domain=provider_domain,
            )
            if ep is None:
                continue
            apply_episode_podcasting_2_0_tags(ep_dict, ep)
            out.append(ep)
        return out
