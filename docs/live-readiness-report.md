# 实盘就绪审计报告（live-readiness）

> 线程：实盘就绪线程（第 6 线程）。日期：2027-01-01。
> 范围：`execution/live.py`（LiveBroker 与 OKX 路径）、`/api/live/*`、硬锁、风控实盘语义、检查脚本、RUNBOOK。
> 本报告**不打开任何实盘开关**。四道硬锁仍保持锁定（实测见 §3），最终解锁由你本人操作。
> 配套：`RUNBOOK.md`（操作手册）、`scripts/live_readiness_check.py`（检查脚本）、`tests/test_live_readiness*.py`（37 项离线测试 = 31 + 6）。
> 更新（09:36）：`live.py` 追加 OKX 持仓模式（net / long_short）判定与 `reduceOnly` / `closeFraction` 规则修补，见 §10；全量 pytest 此时 **692 项全过**（rc=0）。

---

## 0. 结论速览

| 问题 | 结论 |
|------|------|
| 实盘通道工程上是否可开？ | **是**（完成本报告 §7 的你方步骤后）。硬锁、风控闸门、精度校验、幂等重试、保护单、急停接口、审计与心跳均已就位并被 **37 项**离线测试覆盖，另有 2027-01-01 追加的 OKX 持仓模式专项（§10） |
| 实盘就绪 = 有 edge？ | **否**。当前唯一过闸策略在 10–100x 真实口径下不成立（见 §1 诚实声明） |
| 当前锁定状态？ | 全部锁定：`live_trading_enabled=false`、`AXIOM_ENABLE_LIVE` 未设、`mode=paper`、无密钥。`POST /api/live/order` 实测 403 |
| 最大遗留风险？ | ① 本机到 OKX 主域网络不通（§6，必须先解决）；② `max_leverage=100` 下无过闸策略（§1）；③ 三处行为缺口（§5），不阻塞但上实盘前应知悉 |

---

## 1. 诚实声明：实盘就绪 ≠ 有 edge

**请先读这一节再谈开实盘。** 通道工程完备的意义是「程序不会犯低级错误」，不是「打开后会赚钱」。把各线程已发表的验证结论放在一起看：

- **10x 以下快照口径（第 2 线程 `docs/strategy-improvement-report.md`）**：修正口径后 20 组只有 `ifvg|BTC 15m` 过闸（37 笔、avg_r +0.288R）。这是唯一一条被认可过的策略。
- **10–100x 全仓口径（第 5 线程 `docs/leverage-merge-report.md`，拍板 `max_leverage=100`、cross）**：同一 `ifvg` 策略全面变差——lev100 快表 16 组只有 `smc|BTC 15m` 为正（+3.39%、avg_r 仅 +0.053R），而 `ifvg` 是最差序列：BTC_15m −1.060R、ETH_15m −0.701R。lev100 口径下 `ifvg|BTC 15m` 曾以 20 笔、avg_r −0.757R 触发 15.31% 回撤熔断。**即用户拍板的 10–100x 口径下，没有任何一条策略兼具有统计与经济意义的 edge。**
- 第 3 线程（`docs/data-paper-report.md`）补充：`funding_rate_bps=0.01` 约比真实资金费低 100 倍，回测成本模型偏乐观；建议 paper 前向至少 20–30 笔成交再谈实盘。

**因此本线程的明确建议：**

1. **不要把 `ifvg|BTC 15m` 直接搬上实盘**（这正是磁盘当前的默认策略集之一）。它在实盘将采用的 `max_leverage=100` 口径下回测为负。
2. **testnet 至少 7 天、建议 14 天**，期间用 `--rehearse` 完整演练，并观察：撤单/对账成功率、时间偏差、限流重试。
3. 与 testnet 同步跑 **paper 前向 ≥ 30 笔**（第 3 线程建议 20–30 笔的下沿取上限），且在 10–100x 口径下重新验证——不重复第 2 线程的 lev3 结论。
4. testnet 之后、主网之前：**最小名义**（如 BTC 1 张 = 0.01 BTC 或更小的合约），连续跑 **≥ 2 周**，只验证链路（成交、保护单、资金费、熔断），不谈收益。
5. 时刻记住已设的熔断线：单笔风险 1% 权益、日亏 3%、回撤 15%、最多 2 仓。它们能防爆仓，**不能把亏损策略变成盈利策略**。

---

## 2. 交付内容（本线程做了什么）

| 交付物 | 说明 |
|--------|------|
| `src/axiom_perp/execution/live.py` | LiveBroker 重写为「四道硬锁 + 实钱工程」：见 §4、§5 |
| `src/axiom_perp/api/routes.py` | `/api/live/status`、`/live/diagnostics`、`/live/account`、`/live/order`（403/409 + 审计）、`/live/cancel-all`、`/live/flatten`、`/live/heartbeats` |
| `src/axiom_perp/api/state.py` | 心跳/权益快照后台线程（锁定时不启动）、`shutdown()` 清理 |
| `src/axiom_perp/storage/db.py` | `live_heartbeats` 表与读写方法 |
| `scripts/live_readiness_check.py` | 9 项检查 + `--rehearse` 测试网演练 + `--json` 留档（§6） |
| `tests/test_live_readiness.py`（**31 项**，其中 8 项为 OKX 持仓模式专项 §10）+ `tests/test_live_readiness_script.py`（6 项） | 全部离线、不触网、不改任何开关 |
| `RUNBOOK.md` | 中文运行手册：安全模型、检查单、启停、急停、解锁、监控、告警、故障表 |
| `.env.example` | 补 OKX passphrase、`AXIOM_EXCHANGE=okx`、全部实盘参数注释 |

## 3. 硬锁验证（逐条实测）

`LiveBroker.blocking_reasons()` 逐条返回中文原因；`config.live_trading_allowed()` 要求**持久化设置与环境变量同时为真**——环境变量只能收紧，不能单独放行。`load_settings()` 的 env 分支是空操作，env 不会把持久化开关顶开。

实测（磁盘状态：`live_trading_enabled=false`、`mode=paper`、无密钥；脚本 08:30 实跑）：

| 验证点 | 结果 |
|--------|------|
| 只设 `AXIOM_ENABLE_LIVE`，不开持久化设置 | 仍锁（测试 `test_env_flag_alone_cannot_open_live`） |
| 设置+env 开，但 `mode=paper` 且无密钥 | 仍锁，报告两条原因（`test_setting_and_env_without_mode_or_keys_is_blocked`） |
| OKX 缺 passphrase | 单独一条阻塞原因（`test_okx_passphrase_missing_blocks`）；binanceusdm 不需要（`test_binanceusdm_does_not_need_passphrase`） |
| `POST /api/live/order` 未全开 | **HTTP 403**，`detail` 为具体原因（`test_api_live_endpoints_are_403_when_locked`；实跑检查单第 1 项通过） |
| `GET /api/live/status` | 200，`enabled=false` + 逐条 `reasons`，**不含密钥**（`test_status_and_diagnostics_are_secret_free`；diagnostics 只含布尔「是否配置」） |
| 心跳锁定时不启动 | 不起线程、不写库、不触网（`test_app_state_heartbeat_is_noop_when_locked`） |
| `AXIOM_EXCHANGE` | 可覆盖 `execution.exchange`（RUNBOOK §0 表已注明），也影响是否需要 passphrase |
| testnet 演练兜底 | `rehearse_order` 要求 `AXIOM_TESTNET∈{1,true,yes}`，否则 `LiveTradingDisabled`，**API 与 paper 桌均不可达演练入口**（`test_rehearse_order_refuses_without_testnet`） |

## 4. 风控实盘语义（逐条验证）

开仓单（`reduce_only=false`，且 `AXIOM_LIVE_RISK_GATE` 未显式关）提交前**统一走 `account_gate()` 一个入口**，它内部串联两段：先取账户快照并刷新账户级状态（日亏/回撤熔断、持仓/敞口），再调用 `LiveRiskGate.check()` 做单笔闸。两个段都拒绝时返回 `LiveRiskVerdict(approved=False)`，`_place_order_inner` 转成 409/结果拒绝，**网络请求不会发出**。

**单笔闸 `LiveRiskGate.check()`**（每次调用新建，内部用与 paper/backtest 完全相同的 `RiskManager.evaluate`）：

| 语义 | 验证 | 测试 |
|------|------|------|
| 开仓必须带 `stop_loss` | 无止损 → 拒绝（中文原因），网络请求根本不发出 | `test_place_order_without_stop_loss_is_rejected_before_network`、`test_risk_gate_rejects_without_stop_and_approves_within_budget` |
| 止损方向校验 | 多头止损须在入场价下、空头在上，反了即拒 | `test_risk_gate_validates_stop_direction` |
| 单笔风险 ≤ `risk_per_trade_pct`（1%）权益 | 按「1% 权益 ÷ 止损距离」折成币本位上限，超量即拒（容差 1e-9） | 同上 + `test_place_order_quantises_quantity_and_rejects_min_notional` |
| 杠杆口径 | 以 `settings.trading.max_leverage`（=100）作为评估杠杆 | 代码即契约（live.py `check()` 传参） |
| 最大持仓数 ≤ `max_open_positions`（2） | 超出即拒 | `test_risk_gate_respects_max_open_positions` |
| 最小名义/精度 | 张数按 `lotSz` 取整、价格按 `tickSz`；低于 `min_qty`/`min_notional` 即拒 | `test_place_order_quantises_quantity_and_rejects_min_notional` |

**账户段（`account_gate` 的快照+熔断部分**，状态持久化于 `engine_state.live_risk_state`，镜像 PaperDesk）：

| 语义 | 验证 | 测试 |
|------|------|------|
| 账户不可读即拒 | `fetch_account()` 抛错 → 拒绝（「风控无法生效」），平仓单不受影响 | `test_account_gate_refuses_when_account_unreadable` |
| 日亏熔断 | 日内亏损 ≥ `daily_loss_limit_pct`（3%）→ 开仓停；新 UTC 日自动解除 | `test_account_gate_daily_loss_breaker_and_rearm` |
| 回撤熔断 | 权益自峰值回撤 ≥ `max_drawdown_pct`（15%）→ 停开仓，**sticky，重启仍在**（持久化+恢复） | `test_account_gate_drawdown_halt_is_sticky`、`test_persisted_risk_state_survives_restart` |
| reduce_only 放行 | 平仓单任何情况都放行（熔断期间也能平仓） | `test_risk_gate_reduce_only_always_allowed_even_when_halted` |
| API 侧拒绝 | 被拒单写审计 `live_order_risk_rejected` 并返回 **409**（含 verdict） | `test_api_live_endpoints_are_403_when_locked` 同族；routes.py 直查 |
| 心跳联动 | 心跳每60s取快照→`refresh_risk_state`→落盘，权益快照可审计 | `test_app_state_heartbeat_persists_when_armed`、`test_storage_live_heartbeat_roundtrip` |

订单工程（同一批测试覆盖）：OKX 原子附带 TP/SL（`tdMode=cross`，OKX 不另发保护单）；其他交易所分开挂条件保护单；`clientOrderId` 确定性生成、重试沿用同一 id（网络错才重试，交易所拒绝不重试），重复 id 幂等拦截（OKX sCode 51016 归一为已成交/已提交结果）。

## 5. 已知缺口与风险（按重要度排序）

**上实盘前必须处理：**

1. **本机到 OKX 主域网络不通（外因，已实测）**：`GET https://www.okx.com/api/v5/public/time` 稳定 8s 超时（三次实跑一致；与 `docs/okx-data-guide.md` 的 DNS 污染记录吻合——解析到 169.254.0.2）。另两个官方域名同样超时；备用域 `www.okx.reise` 实测 **0.93s 可达**，`load_markets` 拿到 BTC-USDT-SWAP：`lotSz/minSz=0.01 张、tickSz=0.1、contractSize=0.01 BTC（ctVal=0.01, ctMult=1）、限价杠杆 1–100x`，ccxt `precisionMode=4`（TICK_SIZE）与 live.py 的解析完全对上。处理办法：给 `AXIOM_OKX_HOSTNAME=https://www.okx.reise`（`.env.example` 已留位），**或**由您自行解决网络（代理/hosts/换机房），然后**重跑检查单**直到第 3–5 项通过。注意备用域可用性随时会变，上实盘前当天必须重新实测。
2. **`max_leverage=100` 下无过闸策略**（§1）：这是策略半径的事，不是代码的事，但它是「开实盘」最贵的一道门。

**上实盘前应知悉（不阻塞，均为有意取舍或限于范围）：**

3. `set_leverage`/`set_margin_mode` **挂在路上但没有调用方**：下单前不会自动在交易所侧设置杠杆与保证金模式。程序侧的杠杆只影响风控评估；交易所账户实际的杠杆/全仓逐仓要自己保证一致（RUNBOOK §1.3 已列入检查单）。让程序在首单前自动 set_leverage 是一个合理的后续改进。
4. **中止连接下的成交对账依赖交易所幂等**：下单失败重试用同一 `clientOrderId`；`_settle` 只轮询 3×0.7s，之后若仍未知，结果标记为未确认，幂等最终一致交给交易所对重复 `clOrdId` 的拒绝（51016）与 `fetch_order` 对账。没有 WebSocket 成交推送，极快行情里「已下但未确认」的窗口比理想值大。
5. **进程内幂等**：`_seen_client_ids` 不落盘，重启后历史 id 会被忘记（交易所侧仍有去重兜底）。
6. **限价开仓单不挂保护单**：`_place_order_inner` 只对 `order_type != "limit"` 的开仓单附 TP/SL（有意为之：限价单常由策略后续单独管理）。若您用 limit 开仓，**必须**自己记得补止损或改用市价路径。
7. **OKX 全平仓按张数**：`close_all_positions` 用 `contracts` 字段逐仓 reduce-only 市价平仓，数量单位是张——代码按 `lotSz` 校验，但**未在真网实测过**这一点（账本位/逐仓混合账户可能有边角差异），第 1.2 节 testnet 演练请顺带验证一次 flatten。
8. `PUT /api/settings` 可写 `execution` 段（含两个实盘开关）且无二次确认——设计如此（解锁入口就是它），但意味着**拿到这台机器 API 权限的任何东西都能解锁**：服务只绑 `127.0.0.1`，不要把它暴露到局域网（`.env` 已默认 `AXIOM_HOST=127.0.0.1`）。
9. 运行中改设置（`PUT /api/settings` → `reload_settings`）会换 `live.settings`，但**不重建 ccxt client**、**不重启心跳线程**：旧 client 仍带旧凭据/域名，解锁后新起的心跳线程会用新设置（心跳每 60s 取新值），但下单 client 缓存的旧凭据若给错了 `.env`，需要重启进程才彻底刷新。解锁重启一次进程是干净的做法（RUNBOOK §4 第 8 步前后都没提，此处补充）。
10. **无交易主循环**：本通道是「被调用的执行器」——策略信号从 webhook/手动/API 进来才下单；没有常驻的「策略每 15m 自动开仓」循环。若期望自动交易，那是策略调度层的活，不在本线程范围。
11. `funding_rate_bps=0.01` 成本失真（第 3 线程已指出），影响的是回测结论，不影响实盘链路。

**并发线程的文件（本线程未动，见约定）：** `config.py`、`risk/manager.py`、`backtest/engine.py`、`backtest/validation.py`、`execution/desk.py`、`config/settings.json` 均可能被其他线程改写；本线程全部未动。当前磁盘 `settings.json` 快照：`exchange=okx`、`max_leverage=100`、`mode=paper`、`live_trading_enabled=false`（注意文件里没有 `margin_mode/leverage_min/leverage_max` 字段，靠默认 cross/10/100）。

## 6. OKX 实盘下单走哪条路（明确回答任务 1 的问题）

`data/okx.py` 是**只读行情通道**（public GET + 只读私有），永不参与下单。实盘下单与它无关，路径是：

```
ccxt.okx()（AXIOM_API_KEY/SECRET/PASSPHRASE → password）
  ├─ AXIOM_TESTNET=true → set_sandbox_mode(True)（x-simulated-trading: 1 头，模拟盘 Key）
  └─ 统一符号 BTC/USDT:USDT（raw id BTC-USDT-SWAP），单位=张（contractSize=ctVal×ctMult）
下单 POST /api/live/order → 403 门禁 → LiveRiskGate/account_gate（409 兜底）
  → _validate_against_spec（lotSz/tickSz/minSz/minNotional）
  → market 单：tdMode=cross + attachAlgoOrds 原子附带 TP/SL
     limit 单：无保护单（见 §5.6）
  → _submit（同 clientOrderId 重试网络错）→ _settle 轮询 → 审计落盘
急停：/live/cancel-all（OKX 逐批撤普通单+算法单）、/live/flatten（逐仓 reduce-only 市价平）
```

`set_leverage` 支持 1–125（clamp），OKX 带 `mgnMode`；`set_margin_mode` 对 OKX 带 `lever`，把 `-4046`/“no need” 归为成功。这两个方法当前无调用方（§5.3）。

## 7. 你开实盘前必须亲手做的步骤（清单）

1. 解决 §5.1 的 OKX 网络（`AXIOM_OKX_HOSTNAME` 或修网络），重跑 `.venv\Scripts\python.exe scripts\live_readiness_check.py` 直到 1–5 项全过；
2. 交易所开测试网/模拟盘 Key（OKX Demo Trading），写入 `.env`（**不发给任何线程/聊天**），`AXIOM_TESTNET=true`，跑 `--rehearse` 直到第 9 项全过（演练会真实下一笔远离市价的限价单并撤掉）；
3. 读 §1 诚实声明，**决定策略与杠杆口径**——在 10–100x 口径下有一条正期望策略之前，`mode=live` 没有意义；
4. testnet ≥ 7 天（建议 14）+ paper 前向 ≥ 30 笔（10–100x 口径重验）；
5. 换主网 Key（先只读权限），重跑检查单 6–8 项（私有只读/权限/风控预演）；
6. 给 Key 加交易权限 + IP 白名单；确认账户保证金模式与 `margin_mode=cross` 一致、时间已 NTP 同步；
7. **保持 `AXIOM_TESTNET=false`**、确认 `.env` 无遗留测试网 Key，重启 API 进程（清掉旧 ccxt client 缓存）；
8. 设 `AXIOM_ENABLE_LIVE=1` → `PUT /api/settings` 开 `execution.live_trading_enabled=true`、`execution.mode=live` → `GET /api/live/status` 确认 `enabled=true` 且 `reasons=[]` → 心跳开始落盘；
9. 最小名义实单验证：成交→保护单在位→`/api/live/heartbeats` 有快照→审计有 `live_order`；
10. 运行期按 RUNBOOK §5 监控；任何异常走 §3 急停六步。

## 8. 检查脚本与两次实跑记录

`scripts/live_readiness_check.py`（9 项：硬锁/密钥/连通/时间/规格/私有只读/权限/风控预演/演练）全程只读，`--rehearse` 仅在 `AXIOM_TESTNET=true` 时真下单；`--json` 留档，退出码 0=全过。

| 实跑 | 交易所 | 结果 | 说明 |
|------|--------|------|------|
| 07:40 `var/_check1.log` | gate（当时 settings） | 通过 4 / 失败 0 / 跳过 5 | 公网 gate 可通；BTC 楷 tick 0.1、步长 1.0、杠杆上限 200 |
| 08:30 `var/_check2.log` + `var/live-readiness-20270101.json` | okx（settings 改后） | 通过 1 / **失败 3** / 跳过 5 | 硬锁通过；连通/时间/规格全因 `www.okx.com` 超时失败（§5.1）；其余因无密钥跳过 |
| 09:36 `var/live-readiness-20270101-2.json` | okx | 通过 1 / **失败 3** / 跳过 5 | 与 08:30 相同：`www.okx.com` 仍超时，`www.okx.reise` 带 `User-Agent` 可直连（`{"code":"0"...}` 实测，见下）；硬锁仍 `enabled=false` |
| 09:30 本机 :8000 旧进程 smoke（httpx） | gate（旧内存设置） | `GET /api/live/status` 200 `enabled=false`；`POST /api/live/order` **403**；`GET /api/settings` → `mode=paper, exchange=gate, live_trading_enabled=false`；`GET /api/live/diagnostics` 在该旧进程上返回 SPA 的 HTML（旧代码没有该路由，属预期） | 该进程还跑着旧代码（内存 exchange=gate → 会改磁盘 settings.json），**不要**靠它验证新端点；等用户重启后再用 `/api/live/diagnostics` |

## 9. pytest 记录（只跑、未修他人失败）

**2027-01-01 09:36 最新全量**（`.venv\Scripts\python.exe -m pytest -p no:cacheprovider --tb=no -W ignore -q`）：**rc=0，692 项收集全过**（`var/_count.txt` 按文件汇总：`test_live_readiness.py` 31、`test_live_readiness_script.py` 6，本线程 37 项全过）。上一轮的 5 项 `test_community_detector` 失败已被并发线程修掉。四文件聚焦跑（`tests/test_execution.py tests/test_api.py tests/test_live_readiness.py tests/test_live_readiness_script.py`）同样 rc=0，仅一条 starlette `DeprecationWarning`（`test_health_endpoint`）。


最终全量：`python -m pytest -q -p no:cacheprovider --junitxml=var\_junit2.xml`（08:18:53），`684 tests / 5 failures / 0 errors / 0 skipped`（此前一轮 662/6，他线程新增测试并修复 1 项）。

5 项失败**全部**位于 `tests/test_community_detector.py`——第 7 线程并发新建的文件（`test_fvg_geometry_lifecycle_and_causality`、`test_retracement_and_ote_band`、`test_prefix_invariance`、`test_no_object_is_stamped_with_an_unknowable_bar`、`test_parity_helper_smoke`）。按并发约定不属于本线程的管辖范围，不修改，仅记录。本线程交付的 **29 项全部通过**（`test_live_readiness` 23 + `test_live_readiness_script` 6，junit 计数核过）。

---

### 附：各线程产出的交叉引用

`docs/strategy-improvement-report.md`（第 2 线程，lev3 快照口径过闸结论）、`docs/leverage-merge-report.md`（第 5 线程，10–100x 拍板与快表）、`docs/data-paper-report.md`（第 3 线程，paper 修复与前向建议、funding 失真）、`docs/okx-data-guide.md`（本机 DNS 污染与备用域）。§1 的结论就是这三份报告在同一口径问题上的交叉点。

---

## 10. OKX 持仓模式（net / long_short）与 `reduceOnly` / `closeFraction`（2027-01-01 09:00 追加修补）

**为什么改**：OKX 官方规则是 `reduceOnly` 只对 MARGIN 单以及 **net（单向持仓）** 下的 FUTURES/SWAP 单有效；`long_short`（双向持仓）账户不接受 `reduceOnly`，平仓必须 `side` + `posSide`（比如平多 = sell + posSide=long）；`posSide` 缺失会被 51000 拒绝。`closeFraction`（`/api/v5/trade/order-algo`）只支持 `"1"`、与 `sz` 互斥，net 模式下用它必须同时给 `reduceOnly=true`。此前 `live.py` 的注释与参数集把 `reduceOnly` 当成「OKX 不能带」是错的，这次按官方文档改正。

**改了什么（`src/axiom_perp/execution/live.py`，7 处）**：

| 位置 | 改动 |
|------|------|
| `__init__` | 新增 `self._position_mode: dict` 缓存（经 `fetch_position_mode` / `verify_permissions` 填充） |
| `fetch_position_mode()` | 结果缓存并返回副本（`hedged` / `info` / `supported`）；同一客户端只查一次 `privateGetAccountConfig` |
| `_net_mode()`（新增） | 惰性解析：缓存空时调用 `fetch_position_mode()`；查询失败 WARNING 并**按 net 处理**（OKX 默认单向持仓）；非 OKX 恒 True |
| `_order_params()` | `reduceOnly` 仅在 `_net_mode()` 为真时放入 params（long_short 下不带，交给下面的拒绝门禁） |
| `_place_order_inner()` | OKX 且 long_short 时：`reduce_only` 单**直接拒绝**（中文原因：需显式 posSide，请改单向持仓）；开仓单放行但 WARNING 提示可能 51000 |
| `_place_conditional()` | OKX 分支：net 模式 `closeFraction="1"` **必须配 `reduceOnly=True`**（ccxt 的 `shouldOmitSize` 靠它省掉 `sz`）；long_short 直接拒绝（不发送已知无效单） |
| `diagnostics()` | OKX 块新增 `position_mode`（"net（单向持仓，未查询，按 OKX 默认）"/"long_short（双向持仓）"/"net（单向持仓）"）与 `reduce_only_note` |

**测试**：`tests/test_live_readiness.py` 新增 8 项（净 23→31）：net 模式平仓带 `reduceOnly`；long_short 拒 `reduce_only` 单（`exchange.orders == []` 证明网络请求未发出）；long_short 拒保护单（place_protective_orders 两项均 rejected）；long_short 开仓单放行并出 WARNING（caplog）；conditional 单带 `closeFraction="1"` + `reduceOnly=True` + `tdMode=cross`；`fetch_position_mode` 缓存（`position_mode_calls == 1` 且返回副本）；模式未知按 net；diagnostics 两个新字段。`FakeExchange` 增加 `position_mode_payload` / `position_mode_calls` / `fetch_position_mode()` 三个测试夹具字段，不改动原有用例。

**操作含义（写进 RUNBOOK §6）**：OKX 账户必须是**单向持仓（net）**。如果账户是双向持仓，平仓/保护单会被本地拒绝（不发请求），开仓单会警告并可能被交易所 51000 拒；此时请到 OKX 网页 → 交易设置 → 持仓模式 → 切「单向持仓」，重启后 `GET /api/live/diagnostics` 的 `okx.position_mode` 会显示 `net（单向持仓）`。`GET /api/live/diagnostics` 未做查询前显示「未查询，按 OKX 默认」是正常现象（模式在首次下单/权限核验时才读）。

**仍未做（属后续工程建议，未改共享文件）**：
- `execution.exchange` 的代码兜底仍是 `"binanceusdm"`（`exchange_id` property 里的 `or "binanceusdm"`）。`config/default.json`、`config.py`、`.env.example` 已是 `okx`；`config/settings.json` 磁盘值也已是 `exchange: "okx"`（09:00 只读核对）。建议把兜底改成 `"okx"`（需改 `live.py` 的常量；本线程按「不扩大改动面」只写建议）；`tests/test_live_readiness.py::test_binanceusdm_does_not_need_passphrase` 仍以 `AXIOM_EXCHANGE=binanceusdm` 显式覆盖的方式测「非 OKX 不读 passphrase」，改兜底不影响该用例。
- `README.md` 第 106 行 `max_leverage = 3.0` 与第 113–118 行「四条件 + `AXIOM_EXCHANGE` 默认 `binanceusdm`、无 passphrase」已过时：应改为 `max_leverage = 100.0`、`leverage_min=10/leverage_max=100/margin_mode=cross/trailing_stop_atr=3.0`、条件 4 加 `AXIOM_API_PASSPHRASE`（OKX 必需）、`AXIOM_EXCHANGE` 默认 `okx`。
- 所有共享文件工程项（PaperDesk 持久化、`reload_settings` 联动 / `reset_client`、`ResilientProvider` 冷却、`last_source unknown`、`PUT /api/settings` 对 `execution` 段的保护 / 二次确认、`/api/live/status` 的 `reasons` 列表、dashboard 503、`data/okx.py` docstring、前端 `halt_kind`/`day_start_equity` 类型、`LiveOrderPayload.quantity` 单位「张」、实盘熔断器接线）——均按约定**只写建议**，未动共享文件，详见 §5、§7。
