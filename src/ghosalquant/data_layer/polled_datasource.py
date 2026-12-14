import asyncio
import inspect
import logging
from datetime import datetime, timedelta, timezone
from typing import AsyncIterable, Awaitable, Callable, Mapping, Union

from ..core.types import DATASET_NAME, DataPoint, DataValue
from .datasource_base import DataSource

logger = logging.getLogger(__name__)

PollResult = Mapping[str, Mapping[str, DataValue]]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _monotonic() -> float:
    return asyncio.get_running_loop().time()


_sleep = asyncio.sleep


class PolledDataSource(DataSource):
    """
    Call ``fetch`` every ``every`` and yield its ``{symbol: {name: value}}`` as data points in symbol
    order, stamped when it returned. A poll that fails is logged and skipped whole.
    """

    def __init__(
        self,
        dataset: str,
        fetch: Callable[[], Union[PollResult, Awaitable[PollResult]]],
        *,
        every: timedelta,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if not isinstance(dataset, str) or DATASET_NAME.fullmatch(dataset) is None:
            raise ValueError(f"dataset must match {DATASET_NAME.pattern}, got {dataset!r}")
        if every <= timedelta(0):
            raise ValueError("every must be > 0")
        self.dataset = dataset
        self.fetch = fetch
        self.every = every
        self.clock = clock

    async def __aiter__(self) -> AsyncIterable[DataPoint]:
        every = self.every.total_seconds()
        started = _monotonic()
        while True:
            for point in await self._poll():
                yield point
            started = max(started + every, _monotonic())
            await _sleep(started - _monotonic())

    async def _poll(self) -> list[DataPoint]:
        try:
            if inspect.iscoroutinefunction(self.fetch):
                result = await self.fetch()
            else:
                result = await asyncio.to_thread(self.fetch)
                if inspect.isawaitable(result):
                    result = await result
        except Exception as exc:
            logger.warning("Skipping a %s poll: fetch raised %s: %s", self.dataset, type(exc).__name__, exc)
            return []
        at = self.clock()
        if not isinstance(result, Mapping):
            logger.warning("Skipping a %s poll: fetch returned %s, not a mapping", self.dataset, type(result).__name__)
            return []
        try:
            points = [
                DataPoint(time_stamp=at, symbol=symbol, dataset=self.dataset, values=values)
                for symbol, values in result.items()
            ]
        except (TypeError, ValueError) as exc:
            logger.warning("Skipping a %s poll: %s", self.dataset, exc)
            return []
        return sorted(points, key=lambda point: point.symbol)
