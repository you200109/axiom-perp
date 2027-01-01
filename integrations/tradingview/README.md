# TradingView → AXIOM PERP Webhook 配置说明

本目录提供 Pine Script v6 指标 `axiom_smc.pine`，把 SMC / PB / IFVG / OTE 四类信号以 JSON 告警推送到后端 `POST /api/tv/webhook`。

## 1. 后端准备

1. 启动服务（默认 `http://127.0.0.1:8000`，由 `AXIOM_HOST` / `AXIOM_PORT` 或 `axiom serve --host --port` 决定）：
   ```powershell
   .venv\Scripts\python.exe -m axiom_perp.cli serve --host 0.0.0.0 --port 8000
   ```
2. 在 `.env` 或进程环境中设置共享密钥（必填，否则所有告警返回 401）：
   ```powershell
   $env:AXIOM_TV_WEBHOOK_SECRET = "your-long-random-secret"
   ```
   密钥需与 Pine 脚本输入项「Webhook 密钥」完全一致。TradingView **不支持自定义 Header 与签名**，因此必须靠 JSON 中的 `secret` 字段鉴权，请勿使用弱密钥。
3. 如后端位于公网，建议用 `AXIOM_TV_ALLOWED_IPS` 限制来源 IP（逗号分隔；支持 `x-forwarded-for` 首项）。留空则不校验 IP。

## 2. 后端约束（来自 `api/routes.py`、`api/state.py`）

| 约束 | 值 / 行为 |
| --- | --- |
| 请求方式 | `POST /api/tv/webhook`，正文即告警 JSON（Content-Type 可为 `application/json` 或纯文本） |
| 超时 | 3 秒内必须返回；后端只解析、去重、记录，不同步下单 |
| 鉴权 | `AXIOM_TV_WEBHOOK_SECRET` 非空时校验 `payload.secret` 精确相等，失败 401 |
| IP 白名单 | `AXIOM_TV_ALLOWED_IPS` 非空时校验来源 IP，失败 403 |
| 限流 | 15 条 / 3 分钟，超出返回 429；TradingView 对 5xx 会重试 3 次（间隔 5 秒） |
| 幂等去重 | `event_key = symbol|timeframe|side|price|strategy`，10 分钟内重复键返回 `accepted=false` |
| 策略门控 | `confidence >= min_confidence`（默认 68）、`rr >= min_rr`（默认 1.8），`strategy ∈ enabled_strategies`（`pb`/`ifvg`/`smc`/`ote`） |

## 3. JSON 契约（`WebhookPayload`）

告警示例（脚本实际发送内容）：

```json
{
  "secret": "your-long-random-secret",
  "symbol": "BTCUSDT",
  "timeframe": "15m",
  "side": "buy",
  "price": 64218.5,
  "strategy": "smc",
  "confidence": 88.0,
  "message": "SMC 反转做多：扫流动性 + CHoCH"
}
```

| 字段 | 契约要求 | 脚本实现 |
| --- | --- | --- |
| `secret` | 与 `AXIOM_TV_WEBHOOK_SECRET` 一致 | 输入项「Webhook 密钥」 |
| `symbol` | ticker，如 `BTCUSDT` | 自动取 `syminfo.ticker`，去掉 `/` 与 `:`，也可手动覆盖 |
| `timeframe` | 与后端字符串一致，如 `15m`、`1h`、`4h`、`1d` | 由 `timeframe.in_seconds()` 映射图表周期 |
| `side` | `buy` 或 `sell` | 后端内部 `long`/`short` 映射为 `buy`/`sell` |
| `price` | 入场价（收盘价） | 按 `syminfo.mintick` 量化为稳定小数，保证 `event_key()` 不抖动 |
| `strategy` | `pb` / `ifvg` / `smc` / `ote` | 与 `strategy.enabled_strategies` 一致 |
| `confidence` | 0–100 | 对齐 `CONFIDENCE_WEIGHTS` + `STRATEGY_BASE_CONFIDENCE`，上限 99 |
| `message` | 简短说明 | 中文策略说明（JSON 转义） |

`from_text()` 还支持别名 `ticker`/`interval`/`action`/`close`/`text`，但本脚本始终发送规范字段名。

## 4. TradingView 操作步骤

1. 打开 TradingView Pine 编辑器 → 新建指标 → 粘贴 `axiom_smc.pine` → 保存到个人脚本。
2. 将脚本添加到图表；选择 **与后端 `trading.timeframe` 一致的图表周期**（默认 `15m`），交易对选 `BINANCE:BTCUSDT` 或对应永续合约。
3. 在指标设置中填写「Webhook 密钥」；其余参数默认对齐 `config/default.json`：
   - 最小置信度 `68.0`、最小/目标 RR `1.8` / `2.5`
   - 摆动长度 `3`、OB 回溯 `12`、扫流动性回看 `6`、止损缓冲 `0.18 * ATR`
   - OTE `0.618–0.79`、OTE 最大存续 `72` 根、同策略同方向冷却 `6` 根
   - FVG 过滤：最小缺口 ATR、最小量比、成交量确认阈值 `1.15`；可选启用高周期趋势过滤（`request.security(..., lookahead_off)`）
4. 点击「警报」→ 条件选择刚保存的 **AXIOM PERP · SMC / PB / IFVG / OTE 告警** → 触发频率选 **「每根 K 线收盘时仅一次」**（对应 `alert.freq_once_per_bar_close`）。
5. 「通知」勾选 **Webhook**，URL 填 `http://<host>:<port>/api/tv/webhook`；消息正文由脚本 `alert()` 自动提供，无需填写 `{{strategy.order.alert_message}}` 等策略占位符。
6. 保存告警并观察后端 `GET /api/dashboard` 或审计日志中的 `tv_webhook` 事件，确认 `accepted=true`。

> 说明：本脚本使用 `alert()` 而非 `alertcondition()`，因为 TradingView 的自定义 Webhook 不支持自定义 Header/签名，且 `alertcondition()` 无法携带 `alert_message` 动态 JSON。

## 5. 防告警风暴与无未来函数保证

- 所有结构、FVG/IFVG、OB、流动性与 OTE 状态只在 `barstate.isconfirmed` 更新；摆动点使用 `ta.pivothigh/low(N, N)` 在 N 根后确认；高周期引用显式 `lookahead = barmerge.lookahead_off` 且取 `[1]` 已收盘值。
- 每根 K 线最多发出 1 条最高置信度信号（同分比 RR），并按 `strategy:side` 冷却 6 根、IFVG 额外按缺口冷却；`price` 按 `syminfo.mintick` 稳定量化，配合后端 `event_key()` 去重与 15 条/3 分钟限流。
- 图表绘制 FVG/IFVG、OB、流动性池、OTE 区间、BOS/CHoCH、扫流动性标记以及信号标签与止损虚线。

## 6. PRO 版本（`axiom_smc_pro.pine`）

增强版 SMC 告警脚本，在基线版本基础上新增：

- **社区融合参数（输入组 4）**：
  - `obUseBody`：OB 用实体边界（vs 全影线）
  - `obMitMode`：OB 缓解模式（`wick` 触及 / `ce` 50% 中线）
  - `useBreaker`：OB 翻转为 Breaker 块
  - `fvgStrict`：FVG 需中间 K 线收盘超越缺口远端
  - `sweepRequireOpen`：扫荡需 open 穿透流动性池
  - `sweepPenetration`：扫荡穿透深度阈值（ATR 倍数）
  - `ifvgBodyRatio`：IFVG 翻转需实体比例阈值
  - `pbCreditTrend`：PB 信号认可趋势方向
- **FVG ATR/成交量过滤**（输入组 3）：`minFvgAtr`、`minFvgVol`
- **可选 HTF EMA 过滤**：`useHtfFilter` + `htfBiasTf`（15m/1h/4h/1d）
- **修复 Pine v6 空数组 for 循环 bug**：所有循环使用 `(array.size(X) == 0 ? na : array.size(X) - 1)` 安全边界

用法与基线版本相同，告警 JSON 格式一致。

---

## 7. 常见问题

- **401 Webhook 密钥校验失败**：脚本「Webhook 密钥」与后端 `AXIOM_TV_WEBHOOK_SECRET` 不一致，或后端未设置该环境变量。
- **403 来源 IP 不在白名单内**：`AXIOM_TV_ALLOWED_IPS` 未包含 TradingView 告警出口 IP（或其反向代理 IP）。
- **429 限流**：3 分钟内超过 15 条，调大冷却/最小置信度，或降低同时订阅的告警数量。
- **告警未触发**：检查图表周期是否与 `trading.timeframe` 一致、密钥/策略开关、最小置信度 68 与 RR 1.8 门控；`alert()` 只在 K 线收盘确认后评估，不会在盘中重绘触发。
