"""AkShare 全市场实时/收盘截面快照拉取模块（腾讯优先 + 东财回退）."""

from __future__ import annotations

import time
from dataclasses import dataclass

import akshare as ak
import numpy as np
import pandas as pd

VALID_ASHARE_PREFIXES = ("sh.60", "sh.68", "sz.00", "sz.30")


def is_valid_ashare_code(code: str) -> bool:
    return code.startswith(VALID_ASHARE_PREFIXES) and len(code) == 9


def detect_st_from_name(name: str) -> int:
    if not name:
        return 0
    upper = name.strip().upper()
    return 1 if "ST" in upper else 0


def detect_delist_consol_from_name(name: str) -> int:
    if not name:
        return 0
    clean = name.strip()
    return 1 if (clean.startswith("退市") or clean.endswith("退")) else 0


@dataclass(slots=True)
class SnapshotResult:
    source_name: str
    meta_df: pd.DataFrame
    bars_df: pd.DataFrame


def _normalize_tx_df(raw: pd.DataFrame, trade_date_str: str) -> SnapshotResult:
    """标准化腾讯证券全市场截面 (ak.stock_zh_a_spot_tx).

    单位契约（经实盘核验）：
    - code: 'sh600519' -> 'sh.600519'
    - zxj: 最新价（元）
    - zsz: 总市值（亿元）
    - ltsz: 流通市值（亿元）
    - hsl: 换手率（%）
    - volume: 成交量（手 -> ×100 转为股）
    - turnover: 成交额（万元 -> ×10000 转为元）
    """
    df = raw.copy()
    df["raw_code"] = df["code"].astype(str).str.strip().str.lower()
    df = df[df["raw_code"].str.len() == 8].copy()
    df["exchange"] = df["raw_code"].str[:2].str.upper()
    df["symbol"] = df["raw_code"].str[2:]
    df["norm_code"] = df["raw_code"].str[:2] + "." + df["symbol"]
    df = df[df["norm_code"].map(is_valid_ashare_code)].copy()

    df["name"] = df["name"].fillna("").astype(str).str.strip()
    close = pd.to_numeric(df["zxj"], errors="coerce").fillna(0.0)
    total_mv = pd.to_numeric(df["zsz"], errors="coerce")
    circ_mv = pd.to_numeric(df["ltsz"], errors="coerce")
    turn = pd.to_numeric(df["hsl"], errors="coerce")
    vol_shares = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0) * 100.0
    amt_yuan = pd.to_numeric(df["turnover"], errors="coerce").fillna(0.0) * 10000.0
    state = df["state"].fillna("").astype(str).str.strip().str.upper()

    tradestatus = np.where(
        (vol_shares > 0) & (close > 0) & (~state.isin(["S", "D", "Z"])),
        1,
        0,
    )
    is_st = df["name"].map(detect_st_from_name)
    is_consol = df["name"].map(detect_delist_consol_from_name)

    latest_shares = np.where(
        (close > 0) & (total_mv > 0),
        (total_mv * 1e8) / close,
        np.nan,
    )

    meta_df = pd.DataFrame(
        {
            "code": df["norm_code"],
            "symbol": df["symbol"],
            "name": df["name"],
            "exchange": df["exchange"],
            "ipo_date": None,
            "out_date": None,
            "latest_total_shares": latest_shares,
            "delisted_total_shares": None,
            "is_current_consol": is_consol.astype(bool),
        }
    )

    bars_df = pd.DataFrame(
        {
            "trade_date": trade_date_str,
            "code": df["norm_code"],
            "close": close,
            "preclose": np.nan,
            "volume": vol_shares,
            "amount": amt_yuan,
            "turn": turn,
            "tradestatus": tradestatus,
            "is_st": is_st,
            "is_delist_consol": is_consol,
            "circ_mv": circ_mv,
            "total_mv": total_mv,
            "source": "akshare_snap",
        }
    )
    bars_df = bars_df[bars_df["close"] > 0].reset_index(drop=True)
    return SnapshotResult(
        source_name="akshare_tx",
        meta_df=meta_df.reset_index(drop=True),
        bars_df=bars_df,
    )


def _normalize_em_df(raw: pd.DataFrame, trade_date_str: str) -> SnapshotResult:
    """标准化东方财富全市场截面 (ak.stock_zh_a_spot_em).

    单位契约：
    - 代码: '600519' -> 'sh.600519'
    - 最新价: 元, 昨收: 元
    - 总市值 / 流通市值: 元 -> / 1e8 转为亿元
    - 成交量: 手 -> ×100 转为股
    - 成交额: 元
    """
    df = raw.copy()
    df["symbol"] = df["代码"].astype(str).str.strip().str.zfill(6)

    def _to_code(sym: str) -> str:
        if sym.startswith(("60", "68")):
            return f"sh.{sym}"
        if sym.startswith(("00", "30")):
            return f"sz.{sym}"
        return f"other.{sym}"

    df["norm_code"] = df["symbol"].map(_to_code)
    df = df[df["norm_code"].map(is_valid_ashare_code)].copy()
    df["exchange"] = df["norm_code"].str[:2].str.upper()
    df["name"] = df["名称"].fillna("").astype(str).str.strip()

    close = pd.to_numeric(df["最新价"], errors="coerce").fillna(0.0)
    preclose = pd.to_numeric(df["昨收"], errors="coerce")
    total_mv = pd.to_numeric(df["总市值"], errors="coerce") / 1e8
    circ_mv = pd.to_numeric(df["流通市值"], errors="coerce") / 1e8
    turn = pd.to_numeric(df["换手率"], errors="coerce")
    vol_shares = pd.to_numeric(df["成交量"], errors="coerce").fillna(0.0) * 100.0
    amt_yuan = pd.to_numeric(df["成交额"], errors="coerce").fillna(0.0)

    tradestatus = np.where((vol_shares > 0) & (close > 0), 1, 0)
    is_st = df["name"].map(detect_st_from_name)
    is_consol = df["name"].map(detect_delist_consol_from_name)
    latest_shares = np.where((close > 0) & (total_mv > 0), (total_mv * 1e8) / close, np.nan)

    meta_df = pd.DataFrame(
        {
            "code": df["norm_code"],
            "symbol": df["symbol"],
            "name": df["name"],
            "exchange": df["exchange"],
            "ipo_date": None,
            "out_date": None,
            "latest_total_shares": latest_shares,
            "delisted_total_shares": None,
            "is_current_consol": is_consol.astype(bool),
        }
    )

    bars_df = pd.DataFrame(
        {
            "trade_date": trade_date_str,
            "code": df["norm_code"],
            "close": close,
            "preclose": preclose,
            "volume": vol_shares,
            "amount": amt_yuan,
            "turn": turn,
            "tradestatus": tradestatus,
            "is_st": is_st,
            "is_delist_consol": is_consol,
            "circ_mv": circ_mv,
            "total_mv": total_mv,
            "source": "akshare_snap",
        }
    )
    bars_df = bars_df[bars_df["close"] > 0].reset_index(drop=True)
    return SnapshotResult(
        source_name="akshare_em",
        meta_df=meta_df.reset_index(drop=True),
        bars_df=bars_df,
    )


def fetch_latest_snapshot(trade_date_str: str, retries: int = 2) -> SnapshotResult:
    """拉取全市场最新截面快照（优先腾讯接口，失败自动回退东财接口）."""
    errors: list[str] = []

    providers = [
        ("腾讯证券", ak.stock_zh_a_spot_tx, _normalize_tx_df),
        ("东方财富", ak.stock_zh_a_spot_em, _normalize_em_df),
    ]

    for label, fn, normalizer in providers:
        for attempt in range(1, retries + 1):
            try:
                raw = fn()
                if raw is not None and len(raw) >= 1000:
                    return normalizer(raw, trade_date_str=trade_date_str)
                errors.append(f"{label}返回行数不足: {0 if raw is None else len(raw)}")
            except Exception as exc:
                errors.append(f"{label}(第{attempt}次): {type(exc).__name__}: {exc}")
                if "Push2RateLimitError" in type(exc).__name__:
                    # 东财触发限流时不再重复重试以免延长封禁时间
                    break
                time.sleep(1.0)

    raise RuntimeError("所有免费实时快照接口均拉取失败:\n" + "\n".join(errors))
