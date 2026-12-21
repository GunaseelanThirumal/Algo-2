# SQL Analysis Templates (`output/bof_trend_pure.db`)

Ready-to-use SQL templates for [analyze_trades.ipynb](file:///C:/Guna/Antigravity/Algo-2/bof_trend_pure/analyze_trades.ipynb). Wrap any query in `q(""" ... """)` and edit the `WHERE` filters (e.g., `a2 = 1`, `a5 = 1`, `a6 = 1`, `year >= 2022`, `side = 'LONG'`).

---

## 1. Overall Summary (All vs 2-Bar / 5-Bar / 6-Bar Aligned)
```sql
SELECT
  'ALL' AS variant,
  COUNT(*) AS filled,
  SUM(CASE WHEN outcome = 'TP' THEN 1 ELSE 0 END) AS tp,
  ROUND(AVG(CASE WHEN r > 0 THEN 100.0 ELSE 0.0 END), 1) AS win_pct,
  ROUND(SUM(r), 2) AS total_r,
  ROUND(SUM(net), 2) AS net_rs
FROM trades WHERE outcome != 'UNFILLED'
UNION ALL
SELECT 'TREND_2 (a2=1)', COUNT(*), SUM(CASE WHEN outcome='TP' THEN 1 ELSE 0 END),
  ROUND(AVG(CASE WHEN r>0 THEN 100.0 ELSE 0.0 END), 1), ROUND(SUM(r), 2), ROUND(SUM(net), 2)
FROM trades WHERE outcome != 'UNFILLED' AND a2 = 1
UNION ALL
SELECT 'TREND_5 (a5=1)', COUNT(*), SUM(CASE WHEN outcome='TP' THEN 1 ELSE 0 END),
  ROUND(AVG(CASE WHEN r>0 THEN 100.0 ELSE 0.0 END), 1), ROUND(SUM(r), 2), ROUND(SUM(net), 2)
FROM trades WHERE outcome != 'UNFILLED' AND a5 = 1
UNION ALL
SELECT 'TREND_6 (a6=1)', COUNT(*), SUM(CASE WHEN outcome='TP' THEN 1 ELSE 0 END),
  ROUND(AVG(CASE WHEN r>0 THEN 100.0 ELSE 0.0 END), 1), ROUND(SUM(r), 2), ROUND(SUM(net), 2)
FROM trades WHERE outcome != 'UNFILLED' AND a6 = 1;
```

---

## 2. Year-by-Year Breakdown
```sql
SELECT
  year,
  COUNT(*) AS filled,
  SUM(CASE WHEN outcome = 'TP' THEN 1 ELSE 0 END) AS tp,
  ROUND(AVG(CASE WHEN r > 0 THEN 100.0 ELSE 0.0 END), 1) AS win_pct,
  ROUND(SUM(r), 2) AS total_r,
  ROUND(SUM(gross), 2) AS gross_rs,
  ROUND(SUM(fric), 2) AS fric_rs,
  ROUND(SUM(net), 2) AS net_rs
FROM trades
WHERE outcome != 'UNFILLED' AND a2 = 1   -- remove `AND a2 = 1` for All Signals
GROUP BY year
ORDER BY year;
```

---

## 3. Trades That Went Positive Before Hitting `SL` / `EOD`
```sql
SELECT
  COUNT(*) AS non_tp_filled,
  SUM(CASE WHEN mfe_r >= 0.5 THEN 1 ELSE 0 END) AS reached_0_5r,
  SUM(CASE WHEN mfe_r >= 1.0 THEN 1 ELSE 0 END) AS reached_1_0r,
  SUM(CASE WHEN mfe_r >= 1.5 THEN 1 ELSE 0 END) AS reached_1_5r,
  SUM(CASE WHEN mfe_r >= 2.0 THEN 1 ELSE 0 END) AS reached_2_0r,
  SUM(CASE WHEN mfe_r >= 2.5 THEN 1 ELSE 0 END) AS reached_2_5r
FROM trades
WHERE outcome IN ('SL', 'EOD') AND a2 = 1;
```

---

## 4. Breakout Candle Height (`risk_pct`) vs Target Hits
```sql
SELECT
  CASE
    WHEN risk_pct < 0.3 THEN '1) < 0.3% (Tgt < 0.9%)'
    WHEN risk_pct < 0.6 THEN '2) 0.3-0.6% (Tgt 0.9-1.8%)'
    WHEN risk_pct < 1.0 THEN '3) 0.6-1.0% (Tgt 1.8-3.0%)'
    ELSE '4) >= 1.0% (Tgt >= 3.0%)'
  END AS risk_bucket,
  COUNT(*) AS filled,
  SUM(CASE WHEN outcome = 'TP' THEN 1 ELSE 0 END) AS tp_3r,
  ROUND(AVG(CASE WHEN outcome = 'TP' THEN 100.0 ELSE 0.0 END), 1) AS tp_rate_pct,
  SUM(CASE WHEN outcome != 'TP' AND mfe_r >= 1.0 THEN 1 ELSE 0 END) AS missed_at_1r,
  ROUND(SUM(r), 2) AS total_r,
  ROUND(SUM(net), 2) AS net_rs
FROM trades
WHERE outcome != 'UNFILLED'
GROUP BY risk_bucket
ORDER BY risk_bucket;
```

---

## 5. Fixed `3R` vs Swing Target (`prev_swing_1` / `prev_swing_2`)
```sql
SELECT
  COUNT(*) AS has_swing_tgt,
  SUM(CASE WHEN outcome = 'TP' THEN 1 ELSE 0 END) AS hit_3r,
  SUM(CASE WHEN mfe_pct >= prev_swing_1_pct THEN 1 ELSE 0 END) AS hit_sw1_before_exit,
  SUM(CASE WHEN mfe_pct >= COALESCE(prev_swing_2_pct, prev_swing_1_pct) THEN 1 ELSE 0 END) AS hit_sw2_or_sw1_before_exit,
  ROUND(AVG(prev_swing_1_pct), 2) AS avg_sw1_pct,
  ROUND(AVG(COALESCE(prev_swing_2_pct, prev_swing_1_pct)), 2) AS avg_sw2_or_sw1_pct,
  ROUND(AVG(tgt_pct), 2) AS avg_3r_tgt_pct
FROM trades
WHERE outcome != 'UNFILLED'
  AND prev_swing_1_pct IS NOT NULL
  AND a2 = 1;
```

---

## 6. Stopped Out Early, Then Ran Later Same Day (`day_max_r >= 3.0`)
```sql
SELECT symbol, date, side, entry, sl, tgt, mfe_r, day_max_r, outcome, net
FROM trades
WHERE outcome = 'SL' AND day_max_r >= 3.0 AND a2 = 1
ORDER BY day_max_r DESC
LIMIT 30;
```

---

## 7. Long vs Short Performance
```sql
SELECT
  side,
  COUNT(*) AS filled,
  SUM(CASE WHEN outcome = 'TP' THEN 1 ELSE 0 END) AS tp,
  ROUND(AVG(CASE WHEN r > 0 THEN 100.0 ELSE 0.0 END), 1) AS win_pct,
  ROUND(SUM(r), 2) AS total_r,
  ROUND(SUM(net), 2) AS net_rs
FROM trades
WHERE outcome != 'UNFILLED' AND a2 = 1
GROUP BY side;
```

---

## 8. Time-of-Day Breakdown (Breakout Hour)
```sql
SELECT
  substr(bo_ts, 12, 2) AS bo_hour,
  COUNT(*) AS filled,
  SUM(CASE WHEN outcome = 'TP' THEN 1 ELSE 0 END) AS tp,
  ROUND(AVG(CASE WHEN r > 0 THEN 100.0 ELSE 0.0 END), 1) AS win_pct,
  ROUND(SUM(r), 2) AS total_r,
  ROUND(SUM(net), 2) AS net_rs
FROM trades
WHERE outcome != 'UNFILLED' AND a2 = 1
GROUP BY bo_hour
ORDER BY bo_hour;
```

---

## 9. Top & Bottom Performing Stocks
```sql
SELECT
  symbol,
  COUNT(*) AS filled,
  SUM(CASE WHEN outcome = 'TP' THEN 1 ELSE 0 END) AS tp,
  ROUND(SUM(r), 2) AS total_r,
  ROUND(SUM(net), 2) AS net_rs
FROM trades
WHERE outcome != 'UNFILLED' AND a2 = 1
GROUP BY symbol
HAVING filled >= 5
ORDER BY net_rs DESC
LIMIT 20;
```
