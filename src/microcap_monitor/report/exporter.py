"""CSV 报表与最新一期尾部成分股导出模块（全中文可读表头与百分比标准化）."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from microcap_monitor.config import AppConfig
from microcap_monitor.db import Storage
from microcap_monitor.engine.universe import extract_tail_stocks_on_date


def compute_composite_temperature(
    mv_pct: pd.Series,
    amt_pct: pd.Series,
) -> pd.Series:
    """合成 0~100°C 的微盘综合热度分数 (55% 相对估值分位 + 45% 成交拥挤度分位)."""
    raw = (0.55 * mv_pct.fillna(0.5) + 0.45 * amt_pct.fillna(0.5)) * 100.0
    valid_mask = mv_pct.notna() | amt_pct.notna()
    return pd.Series(np.where(valid_mask, np.round(raw, 1), np.nan), index=mv_pct.index)


def temperature_band_label(temp: float | None) -> str:
    if temp is None or pd.isna(temp):
        return "预热中"
    if temp < 20:
        return "冰点区(<20°C)"
    if temp < 40:
        return "温和偏冷(20-40°C)"
    if temp < 65:
        return "热度适中(40-65°C)"
    if temp < 80:
        return "交投偏热(65-80°C)"
    return "高热警戒(>=80°C)"


def quadrant_plain_label(mv_pct: float | None, amt_pct: float | None) -> str:
    if mv_pct is None or amt_pct is None or pd.isna(mv_pct) or pd.isna(amt_pct):
        return "窗口预热中"
    expensive = mv_pct >= 0.55
    crowded = amt_pct >= 0.55
    if not expensive and not crowded:
        return "估值偏低 + 交投温和"
    if not expensive and crowded:
        return "估值偏低 + 放量回暖"
    if expensive and not crowded:
        return "估值偏高 + 锁仓慢涨"
    return "估值偏高 + 交易拥挤"


def _format_chinese_indicator_csv(df: pd.DataFrame, mv_type: str) -> pd.DataFrame:
    work = df.sort_values("trade_date").reset_index(drop=True).copy()
    mv_word = "总市值" if mv_type == "total" else "流通市值"
    eff_mv_pct = work["rel_mv_pct500"].fillna(work["rel_mv_pct250"])
    temps = compute_composite_temperature(eff_mv_pct, work["amt_pct250"])

    quads = [
        quadrant_plain_label(m, a)
        for m, a in zip(eff_mv_pct.tolist(), work["amt_pct250"].tolist())
    ]
    bands = [temperature_band_label(t) for t in temps.tolist()]

    out = pd.DataFrame(
        {
            "交易日期": pd.to_datetime(work["trade_date"]).dt.strftime("%Y-%m-%d"),
            "市值口径": mv_word,
            "综合预警状态": work["regime_label"],
            "微盘综合热度(0-100°C)": temps,
            "热度分档": bands,
            "四象限位置": quads,
            "相对估值500日分位(%)": (work["rel_mv_pct500"] * 100.0).round(2),
            "相对估值250日分位(%)": (work["rel_mv_pct250"] * 100.0).round(2),
            "成交拥挤度250日分位(%)": (work["amt_pct250"] * 100.0).round(2),
            "纯净微盘后5%市值中位数(亿元)": work["mv_clean_median"].round(3),
            "含ST全尾部后5%市值中位数(亿元)": work["mv_shell_median"].round(3),
            "旧版固定后200只市值均值(亿元)": work["mv_orig200_mean"].round(3),
            "全市场纯净市值中位数(亿元)": work["mv_mkt_median"].round(3),
            "相对市值比_微盘除全市场(%)": (work["rel_mv_ratio"] * 100.0).round(2),
            "微盘成交额占比MA5(%)": (work["amt_share_ma5"] * 100.0).round(3),
            "当日微盘成交额占比(%)": (work["amt_share"] * 100.0).round(3),
            "超额成交关注倍数(倍)": work["excess_crowding"].round(2),
            "纯净微盘中位换手率(%)": work["turn_clean_median"].round(2),
            "纯净微盘成交总额(亿元)": work["amt_clean_sum"].round(3),
            "全市场成交总额(亿元)": work["amt_mkt_sum"].round(2),
            "好微盘与含ST池市值差裂口(%)": (work["st_spread"] * 100.0).round(2),
            "全尾部ST及低价风险股占比(%)": (work["shell_risk_ratio"] * 100.0).round(2),
            "全尾部ST股数量(只)": work["shell_st_count"],
            "全尾部低价面退高危股数量(只)": work["shell_lowprice_count"],
            "有效沪深A股总数(只)": work["valid_count"],
            "纯净有效样本数(只)": work["clean_count"],
            "纯净尾部入选数(只)": work["tail_clean_count"],
            "状态英文代码": work["regime_code"],
        }
    )
    return out


def _format_chinese_tail_csv(df: pd.DataFrame, min_price: float) -> pd.DataFrame:
    if df.empty:
        return df

    def _belong_desc(row: pd.Series) -> str:
        if bool(row["in_tail_clean"]):
            return "纯净微盘池(正常经营小微盘)"
        reasons = []
        if int(row["is_st"]) == 1:
            reasons.append("ST/*ST")
        if pd.notna(row["close"]) and float(row["close"]) < min_price:
            reasons.append(f"股价<{min_price:.2f}元面退高危")
        tag = "、".join(reasons) if reasons else "风险过滤"
        return f"仅在含ST全尾部池(已被纯净池隔离: {tag})"

    return pd.DataFrame(
        {
            "交易日期": df["trade_date"],
            "股票代码": df["code"],
            "6位代码": df["symbol"],
            "证券简称": df["name"],
            "样本归属与隔离原因": df.apply(_belong_desc, axis=1),
            "收盘价(元)": df["close"],
            "总市值(亿元)": df["total_mv"],
            "流通市值(亿元)": df["circ_mv"],
            "当日成交额(亿元)": df["amount_yi"],
            "换手率(%)": df["turn"],
            "是否ST": np.where(df["is_st"] == 1, "是", "否"),
            "纯净微盘池排名": np.where(
                df["in_tail_clean"] & df["clean_rn"].notna(),
                df["clean_rn"].astype("Int64"),
                pd.NA,
            ),
            "含ST全尾部排名": np.where(
                df["in_tail_shell"] & df["shell_rn"].notna(),
                df["shell_rn"].astype("Int64"),
                pd.NA,
            ),
        }
    )


def export_csv_reports(
    storage: Storage,
    cfg: AppConfig,
    indicators_by_mv: dict[str, pd.DataFrame],
) -> dict[str, Path]:
    """导出全中文表头的总市值/流通市值双口径历史指标 CSV 与最新尾部样本核查 CSV."""
    out_dir = cfg.data.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    exported: dict[str, Path] = {}

    for mv_type, df in indicators_by_mv.items():
        if df.empty:
            continue
        cn_df = _format_chinese_indicator_csv(df, mv_type=mv_type)
        csv_path = out_dir / f"microcap_indicators_{mv_type}.csv"
        cn_df.to_csv(csv_path, index=False, encoding="utf-8-sig")
        exported[f"indicators_{mv_type}"] = csv_path

    with storage.connect(read_only=True) as conn:
        for mv_type in ("total", "circ"):
            tail_df = extract_tail_stocks_on_date(
                conn, cfg.universe, target_date=None, mv_type=mv_type
            )
            if not tail_df.empty:
                cn_tail = _format_chinese_tail_csv(
                    tail_df, min_price=cfg.universe.clean_min_price
                )
                tail_path = out_dir / f"latest_tail_stocks_{mv_type}.csv"
                cn_tail.to_csv(tail_path, index=False, encoding="utf-8-sig")
                exported[f"tail_{mv_type}"] = tail_path

    return exported
