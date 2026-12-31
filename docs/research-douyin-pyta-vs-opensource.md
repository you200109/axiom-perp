# 抖音博主交易方法拆解 & 开源替代方案

> 调研日期：2026-12-30 · 数据源：抖音公开接口、博主官网、GitHub API / MCP
> 结论优先级：**先看清对方卖什么，再决定要不要抄他的方法**

---

## 一、这个博主是谁

| 项 | 值 |
|---|---|
| 昵称 | **鑫淼亿-PYTA交易分享会** |
| 抖音号 | 61499277807 |
| sec_uid | `MS4wLjABAAAArN25m6pjqJLE_BgIsANFUJKSPcJfAaMOOCOTE8igpAPRWlUuwABDaA1dn_fbrD2M` |
| 粉丝 | 126,000 |
| 作品数 | 414 |
| 获赞 | 378,688 |
| 简介 | 👇点击商家了解做市 / --PYTA巅峰交易分享会-- /【2月2日-2月4日线下课】/ 感谢关注 |
| 账号类型 | 企业号（`is_biz_account: 1`） |

**定位判定：这是 PYTA 巅峰交易学院（pytatm.com）的招生营销号**，创始人是易天循（"天循老师"）。简介直接挂了"点击商家""线下课"，说明核心商业模式是**卖课**，不是分享交易记录。

---

## 二、他讲的方法到底是什么（技术拆解）

扒自其官网 pytatm.com 与课程大纲，方法论叫 **"市场微观结构交易"（Market Microstructure）**，核心是**从"看 K 线"升级到"看订单簿"**：

### 1. 四层透视体系
| 层 | 看什么 | 工具 |
|---|---|---|
| L1 散户层 | K 线（被贬为"滞后信息的视觉陷阱"） | 传统图表 |
| L2 订单簿层 | **盘口热力图**——流动性被消耗/重建的区域、欺骗区 | Bookmap |
| L3 成交层 | **足迹图（footprint）+ 气泡图**——每价位 Bid/Ask 成交量、大单足迹 | ATAS / Bookmap |
| L4 衍生品层 | **正负 Gamma 敞口**——做市商对冲盘的强制买卖压力 | 期权链 / GEX 数据 |

### 2. 具体技术点（可直接落地的）
- **DOM 盘口读取**：主动订单 vs 被动订单的博弈，谁在消耗流动性、谁在提供流动性
- **POC（Point of Control）与正态分布**：单根 K 线内部的成交量分布，找价值区域
- **流动性猎杀（stop run）**：识别做市商"盯着你的止损"的扫单行为
- **Gamma 逻辑**：
  - 正 Gamma → 做市商越涨越卖、越跌越买 → **压制波动**，适合高胜率小盈亏比
  - 负 Gamma → 做市商被迫追涨杀跌 → **放大单边**，适合低胜率高盈亏比
- **剥头皮（scalping）**：不等 K 线收线，靠盘口实时判断，抓小幅波动

### 3. 可信度评估 ⚠️

| 判断 | 依据 |
|---|---|
| ✅ 方法本身**是真实存在的** | 订单流、订单簿热力图、足迹图、GEX 都是机构与专业日内交易者的真实工具，不是玄学 |
| ⚠️ 叙事**高度营销化** | 官网称"每一笔背后是千亿级对冲基金（world quant）验证考量排名过的数学逻辑"——这类表述无任何可验证来源，属典型话术 |
| ⚠️ **无公开可审计业绩** | 官网只有"学员评价""实盘做单记录"截图，无第三方托管、无交易所流水、无连续净值曲线 |
| 🚩 商业模式是**卖课** | 线下课 2 月 2-4 日、盘口阅读课等付费产品；B 站有同类"交易大师"翻车爆料视频（德派 2.5w 被坑、交易记录作假、卖指标抽佣） |
| 🚩 门槛与宣称不匹配 | 真做市商靠的是**撮合返佣 + 库存管理 + 极低延迟**，散户用 Bookmap 看热力图无法复制这个优势；"像发牌者一样稳定收益"在零售环境下不成立 |

**一句话**：方法论的**名词**是真的（order flow / DOM / footprint / GEX），但**"跟着做市商吃肉"这个因果链是营销话术**。真正有价值的部分是"用订单流数据做入场择时"，这部分完全可以自己用开源工具做，不必买课。

---

## 三、开源替代方案（重点：不用买课也能做）

### A. 订单簿热力图 / Bookmap 替代

| 仓库 | ★ | 语言 | 说明 |
|---|---|---|---|
| [Karlheinzniebuhr/LiquidityMapperFast](https://github.com/Karlheinzniebuhr/LiquidityMapperFast) | 205 | TypeScript | **首选**。免费开源实时流动性热力图 + 订单簿 + 足迹图，覆盖 BTC 及约 150 个币、11 个现货/永续市场，浏览器直接跑，无需注册 |
| [HannesKapsch/open-dom-heatmap](https://github.com/HannesKapsch/open-dom-heatmap) | 8 | — | Bookmap 风格 DOM/订单簿热力图引擎，稳定配色 + 并行回填 + 快速 canvas 渲染，适合嵌入自研 |
| [ranajahanzaib/hyperliquid-market-depth-analyzer](https://github.com/ranajahanzaib/hyperliquid-market-depth-analyzer) | 3 | — | Hyperliquid 历史订单簿深度分析 + 确定性滑点模拟器（Rust/Axum/DuckDB/Next.js） |

### B. 足迹图 / 订单流 / 成交量分布

| 仓库 | ★ | 语言 | 说明 |
|---|---|---|---|
| [mahmoud20138/OrderFlow-Analysis-Pro](https://github.com/mahmoud20138/OrderFlow-Analysis-Pro) | 95 | Python | **最贴近 AXIOM 技术栈**。Bybit + MT5 数据源，足迹图、delta 分析、POC/VAH/VAL、HVN/LVN、吸收/衰竭检测 |
| [srlcarlg/srl-python-indicators](https://github.com/srlcarlg/srl-python-indicators) | 70 | Python | 订单流 tick、Volume/TPO Profile，基于 mplfinance，纯指标库易集成 |
| [ModdySwag/ModFlow-OrderFlow-Analysis-Suite](https://github.com/ModdySwag/ModFlow-OrderFlow-Analysis-Suite) | 10 | — | 桌面级订单流套件：实时足迹、累积 delta、成交量分布、DOM、tape、热力图、回放 |

### C. Gamma 敞口（GEX）/ 做市商对冲逻辑

| 仓库 | ★ | 语言 | 说明 |
|---|---|---|---|
| [gammagrid/gammagrid](https://github.com/gammagrid/gammagrid) | 120 | Python | **首选**。开源 GEX + 持仓仪表盘：dealer GEX、max pain、未平仓、IV 曲面，可自托管、用免费行情 |
| [EazyDuz1t/EzOptions-Schwab](https://github.com/EazyDuz1t/EzOptions-Schwab) | 58 | — | Schwab 实时 GEX/DEX/vanna/charm 分 strike 仪表盘 |
| [3YI29/gex-key-levels](https://github.com/3YI29/gex-key-levels) | 45 | — | 美股/指数 GEX 关键位桌面仪表盘 |
| [sfdcShrikant/crypto-gamma-dashboard](https://github.com/sfdcShrikant/crypto-gamma-dashboard) | 2 | — | **加密期权** gamma 敞口（Binance 欧式期权），与永续合约最相关 |

> 注：加密永续本身没有 gamma，GEX 逻辑只在其标的（BTC/ETH 期权）上成立。这是把传统做市商逻辑搬到 crypto 时最容易搞错的一点。

### D. SMC / 结构分析（AXIOM 已实现，可对照校准）

| 仓库 | ★ | 说明 |
|---|---|---|
| [joshyattridge/smart-money-concepts](https://github.com/joshyattridge/smart-money-concepts) | **2,384** | 最成熟的 ICT/SMC Python 库：OB、FVG、Liquidity、Swing High/Low、BOS、CHoCH |
| [smtlab/smartmoneyconcepts](https://github.com/smtlab/smartmoneyconcepts) | — | 同类早期实现，API 更轻 |

### E. 回测 / 执行引擎（造轮子前必看）

| 仓库 | ★ | 许可 | 说明 |
|---|---|---|---|
| [freqtrade/freqtrade](https://github.com/freqtrade/freqtrade) | **58,535** | GPL-3.0 | 最活跃的加密交易框架，含回测 + hyperopt + dry-run；FreqAI 支持 ML |
| [microsoft/qlib](https://github.com/microsoft/qlib) | 51,695 | MIT | AI 量化平台，因子/模型/回测全链 |
| [vnpy/vnpy](https://github.com/vnpy/vnpy) | 46,920 | MIT | 国内最主流量化框架，事件驱动，中文生态好 |
| [ccxt/ccxt](https://github.com/ccxt/ccxt) | 45,413 | MIT | **AXIOM 已在用**。统一 100+ 交易所 API |
| [nautechsystems/nautilus_trader](https://github.com/nautechsystems/nautilus_trader) | 32,968 | LGPL-3.0 | Rust 原生生产级撮合引擎，事件溯源、确定性回测 |
| [mementum/backtrader](https://github.com/mementum/backtrader) | 23,992 | GPL-3.0 | 经典，但**已停更（2024-08）**，不建议新项目依赖 |
| [hummingbot/hummingbot](https://github.com/hummingbot/hummingbot) | 21,927 | Apache-2.0 | 做市/套利机器人，318 个交易所与 DEX 连接器 |
| [polakowo/vectorbt](https://github.com/polakowo/vectorbt) | 10,360 | — | 向量化回测，参数扫描极快，适合大规模网格 |
| [jesse-ai/jesse](https://github.com/jesse-ai/jesse) | 8,965 | MIT | 策略语法干净、回测准确；**实盘需付费版** |
| [nkaz001/hftbacktest](https://github.com/nkaz001/hftbacktest) | 5,293 | — | 高频/做市回测，**正确处理订单簿队列位置与延迟**——做微观结构回测的正确工具 |

---

## 四、对 AXIOM PERP 的具体建议

### 现状差距
AXIOM 目前做的是 **SMC 结构分析**（订单块、FVG、结构突破、OTE），这属于"K 线派"的高级形态。**博主方法的 L2/L3/L4 三层（盘口、足迹、Gamma）AXIOM 完全没有**。（2026-12-31 更新：三层已按下方第 3–5 条补齐为只读分析与风控上下文，尚未产生任何经显著性闸门验证的信号。同日另接入 OKX 作为第二个数据源：`data/okx.py` 提供公共行情与只读私有账户数据，对应 `/api/okx/orderbook`、`/api/okx/trades`、`/api/okx/gex` 等端点，见 `docs/okx-data-guide.md`；仪表盘卡片仍读 Gate。）

### 可落地的增量（按性价比排序）

1. **【高性价比】加成交量分布（Volume Profile）** — ✅ 已落地：`analysis/volume_profile.py` 的 `VolumeProfileCalculator` 用 OHLCV 近似 POC/VAH/VAL（`vp_lookback=96`、`vp_bins=32`、`vp_value_area_pct=0.70`），引擎输出 `volume_profile` 与滚动序列，仪表盘叠加价值区与 POC/VAH/VAL 价格线。
2. **【高性价比】加累积 delta 近似** — ✅ 已落地：`bar_delta` / `cumulative_delta`（close 在 bar 内位置 + volume），`DeltaDivergenceTracker` 在已确认摆动点上检测看涨/看跌背离并输出强度；仪表盘叠加背离标记与累计 Delta。
3. **【中】接订单簿深度** — ✅ 已落地：`data/gate_micro.py` + `analysis/order_book.py` 改用 Gate 公共 300 档盘口（`/futures/usdt/order_book`，httpx 缓存 + 失败冷却，`AXIOM_MICROSTRUCTURE=off` 可整体关闭；未走 ccxt `fetch_order_book`），输出价差、±5/10/25/50 bps 分带宽失衡、流动性墙（≥4× 档位平均名义且 ≥5 万美元）与 `OrderBookMonitor` 相邻快照差分得到的大单挂入/撤单事件；`GET /api/orderbook` 与仪表盘“盘口失衡与挂单墙”卡片。热力图未做（`LiquidityMapperFast` 仅作参考）；挂单可撤，事件不等于成交，未作为可交易信号。
4. **【中】GEX 卡片** — ✅ 已落地：`data/gate_micro.py` + `analysis/gex.py` 取 Gate 期权链（公开 `/options/tickers` + `/options/contracts`，BTC/ETH 等有期权的标的；Binance 期权接口在该网络不可达），输出全期限/近月净 GEX、Call/Put 分项、两种 Gamma 翻转位（阶梯累计过零 `ladder` 与 ±25% 粘性 IV 重定价 `repriced`）、gamma pin 候选；`GET /api/gex` 与仪表盘 GEX 卡，带 `disclaimer` / `dealer_assumption` 声明。Gate 的 `gamma` 经 BS 数值核对为原始 Γ（非 S·Γ），做市商方向为通用启发式。仅作风控上下文：没有生成任何方向信号，也**未**接入仓位/止盈规则，更未过显著性闸门（按第 6 条，若要做成信号必须先过闸门）。
5. **【低】足迹图** — ✅ 已落地（数据源前提已满足）：Gate `/futures/usdt/trades` 的 `size` 带符号（无 `role` 字段），`analysis/footprint.py` 按 1 分钟桶聚合每价位主动买/卖量、Delta、POC 与单档失衡（≥3×，单档粗规则），`GET /api/footprint` 与仪表盘足迹卡；分页 1000 笔/页，覆盖不足时标记 `partial` / `coverage_pct`，逐笔不可用时回退为路线图建议的 OHLCV 近似（`mode = "ohlcv_approx"`）。逐笔成交落库的高频存储未做。
6. **【必做】把"随机对照显著性检验"扩展到新因子** — ✅ 已落地：`vp` 策略族（POC 收复 + Delta 背离，默认关闭、需在 `enabled_strategies` 显式启用）与既有策略共用同一随机入场对照，`POST /api/validate`（如 `{"config": {"enabled_strategies": ["vp"]}}`）与 `POST /api/backtest` 可直接检验。**结论以闸门输出为准：未通过显著性检验（p ≥ alpha 或未达第 95 百分位）前不得视为具备 edge。** 任何后续新信号（GEX 等）也必须过这个闸门，否则不许上。

### 明确不建议做的
- ❌ 不要试图"复制做市商优势"——那需要撮合返佣、库存管理、微秒级延迟，零售环境不可能
- ❌ 不要引入 Bookmap 订阅（月费高），`LiquidityMapperFast` 已覆盖大部分可视化需求
- ❌ 不要信"正 Gamma 就必涨/必跌"——它只影响**波动率结构**，不产生方向性 alpha

---

## 五、一句话总结

> 博主卖的是**"做市商视角"的叙事**，但去掉营销包装后，内核是**订单流 + 订单簿 + 成交量分布 + Gamma 敞口**这四个真实存在的分析维度。
> 这四样**全部有成熟开源实现**（见第三节），而且 AXIOM 的 SMC 底座正好缺这四块。
> **不用买课，把钱花在把 Volume Profile 和 delta 接进 AXIOM 并用显著性检验验证上。**
