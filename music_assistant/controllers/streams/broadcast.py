"""
Shared broadcast machinery for the streams controller.

A shared broadcast fans the audio of one upstream producer out to multiple
concurrent HTTP responses that asked for the exact same stream URL. It exists
for players whose single URL is fetched independently by many rendering devices
at once - Amazon WHA (Whole Home Audio) speaker groups are the first case.
Each member Echo opens its own HTTP GET for the same URL; without a shared
upstream the server would start one encoder per member, each streaming from
the beginning of the track at slightly different wall-clock times, producing
the multi-second drift that makes group playback unusable.

Design notes:

- A **gather window** opens the broadcast. The producer task is spawned when the
  first GET arrives, but it awaits a start signal before reading the first chunk
  so the rest of the group's GETs (they trickle in over ~500 ms in practice) can
  subscribe first. Every subscriber then receives byte 0 at the same wall-clock
  moment, which is what keeps the members sample-aligned.
- Initial burst is disabled at the encoder (`burst=0`) so the stream paces at
  real time from byte 0. A late joiner that still arrives after the gather
  window starts at the current live position instead of at byte 0, accepting a
  small gap rather than breaking sync with the rest.
- Per-subscriber bounded queues keep one slow renderer from holding back the
  rest: a subscriber that cannot keep up is disconnected while the others play
  on.
- The producer task is tied to subscriber life. When no subscribers remain it
  stops, and a later GET starts a fresh producer.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from logging import Logger

# Chunks per subscriber queue; at ~16 KB per MP3 chunk and 192 kbps this is about
# 20 seconds of headroom, enough to ride out a brief stall on one client without
# dropping it. A client still stalled past this is disconnected so the others
# play on.
SUBSCRIBER_QUEUE_DEPTH = 256

# Seconds to hold the upstream producer after the first subscriber registers,
# so the rest of the group's GETs can arrive and subscribe before byte 0 is
# emitted. Observed spread for a 9-member Amazon WHA group is ~500 ms between
# the first and last GET; 750 ms leaves margin without adding obtrusive
# startup latency. A subscriber that still arrives after the gather window
# closes joins at the current live position.
GATHER_WINDOW_SECONDS = 0.75


@dataclass
class BroadcastSubscriber:
    """One client reading from an active broadcast."""

    # None on the queue signals end of stream (producer ended or this subscriber was dropped).
    queue: asyncio.Queue[bytes | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=SUBSCRIBER_QUEUE_DEPTH)
    )


class FlowBroadcast:
    """
    One upstream flow producer feeding N live subscribers with identical bytes.

    The owning StreamsController creates an instance per unique stream URL, and
    releases it when the producer task ends.
    """

    def __init__(self, key: str, logger: Logger) -> None:
        """
        Initialize a broadcast keyed by its stream URL path.

        :param key: The unique key that identifies this broadcast. Callers that
            want to join must compute the same value, see `key_for_flow_request`.
        :param logger: The controller's logger, used for drop and end-of-broadcast
            records.
        """
        self.key = key
        self._logger = logger
        self._subscribers: list[BroadcastSubscriber] = []
        self._lock = asyncio.Lock()
        self._finished = False
        self._producer_task: asyncio.Task[None] | None = None
        self._cleanup: Callable[[], None] | None = None
        # gates the producer; flipped by the gather window timer so byte 0 is
        # emitted only after the rest of the group has had a chance to subscribe.
        self._start_event = asyncio.Event()

    @property
    def finished(self) -> bool:
        """Return whether the broadcast no longer accepts subscribers."""
        return self._finished

    @property
    def subscriber_count(self) -> int:
        """Return the number of live subscribers."""
        return len(self._subscribers)

    def set_cleanup(self, cleanup: Callable[[], None]) -> None:
        """Register a callback invoked once, when the producer task ends."""
        self._cleanup = cleanup

    def attach_producer(self, task: asyncio.Task[None]) -> None:
        """Register the producer task so its lifetime can be tracked."""
        self._producer_task = task

    def release_producer(self) -> None:
        """Signal the producer that the gather window has closed and byte 0 may go out."""
        self._start_event.set()

    async def subscribe(self) -> BroadcastSubscriber | None:
        """Add a subscriber. Returns None if the broadcast already finished."""
        async with self._lock:
            if self._finished:
                return None
            sub = BroadcastSubscriber()
            self._subscribers.append(sub)
            return sub

    async def unsubscribe(self, sub: BroadcastSubscriber) -> None:
        """Remove a subscriber. Safe to call more than once."""
        async with self._lock:
            if sub in self._subscribers:
                self._subscribers.remove(sub)

    async def run_producer(self, audio_bytes: AsyncGenerator[bytes]) -> None:
        """
        Pump the producer's audio into every subscriber's queue.

        Drops subscribers whose queue is full; one slow renderer must never
        stall the others. Signals end of stream to every subscriber on return.

        Holds back byte 0 until the gather window closes so every subscriber
        receives the same first chunk at the same wall-clock moment.
        """
        try:
            await self._start_event.wait()
            async for chunk in audio_bytes:
                async with self._lock:
                    if not self._subscribers:
                        return
                    dropped: list[BroadcastSubscriber] = []
                    for sub in self._subscribers:
                        try:
                            sub.queue.put_nowait(chunk)
                        except asyncio.QueueFull:
                            dropped.append(sub)
                    for sub in dropped:
                        self._subscribers.remove(sub)
                        _signal_eof(sub)
                        self._logger.debug(
                            "Broadcast %s: dropped a slow subscriber (%d remaining)",
                            self.key,
                            len(self._subscribers),
                        )
        finally:
            async with self._lock:
                self._finished = True
                for sub in self._subscribers:
                    _signal_eof(sub)
                self._subscribers.clear()
            if self._cleanup is not None:
                self._cleanup()


def _signal_eof(sub: BroadcastSubscriber) -> None:
    """Drop any pending bytes and push the end-of-stream sentinel to a subscriber."""
    try:
        sub.queue.put_nowait(None)
    except asyncio.QueueFull:
        while not sub.queue.empty():
            sub.queue.get_nowait()
        sub.queue.put_nowait(None)


def key_for_flow_request(match_info: dict[str, str]) -> str:
    """
    Return the registry key for a `/flow/` request.

    The key is stable across concurrent hits of the same URL by different
    members of a multi-renderer target: same session, same queue, same start
    item, same player, same output format.
    """
    return (
        f"flow:{match_info['session_id']}"
        f"/{match_info['queue_id']}"
        f"/{match_info['queue_item_id']}"
        f"/{match_info['player_id']}.{match_info['fmt']}"
    )
