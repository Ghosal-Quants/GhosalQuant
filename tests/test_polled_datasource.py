import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest

from ghosalquant.data_layer import polled_datasource
from ghosalquant.data_layer.polled_datasource import PolledDataSource

T1 = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
EVERY = timedelta(seconds=10)


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)


@pytest.fixture
def fake_time(monkeypatch) -> FakeTime:
    fake = FakeTime()
    monkeypatch.setattr(polled_datasource, "_monotonic", fake.monotonic)
    monkeypatch.setattr(polled_datasource, "_sleep", fake.sleep)
    return fake


def _take(source: PolledDataSource, count: int) -> list:
    async def main():
        points = []
        async for point in source:
            points.append(point)
            if len(points) == count:
                break
        return points

    return asyncio.run(main())


def test_a_poll_yields_one_point_per_symbol_stamped_when_fetch_returned(fake_time):
    log = []

    async def fetch():
        log.append("fetched")
        return {"ACME": {"balance": 1.0}, "BETA": {"balance": 2.0}}

    def clock():
        log.append("clock")
        return T1

    points = _take(PolledDataSource("firm_balances", fetch, every=EVERY, clock=clock), 2)

    assert log == ["fetched", "clock"]
    assert [(p.symbol, p.time_stamp, p.dataset) for p in points] == [
        ("ACME", T1, "firm_balances"),
        ("BETA", T1, "firm_balances"),
    ]


def test_a_poll_yields_its_points_in_symbol_order(fake_time):
    def fetch():
        return {"PEAR": {"price": 2.0}, "APPLE": {"price": 1.0}, "FIG": {"price": 3.0}}

    points = _take(PolledDataSource("item_prices", fetch, every=EVERY), 3)

    assert [p.symbol for p in points] == ["APPLE", "FIG", "PEAR"]


def test_a_synchronous_fetch_runs_off_the_loop(fake_time):
    threads = []

    def fetch():
        threads.append(threading.get_ident())
        return {"ACME": {"balance": 1.0}}

    _take(PolledDataSource("firm_balances", fetch, every=EVERY), 1)

    assert threads and threads[0] != threading.get_ident()


def test_an_async_fetch_is_awaited(fake_time):
    async def fetch():
        await asyncio.sleep(0)
        return {"ACME": {"balance": 1.0}}

    points = _take(PolledDataSource("firm_balances", fetch, every=EVERY), 1)

    assert [p.values["balance"] for p in points] == [1.0]


def test_polls_start_at_once_then_every_interval_and_an_overrun_delays_the_next(fake_time):
    durations = iter([0.0, 15.0, 0.0, 0.0])
    starts = []
    running = []

    async def fetch():
        starts.append(fake_time.now)
        running.append(1)
        assert len(running) == 1
        fake_time.now += next(durations)
        running.pop()
        return {"ACME": {"balance": 1.0}}

    _take(PolledDataSource("firm_balances", fetch, every=EVERY), 4)

    assert starts == [0.0, 10.0, 25.0, 35.0]


def test_every_poll_yields_whether_or_not_the_values_changed(fake_time):
    async def fetch():
        return {"ACME": {"balance": 1.0}}

    points = _take(PolledDataSource("firm_balances", fetch, every=EVERY), 3)

    assert [p.values["balance"] for p in points] == [1.0, 1.0, 1.0]


def test_a_failing_or_malformed_poll_is_logged_and_skipped_and_the_next_runs_on_time(fake_time, caplog):
    starts = []

    def fail():
        raise RuntimeError("connection reset")

    results = iter([fail, lambda: {"ACME": {"balance": float("nan")}}, lambda: None, lambda: {"ACME": {"balance": 1.0}}])

    async def fetch():
        starts.append(fake_time.now)
        return next(results)()

    with caplog.at_level(logging.WARNING, logger=polled_datasource.__name__):
        points = _take(PolledDataSource("firm_balances", fetch, every=EVERY), 1)

    assert [p.values["balance"] for p in points] == [1.0]
    assert starts == [0.0, 10.0, 20.0, 30.0]
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 3
    assert all("firm_balances" in record.getMessage() for record in warnings)


def test_an_empty_poll_yields_nothing_and_logs_nothing(fake_time, caplog):
    results = iter([{}, {}, {"ACME": {"balance": 1.0}}])

    async def fetch():
        return next(results)

    with caplog.at_level(logging.WARNING, logger=polled_datasource.__name__):
        points = _take(PolledDataSource("firm_balances", fetch, every=EVERY), 1)

    assert [(p.values["balance"], p.symbol) for p in points] == [(1.0, "ACME")]
    assert fake_time.now == 20.0
    assert not caplog.records


def test_dataset_and_interval_are_checked_on_construction():
    def fetch():
        return {}

    with pytest.raises(ValueError):
        PolledDataSource("firm balances", fetch, every=EVERY)
    with pytest.raises(ValueError):
        PolledDataSource("firm_balances", fetch, every=timedelta(0))
    with pytest.raises(ValueError):
        PolledDataSource("firm_balances", fetch, every=timedelta(seconds=-1))
