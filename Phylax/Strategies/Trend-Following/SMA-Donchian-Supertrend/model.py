"""SMA, Donchian breakout, and Supertrend strategy backtest.

Rules: SMA 9/21 trend alignment, close breakout beyond the prior 10-bar
Donchian channel, and price on the matching side of Supertrend. Stops and
targets are 1 ATR and 1.5 ATR from the signal close. The limit is placed at
that close and is eligible for the next three candles. Each entry sizes to
50% of currently available capital divided by price, rounded down to whole
shares (or the configured broker lot size). Entry notional is reserved when
ordered and released with net trade P&L when closed. Up to five positions can
be open at once. Positions and unfilled orders are closed/cancelled at the
last available candle close for each NSE trading date.
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

# Allow direct execution from this strategy folder as well as from Phylax/.
PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from Data import DhanClient, Instrument, SQLiteCandleStore  # noqa: E402
from Engines.buroka import Buroka  # noqa: E402
from Engines.data_quality import DataQuality  # noqa: E402
from Engines.kijun import Kijun  # noqa: E402

# Strategy settings. Stop and target are multiples of ATR at the signal close.
FAST_SMA = 9
SLOW_SMA = 21
DONCHIAN_LENGTH = 10
SUPERTREND_ATR = 10
SUPERTREND_MULTIPLIER = 2.0
STOP_LOSS = 1.0
TAKE_PROFIT = 1.5
CAPITAL_ALLOCATION = 0.50
ENTRY_TTL_BARS = 3
MAX_POSITIONS = 5

# Backtest settings
START_DATE = date(2022, 1, 1)
END_DATE = date(2026, 1, 1)
INTERVAL = "5"
INITIAL_CAPITAL = 10_000
RISK_FREE_RATE = 0.0
LOT_SIZE = 1
PNL_MULTIPLIER = 1.0
# Effective average Dhan NSE intraday charge per side, including brokerage,
# exchange/regulatory levies, GST, STT/stamp duty averaged across both sides.
# This is a percentage-only approximation; it does not reproduce the ₹20
# brokerage cap or rupee rounding on small transactions.
FEE_RATE = 0.000531406
SPREAD_BPS = 0.05
SLIPPAGE_BPS = 0.03
END_POLICY = "leave"

# Data, dashboard, and optional export settings
TATA_STEEL = Instrument("3499", "NSE_EQ", "EQUITY", "TATASTEEL")
DATABASE_PATH: Path | None = None
OPEN_DASHBOARD = True
SAVE_TEXT = False
SAVE_TRADES = False
SAVE_REPORT = False


def _positive_integer(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")


def calculate_indicators(
    candles, slow_period, fast_period, donchian_length, atr, multiplier
):
    """Return causal SMAs, prior-bar Donchian levels, ATR, and Supertrend."""
    _positive_integer(fast_period, "fast_period")
    _positive_integer(slow_period, "slow_period")
    _positive_integer(donchian_length, "donchian_length")
    _positive_integer(atr, "atr")
    if slow_period <= fast_period:
        raise ValueError("slow_period must be greater than fast_period")
    if isinstance(multiplier, bool) or not np.isfinite(multiplier) or multiplier <= 0:
        raise ValueError("multiplier must be finite and positive")

    data = candles.copy()
    data["fast_sma"] = data["close"].rolling(fast_period).mean()
    data["slow_sma"] = data["close"].rolling(slow_period).mean()

    # Shift the rolling channel: today's close is tested against the channel
    # formed by completed bars strictly before today.
    data["dc_upper"] = data["high"].rolling(donchian_length).max().shift(1)
    data["dc_lower"] = data["low"].rolling(donchian_length).min().shift(1)

    previous_close = data["close"].shift(1)
    true_range = pd.concat(
        [
            data["high"] - data["low"],
            (data["high"] - previous_close).abs(),
            (data["low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    data["atr"] = true_range.ewm(alpha=1 / atr, min_periods=atr, adjust=False).mean()

    midpoint = (data["high"] + data["low"]) / 2
    basic_upper = midpoint + multiplier * data["atr"]
    basic_lower = midpoint - multiplier * data["atr"]
    final_upper = basic_upper.copy()
    final_lower = basic_lower.copy()
    direction = np.full(len(data), np.nan)
    supertrend = np.full(len(data), np.nan)

    for i in range(len(data)):
        if pd.isna(data["atr"].iloc[i]):
            continue
        if i == 0 or pd.isna(final_upper.iloc[i - 1]):
            direction[i] = 1
            supertrend[i] = final_lower.iloc[i]
            continue

        prev_upper = final_upper.iloc[i - 1]
        prev_lower = final_lower.iloc[i - 1]
        prev_close = data["close"].iloc[i - 1]
        if basic_upper.iloc[i] < prev_upper or prev_close > prev_upper:
            final_upper.iloc[i] = basic_upper.iloc[i]
        else:
            final_upper.iloc[i] = prev_upper
        if basic_lower.iloc[i] > prev_lower or prev_close < prev_lower:
            final_lower.iloc[i] = basic_lower.iloc[i]
        else:
            final_lower.iloc[i] = prev_lower

        close = data["close"].iloc[i]
        if close > prev_upper:
            direction[i] = 1
        elif close < prev_lower:
            direction[i] = -1
        else:
            direction[i] = direction[i - 1]
        supertrend[i] = final_lower.iloc[i] if direction[i] == 1 else final_upper.iloc[i]

    data["supertrend"] = supertrend
    data["supertrend_direction"] = direction
    return data


def run_strategy(
    candles,
    broker=None,
    fast_period=FAST_SMA,
    slow_period=SLOW_SMA,
    donchian_length=DONCHIAN_LENGTH,
    atr=SUPERTREND_ATR,
    multiplier=SUPERTREND_MULTIPLIER,
    stop_atr=STOP_LOSS,
    target_atr=TAKE_PROFIT,
    entry_ttl_bars=ENTRY_TTL_BARS,
    capital_allocation=CAPITAL_ALLOCATION,
    end_policy=END_POLICY,
    trade_start=None,
    initial_capital=INITIAL_CAPITAL,
    equity_marks=None,
):
    """Run completed-candle signals; new limit entries become eligible next bar.

    Positions exit at their ATR stop/target or the configured end-of-data rule;
    the referenced rules do not define an opposite-signal exit.
    """
    Buroka.validate_candle_data(candles)
    if broker is None:
        broker = Buroka(
            max_positions=MAX_POSITIONS,
            max_pending_orders=MAX_POSITIONS,
        )
    _positive_integer(entry_ttl_bars, "entry_ttl_bars")
    if (
        isinstance(stop_atr, bool)
        or not np.isfinite(stop_atr)
        or stop_atr <= 0
        or isinstance(target_atr, bool)
        or not np.isfinite(target_atr)
        or target_atr <= 0
    ):
        raise ValueError("stop_atr and target_atr must be finite and positive")
    if (
        isinstance(capital_allocation, bool)
        or not np.isfinite(capital_allocation)
        or not 0 < capital_allocation <= 1
    ):
        raise ValueError("capital_allocation must be greater than 0 and at most 1")
    if (
        isinstance(initial_capital, bool)
        or not np.isfinite(initial_capital)
        or initial_capital <= 0
    ):
        raise ValueError("initial_capital must be finite and positive")
    if broker.lot_size < 1 or broker.multiplier <= 0:
        raise ValueError("broker lot_size and multiplier must be positive")
    broker.validate_end_policy(end_policy)

    data = calculate_indicators(candles, slow_period, fast_period, donchian_length, atr, multiplier)
    trade_start_time = pd.Timestamp(trade_start) if trade_start is not None else None
    if trade_start_time is not None:
        if trade_start_time.tzinfo is None:
            trade_start_time = trade_start_time.tz_localize(data.index.tz)
        else:
            trade_start_time = trade_start_time.tz_convert(data.index.tz)

    if equity_marks is not None and not broker.is_equity_tracking:
        broker.start_equity_tracking(initial_capital, trade_start_time)

    # Support a caller-supplied broker that already has completed or open
    # positions: realized P&L changes cash, and open notional is committed.
    available_capital = float(initial_capital) + sum(
        trade.net_pnl for trade in broker.trades
    )
    invested_by_position = {}
    for position in broker.positions:
        invested = position.entry_price * position.quantity * broker.multiplier
        invested_by_position[position.position_id] = invested
        available_capital -= invested
    reserved_by_order = {}
    for order in broker.pending_orders:
        reserved = (
            order.request.entry_price
            * order.request.lots
            * broker.lot_size
            * broker.multiplier
        )
        reserved_by_order[order.order_id] = reserved
        available_capital -= reserved

    def reconcile_capital(previous_trade_count):
        nonlocal available_capital
        for trade in broker.trades[previous_trade_count:]:
            available_capital += reserved_by_order.pop(trade.order_id, 0.0)
            invested = invested_by_position.pop(trade.position_id, None)
            if invested is None:
                # The order filled and exited within the same candle.
                available_capital += trade.net_pnl
            else:
                available_capital += invested + trade.net_pnl

        for position in broker.positions:
            if position.position_id not in invested_by_position:
                available_capital += reserved_by_order.pop(position.order_id, 0.0)
                invested = position.entry_price * position.quantity * broker.multiplier
                invested_by_position[position.position_id] = invested
                available_capital -= invested

        live_order_ids = {order.order_id for order in broker.pending_orders}
        live_order_ids.update(position.order_id for position in broker.positions)
        for order_id in tuple(reserved_by_order):
            if order_id not in live_order_ids:
                available_capital += reserved_by_order.pop(order_id)

    for bar_number, (timestamp, candle) in enumerate(data.iterrows()):
        previous_trade_count = len(broker.trades)
        broker.process_candle(candle)
        session_date = timestamp.tz_convert("Asia/Kolkata").date()
        next_session_date = (
            data.index[bar_number + 1].tz_convert("Asia/Kolkata").date()
            if bar_number < len(data) - 1
            else None
        )
        is_end_of_day = (
            bar_number == len(data) - 1
            or session_date != next_session_date
        )
        if is_end_of_day:
            # Flatten on this day's final available close and cancel orders so
            # neither positions nor entries are carried into the next session.
            for order in broker.pending_orders:
                broker.cancel_order(order.order_id)
            for position in tuple(broker.positions):
                broker.close_position_at_last_close(position.position_id)
            reconcile_capital(previous_trade_count)
            continue

        reconcile_capital(previous_trade_count)

        values = candle[[
            "fast_sma", "slow_sma", "dc_upper", "dc_lower", "atr", "supertrend",
            "supertrend_direction",
        ]]
        before_start = trade_start_time is not None and timestamp < trade_start_time
        if values.isna().any() or before_start:
            continue

        close = float(candle["close"])
        long_signal = (
            candle["fast_sma"] > candle["slow_sma"]
            and close > candle["dc_upper"]
            and candle["supertrend_direction"] == 1
            and close > candle["supertrend"]
        )
        short_signal = (
            candle["fast_sma"] < candle["slow_sma"]
            and close < candle["dc_lower"]
            and candle["supertrend_direction"] == -1
            and close < candle["supertrend"]
        )

        if not long_signal and not short_signal:
            continue

        opposite_side = "sell" if long_signal else "buy"
        for order in broker.pending_orders:
            if order.request.side == opposite_side:
                broker.cancel_order(order.order_id)
        reconcile_capital(len(broker.trades))

        if (
            len(broker.positions) + len(broker.pending_orders) >= broker.max_positions
            or len(broker.pending_orders) >= broker.max_pending_orders
        ):
            continue

        side = "buy" if long_signal else "sell"
        risk = float(candle["atr"]) * stop_atr
        reward = float(candle["atr"]) * target_atr
        stop = close - risk if side == "buy" else close + risk
        target = close + reward if side == "buy" else close - reward
        if stop <= 0 or target <= 0:
            continue
        # The allocation is based on available capital at signal time. Convert
        # whole shares into broker lots and never exceed the cash allocation.
        allocation = available_capital * capital_allocation
        quantity = int(np.floor(allocation / (close * broker.multiplier)))
        lots = quantity // broker.lot_size
        if lots < 1:
            continue
        request = (side, close, stop, target, lots, entry_ttl_bars)
        active_order_ids = {order.order_id for order in broker.pending_orders}
        active_order_ids.update(position.order_id for position in broker.positions)
        duplicate = any(
            order.order_id in active_order_ids
            and (
                order.request.side,
                order.request.entry_price,
                order.request.sl,
                order.request.tp,
                order.request.lots,
                order.request.valid_for_bars,
            )
            == request
            for order in broker.order_history
        )
        if duplicate:
            continue

        order_id = broker.place_limit_order(
            side=side,
            entry_price=close,
            stop_loss=stop,
            take_profit=target,
            lots=lots,
            valid_for_bars=entry_ttl_bars,
        )
        reserved = close * lots * broker.lot_size * broker.multiplier
        reserved_by_order[order_id] = reserved
        available_capital -= reserved

    result = broker.finish_backtest(end_policy)
    if equity_marks is not None:
        equity_marks.extend(result.equity_marks)
    return result


run_backtest = run_strategy


def main():
    Kijun.validate_run_settings(INITIAL_CAPITAL, RISK_FREE_RATE)
    warmup_bars_needed = max(SLOW_SMA, DONCHIAN_LENGTH + 1, SUPERTREND_ATR + 1)
    warmup_start = START_DATE - timedelta(days=warmup_bars_needed * 3)
    source = SQLiteCandleStore(DATABASE_PATH) if DATABASE_PATH else DhanClient()
    raw_candles = source.fetch(TATA_STEEL, warmup_start, END_DATE, interval=INTERVAL)
    candles = DataQuality.validate(raw_candles)
    invalid_volume_timestamps = getattr(raw_candles, "invalid_volume_timestamps", ())
    if invalid_volume_timestamps:
        print(
            f"Warning: excluded {len(invalid_volume_timestamps)} candle(s) with negative volume.",
            file=sys.stderr,
        )
    start_timestamp = pd.Timestamp(START_DATE, tz=candles.index.tz)
    warmup_bars = int((candles.index < start_timestamp).sum())
    if warmup_bars < warmup_bars_needed:
        print(
            f"Warning: only {warmup_bars} pre-start candles; "
            f"{warmup_bars_needed} are recommended for warm-up.",
            file=sys.stderr,
        )

    broker = Buroka(
        lot_size=LOT_SIZE,
        multiplier=PNL_MULTIPLIER,
        fee_rate=FEE_RATE,
        spread_bps=SPREAD_BPS,
        slippage_bps=SLIPPAGE_BPS,
        max_positions=MAX_POSITIONS,
        max_pending_orders=MAX_POSITIONS,
    )
    broker.start_equity_tracking(INITIAL_CAPITAL, START_DATE)
    parameters = {
        "fast_period": FAST_SMA,
        "slow_period": SLOW_SMA,
        "donchian_length": DONCHIAN_LENGTH,
        "supertrend_atr": SUPERTREND_ATR,
        "supertrend_multiplier": SUPERTREND_MULTIPLIER,
        "capital_allocation": CAPITAL_ALLOCATION,
        "stop_atr": STOP_LOSS,
        "target_atr": TAKE_PROFIT,
        "entry_ttl_bars": ENTRY_TTL_BARS,
        "max_positions": MAX_POSITIONS,
    }
    result = run_strategy(candles, broker=broker, trade_start=START_DATE)

    kijun = Kijun()
    timeframe = "1d" if INTERVAL == "1d" else f"{INTERVAL}m"
    metadata = kijun.strategy_metadata(
        strategy="SMA Donchian Supertrend",
        parameters=parameters,
        instrument=TATA_STEEL.symbol,
        timeframe=timeframe,
        data_source="local SQLite" if DATABASE_PATH else "Dhan historical data",
        start=START_DATE,
        end=END_DATE,
        warmup_start=warmup_start,
        warmup_bars=warmup_bars,
        broker=broker,
        end_policy=END_POLICY,
        initial_capital=INITIAL_CAPITAL,
    )
    if invalid_volume_timestamps:
        metadata["data_quality_warnings"] = {
            "excluded_negative_volume_timestamps": [
                timestamp.isoformat() for timestamp in invalid_volume_timestamps
            ]
        }
    metadata["costs_and_fill_assumptions"]["fee_model"] = (
        "Dhan NSE equity intraday effective average per-side percentage; "
        "includes current listed brokerage and statutory charges, averaged "
        "between buy and sell, without ₹20 cap or rupee rounding"
    )
    metadata["costs_and_fill_assumptions"]["fee_schedule_source"] = (
        "https://dhan.co/pricing/ (checked 2026-11-10)"
    )
    metadata["costs_and_fill_assumptions"]["fee_schedule_components"] = {
        "brokerage": "0.03% per executed order, capped at ₹20",
        "nse_transaction": "0.0030699% per side",
        "stt": "0.025% on intraday sells",
        "stamp_duty": "0.003% on buys",
        "sebi_turnover": "0.0001% per side",
        "ipft": "0.0000001% per side",
        "gst": "18% on brokerage, transaction, SEBI, and IPFT charges",
    }
    metadata["costs_and_fill_assumptions"]["session_exit"] = (
        "close all positions at the last available candle close per Asia/Kolkata date; "
        "cancel unfilled entry orders"
    )
    kijun.review_and_save(
        result,
        initial_capital=INITIAL_CAPITAL,
        risk_free_rate=RISK_FREE_RATE,
        metadata=metadata,
        output_root=PROJECT_ROOT / "backtests",
        strategy_id="donchian_channels-v1",
        save_trades=SAVE_TRADES or SAVE_REPORT,
        save_text=SAVE_TEXT or SAVE_REPORT,
        dashboard=OPEN_DASHBOARD,
    )


if __name__ == "__main__":
    main()
