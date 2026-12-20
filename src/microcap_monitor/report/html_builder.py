"""离线单文件交互式 HTML 看板生成器（零黑话直觉版：微盘温度计 + 四象限诊断 + 悬停科普气泡 + 富文本提示框）."""

from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from microcap_monitor.config import AppConfig
from microcap_monitor.db import Storage
from microcap_monitor.engine.universe import extract_tail_stocks_on_date

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ECHARTS_BUNDLE_PATH = ASSETS_DIR / "echarts.min.js"


def _clean_num(val: Any, digits: int = 4) -> float | int | None:
    if val is None:
        return None
    if isinstance(val, (bool, np.bool_)):
        return bool(val)
    if isinstance(val, (int, np.integer)):
        return int(val)
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, digits)
    except (TypeError, ValueError):
        return None


def _serialize_indicator_df(df: pd.DataFrame) -> dict[str, list]:
    if df.empty:
        return {"dates": []}
    work = df.sort_values("trade_date").reset_index(drop=True)
    dates = pd.to_datetime(work["trade_date"]).dt.strftime("%Y-%m-%d").tolist()

    def col_list(name: str, digits: int = 4) -> list:
        return [_clean_num(v, digits) for v in work[name].tolist()]

    return {
        "dates": dates,
        "valid_count": [int(v) if pd.notna(v) else 0 for v in work["valid_count"]],
        "clean_count": [int(v) if pd.notna(v) else 0 for v in work["clean_count"]],
        "tail_clean_count": [int(v) if pd.notna(v) else 0 for v in work["tail_clean_count"]],
        "tail_shell_count": [int(v) if pd.notna(v) else 0 for v in work["tail_shell_count"]],
        "mv_clean_median": col_list("mv_clean_median", 3),
        "mv_clean_mean": col_list("mv_clean_mean", 3),
        "mv_shell_median": col_list("mv_shell_median", 3),
        "mv_orig200_mean": col_list("mv_orig200_mean", 3),
        "mv_mkt_median": col_list("mv_mkt_median", 3),
        "rel_mv_ratio": col_list("rel_mv_ratio", 5),
        "rel_mv_pct250": col_list("rel_mv_pct250", 4),
        "rel_mv_pct500": col_list("rel_mv_pct500", 4),
        "amt_clean_sum": col_list("amt_clean_sum", 3),
        "amt_mkt_sum": col_list("amt_mkt_sum", 2),
        "amt_share": col_list("amt_share", 5),
        "amt_share_ma5": col_list("amt_share_ma5", 5),
        "amt_pct250": col_list("amt_pct250", 4),
        "excess_crowding": col_list("excess_crowding", 3),
        "turn_clean_median": col_list("turn_clean_median", 3),
        "shell_st_count": [int(v) if pd.notna(v) else 0 for v in work["shell_st_count"]],
        "shell_lowprice_count": [int(v) if pd.notna(v) else 0 for v in work["shell_lowprice_count"]],
        "shell_risk_ratio": col_list("shell_risk_ratio", 4),
        "st_spread": col_list("st_spread", 4),
        "regime_code": work["regime_code"].fillna("NORMAL").astype(str).tolist(),
        "regime_label": work["regime_label"].fillna("常态运行").astype(str).tolist(),
    }


def _serialize_tail_df(df: pd.DataFrame) -> list[dict]:
    if df.empty:
        return []
    rows: list[dict] = []
    for rec in df.to_dict("records"):
        rows.append(
            {
                "code": str(rec["code"]),
                "symbol": str(rec["symbol"]),
                "name": str(rec["name"]),
                "close": _clean_num(rec["close"], 2),
                "total_mv": _clean_num(rec["total_mv"], 3),
                "circ_mv": _clean_num(rec["circ_mv"], 3),
                "amount_yi": _clean_num(rec["amount_yi"], 4),
                "turn": _clean_num(rec["turn"], 2),
                "is_st": int(rec["is_st"]),
                "is_risk": bool(rec["is_risk"]),
                "shell_rn": int(rec["shell_rn"]) if pd.notna(rec["shell_rn"]) else None,
                "clean_rn": int(rec["clean_rn"]) if pd.notna(rec["clean_rn"]) else None,
                "in_tail_shell": bool(rec["in_tail_shell"]),
                "in_tail_clean": bool(rec["in_tail_clean"]),
            }
        )
    return rows


def build_html_dashboard(
    storage: Storage,
    cfg: AppConfig,
    indicators_by_mv: dict[str, pd.DataFrame],
) -> Path:
    """构建自包含单文件交互式 HTML 监控看板."""
    out_dir = cfg.data.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / "microcap_dashboard.html"

    total_df = indicators_by_mv.get("total", pd.DataFrame())
    circ_df = indicators_by_mv.get("circ", pd.DataFrame())

    if total_df.empty and circ_df.empty:
        raise RuntimeError("尚无可用指标数据，无法生成 HTML 看板。")

    ref_df = total_df if not total_df.empty else circ_df
    latest_dt = pd.to_datetime(ref_df["trade_date"].max()).date()
    default_display_start = cfg.data.display_start_date(latest_dt)

    with storage.connect(read_only=True) as conn:
        tail_total = extract_tail_stocks_on_date(conn, cfg.universe, mv_type="total")
        tail_circ = extract_tail_stocks_on_date(conn, cfg.universe, mv_type="circ")

    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "latest_trade_date": latest_dt.strftime("%Y-%m-%d"),
        "default_display_start": default_display_start,
        "config": {
            "default_mv_type": cfg.universe.default_mv_type,
            "tail_quantile": cfg.universe.tail_quantile,
            "orig_tail_count": cfg.universe.orig_tail_count,
            "clean_min_price": cfg.universe.clean_min_price,
            "min_ipo_trading_days": cfg.universe.min_ipo_trading_days,
            "short_window": cfg.signals.short_window,
            "long_window": cfg.signals.long_window,
            "overheat_mv_pct": cfg.signals.overheat_mv_pct,
            "overheat_amt_pct": cfg.signals.overheat_amt_pct,
            "freeze_mv_pct": cfg.signals.freeze_mv_pct,
            "freeze_amt_pct": cfg.signals.freeze_amt_pct,
        },
        "series": {
            "total": _serialize_indicator_df(total_df),
            "circ": _serialize_indicator_df(circ_df),
        },
        "tail_stocks": {
            "total": _serialize_tail_df(tail_total),
            "circ": _serialize_tail_df(tail_circ),
        },
    }

    payload_json = json.dumps(payload, ensure_ascii=False, allow_nan=False).replace(
        "</script", "<\\/script"
    )

    if ECHARTS_BUNDLE_PATH.exists():
        echarts_script_tag = (
            "<script>"
            + ECHARTS_BUNDLE_PATH.read_text(encoding="utf-8").replace(
                "</script", "<\\/script"
            )
            + "</script>"
        )
    else:
        echarts_script_tag = (
            '<script src="https://registry.npmmirror.com/echarts/5.5.1/files/dist/echarts.min.js"></script>'
        )

    html_content = _HTML_TEMPLATE.replace("__ECHARTS_SCRIPT__", echarts_script_tag).replace(
        "__PAYLOAD_JSON__", payload_json
    )
    html_path.write_text(html_content, encoding="utf-8")
    return html_path


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>A股微盘拥挤度与壳价值双轨监控看板</title>
__ECHARTS_SCRIPT__
<style>
  :root {
    --bg: #f1f5f9;
    --card: #ffffff;
    --border: #e2e8f0;
    --text: #0f172a;
    --muted: #64748b;
    --blue: #2563eb;
    --amber: #d97706;
    --red: #dc2626;
    --purple: #7c3aed;
    --green: #059669;
    --slate: #475569;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
    padding: 16px 20px 38px;
  }
  .container { max-width: 1480px; margin: 0 auto; }
  .header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 15px 20px;
    margin-bottom: 12px;
    box-shadow: 0 1px 2px rgba(15,23,42,0.04);
  }
  .title-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .title-wrap h1 { font-size: 20px; font-weight: 700; letter-spacing: -0.01em; }
  .guide-toggle {
    border: 1px solid #bfdbfe;
    background: #eff6ff;
    color: #1d4ed8;
    font-size: 12.5px;
    font-weight: 600;
    padding: 4px 11px;
    border-radius: 999px;
    cursor: pointer;
    transition: all 0.15s;
  }
  .guide-toggle:hover { background: #dbeafe; }
  .subtitle { font-size: 12.5px; color: var(--muted); margin-top: 3px; }

  .guide-box {
    display: none;
    background: #ffffff;
    border: 1px solid #bfdbfe;
    border-left: 4px solid var(--blue);
    border-radius: 10px;
    padding: 14px 18px;
    margin-bottom: 12px;
    box-shadow: 0 2px 6px rgba(37,99,235,0.06);
  }
  .guide-box.open { display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; }
  @media (max-width: 980px) { .guide-box.open { grid-template-columns: 1fr; } }
  .guide-item h3 { font-size: 13.5px; font-weight: 700; margin-bottom: 4px; color: #1e3a8a; }
  .guide-item p { font-size: 12.5px; color: #334155; line-height: 1.6; }

  .controls { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
  .ctrl-group {
    display: inline-flex;
    align-items: center;
    background: #f8fafc;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 3px;
    gap: 2px;
  }
  .ctrl-label { font-size: 12px; color: var(--muted); padding: 0 7px 0 6px; font-weight: 500; }
  .btn {
    border: none;
    background: transparent;
    color: var(--slate);
    font-size: 12.5px;
    font-weight: 500;
    padding: 5px 10px;
    border-radius: 6px;
    cursor: pointer;
    transition: all 0.15s;
  }
  .btn:hover { background: #e2e8f0; color: var(--text); }
  .btn.active { background: var(--blue); color: #fff; box-shadow: 0 1px 2px rgba(37,99,235,0.25); }
  .slider-wrap {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    background: #f8fafc;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 4px 10px;
    font-size: 12px;
    color: var(--slate);
  }
  .slider-wrap input[type=range] { width: 80px; accent-color: var(--red); cursor: pointer; }
  .num { font-variant-numeric: tabular-nums; font-feature-settings: "tnum"; }

  .kpi-grid {
    display: grid;
    grid-template-columns: 1.38fr repeat(4, 1fr);
    gap: 12px;
    margin-bottom: 14px;
  }
  @media (max-width: 1220px) { .kpi-grid { grid-template-columns: repeat(2, 1fr); } }
  .kpi-card {
    position: relative;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px 16px;
    box-shadow: 0 1px 2px rgba(15,23,42,0.03);
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }
  .kpi-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 6px; margin-bottom: 6px; }
  .kpi-title { font-size: 12.5px; color: var(--muted); font-weight: 600; }
  .help-icon {
    position: relative;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 17px;
    height: 17px;
    border-radius: 50%;
    background: #f1f5f9;
    color: #64748b;
    font-size: 11px;
    font-weight: 700;
    cursor: help;
    flex-shrink: 0;
  }
  .help-icon:hover { background: #dbeafe; color: #1d4ed8; }
  .help-icon .pop {
    display: none;
    position: absolute;
    right: 0;
    top: 22px;
    width: 265px;
    background: #0f172a;
    color: #f8fafc;
    font-size: 12px;
    font-weight: 400;
    line-height: 1.55;
    padding: 9px 11px;
    border-radius: 8px;
    z-index: 99;
    box-shadow: 0 6px 16px rgba(15,23,42,0.22);
    pointer-events: none;
  }
  .help-icon:hover .pop { display: block; }

  .kpi-hero { display: flex; align-items: baseline; flex-wrap: wrap; gap: 8px; }
  .kpi-val { font-size: 25px; font-weight: 750; color: var(--text); letter-spacing: -0.02em; }
  .kpi-pill {
    font-size: 12px;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 6px;
  }
  .pill-cold { background: #d1fae5; color: #047857; }
  .pill-cool { background: #dbeafe; color: #1d4ed8; }
  .pill-mid  { background: #f1f5f9; color: #334155; }
  .pill-warm { background: #fef3c7; color: #b45309; }
  .pill-hot  { background: #fee2e2; color: #b91c1c; }
  .pill-purp { background: #ede9fe; color: #6d28d9; }

  .kpi-sub { font-size: 12px; color: var(--muted); margin-top: 8px; line-height: 1.5; }
  .badge {
    display: inline-flex;
    align-items: center;
    font-size: 12.5px;
    font-weight: 700;
    padding: 2px 9px;
    border-radius: 999px;
  }
  .badge-OVERHEAT { background: #fee2e2; color: #b91c1c; border: 1px solid #fca5a5; }
  .badge-HIGH_HOLD { background: #fef3c7; color: #b45309; border: 1px solid #fcd34d; }
  .badge-SHELL_STRESS { background: #ede9fe; color: #6d28d9; border: 1px solid #c4b5fd; }
  .badge-FREEZE { background: #d1fae5; color: #047857; border: 1px solid #6ee7b7; }
  .badge-NORMAL { background: #f1f5f9; color: #334155; border: 1px solid #cbd5e1; }

  .thermo-wrap { position: relative; margin-top: 9px; }
  .thermo-track {
    width: 100%;
    height: 8px;
    border-radius: 999px;
    background: linear-gradient(90deg, #10b981 0%, #3b82f6 35%, #f59e0b 70%, #ef4444 100%);
  }
  .thermo-pin {
    position: absolute;
    top: -3px;
    width: 14px;
    height: 14px;
    border-radius: 50%;
    background: #ffffff;
    border: 3px solid #0f172a;
    transform: translateX(-50%);
    transition: left 0.25s;
    box-shadow: 0 1px 3px rgba(0,0,0,0.25);
  }
  .bar-track {
    width: 100%;
    height: 6px;
    background: #e2e8f0;
    border-radius: 999px;
    overflow: hidden;
    margin-top: 8px;
  }
  .bar-fill { height: 100%; border-radius: 999px; transition: width 0.25s; }
  .delta-up { color: #dc2626; font-weight: 600; font-size: 13px; }
  .delta-down { color: #059669; font-weight: 600; font-size: 13px; }

  .charts-panel {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px 16px 10px;
    margin-bottom: 16px;
    box-shadow: 0 1px 2px rgba(15,23,42,0.03);
  }
  .band-legend {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 14px;
    padding: 6px 12px;
    margin-bottom: 6px;
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 8px;
    font-size: 12px;
    color: #334155;
  }
  .band-item { display: inline-flex; align-items: center; gap: 6px; }
  .band-swatch { width: 14px; height: 11px; border-radius: 3px; display: inline-block; }

  .chart-box { width: 100%; }
  #chart1 { height: 345px; }
  #chart2 { height: 245px; margin-top: 6px; }
  #chart3 { height: 245px; margin-top: 6px; }
  #chart4 { height: 255px; margin-top: 6px; }
  .chart-divider { height: 1px; background: #f1f5f9; margin: 4px 0; }

  .table-panel {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px 20px;
    box-shadow: 0 1px 2px rgba(15,23,42,0.03);
  }
  .table-header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    margin-bottom: 12px;
  }
  .table-header h2 { font-size: 16px; font-weight: 700; }
  .search-input {
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 5px 11px;
    font-size: 13px;
    outline: none;
    width: 210px;
  }
  .search-input:focus { border-color: var(--blue); }
  .table-scroll { max-height: 440px; overflow-y: auto; border: 1px solid var(--border); border-radius: 8px; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  thead th {
    position: sticky;
    top: 0;
    background: #f8fafc;
    color: var(--slate);
    font-weight: 600;
    text-align: left;
    padding: 9px 12px;
    border-bottom: 1px solid var(--border);
    cursor: pointer;
    user-select: none;
  }
  thead th:hover { background: #e2e8f0; }
  tbody td { padding: 8px 12px; border-bottom: 1px solid #f1f5f9; }
  tbody tr:hover { background: #f8fafc; }
  .tag {
    display: inline-block;
    font-size: 11px;
    font-weight: 600;
    padding: 1px 7px;
    border-radius: 4px;
    margin-right: 4px;
  }
  .tag-clean { background: #dbeafe; color: #1d4ed8; }
  .tag-st { background: #fee2e2; color: #b91c1c; }
  .tag-low { background: #fef3c7; color: #b45309; }
  .footer-disclaimer {
    margin-top: 16px;
    padding: 12px 16px;
    border-radius: 10px;
    background: #f8fafc;
    border: 1px solid var(--border);
    color: var(--muted);
    font-size: 12px;
    line-height: 1.6;
  }
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <div class="title-wrap">
      <div class="title-row">
        <h1>A股微盘拥挤度与壳价值双轨监控看板</h1>
        <button class="guide-toggle" id="guideBtn">📖 30秒读图指南</button>
      </div>
      <div class="subtitle" id="headerMeta">正在加载本地指标数据...</div>
    </div>
    <div class="controls">
      <div class="ctrl-group" id="mvTypeGroup">
        <span class="ctrl-label">市值口径</span>
        <button class="btn" data-mv="total">总市值</button>
        <button class="btn" data-mv="circ">流通市值</button>
      </div>
      <div class="ctrl-group" id="winGroup">
        <span class="ctrl-label">估值参考窗口</span>
        <button class="btn active" data-win="500">过去2年(500日)</button>
        <button class="btn" data-win="250">过去1年(250日)</button>
      </div>
      <div class="ctrl-group" id="rangeGroup">
        <span class="ctrl-label">时间跨度</span>
        <button class="btn" data-range="1y">近1年</button>
        <button class="btn active" data-range="3y">近3年</button>
        <button class="btn" data-range="all">全部区间</button>
      </div>
      <div class="slider-wrap">
        <span>过热警戒线</span>
        <input type="range" id="thSlider" min="75" max="95" step="1" value="85">
        <strong class="num" id="thVal">85%</strong>
      </div>
    </div>
  </div>

  <div class="guide-box" id="guideBox">
    <div class="guide-item">
      <h3>1. 什么时候该警惕微盘股回撤？</h3>
      <p>重点看图1的<strong>红色阴影带（过热共振）</strong>：当“微盘贵不贵（图2分位）”和“交易挤不挤（图3分位）”同时冲上 <strong>85%以上</strong> 时，说明微盘股不仅相对大盘偏贵，而且短线投机资金扎堆（例如 2024年1月中下旬踩踏前夕），往往是高风险区。</p>
    </div>
    <div class="guide-item">
      <h3>2. 为什么要拆开“纯净微盘”和“含ST全尾部”？</h3>
      <p>传统“最小200只市值均值”把大量快退市的 <code>*ST</code> 和1元股混在里面。每年1—4月年报退市季，烂壳股暴跌会把旧指标砸出深坑（图1<strong>紫色阴影</strong>与图4裂口冲高）——此时只是垃圾股在计价退市，<strong>切忌误以为正常小盘股跌透了去盲目抄底</strong>。</p>
    </div>
    <div class="guide-item">
      <h3>3. 日常没有极端红绿信号时怎么看？</h3>
      <p>看左上角第一张卡片的<strong>0~100°C 微盘综合热度计</strong>与<strong>四象限位置</strong>：<code>&lt;20°C</code> 为恐慌出清后的冰点赔率区（绿色阴影）；<code>20~40°C</code> 温和偏冷；<code>40~65°C</code> 适中；<code>65~80°C</code> 偏热；<code>&ge;80°C</code> 进入高热警戒区。</p>
    </div>
  </div>

  <div class="kpi-grid">
    <div class="kpi-card">
      <div class="kpi-top">
        <span class="kpi-title">微盘综合热度计 (0~100°C) & 预警结论</span>
        <span class="help-icon">?<span class="pop">由 55% 的“相对估值分位”与 45% 的“成交拥挤分位”合成 0~100°C 温度。即使在常态区间，也能一眼分辨当前偏冷还是偏热。</span></span>
      </div>
      <div class="kpi-hero">
        <span class="kpi-val num" id="kpiTempVal">--</span>
        <span class="kpi-pill pill-mid" id="kpiTempBand">--</span>
        <span id="kpiRegimeBadge" class="badge badge-NORMAL">--</span>
      </div>
      <div class="thermo-wrap">
        <div class="thermo-track"></div>
        <div class="thermo-pin" id="kpiThermoPin" style="left:50%"></div>
      </div>
      <div class="kpi-sub" id="kpiRegimeDesc">--</div>
    </div>

    <div class="kpi-card">
      <div class="kpi-top">
        <span class="kpi-title">微盘贵不贵？(剥离大盘后的历史位置)</span>
        <span class="help-icon">?<span class="pop">用“微盘中位市值 ÷ 全市场中位市值”消除牛熊市普涨普跌影响，再看当前比值在过去2年（500个交易日）里排第几百分位。分位越高代表微盘相对大盘越贵。</span></span>
      </div>
      <div class="kpi-hero">
        <span class="kpi-val num" id="kpiRelPct">--</span>
        <span class="kpi-pill pill-mid" id="kpiRelTag">--</span>
      </div>
      <div class="bar-track"><div class="bar-fill" id="kpiRelBar" style="width:0%"></div></div>
      <div class="kpi-sub num" id="kpiRelSub">--</div>
    </div>

    <div class="kpi-card">
      <div class="kpi-top">
        <span class="kpi-title">交易挤不挤？(微盘资金扎堆位置)</span>
        <span class="help-icon">?<span class="pop">统计这批微盘股吸走了全市场多少比例的成交资金（取5日均值平滑），再看在过去1年（250日）排第几百分位。超过85%说明短线筹码博弈高度拥挤。</span></span>
      </div>
      <div class="kpi-hero">
        <span class="kpi-val num" id="kpiAmtPct">--</span>
        <span class="kpi-pill pill-mid" id="kpiAmtTag">--</span>
      </div>
      <div class="bar-track"><div class="bar-fill" id="kpiAmtBar" style="width:0%"></div></div>
      <div class="kpi-sub num" id="kpiAmtSub">--</div>
    </div>

    <div class="kpi-card">
      <div class="kpi-top">
        <span class="kpi-title" id="kpiMvTitle">微盘股当前多大？(纯净后5%中位数)</span>
        <span class="help-icon">?<span class="pop">剔除北交所、停牌、次新、退市整理期、ST股及低于1.5元面值退市高危股后，市值排名最后5%的正常小微盘股中位数。对比旧版后200均值可看出垃圾股造成的失真幅度。</span></span>
      </div>
      <div class="kpi-hero" id="kpiCleanMv">--</div>
      <div class="kpi-sub num" id="kpiMvCompare">--</div>
    </div>

    <div class="kpi-card">
      <div class="kpi-top">
        <span class="kpi-title">烂壳股在出清吗？(退市风险隔离监控)</span>
        <span class="help-icon">?<span class="pop">监控全市场最尾部5%股票里有多少是ST或低于1.5元的准退市股，以及正常微盘比含ST池贵出多少（裂口）。裂口急剧拉大时代表垃圾壳正在暴跌出清。</span></span>
      </div>
      <div class="kpi-hero">
        <span class="kpi-val num" id="kpiShellRisk">--</span>
        <span class="kpi-pill pill-mid" id="kpiShellTag">--</span>
      </div>
      <div class="kpi-sub num" id="kpiShellSub">--</div>
    </div>
  </div>

  <div class="charts-panel">
    <div class="band-legend">
      <strong>图1 背景预警色带说明：</strong>
      <span class="band-item"><span class="band-swatch" style="background:rgba(239,68,68,0.25);border:1px solid #ef4444"></span>红色带 = 过热共振高危区（估值分位与成交拥挤分位双双超警戒线）</span>
      <span class="band-item"><span class="band-swatch" style="background:rgba(124,58,237,0.22);border:1px solid #7c3aed"></span>紫色带 = 垃圾壳退市出清冲击（ST与低价壳剧烈跑输，防旧指标抄底陷阱）</span>
      <span class="band-item"><span class="band-swatch" style="background:rgba(16,185,129,0.25);border:1px solid #10b981"></span>绿色带 = 微盘冰点赔率区（估值与成交热度双双回落至历史低谷）</span>
    </div>
    <div id="chart1" class="chart-box"></div>
    <div class="chart-divider"></div>
    <div id="chart2" class="chart-box"></div>
    <div class="chart-divider"></div>
    <div id="chart3" class="chart-box"></div>
    <div class="chart-divider"></div>
    <div id="chart4" class="chart-box"></div>
  </div>

  <div class="table-panel">
    <div class="table-header">
      <div>
        <h2 id="tableTitle">最新一期尾部样本明细核查表</h2>
        <div class="subtitle" id="tableSummary">--</div>
      </div>
      <div class="controls">
        <div class="ctrl-group" id="poolFilterGroup">
          <button class="btn active" data-pool="all">全部尾部标的</button>
          <button class="btn" data-pool="clean">仅看纯净微盘池</button>
          <button class="btn" data-pool="risk">仅看被隔离的ST/低价股</button>
        </div>
        <input type="text" id="stockSearch" class="search-input" placeholder="输入代码或简称筛选...">
      </div>
    </div>
    <div class="table-scroll">
      <table>
        <thead>
          <tr>
            <th data-sort="code">代码</th>
            <th data-sort="name">简称</th>
            <th>样本池归属与隔离原因</th>
            <th data-sort="close">收盘价(元)</th>
            <th data-sort="total_mv">总市值(亿)</th>
            <th data-sort="circ_mv">流通市值(亿)</th>
            <th data-sort="amount_yi">成交额(亿)</th>
            <th data-sort="turn">换手率(%)</th>
            <th data-sort="clean_rn">纯净池排名</th>
            <th data-sort="shell_rn">全尾部排名</th>
          </tr>
        </thead>
        <tbody id="tailTableBody"></tbody>
      </table>
    </div>
  </div>

  <div class="footer-disclaimer">
    <strong>风险提示与免责声明：</strong>本看板及配套导出数据由开源工具 <code>ashare-microcap-monitor</code> 基于公开免费行情接口自动统计生成，仅供量化指标方法论研究与市场历史结构观察参考，<strong>不构成任何证券投资建议、择时信号或收益承诺</strong>。免费公开数据源在极端行情、股本变动或历史简称还原上可能存在延迟或误差，使用者应独立核实并自行承担全部投资风险。图表渲染基于 Apache ECharts (Apache-2.0)。
  </div>
</div>

<script>
const PAYLOAD = __PAYLOAD_JSON__;

const state = {
  mvType: PAYLOAD.config.default_mv_type || 'total',
  pctWin: 500,
  rangeMode: '3y',
  overheatTh: Math.round((PAYLOAD.config.overheat_mv_pct || 0.85) * 100),
  poolFilter: 'all',
  searchQuery: '',
  sortCol: 'total_mv',
  sortAsc: true
};

const fmt = (v, d = 2) => (v === null || v === undefined || Number.isNaN(v)) ? '--' : Number(v).toFixed(d);
const fmtPct = (v, d = 1) => (v === null || v === undefined || Number.isNaN(v)) ? '--' : (Number(v) * 100).toFixed(d) + '%';

const c1 = echarts.init(document.getElementById('chart1'));
const c2 = echarts.init(document.getElementById('chart2'));
const c3 = echarts.init(document.getElementById('chart3'));
const c4 = echarts.init(document.getElementById('chart4'));
echarts.connect([c1, c2, c3, c4]);
window.addEventListener('resize', () => { c1.resize(); c2.resize(); c3.resize(); c4.resize(); });

document.getElementById('guideBtn').addEventListener('click', () => {
  document.getElementById('guideBox').classList.toggle('open');
});

function calcCompositeTemp(pMv, pAmt) {
  if (pMv === null && pAmt === null) return null;
  const m = pMv !== null ? pMv : 0.5;
  const a = pAmt !== null ? pAmt : 0.5;
  return +((0.55 * m + 0.45 * a) * 100).toFixed(1);
}

function getTempBandInfo(temp) {
  if (temp === null) return ['预热中', 'pill-mid'];
  if (temp < 20) return ['冰点区', 'pill-cold'];
  if (temp < 40) return ['温和偏冷', 'pill-cool'];
  if (temp < 65) return ['热度适中', 'pill-mid'];
  if (temp < 80) return ['交投偏热', 'pill-warm'];
  return ['高热警戒', 'pill-hot'];
}

function getValuationTag(pMv, thDec) {
  if (pMv === null) return ['预热中', 'pill-mid'];
  if (pMv <= 0.20) return ['显著偏便宜', 'pill-cold'];
  if (pMv < 0.42) return ['偏便宜', 'pill-cool'];
  if (pMv < 0.68) return ['估值适中', 'pill-mid'];
  if (pMv < thDec) return ['估值偏贵', 'pill-warm'];
  return ['极贵警戒', 'pill-hot'];
}

function getCrowdingTag(pAmt, thDec) {
  if (pAmt === null) return ['预热中', 'pill-mid'];
  if (pAmt <= 0.20) return ['交投冷清', 'pill-cold'];
  if (pAmt < 0.42) return ['交投温和', 'pill-cool'];
  if (pAmt < 0.68) return ['热度正常', 'pill-mid'];
  if (pAmt < thDec) return ['资金活跃', 'pill-warm'];
  return ['极度拥挤', 'pill-hot'];
}

function getQuadrantSentence(pMv, pAmt, rCode) {
  if (rCode === 'OVERHEAT') return '【偏贵 + 交易极度拥挤】估值与成交热度双双越过警戒线，警惕抱团松动回撤';
  if (rCode === 'SHELL_STRESS') return '【垃圾壳集中出清期】ST与破面值高危股大幅跑输正常微盘，勿看旧指标盲目接飞刀';
  if (rCode === 'FREEZE') return '【显著低估 + 交投冰点】恐慌盘与拥挤筹码释放较为充分，处于高赔率观察区';
  if (pMv === null || pAmt === null) return '历史滚动窗口预热中';
  const exp = pMv >= 0.55;
  const crd = pAmt >= 0.55;
  if (!exp && !crd) return '四象限：【估值偏低 + 交投温和】微盘股性价比尚可，无短线投机拥挤迹象';
  if (!exp && crd)  return '四象限：【估值偏低 + 放量回暖】微盘位置不高但资金活跃度显著回升';
  if (exp && !crd)  return '四象限：【估值偏高 + 锁仓慢涨】市值水位偏高但尚未巨量换手，留意后续放量滞涨';
  return '四象限：【估值偏高 + 资金活跃】热度正在向警戒区靠拢，注意控制追高节奏';
}

const REGIME_SHORT = {
  OVERHEAT: '过热共振预警',
  HIGH_HOLD: '高位抱团钝化',
  SHELL_STRESS: '退市出清冲击',
  FREEZE: '微盘冰点赔率区',
  NORMAL: '常态运行'
};

const REGIME_COLOR_HEX = {
  OVERHEAT: '#dc2626',
  HIGH_HOLD: '#d97706',
  SHELL_STRESS: '#7c3aed',
  FREEZE: '#059669',
  NORMAL: '#475569'
};

function computeDynamicSeries(s, pctArr, thDec) {
  const freezeMv = PAYLOAD.config.freeze_mv_pct || 0.15;
  const freezeAmt = PAYLOAD.config.freeze_amt_pct || 0.20;
  const n = s.dates.length;
  const regimes = new Array(n);
  const temps = new Array(n);
  for (let i = 0; i < n; i++) {
    const pMv = pctArr[i] !== null ? pctArr[i] : s.rel_mv_pct250[i];
    const pAmt = s.amt_pct250[i];
    temps[i] = calcCompositeTemp(pMv, pAmt);
    const origCode = s.regime_code[i];
    if (pMv !== null && pAmt !== null && pMv >= thDec && pAmt >= thDec) {
      regimes[i] = 'OVERHEAT';
    } else if (origCode === 'SHELL_STRESS') {
      regimes[i] = 'SHELL_STRESS';
    } else if (pMv !== null && pMv >= thDec) {
      regimes[i] = 'HIGH_HOLD';
    } else if (pMv !== null && pAmt !== null && pMv <= freezeMv && pAmt <= freezeAmt) {
      regimes[i] = 'FREEZE';
    } else {
      regimes[i] = 'NORMAL';
    }
  }
  return { regimes, temps };
}

function buildMarkAreas(dates, regimes, targetCode, color) {
  const areas = [];
  let startIdx = -1;
  for (let i = 0; i < regimes.length; i++) {
    if (regimes[i] === targetCode) {
      if (startIdx === -1) startIdx = i;
    } else if (startIdx !== -1) {
      const endIdx = Math.min(i, dates.length - 1);
      areas.push([{ xAxis: dates[startIdx], itemStyle: { color } }, { xAxis: dates[endIdx] }]);
      startIdx = -1;
    }
  }
  if (startIdx !== -1) {
    areas.push([{ xAxis: dates[startIdx], itemStyle: { color } }, { xAxis: dates[dates.length - 1] }]);
  }
  return areas;
}

function buildMilestonePins(dates, cleanMvs) {
  const milestones = [
    { date: '2024-01-22', label: '24.01 踩踏前过热预警', color: '#dc2626' },
    { date: '2024-02-07', label: '24.02 流动性危机底', color: '#059669' },
    { date: '2024-04-16', label: '24.04 国九条壳股冲击', color: '#7c3aed' }
  ];
  const pts = [];
  milestones.forEach(m => {
    const idx = dates.indexOf(m.date);
    if (idx >= 0 && cleanMvs[idx] !== null) {
      pts.push({
        coord: [m.date, cleanMvs[idx]],
        value: m.label,
        itemStyle: { color: m.color },
        symbolSize: 10,
        symbol: 'circle',
        label: {
          show: true,
          formatter: m.label,
          position: 'top',
          fontSize: 11,
          fontWeight: 600,
          color: m.color,
          backgroundColor: 'rgba(255,255,255,0.88)',
          borderColor: m.color,
          borderWidth: 1,
          borderRadius: 4,
          padding: [2, 5]
        }
      });
    }
  });
  return pts;
}

function getZoomStartPercent(dates) {
  if (!dates.length || state.rangeMode === 'all') return 0;
  const latest = new Date(dates[dates.length - 1]);
  const years = state.rangeMode === '1y' ? 1 : 3;
  const cutoff = new Date(latest.getTime() - years * 366 * 24 * 3600 * 1000);
  const cutStr = cutoff.toISOString().slice(0, 10);
  let idx = dates.findIndex(d => d >= cutStr);
  if (idx < 0) idx = 0;
  return Math.max(0, Math.min(95, Math.round((idx / dates.length) * 100)));
}

function makeRichTooltip(regimes, temps, unitMap) {
  return {
    trigger: 'axis',
    axisPointer: { type: 'cross' },
    backgroundColor: 'rgba(15, 23, 42, 0.93)',
    borderColor: '#334155',
    textStyle: { color: '#f8fafc', fontSize: 12.5 },
    formatter: function (params) {
      if (!params || !params.length) return '';
      const idx = params[0].dataIndex;
      const dt = params[0].axisValue;
      const rCode = regimes[idx] || 'NORMAL';
      const rText = REGIME_SHORT[rCode] || '常态运行';
      const rColor = REGIME_COLOR_HEX[rCode] || '#94a3b8';
      const tVal = temps[idx] !== null ? `${temps[idx]}°C` : '--';
      let html = `<div style="margin-bottom:6px;padding-bottom:5px;border-bottom:1px solid #334155;display:flex;justify-content:space-between;gap:14px;align-items:center">
        <strong>${dt}</strong>
        <span style="background:${rColor};color:#fff;padding:1px 7px;border-radius:4px;font-size:11.5px;font-weight:600">${rText} · 热度 ${tVal}</span>
      </div>`;
      params.forEach(p => {
        if (p.value === null || p.value === undefined) return;
        const unit = unitMap[p.seriesName] || '';
        html += `<div style="display:flex;justify-content:space-between;gap:18px;line-height:1.65">
          <span>${p.marker}${p.seriesName}</span>
          <strong style="font-variant-numeric:tabular-nums">${p.value}${unit}</strong>
        </div>`;
      });
      return html;
    }
  };
}

function updateKPIs(s, pctArr, regimes, temps, thDec) {
  const idx = s.dates.length - 1;
  if (idx < 0) return;
  const prev = Math.max(0, idx - 1);
  const mvWord = state.mvType === 'total' ? '总市值' : '流通市值';
  const qPct = Math.round((PAYLOAD.config.tail_quantile || 0.05) * 100);

  document.getElementById('headerMeta').textContent =
    `最新数据：${PAYLOAD.latest_trade_date} ｜ 沪深有效A股 ${s.valid_count[idx]} 只（剔除ST与低价股后纯净池 ${s.clean_count[idx]} 只，后${qPct}%取 ${s.tail_clean_count[idx]} 只） ｜ 更新于 ${PAYLOAD.generated_at}`;

  // 卡片 1：综合热度计 + 四象限结论
  const temp = temps[idx];
  const rCode = regimes[idx];
  const [bandText, bandCls] = getTempBandInfo(temp);
  document.getElementById('kpiTempVal').textContent = temp !== null ? `${temp.toFixed(1)}°C` : '--';
  const bandEl = document.getElementById('kpiTempBand');
  bandEl.className = `kpi-pill ${bandCls}`;
  bandEl.textContent = bandText;

  const badge = document.getElementById('kpiRegimeBadge');
  badge.className = `badge badge-${rCode}`;
  badge.textContent = REGIME_SHORT[rCode] || '常态运行';

  const pinPos = temp !== null ? Math.max(2, Math.min(98, temp)) : 50;
  document.getElementById('kpiThermoPin').style.left = `${pinPos}%`;

  const pMv = pctArr[idx] !== null ? pctArr[idx] : s.rel_mv_pct250[idx];
  const pAmt = s.amt_pct250[idx];
  document.getElementById('kpiRegimeDesc').textContent = getQuadrantSentence(pMv, pAmt, rCode);

  // 卡片 2：微盘贵不贵（分位数为主角）
  const [valTag, valCls] = getValuationTag(pMv, thDec);
  document.getElementById('kpiRelPct').textContent = pMv !== null ? `${(pMv * 100).toFixed(1)}%分位` : '--';
  const relTagEl = document.getElementById('kpiRelTag');
  relTagEl.className = `kpi-pill ${valCls}`;
  relTagEl.textContent = valTag;

  const pMv100 = pMv !== null ? Math.round(pMv * 100) : 0;
  const relBar = document.getElementById('kpiRelBar');
  relBar.style.width = `${pMv100}%`;
  relBar.style.background = pMv100 >= state.overheatTh ? '#dc2626' : (pMv100 <= 20 ? '#059669' : '#2563eb');
  document.getElementById('kpiRelSub').innerHTML =
    `相当于全市场中位股(${fmt(s.mv_mkt_median[idx], 1)}亿)的 <strong>${fmtPct(s.rel_mv_ratio[idx], 1)}</strong><br>` +
    `2年分位: ${fmtPct(s.rel_mv_pct500[idx], 1)} ｜ 1年分位: ${fmtPct(s.rel_mv_pct250[idx], 1)}`;

  // 卡片 3：交易挤不挤（拥挤分位数为主角）
  const [crdTag, crdCls] = getCrowdingTag(pAmt, thDec);
  document.getElementById('kpiAmtPct').textContent = pAmt !== null ? `${(pAmt * 100).toFixed(1)}%分位` : '--';
  const amtTagEl = document.getElementById('kpiAmtTag');
  amtTagEl.className = `kpi-pill ${crdCls}`;
  amtTagEl.textContent = crdTag;

  const pAmt100 = pAmt !== null ? Math.round(pAmt * 100) : 0;
  const amtBar = document.getElementById('kpiAmtBar');
  amtBar.style.width = `${pAmt100}%`;
  amtBar.style.background = pAmt100 >= state.overheatTh ? '#dc2626' : '#d97706';
  document.getElementById('kpiAmtSub').innerHTML =
    `近5日吸走全市场 <strong>${fmtPct(s.amt_share_ma5[idx], 2)}</strong> 成交额（体量的 <strong>${fmt(s.excess_crowding[idx], 2)}倍</strong>）<br>` +
    `纯净微盘中位换手率: ${fmt(s.turn_clean_median[idx], 2)}%`;

  // 卡片 4：微盘真实市值体量对照
  document.getElementById('kpiMvTitle').textContent = `微盘股当前多大？(纯净后${qPct}%${mvWord})`;
  const cleanVal = s.mv_clean_median[idx];
  const cleanPrev = s.mv_clean_median[prev];
  const origVal = s.mv_orig200_mean[idx];
  const diffPct = (cleanVal && cleanPrev) ? ((cleanVal - cleanPrev) / cleanPrev * 100) : 0;
  const diffHtml = idx > 0
    ? `<span class="${diffPct >= 0 ? 'delta-up' : 'delta-down'}">${diffPct >= 0 ? '+' : ''}${diffPct.toFixed(2)}%</span>`
    : '';
  document.getElementById('kpiCleanMv').innerHTML =
    `<span class="kpi-val num">${fmt(cleanVal, 2)} <span style="font-size:14px;font-weight:600">亿元</span></span> ${diffHtml}`;
  const dragBias = (cleanVal && origVal) ? (cleanVal - origVal) : 0;
  document.getElementById('kpiMvCompare').innerHTML =
    `含ST后${qPct}%中位: <strong>${fmt(s.mv_shell_median[idx], 2)}亿</strong><br>` +
    `旧版后${PAYLOAD.config.orig_tail_count}均值: <strong>${fmt(origVal, 2)}亿</strong>` +
    (dragBias > 0.05 ? `（被烂壳拉低 ${dragBias.toFixed(2)}亿）` : '');

  // 卡片 5：烂壳退市出清监控
  const spVal = s.st_spread[idx] || 0;
  const rkVal = s.shell_risk_ratio[idx] || 0;
  document.getElementById('kpiShellRisk').textContent = fmtPct(rkVal, 1);
  const shellTagEl = document.getElementById('kpiShellTag');
  if (rCode === 'SHELL_STRESS' || spVal >= 0.18 || rkVal >= 0.45) {
    shellTagEl.className = 'kpi-pill pill-purp';
    shellTagEl.textContent = '壳股高压出清';
  } else if (spVal >= 0.08 || rkVal >= 0.25) {
    shellTagEl.className = 'kpi-pill pill-warm';
    shellTagEl.textContent = '好坏温和分化';
  } else {
    shellTagEl.className = 'kpi-pill pill-mid';
    shellTagEl.textContent = '尾部走势同步';
  }
  document.getElementById('kpiShellSub').innerHTML =
    `最尾部含 <strong>${s.shell_st_count[idx]}只ST</strong> + <strong>${s.shell_lowprice_count[idx]}只&lt;${PAYLOAD.config.clean_min_price}元股</strong><br>` +
    `正常微盘比含ST池高出 <strong>${fmtPct(spVal, 1)}</strong>`;
}

function renderCharts() {
  const s = PAYLOAD.series[state.mvType];
  if (!s || !s.dates || !s.dates.length) return;

  const thDec = state.overheatTh / 100.0;
  const pctArr = state.pctWin === 500 ? s.rel_mv_pct500 : s.rel_mv_pct250;
  const { regimes, temps } = computeDynamicSeries(s, pctArr, thDec);
  updateKPIs(s, pctArr, regimes, temps, thDec);

  const dates = s.dates;
  const zoomStart = getZoomStartPercent(dates);
  const mvWord = state.mvType === 'total' ? '总市值' : '流通市值';
  const qPct = Math.round((PAYLOAD.config.tail_quantile || 0.05) * 100);
  const winLabel = state.pctWin === 500 ? '过去2年(500日)' : '过去1年(250日)';

  const markAreas = [
    ...buildMarkAreas(dates, regimes, 'OVERHEAT', 'rgba(239, 68, 68, 0.14)'),
    ...buildMarkAreas(dates, regimes, 'SHELL_STRESS', 'rgba(124, 58, 237, 0.12)'),
    ...buildMarkAreas(dates, regimes, 'FREEZE', 'rgba(16, 185, 129, 0.14)')
  ];
  const milestonePins = buildMilestonePins(dates, s.mv_clean_median);
  const gridCommon = { left: 62, right: 64, top: 38, bottom: 26 };

  const s1NameClean = `正常微盘后${qPct}%中位数`;
  const s1NameShell = `含ST全尾部后${qPct}%中位数`;
  const s1NameOrig  = `旧版固定后${PAYLOAD.config.orig_tail_count}只均值`;

  c1.setOption({
    animation: false,
    title: {
      text: `1. 微盘股真实${mvWord}水位走势（正常微盘 vs 含ST全尾部 vs 旧版后${PAYLOAD.config.orig_tail_count}均值）`,
      left: 12, top: 6, textStyle: { fontSize: 13.5, fontWeight: 700, color: '#0f172a' }
    },
    tooltip: makeRichTooltip(regimes, temps, {
      [s1NameClean]: ' 亿元',
      [s1NameShell]: ' 亿元',
      [s1NameOrig]: ' 亿元'
    }),
    legend: { top: 6, right: 16, textStyle: { fontSize: 12 } },
    grid: { ...gridCommon, bottom: 28 },
    xAxis: { type: 'category', data: dates, axisLabel: { show: false } },
    yAxis: {
      type: 'value', name: '市值(亿元)', scale: true,
      splitLine: { lineStyle: { color: '#f1f5f9' } }
    },
    dataZoom: [{ type: 'inside', start: zoomStart, end: 100 }],
    series: [
      {
        name: s1NameClean,
        type: 'line',
        data: s.mv_clean_median,
        showSymbol: false,
        lineStyle: { width: 2.4, color: '#2563eb' },
        itemStyle: { color: '#2563eb' },
        markArea: { silent: true, data: markAreas },
        markPoint: { symbol: 'circle', data: milestonePins }
      },
      {
        name: s1NameShell,
        type: 'line',
        data: s.mv_shell_median,
        showSymbol: false,
        lineStyle: { width: 1.7, type: 'dashed', color: '#d97706' },
        itemStyle: { color: '#d97706' }
      },
      {
        name: s1NameOrig,
        type: 'line',
        data: s.mv_orig200_mean,
        showSymbol: false,
        lineStyle: { width: 1.4, type: 'dotted', color: '#94a3b8' },
        itemStyle: { color: '#94a3b8' }
      }
    ]
  }, true);

  const s2NamePct = `${winLabel}估值分位`;
  const s2NameRel = '微盘相当于全市场中位股比例';
  c2.setOption({
    animation: false,
    title: {
      text: `2. 微盘股贵不贵？—— 剥离大盘涨跌后的历史估值分位（红虚线=${state.overheatTh}%偏贵警戒，绿虚线=15%偏便宜）`,
      left: 12, top: 4, textStyle: { fontSize: 13.5, fontWeight: 700, color: '#0f172a' }
    },
    tooltip: makeRichTooltip(regimes, temps, {
      [s2NamePct]: '% 分位',
      [s2NameRel]: '%'
    }),
    legend: { top: 4, right: 16, textStyle: { fontSize: 12 } },
    grid: gridCommon,
    xAxis: { type: 'category', data: dates, axisLabel: { show: false } },
    yAxis: [
      { type: 'value', name: '分位数(%)', min: 0, max: 100, splitLine: { lineStyle: { color: '#f1f5f9' } } },
      { type: 'value', name: '相对比(%)', scale: true, splitLine: { show: false } }
    ],
    dataZoom: [{ type: 'inside', start: zoomStart, end: 100 }],
    series: [
      {
        name: s2NamePct,
        type: 'line',
        yAxisIndex: 0,
        data: pctArr.map(v => v === null ? null : +(v * 100).toFixed(1)),
        showSymbol: false,
        lineStyle: { width: 2.0, color: '#dc2626' },
        itemStyle: { color: '#dc2626' },
        areaStyle: { color: 'rgba(220, 38, 38, 0.07)' },
        markLine: {
          silent: true,
          symbol: 'none',
          data: [
            { yAxis: state.overheatTh, lineStyle: { color: '#dc2626', type: 'dashed' }, label: { formatter: `偏贵 ${state.overheatTh}%` } },
            { yAxis: Math.round((PAYLOAD.config.freeze_mv_pct || 0.15) * 100), lineStyle: { color: '#059669', type: 'dashed' }, label: { formatter: '便宜 15%' } }
          ]
        }
      },
      {
        name: s2NameRel,
        type: 'line',
        yAxisIndex: 1,
        data: s.rel_mv_ratio.map(v => v === null ? null : +(v * 100).toFixed(2)),
        showSymbol: false,
        lineStyle: { width: 1.5, type: 'dashed', color: '#475569' },
        itemStyle: { color: '#475569' }
      }
    ]
  }, true);

  const s3NameDay = '当日吸金占比';
  const s3NameMa5 = '5日平均吸金占比';
  const s3NamePct = '过去1年拥挤度分位';
  c3.setOption({
    animation: false,
    title: {
      text: '3. 交易挤不挤？—— 微盘股吸走全市场多少成交资金 & 拥挤度历史分位',
      left: 12, top: 4, textStyle: { fontSize: 13.5, fontWeight: 700, color: '#0f172a' }
    },
    tooltip: makeRichTooltip(regimes, temps, {
      [s3NameDay]: '%',
      [s3NameMa5]: '%',
      [s3NamePct]: '% 分位'
    }),
    legend: { top: 4, right: 16, textStyle: { fontSize: 12 } },
    grid: gridCommon,
    xAxis: { type: 'category', data: dates, axisLabel: { show: false } },
    yAxis: [
      { type: 'value', name: '成交占比(%)', scale: true, splitLine: { lineStyle: { color: '#f1f5f9' } } },
      { type: 'value', name: '拥挤分位(%)', min: 0, max: 100, splitLine: { show: false } }
    ],
    dataZoom: [{ type: 'inside', start: zoomStart, end: 100 }],
    series: [
      {
        name: s3NameDay,
        type: 'bar',
        yAxisIndex: 0,
        data: s.amt_share.map(v => v === null ? null : +(v * 100).toFixed(2)),
        itemStyle: { color: 'rgba(148, 163, 184, 0.42)' }
      },
      {
        name: s3NameMa5,
        type: 'line',
        yAxisIndex: 0,
        data: s.amt_share_ma5.map(v => v === null ? null : +(v * 100).toFixed(2)),
        showSymbol: false,
        lineStyle: { width: 2.1, color: '#d97706' },
        itemStyle: { color: '#d97706' }
      },
      {
        name: s3NamePct,
        type: 'line',
        yAxisIndex: 1,
        data: s.amt_pct250.map(v => v === null ? null : +(v * 100).toFixed(1)),
        showSymbol: false,
        lineStyle: { width: 1.6, type: 'dashed', color: '#7c3aed' },
        itemStyle: { color: '#7c3aed' },
        markLine: {
          silent: true,
          symbol: 'none',
          data: [{ yAxis: state.overheatTh, lineStyle: { color: '#dc2626', type: 'dotted' }, label: { formatter: `拥挤 ${state.overheatTh}%` } }]
        }
      }
    ]
  }, true);

  const s4NameRisk = '尾部ST与<1.5元风险股占比';
  const s4NameSpd  = '正常微盘比含ST池高出幅度(裂口)';
  c4.setOption({
    animation: false,
    title: {
      text: '4. 烂壳股在暴跌出清吗？—— 尾部ST/低价高危股浓度 & 正常微盘与含ST池市值差',
      left: 12, top: 4, textStyle: { fontSize: 13.5, fontWeight: 700, color: '#0f172a' }
    },
    tooltip: makeRichTooltip(regimes, temps, {
      [s4NameRisk]: '%',
      [s4NameSpd]: '%'
    }),
    legend: { top: 4, right: 16, textStyle: { fontSize: 12 } },
    grid: { ...gridCommon, bottom: 56 },
    xAxis: { type: 'category', data: dates },
    yAxis: [
      { type: 'value', name: '风险股占比(%)', min: 0, max: 100, splitLine: { lineStyle: { color: '#f1f5f9' } } },
      { type: 'value', name: '市值差裂口(%)', scale: true, splitLine: { show: false } }
    ],
    dataZoom: [
      { type: 'inside', start: zoomStart, end: 100 },
      { type: 'slider', height: 22, bottom: 6, start: zoomStart, end: 100 }
    ],
    series: [
      {
        name: s4NameRisk,
        type: 'line',
        yAxisIndex: 0,
        data: s.shell_risk_ratio.map(v => v === null ? null : +(v * 100).toFixed(1)),
        showSymbol: false,
        lineStyle: { width: 1.8, color: '#7c3aed' },
        itemStyle: { color: '#7c3aed' },
        areaStyle: { color: 'rgba(124, 58, 237, 0.13)' }
      },
      {
        name: s4NameSpd,
        type: 'line',
        yAxisIndex: 1,
        data: s.st_spread.map(v => v === null ? null : +(v * 100).toFixed(1)),
        showSymbol: false,
        lineStyle: { width: 1.9, color: '#e11d48' },
        itemStyle: { color: '#e11d48' }
      }
    ]
  }, true);
}

function renderTable() {
  const rows = (PAYLOAD.tail_stocks[state.mvType] || []).slice();
  const minPx = PAYLOAD.config.clean_min_price || 1.5;
  const mvWord = state.mvType === 'total' ? '总市值' : '流通市值';
  document.getElementById('tableTitle').textContent =
    `最新一期尾部样本明细核查表（${PAYLOAD.latest_trade_date} · 按${mvWord}从小到大排序）`;

  let filtered = rows.filter(r => {
    if (state.poolFilter === 'clean' && !r.in_tail_clean) return false;
    if (state.poolFilter === 'risk' && !(r.in_tail_shell && r.is_risk)) return false;
    if (state.searchQuery) {
      const q = state.searchQuery.toLowerCase();
      if (!r.code.toLowerCase().includes(q) && !r.name.toLowerCase().includes(q)) return false;
    }
    return true;
  });

  const col = state.sortCol;
  filtered.sort((a, b) => {
    const va = a[col] === null || a[col] === undefined ? 999999 : a[col];
    const vb = b[col] === null || b[col] === undefined ? 999999 : b[col];
    if (typeof va === 'string') return state.sortAsc ? va.localeCompare(vb) : vb.localeCompare(va);
    return state.sortAsc ? (va - vb) : (vb - va);
  });

  const cleanCnt = rows.filter(r => r.in_tail_clean).length;
  const riskInShell = rows.filter(r => r.in_tail_shell && r.is_risk).length;
  document.getElementById('tableSummary').textContent =
    `当前显示 ${filtered.length} 只股票（正常经营的纯净微盘池 ${cleanCnt} 只；全尾部池中被纯净池自动剔除隔离的 ST 或 <${minPx}元面退高危股共 ${riskInShell} 只）`;

  const tbody = document.getElementById('tailTableBody');
  tbody.innerHTML = filtered.map(r => {
    let tags = '';
    if (r.in_tail_clean) {
      tags += '<span class="tag tag-clean">正常纯净微盘池</span>';
    } else {
      if (r.is_st === 1) tags += '<span class="tag tag-st">已隔离: ST/*ST</span>';
      if (r.close !== null && r.close < minPx) tags += `<span class="tag tag-low">已隔离: &lt;${minPx}元面退高危</span>`;
    }
    return `<tr class="num">
      <td>${r.code}</td>
      <td><strong>${r.name}</strong></td>
      <td>${tags}</td>
      <td>${fmt(r.close, 2)}</td>
      <td><strong>${fmt(r.total_mv, 2)}</strong></td>
      <td>${fmt(r.circ_mv, 2)}</td>
      <td>${fmt(r.amount_yi, 3)}</td>
      <td>${fmt(r.turn, 2)}</td>
      <td>${r.clean_rn !== null && r.in_tail_clean ? '第 ' + r.clean_rn + ' 小' : '-'}</td>
      <td>${r.shell_rn !== null && r.in_tail_shell ? '第 ' + r.shell_rn + ' 小' : '-'}</td>
    </tr>`;
  }).join('');
}

document.querySelectorAll('#mvTypeGroup .btn').forEach(btn => {
  if (btn.dataset.mv === state.mvType) btn.classList.add('active');
  btn.addEventListener('click', () => {
    document.querySelectorAll('#mvTypeGroup .btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    state.mvType = btn.dataset.mv;
    state.sortCol = state.mvType === 'total' ? 'total_mv' : 'circ_mv';
    renderCharts();
    renderTable();
  });
});

document.querySelectorAll('#winGroup .btn').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('#winGroup .btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    state.pctWin = Number(btn.dataset.win);
    renderCharts();
  });
});

document.querySelectorAll('#rangeGroup .btn').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('#rangeGroup .btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    state.rangeMode = btn.dataset.range;
    renderCharts();
  });
});

const slider = document.getElementById('thSlider');
slider.value = state.overheatTh;
document.getElementById('thVal').textContent = state.overheatTh + '%';
slider.addEventListener('input', () => {
  state.overheatTh = Number(slider.value);
  document.getElementById('thVal').textContent = state.overheatTh + '%';
  renderCharts();
});

document.querySelectorAll('#poolFilterGroup .btn').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('#poolFilterGroup .btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    state.poolFilter = btn.dataset.pool;
    renderTable();
  });
});

document.getElementById('stockSearch').addEventListener('input', e => {
  state.searchQuery = e.target.value.trim();
  renderTable();
});

document.querySelectorAll('thead th[data-sort]').forEach(th => {
  th.addEventListener('click', () => {
    const col = th.dataset.sort;
    if (state.sortCol === col) state.sortAsc = !state.sortAsc;
    else { state.sortCol = col; state.sortAsc = true; }
    renderTable();
  });
});

renderCharts();
renderTable();
</script>
</body>
</html>
"""
