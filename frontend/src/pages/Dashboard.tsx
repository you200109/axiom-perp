import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  ArrowDownRight,
  ArrowUpRight,
  BarChart3,
  BrainCircuit,
  Droplets,
  Gauge,
  Layers3,
  Radio,
  ShieldAlert,
  Sparkles,
  Target,
  TrendingUp,
} from 'lucide-react';
import { api } from '../api';
import type { QuoteSnapshot } from '../api';
import {
  divergenceSideLabel,
  errorMessage,
  dataSourceLabel,
  formatCompact,
  formatPrice,
  formatSignedPct,
  formatTime,
  liquidityBiasLabel,
  liquidityKindLabel,
  pnlTone,
  regimeLabel,
  structureKindLabel,
  structureSideLabel,
  strategyLabel,
  strategyShort,
  valuePositionLabel,
} from '../format';
import type { DashboardData, DerivativesSnapshot, Signal } from '../types';
import { MarketChart } from '../components/Charts';
import type { MarketChartHandle } from '../components/Charts';
import { FootprintCard, GexCard, OrderBookCard } from '../components/Microstructure';
import {
  Badge,
  Button,
  Card,
  ConfidenceRing,
  EmptyState,
  ErrorPanel,
  MetricCard,
  PanelHeader,
  SkeletonBlock,
} from '../components/Ui';

interface DashboardProps {
  symbol: string;
  timeframe: string;
  refreshToken: number;
  onSourceChange: (source: string) => void;
}

const QUOTE_INTERVAL_MS = 1_500;
const DASHBOARD_INTERVAL_MS = 6_000;

function timeframeToMsLocal(tf: string): number {
  const match = /^(\d+)([mhdw])$/.exec((tf || '15m').toLowerCase());
  if (!match) return 15 * 60_000;
  const factors: Record<string, number> = { m: 60_000, h: 3_600_000, d: 86_400_000, w: 604_800_000 };
  return Number(match[1]) * (factors[match[2]] ?? 900_000);
}

type SignalExtra = Signal & {
  exit_reason?: string | null;
  fill_price?: number | null;
  current_stop?: number;
  pnl_r?: number | null;
};

type DirectionInfo = {
  kind?: string;
  action: string;
  label: string;
  side?: string;
  confidence?: number;
  strategy?: string;
  reference_entry?: number;
  reference_stop?: number;
  reference_target?: number;
  signal_id?: string | null;
  bias_hint?: string;
  bias_label?: string;
  bias_text?: string;
  structure_score?: number;
  reasons?: string[];
};

function signalStatusBadge(signal: SignalExtra): {
  label: string;
  tone: 'positive' | 'negative' | 'warning' | 'neutral' | 'info';
} {
  switch (signal.status) {
    case 'active':
    case 'pending':
      return { label: '待入场', tone: 'warning' };
    case 'triggered':
      return { label: '持仓中', tone: 'info' };
    case 'tp':
      return { label: '止盈', tone: 'positive' };
    case 'sl':
      return {
        label: signal.exit_reason === 'trailing' ? '移动止损' : '止损',
        tone: 'negative',
      };
    case 'closed_time':
      if (signal.exit_reason === 'breakeven') return { label: '保本出场', tone: 'neutral' };
      if (signal.exit_reason === 'trailing') return { label: '移动止盈', tone: 'positive' };
      return { label: '到期平仓', tone: 'neutral' };
    case 'expired':
      return { label: '已过期', tone: 'neutral' };
    default:
      return { label: signal.status || '未知', tone: 'neutral' };
  }
}

function smcStructureView(
  stats: DashboardData['stats'] & { structure_trend?: string; ema_fast?: number; ema_slow?: number },
): { text: string; tone: 'positive' | 'negative' | 'neutral'; hint: string } {
  const structTrend = stats.structure_trend ?? (stats.trend === 'bullish' ? 'bullish' : stats.trend === 'bearish' ? 'bearish' : 'neutral');
  const ef = Number(stats.ema_fast ?? 0);
  const es = Number(stats.ema_slow ?? 0);
  const emaBull = ef > 0 && es > 0 && ef > es;
  const emaBear = ef > 0 && es > 0 && ef < es;
  const maText = emaBull ? '均线偏多' : emaBear ? '均线偏空' : '均线缠绕';
  if (structTrend === 'bullish') {
    return {
      text: emaBear ? '结构偏多 · 均线分歧' : '结构看涨',
      tone: emaBear ? 'neutral' : 'positive',
      hint: emaBear ? `SMC 结构看涨但${maText}（短线背离）` : `SMC 高低点上移 · ${maText}`,
    };
  }
  if (structTrend === 'bearish') {
    return {
      text: emaBull ? '结构偏空 · 均线反弹' : '结构看跌',
      tone: emaBull ? 'neutral' : 'negative',
      hint: emaBull ? `SMC 结构看跌但${maText}（短线反弹背离）` : `SMC 高低点下移 · ${maText}`,
    };
  }
  return {
    text: emaBull ? '结构中性 · 均线偏多' : emaBear ? '结构中性 · 均线偏空' : '区间震荡',
    tone: 'neutral',
    hint: `SMC 结构未确认方向 · ${maText}`,
  };
}

function DirectionCard({ direction }: { direction: DirectionInfo }) {
  const isOrder = direction.action === 'long' || direction.action === 'short';
  const bias = direction.bias_hint ?? 'neutral';
  return (
    <Card className="direction-card">
      <PanelHeader
        eyebrow="方向研判"
        title={isOrder ? '策略信号指令' : '当前无新开仓信号'}
        subtitle={isOrder ? '由策略真实触发，可在下方信号卡核对' : '结构倾向仅供背景参考，不是买卖指令'}
      />
      <div className="direction-hero">
        {isOrder ? (
          <Badge tone="neutral" className="badge-side-red badge-side-red-lg">
            {direction.action === 'long' ? <ArrowUpRight size={14} /> : <ArrowDownRight size={14} />}
            {direction.label}
          </Badge>
        ) : (
          <span className="direction-watch-label">{direction.label}</span>
        )}
        {isOrder && (
          <span className="direction-conf">信号置信度 {Number(direction.confidence ?? 0).toFixed(0)}/100</span>
        )}
      </div>
      {isOrder && direction.reference_entry ? (
        <div className="direction-levels">
          <span>参考入场 {formatPrice(direction.reference_entry)}</span>
          <span className="tone-negative">止损 {formatPrice(direction.reference_stop ?? 0)}</span>
          <span className="tone-positive">止盈 {formatPrice(direction.reference_target ?? 0)}</span>
        </div>
      ) : null}
      <div className="direction-bias-box">
        <div className="direction-bias-head">
          <span>结构倾向（参考）</span>
          <strong className={bias === 'long' ? 'bias-long-text' : bias === 'short' ? 'bias-short-text' : ''}>
            {direction.bias_label ?? '震荡均衡'}
          </strong>
          {typeof direction.structure_score === 'number' && (
            <em>一致度 {direction.structure_score.toFixed(0)}/100</em>
          )}
        </div>
        {direction.bias_text && <p className="direction-bias-text">{direction.bias_text}</p>}
      </div>
      {(direction.reasons ?? []).length > 0 && (
        <ul className="direction-reasons">
          {(direction.reasons ?? []).slice(0, 4).map((r, i) => (
            <li key={`${r}-${i}`}>{r}</li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function SignalCard({ signal: rawSignal }: { signal: Signal }) {
  const signal = rawSignal as SignalExtra;
  const long = signal.side === 'long';
  const status = signalStatusBadge(signal);
  const rVal = signal.pnl_r;
  const rTone = rVal == null ? 'neutral' : pnlTone(rVal);
  return (
    <article className={`signal-card ${long ? 'signal-long' : 'signal-short'}`}>
      <div className="signal-head">
        <ConfidenceRing value={signal.confidence} />
        <div className="signal-title">
          <div className="signal-tags">
            <Badge tone="neutral" className="badge-side-red">
              {long ? <ArrowUpRight size={12} /> : <ArrowDownRight size={12} />}
              {long ? '做多' : '做空'}
            </Badge>
            <Badge tone="accent">{strategyShort(signal.strategy)}</Badge>
            <Badge tone={status.tone}>{status.label}</Badge>
            {rVal != null && (
              <span className={`signal-r tone-${rTone}`}>{rVal >= 0 ? '+' : ''}{rVal.toFixed(2)}R</span>
            )}
          </div>
          <strong>{strategyLabel(signal.strategy)}</strong>
          <span>{formatTime(signal.time)} · 计划 R:R {signal.rr.toFixed(2)}</span>
        </div>
      </div>
      <div className="signal-levels">
        <div>
          <span>{signal.fill_price ? '成交价(信号价)' : '参考入场'}</span>
          <b>
            {signal.fill_price ? formatPrice(signal.fill_price) : formatPrice(signal.entry)}
            {signal.fill_price ? ` (${formatPrice(signal.entry)})` : ''}
          </b>
        </div>
        <div>
          <span>{signal.current_stop && signal.status === 'triggered' ? '当前止损' : '初始止损'}</span>
          <b className="tone-negative">{formatPrice(signal.current_stop || signal.stop)}</b>
        </div>
        <div>
          <span>止盈</span>
          <b className="tone-positive">{formatPrice(signal.take_profit)}</b>
        </div>
      </div>
      {signal.reasons.length > 0 && (
        <div className="signal-reasons">
          {signal.reasons.slice(0, 3).map((reason) => (
            <span key={reason}>{reason}</span>
          ))}
        </div>
      )}
    </article>
  );
}

export function Dashboard({ symbol, timeframe, refreshToken, onSourceChange }: DashboardProps) {
  const [data, setData] = useState<DashboardData | null>(null);
  const [liveQuote, setLiveQuote] = useState<QuoteSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [lastSynced, setLastSynced] = useState<Date | null>(null);
  const [quoteUpdatedAt, setQuoteUpdatedAt] = useState<number | null>(null);
  const [refreshPaused, setRefreshPaused] = useState(false);
  const chartHandleRef = useRef<MarketChartHandle | null>(null);
  const lastAppliedQuoteTsRef = useRef<number>(0);
  const requestRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Full SMC dashboard refresh (structure, overlays, microstructure cards):
  // self-scheduling every 6 s *after* the previous response settles.
  useEffect(() => {
    let cancelled = false;
    let timer: number | null = null;
    let inFlight = false;
    let controller: AbortController | null = null;
    const requestId = requestRef.current + 1;
    requestRef.current = requestId;
    const clearTimer = () => {
      if (timer != null) {
        window.clearTimeout(timer);
        timer = null;
      }
    };
    const schedule = (delayMs = DASHBOARD_INTERVAL_MS) => {
      if (cancelled) return;
      clearTimer();
      timer = window.setTimeout(() => load(false), delayMs);
    };
    const load = (showLoading: boolean) => {
      if (cancelled || inFlight) return;
      if (document.visibilityState === 'hidden') {
        setRefreshPaused(true);
        clearTimer();
        return;
      }
      clearTimer();
      inFlight = true;
      controller = new AbortController();
      if (showLoading) setLoading(true);
      api
        .dashboard(symbol, timeframe, { signal: controller.signal })
        .then((result) => {
          if (cancelled || !mountedRef.current || requestId !== requestRef.current) return;
          setData(result);
          setError(null);
          setLastSynced(new Date());
          onSourceChange(result.source);
        })
        .catch((reason: unknown) => {
          if (cancelled || !mountedRef.current || requestId !== requestRef.current) return;
          if (reason instanceof DOMException && reason.name === 'AbortError') return;
          setError(errorMessage(reason));
        })
        .finally(() => {
          inFlight = false;
          if (cancelled || !mountedRef.current || requestId !== requestRef.current) return;
          setLoading(false);
          schedule();
        });
    };

    load(true);
    const onVisibility = () => {
      const hidden = document.visibilityState === 'hidden';
      setRefreshPaused(hidden);
      if (!hidden) load(false);
      else {
        clearTimer();
        controller?.abort();
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      cancelled = true;
      clearTimer();
      controller?.abort();
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [symbol, timeframe, refreshToken, reload, onSourceChange]);

  // Lightweight quote polling every 1.5s: updates price cards immediately and
  // pushes only the forming candle to MarketChart via ref (no overlay rebuild).
  useEffect(() => {
    let cancelled = false;
    let timer: number | null = null;
    let inFlight = false;
    let controller: AbortController | null = null;

    const clearTimer = () => {
      if (timer != null) {
        window.clearTimeout(timer);
        timer = null;
      }
    };
    const applyQuote = (quote: QuoteSnapshot) => {
      if (cancelled || !mountedRef.current) return;
      setLiveQuote(quote);
      setQuoteUpdatedAt(Date.now());
      if (quote.source) onSourceChange(quote.source);
      // Drop out-of-order responses that are older than what we already drew.
      if (quote.ts >= lastAppliedQuoteTsRef.current) {
        lastAppliedQuoteTsRef.current = quote.ts;
        chartHandleRef.current?.updateLiveBar(
          quote.forming_bar,
          quote.price,
          timeframeToMsLocal(timeframe),
        );
      }
    };

    const poll = () => {
      if (cancelled || inFlight) return;
      if (document.visibilityState === 'hidden') {
        clearTimer();
        return;
      }
      clearTimer();
      inFlight = true;
      controller = new AbortController();
      api
        .quote(symbol, timeframe, { signal: controller.signal })
        .then((quote) => {
          applyQuote(quote);
        })
        .catch(() => {
          // Quote failures are silent; full dashboard poll surfaces real outages.
        })
        .finally(() => {
          inFlight = false;
          if (cancelled || document.visibilityState === 'hidden') return;
          timer = window.setTimeout(poll, QUOTE_INTERVAL_MS);
        });
    };

    poll();
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') {
        clearTimer();
        controller?.abort();
      } else {
        clearTimer();
        poll();
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      cancelled = true;
      clearTimer();
      controller?.abort();
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [symbol, timeframe, onSourceChange]);

  const orderedSignals = useMemo(() => {
    if (!data) return [];
    const rank = (s: Signal) => {
      if (s.status === 'active' || s.status === 'pending') return 0;
      if (s.status === 'triggered') return 1;
      if (s.status === 'expired') return 3;
      return 2;
    };
    return [...data.signals].sort((a, b) => rank(a) - rank(b) || b.time - a.time);
  }, [data]);

  if (error && !data) {
    return (
      <div className="page">
        <ErrorPanel
          message={error}
          onRetry={() => setReload((value) => value + 1)}
          title="市场结构数据暂不可用"
        />
      </div>
    );
  }

  if (!data) {
    return (
      <div className="page">
        <div className="page-heading">
          <div>
            <div className="eyebrow">行情指挥台</div>
            <h1>行情工作台</h1>
            <p>正在解码 {symbol} 的市场结构与流动性。</p>
          </div>
        </div>
        <div className="stats-grid">
          {Array.from({ length: 6 }).map((_, index) => (
            <SkeletonBlock key={index} height={112} />
          ))}
        </div>
        <SkeletonBlock height={590} />
      </div>
    );
  }

  // Overlay the latest 1.5s quote onto display fields only; `data` itself is
  // untouched so MarketChart does not recompute EMA / markers / overlays.
  const stats = liveQuote
    ? {
        ...data.stats,
        price: liveQuote.price > 0 ? liveQuote.price : data.stats.price,
        change_pct: Number.isFinite(liveQuote.change_pct) ? liveQuote.change_pct : data.stats.change_pct,
        high_24h: liveQuote.high_24h > 0 ? liveQuote.high_24h : data.stats.high_24h,
        low_24h: liveQuote.low_24h > 0 ? liveQuote.low_24h : data.stats.low_24h,
        volume_24h: liveQuote.volume_24h > 0 ? liveQuote.volume_24h : data.stats.volume_24h,
        funding_rate: liveQuote.funding_rate ?? data.stats.funding_rate,
        forming_bar: liveQuote.forming_bar ?? data.stats.forming_bar,
      }
    : data.stats;
  const volumeProfile = data.overlays.volume_profile;
  const deltaOverlay = data.overlays.delta;
  const valuePosition = volumeProfile?.position ?? stats.value_position ?? 'unknown';
  const valuePositionText = valuePositionLabel(valuePosition);
  const latestDivergence = deltaOverlay?.latest_divergence ?? null;
  const cumulativeDelta = stats.delta_cumulative ?? deltaOverlay?.cumulative ?? 0;
  const deltaTone = pnlTone(cumulativeDelta);
  const valuePositionTone =
    valuePosition === 'below' ? 'positive' : valuePosition === 'above' ? 'negative' : 'neutral';
  const vpPoc = volumeProfile?.poc ?? stats.poc ?? 0;
  const vpVah = volumeProfile?.vah ?? stats.vah ?? 0;
  const vpVal = volumeProfile?.val ?? stats.val ?? 0;
  const vpAvailable = Boolean(volumeProfile?.available) || vpPoc > 0;
  const lastStructure = data.overlays.structure[data.overlays.structure.length - 1];
  const unswept流动性 = data.overlays.liquidity.filter((item) => !item.swept);
  const openGaps = data.overlays.fvgs.filter((gap) => gap.status === 'open' || gap.status === 'partial').length;
  const activeBlocks = data.overlays.order_blocks.filter((block) => block.status === 'active').length;
  const rangePosition =
    stats.high_24h > stats.low_24h
      ? ((stats.price - stats.low_24h) / (stats.high_24h - stats.low_24h)) * 100
      : 50;
  const biasTone = stats.bias_score >= 60 ? 'positive' : stats.bias_score <= 40 ? 'negative' : 'neutral';
  const smcView = smcStructureView(stats);
  const trendTone = smcView.tone;
  const directionInfo = (data as DashboardData & { direction?: DirectionInfo }).direction;
  const changeTone = pnlTone(stats.change_pct);
  const priceSide = stats.price >= stats.equilibrium ? '溢价区' : '折价区';
  const liquidityBias = liquidityBiasLabel(stats.liquidity_bias);
  const fundingRate = stats.funding_rate ?? data.derivatives?.funding?.rate_pct ?? null;
  const forming = stats.forming_bar ?? null;
  const formingText = forming && forming.length >= 5
    ? `开 ${formatPrice(forming[1])} · 高 ${formatPrice(forming[2])} · 低 ${formatPrice(forming[3])} · 收 ${formatPrice(forming[4])}`
    : '当前未取得形成中 K 线';

  const fallbackNotes = [
    `${symbol} 在 ${timeframe} 周期 ${smcView.hint}，当前综合偏向评分 ${Math.round(stats.bias_score)}/100。`,
    `现价位于均衡位 ${formatPrice(stats.equilibrium)} 的${priceSide}，24 小时区间位置约 ${rangePosition.toFixed(0)}%。`,
    `流动性偏向为“${liquidityBias}”，当前识别到 ${unswept流动性.length} 个未扫流动性池。`,
  ];
  const notes = data.market_notes.length > 0 ? data.market_notes.slice(0, 4) : fallbackNotes;

  return (
    <div className="page dashboard-page">
      <div className="page-heading">
        <div>
          <div className="eyebrow">行情指挥台</div>
          <h1>行情工作台</h1>
          <p>
            {data.symbol} · {data.timeframe}
            {quoteUpdatedAt ? ` · 实时报价 ${formatTime(quoteUpdatedAt, false)}` : ''}
            {lastSynced ? ` · 结构同步 ${formatTime(lastSynced, false)}` : ''}
          </p>
        </div>
        <div className="heading-tags">
          <Badge tone={data.source === 'synthetic' ? 'warning' : 'info'} dot>
            {data.source === 'synthetic' ? '合成数据' : `数据源 ${dataSourceLabel(data.source)}`}
          </Badge>
          <Badge tone={trendTone}>
            <Radio size={12} />
            {stats.timeframe ?? timeframe} {smcView.text}
          </Badge>
        </div>
      </div>

      {error && (
        <div className="inline-warning">
          <ShieldAlert size={15} />
          刷新失败，当前显示上一次结果：{error}
          <button type="button" onClick={() => setReload((value) => value + 1)}>
            重试
          </button>
        </div>
      )}

      {refreshPaused && (
        <div className="inline-warning">
          <ShieldAlert size={15} />
          页面已隐藏，自动刷新已暂停；返回页面后会自动恢复。
        </div>
      )}

      <div className="stats-grid">
        <MetricCard
          className="metric-price"
          label={`${data.symbol.split('/')[0]} 永续价格`}
          value={formatPrice(stats.price)}
          hint={
            <span className={`inline-change tone-${changeTone}`}>
              {stats.change_pct >= 0 ? <ArrowUpRight size={13} /> : <ArrowDownRight size={13} />}
              {formatSignedPct(stats.change_pct)}
              <em>24h</em>
            </span>
          }
          tone={changeTone}
          icon={<ArrowUpRight size={16} />}
        />
        <MetricCard
          label="市场结构"
          value={smcView.text}
          hint={smcView.hint}
          tone={trendTone}
          icon={<TrendingUp size={16} />}
        />
        <MetricCard
          label="多空偏向"
          value={`${Math.round(stats.bias_score)} / 100`}
          hint={stats.bias_score >= 60 ? '多头结构占优' : stats.bias_score <= 40 ? '空头结构占优' : '多空结构均衡'}
          tone={biasTone}
          icon={<Gauge size={16} />}
          progress={stats.bias_score}
        />
        <MetricCard
          label="ATR 波动基准"
          value={formatPrice(stats.atr)}
          hint={`24h 区间位置 ${rangePosition.toFixed(0)}%`}
          tone="neutral"
          icon={<Layers3 size={16} />}
        />
        <MetricCard
          label="流动性偏向"
          value={liquidityBias}
          hint={`${unswept流动性.length} 个未扫流动性池`}
          tone={unswept流动性.length > 0 ? 'info' : 'neutral'}
          icon={<Droplets size={16} />}
        />
        <MetricCard
          label="24h 成交额"
          value={`$${formatCompact(stats.volume_24h)}`}
          hint={`高 ${formatPrice(stats.high_24h)} · 低 ${formatPrice(stats.low_24h)}`}
          tone="neutral"
        />
        <MetricCard
          label="资金费率"
          value={
            fundingRate != null
              ? `${fundingRate.toFixed(4)}%${stats.funding_rate != null ? '（最新）' : ''}`
              : '—'
          }
          hint={`形成中 K 线 · ${formingText}`}
          tone={fundingRate != null ? pnlTone(fundingRate) : 'neutral'}
        />
        <MetricCard
          label="成交量分布 POC"
          value={vpAvailable ? formatPrice(vpPoc) : '—'}
          hint={
            vpAvailable
              ? `${valuePositionText} · VAH ${formatPrice(vpVah)} / VAL ${formatPrice(vpVal)}`
              : '成交量分布数据暂无'
          }
          tone={vpAvailable ? valuePositionTone : 'neutral'}
          icon={<BarChart3 size={16} />}
        />
        <MetricCard
          label="累计 Delta（近似）"
          value={formatCompact(cumulativeDelta)}
          hint={
            latestDivergence
              ? `最近${divergenceSideLabel(latestDivergence.side)} · 强度 ${latestDivergence.strength.toFixed(2)}`
              : '价格与累计 Delta 暂无背离'
          }
          tone={deltaTone}
          icon={<Activity size={16} />}
        />
      </div>

      <div className="dashboard-grid">
        <div className="dashboard-main">
          <Card className="chart-card">
            <PanelHeader
              eyebrow="SMC 结构图"
              title="市场结构图谱"
              subtitle="订单流区域、结构突破、流动性池与入场定位叠加"
              actions={
                <div className="chart-legend">
                  <span><i className="legend-swatch fvg" />公允价值缺口</span>
                  <span><i className="legend-swatch ifvg" />反转失衡</span>
                  <span><i className="legend-swatch ob" />订单块</span>
                  <span><i className="legend-swatch liq" />流动性</span>
                  <span><i className="legend-swatch ote" />黄金回撤区</span>
                  <span><i className="legend-swatch vp" />价值区 / POC</span>
                  <span><i className="legend-swatch delta" />Delta 背离</span>
                </div>
              }
            />
            <MarketChart ref={chartHandleRef} data={data} />
            <div className="chart-footer">
              <span>滚轮缩放 · 拖动平移 · 悬浮查看开高低收与成交量</span>
              <div>
                <span>{openGaps} 个未回补失衡</span>
                <span>{activeBlocks} 个有效订单块</span>
                <span>{data.overlays.structure.length} 次结构事件</span>
              </div>
            </div>
          </Card>

          <div className="matrix-grid">
            <Card className="matrix-card">
              <div className="matrix-icon demand"><TrendingUp size={17} /></div>
              <div>
                <span className="matrix-label">结构状态</span>
                <strong>{smcView.text}</strong>
                <p>
                  {lastStructure
                    ? `最近${structureKindLabel(lastStructure.kind)}位于 ${formatPrice(lastStructure.price)}`
                    : '尚未确认新的结构突破或结构反转'}
                </p>
              </div>
            </Card>
            <Card className="matrix-card">
              <div className="matrix-icon liquidity"><Droplets size={17} /></div>
              <div>
                <span className="matrix-label">流动性图谱</span>
                <strong>{liquidityBias}</strong>
                <p>{unswept流动性.length > 0 ? `上方/下方共 ${unswept流动性.length} 个待扫池` : '流动性池已基本扫清'}</p>
              </div>
            </Card>
            <Card className="matrix-card">
              <div className="matrix-icon range"><Target size={17} /></div>
              <div>
                <span className="matrix-label">交易区间</span>
                <strong>{priceSide}</strong>
                <p>
                  {formatPrice(data.overlays.premium_discount.range_low)} — {formatPrice(data.overlays.premium_discount.range_high)}
                </p>
              </div>
            </Card>
            <Card className="matrix-card">
              <div className="matrix-icon ote"><Target size={17} /></div>
              <div>
                <span className="matrix-label">黄金回撤区定位</span>
                <strong>{data.overlays.ote.active ? '价格进入区域' : '等待回撤'}</strong>
                <p>
                  {data.overlays.ote.high > 0
                    ? `${formatPrice(data.overlays.ote.low)} — ${formatPrice(data.overlays.ote.high)}`
                    : '当前无有效黄金回撤区'}
                </p>
              </div>
            </Card>
            <Card className="matrix-card">
              <div className="matrix-icon vp"><BarChart3 size={17} /></div>
              <div>
                <span className="matrix-label">成交量分布</span>
                <strong>{vpAvailable ? valuePositionText : '等待成交量数据'}</strong>
                <p>
                  {vpAvailable
                    ? `POC ${formatPrice(vpPoc)} · 价值区 ${formatPrice(vpVal)} — ${formatPrice(vpVah)}`
                    : '当前无有效成交量分布'}
                </p>
              </div>
            </Card>
            <Card className="matrix-card">
              <div className="matrix-icon delta"><Activity size={17} /></div>
              <div>
                <span className="matrix-label">Delta 背离</span>
                <strong>{latestDivergence ? divergenceSideLabel(latestDivergence.side) : '暂无背离'}</strong>
                <p>
                  {latestDivergence
                    ? `${formatTime(latestDivergence.time)} · 强度 ${latestDivergence.strength.toFixed(2)} · 累计 Delta ${formatCompact(cumulativeDelta)}`
                    : `价格摆动与累计 Delta 同步 · 累计 ${formatCompact(cumulativeDelta)}`}
                </p>
              </div>
            </Card>
          </div>

          <div className="lower-grid">
            <Card>
              <PanelHeader title="结构事件" subtitle="已确认的结构突破 / 结构反转序列" eyebrow="结构事件" />
              {data.overlays.structure.length === 0 ? (
                <EmptyState title="暂无结构事件" description="等待价格以收盘价突破已确认摆动位。" />
              ) : (
                <div className="tape-list">
                  {[...data.overlays.structure].slice(-7).reverse().map((event, index) => (
                    <div className="tape-row" key={`${event.time}-${event.kind}-${index}`}>
                      <span className={`tape-mark ${event.side === 'bullish' ? 'up' : 'down'}`}>
                        {event.side === 'bullish' ? <ArrowUpRight size={14} /> : <ArrowDownRight size={14} />}
                      </span>
                      <div>
                        <strong>{structureKindLabel(event.kind)}</strong>
                        <span>{structureSideLabel(event.side)}结构事件</span>
                      </div>
                      <b>{formatPrice(event.price)}</b>
                      <time>{formatTime(event.time)}</time>
                    </div>
                  ))}
                </div>
              )}
            </Card>
            <Card>
              <PanelHeader title="关键流动性" subtitle="摆动高点 / 等高点与低点池" eyebrow="流动性分布" />
              {data.overlays.liquidity.length === 0 ? (
                <EmptyState title="暂无流动性池" description="需要更多摆动点以构建等高点或等低点。" />
              ) : (
                <div className="liquidity-list">
                  {[...data.overlays.liquidity].slice(-7).reverse().map((level, index) => (
                    <div className="liquidity-row" key={`${level.price}-${level.time}-${index}`}>
                      <Badge tone={level.side === 'buy' ? 'negative' : 'positive'}>
                        {level.side === 'buy' ? '买方流动性' : '卖方流动性'}
                      </Badge>
                      <div>
                        <strong>{formatPrice(level.price)}</strong>
                        <span>{liquidityKindLabel(level.kind)}</span>
                      </div>
                      <Badge tone={level.swept ? 'neutral' : 'info'}>{level.swept ? '已扫' : '待扫'}</Badge>
                    </div>
                  ))}
                </div>
              )}
            </Card>
          </div>

          <div className="micro-grid" aria-label="盘口与期权微观结构">
            <OrderBookCard data={data.orderbook} />
            <GexCard data={data.gex} />
            <FootprintCard data={data.footprint} />
          </div>
        </div>

        <aside className="dashboard-rail">
          {directionInfo && <DirectionCard direction={directionInfo} />}

          <Card className="insight-card">
            <div className="insight-head">
              <div className="insight-icon"><BrainCircuit size={19} /></div>
              <div>
                <div className="eyebrow">结构研判</div>
                <h2>AI 市场解读</h2>
              </div>
              <Badge tone="accent">规则引擎</Badge>
            </div>
            <div className="insight-score">
              <div>
                <span>结构偏向评分</span>
                <strong className={`tone-${biasTone}`}>{Math.round(stats.bias_score)}</strong>
                <em>/ 100</em>
              </div>
              <div className="bias-scale" aria-hidden="true">
                <span className="scale-fill" style={{ width: `${stats.bias_score}%` }} />
                <i style={{ left: '50%' }} />
              </div>
              <div className="scale-labels">
                <span>空头</span>
                <span>均衡</span>
                <span>多头</span>
              </div>
            </div>
            <ul className="insight-notes">
              {notes.map((note, index) => (
                <li key={`${note}-${index}`}>
                  <span>{String(index + 1).padStart(2, '0')}</span>
                  <p>{note}</p>
                </li>
              ))}
            </ul>
            <div className="insight-context">
              <div>
                <span>趋势 / 阶段</span>
                <strong>{smcView.text} · {regimeLabel(stats.regime)}</strong>
              </div>
              <div>
                <span>交易区间</span>
                <strong>{formatPrice(data.overlays.premium_discount.range_low)} — {formatPrice(data.overlays.premium_discount.range_high)}</strong>
              </div>
              <div>
                <span>均衡位 EQ</span>
                <strong>{formatPrice(stats.equilibrium)}</strong>
              </div>
              <div>
                <span>成交量分布 POC</span>
                <strong>{vpAvailable ? `${formatPrice(vpPoc)} · ${valuePositionText}` : '—'}</strong>
              </div>
              <div>
                <span>累计 Delta / 背离</span>
                <strong>
                  {formatCompact(cumulativeDelta)}
                  {latestDivergence ? ` · ${divergenceSideLabel(latestDivergence.side)}` : ' · 无背离'}
                </strong>
              </div>
            </div>
            <p className="insight-disclaimer">
              <Sparkles size={12} />
              由可复现结构规则生成，仅用于量化研究，不构成投资建议。
            </p>
          </Card>

          <Card className="signals-card">
            <PanelHeader
              eyebrow="策略信号记录"
              title="策略信号"
              subtitle="做多/做空为策略触发方向；状态与 R 值按回测同口径（含保本与移动止损）推演"
              actions={<Badge tone={orderedSignals.length ? 'accent' : 'neutral'}>{orderedSignals.length}</Badge>}
            />
            {orderedSignals.length === 0 ? (
              <EmptyState
                icon={<Target size={21} />}
                title="当前没有合格信号"
                description="引擎只在新 K 线收盘并满足置信度与盈亏比门槛后生成信号。"
              />
            ) : (
              <div className="signal-stack">
                {orderedSignals.slice(0, 4).map((signal) => (
                  <SignalCard key={signal.id} signal={signal} />
                ))}
              </div>
            )}
            {orderedSignals.length > 4 && (
              <div className="signals-more">另有 {orderedSignals.length - 4} 条已平仓历史信号（图上标注止盈/止损结果）</div>
            )}
          </Card>

          <DerivativesCard data={data.derivatives} />

          <div className="rail-note">
            <ShieldAlert size={14} />
            <span>研究模式默认不发送实盘订单。策略信号需经回测与模拟盘验证。</span>
          </div>
          <Button variant="ghost" size="sm" onClick={() => setReload((value) => value + 1)}>
            {loading ? '同步中…' : '重新同步市场结构'}
          </Button>
        </aside>
      </div>
    </div>
  );
}

function DerivativesCard({ data }: { data?: DerivativesSnapshot }) {
  if (!data) return null;
  const oi = data.open_interest;
  const funding = data.funding;
  const liquidation = data.liquidation ?? {};
  const fundingRate = funding?.rate_pct;
  const liquidation24h = liquidation['total_usd_24h'];
  const longShare = liquidation['long_share_pct_24h'];
  const avgFunding = funding?.cross_exchange_avg_pct;
  return (
    <Card className="derivatives-card">
      <PanelHeader
        eyebrow="衍生品数据"
        title="衍生品数据"
        subtitle="CoinGlass · 持仓量 / 资金费率 / 强平"
        actions={
          <Badge tone={data.available ? 'accent' : 'neutral'}>{data.available ? 'CoinGlass' : '未连接'}</Badge>
        }
      />
      {!data.available ? (
        <EmptyState
          title="衍生品数据不可用"
          description={data.reason ?? '请配置 COINGLASS_API_KEY 后重试。'}
        />
      ) : (
        <>
          <div className="derivatives-grid">
            <div>
              <span>全网持仓量 OI</span>
              <strong>{oi?.total_usd != null ? `$${formatCompact(oi.total_usd)}` : '—'}</strong>
            </div>
            <div>
              <span>24h 持仓变化</span>
              <strong className={`tone-${pnlTone(oi?.change_pct_24h)}`}>{formatSignedPct(oi?.change_pct_24h)}</strong>
            </div>
            <div>
              <span>{funding?.exchange ? `资金费率 · ${funding.exchange}` : '资金费率'}</span>
              <strong className={`tone-${pnlTone(fundingRate)}`}>
                {fundingRate != null ? `${fundingRate.toFixed(4)}%` : '—'}
              </strong>
            </div>
            <div>
              <span>24h 强平</span>
              <strong>{liquidation24h != null ? `$${formatCompact(liquidation24h)}` : '—'}</strong>
            </div>
            <div>
              <span>多头强平占比</span>
              <strong>{longShare != null ? `${longShare.toFixed(1)}%` : '—'}</strong>
            </div>
            <div>
              <span>跨所资金费率均值</span>
              <strong>{avgFunding != null ? `${avgFunding.toFixed(4)}%` : '—'}</strong>
            </div>
          </div>
          {(data.notes ?? []).length > 0 && (
            <ul className="insight-notes">
              {(data.notes ?? []).map((note, index) => (
                <li key={`${note}-${index}`}>
                  <span>{String(index + 1).padStart(2, '0')}</span>
                  <p>{note}</p>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </Card>
  );
}
