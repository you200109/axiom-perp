# AXIOM PERP

永续合约 Smart Money Concepts（SMC）量化研究、回测、模拟执行与自动优化终端。默认 paper 模式，实盘通道默认关闭且受双重硬锁保护。本项目仅供研究与教育，不构成投资建议。

## 架构

| 层级 | 位置 | 职责 |
| --- | --- | --- |
| 数据层 | `src/axiom_perp/data/` | ccxt → Binance / Bybit / Gate 公开 REST → 确定性合成数据回退（`data.fallback_synthetic = true`）；CoinGlass 衍生品快照（持仓量、资金费率、爆仓）；Gate 公共微观结构数据（订单簿 / 逐笔成交 / 期权链，`gate_micro.py`，`AXIOM_MICROSTRUCTURE=off` 可关闭）；OKX 公共行情与只读私有账户数据（`okx.py`，`AXIOM_OKX=off` 可关闭） |
| 分析层 | `src/axiom_perp/analysis/` | `SMCEngine` 单遍因果扫描：摆动点、BOS/CHoCH、FVG、订单块、流动性扫损、溢价/折价、OTE 区间、置信度评分；成交量分布与累计 Delta；订单簿失衡/挂单墙/大单挂撤监测（`order_book.py`）、GEX 卡（`gex.py`）、足迹聚合（`footprint.py`）；所有对象按“已知时刻”索引，避免未来函数 |
| 回测与验证 | `src/axiom_perp/backtest/` | 逐根 K 线重放、手续费/滑点/资金费率成本模型、指标统计，以及随机入场对照显著性闸门 |
| 优化层 | `src/axiom_perp/optimize/` | Optuna walk-forward 参数搜索，按训练/样本外切分 |
| 执行与风险 | `src/axiom_perp/execution/`、`src/axiom_perp/risk/` | `PaperDesk` 模拟盘、`LiveBroker` 受硬锁保护的 ccxt 实盘下单、单笔风险/杠杆/回撤/日亏损/持仓数约束 |
| 持久化 | `src/axiom_perp/storage/` | 标准库 `sqlite3`（WAL 模式），默认写入 `var/axiom.db` |
| 服务层 | `src/axiom_perp/api/`、`src/axiom_perp/cli.py` | FastAPI 同时提供 `/api/*` 与构建好的前端静态页；`axiom` CLI 提供 `serve`/`analyze`/`backtest`/`optimize`/`evolve`/`paper`/`settings`/`selftest` |
| 前端 | `frontend/` | React 18 + TypeScript + Vite + ECharts，构建产物 `frontend/dist`，由 `/` 提供 |

配置分层加载：`config/default.json` → `config/settings.json`（用户覆盖）→ 环境变量；`src/axiom_perp/config.py` 会在启动时读取项目根目录 `.env`（`python-dotenv` 为可选依赖）。

## 快速启动

### 本地运行

```powershell
# 1. 复制环境变量样例（不要提交真实密钥）
Copy-Item .env.example .env

# 2. 安装 Python 依赖（Python 3.13 已验证）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt

# 3. （可选）构建前端；未构建时 / 仅提示如何构建，API 仍可用
cd frontend
npm ci
npm run build
cd ..

# 4. 启动服务（默认 127.0.0.1:8000）
.\.venv\Scripts\axiom.exe serve --port 8000
# 或：.\.venv\Scripts\python.exe -m axiom_perp.cli serve
```

Linux / macOS 将 `.\.venv\Scripts\...` 换成 `.venv/bin/...`，`Copy-Item` 换成 `cp`。访问 `http://127.0.0.1:8000`（前端）与 `http://127.0.0.1:8000/docs`（OpenAPI）。开发前端时 `npm run dev` 运行在 `5173`，Vite 已把 `/api`、`/ws` 代理到 `127.0.0.1:8000`。

### Docker 运行

```bash
cp .env.example .env
docker compose up -d --build
```

`Dockerfile` 使用多阶段构建：Node 26 镜像执行 `npm ci && npm run build`，Python 3.13 slim 镜像安装 `requirements.txt` 并拷贝 `frontend/dist`，以非 root 用户 `axiom` 运行 `uvicorn axiom_perp.api.app:app --host 0.0.0.0 --port 8000`。`docker-compose.yml` 将 `./var:/app/var` 挂载为持久化卷，通过 `env_file` 加载 `.env`，映射 `8000:8000` 并健康检查 `GET /api/health`。若不想构建前端，可预先生成 `frontend/dist` 并精简 Dockerfile 的 frontend 阶段。

## 策略研究：PB / IFVG / SMC / OTE

`config/default.json` 默认启用 `["pb", "ifvg", "smc", "ote"]`，默认标的 `BTC/USDT:USDT`、周期 `15m`、最低置信度 `68.0`、最低盈亏比 `1.8`、目标盈亏比 `2.5`；可在 `strategy.enabled_strategies` 与 `PUT /api/settings` 中调整。

- **PB（Pullback Breakout，回踩突破）**：顺趋势结构回踩关键位后突破入场，基础置信度 24。
- **IFVG（Inverted Fair Value Gap，反转公允价值缺口）**：原 FVG 被完全 mitigation/反转后作为新阻力或支撑，基础置信度 28。
- **SMC（结构反转）**：流动性扫损 + CHoCH/BOS + 订单块/FVG 共振，基础置信度 34。
- **OTE（Optimal Trade Entry，最优入场）**：回调至 Fib 0.618–0.79 区间（`ote_start`/`ote_end`）并结合结构确认，基础置信度 26。

信号置信度由 `CONFIDENCE_WEIGHTS` 加权（流动性扫损、结构、订单块、FVG、OTE、趋势对齐、成交量、溢价/折价、RR 等），再经最低置信度、RR、冷却期和最大持仓时间（`max_hold_bars = 96`）过滤。回测使用 `BacktestEngine` 逐根 K 线重放；优化使用 `WalkForwardOptimizer`（Optuna）并规定样本外最低成交数/夏普/收益门槛。

### 量价分布 VP 与累计 Delta（可选启用）

研究路线图 `docs/research-douyin-pyta-vs-opensource.md` 中性价比最高的两项增量已落地，全部仅用 OHLCV 近似、无新增数据源，且严格因果（第 i 根 K 线的输出只读取 `<= i` 的 K 线）：

- **成交量分布（Volume Profile）**：近 `vp_lookback = 96` 根 K 线的成交量按每根 K 线的高低区间均匀分配到 `vp_bins = 32` 个价格档，得到 POC（成交量最大价格档中点）与价值区 VAH/VAL（从 POC 起逐档向成交量更大的一侧扩展，直到覆盖 `vp_value_area_pct = 0.70` 的窗口成交量）。仪表盘输出价值区矩形、POC/VAH/VAL 价格线与滚动序列。
- **累计 Delta 近似**：`delta = volume × ((close − low) − (high − close)) / (high − low)`（收盘越靠近高点越偏买方），累计求和得 CVD；在已确认的摆动高/低点上比较价格与 CVD 形成常规背离（价格更高高点 + CVD 走低 = 看跌背离；价格更低低点 + CVD 抬高 = 看涨背离），强度为 CVD 缺口除以两枢轴间的累计绝对 Delta，低于 `vp_divergence_min_strength = 0.05` 忽略。背离在枢轴被确认的那根 K 线才可见。
- **策略族 `vp`（默认关闭，需显式启用）**：`strategy.enabled_strategies` 默认仍为 `["pb", "ifvg", "smc", "ote"]`，不改变既有回测结果；加入 `"vp"` 后启用两类形态——① Delta 背离（折价看涨 / 溢价看跌，确认 K 线 Delta 同向、放量与近期同向 CHoCH 时加分，`vp_structure_lookback = 6`）；② POC 收复（收盘重新站上/跌破 POC 且当根 Delta 与均线趋势同向，仍位于 POC-VAH / VAL-POC 价值区内）。
- **显著性闸门**：`vp` 与其他策略共用同一随机入场对照，`POST /api/validate` 与 `POST /api/backtest` 可直接检验，例如请求体 `{"config": {"enabled_strategies": ["vp"]}}`。未通过显著性检验前不应视为具备 edge，模拟盘 `PaperDesk` 也只会跟踪 `enabled_strategies` 中的策略。

### 微观结构：订单簿深度 · GEX 卡 · 足迹图（路线图 3–5）

三项均只用 Gate.io **公共**接口（无需 API Key，见 `src/axiom_perp/data/gate_micro.py`），由 `httpx` 带 TTL 缓存（订单簿 1 秒、逐笔 30 秒、期权链 60 秒、合约信息 1 小时）与失败冷却（30 秒）请求；任何一项不可用时返回 `available = false` 与中文原因，绝不影响其余仪表盘。设置 `AXIOM_MICROSTRUCTURE=off`（或 `0`/`false`/`no`）可整体关闭微观结构请求。**三者都不是可交易信号**：没有新增策略族，`enabled_strategies` 默认值不变，随机入场显著性闸门也未改动——若日后把其中任何一项做成信号，必须先过闸门。

- **订单簿深度**（`analysis/order_book.py`，`GET /api/orderbook`）：取永续合约 300 档快照，输出中间价、价差（bps）、±5/10/25/50 bps 分带宽买卖名义与失衡（`imbalance = (bid − ask) / (bid + ask)`，主带宽 ±10 bps，`|imbalance| ≥ 0.15` 记为买盘/卖盘占优）、全深度失衡。**流动性墙** = 档位名义 ≥ 4× 该侧档位平均名义（平均而非中位数：Gate 盘口有大量 1 张挂单，中位数会让倍数失真）且 ≥ 5 万美元。**大单挂入/撤单监测**（`OrderBookMonitor`）对相邻两次快照逐档差分（相同 `book_id` 跳过），只记录 |Δ名义| ≥ `max(5 万美元, 5 × 上一快照档位平均名义)` 的变化；阈值随盘口规模自适应。挂单变化只代表挂单意图，撤单不等于成交。仪表盘“盘口失衡与挂单墙”卡片展示上述指标与最近事件，每次仪表盘刷新都会喂给监测器累积事件。
- **GEX 卡**（`analysis/gex.py`，`GET /api/gex`）：用 Gate 期权链（`/options/tickers` + `/options/contracts`，`position_size` 为全市场单边持仓张数）计算做市商 Gamma 暴露。**单位已用 Black–Scholes（r = 0）数值核对**：Gate 返回的 `gamma` 是每 1 单位标的的原始 BS Gamma（d²V/dS²），不是 `S·Γ`，不要再除以现价。每张合约 `GEX_per_$1 = sign · gamma · OI张数 · multiplier · S`，`GEX_per_1% = GEX_per_$1 × S × 0.01`；`sign = +1`（Call）/ `−1`（Put）是“客户买 Call、卖 Put，做市商反向持有”的通用启发式，**并非交易所真实做市商持仓**。同时给出两种 Gamma 翻转位：`ladder`（按行权价升序累计净 GEX 的过零点，线性插值）与 `repriced`（±25% 网格、步长 0.05%、粘性行权价 IV 重定价整条链后的过零点，gammagrid 思路），仅保留跨越 0.01% 峰值幅度的过零；主翻转位优先取近月（≤30 天）`repriced`，缺省回退 `ladder` 或全链，网格内无过零时为 `null`。卡片还给出近月净 GEX、Call/Put 分项、近月 |GEX| 最大的行权价（gamma pin 候选）与全期限排行。**正 Gamma 只抑制波动、负 Gamma 放大波动，不产生方向性 alpha**——GEX 仅作仓位与止盈节奏的风控上下文（响应内 `disclaimer` 与 `dealer_assumption` 字段即此声明）。
- **足迹图**（`analysis/footprint.py`，`GET /api/footprint`）：Gate 逐笔成交没有 `role` 字段，但 `size` 是带符号的张数（正 = 主动买，负 = 主动卖），据此按 `bucket_ms` 聚合每根 K 线的价位买卖量、Delta、累计 Delta、POC（成交量最大价位）与单档失衡标记（某价位买量 ≥ 3× 卖量记买失衡，反之为卖失衡；单档规则较粗、无最小成交量门槛，**不是可交易信号**）。仪表盘足迹卡固定使用 **1 分钟桶**（与图表周期无关；3 分钟窗口、最多 3 页），OHLCV 回退仍用图表周期 K 线。`/trades` 每页最多 1000 笔，分页从 `to` 向前滚动并按 id 去重；页数用尽仍有缺口时 `partial = true` 并给出 `coverage_pct`（窗口首尾成交时间跨度 / 请求窗口），成交高峰时覆盖可能不完整，卡片以“部分覆盖”徽标提示。逐笔不可用时回退为路线图建议的 OHLCV 近似（`mode = "ohlcv_approx"`，与累计 Delta 相同的收盘位置近似，无价位分布，`reason` 说明回退原因）。

### OKX 数据接入（公共行情 + 只读私有账户数据）

`src/axiom_perp/data/okx.py` 的 `OkxClient` 通过 OKX REST API v5 提供两类数据：**公共行情**（无需 Key：K 线、订单簿 ≤400 档、逐笔成交与 3 个月历史成交、合约元数据 `ctVal`/`ctMult`/`tickSz`/`stk`/`optType`/`expTime`、资金费率与历史、期权 Greeks `opt-summary`、持仓量 `open-interest`、tick bands）与**只读私有账户数据**（需要 Key + Secret + Passphrase：`orders-pending`、`orders-history` 7 天 / `orders-history-archive` 3 个月、`fills` 3 天 / `fills-history` 3 个月、`bills` 7 天 / `bills-archive` 3 个月）。客户端带 TTL 缓存与失败冷却（30 秒），**不包含任何下单/撤单接口**；私有请求按 `base64(HMAC-SHA256(secret, timestamp + METHOD + requestPathWithQuery + body))` 签名并带 `OK-ACCESS-*` 请求头。

环境变量：`AXIOM_OKX=off`（或 `0`/`false`/`no`）关闭全部 OKX 请求；`OKX_API_KEY` / `OKX_API_SECRET` / `OKX_PASSPHRASE` 仅从环境变量或 `.env` 读取，**绝不写入仓库**；`OKX_SIMULATED=1` 表示模拟盘（附加 `x-simulated-trading: 1`）；`OKX_BASE_URL` 覆盖基地址（测试/代理，私有请求必须为 `https://`）。环境变量在进程启动时读取一次，修改 `.env` 后需重启服务。这些密钥只用于只读账户数据，**不会**打开实盘交易——实盘仍受 `AXIOM_ENABLE_LIVE` 与 `AXIOM_API_KEY` / `AXIOM_API_SECRET` 的独立硬锁保护。

分析层全部复用现有实现：`/api/okx/orderbook` 走 `analysis/order_book.py`，`/api/okx/trades` 走 `analysis/footprint.py`（逐笔不可用时回退 OHLCV 近似），`/api/okx/gex` 走 `analysis/gex.py`（`opt-summary` + `open-interest` + `instruments`，**仅作风控上下文，非方向信号**）。所有 `/api/okx/*` 端点永不抛异常，失败时返回 `available = false` 与中文原因。OKX 数据只通过 `/api/okx/*` 提供：不嵌入 `/api/dashboard` 的 Gate 卡片，也不作为 ccxt 主行情 provider（`data.provider` 仍为 auto / gate / binance / bybit / synthetic）。`/api/okx/orders`、`/api/okx/fills` 的 `inst_type` 仅接受 `SPOT`/`MARGIN`/`SWAP`/`FUTURES`/`OPTION`；CORS 默认只允许本机来源（`AXIOM_CORS_ORIGINS` 可覆盖），私有端点与其余 `/api/*` 一样依赖本机访问控制，请勿把带密钥的实例暴露到公网。

**注意**：开发机器上 `okx.com` 无法直连（2026-12-31 实测超时），客户端目前仅由离线 `MockTransport` 测试覆盖，**未做实时联调**；首次在可访问 `www.okx.com` 的机器上启用时请先逐个调用端点确认 `available`。使用只读权限的 Key 并绑定 IP 白名单；粘贴到聊天中的密钥应立即轮换。完整接口表、签名细节、单位口径（`sz × ctVal × ctMult`、`markVol` 百分比换算）与历史数据下载说明见 [`docs/okx-data-guide.md`](docs/okx-data-guide.md)。

### 自迭代（Evolution Loop，默认关闭）

`optimize/evolution.py` 把 `EvolutionConfig` 接成真正的自迭代闭环：`settings.evolution.enabled = true` 时，服务启动后在后台线程按 `interval_minutes`（默认 240）运行一次；也可用 CLI `axiom evolve` 或 `POST /api/evolution/run` 手动触发一次。每次运行在 `symbol`/`timeframe`（默认 `BTC/USDT:USDT`、`1h`、`limit = 1400`）上执行 `trials`（默认 24）次 walk-forward 搜索，**只有全部闸门通过**才把候选参数写入 `settings.json` 的 `strategy`（以及 `trading.risk_per_trade_pct`），否则保持配置不变并记录原因：

1. 随机入场对照显著性检验通过（`significance.result.passed = true`）；
2. 样本外门槛：`min_oos_trades = 8`、`min_oos_sharpe = 0.0`、`min_oos_return_pct = -2.0`；
3. 参数平原检测 `plateau.flat = true`（候选不能是孤立的尖峰）；
4. 参数全部在可采纳白名单 `ADOPTABLE_KEYS` 内（`min_confidence`、`min_rr`、`target_rr`、`swing_length`、`order_block_lookback`、`stop_buffer_atr`、`signal_cooldown_bars`、`ote_start`、`ote_end`、`risk_per_trade_pct`）。

自迭代永远不会触碰实盘开关。历史记录写入 SQLite（`kind = "evolution"`），可通过 `GET /api/evolution?limit=` 查询配置与最近运行。walk-forward 优化器同样对每个候选执行上述样本外门槛（`oos_gates`），未通过者不会被标记为可晋升。

## 风险与显著性闸门

- **风险约束**：`risk_per_trade_pct = 1.0`、`max_leverage = 3.0`、`max_drawdown_pct = 15.0`、`daily_loss_limit_pct = 3.0`、`max_open_positions = 1`；成本模型含 `fee_bps = 4.0`、`slippage_bps = 1.5`、`funding_rate_bps = 1.0`；`stop_buffer_atr = 0.18`、`break_even_after_r = 1.0`。
- **显著性闸门**：`POST /api/validate` 与每次 `/api/backtest` 都会构建零假设——同一批 K 线、同一成本模型、同一风险模型、同一止损/止盈几何，但**随机选择入场 K 线**。只有当策略观察指标位于随机分布第 95 百分位以上且单侧 p 值低于 `alpha`（默认 0.05）时，才标记为具备统计证据的 edge；否则标记为不显著，防止把噪声当策略。

## Paper 默认与实盘双重硬锁

默认 `execution.mode = "paper"`、`execution.live_trading_enabled = false`、`AXIOM_ENABLE_LIVE=false`、`AXIOM_TESTNET=true`，模拟账户初始权益 10000。

`POST /api/live/order` 与 `LiveBroker` 要求**同时满足**以下条件，任一缺失即返回 403 并给出具体原因：

1. 持久化设置 `execution.live_trading_enabled = true`；
2. 进程环境变量 `AXIOM_ENABLE_LIVE=true`（或 `1`/`yes`）；
3. `execution.mode = "live"`；
4. 已配置 `AXIOM_API_KEY` 与 `AXIOM_API_SECRET`（`AXIOM_EXCHANGE` 默认 `binanceusdm`）。

环境变量只能收紧权限，不能单独打开实盘；上线前请先在交易所测试网（`AXIOM_TESTNET=true`）完成演练，并限制 API 权限与 IP 白名单。

## TradingView Webhook 官方约束

`POST /api/tv/webhook` 的设计尊重 [TradingView Webhook 官方约束](https://www.tradingview.com/support/solutions/43000529348-how-to-configure-webhook-alerts/)：

- **仅 POST**，告警必须在 **3 秒**内响应。处理器只做解析、去重、限流与审计，绝不同步访问交易所；5xx 会触发 TradingView 最多 3 次重投（间隔 5 秒）。
- **不支持自定义 header 或请求签名**，因此密钥放在 `alert_message` 的 JSON 正文里（如 `{"secret":"...","symbol":"BTC/USDT:USDT","side":"buy"}`），并设置 `AXIOM_TV_WEBHOOK_SECRET` 校验；可用 `AXIOM_TV_ALLOWED_IPS` 限制来源 IP。
- TradingView 告警频率上限为 **15 条 / 3 分钟**，服务端 `allow_webhook` 同步实施 15 条/3 分钟限流（超限返回 429），并用 `event_key` 幂等去重重复投递。
- 官方 Webhook 出站 IPv4 源 IP：`52.89.214.238`、`34.212.75.30`、`54.218.53.128`、`52.32.178.7`。如需 IP 白名单，配置 `AXIOM_TV_ALLOWED_IPS=52.89.214.238,34.212.75.30,54.218.53.128,52.32.178.7`（反向代理后需正确传递 `X-Forwarded-For`）。
- Pine Script 示例告警写法：

```pinescript
//@version=5
strategy("AXIOM Alert", overlay=true)
alert(freq_once_per_bar_close, alert_message='{"secret":"REPLACE_ME","symbol":"{{ticker}}","timeframe":"{{interval}}","side":"buy","strategy":"smc","confidence":75}')
```

## CoinGlass 配置与降级

在 `.env` 中设置 `COINGLASS_API_KEY` 即可启用衍生品数据（open interest、资金费率、爆仓），请求头为 `CG-API-KEY`，访问 `open-api-v4.coinglass.com` 的三个 v4 端点并带 60 秒缓存。未配置密钥时 `/api/derivatives` 与仪表盘衍生品卡片返回 `available = false` 及中文原因（如“未配置 COINGLASS_API_KEY，衍生品数据不可用。”），其余功能照常运行，绝不影响行情/回测/模拟盘。

## API 端点表

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 存活探针、版本、实盘开关状态、数据源、模拟盘运行状态 |
| GET | `/api/dashboard` | 仪表盘综合数据（K 线、SMC 叠加、信号、衍生品快照，以及 `orderbook` / `gex` / `footprint` 三张微观结构卡），支持 `symbol`、`timeframe` |
| GET | `/api/derivatives` | CoinGlass 衍生品快照，支持 `symbol`、`exchange` |
| GET | `/api/orderbook` | Gate 订单簿 300 档：价差、分带宽失衡、挂单墙与大单挂入/撤单事件，支持 `symbol`、`limit` 1–300 |
| GET | `/api/gex` | Gate 期权链 GEX 卡：净 GEX、近月 GEX、Gamma 翻转位（ladder / repriced）、gamma pin，支持 `symbol` |
| GET | `/api/footprint` | 逐笔成交足迹聚合，OHLCV 近似回退；支持 `symbol`、`timeframe`、`minutes` 1–60、`bucket_ms` 1000–3600000、`max_pages` 1–10 |
| GET | `/api/okx/instruments` | OKX 永续合约 + 期权族合约列表；支持 `symbol` |
| GET | `/api/okx/candles` | OKX 已确认 K 线（仅 `confirm = 1`）；支持 `symbol`、`timeframe`、`limit` 1–300 |
| GET | `/api/okx/orderbook` | OKX 订单簿快照：价差、分带宽失衡、挂单墙；支持 `symbol`、`sz` 1–400 |
| GET | `/api/okx/trades` | OKX 带符号成交的足迹聚合，OHLCV 近似回退；支持 `symbol`、`minutes` 1–60、`max_pages` 1–10 |
| GET | `/api/okx/funding` | OKX 永续合约当前资金费率；支持 `symbol` |
| GET | `/api/okx/gex` | OKX 期权链 GEX（`opt-summary` + `open-interest`），仅作风控上下文；支持 `symbol` |
| GET | `/api/okx/orders-pending` | 只读 OKX 当前未完成委托（挂单，单次最多 100 条）；支持 `inst_type`（默认 `SWAP`） |
| GET | `/api/okx/orders` | 只读 OKX 历史委托（7 天 / `archive=true` 3 个月）；支持 `inst_type`（默认 `SWAP`）、`archive` |
| GET | `/api/okx/fills` | 只读 OKX 成交明细（3 天 / `archive=true` 3 个月）；支持 `inst_type`（默认 `SWAP`）、`archive` |
| GET | `/api/okx/bills` | 只读 OKX 账户账单（7 天 / `archive=true` 3 个月）；支持 `archive` |
| POST | `/api/backtest` | 运行历史回测并返回完整报告与显著性结果 |
| POST | `/api/validate` | 独立的随机入场对照显著性检验 |
| POST | `/api/optimize` | 提交 walk-forward 优化任务 |
| GET | `/api/optimize/{run_id}` | 查询优化任务进度与结果 |
| GET | `/api/evolution` | 自迭代配置与最近运行记录（`limit` 1–50） |
| POST | `/api/evolution/run` | 立即执行一次 walk-forward 自迭代（`seed`、`trials` 1–200），全部闸门通过才会写入参数 |
| GET | `/api/paper` | 模拟盘当前快照 |
| POST | `/api/paper/start` | 启动模拟盘循环 |
| POST | `/api/paper/stop` | 停止模拟盘循环（不平仓） |
| POST | `/api/paper/reset` | 重置模拟账户到初始权益 |
| GET | `/api/settings` | 读取当前配置 |
| PUT | `/api/settings` | 合并并持久化部分配置 |
| GET | `/api/runs` | 最近回测与优化历史（`limit` 1–100） |
| GET | `/api/live/status` | 实盘通道各开关状态与阻塞原因 |
| POST | `/api/live/order` | 实盘下单；所有安全开关未全开时返回 403 |
| POST | `/api/tv/webhook` | TradingView 告警接收、密钥校验、限流与幂等去重 |
| WS | `/ws/paper` | 推送模拟盘快照 |
| GET | `/` | 前端 SPA（构建产物存在时） |

## 诚实风险披露

独立研究（例如 [`FibAlgo/smart-money-concepts-backtest`](https://github.com/FibAlgo/smart-money-concepts-backtest)）将 SMC 规则与随机市场对照比较，发现其命中率与随机入场难以区分。SMC 的图形语言（结构、订单块、FVG、OTE）具有解释力，但**并不天然具备可验证的统计优势**。这正是本项目内置随机对照显著性闸门的原因：不把好看的回测曲线当成 edge，而是要求结果与同一成本/风险模型下的随机分布显著分离。

此外：真实永续合约存在资金费率、滑点、深度不足、交易所限流、断线与 API 密钥风险；合成数据只用于离线验证链路，绝不能代表真实市场；历史表现不预示未来收益。微观结构数据同样有局限：盘口挂单可随时撤销（大单挂入/撤单不等于成交），GEX 的做市商方向是基于公开持仓的启发式假设而非真实做市商账本，逐笔足迹在成交高峰时可能只覆盖窗口的一部分（见 `partial` / `coverage_pct`），OHLCV 近似 Delta 不含任何价位信息。请仅用可承受损失的资金，并先在 paper 与测试网充分验证。

## 开源许可清单

| 组件 | 许可 | 用途 |
| --- | --- | --- |
| [ccxt](https://github.com/ccxt/ccxt) | MIT | 统一交易所与实盘下单适配 |
| [optuna](https://github.com/optuna/optuna) | MIT | Walk-forward 参数优化 |
| [quantstats](https://github.com/ranaroussi/quantstats) | Apache-2.0 | 开发依赖，量化绩效分析 |
| [smartmoneyconcepts](https://github.com/joshyattridge/smart-money-concepts) | MIT | 开发依赖，SMC 指标对照 |
| [FastAPI](https://github.com/fastapi/fastapi) | MIT | HTTP API 与静态页面服务 |
| [React](https://github.com/facebook/react) | MIT | 前端 UI |
| [ECharts](https://github.com/apache/echarts) | Apache-2.0 | 前端 K 线与指标图表 |

其他依赖（如 pandas BSD-3-Clause、numpy BSD-3-Clause、scipy BSD-3-Clause、uvicorn BSD-3-Clause、httpx BSD-3-Clause、pydantic MIT）亦为开源许可；部署前请按实际依赖树复核合规要求。
