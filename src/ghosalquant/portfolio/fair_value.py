from bisect import bisect_left, bisect_right, insort
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from operator import attrgetter
from statistics import median
from typing import Any, Mapping
import math

import numpy as np

from ..core.depth import price_at_depth
from ..core.types import OrderBook, PublicTrade

# The least the latest trades weigh, however old they are.
_OLD_WEIGHT = 1e-3
# A trade this many half-lives old weighs 3% of a new one.
_HORIZON_HALF_LIVES = 5

_traded_at = attrgetter("at")


@dataclass(frozen=True, slots=True)
class FairValueConfig:
    """``depth`` is the quantity that must rest at a price or better for the book to count there."""
    depth: float
    half_lives: tuple[timedelta, ...] = (timedelta(hours=24), timedelta(hours=168))
    band_window: timedelta = timedelta(hours=1)
    sample_interval: timedelta = timedelta(minutes=1)
    min_trades: int = 3
    merge_within: timedelta = timedelta(minutes=1)
    quantity_exponent: float = 0.5
    history: timedelta = timedelta(days=30)

    def __post_init__(self) -> None:
        if self.depth <= 0.0:
            raise ValueError("depth must be > 0")
        if not self.half_lives or any(half_life <= timedelta(0) for half_life in self.half_lives):
            raise ValueError("half_lives must be one or more positive durations")
        if self.min_trades < 1:
            raise ValueError("min_trades must be >= 1")
        if self.sample_interval <= timedelta(0):
            raise ValueError("sample_interval must be > 0")


@dataclass(frozen=True, slots=True)
class FairValue:
    """``supported`` is whether trades back the price, which is otherwise the middle of the book's band."""
    price: float
    supported: bool
    low: float | None = None
    high: float | None = None
    readings: tuple[float, ...] = ()

    @property
    def dispersion(self) -> float:
        """The range of the readings as a share of the price."""
        return (max(self.readings) - min(self.readings)) / self.price if self.readings else 0.0


@dataclass(slots=True)
class _Trade:
    at: datetime
    price: float
    quantity: float


@dataclass(slots=True)
class _Evidence:
    trades: list[_Trade] = field(default_factory=list)
    band: deque[tuple[datetime, float | None, float | None]] = field(default_factory=deque)
    trade_ids: OrderedDict[str, datetime] = field(default_factory=OrderedDict)
    # Seconds since the first trade, prices and quantity weights, rebuilt after the trades change.
    columns: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
    medians: dict[timedelta, tuple[int, int, float]] = field(default_factory=dict)
    cached: tuple[int, FairValue | None] | None = None


class FairValueMarks:
    """
    A mark for markets that trade rarely: the median of the last price and of quantity-weighted median
    prices over each half-life, each held between the prices where ``depth`` is bid and offered.
    """

    def __init__(self, config: FairValueConfig) -> None:
        self.config = config
        self._evidence: dict[str, _Evidence] = {}

    # ----- Evidence ----- #

    def observe(self, event: OrderBook | PublicTrade) -> None:
        if isinstance(event, PublicTrade):
            self._observe_trade(event)
        else:
            self._observe_book(event)

    def _observe_trade(self, trade: PublicTrade) -> None:
        evidence = self._evidence.setdefault(trade.symbol, _Evidence())
        if trade.trade_id is not None:
            if trade.trade_id in evidence.trade_ids:
                return
            evidence.trade_ids[trade.trade_id] = trade.time_stamp

        at, price, quantity = trade.time_stamp, float(trade.price), float(trade.quantity)
        trades = evidence.trades
        last = trades[-1] if trades else None
        if last is not None and at < last.at:
            insort(trades, _Trade(at, price, quantity), key=_traded_at)
        elif (
            last is not None
            and math.isclose(last.price, price, rel_tol=0.0, abs_tol=1e-9)
            and at - last.at <= self.config.merge_within
        ):
            last.quantity += quantity
        else:
            trades.append(_Trade(at, price, quantity))

        cutoff = at - self.config.history
        while len(trades) > self.config.min_trades and trades[0].at < cutoff:
            del trades[0]
        while evidence.trade_ids and next(iter(evidence.trade_ids.values())) < cutoff:
            evidence.trade_ids.popitem(last=False)
        evidence.columns = evidence.cached = None
        evidence.medians.clear()

    def _observe_book(self, book: OrderBook) -> None:
        evidence = self._evidence.setdefault(book.symbol, _Evidence())
        band, at = evidence.band, book.time_stamp
        if band and at - band[-1][0] < self.config.sample_interval:
            return
        bid = price_at_depth(book.bids, self.config.depth)
        ask = price_at_depth(book.asks, self.config.depth)
        if bid is not None and ask is not None and ask <= bid:
            return
        band.append((at, bid, ask))
        while band[0][0] < at - self.config.band_window:
            band.popleft()
        evidence.cached = None

    # ----- Estimate ----- #

    def price(
        self,
        event: OrderBook | PublicTrade,
        at: datetime,
        *,
        previous_mark: float | None,
        position_quantity: float,
    ) -> float | None:
        value = self.estimate(event.symbol, at)
        return None if value is None else value.price

    def estimate(self, symbol: str, at: datetime) -> FairValue | None:
        evidence = self._evidence.get(symbol)
        if evidence is None:
            return None
        # Between events only the windows move, so an estimate stands for one sample interval.
        stamp = at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)
        interval = int(stamp.timestamp() // self.config.sample_interval.total_seconds())
        if evidence.cached is None or evidence.cached[0] != interval:
            evidence.cached = (interval, self._estimate(evidence, at))
        return evidence.cached[1]

    def _estimate(self, evidence: _Evidence, at: datetime) -> FairValue | None:
        low, high = self._band(evidence, at)
        trades = evidence.trades
        first = bisect_left(trades, at - self.config.history, key=_traded_at)
        end = bisect_right(trades, at, key=_traded_at)
        if first >= end:
            if low is None or high is None:
                return None
            return FairValue((low + high) / 2.0, False, low, high)
        readings = (
            trades[end - 1].price,
            *(self._reading(evidence, first, end, at, half_life) for half_life in self.config.half_lives),
        )
        held = tuple(_clamp(reading, low, high) for reading in readings)
        return FairValue(median(held), True, low, high, held)

    def _reading(self, evidence: _Evidence, first: int, end: int, at: datetime, half_life: timedelta) -> float:
        recent = bisect_left(evidence.trades, at - _HORIZON_HALF_LIVES * half_life, first, end, key=_traded_at)
        start = max(first, min(recent, end - self.config.min_trades))
        if start < recent:
            return self._weighted_median(evidence, start, end, at, half_life)
        # Recent trades all decay alike, so their median stays what it was at the last trade.
        kept = evidence.medians.get(half_life)
        if kept is None or kept[:2] != (start, end):
            value = self._weighted_median(evidence, start, end, evidence.trades[end - 1].at, half_life)
            kept = evidence.medians[half_life] = (start, end, value)
        return kept[2]

    def _weighted_median(self, evidence: _Evidence, start: int, end: int, at: datetime, half_life: timedelta) -> float:
        if evidence.columns is None:
            started = evidence.trades[0].at
            evidence.columns = (
                np.array([(trade.at - started).total_seconds() for trade in evidence.trades]),
                np.array([trade.price for trade in evidence.trades]),
                np.array([trade.quantity ** self.config.quantity_exponent for trade in evidence.trades]),
            )
        seconds, prices, bases = (column[start:end] for column in evidence.columns)
        now = (at - evidence.trades[0].at).total_seconds()

        weights = bases * 0.5 ** ((now - seconds) / half_life.total_seconds())
        latest = slice(max(0, len(weights) - self.config.min_trades), None)
        weights[latest] = np.maximum(weights[latest], _OLD_WEIGHT * bases[latest])
        order = np.argsort(prices, kind="stable")
        running = np.cumsum(weights[order])
        return float(prices[order][np.searchsorted(running, 0.5 * running[-1])])

    def _band(self, evidence: _Evidence, at: datetime) -> tuple[float | None, float | None]:
        samples = [sample for sample in evidence.band if at - self.config.band_window <= sample[0] <= at]
        bids = [bid for _, bid, _ in samples if bid is not None]
        asks = [ask for _, _, ask in samples if ask is not None]
        low = median(bids) if bids else None
        high = median(asks) if asks else None
        if low is not None and high is not None and high <= low:
            return None, None
        return low, high

    # ----- Persistence ----- #

    def to_dict(self) -> dict[str, Any]:
        return {
            symbol: {
                "trades": [[trade.at.isoformat(), trade.price, trade.quantity] for trade in evidence.trades],
                "band": [[at.isoformat(), bid, ask] for at, bid, ask in evidence.band],
                "trade_ids": [[trade_id, at.isoformat()] for trade_id, at in evidence.trade_ids.items()],
            }
            for symbol, evidence in self._evidence.items()
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], config: FairValueConfig) -> "FairValueMarks":
        marks = cls(config)
        for symbol, saved in payload.items():
            marks._evidence[symbol] = _Evidence(
                trades=[_Trade(datetime.fromisoformat(at), price, size) for at, price, size in saved["trades"]],
                band=deque((datetime.fromisoformat(at), bid, ask) for at, bid, ask in saved["band"]),
                trade_ids=OrderedDict((trade_id, datetime.fromisoformat(at)) for trade_id, at in saved["trade_ids"]),
            )
        return marks


def _clamp(value: float, low: float | None, high: float | None) -> float:
    if low is not None and value < low:
        value = low
    if high is not None and value > high:
        value = high
    return value
