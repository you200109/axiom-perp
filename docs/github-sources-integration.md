# GitHub 开源资源集成：SMC / 回测 / 风控候选调研与落地

本文档记录对 GitHub 高星 SMC（Smart Money Concepts）、回测框架、风控/统计工具的调研、选型与集成结果。

> 取证方式：`api.github.com/repos/{owner}/{repo}`（Python + httpx 公开 REST，带 User-Agent，2027-01-01 抓取）。
> Stars 为抓取时刻值；许可证为 GitHub API 的 `license.spdx_id`。

---

## 1. 候选排名表（≥8 个，已取证）

| 排名 | 项目 | Stars | 许可证 | 最后推送 | 适配度 | 状态 |
|---:|---|---:|---|---|---|---|
| 1 | [joshyattridge/smart-money-concepts](https://github.com/joshyattridge/smart-money-concepts) | 2388 | **MIT** | 2026-04-03 | ★★★★★ SMC 核心 | ✅ **已集成** |
| 2 | [ranaroussi/quantstats](https://github.com/ranaroussi/quantstats) | 8197 | **Apache-2.0** | 2026-11-02 | ★★★★☆ 策略统计 | ✅ **已装进 .venv** |
| 3 | [ccxt/ccxt](https://github.com/ccxt/ccxt) | 45452 | **MIT** | 2026-12-31 | ★★★★★ 交易所接口 | ✅ 已在项目依赖 |
| 4 | [mementum/backtrader](https://github.com/mementum/backtrader) | 23999 | **GPL-3.0** | 2024-08-19 | ★★★☆☆ 事件驱动回测 | ⚠ 许可证传染（GPL） |
| 5 | [TA-Lib/ta-lib-python](https://github.com/TA-Lib/ta-lib-python) | 12599 | **BSD-2-Clause** | 2026-12-30 | ★★★★☆ 技术分析 | 📦 可选（需预编译二进制） |
| 6 | [polakowo/vectorbt](https://github.com/polakowo/vectorbt) | 10391 | NOASSERTION（Apache-2.0 + Commons Clause，需人工核实） | 2026-12-28 | ★★★★☆ 向量化回测 | 📦 可选 |
| 7 | [kernc/backtesting.py](https://github.com/kernc/backtesting.py) | 9589 | **AGPL-3.0** | 2026-08-05 | ★★★☆☆ 回测可视化 | ⚠ 许可证传染（AGPL） |
| 8 | [gbeced/pyalgotrade](https://github.com/gbeced/pyalgotrade) | 4682 | NOASSERTION（归档） | 2026-11-13 | ★★★☆☆ 事件驱动回测 | 📦 已归档，不推荐 |
| 9 | [xgboosted/pandas-ta-classic](https://github.com/xgboosted/pandas-ta-classic) | 513 | **MIT** | 2026-12-25 | ★★★★☆ 技术指标 | 📦 可选 |
| 10 | [Prasad1612/smart-money-concept](https://github.com/Prasad1612/smart-money-concept) | 73 | 无 LICENSE | 2025-09-19 | ★★★☆☆ SMC 轻量实现 | 📦 无许可证，不宜直接集成 |

**许可证筛选结论**：
- 宽松可商用（MIT / Apache-2.0 / BSD-2-Clause）：smart-money-concepts、quantstats、ccxt、pandas-ta-classic、ta-lib-python。
- 传染性许可证（GPL-3.0 / AGPL-3.0）：backtrader、backtesting.py — **不引入**。
- NOASSERTION / 无 LICENSE：vectorbt、pyalgotrade、smart-money-concept — 需人工确认条款后再考虑。

---

## 2. 融合计划

### 2.1 已落地模块（全部为新建文件，未改动共享文件）

| 模块 | 路径 | 功能 | 来源 |
|---|---|---|---|
| `community_smc.py` | `src/axiom_perp/analysis/` | `smartmoneyconcepts` 库适配层：`run_library()`、`library_swings()`、`library_structure()`、`library_fvgs()`、`library_order_blocks()`、`library_liquidity()`、`compare_with_library()` | smart-money-concepts |
| `community_detector.py` | `src/axiom_perp/analysis/` | **因果移植检测器**（单遍逐根）：swings、BOS/CHoCH、FVG/IFVG 生命周期、订单块、流动性池与扫盘、回撤/OTE、`cm_ifvg`/`cm_smc`/`cm_pb` 信号 | 基于库的算法重写为因果版 |
| `community_backtest.py` | `src/axiom_perp/analysis/` | 社区信号回测集成：`CommunityBacktestEngine`、`community_signals()`、`community_signal_geometry()`、`community_significance_report()` | 项目回测引擎 |
| `compare_community_smc.py` | `scripts/` | CLI 对比脚本：`fetch` / `run` / `table`；对象级 parity + 回测显著性闸门 | 自研 |

### 2.2 关键设计决策

1. **因果性优先**：`CommunityDetector` 逐根因果运行，避免库的 `shift(-1)` 与全历史向量化带来的前视偏差（库有 186–192 个可证前视结构事件，见对比报告）。
2. **对象级对照**：`detector_parity()` 验证 swings / FVG / 结构 / OB / 流动性与库的一致性；已知差异（库盲区、OB/流动性定义）记录于 `docs/community-smc-comparison.md`。
3. **显著性闸门**：候选信号需通过随机入场对照（trials=200、seed=20240101、α=0.05）方可进入实盘信号池。**本轮所有 `cm_*` 候选均未过闸**，故暂不纳入默认 `enabled_strategies`。
4. **不修改共享文件**：社区模块独立于共享 `SMCEngine`，通过 `BacktestEngine` 的临时信号源绑定复用回测逻辑（并有恢复断言）。

---

## 3. 落地内容

### 3.1 文件清单

```
src/axiom_perp/analysis/
├── community_smc.py        # 库适配层
├── community_detector.py   # 因果检测器（CommunityDetector / CommunityConfig）
└── community_backtest.py   # 回测集成（CommunityBacktestEngine / community_significance_report）

scripts/
└── compare_community_smc.py  # CLI: fetch | run | table

tests/
├── test_community_detector.py   # 30 tests
└── test_community_smc.py        # 16 tests

docs/
├── community-smc-comparison.md  # 真实 Gate 数据对比报告（由脚本生成）
├── community-smc-comparison.json
└── github-sources-integration.md  # 本文档

requirements-research.txt   # 研究依赖清单
```

### 3.2 依赖

已安装于 `.venv`（`pip list` 可见）：
- `smartmoneyconcepts==0.0.27`（MIT）
- `quantstats==0.0.86`（Apache-2.0）

其余候选及可选项见 `requirements-research.txt`（未安装，按需 `pip install -r requirements-research.txt`）。

---

## 4. 使用方法

### 4.1 库对照

```python
from axiom_perp.analysis import community_smc as lib
from axiom_perp.analysis.community_detector import CommunityDetector, CommunityConfig

candles = ...  # pd.DataFrame: ts / open / high / low / close / volume

# 库（全历史，含前视）
library = lib.run_library(candles, swing_length=3, range_percent=0.01)
swings = lib.library_swings(library)
structure = lib.library_structure(library)

# 检测器（因果）
detector = CommunityDetector(CommunityConfig())
analysis = detector.run(candles, "BTC/USDT:USDT", "15m")
# analysis.swings / .fvgs / .order_blocks / .liquidity / .structure / .signals
```

### 4.2 对比脚本

```bash
python scripts/compare_community_smc.py fetch   # 拉取 Gate 公共 REST 数据（缓存 var/community_smc/*.csv）
python scripts/compare_community_smc.py run     # 对象级 parity + 回测显著性
python scripts/compare_community_smc.py table   # 仅从 JSON 渲染 Markdown 表格
```

输出：`docs/community-smc-comparison.{json,md}`。

### 4.3 回测与显著性

```python
from axiom_perp.analysis.community_backtest import (
    community_backtest, community_significance_report, community_signals,
)
from scripts.compare_community_smc import make_request

request = make_request("BTC/USDT:USDT", "15m", 3000, ["cm_ifvg", "cm_pb"])
result = community_backtest(candles, request)
report = community_significance_report(candles, request, observed, trials=200, seed=20240101)
report["result"]["passed"]   # bool — 是否通过随机入场对照
```

---

## 5. 测试结果

```bash
pytest tests/test_community_detector.py tests/test_community_smc.py -q
# ..............................                                           [100%]
# ................                                                         [100%]
# 46 passed
```

覆盖要点：
- swings 因果性、与库一致性（允许库的前导盲区差异 `2*length-1`）
- FVG 几何与缓解一致率 100%（真实数据 4 条序列）
- 结构事件：检测器为「库非前视事件」的超集（漏报 = 0）
- OB / 流动性因果性、生命周期向前
- 信号格式、冷却、enabled 过滤、warmup
- prefix-invariance（截断未来不改变已知情）
- 回测引擎与共享引擎同信号对照、可重复性

**本轮修复的一处真实缺陷**：`pool.confirmed_index` 原本在「已有池被新 swing 追加」时被改写为 join bar，既破坏 prefix-invariance，又会挡住原确认点到 join 之间的扫盘；已改为保持创建根不变（`last_index` 记录最近一次 swing）。

---

## 6. 已知差异与局限

| 项目 | 差异 | 影响 |
|---|---|---|
| smart-money-concepts | `swing_highs_lows` 用 `shift(-n).rolling(2n)`，bars `< 2n-1` 无法标记 | 检测器可标记，首根枢轴可能不同（计数 ±1） |
| smart-money-concepts | `retracements` 用全历史 swing + `np.roll(1)`，且不裁剪到 [0,100]（实测 −18.7…1841.7） | 回撤/OTE 带部分重合 |
| smart-money-concepts | `previous_high_low` 在日边界 `searchsorted(..., 'left')-2` off-by-one | 检测器已改为只用已收盘 UTC 日 |
| smart-money-concepts | FVG `MitigatedIndex` 混用 0 / NaN | 检测器统一 `None` |
| smart-money-concepts | 流动性 `pip_range` 用全历史区间 | 检测器改滚动窗口（`range_lookback=200`）保持因果 |
| 回测显著性 | **所有 `cm_*` 候选未通过随机对照闸门**（全样本 p 值普遍 >0.05；OOS 亦未过） | **暂不纳入实盘信号池**，仅作研究对照 |
| 共享文件 | `BacktestEngine` 仍需「可插拔信号源」以去掉临时绑定 | 见第 7 节补丁建议 |

---

## 7. 共享文件补丁建议（仅记录，未动手）

> 依据任务约束，以下涉及其他线程正在改动的共享文件，只给精确建议。

### 7.1 `backtest/engine.py` — 信号源可插拔

```python
class BacktestEngine:
    def __init__(self, signal_source: str | None = None):
        self._signal_source = signal_source  # None/"builtin" | "community"

    def run(self, candles, request):
        if self._signal_source == "community":
            from axiom_perp.analysis.community_backtest import community_signals
            signals = list(community_signals(candles, request).signals)
        else:
            signals = self._builtin_signals(candles, request)
        ...
```

### 7.2 `config/settings.json` — 新增字段（不整文件重写）

```json
{
  "signal_source": "builtin",
  "community_strategies": ["cm_ifvg", "cm_smc", "cm_pb"]
}
```

### 7.3 `risk/manager.py` — 社区信号更保守的风控映射

```python
def adjust_for_community_signal(signal):
    if signal.strategy.startswith("cm_"):
        return {"position_size_pct": 0.5, "max_leverage": 10}
    return {}
```

---

## 8. 后续工作

1. **信号优化**：调整 IFVG/OB 过滤条件与止损缓冲，目标是过显著性闸门。
2. **多周期融合**：把社区信号作为辅助确认，与内置 `SMCEngine` 信号组合。
3. **实盘对接**：先经 `PaperDesk` 模拟盘验证，再切换 `signal_source`。
4. **许可证合规**：GPL/AGPL 依赖不引入；vectorbt 等 NOASSERTION 项需人工确认条款。

---

## 9. 参考链接

- smart-money-concepts: https://github.com/joshyattridge/smart-money-concepts
- quantstats: https://github.com/ranaroussi/quantstats
- 社区对比报告: `docs/community-smc-comparison.md`
- 项目主仓库: https://github.com/you200109/axiom-perp
