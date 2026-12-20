"""核心时点过滤、除权股本还原、双轨指标与离线 HTML 导出单元测试."""

from __future__ import annotations

import site
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV_SITE = ROOT / ".venv" / "Lib" / "site-packages"
if VENV_SITE.exists():
    site.addsitedir(str(VENV_SITE))
sys.path.insert(0, str(ROOT / "src"))

import pandas as pd

from microcap_monitor.config import AppConfig, DataConfig, SignalsConfig, SyncConfig, UniverseConfig
from microcap_monitor.db import Storage
from microcap_monitor.engine.calculator import calculate_all_indicators
from microcap_monitor.engine.signals import rolling_empirical_percentile
from microcap_monitor.providers.tencent_hist import ensure_delisted_seed_loaded
from microcap_monitor.report.exporter import export_csv_reports
from microcap_monitor.report.html_builder import build_html_dashboard


class MicrocapEngineTest(unittest.TestCase):
    def test_rolling_percentile_no_lookahead(self) -> None:
        s = pd.Series([10.0, 20.0, 30.0, 40.0, 25.0])
        pct = rolling_empirical_percentile(s, window=4, min_periods=2)
        self.assertTrue(pd.isna(pct.iloc[0]))
        self.assertAlmostEqual(pct.iloc[1], 1.0)       # [10, 20] <= 20 -> 2/2
        self.assertAlmostEqual(pct.iloc[3], 1.0)       # [10, 20, 30, 40] <= 40 -> 4/4
        self.assertAlmostEqual(pct.iloc[4], 2.0 / 4.0) # [20, 30, 40, 25] <= 25 -> 2/4

    def test_end_to_end_synthetic_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = AppConfig(
                data=DataConfig(
                    db_path=tmp_dir / "test.duckdb",
                    output_dir=tmp_dir / "output",
                    display_years=1,
                    warmup_trading_days=10,
                ),
                sync=SyncConfig(),
                universe=UniverseConfig(
                    min_ipo_trading_days=5,
                    delist_consolidation_days=3,
                    clean_min_price=1.50,
                    tail_quantile=0.20,
                    orig_tail_count=10,
                    default_mv_type="total",
                ),
                signals=SignalsConfig(short_window=10, long_window=15, amt_ma_window=3),
            )
            storage = Storage(cfg.data.db_path)
            storage.init_schema()

            # 构造 20 个连续交易日
            base_dt = date(2025, 1, 2)
            dates = [(base_dt + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(20)]
            storage.upsert_calendar(
                pd.DataFrame({"trade_date": dates, "is_trading_day": [True] * len(dates)})
            )

            # 构造 60 只有效沪深A股 + 1只北交所(应剔除) + 1只刚上市次新 + 1只经历退市整理期股票
            meta_rows = []
            for idx in range(60):
                code = f"sh.600{idx:03d}" if idx < 30 else f"sz.000{idx:03d}"
                meta_rows.append(
                    {
                        "code": code,
                        "symbol": code[3:],
                        "name": f"测试股{idx}",
                        "exchange": code[:2].upper(),
                        "ipo_date": "2018-01-01",
                        "out_date": None,
                        # 第 0 号股票在第 10 天发生 10转10 (乘数2.0)，最新总股本为 2亿股
                        "latest_total_shares": 2e8 if idx == 0 else (1e8 * (1 + idx * 0.2)),
                        "delisted_total_shares": None,
                        "is_current_consol": False,
                    }
                )
            # 北交所股票（应被市场过滤剔除）
            meta_rows.append(
                {
                    "code": "bj.920001",
                    "symbol": "920001",
                    "name": "北交测试",
                    "exchange": "BJ",
                    "ipo_date": "2022-01-01",
                    "out_date": None,
                    "latest_total_shares": 0.5e8,
                    "delisted_total_shares": None,
                    "is_current_consol": False,
                }
            )
            # 退市整理股（在第 15 天摘牌，第 12,13,14 天为最后3个活跃交易日，应被剔除）
            meta_rows.append(
                {
                    "code": "sz.002999",
                    "symbol": "002999",
                    "name": "退市测试",
                    "exchange": "SZ",
                    "ipo_date": "2015-01-01",
                    "out_date": dates[15],
                    "latest_total_shares": None,
                    "delisted_total_shares": 1e8,
                    "is_current_consol": False,
                }
            )
            storage.upsert_securities_meta(pd.DataFrame(meta_rows))

            # 写入 sh.600000 在 dates[10] 的 10转10 除权事件
            storage.upsert_share_events(
                pd.DataFrame(
                    [{"code": "sh.600000", "ex_date": dates[10], "share_multiplier": 2.0}]
                )
            )

            bar_rows = []
            for d_idx, d_str in enumerate(dates):
                for idx in range(60):
                    code = f"sh.600{idx:03d}" if idx < 30 else f"sz.000{idx:03d}"
                    if idx == 0:
                        # 除权前价格 20 元 × 1亿股 = 20亿总市值；除权后价格 10 元 × 2亿股 = 20亿总市值
                        px = 20.0 if d_idx < 10 else 10.0
                        circ_sh = 1e8 if d_idx < 10 else 2e8
                    elif idx in (1, 2):
                        # ST 低价风险股
                        px = 1.20
                        circ_sh = 1e8
                    else:
                        px = 5.0 + idx * 0.3 + d_idx * 0.05
                        circ_sh = 1e8 * (1 + idx * 0.2)

                    is_st = 1 if idx in (1, 2, 3) else 0
                    vol = circ_sh * 0.02
                    amt = vol * px
                    bar_rows.append(
                        {
                            "trade_date": d_str,
                            "code": code,
                            "close": px,
                            "preclose": px,
                            "volume": vol,
                            "amount": amt,
                            "turn": 2.0,
                            "tradestatus": 1,
                            "is_st": is_st,
                            "is_delist_consol": 0,
                            "circ_mv": (px * circ_sh) / 1e8,
                            "total_mv": None,
                            "source": "baostock",
                        }
                    )
                # 退市整理股交易至 dates[14]
                if d_idx <= 14:
                    bar_rows.append(
                        {
                            "trade_date": d_str,
                            "code": "sz.002999",
                            "close": 0.80,
                            "preclose": 0.85,
                            "volume": 1e6,
                            "amount": 8e5,
                            "turn": 1.0,
                            "tradestatus": 1,
                            "is_st": 1,
                            "is_delist_consol": 0,
                            "circ_mv": 0.80,
                            "total_mv": None,
                            "source": "baostock",
                        }
                    )

            storage.upsert_daily_bars(pd.DataFrame(bar_rows))
            storage.recompute_all_total_mv()

            # 校验 10转10 股本还原：sh.600000 在除权前后总市值均应为 20.0 亿元，不发生虚高跳变
            with storage.connect(read_only=True) as conn:
                mvs = conn.execute(
                    "SELECT trade_date, total_mv FROM daily_bars WHERE code = 'sh.600000' ORDER BY trade_date"
                ).fetchall()
            self.assertAlmostEqual(mvs[0][1], 20.0, places=4)
            self.assertAlmostEqual(mvs[12][1], 20.0, places=4)

            # 校验双轨指标计算与退市整理期剔除
            results = calculate_all_indicators(storage, cfg)
            df_tot = results["total"]
            self.assertEqual(len(df_tot), 20)
            # dates[11] 时退市股尚未进入最后3天整理期 -> valid_count = 61
            # dates[12..14] 进入最后3天退市整理期被剔除 -> valid_count = 60
            self.assertEqual(int(df_tot.iloc[11]["valid_count"]), 61)
            self.assertEqual(int(df_tot.iloc[12]["valid_count"]), 60)
            self.assertEqual(int(df_tot.iloc[19]["valid_count"]), 60)
            # 纯净池应剔除 idx in (1, 2, 3) 共3只 ST/低价股 -> clean_count = 57
            self.assertEqual(int(df_tot.iloc[19]["clean_count"]), 57)
            self.assertGreater(
                df_tot.iloc[19]["mv_clean_median"], df_tot.iloc[19]["mv_shell_median"]
            )

            # 校验 CSV 中文表头与离线 HTML 看板生成
            csvs = export_csv_reports(storage, cfg, results)
            self.assertIn("indicators_total", csvs)
            cn_csv = pd.read_csv(csvs["indicators_total"])
            self.assertIn("微盘综合热度(0-100°C)", cn_csv.columns)
            self.assertIn("四象限位置", cn_csv.columns)
            self.assertIn("纯净微盘后5%市值中位数(亿元)", cn_csv.columns)

            tail_csv = pd.read_csv(csvs["tail_total"])
            self.assertIn("样本归属与隔离原因", tail_csv.columns)

            html_path = build_html_dashboard(storage, cfg, results)
            self.assertTrue(html_path.exists())
            html_txt = html_path.read_text(encoding="utf-8")
            self.assertNotIn(": NaN", html_txt)
            self.assertIn("A股微盘拥挤度与壳价值双轨监控看板", html_txt)
            self.assertIn("30秒读图指南", html_txt)
            self.assertIn("微盘综合热度计", html_txt)
            self.assertIn("风险提示与免责声明", html_txt)

    def test_cold_start_delisted_seed_loader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(Path(tmp) / "seed_test.duckdb")
            storage.init_schema()
            loaded = ensure_delisted_seed_loaded(storage)
            self.assertGreaterEqual(loaded, 300)
            stats = storage.get_summary_stats()
            self.assertEqual(stats["securities_count"], loaded)


if __name__ == "__main__":
    unittest.main()
