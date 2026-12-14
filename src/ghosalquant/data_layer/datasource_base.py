from ..core.types import SourceEvent

from abc import ABC, abstractmethod
from typing import AsyncIterable


class DataSource(ABC):
    """An async stream of ``Bar``, ``OrderBook``, ``PublicTrade`` and ``DataPoint`` events, in any mix."""

    @abstractmethod
    async def __aiter__(self) -> AsyncIterable[SourceEvent]:
        ...
