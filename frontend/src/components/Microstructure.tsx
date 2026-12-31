import { ArrowDownRight, ArrowUpRight, ShieldAlert } from 'lucide-react';
import {
  bookEventKindLabel,
  bookSideLabel,
  footprintBucketLabel,
  footprintModeLabel,
  formatCompact,
  formatPrice,
  formatQuantity,
  formatSigned,
  formatSignedPct,
  formatSignedQuantity,
  formatTime,
  gexMethodLabel,
  gexRegimeLabel,
  gexSignLabel,
  orderBookBiasLabel,
  pnlTone,
} from '../format';
import type { LabelTone } from '../format';
import type {
  FootprintBar,
  FootprintLevel,
  FootprintSnapshot,
  GexSnapshot,
  OrderBookEvent,
  OrderBookSnapshot,
} from '../types';
import { Badge, Card, EmptyState, PanelHeader } from './Ui';

const MAX_ORDER_BOOK_WALLS = 4;
const MAX_ORDER_BOOK_EVENTS = 4;
const MAX_GEX_STRIKES = 6;
const MAX_FOOTPRINT_LEVELS = 6;
const MAX_FOOTPRINT_TRADE_BARS = 4;
const MAX_FOOTPRINT_APPROX_BARS = 12;

function signedPct(ratio: number | null | undefined, digits = 1): string {
  if (ratio == null || !Number.isFinite(ratio)) return '—';
  return `${formatSigned(ratio * 100, digits)}%`;
}

function signedUsd(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—';
  const sign = value > 0 ? '+' : value < 0 ? '-' : '';
  return `${sign}$${formatCompact(Math.abs(value))}`;
}

function imbalanceLabel(flag: FootprintLevel['imbalance']): string {
  if (flag === 'buy') return '买失衡';
  if (flag === 'sell') return '卖失衡';
  return '';
}

function imbalanceTone(flag: FootprintLevel['imbalance']): LabelTone {
  if (flag === 'buy') return 'positive';
  if (flag === 'sell') return 'negative';
  return 'neutral';
}

function topFootprintLevels(bar: FootprintBar, limit: number): FootprintLevel[] {
  return [...bar.levels]
    .sort((a, b) => b.total - a.total)
    .slice(0, limit)
    .sort((a, b) => b.price - a.price);
}

function bookEventTone(event: OrderBookEvent): LabelTone {
  return event.kind === 'add' ? 'info' : 'warning';
}

export function OrderBookCard({ data }: { data?: OrderBookSnapshot }) {
  if (!data) return null;
  const bias = orderBookBiasLabel(data.bias ?? '');
  const bands = data.bands ?? [];
  const walls = data.walls ?? [];
  const events = [...(data.recent_events ?? [])].reverse().slice(0, MAX_ORDER_BOOK_EVENTS);
  const monitor = data.monitor ?? {};
  const band = data.primary_band_bps ?? 10;
  const bidPercent = Math.max(0, Math.min(1, data.bid_share ?? 0.5)) * 100;
  const spreadBps = data.spread_bps ?? 0;
  const snapshots = monitor.snapshots ?? 0;
  const adds = monitor.adds ?? 0;
  const cancels = monitor.cancels ?? 0;
  const threshold = monitor.threshold_notional ?? 0;
  const wallMultiplier = data.wall_config?.multiplier ?? 4;
  const wallMinNotional = data.wall_config?.min_notional ?? 0;
  const levelCounts = data.levels ?? { bid: 0, ask: 0 };

  return (
    <Card className="micro-card orderbook-card">
      <PanelHeader
        eyebrow="订单簿深度"
        title="盘口失衡与挂单墙"
        subtitle={`${data.contract ?? data.symbol} · Gate 永续合约盘口（300 档）`}
        actions={
          <Badge tone={data.available ? 'accent' : 'neutral'}>
            {data.available ? 'Gate 订单簿' : '不可用'}
          </Badge>
        }
      />
      {!data.available ? (
        <EmptyState
          title="订单簿数据不可用"
          description={data.reason ?? 'Gate 订单簿接口暂不可用，稍后会自动重试。'}
        />
      ) : (
        <>
          <div className="ob-bias">
            <div className="ob-bias-head">
              <span>
                买盘 <b className="tone-positive">{bidPercent.toFixed(1)}%</b>
              </span>
              <Badge tone={bias.tone}>{bias.label}</Badge>
              <span>
                卖盘 <b className="tone-negative">{(100 - bidPercent).toFixed(1)}%</b>
              </span>
            </div>
            <div
              className="ob-depth-bar"
              role="img"
              aria-label={`±${band} bps 买盘占比 ${bidPercent.toFixed(1)}%`}
            >
              <span className="ob-depth-bid" style={{ width: `${bidPercent}%` }} />
              <span className="ob-depth-ask" style={{ width: `${100 - bidPercent}%` }} />
            </div>
            <div className="ob-bias-foot">
              <span>
                ±{band} bps 失衡{' '}
                <b className={`tone-${pnlTone(data.imbalance)}`}>{signedPct(data.imbalance)}</b>
              </span>
              <span>
                价差 <b>{spreadBps.toFixed(2)} bps</b>
              </span>
              <span>
                最优买 / 卖{' '}
                <b>
                  {formatPrice(data.best_bid)} / {formatPrice(data.best_ask)}
                </b>
              </span>
            </div>
          </div>

          <div className="derivatives-grid">
            <div>
              <span>中间价</span>
              <strong>{formatPrice(data.mid)}</strong>
            </div>
            <div>
              <span>买卖价差</span>
              <strong>{spreadBps.toFixed(2)} bps</strong>
            </div>
            <div>
              <span>±{band} bps 买盘名义</span>
              <strong className="tone-positive">${formatCompact(data.bid_notional)}</strong>
            </div>
            <div>
              <span>±{band} bps 卖盘名义</span>
              <strong className="tone-negative">${formatCompact(data.ask_notional)}</strong>
            </div>
            <div>
              <span>全深度失衡</span>
              <strong className={`tone-${pnlTone(data.total_imbalance)}`}>
                {signedPct(data.total_imbalance)}
              </strong>
            </div>
            <div>
              <span>监控挂入 / 撤单</span>
              <strong>
                {adds} / {cancels}
              </strong>
            </div>
          </div>

          {bands.length > 0 && (
            <div className="ob-bands" aria-label="分带宽深度">
              <div className="ob-band-row ob-band-head">
                <span>带宽</span>
                <span>买盘名义</span>
                <span>卖盘名义</span>
                <span>失衡</span>
              </div>
              {bands.map((item) => (
                <div
                  className={`ob-band-row${item.band_bps === band ? ' is-primary' : ''}`}
                  key={`band-${item.band_bps}`}
                >
                  <span>±{item.band_bps} bps</span>
                  <span className="tone-positive">${formatCompact(item.bid_notional)}</span>
                  <span className="tone-negative">${formatCompact(item.ask_notional)}</span>
                  <span className={`tone-${pnlTone(item.imbalance)}`}>{signedPct(item.imbalance)}</span>
                </div>
              ))}
            </div>
          )}

          <div className="micro-block">
            <div className="micro-block-title">
              流动性墙
              <em>
                ≥ {wallMultiplier.toFixed(1)}× 档位均值且 ≥ ${formatCompact(wallMinNotional)}
              </em>
            </div>
            {walls.length === 0 ? (
              <p className="micro-empty">
                当前 {levelCounts.bid} / {levelCounts.ask} 档内没有达到阈值的挂单墙。
              </p>
            ) : (
              <div className="micro-rows">
                {walls.slice(0, MAX_ORDER_BOOK_WALLS).map((wall, index) => (
                  <div className="micro-row" key={`wall-${wall.side}-${wall.price}-${index}`}>
                    <Badge tone={wall.side === 'bid' ? 'positive' : 'negative'}>
                      {wall.side === 'bid' ? '买墙' : '卖墙'}
                    </Badge>
                    <strong>{formatPrice(wall.price)}</strong>
                    <span>
                      {wall.multiple.toFixed(0)}× · {wall.distance_bps.toFixed(0)} bps
                    </span>
                    <b>${formatCompact(wall.notional)}</b>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="micro-block">
            <div className="micro-block-title">
              大单挂入 / 撤单
              <em>
                阈值 ${formatCompact(threshold)} · 已监控 {snapshots} 次快照
              </em>
            </div>
            {events.length === 0 ? (
              <p className="micro-empty">
                {snapshots <= 1
                  ? '首次快照已记录，后续刷新会与上一档位比较并捕捉大单挂入 / 撤单。'
                  : '累计监控尚未捕捉到超过阈值的挂单变化。'}
              </p>
            ) : (
              <div className="micro-rows">
                {events.map((event, index) => (
                  <div
                    className="micro-row"
                    key={`event-${event.ts_ms}-${event.side}-${event.price}-${index}`}
                  >
                    <Badge tone={bookEventTone(event)}>{bookEventKindLabel(event.kind)}</Badge>
                    <strong>{formatPrice(event.price)}</strong>
                    <span>
                      {bookSideLabel(event.side)} · {event.distance_bps.toFixed(0)} bps
                    </span>
                    <b className={`tone-${pnlTone(event.delta_notional)}`}>
                      {signedUsd(event.delta_notional)}
                    </b>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="micro-foot">
            <span>{formatTime(data.updated_at, false)} 盘口快照</span>
            <span>
              监控 {snapshots} 次 · 挂入 {adds} · 撤单 {cancels}
            </span>
          </div>
          <p className="micro-disclaimer">
            <ShieldAlert size={12} />
            <span>
              订单簿为瞬时挂单快照：失衡与挂单墙反映挂单意图而非成交，大单事件由相邻快照差分得到，未经验证为可交易信号。
            </span>
          </p>
        </>
      )}
    </Card>
  );
}

export function GexCard({ data }: { data?: GexSnapshot }) {
  if (!data) return null;
  const flip = data.flip;
  const regime = gexRegimeLabel(flip?.regime ?? 'unknown');
  const spot = data.spot ?? 0;
  const primary = flip?.primary ?? null;
  const near = data.near_term;
  const stats = data.stats;
  const top = (data.top_strikes ?? []).slice(0, MAX_GEX_STRIKES);
  const maxTop = Math.max(1, ...top.map((row) => Math.abs(row.net_gex)));
  const nearDays = near?.days ?? data.near_days ?? 30;
  const distancePct = primary != null && primary > 0 && spot > 0 ? ((spot - primary) / primary) * 100 : null;
  const skipped = stats?.skipped;
  const skippedCount = skipped
    ? skipped.zero_oi + skipped.invalid + skipped.expired + skipped.missing_multiplier
    : 0;
  const asOf = data.as_of != null ? formatTime(data.as_of * 1000, false) : '—';
  const signText = gexSignLabel(data.gamma_sign ?? 'unknown');

  return (
    <Card className="micro-card gex-card">
      <PanelHeader
        eyebrow="期权 Gamma"
        title="GEX 卡 · 做市商 Gamma 暴露"
        subtitle={`${data.underlying ?? data.symbol ?? '标的'} 期权链 · 仅作风控上下文，非方向信号`}
        actions={
          <Badge tone={data.available ? 'accent' : 'neutral'}>
            {data.available ? 'Gate 期权链' : '不可用'}
          </Badge>
        }
      />
      {!data.available ? (
        <EmptyState
          title="GEX 数据不可用"
          description={data.reason ?? 'Gate 期权链暂不可用，稍后会自动重试。'}
        />
      ) : (
        <>
          <div className="gex-regime">
            <div className="gex-regime-head">
              <Badge tone={regime.tone}>{regime.label}</Badge>
              <span>
                现价 <b>{formatPrice(spot)}</b>
              </span>
              <span>
                翻转位 <b>{primary != null ? formatPrice(primary) : '未找到'}</b>
              </span>
            </div>
            <p className="gex-regime-note">
              {distancePct != null
                ? `现价较主翻转位 ${formatSignedPct(distancePct)}，处于${regime.label}；全期限${signText}。`
                : `±25% 重定价网格内未找到 Gamma 翻转位；全期限${signText}。`}
            </p>
          </div>

          <div className="derivatives-grid">
            <div>
              <span>净 GEX · 全期限</span>
              <strong className={`tone-${pnlTone(data.net_gex)}`}>
                {signedUsd(data.net_gex)} /1%
              </strong>
            </div>
            <div>
              <span>净 GEX · 近月（≤{nearDays.toFixed(0)} 天）</span>
              <strong className={`tone-${pnlTone(data.net_gex_near)}`}>
                {signedUsd(data.net_gex_near)} /1%
              </strong>
            </div>
            <div>
              <span>Call GEX</span>
              <strong className="tone-positive">{signedUsd(data.call_gex)}</strong>
            </div>
            <div>
              <span>Put GEX</span>
              <strong className="tone-negative">{signedUsd(data.put_gex)}</strong>
            </div>
            <div>
              <span>Gamma Pin 候选</span>
              <strong>{data.gamma_pin != null ? formatPrice(data.gamma_pin) : '—'}</strong>
            </div>
            <div>
              <span>纳入合约 / 行权价</span>
              <strong>
                {stats?.contracts_used ?? 0} / {stats?.strikes ?? 0}
              </strong>
            </div>
          </div>

          {top.length > 0 && (
            <div className="micro-block">
              <div className="micro-block-title">
                行权价 GEX 排行
                <em>按 |净 GEX| 取前 {top.length} 个行权价（美元 / 1%）</em>
              </div>
              <div className="gex-strikes">
                {top.map((row) => (
                  <div className="gex-strike-row" key={`strike-${row.strike}`}>
                    <span>{formatPrice(row.strike, 0)}</span>
                    <div className="gex-track" aria-hidden="true">
                      <span
                        className={`gex-bar ${row.net_gex >= 0 ? 'is-positive' : 'is-negative'}`}
                        style={{ width: `${Math.max(3, (Math.abs(row.net_gex) / maxTop) * 100)}%` }}
                      />
                    </div>
                    <b className={`tone-${pnlTone(row.net_gex)}`}>{signedUsd(row.net_gex)}</b>
                  </div>
                ))}
              </div>
            </div>
          )}

          <div className="insight-context gex-context">
            <div>
              <span>主翻转位（{gexMethodLabel(flip?.method ?? 'none')}）</span>
              <strong>{primary != null ? formatPrice(primary) : '未找到'}</strong>
            </div>
            <div>
              <span>全链 · 重定价 / 阶梯</span>
              <strong>
                {formatPrice(flip?.repriced)} / {formatPrice(flip?.ladder)}
              </strong>
            </div>
            <div>
              <span>近月 · 重定价 / 阶梯</span>
              <strong>
                {formatPrice(flip?.near_repriced)} / {formatPrice(flip?.near_ladder)}
              </strong>
            </div>
            <div>
              <span>近月合约 / 到期日</span>
              <strong>
                {near?.contracts ?? 0} / {near?.expiries ?? 0}
                {near?.fallback ? ' · 回退最近两个到期日' : ''}
              </strong>
            </div>
          </div>

          <div className="micro-foot">
            <span>{asOf} 期权链快照 · 现价 {formatPrice(spot)}</span>
            <span>
              持仓 {formatCompact(stats?.oi_contracts)} 张
              {skippedCount > 0 ? ` · 跳过 ${skippedCount} 条` : ''}
            </span>
          </div>
          {(data.disclaimer || data.dealer_assumption) && (
            <p className="micro-caveat">
              <ShieldAlert size={12} />
              <span>
                {data.disclaimer ?? ''}
                {data.dealer_assumption ? ` ${data.dealer_assumption}` : ''}
              </span>
            </p>
          )}
        </>
      )}
    </Card>
  );
}

export function FootprintCard({ data }: { data?: FootprintSnapshot }) {
  if (!data) return null;
  const available = data.available;
  const bars = data.bars ?? [];
  const isTrades = data.mode === 'trades';
  const modeLabel = footprintModeLabel(data.mode);
  const partial = Boolean(data.partial);
  const coverage = data.coverage_pct;
  const bucket = footprintBucketLabel(data.bucket_ms);
  const shownBars = (
    isTrades ? bars.slice(-MAX_FOOTPRINT_TRADE_BARS) : bars.slice(-MAX_FOOTPRINT_APPROX_BARS)
  )
    .slice()
    .reverse();
  const barStepMs = bars.length > 1 ? bars[bars.length - 1].start - bars[bars.length - 2].start : null;
  const maxAbsDelta = Math.max(1e-12, ...shownBars.map((bar) => Math.abs(bar.delta)));
  const totalDelta = data.delta ?? 0;
  const buyVolume = isTrades
    ? data.buy_volume ?? 0
    : bars.reduce((sum, bar) => sum + bar.buy_volume, 0);
  const sellVolume = isTrades
    ? data.sell_volume ?? 0
    : bars.reduce((sum, bar) => sum + bar.sell_volume, 0);
  const ratio = data.imbalance_ratio ?? 3;
  const subtitle = !available
    ? '逐笔成交与 OHLCV 近似回退均不可用'
    : isTrades
      ? `逐笔成交聚合 · ${bucket}桶 · 失衡阈值 ${ratio}×`
      : `OHLCV 近似 · 每根 ${footprintBucketLabel(barStepMs)} K 线 · 无价位分布`;

  return (
    <Card className="micro-card footprint-card">
      <PanelHeader
        eyebrow="足迹图"
        title="主动买卖足迹"
        subtitle={subtitle}
        actions={
          <>
            <Badge tone={isTrades ? 'accent' : 'warning'}>{modeLabel}</Badge>
            {partial && (
              <Badge tone="warning">
                部分覆盖{coverage != null ? ` ${coverage.toFixed(1)}%` : ''}
              </Badge>
            )}
          </>
        }
      />
      {!available ? (
        <EmptyState
          title="足迹数据不可用"
          description={data.reason ?? '逐笔成交与 OHLCV 回退均不可用。'}
        />
      ) : (
        <>
          {data.reason && (
            <p className="micro-caveat">
              <ShieldAlert size={12} />
              <span>{data.reason}</span>
            </p>
          )}

          <div className="derivatives-grid">
            <div>
              <span>{isTrades ? '窗口主动买卖 Delta' : '近似累计 Delta'}</span>
              <strong className={`tone-${pnlTone(totalDelta)}`}>
                {formatSignedQuantity(totalDelta)}
              </strong>
            </div>
            <div>
              <span>{isTrades ? '买 / 卖主动量' : '正向 / 负向 Delta 合计'}</span>
              <strong>
                <span className="tone-positive">{formatQuantity(buyVolume)}</span>
                {' / '}
                <span className="tone-negative">{formatQuantity(sellVolume)}</span>
              </strong>
            </div>
            <div>
              <span>{isTrades ? '逐笔成交笔数' : '聚合 K 线数'}</span>
              <strong>{isTrades ? `${data.trades_used ?? 0} 笔` : `${bars.length} 根`}</strong>
            </div>
            <div>
              {isTrades ? (
                <>
                  <span>窗口覆盖</span>
                  <strong className={partial ? 'tone-warning' : undefined}>
                    {coverage != null ? `${coverage.toFixed(1)}%` : '—'}
                    {partial ? ' · 截断' : ''}
                  </strong>
                </>
              ) : (
                <>
                  <span>K 线周期</span>
                  <strong>{footprintBucketLabel(barStepMs)}</strong>
                </>
              )}
            </div>
          </div>

          <div className="micro-block">
            <div className="micro-block-title">
              {isTrades ? '成交足迹桶' : '近似 Delta K 线'}
              <em>
                {isTrades
                  ? `显示最近 ${shownBars.length} / ${bars.length} 桶 · ◆ 为 POC（成交量最大价位）`
                  : `显示最近 ${shownBars.length} / ${bars.length} 根 · 仅收盘位置 Delta 近似`}
              </em>
            </div>
            <div className="fp-bars">
              {shownBars.map((bar) => {
                const clampedBuyShare = Math.max(
                  0,
                  Math.min(100, bar.volume > 0 ? (bar.buy_volume / bar.volume) * 100 : 50),
                );
                const levels = isTrades ? topFootprintLevels(bar, MAX_FOOTPRINT_LEVELS) : [];
                return (
                  <div className="fp-bar" key={`fp-${bar.start}`}>
                    <div className="fp-bar-head">
                      <span className="fp-time">{formatTime(bar.start, false)}</span>
                      <span className={`fp-delta tone-${pnlTone(bar.delta)}`}>
                        {bar.delta >= 0 ? <ArrowUpRight size={12} /> : <ArrowDownRight size={12} />}
                        {formatSignedQuantity(bar.delta)}
                      </span>
                      {isTrades && (
                        <span className="fp-meta">
                          POC {bar.poc != null ? formatPrice(bar.poc) : '—'}
                        </span>
                      )}
                      <span className="fp-meta">
                        {isTrades ? `${bar.trades} 笔` : `量 ${formatQuantity(bar.volume)}`}
                      </span>
                    </div>

                    {isTrades ? (
                      <div
                        className="fp-flow"
                        role="img"
                        aria-label={`主动买占比 ${clampedBuyShare.toFixed(1)}%`}
                      >
                        <span className="fp-flow-buy" style={{ width: `${clampedBuyShare}%` }} />
                        <span className="fp-flow-sell" style={{ width: `${100 - clampedBuyShare}%` }} />
                      </div>
                    ) : (
                      <div className="fp-delta-track" aria-hidden="true">
                        <span
                          className={`fp-delta-bar ${bar.delta >= 0 ? 'is-positive' : 'is-negative'}`}
                          style={{
                            width: `${Math.max(3, (Math.abs(bar.delta) / maxAbsDelta) * 50)}%`,
                          }}
                        />
                      </div>
                    )}

                    {levels.length > 0 && (
                      <div className="fp-levels">
                        {levels.map((level) => (
                          <div
                            className={`fp-level${level.poc ? ' is-poc' : ''}${
                              level.imbalance ? ` is-${level.imbalance}` : ''
                            }`}
                            key={`${bar.start}-${level.price}`}
                            title={level.poc ? `POC ${formatPrice(level.price)}（成交量最大价位）` : undefined}
                          >
                            <span className="fp-level-price">
                              {formatPrice(level.price)}
                              {level.poc ? ' ◆' : ''}
                            </span>
                            <span className="fp-level-buy tone-positive">
                              {formatQuantity(level.buy)}
                            </span>
                            <span className="fp-level-sell tone-negative">
                              {formatQuantity(level.sell)}
                            </span>
                            <span className={`fp-level-flag tone-${imbalanceTone(level.imbalance)}`}>
                              {imbalanceLabel(level.imbalance)}
                            </span>
                          </div>
                        ))}
                      </div>
                    )}

                    {isTrades && bar.levels.length > levels.length && (
                      <div className="fp-levels-more">
                        另有 {bar.levels.length - levels.length} 档未显示
                        {bar.levels_truncated > 0 ? `（后端已截断 ${bar.levels_truncated} 档）` : ''}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>

          <div className="micro-foot">
            <span>
              {isTrades
                ? `窗口 ${formatTime(data.requested_start, false)} – ${formatTime(
                    data.requested_end,
                    false,
                  )} · 分页 ${data.pages ?? 0}`
                : `${formatTime(bars[0]?.start, true)} 起 · 共 ${bars.length} 根`}
            </span>
            {isTrades && (
              <span>
                聚合 {data.trades_used ?? 0} 笔
                {data.trades_skipped ? ` · 跳过 ${data.trades_skipped} 笔` : ''}
              </span>
            )}
          </div>
          {data.disclaimer && (
            <p className="micro-disclaimer">
              <ShieldAlert size={12} />
              <span>{data.disclaimer}</span>
            </p>
          )}
        </>
      )}
    </Card>
  );
}
