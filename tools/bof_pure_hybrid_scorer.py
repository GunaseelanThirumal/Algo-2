"""Hybrid 1D-CNN/GRU + LightGBM scorer for BOF_Pure (2022-2025 train -> 2026 OOS).

Combines:
  1. PyTorch 1D-CNN + GRU reading the raw 5m OHLCV sequence (up to 120 bars
     strictly before entry_time, normalized to acted_vrz_line & prev_to20).
  2. LightGBM meta-learner combining the sequence embedding/score with all
     causal 1m, 5m, and TD-1 PIT daily tabular features.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import duckdb
import lightgbm as lgb
import numpy as np
import pandas as pd
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, TensorDataset

from tools.bof_pure_ml_scorer import PARQUET_ROOT, _build_model_matrix, _extract_features_for_year


MAX_SEQ_LEN = 96  # ~1.3 trading days of 5m bars strictly before entry_time


class SeqCNNGRU(nn.Module):
    """Lightweight 1D-CNN + GRU over normalized 5m OHLCV sequences."""

    def __init__(self, in_ch: int = 5, hid: int = 32) -> None:
        super().__init__()
        self.conv = nn.Sequential(
            nn.Conv1d(in_ch, hid, kernel_size=3, padding=1),
            nn.GELU(),
            nn.Conv1d(hid, hid, kernel_size=3, padding=1),
            nn.GELU(),
        )
        self.gru = nn.GRU(hid, hid, batch_first=True)
        self.head = nn.Linear(hid, 1)

    def forward(self, x: torch.Tensor, lengths: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        # x: (B, T, 5)
        h = self.conv(x.transpose(1, 2)).transpose(1, 2)
        packed = nn.utils.rnn.pack_padded_sequence(
            h, lengths.clamp(min=1).cpu(), batch_first=True, enforce_sorted=False
        )
        _, hn = self.gru(packed)
        emb = hn[-1]  # (B, hid)
        logit = self.head(emb).squeeze(-1)
        return logit, emb


def _extract_5m_sequences_for_year(
    df_year: pd.DataFrame,
    year: int,
    con: duckdb.DuckDBPyConnection,
) -> tuple[np.ndarray, np.ndarray]:
    """Extract (N, MAX_SEQ_LEN, 5) normalized 5m OHLCV sequences strictly < entry_minute_idx."""
    n = len(df_year)
    seqs = np.zeros((n, MAX_SEQ_LEN, 5), dtype=np.float32)
    lens = np.ones(n, dtype=np.int64)
    if n == 0:
        return seqs, lens

    m1_path = PARQUET_ROOT / f"m1_bars_{year}.parquet"
    tbl = df_year[["trade_id", "symbol", "trade_dt", "entry_minute_idx", "acted_vrz_line"]].copy()
    tbl["row_pos"] = np.arange(n)
    con.register("seq_trades", tbl)

    sql = f"""
    SELECT
        t.row_pos,
        CAST(FLOOR(m.minute_idx / 5) AS INT) AS bar5_idx,
        ARG_MIN(m.open, m.minute_idx) AS o,
        MAX(m.high) AS h,
        MIN(m.low) AS l,
        ARG_MAX(m.close, m.minute_idx) AS c,
        SUM(m.volume) AS v,
        MAX(t.acted_vrz_line) AS line
    FROM seq_trades t
    JOIN read_parquet('{m1_path.as_posix()}') m
      ON m.symbol = t.symbol
     AND m.dt = t.trade_dt
     AND m.minute_idx < t.entry_minute_idx
    GROUP BY t.row_pos, bar5_idx
    ORDER BY t.row_pos, bar5_idx
    """
    bars = con.execute(sql).df()
    con.unregister("seq_trades")

    if bars.empty:
        return seqs, lens

    pos_arr = bars["row_pos"].to_numpy()
    line_arr = bars["line"].to_numpy(dtype=np.float32)
    o = ((bars["o"].to_numpy(dtype=np.float32) - line_arr) / line_arr) * 100.0
    h = ((bars["h"].to_numpy(dtype=np.float32) - line_arr) / line_arr) * 100.0
    l = ((bars["l"].to_numpy(dtype=np.float32) - line_arr) / line_arr) * 100.0
    c = ((bars["c"].to_numpy(dtype=np.float32) - line_arr) / line_arr) * 100.0
    v = np.log1p(np.maximum(0.0, bars["v"].to_numpy(dtype=np.float32)))
    feats = np.stack([o, h, l, c, v], axis=1)

    # Group slices by row_pos
    splits = np.flatnonzero(np.diff(pos_arr)) + 1
    starts = np.concatenate(([0], splits))
    ends = np.concatenate((splits, [len(pos_arr)]))
    for s, e in zip(starts, ends):
        rp = int(pos_arr[s])
        sl = feats[s:e]
        if len(sl) > MAX_SEQ_LEN:
            sl = sl[-MAX_SEQ_LEN:]
        L = len(sl)
        seqs[rp, :L, :] = sl
        lens[rp] = L
    return seqs, lens


def main() -> None:
    p = argparse.ArgumentParser(description="Hybrid 1D-CNN/GRU + LightGBM BOF_Pure scorer.")
    p.add_argument("--csv-2022-2024", required=True)
    p.add_argument("--csv-2025-2026", required=True)
    p.add_argument("--out-scored-csv", required=True)
    args = p.parse_args()

    torch.manual_seed(42)
    np.random.seed(42)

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
    seq_parts = []
    len_parts = []
    for y in sorted(df["year"].unique()):
        print(f"Extracting tabular + 5m OHLCV sequences for {y}...", flush=True)
        part = _extract_features_for_year(df, int(y), con)
        s_arr, l_arr = _extract_5m_sequences_for_year(part, int(y), con)
        enriched_parts.append(part)
        seq_parts.append(s_arr)
        len_parts.append(l_arr)

    full_df = pd.concat(enriched_parts, ignore_index=True)
    all_seqs = np.concatenate(seq_parts, axis=0)
    all_lens = np.concatenate(len_parts, axis=0)

    X, feat_cols = _build_model_matrix(full_df)
    move_pct = np.abs(full_df["exit_price"] - full_df["entry_price"]) / full_df["entry_price"].replace(0, np.nan)
    y_win = ((full_df["pnl"] > 0) & (move_pct >= 0.005)).astype(int).to_numpy()

    train_mask = full_df["year"].isin([2022, 2023, 2024, 2025]).to_numpy()
    test_mask = (full_df["year"] == 2026).to_numpy()

    print(f"Training 1D-CNN+GRU on 2022-2025 ({train_mask.sum():,} sequences)...", flush=True)
    seq_model = SeqCNNGRU(in_ch=5, hid=32)
    opt = torch.optim.AdamW(seq_model.parameters(), lr=1e-3, weight_decay=1e-4)
    loss_fn = nn.BCEWithLogitsLoss()

    ds_tr = TensorDataset(
        torch.from_numpy(all_seqs[train_mask]),
        torch.from_numpy(all_lens[train_mask]),
        torch.from_numpy(y_win[train_mask].astype(np.float32)),
    )
    dl_tr = DataLoader(ds_tr, batch_size=512, shuffle=True)
    seq_model.train()
    for ep in range(3):
        tot_loss = 0.0
        for bx, bl, by in dl_tr:
            opt.zero_grad()
            logit, _ = seq_model(bx, bl)
            loss = loss_fn(logit, by)
            loss.backward()
            opt.step()
            tot_loss += float(loss.item()) * len(by)
        print(f"  CNN-GRU Epoch {ep+1}/3 loss={tot_loss/len(ds_tr):.4f}", flush=True)

    seq_model.eval()
    seq_probs = np.zeros(len(full_df), dtype=np.float32)
    with torch.no_grad():
        for i in range(0, len(full_df), 1024):
            bx = torch.from_numpy(all_seqs[i:i+1024])
            bl = torch.from_numpy(all_lens[i:i+1024])
            logit, _ = seq_model(bx, bl)
            seq_probs[i:i+1024] = torch.sigmoid(logit).numpy()

    X["seq_cnn_gru_prob"] = seq_probs
    X["seq_len_bars"] = all_lens.astype(float)

    fit_mask = train_mask & (full_df["year"] < 2025).to_numpy()
    val_mask = train_mask & (full_df["year"] == 2025).to_numpy()
    lgb_m = lgb.LGBMClassifier(
        n_estimators=800, learning_rate=0.03, max_depth=5, num_leaves=23,
        subsample_for_bin=50000, colsample_bytree=0.7, subsample=0.8, subsample_freq=1,
        reg_alpha=2.0, reg_lambda=20.0, min_child_samples=250, random_state=42, n_jobs=6,
    )
    lgb_m.fit(X[fit_mask], y_win[fit_mask], eval_set=[(X[val_mask], y_win[val_mask])],
              callbacks=[lgb.early_stopping(50, verbose=False)])
    best_iter = lgb_m.best_iteration_ or 300

    final_lgb = lgb.LGBMClassifier(
        n_estimators=best_iter, learning_rate=0.03, max_depth=5, num_leaves=23,
        subsample_for_bin=50000, colsample_bytree=0.7, subsample=0.8, subsample_freq=1,
        reg_alpha=2.0, reg_lambda=20.0, min_child_samples=250, random_state=42, n_jobs=6,
    )
    final_lgb.fit(X[train_mask], y_win[train_mask])

    test_df = full_df[test_mask].copy()
    test_df["ml_score"] = np.round(final_lgb.predict_proba(X[test_mask])[:, 1] * 100.0, 2)
    test_df["seq_score"] = np.round(seq_probs[test_mask] * 100.0, 2)

    print("\n=== STRICT OOS 2026 HYBRID (1D-CNN/GRU + LightGBM) RESULTS ===", flush=True)
    for thr in [0, 20, 25, 30, 35, 40]:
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
    test_df.drop(columns=["trade_id", "year", "trade_dt", "entry_minute_idx", "bo_minute_idx", "fail_minute_idx", "direction_long", "acted_vrz_line"], errors="ignore").to_csv(out_csv, index=False)
    print(f"Saved Hybrid scored 2026 CSV: {out_csv}", flush=True)


if __name__ == "__main__":
    main()
