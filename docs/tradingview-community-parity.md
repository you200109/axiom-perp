# AXIOM SMC PRO 信号对齐对比（自动生成）

生成时间 2027-01-01 10:14:08 · 数据源 gate · 每序列 1500 根 K 线 · 持仓上限 96 根 · 由 `scripts/community_signal_parity.py` 生成。

口径：`SMCEngine`（engine.py 默认参数）对 `CommunitySMCEngine`（axiom_smc_pro.pine 的 Python 孪生体）。同 K 同向 = 两者在同一根 K 线上给出同一方向；同 K 同策略同向 = 连策略标签也一致；Jac = (bar, side) 集合的 Jaccard。胜负按「下一根开盘成交、先止损后目标、超时记 0」粗略统计，仅作信号质量参考，不是带成本的正式回测。

| variant | series | bars | engine | community | 同K同向 | 同K同策略同向 | Jaccard | engine 胜率 | community 胜率 | community 分策略 smc/ifvg/ote/pb |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| pro_default | btc_15m | 1500 | 176 | 122 | 102 | 92 | 0.520 | 0.261 | 0.234 | 19/47/41/15 |
| engine_parity | btc_15m | 1500 | 176 | 128 | 110 | 101 | 0.567 | 0.261 | 0.252 | 19/44/41/24 |
| community_strict | btc_15m | 1500 | 176 | 115 | 96 | 87 | 0.492 | 0.261 | 0.257 | 27/39/41/8 |
| pro_default | btc_1h | 1500 | 167 | 124 | 106 | 98 | 0.573 | 0.369 | 0.419 | 18/56/35/15 |
| engine_parity | btc_1h | 1500 | 167 | 140 | 122 | 112 | 0.659 | 0.369 | 0.423 | 18/56/35/31 |
| community_strict | btc_1h | 1500 | 167 | 124 | 102 | 93 | 0.540 | 0.369 | 0.405 | 28/51/35/10 |
| pro_default | eth_15m | 1500 | 170 | 117 | 92 | 90 | 0.472 | 0.331 | 0.333 | 15/57/39/6 |
| engine_parity | eth_15m | 1500 | 170 | 127 | 100 | 95 | 0.508 | 0.331 | 0.344 | 15/55/39/18 |
| community_strict | eth_15m | 1500 | 170 | 123 | 93 | 89 | 0.465 | 0.331 | 0.356 | 29/51/40/3 |
| pro_default | eth_1h | 1500 | 177 | 137 | 108 | 98 | 0.524 | 0.270 | 0.275 | 15/62/43/17 |
| engine_parity | eth_1h | 1500 | 177 | 145 | 117 | 110 | 0.571 | 0.270 | 0.284 | 15/61/43/26 |
| community_strict | eth_1h | 1500 | 177 | 139 | 108 | 100 | 0.519 | 0.270 | 0.316 | 24/59/43/13 |

## 事件统计（community 引擎）

| variant | series | BOS | CHoCH | 扫损 | FVG | IFVG | OB | Breaker |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| pro_default | btc_15m | 51 | 49 | 227 | 282 | 216 | 100 | 82 |
| engine_parity | btc_15m | 51 | 49 | 227 | 282 | 216 | 100 | 0 |
| community_strict | btc_15m | 51 | 49 | 188 | 282 | 209 | 100 | 82 |
| pro_default | btc_1h | 56 | 47 | 205 | 299 | 224 | 103 | 73 |
| engine_parity | btc_1h | 56 | 47 | 205 | 299 | 224 | 103 | 0 |
| community_strict | btc_1h | 56 | 47 | 178 | 299 | 216 | 103 | 73 |
| pro_default | eth_15m | 55 | 42 | 223 | 290 | 213 | 97 | 75 |
| engine_parity | eth_15m | 55 | 42 | 223 | 290 | 213 | 97 | 0 |
| community_strict | eth_15m | 55 | 42 | 185 | 290 | 201 | 97 | 75 |
| pro_default | eth_1h | 56 | 47 | 215 | 288 | 223 | 103 | 79 |
| engine_parity | eth_1h | 56 | 47 | 215 | 288 | 223 | 103 | 0 |
| community_strict | eth_1h | 56 | 47 | 178 | 288 | 214 | 103 | 79 |
