from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Mapping, Sequence

from ..core.contracts import ContractRegistry
from ..core.types import Fill, SignalType


@dataclass(frozen=True, slots=True)
class Markout:
    """What fills were worth ``horizon`` later, in basis points of their notional."""
    horizon: timedelta
    fills: int
    notional: float
    bps: float | None


def markouts(
    fills: Iterable[Fill],
    marks: Mapping[str, Sequence[tuple[datetime, float]]],
    horizons: Sequence[timedelta],
    *,
    contracts: ContractRegistry | None = None,
) -> tuple[Markout, ...]:
    """
    What fills were worth at each horizon, positive in our favour; a horizon of zero is the edge at the
    fill. ``marks`` are each symbol's in time order, and a fill they don't reach is left out.
    """
    fills = list(fills)
    registry = contracts if contracts is not None else ContractRegistry()
    times = {symbol: [at for at, _ in points] for symbol, points in marks.items()}
    results = []
    for horizon in horizons:
        measured, notional, gained = 0, 0.0, 0.0
        for fill in fills:
            stamps = times.get(fill.symbol)
            at = fill.time_stamp + horizon
            if not stamps or at < stamps[0] or at > stamps[-1]:
                continue
            mark = marks[fill.symbol][bisect_right(stamps, at) - 1][1]
            quantity = float(fill.quantity) * registry.get(fill.symbol).multiplier
            move = mark - float(fill.price)
            measured += 1
            notional += quantity * float(fill.price)
            gained += quantity * (move if fill.side is SignalType.BUY else -move)
        results.append(Markout(horizon, measured, notional, gained / notional * 10_000.0 if notional > 0.0 else None))
    return tuple(results)
