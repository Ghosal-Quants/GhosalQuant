"""The symbols a run trades. Live, it grows as new symbols list; a replay grows it at the times they listed."""

import asyncio
from bisect import insort
from collections.abc import Iterator, Mapping, Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable, Protocol, runtime_checkable

from .contracts import ContractRegistry


@dataclass(frozen=True, slots=True)
class Listing:
    """A symbol that joined at ``at``. ``terms`` is whatever the venue says the instrument is."""

    symbol: str
    at: datetime
    kind: str = "equity"
    terms: Any = None

    def __post_init__(self) -> None:
        if self.at.tzinfo is None:
            raise ValueError(f"listing time for {self.symbol} must be timezone-aware")


class UnservedSymbol(ValueError):
    """A symbol none of the universe's data sources can feed."""


@runtime_checkable
class SymbolSource(Protocol):
    """A data source that must serve each symbol. If it has ``track``, it is told about each symbol that joins."""

    def serves(self, listing: Listing) -> bool: ...


class Universe:
    """Symbols only join, so a delisted position is still managed. Without ``sources``, any symbol is accepted."""

    def __init__(self, listings: Iterable[Listing] = (), *, sources: Iterable[SymbolSource] = ()) -> None:
        self._by_symbol: dict[str, Listing] = {}
        self._listeners: list[Callable[[Listing], None]] = []
        self._sources = tuple(sources)
        for listing in listings:
            if listing.symbol not in self._by_symbol:
                self._check_served(listing)
                self._by_symbol[listing.symbol] = listing

    @classmethod
    def from_config(
        cls,
        config: Any,
        *,
        at: datetime,
        contracts: ContractRegistry | None = None,
        sources: Iterable[SymbolSource] = (),
    ) -> "Universe":
        """The config's ``SYSTEM.symbols``, each with its registered contract as its terms."""
        contracts = contracts or ContractRegistry()
        listings = []
        for symbol in config.system.symbols:
            contract = contracts.get(symbol)
            kind = "option" if contract.right is not None else "equity"
            listings.append(Listing(symbol, at, kind=kind, terms=contract))
        return cls(listings, sources=sources)

    def _check_served(self, listing: Listing) -> None:
        if self._sources and not any(source.serves(listing) for source in self._sources):
            raise UnservedSymbol(f"no data source serves {listing.symbol} ({listing.kind})")

    @property
    def symbols(self) -> tuple[str, ...]:
        return tuple(self._by_symbol)

    def __contains__(self, symbol: str) -> bool:
        return symbol in self._by_symbol

    def listing(self, symbol: str) -> Listing:
        return self._by_symbol[symbol]

    def subscribe(self, listener: Callable[[Listing], None]) -> None:
        self._listeners.append(listener)

    def select(self, predicate: Callable[[Listing], bool]) -> "UniverseSelection":
        """The symbols ``predicate`` admits, kept current as symbols join."""
        return UniverseSelection(self, predicate)

    def mapping(self, value: Callable[[Listing], Any]) -> "UniverseMapping":
        """Each symbol's ``value``, kept current as symbols join; a symbol whose value is None is left out."""
        return UniverseMapping(self, value)

    def add(self, listing: Listing) -> bool:
        """Add a new symbol and tell every listener. The first listener error is raised after all have run."""
        if listing.symbol in self._by_symbol:
            return False
        self._check_served(listing)
        self._by_symbol[listing.symbol] = listing
        trackers = [
            source.track for source in self._sources if hasattr(source, "track") and source.serves(listing)
        ]
        error: Exception | None = None
        for listener in (*trackers, *self._listeners):
            try:
                listener(listing)
            except Exception as exc:  # noqa: BLE001 - raised after the other listeners have heard
                error = error or exc
        if error is not None:
            raise error
        return True


class UniverseSelection(AbstractSet[str]):
    def __init__(self, universe: Universe, predicate: Callable[[Listing], bool]) -> None:
        self._universe = universe
        self._predicate = predicate

    @classmethod
    def _from_iterable(cls, symbols: Iterable[str]) -> frozenset[str]:
        return frozenset(symbols)

    def __contains__(self, symbol: object) -> bool:
        return symbol in self._universe and self._predicate(self._universe.listing(symbol))

    def __iter__(self) -> Iterator[str]:
        return (symbol for symbol in self._universe.symbols if self._predicate(self._universe.listing(symbol)))

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __repr__(self) -> str:
        return f"UniverseSelection({sorted(self)!r})"


class UniverseMapping(Mapping[str, Any]):
    def __init__(self, universe: Universe, value: Callable[[Listing], Any]) -> None:
        self._universe = universe
        self._value = value

    def __getitem__(self, symbol: str) -> Any:
        found = self._value(self._universe.listing(symbol)) if symbol in self._universe else None
        if found is None:
            raise KeyError(symbol)
        return found

    def __iter__(self) -> Iterator[str]:
        return (symbol for symbol in self._universe.symbols if self._value(self._universe.listing(symbol)) is not None)

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __repr__(self) -> str:
        return f"UniverseMapping({dict(self)!r})"


class RecordedListings:
    """Listings recorded during a live run, handed back as a replay's clock passes their times."""

    def __init__(self, listings: Iterable[Listing]) -> None:
        self._pending: list[tuple[datetime, int, Listing]] = []
        for index, listing in enumerate(listings):
            insort(self._pending, (listing.at, index, listing))
        self._pending.reverse()

    @property
    def next_at(self) -> datetime | None:
        return self._pending[-1][0] if self._pending else None

    def due(self, at: datetime) -> list[Listing]:
        released = []
        while self._pending and self._pending[-1][0] <= at:
            released.append(self._pending.pop()[2])
        return released


class ListingCheck:
    """Checks a venue's listings every ``interval_seconds`` and adds each listing ``admit`` returns."""

    def __init__(
        self,
        universe: Universe,
        listings: Callable[[], Iterable[Listing]],
        *,
        admit: Callable[[Listing], Listing | None] = lambda listing: listing,
        interval_seconds: float,
    ) -> None:
        self.universe = universe
        self._listings = listings
        self._admit = admit
        self.interval_seconds = float(interval_seconds)

    def run_once(self) -> list[Listing]:
        added = []
        for offered in self._listings():
            if offered.symbol in self.universe:
                continue
            listing = self._admit(offered)
            if listing is not None and self.universe.add(listing):
                added.append(listing)
        return added

    async def run(self) -> None:
        while True:
            await asyncio.to_thread(self.run_once)
            await asyncio.sleep(self.interval_seconds)
