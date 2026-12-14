from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from typing import Any, AsyncIterable, Callable, Iterable, Iterator, Mapping
import heapq

from ..core.types import SourceEvent
from ..recording.events import (
    BAR_KIND,
    DATA_KIND,
    ORDER_BOOK_KIND,
    PUBLIC_TRADE_KIND,
    data_point_from_record,
    event_time_from_record,
    market_event_from_record,
    order_book_from_record,
)
from ..recording.intervals import (
    INTERVAL_COUNT_COLUMN,
    INTERVAL_FIRST_COLUMN,
    INTERVAL_LAST_COLUMN,
    INTERVAL_OFFSETS_US_COLUMN,
    INTERVAL_SECONDS_COLUMN,
    iter_rehydrated_records,
)
from ..recording.recorder import (
    DATA_DIRECTORY,
    BarRecorder,
    MarketEventRecorder,
    OrderBookRecorder,
    PublicTradeRecorder,
)
from ..recording.storage import discover_logical_streams, iter_stream_records, read_checkpoint
from .datasource_base import DataSource
from .merge import merge_datasources

_STREAM_NAMES = {
    ORDER_BOOK_KIND: OrderBookRecorder.stream_name,
    PUBLIC_TRADE_KIND: PublicTradeRecorder.stream_name,
    BAR_KIND: BarRecorder.stream_name,
}

RECORDED_KINDS = (*_STREAM_NAMES, DATA_KIND)


class RecordingDataSource(DataSource):
    """
    Record a live stream on its way through, without changing what the strategy sees.

    The same events are yielded in the same order. The recording is closed when the stream ends
    or the consumer stops iterating.
    """

    def __init__(self, source: DataSource, output_dir: str | Path, **recorder_options: Any) -> None:
        self._source = source
        self.recorder = MarketEventRecorder(output_dir, **recorder_options)

    async def __aiter__(self) -> AsyncIterable[SourceEvent]:
        try:
            async for event in self._source:
                self.recorder.record(event)
                yield event
        finally:
            self.recorder.close()


class RecordedDataSource(DataSource):
    """
    Replay a recording as a time-ordered stream of market events and data points.

    The recorded streams are merged, narrowed by ``kinds``, ``datasets``, ``symbols``, ``start`` and
    ``end``. ``symbols`` narrows every kind; to replay some instruments with all of a dataset, merge
    two recorded sources.

    Books are stored only when they change, but the repeats are replayed by default, so a strategy
    is woken as often as it was live — one reacting to a stale book needs those ticks to notice.
    Pass ``rehydrate_unchanged=False`` for the changes only. Data points come back the same way, at
    the exact times they were observed, so a feed that stopped and came back unchanged replays with
    the same gap.

    A replay drives a strategy the same way the live session did, except that a reconstructed
    observation reports ``sequence`` as ``None``: reusing the last number would break a gap check.
    Prints replay when they traded, so run it with ``ExecutionSystem(replay_observed_at=True)``.
    """

    def __init__(
        self,
        recording_dir: str | Path,
        *,
        kinds: Iterable[str] | None = None,
        datasets: Iterable[str] | None = None,
        symbols: Iterable[str] | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        rehydrate_unchanged: bool = True,
    ) -> None:
        self.recording_dir = Path(recording_dir)
        self.kinds = tuple(kinds) if kinds is not None else RECORDED_KINDS
        self.datasets = frozenset(datasets) if datasets is not None else None
        self.symbols = frozenset(symbols) if symbols is not None else None
        self.start = start
        self.end = end
        self.rehydrate_unchanged = rehydrate_unchanged

        unknown = set(self.kinds) - set(RECORDED_KINDS)
        if unknown:
            raise ValueError(f"Unknown recorded kinds: {sorted(unknown)}")

    def stream_path(self, kind: str) -> Path:
        if kind == DATA_KIND:
            raise ValueError("Each dataset is a stream of its own; use dataset_path")
        return self.recording_dir / f"{_STREAM_NAMES[kind]}.jsonl"

    def dataset_path(self, dataset: str) -> Path:
        return self.recording_dir / DATA_DIRECTORY / f"{dataset}.jsonl"

    def recorded_datasets(self) -> tuple[str, ...]:
        """The datasets the recording holds, narrowed by ``datasets``."""
        directory = self.recording_dir / DATA_DIRECTORY
        if not directory.is_dir():
            return ()
        recorded = {path.stem for path in discover_logical_streams(directory) if path.parent == directory}
        if self.datasets is not None:
            recorded &= self.datasets
        return tuple(sorted(recorded))

    def recorded_symbols(self, kind: str) -> tuple[str, ...]:
        """The symbols a recorded stream holds, from its checkpoint where one survived."""
        if kind == DATA_KIND:
            recorded = set().union(*(_symbols_in(self.dataset_path(name)) for name in self.recorded_datasets()))
        else:
            recorded = _symbols_in(self.stream_path(kind))
        if self.symbols is not None:
            recorded &= set(self.symbols)
        return tuple(sorted(recorded))

    async def __aiter__(self) -> AsyncIterable[SourceEvent]:
        sources = [source for kind in self.kinds for source in self._sources_for(kind)]
        if not sources:
            return
        async for event in merge_datasources(*sources):
            yield event

    def _sources_for(self, kind: str) -> list[DataSource]:
        if kind == DATA_KIND:
            return [
                source
                for dataset in self.recorded_datasets()
                for source in self._stream(self.dataset_path(dataset), _DATA_POINTS)
            ]
        return self._stream(self.stream_path(kind), _BOOKS if kind == ORDER_BOOK_KIND else None)

    def _stream(self, path: Path, states: "_States | None") -> list[DataSource]:
        if not path.is_file() and not path.with_suffix(".segments").is_dir():
            return []
        if states is None or not self.rehydrate_unchanged:
            return [_RecordedStream(self, path, symbols=self.symbols)]
        intervals = _interval_index(path)
        return [_RecordedStream(self, path, symbols=self.symbols, intervals=intervals, states=states)]


class _States:
    """How a stream of change-only records becomes events: built once per record, retimed per repeat."""

    __slots__ = ("build", "retime")

    def __init__(
        self,
        build: Callable[[Mapping[str, Any]], SourceEvent],
        retime: Callable[[SourceEvent, datetime], SourceEvent],
    ) -> None:
        self.build = build
        self.retime = retime


_BOOKS = _States(order_book_from_record, lambda book, at: book.replace(time_stamp=at, sequence=None))
_DATA_POINTS = _States(data_point_from_record, lambda point, at: replace(point, time_stamp=at))


class _RecordedStream(DataSource):
    def __init__(
        self,
        owner: RecordedDataSource,
        path: Path,
        *,
        symbols: frozenset[str] | None,
        intervals: Mapping[int, Mapping[str, Any]] | None = None,
        states: _States | None = None,
    ) -> None:
        self._owner = owner
        self._path = path
        self._symbols = symbols
        self._intervals = intervals
        self._states = states

    async def __aiter__(self) -> AsyncIterable[SourceEvent]:
        if self._intervals is None:
            events = map(market_event_from_record, self._rows_by_event_time())
        else:
            events = self._rehydrated()
        for event in events:
            if not _within(event.time_stamp, self._owner.start, self._owner.end):
                continue
            yield event

    def _rows(self) -> Iterator[dict[str, Any]]:
        for row in iter_stream_records(self._path):
            if self._symbols is None or str(row.get("symbol")) in self._symbols:
                yield row

    def _rows_by_event_time(self) -> Iterator[dict[str, Any]]:
        """The rows in event order. A print reported late was recorded after events that followed it."""
        delay = _longest_delay(self._rows())
        held: list[tuple[datetime, int, dict[str, Any]]] = []
        latest: datetime | None = None
        for index, row in enumerate(self._rows()):
            at = _as_utc(event_time_from_record(row))
            latest = at if latest is None else max(latest, at)
            heapq.heappush(held, (at, index, row))
            while held and held[0][0] <= latest - delay:
                yield heapq.heappop(held)[2]
        while held:
            yield heapq.heappop(held)[2]

    def _rehydrated(self) -> Iterator[SourceEvent]:
        """
        Expand every record's repeats in one pass, in time order.

        One symbol's repeats run past other symbols' records, so expansions have to interleave.
        Each record becomes a cursor holding one event at a time, ordered in a heap by observation
        time; reading a record at ``t`` releases everything before ``t``, since nothing later can
        be older than the record it belongs to. The heap therefore holds one event per symbol in
        flight, not the expanded timeline. Ties go to whichever symbol appeared first.
        """
        heap: list[tuple[datetime, int, int, SourceEvent, Iterator[tuple[datetime, SourceEvent]]]] = []
        ranks: dict[str, int] = {}
        sequence = count()

        def advance(cursor: Iterator[tuple[datetime, SourceEvent]]) -> None:
            observation = next(cursor, None)
            if observation is not None:
                observed_at, event = observation
                rank = ranks.setdefault(event.symbol, len(ranks))
                heapq.heappush(heap, (observed_at, rank, next(sequence), event, cursor))

        def release(until: datetime | None) -> Iterator[SourceEvent]:
            while heap and (until is None or heap[0][0] < until):
                *_, event, cursor = heapq.heappop(heap)
                yield event
                advance(cursor)

        for record in self._rows():
            yield from release(_record_time(record))
            interval = self._intervals.get(int(record.get("event_index") or 0))
            expanded = record if interval is None else dict(record) | dict(interval)
            advance(_observations(expanded, self._states))
        yield from release(None)


def _observations(record: Mapping[str, Any], states: _States) -> Iterator[tuple[datetime, SourceEvent]]:
    """The record's event at each time it was observed. Its state never changes, so it is built once."""
    event: SourceEvent | None = None
    for row in iter_rehydrated_records([record]):
        if event is None:
            event = states.build(row)
        else:
            event = states.retime(event, event_time_from_record(row))
        yield _as_utc(row["observed_at"]), event


def _state_path(path: Path) -> Path:
    return path.with_name(f"{path.stem}_state.json")


def _symbols_in(path: Path) -> set[str]:
    recorded = set(read_checkpoint(_state_path(path)).get("records_by_symbol") or ())
    if not recorded:
        recorded = {str(row.get("symbol")) for row in iter_stream_records(path) if row.get("symbol")}
    return recorded


def _longest_delay(rows: Iterable[Mapping[str, Any]]) -> timedelta:
    """The furthest a row goes back in time from one before it."""
    delay = timedelta(0)
    latest: datetime | None = None
    for row in rows:
        at = _as_utc(event_time_from_record(row))
        latest = at if latest is None else max(latest, at)
        delay = max(delay, latest - at)
    return delay


def _interval_index(path: Path) -> dict[int, dict[str, Any]]:
    """
    How long each recorded state stood, keyed by the record it belongs to.

    A record carries the interval of the one before it, so an interval is only known once that
    symbol's next record arrives — hence this pass before replaying. Each symbol's last interval
    is still open and comes from the checkpoint. Only intervals that repeat are kept.
    """
    index: dict[int, dict[str, Any]] = {}

    def remember(interval: Any) -> None:
        if not isinstance(interval, Mapping):
            return
        event_index = int(interval.get("event_index") or 0)
        if event_index and int(interval.get(INTERVAL_COUNT_COLUMN) or 1) > 1:
            index.setdefault(event_index, _interval_columns(interval))

    for row in iter_stream_records(path):
        remember(row.get("previous_snapshot_interval"))

    state = read_checkpoint(_state_path(path))
    for interval in (state.get("interval_by_symbol") or {}).values():
        remember(interval)
    return index


def _record_time(row: Mapping[str, Any]) -> datetime | None:
    value = row.get("observed_at") or row.get("time_stamp")
    if isinstance(value, datetime):
        return _as_utc(value)
    if value is None:
        return None
    try:
        return _as_utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except ValueError:
        return None


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _interval_columns(interval: Mapping[str, Any]) -> dict[str, Any]:
    return {
        column: interval.get(column)
        for column in (
            INTERVAL_FIRST_COLUMN,
            INTERVAL_LAST_COLUMN,
            INTERVAL_COUNT_COLUMN,
            INTERVAL_SECONDS_COLUMN,
            INTERVAL_OFFSETS_US_COLUMN,
        )
        if column in interval
    }


def _within(value: datetime, start: datetime | None, end: datetime | None) -> bool:
    if start is not None and _comparable(value, start) < _comparable(start, value):
        return False
    return end is None or _comparable(value, end) <= _comparable(end, value)


def _comparable(value: datetime, other: datetime) -> datetime:
    if (value.tzinfo is None) == (other.tzinfo is None):
        return value
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
