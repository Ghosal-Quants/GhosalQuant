from array import array
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from typing import Any, AsyncIterable, Iterable, Iterator, Mapping
import heapq

from ..core.types import OrderBook, SourceEvent
from ..recording.events import (
    BAR_KIND,
    DATA_KIND,
    ORDER_BOOK_KIND,
    PUBLIC_TRADE_KIND,
    RecordFormatError,
    data_point_from_record,
    event_time_from_record,
    market_event_from_record,
    order_book_from_record,
)
from ..recording.intervals import (
    INTERVAL_COUNT_COLUMN,
    INTERVAL_FIRST_COLUMN,
    INTERVAL_FIRST_TIME_INDEX_COLUMN,
    INTERVAL_LAST_COLUMN,
    INTERVAL_OFFSETS_US_COLUMN,
    INTERVAL_SECONDS_COLUMN,
    iter_rehydrated_records,
)
from ..recording.recorder import (
    DATA_DIRECTORY,
    TIMES_DIRECTORY,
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
    Replay a recording as one time-ordered stream, with the unchanged repeats put back at the times
    they were seen. Prints replay when they traded, so run it with ``replay_observed_at=True``.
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
        if isinstance(datasets, str):
            raise TypeError("datasets takes a list of dataset names")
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

    def _stream(self, path: Path, states: "_Books | None") -> list[DataSource]:
        if not path.is_file() and not path.with_suffix(".segments").is_dir():
            return []
        if states is None or not self.rehydrate_unchanged:
            return [_RecordedStream(self, path, symbols=self.symbols)]
        intervals = _interval_index(path)
        if states is _DATA_POINTS:
            times = _DatasetTimes(path.parent / TIMES_DIRECTORY / path.name)
            for event_index, interval in times.ended.items():
                intervals.setdefault(event_index, interval)
            states = _DataPoints(times)
        return [_RecordedStream(self, path, symbols=self.symbols, intervals=intervals, states=states)]


class _Books:
    """A book stands until the next record; its repeats are rebuilt from the interval's cadence or offsets."""

    by_symbol = False

    def observations(self, record: Mapping[str, Any]) -> Iterator[tuple[datetime, SourceEvent]]:
        book: OrderBook | None = None
        for row in iter_rehydrated_records([record]):
            if book is None:
                book = order_book_from_record(row)
            else:
                book = book.replace(time_stamp=event_time_from_record(row), sequence=None)
            yield _as_utc(row["observed_at"]), book


class _DataPoints:
    """A data point's repeats are the entries of its dataset's times stream its interval covers."""

    by_symbol = True

    def __init__(self, times: "_DatasetTimes") -> None:
        self._times = times

    def observations(self, record: Mapping[str, Any]) -> Iterator[tuple[datetime, SourceEvent]]:
        point = data_point_from_record(record)
        yield _as_utc(point.time_stamp), point
        first = int(record.get(INTERVAL_FIRST_TIME_INDEX_COLUMN) or 0)
        if first < 1:
            return
        for index in range(first + 1, first + int(record.get(INTERVAL_COUNT_COLUMN) or 1)):
            at = self._times.at(index)
            if at is not None:
                yield _as_utc(at), replace(point, time_stamp=at)


class _DatasetTimes:
    """Every time a dataset was observed, eight bytes each, and the intervals written as they ended."""

    def __init__(self, path: Path) -> None:
        self._micros = array("q")
        self._first_index = 1
        self._aware: bool | None = None
        self.ended: dict[int, dict[str, Any]] = {}
        for row in iter_stream_records(path):
            index = int(row.get("time_index") or 0)
            at = event_time_from_record(row)
            if self._aware is None:
                self._aware, self._first_index = at.tzinfo is not None, index
            elif self._aware != (at.tzinfo is not None):
                raise RecordFormatError(f"{path} mixes naive and aware times")
            while self._first_index + len(self._micros) < index:
                self._micros.append(_MISSING)
            if self._first_index + len(self._micros) == index:
                self._micros.append((at - self._epoch) // _MICROSECOND)
            for interval in row.get("ended") or ():
                if isinstance(interval, Mapping) and int(interval.get(INTERVAL_COUNT_COLUMN) or 1) > 1:
                    self.ended[int(interval.get("event_index") or 0)] = _interval_columns(interval)

    @property
    def _epoch(self) -> datetime:
        return _EPOCH_UTC if self._aware else _EPOCH_NAIVE

    def at(self, index: int) -> datetime | None:
        position = index - self._first_index
        if not 0 <= position < len(self._micros) or self._micros[position] == _MISSING:
            return None
        return self._epoch + timedelta(microseconds=self._micros[position])


_BOOKS = _Books()
_DATA_POINTS = object()
_MISSING = -(2**63)
_MICROSECOND = timedelta(microseconds=1)
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_EPOCH_NAIVE = datetime(1970, 1, 1)


class _RecordedStream(DataSource):
    def __init__(
        self,
        owner: RecordedDataSource,
        path: Path,
        *,
        symbols: frozenset[str] | None,
        intervals: Mapping[int, Mapping[str, Any]] | None = None,
        states: _Books | _DataPoints | None = None,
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
        Expand every record's repeats in time order, in one pass. A heap holds one pending event per
        symbol, and reading a record at ``t`` releases everything before ``t``.
        """
        heap: list[tuple[datetime, int, int, SourceEvent, Iterator[tuple[datetime, SourceEvent]]]] = []
        ranks: dict[str, int] = {}
        by_symbol = self._states.by_symbol
        sequence = count()

        def advance(cursor: Iterator[tuple[datetime, SourceEvent]]) -> None:
            observation = next(cursor, None)
            if observation is not None:
                observed_at, event = observation
                rank = event.symbol if by_symbol else ranks.setdefault(event.symbol, len(ranks))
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
            advance(self._states.observations(expanded))
        yield from release(None)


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
    How long each recorded state stood, keyed by its record. A record carries the interval before
    it, and each symbol's last interval, still open, comes from the checkpoint.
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
            INTERVAL_FIRST_TIME_INDEX_COLUMN,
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
