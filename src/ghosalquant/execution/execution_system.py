import asyncio
import heapq
import itertools
import logging
import sys
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Iterator, Mapping

from ..core import metadata_keys
from ..core.contracts import ContractRegistry, settlement_fills
from ..core.types import (
    Bar,
    CashFlow,
    DataPoint,
    Fill,
    MarketEvent,
    OpenOrderView,
    Order,
    OrderBook,
    PublicTrade,
    Signal,
    SignalType,
)
from ..data_layer.datasource_base import DataSource
from ..execution.context import StrategyContext
from ..execution.strategy_base import Strategy, as_signal_list
from ..execution.sinks import SignalSink
from ..risk.risk_manager import RiskManager
from ..risk.types import RiskContext
from ..portfolio.portfolio_base import Portfolio
from ..portfolio.marks import Marker, MarkPolicy
from ..brokerage.broker_base import Broker, order_liquidity, order_slot
from ..brokerage.open_orders import OpenOrderQueries
from ..state.atomic import canonical_json
from ..state.event_store import EventStore

logger = logging.getLogger(__name__)

# US equity options stop trading at 16:00 New York, which is 21:00 UTC outside daylight saving.
DEFAULT_SETTLEMENT_TIME = time(21, 0)

# A replacement held longer than this is a stale decision, so it is dropped.
REPLACEMENT_MAX_WAIT = timedelta(seconds=30)


@dataclass(frozen=True, slots=True)
class _ReplacementScope:
    """The resting orders a signal replaces: those on its side, in every slot unless some are named."""
    symbol: str
    side: SignalType
    slots: frozenset[str] | None

    def covers(self, order: Order) -> bool:
        return (
            order.symbol == self.symbol
            and order.side is self.side
            and (self.slots is None or order_slot(order) in self.slots)
        )


def _replacement_scope(signal: Signal) -> _ReplacementScope | None:
    metadata = signal.metadata or {}
    if not (metadata.get(metadata_keys.REPLACE_ENTRY_ORDERS) or metadata.get(metadata_keys.REPLACE_EXIT_ORDERS)):
        return None
    slots = metadata.get(metadata_keys.REPLACE_ORDER_SLOTS)
    if slots is not None:
        slots = frozenset((slots,) if isinstance(slots, str) else map(str, slots))
    return _ReplacementScope(signal.symbol, signal.signal_type, slots)


@dataclass(slots=True)
class _Replacement:
    """Orders held back until the resting orders they replace have gone."""
    cancelling: set[str]
    orders: list[Order]


class _LazyContexts:
    """
    The risk and strategy contexts for one event, built on first use and shared by its signals until
    one sends an order. Building them per signal would make them the hot path.
    """

    __slots__ = ("_system", "_symbol", "_risk", "_strategy", "replaced")

    def __init__(self, system: "ExecutionSystem", symbol: str) -> None:
        self._system = system
        self._symbol = symbol
        self._risk: RiskContext | None = None
        self._strategy: StrategyContext | None = None
        self.replaced: set[_ReplacementScope] = set()

    def invalidate(self) -> None:
        self._risk = None
        self._strategy = None

    @property
    def risk(self) -> RiskContext:
        if self._risk is None:
            self._risk = self._system._build_risk_context()
        return self._risk

    @property
    def strategy(self) -> StrategyContext:
        if self._strategy is None:
            self._strategy = self._system._build_strategy_context(self._symbol, self.risk)
        return self._strategy


class _PriceHistory(Mapping[str, list[float]]):
    """The closes recorded so far, each symbol's copied when it is asked for."""

    __slots__ = ("_prices", "_lengths")

    def __init__(self, prices: dict[str, list[float]]) -> None:
        self._prices = prices
        self._lengths = {symbol: len(closes) for symbol, closes in prices.items()}

    def __getitem__(self, symbol: str) -> list[float]:
        return self._prices[symbol][:self._lengths[symbol]]

    def __iter__(self) -> Iterator[str]:
        return iter(self._lengths)

    def __len__(self) -> int:
        return len(self._lengths)


class ExecutionSystem:
    def __init__(
            self,
            data_src: DataSource,
            strategy: Strategy,
            signal_destination: SignalSink | None = None,
            risk_manager: RiskManager | None = None,
            portfolio: Portfolio | None = None,
            broker: Broker | None = None,
            *,
            mark_policy: Marker = MarkPolicy.MID,
            snapshot_interval: timedelta = timedelta(seconds=1),
            journal: EventStore | None = None,
            contracts: ContractRegistry | None = None,
            settlement_time: time = DEFAULT_SETTLEMENT_TIME,
            replay_observed_at: bool = False,
    ) -> None:

        self.data_src = data_src
        self.strategy = strategy

        self.sig_sink = signal_destination
        self.risk_manager = risk_manager
        self.portfolio = portfolio
        self.broker = broker
        self._order_queries = broker if isinstance(broker, OpenOrderQueries) else None
        self.mark_policy = mark_policy
        self.snapshot_interval = snapshot_interval
        self.journal = journal
        self._unidentified: Counter[str] = Counter()
        self.contracts = contracts if contracts is not None else ContractRegistry()
        self.settlement_time = settlement_time
        # Holds a recorded print back from the marks and the strategy until its observed_at.
        self.replay_observed_at = replay_observed_at

        self._price_history: dict[str, list[float]] = {}
        self._last_snapshot_at: datetime | None = None
        self._last_snapshot_version: int | None = None
        self._last_event_time: datetime | None = None
        # The latest time the broker has been given, and each symbol's last market event.
        self._broker_time: datetime | None = None
        self._last_raw: dict[str, MarketEvent] = {}
        self._filled_symbols: set[str] | None = None
        self._seen_data = False
        self._replacements: dict[_ReplacementScope, _Replacement] = {}
        self._late_prints: list[tuple[datetime, int, PublicTrade]] = []
        self._late_print_seq = itertools.count()

        if self.portfolio is not None and self.risk_manager is None:
            raise ValueError("A RiskManager has to be used in combination with a Portfolio.")

        if self.portfolio is not None and self.broker is None:
            raise ValueError("A Broker has to be used in combination with a Portfolio.")

    async def run(self) -> None:
        if self.broker:
            await self.broker.connect()

        self.strategy.on_start()

        try:
            async for raw in self.data_src:
                await self._process_late_prints(raw.time_stamp)
                await self._expire_due(raw.time_stamp)

                if isinstance(raw, DataPoint):
                    await self._process_data(raw)
                    continue

                event: MarketEvent = raw
                if self._broker_time is None or raw.time_stamp > self._broker_time:
                    self._broker_time = raw.time_stamp
                if self.broker:
                    event = self.broker.on_market_event(raw)
                await self._collect()

                if not self._held_until_observed(raw):
                    await self._process(raw, event, raw.time_stamp)

            self._flush_equity()

        except (KeyboardInterrupt, asyncio.CancelledError):
            self._flush_equity()
            print("ExecutionSystem: Execution interrupted by user.", file=sys.stderr)
        finally:
            self.strategy.on_end()

            if self.broker:
                await self.broker.disconnect()

    async def _process(self, raw: MarketEvent, event: MarketEvent, at: datetime) -> None:
        """Mark from ``raw`` and let the strategy act on ``event``, the broker's view of it."""
        self._last_event_time = at
        self._last_raw[raw.symbol] = raw
        # price_history stays a bar series; the risk rules read it as one.
        if isinstance(raw, Bar):
            self._record_price(raw)
        else:
            self.mark_policy.observe(raw)
        if self.portfolio:
            self._mark(raw, at)
        # Settle last: the position and the underlier price both have to be current.
        await self._settle_expiries(at)

        await self._send_replacements(raw, at)

        contexts = _LazyContexts(self, raw.symbol)
        for signal in self._signals_for(event, contexts):
            await self._emit(signal, contexts, raw)

    async def _process_data(self, point: DataPoint) -> None:
        """
        Advance the clock to ``point`` and hand it to ``on_data``. The marks and the broker's
        market hooks never see it.
        """
        at = point.time_stamp
        if self._broker_time is not None and self._broker_time > at:
            at = self._broker_time
        self._broker_time = at
        self._seen_data = True
        version = self._accounting_version()
        self._filled_symbols = filled = set()
        try:
            if self.broker:
                self.broker.on_time(at)
                await self._collect()
            await self._settle_expiries(at)
            await self._send_replacements(None, at)

            contexts = _LazyContexts(self, point.symbol)
            hook = getattr(self.strategy, "on_data", None)
            for signal in as_signal_list(hook(point, contexts.strategy) if callable(hook) else None):
                await self._emit(signal, contexts)
        finally:
            self._filled_symbols = None

        if self.portfolio is not None and self._accounting_version() != version:
            for symbol in sorted(filled):
                self._remark(symbol, at)
            prices = self.portfolio.last_prices
            if all(symbol in prices for symbol in self.portfolio.open_qty_by_symbol):
                at = self._snapshot_time(at)
                self.portfolio.snapshot_equity(time_stamp=at, prices=prices)
                self._note_snapshot(at)

    def _held_until_observed(self, event: MarketEvent) -> bool:
        if not self.replay_observed_at or not isinstance(event, PublicTrade):
            return False
        if event.effective_observed_at <= event.time_stamp:
            return False
        heapq.heappush(self._late_prints, (event.effective_observed_at, next(self._late_print_seq), event))
        return True

    async def _process_late_prints(self, until: datetime) -> None:
        while self._late_prints and self._late_prints[0][0] <= until:
            observed_at, _, trade = heapq.heappop(self._late_prints)
            await self._expire_due(observed_at)
            if self.broker:
                self.broker.on_time(observed_at)
            await self._process(trade, trade, observed_at)

    # ----- Fills ----- #

    async def _collect(self) -> bool:
        """Book the broker's new fills and cash flows, returning whether there were fills."""
        if self.broker is None or self.portfolio is None:
            return False
        fills = self.broker.get_fills()
        await self._apply_fills(fills)
        await self._apply_cash_flows(self.broker.get_cash_flows())
        return bool(fills)

    async def _apply_fills(self, fills: list[Fill]) -> None:
        """
        Apply fills to the portfolio, journalling them first when a journal is present.

        The journal write and the portfolio update commit together, so on disk "journalled" and
        "applied" mean the same thing. A process that dies partway through rolls the journal back
        and reapplies the fill on the next run; one that dies after committing skips it, because
        the journal already refuses an execution it holds.
        """
        if not fills:
            return
        if self._filled_symbols is not None:
            self._filled_symbols.update(fill.symbol for fill in fills)
        for fill in fills:
            if not self._journalled("fill", _fill_payload(fill), fill.time_stamp):
                continue
            await self.portfolio.process_fill(fill)
            self._drop_replacement_after(fill)
            self._call_hook("on_fill", fill)
        if self.journal is not None:
            self.journal.commit()

    async def _apply_cash_flows(self, flows: list[CashFlow]) -> None:
        """Book the broker's cash flows as ``_apply_fills`` applies fills, journalled first."""
        if not flows:
            return
        for flow in flows:
            if not self._journalled("cash_flow", _cash_flow_payload(flow), flow.time_stamp):
                continue
            await self.portfolio.process_cash_flow(flow)
        if self.journal is not None:
            self.journal.commit()

    def _journalled(self, event_type: str, payload: dict, at: datetime) -> bool:
        """Journal what is about to be booked. ``False`` means an earlier run already booked it."""
        if self.journal is None:
            return True
        if payload.get("execution_id") is None:
            # Numbered so that identical records are each kept, and a later run numbers them alike.
            key = event_type + canonical_json(payload)
            occurrence = self._unidentified[key]
            self._unidentified[key] += 1
            if occurrence:
                payload["occurrence"] = occurrence
        return self.journal.record(event_type, payload, observed_at=at)

    async def _settle_expiries(self, until: datetime) -> None:
        """
        Settle contracts whose expiry has passed, against the underlier's last known price.

        Settlement arrives as fills, so it is accounted, journalled and reported to the strategy
        the same way a broker execution is.
        """
        if self.portfolio is None:
            return
        expired = [
            (contract, quantity)
            for symbol, quantity in self.portfolio.open_qty_by_symbol.items()
            if (contract := self.contracts.get(symbol)).expiry is not None and self._expired(contract.expiry, until)
        ]
        if not expired:
            return
        prices = self.portfolio.last_prices
        for contract, quantity in expired:
            price = prices.get(contract.underlier)
            if price is None:
                logger.warning("Cannot settle %s: no price for %s", contract.symbol, contract.underlier)
                continue
            await self._apply_fills(settlement_fills(contract, quantity, price, at=until))

    def _expired(self, expiry: date, until: datetime) -> bool:
        """
        Whether an expiry has passed by ``until``.

        A contract trades until the close, so settling on the day's first event would take the
        session away from the strategy. The date having advanced settles it too, for data that
        stops before ``settlement_time``.
        """
        if until.date() > expiry:
            return True
        closes_at = datetime.combine(expiry, self.settlement_time)
        if until.tzinfo is not None:
            closes_at = closes_at.replace(tzinfo=until.tzinfo)
        return until >= closes_at

    # ----- Event routing ----- #

    async def _emit(self, signal: Signal, contexts: _LazyContexts, event: MarketEvent | None = None) -> None:
        if self.sig_sink is not None:
            await self.sig_sink.on_signal(signal)
        if self.risk_manager is None:
            return
        scope = None if self._order_queries is None else _replacement_scope(signal)
        order: Order | None = self.risk_manager.evaluate(signal, self._risk_for(scope, contexts))
        if self.broker is None:
            return
        if order is None:
            if scope is None or scope in contexts.replaced or metadata_keys.TARGET_WEIGHT not in signal.metadata:
                return
            # A target weight is sized without the orders it replaces, so they are cancelled even if none is sent.
            self._cancel_replaced(scope)
        elif not self._held_for_replacement(order, scope, contexts):
            await self._submit(order, event)
        contexts.invalidate()

    async def _submit(self, order: Order, event: MarketEvent | None) -> None:
        broker_order_id = self.broker.submit(order)
        self._call_hook("on_order_accepted", order, broker_order_id)
        # A taker can fill at once, and the next signal is judged on what it left.
        if await self._collect() and event is not None:
            self._mark(event, self._last_event_time)

    def _risk_for(self, scope: _ReplacementScope | None, contexts: _LazyContexts) -> RiskContext:
        """The risk context without the orders a signal replaces."""
        if scope is None or scope in contexts.replaced:
            return contexts.risk
        return replace(
            contexts.risk,
            open_orders=tuple(view for view in contexts.risk.open_orders if not scope.covers(view.order)),
        )

    def _held_for_replacement(self, order: Order, scope: _ReplacementScope | None, contexts: _LazyContexts) -> bool:
        """Cancel the resting orders ``order`` replaces, holding it while the venue still works one."""
        if scope is None:
            return False

        # Only an event's first order for a scope cancels, so a ladder keeps all its rungs.
        if scope not in contexts.replaced:
            contexts.replaced.add(scope)
            self._cancel_replaced(scope)
            still_working = self._resting_ids(scope)
            if still_working:
                self._replacements[scope] = _Replacement(still_working, [])

        replacement = self._replacements.get(scope)
        if replacement is None:
            return False
        replacement.orders.append(order)
        return True

    def _cancel_replaced(self, scope: _ReplacementScope) -> None:
        self._drop_held(scope)
        self._order_queries.cancel_open_orders(symbol=scope.symbol, side=scope.side, order_slots=scope.slots)

    def _drop_held(self, scope: _ReplacementScope) -> None:
        """Drop the held orders a newer replacement supersedes."""
        self._replacements.pop(scope, None)
        for held_scope, replacement in list(self._replacements.items()):
            replacement.orders = [order for order in replacement.orders if not scope.covers(order)]
            if not replacement.orders:
                del self._replacements[held_scope]

    async def _send_replacements(self, event: MarketEvent | None, now: datetime) -> None:
        for scope, replacement in list(self._replacements.items()):
            # Sending an earlier one can book a fill that drops this one.
            if self._replacements.get(scope) is not replacement:
                continue
            if now - replacement.orders[0].time_stamp >= REPLACEMENT_MAX_WAIT:
                logger.warning(
                    "Dropping the replacement for %s %s: its cancel is unconfirmed", scope.symbol, scope.side.value
                )
                del self._replacements[scope]
                continue
            replacement.cancelling &= self._resting_ids(scope)
            if not replacement.cancelling:
                del self._replacements[scope]
                for order in replacement.orders:
                    await self._submit(order, event)

    def _drop_replacement_after(self, fill: Fill) -> None:
        """A replaced order that fills changes the position the held order was decided on."""
        for scope, replacement in list(self._replacements.items()):
            if fill.broker_order_id in replacement.cancelling:
                logger.info(
                    "Dropping the replacement for %s %s: a replaced order filled", scope.symbol, scope.side.value
                )
                del self._replacements[scope]

    def _resting_ids(self, scope: _ReplacementScope) -> set[str]:
        return {view.broker_order_id for view in self._open_order_views(scope.symbol) if scope.covers(view.order)}

    async def _expire_due(self, until: datetime) -> None:
        """
        Expire resting orders whose time to live ran out before ``until``.

        A broker only reaches a symbol when that symbol has an event, so without this an order
        stays in the open-order state long after it expired, and any strategy or risk rule that
        asks what is resting is told about an order the venue would already have cancelled.
        """
        if self.broker is None:
            return
        # Only orders resting when the advance began are announced: a replacement carrying a stale
        # timestamp is due the moment it rests, and announcing it would loop.
        announce: set[str] | None = None
        while True:
            expires_at = self.broker.next_order_expiry_at()
            if expires_at is None or expires_at > until:
                return
            resting = self._open_orders_by_id()
            if announce is None:
                announce = set(resting)
            expired = self.broker.expire_orders(now=expires_at)
            if not expired:
                return
            for order_id in expired:
                order = resting.get(order_id)
                if order is None or order_id not in announce:
                    continue
                contexts = _LazyContexts(self, order.symbol)
                hook = getattr(self.strategy, "on_order_expired", None)
                result = hook(order, order_id, expires_at, contexts.strategy) if callable(hook) else None
                for signal in as_signal_list(result):
                    await self._emit(signal, contexts)

    def _open_orders_by_id(self) -> dict[str, Order]:
        return {view.broker_order_id: view.order for view in self._open_order_views()}

    def _signals_for(self, event: MarketEvent, contexts: _LazyContexts) -> list[Signal]:
        match event:
            case Bar():
                result = self.strategy.on_market_data(event)
            case OrderBook():
                hook = getattr(self.strategy, "on_order_book", None)
                result = hook(event, contexts.strategy) if callable(hook) else None
            case PublicTrade():
                hook = getattr(self.strategy, "on_public_trade", None)
                result = hook(event, contexts.strategy) if callable(hook) else None
            case _:
                raise TypeError(f"Unsupported market event: {type(event).__name__}")
        return as_signal_list(result)

    def _call_hook(self, name: str, *args) -> None:
        # Strategies may be duck-typed without the lifecycle hooks.
        hook = getattr(self.strategy, name, None)
        if callable(hook):
            hook(*args)

    # ----- Marking ----- #

    def _mark(self, raw: MarketEvent, at: datetime) -> None:
        """Mark from the raw event, never from the broker's adjusted view."""
        portfolio = self.portfolio
        if isinstance(raw, Bar):
            late = self._last_snapshot_at is not None and raw.time_stamp < self._last_snapshot_at
            if self._seen_data and late:
                portfolio.mark(raw.symbol, raw.close, raw.time_stamp)
                at = self._snapshot_time(raw.time_stamp)
                portfolio.snapshot_equity(time_stamp=at, prices=portfolio.last_prices)
                self._note_snapshot(at)
                return
            portfolio.update_equity(raw)
            self._note_snapshot(raw.time_stamp)
            return

        price = self.mark_policy.price(
            raw, at,
            previous_mark=portfolio.last_prices.get(raw.symbol),
            position_quantity=portfolio.open_qty_by_symbol.get(raw.symbol, 0.0),
        )
        if price is None:
            return

        portfolio.mark(raw.symbol, price, at)
        self._maybe_snapshot(at)

    def _remark(self, symbol: str, at: datetime) -> None:
        """Mark ``symbol`` from its last market event, as a book's path does after its orders fill."""
        raw = self._last_raw.get(symbol)
        if raw is None:
            return
        portfolio = self.portfolio
        if isinstance(raw, Bar):
            price = raw.close
        else:
            price = self.mark_policy.price(
                raw, at,
                previous_mark=portfolio.last_prices.get(symbol),
                position_quantity=portfolio.open_qty_by_symbol.get(symbol, 0.0),
            )
        if price is not None:
            portfolio.mark(symbol, price, at)

    def _flush_equity(self) -> None:
        """
        Bring the equity curve up to date with the last marks seen.

        Between bars and fills a snapshot is only taken every ``snapshot_interval``, so without
        this the final equity point (and with it ``current_equity``, ``final_balance`` and the
        unrealised KPM) could lag the last event by up to that interval.
        """
        if self.portfolio is None or self._last_event_time is None:
            return
        prices = self.portfolio.last_prices
        if any(symbol not in prices for symbol in self.portfolio.open_qty_by_symbol):
            return
        at = self._snapshot_time(self._last_event_time)
        self.portfolio.snapshot_equity(time_stamp=at, prices=prices)
        self._note_snapshot(at)

    def _maybe_snapshot(self, time_stamp: datetime) -> None:
        version = self._accounting_version()
        due = (
            self._last_snapshot_at is None
            or time_stamp - self._last_snapshot_at >= self.snapshot_interval
            or version != self._last_snapshot_version
        )
        if not due:
            return
        time_stamp = self._snapshot_time(time_stamp)
        self.portfolio.snapshot_equity(time_stamp=time_stamp, prices=self.portfolio.last_prices)
        self._note_snapshot(time_stamp)

    def _snapshot_time(self, time_stamp: datetime) -> datetime:
        """``time_stamp``, or once the run has seen data, the last snapshot's time if that is later."""
        last = self._last_snapshot_at
        return time_stamp if not self._seen_data or last is None or time_stamp >= last else last

    def _note_snapshot(self, time_stamp: datetime) -> None:
        self._last_snapshot_at = time_stamp
        self._last_snapshot_version = self._accounting_version()

    def _accounting_version(self) -> int | None:
        return getattr(self.portfolio, "accounting_version", None)

    def _record_price(self, bar: Bar) -> None:
        self._price_history.setdefault(bar.symbol, []).append(float(bar.close))

    # ----- Contexts ----- #

    def _open_order_views(self, symbol: str | None = None) -> tuple[OpenOrderView, ...]:
        return () if self._order_queries is None else tuple(self._order_queries.open_order_views(symbol))

    def _committed_orders(self) -> tuple[OpenOrderView, ...]:
        """The open orders, with held replacements in place of the orders they wait on."""
        views = self._open_order_views()
        if not self._replacements:
            return views
        cancelling = {order_id for held in self._replacements.values() for order_id in held.cancelling}
        return tuple(view for view in views if view.broker_order_id not in cancelling) + tuple(
            OpenOrderView(
                broker_order_id="",
                order=order,
                remaining_quantity=order.quantity,
                submitted_at=order.time_stamp,
                limit_price=order.declared_limit_price,
                liquidity=order_liquidity(order),
            )
            for held in self._replacements.values()
            for order in held.orders
        )

    def _build_strategy_context(self, symbol: str, risk: RiskContext) -> StrategyContext:
        position_quantity = 0.0
        average_entry_price: float | None = None
        cash = 0.0

        if self.portfolio is not None:
            position_quantity = float(self.portfolio.open_qty_by_symbol.get(symbol, 0.0))
            average_entry_price = self.portfolio.average_entry_price(symbol)
            cash = float(self.portfolio.cash_balance)

        return StrategyContext(
            symbol=symbol,
            contract=self.contracts.get(symbol),
            position_quantity=position_quantity,
            average_entry_price=average_entry_price,
            cash=cash,
            open_orders=self._open_order_views(symbol),
            risk=risk,
        )

    def _build_risk_context(self) -> RiskContext:
        open_positions = 0
        open_qty_by_symbol: dict[str, float] = {}
        position_cost_by_symbol: dict[str, float] = {}
        last_prices: dict[str, float] = {}
        peak_equity: float | None = None
        equity: float | None = None
        cash: float | None = None
        current_drawdown: float | None = None

        if self.portfolio is not None:
            open_positions = int(self.portfolio.open_position_count)
            open_qty_by_symbol = dict(self.portfolio.open_qty_by_symbol)
            position_cost_by_symbol = dict(self.portfolio.open_cost_by_symbol)
            last_prices = dict(self.portfolio.last_prices)
            peak_equity = float(self.portfolio.peak_equity)
            equity = float(self.portfolio.current_equity)
            cash = float(self.portfolio.cash_balance)

            if peak_equity > 0.0:
                current_drawdown = (equity / peak_equity) - 1.0

        return RiskContext(
            open_positions=open_positions,
            open_qty_by_symbol=open_qty_by_symbol,
            position_cost_by_symbol=position_cost_by_symbol,
            current_drawdown=current_drawdown,
            peak_equity=peak_equity,
            current_equity=equity,
            cash=cash,
            price_history=_PriceHistory(self._price_history) if self._price_history else None,
            open_orders=self._committed_orders(),
            contracts=self.contracts,
            last_prices=last_prices,
        )


def _cash_flow_payload(flow: CashFlow) -> dict:
    return {
        "time_stamp": flow.time_stamp.isoformat(),
        "symbol": flow.symbol,
        "amount": float(flow.amount),
        "reason": flow.reason,
    }


def _fill_payload(fill: Fill) -> dict:
    """What a journalled fill records. The execution id is what makes it unique."""
    return {
        "time_stamp": fill.time_stamp.isoformat(),
        "symbol": fill.symbol,
        "side": fill.side.value,
        "quantity": float(fill.quantity),
        "price": float(fill.price),
        "execution_id": fill.execution_id,
        "broker_order_id": fill.broker_order_id,
        "commission": fill.commission,
    }
