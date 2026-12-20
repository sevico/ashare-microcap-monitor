"""时点样本空间过滤与最新一期尾部成分股提取."""

from __future__ import annotations

import duckdb
import pandas as pd

from microcap_monitor.config import UniverseConfig


def build_universe_cte_sql(mv_col: str, cfg: UniverseConfig) -> str:
    """生成无幸存者偏差、按交易日时点过滤的沪深A股有效样本池 SQL CTE.

    过滤规则：
    1. 仅保留沪深A股（sh.60*, sh.68*, sz.00*, sz.30*），自动剔除北交所、B股、指数与基金；
    2. 剔除当日停牌股（tradestatus = 1 且 volume > 0 且 close > 0）；
    3. 剔除上市未满 min_ipo_trading_days 个交易日的次新股；
    4. 剔除退市整理期股票：
       - 当日已被快照标记为退市整理简称（is_delist_consol = 1）；
       - 历史已退市股（out_date 非空），若其最后活跃交易日距摘牌日 <= 8 个市场交易日
         （即经历了复牌退市整理期而非连续停牌直接面值退市），剔除其摘牌前最后 N 个活跃交易日。
    """
    if mv_col not in ("total_mv", "circ_mv"):
        raise ValueError(f"非法市值字段: {mv_col}")
    fallback_col = "circ_mv" if mv_col == "total_mv" else "total_mv"

    return f"""
    WITH cal AS (
        SELECT
            trade_date,
            ROW_NUMBER() OVER (ORDER BY trade_date) AS cal_idx
        FROM (
            SELECT trade_date FROM trade_calendar WHERE is_trading_day = TRUE
            UNION
            SELECT DISTINCT trade_date FROM daily_bars
        )
    ),
    cal_bounds AS (
        SELECT MIN(trade_date) AS min_cal_date FROM cal
    ),
    meta_idx AS (
        SELECT
            m.code,
            m.symbol,
            m.name,
            m.ipo_date,
            m.out_date,
            (SELECT MIN(c.cal_idx) FROM cal c WHERE c.trade_date >= m.ipo_date) AS ipo_cal_idx,
            (SELECT MIN(c.cal_idx) FROM cal c WHERE c.trade_date >= m.out_date) AS out_cal_idx
        FROM securities_meta m
    ),
    active_bars AS (
        SELECT
            b.trade_date,
            b.code,
            COALESCE(m.symbol, SUBSTR(b.code, 4)) AS symbol,
            COALESCE(m.name, b.code) AS name,
            b.close,
            b.volume,
            b.amount,
            b.turn,
            b.is_st,
            b.is_delist_consol,
            b.circ_mv,
            b.total_mv,
            COALESCE(b.{mv_col}, b.{fallback_col}) AS mv,
            c.cal_idx AS bar_cal_idx,
            m.ipo_date,
            m.out_date,
            m.ipo_cal_idx,
            m.out_cal_idx,
            ROW_NUMBER() OVER (PARTITION BY b.code ORDER BY b.trade_date DESC) AS active_rn_desc,
            MAX(c.cal_idx) OVER (PARTITION BY b.code) AS last_active_cal_idx
        FROM daily_bars b
        JOIN cal c ON b.trade_date = c.trade_date
        LEFT JOIN meta_idx m ON b.code = m.code
        WHERE (
            b.code LIKE 'sh.60%'
            OR b.code LIKE 'sh.68%'
            OR b.code LIKE 'sz.00%'
            OR b.code LIKE 'sz.30%'
        )
          AND b.tradestatus = 1
          AND b.volume > 0
          AND b.close > 0
          AND COALESCE(b.{mv_col}, b.{fallback_col}) > 0
          AND (m.out_date IS NULL OR b.trade_date < m.out_date)
    ),
    valid_universe AS (
        SELECT
            ab.*,
            (ab.is_st = 1 OR ab.close < {float(cfg.clean_min_price)}) AS is_risk
        FROM active_bars ab
        CROSS JOIN cal_bounds cb
        WHERE COALESCE(ab.is_delist_consol, 0) = 0
          -- 次新股过滤：若 ipo_date 早于日历起点则视为老股，否则要求上市交易日数 >= 阈值
          AND (
              ab.ipo_date IS NULL
              OR ab.ipo_date < cb.min_cal_date
              OR ab.ipo_cal_idx IS NULL
              OR (ab.bar_cal_idx - ab.ipo_cal_idx) >= {int(cfg.min_ipo_trading_days)}
          )
          -- 历史退市整理期过滤：若摘牌前仍在活跃交易（距摘牌 <= 8个市场交易日），剔除最后 N 个活跃交易日
          AND NOT (
              ab.out_date IS NOT NULL
              AND ab.out_cal_idx IS NOT NULL
              AND (ab.out_cal_idx - ab.last_active_cal_idx) <= 8
              AND ab.active_rn_desc <= {int(cfg.delist_consolidation_days)}
          )
    )
    """


def extract_tail_stocks_on_date(
    conn: duckdb.DuckDBPyConnection,
    cfg: UniverseConfig,
    target_date: str | None = None,
    mv_type: str = "total",
) -> pd.DataFrame:
    """提取指定交易日（默认最新交易日）入选纯净微盘池与全尾部池的股票明细."""
    mv_col = "total_mv" if mv_type == "total" else "circ_mv"
    cte = build_universe_cte_sql(mv_col, cfg)
    date_filter = (
        f"DATE '{target_date}'"
        if target_date
        else "(SELECT MAX(trade_date) FROM daily_bars)"
    )
    sql = f"""
    {cte},
    day_u AS (
        SELECT
            *,
            COUNT(*) OVER () AS shell_cnt,
            ROW_NUMBER() OVER (ORDER BY mv ASC, code ASC) AS shell_rn,
            COUNT(*) FILTER (WHERE NOT is_risk) OVER () AS clean_cnt,
            CASE
                WHEN NOT is_risk THEN ROW_NUMBER() OVER (PARTITION BY is_risk ORDER BY mv ASC, code ASC)
                ELSE NULL
            END AS clean_rn
        FROM valid_universe
        WHERE trade_date = {date_filter}
    )
    SELECT
        CAST(trade_date AS VARCHAR) AS trade_date,
        code,
        symbol,
        name,
        ROUND(close, 2) AS close,
        ROUND(total_mv, 3) AS total_mv,
        ROUND(circ_mv, 3) AS circ_mv,
        ROUND(amount / 1e8, 4) AS amount_yi,
        ROUND(turn, 2) AS turn,
        is_st,
        is_risk,
        shell_rn,
        clean_rn,
        (shell_rn <= GREATEST(1, CAST(ROUND(shell_cnt * {float(cfg.tail_quantile)}) AS INTEGER))) AS in_tail_shell,
        (NOT is_risk AND clean_rn <= GREATEST(1, CAST(ROUND(clean_cnt * {float(cfg.tail_quantile)}) AS INTEGER))) AS in_tail_clean
    FROM day_u
    WHERE (shell_rn <= GREATEST(1, CAST(ROUND(shell_cnt * {float(cfg.tail_quantile)}) AS INTEGER)))
       OR (NOT is_risk AND clean_rn <= GREATEST(1, CAST(ROUND(clean_cnt * {float(cfg.tail_quantile)}) AS INTEGER)))
    ORDER BY mv ASC, code ASC
    """
    return conn.execute(sql).df()
