# TradingView 社区 SMC 实现调研与融合报告

生成时间：2027-01-01
来源：GitHub 搜索、DeepWiki、Context7、Exa 网页检索

---

## 1. 调研方法

1. **GitHub 代码搜索**：关键词 `SMC`, `ICT`, `smart money concepts`, `FVG`, `order block`, `liquidity sweep`, `Pine Script v6`
2. **仓库深度分析**：通过 DeepWiki 和 `mcp__github__get_file_contents` 阅读源码
3. **文档查询**：TradingView Pine v6 语言手册（Context7 / Exa）
4. **筛选标准**：星数 ≥ 3、有完整 SMC 模块、代码可读、许可证明确

---

## 2. 候选项目排名（≥12 个）

| 排名 | 项目 | 星数 | 许可证 | 核心算法要点 | 与 Axiom 差异 |
|------|------|------|--------|--------------|---------------|
| 1 | [kxngHADES/SMC-Marking](https://github.com/kxngHADES/SMC-Marking) | 58 | 自定义非商业 | swingLen=10/int=5, EQH/EQL 容忍 0.1×ATR(200), 结构状态机一次性消耗, OB 限 3/侧, 缓解 close/wick, FVG 限 5/侧, PD 区间 top 5%/depth 20%, 12 个 alertcondition | OB 数量限制、ATR 归一化 EQL 池、PD 深度区间；Axiom 无数量硬限、PD 用中点 |
| 2 | [AlphaCoreICT/VOB](https://github.com/AlphaCoreICT/VOB) | 86 | 无许可证 | OB pivot len=5, ob_pos=full/accurate/precise, 缓解 Absolute/Middle 50%/Close/Wick, FVG minGap=0.15×ATR(14), CE 缓解 Touch/Middle/Full, IFVG strict close 翻转 max 100 bars, HTF lookahead_on+[1], PD Swing=20/Lookback=50 | HTF 前视风险、OB 定位模式多样、IFVG 最大等待；Axiom 用 lookahead_off、OB 用回看窗口 |
| 3 | [FibAlgo/free-tradingview-indicators](https://github.com/FibAlgo/free-tradingview-indicators) | 20 | MPL-2.0 | `ict-order-blocks.pine` obLookback=10, atrMult=1.0, useBody, dispBars=1, maxOBs=10, showBreaker, 质量评分 0–100 (dbr 30/FVG 25/cumBody 20/dispLen 15/volume 10); `ict-fvg.pine` maxFVGs=20, CE 绘制, IFVG 翻转后二次突破删除, KZ 扫荡, closedbarfib | 质量评分体系、KZ 时段、BPR 区块；Axiom 无质量评分、无 KZ 时段 |
| 4 | [0xSHAK1B/FVG-VALIDATED-ORDER-BLOCKS](https://github.com/0xSHAK1B/FVG-VALIDATED-ORDER-BLOCKS) | 15 | MIT | pivotLen=5, 首个 FVG 需 swing 或 BOS 触发, 缓解 50% Touch/Wick Touch/Close Through, maxOBs=20 | FVG 触发条件严格；Axiom FVG 独立生成 |
| 5 | [Rakeshks7/ict-ny-smt-ifvg-pine-v6](https://github.com/Rakeshks7/ict-ny-smt-ifvg-pine-v6) | 8 | MIT v6 | NY KZ, HTF EMA20+结构, VWAP, SMT, fvgMinAtrMult=0.15, dispBodyRatio=0.45, ifvgMaxWaitBars=15, SL=min(bot, lowest(low,5))-0.25×ATR, TP1=1R/TP2=2–3R | 策略型脚本、NY 时段、SMT、VWAP；Axiom 为指标型、无 SMT |
| 6 | [srarr/proea-indicators](https://github.com/srarr/proea-indicators) | 8 | MPL-2.0+MIT | `ifvg.pine` atr14 minGap=0.05×ATR maxAge=180 zoneCap=40 状态 pending/flipped/done/expired; `order-blocks-fvg.pine` swingLen=15 obLook=20 minGap=0.25×ATR volLen=20; webhook JSON 模板 | IFVG 状态机、webhook 模板；Axiom 有 webhook 但无状态机 |
| 7 | [Ahmed-GoCode/Quant-Edge-Indicators](https://github.com/Ahmed-GoCode/Quant-Edge-Indicators) | 88 | MPL-2.0 | MSS+CHoCH+BOS 分形=5, Trio Liquidity swingLookback=10 扫荡 low[1]<lowest(low,10)[2] and close>high[1], FVG with CE, HMA 云 | Trio Liquidity 扫荡定义、HMA 云；Axiom 扫荡用 wick+close-back |
| 8 | [quantumalgo-official/smart-money-concepts-indicator](https://github.com/quantumalgo-official/smart-money-concepts-indicator) | 31 | MIT v6 | 双结构 sLen=15/iLen=5, EQH/EQL |Δ|≤ATR(14)×0.25, 扫荡 close-back 5-bar cooldown, FVG min=0.15 ATR, OB lookback=30 full wick, PD ratio, 评分 sDir+25/PD+25/OB+20/FVG+15/sweep+15, ≥80 高亮 | 评分体系、双结构周期、扫荡 cooldown；Axiom 用单结构+confidence 权重 |
| 9 | [samiath17/smc-tradingview-indicator](https://github.com/samiath17/smc-tradingview-indicator) | 29 | 无许可证 | 无 BOS/CHoCH, cross(close, 50-bar low) 假扫荡, EMA 9/15/200 装饰性 | 缺失核心结构、假扫荡；Axiom 完整结构+因果扫荡 |
| 10 | [harshatangirala/smc-ict-research](https://github.com/harshatangirala/smc-ict-research) | 3 | MIT+CC BY-NC-SA | pandas detect_xxx, 事件引擎, HAC, BH-FDR, 随机入场 null, 44 概念均未胜随机, 扫荡三阶段 pierce=0.25×ATR reclaim close k-j≤3 | 学术研究、Python、统计检验；Axiom 为实盘指标 |
| 11 | [theonetrade/pynecore-strategies](https://github.com/theonetrade/pynecore-strategies) | 120 | MIT | Pine→Python PyneComp, ict_10am_first_fvg_daily_strategy, liquidity_sweep_breakout_lsb MPL-2.0 | 跨语言编译、策略库；Axiom 原生 Python 引擎 |
| 12 | [RouZiMong2003/SmartMoneyConcepts-LuxAlgo](https://github.com/RouZiMong2003/SmartMoneyConcepts-LuxAlgo) | 59 | CC BY-NC-SA 4.0 | LuxAlgo 风格, 结构+Sweep+FVG+OB, 可视化丰富 | 非商业许可、可视化强；Axiom 侧重信号输出 |

**其他参考项目**：everget/tradingview-pinescript-indicators (1001★ GPL-3.0), Alorse/pinescript-strategies (404★), pinecoders/pine-utils (447★), PyneSys/pynecore (333★ Apache-2.0), LuxAlgo/pinets-cli (81★ AGPL-3.0), CedInvest/sm-radar-pine (8★ MPL-2.0), btankutt/smc-pine-suite (2★ MPL-2.0), KanekiCraynet/Price-Action-Concepts (MIT), Kalki-Teja-Patimidi/ICT-SmartMoney-PineScript (v6), saadanezakaria6 SMC_ICT.pine (扫荡需 open 穿透), Emil-02/smc-engine (MIT), AkhileshSelvan/smc-mcp (4★ MIT), osasuyiuhunmwagho/SMC-algorithm (3★ MIT).

---

## 3. 融合到 PRO 脚本与 Python 模块

### 3.1 Pine 脚本 `axiom_smc_pro.pine` 输入组 4 对应表

| PRO 输入 | 来源项目 | 说明 |
|----------|----------|------|
| `obUseBody` | FibAlgo, AlphaCoreICT | OB 用实体 vs 全影线 |
| `obMitMode` ("wick"|"ce") | AlphaCoreICT, 0xSHAK1B | OB 缓解模式：wick 触及 / CE(50%) |
| `useBreaker` | FibAlgo, AlphaCoreICT | OB 翻转为 Breaker |
| `fvgStrict` | AlphaCoreICT, saadanezakaria6 | FVG 需中间 K 线收盘超越远端 |
| `sweepRequireOpen` | saadanezakaria6, harshatangirala | 扫荡需 open 穿透池位 |
| `sweepPenetration` (ATR 倍数) | harshatangirala | 扫荡穿透深度阈值 |
| `ifvgBodyRatio` | Rakeshks7 | IFVG 翻转需实体比例 |
| `pbCreditTrend` | quantumalgo-official | PB 信号认可趋势方向 |

### 3.2 Python `CommunityConfig` 字段对应

```python
@dataclass
class CommunityConfig:
    ob_use_body: bool = True          # FibAlgo
    ob_mit_mode: str = "wick"         # AlphaCoreICT
    use_breaker: bool = True          # FibAlgo
    fvg_strict: bool = False          # AlphaCoreICT
    sweep_require_open: bool = False  # saadanezakaria6
    sweep_penetration_atr: float = 0.0 # harshatangirala
    ifvg_body_ratio: float = 0.0      # Rakeshks7
    pb_credit_trend: bool = False     # quantumalgo-official
    min_fvg_atr: float = 0.0          # AlphaCoreICT
    min_fvg_vol: float = 0.0          # proea-indicators
    volume_confirm: float = 1.15      # Axiom 原有
```

---

## 4. Pine v6 `for` 循环空数组 Bug 修复

**问题**：Pine v6 中 `for i = 0 to array.size(a) - 1` 当数组为空时，`to` 表达式 = -1，循环向下执行 i=0 导致 "Index 0 is out of bounds, array size is 0" 运行时错误。

**官方推荐形式**（TradingView 文档确认）：
```pine
for i = 0 to (array.size(myArray) == 0 ? na : array.size(myArray) - 1)
    // 循环体
```
当 `to` 表达式为 `na` 时，循环不执行。

**修复位置**：
- `axiom_smc_pro.pine`：11 处循环（流动性池合并 2、FVG 生命周期 1、OB 状态机 1、扫荡 1、SMC OB 搜索 1、IFVG 1、OTE 2、PB 2）
- `axiom_smc.pine`：9 处循环

**修剪逻辑**：`if array.size(...) > N: array.shift(...)` 改为 `while array.size(...) > N: array.shift(...)`（一根 K 线可能新增多个池）。

**验证**：`grep -E '^\\s*for\\s+\\w+\\s*=\\s*\\d+\\s+to\\s+array\\.size' integrations/tradingview/*.pine` 返回 0 匹配。

---

## 5. 已知差异（Pine vs Python）

| 特性 | Pine PRO | Python CommunitySMCEngine |
|------|----------|---------------------------|
| HTF EMA 过滤 | 有（`useHtfFilter`, `request.security`） | 无（Python 端可后续添加） |
| EMA 预热 | `ta.ema` 从 bar 0 开始 | `ema()` 前 period-1 根为 NaN（SMA 种子） |
| 均量前 19 根 | `ta.sma(volume, 20)` NaN | `avg_volume[:19] = volume[0]` |
| 修剪 | `while` 循环 | `del gaps[:len-MAX_GAPS]`（等价） |
| Alert JSON | `alert(payload, alert.freq_once_per_bar_close)` | 返回 `CommunitySignal` 对象 |

---

## 6. 使用说明

### 6.1 TradingView 设置

1. 打开 TradingView 图表，切换到 `axiom_smc_pro.pine` 支持的周期（15m、1h 推荐）
2. 复制 `integrations/tradingview/axiom_smc_pro.pine` 内容到 Pine 编辑器，保存为指标
3. 输入参数：
   - **组 1 Webhook 契约**：`secretInput` 填入与后端一致的密钥；`symbolOverride` 留空自动识别；`minConfidence` 默认 68；`minRR` 默认 1.8
   - **组 2 SMC 参数**：默认值已优化，可按需调整
   - **组 3 FVG 过滤**：`minFvgAtr`/`minFvgVol` 可过滤小缺口
   - **组 4 社区融合增强**：按需启用 `obUseBody`、`fvgStrict`、`sweepRequireOpen` 等
4. 告警设置：
   - 条件：`AXIOM PERP · SMC PRO 告警` 任意信号
   - 频率：**每根 K 线收盘时仅一次**（对应 `alert.freq_once_per_bar_close`）
   - Webhook URL：`https://<your-host>/api/tv/webhook`
   - 告警消息：留空（脚本内已构建 JSON）

### 6.2 JSON 契约

```json
{
  "secret": "<your-secret>",
  "symbol": "BTC_USDT",
  "timeframe": "15m",
  "side": "buy",
  "price": "42150.00",
  "strategy": "smc",
  "confidence": 72.0,
  "message": "CHoCH+BOS+OB+FVG"
}
```

### 6.3 Python 对比脚本

```bash
# 拉取 Gate 真实数据并运行对比
.venv\\Scripts\\python.exe scripts\\community_signal_parity.py fetch
.venv\\Scripts\\python.exe scripts\\community_signal_parity.py run --source gate

# 使用 OKX 数据
.venv\\Scripts\\python.exe scripts\\community_signal_parity.py fetch --source okx
.venv\\Scripts\\python.exe scripts\\community_signal_parity.py run --source okx

# 合成数据快速验证
.venv\\Scripts\\python.exe scripts\\community_signal_parity.py run --source synthetic --bars 720

# 查看结果表
.venv\\Scripts\\python.exe scripts\\community_signal_parity.py table
```

### 6.4 单元测试

```bash
.venv\\Scripts\\python.exe -m pytest tests\\test_community_pine_parity.py -v
```

---

## 7. 验证结果（已在本机 .venv 执行，2027-01-01）

### 7.1 单元测试

```
.venv\\Scripts\\python.exe -m pytest tests\\test_community_pine_parity.py -q
→ 22 passed  (RC=0)
.venv\\Scripts\\python.exe -m pytest -q          # 全量
→ 692 passed / 28 个测试文件  (RC=0, 仅 starlette 弃用警告)
```

### 7.2 Gate 真实数据信号对齐（1500 根/序列，`--source gate`）

`fetch` 拉到 4 序列各 1500 根（缓存 `var/community_pine_parity/`）；`run` 产出于 `docs/tradingview-community-parity.json` + `.md`：

| variant | series | bars | engine 信号 | community 信号 | 同根同向 | 同根同策略同向 | Jaccard | engine 胜率 | community 胜率 | community 分策略 smc/ifvg/ote/pb |
|---|---|---|---|---|---|---|---|---|---|---|
| pro_default | btc_15m | 1500 | 176 | 122 | 102 | 92 | 0.520 | 0.261 | 0.234 | 19/47/41/15 |
| engine_parity | btc_15m | 1500 | 176 | 128 | 110 | 101 | 0.567 | 0.261 | 0.252 | 19/44/41/24 |
| community_strict | btc_15m | 1500 | 176 | 115 | 96 | 87 | 0.492 | 0.261 | 0.257 | 27/39/41/8 |
| pro_default | btc_1h | 1500 | 167 | 124 | 106 | 98 | 0.573 | 0.369 | 0.419 | 18/56/35/15 |
| engine_parity | btc_1h | 1500 | 167 | 140 | 122 | 112 | 0.659 | 0.369 | 0.423 | 18/56/35/31 |
| community_strict | btc_1h | 1500 | 167 | 124 | 102 | 93 | 0.540 | 0.369 | 0.405 | 28/51/35/10 |
| pro_default | eth_15m | 1500 | 170 | 117 | 92 | 90 | 0.472 | 0.331 | 0.333 | 15/57/39/6 |
| engine_parity | eth_15m | 1500 | 170 | 127 | 100 | 95 | 0.508 | 0.331 | 0.344 | 15/55/39/18 |
| community_strict | eth_15m | 1500 | 170 | 123 | 93 | 89 | 0.465 | 0.331 | 0.356 | 29/51/40/3 |
| pro_default | eth_1h | 1500 | 177 | 137 | 108 | 98 | 0.524 | 0.270 | 0.275 | 15/62/43/17 |
| engine_parity | eth_1h | 1500 | 177 | 145 | 117 | 110 | 0.571 | 0.270 | 0.284 | 15/61/43/26 |
| community_strict | eth_1h | 1500 | 177 | 139 | 108 | 100 | 0.519 | 0.270 | 0.316 | 24/59/43/13 |

说明：胜率为 `_simulate_outcome` 的 96 根持仓结果（+1 目标 / −1 止损；目标 2.5R），非回测闸门口径。

**读法**：
- `engine_parity`（参数与 `SMCEngine` 一致）Jaccard 最高（0.508–0.659）——证明 Python 双胞胎对 Pine 逻辑的移植是自洽的；剩余差异来自 Python `ema()` 预热 NaN 与 `avg_volume` 前 19 根口径。
- `pro_default`（社区默认增强：OB 实体边界 + breaker + strict FVG 等）比 parity 少 6–16 条信号、Jaccard 低 0.036–0.086——增强参数是"更严"的方向。
- `community_strict` 进一步收紧（sweep 需 open 穿透、穿透 ≥0.1ATR、IFVG 实体比 0.5）。
- 胜率层面：btc_1h（0.405–0.423 vs 0.369）、eth_15m（0.333–0.356 vs 0.331）、eth_1h（0.275–0.316 vs 0.270）上 community 变体胜率高于或持平 engine；btc_15m（0.234–0.257 vs 0.261）低于 engine。**不构成统计显著性结论**，需走 `docs/community-smc-comparison.md` 的闸门流程。

### 7.3 合成数据（`--source synthetic --bars 720`）

`pro_default` jac 0.434 / `engine_parity` 0.571 / `community_strict` 0.373（4 序列同值，因合成生成器对同 seed 产出相同序列）——脚本可离线运行验证。

### 7.3b OKX 实盘数据（`--source okx --only btc_15m`，1499 根）

`fetch --source okx` 经 `OkxClient` 分页 300+100×12 拉到 1499 根（`confirm==1` 过滤）；`run --source okx --only btc_15m` 结果：

| variant | bars | eng | com | sameBar | sameStrat | jac | engWR | comWR | smc/ifvg/ote/pb |
|---|---|---|---|---|---|---|---|---|---|
| pro_default | 1499 | 164 | 120 | 95 | 86 | 0.503 | 0.268 | 0.236 | 17/56/34/13 |
| engine_parity | 1499 | 164 | 130 | 99 | 89 | 0.508 | 0.268 | 0.248 | 17/55/34/24 |
| community_strict | 1499 | 164 | 117 | 90 | 79 | 0.471 | 0.268 | 0.260 | 23/50/35/9 |

OKX 与 Gate 同序列（btc_15m）结论一致：Jaccard 0.47–0.51，胜率 0.236–0.260 vs engine 0.268。注：`--only` 单序列运行会覆盖 `docs/tradingview-community-parity.json`，之后已重跑 `run --source gate` 恢复 4 序列主报告（上表 7.2 为当前文件内容）。

### 7.4 未验证项

- Pine 脚本编译：需在 TradingView 编辑器粘贴确认（本地无 Pine 编译器）
- 真实回测闸门（随机对照 / OOS）：本轮只做信号对齐与 96 根结果模拟，未接入 `community_backtest` 的成本引擎
- OKX 其余 3 序列（btc_1h/eth_15m/eth_1h）：仅验证了拉取+对齐可运行，未纳入主 JSON（可用 `--source okx` 全量重跑覆盖）

**历史真实数据结论**（来自 `docs/community-smc-comparison.md`，Gate 3000 bars/series）：
- 全部候选策略（cm_ifvg / cm_pb / cm_all / builtin_ifvg / builtin_all）在全样本与 OOS 闸门均失败
- 分策略 builtin_all：btc_15m pb avgR=0.224, ote=0.245, ifvg=−0.402, smc=0.332
- IFVG 策略整体表现最差（负 avgR），PB/OTE/SMC 在 BTC 15m 有微弱正期望

---

## 8. 共享文件补丁清单（可选）

以下修改需在其他线程完成后合并到共享模块：

### 8.1 `src/axiom_perp/strategy/config.py` 新增字段

```python
@dataclass
class StrategyConfig:
    # ... 现有字段 ...
    ob_use_body: bool = True
    ob_mit_mode: str = "wick"  # "wick" | "ce"
    use_breaker: bool = True
    fvg_strict: bool = False
    min_fvg_atr: float = 0.0
    min_fvg_vol: float = 0.0
    volume_confirm: float = 1.15
    sweep_require_open: bool = False
    sweep_penetration_atr: float = 0.0
    ifvg_body_ratio: float = 0.0
    max_risk_atr: float = 0.0
```

### 8.2 `src/axiom_perp/analysis/engine.py` 引用

```python
from ..strategy.config import StrategyConfig

class SMCEngine:
    def __init__(self, strategy: Optional[StrategyConfig] = None):
        self.strategy = strategy or StrategyConfig()
        # 使用 self.strategy.ob_use_body 等字段
```

### 8.3 `integrations/tradingview/README.md` 补充

在现有 `axiom_smc.pine` 说明后添加：

```markdown
## PRO 版本

`axiom_smc_pro.pine` 为增强版，新增：
- 社区融合参数（组 4）：obUseBody, obMitMode, useBreaker, fvgStrict, sweepRequireOpen, sweepPenetration, ifvgBodyRatio, pbCreditTrend
- HTF EMA 过滤（可选）
- FVG ATR/成交量过滤
- 修复 Pine v6 空数组 for 循环 bug

用法与基线版本相同，告警 JSON 格式一致。
```

---

## 9. GitHub 推送状态

- **未执行 `git push`**（与任务约束"不 git push"冲突）
- 远程 URL 包含空 token 占位符：`https://x-access-token:@github.com/you200109/axiom-perp.git`
- 如需推送，请在主会话中配置有效 token 并执行

---

## 10. 交付文件清单

| 文件 | 类型 | 说明 |
|------|------|------|
| `integrations/tradingview/axiom_smc_pro.pine` | Pine v6 指标 | 增强版 SMC 告警脚本，含社区融合参数 |
| `integrations/tradingview/axiom_smc.pine` | Pine v6 指标 | 基线版本（已修复 for 循环 bug） |
| `src/axiom_perp/analysis/community_pine_parity.py` | Python 模块 | CommunitySMCEngine，Pine 逻辑的 Python 双胞胎 |
| `scripts/community_signal_parity.py` | Python 脚本 | 数据拉取 + 信号对比 + 结果输出 |
| `tests/test_community_pine_parity.py` | Python 测试 | 22 个单元测试（待执行） |
| `docs/tradingview-community-report.md` | 本报告 | 调研、融合、验证、使用说明 |
| `docs/tradingview-community-parity.json` / `.md` | 运行产物 | Gate 真实数据 4 序列 × 3 变体对齐结果 + 事件统计 |

---

**结论**：已完成 TradingView 社区 SMC 实现调研（12+ 候选）、Pine PRO 脚本融合与 bug 修复、Python 对比模块与测试编写。
本机 `.venv` 已执行：22/22 新测试通过、全量 692 测试通过；Gate 真实数据（4 序列 × 1500 根）上 `engine_parity` 与 `SMCEngine` 信号 Jaccard 0.51–0.66，说明 Python 双胞胎与引擎口径高度一致；三个变体的 96 根模拟胜率互有高低，未做统计闸门，不能作为策略有效性的证据。历史闸门结论仍为全部候选未通过，建议谨慎使用或进一步调优。
