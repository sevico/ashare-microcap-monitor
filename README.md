# A股微盘拥挤度与壳价值双轨监控系统 (`ashare-microcap-monitor`)

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![API Key](https://img.shields.io/badge/API%20Key-%E6%97%A0%E9%9C%80%E4%BB%BB%E4%BD%95%E4%BB%98%E8%B4%B9Token-brightgreen.svg)](#%E5%BF%AB%E9%80%9F%E5%BC%80%E5%A7%8B)
[![Storage: DuckDB](https://img.shields.io/badge/Storage-DuckDB-FFF000.svg)](https://duckdb.org/)
[![Live Demo](https://img.shields.io/badge/Live%20Demo-%E5%9C%A8%E7%BA%BF%E4%BA%A4%E4%BA%92%E7%9C%8B%E6%9D%BF-orange.svg)](https://sevico.github.io/ashare-microcap-monitor/)

> 🌐 **无需安装，直接在线体验交互式监控看板：[https://sevico.github.io/ashare-microcap-monitor/](https://sevico.github.io/ashare-microcap-monitor/)**

一个**零付费 API Key 依赖、开箱即用**的 A 股小微盘股拥挤度与壳价值监控开源工具。

针对传统“A股总市值最小 200 只股票平均市值”在**股票池大幅扩容、注册制与退市新规压低壳价值、年报季 ST/面值退市股暴跌拉偏**等场景下的严重失真问题，本项目重构了一套**双轨隔离烂壳 + 剥离大盘 Beta + 滚动经验分位 + 量能拥挤度共振**的监控体系，并一键生成**零外部 CDN 依赖的单文件离线交互式 HTML 看板**与全中文 Excel/CSV 报表。

![A股微盘拥挤度与壳价值双轨监控看板预览](docs/images/dashboard_preview.svg)

---

## 为什么传统“最小 200 只市值均值”已经失真？

| 痛点维度 | 传统“后 200 只算术均值”做法 | 本项目 (`ashare-microcap-monitor`) 改进方案 |
| :--- | :--- | :--- |
| **1. 市场扩容漂移** | 2015 年后 200 只占全市场尾部 **7%~8%**，如今 5000+ 只股票下仅占极尾部 **4%**，历史纵向不可比 | 改用有效沪深 A 股**动态后 5% 分位区间中位数**（比例可调），同时保留旧版后 200 均值作直观对照线 |
| **2. 制度与壳价值下移** | 注册制与新“国九条”退市常态化使壳价值中枢永久下移，看绝对市值找高低点易“刻舟求剑” | 采用 **250日（1年）/ 500日（2年）滚动经验分位数** 动态界定阶段性极值 |
| **3. 大盘牛熊干扰** | 牛市普涨时尾部市值被动抬升未必是微盘过热；熊市阴跌而微盘抗跌时绝对值未新高但拥挤度已爆表 | 构建**去 Beta 相对市值比**（`微盘中位市值 ÷ 全市场中位市值`），精准度量微盘相对溢价 |
| **4. ST 与准退市股污染** | 未进退市整理期的 `*ST` 与 `<1元` 面退股扎堆后 200 名，把“垃圾股退市归零”误判为“微盘跌出性价比” | **双轨拆分**：主线**纯净微盘池**剔除当日 `ST/*ST` 及 `<1.50元` 面退高危股；辅线**含ST全尾部池**专职监控壳出清裂口 |
| **5. 静态市值 ≠ 筹码拥挤** | 仅看市值水位左侧易钝化卖飞，缺乏资金交投热度确认 | 引入**微盘成交额占全市场比例 (MA5)** 的 250 日分位与超额成交倍数，合成 **0~100°C 微盘热度计**与五态共振信号 |

---

## 核心功能亮点

* **真正零门槛免费双引擎容灾**：基于 `AkShare`（腾讯高速 K 线 + 新浪交易日历）与 `Baostock` 自动切换。无需注册任何账号或购买积分，首次初始化拉取近 3.5 年全市场 5,500+ 只股票（约 440 万行日线）仅需 **约 2~3 分钟**，日常盘后增量更新仅需 **数秒**。
* **零幸存者偏差冷启动**：仓库内置沪深两市历史已退市 A 股元数据种子表（[`delisted_seed.csv`](src/microcap_monitor/assets/delisted_seed.csv)），并按交易所制度时点剔除北交所、停牌股、上市未满 20 日次新股及 15 日退市整理期标的。
* **直觉友好的单文件离线 HTML 看板**：
  * 内联打包 `Apache ECharts`，无需常驻 Web 服务、不依赖外部 CDN，双击 `output/microcap_dashboard.html` 离线秒开；
  * 左上角配备 **0~100°C 微盘综合热度表盘**、**四象限白话定性**、可折叠**《30秒读图指南》**与每张卡片的 `?` 悬停科普气泡；
  * 支持在网页端即时切换 **总市值 / 流通市值口径**、**500日 / 250日参考窗口**、拖动 **75%~95% 过热警戒线滑块**，并支持检索排序最新一期底层尾部成分股。
* **历史实盘回溯印证**：在 2023—2026 实盘序列上，模型在未做任何参数拟合的情况下，于 **`2024-01-18 ~ 2024-01-22`**（2024 年初量化微盘流动性危机前夕）自动触发红色 **`过热共振预警`**，并于 **`2024-04-24 ~ 2024-04-25`**（4 月恐慌急跌底部）识别出绿色 **`微盘冰点赔率区`**。

---

## 快速开始（支持 Windows / macOS / Linux）

### 方式一：克隆即跑（推荐）

要求本地已安装 **Python 3.11+**。

```bash
# 1. 克隆仓库并进入目录
git clone https://github.com/sevico/ashare-microcap-monitor.git
cd ashare-microcap-monitor

# 2. 创建虚拟环境并安装依赖
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\pip install -r requirements.txt
# macOS / Linux:
# .venv/bin/pip install -r requirements.txt

# 3. 一键同步历史+最新行情、计算双口径指标并在浏览器打开交互看板
# (run.py 会自动识别并挂载同级 .venv，无需手动 activate)
python run.py update --open
```

### 方式二：作为命令行包安装

```bash
pip install -e .
microcap-monitor update --open
```

### 常用子命令

```bash
# 日常收盘后一键增量更新并自动打开 HTML 看板
python run.py update --open

# 离线秒级重算（不联网，调整动态尾部比例或最低股价过滤线后重新生成看板）
python run.py calc --quantile 0.04 --min-price 1.50 --open

# 查看本地 DuckDB 数据仓库覆盖范围与行数统计
python run.py status
```

---

## 指标体系与五态预警规则

设交易日 $t$ 清洗后的沪深有效 A 股池为 $U_t$，进一步剔除当日 `ST/*ST` 与不复权收盘价 `< 1.50` 元标的得到正常经营池 $U_t^{\text{clean}}$，取其市值最小的后 $5\%$ 构成纯净微盘池 $S_t^{\text{clean}}$（保留 ST 与低价股的后 $5\%$ 记为全尾部池 $S_t^{\text{shell}}$）：

1. **去 Beta 相对市值比与估值分位**：
   $$R_t = \frac{\operatorname{Median}_{i \in S_t^{\text{clean}}}(\text{MV}_{i,t})}{\operatorname{Median}_{i \in U_t^{\text{clean}}}(\text{MV}_{i,t})}$$
   计算 $R_t$ 在过去 $500$（或 $250$）个交易日内的滚动经验分位数 $P_t^{(500)}(R)$。
2. **量能拥挤度分位**：
   计算纯净微盘池成交额占全市场比例的 5 日均值 $A_t^{\text{MA5}}$，取其过去 $250$ 个交易日的滚动分位数 $P_t^{(250)}(A^{\text{MA5}})$。
3. **微盘综合热度计（0~100°C）**：
   $$\text{Temp}_t = \left(0.55 \times P_t^{(500)}(R) + 0.45 \times P_t^{(250)}(A^{\text{MA5}})\right) \times 100$$
4. **五态共振预警判定**（阈值可在 [`config.toml`](config.toml) 中自定义）：
   * 🔴 **过热共振预警**：估值分位 $\ge 85\%$ **且** 拥挤分位 $\ge 85\%$（又贵又拥挤，警惕回撤）
   * 🟣 **退市出清冲击**：好微盘与含ST池市值差裂口（或尾部风险股占比）突破 250 日 $90\%$ 分位且 5 日显著走阔（烂壳集中计价退市，切忌看旧指标盲目接飞刀）
   * 🟠 **高位抱团钝化**：估值分位 $\ge 85\%$ **但** 拥挤分位 $< 85\%$（锁仓慢涨，留意后续放量滞涨）
   * 🟢 **微盘冰点赔率区**：估值分位 $\le 15\%$ **且** 拥挤分位 $\le 20\%$（恐慌出清较为充分）
   * ⚪ **常态运行**：其余正常波动区间（辅以四象限精细定位）

---

## 目录结构与产出物

```text
ashare-microcap-monitor/
├── config.toml                 # 参数配置（回溯年限、分位数比例、价格红线、滚动窗口与阈值）
├── pyproject.toml              # Python 打包配置与 CLI 脚本声明
├── requirements.txt            # 依赖清单
├── run.py                      # 跨平台免激活一键入口
├── src/microcap_monitor/
│   ├── cli.py                  # CLI 命令与终端白话诊断表输出
│   ├── config.py               # 配置解析与校验
│   ├── db.py                   # 本地 DuckDB 仓库与历史股本除权向量化还原
│   ├── assets/
│   │   └── delisted_seed.csv   # 内置沪深历史退市股基础目录种子（消除冷启动幸存者偏差）
│   ├── providers/
│   │   ├── tencent_hist.py     # 腾讯证券多线程高速历史 K 线与主板 ST 涨跌幅笼子识别
│   │   ├── baostock_sync.py    # Baostock 历史同步与双引擎自动路由
│   │   └── akshare_snap.py     # 盘后全市场最新截面与精确总股本锚定
│   ├── engine/
│   │   ├── universe.py         # 时点样本空间清洗、退市整理期剔除与双轨切分
│   │   ├── calculator.py       # DuckDB 向量化双口径（总市值 & 流通市值）聚合引擎
│   │   └── signals.py          # 滚动经验分位数与五态共振预警状态机
│   └── report/
│       ├── html_builder.py     # 零外部依赖单文件交互式 HTML 看板构建器
│       └── exporter.py         # 全中文表头 CSV 报表导出器（UTF-8-BOM 兼容 Excel）
└── tests/
    └── test_engine.py          # 时点过滤、10转10除权还原、冷启动种子与报表生成单元测试
```

运行后在 `output/` 目录（已由 `.gitignore` 忽略）生成：
* `output/microcap_dashboard.html`：单文件离线交互式看板
* `output/microcap_indicators_total.csv` / `microcap_indicators_circ.csv`：总市值与流通市值双口径全中文每日指标历史表
* `output/latest_tail_stocks_total.csv` / `latest_tail_stocks_circ.csv`：最新交易日尾部成分股及 ST/低价隔离原因核查表

---

## ⚠️ 风险提示与免责声明（Disclaimer）

1. 本项目所有代码、统计指标与可视化看板**仅供量化金融方法论学习、学术研究与历史市场微观结构观察参考，在任何情况下均不构成任何证券投资建议、交易择时指导或收益承诺**。
2. 本工具接入的数据均源自互联网公开免费接口（`AkShare` / `Baostock` 等）。免费公开接口在极端行情、复杂股本变动（如增发/回购/重整除权）或远期历史 ST 状态还原上可能存在延迟、缺失或统计口径差异。使用者应独立交叉核验数据准确性，并自行承担据此做出的全部决策与风险。

---

## 开源协议与致谢

本项目采用 [MIT License](LICENSE) 开源。前端离线图表渲染内联集成了 [Apache ECharts](https://echarts.apache.org/)（Apache License 2.0），详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
