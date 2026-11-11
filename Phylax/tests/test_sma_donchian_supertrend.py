from __future__ import annotations

import runpy
from pathlib import Path

import pandas as pd

from Engines.buroka import Buroka, OrderStatus

STRATEGY_PATH = (
    Path(__file__).parents[1]
    / "Strategies"
    / "Trend-Following"
    / "SMA-Donchian-Supertrend"
    / "model.py"
)
strategy = runpy.run_path(str(STRATEGY_PATH))


def candles(count: int) -> pd.DataFrame:
    index = pd.date_range(
        "2024-01-01 09:15", periods=count, freq="5min", tz="Asia/Kolkata"
    )
    return pd.DataFrame(
        {
            "open": [100.0] * count,
            "high": [101.0] * count,
            "low": [99.0] * count,
            "close": [100.0] * count,
            "volume": [1000] * count,
        },
        index=index,
    )


def prepared_indicators(data: pd.DataFrame, signals: list[bool]) -> pd.DataFrame:
    data = data.copy()
    data["fast_sma"] = [11.0 if signal else 9.0 for signal in signals]
    data["slow_sma"] = [10.0] * len(data)
    data["dc_upper"] = [99.0] * len(data)
    data["dc_lower"] = [90.0] * len(data)
    data["atr"] = [5.0] * len(data)
    data["supertrend"] = [95.0] * len(data)
    data["supertrend_direction"] = [1.0] * len(data)
    return data


def test_donchian_channel_uses_only_prior_candles() -> None:
    data = candles(4)
    data["high"] = [10.0, 11.0, 12.0, 50.0]
    data["low"] = [8.0, 7.0, 6.0, 1.0]
    result = strategy["calculate_indicators"](
        data, slow_period=2, fast_period=1, donchian_length=2, atr=2, multiplier=2
    )

    assert result["dc_upper"].iloc[2] == 11.0
    assert result["dc_lower"].iloc[2] == 7.0
    assert result["dc_upper"].iloc[3] == 12.0
    assert result["dc_lower"].iloc[3] == 6.0


def test_dynamic_size_uses_recovered_capital_and_ttl_is_three_bars(monkeypatch) -> None:
    source = candles(4)
    prepared = prepared_indicators(source, [True, False, True, False])
    prepared.loc[source.index[2], "high"] = 110.0  # close first trade at its target
    monkeypatch.setitem(
        strategy["run_strategy"].__globals__,
        "calculate_indicators",
        lambda *args, **kwargs: prepared,
    )

    broker = Buroka()
    result = strategy["run_strategy"](
        source,
        broker=broker,
        initial_capital=1999,
        capital_allocation=0.10,
        stop_atr=1.5,
        target_atr=2.0,
        end_policy="leave",
    )

    assert len(result.trades) == 2
    assert result.trades[0].quantity == 1
    assert result.trades[0].net_pnl == 10.0
    assert result.trades[1].exit_reason == "end_of_day"
    assert [order.request.lots for order in broker.order_history] == [1, 2]
    assert broker.order_history[1].request.valid_for_bars == 3


def test_limit_entry_expires_after_three_eligible_candles(monkeypatch) -> None:
    source = candles(4)
    # The first signal order at 100 is never touched; subsequent rows do not
    # generate another signal while that order is pending.
    prepared = prepared_indicators(source, [True, False, False, False])
    prepared.loc[source.index[1]:, "open"] = 102.0
    prepared.loc[source.index[1]:, "high"] = 103.0
    prepared.loc[source.index[1]:, "low"] = 101.0
    prepared.loc[source.index[1]:, "close"] = 102.0
    monkeypatch.setitem(
        strategy["run_strategy"].__globals__,
        "calculate_indicators",
        lambda *args, **kwargs: prepared,
    )
    broker = Buroka()

    result = strategy["run_strategy"](
        source, broker=broker, initial_capital=10_000, end_policy="leave"
    )

    assert not result.pending_orders
    assert broker.order_history[0].status == OrderStatus.EXPIRED
    assert broker.order_history[0].bars_waited == 3


def test_dynamic_size_includes_broker_realized_pnl(monkeypatch) -> None:
    broker = Buroka()
    broker.process_candle(
        pd.Series(
            {
                "timestamp": pd.Timestamp("2023-12-30 09:15", tz="Asia/Kolkata"),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
            }
        )
    )
    broker.place_limit_order(
        side="buy", entry_price=100, stop_loss=90, take_profit=110, lots=1
    )
    broker.process_candle(
        pd.Series(
            {
                "timestamp": pd.Timestamp("2023-12-30 09:20", tz="Asia/Kolkata"),
                "open": 100.0,
                "high": 110.0,
                "low": 99.0,
                "close": 110.0,
            }
        )
    )
    assert broker.trades[0].net_pnl == 10.0

    source = candles(3)
    source.index += pd.Timedelta(days=2)
    prepared = prepared_indicators(source, [True, False, False])
    monkeypatch.setitem(
        strategy["run_strategy"].__globals__,
        "calculate_indicators",
        lambda *args, **kwargs: prepared,
    )

    strategy["run_strategy"](
        source,
        broker=broker,
        initial_capital=1999,
        capital_allocation=0.10,
        end_policy="leave",
    )

    assert broker.order_history[-1].request.lots == 2


def test_multiple_positions_can_overlap_and_flatten_at_session_close(monkeypatch) -> None:
    source = candles(3)
    source.iloc[1, source.columns.get_loc("open")] = 100.0
    source.iloc[1, source.columns.get_loc("high")] = 102.0
    source.iloc[1, source.columns.get_loc("low")] = 99.0
    source.iloc[1, source.columns.get_loc("close")] = 101.0
    source.iloc[2, source.columns.get_loc("open")] = 101.0
    source.iloc[2, source.columns.get_loc("high")] = 103.0
    source.iloc[2, source.columns.get_loc("low")] = 100.0
    source.iloc[2, source.columns.get_loc("close")] = 102.0
    prepared = prepared_indicators(source, [True, True, False])
    prepared["atr"] = 10.0
    monkeypatch.setitem(
        strategy["run_strategy"].__globals__,
        "calculate_indicators",
        lambda *args, **kwargs: prepared,
    )
    broker = Buroka(max_positions=5, max_pending_orders=5)

    result = strategy["run_strategy"](
        source, broker=broker, initial_capital=100_000, end_policy="leave"
    )

    assert len(result.trades) == 2
    assert not result.positions
    assert not result.pending_orders
    assert all(trade.exit_reason == "end_of_day" for trade in result.trades)
    assert all(trade.exit_time == source.index[-1] for trade in result.trades)
    assert [order.request.lots for order in broker.order_history] == [500, 247]


def test_pending_entry_is_cancelled_at_end_of_session(monkeypatch) -> None:
    source = candles(2)
    source.iloc[1, source.columns.get_loc("open")] = 102.0
    source.iloc[1, source.columns.get_loc("high")] = 103.0
    source.iloc[1, source.columns.get_loc("low")] = 101.0
    source.iloc[1, source.columns.get_loc("close")] = 102.0
    prepared = prepared_indicators(source, [True, False])
    monkeypatch.setitem(
        strategy["run_strategy"].__globals__,
        "calculate_indicators",
        lambda *args, **kwargs: prepared,
    )
    broker = Buroka(max_positions=5, max_pending_orders=5)

    result = strategy["run_strategy"](
        source, broker=broker, initial_capital=10_000, end_policy="leave"
    )

    assert not result.pending_orders
    assert broker.order_history[0].status == OrderStatus.CANCELLED
