"""Zero-lookahead 1m + 5m + PIT-Daily LightGBM confidence scorer for BOF_Pure.

Trains on unfiltered BOF_Pure trades from 2022-2025 using:
  - Trade/VRZ geometry & 5m diagnostic metrics
  - 1-minute sub-bar features strictly before entry_time (minute_idx < entry_minute_idx)
  - Point-in-time TD-1 daily context (daily_context_pit.parquet)

Evaluates strictly out-of-sample on 2026 (2026-01-01..2026-11-13) and outputs
a scored CSV + interactive Period Lens HTML ledger.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import duckdb
import lightgbm as lgb
import numpy as np
import pandas as pd

from build_bof_pure_lens_html import build_lens


PARQUET_ROOT = Path(r"c:\Guna\Antigravity\AlgoTrading-OpenAlgo\data\research_fresh_cache")


def _extract_features_for_year(
    trades_df: pd.DataFrame,
    year: int,
    con: duckdb.DuckDBPyConnection,
) -> pd.DataFrame:
    """Enrich trades for one year with strictly causal 1m and PIT daily features."""
    sub = trades_df[trades_df["year"] == year].copy()
    if sub.empty:
        return sub

    m1_path = PARQUET_ROOT / f"m1_bars_{year}.parquet"
    pit_path = PARQUET_ROOT / "daily_context_pit.parquet"

    con.register("trades_tbl", sub[[
        "trade_id", "symbol", "trade_dt", "entry_minute_idx", "bo_minute_idx", "fail_minute_idx", "acted_vrz_line", "direction_long"
    ]])

    sql = f"""
    WITH m1 AS (
        SELECT
            t.trade_id,
            t.entry_minute_idx,
            t.bo_minute_idx,
            t.fail_minute_idx,
            t.acted_vrz_line,
            t.direction_long,
            m.minute_idx,
            m.open,
            m.high,
            m.low,
            m.close,
            m.volume
        FROM trades_tbl t
        JOIN read_parquet('{m1_path.as_posix()}') m
          ON m.symbol = t.symbol
         AND m.dt = t.trade_dt
         AND m.minute_idx < t.entry_minute_idx
    ),
    m1_agg AS (
        SELECT
            trade_id,
            COUNT(*) AS m1_day_bars,
            MAX(high) AS day_high,
            MIN(low) AS day_low,
            SUM(volume) AS day_vol,
            AVG(close) AS day_avg_px,
            SUM(CASE WHEN (direction_long = 0 AND close > acted_vrz_line)
                       OR (direction_long = 1 AND close < acted_vrz_line) THEN 1 ELSE 0 END) AS m1_day_outside_bars,
            MAX(CASE WHEN direction_long = 0 THEN GREATEST(0.0, high - acted_vrz_line)
                     ELSE GREATEST(0.0, acted_vrz_line - low) END) AS m1_day_max_opp_pts,
            -- Last 15 mins before entry
            SUM(CASE WHEN minute_idx >= entry_minute_idx - 15 THEN ABS(close - open) ELSE 0.0 END) AS m1_15_path,
            MAX(CASE WHEN minute_idx >= entry_minute_idx - 15 THEN high ELSE NULL END) AS m1_15_hi,
            MIN(CASE WHEN minute_idx >= entry_minute_idx - 15 THEN low ELSE NULL END) AS m1_15_lo,
            SUM(CASE WHEN minute_idx >= entry_minute_idx - 15 THEN volume ELSE 0 END) AS m1_15_vol,
            ARG_MIN(open, minute_idx) FILTER (WHERE minute_idx >= entry_minute_idx - 15) AS m1_15_first_open,
            ARG_MAX(close, minute_idx) AS m1_last_close,
            SUM(CASE WHEN minute_idx >= entry_minute_idx - 15
                      AND ((open <= acted_vrz_line AND close > acted_vrz_line)
                        OR (open >= acted_vrz_line AND close < acted_vrz_line)) THEN 1 ELSE 0 END) AS m1_15_crosses,
            -- Last 5 mins before entry
            COUNT(*) FILTER (WHERE minute_idx >= entry_minute_idx - 5) AS m1_5_cnt,
            SUM(CASE WHEN minute_idx >= entry_minute_idx - 5 THEN ABS(close - open) ELSE 0.0 END) AS m1_5_path,
            MAX(CASE WHEN minute_idx >= entry_minute_idx - 5 THEN high ELSE NULL END) AS m1_5_hi,
            MIN(CASE WHEN minute_idx >= entry_minute_idx - 5 THEN low ELSE NULL END) AS m1_5_lo,
            SUM(CASE WHEN minute_idx >= entry_minute_idx - 5 THEN volume ELSE 0 END) AS m1_5_vol,
            ARG_MIN(open, minute_idx) FILTER (WHERE minute_idx >= entry_minute_idx - 5) AS m1_5_first_open,
            SUM(CASE WHEN minute_idx >= entry_minute_idx - 5 AND close > open THEN 1 ELSE 0 END) AS m1_5_green_bars,
            SUM(volume * (high + low + close) / 3.0) AS day_vwap_num,
            SUM(volume * close) AS day_turnover,
            -- BO 5m bar OHLCV
            ARG_MIN(open, minute_idx) FILTER (WHERE minute_idx >= bo_minute_idx AND minute_idx < bo_minute_idx + 5) AS bo_o,
            MAX(high) FILTER (WHERE minute_idx >= bo_minute_idx AND minute_idx < bo_minute_idx + 5) AS bo_h,
            MIN(low) FILTER (WHERE minute_idx >= bo_minute_idx AND minute_idx < bo_minute_idx + 5) AS bo_l,
            ARG_MAX(close, minute_idx) FILTER (WHERE minute_idx >= bo_minute_idx AND minute_idx < bo_minute_idx + 5) AS bo_c,
            SUM(volume) FILTER (WHERE minute_idx >= bo_minute_idx AND minute_idx < bo_minute_idx + 5) AS bo_vol,
            -- FAIL 5m bar OHLCV
            ARG_MIN(open, minute_idx) FILTER (WHERE minute_idx >= fail_minute_idx AND minute_idx < fail_minute_idx + 5) AS fail_o,
            MAX(high) FILTER (WHERE minute_idx >= fail_minute_idx AND minute_idx < fail_minute_idx + 5) AS fail_h,
            MIN(low) FILTER (WHERE minute_idx >= fail_minute_idx AND minute_idx < fail_minute_idx + 5) AS fail_l,
            ARG_MAX(close, minute_idx) FILTER (WHERE minute_idx >= fail_minute_idx AND minute_idx < fail_minute_idx + 5) AS fail_c,
            SUM(volume) FILTER (WHERE minute_idx >= fail_minute_idx AND minute_idx < fail_minute_idx + 5) AS fail_vol
        FROM m1
        GROUP BY trade_id
    ),
    pit AS (
        SELECT
            t.trade_id,
            p.prev_close,
            p.prev_to20,
            p.prev_atr14,
            p.prev_sma20,
            p.prev_sma50,
            p.prev_sma200,
            p.prev_rsi2,
            p.prev_rsi14,
            p.is_nr7,
            p.is_corp_jump
        FROM trades_tbl t
        LEFT JOIN read_parquet('{pit_path.as_posix()}') p
          ON p.symbol = t.symbol
         AND p.dt = t.trade_dt
    )
    SELECT
        m.*,
        p.prev_close,
        p.prev_to20,
        p.prev_atr14,
        p.prev_sma20,
        p.prev_sma50,
        p.prev_sma200,
        p.prev_rsi2,
        p.prev_rsi14,
        CAST(COALESCE(p.is_nr7, FALSE) AS INT) AS is_nr7_int,
        CAST(COALESCE(p.is_corp_jump, FALSE) AS INT) AS is_corp_jump_int
    FROM trades_tbl t
    LEFT JOIN m1_agg m ON m.trade_id = t.trade_id
    LEFT JOIN pit p ON p.trade_id = t.trade_id
    """
    feat = con.execute(sql).df()
    con.unregister("trades_tbl")
    merged = sub.merge(feat, on="trade_id", how="left")
    return merged


def _build_model_matrix(df: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """Build strictly causal numeric feature matrix."""
    ep = df["entry_price"].astype(float)
    line = df["acted_vrz_line"].astype(float)

    # Zero-lookahead guard: third_confirm_ok / third_no_vrz_touch are only known
    # BEFORE entry when wait_bars >= 2 (entered after t+2 closed).
    w = df["wait_bars"].astype(int)
    c3 = np.where(w >= 2, (df["third_confirm_ok"].astype(str).str.lower() == "true").astype(int), -1)
    nt3 = np.where(w >= 2, (df["third_no_vrz_touch"].astype(str).str.lower() == "true").astype(int), -1)

    day_rng = (df["day_high"] - df["day_low"]).fillna(0.0)
    m1_15_rng = (df["m1_15_hi"] - df["m1_15_lo"]).fillna(0.0)
    m1_5_rng = (df["m1_5_hi"] - df["m1_5_lo"]).fillna(0.0)
    m1_15_net = (df["m1_last_close"] - df["m1_15_first_open"]).fillna(0.0)
    m1_5_net = (df["m1_last_close"] - df["m1_5_first_open"]).fillna(0.0)
    prev_c = df["prev_close"].replace(0, np.nan)
    prev_to20 = df["prev_to20"].replace(0, np.nan)
    time_frac = (df["entry_minute_idx"].clip(lower=1) / 375.0)

    X = pd.DataFrame({
        "direction_long": df["direction_long"].astype(float),
        "entry_minute_idx": df["entry_minute_idx"].astype(float),
        "risk_pct": (df["risk_per_share"] / ep) * 100.0,
        "target_dist_pct": (np.abs(df["target_price"] - ep) / ep) * 100.0,
        "reward_risk_ratio": np.abs(df["target_price"] - ep) / df["risk_per_share"].replace(0, np.nan),
        "vrz_width_pct": df["vrz_width_pct"].astype(float),
        "bem_pct": df["bem_pct"].astype(float) * 100.0,
        "bem_vrz_ratio": df["bem_vrz_ratio"].astype(float),
        "bo_body_ratio": df["breakout_body_ratio"].astype(float),
        "bo_wick_ratio": df["breakout_wick_ratio"].astype(float),
        "fail_body_ratio": df["failure_body_ratio"].astype(float),
        "fail_wick_ratio": df["failure_wick_ratio"].astype(float),
        "open_gap_pct": df["open_gap_pct"].astype(float),
        "open_gap_signed": np.where(df["open_gap_dir"] == "Gap Up", df["open_gap_pct"].astype(float),
                           np.where(df["open_gap_dir"] == "Gap Down", -df["open_gap_pct"].astype(float), 0.0)),
        "open_bar_range_pct": df["open_bar_range_pct"].astype(float),
        "open_bar_move_pct": df["open_bar_move_pct"].astype(float),
        "bars_inside_before_bo": df["bars_inside_before_bo"].astype(float),
        "fail_beyond_bo": (df["fail_beyond_bo"].astype(str).str.lower() == "true").astype(float),
        "third_confirm_causal": c3.astype(float),
        "third_no_touch_causal": nt3.astype(float),
        "wait_bars": w.astype(float),
        "pre_entry_progress_pct": df["pre_entry_progress_pct"].astype(float),
        "prior_bars_outside": df["prior_bars_outside"].astype(float),
        "line_crosses_today": df["line_crosses_today"].astype(float),
        "prior_excursion_tgt_pct": df["prior_excursion_tgt_pct"].astype(float),
        # 1m causal features
        "m1_day_range_pct": (day_rng / ep) * 100.0,
        "m1_day_pos_in_range": np.where(day_rng > 0, (ep - df["day_low"]) / day_rng, 0.5),
        "m1_day_outside_bars": df["m1_day_outside_bars"].astype(float),
        "m1_day_max_opp_pct": (df["m1_day_max_opp_pts"] / line) * 100.0,
        "m1_15_range_pct": (m1_15_rng / ep) * 100.0,
        "m1_15_er": np.where(df["m1_15_path"] > 0, np.abs(m1_15_net) / df["m1_15_path"], 0.0),
        "m1_15_signed_move_pct": (m1_15_net / ep) * 100.0,
        "m1_15_crosses": df["m1_15_crosses"].astype(float),
        "m1_5_range_pct": (m1_5_rng / ep) * 100.0,
        "m1_5_er": np.where(df["m1_5_path"] > 0, np.abs(m1_5_net) / df["m1_5_path"], 0.0),
        "m1_5_signed_move_pct": (m1_5_net / ep) * 100.0,
        "m1_5_green_frac": (df["m1_5_green_bars"] / df["m1_5_cnt"].replace(0, np.nan)).astype(float),
        "m1_5_vol_share": np.where(df["m1_15_vol"] > 0, df["m1_5_vol"] / df["m1_15_vol"], 0.0),
        "m1_rvol_so_far": (df["day_turnover"] / (prev_to20 * time_frac)).astype(float),
        "m1_vwap_dist_pct": ((ep - (df["day_vwap_num"] / df["day_vol"].replace(0, np.nan))) / ep) * 100.0 * (2 * df["direction_long"] - 1),
        "is_with_trend": ((df["trend_state"] == "UPTREND") & (df["direction_long"] == 1) | (df["trend_state"] == "DOWNTREND") & (df["direction_long"] == 0)).astype(float),
        "mins_to_eod": (355.0 - df["entry_minute_idx"]).astype(float),
        "target_beyond_opp_vrz": (np.abs(df["target_price"] - ep) / ep * 100.0) / df["vrz_width_pct"].replace(0, np.nan),
        # PIT daily context (TD-1)
        "prev_to20_log": np.log1p(df["prev_to20"].clip(lower=0)).astype(float),
        "prev_atr14_pct": (df["prev_atr14"] / prev_c) * 100.0,
        "dist_sma20_pct": ((ep - df["prev_sma20"]) / df["prev_sma20"].replace(0, np.nan)) * 100.0,
        "dist_sma50_pct": ((ep - df["prev_sma50"]) / df["prev_sma50"].replace(0, np.nan)) * 100.0,
        "dist_sma200_pct": ((ep - df["prev_sma200"]) / df["prev_sma200"].replace(0, np.nan)) * 100.0,
        "prev_rsi2": df["prev_rsi2"].astype(float),
        "prev_rsi14": df["prev_rsi14"].astype(float),
        "is_nr7": df["is_nr7_int"].astype(float),
        "is_corp_jump": df["is_corp_jump_int"].astype(float),
        # Normalized BO & FAIL 5m OHLCV relative to acted_vrz_line
        "bo_o_rel": ((df["bo_o"] - line) / line) * 100.0,
        "bo_h_rel": ((df["bo_h"] - line) / line) * 100.0,
        "bo_l_rel": ((df["bo_l"] - line) / line) * 100.0,
        "bo_c_rel": ((df["bo_c"] - line) / line) * 100.0,
        "fail_o_rel": ((df["fail_o"] - line) / line) * 100.0,
        "fail_h_rel": ((df["fail_h"] - line) / line) * 100.0,
        "fail_l_rel": ((df["fail_l"] - line) / line) * 100.0,
        "fail_c_rel": ((df["fail_c"] - line) / line) * 100.0,
        "bo_vol_rvol": ((df["bo_vol"] * ep) / (prev_to20 / 75.0)).astype(float),
        "fail_vol_rvol": ((df["fail_vol"] * ep) / (prev_to20 / 75.0)).astype(float),
        "fail_to_bo_vol_ratio": (df["fail_vol"] / df["bo_vol"].replace(0, np.nan)).astype(float),
    })
    return X, list(X.columns)


def main() -> None:
    p = argparse.ArgumentParser(description="Train 1m+5m+PIT LightGBM scorer on 2022-2025 & test OOS on 2026.")
    p.add_argument("--csv-2022-2024", required=True)
    p.add_argument("--csv-2025-2026", required=True)
    p.add_argument("--out-scored-csv", required=True)
    p.add_argument("--out-lens-html", default="")
    p.add_argument("--shard-dir", default="")
    args = p.parse_args()

    print("Loading unfiltered BOF_Pure CSVs...", flush=True)
    df_a = pd.read_csv(args.csv_2022_2024)
    df_b = pd.read_csv(args.csv_2025_2026)
    df = pd.concat([df_a, df_b], ignore_index=True)
    df["trade_id"] = np.arange(len(df))
    et = pd.to_datetime(df["entry_time"])
    bt = pd.to_datetime(df["breakout_bar_time"])
    ft = pd.to_datetime(df["failure_bar_time"])
    df["year"] = et.dt.year
    df["trade_dt"] = et.dt.date
    df["entry_minute_idx"] = (et.dt.hour - 9) * 60 + (et.dt.minute - 15)
    df["bo_minute_idx"] = (bt.dt.hour - 9) * 60 + (bt.dt.minute - 15)
    df["fail_minute_idx"] = (ft.dt.hour - 9) * 60 + (ft.dt.minute - 15)
    df["direction_long"] = (df["direction"] == "LONG").astype(int)
    df["acted_vrz_line"] = np.where(df["direction_long"] == 1, df["vrz_low"], df["vrz_high"])

    con = duckdb.connect()
    enriched_parts = []
    for y in sorted(df["year"].unique()):
        print(f"Extracting 1m + PIT daily features for {y}...", flush=True)
        enriched_parts.append(_extract_features_for_year(df, int(y), con))
    full_df = pd.concat(enriched_parts, ignore_index=True).sort_values("trade_id").reset_index(drop=True)

    X, feat_cols = _build_model_matrix(full_df)
    move_pct = np.abs(full_df["exit_price"] - full_df["entry_price"]) / full_df["entry_price"].replace(0, np.nan)
    y_win = ((full_df["pnl"] > 0) & (move_pct >= 0.005)).astype(int)

    train_mask = full_df["year"].isin([2022, 2023, 2024, 2025])
    test_mask = full_df["year"] == 2026

    X_tr, y_tr = X[train_mask], y_win[train_mask]
    X_te, y_te = X[test_mask], y_win[test_mask]
    print(f"Training LightGBM on 2022-2025: {len(X_tr):,} trades (WR={y_tr.mean()*100:.2f}%) | OOS Test 2026: {len(X_te):,} trades (WR={y_te.mean()*100:.2f}%)", flush=True)

    # Validation split inside 2025 H2 for early stopping only (2026 untouched)
    val_mask = train_mask & (full_df["year"] == 2025)
    fit_mask = train_mask & (full_df["year"] < 2025)
    model = lgb.LGBMClassifier(
        n_estimators=800,
        learning_rate=0.03,
        max_depth=5,
        num_leaves=23,
        subsample_for_bin=50000,
        colsample_bytree=0.7,
        subsample=0.8,
        subsample_freq=1,
        reg_alpha=2.0,
        reg_lambda=20.0,
        min_child_samples=250,
        random_state=42,
        n_jobs=6,
    )
    model.fit(
        X[fit_mask], y_win[fit_mask],
        eval_set=[(X[val_mask], y_win[val_mask])],
        callbacks=[lgb.early_stopping(50, verbose=False)],
    )
    best_iter = model.best_iteration_ or 300
    # Refit on full 2022-2025 using best_iter
    final_model = lgb.LGBMClassifier(
        n_estimators=best_iter,
        learning_rate=0.03,
        max_depth=5,
        num_leaves=23,
        subsample_for_bin=50000,
        colsample_bytree=0.7,
        subsample=0.8,
        subsample_freq=1,
        reg_alpha=2.0,
        reg_lambda=20.0,
        min_child_samples=250,
        random_state=42,
        n_jobs=6,
    )
    final_model.fit(X_tr, y_tr)

    test_df = full_df[test_mask].copy()
    test_df["ml_score"] = np.round(final_model.predict_proba(X_te)[:, 1] * 100.0, 2)

    print("\n=== TOP 15 FEATURES ===", flush=True)
    imps = sorted(zip(feat_cols, final_model.feature_importances_), key=lambda x: -x[1])
    for name, imp in imps[:15]:
        print(f"  {name:28s}: {imp}", flush=True)

    print("\n=== STRICT OUT-OF-SAMPLE 2026 RESULTS BY ML CONFIDENCE CUTOFF ===", flush=True)
    for thr in [0, 20, 25, 30, 35, 40, 45, 50]:
        sub = test_df[test_df["ml_score"] >= thr]
        n = len(sub)
        if n == 0:
            continue
        w = int((sub["pnl"] > 0).sum())
        gp = float(sub.loc[sub["pnl"] > 0, "pnl"].sum())
        gl = float(abs(sub.loc[sub["pnl"] < 0, "pnl"].sum()))
        pnl = float(sub["pnl"].sum())
        avgr = float(sub["r_multiple"].mean())
        pf = gp / gl if gl > 0 else 0.0
        print(f"  Score >= {thr:2d}% | N={n:5d} ({w:4d}:{n-w:5d}) | WR={w/n*100:5.2f}% | AvgR={avgr:+7.4f}R | Gross={pnl:+10.0f} | PF={pf:.3f}", flush=True)

    out_csv = Path(args.out_scored_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    test_df.drop(columns=["trade_id", "year", "trade_dt", "entry_minute_idx", "direction_long", "acted_vrz_line"], errors="ignore").to_csv(out_csv, index=False)
    print(f"\nSaved scored 2026 CSV: {out_csv}", flush=True)


if __name__ == "__main__":
    main()
