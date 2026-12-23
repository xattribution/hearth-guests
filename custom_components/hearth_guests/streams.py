"""Open guest event streams, per pass.

Pure Python, no Home Assistant imports.
"""

from __future__ import annotations

import asyncio
from typing import Any

from .const import MAX_STREAMS_PER_PASS, SSE_QUEUE_SIZE


class GuestStream:
    """One open guest event stream. The events view takes its items with `next`.

    Items are (kind, data): ("state", GuestEntity), ("session", {...}), ("rescope", None),
    ("ended", reason). None closes the stream.
    """

    def __init__(self, pass_id: str) -> None:
        """Initialize."""
        self.pass_id = pass_id
        self.queue: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue(SSE_QUEUE_SIZE)
        self._rescoping = False

    def push(self, kind: str, data: Any = None) -> None:
        """Queue an event. A client too slow to keep up is disconnected."""
        try:
            self.queue.put_nowait((kind, data))
        except asyncio.QueueFull:
            self.close()

    def rescope(self) -> None:
        """Queue a fresh look at the scope: once, however many changes ask for it."""
        if not self._rescoping:
            self._rescoping = True
            self.push("rescope")

    async def next(self) -> tuple[str, Any] | None:
        """The next item, or None when the stream is closed."""
        item = await self.queue.get()
        if item is not None and item[0] == "rescope":
            self._rescoping = False
        return item

    def close(self) -> None:
        """Close the stream once queued events are sent (immediately if the queue is full)."""
        if self.queue.full():
            while not self.queue.empty():
                self.queue.get_nowait()
        self.queue.put_nowait(None)


class GuestStreams:
    """The open streams of every pass, oldest first.

    One pass is often several phones, but never hundreds: past the cap the oldest stream is
    closed, so a scripted client can't pile up listeners on Home Assistant's event loop.
    """

    def __init__(self, max_per_pass: int = MAX_STREAMS_PER_PASS) -> None:
        """Initialize."""
        self._max = max_per_pass
        self._streams: dict[str, list[GuestStream]] = {}

    def open(self, pass_id: str) -> GuestStream:
        """Register a new stream, closing the pass's oldest ones beyond the cap."""
        stream = GuestStream(pass_id)
        streams = self._streams.setdefault(pass_id, [])
        streams.append(stream)
        while len(streams) > self._max:
            streams.pop(0).close()
        return stream

    def release(self, stream: GuestStream) -> None:
        """Forget a stream once its response has finished."""
        streams = self._streams.get(stream.pass_id, [])
        if stream in streams:
            streams.remove(stream)
        if not streams:
            self._streams.pop(stream.pass_id, None)

    def of(self, pass_id: str) -> tuple[GuestStream, ...]:
        """A pass's open streams."""
        return tuple(self._streams.get(pass_id, ()))

    def rescope_all(self) -> None:
        """Have every stream look at its pass's scope again."""
        for streams in self._streams.values():
            for stream in streams:
                stream.rescope()

    def close_all(self) -> None:
        """Close every stream of every pass."""
        for streams in self._streams.values():
            for stream in streams:
                stream.close()
        self._streams.clear()
