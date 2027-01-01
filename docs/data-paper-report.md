# 数据与模拟盘报告（data-paper-report）

- 日期：2027-01-01
- 讨论串：第 3 线程「数据与模拟盘」（第 1 线程见 `docs/baseline-report.md`，第 2 线程见 `docs/strategy-improvement-report.md`）
- 约束执行情况：未触碰任何实盘开关（`execution.mode=paper`、`live_trading_enabled=false`、未设置 `AXIOM_ENABLE_LIVE`、未下任何真实订单）；**未修改 `config/settings.json`**（含其中的 `max_leverage=100`；据主会话记忆，用户已拍板"全仓永续 10x–100x、`leverage_min=10`、`leverage_max=100`、`max_leverage=100` 不改回 3、`trailing_stop_atr=3.0`"）；未修改 `execution/live.py`、未改 `risk/manager.py`/`config.py`/`backtest/engine.py` 的并发改动；`.env` 只按"键名是否存在"做了只读核对（`grep -o` 只输出键名，未读取/打印任何密钥值）。

> **本线程环境限制（如实说明）**：隔离 Linux 沙箱在本会话启动失败（`Workspace unavailable ... HYPERVISOR_VIRT_DISABLED`），且浏览器 MCP（Playwright / Magpie / Chrome DevTools）不可用，主会话也要求不使用 git MCP。因此本线程**无法执行 pytest，也无法对 `127.0.0.1:8000` 发起 HTTP 探测**。所有结论来自：读代码、读 `config/settings.json`、`var/` 目录文件、`.env` 键名（只看是否存在）。凡属推断的地方都单独标注；**pytest 与 HTTP 复核命令列在 §8，请主线程/第 4 线程执行**。

---

## 0. 结论速览（TL;DR）

1. **修了 `PaperDesk` 一个致命问题和一个同类问题，外加三处一致性修复**（均在 `execution/desk.py`，`api/state.py` 只改一行）：
   - **日亏熔断不重置**（线程 2 留下的 §7.8）：按 UTC 日重置 `day_start_equity`，只在 `halt_kind == "daily"` 时解除熔断；`drawdown` 仍永久锁定，优先级与 `BacktestEngine` 一致。
   - **滚动窗口下新 K 线永远不处理**（本线程新发现，比熔断更严重）：实盘 `candles(limit=720)` 是固定长度的滚动尾巴，旧代码用"帧内下标"当游标（`_last_index`），窗口满 720 根后 `range(720, 720)` 永远为空 → 第一次 tick 采纳历史后**再也不会交易**。已改为按时间戳定位新 bar（`_last_ts` + bisect），并把持仓 `bars_held` 也改成按 `entry_ts` 计算（旧实现跨窗口后会算错持仓根数、提前/错位触发 `max_hold_bars`）。
   - **funding 永不结算**：旧代码用帧内下标 `(index + 1) % interval == 0`，窗口满后每根新 bar 都落在 index 719（`720 % 32 != 0`），15m 盘的 8h 资金费永远不扣。已改成按绝对 bar 时间对齐（每 32 根 15m bar，即 UTC 00:00/08:00/16:00）。
   - **settings 热更新不同步**：`AppState.reload_settings` 过去只换 `desk.settings`，`desk.risk.settings`（风险参数）和 `ledger.costs`（费率/滑点/funding）仍指向旧对象，`_analysis_cache` 也不失效。新增 `PaperDesk.apply_settings()` 并在 `reload_settings` 调用。
   - `snapshot()["risk"]` 新增 `halt_kind`、`day_start_equity` 两个字段；`set_market` 不再把已有持仓的 `symbol` 改写成新市场（会伪造成交记录）。
2. **当前运行的 API server / paper 盘**：只能做文件级核查。`var/axiom.db-wal`、`var/axiom.db-shm` 存在（SQLite 有活跃连接），与线程 1/2 "`127.0.0.1:8000` 有服务在跑且反复改写 `settings.json`"一致（**推断**，未能 HTTP 实测）。`settings.paper.auto_start=true` + `execution.mode=paper` → 服务启动时 `warmup()` 会 `desk.start()`；但**在跑的那个进程加载的是修复前的 desk 代码**，按旧游标逻辑它只会采纳历史、之后永不产生任何成交（纸面快照应为 `running=true / equity=10000 / 无持仓无成交`）。**需要重启服务才会用上本线程的修复**——是否重启由用户决定，本线程未动任何进程。
3. **数据源**（键名核对 + 代码路径）：
   - Gate 公共 REST：`provider=auto` 首选 Gate（`_preferred` 机制），本机可用（线程 1/2 已验证）；`fallback_synthetic=false`，全失败时 **抛 `ProviderError`（不会悄悄用合成数据）**，`/api/dashboard`、`/api/backtest` 会 500，paper 循环捕获异常后每 15s 重试并记 `error` 事件；最坏延迟约 40–50s/次（Gate 8s + ccxt 探测 24s + Binance 8s + Bybit 8s），且 ccxt 失败后**每次请求都会重试 24s 探测**（建议第 4 线程加失败冷却）。
   - Gate 微观结构（orderbook/gex/footprint）：默认开启；每个卡片失败都返回 `available=false` + 中文 `reason`，不抛异常；footprint 在逐笔不可用时回退为 OHLCV 近似（`mode=ohlcv_approx`、`source=*_ohlcv`）。
   - OKX：`.env` 里 `OKX_API_KEY/OKX_API_SECRET/OKX_PASSPHRASE/OKX_SIMULATED/OKX_BASE_URL` 五个键名均存在（`OKX_SIMULATED=1`、`OKX_BASE_URL=https://www.okx.reise` 与已知背景一致）；`okx.reise` 在官方白名单内，允许携带密钥；公开 6 个端点 + 只读私有 4 个端点均"永不抛异常"，失败/冷却（30s）时 `available=false` + 原因；`/api/okx/trades` 有 OHLCV 回退。`docs/okx-data-guide.md §5.3.1` 记录 2027-01-01 曾在 `:8000` 实测四个私有接口全部 `code:"0"`。**OKX 不接入 `MarketDataService`**，回测/paper 仍只走 Gate K 线；OKX Key 只读、`OkxClient` 没有任何下单接口。
   - CoinGlass：`.env` **没有** `COINGLASS_API_KEY` → `/api/derivatives` 与 dashboard 的 `derivatives` 均为 `available=false, reason="未配置 COINGLASS_API_KEY，衍生品数据不可用。"`。
4. **自迭代**：`settings.json` 中 `evolution.enabled=false`，`warmup()` 的 `start_evolution_scheduler()` 直接返回、不建线程。但 **`POST /api/evolution/run` 不受 `enabled` 限制**，仍可手动跑；其采纳白名单含 `risk_per_trade_pct` 并会 `save_settings` 写盘（`strategy` + `trading.risk_per_trade_pct`，不碰 `execution`）——全部门槛通过才会写。**在 `enabled=false` 之后再打开 `enabled` 不会立刻起调度线程（要重启服务）**。
5. **实盘硬锁**：`GET /api/live/status` 返回 `LiveBroker.status()`：当前应为 `enabled=false`、`reason="设置项 execution.live_trading_enabled 未开启。"`（**只给出第一条阻塞原因**，其余以布尔字段暴露：`setting_enabled=false`、`env_enabled=false`、`mode="paper"`、`credentials_present=false`、`exchange="gate"`、`testnet=false`）。`POST /api/live/order`（payload 合法时）必 403，`detail` 就是这条原因；payload 不合法（如 `quantity<=0`）先被 Pydantic 422 拦下。`.env` 里没有 `AXIOM_ENABLE_LIVE`、`AXIOM_API_KEY`、`AXIOM_API_SECRET`（只有 OKX 只读 Key，`LiveBroker` 不读它们）→ 四道锁同时关闭。
6. **可信模拟盘建议**：用户已拍板"全仓永续 10x–100x、`max_leverage=100`、`trailing_stop_atr=3.0`"（主会话记忆）。在这个口径下，线程 2 的表里**没有可采纳的过闸策略**：唯一在 lev3 下过闸的 `ifvg | BTC 15m` 在 lev100 下 avg_r **−0.757**（20 笔、−14.34%）不过闸；20 格里只有 `smc | ETH 1h` 三门槛全过（67 笔、avg_r +0.045、p=0.006、OOS 18 笔 +0.114/p=0.005），但它 lev3 下不显著、经济意义接近零、20 格里挑 1 个，且线程 2 的数字尚未包含现在默认开启的 `trailing_stop_atr=3.0` 退出结构。**另有实现级失真必须先修**：`RiskManager.evaluate` 按 cross 算出的爆仓价（`equity×leverage/quantity`）与 `Position.liquidation_price()` 不一致——后者接受 `cross` 参数却忽略它，仍按 `1/leverage` 算 → 100x 下多单爆仓价仅入场价 −0.5%（`0.995×entry`），而 `PaperDesk`/`BacktestEngine` 都是先用这个爆仓价判 `liquid_hit` 再判止损。**所以：不要拿 `ifvg|BTC 15m` 当"过闸策略"直接塞进服务器 auto_start 的 paper 盘**（它现在是四族 `enabled_strategies` + lev100/cross，完全不是过了闸门的配置，且 lev100 下它本来就不过闸）；先在最终口径下修好爆仓/保证金口径并重跑闸门，再用独立的前向观察脚本做"实现演练"（见 §6）。

---

## 1. 修改内容（`execution/desk.py`、`api/state.py`、`tests/test_paper_desk.py`）

### 1.1 日亏熔断按 UTC 日重置（线程 2 §7.8 的遗留）

根因：`PaperDesk._state.day_start_equity` 只在构造/`reset()` 时设为起始权益；`RiskManager.evaluate_account()` 只置 `kill_switch=True` 不解除 → 一旦累计亏损触及 `daily_loss_limit_pct`（3%），paper 盘永久停手。

修复（与 `BacktestEngine.run` 完全同构）：

- `PaperDesk` 新增 `_current_day`（= `ts // 86_400_000`）。首 tick 采纳历史时设为最后 bar 的 UTC 日。
- 处理每根新 bar 时若 `day_id != _current_day`：`state.day_start_equity = ledger.equity`；若 `kill_switch and halt_kind == "daily"` 则清 `kill_switch/kill_reason/halt_kind`；`halt_kind == "drawdown"` 不清（回撤 15% 硬熔断永久锁定；`evaluate_account` 里回撤分支优先，仍会重新打 `drawdown` 标签）。
- 语义：日亏 3% 只停当天；新的一天按日界权益（含浮亏的 `ledger.equity`）重新计算；`peak_equity` 跨日保留，回撤熔断不会因换日解除。
- `snapshot()["risk"]` 增加 `halt_kind`（`""|"daily"|"drawdown"`）与 `day_start_equity`，前端 `Paper.tsx`/`Risk.tsx` 只读已有字段，多两个字段无害（`frontend/src/types.ts` 的 `PaperSnapshot.risk` 类型未同步，属前端改动，留给第 4 线程）。

### 1.2 滚动窗口游标：新 bar 永远不处理（新发现，严重）

旧实现：`self._last_index` 是**帧内下标**，首 tick 后设为 `len(frame)-1`；之后 `for index in range(self._last_index + 1, total)`。而 `tick()` 取的是 `data.candles(symbol, timeframe, limit=720)`，`MarketDataService` 返回 `frame.tail(720)` 的**固定长度滚动窗口** → 第二次起 `len(frame)` 仍是 720 → `range(720, 720)` 永远为空 → **desk 在第一次采纳历史后不会再看任何新 K 线，零成交**（除非行情不足 720 根或窗口长度变化）。

修复：

- 游标改为 `self._last_ts: int | None`（最后一根已处理 bar 的 `ts`）。每次 `_process` 用 `bisect_right(ts_list, self._last_ts)` 找第一根新 bar，处理到 `ts_list[-1]`。若停机很久、`_last_ts` 早于窗口起点，则把窗口内所有 bar 逐根补处理（与引擎一致的回放语义）。
- `_bars_held(position, index, ts_list)`：旧代码的 `held = index - position.entry_index` 在窗口滚动后错位（`entry_index` 是入场时帧内下标）。改为按 `position.entry_ts` 在**当前窗口**里 bisect 出 entry 位置再算 `held`；早于窗口起点的持仓按下界 `entry_index=0` 处理（在 `max_hold_bars=96 ≪ 720` 下不会发生）。`_close()` 参数由 `index` 改为直接传 `bars_held`。
- `reset()` / `set_market()`（无持仓时）把 `_last_ts`、`_current_day` 一起清空，等价于旧的"重置游标、下次 tick 重新采纳历史"。

### 1.3 funding 结算按绝对时间对齐（旧实现同样依赖帧内下标）

旧：`if (index + 1) % interval == 0: apply_funding(ts)`。在固定长度窗口下，新 bar 永远落在 `index = 719`，`(719+1) % 32 = 16` → **新 bar 永远不触发 funding**（首 tick 采纳历史直接 return，也不结算）。15m × 32 根 = 8h，本来对应交易所 8h 资金费时点。

修复：`if (ts // bar_ms) % funding_interval == 0: apply_funding(ts)`，`bar_ms = timeframe_to_ms(timeframe)`。15m 下恰好落在 UTC 00:00 / 08:00 / 16:00 的 bar 开头上（与币安/Gate 永续的 8h 结算时点一致），不再受窗口长度影响。
注意：`BacktestEngine` 的 `(index + 1) % interval == 0` 是**相对数据集首根**的（线程 2 实验口径）；paper 盘改为 UTC 对齐后口径与回测有 ≤ 一根 bar 的相位差——这是有意的修正（实盘 funding 本来按 UTC 8h），也已写进 §9 给第 4 线程做统一。

### 1.4 settings 热更新一致性

- 新增 `PaperDesk.apply_settings(settings)`：更新 `self.settings`、`self.risk.settings`（此前风险经理一直拿着构造时的旧 `Settings` 对象 → 改 `daily_loss_limit_pct` / `max_drawdown_pct` / `risk_per_trade_pct` 对 paper 盘不生效）、`_ledger.costs` 的 `fee_bps/slippage_bps/funding_rate_bps/funding_interval_bars`，并清 `_analysis_cache`（否则同一根 bar 上改策略参数后仍复用旧分析结果）。
- `AppState.reload_settings()`：`self.desk.settings = self.settings` → `self.desk.apply_settings(self.settings)`。

### 1.5 `set_market` 不再改写已有持仓的 `symbol`

旧代码会把所有 open position 的 `symbol` 改成新市场名（伪造成交记录）；已删除该循环并注释：持仓保留入场时的 symbol；有持仓时切换市场本身仍不安全（会用新市场价格管理旧持仓），调用方应先平仓。`set_market` 目前在 `src/` 里没有任何 API 路由调用（仅 desk 内部方法），影响面很小。

### 1.6 测试（`tests/test_paper_desk.py`）

新增 4 个、调整 2 个既有断言：

| 测试 | 验证点 |
|---|---|
| `test_paper_desk_daily_halt_rearms_on_a_new_utc_day` | 同日 −4% 触发 `halt_kind="daily"`；次日首根 bar 解除熔断、`day_start_equity` 重置为日界权益 9,600、`daily_pnl=0` |
| `test_paper_desk_drawdown_halt_stays_latched_across_days` | −17% 触发 `halt_kind="drawdown"`；跨日后仍锁定，`kill_reason` 含"回撤" |
| `test_paper_desk_processes_new_bars_with_a_full_rolling_window` | 3 根固定长度窗口逐根滑动：`_last_ts` 前进、新 bar 上的信号进入 `_pending`、下一根 bar 成交开仓（旧实现此处永远停在 `range(3,3)`） |
| `test_paper_desk_charges_funding_on_utc_8h_boundary` | 07:30 开的仓在 08:00 UTC bar 结算 funding（`ledger.funding_paid > 0`），旧的帧内下标写法在该帧长下不触发 |
| `test_paper_desk_snapshot_contains_risk_block`（改） | 风险块字段集合加入 `halt_kind`、`day_start_equity` |
| `test_paper_desk_initial_snapshot`（改） | `max_leverage` 断言改为"等于 `desk.settings.trading.max_leverage`"，不再硬编码 3.0（并发线程已把默认值夹紧到 10，旧断言必炸，与本线程无关） |

测试直接用合成的 15m OHLCV 帧调用 `desk._process(frame, SimpleNamespace(signals=[...]), "15m")`，不触网、不依赖真实时钟。`DAY1 = 1_767_225_600_000`（2026-01-01 00:00 UTC），`DAY1 // 900000 = 1963584 = 32 × 61362` 恰好落在 funding 边界，已在测试注释/断言中体现。

### 1.7 收尾补充的两处 paper↔回测一致性修复（2027-01-01 补）

1. **按含滑点成交价定仓**：`BacktestEngine` 用 `risk.evaluate(entry=fill)`（fill = 开盘 ± 滑点），旧 `PaperDesk` 用 `entry=bar_open`。desk 已改为先算 `fill` 再 `evaluate(entry=fill)`，与回测逐笔同口径。
2. **成交记录盈亏对账**：`Ledger.close_position` 记的 `trade.pnl = gross − 退出费`，入场费在开仓时已从现金扣除、funding 在结算时已扣，但旧 desk 的 `trade.pnl / r_multiple` 没有把这两项折回去（回测在结尾有对账）。desk 的 `_close` 现在做同样的对账（`trade.pnl -= entry_fee + funding`、重算 `pnl_pct` 与 `r_multiple = pnl / risk_amount`），使 `sum(trade.pnl) == equity − starting_equity`，UI 上的逐笔 R 与回测一致。
（这两处改动因下方 §11 的并发 `Ledger.open_position(trailing_atr=...)` TypeError，尚未被"开仓→平仓"路径的测试覆盖到，仅代码走查。）

---

## 2. 模拟盘其他问题（已列出，未改的给出建议）

| # | 问题 | 影响 | 建议 |
|---|---|---|---|
| 1 | **PaperDesk 状态只在内存**：无持久化，服务重启/`/api/paper/reset` 后账户、持仓、成交、权益曲线全部归零；`var/axiom.db` 只存回测/优化/进化记录 | 重启 = 丢全部 paper 历史，"可信模拟盘"的观察记录无法跨重启 | 第 4 线程：把 `desk.snapshot()`/ledger 定期（每 bar 或每 N 秒）落 SQLite，启动时恢复；或至少每笔成交写 `storage` |
| 2 | **auto_start 只在 `warmup()` 评估一次**：之后用 `PUT /api/settings` 改 `paper.auto_start` / `execution.mode` 不会启动或停止正在跑的 desk；`reload_settings` 不重新检查 | 用户以为关了 auto_start 其实还在跑（反之亦然） | 在 `reload_settings`/`update_settings` 里按新值 `desk.start()/stop()`（注意：不要影响正在观察的 paper 账户） |
| 3 | **`data.reconfigure()` 从未被调用**：`PUT /api/settings` 改 `data.provider/timeout/fallback_synthetic/execution.exchange` 后 `MarketDataService.provider` 仍是旧配置（只换了 `data.settings` 引用） | 改数据源设置"没生效"，要重启 | `reload_settings` 里调 `self.data.reconfigure(self.settings)`——但注意 `tests/test_api.py` 的 `app_client` 测试把 `provider=synthetic` 只设在内存对象上、没写盘，`reload_settings` 读回 tmp settings 后是 `auto`，加了 reconfigure 会让后续 dashboard 测试走真实网络。"只改数据设置才重建"或让测试把 synthetic 写进 tmp settings 文件（留给第 4 线程统一） |
| 4 | `_run()` 的 `tick_seconds` 在启动线程时读一次，之后改 `paper.tick_seconds` 不生效 | 小事 | 每轮循环重读 |
| 5 | `stop()` 只 `join(timeout=5.0)`；一次 tick 可能因网络超时 >5s，此时 `start()` 可再起一个线程 → 两个 tick 并发、重复处理 | 极端情况下的重复成交/竞争 | `stop()` 后检查 `thread.is_alive()` 再允许 `start()`；或给 `tick()` 加非阻塞锁 |
| 6 | `paper.confidence_buffer` 在 `PaperConfig` 里有定义但 desk 从未使用 | 改它无效 | 要么在 `_process` 过滤信号时 `min_confidence + confidence_buffer`，要么删掉字段 |
| 7 | **爆仓价口径不一致**（并发线程的半成品）：`RiskManager.evaluate` 按 cross 算出 `decision.liquidation_price`（距离 = `equity×leverage/quantity`，通常很远），但 `PaperDesk`/`BacktestEngine` 从不使用它，而是调 `Position.liquidation_price(maintenance, cross=...)`——`models.Position.liquidation_price` **接受 `cross` 参数却忽略它**，仍按 `1/leverage` 算 | `max_leverage=100` + cross 下：多单爆仓价 = 入场价 × (1 − 1/100 + 0.005) ≈ −0.5%，15m 一根普通波动即可打到；且 desk/engine 都是**先判 `liquid_hit` 再判 `stop_hit`**，止损 0.6% 的单子可能被记为"爆仓"成交；本应 1R 的止损变成 0.5%/止损% 的损益 | **高优先级**：用户已拍板 lev100/cross，所以这不是"待拍板"而是必须尽快修。线程 5（合并）/第 4 线程二选一（改 `Position.liquidation_price` 真按 cross 用 `equity`，或把 `decision.liquidation_price` 存到 Position 并优先使用），并统一回测/paper 的判定顺序；修好前 lev100 的 paper/回测结果都带"提前爆仓"失真 |
| 8 | `execution.funding_rate_bps=0.01`（settings.json）= 每 8h 0.0001%，比真实永续资金费（常见 ±0.01%/8h = 1 bps）**小 100 倍**；线程 2 的闸门全部按这个成本假设 | paper 的 funding 成本几乎可忽略，与真实盘不符 | 做"可信模拟盘"时把 `funding_rate_bps` 设成真实量级（如 1.0，或直接用 Gate ticker 的实时 `funding_rate`）并重跑一次敏感性——这属于用户/主会话决定，本线程未改 settings |
| 9 | `data/provider.py::ResilientProvider`：ccxt 探测失败后没有冷却，每次失败请求都重走 `as_completed(timeout=8*3=24s)` 的 ccxt 探测 + Binance 8s + Bybit 8s | Gate 抖动时一次请求可卡 40s+，paper tick 间隔 15s 会被拖慢 | 给 `_ccxt_failed` 加时间戳冷却（如 60s），失败后跳过 ccxt/binance/bybit 直接报错 |
| 10 | `GET /api/health` 的 `data_source` 在首次成功拉取前恒为 `"synthetic"`（`ResilientProvider.last_source` 初始值），即使 `fallback_synthetic=false` | 健康检查误导（"明明没用合成数据"） | 初始值改为 `"unknown"` 或首次请求后刷新 |
| 11 | `docs/okx.py` 文件头 docstring 仍写 "okx.com was not reachable ... live behaviour still needs a reachable www.okx.com"，与 `docs/okx-data-guide.md §5.3.1`（已实测 okx.reise 可用、私有接口 code 0）矛盾 | 文档误导 | 第 4 线程更新 docstring |

---

## 3. 正在运行的 paper 盘 / API server（只读核查）

**能确认的（文件级证据）**

- `var/axiom.db`、`var/axiom.db-wal`、`var/axiom.db-shm` 都存在：SQLite 在 WAL 模式下只要还有连接打开就会保留 `-wal`/`-shm`，`AppState.__init__` 创建 `Storage(_storage_path())` 并在 `shutdown()` 才 `close()` → **有一个 axiom 进程（几乎可以肯定是 API server）正在运行并持有数据库**（推断）。
- `config/settings.json` 的当前内容（本线程读取时）：

| 段 | 关键值 |
|---|---|
| trading | `default_symbol=ETH/USDT:USDT`、`timeframe=15m`、`risk_per_trade_pct=1`、**`max_leverage=100`**、`max_drawdown_pct=15`、`daily_loss_limit_pct=3`、`max_open_positions=2`（未写 `leverage_min/margin_mode` → 用新默认 `10` / `cross`） |
| strategy | `min_confidence=70.0`、`min_rr=2.0`、`target_rr=2.5`、`swing_length=4.0`、`max_hold_bars=96`、`break_even_after_r=1`、`enabled_strategies=[pb,ifvg,smc,ote]`（未写 `trailing_stop_atr` → 用默认 3.0） |
| execution | `mode=paper`、`starting_equity=10000`、`fee_bps=4`、`slippage_bps=1.5`、`funding_rate_bps=0.01`、`live_trading_enabled=false`、`exchange=gate`、`funding_interval_bars=32` |
| data | `provider=auto`、`fallback_synthetic=false`、`request_timeout_seconds=8`、`cache_ttl_seconds=8` |
| paper | `tick_seconds=15`、`symbol=BTC/USDT:USDT`、`timeframe=15m`、**`auto_start=true`** |
| evolution | `enabled=false`、`interval_minutes=240`、`trials=24`、`limit=1400`、`symbol=BTC/USDT:USDT`、`timeframe=1h`、`min_oos_trades=8`、`min_oos_sharpe=0`、`min_oos_return_pct=-2` |

**`settings.paper.auto_start=true` 的行为（代码路径）**

- `api/app.py::lifespan` → `runtime = AppState()` → `runtime.warmup()`：
  - 若 `settings.execution.mode == "paper" and settings.paper.auto_start and not desk.running` → `desk.start()`（后台 daemon 线程，每 `max(2, tick_seconds)=15s` 调一次 `tick()`）。
  - 另起一个线程预取 `data.candles(default_symbol, timeframe, 300)`，再 `start_evolution_scheduler()`（`enabled=false` 时直接返回）。
- `auto_start` 只在这一次判断；之后改它不会重启 desk（见 §2 #2）。
- 停止/重置只能走 `POST /api/paper/stop`、`POST /api/paper/reset`（`/api/paper/start` 重新启动）。这些操作会改内存状态，**本线程未调用**。

**在跑的那个进程里的 paper 快照（推断，未能 HTTP 实测）**

- 它启动时加载的是修复前的 `execution/desk.py`（`_last_index` 游标 + 不重置的日亏熔断 + 帧内 funding）。首次 tick 采纳 720 根历史后，滚动窗口下 `range(720,720)` 恒空 → **此后不产生任何 signal/fill/close**（除非它启动时 Gate 还不可用导致首 tick 失败/不足 720 根）。
- 所以预期 `GET /api/paper`：`running=true`、`mode=paper`、`symbol=BTC/USDT:USDT`、`timeframe=15m`、`balance=equity=10000.0`、`positions=[]`、`trades=[]`、`orders=[]`、`risk.kill_switch=false`（旧版快照没有 `halt_kind/day_start_equity` 字段）。
- **`POST /api/paper/*`、重启服务都会重置/影响用户正在跑的 paper 状态——本线程没有做任何启停，也未向 `:8000` 发任何请求。** 若用户希望让修复生效，需要重启 API server（会丢弃内存里的 paper 状态；按上面的推断它本来也没有任何持仓/成交）。

**请主线程复核的命令**（PowerShell）：

```powershell
curl.exe -s http://127.0.0.1:8000/api/health
curl.exe -s http://127.0.0.1:8000/api/paper
curl.exe -s http://127.0.0.1:8000/api/live/status
curl.exe -s http://127.0.0.1:8000/api/evolution
curl.exe -s -X POST http://127.0.0.1:8000/api/live/order -H "Content-Type: application/json" -d '{"symbol":"BTC/USDT:USDT","side":"buy","quantity":0.01,"order_type":"market"}'
```

（最后一条应返回 HTTP 403 与 JSON `detail`；不要用 `/api/paper/*` 做只读检查，它们是写操作。）

---

## 4. 数据源核查（当前 `.env` 键名 + 代码路径）

`.env` 只读核对结果（仅键名存在性，未读取值）：`OKX_API_KEY`、`OKX_API_SECRET`、`OKX_PASSPHRASE`、`OKX_SIMULATED`、`OKX_BASE_URL` **存在**；`COINGLASS_API_KEY`、`AXIOM_ENABLE_LIVE`、`AXIOM_MICROSTRUCTURE`、`AXIOM_OKX`、`AXIOM_API_KEY`、`AXIOM_API_SECRET`、`AXIOM_EXCHANGE`、`AXIOM_TESTNET` **不存在**。`OKX_SIMULATED=1`、`OKX_BASE_URL=https://www.okx.reise` 与已知背景一致（用 `-o` 只匹配了这两个非敏感赋值做确认）。

### 4.1 总表

| 数据源 | 当前 available（推断） | 依据 | 失败/降级表现 |
|---|---|---|---|
| Gate 公共 REST（K 线 / 合约 / ticker / forming bar / funding） | ✅ | 线程 1/2 实测 `api.gateio.ws` 可用；`provider=auto` 链 `_preferred → gate → ccxt → binance → bybit`，Gate 成功后会成为 `_preferred` | 失败的 provider 记入 `errors`，继续尝试下一个；`fallback_synthetic=false` → 全失败 **抛 `ProviderError`**（`last_error` 保留原因）。`fetch_ticker`/`fetch_forming_bar` 吞异常返回 `None`。`/api/dashboard`、`POST /api/backtest`、`POST /api/validate` 未捕获该异常 → 500（Route 的 `try` 只接 `ValueError`）；paper 循环捕获后 `LOGGER.exception` + `_emit("error")`，下个 15s 重试。最坏延迟 ~40–50s/请求（Gate 8s + ccxt `timeout*3=24s` + Binance 8s + Bybit 8s）；ccxt 探测无冷却，之后每次请求重复 24s 探测（§2 #9） |
| Gate 微观结构 — 订单簿 `/api/orderbook` | ✅（默认开启，`AXIOM_MICROSTRUCTURE` 未设） | `GateMicrostructureClient` 默认 enabled，文档头注明 2026-12-31 对 Gate 实测 | `state.order_book_snapshot` 捕获 `GateMicroError` → HTTP 200，`available=false` + 中文 `reason`（`OkxError`/通用异常也兜底）；失败族 30s 冷却；`enabled=false` 时 reason=“微观结构数据已通过 AXIOM_MICROSTRUCTURE 关闭。” |
| Gate 微观结构 — GEX `/api/gex` | ✅（期权链 `options/tickers` + `options/contracts`） | 同上 | 捕获 `GateMicroError` → `available=false` + `reason`；无回退；30s 冷却；`disclaimer`/`dealer_assumption` 声明仅作风控上下文 |
| Gate 微观结构 — Footprint `/api/footprint` | ✅（逐笔优先） | 同上 | 逐笔失败 → 用主数据源的 OHLCV 回退：`mode=ohlcv_approx`、`source="{data.source}_ohlcv"`、`reason="逐笔成交不可用（…），已回退为 OHLCV 近似 Delta。"`；连 K 线都取不到 → `available=false` + `reason=足迹数据不可用`。`partial/coverage_pct` 标记覆盖度 |
| OKX 公共 `/api/okx/*`（instruments/candles/orderbook/trades/funding/gex） | ✅（`AXIOM_OKX` 未设 → 默认开；`OKX_BASE_URL=https://www.okx.reise` 在 `OFFICIAL_BASES` 白名单，启用 DNS 兜底 IP 的 TLS 传输，不改 SNI/校验） | `docs/okx-data-guide.md §5.3.1` 2027-01-01 在 `:8000` 实测盘口/成交/资金费率/GEX 实时；`okx.reise` 0.2s 响应 | 每个 snapshot 捕获 `OkxError` → HTTP 200 `available=false` + `reason`（含 "OKX … 接口冷却中…"）；失败族 30s 冷却；`/api/okx/trades` 逐笔失败回退 OHLCV 近似（reason 带 "OKX 逐笔成交不可用"）；candles 只留 `confirm=1` 行，无回退；缓存 TTL：盘口 0.5s / 逐笔 1s / K 线 1s / funding 15s / instruments·options·OI 60s |
| OKX 只读私有（`/api/okx/orders-pending`、`/api/okx/orders`、`/api/okx/fills`、`/api/okx/bills`） | ✅（Key/Secret/Passphrase 键名都在，`OKX_SIMULATED=1` → 签名请求带 `x-simulated-trading: 1`；基地址为官方白名单内 → 允许读 `.env` 密钥） | 同上（四个接口实测 `code:"0"`） | 关闭/缺 key：`available=false` + `reason`（"未配置 OKX API Key / Secret Key / Passphrase，私有数据不可用。"）；非官方基地址：不读 `.env` 密钥 + reason 说明"已禁止发送 API 密钥"；非 https（非本机）直接拒发凭据；`inst_type` 白名单外 422。**全部 GET、客户端无下单/撤单路径** |
| CoinGlass `/api/derivatives`、dashboard `derivatives` | ❌ 未配置 | `.env` 无 `COINGLASS_API_KEY`（键名 grep 无匹配） | `CoinGlassClient.available=False` → `available=false, reason="未配置 COINGLASS_API_KEY，衍生品数据不可用。"`；若配置了 key 但请求失败：`snapshot()` 捕获异常 → `available=false, reason=<错误文本>`，缓存 60s，无失败冷却/重试风暴保护 |
| （对照）Binance / Bybit REST / ccxt | ❌ 本机超时（线程 1 结论，本线程未复测） | 线程 1 `probe_data.json`；`fallback_synthetic=false` | 已排在 provider 链后半段；见上面延迟说明 |

补充：

- **OKX K 线不进 `MarketDataService`**：`/api/okx/candles` 只供看盘展示；回测、验证、paper 盘全部走 Gate K 线。所以 Gate 挂了 → paper 停摆，OKX 不能顶班（第 4 线程可评估把 OKX 做成 K 线 provider 回退）。
- `GET /api/dashboard` 里 `derivatives/orderbook/gex/footprint` 是 4 个独立卡片（`_MICRO_POOL` 并发），单个卡片失败不影响整页——除 `data.candles()` 抛 `ProviderError`（整页 500）之外。
- `okx.py` 的 `OKX_BASE_URL` 安全逻辑：非官方域名不读 `.env` 密钥（防本地桥接偷 Key）；本项目当前基地址是官方备用域名，密钥只会发往 OKX。

---

## 5. 自迭代（evolution）与实盘硬锁

### 5.1 自迭代

- 状态：`settings.json` 中 `evolution.enabled=false` → 启动时 `start_evolution_scheduler()` 直接 `return`，**没有后台线程、不会自动改配置**。
- `GET /api/evolution`：返回 `{config: EvolutionConfig, runs: 最近 N 条 (storage.list_runs(kind="evolution"))}`；因未运行，本线程无法读运行历史（在 `var/axiom.db` 里，未查）。
- `POST /api/evolution/run`：**不检查 `enabled`**，直接 `runtime.run_evolution({seed, trials})`；`EvolutionLoop.run_once()` 调 `WalkForwardOptimizer.optimize()`（默认 `trials=24`、`limit=1400`、`symbol=BTC/USDT:USDT`、`timeframe=1h`），耗时较长（1h × 1400 根 × 24 trials）。
- 采纳条件（`_adoption_reasons`）：优化器 `status=="done"`、有 best 且 params 非空、`significance_enabled` 时 `significance.result.passed is True`、`oos_gates.passed is True`、`plateau.flat is True`、所有参数在 `ADOPTABLE_KEYS` 内。**全部通过**才 `save_settings({strategy: {...}, 可能还有 trading.risk_per_trade_pct})` 写盘，并由 `AppState.run_evolution` 调 `reload_settings`。不触碰 `execution.*`（实盘开关安全）。
- 风险点：`ADOPTABLE_KEYS` 含 `risk_per_trade_pct`（采纳会改单笔风险比例）；手动 `POST` 在 `enabled=false` 时也可触发写盘；若以后把 `enabled` 改成 true，必须**重启服务**才起调度线程（`reload_settings` 不调用 `start_evolution_scheduler`）。建议第 4 线程：手动 run 也受 `enabled` 约束或至少要求显式确认；把 `start_evolution_scheduler` 挂到 `reload_settings` 或去掉。

### 5.2 实盘硬锁（代码路径 + `.env` 现状）

`LiveBroker.blocking_reason()` 依次检查 5 项，返回**第一条**不满足的：

1. `execution.live_trading_enabled` 为 false → `"设置项 execution.live_trading_enabled 未开启。"` ← **当前 settings.json 就卡在这里**
2. `AXIOM_ENABLE_LIVE` 不是 `1/true/yes` → `"环境变量 AXIOM_ENABLE_LIVE 未开启（需要 1/true/yes）。"`（`.env` 无此键）
3. `execution.mode != "live"` → `"执行模式不是 live，当前为 paper。"`（settings.json `mode=paper`）
4. `AXIOM_API_KEY` 为空 → `"未配置交易所 API 密钥 AXIOM_API_KEY。"`（`.env` 无此键）
5. `AXIOM_API_SECRET` 为空 → 同上（`.env` 无此键）

所以当前四/五道锁同时关闭（1–5 全不满足），`GET /api/live/status` 预期返回：

```json
{
  "enabled": false,
  "reason": "设置项 execution.live_trading_enabled 未开启。",
  "setting_enabled": false,
  "env_enabled": false,
  "mode": "paper",
  "exchange": "gate",
  "testnet": false,
  "credentials_present": false
}
```

（`exchange` 取 `AXIOM_EXCHANGE or settings.execution.exchange or "binanceusdm"` → `gate`；`status()` 只给一条 reason 文本，其余阻塞项靠字段判断。）

- `POST /api/live/order`：FastAPI 先按 `LiveOrderPayload` 校验（`quantity>0` 等，不合法 → 422），进入 handler 后 `runtime.live.blocking_reason()` 非空 → **HTTP 403**，`detail` = 上面第一条原因（当前）。只有 5 项全过才会走到 `LiveBroker.place_order`（且它自己再 `_guard()` 一次；`LiveTradingDisabled` 兜底）。
- `GET /api/health.live_trading_enabled` = `live_trading_allowed()` = `live_trading_enabled and env_flag` → false。
- **OKX 的 Key 与实盘无关**：`LiveBroker` 只读 `AXIOM_API_KEY/AXIOM_API_SECRET`，走 ccxt（`exchange_id=gate`）；`OkxClient` 私有接口全是只读 GET、无下单方法，且带 `x-simulated-trading: 1`（OKX 模拟盘账户）。
- 提醒：`PUT /api/settings` 目前**可以通过 API 把 `execution.live_trading_enabled` 改成 true / 把 `mode` 改成 live**（`SettingsPatch.execution` 是任意 dict，`save_settings` 无额外保护，只做 pydantic 校验）。即便如此仍被 `AXIOM_ENABLE_LIVE`、密钥、`mode` 其余锁挡住，但建议第 4 线程：在 `write_settings` 里拒绝对 `execution.live_trading_enabled` / `execution.mode` 的修改（或要求环境变量二次确认），并在 `var/axiom.db` 的 `log_settings` 审计里明确标记。

---

## 6. 可信模拟盘建议（不改 `settings`，只给建议）

### 6.1 现状与前置问题（用户已拍板，按最终口径准备）

1. **杠杆/保证金口径已由用户拍板：全仓永续 cross，`leverage_min=10`、`leverage_max=100`、`max_leverage=100` 保留，`trailing_stop_atr=3.0` 为默认，且用户已知情"lev100 会放行紧止损高成本单、`ifvg|BTC 15m` 优势不再成立"**（主会话记忆 2027-01-01）。所以不是"等决策卡"，而是**按这个口径重算、重跑闸门**。
2. **线程 2 的闸门数字是在 lev3/逐仓/无 trailing 下算的，不能直接沿用**：
   - `TradingConfig` 现在把 `max_leverage` 夹紧到 `[10,100]`（`3 → 10`），`margin_mode` 默认 `cross`，`leverage_min=10`，`strategy.trailing_stop_atr` 默认 `3.0`（`settings.json` 没写它 → 生效为 3.0）。线程 2 的 20 格表 / 退出候选 / pb 结论都在这三项改动之前，**需要线程 5（合并）/第 4 线程在落定的语义上重跑**。
   - 线程 2 已有的 lev100 表（尚未含 trailing）：20 格里仅 `smc | ETH 1h` 三门槛全过（67 笔、avg_r +0.045、p=0.006、OOS 18 笔 +0.114 / p=0.005，经济意义接近零、多重比较下 20 选 1）；`ifvg | BTC 15m` lev100 下 20 笔、avg_r **−0.757**、−14.34%；15m 其余各族 avg_r −0.26 ~ −0.96。
3. **爆仓价口径不一致（必须先修）**：`RiskManager.evaluate` 按 cross 算出 `decision.liquidation_price`（距离 = `equity×leverage/quantity`，通常很远），但 `PaperDesk`/`BacktestEngine` 从不使用它，而是调 `Position.liquidation_price(maintenance, cross=...)`——`Position.liquidation_price` **接受 `cross` 参数却忽略它**，仍按 `1/leverage` 算（§2 #7）。100x + cross 下多单爆仓价 ≈ 入场价 −0.995%（`entry×(1−0.01+0.005)`），15m 一根普通波动就能打到，而且 desk/engine 都是先判 `liquid_hit` 再判 `stop_hit`。**在它修好之前，lev100 下的回测和 paper 结果都带"提前爆仓"失真。**
4. `execution.funding_rate_bps=0.01`（8h 0.0001%）比真实永续资金费（常见 ±0.01%/8h = 1 bps）小 ~100 倍（§2 #8），paper 的"真实"度会被高估。
5. 服务器上 auto_start 的 paper 盘当前是 `enabled_strategies=[pb,ifvg,smc,ote]` 四族 + `paper.symbol=BTC/USDT:USDT 15m` + lev100：pb 静默（70 门槛）、**ifvg/smc/ote 都会出信号**，不是任何"过闸配置"的实验。在跑进程还加载着修复前的 desk（§3，首 tick 后不再交易）。

### 6.2 建议的 paper 观察路径（不改 `settings.json`）

- **第一步（合并/第 4 线程，不在本线程范围）**：修 §2 #7 爆仓口径；在现行默认语义（cross、10x–100x、`trailing_stop_atr=3.0`）下用 `BacktestEngine` + 线程 2 的随机对照口径（含"成交 ≥ 20"）**重跑一遍闸门**，产出一份"最终口径基线"。重跑前不要对外宣称任何策略"过闸"。
- **第二步（本线程建议的观察工具，等第一步有结论后启用）**：写一个**独立的前向观察脚本/迷你进程**（放 `outputs/paper_observe/`，不接服务器的 desk、不改 settings）：
  - 配置 = 现行最终口径（`Settings()`/`default_settings()` 的 cross/10x–100x/`trailing_stop_atr=3.0` + `settings.json` 的 strategy 值），显式 `enabled_strategies=["ifvg"]`（或重跑后唯一过闸的族/序列）只影响该脚本内存里的 `Settings` 副本，不写盘；
  - 杠杆/保证金/爆仓用合并线程修好后的 `BacktestEngine`/`RiskManager` 同一套类（直接复用 `PaperDesk` 的 `_process` 语义：`ts > last_ts` 的新**已收盘** bar、UTC 日界重置日亏、8h UTC funding）；
  - 数据：Gate 公共 K 线 `candles(symbol, timeframe, limit=720)`，每 15s–1min 轮询，**只处理 `ts > last_processed_ts` 的新 bar**；起始点之后只记前向新 bar，不用历史"补"出来的信号算绩效（热身 720 根只为指标窗口）。
  - 记录落盘到 `outputs/paper_observe/`：每笔 signal/fill/close（entry/exit ts、side、r_multiple、exit_reason、fees/funding、equity 曲线、`halt_kind` 变化）——desk 本身无持久化（§2 #1）。
  - **校准步骤（重要）**：先用同一配置在同一段历史 K 线上把"paper 逐 bar 回放"和 `BacktestEngine` 对齐（逐笔 entry/exit/r_multiple 应一致，容许的差异只有 §1.3 说的 funding 相位与窗口边界）；不一致先查实现，再谈策略。这一步能直接暴露爆仓/止损先后、trailing、funding 的任何口径差。
- **候选观察对象**（以重跑结果为准，以下为线程 2 旧表下的排序）：
  - `smc | ETH 1h`：lev100 + 无 trailing 表里唯一三门槛全过的格子 → 可作"新技术栈/口径的烟雾测试 + 前向跟踪"，但 avg_r +0.045R 意味着 1% 风险 × 67 笔 ≈ 2.8%/250 天，别期待什么；`paper.symbol=ETH/USDT:USDT`、`timeframe=1h`。
  - `ifvg | BTC 15m`：**在用户拍板的 lev100 口径下已知不过闸**（−0.757R/笔）；只适合当"回归对照"——如果 lev100 paper 上前向也亏，与回测一致；若 paper 大赚，先怀疑实现/口径。
  - `ote | BTC 15m`：线程 2 的边界候选（lev3 全样本 p=0.098、OOS 通过），lev100 更差（−0.707）→ 只作参考。
- **若用户仍想在服务器 UI 看 paper 盘**：需要用户明确同意、**重启 API server 以加载本线程的 `desk.py` 修复**（会丢弃进程内 paper 状态；按 §3 推断当前也没有任何持仓/成交），然后才能用 `PUT /api/settings` 把 `paper.*`/`enabled_strategies` 调整成观察配置 + `POST /api/paper/reset` + `stop/start`。这会写 `settings.json`（API server 也在写、其他线程在跑实验），**本线程未做、也不建议在其他线程跑实验期间做**。
- **观察/验收建议**（防自欺，不构成收益承诺）：
  - 至少 20–30 笔**前向**成交之前，不做任何"可以上实盘"的判断；用**重跑后**的基线（笔数/胜率/avg_r/exit_reason 分布/平均持仓）做对照，而不是 lev3 的 37 笔数字。
  - 跟踪 rolling 20 笔 avg_r、sum_r 集中度（旧基线上最好 5 笔占 109%）、最大回撤；若 rolling avg_r 跌破 0 或单笔 R 分布与基线系统性不符（如全是 −1R、从未有 +2R 止盈），先查实现/口径再谈策略。
  - 记录每笔的 `exit_reason`（stop/target/time_stop/liquidation）计数——`liquidation` 在 lev100 下会显著出现，若未修 §2 #7 就会大量出现并说明结果不可用。

### 6.3 风险参数与注意事项

- `max_leverage=100`（用户拍板保留）：① 放开了 `notional ≤ equity×max_leverage` 上限，止损距离 < 0.333% 的高成本单全部放行（线程 2 §2.3：费用/R 0.11–0.16 → 0.38–0.55）；② §2 #7 的爆仓口径在 100x 下把爆仓价放到多单 `entry×(1 − 1/100 + 0.005) = 0.995×entry`，即距入场价仅 −0.5% → 修口径前 paper/回测都会被"提前爆仓"污染；③ cross 下 `margin=0`、`notional = risk_amount / stop_dist`，名义上限 = 权益×100，几乎不构成约束，真正的约束只剩止损距离。
- `max_open_positions=2`：同时最多 2 仓；full 配置下每 bar 只取置信度最高的候选（线程 2 §7.6），单族观察脚本不受影响。
- `daily_loss_limit_pct=3`：修复后只在**当天**停手（UTC 日界重置），回撤 15% 仍然永久熔断；paper 账户 `peak_equity` 在重启/重置时归零，"重启后重新从 10000 起算"会让回撤熔断的连续性丢失（§2 #1）。
- `funding_rate_bps=0.01` 过小（§2 #8）；`fee_bps=4 / slippage_bps=1.5` 与回测一致（单边 5.5 bps）。
- `paper.tick_seconds=15`：每次 tick 会拉 720 根 K 线（Gate 一次 ≤2000 根，约 1 个请求）+ 720 根 SMCEngine 分析（线程 2 实测 4–6 秒）→ 15s 间隔可行但 CPU 有占用；若 Gate 抖动（单次最长 ~40s，§2 #9）tick 会跳拍，但按时间戳不会重复处理旧 bar。
- `default_symbol=ETH/USDT:USDT` 而 `paper.symbol=BTC/USDT:USDT`：paper 盘默认看 BTC 15m，dashboard 默认看 ETH，别被 UI 头部误导。
- `strategy.trailing_stop_atr=3.0`（代码默认、settings 未写）：每根 bar 用入场时 ATR×3 从最优价回撤追踪止损，会显著改变 `ifvg/smc/ote` 的退出分布；线程 2 的所有数字都是在没有 trailing 的引擎上算的——重跑闸门时必须确认 trailing 是开（最终口径）还是关（与旧数据可比），两者结论不可混用。
- `risk.risk_per_trade_pct=1`：单笔风险预算 = 权益 × 1%；止损距离 0.1% 时 notional = 10×权益（风险 1%），止损 0.05% 时 notional = 20×权益，均 ≤ 100×权益 → 杠杆上限只在止损 < 0.01% 时才会拦单。

---

## 7. 本线程改动文件清单

| 文件 | 改动 |
|---|---|
| `src/axiom_perp/execution/desk.py` | `_last_ts`/`_current_day` 状态；`_process` 改按时间戳找新 bar（bisect）、按 UTC 日重置日亏并解除 daily 熔断、funding 改按绝对时间对齐、`_bars_held` 按 `entry_ts` 计算、`_close` 传 `bars_held` 并对账 entry_fee/funding；开仓按含滑点 `fill` 定仓；新增 `apply_settings()`；`set_market` 不再改写持仓 symbol；`snapshot().risk` 增加 `halt_kind`/`day_start_equity` |
| `src/axiom_perp/api/state.py` | `reload_settings()` 一行：`self.desk.settings = self.settings` → `self.desk.apply_settings(self.settings)` |
| `tests/test_paper_desk.py` | 新增 4 个回归测试 + 调整 2 个既有断言（风险块字段集、max_leverage 改为镜像 settings） |
| `docs/data-paper-report.md`（新） | 本报告 |

**未改**：`config/settings.json`、`config/default.json`、`execution/live.py`、`risk/manager.py`、`config.py`、`backtest/engine.py`、`execution/models.py`、`api/routes.py`、前端；未 `git add`/commit。

---

## 8. 测试状态（2027-01-01 04:24 已实际执行：见文末 §11；以下为执行前的静态预期）

**如实说明**：写这一节时本线程的隔离沙箱启动失败（`Workspace unavailable ... HYPERVISOR_VIRT_DISABLED`），当时未跑 pytest；随后按主会话/用户要求改用主机 `.venv` Python 实跑了全量，结果与并发问题记录在文末 **§11**（以 §11 为准）。当时给出的命令：

```powershell
cd C:\Users\Administrator\Desktop\新建文件夹\axiom-perp
.\.venv\Scripts\python.exe -m pytest -q tests\test_paper_desk.py
.\.venv\Scripts\python.exe -m pytest -q
```

**对本线程改动的预期**（静态推演）：

- `tests/test_paper_desk.py` 共 10 个测试，应全部通过（含新增 5 个断言场景：日亏重置、回撤永久、滚动窗口新 bar/成交、UTC 8h funding、风险块字段）。注意 `test_paper_desk_initial_snapshot` 已改成镜像 `desk.settings.trading.max_leverage`，不再受并发线程 3→10 夹紧影响。
- 其余测试的**既有失败来自并发线程（非本线程）**：线程 2 收尾时观察到的 23 项失败中，与本次无关的至少包括：
  - `test_risk.py` 的旧断言（`Settings()` 现在默认 `max_leverage=50`、`leverage_min=10`、`margin_mode=cross`、`margin=0`、逐仓爆仓价 `1/3` → `test_evaluate_approves_and_sizes_within_risk_budget`、`test_evaluate_caps_leverage_to_configured_maximum`、`test_evaluate_sets_liquidation_price_for_long_and_short`、`test_evaluate_rejects_combined_exposure_over_limit` 等必然失败）；
  - `test_config.py:36,139`、`test_api.py:62`、`test_backtest.py:76` 对 `max_leverage == 3.0` 的断言（默认 3.0 被 `_check_leverage` 夹到 10.0）；
  - `test_backtest.py::test_daily_loss_limit_rearms_on_a_new_utc_day`（线程 2 新增，需并发线程的引擎改动定型后重看）。
- 本线程改动**不应**新增任何其他失败；若 `pytest` 报出 `test_paper_desk.py` 之外的失败，请把输出发给主线程判断是否属于并发改动。

---

## 9. 给第 4 线程（工程完善）的要点

1. **高优先级：爆仓/保证金口径统一**（§2 #7、§6.1；建议交线程 5 合并或本线程后由第 4 线程接手）：用户已拍板 cross 10x–100x、`max_leverage=100`、`trailing_stop_atr=3.0`。`Position.liquidation_price(cross=...)` 忽略 `cross`；`PaperDesk`/`BacktestEngine` 用的是 `Position` 的公式而不是 `RiskDecision.liquidation_price`；desk/engine 先判 `liquid_hit` 再判 `stop_hit`。建议：让 `Position.liquidation_price` 真正实现 cross（用账户权益/持仓量/维持保证金率，或把 `decision.liquidation_price` 存到 Position 并优先使用），统一判定顺序，补一组风险口径测试；并在线程 5 落定语义后**用它重跑线程 2 的闸门**（线程 2 的 lev3/逐仓/无 trailing 数字不可直接沿用）。
2. **PaperDesk 持久化**（§2 #1）：每 bar 或每笔成交落 `var/axiom.db`（表：paper_account/paper_trades/paper_equity），启动恢复；至少提供 `GET /api/paper/export`。
3. **`reload_settings` 的完整联动**（§2 #2/#3）：`data.reconfigure`、`paper.auto_start` 启停、`evolution.enabled` 启动调度、`paper.tick_seconds` 动态化；注意 `tests/test_api.py` 的 `app_client` 把 `provider=synthetic` 只设在内存对象上——需要让测试把 synthetic 写进 tmp settings 文件（或 fixture 里 monkeypatch `load_settings` 返回值）后再启用 reconfigure，否则 PUT settings 之后的 dashboard 测试会走真实网络。
4. **数据层**：`ResilientProvider` 给 ccxt/binance/bybit 失败加冷却（§2 #9）；`last_source` 初始值改 `"unknown"`（§2 #10）；考虑把 OKX 公共 K 线做成 `MarketDataService` 的第二 provider（当前 OKX 只能看盘，不能顶替 Gate 做回测/paper）；`okx.py` 文件头 docstring 与 `docs/okx-data-guide.md §5.3.1` 对齐（§2 #11）；`CoinGlassClient` 加失败冷却。
5. **`/api/live/order` 与 `PUT /api/settings`**：`write_settings` 拒绝通过 API 修改 `execution.live_trading_enabled` / `execution.mode`（或要求 `AXIOM_ENABLE_LIVE` 二次确认）；`GET /api/live/status` 的 `reason` 只有一条，可加 `reasons: [...]` 列表把 5 道锁逐条列出（前端目前只读 `reason`，加字段不破坏）；`config.load_settings` 里第 298–299 行 `settings.execution.live_trading_enabled = settings.execution.live_trading_enabled` 是空操作，注释说"env 只能收紧"名不副实，建议删掉或改成真正的逻辑。
6. **evolution**：`POST /api/evolution/run` 受 `enabled` 约束或加显式确认；`ADOPTABLE_KEYS` 里的 `risk_per_trade_pct` 是否该进白名单值得复核；`reload_settings` 后重启调度线程。
7. **`/api/dashboard` 等路由**：`data.candles()` 抛 `ProviderError` 时未捕获 → 500 无中文提示；建议统一转成 503/JSON 错误（`/api/dashboard` 已有"行情数据不可用"的 503 分支，但 `candles()` 在它前面就抛了）。
8. **测试**：把 `tests/test_config.py`/`test_api.py`/`test_backtest.py`/`test_risk.py` 里对旧默认值（`max_leverage=3`、逐仓 `margin=notional/lev`、爆仓价 `1/3`）的断言按新语义更新（线程 5「合并线程」正在做，且它不改 `execution/desk.py` → 与本线程改动不冲突）；本线程新增/调整的 `tests/test_paper_desk.py` 场景可作为回归保留。
9. **前端/类型**：`frontend/src/types.ts` 的 `PaperSnapshot.risk` 缺 `halt_kind`（`"" | "daily" | "drawdown"`）与 `day_start_equity`，可补上并在 Paper/Risk 页区分"日亏熔断（次日自动恢复）"与"回撤熔断（永久）"的文案。
10. **配置写入并发**：`config/settings.json` 被 API server 反复改写（前端保存格式 `70.0`/`4.0`），多线程同时跑实验很容易互相覆盖；建议保存加文件锁/乐观并发（mtime+版本号）与审计，并把"运行中的服务写 settings"与"离线实验用快照"分开（线程 2 的 `outputs/settings_t1snapshot.json` 流程值得沿用）。

---

## 11. pytest 实跑记录（2027-01-01 04:24 UTC，主机 `.venv` Python 直接执行）

- 命令：`.venv\Scripts\python.exe -m pytest -q`（cwd = 项目根 `C:\Users\Administrator\Desktop\新建文件夹\axiom-perp`）；**收集 527 项，rc=1：27 failed，7 errors，493 passed**（无 skip；1 条 anyio `BlockingPortal` DeprecationWarning，与基线相同）。原始输出保存在本线程工作目录 `pytest-data-paper.txt`。
- **工作区含其他线程的并发改动**（合并线程在改 `config.py`/`risk/manager.py`/`backtest/engine.py`/`execution/models.py` 等；`execution/ledger.py` 尚未跟上）。按主会话要求**只记录、不修其他线程负责的文件**。以下失败均不来自本线程对 `execution/desk.py`/`api/state.py` 的改动。

### 11.1 失败主因 1（25 项 = 18 failed + 7 setup errors）：`Ledger.open_position()` 缺 `trailing_atr` 参数

- 报错：`TypeError: Ledger.open_position() got an unexpected keyword argument 'trailing_atr'`。
- 来源：并发改动在 `backtest/engine.py`（`ledger.open_position(..., trailing_atr=...)`）和 `execution/desk.py`（`open_position(..., trailing_atr=...)`，本线程接手前已由并发线程加入的 trailing 逻辑）里传了 `trailing_atr`，但当前 `execution/ledger.py::open_position` 的签名没有该参数。
- 受影响（18 个 failed）：`test_backtest.py` 5 项（`test_backtest_is_causal_for_prefix_equity_curve`、`test_backtest_allow_long_false_only_takes_shorts`、`test_backtest_allow_short_false_only_takes_longs`、`test_backtest_high_leverage_triggers_liquidation`、`test_daily_loss_limit_rearms_on_a_new_utc_day`）；`test_validation.py` 5 项（`test_random_signal_baseline_returns_distribution`、`test_random_signal_baseline_is_deterministic_for_same_seed`、`test_significance_report_structure`、`test_pure_noise_observation_fails_significance`、`test_random_control_pays_the_same_costs_as_the_backtest`）；`test_optimizer.py` 3 项（`test_optimizer_small_run_returns_valid_result`、`test_optimizer_progress_callback_is_invoked`、`test_optimizer_rejects_candidates_that_fail_oos_gates`）；`test_volume_profile.py` 2 项（`test_backtest_engine_runs_vp_only`、`test_vp_significance_report_runs_and_keeps_structure`）；`test_api.py` 2 项（`test_backtest_endpoint_returns_report_and_saves_history`、`test_validate_endpoint_returns_significance_report`）；本线程 `tests/test_paper_desk.py::test_paper_desk_processes_new_bars_with_a_full_rolling_window` 1 项（该测试走 desk 开仓路径）。
- 受影响（7 个 setup ERROR，全部在 `test_backtest.py`，同一 TypeError）：`test_backtest_run_returns_complete_metrics`、`test_backtest_equity_curve_is_monotonic_in_time`、`test_backtest_drawdown_curve_aligns_with_equity_curve`、`test_backtest_trades_have_expected_structure`、`test_backtest_significance_field_exists`、`test_backtest_result_to_dict_keys`、`test_backtest_result_is_json_serialisable`。
- 归属：合并线程（`execution/ledger.py` 尚未补 `trailing_atr` 参数）——不是本线程改动造成；本线程未改 `execution/ledger.py`。

### 11.2 失败主因 2（9 项）：并发新杠杆/保证金语义下的旧断言

| 测试 | 现象 | 归属 |
|---|---|---|
| `test_api.py::test_settings_put_partial_update_merges_when_json_available` | `assert 10.0 == 3.0`（`default.json` 的 3.0 被 `_check_leverage` 夹成 10.0） | 合并线程更新断言 |
| `test_backtest.py::test_build_request_uses_settings_defaults` | `assert 50.0 == 3.0`（`Settings()` 默认 `max_leverage=50`） | 同上 |
| `test_config.py::test_default_settings_core_values` | `assert 10.0 == 3.0` | 同上 |
| `test_config.py::test_save_settings_rejects_out_of_range_leverage` | 0.5 / 500 不再抛 `ValidationError`（改为夹紧到 [10,100]） | 同上 |
| `test_config.py::test_load_settings_merges_user_file_over_defaults` | `assert 10.0 == 3.0` | 同上 |
| `test_risk.py::test_evaluate_approves_and_sizes_within_risk_budget` | `margin 0.0 != 5000/3`（cross 模式不冻结保证金） | 同上 |
| `test_risk.py::test_evaluate_rejects_combined_exposure_over_limit` | `assert True is False`（默认 max_leverage=50 时 34,500 名义不超限） | 同上 |
| `test_risk.py::test_evaluate_caps_leverage_to_configured_maximum` | `assert 50.0 == 3.0` | 同上 |
| `test_risk.py::test_evaluate_sets_liquidation_price_for_long_and_short` | `liq 0.0 == 66.67`（cross 公式 buffer=min(equity×lev/qty, entry)=entry → 爆仓价 0） | 同上 |

### 11.3 本线程相关小结

- `tests/test_paper_desk.py`：**9 passed / 1 failed**。失败项 `test_paper_desk_processes_new_bars_with_a_full_rolling_window` 的唯一原因是上面的 `Ledger.open_position(trailing_atr=...)` TypeError（发生在 desk 走到"开仓"那一步，属于并发上层未完成）；`test_paper_desk_daily_halt_rearms_on_a_new_utc_day`、`test_paper_desk_drawdown_halt_stays_latched_across_days`、`test_paper_desk_charges_funding_on_utc_8h_boundary`、`test_paper_desk_snapshot_contains_risk_block`、`test_paper_desk_initial_snapshot` 以及既有的 tick/reset/start/stop/drain_events 全部通过。
- 本线程在 `api/state.py` 的 `reload_settings` → `desk.apply_settings` 改动未引起额外失败（`test_settings_put_partial_update_merges_when_json_available` 的失败是 `10.0 == 3.0` 断言，与本线程无关）。
- 结论：本线程改动在可验证范围内已通过（9/10；剩 1 项被并发上层的 `execution/ledger.py` 缺 `trailing_atr` 参数挡住）。等合并线程给 `Ledger.open_position` 补上 `trailing_atr`、并按 cross/10–100x 新语义更新旧断言后，预计 `test_paper_desk.py` 10/10，全量较基线 517 项（+线程 2 的 5 项 +本线程 4 项 = 527 收集）在合并线程收尾后应全绿。**复跑命令**：`.venv\Scripts\python.exe -m pytest -q`。
- 说明：§1.7 的两处收尾改动（按 `fill` 定仓、`_close` 对账 entry_fee/funding）目前因同一 TypeError 尚未被测试覆盖到开仓/平仓路径，仅代码走查。

### 11.4 后续复跑（并发线程合并/实盘就绪收尾期间）

- **06:44 UTC 复跑**：`.venv\Scripts\python.exe -m pytest -q` 返回 **rc=0（577 项全过）** —— 合并线程给 `Ledger.open_position` 补上 `trailing_atr` 并更新了旧断言之后；此时 11.1/11.2 的问题已消失。本线程 `tests/test_paper_desk.py` 10/10 通过。
- **07:24–07:35 UTC 全量核对**（600 项，23 个测试文件；因单次调用超 180s 改为逐文件运行 `pytest -q <file>` 再汇总，原始输出 `pytest-final.txt`）：**594 过 / 6 失败**，6 个失败全部在 `tests/test_live_readiness.py`（另一线程新增的文件：mock 交易所按 OKX 0.01 BTC/张 的合约面值给规格，而用例仍按"张=币"传入 0.5/0.1 这类数量，被最小名义价值/风控挡下；`cancel_all_orders` 的返回结构已由 list 改为 dict）。其余 22 个文件 rc=0（含 `tests/test_paper_desk.py` 10/10、`test_risk`/`test_config`/`test_backtest`/`test_api`/`test_validation`/`test_optimizer`/`test_volume_profile`/`test_new_strategies` 等）。
- 07:35 之后 `execution/live.py`、`tests/test_live_readiness.py`、`data/okx.py`、`api/routes.py`、`storage/db.py`、`docs/leverage-merge-report.md`、`tests/test_community_smc.py`、`config/settings.json` 等仍被其他会话持续修改（最近写入 07:55），**尚未提交/推送**；待并发写入停止后以最终状态重跑 `pytest -q` 再 commit + push（用户已要求"全部做完后推送到 GitHub"）。
