"""Baostock 多进程增量历史同步与股本还原模块."""

from __future__ import annotations

import contextlib
import io
import multiprocessing as mp
import time
from datetime import date, datetime

import baostock as bs
import pandas as pd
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
    fetch_latest_snapshot,
    is_valid_ashare_code,
)
from microcap_monitor.providers.tencent_hist import (
    sync_calendar_via_sina,
    sync_history_via_tencent,
)


def _install_safe_baostock_socket(timeout_sec: float = 45.0) -> None:
    """修复上游 baostock 库 socketutil 无超时、遇 EOF 死循环以及 O(N^2) 字节拼接的性能缺陷."""
    import zlib
    import baostock.common.contants as cons
    import baostock.common.context as context
    import baostock.util.socketutil as sockutil

    if getattr(sockutil, "_microcap_patched", False):
        return

    def _safe_send_msg(msg: str):
        default_socket = getattr(context, "default_socket", None)
        if default_socket is None:
            return None
        try:
            default_socket.settimeout(timeout_sec)
            default_socket.sendall((msg + "\n").encode("utf-8"))
            buf = bytearray()
            while True:
                chunk = default_socket.recv(65536)
                if not chunk:
                    raise ConnectionResetError("Baostock 远端连接断开 (EOF)")
                buf.extend(chunk)
                if buf.endswith(b"<![CDATA[]]>\n"):
                    break
            head_str = bytes(buf[: cons.MESSAGE_HEADER_LENGTH]).decode("utf-8")
            head_arr = head_str.split(cons.MESSAGE_SPLIT)
            if head_arr[1] in cons.COMPRESSED_MESSAGE_TYPE_TUPLE:
                inner_len = int(head_arr[2])
                comp = bytes(
                    buf[cons.MESSAGE_HEADER_LENGTH : cons.MESSAGE_HEADER_LENGTH + inner_len]
                )
                return head_str + zlib.decompress(comp).decode("utf-8")
            return buf.decode("utf-8")
        except Exception:
            return None

    sockutil.send_msg = _safe_send_msg
    sockutil._microcap_patched = True


@contextlib.contextmanager
def _quiet_baostock():
    """抑制 Baostock 'login success!' / 'logout success!' 的终端刷屏输出."""
    _install_safe_baostock_socket()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        yield


def _worker_init() -> None:
    """每个子进程独立建立 Baostock TCP 连接."""
    with _quiet_baostock():
        bs.login()


def _worker_relogin() -> None:
    with _quiet_baostock():
        try:
            bs.logout()
        except Exception:
            pass
        time.sleep(0.3)
        bs.login()


def _safe_float(val: str | None) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except ValueError:
        return None


def _safe_int(val: str | None, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except ValueError:
        return default


def _fetch_single_day_bars(trade_date_str: str) -> tuple[str, list[tuple]]:
    """子进程任务：使用 query_daily_history_k_AStock 单次拉取某交易日全市场日K线."""
    for attempt in range(3):
        rs = bs.query_daily_history_k_AStock(trade_date_str)
        if rs.error_code == "0":
            rows_out: list[tuple] = []
            # fields: ['date','code','open','high','low','close','preclose','volume',
            #          'amount','adjustflag','turn','tradestatus','pctChg',..., 'isST']
            idx_map = {name: i for i, name in enumerate(rs.fields)}
            i_code = idx_map["code"]
            i_close = idx_map["close"]
            i_pre = idx_map["preclose"]
            i_vol = idx_map["volume"]
            i_amt = idx_map["amount"]
            i_turn = idx_map["turn"]
            i_status = idx_map["tradestatus"]
            i_st = idx_map["isST"]

            for r in rs.data:
                code = r[i_code].strip().lower()
                if not is_valid_ashare_code(code):
                    continue
                close = _safe_float(r[i_close])
                if close is None or close <= 0:
                    continue
                preclose = _safe_float(r[i_pre])
                vol = _safe_float(r[i_vol]) or 0.0
                amt = _safe_float(r[i_amt]) or 0.0
                turn = _safe_float(r[i_turn])
                tradestatus = _safe_int(r[i_status], default=1)
                is_st = _safe_int(r[i_st], default=0)

                circ_mv: float | None = None
                if turn is not None and turn > 0 and vol > 0:
                    circ_shares = vol / (turn / 100.0)
                    circ_mv = (close * circ_shares) / 1e8

                rows_out.append(
                    (
                        trade_date_str,
                        code,
                        close,
                        preclose,
                        vol,
                        amt,
                        turn,
                        tradestatus,
                        is_st,
                        0,  # is_delist_consol
                        circ_mv,
                        None,  # total_mv 稍后统一向量化合成
                        "baostock",
                    )
                )
            return trade_date_str, rows_out

        _worker_relogin()
        time.sleep(0.4 * (attempt + 1))

    raise RuntimeError(f"拉取 {trade_date_str} 全市场日线失败: {rs.error_code} {rs.error_msg}")


def _fetch_dividend_for_pair(pair: tuple[str, int]) -> tuple[str, int, list[tuple[str, str, float]]]:
    """子进程任务：查询指定 (code, year) 的除权送转股本扩张乘数."""
    code, year = pair
    for attempt in range(3):
        rs = bs.query_dividend_data(code=code, year=str(year), yearType="operate")
        if rs.error_code == "0":
            events: list[tuple[str, str, float]] = []
            if rs.data:
                idx_map = {name: i for i, name in enumerate(rs.fields)}
                i_op = idx_map.get("dividOperateDate", -1)
                i_stk = idx_map.get("dividStocksPs", -1)
                i_res = idx_map.get("dividReserveToStockPs", -1)
                for r in rs.data:
                    op_date = r[i_op].strip() if i_op >= 0 else ""
                    if not op_date:
                        continue
                    stk = _safe_float(r[i_stk]) or 0.0
                    res = _safe_float(r[i_res]) or 0.0
                    mult = 1.0 + stk + res
                    if mult > 1.0001:
                        events.append((code, op_date, mult))
            return code, year, events

        _worker_relogin()
        time.sleep(0.3 * (attempt + 1))

    return code, year, []


def _fetch_delisted_total_share(item: tuple[str, str]) -> tuple[str, float | None]:
    """子进程任务：为历史已退市股票回查退市前最近一期财报的总股本 (totalShare)."""
    code, out_date_str = item
    try:
        out_dt = datetime.strptime(out_date_str[:10], "%Y-%m-%d").date()
    except Exception:
        out_dt = date.today()

    # 从退市年份向前最多回溯 6 个季度寻找最近一次非空 totalShare
    y = out_dt.year
    q = (out_dt.month - 1) // 3 + 1
    quarters: list[tuple[int, int]] = []
    for _ in range(7):
        quarters.append((y, q))
        q -= 1
        if q == 0:
            q = 4
            y -= 1

    for q_year, q_num in quarters:
        rs = bs.query_profit_data(code=code, year=q_year, quarter=q_num)
        if rs.error_code == "0" and rs.data:
            idx_map = {name: i for i, name in enumerate(rs.fields)}
            i_tot = idx_map.get("totalShare", -1)
            if i_tot >= 0:
                val = _safe_float(rs.data[0][i_tot])
                if val is not None and val > 0:
                    return code, val
        elif rs.error_code != "0":
            _worker_relogin()

    return code, None


def _sync_calendar_and_securities_basic(
    storage: Storage,
    today_str: str,
) -> tuple[list[str], str]:
    """单连接同步交易日历与证券基础元数据（含历史已退市股票）."""
    with _quiet_baostock():
        lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"Baostock 登录失败: {lg.error_code} {lg.error_msg}")

    try:
        # 1. 交易日历（从 2020-01-01 起，保障次新股上市交易日计数完整）
        rs_cal = bs.query_trade_dates(start_date="2020-01-01", end_date=today_str)
        cal_rows: list[tuple[str, bool]] = []
        while rs_cal.error_code == "0" and rs_cal.next():
            d_str, is_open = rs_cal.get_row_data()
            cal_rows.append((d_str, is_open == "1"))
        cal_df = pd.DataFrame(cal_rows, columns=["trade_date", "is_trading_day"])
        storage.upsert_calendar(cal_df)

        open_dates = sorted(
            cal_df.loc[cal_df["is_trading_day"], "trade_date"].astype(str).tolist()
        )
        if not open_dates:
            raise RuntimeError("未能从 Baostock 获取有效交易日历")
        latest_trade_date = open_dates[-1]

        # 2. 全量证券基础表（包含已退市股票 outDate）
        rs_basic = bs.query_stock_basic()
        meta_rows: list[dict] = []
        while rs_basic.error_code == "0" and rs_basic.next():
            code, name, ipo_date, out_date, sec_type, _status = rs_basic.get_row_data()
            code = code.strip().lower()
            # sec_type == '1' 代表股票，过滤指数('2')与其它('3')，并限定沪深A股号段
            if sec_type != "1" or not is_valid_ashare_code(code):
                continue
            clean_name = name.strip()
            meta_rows.append(
                {
                    "code": code,
                    "symbol": code[3:],
                    "name": clean_name,
                    "exchange": code[:2].upper(),
                    "ipo_date": ipo_date.strip() or None,
                    "out_date": out_date.strip() or None,
                    "latest_total_shares": None,
                    "delisted_total_shares": None,
                    "is_current_consol": bool(detect_delist_consol_from_name(clean_name)),
                }
            )
        storage.upsert_securities_meta(pd.DataFrame(meta_rows))
        return open_dates, latest_trade_date
    finally:
        with _quiet_baostock():
            bs.logout()


def sync_market_data(
    storage: Storage,
    cfg: AppConfig,
    console: Console,
    skip_snapshot: bool = False,
) -> None:
    """执行完整的数据初始化或每日增量更新流水线."""
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    start_date_str = cfg.data.effective_start_date(now.date())

    console.print(
        f"[cyan]1/5 正在同步沪深交易日历与全市场证券表（回溯起点 {start_date_str}）...[/cyan]"
    )
    bs_available = True
    try:
        open_dates, latest_cal_trade_date = _sync_calendar_and_securities_basic(
            storage, today_str=today_str
        )
    except Exception as exc:
        bs_available = False
        console.print(
            f"    [yellow]提示：Baostock 当前不可用或处于限流冷却 ({exc})，已自动切换至新浪日历 + 腾讯高速行情引擎[/yellow]"
        )
        open_dates, latest_cal_trade_date = sync_calendar_via_sina(
            storage, today_str=today_str
        )

    # 判断当前时刻对应的最新已收盘/进行中交易日
    # 若今天是交易日但当前时间早于 09:25，则最新有效行情日应为上一交易日
    if latest_cal_trade_date == today_str and now.strftime("%H:%M") < "09:25" and len(open_dates) >= 2:
        effective_latest_date = open_dates[-2]
    else:
        effective_latest_date = latest_cal_trade_date

    # 2. AkShare 全市场最新快照（锚定在市股票最新总股本 + 盘后秒级行情补齐）
    snap_result = None
    if not skip_snapshot:
        console.print(
            f"[cyan]2/5 正在通过 AkShare 拉取全市场最新截面快照（锚定精确总股本，目标交易日 {effective_latest_date}）...[/cyan]"
        )
        try:
            snap_result = fetch_latest_snapshot(
                trade_date_str=effective_latest_date,
                retries=cfg.sync.akshare_retries,
            )
            storage.upsert_securities_meta(snap_result.meta_df)
            console.print(
                f"    [green]快照成功 ({snap_result.source_name})：获取 {len(snap_result.bars_df)} 只沪深A股最新股本与市值截面[/green]"
            )
        except Exception as exc:
            console.print(
                f"    [yellow]警告：AkShare 实时快照暂不可用，将沿用本地已有股本数据继续同步 ({exc})[/yellow]"
            )
    else:
        console.print("[dim]2/5 已跳过 AkShare 实时截面拉取[/dim]")

    # 3. 路由选择历史日线同步引擎（auto 模式下：大跨度初始化或 Baostock 限流时自动走腾讯高速并发通道）
    target_dates = [
        d for d in open_dates if start_date_str <= d <= effective_latest_date
    ]
    with storage.connect(read_only=True) as conn:
        synced_rows = conn.execute(
            """
            SELECT CAST(trade_date AS VARCHAR)
            FROM daily_bars
            WHERE source IN ('baostock', 'tencent_hist')
            GROUP BY trade_date
            HAVING COUNT(*) >= 1000
            """
        ).fetchall()
    already_synced = {r[0] for r in synced_rows}
    missing_dates = [d for d in target_dates if d not in already_synced]

    use_tencent = (
        cfg.sync.history_provider == "tencent"
        or not bs_available
        or (cfg.sync.history_provider == "auto" and len(missing_dates) > 8)
    )

    if use_tencent:
        if missing_dates:
            sync_history_via_tencent(
                storage=storage,
                cfg=cfg,
                console=console,
                start_date_str=start_date_str,
                end_date_str=effective_latest_date,
                max_workers=cfg.sync.tencent_workers,
            )
        else:
            console.print(
                f"[green]3/5 本地历史日线已是最新（共覆盖 {len(target_dates)} 个交易日），无需重复下载[/green]"
            )
        console.print("[green]4/5 除权送转股本因子与退市股股本已随历史K线同步就绪[/green]")
    elif missing_dates:
        console.print(
            f"[cyan]3/5 正在多进程增量同步历史全市场日线：待补齐 {len(missing_dates)} / {len(target_dates)} 个交易日 "
            f"(并发进程={cfg.sync.baostock_workers})...[/cyan]"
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
        buffer_rows: list[tuple] = []
        days_in_buf = 0
        done_days = 0
        commit_every_days = 15

        ctx = mp.get_context("spawn")
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            TimeRemainingColumn(),
            console=console,
        ) as progress:
            task_id = progress.add_task("拉取全市场日线截面", total=len(missing_dates))
            with ctx.Pool(
                processes=cfg.sync.baostock_workers,
                initializer=_worker_init,
            ) as pool:
                for d_str, day_rows in pool.imap_unordered(
                    _fetch_single_day_bars, missing_dates, chunksize=1
                ):
                    done_days += 1
                    progress.advance(task_id, 1)
                    if not day_rows:
                        # 当日收盘后早于 Baostock 晚间入库时间时可能返回空，留给 AkShare 快照兜底
                        continue
                    buffer_rows.extend(day_rows)
                    days_in_buf += 1
                    if days_in_buf >= commit_every_days:
                        df_chunk = pd.DataFrame(buffer_rows, columns=bar_cols)
                        storage.upsert_daily_bars(df_chunk)
                        buffer_rows.clear()
                        days_in_buf = 0
                        if not console.is_terminal and done_days % 60 < commit_every_days:
                            console.print(
                                f"    [dim]进度断点已保存: {done_days}/{len(missing_dates)} 交易日[/dim]"
                            )

        if buffer_rows:
            df_chunk = pd.DataFrame(buffer_rows, columns=bar_cols)
            storage.upsert_daily_bars(df_chunk)
            buffer_rows.clear()
    else:
        console.print(
            f"[green]3/5 本地历史日线已是最新（共覆盖 {len(target_dates)} 个交易日），无需重复下载[/green]"
        )

    # 4. 补齐历史退市股总股本与除权送转股本因子（仅在走 Baostock 通道且服务可用时执行）
    if not use_tencent and bs_available:
        with storage.connect(read_only=True) as conn:
            delisted_missing = conn.execute(
                """
                SELECT DISTINCT m.code, CAST(m.out_date AS VARCHAR)
                FROM securities_meta m
                JOIN daily_bars b ON m.code = b.code
                WHERE m.out_date IS NOT NULL
                  AND m.latest_total_shares IS NULL
                  AND m.delisted_total_shares IS NULL
                """
            ).fetchall()

            split_candidates = conn.execute(
                """
                WITH lagged AS (
                    SELECT
                        code,
                        EXTRACT(YEAR FROM trade_date)::INTEGER AS yr,
                        preclose,
                        LAG(close) OVER (PARTITION BY code ORDER BY trade_date) AS prev_close
                    FROM daily_bars
                    WHERE close > 0 AND preclose > 0
                )
                SELECT DISTINCT l.code, l.yr
                FROM lagged l
                LEFT JOIN dividend_checked dc
                  ON l.code = dc.code AND l.yr = dc.chk_year
                WHERE l.prev_close > 0
                  AND (l.preclose / l.prev_close) < 0.965
                  AND dc.code IS NULL
                """
            ).fetchall()

        if delisted_missing or split_candidates:
            console.print(
                f"[cyan]4/5 正在校准历史股本变动：退市股股本待补 {len(delisted_missing)} 只，"
                f"疑似送转除权待核验 {len(split_candidates)} 项...[/cyan]"
            )
            ctx = mp.get_context("spawn")
            with ctx.Pool(
                processes=cfg.sync.baostock_workers,
                initializer=_worker_init,
            ) as pool:
                if delisted_missing:
                    delist_updates: list[tuple[float, str]] = []
                    for code, sh_val in pool.imap_unordered(
                        _fetch_delisted_total_share, delisted_missing, chunksize=4
                    ):
                        delist_updates.append((sh_val if sh_val else -1.0, code))
                    if delist_updates:
                        with storage.connect() as conn:
                            conn.executemany(
                                "UPDATE securities_meta SET delisted_total_shares = ? WHERE code = ?",
                                delist_updates,
                            )

                if split_candidates:
                    ev_rows: list[tuple[str, str, float]] = []
                    checked_pairs: list[tuple[str, int]] = []
                    for code, yr, evs in pool.imap_unordered(
                        _fetch_dividend_for_pair, split_candidates, chunksize=8
                    ):
                        checked_pairs.append((code, yr))
                        ev_rows.extend(evs)

                    if ev_rows:
                        ev_df = pd.DataFrame(
                            ev_rows, columns=["code", "ex_date", "share_multiplier"]
                        ).drop_duplicates(subset=["code", "ex_date"])
                        storage.upsert_share_events(ev_df)
                    if checked_pairs:
                        with storage.connect() as conn:
                            conn.executemany(
                                "INSERT OR IGNORE INTO dividend_checked (code, chk_year) VALUES (?, ?)",
                                checked_pairs,
                            )
        else:
            console.print("[green]4/5 退市股股本与历史除权送转因子已全部就绪[/green]")

    # 若最新交易日尚未入库，用 AkShare 快照补齐；若已入库，同步当日退市整理期标记
    if snap_result is not None and not snap_result.bars_df.empty:
        with storage.connect() as conn:
            day_cnt = conn.execute(
                "SELECT COUNT(*) FROM daily_bars WHERE trade_date = CAST(? AS DATE)",
                [effective_latest_date],
            ).fetchone()[0]
        if day_cnt < 1000:
            if effective_latest_date < today_str or now.strftime("%H:%M") >= "09:30":
                storage.upsert_daily_bars(snap_result.bars_df)
                console.print(
                    f"    [green]已使用 AkShare 快照补齐最新交易日 ({effective_latest_date}) 盘后数据[/green]"
                )
        else:
            consol_codes = snap_result.bars_df.loc[
                snap_result.bars_df["is_delist_consol"] == 1, "code"
            ].tolist()
            if consol_codes:
                with storage.connect() as conn:
                    conn.executemany(
                        "UPDATE daily_bars SET is_delist_consol = 1 WHERE trade_date = CAST(? AS DATE) AND code = ?",
                        [(effective_latest_date, c) for c in consol_codes],
                    )

    # 5. 向量化合成全库历史总市值
    console.print("[cyan]5/5 正在向量化合成全历史时点总市值 (total_mv)...[/cyan]")
    storage.recompute_all_total_mv()
    console.print("[green]数据同步与历史市值重构已完成！[/green]")
