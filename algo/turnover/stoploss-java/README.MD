# SCXML trading-engine refactor

This is a new orchestration layer intended to sit over the existing DuckDB/market/picker adapters from `sources.jar`.
The existing source tree is retained separately in `legacy/` for parity work; do not delete it until regression comparisons pass.

## Day lifecycle

1. `TradingClock` yields either every historical session (BACKTEST) or the latest available session for `today` (DAILY).
2. Immediate signal has strict priority over scheduled rebalance.
3. Immediate decision is evaluated before scheduled churn logic.
4. Portfolio and stock stop-loss switches are independent in `GateConfig`.
5. Cooldown/churn gates can block execution without rewriting desired stop exposure. The immediate intent is recorded as desired exposure before its cooldown gate runs; a blocked intent leaves applied exposure unchanged.
6. Generate all symbol orders first; then apply minimum shares and minimum rupee value.
7. Accepted fills append to `TradeLedger`; daily cash/equity and interest append to `DailyLedger`.
8. Refresh the GTT ladder after the day-start decision/trade lifecycle.

## VIX parity

`VixGate` ports the ordered conditions from `sqls/algo.sql` (`ip_vix`): outside the configured VIX band => risk-on; falling ROC threshold => risk-on; rising ROC threshold => risk-off; otherwise risk-on. Lookbacks count VIX observations, not calendar days. The source SQL defaults are rise lookback 19, lower band 15, rise ROC 0.25, fall lookback 5, upper band 25, fall ROC -999. `DayInput` is an adapter boundary: populate its VIX fields using `VixGate.reading` from the full historical VIX close series.

## SCXML

`src/main/resources/scxml/trading-day.scxml` is the state lifecycle. Java owns market calculations and gate outcomes; SCXML owns the order of states and the immediate-vs-scheduled branch. A host adapter should feed `day.begin`, then populate the SCXML datamodel (`immediate`, `scheduled`, `gatesPassed`) from `DayInput` and gate evaluations. The XML is deliberately free of trading math.

## Important integration work before production

The uploaded JAR contains Java source files only (no build descriptor, runtime dependencies, database schema, SCXML library, or `core.sql.dao` implementation). It references `core.sql.dao.*` in `PickerMain`; those classes are not in the JAR. Therefore this refactor layer is dependency-isolated and does not claim a full end-to-end DuckDB build. The original `PickerBacktest`/`PortfolioStop`/`StockStop`/`StopLoss` should be connected through adapters and parity-tested before replacing `PickerMain`.

The following policy inputs need to be supplied by the existing strategy/config source: target weights; stock and benchmark ladder desired exposure; actual broker fill prices; VIX time series; session calendar; and GTT trigger/quantity calculation. The `GttManager` is the explicit integration point.

## Configuration

Every requested gate has an independent boolean in `GateConfig`. Defaults mirror the uploaded SQL VIX thresholds and the requested two-cooldown cap; monetary thresholds and cooldown lengths are examples and should be loaded from CLI/XML/config rather than treated as production defaults.

## Adapter contract

`TradingRunner` iterates the `TradingClock`; its `Function<LocalDate, DayInput>` adapter must return one no-lookahead row per date. Set `scheduledRebalance` from the existing picker/calendar and set `immediateSignal` when any enabled VIX/portfolio/stock trigger requires an immediate decision. `benchmarkDesiredExposure` and `stockDesiredExposure` must come from the existing stop ladder state, not from executed positions. `targetWeights`, current shares, execution prices, closing mark prices and current holdings value come from the portfolio adapter. The same provider is used in BACKTEST and DAILY mode.

`TradingEngine` is a reference orchestration implementation, not yet a broker-ready order manager: live partial fills, rejected/cancelled broker orders, per-symbol GTT trigger prices/quantities, and mark-to-market valuation must be supplied by the adapter/broker integration. The uploaded source JAR does not contain those live interfaces or the `core.sql.dao` implementation, so those cannot be safely fabricated.

## Wiring example

```java
GateConfig gates = GateConfigLoader.load(Path.of("config/gates.xml"));
TradingEngine engine = new TradingEngine(gates, initialCapital);
TradingClock clock = TradingClock.backtest(sessions, from, through);
// For daily mode use TradingClock.daily(sessions, today) instead.
List<TradingEngine.DayResult> results = TradingRunner.run(clock, marketAdapter::loadDay,
        engine, gttManager);
```

`TradingClock.daily` intentionally yields no session on weekends/holidays; it does not replay Friday as a new live decision on Saturday.

## External DuckDB market-data adapter

`trading.market.DuckDbMarketDataSource` reads only the externally-owned `ticker_prices_extended` and `benchmark_prices` relations. It accepts an already-open JDBC `Connection`, uses bound symbol parameters, and does not create, replace, alter, or drop any table/view. It does not execute `sqls/all.sql` or any other bootstrap script. The caller owns the connection lifecycle. The adapter expects the source columns already used by the legacy `PriceRepository`: `Date`, `Open`, `High`, `Low`, `Close`, `nse_symbol`, and `Ticker`; it computes SMA50 from the returned historical observations.

The legacy `core.DbUtils.getConnection()` still executes `sqls/all.sql`; that legacy bootstrap path is intentionally retained only as historical reference and must not be used by the new adapter or new application startup. Supply a connection from the external application's existing DuckDB setup.
