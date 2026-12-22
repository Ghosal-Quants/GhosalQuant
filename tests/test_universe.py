from datetime import datetime, timedelta, timezone

import pytest

from ghosalquant.core.universe import Listing, ListingCheck, RecordedListings, Universe, UnservedSymbol

T0 = datetime(2026, 1, 5, 14, 30, tzinfo=timezone.utc)


def test_a_new_symbol_is_announced_once_with_its_kind_and_terms():
    universe = Universe([Listing("AAA", T0)])
    heard = []
    universe.subscribe(heard.append)

    bond = Listing("BND1", T0 + timedelta(minutes=5), kind="bond", terms={"face": 100})
    assert universe.add(bond) is True
    assert universe.add(Listing("BND1", T0 + timedelta(minutes=6), kind="bond")) is False
    assert universe.add(Listing("AAA", T0)) is False

    assert heard == [bond]
    assert universe.symbols == ("AAA", "BND1")
    assert "BND1" in universe and "ZZZ" not in universe
    assert universe.listing("BND1") == bond
    assert universe.listing("AAA").kind == "equity"


def test_every_listener_hears_an_addition_before_the_first_error_is_raised():
    universe = Universe()
    heard = []

    def broken(_):
        raise RuntimeError("boom")

    universe.subscribe(broken)
    universe.subscribe(lambda listing: heard.append(listing.symbol))
    with pytest.raises(RuntimeError):
        universe.add(Listing("AAA", T0))
    assert heard == ["AAA"]
    assert universe.symbols == ("AAA",)


def test_recorded_listings_are_released_in_time_order_as_a_replay_reaches_them():
    late, early = Listing("LATE", T0 + timedelta(hours=2)), Listing("EARLY", T0 + timedelta(hours=1))
    recorded = RecordedListings([late, early])

    assert recorded.due(T0) == []
    assert recorded.due(T0 + timedelta(hours=1)) == [early]
    assert recorded.due(T0 + timedelta(hours=1)) == []
    assert recorded.next_at == late.at
    assert recorded.due(T0 + timedelta(hours=3)) == [late]
    assert recorded.next_at is None


def test_a_listing_needs_an_aware_time():
    with pytest.raises(ValueError):
        Listing("AAA", datetime(2026, 1, 5))


class _Source:
    def __init__(self, kinds):
        self.kinds = set(kinds)
        self.tracked = []

    def serves(self, listing):
        return listing.kind in self.kinds

    def track(self, listing):
        self.tracked.append(listing.symbol)


def test_a_symbol_no_data_source_serves_is_refused():
    with pytest.raises(UnservedSymbol):
        Universe([Listing("BND1", T0, kind="bond")], sources=[_Source({"equity"})])
    universe = Universe([Listing("AAA", T0)], sources=[_Source({"equity"})])
    with pytest.raises(UnservedSymbol):
        universe.add(Listing("BND1", T0, kind="bond"))
    assert universe.symbols == ("AAA",)


def test_sources_that_track_follow_each_addition():
    stocks, bonds = _Source({"equity"}), _Source({"bond"})
    universe = Universe([Listing("AAA", T0)], sources=[stocks, bonds])
    universe.add(Listing("BBB", T0))
    universe.add(Listing("BND1", T0, kind="bond"))
    assert (stocks.tracked, bonds.tracked) == (["BBB"], ["BND1"])


def test_the_config_seeds_the_universe_with_each_contracts_kind():
    from ghosalquant.core.contracts import Contract, ContractRegistry
    from ghosalquant.util.config import SystemConfig

    class _Cfg:
        system = SystemConfig(symbols=["AAA", "AAA   260116C00100000"])

    contracts = ContractRegistry([Contract.from_occ("AAA   260116C00100000")])
    universe = Universe.from_config(_Cfg(), at=T0, contracts=contracts)
    assert universe.symbols == ("AAA", "AAA   260116C00100000")
    assert [universe.listing(s).kind for s in universe.symbols] == ["equity", "option"]
    assert universe.listing("AAA   260116C00100000").terms == contracts.get("AAA   260116C00100000")


def test_a_listing_check_adds_what_the_admission_rule_accepts():
    universe = Universe([Listing("AAA", T0)])
    offered = [Listing("AAA", T0), Listing("NEW", T0), Listing("SKIP", T0)]
    check = ListingCheck(
        universe,
        lambda: offered,
        admit=lambda listing: None if listing.symbol == "SKIP" else listing,
        interval_seconds=60.0,
    )
    assert [listing.symbol for listing in check.run_once()] == ["NEW"]
    assert check.run_once() == []
    assert universe.symbols == ("AAA", "NEW")


def test_a_selection_follows_the_universe_as_symbols_join() -> None:
    universe = Universe([Listing("AAA", T0)])
    equities = universe.select(lambda listing: listing.kind == "equity")
    options = universe.select(lambda listing: listing.kind == "option")
    universe.add(Listing("BBB", T0, kind="option"))
    universe.add(Listing("CCC", T0))
    assert sorted(equities) == ["AAA", "CCC"] and "BBB" not in equities and len(equities) == 2
    assert set(options) == {"BBB"} and equities | options == {"AAA", "BBB", "CCC"}


def test_a_mapping_follows_the_universe_and_leaves_out_symbols_without_a_value() -> None:
    universe = Universe([Listing("AAA", T0, terms=1.0)])
    terms = universe.mapping(lambda listing: listing.terms)
    universe.add(Listing("BBB", T0))
    universe.add(Listing("CCC", T0, terms=3.0))
    assert dict(terms) == {"AAA": 1.0, "CCC": 3.0} and terms.get("BBB") is None and "BBB" not in terms
