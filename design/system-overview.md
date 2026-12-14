# System Overview

## Tom's System Notes

### What are we actually trying to do?
- Find ideas for interesting strategies for a given asset class
- Implement the mathematical theory algorithmically
- Provide quantitative evidence that they work, over a period of time
- Execute the orders

### Some existing open source frameworks
- https://amor71.github.io/LiuAlgoTrader/
- https://www.backtrader.com/
- https://github.com/gbeced/basana (crypto orientated)
- https://github.com/panpanpandas/ultrafinance
- https://github.com/ematvey/pybacktest
- https://github.com/mhallsmoore/qstrader

### Rough components of system
- Signal generation system
  - Watch market & flag when to trade
- Risk management system
  - Monitor open & proposed positions
  - value at risk? xccy hedge?
- Order management system
  - take an order and split it into multiple orders to be executed at different brokers (or one! although they may not always have volume)
  - Broker (that can simulate matching orders)
- Market data system
  - Collate & manage market data
  - Maybe generate fake data for backtesting as well?
- Testing system
  - Backtesting
  - Forward testing
  - Stats (sharpe, drawdown etc etc)
- Interface
  - Dashboard
  - Strategy interaction
  - Testing interaction
  - Risk interaction

### Version 1 for Backtesting (MVP)
- [x] DataFrame based dumb iterative testing over static data
- [x] Fetch
  - [x] Fetch data from a library
  - [x] Download as DataFrame
- [x] Test
  - [x] Strategy as a separate .py file with some logic (let's say simple moving average, buy at -2% & sell at +2%
  - [ ] Pass each bar to a simple moving average that calculates last value
  - [x] Pass each bar to trading logic, which decides whether to buy or sell
  - [x] Issue an order (market order to start with, move onto limit later)
- [x] Execute
  - [x] Add a broker to match orders
    - [ ] Probably pass it with a call instead of matching later on

### Component Diagram
<p align="center">
  <img src="diagrams/minimal_trading_system.png" alt="Minimal Trading System Diagram" width="600">
  <br>
  <em>Figure 1: Minimal Backtesting & Execution System.</em>
</p>

### Alex B.'s Diagram (slightly modified)
<p align="center">
  <img src="diagrams/alex-b-s-system.png" alt="Alex B.'s System Diagram" width="200">
  <br>
  <em>Figure 2: Alex B.'s System Diagram.</em>
</p>

# Current System Overview
The main idea of the current system is to enforce a clear separation of concerns between different components of the
trading system. As for example, the Strategy component should not be concerned with parsing data or handling `DataFrame`
objects, and only needs to consider individual bars/candles of market data. Risk management converts signals into sized 
orders, and a broker (simulated or real) handles execution and fills.

## 1 System Components
- Main (e.g. `examples/example_main.py`)
  - Instantiates and links all components and begins execution.
    - Strategy class (e.g. `examples/example_strategy.py`)
      - Inherits from abstract Strategy base class (`ghosalquant` -> `Strategy` class)
        - Implements:
          - `on_start() -> None`: Called by the `ExecutionSystem` before receiving any market data.
          - `on_market_data(bar: Bar) -> Signal | None`: Called by the `ExecutionSystem` for each individual `Bar`
          received from a `DataSource`. Returns a `Signal` or `None`.
          - `on_end() -> None`: Called after all market data has been processed.
        - May override, each a no-op by default: `on_order_book(book, context)`, `on_public_trade(trade, context)`
          and `on_data(data, context)` for a `DataPoint` (§2.10, §4).
        - Provides a built-in `calculate_quantity(confidence) -> float | None` helper that returns `max_qty` when
          confidence is at least `confidence_threshold`, else `min_qty` (all three set in the constructor).
    - (Optionally) Backtester (e.g. `ghosalquant.backtester.backtester_base` -> `Backtester` class)
      - Can be created directly or from a config file via the `Backtester.from_config()` class method.
      - Orchestrates the full backtesting pipeline: wires together a `DataSource`, `ExecutionSystem`, `Portfolio`,
        `RiskManager`, and optionally a `SignalSink`.
      - Implements:
        - `run() -> BacktestKPMs`: Synchronous entry point. Runs the backtest and returns key performance metrics.
        - `async run_async() -> BacktestKPMs`: Async entry point for use within an existing event loop.
      - Exposes post-run properties: `equity_curve`, `realised_pnl`, `unrealised_pnl`, `total_pnl`, `kpms`.
    - `DataFrameBacktester` (from `ghosalquant.backtester.dataframe_backtester`)
      - Subclass of `Backtester` tailored for `pandas.DataFrame` input.
      - Wraps the DataFrame in a `DataFrameDataSource` and attaches a `DataFrameSink` to record signals back onto the
        DataFrame.
      - Exposes a `dataframe` property returning the annotated DataFrame with signal/confidence/quantity columns.
    - Data source (e.g. `ghosalquant.data_layer.yfinance_datasource` -> `YFinanceDataSource`)
      - Inherits from abstract `DataSource` base class (`ghosalquant.data_layer.datasource_base`).
        - Implements:
          - `async __aiter__() -> AsyncIterable[SourceEvent]`: Yields `Bar`, `OrderBook`, `PublicTrade` and
            `DataPoint` events.
    - Execution system (`ghosalquant.execution.execution_system` -> `ExecutionSystem` class)
      - Takes `DataSource`, `Strategy`, and optionally `SignalSink`, `RiskManager`, `Portfolio`, and `Broker`.
      - Validates that a `Portfolio` is always accompanied by a `RiskManager` and a `Broker`.
      - Implements:
        - `async run() -> None`: Main loop of the execution system.
          - Connects the broker (if present).
          - Calls `strategy.on_start()`.
          - For each `Bar` from the `DataSource`:
            - Passes the bar to the `Broker` so simulation brokers can advance market state.
            - Updates portfolio equity from the bar.
            - Collects fills from the broker and passes them to the portfolio.
            - Calls `strategy.on_market_data(bar)` to get a `Signal`.
            - Forwards non-`None` signals to the `SignalSink` chain (if present).
            - Passes the signal through the `RiskManager` to produce an `Order`.
            - Submits the order to the `Broker`.
          - Calls `strategy.on_end()` and disconnects the broker on completion or interruption.
    - Signal sink (e.g. `ghosalquant.execution.sinks` -> `SignalSink` protocol)
      - Implements:
        - `async on_signal(signal: Signal) -> None`: Called by the `ExecutionSystem` to handle signals generated by
          the `Strategy`.
    - Risk manager (`ghosalquant.risk.risk_manager` -> `RiskManager`)
      - Converts a `Signal` into an `Order` (or `None` if blocked) by running a chain of `RiskRule`s against a
        mutable `OrderDraft`.
    - Portfolio (`ghosalquant.portfolio.portfolio_base` -> `Portfolio` protocol)
      - Tracks open/closed trades, equity curve, and PnL from broker fills.
    - Broker (`ghosalquant.brokerage.broker_base` -> `Broker` ABC)
      - Receives `Order`s and produces `Fill`s.

### 1.1 Data Flow
The flow of information through the current system is as follows:

```
DataSource -> SourceEvent -> ExecutionSystem -> Strategy -> Signal(s)
              (Bar |                                           |
               OrderBook |                                     +-> SignalSink chain (optional, e.g. PrintSink, DataFrameSink)
               PublicTrade |                                   |
               DataPoint)                                      +-> RiskManager -> Order -> Broker -> Fill -> Portfolio
```

A `DataSource` yields `Bar`s, `OrderBook`s, `PublicTrade`s and `DataPoint`s in any mix. The first three are
`MarketEvent`s; with data points they make a `SourceEvent`. For every market event the `ExecutionSystem`:
0. Expires any resting order whose time to live ran out before this event, calling
   `Strategy.on_order_expired(order, broker_order_id, expired_at, context)`. A broker only reaches a symbol when
   that symbol has an event, so without this an order stays visible long after the venue would have cancelled it.
1. Passes the event to the `Broker` (`on_bar` / `on_order_book` / `on_public_trade`). A simulation broker may return
   an adjusted view of an order book for the strategy to see.
2. Drains any new `Fill`s from the `Broker`, feeds them into the `Portfolio`, and calls `Strategy.on_fill`; then
   feeds it the broker's `CashFlow`s.
3. Records the bar close in `price_history` (bars only — the risk rules read it as a bar series).
4. Marks the `Portfolio` from the **raw** event: a bar's close, a two-sided book's mid (or bid/ask under
   `MarkPolicy.CONSERVATIVE`), or a print. A one-sided book leaves the previous mark in place. Bars snapshot equity
   every time; books and prints snapshot at most once per `snapshot_interval` (and whenever a fill changed the
   accounting), so a high-frequency book feed does not bloat the equity curve. Under `MarkPolicy.BARS` only bars
   mark, for a venue that publishes its own mark price.
5. Settles contracts whose expiry has passed (§2.8).
6. Dispatches the event to `on_market_data(bar)`, `on_order_book(book, context)`, or `on_public_trade(trade, context)`
   and passes each resulting `Signal` through the sinks and the `RiskManager`; accepted orders are reported back
   through `Strategy.on_order_accepted(order, broker_order_id)`. An order with `REPLACE_ENTRY_ORDERS` or
   `REPLACE_EXIT_ORDERS` first cancels the symbol's resting orders on the signal's side, or only those in
   `REPLACE_ORDER_SLOTS`, and is risk checked without them. If the venue has not confirmed yet, the
   order is held and sent on a later event once they have gone, so the old and new orders cannot both fill. A held
   order is dropped if a replaced order fills, if a newer replacement arrives, or after 30 seconds.

The `RiskContext` and `StrategyContext` are built lazily and rebuilt after each order an event sends.

A print can be reported late, its `observed_at` after its `time_stamp`. With `replay_observed_at=True`, which
`Backtester` sets, the broker sees it at the time it traded, and the marks and the strategy once it was reported.

A `DataPoint` is not market data. It runs the clock steps: late prints due by its time, step 0, `Broker.on_time`,
step 2, step 5 and held replacements. It skips steps 1, 3 and 4: the broker's market hooks, the price history, the
marks and the mark policy never see it. Then it is dispatched to `on_data(data, context)`, with the context for
`data.symbol`, and its signals go through the sinks, the `RiskManager` and the `Broker` as in step 6. When the orders
it sent changed the accounting, the equity curve takes a point at its time; it never takes one otherwise.

Live sources merged by arrival (§3) can deliver a point stamped before an event already handled. The clock never
turns back, so such a point is handled at the latest time the broker has seen, and a symbol its orders filled is
marked again from its last market event, as after a book's orders. Once a run has seen a data point, the equity
curve never steps back in time either: a snapshot is stamped no earlier than the one before it. A run with no data
keeps its curve exactly as before.

## 2 Core types
The primary types used throughout the system are defined in `ghosalquant.core.types`. The ones a strategy works
with (`Bar`, `OrderBook`, `BookLevel`, `PublicTrade`, `Signal`, `SignalType`, `Liquidity`, `Order`, `Fill`, `Trade`,
`BacktestKPMs`, `EquityPoint`) are also exported from `ghosalquant`, with `metadata_keys` and the module itself:
`from ghosalquant import Bar, Signal, metadata_keys, types`.

### 2.1 Bar
```python
@dataclass(frozen=True, slots=True)
class Bar:
    time_stamp: datetime
    symbol: str
    open: float
    high: float
    low: float
    close: float
    volume: float
```

### 2.2 Signal
Signals are emitted by the `Strategy` and are passed by the `ExecutionSystem` to a chain of `SignalSink`s and to the
`RiskManager`.
```python
class SignalType(str, Enum):
    BUY = 'BUY'
    SELL = 'SELL'

@dataclass(frozen=True, slots=True)
class Signal:
    time_stamp: datetime
    symbol: str
    signal_type: SignalType | None
    ref_price: float
    confidence: float = 1.0           # Must be between 0.0 and 1.0
    quantity: float | None = None
    metadata: dict[str, Any] | None = None
```
> **Note**: If a strategy does not wish to emit a signal for a given bar, it must return `None` rather than a `Signal`.

The `metadata` field is optionally used for additional information about a signal, such as stop loss or take profit
levels if applicable.

### 2.3 Order
Orders are the output of the `RiskManager` after evaluating a `Signal`. They represent a concrete instruction to buy
or sell a specific quantity.
```python
@dataclass(frozen=True, slots=True)
class Order:
    time_stamp: datetime
    symbol: str
    side: SignalType
    quantity: float          # Must be > 0
    ref_price: float
    metadata: dict[str, Any] | None = None
```

### 2.4 Fill
Fills are returned by a `Broker` to report that (part of) an order has been executed.
```python
@dataclass(slots=True)
class Fill:
    time_stamp: datetime
    symbol: str
    side: SignalType
    quantity: float
    price: float
    order_id: str | None = None
    broker_order_id: str | None = None
    commission: float | None = None
```
A `CashFlow(time_stamp, symbol, amount, reason)` is money a venue books on a position without a trade, such as
funding or a dividend. A charge is negative.

### 2.5 Trade
Trades are created and managed within a `Portfolio` implementation. A `BUY` fill opens a trade; a `SELL` fill closes
one (or more, LIFO).
```python
@dataclass(slots=True)
class Trade:
    id: int
    symbol: str
    signal_type: SignalType
    entry_price: float
    size: float
    open_time: datetime
    close_time: datetime | None = None
    realised_pnl: float | None = None
```
It has the method `unrealised_pnl(current_price: float) -> float` which calculates the unrealised profit or loss of a
trade based on a given mark price.

### 2.6 BacktestKPMs and EquityPoint
```python
@dataclass(frozen=True, slots=True)
class BacktestKPMs:
    total_trades: int                            # closed lots, one per lot (or part) an opposite fill closed
    total_wins: int
    total_losses: int
    win_rate_pct: float
    realised_pnl: float
    unrealised_pnl: float
    total_pnl: float
    open_positions: int = 0                      # symbols still held at the end
    fills: int | None = None                     # fills the portfolio booked
    # Risk-adjusted metrics, filled in by calculate_kpms; None when the equity path cannot support them.
    max_drawdown: float | None = None            # negative fraction, -0.2 is 20% below the peak
    annualized_return_pct: float | None = None
    return_volatility_pct: float | None = None
    downside_volatility_pct: float | None = None
    sharpe_ratio: float | None = None
    sortino_ratio: float | None = None
    calmar_ratio: float | None = None

@dataclass(frozen=True, slots=True)
class EquityPoint:
    time_stamp: datetime
    equity: float
    realised_pnl: float
    unrealised_pnl: float
    num_open_trades: int
```

### 2.7 Risk Types
```python
@dataclass(slots=True)
class OrderDraft:
    """Mutable draft order passed across risk rules for validation and sizing."""
    time_stamp: datetime
    symbol: str
    side: SignalType
    quantity: float | None
    price: float
    metadata: dict[str, Any]

@dataclass(slots=True)
class RiskContext:
    open_positions: int = 0
    open_qty_by_symbol: dict[str, float]
    position_cost_by_symbol: dict[str, float]
    current_drawdown: float | None = None
    peak_equity: float | None = None
    current_equity: float | None = None
    cash: float | None = None
    price_history: Mapping[str, list[float]] | None = None
    open_orders: tuple[OpenOrderView, ...] = ()
    contracts: ContractRegistry
    last_prices: dict[str, float]
```

### 2.8 Contracts
`ghosalquant.core.contracts` says what a symbol *is*, without changing what an event is. A `symbol` stays whatever
the venue calls it, so market events, brokers and recordings are untouched; a `Contract` describes it alongside.

```python
Contract(symbol="AAPL  260116C00150000", underlier="AAPL", multiplier=100.0,
         right=Right.CALL, strike=150.0, expiry=date(2026, 1, 16))
```

`underlier` is the contract's own symbol for a share, so netting a derivative against its underlying is one lookup
rather than a special case.

`initial_margin` is the share of its value a position posts as margin; the default of 1 is fully paid.

`ContractRegistry` holds them, and never returns `None`: a symbol nobody registered is a share of itself, so an
empty registry behaves exactly as no registry at all and only what is *not* a share has to be described. It never
infers either — `Contract.from_occ(symbol)` reads the 21-character US option form when you call it, and nothing
calls it for you. A symbol means what it was registered as, not what its shape suggests.

At expiry a position settles rather than sitting at its last mark forever. `ExecutionSystem` settles once each
event has been marked and its fills applied, so a position is current and worth what the underlier is worth now.
A contract trades until `settlement_time` on its expiry date (21:00 by default, the New York close in the data's own
timezone), so the expiry session still belongs to the strategy; a date that has passed settles it regardless, for
data that stops before the close.

The registry is what a live run is routed by. Pass one to `Backtester` (or `Backtester.from_config`) and it reaches
the portfolio, the risk context, the data source and the broker together, which is what a strategy needs to run
unchanged from a backtest to a venue.

### 2.9 Volatility
`core.blackscholes` prices a `Contract` and differentiates it: `price`, `greeks` (delta, gamma, vega, theta, rho,
in the units a chain quotes them — vega per vol point, theta per day) and `implied_volatility`, which inverts a
quote by bisection because vega collapses on the wings where most of a chain lives. Carry is a parameter rather
than an assumption: quoted vols are struck against the prevailing rate, so pricing without one misprices every
contract in the same direction.

`core.volatility.VolSurface` is implied vol by log-moneyness and tenor, read off a chain rather than assumed —
`VolSurface.from_books(books, contracts=..., spot=..., at=...)` builds one from the quotes the system already
receives. A single number cannot price a chain: the same underlier trades at a different vol by strike and by
expiry, and that shape is most of what an option is worth. Strikes interpolate within an expiry; expiries
interpolate in *total variance*, which is what stops a near expiry and a far one implying a negative variance for
the stretch between them. Outside the quoted range the nearest value is held rather than extrapolated.

Built from real NSE NIFTY settlement prices it recovers the expected equity smile (a 12.9% floor at the money
against 30% on the downside wing) and the expected event response: the index rose 5.45% on 2019-09-20 and
at-the-money vol went from 14.7% to 31.4%, decaying back over the following five weeks.

`risk.sizing.kelly_fraction` gives the growth-optimal stake for an asymmetric bet, and
`FractionalKellySizer` applies it: the signal supplies a win probability (its `confidence`) with
`take_profit` and `stop_loss` as fractions of the price paid, and a trade with no edge is blocked
rather than sized to nothing. It stakes a *fraction* of what Kelly asks for, because Kelly is
optimal only when its inputs are known and here they are estimated — the growth curve is flat below
the optimum and falls away steeply above it, so overbetting a bad estimate costs far more than
underbetting a good one (Lillo, Mazzarisi and Tsaknaki, 2025). At +50% against -35% the break-even
strike rate is 41.2%, so a strategy that cannot beat that is told to stop rather than sized down.

`portfolio.hedging.net_delta` measures a book's exposure to one underlier in shares of it, `net_gamma` how fast
that exposure changes, and `hedge_quantity` says what to trade to flatten it. Discrete gamma hedging replicates
without assuming a probability model for the underlying, the error vanishing as the rehedging interval shrinks
(Armstrong and Bellani, 2025), which is why gamma is worth measuring rather than only delta. Hedging is what separates a view on volatility from a view on direction: an
unhedged option makes most of its money on the underlier moving the right way, which is a bet the option was an
expensive way to place. Note that a straddle is already close to delta-neutral at inception, so hedging one changes
little until spot leaves the strike; it is a single-sided position that needs the hedge.

`portfolio.attribution.attribute` splits a position's change in value over one step into delta, gamma, vega and
theta, with the remainder as `unexplained`. An option can lose while the underlier goes its way — the move earns
through delta and gamma, time is paid back through theta, and a fall in implied vol takes the rest through vega —
so a total alone cannot say whether a losing strategy was wrong about direction or merely bought its option too
dear. Run over the momentum example on real data it reports a book of +4,872 delta, +2,870 gamma, +178 vega and
-2,305 theta: a leveraged directional bet carrying a premium cost, rather than the volatility trade it looks like.

`settlement_fills(contract, quantity, underlier_price)`
says what that means: cash settlement closes the option at its intrinsic value, physical settlement converts it —
the option closes at nothing and the underlier trades at the strike, which is what exercise and assignment do.
A call puts stock in the holder's hands and takes it from the writer; a put does the reverse. Anything not in the
money by `EXERCISE_THRESHOLD` is abandoned, as the OCC abandons it. Settlement arrives as fills, so it is
accounted, journalled and reported to the strategy exactly as a broker execution is.

`ExecutionSystem(..., contracts=...)` passes it to `RiskContext.contracts` and to `StrategyContext.contract`, which
is the contract for that event's symbol. `BasicPortfolio(..., contracts=...)` takes it too, because the multiplier
is where a price becomes money: one contract at $5.00 costs $500, not $5. Everything that turns a price into an
amount honours it — cash, cost basis, marks, realised P&L, and the exposure, sizing and cash-allocation rules — so
a quantity stays a count of contracts and a premium stays a premium.

### 2.9 Order-Book Market Data
Alongside `Bar`, a data source may yield the two order-book event types. All three are `MarketEvent`s.
```python
@dataclass(frozen=True, slots=True)
class BookLevel:
    price: float
    quantity: float

@dataclass(frozen=True, slots=True)
class OrderBook:
    time_stamp: datetime
    symbol: str
    bids: tuple[BookLevel, ...]      # best first, descending price; repeated where the venue lists each order
    asks: tuple[BookLevel, ...]      # best first, ascending price
    sequence: int | None = None
    checksum: str | None = None
    # derived once on construction: best_bid, best_ask, spread, mid_price, spread_bps, bid_quantity, ask_quantity
    def is_two_sided(self) -> bool: ...
    def is_crossed(self) -> bool: ...
    def imbalance(self, depth: int = 5) -> float | None: ...
    def replace(self, **changes) -> "OrderBook": ...

@dataclass(frozen=True, slots=True)
class PublicTrade:
    time_stamp: datetime                 # exchange time
    symbol: str
    price: float
    quantity: float
    trade_id: str | None = None
    aggressor: SignalType | None = None  # side of the taker, when the feed reports it
    observed_at: datetime | None = None  # when this process saw it; None means == time_stamp

MarketEvent = Bar | OrderBook | PublicTrade

class Liquidity(str, Enum):
    MAKER = "maker"
    TAKER = "taker"
```

`ghosalquant.core.depth` reads a book: `without_orders(book, orders)` is the book less our own resting orders,
`sweep(book, side, quantity, limit_price=...)` is what an order would take at once (`sweep_levels` for one side), and
`price_at_depth(levels, quantity)` is the price where one side reaches that depth.

`OpenOrderView` is the read-only view of a resting order that brokers implementing `OpenOrderQueries` expose; it
appears in `StrategyContext.open_orders` (this symbol) and `RiskContext.open_orders` (all symbols).
`Signal`, `OrderDraft`, and `Order` carry first-class `limit_price` (``None`` means a market order) and `liquidity`
fields; `RiskManager.evaluate` copies them from the signal to the order and rules may tighten the limit on the draft.
`Order.declared_limit_price` also honours the older `metadata["limit_price"]` convention, `Order.is_limit` says whether
either is set, and `Order.effective_limit_price` falls back to `ref_price` for simulations. `Fill.liquidity` reports
maker/taker when the broker knows. `ghosalquant.core.metadata_keys` names the remaining metadata keys the framework
reads and writes (`ORDER_SLOT`, `MAX_ORDER_AGE_SECONDS`, `REASON`, ...), and `Signal.with_metadata(**updates)` returns
a copy with merged metadata.

### 2.10 Alternative Data
Anything a strategy reads that is not market data — balances, inventories, prices from another venue, a model's
output — arrives as a `DataPoint`:
```python
DataValue = str | int | float | bool | None

@dataclass(frozen=True, slots=True)
class DataPoint:
    time_stamp: datetime              # when the values reached the system
    symbol: str                       # the instrument the values are about
    dataset: str                      # the feed it came from, e.g. "firm_balances"
    values: Mapping[str, DataValue]   # read-only

SourceEvent = MarketEvent | DataPoint
```

A data point has one time: when the values reached the system, never when the request for them was sent. A source
built from history stamps each point no earlier than the data could have arrived. With every feed stamped on arrival
by the same clock, a replay orders events as the live system saw them.

`dataset` names the file the dataset is recorded in, so it is kept to letters, digits, `_`, `.` and `-`. Values are
flat and JSON-safe; a float must be finite. The mapping is read-only, and a point pickles and copies like the other
events.

A data point never marks the portfolio and never reaches the broker; it only wakes the strategy (§1.1, §4).

## 3 Data Sources
Data sources are subclasses of the abstract `DataSource` base class from `ghosalquant.data_layer.datasource_base`.
The base class requires implementation of:
```python
async def __aiter__(self) -> AsyncIterable[SourceEvent]: ...
```
Sources that only know about bars simply yield bars. `merge_datasources(*sources)` (`data_layer.merge`) combines
several sources into one time-ordered stream, with a stable tiebreak at equal time: public trade, then order book,
then bar, then data point — so a print can fill a resting order before the strategy sees the post-trade book. Data
comes last because nothing guarantees which feed reaches a live system first: a strategy handling a book stamped `t`
has not yet seen a data point stamped `t`.

`merge_datasources` waits for every source's next event, which suits recordings and history. Live sources go through
`merge_live(*sources, queue_size=1_000)` instead: it yields events in the order they arrive, so a slow poll never
holds back a book. One source is returned as it is. When a source fails, the merged stream raises its error and
stops the others.

### 3.1 Available Data Sources
| Class | Module | Description |
|---|---|---|
| `YFinanceDataSource` | `data_layer.yfinance_datasource` | Single-symbol historical data via yfinance. Accepts start/end as datetimes or Y/M/D integers. |
| `YFinanceMultiDataSource` | `data_layer.yfinance_multi_datasource` | Multi-symbol historical data via yfinance. Used by `Backtester.from_config()`. Supports session time filtering and multi-timeframe via `_YFINANCE_TFS` mapping. |
| `DataFrameDataSource` | `data_layer.dataframe_datasource` | Wraps an existing `pandas.DataFrame` and yields `Bar` objects row by row. Supports custom column names and optional symbol/timestamp columns. |
| `ListDataSource` | `data_layer.list_datasource` | Wraps a `Sequence[SourceEvent]` (bars, order books, public trades, data points) and yields them in order. Useful for testing. |
| `MergedDataSource` | `data_layer.merge` | K-way merge of several sources by `time_stamp`; built with `merge_datasources(...)`. |
| `ParquetPolygonDataSource` | `data_layer.parquet_polygon_datasource` | Reads Polygon OHLCV data from a local `.parquet` file. Supports date/session filtering and timeframe resampling. Driven by `Config`. |
| `DoltOptionsDataSource` | `data_layer.dolt_datasource` | Option chains from the free `post-no-preference/options` database on DoltHub (`dolt clone` it, ~8 GB). Real end-of-day bid and ask from 2019 across ~2,300 underlyings, so the spread is measured rather than modelled. The table carries no spot, so the underlier is recovered from the chain by put-call parity — within 0.2% of SPY's close on a checked month. Samples about three sessions a week, not every one. |
| `CboeEODDataSource` | `data_layer.cboe_datasource` | Cboe DataShop "Option EOD Summary" (`UnderlyingOptionsEODCalcs_*`), a paid daily file. The only source here with real NBBO: two quote snapshots a session with sizes, open interest, and the underlier's own bid and ask in the same rows, so nothing about the spread is modelled. Reads the download as it ships, zip and all. |
| `NSEDataSource` | `data_layer.nse_datasource` | NSE India end-of-day futures and options from an exchange bhavcopy: one `Bar` per contract per session, the near future emitted under the plain symbol so something tradeable stands in for the index, and a `ContractRegistry` built from the chain. Settlement prices only — the file carries no bid or ask, so none are invented. |
| `LiveAlpacaDataSource` | `data_layer.live_alpaca_datasource` | Live Alpaca data through the official `alpaca-py` SDK, an optional dependency (`pip install "ghosalquant[alpaca]"`) imported only when the stream is opened. `feed` picks the market as well as the quality: `iex`/`sip`/`delayed_sip` stream equities, `opra`/`indicative` stream options and carry no bars. Alpaca publishes top of book only, so `order_books` yields one level a side. Option symbols arrive unpadded (`AAPL240315C00172500`) and are converted to the padded OCC form the registry is keyed by. |
| `LiveIBKRDataSource` | `data_layer.live_ibkr_datasource` | Streams live IBKR data via `ib_insync` and steps down to delayed data when live market data is unavailable. `events` selects `bars` (throttled ticks -> `Bar`), `order_books` (`reqMktDepth` with `depth` rows -> `OrderBook`, at most every `book_resolution_sec`), and `trades` (tick-by-tick -> `PublicTrade`). Given a `ContractRegistry` it subscribes to registered options as options and emits them under their own symbol rather than their underlier's ticker. |
| `LivePolygonDataSource` | `data_layer.live_polygon_datasource` | Streams live (or 15-min delayed) data from Polygon's WebSocket API with automatic reconnection. `events` selects `bars` (`A`/`AM`, `1SEC` or `1MIN`), `quotes` (`Q` -> one-level `OrderBook`), and `trades` (`T` -> `PublicTrade`). |
| `RecordingDataSource` | `data_layer.recording_datasource` | Wraps any source and records every event on its way through, without changing what the strategy sees. |
| `RecordedDataSource` | `data_layer.recording_datasource` | Replays a recording as a time-ordered stream of market events and data points, filtered by kind, dataset, symbol, and time window. |
| `ShockedDataSource` | `data_layer.shocks` | Wraps any source and moves prices or thins depth, so a session can be replayed through a market that did not happen. |
| `LiveMergedDataSource` | `data_layer.merge` | Several live sources in arrival order; built with `merge_live(...)`. |
| `PolledDataSource` | `data_layer.polled_datasource` | Calls `fetch` every `every` (a `timedelta`) and yields a `DataPoint` per symbol it returns, stamped when the call returned. |

`PolledDataSource(dataset, fetch, *, every, clock=...)` turns any function into a feed. `fetch` may be plain or
`async`; a plain one runs in a worker thread so it never blocks the loop. It returns `{symbol: {name: value}}`, and
each poll yields one point per symbol, in symbol order, all stamped with `clock()` read after `fetch` returned. A poll that raises,
returns something other than a mapping or holds a value a `DataPoint` refuses is logged and skipped whole, so a
strategy never sees half a poll; the feed carries on at the next one. Polls start `every` apart. A poll that
overruns is followed by the next at once, and the polls it missed are not made up. The feed runs until it is cancelled.

The `datasource_factory.datasource_from_config(cfg)` function creates the appropriate data source from a `Config`
object: `yfinance` (`YFinanceMultiDataSource`), `polygon` (`ParquetPolygonDataSource`), `live_ibkr` and
`live_alpaca`. It raises `ConfigError` when `DATA` is missing, and when `TIME_RANGE` is missing for `yfinance` or
`polygon`. `DATA.events` (default `["bars"]`) selects the event kinds; only the live sources can provide
`order_books` and `trades`, and the factory rejects them for bar-only sources. The other sources in the table are
constructed directly.

## 4 Strategies
Strategies are subclasses of the abstract `Strategy` base class from `ghosalquant.execution.strategy_base`.

```python
class Strategy(ABC):
    def __init__(self, confidence_threshold: float = 0.5, max_qty: int = 10, min_qty: int = 0): ...

    @abstractmethod
    def on_start(self) -> None: ...

    @abstractmethod
    def on_market_data(self, bar: Bar) -> Signal | None: ...

    @abstractmethod
    def on_end(self) -> None: ...

    # Optional hooks with no-op defaults
    def on_order_book(self, book: OrderBook, context: StrategyContext) -> SignalResult: ...
    def on_public_trade(self, trade: PublicTrade, context: StrategyContext) -> SignalResult: ...
    def on_data(self, data: DataPoint, context: StrategyContext) -> SignalResult: ...
    def on_fill(self, fill: Fill) -> None: ...
    def on_order_accepted(self, order: Order, broker_order_id: str | None) -> None: ...
    def on_order_expired(self, order: Order, broker_order_id: str,
                         expired_at: datetime, context: StrategyContext) -> SignalResult: ...

    def calculate_quantity(self, confidence) -> float | None: ...
```

- `on_start()`: Called before any market data is received.
- `on_market_data(bar)`: Called for each `Bar`. Should return a `Signal` or `None`.
- `on_order_book(book, context)`: Called for each `OrderBook`. May return `None`, one `Signal`, or an iterable of
  signals (`SignalResult`). Default: no-op.
- `on_public_trade(trade, context)`: Called for each `PublicTrade`. Same contract. Default: no-op.
- `on_data(data, context)`: Called for each `DataPoint`, with the context for `data.symbol`. Same contract. A data
  point never marks the portfolio or reaches the broker, so an order it sends fills against the last book or bar the
  broker saw. Default: no-op.
- `on_fill(fill)`: Called after the `Portfolio` processed a fill. Default: no-op.
- `on_order_accepted(order, broker_order_id)`: Called after the `Broker` accepted an order. Default: no-op.
- `on_order_expired(order, broker_order_id, expired_at, context)`: Called when a resting order passed its time to
  live, at the moment it expired rather than when the symbol next ticked. Returns signals like `on_order_book`, so a
  strategy can requote there and then — timestamp the replacement with `expired_at`, or it is born expired.
  Default: no-op.
- `on_end()`: Called after all market data has been processed.
- `calculate_quantity(confidence)`: Built-in helper that returns `max_qty` if confidence >= threshold, else `min_qty`.
  Strategies may override this.

`StrategyContext` (`ghosalquant.execution.context`) is what the order-book and data hooks receive alongside the event:
```python
@dataclass(frozen=True, slots=True)
class StrategyContext:
    symbol: str
    position_quantity: float
    average_entry_price: float | None
    cash: float
    open_orders: tuple[OpenOrderView, ...]   # this symbol's resting orders, when the broker reports them
    risk: RiskContext
    # helpers: has_open_orders, open_buy_quantity, open_sell_quantity, open_orders_for(side), open_quantity_at(price, side)
```

`OrderBookStrategy` is a `Strategy` for which `on_order_book` is mandatory and `on_market_data` is a no-op — the
base class for strategies driven by books and prints rather than bars.

### 4.1 Included Benchmark Strategies
| Class | Module | Description |
|---|---|---|
| `BenchmarkBuyAndHold` | `bench.benchmark_buy_and_hold` | Sends a single `BUY` signal per symbol on first bar, then holds. Optionally includes a catastrophic stop loss. |
| `BenchmarkTrendVolTarget` | `bench.benchmark_trend_vol_target` | EMA crossover trend-following strategy with volatility targeting and position sizing. Uses EMA-20/80/200 and exponentially weighted volatility. |

## 5 Signal Sinks
Signal sinks implement the `SignalSink` protocol from `ghosalquant.execution.sinks`.

```python
class SignalSink(Protocol):
    async def on_signal(self, signal: Signal) -> None: ...
```

### 5.1 Available Sinks
| Class | Description |
|---|---|
| `PrintSink` | Prints the signal to the console, then forwards to next sink. |
| `DataFrameSink` | Records signal type, confidence, quantity, and metadata fields back into a DataFrame row matched by timestamp. |
| `ListSink` | Appends each signal to an internal list (retrievable via `get_signals()`). |

### 5.2 Chaining Signal Sinks
Signal sinks can be chained by passing a `next_sink` argument to the constructor:
```python
PrintSink(
    next_sink=ListSink()
)
```

## 6 Risk Management
Risk management sits between signal generation and order execution. The `RiskManager` (from
`ghosalquant.risk.risk_manager`) converts a `Signal` into an `Order` by running a pipeline of `RiskRule`s.

### 6.1 How it works
1. A `Signal` is converted into a mutable `OrderDraft`.
2. A `TARGET_WEIGHT` in the signal's metadata becomes the trade that brings the position to that share of equity,
   net of what is held and resting. A buy is capped at what the account can carry, keeping `cash_buffer`
   (default 1%) of equity unspent for the move before it fills.
3. Each `RiskRule` in the chain calls `apply(draft, context) -> bool`.
   - Rules can mutate the draft (e.g. resize quantity) or return `False` to block the order entirely.
4. If all rules pass and the draft has a positive quantity, an immutable `Order` is created and returned. A draft
   that still has no quantity is dropped with a warning, once per symbol.

### 6.2 Available Risk Rules
| Rule | Description |
|---|---|
| `MaxOpenPositions` | Blocks `BUY` orders when the number of open positions reaches a configured limit (default 3). |
| `ConfidenceSizer` | Linearly interpolates quantity between `min_quantity` and `max_quantity` based on signal confidence. Blocks the order if the resulting quantity is zero. |
| `RegimeFilter` | Blocks or penalises orders based on `draft.metadata["regime"]`. |
| `DrawdownKillSwitch` | Reduces or blocks new `BUY` orders based on portfolio drawdown; a subclass overrides `exempt` to admit chosen orders. |
| `CorrelationFilter` | Blocks new `BUY` orders when the proposed symbol is too correlated with currently held symbols. Waits for its `lookback` window to fill before acting; `ramp_up` buys an earlier, weaker answer. |
| `IntegerQuantity` | Rounds the draft down to whole tradable units (`lot_size`), dropping one that rounds away. |
| `SignalQuantityCap` | Holds a sizer to the `max_quantity` the signal asked for, so capital-based sizing cannot exceed the size the strategy could actually see. |
| `SymbolCapitalFractionSizer` | Sizes a `BUY` by the money it should spend rather than the units it should buy, topping up towards each symbol's share of capital. `presized_key` leaves a buy sized from its own budget alone. |
| `FractionalKellySizer` | Sizes a `BUY` at `fraction` of the Kelly stake computed from the signal's `confidence`, `take_profit` and `stop_loss`, capped at `max_notional_fraction` of sizing capital. Blocks a buy with no edge. |
| `MaxSymbolExposure` | Caps one symbol's notional as a fraction of sizing capital, counting resting buys and charging a taker's fee (or the order's `RISK_UNIT_COST`) into the ceiling. Trims rather than blocks where there is room. |
| `CashAllocationRule` | Keeps dry powder: trims a `BUY` to the tightest of the account, symbol, bucket and per-order ceilings on how much may sit in resting buys. |
| `BuyingPower` | Trims an order to what the account's cash and margin can carry beside its resting orders. `buffer` keeps back a share of equity. Closing is always allowed. |
| `LongOnly` | Trims a `SELL` to the part of the position no resting sell offers. |
| `PriceCollar` | Blocks a buy limited more than `max_deviation` above the last price, or a sell that far below it. |
| `TickRounding` | Rounds a limit price to one the venue accepts. A buy floors and a sell ceilings, so it can only move the price in the trader's favour. `tick_size_by_symbol` overrides the default per instrument. |

Rules report through `logging`, one logger per rule module, so a backtest is quiet unless you ask for it.

A quote taken from a book mid and sized by capital lands between ticks and at a fractional quantity — `193.375`
for `18.1000155` shares — and a real venue rejects both. `TickRounding` and `IntegerQuantity` are what make a
sized order tradable, so a live chain wants them last. `ghosalquant.util.rounding` holds the primitives
(`floor_to_tick`, `ceil_to_tick`, `round_to_tick`); they use `Decimal` because a binary float cannot hold `193.375`
and `round(193.375, 2)` answers `193.38` while `round(0.125, 2)` answers `0.12`.

`Window(size, ramp_up)` in `ghosalquant.risk.types` is how a rule reads `RiskContext.price_history` safely.
`window.of(series)` returns the last `size` observations, or `None` while fewer than `ramp_up` of them exist —
`ramp_up` defaults to `size`, so a rule waits for the window it asked for. Slicing the history directly instead
returns whatever is there, and a correlation over three points is noise a rule then acts on.

`sizing_capital(context, capital=..., reference_capital=...)` in `ghosalquant.risk.sizing` is what the
capital-aware rules size from. It is fixed at `capital` until `reference_capital` is given, and then scales with
`RiskContext.current_equity` so a book in drawdown sizes down instead of letting each order become a larger share
of what is left.

`CashAllocationRule`'s `classify(side, metadata)` buckets new and resting orders alike, and `is_priority` picks the
orders `priority_total_fraction` applies to; `cash_ceilings(...)` returns the four ceilings and what rests under each
for a caller that sizes outside a `RiskManager`. `plan_cash_reclamation(...)` returns the resting `order_slot`s to
cancel to fund a better order on the same symbol: those `eligible` admits, in `weakest_first` order. It plans only;
cancelling is the caller's, through `Broker.cancel_open_orders`.

### 6.3 Building from Config
`build_risk_manager(risk_config)` in `ghosalquant.risk.builder` constructs a `RiskManager` from a `RiskConfig`
(parsed from the `RISK` section of `config.yaml`), with the rules in list order and `cash_buffer`. A rule's `name`
is its class name, except `CashAllocation` for `CashAllocationRule`. The remaining keys are its parameters, named as
in the constructor (for `CashAllocation`, the `CashAllocationConfig` fields plus `capital` and `reference_capital`).
An unknown name raises `ValueError`. Callable parameters, and `FractionalKellySizer`, are available only in Python.

`RiskManager(rules=None)` uses `MaxOpenPositions()` and `ConfidenceSizer()`; pass `rules=[]` for none.

## 7 Backtesting
Backtesting is handled by the `Backtester` base class from `ghosalquant.backtester.backtester_base`.

### 7.1 `Backtester`
- **Constructor**: Accepts `strategy`, `data_src`, and optionally `signal_destination`, `portfolio`, `risk_manager`,
  `broker`, `config`, `contracts`, `mark_policy` and `snapshot_interval`. If no portfolio is given, a `BasicPortfolio`
  with 10,000 initial capital is created. If no risk manager is given, one is built from `config.risk` when
  `config.system.use_risk_manager` is set (the default), and one with no rules otherwise.
- **`Backtester.from_config(strategy, config_path=..., config=...)`**: Class method that takes a `Config` or loads one
  from YAML, creates the appropriate `DataSource` via `datasource_from_config`, and wires everything together. The
  config needs `DATA` and `TIME_RANGE`.
- **`run() -> BacktestKPMs`**: Runs the backtest synchronously.
- **`run_async() -> BacktestKPMs`**: Runs the backtest within an existing async event loop.
- Post-run properties: `equity_curve`, `realised_pnl`, `unrealised_pnl`, `total_pnl`, `kpms`.

### 7.2 `DataFrameBacktester`
A convenience subclass of `Backtester` for when you already have market data in a `pandas.DataFrame`. It:
- Creates a `DataFrameDataSource` from the DataFrame.
- Attaches a `DataFrameSink` to annotate the DataFrame with signal/confidence/quantity columns.
- Takes `config=` (a `Config`), `config_path=` (YAML) or neither (`Config()`), for the broker and risk rules.
  `DATA` and `TIME_RANGE` are not needed: the DataFrame supplies the bars and dates.
- Trades the bars as `symbol`, else the first of `SYSTEM.symbols`.
- Handles `MultiIndex` column flattening (e.g. from multi-ticker yfinance downloads).

### 7.3 Risk-Adjusted Metrics
`ghosalquant.metrics.risk_adjusted_metrics(equity_curve, *, init_capital, risk_free_rate=0.0)` returns Sharpe,
Sortino, Calmar, annualised return, return and downside volatility, and max drawdown. It accepts an iterable of
`EquityPoint` or a `pandas.DataFrame`, and the curve does not have to be evenly spaced: periods per year are inferred
from elapsed time, so an event-driven curve annualises correctly. `risk_free_rate` is annual. Ratios that are not
meaningful for the path (a flat curve, a single point, no losing period) come back as `None` rather than an
artificial infinity. `deposits`, as `(time, amount)` with withdrawals negative, keeps money paid into the account
from counting as a return.

`calculate_kpms(portfolio)` calls it, so every backtest reports these alongside win rate and PnL. Also available:
`max_drawdown(equity)` over any iterable of values and `format_metric(value, fmt)`, which renders `None` and
non-finite values as `n/a`.

`markouts(fills, marks, horizons)` reports what fills were worth each horizon later, in basis points of notional and
positive in our favour. A horizon of zero is the edge at the fill. `contracts` supplies the multipliers.

### 7.4 Performance Gates
`ghosalquant.metrics` also provides a small go/no-go checklist for deciding whether a change is worth promoting.
A `GateSpec` names a metric, a comparator, and a threshold; both sides may be literals or a `MetricRef` naming metric
keys (the first present one wins), `offset` requires a margin over the threshold, and `magnitude` compares absolute
values, which is how drawdowns are compared. A metric that is `None` fails its gates, and one that is missing raises.

```python
from ghosalquant.metrics import GateSpec, MetricRef, evaluate_gates, with_winner_concentration

spec = [
    GateSpec("beats_bnh", MetricRef("strategy_return_pct", "return_pct"), ">=",
             MetricRef("benchmark_return_pct"), offset=2.0, message="must beat B&H by 2pp"),
    GateSpec("sharpe", MetricRef("sharpe_ratio"), ">", MetricRef("benchmark_sharpe")),
    GateSpec("drawdown", MetricRef("max_drawdown"), "<=", MetricRef("benchmark_max_drawdown"),
             offset=0.05, magnitude=True),
    GateSpec("enough_trades", MetricRef("closed_trades"), ">=", 30.0),
    GateSpec("concentration", MetricRef("largest_winner_realised_pnl_share"), "<=", 0.5),
]

evaluation = evaluate_gates(with_winner_concentration(metrics), spec)
print(evaluation)              # PASS/FAIL plus a line per check
evaluation.passed, evaluation.failures
```

`winner_concentration_shares(metrics)` reports how much of the positive realised PnL came from the best and the best
two closed trades — the cheapest check against a result that rests on one lucky trade. It reads precomputed shares
when present, otherwise derives them from `closed_trade_pnls`, and returns infinities when nothing was won so the
gate fails rather than passing vacuously. `with_winner_concentration(metrics)` returns the mapping with those shares
added.

## 8 Portfolio Management
Portfolio management is defined by the `Portfolio` protocol from `ghosalquant.portfolio.portfolio_base`.

```python
class Portfolio(Protocol):
    async def process_fill(self, fill: Fill) -> None: ...
    async def process_cash_flow(self, flow: CashFlow) -> None: ...                 # realised P&L, not a fee
    def mark(self, symbol: str, price: float, time_stamp: datetime) -> None: ...   # records a price, no snapshot
    def update_equity(self, bar: Bar) -> None: ...                                  # mark + snapshot
    def snapshot_equity(self, time_stamp: datetime, prices: dict[str, float]) -> None: ...
    def average_entry_price(self, symbol: str) -> float | None: ...

    @property
    def closed_trades(self) -> Iterable[Trade]: ...
    @property
    def equity_curve(self) -> Iterable[EquityPoint]: ...
    @property
    def realised_pnl(self) -> float: ...
    @property
    def unrealised_pnl(self) -> float: ...
    @property
    def total_pnl(self) -> float: ...
    @property
    def final_balance(self) -> float: ...
    @property
    def open_trades(self) -> Iterable[Trade]: ...   # the open lots, for valuation
    @property
    def fill_count(self) -> int | None: ...         # fills booked; None if not counted
```

### 8.1 `BasicPortfolio`
The default implementation (`ghosalquant.portfolio.basic_portfolio`). Key behaviours:
- **`process_fill(fill)`**: Opens a trade on `BUY` fills (deducting cash for notional + commission) and closes trades
  on `SELL` fills using LIFO order. Supports partial closes. A fill carrying an `execution_id` is applied once and
  only once — a venue can report the same execution twice, and applying it again invents a position the account
  never held. Fills without one (a simulated broker has none) are applied as before.
- **Every fill is booked**, whatever it does to cash: the broker has filled it. `BuyingPower` (§6.2) and
  `TARGET_WEIGHT` (§6.1) keep orders within the account.
- **`fill_count`**: Fills that changed cash or a position, so a duplicate fill is not counted.
  `calculate_kpms` reports it as `BacktestKPMs.fills`.
- **Positions are signed.** A fill nets against what is held: it opens, reduces, or reverses through flat, so a
  sell with nothing to sell opens a short rather than doing nothing. That is how selling premium works, and it is
  what `open_qty_by_symbol` being negative means. What may be shorted is a risk rule's business (`BuyingPower`,
  `LongOnly`), not the portfolio's.
- **`adopt(cash, positions)`**: Start from what the account actually holds instead of from `init_capital`. A live
  session inherits cash and positions this process did not create, and every capital-aware risk rule sizes from
  equity, so starting flat means sizing against a number nobody chose. Must be called before any fills.
  `IBKRBroker.account_snapshot()` returns exactly what it takes.
- **`mark(symbol, price, time_stamp)`**: Updates the last known price for a symbol without recording an
  `EquityPoint`; the `ExecutionSystem` decides when a snapshot is due.
- **`update_equity(bar)`**: `mark(...)` followed by a snapshot (an `EquityPoint` per bar).
- **`average_entry_price(symbol)`**: Open cost divided by open quantity, or `None` when flat.
- Tracks `fees_paid` separately.

The applied-execution set is in memory. Across a restart the venue is the authority: `adopt` re-seeds positions
from the account, and `ExecutionSystem`'s journal (§15.4) is what stops a fill being applied twice.

`ghosalquant.portfolio.marks` holds the `MarkPolicy` (`MID`, `CONSERVATIVE` or `BARS`) and the `mark_from_book` /
`mark_from_trade` functions it uses. A `mark_policy` is any `Marker`. `FairValueMarks(FairValueConfig(depth=...))` is
one for markets that trade rarely: the median of the last price and of quantity-weighted median prices over each
half-life, each held between the prices where `depth` is bid and offered. `to_dict` / `from_dict` save its state.

### 8.2 Executable Valuation
`PortfolioValuationEngine` (`ghosalquant.portfolio.valuation`) values a portfolio three ways at once:

- **marked NAV** — cash plus quantity × last price, the ordinary accounting series;
- **liquidation equity** — cash plus the net proceeds of selling out into the displayed bids, after the exit fee,
  net of our own resting orders when `books_include_open_orders=True` and `open_orders` are supplied;
- **risk equity** — cash plus, per position, `min(net proceeds, acquisition cost of the sellable slice)`, and nothing
  for inventory there is no bid for. Capping at cost means an unrealised gain or a thin high quote never inflates
  buying capacity, which is what makes it the right series to feed `DrawdownKillSwitch`.

**A book is optional.** A symbol with no book, a stale one (`stale_after_seconds`), one invalidated by
`invalidate_book(symbol, at)` or by a later print passed to `observe_trade`, or one marked untradable by
`set_tradable(symbol, False)` is not sold into. With `value_unbooked_at_mark=True` (the default) it counts at its mark
capped at cost, so a bar-only portfolio is valued normally; with `False` it counts as nothing, the stricter reading
when every symbol is expected to have a book. Each `SymbolValuation` reports `book_stale`, `book_invalidated` and
`tradable`.

A simulated broker's book after our own fills can differ from the venue's: `observe_book(book, executable_book)`
judges staleness on the first and walks depth on the second. Orders resting at one price are sold into as one
level, in whole lots when `lot_size` is set. Valuations are cached per symbol, so `risk_equity(...)` is cheap enough
to ask for on every event, and `change_token(...)` is equal whenever a snapshot would be.

```python
engine = PortfolioValuationEngine(taker_fee_bps=7.5, stale_after_seconds=60.0)
engine.observe_book(book)                      # whenever a book arrives
snapshot = engine.snapshot(now, portfolio=portfolio, open_orders=broker.open_order_views())
snapshot.risk_equity, snapshot.marked_nav, snapshot.executable_liquidation_equity
```

`observational_snapshot(...)` values without raising the peak or caching, for audits; `value_portfolio(...)` is the
same valuation as a pure function.

Supporting pieces: `liquidate_into_bids(quantity, bids, *, taker_fee_bps)` walks displayed depth once and returns a
`DepthLiquidation`; `profitable_bid_liquidation(...)` restricts that to the contiguous depth clearing a net-price
floor; `LotLadder` (`ghosalquant.portfolio.lots`) holds a symbol's open lots in LIFO order with prefix sums so
`cost_of(quantity)` is a bisect.

## 9 Brokers
Brokers are subclasses of the abstract `Broker` base class from `ghosalquant.brokerage.broker_base`.

```python
class Broker(ABC):
    async def connect(self) -> None: ...      # Optional, no-op by default
    async def disconnect(self) -> None: ...   # Optional, no-op by default
    def on_bar(self, bar: Bar) -> None: ...   # Optional, used by simulation brokers
    def on_order_book(self, book: OrderBook) -> OrderBook: ...   # Optional; returns the book the strategy sees
    def on_public_trade(self, trade: PublicTrade) -> None: ...  # Optional
    def on_market_event(self, event: MarketEvent) -> MarketEvent: ...  # Routes to the three hooks above

    @abstractmethod
    def submit(self, order: Order) -> str | None: ...

    @abstractmethod
    def get_fills(self) -> list[Fill]: ...

    def get_cash_flows(self) -> list[CashFlow]: ...   # Optional, none by default
```

A broker may additionally implement the `OpenOrderQueries` protocol (`ghosalquant.brokerage.open_orders`) —
`open_order_views(symbol=None)` and `cancel_open_orders(symbol, side=None, order_slots=None)` — in which case the
`ExecutionSystem` fills `StrategyContext.open_orders` and `RiskContext.open_orders` from it. `SimBroker` and
`IBKRBroker` do.

### 9.1 `SimulatedBroker` and its presets
Simulation is one broker plus a pluggable market model. `SimulatedBroker`
(`ghosalquant.brokerage.simulation`) owns everything that is not microstructure — submission,
latency, rejection, the working-order registry, time-to-live expiry, cancellation, commission and
fill delivery — and delegates "what does this resting order fill against this event?" to a
`FillModel` (`ghosalquant.brokerage.fills`). Commission is likewise a model:
`PerShareCommission` or `MakerTakerCommission` (`ghosalquant.brokerage.commissions`), charged on
notional that includes a contract's multiplier when the broker has the `ContractRegistry`.

```python
SimulatedBroker(
    QueueAwareFill(public_trade_participation=0.5, lot_size=1.0),
    commission=MakerTakerCommission(maker_rebate_bps=2.0, taker_fee_bps=6.0),
    max_latency_ms=250, reject_probability=0.01, max_order_age_seconds=300.0,
)
```

Because the lifecycle is shared, latency, rejection, TTL expiry, order slots and
`OpenOrderQueries` are available to every model rather than to whichever broker happened to
implement them. All random draws come from one `random.Random(seed)`; `seed` defaults to `0`, so
repeating a run gives the same fills, and `seed=None` seeds from the OS. A venue model that books
more than the fill itself extends `on_fill(fill)`, called as each fill is booked.

Two fill models ship:

| Model | Fills against | Use for |
|---|---|---|
| `BarParticipationFill` | `Bar`s only | OHLCV backtests |
| `QueueAwareFill` | `OrderBook`s and `PublicTrade`s | level-2 strategies |

`SimBroker` and `OrderBookSimBroker` are presets over that core with the same constructor
arguments they always had, so existing code and `BROKERAGE` config keep working.

### 9.2 `SimBroker` (bar participation)
An eligible order takes a share of the bar's volume, priced from the bar open plus half-spread,
slippage and participation-based impact, clamped to the bar's range; a limit the modelled price
does not reach rests until a later bar. Configurable: spread, slippage mean/std, commission per
share, partial fill probability, reject probability, maximum participation per bar volume,
participation impact, latency range, and `seed` (§9.1), with the same defaults as
`SimBrokerConfig`.

Order books and public trades advance the clock but fill nothing. A bar model has no view of
depth or queue position, so it reports no `Fill.liquidity`. For level-2 data use
`OrderBookSimBroker` — assuming a resting order crosses the touch would make every passive
strategy look like a taker.

### 9.3 `OrderBookSimBroker` (queue aware)
A queue-aware broker for L2 order books. Use it whenever the data source yields `OrderBook`s.

- A **taker** order sweeps the displayed levels up to its limit immediately and never rests.
- A **maker** order rests behind the quantity already displayed at its price
  (`OpenOrderView.queue_ahead_quantity`) and fills only when a `PublicTrade` trades through that
  price and consumes the queue ahead of it, or when the book itself crosses its limit.
- Whoever crosses pays the resting side's price: an order that is marketable **on submission**
  takes the level price as a taker, while an order the book later crosses keeps **its own limit**.
  With latency, an order that crossed when it was sent takes the first book after it arrives, if it
  still crosses.
- One print is shared across eligible orders by price-then-time priority, the queue ahead of each
  drawing on it too, and `public_trade_participation` caps how much of a print at an order's own
  price can reach it; a print through the order's price fills it first. A symbol's repeated
  `trade_id`s are ignored.
- `lot_size` floors fills to whole units; `maker_rebate_bps` is credited as a negative
  `Fill.commission` while `taker_fee_bps` is charged. Both fee arguments are required.
- Depth the broker consumes is withheld from the book returned by `on_order_book` until the venue
  redisplays it, so the same liquidity cannot be taken twice. `adjusted_book(book)` exposes that
  view directly and `observe_unchanged_book(book)` records a book without re-running matching. A
  venue model that knows a level was requoted in full says so with `fill_model.redisplayed(...)`.

### 9.4 `IBKRBroker`
A live broker implementation (`ghosalquant.brokerage.ibkr`) using `ib_insync` to connect to Interactive Brokers TWS
or Gateway. Supports:
- Async connect/disconnect.
- Submitting market or limit orders via the IBKR API (a `LimitOrder` when the order carries a limit).
- Receiving fills through the `execDetailsEvent` callback, with a second `execId` check over `ib_insync`'s own.
- Reporting and cancelling resting orders (`OpenOrderQueries`), read from what IB says it is working rather than
  from this process's memory, so an order placed before a restart is still visible. `MaxSymbolExposure` and
  `CashAllocationRule` measure committed capital from `RiskContext.open_orders`, which stays empty for a broker
  that cannot report — so without this they were blind live.
- Expiring the resting orders it placed on the same rule as a simulated broker (`order_expires_at`: the order's
  `MAX_ORDER_AGE_SECONDS`, else the broker's `max_order_age_seconds`). Past that time the order is cancelled at IB
  and `on_order_expired` fires. IB confirms a cancel later, so the order stays in `open_order_views` until then, and
  a fill already on its way still arrives. Without `state_path`, a restart forgets the time to live.
- Following a simulated broker's other order rules. `Liquidity.TAKER` goes out immediate-or-cancel, because a taker
  never rests. A maker is a plain limit order: if it crosses it takes, as in simulation. `CANCEL_REMAINDER_AFTER_FIRST_FILL`
  cancels the rest on the first execution. `max_order_age_events` cancels after that many events for the symbol,
  counting from zero again after a restart. `cancel_open_orders` takes `order_slots`.
- Reporting `Fill.liquidity` from IB's `lastLiquidity`.
- Sending one cancel per order per connection, because `ib_insync` takes any error from IB as the order being cancelled.
- Commission taken from IB's `commissionReport` rather than left empty.
- Routing whatever the registry describes: `ib_contract` builds an IBKR `Option` for a symbol registered as one and
  a `Stock` otherwise, and `ib_symbol` names what comes back. An option's IB `symbol` is its *underlier*, so
  without this every option fill and resting order would be reported against the stock and net into it.

- `account_snapshot()` returns cash and positions shaped for `BasicPortfolio.adopt`, so a live session starts from
  what the account holds rather than from `init_capital`.

Set `state_path` and two more things survive a restart. Submitted orders are kept, so a resting order still reports
the metadata its strategy set — without it the cash-allocation buckets and `order_slot` matching quietly stop
working. And an order is written down *before* it is sent, so an acknowledgement lost to a timeout leaves a record:
`indeterminate_orders()` reports it on the next start rather than the order being forgotten or blindly resent.
Because IB order ids restart with the session, a stored order is only trusted when it still describes what the
venue is reporting.

What it still does not do: resolve those indeterminate orders for you. Deciding whether one reached the venue means
comparing against `open_order_views` and the account's executions, and getting it wrong sends the order twice.

### 9.5 Broker Builder
`build_broker(broker_config, contracts=...)` in `ghosalquant.brokerage.builder` constructs a `SimBroker` or
`IBKRBroker` from a `BrokerConfig` dataclass.

## 10 Configuration
The system is configured with a `Config` dataclass from `ghosalquant.util.config`. Every field has a default, so
`Config()` is a working backtest setup: one symbol (`ASSET`), `1D` bars, a simulated broker with default parameters
and no risk rules. Build one in Python, or read one from YAML with `Config.from_yaml(path)` (`load_config` is the
same function). Invalid values raise `ConfigError`.

Credentials come from the environment and nowhere else. `load_config` loads a `.env` first (the one beside the
config, else the nearest above the working directory) without overriding anything already set, so a real environment
still wins. `POLYGON_API_KEY`, `ALPACA_API_KEY` and `ALPACA_API_SECRET` are the variables; `.env.example` lists
every variable the code reads and `.env` is gitignored. A key written into the config file is *refused* rather than
ignored — ignoring it would leave the key sitting in a file that gets committed sooner or later.

`DATA.static` sets where the downloaded parquet datasets live and what the Polygon downloader requests
(`agg_multiplier`, `agg_timespan`, `start_lookback_days`). `listEditor` and `staticUpdater` read it through
`configure(settings)`. The default paths are in the package's `data_layer/data` directory, not the working
directory.

### 10.1 Config Structure
The YAML is split into the following sections:

- **`SYSTEM`** (required): Execution parameters.
  - `symbols`: A ticker or a list of tickers.
  - `main_timeframe`: Bar timeframe of the `yfinance` source (e.g. `1D`, `1H`, `5Min`).
  - `execution_timeframe`: Bar timeframe the `polygon` source resamples to, at least its `base_resolution`.
  - `fresh_candles`: Whether the Polygon parquet source updates its data before running (default `False`).
  - `use_risk_manager`: Whether to apply the `RISK` rules (default `True`). With `False` the risk manager runs with no
    rules.
- **`DATA`** (optional): Data source selection and settings. Only `datasource_from_config` reads it, so a
  `DataFrameBacktester` doesn't need it.
  - `source`: `"yfinance"`, `"polygon"`, `"live_ibkr"` or `"live_alpaca"`.
  - `events`: Event kinds to stream: `"bars"` (default), `"order_books"`, `"trades"`.
  - `polygon`: `parquet_path`, `base_resolution`. The key comes from `POLYGON_API_KEY`.
  - `live_ibkr`: `host`, `port`, `client_id`, `bar_resolution_sec`, `depth`, `book_resolution_sec`.
  - `alpaca`: `endpoint`, `feed`. The key and secret come from `ALPACA_API_KEY` and `ALPACA_API_SECRET`.
  - `yfinance`: No settings.
  - `static`: Dataset paths and downloader settings (see above).
- **`TIME_RANGE`** (optional): Bounds for loading history; required with a `yfinance` or `polygon` source.
  - `start_date`, `end_date`: Date range.
  - `session_start_time`, `session_end_time`: Intraday session window.
- **`RISK`** (optional): Risk rules applied when `use_risk_manager` is `True`.
  - `rules`: A list of rule definitions, each with a `name` and rule-specific parameters.
  - `cash_buffer`: Share of equity a `TARGET_WEIGHT` buy leaves in cash (default `0.01`).
- **`BROKERAGE`** (optional): Broker configuration. If omitted, `load_config()` defaults to a simulated broker with default parameters. `BROKERAGE.type` selects the active broker, and inactive broker-specific sections are ignored.

### 10.2 Allowed Timeframes
`1Min`, `5Min`, `15Min`, `30Min`, `1H`, `2H`, `4H`, `1D`, `1W`, `1M`

### 10.3 Example `config.yaml`
```yaml
SYSTEM:
  symbols: ["NVDA", "SPY"]
  main_timeframe: "1D"
  execution_timeframe: "5Min"
  fresh_candles: False
  use_risk_manager: True

DATA:
  source: "yfinance"
  yfinance: {}
  # live_ibkr:
  #   host: "127.0.0.1"
  #   port: 7497
  #   client_id: 2
  #   bar_resolution_sec: 1

TIME_RANGE:
  start_date: "2024-01-01"
  end_date: "2025-12-31"
  session_start_time: "09:00"
  session_end_time: "17:00"

RISK:
  cash_buffer: 0.01
  rules:
    - name: "MaxOpenPositions"
      max_open_positions: 3
    - name: "ConfidenceSizer"
      min_quantity: 0.0
      max_quantity: 10.0

BROKERAGE:
  type: "simulated"
  mode: "paper"
  sim:
    spread_bps: 2.0
    slippage_mean_bps: 0.5
    slippage_std_bps: 1.0
  # ibkr:
  #   host: "127.0.0.1"
  #   port: 4002
  #   client_id: 1
```

## 11 Visualisation
`ghosalquant.util.visualisation` provides `plot_equity_curve()` for plotting equity curves using `matplotlib`.

```python
def plot_equity_curve(
    equity_curve: Iterable[EquityPoint],
    *,
    title: str = "Equity Curve",
    label: str = "Equity",
    show_realised_unrealised: bool = False,
    ax: plt.Axes | None = None,
) -> plt.Axes:
```
- Pass an existing `ax` to overlay multiple equity curves on the same chart (useful for strategy comparison).
- Set `show_realised_unrealised=True` to generate a second figure showing realised vs unrealised PnL over time.

## 12 Backtest UI (Prototype)
A prototype GUI (`ghosalquant.backtest_ui`) built with `customtkinter` that lets users select a config file and
strategy file, then runs a `DataFrameBacktester` in a subprocess and displays logs and plots. This is experimental and
not part of the core library. Install it with `pip install "ghosalquant[ui]"` and launch it with `ghosalquant-ui`.

## 13 Recording and Replay
`ghosalquant.recording` writes a live market-event stream to disk so it can be replayed later.

### 13.1 Durable Storage
`SegmentedParquetWriter` (`recording.storage`) appends JSON records to a write-ahead log and seals full logs as
immutable zstd Parquet segments in a sibling `.segments` directory.
- The active log is a plain `.jsonl` file, so a crash loses at most what the OS had buffered.
- It rotates past `rotate_bytes` (32 MiB), or at `rotate_seconds` (24 h) holding at least
  `min_age_rotation_bytes` (1 MiB).
- Sealing checks the segment's row count and a SHA-256 of its records before deleting the log. A sealed segment is
  never rewritten.
- A log left unsealed by a crash is sealed on the next open.
- A half-written final record is dropped by readers and truncated before the next append, so one lost record cannot
  make the stream unreadable. A record that fails to parse anywhere else raises.
- One writer per stream, held by a lock file.

Readers do not need to know which part of a stream is sealed:

| Function | Purpose |
|---|---|
| `iter_stream_records(path)` | Every record in order, across sealed segments and the live log, duplicates dropped. |
| `iter_stream_records_with_provenance(path)` | The same, plus the file and line each came from. |
| `last_stream_record(path)` | The newest record, read from the tail. |
| `stream_source_files(path)` | The files backing a stream, sealed segments preferred over their logs. |
| `discover_logical_streams(root)` | Every stream under a directory, named by its `.jsonl` path. |
| `segment_metadata(path)` | A sealed segment's provenance. Segments stamped before this package was upstreamed are still read. |
| `read_checkpoint` / `write_checkpoint` | Recorder state, replaced atomically. |

### 13.2 Recorders
| Recorder | Stream | Behaviour |
|---|---|---|
| `OrderBookRecorder` | `order_book_events.jsonl` | Writes a book only when it changes, to `depth` levels when capped, or after a silence longer than `max_gap_seconds`. |
| `PublicTradeRecorder` | `public_trades.jsonl` | Drops prints already seen, by symbol and id, against a bounded window (`max_tracked_trade_ids`). A print with no id is always recorded. |
| `BarRecorder` | `bars.jsonl` | Writes bars as they arrive. |
| `DataRecorder` | `data/<dataset>.jsonl` | Writes a symbol's values only when they change, or when they come back after the symbol missed an observation. Each time the dataset was observed is kept once, in `data/times/<dataset>.jsonl`. |
| `MarketEventRecorder` | all of the above | Routes a mixed stream by type, and data points by dataset, opening each stream on first use. |

Each keeps a checkpoint beside its stream. The stream is the write-ahead record, so a process killed between
appending a record and replacing its checkpoint is repaired on the next open by replaying the stream.

`recording.events` converts events to records and back (`market_event_record`, `market_event_from_record`), so a
recording is readable without the framework. A data point's record nests its values under `values`, so a value named
like a clock (`updated_at`) is kept as state. Its `observed_at` is its `time_stamp`;
recording one as observed at another time raises.

A poll's points share one time, so a dataset keeps each time it was observed once, numbered, in its times stream. A
data interval names the stretch of those times its record stood through
(`INTERVAL_FIRST_TIME_INDEX_COLUMN` and the count), so its repeats replay at their exact times, and a feed that
stopped and came back unchanged replays with the same gap. A symbol missing from one observation ends its interval:
the interval is written with the next time and leaves the checkpoint, so the checkpoint holds only the symbols still
being observed. A feed whose symbols come and go, such as one series per trading day, keeps a small checkpoint.

### 13.3 State Intervals
A polled feed repeats the same book many times. Storing every repeat wastes space; storing only the changes loses
the fact that the book stood still. `recording.intervals` keeps both: repeats extend the last record's observation
interval, and the next record carries the closed interval in `previous_snapshot_interval`. Each symbol's final open
interval lives in the checkpoint.

- `interval_observation_times(row)` recovers when a state was observed, exactly from recorded offsets or otherwise
  reconstructed from the cadence. `iter_interval_observation_times(row)` walks them one at a time.
- `iter_rehydrated_records(rows)` expands change-only records back into the full observation series. It holds
  nothing between rows, so it also works as a cursor into a single record.
- `record_state(row)` strips clocks and recorder bookkeeping; `state_checksum` hashes what is left. Inclusion by
  default, so a newly recorded field creates state transitions rather than being compressed away.

### 13.4 Recording and Replaying a Session
```python
from ghosalquant.data_layer import RecordedDataSource, RecordingDataSource

live = RecordingDataSource(LiveIBKRDataSource(...), "recordings/2026-03-02")
await ExecutionSystem(live, strategy, portfolio=portfolio, risk_manager=risk, broker=broker).run()

replay = RecordedDataSource("recordings/2026-03-02")
await ExecutionSystem(replay, strategy, portfolio=portfolio, risk_manager=risk, broker=OrderBookSimBroker(...)).run()
```
`RecordingDataSource` yields exactly the events it records, so the live run is unaffected. `RecordedDataSource`
merges the recorded streams back into one time-ordered stream, narrowed by `kinds`, `datasets`, `symbols`, `start`
and `end`. Datasets are kind `"data"`; `recorded_datasets()` lists them. `symbols` narrows every kind, so to replay
some instruments with all of a dataset, merge two recorded sources. Prints replay when they traded, so run it with
`replay_observed_at=True` (§1.1).

Books are stored only when they change, but a replay puts the repeats back by default, so a strategy is woken as
often as it was live. A strategy that pulls its quote after thirty stale seconds needs a tick during those seconds
to notice. Pass `rehydrate_unchanged=False` for the changes only. Data points come back the same way, each at the
exact time it was observed, reading the dataset's times stream once at eight bytes a time.

Restoring the repeats stays streaming. Each record becomes a cursor holding one row at a time, ordered in a heap by
observation time; reading a record at `t` releases everything before `t`, since nothing later can be older than the
record it belongs to. The heap holds one row per symbol in flight, not the expanded timeline. The stream is read
twice whatever the symbol count: once to index the intervals (a record carries the interval of the one before it)
and once to replay.

A replay drives a strategy the same way the live session did — same events, signals, orders, fills, PnL and equity
curve — with one exception. Change detection hashes the symbol and the levels, not `sequence`, so a reconstructed
observation has no sequence number of its own and reports `None`; reusing the last one would break a consumer's gap
check. Recorded observations keep the number they arrived with. Books sharing a timestamp replay in the order their
symbols first appeared; data points sharing one replay in symbol order, the order `PolledDataSource` yields a poll in.

## 14 Scenarios
`ghosalquant.data_layer.shocks` answers "what would the strategy have done if the market had gapped" by replaying
a stream through one that did not happen. A `Shock` moves prices (`price_fraction` proportionally,
`price_offset` by an amount) and scales size (`depth_fraction`), optionally only for some `symbols` and only from
`at` onwards — dated, it is a gap partway through a session; undated, it is a different market throughout.

```python
as_it_happened = RecordedDataSource("recordings/2026-03-02")
gapped = ShockedDataSource(RecordedDataSource("recordings/2026-03-02"), Shock(price_fraction=-0.05))
```

Run the same strategy over both and compare. Because it is a `DataSource` like any other, everything downstream is
unchanged: the strategy, broker, portfolio and risk rules see the shocked market as the real one. `shocked(event,
*shocks)` applies the same transformation to a single event. A data point has no price or size, so it passes
through unchanged.

Books stay well formed — every level moves together, so the ordering holds and the derived fields are recomputed —
and a shocked book drops its recorder checksum, which described the book that actually traded. A shock that would
price a book at nothing is rejected by `BookLevel` rather than clamped.

## 15 Durable State
`ghosalquant.state` is where a live component puts what it cannot afford to lose on a restart. A backtest keeps
its state in memory and starts again from nothing; a process connected to a funded account cannot.

### 15.1 Atomic JSON
`write_json(path, value)` (`state.atomic`) writes and fsyncs under a temporary name, renames it into place, and
fsyncs the directory on POSIX. A crash mid-save leaves the previous file intact rather than a truncated one.
`read_json` returns `{}` for a file that does not exist yet and raises `StateFormatError` for one that is corrupt.
A rename that Windows briefly refuses — a just-written file can still be held open by a scanner — is retried.

### 15.2 `VersionedJsonStateStore`
One component's state in one file, taking a `StateCodec(to_dict, from_dict)` for whatever it holds.

- **Versioning.** Each file records the schema version that wrote it. An older file goes through the store's
  `upgrade` hook before decoding, so a system can be restarted onto newer code without losing what it knew; a file
  from a *newer* version is refused rather than half-read.
- **Identity.** With `identity` set, state left by a different strategy, account, or frozen candidate is refused
  instead of silently resumed.
- **Atomicity.** Saving replaces the file in one step.

### 15.3 `EventLog` and `EventStore`
`EventLog` is an append-only SQLite journal of what a live system did — the durable counterpart to `SignalSink`.
WAL with `synchronous=FULL`, one row per event, ordered by an autoincrementing `sequence`.

`EventStore` is the same journal plus a state checkpoint that cannot disagree with it. Events are written but not
committed; `checkpoint(state)` writes the state and commits both in one transaction. After a crash the state you
load is exactly the state the events on disk add up to — never a checkpoint ahead of its journal, nor a journal
whose events were already folded into a state that was never saved. `rollback()` discards the events a failed poll
wrote, as does leaving its `with` block on an exception. Events are keyed by a hash of their own content and
inserted with `INSERT OR IGNORE`, so replaying a poll that was already recorded adds nothing.

| Call | Purpose |
|---|---|
| `record(event_type, payload, observed_at=, sequence=, classification=)` | Write one event, uncommitted. `False` means it was already stored. |
| `checkpoint(state)` | Store the state and commit it with every event written since the last one. |
| `load_checkpoint()` | The state as of the last commit. |
| `rollback()` | Discard events written since the last checkpoint. |
| `events(event_type=)` / `event_counts(classification=)` | Read the journal back. |

### 15.4 Journalling fills
`ExecutionSystem(..., journal=EventStore(...))` records every fill before applying it, and commits the journal
after the batch. Because the write and the portfolio update commit together, "journalled" and "applied" mean the
same thing on disk: a process that dies partway rolls the journal back and reapplies the fill next run, and one
that dies after committing skips it, because the journal refuses an execution it already holds. Fills without an
execution id that are alike in everything else are numbered, so each is booked and a later run still skips them all.

Without a journal the loop behaves exactly as before. Note the portfolio itself is not checkpointed — live, it is
re-seeded from the venue with `BasicPortfolio.adopt`, which is authoritative for positions in a way a local copy
never is. The journal is the record of what this process did, not a second source of truth for what it holds.
