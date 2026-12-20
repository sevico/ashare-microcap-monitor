"""命令行主逻辑模块（同时支持 `python run.py` 与 `pip install` 后的 `microcap-monitor` 命令）."""

from __future__ import annotations

import argparse
import os
import sys
import webbrowser
from pathlib import Path

import pandas as pd
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from microcap_monitor.config import AppConfig, load_config
from microcap_monitor.db import Storage
from microcap_monitor.engine.calculator import calculate_all_indicators
from microcap_monitor.providers.baostock_sync import sync_market_data
from microcap_monitor.report.exporter import (
    compute_composite_temperature,
    export_csv_reports,
    quadrant_plain_label,
    temperature_band_label,
)
from microcap_monitor.report.html_builder import build_html_dashboard

REGIME_STYLES = {
    "OVERHEAT": "bold white on red",
    "HIGH_HOLD": "bold black on yellow",
    "SHELL_STRESS": "bold white on magenta",
    "FREEZE": "bold white on green",
    "NORMAL": "bold cyan",
}


def _print_latest_summary(
    console: Console,
    cfg: AppConfig,
    indicators_by_mv: dict[str, pd.DataFrame],
) -> None:
    mv_type = cfg.universe.default_mv_type
    df = indicators_by_mv.get(mv_type, pd.DataFrame())
    if df.empty:
        console.print("[yellow]尚无指标计算结果。[/yellow]")
        return

    row = df.sort_values("trade_date").iloc[-1]
    dt_str = pd.to_datetime(row["trade_date"]).strftime("%Y-%m-%d")
    mv_label = "总市值" if mv_type == "total" else "流通市值"
    q_pct = int(round(cfg.universe.tail_quantile * 100))

    r_code = str(row["regime_code"])
    r_label = str(row["regime_label"])
    style = REGIME_STYLES.get(r_code, "bold")

    eff_mv_pct = row["rel_mv_pct500"] if pd.notna(row["rel_mv_pct500"]) else row["rel_mv_pct250"]
    amt_pct = row["amt_pct250"]
    temp_s = compute_composite_temperature(pd.Series([eff_mv_pct]), pd.Series([amt_pct]))
    temp_val = float(temp_s.iloc[0]) if pd.notna(temp_s.iloc[0]) else None
    temp_band = temperature_band_label(temp_val)
    quad_txt = quadrant_plain_label(
        float(eff_mv_pct) if pd.notna(eff_mv_pct) else None,
        float(amt_pct) if pd.notna(amt_pct) else None,
    )

    tbl = Table(
        title=f"A股微盘双轨监控最新白话诊断 ({dt_str} · {mv_label}口径)",
        show_header=True,
        header_style="bold cyan",
    )
    tbl.add_column("核心问题", style="bold")
    tbl.add_column("直观结论 (分位/温度)", justify="right")
    tbl.add_column("底层数据与白话解读")

    temp_disp = f"{temp_val:.1f}°C · {temp_band}" if temp_val is not None else "预热中"
    tbl.add_row(
        "微盘综合热度 & 预警",
        f"[{style}] {r_label} [/{style}] ({temp_disp})",
        f"四象限: 【{quad_txt}】 | 有效A股 {int(row['valid_count'])} 只 (纯净池 {int(row['clean_count'])} 只, 后{q_pct}%取 {int(row['tail_clean_count'])} 只)",
    )

    pct500_txt = f"{row['rel_mv_pct500']*100:.1f}%分位" if pd.notna(row["rel_mv_pct500"]) else "预热中"
    pct250_txt = f"{row['rel_mv_pct250']*100:.1f}%分位" if pd.notna(row["rel_mv_pct250"]) else "预热中"
    val_verdict = (
        "偏便宜" if pd.notna(eff_mv_pct) and eff_mv_pct < 0.40
        else ("偏贵" if pd.notna(eff_mv_pct) and eff_mv_pct >= 0.70 else "适中")
    )
    tbl.add_row(
        "微盘现在贵不贵？",
        f"{pct500_txt} ({val_verdict})",
        f"微盘中位市值相当于全市场中位股({row['mv_mkt_median']:.1f}亿)的 {row['rel_mv_ratio']*100:.1f}% | 近1年位置: {pct250_txt}",
    )

    amt_pct_txt = f"{row['amt_pct250']*100:.1f}%分位" if pd.notna(row["amt_pct250"]) else "预热中"
    crd_verdict = (
        "交投温和" if pd.notna(amt_pct) and amt_pct < 0.45
        else ("资金拥挤" if pd.notna(amt_pct) and amt_pct >= 0.75 else "热度正常")
    )
    tbl.add_row(
        "交易现在挤不挤？",
        f"{amt_pct_txt} ({crd_verdict})",
        f"近5日吸走全市场 {row['amt_share_ma5']*100:.2f}% 成交额 (体量的 {row['excess_crowding']:.2f} 倍) | 中位换手率 {row['turn_clean_median']:.2f}%",
    )

    drag_bias = row["mv_clean_median"] - row["mv_orig200_mean"]
    bias_note = f" (被烂壳股拉低 {drag_bias:.2f} 亿)" if drag_bias > 0.05 else ""
    tbl.add_row(
        "微盘股当前多大体量？",
        f"{row['mv_clean_median']:.2f} 亿元",
        f"含ST全尾部后{q_pct}%中位: {row['mv_shell_median']:.2f} 亿元 | 旧版后{cfg.universe.orig_tail_count}均值: {row['mv_orig200_mean']:.2f} 亿元{bias_note}",
    )
    tbl.add_row(
        "烂壳股在暴跌出清吗？",
        f"风险股占 {row['shell_risk_ratio']*100:.1f}%",
        f"最尾部含 ST股 {int(row['shell_st_count'])} 只 + <{cfg.universe.clean_min_price:.2f}元股 {int(row['shell_lowprice_count'])} 只 | 正常微盘比含ST池高出 {row['st_spread']*100:.1f}%",
    )
    console.print()
    console.print(tbl)


def _run_calc_and_export(
    storage: Storage,
    cfg: AppConfig,
    console: Console,
    open_browser: bool = False,
) -> Path:
    console.print("[cyan]正在运行双轨微盘指标计算引擎（总市值 & 流通市值双口径）...[/cyan]")
    indicators = calculate_all_indicators(storage, cfg)
    csv_files = export_csv_reports(storage, cfg, indicators)
    html_path = build_html_dashboard(storage, cfg, indicators)

    _print_latest_summary(console, cfg, indicators)

    lines = [f"[bold green]交互式看板 HTML:[/bold green] {html_path}"]
    for k, p in csv_files.items():
        lines.append(f"[dim]数据报表 ({k}):[/dim] {p}")
    console.print(Panel("\n".join(lines), title="产出文件清单", border_style="green"))

    if open_browser:
        webbrowser.open(html_path.as_uri())
    return html_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="A股微盘拥挤度与壳价值双轨监控工具（纯免费开源接口驱动）"
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="自定义 config.toml 路径（默认使用项目根目录 config.toml）",
    )

    sub = parser.add_subparsers(dest="command")

    p_up = sub.add_parser("update", help="同步最新全市场数据、重算指标并生成 HTML 看板与 CSV")
    p_up.add_argument("--open", action="store_true", help="生成完成后自动在浏览器打开 HTML 看板")
    p_up.add_argument("--skip-snapshot", action="store_true", help="跳过 AkShare 当日实时截面拉取")
    p_up.add_argument("--workers", type=int, default=None, help="覆盖 Baostock 并发进程数 (1-4)")
    p_up.add_argument("--start-date", type=str, default=None, help="覆盖历史同步起点 YYYY-MM-DD")
    p_up.add_argument(
        "--provider",
        choices=["auto", "tencent", "baostock"],
        default=None,
        help="指定历史日线数据源通道（默认 auto）",
    )

    p_calc = sub.add_parser("calc", help="仅基于本地已有 DuckDB 数据离线重算指标并生成看板")
    p_calc.add_argument("--quantile", type=float, default=None, help="覆盖尾部动态分位数（如 0.04 或 0.05）")
    p_calc.add_argument("--min-price", type=float, default=None, help="覆盖纯净池最低股价过滤线（默认 1.50 元）")
    p_calc.add_argument("--mv-type", choices=["total", "circ"], default=None, help="默认展示市值口径")
    p_calc.add_argument("--open", action="store_true", help="生成完成后自动打开 HTML 看板")

    sub.add_parser("status", help="查看本地 DuckDB 数据库状态与覆盖区间")
    return parser


def main() -> int:
    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    console = Console()
    parser = build_parser()
    args = parser.parse_args()
    cmd = args.command or "update"

    cfg = load_config(args.config)
    storage = Storage(cfg.data.db_path)

    if cmd == "status":
        stats = storage.get_summary_stats()
        if not stats.get("exists"):
            console.print(f"[yellow]本地数据库尚未初始化: {cfg.data.db_path}[/yellow]")
            console.print("请运行 [bold]python run.py update[/bold] 初始化建库。")
            return 0
        tbl = Table(title="本地 DuckDB 仓库状态", show_header=True, header_style="bold cyan")
        tbl.add_column("项目")
        tbl.add_column("状态值")
        tbl.add_row("数据库路径", str(stats["db_path"]))
        tbl.add_row("收录沪深A股总数（含历史退市）", f"{stats['securities_count']:,} 只")
        tbl.add_row("日线总记录数", f"{stats['bars_count']:,} 行")
        tbl.add_row(
            "行情覆盖区间",
            f"{stats['min_bar_date']} ~ {stats['max_bar_date']} (共 {stats['trading_days_count']} 个交易日)",
        )
        tbl.add_row(
            "已计算指标区间",
            f"{stats['min_ind_date']} ~ {stats['max_ind_date']} (共 {stats['indicator_days']} 个交易日)",
        )
        console.print(tbl)
        return 0

    if cmd == "update":
        if getattr(args, "workers", None):
            cfg.sync.baostock_workers = max(1, min(4, args.workers))
        if getattr(args, "start_date", None):
            cfg.data.start_date = args.start_date
        if getattr(args, "provider", None):
            cfg.sync.history_provider = args.provider
        storage.init_schema()
        sync_market_data(
            storage,
            cfg,
            console=console,
            skip_snapshot=bool(getattr(args, "skip_snapshot", False)),
        )
        _run_calc_and_export(
            storage,
            cfg,
            console=console,
            open_browser=bool(getattr(args, "open", False)),
        )
        return 0

    if cmd == "calc":
        if not cfg.data.db_path.exists():
            console.print("[red]错误：本地数据库尚不存在，请先运行 `python run.py update`。[/red]")
            return 1
        if args.quantile is not None:
            cfg.universe.tail_quantile = args.quantile
        if args.min_price is not None:
            cfg.universe.clean_min_price = args.min_price
        if args.mv_type is not None:
            cfg.universe.default_mv_type = args.mv_type
        _run_calc_and_export(
            storage,
            cfg,
            console=console,
            open_browser=bool(args.open),
        )
        return 0

    parser.print_help()
    return 1
