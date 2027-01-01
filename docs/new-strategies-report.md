# 新策略族调研与闸门验证报告（第 4 线程）

日期：2027-01-01。范围：在既有 pb / ifvg / smc / ote（另含基线 vp）之外，调研并落地 5 个互补候选策略族，全部按项目既定闸门口径验证，并与既有族横向对比。

## 1. 结论速览

| 策略族 | 结论 | 说明 |
|---|---|---|
| **orb_break（区间突破）** | ✅ **过闸（采纳）** | 仅 BTC 15m 过全部闸门：全样本 p=0.0021、OOS p=4.6e-5；ETH 1h 全样本过但 OOS p=0.086 未过，列为候选 |
| sweep_rev（流动性扫损反转） | ❌ 拒绝（整体） | 4 格无一过整体闸；ETH 1h 仅 OOS 过（p=1.7e-5），方向性可观察，暂不采纳 |
| va_rev（价值区回归） | ❌ 拒绝 | 全 4 格成交仅 5/1/3/6 笔，不足 20 笔最低样本要求 |
| cvd_res（CVD 背离+结构共振） | ❌ 拒绝 | 全 4 格成交仅 2/6/6/8 笔，样本不足 |
| funding（资金费率倾向） | ❌ 拒绝 | 校准阈值后 BTC 1h 全样本过、ETH 1h OOS 过，但无一格同时过两闸；且阈值为事后校准，结论仅供参考 |
| new_all / deploy_all（多族混跑） | ❌ 拒绝 | 8 格无一过闸，多族混跑明显不如单族 |
| ifvg（参考族，非新族） | ✅ 过闸（参照） | BTC 15m 在当前共享代码下仍过闸，用作新旧代码口径的锚点 |

唯一通过全部闸门的新策略族是 **orb_break | BTC 15m**。

## 2. 口径与复现

与 docs/strategy-improvement-report.md §3.1 完全一致，未放宽任何口径：

- 数据：Gate 公共 REST（api.gateio.ws）BTC/ETH × 15m/1h 各 5999 根已收盘 K 线，落盘于 `var/new_strategies/{btc,eth}_{15m,1h}.csv`；资金费率 180 天（2026-07-05 → 2026-12-31，每 8h 结算，落盘 `{btc,eth}_funding.csv`）。
- 成本：fee 4 bps、slippage 1.5 bps、funding 0.01 bps / 32 根；杠杆上限 3x、全仓（cross）、每日亏损熔断 3%、最大回撤 15%。
- 主指标：avg_r（每笔 R 倍数）。
- 随机对照：trials=200、seed=20240101、α=0.05，对照入场在提案 bar 收盘价锚定止损止盈并支付全部成本（与当前 backtest/validation.py 一致）。
- 全样本闸：compare_to_null(avg_r) 通过 **且** 成交 ≥ 20（validation 本身无最低成交保护，0 成交的"伪 p 值"一律判 ✗）。
- 样本外闸：末 30% 冷启动（测试段 2000 根，warmup 200 根），要求 p<0.05 且分位 ≥95 **且** 成交 ≥8、sharpe ≥0、return ≥ −2%。
- 总判定 = 全样本 ∧ 样本外。

复现命令（项目 .venv，Windows）：

```powershell
.venv\Scripts\python.exe scripts\validate_new_strategies.py fetch            # 拉取/校验数据（已有缓存则跳过）
.venv\Scripts\python.exe scripts\validate_new_strategies.py run --workers 14 # 全闸门（resume，跳过已完成格）
.venv\Scripts\python.exe scripts\validate_new_strategies.py table            # 打印横向对比表
```

验证脚本通过 monkeypatch 把 `axiom_perp.backtest.engine.SMCEngine` 与 `axiom_perp.backtest.validation.SMCEngine` 替换为路由工厂 `SuiteAdapter`：旧族（pb/ifvg/smc/ote/vp）走原 `SMCEngine`，新族走 `NewStrategyAdapter`，混跑时两路信号按 (index, −confidence) 合并。全程未修改任何共享文件。全部 48 格结果存于 `var/new_strategies/results.json`。

## 3. 五个新策略族

实现位置：`src/axiom_perp/analysis/strategies_new.py`。**全部为独立实现**：只复用项目已有的指标/结构工具（indicators、structure、volume_profile、models），不调用 `SMCEngine` 的任何 setup 方法，不复用其因果主循环，避免与旧族共享代码路径互相污染。逐 bar 因果计算，各族候选在同一 bar 内比武只保留置信度最高者，随后按 `strategy:side` 冷却 6 根。

### 3.1 sweep_rev — 流动性扫损反转

逻辑：用最近 `sweep_lookback=20` 根的区间高低点作"前置区间"，当根跌破/升破前置区间边界后**收回区间内**、且收在 K 线自身上半/下半（影线 rejection），随后 `sweep_confirm_window=2` 根内出现再创新高/低的**价格位移**确认时入场。与 smc 族的差别：不要求结构反转（CHoCH），确认条件是价格位移而非结构破坏，可覆盖 smc 找不到的场景。参数：sweep_min_pen_atr=0.08、sweep_max_pen_atr=1.50、sweep_max_risk_atr=4.0、sweep_min_vol_ratio=1.0。

来源：流动性扫损（liquidity sweep / stop hunt）为公开 SMC 概念，无版权；参考公开仓库 joshyattridge/smart-money-concepts、Khaymat/pyvsmc、FibAlgo/smart-money-concepts-backtest 等（搜索摘要显示多为 MIT，**许可证待核实**）。本实现未复制任何源码。

### 3.2 va_rev — 价值区回归

逻辑：滚动量价分布（`vp_lookback=96`、`vp_bins=32`、价值区占比 70%）给出 VAH/VAL；价格刺入价值区之外后收盘回到区内，且当根 Delta 与回撤方向一致、POC 距入场点至少 `va_min_poc_r=1.0` 倍风险（价值中心在止盈方向上仍有空间）时反向做均值回归。参数：va_min_width_atr=0.30、va_max_width_atr=4.0。是对现有 vp 思路的扩展（vp 族偏折价/溢价+POC 位置，本族偏价值区边界回归）。

来源：Volume Profile / VAH / VAL / POC 为标准市场微观结构工具，公开资料充分，无版权问题。

### 3.3 cvd_res — CVD 背离 + 结构共振

逻辑：要求"已确认的累计 Delta 与价格常规背离"（强度 ≥ `cvd_min_strength=0.15`，`cvd_window=12` 根内确认）与"当根结构事件（CHoCH/BOS）方向一致"同时成立，且当根 Delta 方向确认。与 vp 族的差别：vp 要求背离确认当根处在折价/溢价（POC 一侧），本族要求**结构共振**，背离不与 POC 位置绑定。用现有 footprint/delta 近似实现。

来源：累计 Delta（CVD）背离为标准盘口/成交解读方法，公开资料充分。

### 3.4 orb_break — 时段区间突破（✅ 唯一过闸新族）

逻辑：把 24 小时永续市场按 UTC 分段，取 `orb_range_hours=8` 小时的"亚洲时段"区间（默认 00:00–08:00 UTC，`orb_start_hour=0`）；区间结束（UTC 08:00 后第一根）收盘突破区间高点 + `orb_buffer_atr=0.10` 且放量（成交量比 ≥ `orb_min_vol_ratio=1.10`）时做多，空头对称；每时段每方向只取第一笔（`orb_one_per_side=True`）；区间宽度超过 `orb_max_range_atr=8.0` 视为无效区间跳过。参数：orb_min_bars=4。

来源：经典 ORB（opening range breakout，Larry Williams 提出的日内区间突破），改造为 UTC 分段适配永续 24h 市场。参考公开仓库 Trade-With-Claude/NY-Opening-Range-Breakout-（Bybit BTC 永续 5m ORB）、sallalhaider18/marketmind-ai（MEXC 永续 ORB 模块）、deweysia/orb-15m 等（**许可证待核实**）。本实现未复制任何源码。

### 3.5 funding — 资金费率倾向

逻辑：仅用 Gate 公共资金费率（每 8h 结算）：费率高于 `funding_extreme=0.00008`（多头拥挤）偏空，低于 −0.00008（空头拥挤）偏多；结算后 `funding_confirm_bars=8` 根内出现方向一致的动量确认（收盘方向 + 前收方向 + Delta 方向一致）时入场，做拥挤方向的回归。`funding_filter=False` 时仅作为独立族；开启后作为全族方向过滤（多头只在费率 ≤ `funding_tilt_limit=0.00005` 时放行，空头对称）。

**阈值校准披露（重要）**：初版默认 `funding_extreme=0.0003`。Gate 资金费率有 ±0.0001/8h 的上限，0.0003 永不可达，初版全 4 格 0 信号。实测费率分布（180 天，n=540）：BTC p50 3.7e-5 / p90 9.4e-5、ETH p50 2.9e-5 / p90 7.9e-5，触顶（=0.0001）行数 BTC 48 / ETH 22。据此把默认校准为 0.00008（约为 p90 附近、可达且非触顶的极端位），校准后信号数 19/47/6/24（BTC 15m/1h、ETH 15m/1h）。**该校准是看到 0 信号后做的事后调整，存在选择偏差风险，funding 族的闸门结论仅供参考**，代码注释中已同步说明。

来源：交易所永续合约公开资金费率的常见用法，无第三方代码依赖。

## 4. 全闸门结果（48 格）

主表（全样本）。空模型均值 = 200 次随机入场对照的 avg_r 均值；p = 对照检验 p 值；分位 = 观测 avg_r 在对照分布中的分位；全样本 = 主指标过闸 ∧ 成交 ≥20。

| 配置 | 序列 | 信号 | 成交 | avg_r | 空模型均值 | p | 分位 | 全样本 |
|---|---|---:|---:|---:|---:|---:|---:|:--:|
| **orb_break** | **btc_15m** | 42 | 42 | **+0.0630** | −0.0273 | **0.0021** | 100 | ✓ |
| orb_break | btc_1h | 114 | 108 | +0.0092 | −0.0691 | 0.112 | 88.5 | ✗ |
| orb_break | eth_15m | 43 | 43 | −0.0821 | −0.0169 | 0.979 | 2.5 | ✗ |
| orb_break | eth_1h | 108 | 106 | +0.0889 | −0.1070 | 0.0254 | 100 | ✓ |
| sweep_rev | btc_15m | 182 | 33 | −0.4162 | −0.4231 | 0.486 | 46.5 | ✗ |
| sweep_rev | btc_1h | 193 | 43 | −0.2651 | −0.2171 | 0.670 | 29.5 | ✗ |
| sweep_rev | eth_15m | 185 | 34 | −0.4753 | −0.3227 | 0.861 | 15.0 | ✗ |
| sweep_rev | eth_1h | 170 | 43 | −0.1465 | −0.2611 | 0.113 | 90.5 | ✗ |
| va_rev | btc_15m | 10 | 5 | +0.0128 | −0.4127 | 0.0088 | 100 | ✗(成交) |
| va_rev | btc_1h | 3 | 1 | +2.3184 | −0.3128 | 4.3e-46 | 100 | ✗(成交) |
| va_rev | eth_15m | 6 | 3 | −0.1062 | −0.3965 | 0.059 | 97.5 | ✗(成交) |
| va_rev | eth_1h | 6 | 6 | −0.0667 | −0.1906 | 0.128 | 90.0 | ✗(成交) |
| cvd_res | btc_15m | 2 | 2 | −0.2497 | −0.1878 | 1.0 | 0.0 | ✗(成交) |
| cvd_res | btc_1h | 6 | 6 | +0.0190 | −0.1414 | 0.0375 | 98.5 | ✗(成交) |
| cvd_res | eth_15m | 6 | 6 | +0.2318 | −0.0414 | 7.5e-6 | 100 | ✗(成交) |
| cvd_res | eth_1h | 8 | 8 | −0.1589 | −0.1133 | 0.655 | 28.0 | ✗(成交) |
| funding | btc_15m | 19 | 8 | +0.3728 | −0.2436 | 2.9e-8 | 100 | ✗(成交) |
| funding | btc_1h | 47 | 30 | −0.3339 | −0.5511 | 0.0047 | 99.0 | ✓ |
| funding | eth_15m | 6 | 6 | −0.2895 | −0.3232 | 0.440 | 45.5 | ✗ |
| funding | eth_1h | 24 | 21 | −0.1885 | −0.4513 | 0.0744 | 90.0 | ✗ |
| new_all | btc_15m | 254 | 53 | −0.1635 | −0.2882 | 0.198 | 84.5 | ✗ |
| new_all | btc_1h | 355 | 96 | −0.1033 | −0.1288 | 0.427 | 47.0 | ✗ |
| new_all | eth_15m | 245 | 43 | −0.3340 | −0.2384 | 0.793 | 18.5 | ✗ |
| new_all | eth_1h | 308 | 79 | −0.1021 | −0.2019 | 0.261 | 69.5 | ✗ |
| deploy_all | btc_15m | 510 | 67 | −0.1419 | −0.2595 | 0.260 | 72.5 | ✗ |
| deploy_all | btc_1h | 613 | 64 | −0.2358 | −0.1243 | 0.805 | 18.5 | ✗ |
| deploy_all | eth_15m | 519 | 62 | −0.2477 | −0.2464 | 0.503 | 45.0 | ✗ |
| deploy_all | eth_1h | 614 | 90 | −0.1356 | −0.1881 | 0.367 | 56.5 | ✗ |
| ifvg（参考） | btc_15m | 94 | 38 | +0.2239 | −0.3994 | 7.3e-5 | 100 | ✓ |
| ifvg（参考） | btc_1h | 82 | 24 | −0.7121 | −0.2502 | 0.994 | 2.5 | ✗ |
| ifvg（参考） | eth_15m | 106 | 55 | −0.0892 | −0.3358 | 0.116 | 94.5 | ✗ |
| ifvg（参考） | eth_1h | 113 | 65 | −0.2472 | −0.1508 | 0.712 | 25.5 | ✗ |
| smc（参考） | btc_15m | 57 | 54 | −0.2126 | −0.2142 | 0.495 | 42.5 | ✗ |
| smc（参考） | btc_1h | 75 | 75 | −0.1580 | −0.0779 | 0.824 | 11.5 | ✗ |
| smc（参考） | eth_15m | 62 | 59 | −0.2236 | −0.1643 | 0.681 | 26.5 | ✗ |
| smc（参考） | eth_1h | 67 | 67 | −0.0291 | −0.1226 | 0.190 | 84.5 | ✗ |
| ote（参考） | btc_15m | 160 | 58 | −0.2701 | −0.1911 | 0.687 | 27.5 | ✗ |
| ote（参考） | btc_1h | 143 | 35 | −0.4811 | −0.1568 | 0.973 | 5.0 | ✗ |
| ote（参考） | eth_15m | 167 | 119 | +0.0166 | −0.2351 | 0.101 | 97.5 | ✗ |
| ote（参考） | eth_1h | 186 | 62 | −0.1992 | −0.1830 | 0.536 | 33.5 | ✗ |
| vp（基线） | btc_15m | 96 | 78 | −0.0311 | −0.2125 | 0.173 | 88.5 | ✗ |
| vp（基线） | btc_1h | 90 | 24 | −0.4036 | −0.1474 | 0.928 | 10.5 | ✗ |
| vp（基线） | eth_15m | 98 | 84 | −0.1503 | −0.2302 | 0.344 | 54.5 | ✗ |
| vp（基线） | eth_1h | 88 | 24 | −0.6337 | −0.1820 | 0.992 | 4.0 | ✗ |
| pb（参考） | 全部 4 格 | 0 | 0 | — | — | — | — | ✗(0成交) |

样本外表（末 30%，2000 根，warmup 200 根；OOS 闸要求 p<0.05 且分位≥95 且成交≥8、sharpe≥0、return≥−2%）。

| 配置 | 序列 | OOS成交 | OOS avg_r | OOS p | OOS 分位 | OOS 闸 | 总判定 |
|---|---|---:|---:|---:|---:|:--:|:--:|
| **orb_break** | **btc_15m** | 12 | **+0.1608** | **4.6e-5** | 100 | ✓ | **✅ PASS** |
| orb_break | btc_1h | 31 | −0.0855 | 0.955 | — | ✗ | ✗ |
| orb_break | eth_15m | 13 | −0.0421 | 0.670 | — | ✗ | ✗ |
| orb_break | eth_1h | 26 | +0.1567 | 0.0861 | — | ✗ | ✗（全样本过） |
| sweep_rev | btc_15m | 49 | +0.0174 | 0.0642 | — | ✗ | ✗ |
| sweep_rev | btc_1h | 49 | −0.1996 | 0.270 | — | ✗ | ✗ |
| sweep_rev | eth_15m | 41 | +0.1420 | 0.0515 | 96.5 | ✗ | ✗ |
| sweep_rev | eth_1h | 50 | +0.3865 | 1.7e-5 | 100 | ✓ | ✗（全样本未过） |
| va_rev | 全部 4 格 | 0–2 | — | — | — | ✗ | ✗（成交不足） |
| cvd_res | 全部 4 格 | 0–2 | — | — | — | ✗ | ✗（成交不足） |
| funding | btc_15m | 1 | +0.2470 | 4.2e-4 | 100 | ✗ | ✗（成交不足） |
| funding | btc_1h | 23 | −0.3271 | 0.732 | — | ✗ | ✗（全样本过） |
| funding | eth_15m | 0 | — | — | — | ✗ | ✗ |
| funding | eth_1h | 9 | +0.1443 | 0.0171 | 100 | ✓ | ✗（全样本未过） |
| new_all | eth_1h | 83 | +0.3182 | 0.0064 | 100 | ✓ | ✗（全样本未过） |
| new_all | 其余 3 格 | 53–65 | −0.19 ~ +0.07 | >0.05 | — | ✗ | ✗ |
| deploy_all | eth_1h | 122 | +0.1600 | 0.0568 | 98.0 | ✗ | ✗ |
| deploy_all | 其余 3 格 | 30–95 | −0.40 ~ +0.03 | >0.05 | — | ✗ | ✗ |
| ifvg（参考） | btc_15m | 17 | +0.4062 | 1.7e-4 | 100 | ✓ | ✅ PASS（参考） |
| ifvg（参考） | eth_1h | 20 | +0.2309 | 0.0138 | — | ✓ | ✗（全样本未过） |
| ifvg（参考） | btc_1h / eth_15m | 16 | −0.13 / −0.24 | >0.05 | — | ✗ | ✗ |
| ote（参考） | btc_15m | 42 | +0.1719 | 0.014 | — | ✓ | ✗（全样本未过） |
| ote（参考） | btc_1h | 31 | +0.2842 | 0.0495 | — | ✓ | ✗（全样本未过） |
| vp（基线） | btc_15m | 18 | +0.1643 | 0.0285 | — | ✓ | ✗（全样本未过） |
| smc / pb（参考） | 全部 | — | — | — | — | ✗ | ✗ |

## 5. 横向对比与解读

- **新族 vs 旧族**：旧四族当前仅 ifvg|BTC 15m 过闸；smc、ote、vp、pb 全灭（pb 仍 0 信号）。orb_break|BTC 15m 是新族中唯一全闸通过者，且 OOS 12 笔 avg_r +0.16、p=4.6e-5，样本外表现扎实；OOS 成交 12 笔略少，实盘前建议继续积累样本或降门槛观察。
- **orb_break|ETH 1h**：全样本 106 笔 +0.0889、p=0.0254 过，OOS 26 笔 +0.1567 但 p=0.0861 未过 —— 方向一致、强度不足，列为**候选**，延长样本验证后再定。
- **sweep_rev|ETH 1h**：全样本 −0.1465 未过，OOS 50 笔 +0.3865、p=1.7e-5 过 —— 典型的"样本内差、样本外好"，可能存在过拟合或时段结构差异，**不采纳**，仅作方向观察。其余 3 格全灭。
- **va_rev / cvd_res**：信号与成交双少（合计成交 5/1/3/6 与 2/6/6/8），即使个别格 p 值极小（va_rev btc_1h 单笔 +2.32R）也因样本不足判 ✗。两族逻辑本身成立，但当前参数在 5999 根上触发太少，**拒绝**；若未来扩样本或放宽触发可重估。
- **funding**：校准后 BTC 1h 全样本过（30 笔 −0.3339 但相对空模型 −0.5511 显著）、ETH 1h OOS 过；但全样本与 OOS 无一格同时通过，且阈值为事后校准，**拒绝**。另注意 1h 序列约 29% 的 K 线早于费率数据起点（2026-04-25 起 250 天 vs 费率 180 天），funding 族在该段天然无信号。
- **new_all / deploy_all**：新族混跑与新旧全混跑 8 格全灭。多族同开时每 bar 只保留最高置信信号，相互挤占，且亏损族（sweep_rev 等）拖累整体 —— 说明**混跑不等于组合增益**，采纳策略应单族独立运行、按族独立风控。
- 执行告警：仅 orb_break btc_1h 出现 1 次"同根 K 线同时触及止损与止盈、保守判定止损"的提示，其余格无异常。

## 6. 采纳建议

1. **采纳：orb_break（单族，BTC 15m 优先）**。过全部闸门，OOS 表现强。建议实盘先以 BTC 15m 单族小仓位跑，ETH 1h 作为候选观察（待 OOS 复验）。
2. **候选观察：orb_break|ETH 1h、sweep_rev|ETH 1h**。各自只过单侧闸，延长数据样本（如扩到 10000+ 根或多周期）后复验，不进入实盘。
3. **拒绝：va_rev、cvd_res（样本不足）、funding（阈值事后校准且无格双过）、sweep_rev 其余格、orb_break 其余格、new_all/deploy_all（混跑无增益）**。被拒策略保留在模块中，参数与闸门数字如实记录，不吹嘘。
4. 接入方式：验证阶段用 `scripts/validate_new_strategies.py` 的路由适配器即可，无需改共享代码；生产接入的最小补丁见下节（**按约束只写入本报告，未动手**）。

## 7. 注册进 engine.py 的最小补丁（提案，未应用）

按任务约束，以下 diff **仅作提案写入报告，未对 engine.py 动手**。思路：在 `SMCEngine.run` 末尾（`analysis.notes` 赋值之后、`return analysis` 之前）加一个延迟导入的钩子；`strategies_new` 会 `from .engine import Analysis`，所以必须在函数内延迟导入避免循环依赖。旧四族路径完全不变，仅当 `enabled_strategies` 含新族名时启用。资金费率数据由调用方在 run 前挂到 `engine._funding_by_symbol`（可选，缺省时 funding 族自动无信号）。

```diff
--- a/src/axiom_perp/analysis/engine.py
+++ b/src/axiom_perp/analysis/engine.py
@@ -434,5 +434,30 @@ class SMCEngine:
         analysis.stats = self._compute_stats(
             analysis, close, high, low, volume, atr, ema_fast, ema_slow, structure
         )
         analysis.notes = self._build_notes(analysis, structure)
+        # 新策略族（sweep_rev / va_rev / cvd_res / orb_break / funding）：
+        # 延迟导入避免循环依赖（strategies_new 会 from .engine import Analysis）；
+        # 仅当 enabled_strategies 含新族名时启用，旧四族路径完全不变。
+        # 资金费率数据由调用方在 run 前挂到 engine._funding_by_symbol（可选），
+        # 未挂时 funding 族自动无信号，其余四族不受影响。
+        from .strategies_new import NEW_STRATEGY_NAMES, NewStrategyAdapter, NewStrategyConfig
+        enabled = {str(name).lower() for name in self.config.enabled_strategies}
+        new_enabled = enabled & set(NEW_STRATEGY_NAMES)
+        if new_enabled:
+            suite = NewStrategyConfig.from_strategy_config(self.config)
+            suite.enabled = tuple(sorted(new_enabled))
+            adapter = NewStrategyAdapter(
+                self.config,
+                suite_config=suite,
+                funding_by_symbol=getattr(self, "_funding_by_symbol", None),
+            )
+            new_analysis = adapter.run(candles, symbol, timeframe)
+            analysis.signals = sorted(
+                list(analysis.signals) + list(new_analysis.signals),
+                key=lambda item: (item.index, -item.confidence),
+            )
+            analysis.stats = {
+                **(analysis.stats or {}),
+                "new_families": (new_analysis.stats or {}).get("families", {}),
+            }
         return analysis
```

注意：该钩子合并信号后，回测层的持仓竞争、冷却与风控仍按原有逻辑工作；`analysis.stats["new_families"]` 供前端/报表区分新旧族信号。若不想动 engine.py，验证脚本的 `SuiteAdapter` monkeypatch 已验证等效，可作为过渡方案。

## 8. 披露与注意事项

- **共享代码变更**：2027-01-01 04:59–05:01（本验证期间）其他线程修改了 backtest/engine.py（max_leverage、全仓爆仓、移动止损、每日重置等）、backtest/validation.py（随机对照锚定提案 bar 收盘价等）、config.py、risk/manager.py、execution/models.py、analysis/engine.py（pb_credit_trend_alignment）。本报告全部数字基于变更后的代码。与线程 2 报告（03:32）的旧数字有差异：如 ifvg|BTC 15m 成交由 37 笔/+0.2883 变为 38 笔/+0.2239，信号数一致（94），差异来自执行层变化（移动止损/全仓爆仓/每日重置），属预期内。
- **funding 阈值校准为事后行为**：见 §3.5 披露，funding 族结论仅供参考。
- **许可证待核实**：GitHub MCP 连接器在授权处卡住，已按协调要求放弃；参考仓库的许可证信息来自 WebSearch 摘要，未逐一打开仓库 LICENSE 核实。本实现为独立编写、未复制任何第三方源码，概念均来自公开资料，不构成许可证义务。
- **数据**：Gate 公共 REST；1h 序列约 29% 的 K 线早于资金费率数据起点，funding 族在该段无信号属数据约束而非实现缺陷。
- **测试**：`tests/test_new_strategies.py` 34 项全部通过（含各族信号合法性、因果性前缀不变性、冷却、适配器路由、验证脚本几何与闸门口径）；验证脚本与数据缓存位于 `var/new_strategies/`。

## 9. 交付物清单

- `src/axiom_perp/analysis/strategies_new.py` — 5 个新策略族独立实现 + `NewStrategyConfig` / `NewStrategyEngine` / `NewStrategyAdapter`
- `tests/test_new_strategies.py` — 34 项测试，全部通过
- `scripts/validate_new_strategies.py` — 数据拉取 + 全闸门验证 + 对比表（支持 resume / 指定配置重跑）
- `docs/new-strategies-report.md` — 本报告
- `var/new_strategies/results.json` — 48 格完整闸门数字（含 OOS）
- `var/new_strategies/*.csv` — 行情与资金费率缓存

## 10. 注册后端到端复核（2027-01-01，注册线程追加）

§7 的钩子已按提案写入 `src/axiom_perp/analysis/engine.py`（`SMCEngine.run` 末尾，延迟导入，仅在 `enabled_strategies` 含新族名时生效）；`config.py` 的 `StrategyConfig` 默认 `enabled_strategies` 仍为 `["pb","ifvg","smc","ote"]`，不改 `config/settings.json`。本节复核注册后在用户口径下经正式路径（`SMCEngine` + `BacktestEngine`，**不再 monkeypatch**）跑出的结果。

- 数据：`MarketDataService(load_settings())` → `ResilientProvider`（`execution.exchange=okx`）→ `source=okx`，每序列 6000 根已收盘 K 线（BTC 15m：2026-10-30 11:10 → 2026-12-31 23:35 UTC；ETH 1h：2026-04-25 23:00 → 2026-12-31 22:20 UTC，与 `docs/okx-strategy-validation.md` §1 同窗）。
- 口径：`load_settings()` 磁盘值（`margin_mode=cross`、`max_leverage=100`、`leverage_min=10`、`leverage_max=100`、`trailing_stop_atr=3.0`、`min_confidence=70`、`min_rr=2.0`、`swing_length=4`、`risk_per_trade_pct=1`、`max_open_positions=2`、fee 4 bps / slippage 1.5 bps / funding 0.01 bps、日亏 3%、最大回撤 15%），`enabled_strategies=["orb_break"]`（仅内存，未写盘）。
- 结果（产物 `var/e2e_orb_okx.json`）：

| 序列 | source | 信号 | 成交 | avg_r | 胜率% | 收益% | Sharpe | 最大回撤% |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| orb_break | BTC 15m | okx | 43 | 43 | +0.0215 | 30.2 | +0.86 | 0.56 | 2.55 |
| orb_break | ETH 1h | okx | 112 | 108 | +0.0780 | 39.8 | +8.11 | 0.92 | 13.37 |

- 与 `docs/okx-strategy-validation.md` 的 OKX 闸门格（BTC 15m 43 笔 +0.0215、ETH 1h 108 笔 +0.0786）信号数与 avg_r 一致，说明正式路径与验证脚本等效。**注意**：此处只跑了单次回测，未重跑随机对照，因此 avg_r 同号不等于再次过闸；「过闸 + 跨所复现」结论仍以 §4 与 OKX 报告为准（BTC 15m 双所全过；ETH 1h 两所全样本过、OOS 1/2 过，为候选）。高杠杆（100x）下每笔风险仍由 1% 风险预算 ÷ 止损距离决定，100x 只是名义上限，ETH 1h 的 13.4% 回撤已接近 15% 熔断。
- 测试：`tests/test_new_strategies.py` 新增 5 项（默认族不变、`orb_break` 名字被接受、`SMCEngine` 注册后信号与 `NewStrategyEngine` 一致、默认配置不触发新族钩子、新旧混跑、`BacktestEngine` 不 monkeypatch 直接出 `orb_break` 成交），共 39 项通过；全量 697 项通过。
- 测试隔离修复：`tests/test_community_detector.py::test_community_backtest_engine_matches_shared_engine_with_same_signals` 原先直接给 `backtest.engine.SMCEngine` 赋一个 lambda，再用 `community_bt._shared_engine.SMCEngine`（同一个模块对象）"恢复"，等于把 lambda 泄漏到同进程后续所有测试；以前没暴露是因为后面没有测试调用 `SMCEngine`。注册后 `SMCEngine` 被真正调用，导致全量跑时本文件的新增回测测试偶发 0 成交（单独跑通过）。改为 `monkeypatch.setattr`，未改被测代码。
