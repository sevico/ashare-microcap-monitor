"""配置加载与路径解析模块."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.toml"


@dataclass(slots=True)
class DataConfig:
    db_path: Path
    output_dir: Path
    display_years: int = 3
    warmup_trading_days: int = 120
    start_date: str = ""

    def effective_start_date(self, ref_date: date | None = None) -> str:
        """计算含滚动分位数预热缓冲的实际拉取起始日期 (YYYY-MM-DD)."""
        if self.start_date and self.start_date.strip():
            return self.start_date.strip()
        today = ref_date or date.today()
        # A股每年约242个交易日，换算日历天数并留足节假日余量
        display_cal_days = int(self.display_years * 366)
        warmup_cal_days = int(self.warmup_trading_days * 1.58)
        start = today - timedelta(days=display_cal_days + warmup_cal_days)
        return start.strftime("%Y-%m-%d")

    def display_start_date(self, latest_trade_date: date) -> str:
        """计算看板默认展示区间的起始日期."""
        start = latest_trade_date - timedelta(days=int(self.display_years * 366))
        return start.strftime("%Y-%m-%d")


@dataclass(slots=True)
class SyncConfig:
    history_provider: str = "auto"
    baostock_workers: int = 2
    tencent_workers: int = 20
    batch_commit_size: int = 80
    akshare_retries: int = 3


@dataclass(slots=True)
class UniverseConfig:
    min_ipo_trading_days: int = 20
    delist_consolidation_days: int = 15
    clean_min_price: float = 1.50
    tail_quantile: float = 0.05
    orig_tail_count: int = 200
    default_mv_type: str = "total"


@dataclass(slots=True)
class SignalsConfig:
    short_window: int = 250
    long_window: int = 500
    amt_ma_window: int = 5
    overheat_mv_pct: float = 0.85
    overheat_amt_pct: float = 0.85
    freeze_mv_pct: float = 0.15
    freeze_amt_pct: float = 0.20
    shell_stress_pct: float = 0.90
    shell_stress_delta5d: float = 0.03


@dataclass(slots=True)
class AppConfig:
    data: DataConfig
    sync: SyncConfig
    universe: UniverseConfig
    signals: SignalsConfig


def _resolve_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (base_dir / p).resolve()


def load_config(config_path: Path | str | None = None) -> AppConfig:
    """加载 TOML 配置文件并校验参数."""
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    base_dir = path.parent if path.exists() else PROJECT_ROOT
    raw: dict = {}
    if path.exists():
        with path.open("rb") as f:
            raw = tomllib.load(f)

    d_raw = raw.get("data", {})
    s_raw = raw.get("sync", {})
    u_raw = raw.get("universe", {})
    g_raw = raw.get("signals", {})

    data_cfg = DataConfig(
        db_path=_resolve_path(d_raw.get("db_path", "data/microcap.duckdb"), base_dir),
        output_dir=_resolve_path(d_raw.get("output_dir", "output"), base_dir),
        display_years=int(d_raw.get("display_years", 3)),
        warmup_trading_days=int(d_raw.get("warmup_trading_days", 520)),
        start_date=str(d_raw.get("start_date", "")),
    )
    prov = str(s_raw.get("history_provider", "auto")).lower()
    if prov not in ("auto", "tencent", "baostock"):
        prov = "auto"
    sync_cfg = SyncConfig(
        history_provider=prov,
        baostock_workers=max(1, min(4, int(s_raw.get("baostock_workers", 2)))),
        tencent_workers=max(2, min(32, int(s_raw.get("tencent_workers", 20)))),
        batch_commit_size=max(10, int(s_raw.get("batch_commit_size", 80))),
        akshare_retries=max(1, int(s_raw.get("akshare_retries", 3))),
    )
    mv_type = str(u_raw.get("default_mv_type", "total")).lower()
    if mv_type not in ("total", "circ"):
        mv_type = "total"
    tail_q = float(u_raw.get("tail_quantile", 0.05))
    if not (0.005 <= tail_q <= 0.30):
        raise ValueError(f"tail_quantile 必须在 [0.005, 0.30] 范围内，当前值: {tail_q}")

    univ_cfg = UniverseConfig(
        min_ipo_trading_days=max(0, int(u_raw.get("min_ipo_trading_days", 20))),
        delist_consolidation_days=max(0, int(u_raw.get("delist_consolidation_days", 15))),
        clean_min_price=max(0.0, float(u_raw.get("clean_min_price", 1.50))),
        tail_quantile=tail_q,
        orig_tail_count=max(10, int(u_raw.get("orig_tail_count", 200))),
        default_mv_type=mv_type,
    )
    sig_cfg = SignalsConfig(
        short_window=max(20, int(g_raw.get("short_window", 250))),
        long_window=max(40, int(g_raw.get("long_window", 500))),
        amt_ma_window=max(1, int(g_raw.get("amt_ma_window", 5))),
        overheat_mv_pct=float(g_raw.get("overheat_mv_pct", 0.85)),
        overheat_amt_pct=float(g_raw.get("overheat_amt_pct", 0.85)),
        freeze_mv_pct=float(g_raw.get("freeze_mv_pct", 0.15)),
        freeze_amt_pct=float(g_raw.get("freeze_amt_pct", 0.20)),
        shell_stress_pct=float(g_raw.get("shell_stress_pct", 0.90)),
        shell_stress_delta5d=float(g_raw.get("shell_stress_delta5d", 0.03)),
    )
    return AppConfig(data=data_cfg, sync=sync_cfg, universe=univ_cfg, signals=sig_cfg)
