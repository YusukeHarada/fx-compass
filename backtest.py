"""
FX-Compass Pro バックテストツール

main.py の FXAnalyzerPro（指標計算・シグナル判定ロジック）をそのまま再利用し、
過去データに対してシグナル通りにエントリー/エグジットした場合の損益をシミュレーションする。

エグジット・ルール（README「利確ロジックは持たない」という制約を踏まえた設計。
Stop Loss/Take Profit ともに実装は任意で、指定しない場合は元の「SL/反転決済のみ」の挙動になる）:
  - ATR/固定%ベースの Stop Loss にヒット → SL 価格で決済（--trailing-stop 指定時はATRトレーリングに切替）
  - 固定 R 倍率の Take Profit にヒット → TP 価格で決済（--take-profit-r 指定時のみ）
  - 反対方向のシグナルが --reversal-min-level 以上のレベルで発生 → その足の終値で反転決済
  - 同時に1シンボルにつき最大1ポジションのみ保有（ナンピン・両建てなし）
  - 同一足でSL/TPが同時にヒットしうる場合はSLを優先する（保守的な想定）
"""

import argparse
import csv as csv_module
import math
import os
from dataclasses import dataclass
from itertools import product

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import yfinance as yf
from rich.console import Console
from rich.table import Table

from main import FXAnalyzerPro


# ------------------------------------------------------------------
# データ取得
# ------------------------------------------------------------------

# yfinance が受け付ける intraday 足の最大取得期間
_MAX_PERIOD_BY_INTERVAL = {
    "1m": "7d",
    "5m": "60d",
    "15m": "60d",
    "1h": "730d",
    "4h": "730d",
    "1d": "10y",
}


def resolve_backtest_period(interval: str, period_override: str | None) -> str:
    """バックテスト用の取得期間を決定する。live 用の fetch_data とは異なり、
    可能な限り長い期間を既定値として使う。"""
    if period_override:
        return period_override
    return _MAX_PERIOD_BY_INTERVAL.get(interval, "1y")


def fetch_history(symbol: str, interval: str, period: str) -> pd.DataFrame:
    """yfinance から OHLC 履歴を取得する（バックテスト専用、live の fetch_data とは period が異なる）。
    "4h" は yfinance がネイティブに対応していないため、1h 足を取得してリサンプリングする。"""
    yf_interval = "1h" if interval == "4h" else interval
    df = yf.download(symbol, period=period, interval=yf_interval, progress=False)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if interval == "4h" and not df.empty:
        df = df.resample("4h").agg({
            "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum",
        }).dropna(subset=["Open", "High", "Low", "Close"])
    return df


# ------------------------------------------------------------------
# 取引コスト（スプレッド・スワップ）
# ------------------------------------------------------------------
#
# ここで使う数値はブローカーの実測値ではなく、方向性（メジャー通貨は狭スプレッド、
# TRY/MXNのような高金利エキゾチック通貨は広スプレッド＋大きいスワップ）を示すための
# 参考値。実運用の検討には必ず自分の口座の実際のスプレッド・スワップに置き換えること。
DEFAULT_SPREAD_PIPS = 2.0
DEFAULT_SWAP_PER_DAY_PIPS = 0.0

# config.yaml の costs セクションが無い場合に使う既定値（2026-07時点の一般的な
# 水準感を参考にした概算。正確な値ではない）。
_ILLUSTRATIVE_DEFAULT_COSTS = {
    "USDJPY=X": {"spread_pips": 0.6,  "swap_buy_per_day": -0.2, "swap_sell_per_day": 0.0},
    "EURJPY=X": {"spread_pips": 1.5,  "swap_buy_per_day": -0.3, "swap_sell_per_day": -0.2},
    "GBPUSD=X": {"spread_pips": 1.5,  "swap_buy_per_day": -0.4, "swap_sell_per_day": -0.2},
    "AUDJPY=X": {"spread_pips": 1.8,  "swap_buy_per_day": 0.3,  "swap_sell_per_day": -0.8},
    "MXNJPY=X": {"spread_pips": 15.0, "swap_buy_per_day": 1.5,  "swap_sell_per_day": -3.0},
    "TRYJPY=X": {"spread_pips": 30.0, "swap_buy_per_day": 3.0,  "swap_sell_per_day": -12.0},
}


def _pip_size(symbol: str) -> float:
    """JPY建てクロス円は1pip=0.01、それ以外は1pip=0.0001（一般的なFX慣習）。"""
    base = symbol.upper().replace("=X", "")
    return 0.01 if base.endswith("JPY") else 0.0001


def build_costs_by_symbol(config: dict, symbols: list) -> dict:
    """config.yaml の costs セクション（無ければ内蔵の参考値、それも無ければ
    DEFAULT_SPREAD_PIPS/DEFAULT_SWAP_PER_DAY_PIPS）から、シンボルごとの
    価格換算コスト（spread_price / swap_buy_price_per_day / swap_sell_price_per_day）を組み立てる。"""
    costs_cfg = config.get('costs', {}) or {}
    default_cfg = costs_cfg.get('default', {})
    result = {}
    for symbol in symbols:
        fallback = _ILLUSTRATIVE_DEFAULT_COSTS.get(symbol, {})
        sym_cfg = costs_cfg.get(symbol, {})
        spread_pips = sym_cfg.get(
            'spread_pips', default_cfg.get('spread_pips', fallback.get('spread_pips', DEFAULT_SPREAD_PIPS))
        )
        swap_buy_pips = sym_cfg.get(
            'swap_buy_per_day',
            default_cfg.get('swap_buy_per_day', fallback.get('swap_buy_per_day', DEFAULT_SWAP_PER_DAY_PIPS)),
        )
        swap_sell_pips = sym_cfg.get(
            'swap_sell_per_day',
            default_cfg.get('swap_sell_per_day', fallback.get('swap_sell_per_day', DEFAULT_SWAP_PER_DAY_PIPS)),
        )
        pip = _pip_size(symbol)
        result[symbol] = {
            "spread_price": spread_pips * pip,
            "swap_buy_price_per_day": swap_buy_pips * pip,
            "swap_sell_price_per_day": swap_sell_pips * pip,
        }
    return result


# ------------------------------------------------------------------
# トレード・シミュレーション
# ------------------------------------------------------------------

@dataclass
class Trade:
    symbol: str
    direction: str        # "BUY" / "SELL"
    level: int
    entry_time: object
    entry_price: float
    sl_price: float             # 現在の(トレーリング時は移動する)ストップ価格。ヒット判定に使う
    initial_sl_price: float = None  # エントリー時点のSL。ポジションサイジング/Rマルチプルの基準（不変）
    tp_price: float = None      # --take-profit-r 指定時のみ設定される固定利確目標
    exit_time: object = None
    exit_price: float = None
    exit_reason: str = None     # "SL" / "TP" / "REVERSAL" / "OPEN"
    r_multiple: float = None
    pnl_amount: float = None

    def __post_init__(self):
        if self.initial_sl_price is None:
            self.initial_sl_price = self.sl_price


def _confirmed(df_out: pd.DataFrame) -> pd.DataFrame:
    """live の analyze() と同じく、末尾の形成中足を除いた確定足のみ返す。"""
    return df_out.iloc[:-1]


def _extract_arrays(confirmed: pd.DataFrame) -> dict:
    """確定足 DataFrame から numpy 配列を1回だけ取り出す。
    pandas の行単位アクセス（.iloc）は1回ごとにSeriesを生成するため非常に遅く、
    数千〜数万本規模のバックテストや --tune のグリッドサーチではボトルネックになる。
    配列に変換しておけばシミュレーション本体は純粋な float 演算だけで済む。"""
    return {
        "time":  confirmed.index.to_numpy(),
        "close": confirmed['Close'].to_numpy(dtype=float),
        "high":  confirmed['High'].to_numpy(dtype=float),
        "low":   confirmed['Low'].to_numpy(dtype=float),
        "macd":  confirmed['MACD'].to_numpy(dtype=float),
        "macds": confirmed['MACDs'].to_numpy(dtype=float),
        "rsi":   confirmed['RSI'].to_numpy(dtype=float),
        "atr":   confirmed['ATR'].to_numpy(dtype=float),
        "adx":   confirmed['ADX'].to_numpy(dtype=float),
        "trend": confirmed['trend'].to_numpy(dtype=float),
    }


def _classify(prev_macd, prev_macds, curr_macd, curr_macds, curr_rsi, curr_adx, curr_trend, adx_threshold):
    """FXAnalyzerPro.analyze_row と同一のロジックを純粋な float 演算で再実装したもの
    （シミュレーションのホットパス高速化用）。ロジックを変更する場合は
    main.py の analyze_row と挙動が一致するよう揃えること（tests/test_backtest.py の
    パリティテストで検証している）。"""
    is_gold = prev_macd < prev_macds and curr_macd > curr_macds
    is_dead = prev_macd > prev_macds and curr_macd < curr_macds

    if is_gold:
        level = 1
        if curr_macd < 0:
            level = 3 if 30 <= curr_rsi <= 50 else 2
        sig_type = "BUY"
    elif is_dead:
        level = 1
        if curr_macd > 0:
            level = 3 if 50 <= curr_rsi <= 70 else 2
        sig_type = "SELL"
    else:
        return "HOLD", 0

    if level == 3:
        adx_ok = (not math.isnan(curr_adx)) and (curr_adx > adx_threshold)
        ema_ok = (not math.isnan(curr_trend)) and (
            (sig_type == "BUY" and curr_trend == 1) or (sig_type == "SELL" and curr_trend == 0)
        )
        if adx_ok and ema_ok:
            return sig_type, 4

    return sig_type, level


def _simulate_core(symbol, arrays, mult, pct, adx_threshold, min_level=1,
                    reversal_min_level=1, require_trend=False,
                    take_profit_r=None, trailing_stop=False,
                    disable_reversal_exit=False, max_hold_bars=None) -> list[Trade]:
    """numpy 配列を直接走査するシミュレーション本体（高速パス）。

    take_profit_r : 指定すると、SL までの値幅の take_profit_r 倍に価格が到達した時点で
        利確する（例: 2.0 なら 2R で利確）。None なら利確ロジックなし（従来挙動）。
    trailing_stop : True の場合、エントリー後に有利な方向へ更新した高値/安値から
        ATR × mult だけ離した位置へ SL を追従させる（不利な方向には動かさない）。
    disable_reversal_exit : True の場合、反対シグナルによる反転決済を一切行わない
        （SL/TP/max_hold_bars という「構造的な」条件でのみ決済する）。
    max_hold_bars : 指定すると、エントリーから指定本数の確定足が経過してもSL/TP/反転が
        発生しない場合に、その足の終値で時間切れ決済する（"TIME"）。
    """
    times, close, high, low = arrays["time"], arrays["close"], arrays["high"], arrays["low"]
    macd, macds, rsi = arrays["macd"], arrays["macds"], arrays["rsi"]
    atr, adx, trend  = arrays["atr"], arrays["adx"], arrays["trend"]
    n = len(close)
    if n < 2:
        return []

    trades: list[Trade] = []
    position: Trade | None = None
    extreme_price = float('nan')  # トレーリング用: エントリー以降の最高値(BUY)/最安値(SELL)
    entry_i = -1  # max_hold_bars 用: エントリー時のループ index

    for i in range(1, n):
        sig, lv = _classify(
            macd[i - 1], macds[i - 1], macd[i], macds[i], rsi[i], adx[i], trend[i], adx_threshold,
        )

        if position is not None:
            if trailing_stop:
                a = atr[i]
                if position.direction == "BUY":
                    extreme_price = max(extreme_price, high[i])
                    if not math.isnan(a) and a > 0:
                        position.sl_price = max(position.sl_price, extreme_price - mult * a)
                else:
                    extreme_price = min(extreme_price, low[i])
                    if not math.isnan(a) and a > 0:
                        position.sl_price = min(position.sl_price, extreme_price + mult * a)

            hit_sl = (low[i] <= position.sl_price) if position.direction == "BUY" \
                else (high[i] >= position.sl_price)
            hit_tp = position.tp_price is not None and (
                (position.direction == "BUY" and high[i] >= position.tp_price) or
                (position.direction == "SELL" and low[i] <= position.tp_price)
            )
            hit_time = (max_hold_bars is not None) and ((i - entry_i) >= max_hold_bars)
            reversal = (not disable_reversal_exit) and (sig != "HOLD") \
                and (sig != position.direction) and (lv >= reversal_min_level)

            if hit_sl:
                position.exit_time   = times[i]
                position.exit_price  = position.sl_price
                position.exit_reason = "SL"
                trades.append(position)
                position = None
            elif hit_tp:
                position.exit_time   = times[i]
                position.exit_price  = position.tp_price
                position.exit_reason = "TP"
                trades.append(position)
                position = None
            elif hit_time:
                position.exit_time   = times[i]
                position.exit_price  = float(close[i])
                position.exit_reason = "TIME"
                trades.append(position)
                position = None
            elif reversal:
                position.exit_time   = times[i]
                position.exit_price  = float(close[i])
                position.exit_reason = "REVERSAL"
                trades.append(position)
                position = None
            continue

        if sig != "HOLD" and lv >= min_level:
            if require_trend:
                t_val = trend[i]
                trend_ok = (not math.isnan(t_val)) and (
                    (sig == "BUY" and t_val == 1) or (sig == "SELL" and t_val == 0)
                )
                if not trend_ok:
                    continue
            a = atr[i]
            if not math.isnan(a) and a > 0:
                sl = close[i] - mult * a if sig == "BUY" else close[i] + mult * a
            else:
                sl = close[i] * ((1 - pct) if sig == "BUY" else (1 + pct))
            risk_per_unit = abs(close[i] - sl)
            tp = None
            if take_profit_r is not None and risk_per_unit > 0:
                tp = close[i] + take_profit_r * risk_per_unit if sig == "BUY" \
                    else close[i] - take_profit_r * risk_per_unit
            position = Trade(
                symbol=symbol, direction=sig, level=lv,
                entry_time=times[i], entry_price=float(close[i]), sl_price=float(sl),
                tp_price=float(tp) if tp is not None else None,
            )
            extreme_price = float(close[i])
            entry_i = i

    if position is not None:
        position.exit_time   = times[-1]
        position.exit_price  = float(close[-1])
        position.exit_reason = "OPEN"
        trades.append(position)

    return trades


class Backtester:

    def __init__(self, analyzer: FXAnalyzerPro):
        self.analyzer = analyzer

    def simulate_symbol(self, symbol, df_raw=None, df_out=None, min_level=1,
                         reversal_min_level=1, require_trend=False,
                         take_profit_r=None, trailing_stop=False,
                         disable_reversal_exit=False, max_hold_bars=None) -> list[Trade]:
        """1シンボル分の確定足を走査し、シグナル通りに売買した場合のトレード一覧を返す。
        PnL はまだ計算しない（compute_portfolio_pnl で口座資金をまたいで計算する）。

        reversal_min_level : 反対シグナルによる反転決済に必要な最低レベル。
            既定の 1 は「レベルを問わずクロスが出たら即決済」（従来挙動）。
            大きくするほど弱い逆行シグナルでは決済されなくなり、ポジションを保持しやすくなる。
        require_trend : True の場合、Lv.4 に限らず全レベルで EMA200 方向とシグナル方向が
            一致しないとエントリーしない（トレンドフィルターを全レベルに適用する）。
        take_profit_r : 指定すると SL までの値幅の take_profit_r 倍で利確する。
        trailing_stop : True の場合、ATR ベースのトレーリングストップに切り替える。
        disable_reversal_exit : True の場合、反対シグナルによる反転決済を行わない
            （SL/TP/max_hold_bars のみで決済する構造的エグジット）。
        max_hold_bars : 指定した本数の確定足を保有したら時間切れ決済する。
        """
        if df_out is None:
            if df_raw is None or len(df_raw) < 3:
                return []
            df_out = self.analyzer._calc_indicators(df_raw)
        confirmed = _confirmed(df_out)
        if len(confirmed) < 2:
            return []

        l_cfg = self.analyzer.config['logic']
        r_cfg = self.analyzer.config.get('risk', {})
        mult  = r_cfg.get('atr_multiplier', 2.0)
        pct   = r_cfg.get('stop_loss_pct', 0.01)
        adx_threshold = l_cfg.get('adx', {}).get('threshold', 25)

        arrays = _extract_arrays(confirmed)
        return _simulate_core(
            symbol, arrays, mult, pct, adx_threshold, min_level, reversal_min_level, require_trend,
            take_profit_r, trailing_stop, disable_reversal_exit, max_hold_bars,
        )


def compute_portfolio_pnl(trades: list[Trade], capital: float, risk_pct: float, costs_by_symbol: dict = None):
    """全シンボルのトレードを時系列でマージし、単一の口座資金でポジションサイジング・複利計算を行う。
    エントリー時点の資金の risk_pct 分を SL までの値幅で割ってユニット数を決め、
    決済順に資金へ反映する（含み損益中の OPEN トレードは資金に反映しない）。

    costs_by_symbol : build_costs_by_symbol() が返す辞書。指定するとラウンドトリップの
        スプレッドと保有日数分のスワップを price_diff から差し引く（スワップは正負どちらも
        あり得る）。None または該当シンボルが無ければコスト無視（従来挙動）。
    """
    costs_by_symbol = costs_by_symbol or {}
    events = []
    for idx, t in enumerate(trades):
        events.append((t.entry_time, 0, idx))
        events.append((t.exit_time, 1, idx))
    events.sort(key=lambda e: (e[0], e[1]))

    equity = capital
    curve = [(events[0][0] if events else None, equity)]
    units_map = {}

    for time, etype, idx in events:
        t = trades[idx]
        # トレーリングストップで sl_price が移動していても、ポジションサイジングと
        # Rマルチプルはエントリー時点の(不変の) initial_sl_price を基準にする。
        risk_per_unit = abs(t.entry_price - t.initial_sl_price)
        if etype == 0:
            units_map[idx] = (equity * risk_pct / risk_per_unit) if risk_per_unit > 0 else 0.0
        else:
            units = units_map.get(idx, 0.0)
            price_diff = (t.exit_price - t.entry_price) if t.direction == "BUY" \
                else (t.entry_price - t.exit_price)

            costs = costs_by_symbol.get(t.symbol)
            if costs:
                price_diff -= costs.get("spread_price", 0.0)
                # entry_time/exit_time は numpy.datetime64（配列経由）または pandas.Timestamp
                # （テスト等で直接構築した場合）のどちらもあり得るため、np.timedelta64 で除算して
                # 両方に対応する日数へ変換する。
                days_held = max(0.0, (t.exit_time - t.entry_time) / np.timedelta64(1, 'D'))
                swap_per_day = costs.get(
                    "swap_buy_price_per_day" if t.direction == "BUY" else "swap_sell_price_per_day", 0.0
                )
                price_diff += swap_per_day * days_held

            t.r_multiple = (price_diff / risk_per_unit) if risk_per_unit > 0 else 0.0
            t.pnl_amount = price_diff * units
            if t.exit_reason != "OPEN":
                equity += t.pnl_amount
            curve.append((time, equity))

    return trades, curve


def max_drawdown_pct(curve) -> float:
    if not curve:
        return 0.0
    values = [v for _, v in curve]
    peak = values[0]
    worst = 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak)
    return worst * 100


def summarize(trades: list[Trade]) -> dict:
    closed = [t for t in trades if t.exit_reason != "OPEN" and t.pnl_amount is not None]
    n = len(closed)
    wins   = [t for t in closed if t.pnl_amount > 0]
    losses = [t for t in closed if t.pnl_amount <= 0]
    gross_win  = sum(t.pnl_amount for t in wins)
    gross_loss = abs(sum(t.pnl_amount for t in losses))

    if gross_loss > 0:
        profit_factor = gross_win / gross_loss
    else:
        profit_factor = float('inf') if gross_win > 0 else 0.0

    by_level = {}
    for lv in (1, 2, 3, 4):
        lv_trades = [t for t in closed if t.level == lv]
        if lv_trades:
            lv_wins = [t for t in lv_trades if t.pnl_amount > 0]
            by_level[lv] = {
                "trades": len(lv_trades),
                "win_rate": len(lv_wins) / len(lv_trades) * 100,
                "avg_r": sum(t.r_multiple for t in lv_trades) / len(lv_trades),
            }

    return {
        "trades": n,
        "open_trades": len(trades) - n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": (len(wins) / n * 100) if n else 0.0,
        "total_pnl": sum(t.pnl_amount for t in closed),
        "profit_factor": profit_factor,
        "avg_r": (sum(t.r_multiple for t in closed) / n) if n else 0.0,
        "by_level": by_level,
    }


# ------------------------------------------------------------------
# レポート表示
# ------------------------------------------------------------------

def _fmt_pf(pf: float) -> str:
    return "∞" if pf == float('inf') else f"{pf:.2f}"


def print_report(per_symbol: dict, overall: dict, capital: float, dd_pct: float) -> None:
    console = Console()
    table = Table(title="FX-Compass Pro — Backtest Summary", show_header=True, header_style="bold")
    table.add_column("Symbol", style="cyan")
    table.add_column("Trades", justify="right")
    table.add_column("Win Rate", justify="right")
    table.add_column("Avg R", justify="right")
    table.add_column("Total PnL", justify="right")
    table.add_column("PF", justify="right")

    for symbol, s in per_symbol.items():
        table.add_row(
            symbol, str(s["trades"]), f"{s['win_rate']:.1f}%",
            f"{s['avg_r']:.2f}", f"{s['total_pnl']:,.0f}", _fmt_pf(s["profit_factor"]),
        )
    table.add_section()
    table.add_row(
        "TOTAL", str(overall["trades"]), f"{overall['win_rate']:.1f}%",
        f"{overall['avg_r']:.2f}", f"{overall['total_pnl']:,.0f}", _fmt_pf(overall["profit_factor"]),
        style="bold",
    )
    console.print(table)
    console.print(
        f"  初期資金: {capital:,.0f}  →  最終資金: {capital + overall['total_pnl']:,.0f}"
        f"  (リターン {overall['total_pnl'] / capital * 100:+.1f}%)"
    )
    console.print(f"  最大ドローダウン: {dd_pct:.1f}%   未決済(OPEN): {overall['open_trades']}件")

    if overall["by_level"]:
        lv_table = Table(title="レベル別内訳", show_header=True, header_style="bold")
        lv_table.add_column("Lv.")
        lv_table.add_column("Trades", justify="right")
        lv_table.add_column("Win Rate", justify="right")
        lv_table.add_column("Avg R", justify="right")
        for lv in sorted(overall["by_level"]):
            d = overall["by_level"][lv]
            lv_table.add_row(str(lv), str(d["trades"]), f"{d['win_rate']:.1f}%", f"{d['avg_r']:.2f}")
        console.print(lv_table)


def write_csv(trades: list[Trade], path: str) -> None:
    with open(path, "w", newline="") as f:
        writer = csv_module.writer(f)
        writer.writerow([
            "symbol", "direction", "level", "entry_time", "entry_price",
            "initial_sl_price", "sl_price", "tp_price",
            "exit_time", "exit_price", "exit_reason", "r_multiple", "pnl_amount",
        ])
        for t in trades:
            writer.writerow([
                t.symbol, t.direction, t.level, t.entry_time, t.entry_price,
                t.initial_sl_price, t.sl_price, t.tp_price,
                t.exit_time, t.exit_price, t.exit_reason, t.r_multiple, t.pnl_amount,
            ])


def save_equity_chart(curve, path: str) -> None:
    times = [c[0] for c in curve]
    values = [c[1] for c in curve]
    fig, ax = plt.subplots(figsize=(12, 5))
    ax.plot(times, values, color='#2c3e50', linewidth=1.5)
    ax.set_title("FX-Compass Pro — Equity Curve")
    ax.grid(alpha=0.3)
    fig.autofmt_xdate()
    plt.savefig(path, bbox_inches='tight', dpi=150)
    plt.close()


# ------------------------------------------------------------------
# チューニング（グリッドサーチ）
# ------------------------------------------------------------------

MIN_LEVEL_GRID           = [1, 2, 3, 4]
ATR_MULTIPLIER_GRID      = [1.5, 2.0, 2.5, 3.0]
ADX_THRESHOLD_GRID       = [20, 25, 30]
REVERSAL_MIN_LEVEL_GRID  = [1, 3]     # 1=どんな逆行シグナルでも即決済（従来挙動） / 3=Lv.3以上の逆行のみ決済
REQUIRE_TREND_GRID       = [False, True]  # True=全レベルでEMA200方向とシグナル方向の一致を必須にする
TAKE_PROFIT_R_GRID       = [None, 2.0]    # None=利確なし（従来挙動） / 2.0=2Rで利確
TRAILING_STOP_GRID       = [False, True]  # True=ATRトレーリングストップに切り替える
MIN_TRADES_FOR_RANK      = 10


def run_grid(analyzer, df_out_by_symbol, capital, risk_pct, min_trades=MIN_TRADES_FOR_RANK,
             costs_by_symbol=None, disable_reversal_exit=False, max_hold_bars=None):
    """min_level / atr_multiplier / adx.threshold / reversal_min_level / require_trend /
    take_profit_r / trailing_stop の組み合わせをグリッドサーチする。これらは指標そのもの
    （MACD/RSI/EMA200/ATR/ADXの値）に影響しないため、各シンボルの numpy 配列を1回だけ
    取り出して全組み合わせで使い回す（config を書き換えず直接パラメータとして渡すため、
    pandas の行アクセスも発生しない）。

    disable_reversal_exit / max_hold_bars はグリッドサーチの対象ではなく、全組み合わせに
    共通で適用する固定値として渡す（組み合わせ数を増やして実行時間が膨らむのを避けるため）。
    costs_by_symbol を渡すとスプレッド・スワップを考慮した損益でランキングする。
    """
    pct = analyzer.config.get('risk', {}).get('stop_loss_pct', 0.01)
    arrays_by_symbol = {
        symbol: _extract_arrays(_confirmed(df_out))
        for symbol, df_out in df_out_by_symbol.items()
    }

    results = []
    combos = product(
        MIN_LEVEL_GRID, ATR_MULTIPLIER_GRID, ADX_THRESHOLD_GRID,
        REVERSAL_MIN_LEVEL_GRID, REQUIRE_TREND_GRID,
        TAKE_PROFIT_R_GRID, TRAILING_STOP_GRID,
    )
    for min_level, mult, adx_th, rev_lv, req_trend, tp_r, trail in combos:
        all_trades = []
        for symbol, arrays in arrays_by_symbol.items():
            all_trades += _simulate_core(
                symbol, arrays, mult, pct, adx_th, min_level, rev_lv, req_trend, tp_r, trail,
                disable_reversal_exit, max_hold_bars,
            )
        all_trades, curve = compute_portfolio_pnl(all_trades, capital, risk_pct, costs_by_symbol)
        summary = summarize(all_trades)
        if summary["trades"] < min_trades:
            continue
        results.append({
            "min_level": min_level, "atr_multiplier": mult, "adx_threshold": adx_th,
            "reversal_min_level": rev_lv, "require_trend": req_trend,
            "take_profit_r": tp_r, "trailing_stop": trail,
            "summary": summary, "dd_pct": max_drawdown_pct(curve),
        })

    results.sort(key=lambda r: r["summary"]["total_pnl"], reverse=True)
    return results


def print_grid_results(results, capital, top_n=5) -> None:
    console = Console()
    table = Table(title=f"チューニング候補 Top {top_n}（総トレード数 {MIN_TRADES_FOR_RANK} 件未満は除外）",
                  show_header=True, header_style="bold")
    table.add_column("min_lv")
    table.add_column("atr_mult")
    table.add_column("adx_th")
    table.add_column("rev_lv")
    table.add_column("trend")
    table.add_column("TP(R)")
    table.add_column("trail")
    table.add_column("Trades", justify="right")
    table.add_column("Win Rate", justify="right")
    table.add_column("Avg R", justify="right")
    table.add_column("Return", justify="right")
    table.add_column("PF", justify="right")
    table.add_column("MaxDD", justify="right")

    for r in results[:top_n]:
        s = r["summary"]
        table.add_row(
            str(r["min_level"]), f"{r['atr_multiplier']:.1f}", str(r["adx_threshold"]),
            str(r["reversal_min_level"]), "○" if r["require_trend"] else "—",
            f"{r['take_profit_r']:.1f}" if r["take_profit_r"] is not None else "—",
            "○" if r["trailing_stop"] else "—",
            str(s["trades"]), f"{s['win_rate']:.1f}%", f"{s['avg_r']:.2f}",
            f"{s['total_pnl'] / capital * 100:+.1f}%", _fmt_pf(s["profit_factor"]),
            f"{r['dd_pct']:.1f}%",
        )
    console.print(table)
    if not results:
        console.print("[yellow]  条件を満たす組み合わせがありませんでした（データ不足の可能性）。[/yellow]")


def split_train_test(df_out_by_symbol, train_ratio=0.7):
    """時系列で train/test に分割する（チューニングの過学習チェック用）。"""
    train, test = {}, {}
    for symbol, df_out in df_out_by_symbol.items():
        cut = int(len(df_out) * train_ratio)
        train[symbol] = df_out.iloc[:cut]
        test[symbol]  = df_out.iloc[cut:]
    return train, test


# ------------------------------------------------------------------
# Walk-forward 検証（複数ウィンドウ）
# ------------------------------------------------------------------

def walk_forward(analyzer, df_out_by_symbol, capital, risk_pct, folds=5,
                  min_trades=MIN_TRADES_FOR_RANK, costs_by_symbol=None,
                  disable_reversal_exit=False, max_hold_bars=None):
    """時系列を folds 分割し、fold k のデータは「それより前の全期間」でグリッドサーチして
    選んだ最良パラメータのみを使い、out-of-sample で検証する（expanding window walk-forward）。

    単発の train/test 分割（8.3節）は「たまたまその1回の分割で汎化したかどうか」しか
    分からないが、walk-forward は分割点をずらしながら複数回検証するため、
    どの時期でも安定して機能するパラメータなのか、特定の相場に適合しただけなのかを
    より確からしく判定できる。

    戻り値: (fold_reports, combined_summary, combined_curve)
      fold_reports は各 fold の選定パラメータと out-of-sample 成績のリスト
      （fold 1 は「それより前」のデータがないため学習専用で結果には含まれない）。
      combined_* は fold 2 以降の out-of-sample トレードを時系列順に1つの口座で
      連続複利計算した「実運用に最も近い」通し成績。
    """
    fold_bounds = {}
    for symbol, df_out in df_out_by_symbol.items():
        n = len(df_out)
        fold_bounds[symbol] = [int(n * i / folds) for i in range(folds + 1)]

    pct = analyzer.config.get('risk', {}).get('stop_loss_pct', 0.01)
    fold_reports = []
    all_oos_trades = []

    for k in range(1, folds):
        train, test = {}, {}
        for symbol, df_out in df_out_by_symbol.items():
            b = fold_bounds[symbol]
            train[symbol] = df_out.iloc[:b[k]]
            test[symbol]  = df_out.iloc[b[k]:b[k + 1]]

        results = run_grid(
            analyzer, train, capital, risk_pct, min_trades=min_trades,
            costs_by_symbol=costs_by_symbol, disable_reversal_exit=disable_reversal_exit,
            max_hold_bars=max_hold_bars,
        )
        if not results:
            fold_reports.append({"fold": k, "params": None, "summary": None})
            continue
        best = results[0]

        fold_trades = []
        for symbol, df_out in test.items():
            arrays = _extract_arrays(_confirmed(df_out))
            fold_trades += _simulate_core(
                symbol, arrays, best['atr_multiplier'], pct, best['adx_threshold'],
                best['min_level'], best['reversal_min_level'], best['require_trend'],
                best['take_profit_r'], best['trailing_stop'],
                disable_reversal_exit, max_hold_bars,
            )
        all_oos_trades += fold_trades

        fold_priced, _ = compute_portfolio_pnl(list(fold_trades), capital, risk_pct, costs_by_symbol)
        fold_reports.append({"fold": k, "params": best, "summary": summarize(fold_priced)})

    combined_trades, combined_curve = compute_portfolio_pnl(all_oos_trades, capital, risk_pct, costs_by_symbol)
    combined_summary = summarize(combined_trades)
    return fold_reports, combined_summary, combined_curve


def print_walk_forward_report(fold_reports, combined_summary, combined_curve, capital) -> None:
    console = Console()
    table = Table(title="Walk-Forward 検証（各foldは直前までの期間で選定→未使用期間で検証）",
                  show_header=True, header_style="bold")
    table.add_column("Fold")
    table.add_column("選定パラメータ（min_lv/atr/adx/rev_lv/trend/TP/trail）")
    table.add_column("Trades", justify="right")
    table.add_column("Win Rate", justify="right")
    table.add_column("Return", justify="right")
    table.add_column("PF", justify="right")

    for r in fold_reports:
        if r["params"] is None:
            table.add_row(str(r["fold"]), "[yellow]候補なし（データ不足）[/yellow]", "—", "—", "—", "—")
            continue
        p = r["params"]
        s = r["summary"]
        tp_str = f"{p['take_profit_r']:.1f}" if p['take_profit_r'] is not None else "—"
        trail_str = "○" if p['trailing_stop'] else "—"
        params_str = (
            f"{p['min_level']}/{p['atr_multiplier']:.1f}/{p['adx_threshold']}/"
            f"{p['reversal_min_level']}/{'○' if p['require_trend'] else '—'}/{tp_str}/{trail_str}"
        )
        table.add_row(
            str(r["fold"]), params_str, str(s["trades"]), f"{s['win_rate']:.1f}%",
            f"{s['total_pnl'] / capital * 100:+.1f}%", _fmt_pf(s["profit_factor"]),
        )
    console.print(table)

    dd = max_drawdown_pct(combined_curve)
    console.print(
        f"\n[bold]通し成績（fold 2以降のout-of-sampleを連続複利で結合）[/bold]: "
        f"trades={combined_summary['trades']} win_rate={combined_summary['win_rate']:.1f}% "
        f"return={combined_summary['total_pnl'] / capital * 100:+.1f}% "
        f"PF={_fmt_pf(combined_summary['profit_factor'])} maxDD={dd:.1f}%"
    )
    console.print(
        "[dim]foldごとに選ばれたパラメータが毎回大きく異なる、またはfoldごとの成績が"
        "不安定な場合は、単一の固定パラメータで安定して勝てる保証はないと解釈すること。[/dim]"
    )


# ------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------

def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="FX-Compass Pro backtest")
    parser.add_argument("--symbols", nargs="+", metavar="SYM", help="対象シンボル（config.yaml を上書き）")
    parser.add_argument("--interval", choices=["1m", "5m", "15m", "1h", "4h", "1d"], help="時間足（config.yaml を上書き）")
    parser.add_argument("--period", help="取得期間（例: 730d, 5y）。省略時は時間足に応じた最大値")
    parser.add_argument("--min-level", type=int, choices=[1, 2, 3, 4], default=1, help="このレベル以上のシグナルのみ取引")
    parser.add_argument("--reversal-min-level", type=int, choices=[1, 2, 3, 4], default=1,
                         help="反対シグナルによる反転決済に必要な最低レベル（大きいほど決済されにくい）")
    parser.add_argument("--require-trend", action="store_true",
                         help="Lv.4に限らず全レベルでEMA200方向とシグナル方向の一致をエントリー条件にする")
    parser.add_argument("--take-profit-r", type=float, default=None,
                         help="SLまでの値幅のR倍で利確する（例: 2.0 = 2Rで利確）。省略時は利確ロジックなし")
    parser.add_argument("--trailing-stop", action="store_true",
                         help="固定SLの代わりにATRベースのトレーリングストップを使う")
    parser.add_argument("--disable-reversal-exit", action="store_true",
                         help="反対シグナルによる反転決済を行わない（SL/TP/max-hold-barsのみで決済する）")
    parser.add_argument("--max-hold-bars", type=int, default=None, metavar="N",
                         help="エントリーからN本の確定足が経過したら時間切れ決済する（未指定なら時間切れなし）")
    parser.add_argument("--ignore-costs", action="store_true",
                         help="スプレッド・スワップコストを無視する（既定はconfig.yamlのcostsまたは内蔵の参考値で考慮する）")
    parser.add_argument("--capital", type=float, default=1_000_000.0, help="初期資金")
    parser.add_argument("--risk-pct", type=float, default=0.01, help="1トレードあたりの資金リスク割合（例: 0.01 = 1%%）")
    parser.add_argument("--config", default="config.yaml", help="config.yaml のパス")
    parser.add_argument("--csv", help="トレード明細の出力先 CSV パス")
    parser.add_argument("--chart", action="store_true", help="資産推移チャートを charts/ に保存する")
    parser.add_argument("--tune", action="store_true",
                         help="min_level等6パラメータのグリッドサーチを実行する（train/testの単一分割で検証）")
    parser.add_argument("--walk-forward", type=int, default=0, metavar="FOLDS",
                         help="時系列をFOLDS分割し、各foldをそれ以前の期間で選定した最良パラメータで"
                              "out-of-sample検証する複数ウィンドウ検証（推奨: 4以上、--tuneより厳格）")
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    analyzer = FXAnalyzerPro(config_path=args.config)

    if args.symbols:
        analyzer.config['trading']['symbols'] = args.symbols
    if args.interval:
        analyzer.config['trading']['interval'] = args.interval

    symbols  = analyzer.config['trading'].get('symbols', ["USDJPY=X"])
    interval = analyzer.config['trading'].get('interval', '1h')
    period   = resolve_backtest_period(interval, args.period)

    console = Console()
    console.print(f"[dim]バックテスト対象: {symbols} / {interval} / period={period}[/dim]")

    df_out_by_symbol = {}
    for symbol in symbols:
        try:
            df_raw = fetch_history(symbol, interval, period)
            if len(df_raw) < 3:
                console.print(f"[yellow]  {symbol}: データ不足のためスキップ[/yellow]")
                continue
            df_out_by_symbol[symbol] = analyzer._calc_indicators(df_raw)
        except Exception as e:
            console.print(f"[red]  {symbol}: 取得失敗 ({e})[/red]")

    if not df_out_by_symbol:
        console.print("[red]バックテスト可能なデータがありませんでした。[/red]")
        return

    bt = Backtester(analyzer)

    costs_by_symbol = {} if args.ignore_costs else build_costs_by_symbol(analyzer.config, symbols)
    if args.ignore_costs:
        console.print("[dim]コスト考慮: OFF（--ignore-costs）[/dim]")
    else:
        console.print(
            "[dim]コスト考慮: ON（config.yamlのcosts設定、無指定分は内蔵の参考値。"
            "実際のブローカー値に置き換えて調整すること）[/dim]"
        )

    if args.walk_forward:
        if args.walk_forward < 2:
            console.print("[red]--walk-forward には2以上を指定すること。[/red]")
            return
        console.print(f"[dim]walk-forward検証: {args.walk_forward}分割（fold 1は学習専用）[/dim]")
        fold_reports, combined_summary, combined_curve = walk_forward(
            analyzer, df_out_by_symbol, args.capital, args.risk_pct, folds=args.walk_forward,
            costs_by_symbol=costs_by_symbol, disable_reversal_exit=args.disable_reversal_exit,
            max_hold_bars=args.max_hold_bars,
        )
        print_walk_forward_report(fold_reports, combined_summary, combined_curve, args.capital)
        return

    if args.tune:
        # train（前半70%）だけでグリッドサーチし、test（後半30%）はパラメータ選定に一切使わない。
        # 全期間で探索してから分割すると、選定の時点で test 期間の成績を見てしまう
        # （データリーケージ）ため、test での「検証」が out-of-sample にならなくなる。
        train, test = split_train_test(df_out_by_symbol)
        console.print("[dim]train（前半70%）のみでグリッドサーチし、testは選定に使わず検証専用とする[/dim]")
        results = run_grid(
            analyzer, train, args.capital, args.risk_pct, costs_by_symbol=costs_by_symbol,
            disable_reversal_exit=args.disable_reversal_exit, max_hold_bars=args.max_hold_bars,
        )
        print_grid_results(results, args.capital)
        if results:
            best = results[0]
            console.print(
                f"\n[bold]最有力候補（trainのみで選定）[/bold]: min_level={best['min_level']}, "
                f"atr_multiplier={best['atr_multiplier']}, adx_threshold={best['adx_threshold']}, "
                f"reversal_min_level={best['reversal_min_level']}, require_trend={best['require_trend']}, "
                f"take_profit_r={best['take_profit_r']}, trailing_stop={best['trailing_stop']}"
            )
            for label, split in (("train (前半70%, 選定に使用)", train), ("test (後半30%, out-of-sample)", test)):
                trades = []
                for symbol, df_out in split.items():
                    arrays = _extract_arrays(_confirmed(df_out))
                    trades += _simulate_core(
                        symbol, arrays, best['atr_multiplier'],
                        analyzer.config.get('risk', {}).get('stop_loss_pct', 0.01),
                        best['adx_threshold'], best['min_level'],
                        best['reversal_min_level'], best['require_trend'],
                        best['take_profit_r'], best['trailing_stop'],
                        args.disable_reversal_exit, args.max_hold_bars,
                    )
                trades, curve = compute_portfolio_pnl(trades, args.capital, args.risk_pct, costs_by_symbol)
                s = summarize(trades)
                console.print(
                    f"  [{label}] trades={s['trades']} win_rate={s['win_rate']:.1f}% "
                    f"return={s['total_pnl'] / args.capital * 100:+.1f}% PF={_fmt_pf(s['profit_factor'])}"
                )
            console.print(
                "[dim]testの成績が大きく崩れる場合は、trainの好成績が過学習（その期間特有の値動きへの適合）"
                "である可能性が高い。より確からしい判定には --walk-forward の利用を推奨する。[/dim]"
            )
        return

    all_trades = []
    per_symbol = {}
    for symbol, df_out in df_out_by_symbol.items():
        trades = bt.simulate_symbol(
            symbol, df_out=df_out, min_level=args.min_level,
            reversal_min_level=args.reversal_min_level, require_trend=args.require_trend,
            take_profit_r=args.take_profit_r, trailing_stop=args.trailing_stop,
            disable_reversal_exit=args.disable_reversal_exit, max_hold_bars=args.max_hold_bars,
        )
        all_trades += trades

    all_trades, curve = compute_portfolio_pnl(all_trades, args.capital, args.risk_pct, costs_by_symbol)
    for symbol in df_out_by_symbol:
        per_symbol[symbol] = summarize([t for t in all_trades if t.symbol == symbol])

    overall = summarize(all_trades)
    dd_pct  = max_drawdown_pct(curve)
    print_report(per_symbol, overall, args.capital, dd_pct)

    if args.csv:
        write_csv(all_trades, args.csv)
        console.print(f"[dim]CSV 出力: {args.csv}[/dim]")

    if args.chart:
        os.makedirs(analyzer.output_dir, exist_ok=True)
        chart_path = os.path.join(analyzer.output_dir, "backtest_equity.png")
        save_equity_chart(curve, chart_path)
        console.print(f"[dim]チャート出力: {chart_path}[/dim]")


if __name__ == "__main__":
    main()
