"""
backtest.py テストスイート

テスト観点:
  - ブラックボックス : simulate_symbol のエントリー/SL決済/反転決済/OPEN継続
  - ホワイトボックス : compute_portfolio_pnl の資金推移・Rマルチプル計算
  - ホワイトボックス : summarize / max_drawdown_pct の集計ロジック
  - 統合             : run_grid のグリッドサーチと config 復元
  - モック           : fetch_history が yfinance.download を呼ぶことの確認
  - CLI              : _parse_args / main() の主要分岐
"""

import math
import os
import random

import pandas as pd
import pytest
from unittest.mock import patch

from main import FXAnalyzerPro
from backtest import (
    Backtester, Trade, compute_portfolio_pnl, summarize, max_drawdown_pct,
    resolve_backtest_period, fetch_history, run_grid, split_train_test,
    write_csv, save_equity_chart, _parse_args, main, _classify,
    walk_forward, print_walk_forward_report,
    _pip_size, build_costs_by_symbol,
)


CONFIG_YAML = """\
trading:
  symbols:
    - "USDJPY=X"
  interval: "1h"
  period: "3mo"
  watch_interval_seconds: 300
logic:
  mode: "strict"
  macd:
    fast: 12
    slow: 26
    signal: 9
  rsi:
    length: 14
    buy_threshold: 30
    sell_threshold: 70
  adx:
    period: 14
    threshold: 25
risk:
  stop_loss_pct: 0.01
  atr_period: 14
  atr_multiplier: 2.0
"""


@pytest.fixture
def analyzer(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(CONFIG_YAML)
    a = FXAnalyzerPro(config_path=str(cfg))
    a.output_dir = str(tmp_path / "charts")
    os.makedirs(a.output_dir, exist_ok=True)
    return a


def _synthetic_df_out(rows):
    """MACD/MACDs/RSI/ATR などを直接指定した df_out を組み立てる（指標計算をバイパス）。
    rows は dict のリスト。最後の1行は live 同様「形成中足」として simulate_symbol に無視される。
    """
    idx = pd.date_range("2024-01-01", periods=len(rows), freq="h")
    df = pd.DataFrame(rows, index=idx)
    for col in ("ADX", "trend"):
        if col not in df.columns:
            df[col] = float("nan")
    return df


# ---------------------------------------------------------------------------
# Backtester.simulate_symbol
# ---------------------------------------------------------------------------

class TestSimulateSymbol:

    def _sl_hit_dataset(self):
        rows = [
            dict(Close=150.00, High=150.10, Low=149.90, MACD=-0.30, MACDs=-0.10, RSI=45, ATR=0.50),  # i0
            dict(Close=150.00, High=150.10, Low=149.90, MACD=-0.05, MACDs=-0.10, RSI=40, ATR=0.50),  # i1 GOLD Lv3 BUY
            dict(Close=149.80, High=149.90, Low=149.70, MACD=-0.04, MACDs=-0.10, RSI=42, ATR=0.50),  # i2 no cross
            dict(Close=149.50, High=149.60, Low=148.90, MACD=-0.03, MACDs=-0.10, RSI=44, ATR=0.50),  # i3 SL HIT (Low<=149.0)
            dict(Close=149.20, High=149.30, Low=149.10, MACD=-0.02, MACDs=-0.10, RSI=46, ATR=0.40),  # i4 flat
            dict(Close=149.00, High=149.10, Low=148.90, MACD=0.10,  MACDs=0.15,  RSI=60, ATR=0.40),  # i5 DEAD Lv3 SELL
            dict(Close=148.50, High=148.60, Low=148.40, MACD=0.08,  MACDs=0.15,  RSI=55, ATR=0.40),  # i6 last confirmed -> OPEN
            dict(Close=148.40, High=148.50, Low=148.30, MACD=0.05,  MACDs=0.15,  RSI=55, ATR=0.40),  # i7 dropped (forming)
        ]
        return _synthetic_df_out(rows)

    def test_gold_cross_opens_buy_lv3(self, analyzer):
        df_out = self._sl_hit_dataset()
        trades = Backtester(analyzer).simulate_symbol("USDJPY=X", df_out=df_out, min_level=1)
        buy_trade = trades[0]
        assert buy_trade.direction == "BUY"
        assert buy_trade.level == 3
        assert buy_trade.entry_price == 150.00
        assert buy_trade.sl_price == pytest.approx(149.00)  # 150 - 2*0.5

    def test_sl_breach_closes_at_sl_price(self, analyzer):
        df_out = self._sl_hit_dataset()
        trades = Backtester(analyzer).simulate_symbol("USDJPY=X", df_out=df_out, min_level=1)
        buy_trade = trades[0]
        assert buy_trade.exit_reason == "SL"
        assert buy_trade.exit_price == pytest.approx(149.00)

    def test_dead_cross_after_sl_opens_new_sell(self, analyzer):
        df_out = self._sl_hit_dataset()
        trades = Backtester(analyzer).simulate_symbol("USDJPY=X", df_out=df_out, min_level=1)
        assert len(trades) == 2
        sell_trade = trades[1]
        assert sell_trade.direction == "SELL"
        assert sell_trade.level == 3
        assert sell_trade.entry_price == 149.00
        assert sell_trade.sl_price == pytest.approx(149.80)  # 149 + 2*0.4

    def test_open_position_marked_open_at_end_of_data(self, analyzer):
        df_out = self._sl_hit_dataset()
        trades = Backtester(analyzer).simulate_symbol("USDJPY=X", df_out=df_out, min_level=1)
        sell_trade = trades[1]
        assert sell_trade.exit_reason == "OPEN"
        assert sell_trade.exit_price == pytest.approx(148.50)  # last confirmed close (i6)

    def test_min_level_filters_out_low_level_signal(self, analyzer):
        """RSIが30-50範囲外ならLv2扱いになり、min_level=3では取引されない。"""
        rows = [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.30, MACDs=-0.10, RSI=45, ATR=0.5),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.05, MACDs=-0.10, RSI=60, ATR=0.5),  # GOLD, RSI外 -> Lv2
            dict(Close=150.2, High=150.3, Low=150.1, MACD=-0.02, MACDs=-0.10, RSI=58, ATR=0.5),
        ]
        df_out = _synthetic_df_out(rows)
        trades_lv3 = Backtester(analyzer).simulate_symbol("USDJPY=X", df_out=df_out, min_level=3)
        trades_lv1 = Backtester(analyzer).simulate_symbol("USDJPY=X", df_out=df_out, min_level=1)
        assert trades_lv3 == []
        assert len(trades_lv1) == 1
        assert trades_lv1[0].level == 2

    def test_reversal_exit_closes_before_sl(self, analyzer):
        rows = [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.30, MACDs=-0.10, RSI=45, ATR=1.0),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.05, MACDs=-0.10, RSI=40, ATR=1.0),  # GOLD Lv3 BUY, SL=148.0
            dict(Close=149.5, High=149.6, Low=149.4, MACD=0.05,  MACDs=0.10,  RSI=60, ATR=1.0),   # DEAD Lv3 SELL -> reversal exit
            dict(Close=149.4, High=149.5, Low=149.3, MACD=0.03,  MACDs=0.10,  RSI=58, ATR=1.0),   # dropped
        ]
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol("USDJPY=X", df_out=df_out, min_level=1)
        assert len(trades) == 1
        t = trades[0]
        assert t.direction == "BUY"
        assert t.exit_reason == "REVERSAL"
        assert t.exit_price == pytest.approx(149.5)

    def test_no_position_when_all_hold(self, analyzer):
        rows = [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=0.0, MACDs=0.0, RSI=50, ATR=0.5),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=0.0, MACDs=0.0, RSI=50, ATR=0.5),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=0.0, MACDs=0.0, RSI=50, ATR=0.5),
        ]
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol("USDJPY=X", df_out=df_out, min_level=1)
        assert trades == []

    def test_reversal_min_level_suppresses_weak_opposite_signal(self, analyzer):
        """反対シグナルがLv.1(RSIが30-50/50-70範囲外)の場合、reversal_min_level=3では決済されない。"""
        rows = [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.30, MACDs=-0.10, RSI=40, ATR=1.0),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.05, MACDs=-0.10, RSI=40, ATR=1.0),  # GOLD Lv3 BUY, SL=148.0
            dict(Close=149.5, High=149.6, Low=149.4, MACD=0.05,  MACDs=0.10,  RSI=80, ATR=1.0),   # DEAD だがRSI80->Lv2止まり
            dict(Close=149.4, High=149.5, Low=149.3, MACD=0.03,  MACDs=0.10,  RSI=78, ATR=1.0),   # dropped
        ]
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, reversal_min_level=3,
        )
        assert len(trades) == 1
        assert trades[0].exit_reason == "OPEN"  # Lv2の反対シグナルでは決済されず持ち越し

    def test_reversal_min_level_default_still_exits_on_any_level(self, analyzer):
        rows = [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.30, MACDs=-0.10, RSI=40, ATR=1.0),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.05, MACDs=-0.10, RSI=40, ATR=1.0),
            dict(Close=149.5, High=149.6, Low=149.4, MACD=0.05,  MACDs=0.10,  RSI=80, ATR=1.0),  # DEAD Lv2
            dict(Close=149.4, High=149.5, Low=149.3, MACD=0.03,  MACDs=0.10,  RSI=78, ATR=1.0),  # dropped(forming)
        ]
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, reversal_min_level=1,
        )
        assert trades[0].exit_reason == "REVERSAL"

    def test_require_trend_blocks_counter_trend_entry(self, analyzer):
        rows = [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.30, MACDs=-0.10, RSI=40, ATR=0.5, trend=0.0),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.05, MACDs=-0.10, RSI=40, ATR=0.5, trend=0.0),  # GOLD BUYだがtrend=0(下降)
            dict(Close=150.1, High=150.2, Low=150.0, MACD=-0.04, MACDs=-0.10, RSI=41, ATR=0.5, trend=0.0),  # dropped(forming)
        ]
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, require_trend=True,
        )
        assert trades == []

    def test_require_trend_allows_aligned_entry(self, analyzer):
        rows = [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.30, MACDs=-0.10, RSI=40, ATR=0.5, trend=1.0),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.05, MACDs=-0.10, RSI=40, ATR=0.5, trend=1.0),  # GOLD BUY, trend=1(上昇)一致
            dict(Close=150.1, High=150.2, Low=150.0, MACD=-0.04, MACDs=-0.10, RSI=41, ATR=0.5, trend=1.0),  # dropped(forming)
        ]
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, require_trend=True,
        )
        assert len(trades) == 1

    def test_short_data_returns_no_trades(self, analyzer):
        df_out = _synthetic_df_out([dict(Close=150.0, High=150.1, Low=149.9, MACD=0.0, MACDs=0.0, RSI=50, ATR=0.5)])
        trades = Backtester(analyzer).simulate_symbol("USDJPY=X", df_out=df_out, min_level=1)
        assert trades == []

    def test_computes_indicators_when_df_out_not_supplied(self, analyzer):
        idx = pd.date_range("2024-01-01", periods=60, freq="h")
        closes = [150.0 + (i % 5) * 0.05 for i in range(60)]
        df_raw = pd.DataFrame({
            "Open": closes, "High": [c + 0.1 for c in closes],
            "Low": [c - 0.1 for c in closes], "Close": closes, "Volume": [1000] * 60,
        }, index=idx)
        trades = Backtester(analyzer).simulate_symbol("USDJPY=X", df_raw=df_raw, min_level=1)
        assert isinstance(trades, list)

    def test_too_short_df_raw_returns_no_trades(self, analyzer):
        idx = pd.date_range("2024-01-01", periods=2, freq="h")
        df_raw = pd.DataFrame({"Open": [1, 1], "High": [1, 1], "Low": [1, 1], "Close": [1, 1]}, index=idx)
        trades = Backtester(analyzer).simulate_symbol("USDJPY=X", df_raw=df_raw, min_level=1)
        assert trades == []


# ---------------------------------------------------------------------------
# Take Profit / トレーリングストップ
# ---------------------------------------------------------------------------

class TestTakeProfitAndTrailingStop:

    def _buy_setup_rows(self, row2, row3):
        return [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.30, MACDs=-0.10, RSI=40, ATR=1.0),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.05, MACDs=-0.10, RSI=40, ATR=1.0),  # GOLD Lv3 BUY
            row2, row3,
        ]

    def test_take_profit_exits_at_target_price(self, analyzer):
        rows = self._buy_setup_rows(
            dict(Close=153.2, High=153.5, Low=149.5, MACD=-0.04, MACDs=-0.10, RSI=42, ATR=1.0),
            dict(Close=153.3, High=153.6, Low=153.0, MACD=-0.03, MACDs=-0.10, RSI=42, ATR=1.0),  # dropped
        )
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, take_profit_r=1.5,
        )
        assert len(trades) == 1
        t = trades[0]
        assert t.tp_price == pytest.approx(153.0)   # 150 + 1.5*(150-148)
        assert t.exit_reason == "TP"
        assert t.exit_price == pytest.approx(153.0)

    def test_sl_takes_priority_over_tp_in_same_bar(self, analyzer):
        """同一足でSL/TPが両方ヒットしうる場合はSLを優先する（保守的な想定）。"""
        rows = self._buy_setup_rows(
            dict(Close=150.0, High=153.5, Low=147.5, MACD=-0.04, MACDs=-0.10, RSI=42, ATR=1.0),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.03, MACDs=-0.10, RSI=42, ATR=1.0),  # dropped
        )
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, take_profit_r=1.5,
        )
        assert trades[0].exit_reason == "SL"
        assert trades[0].exit_price == pytest.approx(148.0)

    def test_no_take_profit_when_not_specified(self, analyzer):
        rows = self._buy_setup_rows(
            dict(Close=200.0, High=250.0, Low=149.5, MACD=-0.04, MACDs=-0.10, RSI=42, ATR=1.0),
            dict(Close=200.0, High=200.1, Low=199.9, MACD=-0.03, MACDs=-0.10, RSI=42, ATR=1.0),  # dropped
        )
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol("USDJPY=X", df_out=df_out, min_level=1)
        assert trades[0].tp_price is None
        assert trades[0].exit_reason == "OPEN"  # 利確ロジックなしなので大幅上昇でも保有継続

    def test_trailing_stop_ratchets_up_and_exits_above_initial_sl(self, analyzer):
        rows = self._buy_setup_rows(
            dict(Close=154.8, High=155.0, Low=154.5, MACD=-0.04, MACDs=-0.10, RSI=42, ATR=1.0),
            dict(Close=152.3, High=152.5, Low=152.0, MACD=-0.03, MACDs=-0.10, RSI=42, ATR=1.0),
        )
        rows.append(dict(Close=152.0, High=152.1, Low=151.9, MACD=-0.02, MACDs=-0.10, RSI=42, ATR=1.0))  # dropped
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, trailing_stop=True,
        )
        assert len(trades) == 1
        t = trades[0]
        assert t.initial_sl_price == pytest.approx(148.0)  # 150 - 2*1.0（不変）
        assert t.exit_reason == "SL"
        assert t.exit_price == pytest.approx(153.0)  # 155(高値) - 2*1.0 まで切り上がったストップ

    def test_trailing_stop_never_loosens(self, analyzer):
        """一度切り上がったトレーリングストップは不利な方向には戻らない。"""
        rows = self._buy_setup_rows(
            dict(Close=154.8, High=155.0, Low=154.5, MACD=-0.04, MACDs=-0.10, RSI=42, ATR=1.0),
            dict(Close=150.5, High=150.6, Low=150.4, MACD=-0.03, MACDs=-0.10, RSI=42, ATR=3.0),  # ATR急拡大
        )
        rows.append(dict(Close=150.4, High=150.5, Low=150.3, MACD=-0.02, MACDs=-0.10, RSI=42, ATR=3.0))
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, trailing_stop=True,
        )
        # row3のATR=3.0だと 155-2*3=149 になり153より緩むはずだが、切り上げ後は戻らないため
        # Low=150.4 は 153 を割り込みSLヒットする
        assert trades[0].exit_reason == "SL"
        assert trades[0].exit_price == pytest.approx(153.0)

    def test_initial_sl_price_used_for_position_sizing_even_with_trailing(self, analyzer):
        rows = self._buy_setup_rows(
            dict(Close=154.8, High=155.0, Low=154.5, MACD=-0.04, MACDs=-0.10, RSI=42, ATR=1.0),
            dict(Close=152.3, High=152.5, Low=152.0, MACD=-0.03, MACDs=-0.10, RSI=42, ATR=1.0),
        )
        rows.append(dict(Close=152.0, High=152.1, Low=151.9, MACD=-0.02, MACDs=-0.10, RSI=42, ATR=1.0))
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, trailing_stop=True,
        )
        trades, curve = compute_portfolio_pnl(trades, capital=1_000_000, risk_pct=0.01)
        # risk_per_unit は initial_sl_price(148) 基準の 2.0 のはず（trailing後のsl_price=153基準ではない）
        # price_diff = 153-150=3.0, r_multiple = 3.0/2.0 = 1.5
        assert trades[0].r_multiple == pytest.approx(1.5)


# ---------------------------------------------------------------------------
# 反転決済の無効化 / 時間切れ決済（max_hold_bars）
# ---------------------------------------------------------------------------

class TestExitRedesign:

    def test_disable_reversal_exit_keeps_position_open_through_opposite_signal(self, analyzer):
        rows = [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.30, MACDs=-0.10, RSI=40, ATR=1.0),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.05, MACDs=-0.10, RSI=40, ATR=1.0),  # GOLD Lv3 BUY, SL=148
            dict(Close=149.5, High=149.6, Low=149.4, MACD=0.05,  MACDs=0.10,  RSI=60, ATR=1.0),   # DEAD Lv3（通常なら反転決済）
            dict(Close=149.4, High=149.5, Low=149.3, MACD=0.03,  MACDs=0.10,  RSI=58, ATR=1.0),   # dropped
        ]
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, disable_reversal_exit=True,
        )
        assert len(trades) == 1
        assert trades[0].exit_reason == "OPEN"  # 反転決済が無効なので保有継続

    def test_reversal_exit_still_fires_when_not_disabled(self, analyzer):
        rows = [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.30, MACDs=-0.10, RSI=40, ATR=1.0),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.05, MACDs=-0.10, RSI=40, ATR=1.0),
            dict(Close=149.5, High=149.6, Low=149.4, MACD=0.05,  MACDs=0.10,  RSI=60, ATR=1.0),
            dict(Close=149.4, High=149.5, Low=149.3, MACD=0.03,  MACDs=0.10,  RSI=58, ATR=1.0),
        ]
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, disable_reversal_exit=False,
        )
        assert trades[0].exit_reason == "REVERSAL"

    def test_max_hold_bars_forces_time_exit(self, analyzer):
        rows = [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.30, MACDs=-0.10, RSI=40, ATR=1.0),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.05, MACDs=-0.10, RSI=40, ATR=1.0),  # entry (i=1)
            dict(Close=150.5, High=150.6, Low=150.4, MACD=-0.04, MACDs=-0.10, RSI=42, ATR=1.0),  # i=2 (経過1本)
            dict(Close=151.0, High=151.1, Low=150.9, MACD=-0.03, MACDs=-0.10, RSI=42, ATR=1.0),  # i=3 (経過2本 -> 時間切れ)
            dict(Close=151.1, High=151.2, Low=151.0, MACD=-0.02, MACDs=-0.10, RSI=42, ATR=1.0),  # dropped
        ]
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol(
            "USDJPY=X", df_out=df_out, min_level=1, max_hold_bars=2,
        )
        assert len(trades) == 1
        assert trades[0].exit_reason == "TIME"
        assert trades[0].exit_price == pytest.approx(151.0)

    def test_no_max_hold_bars_holds_indefinitely(self, analyzer):
        rows = [
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.30, MACDs=-0.10, RSI=40, ATR=1.0),
            dict(Close=150.0, High=150.1, Low=149.9, MACD=-0.05, MACDs=-0.10, RSI=40, ATR=1.0),
            dict(Close=150.5, High=150.6, Low=150.4, MACD=-0.04, MACDs=-0.10, RSI=42, ATR=1.0),
            dict(Close=151.0, High=151.1, Low=150.9, MACD=-0.03, MACDs=-0.10, RSI=42, ATR=1.0),
        ]
        df_out = _synthetic_df_out(rows)
        trades = Backtester(analyzer).simulate_symbol("USDJPY=X", df_out=df_out, min_level=1)
        assert trades[0].exit_reason == "OPEN"


# ---------------------------------------------------------------------------
# 取引コスト（スプレッド・スワップ）
# ---------------------------------------------------------------------------

class TestCosts:

    def test_pip_size_jpy_pair(self):
        assert _pip_size("USDJPY=X") == 0.01
        assert _pip_size("TRYJPY=X") == 0.01

    def test_pip_size_non_jpy_pair(self):
        assert _pip_size("GBPUSD=X") == 0.0001

    def test_build_costs_uses_illustrative_defaults(self):
        costs = build_costs_by_symbol({}, ["USDJPY=X"])
        assert costs["USDJPY=X"]["spread_price"] == pytest.approx(0.6 * 0.01)

    def test_build_costs_uses_generic_fallback_for_unknown_symbol(self):
        costs = build_costs_by_symbol({}, ["XYZABC=X"])
        assert costs["XYZABC=X"]["spread_price"] == pytest.approx(2.0 * 0.0001)

    def test_build_costs_config_default_overrides_illustrative_table(self):
        config = {"costs": {"default": {"spread_pips": 5.0}}}
        costs = build_costs_by_symbol(config, ["USDJPY=X"])
        assert costs["USDJPY=X"]["spread_price"] == pytest.approx(5.0 * 0.01)

    def test_build_costs_symbol_specific_overrides_default(self):
        config = {"costs": {"default": {"spread_pips": 5.0}, "USDJPY=X": {"spread_pips": 0.1}}}
        costs = build_costs_by_symbol(config, ["USDJPY=X"])
        assert costs["USDJPY=X"]["spread_price"] == pytest.approx(0.1 * 0.01)

    def test_spread_reduces_pnl(self):
        t = Trade(symbol="USDJPY=X", direction="BUY", level=3, entry_time=pd.Timestamp("2024-01-01"),
                   entry_price=150.0, sl_price=149.0, exit_time=pd.Timestamp("2024-01-01T01:00:00"),
                   exit_price=151.0, exit_reason="TP")
        costs = {"USDJPY=X": {"spread_price": 0.1, "swap_buy_price_per_day": 0.0, "swap_sell_price_per_day": 0.0}}
        no_cost, _ = compute_portfolio_pnl([t], capital=1_000_000, risk_pct=0.01)
        with_cost, _ = compute_portfolio_pnl(
            [Trade(**{**t.__dict__, "r_multiple": None, "pnl_amount": None})],
            capital=1_000_000, risk_pct=0.01, costs_by_symbol=costs,
        )
        assert with_cost[0].pnl_amount < no_cost[0].pnl_amount

    def test_swap_scales_with_days_held(self):
        entry = pd.Timestamp("2024-01-01")
        costs = {"USDJPY=X": {"spread_price": 0.0, "swap_buy_price_per_day": -0.05, "swap_sell_per_day": 0.0}}
        t_1day = Trade(symbol="USDJPY=X", direction="BUY", level=3, entry_time=entry,
                        entry_price=150.0, sl_price=149.0, exit_time=entry + pd.Timedelta(days=1),
                        exit_price=151.0, exit_reason="TP")
        t_3day = Trade(symbol="USDJPY=X", direction="BUY", level=3, entry_time=entry,
                        entry_price=150.0, sl_price=149.0, exit_time=entry + pd.Timedelta(days=3),
                        exit_price=151.0, exit_reason="TP")
        r1, _ = compute_portfolio_pnl([t_1day], capital=1_000_000, risk_pct=0.01, costs_by_symbol=costs)
        r3, _ = compute_portfolio_pnl([t_3day], capital=1_000_000, risk_pct=0.01, costs_by_symbol=costs)
        assert r3[0].pnl_amount < r1[0].pnl_amount  # 保有日数が長いほどマイナススワップが積み上がる

    def test_no_costs_by_symbol_is_backward_compatible(self):
        t = Trade(symbol="USDJPY=X", direction="BUY", level=3, entry_time=pd.Timestamp("2024-01-01"),
                   entry_price=150.0, sl_price=149.0, exit_time=pd.Timestamp("2024-01-01T01:00:00"),
                   exit_price=151.0, exit_reason="TP")
        trades, _ = compute_portfolio_pnl([t], capital=1_000_000, risk_pct=0.01)
        assert trades[0].pnl_amount == pytest.approx((151.0 - 150.0) * (10_000 / 1.0))


# ---------------------------------------------------------------------------
# compute_portfolio_pnl / max_drawdown_pct
# ---------------------------------------------------------------------------

class TestPortfolioPnl:

    def _trade(self, symbol, direction, entry_t, entry, sl, exit_t, exit_price, reason):
        return Trade(
            symbol=symbol, direction=direction, level=3,
            entry_time=entry_t, entry_price=entry, sl_price=sl,
            exit_time=exit_t, exit_price=exit_price, exit_reason=reason,
        )

    def test_winning_buy_trade_increases_equity(self):
        t = self._trade(
            "USDJPY=X", "BUY",
            pd.Timestamp("2024-01-01"), 150.0, 149.0,
            pd.Timestamp("2024-01-02"), 151.0, "REVERSAL",
        )
        trades, curve = compute_portfolio_pnl([t], capital=1_000_000, risk_pct=0.01)
        # risk_per_unit=1.0, risk_amount=10,000 -> units=10,000, price_diff=+1.0 -> pnl=+10,000
        assert trades[0].r_multiple == pytest.approx(1.0)
        assert trades[0].pnl_amount == pytest.approx(10_000)
        assert curve[-1][1] == pytest.approx(1_010_000)

    def test_losing_sell_trade_decreases_equity(self):
        t = self._trade(
            "USDJPY=X", "SELL",
            pd.Timestamp("2024-01-01"), 150.0, 151.0,
            pd.Timestamp("2024-01-02"), 151.0, "SL",
        )
        trades, curve = compute_portfolio_pnl([t], capital=1_000_000, risk_pct=0.01)
        assert trades[0].r_multiple == pytest.approx(-1.0)
        assert trades[0].pnl_amount == pytest.approx(-10_000)
        assert curve[-1][1] == pytest.approx(990_000)

    def test_open_trade_pnl_not_applied_to_equity(self):
        t = self._trade(
            "USDJPY=X", "BUY",
            pd.Timestamp("2024-01-01"), 150.0, 149.0,
            pd.Timestamp("2024-01-02"), 160.0, "OPEN",
        )
        trades, curve = compute_portfolio_pnl([t], capital=1_000_000, risk_pct=0.01)
        assert curve[-1][1] == pytest.approx(1_000_000)
        assert trades[0].pnl_amount == pytest.approx(100_000)  # 参考値としては計算される

    def test_sequential_trades_compound_capital(self):
        t1 = self._trade("A", "BUY", pd.Timestamp("2024-01-01"), 100.0, 99.0,
                          pd.Timestamp("2024-01-02"), 101.0, "REVERSAL")
        t2 = self._trade("A", "BUY", pd.Timestamp("2024-01-03"), 100.0, 99.0,
                          pd.Timestamp("2024-01-04"), 101.0, "REVERSAL")
        trades, curve = compute_portfolio_pnl([t1, t2], capital=1_000_000, risk_pct=0.01)
        # 1本目: risk=10,000, units=10,000, pnl=+10,000 -> capital=1,010,000
        # 2本目: risk=10,100 (新資金の1%), units=10,100, pnl=+10,100 -> capital=1,020,100
        assert curve[-1][1] == pytest.approx(1_020_100)

    def test_zero_risk_per_unit_yields_zero_pnl(self):
        t = self._trade("A", "BUY", pd.Timestamp("2024-01-01"), 100.0, 100.0,
                         pd.Timestamp("2024-01-02"), 105.0, "REVERSAL")
        trades, curve = compute_portfolio_pnl([t], capital=1_000_000, risk_pct=0.01)
        assert trades[0].pnl_amount == 0.0
        assert trades[0].r_multiple == 0.0

    def test_max_drawdown_pct_computes_peak_to_trough(self):
        curve = [(0, 100.0), (1, 120.0), (2, 90.0), (3, 110.0)]
        assert max_drawdown_pct(curve) == pytest.approx(25.0)

    def test_max_drawdown_pct_empty_curve(self):
        assert max_drawdown_pct([]) == 0.0


# ---------------------------------------------------------------------------
# summarize
# ---------------------------------------------------------------------------

class TestSummarize:

    def _closed_trade(self, level, pnl, r):
        return Trade(
            symbol="A", direction="BUY", level=level,
            entry_time=0, entry_price=100, sl_price=99,
            exit_time=1, exit_price=100 + pnl, exit_reason="SL",
            r_multiple=r, pnl_amount=pnl,
        )

    def test_win_rate_and_profit_factor(self):
        trades = [self._closed_trade(3, 100, 1.0), self._closed_trade(3, -50, -0.5)]
        s = summarize(trades)
        assert s["trades"] == 2
        assert s["win_rate"] == pytest.approx(50.0)
        assert s["profit_factor"] == pytest.approx(2.0)
        assert s["total_pnl"] == pytest.approx(50)

    def test_no_losses_gives_infinite_profit_factor(self):
        trades = [self._closed_trade(2, 100, 1.0)]
        s = summarize(trades)
        assert s["profit_factor"] == float('inf')

    def test_no_trades_gives_zero_profit_factor(self):
        s = summarize([])
        assert s["profit_factor"] == 0.0
        assert s["trades"] == 0
        assert s["win_rate"] == 0.0

    def test_open_trades_excluded_from_closed_stats(self):
        open_trade = Trade(symbol="A", direction="BUY", level=1, entry_time=0, entry_price=100,
                            sl_price=99, exit_time=1, exit_price=105, exit_reason="OPEN",
                            r_multiple=1.0, pnl_amount=500)
        s = summarize([open_trade])
        assert s["trades"] == 0
        assert s["open_trades"] == 1

    def test_by_level_breakdown(self):
        trades = [self._closed_trade(2, 10, 0.5), self._closed_trade(4, 20, 1.0), self._closed_trade(4, -10, -0.5)]
        s = summarize(trades)
        assert s["by_level"][2]["trades"] == 1
        assert s["by_level"][4]["trades"] == 2
        assert s["by_level"][4]["win_rate"] == pytest.approx(50.0)


# ---------------------------------------------------------------------------
# resolve_backtest_period / fetch_history
# ---------------------------------------------------------------------------

class TestPeriodAndFetch:

    def test_resolve_period_uses_override_when_given(self):
        assert resolve_backtest_period("1h", "365d") == "365d"

    def test_resolve_period_defaults_for_1h(self):
        assert resolve_backtest_period("1h", None) == "730d"

    def test_resolve_period_defaults_for_unknown_interval(self):
        assert resolve_backtest_period("4h", None) == "730d"

    def test_fetch_history_calls_yfinance(self):
        idx = pd.date_range("2024-01-01", periods=5, freq="h")
        mock_df = pd.DataFrame({"Open": [1] * 5, "High": [1] * 5, "Low": [1] * 5,
                                 "Close": [1] * 5, "Volume": [1] * 5}, index=idx)
        with patch("backtest.yf.download", return_value=mock_df) as mock_dl:
            result = fetch_history("USDJPY=X", "1h", "730d")
            mock_dl.assert_called_once_with("USDJPY=X", period="730d", interval="1h", progress=False)
            assert len(result) == 5

    def test_fetch_history_resamples_4h_from_1h(self):
        idx = pd.date_range("2024-01-01", periods=8, freq="h")
        closes = [100, 101, 102, 103, 104, 105, 106, 107]
        mock_df = pd.DataFrame({
            "Open": closes, "High": [c + 1 for c in closes], "Low": [c - 1 for c in closes],
            "Close": closes, "Volume": [10] * 8,
        }, index=idx)
        with patch("backtest.yf.download", return_value=mock_df) as mock_dl:
            result = fetch_history("USDJPY=X", "4h", "730d")
            mock_dl.assert_called_once_with("USDJPY=X", period="730d", interval="1h", progress=False)
            assert len(result) == 2
            assert result.iloc[0]["Open"] == 100
            assert result.iloc[0]["Close"] == 103
            assert result.iloc[0]["High"] == 104
            assert result.iloc[0]["Low"] == 99

    def test_fetch_history_flattens_multiindex(self):
        idx = pd.date_range("2024-01-01", periods=3, freq="h")
        cols = pd.MultiIndex.from_product([["Close", "Open"], ["USDJPY=X"]])
        mock_df = pd.DataFrame([[1, 1]] * 3, index=idx, columns=cols)
        with patch("backtest.yf.download", return_value=mock_df):
            result = fetch_history("USDJPY=X", "1h", "730d")
            assert not isinstance(result.columns, pd.MultiIndex)


# ---------------------------------------------------------------------------
# run_grid / split_train_test
# ---------------------------------------------------------------------------

class TestRunGrid:

    def _trending_df_out(self, n=80):
        """ゴールデン/デッドクロスが複数回起きるよう周期的な MACD を持つ合成データ。"""
        rows = []
        for i in range(n):
            phase = i % 20
            macd = 0.2 if phase < 10 else -0.2
            macds = 0.0
            close = 150.0 + (0.5 if macd > 0 else -0.5)
            rows.append(dict(
                Close=close, High=close + 0.2, Low=close - 0.2,
                MACD=macd + (0.05 if phase in (0, 10) else 0.0),
                MACDs=macds, RSI=45 if macd > 0 else 55,
                ATR=0.3, ADX=30, trend=1.0 if macd > 0 else 0.0,
            ))
        return _synthetic_df_out(rows)

    def test_run_grid_restores_config_after_search(self, analyzer):
        df_out_by_symbol = {"USDJPY=X": self._trending_df_out()}
        original_mult = analyzer.config['risk']['atr_multiplier']
        original_adx = analyzer.config['logic']['adx']['threshold']
        run_grid(analyzer, df_out_by_symbol, capital=1_000_000, risk_pct=0.01, min_trades=1)
        assert analyzer.config['risk']['atr_multiplier'] == original_mult
        assert analyzer.config['logic']['adx']['threshold'] == original_adx

    def test_run_grid_returns_sorted_results(self, analyzer):
        df_out_by_symbol = {"USDJPY=X": self._trending_df_out()}
        results = run_grid(analyzer, df_out_by_symbol, capital=1_000_000, risk_pct=0.01, min_trades=1)
        if len(results) >= 2:
            assert results[0]["summary"]["total_pnl"] >= results[1]["summary"]["total_pnl"]

    def test_run_grid_filters_by_min_trades(self, analyzer):
        df_out_by_symbol = {"USDJPY=X": self._trending_df_out()}
        results = run_grid(analyzer, df_out_by_symbol, capital=1_000_000, risk_pct=0.01, min_trades=10_000)
        assert results == []

    def test_split_train_test_proportions(self):
        idx = pd.date_range("2024-01-01", periods=100, freq="h")
        df = pd.DataFrame({"Close": range(100)}, index=idx)
        train, test = split_train_test({"A": df}, train_ratio=0.7)
        assert len(train["A"]) == 70
        assert len(test["A"]) == 30

    def test_run_grid_results_include_tp_and_trailing_fields(self, analyzer):
        df_out_by_symbol = {"USDJPY=X": self._trending_df_out()}
        results = run_grid(analyzer, df_out_by_symbol, capital=1_000_000, risk_pct=0.01, min_trades=1)
        assert results
        assert "take_profit_r" in results[0]
        assert "trailing_stop" in results[0]


# ---------------------------------------------------------------------------
# Walk-Forward 検証
# ---------------------------------------------------------------------------

class TestWalkForward:

    def _trending_df_out(self, n=300):
        rows = []
        for i in range(n):
            phase = i % 20
            macd = 0.2 if phase < 10 else -0.2
            macds = 0.0
            close = 150.0 + (0.5 if macd > 0 else -0.5)
            rows.append(dict(
                Close=close, High=close + 0.2, Low=close - 0.2,
                MACD=macd + (0.05 if phase in (0, 10) else 0.0),
                MACDs=macds, RSI=45 if macd > 0 else 55,
                ATR=0.3, ADX=30, trend=1.0 if macd > 0 else 0.0,
            ))
        return _synthetic_df_out(rows)

    def test_walk_forward_returns_folds_minus_one_reports(self, analyzer):
        df_out_by_symbol = {"USDJPY=X": self._trending_df_out()}
        fold_reports, combined_summary, combined_curve = walk_forward(
            analyzer, df_out_by_symbol, capital=1_000_000, risk_pct=0.01, folds=4, min_trades=1,
        )
        assert len(fold_reports) == 3  # folds=4 -> fold 1,2,3 (fold0相当は学習専用で含まれない)
        assert "trades" in combined_summary
        assert isinstance(combined_curve, list)

    def test_walk_forward_fold_reports_have_params_when_data_sufficient(self, analyzer):
        df_out_by_symbol = {"USDJPY=X": self._trending_df_out()}
        fold_reports, _, _ = walk_forward(
            analyzer, df_out_by_symbol, capital=1_000_000, risk_pct=0.01, folds=3, min_trades=1,
        )
        assert any(r["params"] is not None for r in fold_reports)

    def test_walk_forward_handles_no_candidates_gracefully(self, analyzer):
        """min_tradesが極端に大きいと候補が見つからず params=None のfoldになる。"""
        df_out_by_symbol = {"USDJPY=X": self._trending_df_out(n=60)}
        fold_reports, combined_summary, combined_curve = walk_forward(
            analyzer, df_out_by_symbol, capital=1_000_000, risk_pct=0.01, folds=3, min_trades=100_000,
        )
        assert all(r["params"] is None for r in fold_reports)
        assert combined_summary["trades"] == 0

    def test_print_walk_forward_report_runs_without_error(self, analyzer):
        df_out_by_symbol = {"USDJPY=X": self._trending_df_out()}
        fold_reports, combined_summary, combined_curve = walk_forward(
            analyzer, df_out_by_symbol, capital=1_000_000, risk_pct=0.01, folds=4, min_trades=1,
        )
        print_walk_forward_report(fold_reports, combined_summary, combined_curve, capital=1_000_000)

    def test_print_walk_forward_report_handles_no_candidates(self, analyzer):
        df_out_by_symbol = {"USDJPY=X": self._trending_df_out(n=60)}
        fold_reports, combined_summary, combined_curve = walk_forward(
            analyzer, df_out_by_symbol, capital=1_000_000, risk_pct=0.01, folds=3, min_trades=100_000,
        )
        print_walk_forward_report(fold_reports, combined_summary, combined_curve, capital=1_000_000)


# ---------------------------------------------------------------------------
# 出力（CSV / チャート）
# ---------------------------------------------------------------------------

class TestOutputs:

    def test_write_csv_creates_file_with_header(self, tmp_path):
        t = Trade(symbol="A", direction="BUY", level=3, entry_time=0, entry_price=100,
                   sl_price=99, exit_time=1, exit_price=101, exit_reason="SL",
                   r_multiple=1.0, pnl_amount=1000)
        path = str(tmp_path / "trades.csv")
        write_csv([t], path)
        assert os.path.exists(path)
        content = open(path).read()
        assert "symbol" in content.splitlines()[0]
        assert "USDJPY" not in content  # sanity: dummy symbol A only
        assert ",A," in content or content.startswith("symbol")

    def test_save_equity_chart_creates_png(self, tmp_path):
        curve = [(pd.Timestamp("2024-01-01"), 100.0), (pd.Timestamp("2024-01-02"), 105.0)]
        path = str(tmp_path / "equity.png")
        save_equity_chart(curve, path)
        assert os.path.exists(path)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class TestParseArgs:

    def test_defaults(self):
        args = _parse_args([])
        assert args.min_level == 1
        assert args.capital == 1_000_000.0
        assert args.risk_pct == 0.01
        assert args.tune is False

    def test_overrides(self):
        args = _parse_args(["--symbols", "EURJPY=X", "--interval", "4h", "--min-level", "3",
                             "--capital", "500000", "--risk-pct", "0.02", "--tune"])
        assert args.symbols == ["EURJPY=X"]
        assert args.interval == "4h"
        assert args.min_level == 3
        assert args.capital == 500000.0
        assert args.risk_pct == 0.02
        assert args.tune is True

    def test_tp_trailing_and_walk_forward_defaults(self):
        args = _parse_args([])
        assert args.take_profit_r is None
        assert args.trailing_stop is False
        assert args.walk_forward == 0

    def test_tp_trailing_and_walk_forward_overrides(self):
        args = _parse_args(["--take-profit-r", "2.5", "--trailing-stop", "--walk-forward", "4"])
        assert args.take_profit_r == 2.5
        assert args.trailing_stop is True
        assert args.walk_forward == 4

    def test_exit_redesign_and_costs_defaults(self):
        args = _parse_args([])
        assert args.disable_reversal_exit is False
        assert args.max_hold_bars is None
        assert args.ignore_costs is False

    def test_exit_redesign_and_costs_overrides(self):
        args = _parse_args(["--disable-reversal-exit", "--max-hold-bars", "48", "--ignore-costs"])
        assert args.disable_reversal_exit is True
        assert args.max_hold_bars == 48
        assert args.ignore_costs is True


class TestMainFlow:

    def _mock_df(self, n=60):
        idx = pd.date_range("2024-01-01", periods=n, freq="h")
        closes = [150.0 + (i % 7) * 0.03 for i in range(n)]
        return pd.DataFrame({
            "Open": closes, "High": [c + 0.1 for c in closes],
            "Low": [c - 0.1 for c in closes], "Close": closes, "Volume": [1000] * n,
        }, index=idx)

    def test_main_runs_report_flow(self, tmp_path, capsys):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", return_value=self._mock_df()):
            main(["--config", str(cfg), "--min-level", "1"])
        # 例外なく完了すればOK（表示内容は rich がコンソールへ出力）

    def test_main_runs_tune_flow(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", return_value=self._mock_df()):
            main(["--config", str(cfg), "--tune"])

    def test_main_skips_symbol_on_fetch_error(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", side_effect=RuntimeError("network error")):
            main(["--config", str(cfg)])  # 例外を投げず終了すること

    def _oscillating_df(self, n=300):
        import math
        idx = pd.date_range("2024-01-01", periods=n, freq="h")
        closes = [150.0 + 2.0 * math.sin(2 * math.pi * i / 20) for i in range(n)]
        return pd.DataFrame({
            "Open": closes, "High": [c + 0.05 for c in closes],
            "Low": [c - 0.05 for c in closes], "Close": closes, "Volume": [1000] * n,
        }, index=idx)

    def test_main_applies_symbols_and_interval_overrides(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", return_value=self._mock_df()) as mock_fetch:
            main(["--config", str(cfg), "--symbols", "EURJPY=X", "--interval", "1d"])
            mock_fetch.assert_called_once_with("EURJPY=X", "1d", "10y")

    def test_main_skips_symbol_with_too_little_data(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        short_df = self._mock_df(n=2)
        with patch("backtest.fetch_history", return_value=short_df):
            main(["--config", str(cfg)])  # データ不足スキップ -> 対象ゼロで正常終了

    def test_main_tune_flow_prints_best_candidate(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", return_value=self._oscillating_df()):
            main(["--config", str(cfg), "--tune"])

    def test_main_writes_csv_and_chart(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        csv_path = str(tmp_path / "out.csv")
        with patch("backtest.fetch_history", return_value=self._mock_df()):
            main(["--config", str(cfg), "--csv", csv_path, "--chart"])
        assert os.path.exists(csv_path)
        assert os.path.exists(tmp_path / "charts" / "backtest_equity.png")

    def test_main_runs_with_take_profit_and_trailing_stop(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", return_value=self._oscillating_df()):
            main(["--config", str(cfg), "--take-profit-r", "2.0", "--trailing-stop"])

    def test_main_runs_walk_forward_flow(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", return_value=self._oscillating_df(n=400)):
            main(["--config", str(cfg), "--walk-forward", "4"])

    def test_main_rejects_walk_forward_below_two(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", return_value=self._mock_df()):
            main(["--config", str(cfg), "--walk-forward", "1"])  # エラー表示して終了、例外は投げない

    def test_main_runs_with_ignore_costs(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", return_value=self._oscillating_df()):
            main(["--config", str(cfg), "--ignore-costs"])

    def test_main_runs_with_costs_enabled_by_default(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", return_value=self._oscillating_df()):
            main(["--config", str(cfg)])

    def test_main_runs_with_disable_reversal_exit_and_max_hold_bars(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", return_value=self._oscillating_df()):
            main(["--config", str(cfg), "--disable-reversal-exit", "--max-hold-bars", "24"])

    def test_main_tune_and_walk_forward_thread_exit_redesign_flags(self, tmp_path):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(CONFIG_YAML)
        with patch("backtest.fetch_history", return_value=self._oscillating_df(n=400)):
            main(["--config", str(cfg), "--walk-forward", "3",
                  "--disable-reversal-exit", "--max-hold-bars", "24", "--ignore-costs"])


# ---------------------------------------------------------------------------
# _classify（高速パス）と analyze_row（正）のパリティ
# ---------------------------------------------------------------------------

class TestClassifyParity:
    """_simulate_core が使う _classify() は analyze_row のロジックを float 演算で
    再実装したもの。ランダムな入力で両者が常に同じ結果を返すことを保証する。"""

    def test_matches_analyze_row_on_random_inputs(self, analyzer):
        l_cfg = analyzer.config['logic']
        rng = random.Random(42)
        for _ in range(3000):
            prev_macd  = rng.uniform(-1, 1)
            prev_macds = rng.uniform(-1, 1)
            curr_macd  = rng.uniform(-1, 1)
            curr_macds = rng.uniform(-1, 1)
            curr_rsi   = rng.uniform(0, 100)
            curr_adx   = rng.choice([float('nan'), rng.uniform(0, 60)])
            curr_trend = rng.choice([float('nan'), 0.0, 1.0])
            adx_threshold = 25

            prev = {"MACD": prev_macd, "MACDs": prev_macds}
            curr = {"MACD": curr_macd, "MACDs": curr_macds, "RSI": curr_rsi,
                    "ADX": curr_adx, "trend": curr_trend}
            expected = analyzer.analyze_row(prev, curr, l_cfg, 'MACD', 'MACDs', 'RSI')
            actual = _classify(prev_macd, prev_macds, curr_macd, curr_macds,
                                curr_rsi, curr_adx, curr_trend, adx_threshold)
            assert actual == expected, (prev, curr)
