"""DuckDB 本地数据仓库管理与批量 Upsert 封装."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import duckdb
import pandas as pd

SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS trade_calendar (
    trade_date DATE PRIMARY KEY,
    is_trading_day BOOLEAN NOT NULL
);

CREATE TABLE IF NOT EXISTS securities_meta (
    code VARCHAR PRIMARY KEY,
    symbol VARCHAR NOT NULL,
    name VARCHAR,
    exchange VARCHAR NOT NULL,
    ipo_date DATE,
    out_date DATE,
    latest_total_shares DOUBLE,
    delisted_total_shares DOUBLE,
    is_current_consol BOOLEAN DEFAULT FALSE,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS share_adjust_events (
    code VARCHAR NOT NULL,
    ex_date DATE NOT NULL,
    share_multiplier DOUBLE NOT NULL,
    PRIMARY KEY (code, ex_date)
);

CREATE TABLE IF NOT EXISTS daily_bars (
    trade_date DATE NOT NULL,
    code VARCHAR NOT NULL,
    close DOUBLE NOT NULL,
    preclose DOUBLE,
    volume DOUBLE NOT NULL,
    amount DOUBLE NOT NULL,
    turn DOUBLE,
    tradestatus INTEGER NOT NULL,
    is_st INTEGER NOT NULL,
    is_delist_consol INTEGER DEFAULT 0,
    circ_mv DOUBLE,
    total_mv DOUBLE,
    source VARCHAR NOT NULL,
    PRIMARY KEY (trade_date, code)
);

CREATE TABLE IF NOT EXISTS dividend_checked (
    code VARCHAR NOT NULL,
    chk_year INTEGER NOT NULL,
    PRIMARY KEY (code, chk_year)
);

CREATE TABLE IF NOT EXISTS sync_checkpoint (
    code VARCHAR PRIMARY KEY,
    synced_start DATE,
    synced_end DATE,
    dividend_synced BOOLEAN DEFAULT FALSE,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS daily_indicators (
    trade_date DATE NOT NULL,
    mv_type VARCHAR NOT NULL,
    valid_count INTEGER,
    clean_count INTEGER,
    tail_clean_count INTEGER,
    tail_shell_count INTEGER,
    mv_clean_median DOUBLE,
    mv_clean_mean DOUBLE,
    mv_shell_median DOUBLE,
    mv_orig200_mean DOUBLE,
    mv_mkt_median DOUBLE,
    rel_mv_ratio DOUBLE,
    rel_mv_pct250 DOUBLE,
    rel_mv_pct500 DOUBLE,
    amt_clean_sum DOUBLE,
    amt_mkt_sum DOUBLE,
    amt_share DOUBLE,
    amt_share_ma5 DOUBLE,
    amt_pct250 DOUBLE,
    mv_clean_share DOUBLE,
    excess_crowding DOUBLE,
    turn_clean_median DOUBLE,
    shell_st_count INTEGER,
    shell_lowprice_count INTEGER,
    shell_risk_ratio DOUBLE,
    st_spread DOUBLE,
    regime_code VARCHAR,
    regime_label VARCHAR,
    PRIMARY KEY (trade_date, mv_type)
);
"""


class Storage:
    """本地 DuckDB 存储封装."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self, read_only: bool = False) -> Iterator[duckdb.DuckDBPyConnection]:
        conn = duckdb.connect(str(self.db_path), read_only=read_only)
        try:
            if not read_only:
                conn.execute(SCHEMA_DDL)
            yield conn
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect(read_only=False):
            pass

    def upsert_calendar(self, df: pd.DataFrame) -> None:
        if df.empty:
            return
        with self.connect() as conn:
            conn.register("tmp_cal", df)
            conn.execute(
                """
                INSERT OR REPLACE INTO trade_calendar (trade_date, is_trading_day)
                SELECT CAST(trade_date AS DATE), CAST(is_trading_day AS BOOLEAN)
                FROM tmp_cal
                """
            )
            conn.unregister("tmp_cal")

    def upsert_securities_meta(self, df: pd.DataFrame) -> None:
        """增量更新证券元数据，保留已有的股本信息（除非新传入非空值）."""
        if df.empty:
            return
        cols = [
            "code",
            "symbol",
            "name",
            "exchange",
            "ipo_date",
            "out_date",
            "latest_total_shares",
            "delisted_total_shares",
            "is_current_consol",
        ]
        work = df.copy()
        for c in cols:
            if c not in work.columns:
                work[c] = False if c == "is_current_consol" else None
        work = work[cols]

        with self.connect() as conn:
            conn.register("tmp_meta", work)
            conn.execute(
                """
                INSERT INTO securities_meta (
                    code, symbol, name, exchange, ipo_date, out_date,
                    latest_total_shares, delisted_total_shares, is_current_consol, updated_at
                )
                SELECT
                    code,
                    symbol,
                    name,
                    exchange,
                    TRY_CAST(ipo_date AS DATE),
                    TRY_CAST(out_date AS DATE),
                    CAST(latest_total_shares AS DOUBLE),
                    CAST(delisted_total_shares AS DOUBLE),
                    COALESCE(CAST(is_current_consol AS BOOLEAN), FALSE),
                    now()
                FROM tmp_meta
                ON CONFLICT (code) DO UPDATE SET
                    symbol = EXCLUDED.symbol,
                    name = COALESCE(EXCLUDED.name, securities_meta.name),
                    exchange = EXCLUDED.exchange,
                    ipo_date = COALESCE(EXCLUDED.ipo_date, securities_meta.ipo_date),
                    out_date = COALESCE(EXCLUDED.out_date, securities_meta.out_date),
                    latest_total_shares = COALESCE(EXCLUDED.latest_total_shares, securities_meta.latest_total_shares),
                    delisted_total_shares = COALESCE(EXCLUDED.delisted_total_shares, securities_meta.delisted_total_shares),
                    is_current_consol = COALESCE(EXCLUDED.is_current_consol, securities_meta.is_current_consol),
                    updated_at = now()
                """
            )
            conn.unregister("tmp_meta")

    def upsert_share_events(self, df: pd.DataFrame) -> None:
        if df.empty:
            return
        with self.connect() as conn:
            conn.register("tmp_ev", df)
            conn.execute(
                """
                INSERT OR REPLACE INTO share_adjust_events (code, ex_date, share_multiplier)
                SELECT code, CAST(ex_date AS DATE), CAST(share_multiplier AS DOUBLE)
                FROM tmp_ev
                WHERE share_multiplier IS NOT NULL AND share_multiplier > 0
                """
            )
            conn.unregister("tmp_ev")

    def upsert_daily_bars(
        self,
        bars_df: pd.DataFrame,
        checkpoints_df: pd.DataFrame | None = None,
    ) -> None:
        """在单个事务内批量写入日线数据与同步断点."""
        if bars_df.empty and (checkpoints_df is None or checkpoints_df.empty):
            return
        bar_cols = [
            "trade_date",
            "code",
            "close",
            "preclose",
            "volume",
            "amount",
            "turn",
            "tradestatus",
            "is_st",
            "is_delist_consol",
            "circ_mv",
            "total_mv",
            "source",
        ]
        with self.connect() as conn:
            conn.execute("BEGIN TRANSACTION")
            try:
                if not bars_df.empty:
                    work = bars_df.copy()
                    for c in bar_cols:
                        if c not in work.columns:
                            work[c] = 0 if c == "is_delist_consol" else None
                    work = work[bar_cols]
                    conn.register("tmp_bars", work)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO daily_bars (
                            trade_date, code, close, preclose, volume, amount, turn,
                            tradestatus, is_st, is_delist_consol, circ_mv, total_mv, source
                        )
                        SELECT
                            CAST(trade_date AS DATE),
                            code,
                            CAST(close AS DOUBLE),
                            CAST(preclose AS DOUBLE),
                            CAST(volume AS DOUBLE),
                            CAST(amount AS DOUBLE),
                            CAST(turn AS DOUBLE),
                            CAST(tradestatus AS INTEGER),
                            CAST(is_st AS INTEGER),
                            COALESCE(CAST(is_delist_consol AS INTEGER), 0),
                            CAST(circ_mv AS DOUBLE),
                            CAST(total_mv AS DOUBLE),
                            source
                        FROM tmp_bars
                        """
                    )
                    conn.unregister("tmp_bars")

                if checkpoints_df is not None and not checkpoints_df.empty:
                    conn.register("tmp_cp", checkpoints_df)
                    conn.execute(
                        """
                        INSERT INTO sync_checkpoint (code, synced_start, synced_end, dividend_synced, updated_at)
                        SELECT
                            code,
                            TRY_CAST(synced_start AS DATE),
                            TRY_CAST(synced_end AS DATE),
                            COALESCE(CAST(dividend_synced AS BOOLEAN), FALSE),
                            now()
                        FROM tmp_cp
                        ON CONFLICT (code) DO UPDATE SET
                            synced_start = CASE
                                WHEN sync_checkpoint.synced_start IS NULL THEN EXCLUDED.synced_start
                                WHEN EXCLUDED.synced_start IS NULL THEN sync_checkpoint.synced_start
                                ELSE LEAST(sync_checkpoint.synced_start, EXCLUDED.synced_start)
                            END,
                            synced_end = CASE
                                WHEN sync_checkpoint.synced_end IS NULL THEN EXCLUDED.synced_end
                                WHEN EXCLUDED.synced_end IS NULL THEN sync_checkpoint.synced_end
                                ELSE GREATEST(sync_checkpoint.synced_end, EXCLUDED.synced_end)
                            END,
                            dividend_synced = sync_checkpoint.dividend_synced OR EXCLUDED.dividend_synced,
                            updated_at = now()
                        """
                    )
                    conn.unregister("tmp_cp")

                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def recompute_all_total_mv(self) -> int:
        """基于最新/退市股总股本锚点与历史分红送转乘数，向量化重算全库历史 total_mv (亿元)."""
        with self.connect() as conn:
            res = conn.execute(
                """
                WITH split_mult AS (
                    SELECT
                        b.trade_date,
                        b.code,
                        EXP(SUM(LN(e.share_multiplier))) AS post_split_mult
                    FROM daily_bars b
                    JOIN share_adjust_events e
                      ON b.code = e.code
                     AND e.ex_date > b.trade_date
                    LEFT JOIN securities_meta m
                      ON b.code = m.code
                    WHERE m.out_date IS NULL OR e.ex_date <= m.out_date
                    GROUP BY b.trade_date, b.code
                ),
                calc AS (
                    SELECT
                        b.trade_date,
                        b.code,
                        CASE
                            WHEN b.source = 'akshare_snap' AND b.total_mv IS NOT NULL AND b.total_mv > 0
                                THEN b.total_mv
                            WHEN COALESCE(m.latest_total_shares, m.delisted_total_shares) > 0 AND b.close > 0
                                THEN GREATEST(
                                    (
                                        b.close
                                        * (
                                            COALESCE(m.latest_total_shares, m.delisted_total_shares)
                                            / COALESCE(sm.post_split_mult, 1.0)
                                        )
                                    ) / 1e8,
                                    COALESCE(b.circ_mv, 0.0)
                                )
                            ELSE b.circ_mv
                        END AS new_total_mv
                    FROM daily_bars b
                    LEFT JOIN securities_meta m ON b.code = m.code
                    LEFT JOIN split_mult sm ON b.trade_date = sm.trade_date AND b.code = sm.code
                )
                UPDATE daily_bars AS d
                SET total_mv = c.new_total_mv
                FROM calc AS c
                WHERE d.trade_date = c.trade_date
                  AND d.code = c.code
                  AND c.new_total_mv IS NOT NULL
                """
            ).fetchone()
            return int(res[0]) if res and res[0] is not None else 0

    def upsert_indicators(self, df: pd.DataFrame) -> None:
        if df.empty:
            return
        with self.connect() as conn:
            conn.register("tmp_ind", df)
            conn.execute(
                """
                INSERT OR REPLACE INTO daily_indicators
                SELECT * FROM tmp_ind
                """
            )
            conn.unregister("tmp_ind")

    def get_summary_stats(self) -> dict:
        if not self.db_path.exists():
            return {"exists": False}
        with self.connect(read_only=True) as conn:
            meta_cnt = conn.execute("SELECT COUNT(*) FROM securities_meta").fetchone()[0]
            bar_stats = conn.execute(
                "SELECT COUNT(*), MIN(trade_date), MAX(trade_date), COUNT(DISTINCT trade_date) FROM daily_bars"
            ).fetchone()
            ind_stats = conn.execute(
                "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM daily_indicators WHERE mv_type = 'total'"
            ).fetchone()
        return {
            "exists": True,
            "db_path": str(self.db_path),
            "securities_count": meta_cnt,
            "bars_count": bar_stats[0],
            "min_bar_date": str(bar_stats[1]) if bar_stats[1] else None,
            "max_bar_date": str(bar_stats[2]) if bar_stats[2] else None,
            "trading_days_count": bar_stats[3],
            "indicator_days": ind_stats[0],
            "min_ind_date": str(ind_stats[1]) if ind_stats[1] else None,
            "max_ind_date": str(ind_stats[2]) if ind_stats[2] else None,
        }
