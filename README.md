# AXIOM PERP

永续合约 Smart Money Concepts（SMC）量化研究、回测、模拟执行与自动优化终端。默认 paper 模式，实盘通道默认关闭且受双重硬锁保护。本项目仅供研究与教育，不构成投资建议。

## 架构

| 层级 | 位置 | 职责 |
| --- | --- | --- |
| 数据层 | `src/axiom_perp/data/` | ccxt → Binance / Bybit / Gate 公开 REST → 确定性合成数据回退（`data.fallback_synthetic = true`）；CoinGlass 衍生品快照（持仓量、资金费率、爆仓） |
| 分析层 | `src/axiom_perp/analysis/` | `SMCEngine` 单遍因果扫描：摆动点、BOS/CHoCH、FVG、订单块、流动性扫损、溢价/折价、OTE 区间、置信度评分；所有对象按“已知时刻”索引，避免未来函数 |
| 回测与验证 | `src/axiom_perp/backtest/` | 逐根 K 线重放、手续费/滑点/资金费率成本模型、指标统计，以及随机入场对照显著性闸门 |
| 优化层 | `src/axiom_perp/optimize/` | Optuna walk-forward 参数搜索，按训练/样本外切分 |
| 执行与风险 | `src/axiom_perp/execution/`、`src/axiom_perp/risk/` | `PaperDesk` 模拟盘、`LiveBroker` 受硬锁保护的 ccxt 实盘下单、单笔风险/杠杆/回撤/日亏损/持仓数约束 |
| 持久化 | `src/axiom_perp/storage/` | 标准库 `sqlite3`（WAL 模式），默认写入 `var/axiom.db` |
| 服务层 | `src/axiom_perp/api/`、`src/axiom_perp/cli.py` | FastAPI 同时提供 `/api/*` 与构建好的前端静态页；`axiom` CLI 提供 `serve`/`analyze`/`backtest`/`optimize`/`paper`/`settings`/`selftest` |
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
| GET | `/api/dashboard` | 仪表盘综合数据（K 线、SMC 叠加、信号、衍生品快照），支持 `symbol`、`timeframe` |
| GET | `/api/derivatives` | CoinGlass 衍生品快照，支持 `symbol`、`exchange` |
| POST | `/api/backtest` | 运行历史回测并返回完整报告与显著性结果 |
| POST | `/api/validate` | 独立的随机入场对照显著性检验 |
| POST | `/api/optimize` | 提交 walk-forward 优化任务 |
| GET | `/api/optimize/{run_id}` | 查询优化任务进度与结果 |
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

此外：真实永续合约存在资金费率、滑点、深度不足、交易所限流、断线与 API 密钥风险；合成数据只用于离线验证链路，绝不能代表真实市场；历史表现不预示未来收益。请仅用可承受损失的资金，并先在 paper 与测试网充分验证。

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
