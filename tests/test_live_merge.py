import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from ghosalquant.core.types import DataPoint
from ghosalquant.data_layer.datasource_base import DataSource
from ghosalquant.data_layer.list_datasource import ListDataSource
from ghosalquant.data_layer.merge import merge_live

T0 = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _point(seconds: float, n: int = 0, dataset: str = "signals") -> DataPoint:
    return DataPoint(time_stamp=_at(seconds), symbol="ACME", dataset=dataset, values={"n": n})


class GatedSource(DataSource):
    """
    Yields each point once its gate is open (``None`` is always open), then waits on ``then`` if
    given, then raises ``error`` if given. Counts what it produced and notes when it was closed.
    """

    def __init__(self, points, gates=None, *, then: asyncio.Event | None = None, error: Exception | None = None):
        self.points = list(points)
        self.gates = list(gates) if gates is not None else [None] * len(self.points)
        self.then = then
        self.error = error
        self.produced = 0
        self.closed = False

    async def __aiter__(self):
        try:
            for point, gate in zip(self.points, self.gates):
                if gate is not None:
                    await gate.wait()
                self.produced += 1
                yield point
            if self.then is not None:
                await self.then.wait()
            if self.error is not None:
                raise self.error
        finally:
            self.closed = True


async def _take(iterator, count: int) -> list:
    return [await asyncio.wait_for(anext(iterator), 1.0) for _ in range(count)]


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


def test_merge_live_yields_in_arrival_order_without_reordering_by_time():
    async def main():
        gate_a, gate_b = asyncio.Event(), asyncio.Event()
        merged = aiter(merge_live(GatedSource([_point(1)], [gate_a]), GatedSource([_point(2)], [gate_b])))
        gate_b.set()
        first = await _take(merged, 1)
        gate_a.set()
        second = await _take(merged, 1)
        await merged.aclose()
        return first + second

    assert [event.time_stamp for event in asyncio.run(main())] == [_at(2), _at(1)]


def test_a_slow_source_never_delays_a_fast_one():
    async def main():
        slow = GatedSource([_point(0)], [asyncio.Event()])
        fast = GatedSource([_point(1, n) for n in range(3)])
        merged = aiter(merge_live(slow, fast))
        received = await _take(merged, 3)
        await merged.aclose()
        return received

    assert [event.values["n"] for event in asyncio.run(main())] == [0, 1, 2]


def test_a_full_queue_holds_a_source_back_without_dropping():
    async def main():
        source = GatedSource([_point(n, n) for n in range(10)])
        other = GatedSource([], then=asyncio.Event())
        merged = aiter(merge_live(source, other, queue_size=1))
        first = await _take(merged, 1)
        await _settle()
        held_at = source.produced
        rest = await _take(merged, 9)
        await merged.aclose()
        return held_at, first + rest

    held_at, everything = asyncio.run(main())
    assert held_at <= 3
    assert [event.values["n"] for event in everything] == list(range(10))


def test_merge_live_ends_when_every_source_has():
    a = [_point(n, n) for n in range(3)]
    b = [_point(n, n, dataset="other") for n in range(2)]

    async def main():
        return [event async for event in merge_live(ListDataSource(a), ListDataSource(b))]

    assert sorted(asyncio.run(main()), key=lambda e: (e.dataset, e.values["n"])) == sorted(
        a + b, key=lambda e: (e.dataset, e.values["n"])
    )


def test_an_error_in_one_source_reaches_the_consumer_and_stops_the_rest():
    failing = GatedSource([_point(0)], error=RuntimeError("feed down"))
    waiting = GatedSource([], then=asyncio.Event())

    async def main():
        return [event async for event in merge_live(failing, waiting)]

    with pytest.raises(RuntimeError, match="feed down"):
        asyncio.run(main())
    assert waiting.closed


def test_stopping_the_consumer_cancels_every_task():
    a = GatedSource([_point(0)], then=asyncio.Event())
    b = GatedSource([], then=asyncio.Event())

    async def main():
        merged = aiter(merge_live(a, b))
        await _take(merged, 1)
        await merged.aclose()

    asyncio.run(main())
    assert a.closed and b.closed


def test_merge_live_checks_its_arguments_and_keeps_a_single_source():
    a, b = GatedSource([]), GatedSource([])

    with pytest.raises(ValueError):
        merge_live()
    with pytest.raises(ValueError):
        merge_live(a, b, queue_size=0)
    assert merge_live(a) is a
