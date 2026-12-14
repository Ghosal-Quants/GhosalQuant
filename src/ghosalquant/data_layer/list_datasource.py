from typing import AsyncIterable, Sequence

from ..core.types import SourceEvent
from .datasource_base import DataSource

class ListDataSource(DataSource):
    """Yield an in-memory sequence of events (bars, order books, public trades, data points) in order."""

    def __init__(
        self,
        events: Sequence[SourceEvent] | None = None,
        *,
        bars: Sequence[SourceEvent] | None = None,
    ) -> None:
        if events is None and bars is None:
            raise ValueError("ListDataSource needs a sequence of events")
        if events is not None and bars is not None:
            raise ValueError("Pass either events or bars, not both")
        self._events = events if events is not None else bars

    @property
    def events(self) -> Sequence[SourceEvent]:
        return self._events

    async def __aiter__(self) -> AsyncIterable[SourceEvent]:
        for event in self._events:
            yield event
