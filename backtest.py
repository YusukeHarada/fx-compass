"""
FX-Compass Pro バックテストツール

main.py の FXAnalyzerPro（指標計算・シグナル判定ロジック）をそのまま再利用し、
過去データに対してシグナル通りにエントリー/エグジットした場合の損益をシミュレーションする。

エグジット・ルール（README「利確ロジックは持たない」という制約を踏まえた設計）:
  - ATR/固定%ベースの Stop Loss にヒット → SL 価格で決済
  - 反対方向のシグナル（レベル問わず）が発生 → その足の終値で反転決済
  - 同時に1シンボルにつき最大1ポジションのみ保有（ナンピン・両建てなし）
"""

import argparse
import copy
import csv as csv_module
import os
from dataclasses import dataclass, field
from itertools import product

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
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
# トレード・シミュレーション
# ------------------------------------------------------------------

@dataclass
class Trade:
    symbol: str
    direction: str        # "BUY" / "SELL"
    level: int
    entry_time: object
    entry_price: float
    sl_price: float
    exit_time: object = None
    exit_price: float = None
    exit_reason: str = None    # "SL" / "REVERSAL" / "OPEN"
    r_multiple: float = None
    pnl_amount: float = None


def _confirmed(df_out: pd.DataFrame) -> pd.DataFrame:
    """live の analyze() と同じく、末尾の形成中足を除いた確定足のみ返す。"""
    return df_out.iloc[:-1]


class Backtester:

    def __init__(self, analyzer: FXAnalyzerPro):
        self.analyzer = analyzer

    def simulate_symbol(self, symbol, df_raw=None, df_out=None, min_level=1,
                         reversal_min_level=1, require_trend=False) -> list[Trade]:
        """1シンボル分の確定足を1本ずつ走査し、シグナル通りに売買した場合のトレード一覧を返す。
        PnL はまだ計算しない（compute_portfolio_pnl で口座資金をまたいで計算する）。

        reversal_min_level : 反対シグナルによる反転決済に必要な最低レベル。
            既定の 1 は「レベルを問わずクロスが出たら即決済」（従来挙動）。
            大きくするほど弱い逆行シグナルでは決済されなくなり、ポジションを保持しやすくなる。
        require_trend : True の場合、Lv.4 に限らず全レベルで EMA200 方向とシグナル方向が
            一致しないとエントリーしない（トレンドフィルターを全レベルに適用する）。
        """
        if df_out is None:
            if df_raw is None or len(df_raw) < 3:
                return []
            df_out = self.analyzer._calc_indicators(df_raw)
        confirmed = _confirmed(df_out)
        n = len(confirmed)
        if n < 2:
            return []

        l_cfg = self.analyzer.config['logic']
        r_cfg = self.analyzer.config.get('risk', {})
        mult  = r_cfg.get('atr_multiplier', 2.0)
        pct   = r_cfg.get('stop_loss_pct', 0.01)

        trades: list[Trade] = []
        position: Trade | None = None

        for i in range(1, n):
            prev, curr = confirmed.iloc[i - 1], confirmed.iloc[i]
            sig, lv = self.analyzer.analyze_row(prev, curr, l_cfg, 'MACD', 'MACDs', 'RSI')

            if position is not None:
                hit_sl = (curr['Low'] <= position.sl_price) if position.direction == "BUY" \
                    else (curr['High'] >= position.sl_price)
                reversal = (sig != "HOLD") and (sig != position.direction) and (lv >= reversal_min_level)
                if hit_sl:
                    position.exit_time   = confirmed.index[i]
                    position.exit_price  = position.sl_price
                    position.exit_reason = "SL"
                    trades.append(position)
                    position = None
                elif reversal:
                    position.exit_time   = confirmed.index[i]
                    position.exit_price  = curr['Close']
                    position.exit_reason = "REVERSAL"
                    trades.append(position)
                    position = None
                continue

            if sig != "HOLD" and lv >= min_level:
                if require_trend:
                    trend_val = curr.get('trend', float('nan'))
                    trend_ok = (not pd.isna(trend_val)) and (
                        (sig == "BUY" and trend_val == 1) or (sig == "SELL" and trend_val == 0)
                    )
                    if not trend_ok:
                        continue
                atr = curr.get('ATR', float('nan'))
                if not pd.isna(atr) and atr > 0:
                    sl = curr['Close'] - mult * atr if sig == "BUY" else curr['Close'] + mult * atr
                else:
                    sl = curr['Close'] * ((1 - pct) if sig == "BUY" else (1 + pct))
                position = Trade(
                    symbol=symbol, direction=sig, level=lv,
                    entry_time=confirmed.index[i], entry_price=float(curr['Close']), sl_price=float(sl),
                )

        if position is not None:
            position.exit_time   = confirmed.index[-1]
            position.exit_price  = float(confirmed.iloc[-1]['Close'])
            position.exit_reason = "OPEN"
            trades.append(position)

        return trades


def compute_portfolio_pnl(trades: list[Trade], capital: float, risk_pct: float):
    """全シンボルのトレードを時系列でマージし、単一の口座資金でポジションサイジング・複利計算を行う。
    エントリー時点の資金の risk_pct 分を SL までの値幅で割ってユニット数を決め、
    決済順に資金へ反映する（含み損益中の OPEN トレードは資金に反映しない）。"""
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
        risk_per_unit = abs(t.entry_price - t.sl_price)
        if etype == 0:
            units_map[idx] = (equity * risk_pct / risk_per_unit) if risk_per_unit > 0 else 0.0
        else:
            units = units_map.get(idx, 0.0)
            price_diff = (t.exit_price - t.entry_price) if t.direction == "BUY" \
                else (t.entry_price - t.exit_price)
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
            "symbol", "direction", "level", "entry_time", "entry_price", "sl_price",
            "exit_time", "exit_price", "exit_reason", "r_multiple", "pnl_amount",
        ])
        for t in trades:
            writer.writerow([
                t.symbol, t.direction, t.level, t.entry_time, t.entry_price, t.sl_price,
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
MIN_TRADES_FOR_RANK      = 10


def run_grid(analyzer, df_out_by_symbol, capital, risk_pct, min_trades=MIN_TRADES_FOR_RANK):
    """min_level / atr_multiplier / adx.threshold / reversal_min_level / require_trend の
    組み合わせをグリッドサーチする。これらは指標そのもの（MACD/RSI/EMA200/ATR/ADXの値）に
    影響しないため、df_out（指標計算済み）を1回だけ計算して使い回せる。"""
    bt = Backtester(analyzer)
    original_mult = analyzer.config.get('risk', {}).get('atr_multiplier', 2.0)
    original_adx  = analyzer.config.get('logic', {}).get('adx', {}).get('threshold', 25)

    results = []
    try:
        combos = product(
            MIN_LEVEL_GRID, ATR_MULTIPLIER_GRID, ADX_THRESHOLD_GRID,
            REVERSAL_MIN_LEVEL_GRID, REQUIRE_TREND_GRID,
        )
        for min_level, mult, adx_th, rev_lv, req_trend in combos:
            analyzer.config.setdefault('risk', {})['atr_multiplier'] = mult
            analyzer.config.setdefault('logic', {}).setdefault('adx', {})['threshold'] = adx_th

            all_trades = []
            for symbol, df_out in df_out_by_symbol.items():
                all_trades += bt.simulate_symbol(
                    symbol, df_out=df_out, min_level=min_level,
                    reversal_min_level=rev_lv, require_trend=req_trend,
                )
            all_trades, curve = compute_portfolio_pnl(all_trades, capital, risk_pct)
            summary = summarize(all_trades)
            if summary["trades"] < min_trades:
                continue
            results.append({
                "min_level": min_level, "atr_multiplier": mult, "adx_threshold": adx_th,
                "reversal_min_level": rev_lv, "require_trend": req_trend,
                "summary": summary, "dd_pct": max_drawdown_pct(curve),
            })
    finally:
        analyzer.config['risk']['atr_multiplier'] = original_mult
        analyzer.config['logic']['adx']['threshold'] = original_adx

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
    parser.add_argument("--capital", type=float, default=1_000_000.0, help="初期資金")
    parser.add_argument("--risk-pct", type=float, default=0.01, help="1トレードあたりの資金リスク割合（例: 0.01 = 1%%）")
    parser.add_argument("--config", default="config.yaml", help="config.yaml のパス")
    parser.add_argument("--csv", help="トレード明細の出力先 CSV パス")
    parser.add_argument("--chart", action="store_true", help="資産推移チャートを charts/ に保存する")
    parser.add_argument("--tune", action="store_true", help="min_level / ATR倍率 / ADX閾値のグリッドサーチを実行する")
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

    if args.tune:
        results = run_grid(analyzer, df_out_by_symbol, args.capital, args.risk_pct)
        print_grid_results(results, args.capital)
        if results:
            best = results[0]
            console.print(
                f"\n[bold]最有力候補[/bold]: min_level={best['min_level']}, "
                f"atr_multiplier={best['atr_multiplier']}, adx_threshold={best['adx_threshold']}, "
                f"reversal_min_level={best['reversal_min_level']}, require_trend={best['require_trend']}"
            )
            train, test = split_train_test(df_out_by_symbol)
            for label, split in (("train (前半70%)", train), ("test (後半30%)", test)):
                analyzer.config['risk']['atr_multiplier'] = best['atr_multiplier']
                analyzer.config['logic']['adx']['threshold'] = best['adx_threshold']
                trades = []
                for symbol, df_out in split.items():
                    trades += bt.simulate_symbol(
                        symbol, df_out=df_out, min_level=best['min_level'],
                        reversal_min_level=best['reversal_min_level'], require_trend=best['require_trend'],
                    )
                trades, curve = compute_portfolio_pnl(trades, args.capital, args.risk_pct)
                s = summarize(trades)
                console.print(
                    f"  [{label}] trades={s['trades']} win_rate={s['win_rate']:.1f}% "
                    f"return={s['total_pnl'] / args.capital * 100:+.1f}% PF={_fmt_pf(s['profit_factor'])}"
                )
        return

    all_trades = []
    per_symbol = {}
    for symbol, df_out in df_out_by_symbol.items():
        trades = bt.simulate_symbol(
            symbol, df_out=df_out, min_level=args.min_level,
            reversal_min_level=args.reversal_min_level, require_trend=args.require_trend,
        )
        all_trades += trades

    all_trades, curve = compute_portfolio_pnl(all_trades, args.capital, args.risk_pct)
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
