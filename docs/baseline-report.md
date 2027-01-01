# 基线体检报告（baseline-report）

- 日期：2027-01-01
- 更新（2027-01-01，第 2 线程回填）：扩样本与两个方法学 bug（随机对照成本偏差、日亏熔断不重置）修复后，本文“无策略族过闸门”等结论已被部分推翻/限定，详见文末 §8 与 `docs/strategy-improvement-report.md`。
- 范围：只读体检 —— 运行现有测试 + 用当前配置（`config/default.json` 深度合并 `config/settings.json`）对 BTC / ETH 做回测与随机入场对照显著性检验。未修改任何策略逻辑或配置，未触碰任何实盘开关（`live_trading_enabled=false` 保持不变）。
- 生成方式：项目自带 BacktestEngine + validation（随机对照）流程，种子 20240101，显著性试验次数 120，alpha=0.05。

## 1. 测试结果

`python -m pytest -q`：**517 passed，0 failed**，1 个警告（test_api.py 中 anyio BlockingPortal 的 DeprecationWarning，非阻塞）。全量约 21–47 秒。

## 2. 数据源（如实说明）

- 实际使用数据源：**Gate.io 公共 REST（api.gateio.ws），真实行情，非合成数据**。
- 探测结果：Binance REST、Bybit REST、ccxt 路径在本机网络下全部超时；`config/settings.json` 中 `fallback_synthetic=false`，因此不存在合成数据兜底，本次结果全部基于真实 Gate 数据。
- 回测样本：BTC/USDT:USDT 与 ETH/USDT:USDT 各 **1499 根 15m K 线**（约 2026-12-16 02:00 → 2026-12-31 16:30，约 15.6 天）。5000 根拉取需 15–43 秒（分页），为控制运行时间基线取 1500。
- 局限：窗口只有约半个月、单一时间框架，统计功效有限；结论应视为\"当前配置下的基线\"，而非长期证据。

## 3. 总体结论（先说重点）

**没有任何一个策略族通过显著性门槛。** 门槛规则：p < 0.05 且位于随机对照分布 ≥95 百分位（默认指标 avg_r）。

- 有成交但未检出优势：ifvg、smc、ote（BTC 与 ETH 各跑了一遍）。
- 完全没成交、无法评判：**pb**（BTC、ETH 都是 0 笔成交，0 个信号；min_confidence=70 / min_rr=2.0 下 PB 回踩突破一个信号都不发）。
- 样本过小、无法评判：ote|ETH 仅 3 笔，全部止损，avg_r=-1.07。

各配置下 best trade ≈ +230~245、worst trade ≈ -105~-125，说明盈亏几乎完全由退出几何（止损/止盈 R 结构）决定，入场点位没有带来可分辨的差别。

## 4. 分策略族明细（15m，1499 根，Gate 真实数据）

### 4.1 全配置（pb+ifvg+smc+ote 同开）

| 运行 | 信号数 | 成交 | 收益率 | 最大回撤 | Sharpe | 胜率 | avg_r | avg_r 的 p 值 | 百分位 | 通过 |
|---|---|---|---|---|---|---|---|---|---|---|
| full BTC | 71 | 21 | -2.85% | 6.10% | -1.85 | 23.8% | -0.128 | 0.810 | 20.8 | 否 |
| full ETH | 63 | 3 | -3.18% | 3.19% | -10.85 | 0% | -1.067 | 1.000 | 0.0 | 否 |

### 4.2 单策略族（avg_r 主指标，括号内为百分位）

| 策略族 | BTC：成交 / 收益 / Sharpe / avg_r p 值(百分位) | ETH：成交 / 收益 / Sharpe / avg_r p 值(百分位) | 判定 |
|---|---|---|---|
| pb | 0 笔（无信号） | 0 笔（无信号） | **样本不足，无法评判** —— 需降低 min_confidence/min_rr 后重测 |
| ifvg | 11 / -0.54% / -0.45 / p=0.169（83.3） | 16 / -1.71% / -1.07 / p=0.762（25.8） | 噪声，无优势 |
| smc | 18 / +0.36% / +0.46 / p=0.338（60.8） | 11 / -3.58% / -4.58 / p=0.930（5.8） | 噪声，无优势 |
| ote | 31 / +2.00% / +1.35 / p=0.255（75.0） | 3 / -3.18% / -10.85 / p=1.000（0.0） | 噪声，无优势 |

### 4.3 值得注意的次要信号（不构成通过，但可供第 2 线程参考）

- **ifvg|BTC 的胜率**：27.27%，随机对照均值 20.12%，p=0.0020，百分位 100 —— 唯一一个通过显著性检验的指标。但 avg_r（p=0.169）、总收益（p=0.065，百分位 91.7）、Sharpe（p=0.106，百分位 90.8）都没过，且只基于 11 笔成交。解读：ifvg|BTC 的入场**方向**可能略有信息量（胜率高于随机），但盈亏比/退出结构把优势吃掉了；这也是多指标下多重比较风险最高的一个，需更多样本验证。
- **ote|BTC**：四个指标全部不显著但方向一致偏正（avg_r 百分位 75、胜率 80.8、收益 65、Sharpe 65），31 笔成交是全表最大样本。目前只能说是\"最值得继续挖的候选\"，不是优势。
- **OTE|ETH 与 full|ETH 完全是同一批 3 笔交易**（收益、回撤、Sharpe 全部一致）——在当前 ETH 数据/参数下，整个组合只被 ote 触发成交，其余策略族的 ETH 信号全部被过滤或未成交。ETH 上任何结论都只有 3 笔样本支撑，不可信。

## 5. 成本敏感性（fee / slippage / funding）

只改单一代价参数、其余不变（无随机对照，trials=0，只看方向）。

BTC（全配置）：

| 变体 | 成交 | 收益率 | 备注 |
|---|---|---|---|
| fee 2 bps（基准 4） | 23 | -2.24% | 略好 |
| fee 8 bps | 5 | -0.89% | 高费率把大部分交易挡在风控外，只剩 5 笔 |
| slippage 0.5 bps（基准 1.5） | 22 | -3.59% | |
| slippage 4 bps | 13 | +0.68% | 结果变正——纯靠\"交易变少\"而非策略变好 |
| funding 1 bps（基准 0.01） | 21 | -2.85% | 与基准几乎一致 |
| funding 5 bps | 13 | +1.01% | 同上，又是\"少交易反而好看\" |

ETH（全配置）：所有变体都仍是那 3 笔，收益 -3.1%~-3.3%，对成本不敏感仅因样本极小。

**要点：结果对成本参数剧烈敏感，但敏感的方式是错的** —— 提高任何成本都会减少成交笔数（风控按 R 缩仓），而\"更少的交易\"碰巧经常翻正收益。在 11~31 笔的样本量下，正负号本身就是噪声。**当前样本量下，任何成本假设下的结果都不构成可用优势。**

## 6. 给第 2 线程（策略改进）的建议

1. **先解决 pb 无信号**：降低 min_confidence / min_rr 或缩短 swing_length 跑诊断，确认是过滤过严还是实现 bug。一个从不交易的策略谈不上验证。
2. **扩样本是第一优先级**：当前 15.6 天、11~31 笔/族远远不够。建议拉 5000+ 根（15m）甚至叠加 1h，回测时间放宽（5000 根约 15-43 秒可接受），并把显著性试验次数提上去（AppState 按条数自动 200 档）。
3. **优先深挖 ote|BTC 和 ifvg|BTC**：ote|BTC 是方向最一致、样本最大的候选；ifvg|BTC 胜率显著高于随机但 avg_r 不显著 → 改进方向在退出结构（target_rr 2.5 / break_even 1R / max_hold 96）而非入场过滤。
4. **警惕成本敏感性假象**：改进验证时固定成本假设、按\"每单位风险的期望 R\"（avg_r）评估，而不是总收益，避免\"高成本→少交易→碰巧正收益\"的循环论证。
5. **ETH 结论先冻结**：3 笔样本不支撑任何改进决策；先扩数据再谈 ETH。
6. **数据源工程**（顺带）：Binance/Bybit/ccxt 全部超时，只有 Gate 可用。若要接入真实数据做纸面交易（第 3 线程），需确认网络出口或加代理配置，否则只剩单一数据源，风险集中。

## 7. 附：本次运行明细

- 运行脚本：`outputs/run_baseline.py`（22 次运行：2 全配置 + 8 单策略族含显著性 + 12 成本敏感性），总耗时 61.3 秒。
- 原始数据：`outputs/baseline_results.json`（本线程工作目录，含全部指标、零假设分布、逐指标显著性明细）。
- 探测记录：`outputs/probe_data.json`、`outputs/probe_log.txt`；测试输出：`outputs/pytest-baseline.txt`。

---

## 8. 第 2 线程后续更新（2027-01-01，由策略改进线程回填）

> 前文保留为原始体检记录；以下为扩样本 + 修复两个方法学 bug 后的更正，详见 `docs/strategy-improvement-report.md`。

1. **样本扩至 4 组 × 5999 根**（BTC/ETH × 15m/1h；15m 约 62.5 天、1h 约 250 天，Gate 真实数据，无缺 bar）。在与本文相同的 1499 根窗口上复跑，信号/成交/收益逐项一致（复现通过）。
2. **随机对照存在成本偏差**（`backtest/validation.py` 旧实现）：随机入场对照的止损/止盈锚定在已含滑点的成交价上（免入场滑点），且从不计入场手续费、funding、退出滑点，也不更新 kill_switch；其 avg_r 比同成本口径高约 0.17–0.28R/笔 → 旧闸门系统性偏向\"没人能过\"。已重写为与回测引擎同构（配对成本/风控）。**验证模块的数值结论不向后兼容**。
3. **日亏熔断不重置**（`backtest/engine.py` 旧实现）：`day_start_equity` 从不刷新、`kill_switch` 只置位不解除，累计亏到 −3%（相对起始权益）就永久停手。本文里\"亏损策略只有 3–8 笔\"\"成本越高→交易越少→碰巧翻正\"主要是这个 bug 的产物；修复后按 UTC 日重置日亏上限（15% 回撤硬熔断仍一次性锁定）。示例（BTC 15m, lev3）：full 8→151 笔、ote 8→112 笔、smc 6→53 笔。
4. **扩样后的结论（修正后口径：固定成本、avg_r、200 trials、全样本 + 末 30% 样本外）**：
   - 参考配置（本文的快照：`swing_length=4, max_leverage=3`）下 **`ifvg | BTC 15m` 全过闸门**：37 笔、avg_r +0.288、胜率 37.8%、+10.74%、Sharpe 3.08；全样本 p=0.00002/百分位 100，OOS 16 笔 avg_r +0.295/p=0.002、质量门槛全过。但优势集中于 10-30~11-30（后两段合计 −0.36R/25 笔）、最好 5 笔贡献 109% sum_r、只在 BTC 15m 这一格成立（ETH 15m −0.088、两 1h 为负）→ 候选级，非稳定 edge。
   - `ote | BTC 15m`：112 笔、avg_r +0.050、全样本 p=0.098（百分位 98.5）未达显著；OOS 40 笔 +0.230/p=0.012 通过 → 边界候选。
   - 其余 18 格（含 1h 全部、ETH 全部、full）未过。**旧口径**（未修复）下扩样本同样会让 `ifvg|BTC 15m` 过闸门（旧 null −0.092±0.048）→ 本文\"无任何族通过\"的结论不具稳定性，是短样本 + 成本偏差 + 熔断 bug 叠加的结果。
   - **若 `max_leverage` 保持 100**（`config/settings.json` 后被外部改成 100，非本文基线值 3）：15m 各族 avg_r 普遍跌到 −0.26~−0.96（紧止损高成本交易被放行），20 格中仅 `smc | ETH 1h` 勉强过闸（avg_r +0.045、p=0.006、OOS p=0.005，经济意义接近零且 lev3 下不显著）。
5. **pb 无信号**：非无形态，而是 pb 置信度上限 68 < `min_confidence=70`（5999 根 BTC 15m 有 1470 个形态事件，置信度 50/56/62/68 分别 58/22/931/459，≥70 为 0；默认 68 时 459 个可过）。候选修复 `pb_credit_trend_alignment`（默认关闭）解锁 133–155 笔/62.5 天，但 4 序列 + 全配置均未过闸门 → 未采纳。
6. **退出结构候选**（target_rr、break_even_after_r、max_hold_bars 共 13 变体）：部署配置（full）下无任何候选过闸门；族级只有 `ifvg|BTC 15m`（trr 3.0/3.5/4.0 也过，但 ETH/1h 复现不了）与 baseline 同格的改进；`ote` 的 hold192/384、trr3.5 在 15m 两序列把 avg_r 抬到 +0.08~+0.12 但 p=0.074–0.125 未过 → 全部归档到 `config/candidates/strategy-candidates.json`，不采纳。

---

## 9. OKX（欧易）接入为策略信号数据源 + 在 OKX 数据上复跑闸门（2027-01-01，第 1 线程）

> 背景：用户指出 OKX 信号源已接。此前 OKX 只是只读 API 层（`/api/okx/*`），不在 `ResilientProvider` 链路里，策略 K 线一直来自 Gate。本次把 OKX 真正接进策略数据链路，并用它复跑本文的闸门。

### 9.1 改了什么（仅数据层 + 设置页下拉 + 一处 DNS 兜底修复；未动策略逻辑、未动 live 开关）

- 新增 `src/axiom_perp/data/okx_provider.py`：`OkxFuturesProvider`（name=`okx`），实现 DataProvider 接口（`fetch_candles` / `fetch_spec` / `fetch_ticker` / `fetch_forming_bar` / `fetch_funding_history`）。K 线走 `OkxClient.candles`（`BTC-USDT-SWAP` 等永续 id；15m→`15m`、1h→`1H`…；首屏 `/market/candles`、向前翻页 `/market/history-candles?after=`；只保留 `confirm=1`；成交量 = `vol × quanto_multiplier`，即币本位数量）。规格来自 `public/instruments`（`ctVal/ctMult/tickSz/minSz/lotSz` 换算为币本位，OKX 行无 `lever` 字段 → `max_leverage` 默认 20）。ticker 用 24 根 1H 已收盘 K 线合成 + `funding_rate`。
- `src/axiom_perp/data/provider.py`：`ResilientProvider._live[\"okx\"]` 懒加载注册；`execution.exchange ∈ {okx, okex}` 时自动链路为 **okx → gate → ccxt → binance → bybit**（`_okx_venue()`）；显式 `data.provider=\"okx\"` 亦可；OKX 失败时自动回退到下一个源并记录 `last_error`。`data/__init__.py` 导出 `OkxFuturesProvider`。
- `config/settings.json`：`execution.exchange` 由 `gate` 改为 `okx`（`live_trading_enabled=false`、`mode=paper`、`data.provider=auto`、`fallback_synthetic=false` 均未动）。`config/default.json` 与 `config.py` 默认值早已是 `okx`。
- `frontend/src/pages/Settings.tsx`：数据源下拉增加「欧易 OKX 公共永续（SWAP）」选项（未重新 build dist）。
- **DNS 兜底修复**（`src/axiom_perp/data/okx.py`）：`www.okx.reise` 在本机 DNS 时好时坏（`getaddrinfo failed`，而直连其 Cloudflare IP 的 TLS 正常）。原有 `_FallbackBackend.connect_tcp` 只捕获 `OSError`，但 `SyncBackend.connect_tcp` 把 `OSError` 包装成 `httpcore.ConnectError`（非 OSError 子类），兜底从未生效 → 改为同时捕获 `(OSError, httpcore.ConnectError)`。未关闭 TLS 校验、未改 `.env`。
- 测试：新增 `tests/test_okx_provider.py`（10 个离线用例，httpx.MockTransport，覆盖翻页/去未收盘 bar/量换算/周期映射/规格换算/ticker/forming bar/显式 okx/auto 仅 okx 场所优先/失败回退/`fetch_spec` 前置）。

### 9.2 验证结果

- 数据链路：`MarketDataService.candles(\"BTC/USDT:USDT\",\"15m\",1500)` → `source == \"okx\"`，1500 根已收盘 K 线；ETH 同。探测记录 `okx_probe4.json`。
- 测试：`tests/test_okx_provider.py tests/test_okx.py tests/test_data.py tests/test_config.py` → **133 passed, 0 failed**。全量 `pytest -q` 另见 9.4。

### 9.3 在 OKX 数据上复跑基线闸门（当前生效配置）

- 数据：OKX `BTC-USDT-SWAP` / `ETH-USDT-SWAP` 15m，各 **1500 根**已收盘 K 线，2026-12-16 09:00 → 2026-12-31 23:45 UTC（与本文 §4 的 Gate 窗口相差约半小时，属抓取时刻差异）。抓取耗时 4.1 s / 2.7 s。
- 配置（`load_settings()` 实际生效值）：`max_leverage=100`、`max_open_positions=2`、`risk_per_trade_pct=1`、`fee 4 bps`、`slippage 1.5 bps`、`funding 0.01 bps`、日亏 3%、最大回撤 15%、`exchange=okx`、`live_trading_enabled=false`。**注意 `max_leverage=100` 是别的线程后来改的（本文 §1–§7 基线是 3），与 §8 的 lev-3 数字不可直接比较。**
- 闸门口径同本文：随机入场对照 120 trials、seed 20240101、α=0.05，`p<0.05 且百分位≥95`，对 avg_r / total_return_pct / sharpe / win_rate_pct 四个指标都算。

| 配置 | 成交 | 总收益% | 最大回撤% | Sharpe | 胜率% | PF | avg_r | 最高百分位（指标） | 过闸 |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| full · BTC 15m | 20 | −12.44 | 15.93 | −7.63 | 20.0 | 0.35 | −0.647 | 27.5（total_return） | 否 |
| full · ETH 15m | 39 | −12.05 | 15.84 | −7.62 | 20.5 | 0.55 | −0.319 | 12.5（total_return） | 否 |
| ifvg · BTC 15m | 17 | −13.29 | 13.93 | −11.86 | 11.8 | 0.22 | −0.829 | 44.2（total_return） | 否 |
| smc · BTC 15m | 19 | −4.97 | 7.55 | −5.96 | 21.1 | 0.52 | −0.263 | 60.0（total_return） | 否 |
| ote · BTC 15m | 32 | −9.71 | 14.72 | −4.51 | 25.0 | 0.60 | −0.302 | 47.5（total_return/sharpe） | 否 |
| pb · BTC 15m | 0 | 0 | 0 | — | — | — | — | — | 跳过（0 成交） |
| ifvg · ETH 15m | 23 | −9.25 | 14.54 | −6.14 | 21.7 | 0.51 | −0.411 | 50.0（total_return） | 否 |
| smc · ETH 15m | 11 | −3.14 | 5.39 | −5.05 | 9.1 | 0.23 | −0.288 | 65.0（total_return） | 否 |
| ote · ETH 15m | 33 | −8.84 | 13.08 | −6.05 | 27.3 | 0.61 | −0.271 | 23.3（total_return） | 否 |
| pb · ETH 15m | 0 | 0 | 0 | — | — | — | — | — | 跳过（0 成交） |

- **结论：OKX 数据上没有任何一格通过闸门**（全部 `passed=False`，最小 p 值 0.39，最高百分位 65）；所有成交的格收益为负，pb 族 0 成交（与 Gate 相同，置信度上限 68<70）。与 §8 修正口径后在 Gate 上的结论方向一致：当前四族在 15m 上没有稳健优势。
- 成本敏感性（full 配置，OKX 数据）：fee 2→8 bps：BTC −11.14% → −13.08%（成交 25→11），ETH −11.14% → −12.46%；slippage 0.5→4 bps：BTC −11.87% → −12.47%，ETH −12.23% → −13.38%；funding 1→5 bps：BTC −12.51% → −11.72%，ETH −12.06% → −12.09%。费率越高成交越少（引擎在更高成本下入场/止损更易被触发），但方向仍是全负。
- 与 §2 线程的 `docs/okx-strategy-validation.md` 的关系：那是用独立 CSV 路径、6000 根、lev 3、200 trials、含样本外闸门的复验（结论：`orb_break` 双所可复现，`ifvg|BTC 15m` 在 OKX 失效）。本节是**应用自身数据链路**（`MarketDataService → ResilientProvider → okx`）在 1500 根、当前 lev 100 配置下的同闸门口径复跑；两者窗口/杠杆/口径不同，结论互为佐证而非同一实验。
- 复现：`outputs/run_baseline.py`（写入 `outputs/okx_baseline_results.json`）、摘要 `outputs/okx_gate_digest.txt`、探测 `outputs/okx_probe4.json`、测试输出 `outputs/pytest_okx_scope.txt`。

### 9.4 遗留 / 注意

- 全量 `pytest -q`：新增的 `tests/test_community_detector.py`（线程 4 未入库文件）有 6 个失败（swing 索引、FVG 生命周期、retracement 值域、prefix 不变性、时间戳可知性、parity），**与数据层改动无关**，未修；除这 6 个外全部通过。
- `docs/data-paper-report.md` 中「OKX 不接入 MarketDataService」的描述已过时（那是改前状态），未改该文件。
- OKX `instruments` 行无 `lever` 字段 → `max_leverage` 回落 20；真实杠杆上限应以 `private/account/leverage-info` 或 `public/instruments` 的 `lever` 为准（当前为只读公共接口，未取）。
- 未重新构建前端 dist（`frontend/dist` 仍是旧产物），下拉选项要生效需 `npm run build`。
