"""Tests for the open event streams of guest passes."""

from __future__ import annotations

import asyncio

from hearth_guests.const import MAX_STREAMS_PER_PASS, SSE_QUEUE_SIZE
from hearth_guests.streams import GuestStream, GuestStreams


def _drain(stream: GuestStream) -> list:
    out = []
    while not stream.queue.empty():
        out.append(stream.queue.get_nowait())
    return out


def _closed(stream: GuestStream) -> bool:
    items = _drain(stream)
    return bool(items) and items[-1] is None


def test_the_oldest_stream_makes_room() -> None:
    """One pass keeps a limited number of streams: a new page replaces the oldest."""
    streams = GuestStreams()
    opened = [streams.open("sam") for _ in range(MAX_STREAMS_PER_PASS)]
    other = streams.open("alex")
    assert streams.of("sam") == tuple(opened)
    newest = streams.open("sam")
    assert streams.of("sam") == (*opened[1:], newest)
    assert _closed(opened[0])
    assert not any(_closed(s) for s in (*opened[1:], newest, other))
    # Its response finishing later doesn't take another stream along.
    streams.release(opened[0])
    assert len(streams.of("sam")) == MAX_STREAMS_PER_PASS


def test_a_flood_stays_bounded() -> None:
    """A script opening hundreds of streams keeps only the cap."""
    streams = GuestStreams()
    opened = [streams.open("sam") for _ in range(300)]
    assert len(streams.of("sam")) == MAX_STREAMS_PER_PASS
    assert sum(_closed(s) for s in opened) == 300 - MAX_STREAMS_PER_PASS


def test_release_and_close_all() -> None:
    """Streams are forgotten when they finish, and all of them can be closed at once."""
    streams = GuestStreams()
    sam, alex = streams.open("sam"), streams.open("alex")
    streams.release(sam)
    streams.release(sam)
    assert streams.of("sam") == ()
    streams.close_all()
    assert streams.of("alex") == ()
    assert _closed(alex)
    assert not _closed(sam)


def test_a_client_that_stops_reading_is_closed() -> None:
    """A full queue closes the stream instead of growing."""
    stream = GuestStream("sam")
    for _ in range(SSE_QUEUE_SIZE + 1):
        stream.push("state", {})
    assert _drain(stream) == [None]


async def _rescopes(streams: GuestStreams, stream: GuestStream) -> None:
    for _ in range(3):
        streams.rescope_all()
    assert await stream.next() == ("rescope", None)
    assert stream.queue.empty()
    streams.rescope_all()
    assert await stream.next() == ("rescope", None)


def test_many_changes_ask_for_one_look() -> None:
    """Moving a whole device around queues one rescope per stream, and the next change another."""
    streams = GuestStreams()
    loop = asyncio.new_event_loop()  # asyncio.run would take away the one tests/ha uses.
    try:
        loop.run_until_complete(_rescopes(streams, streams.open("sam")))
    finally:
        loop.close()


def test_a_group_on_one_link_stays_connected() -> None:
    """Closed pages reconnect, so a cap within reach would have phones evict each other for good."""
    streams = GuestStreams()
    phones = [streams.open("party") for _ in range(40)]
    assert not any(_closed(stream) for stream in phones)
