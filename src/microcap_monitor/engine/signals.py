"""时间序列滚动分位数与五态共振预警状态机."""

from __future__ import annotations

import numpy as np
import pandas as pd

from microcap_monitor.config import SignalsConfig

REGIME_LABELS = {
    "OVERHEAT": "过热共振预警",
    "HIGH_HOLD": "高位抱团钝化",
    "SHELL_STRESS": "退市出清冲击",
    "FREEZE": "微盘冰点赔率区",
    "NORMAL": "常态运行",
}


def rolling_empirical_percentile(
    series: pd.Series,
    window: int,
    min_periods: int | None = None,
) -> pd.Series:
    """计算严格无未来函数的滚动经验分位数 P(X_{t-W+1..t} <= X_t) in [0, 1]."""
    arr = series.to_numpy(dtype=np.float64)
    n = len(arr)
    out = np.full(n, np.nan, dtype=np.float64)
    min_p = min_periods if min_periods is not None else max(30, window // 3)

    for i in range(n):
        val = arr[i]
        if np.isnan(val):
            continue
        start = max(0, i - window + 1)
        win = arr[start : i + 1]
        valid = win[~np.isnan(win)]
        if len(valid) < min_p:
            continue
        out[i] = float(np.sum(valid <= val)) / float(len(valid))

    return pd.Series(out, index=series.index)


def compute_signals_and_regimes(raw_df: pd.DataFrame, cfg: SignalsConfig) -> pd.DataFrame:
    """在日频横截面聚合序列上计算派生比值、滚动分位数与五态预警标签."""
    if raw_df.empty:
        return raw_df

    df = raw_df.sort_values("trade_date").reset_index(drop=True).copy()

    # 1. 去 Beta 相对市值比
    df["rel_mv_ratio"] = np.where(
        df["mv_mkt_median"] > 0,
        df["mv_clean_median"] / df["mv_mkt_median"],
        np.nan,
    )
    df["rel_mv_pct250"] = rolling_empirical_percentile(
        df["rel_mv_ratio"],
        window=cfg.short_window,
        min_periods=min(60, cfg.short_window),
    )
    df["rel_mv_pct500"] = rolling_empirical_percentile(
        df["rel_mv_ratio"],
        window=cfg.long_window,
        min_periods=min(120, cfg.long_window),
    )

    # 2. 量能拥挤度与超额换手集中度
    df["amt_share"] = np.where(
        df["amt_mkt_sum"] > 0,
        df["amt_clean_sum"] / df["amt_mkt_sum"],
        np.nan,
    )
    df["amt_share_ma5"] = (
        df["amt_share"].rolling(window=cfg.amt_ma_window, min_periods=1).mean()
    )
    df["amt_pct250"] = rolling_empirical_percentile(
        df["amt_share_ma5"],
        window=cfg.short_window,
        min_periods=min(60, cfg.short_window),
    )
    df["excess_crowding"] = np.where(
        df["mv_clean_share"] > 0,
        df["amt_share"] / df["mv_clean_share"],
        np.nan,
    )

    # 3. 壳出清压力与尾部风险浓度
    df["shell_risk_ratio"] = np.where(
        df["tail_shell_count"] > 0,
        df["shell_risk_count"] / df["tail_shell_count"],
        0.0,
    )
    df["st_spread"] = np.where(
        df["mv_clean_median"] > 0,
        (df["mv_clean_median"] - df["mv_shell_median"]) / df["mv_clean_median"],
        0.0,
    )

    spread_pct250 = rolling_empirical_percentile(
        df["st_spread"],
        window=cfg.short_window,
        min_periods=min(60, cfg.short_window),
    )
    risk_pct250 = rolling_empirical_percentile(
        df["shell_risk_ratio"],
        window=cfg.short_window,
        min_periods=min(60, cfg.short_window),
    )
    spread_delta5 = df["st_spread"] - df["st_spread"].shift(5)
    risk_delta5 = df["shell_risk_ratio"] - df["shell_risk_ratio"].shift(5)

    # 4. 五态共振预警判定（优先使用 500D 相对估值分位，预热初期回退至 250D）
    eff_mv_pct = df["rel_mv_pct500"].fillna(df["rel_mv_pct250"])
    amt_pct = df["amt_pct250"]

    codes: list[str] = []
    labels: list[str] = []

    for i in range(len(df)):
        p_mv = eff_mv_pct.iat[i]
        p_amt = amt_pct.iat[i]
        p_sp = spread_pct250.iat[i]
        p_rk = risk_pct250.iat[i]
        d_sp = spread_delta5.iat[i]
        d_rk = risk_delta5.iat[i]
        rk_val = df["shell_risk_ratio"].iat[i]

        is_shell_stress = (
            (not np.isnan(p_sp) and p_sp >= cfg.shell_stress_pct and not np.isnan(d_sp) and d_sp >= cfg.shell_stress_delta5d)
            or (
                not np.isnan(p_rk)
                and p_rk >= cfg.shell_stress_pct
                and not np.isnan(d_rk)
                and d_rk >= cfg.shell_stress_delta5d
                and rk_val >= 0.30
            )
        )

        if not np.isnan(p_mv) and not np.isnan(p_amt) and p_mv >= cfg.overheat_mv_pct and p_amt >= cfg.overheat_amt_pct:
            code = "OVERHEAT"
        elif is_shell_stress:
            code = "SHELL_STRESS"
        elif not np.isnan(p_mv) and p_mv >= cfg.overheat_mv_pct:
            code = "HIGH_HOLD"
        elif not np.isnan(p_mv) and not np.isnan(p_amt) and p_mv <= cfg.freeze_mv_pct and p_amt <= cfg.freeze_amt_pct:
            code = "FREEZE"
        else:
            code = "NORMAL"

        codes.append(code)
        labels.append(REGIME_LABELS[code])

    df["regime_code"] = codes
    df["regime_label"] = labels
    return df
