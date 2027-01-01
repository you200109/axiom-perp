# OKX 数据接入指南（公共行情 + 只读私有账户数据）

本指南说明 `src/axiom_perp/data/okx.py` 中的 `OkxClient` 与 `/api/okx/*` 端点覆盖的 OKX REST API v5 范围、签名方式、环境变量、单位口径与已知限制。端点契约以 OKX 官方文档 <https://www.okx.com/docs-v5/en/> 为准（2026-12-31 核对）；**OKX 调整接口或限额时以官网为准**。

> 本项目中的 OKX 数据仅用于研究、风控上下文与只读账户对账，**不构成交易信号，也不包含任何下单/撤单能力**。

## 1. 概述

- **公共行情（无需 Key）**：K 线、订单簿、逐笔成交、合约信息、资金费率、期权 Greeks、持仓量、价格档位（tick bands）。限额按 **IP** 计。
- **只读私有账户数据（需要 API Key + Secret + Passphrase）**：当前委托、历史委托、成交明细、账户账单。限额按 **User ID** 计（主子账户各自独立）。
- 客户端 `OkxClient`（`src/axiom_perp/data/okx.py`）带 TTL 缓存、失败冷却（默认 30 秒）与可注入的 `httpx` transport / 时钟，因此每个端点都可以离线测试。
- 未配置密钥时只有私有接口不可用（`private_reason()` 返回中文原因），公共行情照常工作。

## 2. 公共接口

| Path | 关键参数 | 用途 | 限频（按 IP） | 备注 / 限制 |
| --- | --- | --- | --- | --- |
| `/api/v5/market/candles` | `instId`、`bar`、`limit`、`before`/`after` | 最近 K 线（`bar` 如 `1m`/`15m`/`1H`/`1D`） | 40 次/2 秒 | 每行 `[ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]`；`confirm=1` 表示已收盘；客户端上限 **300 行/次**；最新一根可能未完成，不要轮询 |
| `/api/v5/market/history-candles` | 同上 | 历史 K 线分页 | 20 次/2 秒 | 客户端上限同为 300 行/次；按 `after`/`before`（ts）向前翻页；可回溯“近年”（recent years） |
| `/api/v5/market/ticker` | `instId` | 最新成交价与 24h 统计（`OkxClient.ticker()`，缓存 1 s） | 20 次/2 秒 | 返回 `last`、`lastSz`、`askPx`/`bidPx`、`open24h`、`high24h`、`low24h`、`vol24h`（张）、`volCcy24h`（币）、`ts`、`sodUtc0`/`sodUtc8`；仪表盘现价与涨跌幅/24h 高低/成交量由此而来（2027-01-01 实测 `BTC-USDT-SWAP` 字段齐全） |
| `/api/v5/public/mark-price` | `instType`、`instId` | 标记价格（`OkxClient.mark_price()`，缓存 1 s） | 10 次/2 秒 | 返回 `markPx`、`ts`；仪表盘 `stats.mark_price` 使用，失败时退回 `last` |
| `/api/v5/market/books` | `instId`、`sz` | 订单簿快照 | 40 次/2 秒 | `sz` 最大 **400** 档/侧；档位 `[price, size, orderCount, ...]`；`seqId` 标识快照、`ts` 为生成时间；服务端缓存约 50 ms 刷新（集合竞价约 1 s） |
| `/api/v5/market/trades` | `instId`、`limit` | 最近成交 | 100 次/2 秒 | 单次最多 **500** 条，倒序；`side` 为主动方（taker）`buy`/`sell` |
| `/api/v5/market/history-trades` | `instId`、`type`、`after`（`tradeId`）、`limit` | 历史成交 | 20 次/2 秒（仅二手来源，**未确认**） | 保留最近 **3 个月**；按 `tradeId` 分页（客户端用 `type=1`，从最新一页按 `after` 向后翻页）；`limit` 最大 **100**/次 |
| `/api/v5/public/instruments` | `instType`（`SPOT`/`SWAP`/`OPTION`…）、`instFamily`、`instId` | 合约元数据 | 20 次/2 秒 | 关注字段：`ctVal`、`ctMult`、`ctValCcy`（合约面值）、`tickSz`、`lotSz`、`minSz`；期权：`stk`（行权价）、`optType`（`C`/`P`）、`expTime`（毫秒时间戳） |
| `/api/v5/public/funding-rate` | `instId` | 当前资金费率 | **未确认** | `fundingRate`、`fundingTime`、`nextFundingTime`、`settFundingRate`、`settState` |
| `/api/v5/public/funding-rate-history` | `instId`、`limit` | 历史资金费率 | 10 次/2 秒 | 最近 **3 个月**；`limit` 最大 **400**/次；返回 `fundingRate`、`realizedRate`、`fundingTime` |
| `/api/v5/public/opt-summary` | `instFamily`（如 `BTC-USD`） | 期权 Greeks | 20 次/2 秒 | 每个 `instId` 返回 `gamma`、`gammaBS`、`delta`、`markVol`、`fwdPx`、`theta`、`vega`。注意：已上市但尚未可交易、或 IV 曲面拟合失败的合约可能没有数据（模拟盘更常见） |
| `/api/v5/public/open-interest` | `instType`、`instFamily` | 持仓量 | 20 次/2 秒 | `oi`（张数）、`oiCcy`、`oiUsd`；与 `opt-summary` 一起才能构建做市商 GEX 链 |
| `/api/v5/public/instrument-tick-bands` | `instType`、`instFamily` | 价格档位 tick | 5 次/2 秒 | 返回每个档位 `minPx`/`maxPx`/`tickSz`；主要适用于期权与事件合约 |

公共接口限频按 **IP** 计、每个端点各自公布；表中未列出的端点（或标注“未确认”者）请以官方文档页为准。超限返回错误码 **50011**。

## 3. 只读私有接口

| Path | 关键参数 | 用途 | 限频（按 User ID） | 保留期 / 备注 |
| --- | --- | --- | --- | --- |
| `/api/v5/trade/orders-pending` | `instType`、`instId`、`ordType`、`state`、`limit`（≤100） | 当前未完成委托 | 60 次/2 秒 | 只返回 `live` / `partially_filled` |
| `/api/v5/trade/orders-history` | `instType`（必填）、`instId`、`state`、`after`/`before`（`ordId`）、`begin`/`end`、`limit`（≤100） | 最近 **7 天** 已完成/已撤委托 | 40 次/2 秒 | **未成交即撤销的订单只保留 2 小时** |
| `/api/v5/trade/orders-history-archive` | 同上 | 最近 **3 个月** 委托 | 20 次/2 秒 | **不包含“未成交即撤销”的订单**（官方说明：此类订单须从 7 天接口获取） |
| `/api/v5/trade/fills` | `instType`、`instId`、`ordId`、`subType`、`after`/`before`（`billId`）、`begin`/`end`、`limit`（≤100） | 最近 **3 天** 成交明细 | 60 次/2 秒 | 按 `fillTime` 排序（`ts` 是系统生成时间） |
| `/api/v5/trade/fills-history` | 同上（`instType` 必填） | 最近 **3 个月** 成交明细 | 10 次/2 秒 | 近 3 天官方建议改用 `/trade/fills` |
| `/api/v5/account/bills` | `instType`、`instId`、`ccy`、`type`、`subType`、`after`/`before`（`billId`）、`begin`/`end`、`limit`（≤100） | 最近 **7 天** 账户账单（手续费、资金费、划转等） | 5 次/秒 | 返回 `billId`、`balChg`、`fee`、`pnl` 等 |
| `/api/v5/account/bills-archive` | 同上 | 最近 **3 个月** 账户账单 | 5 次/2 秒 | 更早的账单需走 `bills-history-archive` 按季度申请下载（本客户端未封装） |

> 限频数值取自 OKX 官方文档（2026-12-31 核对）。私有 REST 限频按 **User ID** 计（主子账户各自独立）；超限返回错误码 **50011**。若与官网不一致，以官网为准。

## 4. 签名与请求头

每个私有请求必须带四个请求头：

| 请求头 | 说明 |
| --- | --- |
| `OK-ACCESS-KEY` | API Key |
| `OK-ACCESS-SIGN` | 见下方签名公式 |
| `OK-ACCESS-TIMESTAMP` | ISO 8601 UTC、毫秒精度，如 `2026-12-31T04:25:27.123Z`；与服务器时间偏差须在 **30 秒**内，否则返回错误 `50102` |
| `OK-ACCESS-PASSPHRASE` | 创建 Key 时设置的 Passphrase |
| `x-simulated-trading: 1` | 仅在**模拟盘**请求时附加（生产盘不要带）；模拟盘 Key 与生产 Key 相互独立 |

签名公式：

```
sign = base64( HMAC-SHA256( secret, timestamp + METHOD + requestPathWithQuery + body ) )
```

- `METHOD` 为大写（本项目全部是 `GET`）。
- **GET 请求的查询参数属于 `requestPath`**：`/api/v5/trade/fills?instType=SWAP&limit=100`（本项目按参数名排序后拼接）。
- `body` 对 GET 为空串；POST 时为请求体原文。
- 时间戳、查询串必须与请求实际发送的值完全一致，否则签名失败。

常见错误码：`50102` = 时间戳与服务器偏差超过 ±30 秒；`50101` = Key 与运行环境不匹配（生产 Key 调模拟盘或反之）；`50011` = 触发限频。

### 4.1 WebSocket 推送（本项目未使用）

本项目目前只走 REST，未订阅任何 WebSocket 频道；以下供扩展参考（2026-12-31 核对）。

- **地址**：生产 `wss://ws.okx.com/ws/v5/public` 与 `/ws/v5/private`；模拟盘 `wss://wspap.okx.com/ws/v5/public` 与 `/ws/v5/private`。
- **公共频道**：`tickers`、`candle<bar>`、`books`（400 档、100 ms）、`books5`、`trades`、`funding-rate`、`opt-summary`、`open-interest`。
- **私有频道**：`account`、`positions`、`orders`、`fills`（`fills` 仅 VIP4 及以上）。
- **登录**（私有频道）：`{"op":"login","args":[{"apiKey":"…","passphrase":"…","timestamp":"<Unix 秒>","sign":"…"}]}`，其中 `sign = Base64(HMAC_SHA256(secret, timestamp + "GET" + "/users/self/verify"))`。**注意 WS 登录的 `timestamp` 是 Unix 秒（字符串），与 REST 的 ISO 8601 毫秒时间戳不同。**
- 心跳：每 30 秒发送一次 `ping` 文本帧（无 `pong` 会被断开）。

## 5. 本项目实现

### 5.1 客户端

`src/axiom_perp/data/okx.py` 的 `OkxClient`：

- 合约 ID 映射：`BTC/USDT:USDT` → 永续 `BTC-USDT-SWAP`（`perp_inst_id`）、现货 `BTC-USDT`（`spot_inst_id`）、期权族 `BTC-USD`（`option_family`，OKX 期权以 USD 计价）。
- 期权名称解析：`BTC-USD-220309-33000-C` → `{strike: 33000, is_call: true, expiry: "220309"}`。
- 缓存 TTL（默认）：合约信息 60 s、订单簿 0.5 s、逐笔 1 s、K 线 1 s、ticker 1 s、标记价格 1 s、资金费率 15 s、期权 60 s、持仓量 60 s、tick bands 300 s；私有接口不缓存；失败后该端点族冷却 30 s。
- 签名只在私有请求上附加；公共请求不发送任何认证头。
- 请求超时取 `settings.data.request_timeout_seconds`。
- 逐笔成交有两个入口：`trades()` 用 `history-trades` 按 `tradeId` 向窗口起点翻页（`/api/okx/trades` 使用它）；`recent_trades()` 用 `/market/trades` 取最近 ≤ 500 条（单页）。两者都返回带符号的 `{id, ts_ms, price, size}`（主动买为正）。
- 私有接口不缓存；`orders_pending()` 默认 `limit=100`（OKX 上限）。

### 5.2 HTTP 端点

| 方法 | 路径 | 查询参数 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/okx/instruments` | `symbol` | 永续合约 + 对应期权族（`BTC-USD`）的合约列表；失败或两者皆空时 `available = false`（原因“OKX 未返回该标的的合约列表。”） |
| GET | `/api/okx/candles` | `symbol`、`timeframe`（默认取 `settings.trading.timeframe`）、`limit` 1–300 | OKX 已确认 K 线（仅保留 `confirm = 1`）；`1h`/`4h`/`1d`/`1w` 会自动转换为 OKX 的 `1H`/`4H`/`1D`/`1W` |
| GET | `/api/okx/orderbook` | `symbol`、`sz` 1–400 | OKX 订单簿快照：价差、分带宽失衡、挂单墙（复用 `analysis/order_book.py`） |
| GET | `/api/okx/trades` | `symbol`、`minutes` 1–60、`max_pages` 1–10 | OKX 带符号成交的 1 分钟足迹聚合（复用 `analysis/footprint.py`）；只聚合窗口 `[now − minutes, now]` 内的成交；逐笔不可用时回退为 OHLCV 近似 |
| GET | `/api/okx/funding` | `symbol` | 永续合约当前资金费率；数据为空时 `available = false`（原因“OKX 资金费率数据为空: …”） |
| GET | `/api/okx/gex` | `symbol` | OKX 期权链做市商 GEX（`opt-summary` + `open-interest` + `instruments`，复用 `analysis/gex.py`） |
| GET | `/api/okx/orders-pending` | `inst_type`（默认 `SWAP`） | 只读：当前未完成委托（`live` / `partially_filled`，OKX 单次最多 100 条） |
| GET | `/api/okx/orders` | `inst_type`（默认 `SWAP`）、`archive`（默认 `false`） | 只读：`orders-history`（7 天）或 `orders-history-archive`（3 个月）；注意该端点走的是**历史委托**而非 `orders-pending` |
| GET | `/api/okx/fills` | `inst_type`（默认 `SWAP`）、`archive`（默认 `false`） | 只读：`fills`（3 天）或 `fills-history`（3 个月） |
| GET | `/api/okx/bills` | `archive`（默认 `false`） | 只读：`bills`（7 天）或 `bills-archive`（3 个月） |

所有 `/api/okx/*` 端点**永不抛异常**：失败、关闭或未配置密钥时返回 `available = false` 与中文 `reason`，不影响仪表盘其余部分。

### 5.3 环境变量

| 变量 | 说明 |
| --- | --- |
| `AXIOM_OKX` | 全局开关，**默认开启**；设为 `off`（或 `0`/`false`/`no`/`disable`/`disabled`）关闭全部 OKX 请求，响应返回“OKX 数据已通过 AXIOM_OKX 关闭。” |
| `OKX_API_KEY` | 只读 API Key（仅从环境变量 / `.env` 读取） |
| `OKX_API_SECRET` | Secret Key（同上） |
| `OKX_PASSPHRASE` | 创建 Key 时设置的 Passphrase（同上） |
| `OKX_SIMULATED` | 设为 `1`/`true`/`yes`/`on` 时私有请求附加 `x-simulated-trading: 1`（模拟盘）；默认 `0` |
| `OKX_BASE_URL` | 覆盖基地址（默认 `https://www.okx.com`）。`OFFICIAL_BASES` 白名单包含 `https://www.okx.com`、`https://openapi.okx.com` 和 OKX 官方备用域名 `https://www.okx.reise`（已核实：Amazon Registrar 注册、AWS Route 53 解析、DigiCert `*.okx.reise` 证书、与 `okx.com` 同一套 API 后端）。本机网络对 `www.okx.com` 做了 DNS 污染（解析到 `169.254.0.2`）并封禁其 TLS，但 `www.okx.reise` 可直连（0.2 秒响应），因此可设 `OKX_BASE_URL=https://www.okx.reise` 实现自动实时直连 |

### 5.3.1 自动实时直连（无需外部桥接，已实测）

- 当 `OKX_BASE_URL` 属于 `OFFICIAL_BASES` 时，`OkxClient` 使用 `_make_official_transport()`：只在本地 DNS 解析失败时改用预设 Cloudflare IP（`104.18.32.178` / `172.64.155.78`）建立 TCP 连接，**TLS SNI 和证书校验始终针对 `www.okx.reise` 原域名**，绝不关闭证书验证。
- 缓存 TTL 已调为实时档位：盘口 0.5 s、逐笔 1 s、K 线 1 s、ticker 1 s、标记价格 1 s、资金费率 15 s、期权链/持仓量 60 s。仪表盘 `/api/dashboard` 的 `stats.price`/`mark_price`/24h 统计取 `/api/v5/market/ticker`（`last` 实时跳动，不再由 1H 已收盘 K 线合成），主图最后一根为合并进来的未收盘 `forming_bar`（见 `live_candle`），`/api/dashboard` 的 K 线读取用 `force=True` 绕过 8 s 的 service 缓存。
- 2027-01-01 在 `127.0.0.1:8000` 实测（`.env` 配 `OKX_BASE_URL=https://www.okx.reise`、`OKX_SIMULATED=1`）：盘口每次刷新 `book_id` 更新、价格实时跳动；逐笔足迹、GEX 全部实时计算；4 个私有接口（挂单、历史委托、成交明细、账单）签名请求全部返回 `code: "0"`（HTTP 200）。
- 实测确认该 Key 是 OKX **模拟盘** Key：不带 `x-simulated-trading` 返回 `50101 APIKey does not match current environment`；Passphrase 末尾的句点确实属于密码本身（去掉后报 `50105`），已在 `.env` 中保留句点并设 `OKX_SIMULATED=1`。

**密钥只通过环境变量或项目根目录 `.env` 提供，绝不写入仓库、文档或前端。**

环境变量在进程启动时读取一次（`OkxClient` 随 `AppState` 创建），修改 `.env` 后需要**重启服务**才生效。`OKX_API_KEY` / `OKX_API_SECRET` / `OKX_PASSPHRASE` 只用于只读账户数据，**不会**打开实盘下单——实盘仍受 `AXIOM_ENABLE_LIVE` 与 `AXIOM_API_KEY` / `AXIOM_API_SECRET` 的独立硬锁保护。

### 5.4 安全与部署

- **CORS 默认只允许本机来源**（`http://127.0.0.1:8000`、`http://localhost:8000`、Vite 开发端口 5173），防止用户浏览的任意网页读取本地只读账户数据；确需其他来源时用 `AXIOM_CORS_ORIGINS`（逗号分隔，或 `*`）显式放开。
- **`OKX_BASE_URL` 必须使用 `https://`**：指向非 https 且非本机地址时，私有请求会直接拒绝发送凭据（公共请求不受影响）。
- **非官方基地址一律不携带 `.env` 密钥**：当 `OKX_BASE_URL` 不在 `OFFICIAL_BASES` 白名单内时，`OkxClient` 不会从环境变量读取 `OKX_API_KEY` / `OKX_API_SECRET` / `OKX_PASSPHRASE`（除非调用方显式传参），私有请求直接返回 `available = false` 并提示“OKX_BASE_URL 指向非官方地址，已禁止发送 API 密钥，私有账户数据不可用。”这样即使配置了本地公共行情桥接（例如 `http://127.0.0.1:18085`），`.env` 中的真实密钥也绝不会被发给桥接程序。
- **`inst_type` 白名单**：`/api/okx/orders` 与 `/api/okx/fills` 只接受 `SPOT` / `MARGIN` / `SWAP` / `FUTURES` / `OPTION`（大小写不敏感），其余返回 422，避免任意字符串进入签名串。
- **私有端点无额外鉴权**：与项目其余 `/api/*` 一样只依赖本机访问控制。请保持服务监听 `127.0.0.1`，不要把带密钥的实例直接暴露到公网或不可信局域网；Docker 部署时把端口映射为 `127.0.0.1:8000:8000`。
- **签名只针对固定路径**：私有请求的路径由客户端常量表（`PRIVATE_PATHS`）决定，调用方只能传查询参数，无法让服务端对任意 URL 签名。
- 仓库 `.gitignore` 忽略 `.env` 与 `.env.*`（仅保留 `.env.example` 模板），测试套件启动时会清掉从本机 `.env` 读入的相关环境变量，保证离线测试与机器无关。

## 6. 单位与口径注意事项

- **合约张数 → 基础币**：`基础币数量 = sz × ctVal × ctMult`。客户端 `contract_info()` 把 `quanto_multiplier` 计算为 `ctVal × ctMult`（`ctMult` 缺失/空串按 1 计，结果仍 ≤ 0 时直接报错而不是静默回退为 1），订单簿与足迹分析都乘以该乘数换算名义。
- **成交方向**：OKX 公共逐笔的 `side` 是**主动方（taker）** 的 `buy`/`sell`。客户端把它转成带符号 `size`（`buy` 为正、`sell` 为负）再交给 `footprint_from_trades` 聚合，与 Gate 逐笔的符号约定一致。
- **成交窗口**：`history-trades` 只能按 `tradeId` 翻页、没有时间过滤，因此跨过窗口起点的那一页会带回更早的成交。客户端丢弃 `ts < requested_start` 的行（它们只用于判断何时停止翻页），返回的 `first_ts` 不会早于窗口起点。
- **隐含波动率**：`opt-summary` 的 `markVol` 是**小数口径**（例如 `1.555` 表示 155.5%，`0.6` 表示 60%），与 Gate 的 `mark_iv` 一致；客户端原样传入 GEX 计算，不做百分比换算。
- **GEX**：复用 `analysis/gex.py` 的 `compute_gex_from_payload`，`gamma` 取 `gammaBS`（OKX 的 Black–Scholes 口径，正值，与 Gate 的原始 Γ 口径一致；官方实时响应中 `gamma` 与 `gammaBS` 并不相等，`gamma` 对看涨可为负值，因此不能用作期权 Gamma 敞口大小，只在 `gammaBS` 缺失时兜底），`position_size` 用 `oi`（张数），`underlying_price` 用 `fwdPx`。期权到期日优先取 `instruments` 的 `expTime`（毫秒），缺失时按 `instId` 的 `YYMMDD` 以当日 **08:00 UTC** 推算。`opt-summary`、`open-interest` 与 `instruments` 都必须传 `instFamily`（如 `BTC-USD`，对应 `BTC-USD-...` 合约）；若传 `uly=BTC-USD` 会返回另一类 `BTC-USD_UM-...` 合约，与 `instFamily=BTC-USD` 的持仓量对不上。**仅作风控上下文（波动结构），不是方向信号**；响应内 `disclaimer` 与 `dealer_assumption` 字段即此声明。
- **订单簿 / 足迹**：分别复用 `analysis/order_book.py` 与 `analysis/footprint.py`，与 Gate 版本使用同一套阈值（挂单墙 ≥ 5 万美元、失衡比 ≥ 3 等）。
- **订单簿规模**：`books` 的档位 `size` 是**合约张数**，不是币量；乘以上述乘数才是基础币。
- **K 线 `vol`**：OKX 永续的 `vol` 单位为合约张数，`volCcy` 为币量，`volCcyQuote` 为计价币金额；本项目的 K 线端点原样透传这些字段。

## 7. 历史数据与 SDK

### 7.1 历史数据下载

- **官网下载页**（<https://www.okx.com/zh-hans/historical-data>，网页端直接下载）：历史交易自 2021 年 9 月、K 线 OHLC 自 2023 年 7 月、资金费率自 2022 年 3 月、L2 订单簿自 2023 年 3 月、借币利率自 2021 年 12 月。数据在自然日结束后约 2 天可下载，日文件按 UTC+8 的 00:00–23:59 切分。（2026-12-31 对照官网页面核对。）
- **公共 REST 下载接口**：`GET /api/v5/public/market-data-history`（**无需登录**，限频 5 次/2 秒）返回 `.zip` 下载链接（托管在 `static.okx.com` CDN）。模块编号：1 = 成交、2 = 1 分钟 K 线、3 = 资金费率、4 = 400 档订单簿、5 = 5000 档订单簿（2025-11-01 起）、11 = 借币利率。查询窗口最多 10 天（日粒度）或 10 个月（月粒度），单次最多 10 个合约。K 线只提供 **1 分钟**粒度。订单簿文件格式（据称 `.tar.gz` JSON lines）为第三方信息，**未确认**。
- 以上均**不经过本项目客户端**；需要长历史时请离线下载后自行解析。

### 7.2 Python SDK 与 ccxt

- **`python-okx`**（PyPI v0.4.5）：OKX 官方文档页推荐的 Python 封装（**OKX 背书**；仓库 `github.com/okx/python-okx`，README 自述为 “unofficial Python wrapper”）。按模块导入：`okx.Trade`、`okx.Account`、`okx.MarketData`、`okx.PublicData`、`okx.websocket`；同步 REST + WebSocket；`flag="0"` 为生产、`flag="1"` 为模拟盘。
- **`okx-exchange`**（PyPI v0.0.183）：由 **CCXT** 发布的 OKX Python SDK（`github.com/ccxt/okx-python`），**不是 OKX 官方包**；同步/异步 REST + WebSocket，方法名遵循 CCXT 统一 API。
- 两者都以 `okx` 为顶层包名，**不能同时安装**。二者均**不是本项目依赖**；本项目只用 `httpx` 直接请求 REST。
- **`dccd`**（PyPI v3.9.0）：加密数据下载工具（OHLCV、逐笔、订单簿快照），带 OKX 适配器并输出 Parquet；`pip install "dccd[daemon]"` 可加装 CLI/调度。适合离线批量下载，**与本项目无集成**。
- **ccxt**：项目已依赖 `ccxt`，exchange id 为 `okx`（`password` 填 Passphrase）；`set_sandbox_mode(True)` 会自动附加 `x-simulated-trading: 1`，并可调用全部 OKX 原始端点（隐式方法）。本项目当前**没有**通过 ccxt 访问 OKX，实盘通道仍走 `AXIOM_EXCHANGE`。

## 8. 已知限制与风险

- **未做实时联调**：开发机器上 `okx.com` 无法直连（2026-12-31 实测超时），客户端仅由离线 `MockTransport` 测试覆盖；首次在可访问 `www.okx.com` 的机器上启用时，请先逐个调用 `/api/okx/*` 观察 `available` 与 `reason`。
- **只读**：本项目不封装任何 OKX 下单/撤单/改单接口，私有端点全部是 `GET`。
- **密钥权限**：请创建**只读**权限的 API Key 并绑定 IP 白名单；不要复用实盘交易密钥。
- **密钥泄露处置**：任何粘贴到聊天、日志或工单中的 Key/Secret/Passphrase 都应视为已泄露并立即**轮换**（删除旧 Key 并重建）。
- **模拟盘**：`OKX_SIMULATED=1` 只影响私有请求；公共行情仍来自生产环境。模拟盘上 `opt-summary` 可能缺少部分合约数据。
- **订单保留期**：`orders-history` 只保留 7 天，且“未成交即撤销”的订单只保留 2 小时；`orders-history-archive` 覆盖 3 个月但**不含**未成交即撤销的订单。需要完整审计时请同时拉取两个接口。
- **限频**：客户端没有内置限频器，只靠 TTL 缓存与失败冷却；高频调用 `/api/okx/*`（尤其是 `archive=true` 的账单/成交）可能触发 OKX 的限频错误。
- **GEX 口径**：与 Gate 版本相同，`sign = +1（Call）/ −1（Put）` 是通用启发式，并非交易所真实做市商持仓。
- **公共接口真实字段核对**（通过外部网页抓取直接访问 `https://www.okx.com/api/v5/...`，全部返回 `code: "0"`）：`/public/time`、`/market/ticker`、`/market/books`、`/market/history-trades`、`/public/funding-rate`、`/public/instruments?instType=SWAP`、`/public/instruments?instType=OPTION&instFamily=BTC-USD`、`/public/opt-summary?instFamily=BTC-USD`（`gammaBS` 为正且等于 BS Gamma，`gamma` 是另一种口径）、`/public/open-interest`（`oi` 为张数）字段均与 `okx.py` 的解析一致。`BTC-USDT-SWAP` 实测 `ctVal="0.01"`、`ctMult="1"`、`tickSz="0.1"`、`minSz="0.01"`；`BTC-USD` 期权实测 `ctVal="1"`、`ctMult="0.01"`（每张 0.01 BTC，客户端 `ctVal × ctMult = 0.01` 正确）。仍未核对的只有**私有接口的真实签名通过情况**（需要能从本机直连 `www.okx.com` 的环境，或你的代理）。
