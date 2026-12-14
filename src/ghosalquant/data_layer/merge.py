import asyncio
import heapq
from typing import AsyncIterable

from ..core.types import Bar, DataPoint, OrderBook, PublicTrade, SourceEvent
from .datasource_base import DataSource

_PRIORITY: dict[type, int] = {PublicTrade: 0, OrderBook: 1, Bar: 2, DataPoint: 3}

_END = object()


class MergedDataSource(DataSource):
    """
    Merge several data sources into one time-ordered stream.

    Each source must yield events in non-decreasing ``time_stamp`` order; the merge is then a
    k-way merge with a stable tiebreak (public trade, order book, bar, data point; then source
    order). Events from one source keep their relative order regardless of type.

    Nothing guarantees which of two feeds reaches a live system first, so a data point comes after
    the market events stamped at its time: a strategy acting on a book stamped ``t`` has not seen
    data stamped ``t``.
    """

    def __init__(self, *sources: DataSource) -> None:
        if not sources:
            raise ValueError("merge_datasources needs at least one source")
        self._sources = tuple(sources)

    async def __aiter__(self) -> AsyncIterable[SourceEvent]:
        iterators = [aiter(source) for source in self._sources]
        heap: list[tuple] = []
        sequence = 0

        async def push(index: int) -> None:
            nonlocal sequence
            event = await anext(iterators[index], _END)
            if event is _END:
                return
            sequence += 1
            heapq.heappush(heap, (event.time_stamp, _PRIORITY.get(type(event), 3), index, sequence, event))

        for index in range(len(iterators)):
            await push(index)

        while heap:
            _, _, index, _, event = heapq.heappop(heap)
            yield event
            await push(index)


def merge_datasources(*sources: DataSource) -> DataSource:
    """Combine data sources (for example a book feed and a trade feed) into one ``DataSource``."""
    if len(sources) == 1:
        return sources[0]
    return MergedDataSource(*sources)


class _Failure:
    __slots__ = ("error",)

    def __init__(self, error: Exception) -> None:
        self.error = error


class LiveMergedDataSource(DataSource):
    """
    Merge live sources into one stream in the order their events arrive.

    Each source runs in its own task and feeds one bounded queue, so a feed polled every few
    minutes never holds up a streaming one. A full queue holds a source back until the consumer
    catches up: nothing is dropped, reordered or restamped. The stream ends when every source has.
    A source that raises ends it with that error, and the other sources are cancelled, as they
    are when the consumer stops iterating.
    """

    def __init__(self, *sources: DataSource, queue_size: int = 1_000) -> None:
        if not sources:
            raise ValueError("merge_live needs at least one source")
        if queue_size < 1:
            raise ValueError("queue_size must be >= 1")
        self._sources = tuple(sources)
        self._queue_size = int(queue_size)

    async def __aiter__(self) -> AsyncIterable[SourceEvent]:
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._queue_size)

        async def pump(source: DataSource) -> None:
            try:
                async for event in source:
                    await queue.put(event)
            except Exception as error:
                await queue.put(_Failure(error))
            else:
                await queue.put(_END)

        tasks = [asyncio.create_task(pump(source)) for source in self._sources]
        running = len(tasks)
        try:
            while running:
                item = await queue.get()
                if item is _END:
                    running -= 1
                elif isinstance(item, _Failure):
                    raise item.error
                else:
                    yield item
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def merge_live(*sources: DataSource, queue_size: int = 1_000) -> DataSource:
    """Combine live sources (for example a book feed and a polled data feed) into one ``DataSource``."""
    if len(sources) == 1:
        return sources[0]
    return LiveMergedDataSource(*sources, queue_size=queue_size)
