# FX-Compass Pro (為替羅針盤 Pro)

[![CI Status](https://github.com/YusukeHarada/fx-compass/actions/workflows/test.yml/badge.svg)](https://github.com/YusukeHarada/fx-compass/actions/workflows/test.yml)

FX-Compass Proは、為替相場のテクニカル分析を自動化し、統計的な優位性に基づいた意思決定を支援するマルチシンボル・スキャニングツールです。

---

## I. ユーザーガイド (User Guide)

### 1. 概要

MACD・RSI・EMA200・ATR・ADX の 5 指標を組み合わせ、相場の転換点を **4 段階のシグナル強度**で判定します。複数の通貨ペアを同時にスキャンし、カラー表示のサマリーテーブルと PNG チャートで結果を提示します。

### 2. クイックスタート

#### 必要環境

* Python 3.10 以上
* インターネット接続（為替データの取得用）

#### セットアップ

```bash
# 本番依存のみインストール
pip install .

# 開発・テスト用依存も含めてインストール
pip install -e ".[dev]"
```

#### 実行方法

```bash
# 基本: config.yaml の設定でスキャン
python main.py

# シンボルと時間足を直接指定
python main.py --symbols USDJPY=X EURJPY=X --interval 1h

# Lv.2 以上のシグナルのみ表示
python main.py --min-level 2

# 定期監視モード（config の watch_interval_seconds ごとに自動更新）
python main.py --watch
```

実行すると、ターミナルに以下のようなカラーテーブルが表示されます。

```
                        FX-Compass Pro — Signal Summary
┏━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━┳━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━━┓
┃ Symbol     ┃ Signal                 ┃ Lv ┃   Price ┃      S/L ┃ Time         ┃
┡━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━╇━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━┩
│ MXNJPY=X   │ BUY CONFIRMED (Lv.4)   │  4 │   9.163 │    9.145 │ 06/01 00:00  │  ← bold magenta
│ GBPUSD=X   │ SELL STRONG (Lv.3)     │  3 │   1.345 │    1.347 │ 06/01 00:00  │  ← bold green
│ USDJPY=X   │ HOLD                   │  — │ 159.448 │        — │ 06/01 00:00  │  ← dim
└────────────┴────────────────────────┴────┴─────────┴──────────┴──────────────┘
```

チャートは `charts/` ディレクトリに PNG として保存されます（シグナルあり時のみ）。

#### テストの実行

```bash
pytest tests/ --cov=main --cov-report=term-missing
```

### 6. スマホ通知（Discord）のセットアップ

GitHub Actions の cron を使い、シグナル発生時に Discord チャンネルへ通知します。スマホに Discord アプリを入れておけばプッシュ通知が届きます。

**Step 1 — Discord Webhook URL を取得**

1. Discord で通知を受け取りたいチャンネルを開く
2. チャンネル設定（歯車アイコン）→ **連携サービス** → **ウェブフック** → **新しいウェブフック**
3. 「ウェブフック URL をコピー」でコピー

**Step 2 — GitHub Secret に登録**

リポジトリの **Settings → Secrets and variables → Actions → New repository secret** で以下を追加します。

| Name | Value |
|------|-------|
| `DISCORD_WEBHOOK_URL` | コピーした Webhook URL |

**Step 3 — Actions が自動実行される**

[.github/workflows/notify.yml](.github/workflows/notify.yml) が平日の毎時 0 分（UTC）に自動でスキャンを実行し、Lv.2 以上のシグナルが出たときのみ Discord へ通知します。

```
**[FX-Compass]**
USDJPY=X: BUY CONFIRMED (Lv.4) @ 157.230 SL:155.180
```

**ローカルでの手動確認**

```bash
DISCORD_WEBHOOK_URL=<your_webhook_url> python main.py --min-level 1
```

> **コスト:** 平日毎時実行 = 月 約480分 < GitHub Actions 無料枠 2,000分。Discord も無料。

### 3. CLI オプション一覧

| オプション | 説明 | 例 |
|-----------|------|-----|
| `--symbols SYM [SYM ...]` | スキャン対象シンボルを指定（config.yaml を上書き） | `--symbols USDJPY=X EURJPY=X` |
| `--interval {1m,5m,15m,1h,4h,1d}` | 時間足を指定（config.yaml を上書き） | `--interval 4h` |
| `--min-level {1,2,3,4}` | このレベル以上のシグナルのみ表示（デフォルト: 1） | `--min-level 3` |
| `--watch` | 定期的にスキャンを繰り返す | `--watch` |

### 4. シグナル判定の読み方

| レベル | 表示 | 色 | 昇格条件 |
|-------|------|----|---------|
| **Lv.1 WATCH** | 監視開始フェーズ | 白 | MACD クロス発生 |
| **Lv.2 STANDARD** | 反転の可能性あり | 黄 | MACD クロス + MACD がゼロ境界の適切な側 |
| **Lv.3 STRONG** | 複数指標が一致 | 緑 | Lv.2 + RSI が回復・天井ゾーン（30-50 / 50-70） |
| **Lv.4 CONFIRMED** | 最高確度シグナル | 紫 | Lv.3 + EMA200 方向一致 + ADX > 25（トレンド相場） |

### 5. config.yaml パラメータ仕様

| キー | 説明 | デフォルト |
|-----|------|-----------|
| `trading.symbols` | 監視する通貨ペアのリスト（yfinance 形式） | — |
| `trading.interval` | 時間足 (`1m` `5m` `15m` `1h` `4h` `1d`) | `1h` |
| `trading.period` | データ取得期間（`1m`/`5m` 足は自動で `1d` に調整） | `3mo` |
| `trading.watch_interval_seconds` | `--watch` モードのリフレッシュ間隔（秒） | `300` |
| `logic.macd.fast` | MACD 短期 EMA 期間 | `12` |
| `logic.macd.slow` | MACD 長期 EMA 期間 | `26` |
| `logic.macd.signal` | MACD シグナル期間 | `9` |
| `logic.rsi.length` | RSI 計算期間 | `14` |
| `logic.rsi.buy_threshold` | RSI 買い閾値（Lv.3 下限） | `30` |
| `logic.rsi.sell_threshold` | RSI 売り閾値（Lv.3 上限） | `70` |
| `logic.adx.period` | ADX 計算期間 | `14` |
| `logic.adx.threshold` | Lv.4 昇格に必要な ADX 最小値 | `25` |
| `risk.stop_loss_pct` | ATR 未取得時の固定損切り幅（小数） | `0.01`（1%） |
| `risk.atr_period` | ATR 計算期間 | `14` |
| `risk.atr_multiplier` | 損切り幅の ATR 倍率（`価格 ± ATR × multiplier`） | `2.0` |

### 7. 設計上の制約・既知の限界

* **利確ロジックは持たない** — Stop Loss のみ定義。利確タイミングは利用者が判断する。
* **直近 2 本のみで判定** — クロス検出は最新ローソク足 2 本のみ参照する。
* **シグナル連続出力の制御なし** — 連続 BUY シグナル時のナンピン禁止ルールは持たない。
* **外部 API 依存** — `yfinance` の障害時はデータ取得が失敗する。エラーはシンボル単位で記録しスキャンを継続する。
* **短期足の精度** — `1m`/`5m` 足はノイズが多くダマシが増える。`1h` 以上を推奨。
* **EMA200 の信頼性** — データ期間が 200 本未満の場合、EMA200 は統計的に不安定。Lv.4 判定は NaN ガードで自動的にスキップされる。
* **投資助言ではない** — 本ツールの出力は意思決定の補助情報であり、売買を推奨するものではない。
* **過去の成績は将来の成績を保証しない** — バックテストや `--tune`/`--walk-forward` で良い数値が出ても、それは過去データへの適合（過学習）である可能性を常に疑うこと。特に探索の組み合わせ数が多いほど、たまたま良く見えるパラメータが出やすい（多重比較問題）。
* **レバレッジFX特有のリスクは未考慮** — 追証・強制ロスカット、週末や指標発表時のギャップ（想定 SL 価格を飛び越えての約定）、24時間値動きし続けることによる想定外の損失拡大など、`backtest.py` のシミュレーションはこれらを考慮していない。実際の損失は試算より大きくなり得る。

---

### 8. バックテスト（`backtest.py`）とパラメータチューニング

「今の `config.yaml` の設定でどれくらい儲かるか」を過去データで検証し、パラメータ調整の判断材料にするためのツール。`main.py` と同じ `FXAnalyzerPro`（指標計算・シグナル判定）をそのまま使うため、live のロジックと乖離しない。

#### 8.1 エグジット・ルール

本ツールは「利確ロジックを持たない」設計（8章冒頭参照）のため、バックテストでは以下のルールで決済をシミュレートする。

* **SL 決済**：エントリー時に算出した Stop Loss（ATR × `atr_multiplier`、またはフォールバックの `stop_loss_pct`）に価格が到達したら決済。`--trailing-stop` を付けると、有利な方向へ更新した高値/安値から ATR × `atr_multiplier` だけ離した位置へ SL が追従する（不利な方向には動かない）。
* **TP 決済**：`--take-profit-r` を指定すると、SL までの値幅の指定 R 倍に到達した時点で決済する（例: `2.0` なら 2R で利確）。省略時は利確ロジックなし。
* **時間切れ決済**：`--max-hold-bars N` を指定すると、エントリーから N 本の確定足が経過してもSL/TP/反転が発生しない場合、その足の終値で強制決済する。
* **反転決済**：反対方向のシグナルが `--reversal-min-level` 以上のレベルで出たら、その足の終値で決済。既定値の `1` はレベルを問わず即決済する従来挙動。値を上げるほど弱い逆行では決済されにくくなる。`--disable-reversal-exit` を付けると反転決済そのものを行わず、SL/TP/時間切れという「構造的な」条件のみで決済する（後述のプロトレーダー視点レビューを踏まえた実験用フラグ）。
* 同一足で SL/TP/時間切れ/反転が同時に条件を満たしうる場合は **SL → TP → 時間切れ → 反転** の優先順位で決済する（保守的な想定）。
* **OPEN（未決済）**：データ終端まで上記どれも発生しなかった場合、直近終値で含み損益として扱う（実現損益には含めない）。
* 1シンボルにつき同時に保有できるポジションは1つまで（ナンピン・両建てなし）。
* `--require-trend` を付けると、Lv.4 に限らず全レベルで EMA200 方向とシグナル方向の一致をエントリー条件にできる（Lv.1〜3 のカウンタートレンド・エントリーを除外する実験用フラグ）。

#### 8.2 資金管理とコストの前提

* 全シンボル共通の単一口座（初期資金 `--capital`）を使い、シグナル発生順に **1トレードあたり資金の `--risk-pct`** をリスクに晒す（Stop Loss までの値幅から逆算したロット数）。
* 決済順に資金へ複利で反映する（含み損益中の OPEN トレードは資金に反映されない）。
* **スプレッド・スワップは既定で考慮する**（`config.yaml` の `costs` セクション、シンボル未指定分は `backtest.py` 内蔵の参考値にフォールバック）。ラウンドトリップのスプレッドと保有日数分のスワップ（買い/売り別、正負どちらもあり得る）を損益から差し引く。**これらの数値はブローカーの実測値ではなく方向性を示すための参考値**であり、実運用を検討する場合は必ず自分の口座の実際のスプレッド・スワップに置き換えること。`--ignore-costs` でコスト無視の試算（従来挙動）に戻せる。
* スリッページ（SL/TP価格を飛び越えての約定）は考慮していない。

#### 8.3 実行方法

```bash
# config.yaml の設定のまま、可能な限り長い期間でバックテスト
python backtest.py

# シンボル・時間足・期間・レベルを指定
python backtest.py --symbols USDJPY=X EURJPY=X --interval 1h --period 730d --min-level 3

# 資金・リスク設定を指定
python backtest.py --capital 1000000 --risk-pct 0.01

# トレード明細をCSV出力 / 資産推移チャートを出力
python backtest.py --csv trades.csv --chart

# 反転決済の感度・トレンドフィルターを調整
python backtest.py --reversal-min-level 3 --require-trend

# 反転決済をやめ、構造的な条件（SL/TP/時間切れ）のみで決済する
python backtest.py --disable-reversal-exit --max-hold-bars 48 --trailing-stop

# コストを無視した試算（コストありとの比較用）
python backtest.py --ignore-costs

# min_level × ATR倍率 × ADX閾値 × 反転決済感度 × トレンドフィルター × TP × トレーリングのグリッドサーチ
python backtest.py --tune

# より厳格な複数ウィンドウ検証（実行に数分かかることがある。8.5節参照）
python backtest.py --walk-forward 5

# 4時間足（yfinanceにネイティブ足がないため1h足をリサンプリング）
python backtest.py --interval 4h
```

`--tune` はまず前半70%（train）・後半30%（test）にデータを分割し、**train だけ**でグリッドサーチして候補をランキングする（test は選定に一切使わない）。その上で train 選定時の最有力候補を test（未使用＝out-of-sample）で検証し、成績が大きく崩れる場合は過学習（train期間特有の値動きへの適合）を疑う。全期間で探索してから分割すると、選定時点で test の成績を見てしまう（データリーケージ）ため、あえて分割してから探索する順序にしている。

`--walk-forward N` は時系列を N 分割し、各 fold を「それより前の全期間」でグリッドサーチして選んだ最良パラメータのみで out-of-sample 検証する（expanding window）。単発の train/test 分割より過学習を見抜きやすいが、fold ごとに `--tune` 相当のグリッドサーチを繰り返すため実行時間は長くなる。

#### 8.4 CLI オプション一覧

| オプション | 説明 | 既定値 |
|-----------|------|--------|
| `--symbols SYM [SYM ...]` | 対象シンボル（config.yaml を上書き） | config.yaml の設定 |
| `--interval` | 時間足（config.yaml を上書き、`4h`は1h足からリサンプリング） | config.yaml の設定 |
| `--period` | 取得期間（例: `730d`, `5y`）。省略時は時間足ごとの yfinance 最大値 | `1h`→`730d` 等 |
| `--min-level {1,2,3,4}` | このレベル以上のシグナルのみ取引 | `1` |
| `--reversal-min-level {1,2,3,4}` | 反対シグナルによる反転決済に必要な最低レベル | `1` |
| `--require-trend` | 全レベルでEMA200方向とシグナル方向の一致をエントリー条件にする | オフ |
| `--take-profit-r` | SLまでの値幅のR倍で利確する（例: `2.0`） | 利確なし |
| `--trailing-stop` | 固定SLの代わりにATRベースのトレーリングストップを使う | オフ |
| `--disable-reversal-exit` | 反対シグナルによる反転決済を行わない | オフ |
| `--max-hold-bars N` | エントリーからN本経過したら時間切れ決済する | 時間切れなし |
| `--ignore-costs` | スプレッド・スワップコストを無視する | コスト考慮あり |
| `--capital` | 初期資金 | `1000000` |
| `--risk-pct` | 1トレードあたりの資金リスク割合 | `0.01`（1%） |
| `--csv PATH` | トレード明細CSVの出力先 | — |
| `--chart` | 資産推移チャートを `charts/backtest_equity.png` に保存 | オフ |
| `--tune` | min_level 等7パラメータのグリッドサーチを実行（train/testの単一分割で検証） | オフ |
| `--walk-forward N` | N分割の複数ウィンドウ out-of-sample 検証（`--tune`より厳格） | オフ |

#### 8.5 既知の限界

* **合成データではなく実データでの実行が前提** — `yfinance` 経由で Yahoo Finance にアクセスできる環境（ローカル PC や GitHub Actions）で実行すること。ネットワークが制限された環境（一部のサンドボックス実行環境など）では実データを取得できない。
* **`logic.rsi.buy_threshold` / `sell_threshold` は現状シグナル判定に使われていない** — `analyze_row` の Lv.3 判定は `30 ≦ RSI ≦ 50`（BUY）/`50 ≦ RSI ≦ 70`（SELL）を直接コード内に固定しており、config の値はチャート描画のみに使われる。RSI 閾値をチューニングしたい場合はコード側の定数を変更する必要がある。
* **`--tune`/`--walk-forward` は7パラメータのみを対象とする** — `min_level` / `atr_multiplier` / `adx.threshold` / `reversal_min_level` / `require_trend` / `take_profit_r` / `trailing_stop` は指標の再計算が不要なため高速に探索できるが、MACD/RSI/ADXの期間パラメータ、`disable_reversal_exit`、`max_hold_bars` は自動探索の対象外（組み合わせ数が膨らみ実行時間が悪化するため）。後者2つを試したい場合は `--tune` の結果を踏まえて手動で組み合わせること。
* **スプレッド・スワップは既定で考慮するが、あくまで参考値**（8.2節）。実際のブローカーの値と乖離があり得るほか、スリッページは未考慮のため、取引回数が多い設定（例: `min_level=1`）ほど実運用の成績は本ツールの試算よりさらに悪化しやすい。
* **`--tune` の実行時間**: シミュレーション本体は numpy 配列を直接走査する実装になっており、1シンボルあたり数万本規模のデータ・768通りのグリッドサーチでも1分未満で完了する（ベンチマーク: 12,000本×6シンボルで約45〜75秒）。`--walk-forward N` は内部で `--tune` 相当のグリッドサーチを `N-1` 回繰り返すため、同条件で数分かかることがある（`--walk-forward 5` で数分〜十数分程度を目安にすること）。それ以上に極端に遅い場合はネットワーク（データ取得）側の問題を疑うこと。

#### 8.6 実データでの検証結果からの考察（2026-07時点）

`USDJPY=X / AUDJPY=X / MXNJPY=X / TRYJPY=X / EURJPY=X / GBPUSD=X`、1h足・730日分での実測では、既定設定（`min_level=1`, `atr_multiplier=2.0`, `adx.threshold=25`, 反転決済は常時有効）で初期資金100万円が約9.1万円まで減少（リターン -90.9%、最大ドローダウン92.9%、総トレード数4,623件）した。

> **`--tune` の初期実装にはデータリーケージがあった**：全期間で候補をランキングしてから train/test に分けていたため、選定の時点で test 期間の成績を見てしまっていた（train が赤字なのに test だけ大幅黒字、という不自然な結果として発覚）。現在は train だけで候補を選び test は選定に一切使わない順序に修正済み（8.3節）。過去に `--tune` を実行したことがある場合は再実行して結果を見直すこと。

レベル別内訳を見ると、最も厳格なはずの Lv.4（EMA200トレンド一致 + ADX>25）が平均R -0.18 と全レベル中最も悪く、Lv.1〜3 より劣化していた。「反対シグナルが1本でも出たら即決済」というエグジット・ルールが、Lv.4 が本来得意とするはずの強いトレンド相場で、トレンド継続中の小さな逆行ブレによりポジションを早期に刈り取ってしまっていることが主因と考えられる。この仮説を検証するために `--reversal-min-level` と `--require-trend` を追加した。優先して試す価値がある方向性：

1. `--reversal-min-level 3` 以上でトレンド追随中の早期決済を抑える
2. `--require-trend` で Lv.1〜3 のカウンタートレンド・エントリーを除外する
3. `--interval 4h` や `1d` でノイズによるダマシ・過剰トレードを減らす
4. TRYJPY=X のような構造的に一方向へ推移しやすい通貨ペアを対象から外す、または個別に検証する

その後、リーケージを修正した `--tune` を実データで再実行したところ、train（前半70%）で選んだ最良候補は **train +33.6% に対し test（未使用のout-of-sample）は -36.7%** という結果になった。これは典型的な過学習のサインであり、上記のパラメータ調整（`min_level` / `atr_multiplier` / `adx.threshold` / `reversal_min_level` / `require_trend`）の範囲内では汎化する組み合わせが見つからなかったことを意味する。

#### 8.7 専門家視点レビューと対応（2026-07時点）

上記の結果を踏まえ、FXプロフェッショナルトレーダー・（株式や投資信託も含め手広く運用する）個人投資家・ファイナンシャルプランナーという3つの視点でレビューを行った。3者に共通した指摘は以下の通り。

* **-90.9%・最大ドローダウン92.9%という結果自体が「戦略として成立していない」水準** であり、パラメータ調整で覆るレベルではない可能性が高い。
* **train +33.6% / test -36.7% は教科書的な過学習のサイン** — 「もっと良い設定を探す」のではなく、シグナルロジック自体にエッジがあるのかを疑うべき段階。
* **対象6ペア中5ペアがJPYクロス**（USDJPY/AUDJPY/MXNJPY/TRYJPY/EURJPY）であり、通貨分散ではなく実質的に円の単一ファクターへの集中エクスポージャーになっている。
* **コスト（スプレッド・スワップ）未考慮の影響が致命的** — 実測で4,623件という取引頻度ではコスト抜きの数字はほぼ参考にならない。特に TRYJPY はスワップが大きく、他の主要ペアと同列に集計すべきではない。
* **多重比較問題** — `--tune`/`--walk-forward` のような広い探索空間は、たまたま良く見える組み合わせを必ず生む。

プロトレーダーからは特に、「反対シグナルが出たら即反転決済」という設計自体への疑問が挙がった（Lv.4の平均Rが全レベル中最悪という実測が、トレンド継続中の早すぎる決済を裏付けている）。ファイナンシャルプランナーからは、この結果を見てなお「勝てる設定探し」を続けること自体への懸念（サンクコスト・ギャンブラーの誤謬）と、実資金投入は見送るべきという指摘があった。

これらを受けて次を実装した（このセッションで対応済み）。

1. **コストモデルの導入**（8.2節）: `config.yaml` の `costs` セクションでシンボルごとのスプレッド・スワップを指定し、`--tune`/`--walk-forward` を含めコスト込みで評価できるようにした。`--ignore-costs` でコスト無視の試算にも戻せる。
2. **反転決済ロジックの再設計**（8.1節）: `--disable-reversal-exit` で反転決済そのものを無効化し、SL/TP/`--max-hold-bars`（時間切れ決済）という構造的な条件のみでの決済を試せるようにした。
3. **本節（8.7）を含む、README上のリスク開示の強化**（7章末尾）: 過学習リスク・レバレッジFX特有のリスク（追証・ロスカット・週末ギャップ）を明記した。

**未対応（今後の課題）**: TRYJPY/MXNJPY を切り離した個別検証、通貨ペア間の相関を考慮したポートフォリオ全体のリスク予算管理は、このセッションでは実施していない。また、コストモデルの数値は上述の通り「参考値」であり、実際のブローカー値での再検証が必須である。

---

## II. 技術仕様書 (Technical Specifications)

### 1. 要求定義 (Requirements Definition)

#### 1.1 機能的要求

* **多変量テクニカル分析**: MACD・RSI・EMA200・ATR・ADX を統合し、4 段階のシグナル強度で判定すること。
* **マルチシンボル・スキャニング**: 複数シンボルに対するバッチ処理を行い、一貫した分析結果を提供すること。
* **CLI インターフェース**: `--symbols` / `--interval` / `--min-level` / `--watch` によりコマンドライン操作を可能にすること。
* **リッチターミナル表示**: レベル別に色分けされたテーブルで全シンボルのサマリーを一画面で提示すること。
* **データ・ビジュアライゼーション**: 分析結果を PNG チャートとして出力し、判定根拠をグラフィカルに提示すること。
* **動的リスク管理**: エントリー価格のボラティリティ（ATR）に基づく Stop Loss を算出すること。

#### 1.2 非機能的要求

* **可搬性**: 標準的な科学計算ライブラリのみで指標計算を実装し、CI/CD 環境との互換性を確保する。
* **保守性**: アルゴリズムを内部カプセル化し、外部ライブラリの仕様変更による影響を最小限に抑える。
* **副作用の排除**: `_calc_indicators` は入力 DataFrame を変更しない純粋関数として実装する。

### 2. システム設計 (System Design)

#### 2.1 アーキテクチャ設計

```
CLI Entry Point (_parse_args / main)
        │
        ├─ Data Acquisition 層  ── fetch_data() ── yfinance
        │
        ├─ Logic Engine 層      ── _calc_indicators()  [MACD / RSI / EMA200 / ATR / ADX]
        │                          analyze_row()        [Lv.0〜4 状態遷移]
        │                          analyze()            [ATR ベース SL 算出]
        │
        └─ Presentation 層      ── _print_results_table()  [rich カラーテーブル]
                                   generate_chart()         [matplotlib PNG]

backtest.py（別 CLI、main.py の Logic Engine 層を再利用）
        │
        ├─ Backtester.simulate_symbol()   ── 確定足を走査しシグナル通りに売買（SL/TP/反転/時間切れ/OPEN）
        ├─ build_costs_by_symbol()        ── config.yaml の costs からスプレッド・スワップを組み立て
        ├─ compute_portfolio_pnl()        ── 単一口座でのポジションサイジング・複利計算・コスト反映
        ├─ run_grid()                     ── min_level 等7パラメータのグリッドサーチ（単一train/test分割）
        ├─ walk_forward()                 ── 複数ウィンドウでのout-of-sample検証（expanding window）
        └─ print_report() / write_csv() / save_equity_chart()
```

#### 2.2 判定アルゴリズムの状態遷移

| MACD 位置 | クロス種別 | RSI 範囲 | EMA200 方向 | ADX | シグナル | レベル |
|-----------|-----------|---------|------------|-----|---------|-------|
| ≥ 0 | ゴールデンクロス | any | — | — | BUY | Lv.1 WATCH |
| < 0 | ゴールデンクロス | 範囲外 | — | — | BUY | Lv.2 STANDARD |
| < 0 | ゴールデンクロス | 30 ≦ RSI ≦ 50 | — | — | BUY | Lv.3 STRONG |
| < 0 | ゴールデンクロス | 30 ≦ RSI ≦ 50 | 上昇（価格 > EMA200） | > 25 | BUY | **Lv.4 CONFIRMED** |
| ≤ 0 | デッドクロス | any | — | — | SELL | Lv.1 WATCH |
| > 0 | デッドクロス | 範囲外 | — | — | SELL | Lv.2 STANDARD |
| > 0 | デッドクロス | 50 ≦ RSI ≦ 70 | — | — | SELL | Lv.3 STRONG |
| > 0 | デッドクロス | 50 ≦ RSI ≦ 70 | 下降（価格 < EMA200） | > 25 | SELL | **Lv.4 CONFIRMED** |
| — | クロスなし | any | — | — | HOLD | Lv.0 |

#### 2.3 損切り価格（Stop Loss）算出

```
ATR が有効な場合:
  BUY  SL = Close - ATR × atr_multiplier
  SELL SL = Close + ATR × atr_multiplier

ATR が NaN（データ不足）の場合（フォールバック）:
  BUY  SL = Close × (1 - stop_loss_pct)
  SELL SL = Close × (1 + stop_loss_pct)
```

### 3. 品質保証とトレーサビリティ (Quality & Traceability)

#### 3.1 テスト構成

| テストクラス | 観点 | 主な検証内容 |
|-------------|------|------------|
| `TestCalcIndicators` | ホワイトボックス | EMA 収束・RSI 上下限・副作用なし・ゼロ除算耐性 |
| `TestNewIndicators` | ホワイトボックス | EMA200・ATR・ADX 列の存在と値の妥当性 |
| `TestAnalyzeRow` | ブラックボックス | 全シグナル状態遷移・RSI 境界値（Lv.0〜3） |
| `TestAnalyzeRowLv4` | ブラックボックス | Lv.4 昇格条件・EMA200/ADX ブロック条件 |
| `TestBuildSignalMessage` | ブラックボックス | 全 9 パターン（HOLD / BUY・SELL Lv.1〜4） |
| `TestAnalyze` | ブラックボックス | 返り値・入力不変性・データ不足 |
| `TestAtrStopLoss` | ブラックボックス | ATR ベース SL の方向性・フォールバック |
| `TestAnalyzeSlPriceDirect` | ブラックボックス | モックによる BUY/SELL 損切り価格の検証 |
| `TestRobustness` | 堅牢性 | NaN 含有・定数系列・データ本数の境界（1本/2本） |
| `TestGenerateChart` | 副作用 | PNG 出力の存在・出力先・ファイル名の正確性 |
| `TestGenerateChartSignalMarker` | 副作用 | シグナルマーカー描画ブランチの到達確認 |
| `TestFetchData` | モック | yfinance 呼び出し・period 自動調整・MultiIndex 処理 |
| `TestAnalyzeSlPrice` | 統合 | 実値データでの BUY/SELL シグナル・SL 方向性 |
| `TestMainFlow` | 統合 | fetch_data → analyze → generate_chart パイプライン |
| `TestParseArgs` | CLI | `--symbols` / `--interval` / `--min-level` / `--watch` |
| `TestMainFunction` | CLI | `main()` の全分岐（通常・シンボル上書き・例外・watch） |
| `TestMainEntrypoint` | エントリー | `__main__` ブロックが `main()` を呼び出すことの確認 |
| `TestNotifyDiscord` | Discord 通知 | POST リクエスト送信・ネットワークエラー時のクラッシュ回避 |

`tests/test_backtest.py`（`backtest.py` 用）は以下を検証します。

| テストクラス | 観点 | 主な検証内容 |
|-------------|------|------------|
| `TestSimulateSymbol` | ブラックボックス | エントリー判定・SL決済・反転決済・OPEN継続・min_levelフィルタ |
| `TestPortfolioPnl` | ホワイトボックス | 資金の複利計算・Rマルチプル・最大ドローダウン |
| `TestSummarize` | ホワイトボックス | 勝率・プロフィットファクター・レベル別内訳の集計 |
| `TestPeriodAndFetch` | モック | `yfinance` 呼び出し・取得期間の既定値決定 |
| `TestRunGrid` | 統合 | グリッドサーチの結果ソート・件数フィルタ・config復元 |
| `TestOutputs` | 副作用 | CSV / 資産推移チャートの出力確認 |
| `TestParseArgs` / `TestMainFlow` | CLI | 引数パース・`main()` の主要分岐（通常・tune・取得失敗） |

#### 3.2 テストカバレッジ

`pytest-cov` による動的解析で `main.py` の C0（命令網羅）100% を維持しています。

* **現状**: `main.py` 100% 達成 / `backtest.py` 99% 達成（`if __name__ == "__main__":` の呼び出し行のみ未到達）

```bash
pytest tests/ --cov=. --cov-report=term-missing
```

---

**FX-Compass Pro: Engineering-Driven Trade Analysis.**
