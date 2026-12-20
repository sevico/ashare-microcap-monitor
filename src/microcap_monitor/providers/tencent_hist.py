"""腾讯证券高速历史日K线同步引擎（纯免费无Key，自动识别除权送转与主板ST涨跌幅笼子）."""

from __future__ import annotations

import concurrent.futures as cf
import json
import threading
from datetime import date, datetime
from pathlib import Path

import akshare as ak
import numpy as np
import pandas as pd
import requests
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)

from microcap_monitor.config import AppConfig
from microcap_monitor.db import Storage
from microcap_monitor.providers.akshare_snap import (
    detect_delist_consol_from_name,
    detect_st_from_name,
    is_valid_ashare_code,
)

TX_KLINE_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
_THREAD_LOCAL = threading.local()
DELISTED_SEED_PATH = Path(__file__).resolve().parents[1] / "assets" / "delisted_seed.csv"


def ensure_delisted_seed_loaded(storage: Storage) -> int:
    """加载仓库内置的沪深历史退市股种子表，确保新用户冷启动遇到接口限流时也无幸存者偏差."""
    if not DELISTED_SEED_PATH.exists():
        return 0
    df = pd.read_csv(DELISTED_SEED_PATH, dtype=str)
    if df.empty:
        return 0
    df["code"] = df["code"].str.strip().str.lower()
    df = df[df["code"].map(is_valid_ashare_code)].copy()
    df["name"] = df["name"].fillna("").str.strip()
    df["ipo_date"] = df["ipo_date"].replace({"": None, "nan": None})
    df["out_date"] = df["out_date"].replace({"": None, "nan": None})
    df["latest_total_shares"] = None
    df["delisted_total_shares"] = None
    df["is_current_consol"] = df["name"].map(lambda s: bool(detect_delist_consol_from_name(s)))
    storage.upsert_securities_meta(df)
    return len(df)


def _get_session() -> requests.Session:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                )
            }
        )
        adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        _THREAD_LOCAL.session = sess
    return sess


def sync_calendar_via_sina(storage: Storage, today_str: str) -> tuple[list[str], str]:
    """当 Baostock 不可用时，通过新浪财经免费接口同步全历史交易日历."""
    fn = (
        ak.tool_trade_date_hist_sina
        if hasattr(ak, "tool_trade_date_hist_sina")
        else ak.calendar_trade_date_hist_sina
    )
    raw = fn()
    dates_set = {
        pd.to_datetime(d).strftime("%Y-%m-%d")
        for d in raw["trade_date"].tolist()
        if pd.notna(d)
    }
    all_days = pd.date_range("2020-01-01", today_str, freq="D")
    cal_df = pd.DataFrame(
        {
            "trade_date": [d.strftime("%Y-%m-%d") for d in all_days],
            "is_trading_day": [d.strftime("%Y-%m-%d") in dates_set for d in all_days],
        }
    )
    storage.upsert_calendar(cal_df)
    open_dates = sorted(
        cal_df.loc[cal_df["is_trading_day"], "trade_date"].astype(str).tolist()
    )
    if not open_dates:
        raise RuntimeError("未能获取新浪交易日历")

    # 先加载内置沪深历史退市股种子表（同时覆盖沪深两市，完全不依赖外部退市接口可达性）
    ensure_delisted_seed_loaded(storage)

    # 尝试补充上交所最新退市名录（若网络可达则增量更新近期新增退市股）
    try:
        sh_del = ak.stock_info_sh_delist()
        if sh_del is not None and not sh_del.empty:
            rows = []
            for rec in sh_del.to_dict("records"):
                sym = str(rec.get("公司代码", "")).strip().zfill(6)
                code = f"sh.{sym}"
                if not is_valid_ashare_code(code):
                    continue
                nm = str(rec.get("公司简称", "")).strip()
                ipo = pd.to_datetime(rec.get("上市日期"), errors="coerce")
                out = pd.to_datetime(rec.get("暂停上市日期"), errors="coerce")
                rows.append(
                    {
                        "code": code,
                        "symbol": sym,
                        "name": nm,
                        "exchange": "SH",
                        "ipo_date": ipo.strftime("%Y-%m-%d") if pd.notna(ipo) else None,
                        "out_date": out.strftime("%Y-%m-%d") if pd.notna(out) else None,
                        "latest_total_shares": None,
                        "delisted_total_shares": None,
                        "is_current_consol": bool(detect_delist_consol_from_name(nm)),
                    }
                )
            if rows:
                storage.upsert_securities_meta(pd.DataFrame(rows))
    except Exception:
        pass

    return open_dates, open_dates[-1]


def _infer_pit_st_flags(
    code: str,
    current_is_st: bool,
    closes: np.ndarray,
    split_mask: np.ndarray,
) -> np.ndarray:
    """结合当前/退市ST简称与主板 ±5% 涨跌幅限制微观结构，还原历史时点 is_st 序列."""
    n = len(closes)
    flags = np.zeros(n, dtype=np.int32)
    if n == 0:
        return flags

    is_main_board = code.startswith(("sh.60", "sz.00"))
    pct = np.zeros(n, dtype=np.float64)
    if n > 1:
        prev = closes[:-1]
        pct[1:] = np.where((prev > 0) & (~split_mask[1:]), np.abs(closes[1:] / prev - 1.0), 0.0)

    if current_is_st:
        if is_main_board:
            # 主板股票戴帽后单日涨跌幅严格受 ±5% 限制；最后一次单日波动 > 5.6% 之后即为戴帽区间
            exceed_idx = np.where(pct > 0.056)[0]
            start_st = int(exceed_idx[-1]) + 1 if len(exceed_idx) > 0 else 0
            flags[start_st:] = 1
        else:
            # 双创 ST 仍为 20% 涨跌幅，保守对最近 250 个交易日或股价 < 2.5 元区间标记 ST
            low_idx = np.where(closes < 2.50)[0]
            start_st = min(int(low_idx[0]), max(0, n - 250)) if len(low_idx) > 0 else max(0, n - 250)
            flags[start_st:] = 1

    # 检测历史上曾戴帽、现已摘帽的主板股票（连续 >= 60 交易日最大波动 <= 5.3% 且多次触及 4.85%~5.15% 涨跌停板）
    if is_main_board and n >= 60:
        in_5pct_cage = pct <= 0.053
        hit_5pct_limit = (pct >= 0.0482) & (pct <= 0.0525)
        i = 1
        while i < n:
            if not in_5pct_cage[i]:
                i += 1
                continue
            j = i
            while j < n and in_5pct_cage[j]:
                j += 1
            if (j - i) >= 60 and int(np.sum(hit_5pct_limit[i:j])) >= 4:
                flags[i:j] = 1
            i = j

    return flags


def _fetch_one_stock_tencent(
    task: tuple[str, str, str, str],
) -> tuple[str, list[tuple], list[tuple[str, str, float]], float | None]:
    """拉取单只股票在 [start_date, end_date] 的腾讯不复权日K线，并提取送转除权事件."""
    code, name, start_date_str, end_date_str = task
    tx_sym = code.replace(".", "")
    vol_mult = 1.0 if tx_sym.startswith(("sh688", "sh689")) else 100.0

    start_yr = int(start_date_str[:4])
    end_yr = int(end_date_str[:4])
    sess = _get_session()

    raw_rows: list[list] = []
    for yr in range(start_yr, end_yr + 1, 2):
        params = {
            "_var": f"kline_day{yr}",
            "param": f"{tx_sym},day,{yr}-01-01,{yr + 1}-12-31,640,",
            "r": "0.820551268",
        }
        for attempt in range(3):
            try:
                resp = sess.get(TX_KLINE_URL, params=params, timeout=15)
                if resp.status_code != 200:
                    continue
                txt = resp.text
                eq_pos = txt.find("={")
                payload = json.loads(txt[eq_pos + 1 :] if eq_pos >= 0 else txt)
                data_obj = payload.get("data")
                if not isinstance(data_obj, dict):
                    break
                sym_obj = data_obj.get(tx_sym)
                if not isinstance(sym_obj, dict):
                    break
                day_list = sym_obj.get("day") or sym_obj.get("qfqday") or []
                raw_rows.extend(day_list)
                break
            except Exception:
                if attempt == 2:
                    break

    if not raw_rows:
        return code, [], [], None

    # 按日期去重排序并裁剪区间
    dedup: dict[str, list] = {}
    for r in raw_rows:
        if len(r) < 9:
            continue
        d_str = str(r[0]).strip()
        if start_date_str <= d_str <= end_date_str:
            dedup[d_str] = r

    if not dedup:
        return code, [], [], None

    sorted_dates = sorted(dedup.keys())
    m = len(sorted_dates)
    closes = np.zeros(m, dtype=np.float64)
    vols = np.zeros(m, dtype=np.float64)
    amts = np.zeros(m, dtype=np.float64)
    turns = np.full(m, np.nan, dtype=np.float64)
    circ_shares = np.full(m, np.nan, dtype=np.float64)
    circ_mvs = np.full(m, np.nan, dtype=np.float64)

    for idx, d_str in enumerate(sorted_dates):
        r = dedup[d_str]
        try:
            c = float(r[2])
            v = float(r[5]) * vol_mult
            t = float(r[7])  # 腾讯原始字段为百分比，如 0.74 代表 0.74%
            a = float(r[8]) * 10000.0  # 万元 -> 元
        except (TypeError, ValueError):
            continue
        closes[idx] = c
        vols[idx] = v
        amts[idx] = a
        turns[idx] = t
        if c > 0 and v > 0 and t > 0:
            cs = v / (t / 100.0)
            circ_shares[idx] = cs
            circ_mvs[idx] = (c * cs) / 1e8

    # 前向填充极个别换手率四舍五入为0的流通股本
    last_cs = np.nan
    for idx in range(m):
        if not np.isnan(circ_shares[idx]):
            last_cs = circ_shares[idx]
        elif not np.isnan(last_cs) and closes[idx] > 0:
            circ_shares[idx] = last_cs
            circ_mvs[idx] = (closes[idx] * last_cs) / 1e8

    # 自动检测送转除权事件（流通股本阶跃放大且不复权股价同比例除权下折，而流通市值连续）
    split_events: list[tuple[str, str, float]] = []
    split_mask = np.zeros(m, dtype=bool)
    for idx in range(1, m):
        c_prev, c_now = closes[idx - 1], closes[idx]
        cs_prev, cs_now = circ_shares[idx - 1], circ_shares[idx]
        mv_prev, mv_now = circ_mvs[idx - 1], circ_mvs[idx]
        if (
            c_prev > 0
            and c_now > 0
            and not np.isnan(cs_prev)
            and not np.isnan(cs_now)
            and cs_prev > 0
            and mv_prev > 0
        ):
            sh_ratio = cs_now / cs_prev
            px_ratio = c_now / c_prev
            mv_ratio = mv_now / mv_prev
            if sh_ratio >= 1.08 and px_ratio <= 0.93 and (0.76 <= mv_ratio <= 1.26):
                split_events.append((code, sorted_dates[idx], round(float(sh_ratio), 4)))
                split_mask[idx] = True

    st_flags = _infer_pit_st_flags(
        code=code,
        current_is_st=bool(detect_st_from_name(name)),
        closes=closes,
        split_mask=split_mask,
    )

    bars_out: list[tuple] = []
    for idx, d_str in enumerate(sorted_dates):
        if closes[idx] <= 0:
            continue
        pre_c = float(closes[idx - 1]) if idx > 0 and not split_mask[idx] else None
        t_val = None if np.isnan(turns[idx]) else float(turns[idx])
        cmv_val = None if np.isnan(circ_mvs[idx]) else float(circ_mvs[idx])
        tradestatus = 1 if vols[idx] > 0 else 0
        bars_out.append(
            (
                d_str,
                code,
                float(closes[idx]),
                pre_c,
                float(vols[idx]),
                float(amts[idx]),
                t_val,
                tradestatus,
                int(st_flags[idx]),
                0,
                cmv_val,
                None,
                "tencent_hist",
            )
        )

    final_valid_cs = float(last_cs) if not np.isnan(last_cs) else None
    return code, bars_out, split_events, final_valid_cs


def sync_history_via_tencent(
    storage: Storage,
    cfg: AppConfig,
    console: Console,
    start_date_str: str,
    end_date_str: str,
    max_workers: int = 20,
) -> None:
    """使用腾讯证券 HTTP 接口并发拉取全市场（含已退市股）历史不复权日线."""
    with storage.connect(read_only=True) as conn:
        stocks = conn.execute(
            """
            SELECT
                m.code,
                COALESCE(m.name, m.code) AS name,
                m.out_date,
                m.latest_total_shares,
                m.delisted_total_shares,
                cp.synced_start,
                cp.synced_end
            FROM securities_meta m
            LEFT JOIN sync_checkpoint cp ON m.code = cp.code
            WHERE (
                m.code LIKE 'sh.60%'
                OR m.code LIKE 'sh.68%'
                OR m.code LIKE 'sz.00%'
                OR m.code LIKE 'sz.30%'
            )
              AND (m.out_date IS NULL OR CAST(m.out_date AS VARCHAR) >= ?)
            ORDER BY m.code
            """,
            [start_date_str],
        ).fetchall()

    todo_tasks: list[tuple[str, str, str, str]] = []
    delisted_need_shares: set[str] = set()
    req_start_dt = datetime.strptime(start_date_str, "%Y-%m-%d").date()
    req_end_dt = datetime.strptime(end_date_str, "%Y-%m-%d").date()

    for code, name, out_dt, lat_sh, del_sh, cp_start, cp_end in stocks:
        if out_dt is not None and lat_sh is None and del_sh is None:
            delisted_need_shares.add(code)
        # 若该标的已完整覆盖 [req_start_dt, eff_req_end]，跳过重复拉取
        eff_end = min(req_end_dt, out_dt) if out_dt is not None else req_end_dt
        if cp_start is not None and cp_end is not None:
            if cp_start <= req_start_dt and cp_end >= eff_end:
                continue
            # 增量模式：仅拉取上次断点之后的新增区间（向前多重叠 5 天以便计算涨跌幅与除权检测）
            if cp_start <= req_start_dt and cp_end < eff_end:
                inc_start = pd.Timestamp(cp_end) - pd.Timedelta(days=10)
                todo_tasks.append((code, name, inc_start.strftime("%Y-%m-%d"), end_date_str))
                continue
        todo_tasks.append((code, name, start_date_str, end_date_str))

    if not todo_tasks:
        console.print("[green]3/5 本地历史日线已完整覆盖目标区间，无需重复拉取[/green]")
        return

    console.print(
        f"[cyan]3/5 正在通过腾讯高速行情通道同步全市场历史日线：待同步 {len(todo_tasks)} / {len(stocks)} 只股票 "
        f"(区间 {start_date_str} ~ {end_date_str}, 并发线程={max_workers})...[/cyan]"
    )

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
    buf_bars: list[tuple] = []
    buf_cps: list[dict] = []
    buf_events: list[tuple[str, str, float]] = []
    delist_share_updates: list[tuple[float, str]] = []
    done_cnt = 0
    batch_size = 250

    def _flush_buffers() -> None:
        if buf_events:
            ev_df = pd.DataFrame(
                buf_events, columns=["code", "ex_date", "share_multiplier"]
            ).drop_duplicates(subset=["code", "ex_date"])
            storage.upsert_share_events(ev_df)
            buf_events.clear()
        bars_df = pd.DataFrame(buf_bars, columns=bar_cols) if buf_bars else pd.DataFrame()
        cp_df = pd.DataFrame(buf_cps) if buf_cps else pd.DataFrame()
        storage.upsert_daily_bars(bars_df, checkpoints_df=cp_df)
        buf_bars.clear()
        buf_cps.clear()
        if delist_share_updates:
            with storage.connect() as conn:
                conn.executemany(
                    "UPDATE securities_meta SET delisted_total_shares = ? WHERE code = ?",
                    delist_share_updates,
                )
            delist_share_updates.clear()

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task("同步全市场历史K线", total=len(todo_tasks))
        with cf.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(_fetch_one_stock_tencent, t) for t in todo_tasks]
            for fut in cf.as_completed(futures):
                code, bars, events, final_cs = fut.result()
                done_cnt += 1
                progress.advance(task_id, 1)

                if bars:
                    buf_bars.extend(bars)
                if events:
                    buf_events.extend(events)
                if code in delisted_need_shares and final_cs and final_cs > 0:
                    delist_share_updates.append((final_cs, code))

                buf_cps.append(
                    {
                        "code": code,
                        "synced_start": start_date_str,
                        "synced_end": end_date_str,
                        "dividend_synced": True,
                    }
                )

                if len(buf_cps) >= batch_size:
                    _flush_buffers()
                    if not console.is_terminal and (done_cnt % 1000 < batch_size):
                        console.print(
                            f"    [dim]断点已保存: {done_cnt}/{len(todo_tasks)} 只股票[/dim]"
                        )

    if buf_cps or buf_bars:
        _flush_buffers()
