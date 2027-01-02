"""Explicit configuration for the BOF real-time paper/live trading engine."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class LiveEngineConfig:
    """All strategy, filter, risk, execution, and Kite API settings (no hardcoded rules)."""

    # Execution Mode
    mode: str = "paper"              # "paper" | "live"
    feed_source: str = "sim"         # "sim" | "kite"
    confirm_live: bool = False       # Must be True to transmit real Kite orders

    # Capital & Sizing
    capital: float = 100000.0
    leverage: float = 4.5
    use_kite_dynamic_leverage: bool = False  # True = query Kite POST /margins/orders per stock (falls back to leverage)
    sizing_mode: str = "full"        # "full" (capital*leverage) | "risk1" (1% risk cap)
    risk_pct: float = 0.01
    max_concurrent: int = 1          # 0 = unlimited
    compound_yearly: bool = False    # True = compound equity within each calendar year, reset Jan 1

    # Strategy & Trend Rules
    bof_rule: str = "custom_retest"  # "custom_retest" (baseline) | "pdf_strict" (ssrn-5851462)
    variant: str = "a2"              # "all" | "a2" | "a5" | "a6" | "pdf_regime"
    side: str = "ALL"                # "ALL" | "LONG" | "SHORT"
    require_2h: bool = False         # False = 30m-only VRZ
    entry_offset_pct: float = 0.001  # 0.1% beyond VRZ (custom_retest)
    entry_vrz_min_pct: float = 0.0   # >0 requires fill >= X% inside VRZ (e.g. 0.001 = 0.1%)
    entry_vrz_max_pct: float = 0.0   # >0 requires fill <= Y% inside VRZ (e.g. 0.002 = 0.2%)
    fill_mode: str = "touch"         # "touch" (low <= entry <= high) | "cross" (breakout direction)
    sl_anchor: str = "bo"            # "bo" (breakout candle) | "vrz"
    sl_pct: float = 1.25             # % beyond SL anchor
    target_mode: str = "fixed_or_r"  # "fixed_or_r" | "swing_prev"
    target_swing_min_pct: float = 0.7
    target_swing_max_pct: float = 4.0
    fixed_target_pct: float = 2.0    # 0.0 = use reward_r (e.g. 3R)
    reward_r: float = 3.0
    fail_window_mins: int = 5
    confirm_window_mins: int = 10
    pdf_sl_mode: str = "extreme"     # "extreme" (PDF extreme candle) | "anchor_pct"
    pdf_max_bem_pct: float = 0.0     # >0 caps |C_t - VRZ| / VRZ
    pdf_max_bof_per_level: int = 1   # Max BOFs per VRZ level per side (0 = unlimited)
    pdf_check_entry_bar_exit: bool = True  # Conservative SL-first check on entry 1m bar

    # Session & Time Filters (IST)
    start_time: str = "09:15"
    cutoff_time: str = "15:10"
    eod_time: str = "15:10"
    max_wait_mins: int = 0           # >0 expires pending band watch if not filled within N mins of fail close
    max_trades_per_symbol_per_day: int = 0  # >0 caps taken trades per symbol per day (e.g. 1)

    # Swing & Momentum Filters (matching ledger top panel)
    num_swings: int = 6
    ignore_swings_lt_pct: float = 0.3
    min_trend_control: float = 1.2
    min_breakout_speed: float = 0.0
    max_breakout_speed: float = 0.7
    min_ext_ratio: float = 2.2
    max_pullback_pct: float = 0.6
    min_risk_pct: float = 0.0
    lookback_bars: int = 300
    warmup_days: int = 250
    warmup_30m_days: int = 90        # Trading days of 30m bars for VRZ warmup in live paper mode
    warmup_5m_days: int = 7          # Recent trading days of 5m bars for swings & speed (lookback=300)

    # Data & Kite Connect Paths / Credentials
    m1_dir: str = r"c:\Guna\Antigravity\AlgoTrading-OpenAlgo\data\research_fresh_cache"
    kite_instruments_csv: str = r"c:\Guna\Antigravity\AlgoTrading-OpenAlgo\data\kite_instruments_cache.csv"
    kite_api_key: str = ""
    kite_access_token: str = ""
    poll_interval_sec: float = 2.0

    # OpenAlgo Bridge, Live FnO Universe, Rate-Limit, & EOD Notifications
    openalgo_dir: str = r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\openalgo"
    openalgo_env_path: str = r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\openalgo\.env"
    openalgo_db_path: str = r"C:\Guna\Antigravity\AlgoTrading-OpenAlgo\openalgo\db\openalgo.db"
    kite_username: str = "Gunaseelan"
    kite_auto_login: bool = True
    universe_source: str = "fno"     # "fno" | "fno_n100" | "ledger" | "custom"
    fno_instruments_url: str = "https://api.kite.trade/instruments/NFO"
    nse_instruments_url: str = "https://api.kite.trade/instruments/NSE"
    nifty100_csv_url: str = "https://archives.nseindia.com/content/indices/ind_nifty100list.csv"
    live_state_dir: str = "output/live_paper"
    ws_enabled: bool = True
    ws_mode: str = "quote"
    tick_band_execution: bool = True
    allow_backfill_trades: bool = False  # False = mid-day backfill only rebuilds 5m/30m/VRZ state (never places past orders)
    hist_rate_limit_sec: float = 0.36
    quote_fallback_sec: float = 30.0
    send_live_startup_email: bool = True
    send_eod_email: bool = True
    auto_shutdown_after_eod: bool = False
    s3_enabled: bool = True
    s3_sync_cache: bool = True
    s3_bucket: str = "openalgo-ledger-955259371091"
    s3_strategy_prefix: str = "bof_30m_vrz"
    email_recipients: tuple[str, ...] | list[str] = ("guna7thirumal@gmail.com", "srikarthikeyan92@gmail.com")

    @classmethod
    def from_json(cls, path: str | Path) -> "LiveEngineConfig":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        valid = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        return cls(**valid)

    def to_dict(self) -> dict:
        return asdict(self)
