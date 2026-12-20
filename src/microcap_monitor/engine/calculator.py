"""双轨微盘指标向量化计算主引擎."""

from __future__ import annotations

import pandas as pd

from microcap_monitor.config import AppConfig
from microcap_monitor.db import Storage
from microcap_monitor.engine.signals import compute_signals_and_regimes
from microcap_monitor.engine.universe import build_universe_cte_sql

INDICATOR_COLUMNS = [
    "trade_date",
    "mv_type",
    "valid_count",
    "clean_count",
    "tail_clean_count",
    "tail_shell_count",
    "mv_clean_median",
    "mv_clean_mean",
    "mv_shell_median",
    "mv_orig200_mean",
    "mv_mkt_median",
    "rel_mv_ratio",
    "rel_mv_pct250",
    "rel_mv_pct500",
    "amt_clean_sum",
    "amt_mkt_sum",
    "amt_share",
    "amt_share_ma5",
    "amt_pct250",
    "mv_clean_share",
    "excess_crowding",
    "turn_clean_median",
    "shell_st_count",
    "shell_lowprice_count",
    "shell_risk_ratio",
    "st_spread",
    "regime_code",
    "regime_label",
]


def _compute_single_mv_type(
    storage: Storage,
    cfg: AppConfig,
    mv_type: str,
) -> pd.DataFrame:
    mv_col = "total_mv" if mv_type == "total" else "circ_mv"
    cte = build_universe_cte_sql(mv_col, cfg.universe)
    q = float(cfg.universe.tail_quantile)
    orig_n = int(cfg.universe.orig_tail_count)
    min_px = float(cfg.universe.clean_min_price)

    sql = f"""
    {cte},
    ranked AS (
        SELECT
            trade_date,
            code,
            mv,
            close,
            amount,
            turn,
            is_st,
            is_risk,
            COUNT(*) OVER (PARTITION BY trade_date) AS shell_cnt,
            ROW_NUMBER() OVER (PARTITION BY trade_date ORDER BY mv ASC, code ASC) AS shell_rn,
            COUNT(*) FILTER (WHERE NOT is_risk) OVER (PARTITION BY trade_date) AS clean_cnt,
            CASE
                WHEN NOT is_risk THEN ROW_NUMBER() OVER (PARTITION BY trade_date, is_risk ORDER BY mv ASC, code ASC)
                ELSE NULL
            END AS clean_rn
        FROM valid_universe
    ),
    tagged AS (
        SELECT
            *,
            (shell_rn <= GREATEST(1, CAST(ROUND(shell_cnt * {q}) AS INTEGER))) AS in_tail_shell,
            (shell_rn <= {orig_n}) AS in_orig200,
            (NOT is_risk AND clean_rn <= GREATEST(1, CAST(ROUND(clean_cnt * {q}) AS INTEGER))) AS in_tail_clean
        FROM ranked
    )
    SELECT
        trade_date,
        CAST(COUNT(*) AS INTEGER) AS valid_count,
        CAST(COUNT(*) FILTER (WHERE NOT is_risk) AS INTEGER) AS clean_count,
        CAST(COUNT(*) FILTER (WHERE in_tail_clean) AS INTEGER) AS tail_clean_count,
        CAST(COUNT(*) FILTER (WHERE in_tail_shell) AS INTEGER) AS tail_shell_count,
        MEDIAN(mv) FILTER (WHERE in_tail_clean) AS mv_clean_median,
        AVG(mv) FILTER (WHERE in_tail_clean) AS mv_clean_mean,
        MEDIAN(mv) FILTER (WHERE in_tail_shell) AS mv_shell_median,
        AVG(mv) FILTER (WHERE in_orig200) AS mv_orig200_mean,
        MEDIAN(mv) FILTER (WHERE NOT is_risk) AS mv_mkt_median,
        SUM(amount) FILTER (WHERE in_tail_clean) / 1e8 AS amt_clean_sum,
        SUM(amount) / 1e8 AS amt_mkt_sum,
        (SUM(mv) FILTER (WHERE in_tail_clean)) / NULLIF(SUM(mv), 0) AS mv_clean_share,
        MEDIAN(turn) FILTER (WHERE in_tail_clean AND turn > 0) AS turn_clean_median,
        CAST(COUNT(*) FILTER (WHERE in_tail_shell AND is_st = 1) AS INTEGER) AS shell_st_count,
        CAST(COUNT(*) FILTER (WHERE in_tail_shell AND close < {min_px}) AS INTEGER) AS shell_lowprice_count,
        CAST(COUNT(*) FILTER (WHERE in_tail_shell AND is_risk) AS INTEGER) AS shell_risk_count
    FROM tagged
    GROUP BY trade_date
    HAVING COUNT(*) >= 50
    ORDER BY trade_date ASC
    """
    with storage.connect(read_only=True) as conn:
        raw_df = conn.execute(sql).df()

    if raw_df.empty:
        return pd.DataFrame(columns=INDICATOR_COLUMNS)

    enriched = compute_signals_and_regimes(raw_df, cfg.signals)
    enriched["mv_type"] = mv_type
    return enriched[INDICATOR_COLUMNS]


def calculate_all_indicators(storage: Storage, cfg: AppConfig) -> dict[str, pd.DataFrame]:
    """同时计算总市值口径 ('total') 与流通市值口径 ('circ') 的全历史指标并落库."""
    results: dict[str, pd.DataFrame] = {}
    frames: list[pd.DataFrame] = []

    for mv_type in ("total", "circ"):
        df = _compute_single_mv_type(storage, cfg, mv_type=mv_type)
        results[mv_type] = df
        if not df.empty:
            frames.append(df)

    if frames:
        combined = pd.concat(frames, ignore_index=True)
        storage.upsert_indicators(combined)

    return results
