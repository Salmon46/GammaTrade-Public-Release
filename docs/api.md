# Python API

This page is generated from the docstrings in the source. The guides explain how the pieces fit together; this page lists their exact signatures. Everything in the first sections can be imported from `gammatrade` directly.

## Strategies

::: gammatrade.Strategy
    options:
      filters: ["!^_", "!^start$", "!^warm_up$", "!^broker$", "!^indicator_values$", "!^longer_timeframes$"]

::: gammatrade.load_strategy

## Indicators

::: gammatrade.indicators.Indicator

::: gammatrade.indicators.PriceIndicator

::: gammatrade.indicators.crossed_above

::: gammatrade.indicators.crossed_below

## Data

::: gammatrade.load_bars

::: gammatrade.data.read_csv

::: gammatrade.data.write_csv

::: gammatrade.data.bars_from_dataframe

::: gammatrade.data.aggregate

::: gammatrade.data.synthetic_bars

::: gammatrade.load_events_csv

## Backtesting and optimization

::: gammatrade.backtest.runner.backtest

::: gammatrade.backtest.runner.BacktestResult

::: gammatrade.backtest.metrics.Metrics

::: gammatrade.backtest.metrics.Trade

::: gammatrade.backtest.optimize.optimize

::: gammatrade.backtest.optimize.walk_forward

::: gammatrade.backtest.optimize.Trial

::: gammatrade.backtest.optimize.WalkForward

## AlphaVerify

::: gammatrade.verify.verify

::: gammatrade.verify.Lab

::: gammatrade.verify.Report

::: gammatrade.verify.Finding

::: gammatrade.verify.Check

::: gammatrade.verify.TradeLogTarget

::: gammatrade.verify.ReturnSeriesTarget

::: gammatrade.verify.CallableTarget

::: gammatrade.verify.benjamini_hochberg

### Stress scenarios

::: gammatrade.verify.flash_crash

::: gammatrade.verify.volatility_shock

::: gammatrade.verify.liquidity_drought

::: gammatrade.verify.regime_switching_bars

## Portfolios

::: gammatrade.verify.PortfolioLab

::: gammatrade.verify.PortfolioReport

## Risk rules and execution models

::: gammatrade.RiskRule

::: gammatrade.AccountView

::: gammatrade.ExecutionModel

::: gammatrade.Execution

## Adapters

::: gammatrade.MarketAdapter

::: gammatrade.ExternalAdapter

::: gammatrade.ExecutionAdapter

::: gammatrade.CSVExternalAdapter

::: gammatrade.OpenMeteoAdapter

## Venues and routing

::: gammatrade.venues.create_venue

::: gammatrade.venues.Venue

::: gammatrade.venues.VenueOrder

::: gammatrade.venues.Account

::: gammatrade.venues.VenueError

::: gammatrade.venues.Router

::: gammatrade.venues.Offer

## Execution algorithms

::: gammatrade.execution.TWAP

::: gammatrade.execution.VWAP

::: gammatrade.execution.POV

::: gammatrade.execution.AlgoExecutor

## Live sessions

::: gammatrade.live.LiveSession
    options:
      members: [run, stop]

::: gammatrade.live.Observer

::: gammatrade.live.Notifier

## C++ parity and benchmarks

::: gammatrade.check_parity

::: gammatrade.bench_strategy

::: gammatrade.ParityResult

::: gammatrade.BenchmarkResult

::: gammatrade.benchmark

::: gammatrade.benchmark_ipc

## Data model

::: gammatrade.core.models
    options:
      show_root_heading: false
      show_root_toc_entry: false
      show_if_no_docstring: true
      members: [Bar, Tick, BookLevel, OrderBook, DataEvent, Order, Report, Position, Portfolio, CostConfig, RiskConfig, InstrumentSpec, Side, OrderType, TimeInForce, OrderStatus, RejectReason]
