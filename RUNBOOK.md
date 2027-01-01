# AXIOM PERP · 实盘运行手册（RUNBOOK）

> 适用范围：`execution/live.py`（ccxt 永续合约实盘通道）、`/api/live/*` 接口、`scripts/live_readiness_check.py`。
> 本手册**不替用户打开实盘开关**。四道硬锁的最终解锁由你本人在确认检查单全部通过后亲自操作。
> 配套文档：`docs/live-readiness-report.md`（审计结论与缺口清单）。

---

## 0. 一分钟看懂安全模型

实盘下单需要**同时**满足以下四类条件，缺一不可（`LiveBroker.blocking_reasons()` 逐条给出中文原因）：

| # | 条件 | 载体 | 说明 |
|---|------|------|------|
| 1 | `execution.live_trading_enabled = true` | `config/settings.json`（持久化设置） | 进程内开关 |
| 2 | `AXIOM_ENABLE_LIVE=1` | 环境变量 | 进程级开关；**只能收紧，不能单独放行** |
| 3 | `execution.mode = \"live\"` | `config/settings.json` | 执行模式 |
| 4 | 交易所凭据存在 | 环境变量 | `AXIOM_API_KEY`、`AXIOM_API_SECRET`；OKX 另需 `AXIOM_API_PASSPHRASE`。`AXIOM_EXCHANGE` 可覆盖 `execution.exchange` |

环境变量单独打开（例如只设 `AXIOM_ENABLE_LIVE=1`）不会放行：`config.live_trading_allowed()` 要求持久化设置与环境变量**同时**为真。

未全部满足时：

- `POST /api/live/order`、`POST /api/live/cancel-all`、`POST /api/live/flatten`、`GET /api/live/account` 返回 **HTTP 403**，`detail` 为具体原因；
- `GET /api/live/status` 返回 `enabled: false` 与逐条 `reasons`（200，可安全暴露）；
- 后台心跳**不启动**、不写库、不触网（`AppState.start_live_heartbeat()` 返回 `False`）。

开仓单（`reduce_only=false`）在提交前还会过一遍与模拟盘相同的风控（单笔风险预算、最大持仓数、总敞口/杠杆、日内亏损与回撤熔断）。被拒时 API 返回 **HTTP 409** 并写审计日志 `live_order_risk_rejected`。平仓单（`reduce_only=true`）在任何时候都放行，熔断期间也能平仓。

---

## 1. 启动前检查单

> 逐项打勾后再考虑第 4 节的解锁步骤。脚本全程只读、默认 dry-run、不改任何开关。

### 1.1 只读检查（默认 dry-run，不会下单）

```powershell
.venv\\Scripts\\python.exe scripts\\live_readiness_check.py
```

脚本依次检查：硬锁状态 → 密钥是否配置（只报告是否存在，不打印值）→ 连通性 → 时间同步 → 合约规格（tick/步长/最小量/最小名义/最大杠杆/合约乘数）→ 私有只读（余额/持仓）→ 权限核验（只读 Key 不应具备交易权限）→ 风控预演（只算不下单）→ 测试网演练（`--rehearse` 时才执行）。

把检查单留档：

```powershell
.venv\\Scripts\\python.exe scripts\\live_readiness_check.py --json var\\live-readiness-YYYYMMDD.json
```

预期结果（全部通过时 `--json` 写出的 `ok` 为 `true`，`counts.fail == 0`）：

- [ ] `1. 硬锁状态` 通过，`enabled=false`（本线程交付时的预期状态）
- [ ] `2. 密钥是否配置` 通过（三项存在；OKX 需要 passphrase）
- [ ] `3. 连通性` 通过（公开行情可达）
- [ ] `4. 时间同步` 通过（OKX 容差 30 000 ms，币安 1 000 ms；偏差过大先校准本机 NTP）
- [ ] `5. 合约规格` 通过（记下 tick / 步长 / 最小量 / 最小名义 / 合约乘数）
- [ ] `6. 私有只读` 通过（余额与持仓可读）
- [ ] `7. 权限核验` 通过，且「只读 Key 不具备交易权限」或你已确认该 Key 有交易权限
- [ ] `8. 风控预演` 通过（未处于熔断；权益/回撤/日内亏损数字合理）
- [ ] `9. 测试网演练` 通过（见 1.2）

### 1.2 测试网演练（可选但强烈建议，至少一次）

前置条件：`AXIOM_TESTNET=true`，凭据是**测试网/模拟盘**的 Key（不是主网 Key）。

```powershell
$env:AXIOM_TESTNET = \"true\"
.venv\\Scripts\\python.exe scripts\\live_readiness_check.py --rehearse
```

演练只会在测试网发**一笔远离市价的限价单**，然后核对：挂单可见 → 撤单 → 查单状态为已撤 → 不再出现在挂单中。`AXIOM_TESTNET` 未开启时 `--rehearse` 会被拒绝（不会向真实交易所发单）。

- [ ] 测试网最小单 → 撤单 → 对账 全通过

### 1.3 进程与环境

- [ ] 项目根目录 `.env` 已按 `.env.example` 填写（**不要把密钥提交到 git**）；`AXIOM_ENABLE_LIVE` 此刻仍为 `false` 或未设置
- [ ] `AXIOM_TESTNET` 明确：演练/测试网阶段为 `true`；上主网前才改 `false`
- [ ] `config/settings.json` 已确认：`execution.mode=paper`、`execution.live_trading_enabled=false`、`execution.exchange=okx`、`trading.max_leverage=100`、`risk_per_trade_pct=1`、`max_open_positions=2`、`daily_loss_limit_pct=3`、`max_drawdown_pct=15`、`strategy.enabled_strategies=[pb,ifvg,smc,ote]`（本线程交付时的磁盘值；`max_leverage=100` 的后果见 `docs/live-readiness-report.md` 第 6 节）
- [ ] 注意：`PUT /api/settings` 或 `axiom settings set` 可写 `execution` 段（含 `live_trading_enabled`/`mode`）。服务运行中改这一项会让内存设置与磁盘同步变化——这也是解锁的入口之一，**只应由你本人操作**
- [ ] `AXIOM_LIVE_HEARTBEAT_SECONDS`（默认 60，范围 5–3600）已确认
- [ ] 交易所 API Key 权限最小化：**先只读**（只有 `read` / `enableReading`）；需要交易时再开 `trade` / `enableFutures`，并加 **IP 白名单**
- [ ] 交易所账户保证金模式与 `trading.margin_mode` 一致（默认 `cross` 全仓）
- [ ] 本机时间已同步（NTP）；OKX 签名时间偏差超过 30 秒会被拒（sCode 50102）

### 1.4 单元测试

```powershell
.venv\\Scripts\\python.exe -m pytest -q
```

本线程新增 `tests/test_live_readiness.py`（**31 项**，含 8 项 OKX 持仓模式专项）+ `tests/test_live_readiness_script.py`（6 项），全部离线、不触网、不改任何开关。当前（2027-01-01 09:36）全量 `.venv\\Scripts\\python.exe -m pytest -q -p no:cacheprovider` → **rc=0，692 项收集全过**（此前一轮 684/5 的 `test_community_detector` 失败已被并发线程修复）。四文件聚焦跑（`tests/test_execution.py tests/test_api.py tests/test_live_readiness.py tests/test_live_readiness_script.py`）同样 rc=0。数字若已变动以你本机实跑为准。

---

## 2. 启停步骤

### 2.1 启动 API 服务

```powershell
.venv\\Scripts\\python.exe -m axiom_perp.cli serve --host 127.0.0.1 --port 8000
```

（或 `.venv\\Scripts\\axiom.exe serve --port 8000`。）

启动后先看状态，确认仍是锁定态：

```powershell
curl http://127.0.0.1:8000/api/live/status
curl http://127.0.0.1:8000/api/live/diagnostics
```

`status.enabled` 应为 `false`；`diagnostics` 只含配置摘要（`margin_mode`、`max_leverage`、`risk_per_trade_pct`、`max_open_positions`、`daily_loss_limit_pct`、`max_drawdown_pct`、`retry_attempts`、`risk_gate_enabled`、`leverage_band`、OKX 细节、`warnings`），**不含任何密钥值**。

### 2.2 停止服务

在运行窗口按 `Ctrl+C`。服务关闭时（`AppState.shutdown()`）会：

1. 停止实盘心跳线程（`stop_live_heartbeat()`）；
2. 关闭 ccxt 客户端（`LiveBroker.close()`）；
3. 关闭存储。

关闭不会撤销挂单、不会平仓。需要清场请先执行第 3 节的急停步骤。

---

## 3. 急停（按优先级）

| 步骤 | 操作 | 作用 |
|------|------|------|
| 1 | 停止进程（`Ctrl+C`，或结束对应 python 进程） | 立即停止本程序的一切下单 |
| 2 | `POST /api/live/cancel-all` | 撤销全部挂单（OKX 无 `cancelAllOrders`，会逐批撤普通单与算法单）；未解锁时 403 |
| 3 | `POST /api/live/flatten` | 用 reduce-only 市价单平掉全部持仓；未解锁时 403 |
| 4 | 去交易所网页/APP 手动撤单与平仓 | 兜底：API 不可用时的唯一可靠手段 |
| 5 | **交易所后台关闭/删除该 API Key**（或取消交易权限、收紧 IP 白名单） | 最后一招，彻底断掉程序的下单能力 |
| 6 | 把 `AXIOM_ENABLE_LIVE` 改回 `false` 并把 `execution.live_trading_enabled` 改回 `false` | 防止误重启后再次解锁 |

说明：熔断（日内亏损 / 回撤）触发后，开仓单会被风控拒绝（409），但**平仓单仍放行**，所以第 2、3 步在熔断期间依然可用。

> 撤单接口在未解锁时返回 403 是设计使然：锁定状态下程序本就不该有能力操作交易所。急停请用交易所网页作为最后保障。

---

## 4. 解锁步骤（只有你本人操作；建议按顺序）

> 解锁前必须完成第 1 节全部检查项，并读完 `docs/live-readiness-report.md` 的诚实声明：**当前唯一过闸策略 `ifvg|BTC 15m` 在 10–100x 口径下不成立，实盘就绪 ≠ 有 edge。**

1. 先跑测试网演练（1.2 节），确认 `9. 测试网演练` 通过；
2. 确认 `config/settings.json` 中 `execution.mode` 为 `paper`、`live_trading_enabled` 为 `false`（保持锁定）；
3. 设置环境变量 `AXIOM_ENABLE_LIVE=1`（可写在 `.env` 或当前 shell）；
4. 通过界面或 API 打开持久化设置：

   ```powershell
   curl -X PUT http://127.0.0.1:8000/api/settings -H \"Content-Type: application/json\" -d \"{\\\"execution\\\":{\\\"live_trading_enabled\\\":true}}\"
   ```

   或 `axiom settings set --set execution.live_trading_enabled=true`；
5. 把 `execution.mode` 设为 `live`（同上，`PUT /api/settings` 的 `execution` 段）；
6. 核对 `GET /api/live/status`：`enabled=true`、`reasons=[]`；
7. 核对 `GET /api/live/account`：账户快照与 `risk_state` 正常；
8. 用**最小数量**下单一次并立即核对成交与保护单；
9. 观察心跳（`GET /api/live/heartbeats`）与审计（`live_order` / `live_order_risk_rejected`）。

回退锁定（任一即可收紧）：

- 环境变量 `AXIOM_ENABLE_LIVE` 置空/`false` → 下一次请求即 403；
- `execution.live_trading_enabled=false` 或 `execution.mode=paper` → 下一次请求即 403；
- 删除/停用 API Key → 连只读都不可用。

---

## 5. 监控

### 5.1 心跳与权益快照（已落盘）

解锁后，`AppState` 后台线程按 `AXIOM_LIVE_HEARTBEAT_SECONDS`（默认 60 秒）执行：

1. `live.fetch_account()` 读余额与持仓；
2. `live.refresh_risk_state(snapshot, storage=…)` 更新峰值权益、日初权益、日内亏损、回撤、熔断状态；
3. 写入 `live_heartbeats` 表（`var/axiom.db`）：`{account, risk_state, blocking_reason, testnet, exchange}`。

查询：

```powershell
curl \"http://127.0.0.1:8000/api/live/heartbeats?limit=50\"
```

或直接读库：`SELECT created_at, snapshot_json FROM live_heartbeats ORDER BY created_at DESC LIMIT 50;`

风控状态持久化在 `engine_state` 表的 `live_risk_state` 键：**回撤熔断重启后仍然锁定**（sticky），日内亏损熔断在新 UTC 日自动解除（与模拟盘 `PaperDesk` 一致）。

### 5.2 看什么

| 指标 | 来源 | 关注点 |
|------|------|--------|
| 权益 `equity` / 余额 `balance` | `/api/live/account`、心跳 | 与交易所网页一致；异常骤降立即排查 |
| 回撤 `drawdown_pct` | 心跳 `risk_state` | 接近 `max_drawdown_pct`（默认 15%）时准备手动停机 |
| 日内亏损 `daily_loss_pct` | 心跳 `risk_state` | 接近 `daily_loss_limit_pct`（默认 3%）时当日会熔断 |
| 熔断 `kill_switch` / `halt_kind` | 心跳 `risk_state` | `true` 表示开仓被拒；`drawdown` 需人工重置 |
| 持仓 `open_positions` / 敞口 `exposure` | `/api/live/account` | 是否超过 `max_open_positions` |
| 挂单 | `/api/live/account`、交易所网页 | 保护单是否挂上（OKX 随开仓单附带 TP/SL；币安类为分开的保护单） |
| 资金费率 | 交易所网页 / 行情面板 | 持仓方向与资金费率方向；费率极端时成本显著 |
| 限流 / 重试 | 日志 `live order retry` | `AXIOM_LIVE_RETRIES`（默认 3，上限 5）只重试网络级失败；交易所拒绝不重试 |
| 审计 | `audit_log` 表 `live_order` / `live_order_risk_rejected` / `live_cancel_all` / `live_flatten` | 每笔下单与风控拒绝都有记录 |

### 5.3 告警建议（人工或外部脚本轮询）

1. **熔断**：`risk_state.kill_switch == true` → 立即告警（开仓已停）；
2. **回撤**：`drawdown_pct ≥ 0.8 × max_drawdown_pct` → 预警；`≥ max_drawdown_pct` → 严重；
3. **日内亏损**：`daily_loss_pct ≥ 0.8 × daily_loss_limit_pct` → 预警；
4. **心跳中断**：`now - latest_heartbeat.created_at > 3 × 心跳间隔` → 进程可能卡死或断网；
5. **持仓/挂单异常**：`open_positions > max_open_positions` 或存在开仓单却无保护单 → 立即人工检查；
6. **下单失败**：审计里 `live_order` 结果 `ok=false`，或 `live_order_risk_rejected` 频繁出现；
7. **时间漂移**：日志出现 50102 或 `check_time_sync` 失败 → 校准 NTP。

---

## 6. 常见故障与处理

| 现象 | 可能原因 | 处理 |
|------|----------|------|
| `POST /api/live/order` 403，`detail` 指明某开关未开 | 四道硬锁未全开 | 按 `detail` 逐条补齐；或本来就是锁定态 |
| 409 `风控拒绝：实盘开仓必须附带止损价` | 开仓单没带 `stop_loss` | 带止损重下；这是硬性要求 |
| 409 `风控拒绝：无法读取实盘账户` | 账户接口失败，风控无法生效 | 先修连通性/权限；平仓单不受影响 |
| 409 风控拒绝且提示熔断 | 日内亏损或回撤达到上限 | 停止开仓；回撤熔断需人工重置 `engine_state.live_risk_state` |
| OKX 下单报 50102 | 本机时间偏差 > 30 秒 | 校准 NTP；ccxt 已开 `adjustForTimeDifference` |
| OKX 下单报 51016 | `clientOrderId` 重复 | 换 id；本程序对已提交 id 有幂等拦截 |
| OKX 下单量被拒 | 数量单位是「张」，1 张 = `contractSize`（BTC-USDT-SWAP 为 0.01 BTC） | 按张数下单；见检查单第 5 项 |
| 币安/OKX 报 reduceOnly / 保证金模式相关 | 账户模式（单向/双向持仓、全仓/逐仓）不一致 | 在交易所统一为 `trading.margin_mode` 对应模式 |
| OKX 拒绝 `reduceOnly`（如 51000 / 双向持仓报错）或本地返回「OKX 双向持仓（long_short）账户不支持 reduceOnly…」 | OKX 的 `reduceOnly` 只对 **net（单向持仓）** 的 SWAP 生效；`long_short` 双向持仓必须带 `posSide` | OKX 网页 → 交易设置 → 持仓模式 → 切「单向持仓（net）」，重启后看 `GET /api/live/diagnostics` 的 `okx.position_mode` 显示 `net（单向持仓）`；本程序在 long_short 下会**本地拒绝**平仓/保护单（不发请求），开仓单只 WARNING（可能被 51000 拒） |
| OKX 条件单/止盈止损单（algo）撤不掉或查不到 | ccxt 的 `fetch_order` 查 algo 单要 `{\"trigger\": True}`（按 `algoClOrdId`）；`fetch_open_orders` 列 conditional/oco 挂单必须显式 `{\"ordType\": \"conditional\"｜\"oco\"}`（只给 `trigger=True` 只列 trigger 类） | 已实现：`_reconcile_by_client_id` 按 `clientOrderId` → `trigger+clientOrderId` → `fetch_open_orders`（trigger / 无参 / conditional / oco 四级）查找；急停 `cancel-all` 会逐批撤普通单与算法单 |
| 进程异常退出后挂单仍在 | OKX 无「死手开关」 | 在 OKX 网页/APP 手动撤单；可选 `exchange.cancel_all_orders_after`（ccxt 支持，**本实现未自动设置**，属建议项） |
| `www.okx.com` 超时 / DNS 污染（本机实测超时） | 本机到 OKX 主域不通 | 设 `AXIOM_OKX_HOSTNAME=https://www.okx.reise`（`.env.example` 有占位；实测带 `User-Agent` 可直连，**可用性随时会变，下单前当天重测**），或自行修网络（代理/hosts），再重跑检查单 3–5 项 |
| 心跳没更新 | 未解锁（预期，不启动）或进程已停 | 解锁后才启动；查 `/api/live/heartbeats` 最新时间 |

---

## 7. 相关文件

- `src/axiom_perp/execution/live.py` — `LiveBroker`、`LiveRiskGate`、`LiveRiskState`
- `src/axiom_perp/api/routes.py` — `/api/live/*` 端点
- `src/axiom_perp/api/state.py` — 心跳线程、`shutdown()` 清理
- `src/axiom_perp/storage/db.py` — `live_heartbeats` 表与三个存取方法
- `scripts/live_readiness_check.py` — 实盘就绪检查脚本
- `tests/test_live_readiness.py`、`tests/test_live_readiness_script.py` — 离线测试
- `docs/live-readiness-report.md` — 审计结论、缺口清单与诚实声明
