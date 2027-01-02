import { forwardRef, memo, useEffect, useImperativeHandle, useMemo, useRef } from 'react';
import * as echarts from 'echarts';
import {
  CandlestickSeries,
  HistogramSeries,
  LineSeries,
  LineStyle,
  createChart,
  createSeriesMarkers,
} from 'lightweight-charts';
import type {
  IChartApi,
  ISeriesApi,
  IPriceLine,
  ISeriesMarkersPluginApi,
  SeriesMarker,
  Time,
  UTCTimestamp,
} from 'lightweight-charts';
import { DrawingManager } from 'lightweight-charts-drawing';
import type { BacktestResult, DashboardData, FairValueGap, OrderBlock, Signal } from '../types';
import { liquidityKindLabel } from '../format';

const UP = '#2fc28a';
const DOWN = '#ef5c6c';
// 信号标记统一深红（用户指定「做多/做空用深红色标记」）；K 线本身涨跌颜色仍用 UP/DOWN 不变。
const SIGNAL_RED = '#b91c1c';
const ACCENT = '#f0b84b';
const CYAN = '#54b8d8';
const GRID = 'rgba(125, 148, 178, 0.11)';
const TEXT = '#8c9aad';

function toTime(ms: number): UTCTimestamp {
  return Math.floor(ms / 1000) as UTCTimestamp;
}

function formatAxisDate(value: unknown, withTime = false): string {
  const numeric = typeof value === 'number' ? value : Number(value);
  const date = new Date(Number.isFinite(numeric) ? numeric : String(value));
  if (Number.isNaN(date.getTime())) return String(value ?? '');
  return new Intl.DateTimeFormat(
    'zh-CN',
    withTime
      ? { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }
      : { month: '2-digit', day: '2-digit' },
  ).format(date);
}

function compactPrice(value: number): string {
  if (Math.abs(value) >= 1000) return value.toLocaleString('en-US', { maximumFractionDigits: 1 });
  if (Math.abs(value) >= 1) return value.toFixed(2);
  return value.toFixed(4);
}

function hexToRgba(hex: string, alpha: number): string {
  const normalized = hex.replace('#', '');
  const value = Number.parseInt(normalized, 16);
  const red = (value >> 16) & 255;
  const green = (value >> 8) & 255;
  const blue = value & 255;
  return `rgba(${red}, ${green}, ${blue}, ${alpha})`;
}

function useEChart(option: echarts.EChartsCoreOption) {
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<echarts.ECharts | null>(null);

  useEffect(() => {
    const element = containerRef.current;
    if (!element) return undefined;

    const chart = echarts.init(element, undefined, { renderer: 'canvas' });
    chartRef.current = chart;
    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(element);
    return () => {
      observer.disconnect();
      chart.dispose();
      chartRef.current = null;
    };
  }, []);

  useEffect(() => {
    chartRef.current?.setOption(option, { notMerge: true, lazyUpdate: true });
  }, [option]);

  return containerRef;
}

function gapTone(gap: FairValueGap): { color: string; backgroundColor: string; label: string; transparency: number } {
  const bullish = gap.side === 'bullish';
  if (gap.status === 'inverted') {
    return {
      color: bullish ? UP : DOWN,
      backgroundColor: bullish ? UP : DOWN,
      label: bullish ? '反转失衡（看涨）' : '反转失衡（看跌）',
      transparency: 78,
    };
  }
  if (gap.status === 'invalidated' || gap.status === 'filled') {
    return {
      color: '#7e91a8',
      backgroundColor: '#7e91a8',
      label: bullish ? '已回补失衡（看涨）' : '已回补失衡（看跌）',
      transparency: 92,
    };
  }
  return {
    color: bullish ? UP : DOWN,
    backgroundColor: bullish ? UP : DOWN,
    label: gap.status === 'partial'
      ? (bullish ? '部分回补失衡（看涨）' : '部分回补失衡（看跌）')
      : (bullish ? '公允价值缺口（看涨）' : '公允价值缺口（看跌）'),
    transparency: gap.status === 'partial' ? 88 : 82,
  };
}

function blockTone(block: OrderBlock): { color: string; backgroundColor: string; label: string; transparency: number } {
  const bullish = block.side === 'bullish';
  const color = bullish ? CYAN : ACCENT;
  const inactive = block.status === 'invalidated' || block.status === 'mitigated' || block.status === 'filled';
  const statusText = block.status === 'invalidated'
    ? '已失效'
    : block.status === 'mitigated'
      ? '已缓解'
      : block.status === 'filled'
        ? '已回补'
        : '';
  return {
    color,
    backgroundColor: color,
    label: `${bullish ? '订单块（看涨）' : '订单块（看跌）'}${statusText ? ` · ${statusText}` : ''}`,
    transparency: inactive ? 92 : 78,
  };
}

type ChartPayload = {
  bars: { time: UTCTimestamp; open: number; high: number; low: number; close: number }[];
  volumes: { time: UTCTimestamp; value: number; color: string }[];
  ema: { time: UTCTimestamp; value: number }[];
  markers: SeriesMarker<Time>[];
  latestSignal: Signal | undefined;
};

function signalStatusText(signal: Signal): string {
  const s = signal as Signal & { exit_reason?: string | null };
  switch (signal.status) {
    case 'active':
    case 'pending':
      return '待入场';
    case 'triggered':
      return '持仓中';
    case 'tp':
      return '止盈';
    case 'sl':
      return s.exit_reason === 'trailing' ? '移动止损' : '止损';
    case 'closed_time':
      if (s.exit_reason === 'breakeven') return '保本出场';
      if (s.exit_reason === 'trailing') return '移动止盈';
      return '到期平仓';
    case 'expired':
      return '已过期';
    default:
      return signal.status || '信号';
  }
}

function signalMarker(signal: Signal, index: number): SeriesMarker<Time> | null {
  if (!Number.isFinite(signal.time)) return null;
  const long = signal.side === 'long';
  const text = `${long ? '做多' : '做空'} · ${signalStatusText(signal)}`;
  return {
    time: toTime(signal.time),
    position: long ? 'belowBar' : 'aboveBar',
    color: SIGNAL_RED,
    shape: long ? 'arrowUp' : 'arrowDown',
    text,
    size: signal.status === 'active' || signal.status === 'triggered' ? 1.4 : 1,
    id: `${signal.id || index}`,
  };
}

function selectFocusSignal(signals: Signal[]): Signal | undefined {
  const sorted = [...signals]
    .filter((signal) => Number.isFinite(signal.time))
    .sort((a, b) => b.time - a.time);
  return (
    sorted.find((signal) => signal.status === 'active' || signal.status === 'pending')
    ?? sorted.find((signal) => signal.status === 'triggered')
    ?? sorted[0]
  );
}

export interface MarketChartHandle {
  /** Incrementally update the forming last candle (and volume/EMA) via series.update(). */
  updateLiveBar: (bar: number[] | null | undefined, fallbackPrice?: number | null, intervalMs?: number) => void;
}

export const MarketChart = memo(
  forwardRef<MarketChartHandle, { data: DashboardData }>(function MarketChart({ data }, ref) {
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<'Candlestick'> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<'Histogram'> | null>(null);
  const emaSeriesRef = useRef<ISeriesApi<'Line'> | null>(null);
  const markersRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null);
  const drawingRef = useRef<DrawingManager | null>(null);
  const priceLinesRef = useRef<IPriceLine[]>([]);
  const dataKeyRef = useRef<string>('');
  const lastOverlaySignatureRef = useRef<string>('');
  const lastPayloadRef = useRef<ChartPayload | null>(null);
  const liveTickRef = useRef<{ time: UTCTimestamp; open: number; high: number; low: number; close: number } | null>(null);

  const payload = useMemo<ChartPayload>(() => {
    const candles = data.candles;
    const bars = candles.map((item) => ({
      time: toTime(item[0]),
      open: item[1],
      high: item[2],
      low: item[3],
      close: item[4],
    }));
    const volumes = candles.map((item) => ({
      time: toTime(item[0]),
      value: item[5],
      color: item[4] >= item[1] ? hexToRgba(UP, 0.42) : hexToRgba(DOWN, 0.42),
    }));
    const closes = candles.map((item) => item[4]);
    const ema: { time: UTCTimestamp; value: number }[] = [];
    const multiplier = 2 / 22;
    closes.forEach((close, index) => {
      const value = index === 0 ? close : close * multiplier + ema[index - 1].value * (1 - multiplier);
      ema.push({ time: toTime(candles[index][0]), value });
    });
    const signalMarkers = [...data.signals]
      .sort((a, b) => a.time - b.time)
      .map((signal, index) => signalMarker(signal, index))
      .filter((item): item is SeriesMarker<Time> => item !== null)
      .sort((a, b) => Number(a.time) - Number(b.time));
    const divergenceMarkers: SeriesMarker<Time>[] = (data.overlays.delta?.divergences ?? [])
      .filter((item) => Number.isFinite(item.pivot_time) && item.pivot_time > 0)
      .map((item, index): SeriesMarker<Time> => ({
        time: toTime(item.pivot_time),
        position: item.side === 'bearish' ? 'aboveBar' : 'belowBar',
        color: CYAN,
        shape: 'circle',
        text: item.side === 'bearish' ? 'Δ看跌背离' : 'Δ看涨背离',
        size: 0.7,
        id: `div-${item.pivot_time}-${index}`,
      }));
    const markers = [...signalMarkers, ...divergenceMarkers].sort(
      (a, b) => Number(a.time) - Number(b.time),
    );
    const latestSignal = selectFocusSignal(data.signals);
    return { bars, volumes, ema, markers, latestSignal };
  }, [data]);

  useEffect(() => {
    const element = containerRef.current;
    if (!element) return undefined;
    const chart = createChart(element, {
      autoSize: true,
      layout: {
        background: { color: 'transparent' },
        textColor: TEXT,
        fontFamily: 'Inter, "Segoe UI", "Microsoft YaHei", sans-serif',
        fontSize: 11,
      },
      grid: {
        vertLines: { color: GRID },
        horzLines: { color: GRID },
      },
      rightPriceScale: {
        borderColor: '#243241',
      },
      timeScale: {
        borderColor: '#243241',
        timeVisible: true,
        secondsVisible: false,
      },
      crosshair: {
        mode: 0,
      },
      handleScroll: true,
      handleScale: true,
    });
    chartRef.current = chart;

    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: UP,
      downColor: DOWN,
      borderUpColor: UP,
      borderDownColor: DOWN,
      wickUpColor: UP,
      wickDownColor: DOWN,
      priceLineVisible: true,
      lastValueVisible: true,
    });
    candleSeriesRef.current = candleSeries;

    const volumeSeries = chart.addSeries(HistogramSeries, {
      priceScaleId: '',
      priceFormat: { type: 'volume' },
      lastValueVisible: false,
      priceLineVisible: false,
    });
    volumeSeries.priceScale().applyOptions({
      scaleMargins: { top: 0.82, bottom: 0 },
    });
    volumeSeriesRef.current = volumeSeries;

    const emaSeries = chart.addSeries(LineSeries, {
      color: hexToRgba(CYAN, 0.7),
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: false,
      crosshairMarkerVisible: false,
    });
    emaSeriesRef.current = emaSeries;

    const markers = createSeriesMarkers(candleSeries, []);
    markersRef.current = markers;

    const drawing = new DrawingManager(chart, candleSeries, {
      interactive: false,
      keyboard: false,
    });
    drawingRef.current = drawing;

    return () => {
      markersRef.current = null;
      drawingRef.current = null;
      priceLinesRef.current = [];
      candleSeriesRef.current = null;
      volumeSeriesRef.current = null;
      emaSeriesRef.current = null;
      chartRef.current = null;
      lastPayloadRef.current = null;
      liveTickRef.current = null;
      dataKeyRef.current = '';
      lastOverlaySignatureRef.current = '';
      chart.remove();
    };
  }, []);

  useImperativeHandle(
    ref,
    () => ({
      updateLiveBar(bar, fallbackPrice, intervalMs) {
        const candleSeries = candleSeriesRef.current;
        const volumeSeries = volumeSeriesRef.current;
        const emaSeries = emaSeriesRef.current;
        if (!candleSeries) return;

        let ts: number | null = null;
        let open: number | null = null;
        let high: number | null = null;
        let low: number | null = null;
        let close: number | null = null;
        let volume: number | null = null;

        if (bar && bar.length >= 5) {
          const nums = bar.slice(0, 6).map(Number);
          const [t, o, h, l, c] = nums;
          if (Number.isFinite(t) && t > 0 && [o, h, l, c].every(Number.isFinite) && c > 0) {
            ts = Math.floor(t / 1000) * 1000;
            open = o;
            high = h;
            low = l;
            close = c;
            volume = nums.length >= 6 && Number.isFinite(nums[5]) ? nums[5] : null;
          }
        }

        if (close == null || ts == null) {
          if (fallbackPrice == null || !Number.isFinite(fallbackPrice) || fallbackPrice <= 0) return;
          const prev = liveTickRef.current ?? lastPayloadRef.current?.bars.at(-1) ?? null;
          const baseTs = prev ? Number(prev.time) * 1000 : Math.floor(Date.now() / (intervalMs || 900_000)) * (intervalMs || 900_000);
          ts = baseTs;
          open = prev ? prev.open : fallbackPrice;
          high = Math.max(prev ? prev.high : fallbackPrice, fallbackPrice);
          low = Math.min(prev ? prev.low : fallbackPrice, fallbackPrice);
          close = fallbackPrice;
        }

        const time = toTime(ts);
        const prev = liveTickRef.current ?? lastPayloadRef.current?.bars.at(-1) ?? null;
        if (prev && time < prev.time) return; // never rewind the series with a stale quote

        let nextOpen = open as number;
        let nextHigh = high as number;
        let nextLow = low as number;
        // If we moved onto a newer bar without a forming_bar payload, anchor open to close.
        if (prev && time > prev.time && !(bar && bar.length >= 5)) {
          nextOpen = close;
          nextHigh = Math.max(nextOpen, close);
          nextLow = Math.min(nextOpen, close);
        }
        if (prev && time > prev.time && bar && bar.length >= 5) {
          // New bar opened via forming_bar: trust its OHLC.
        }

        candleSeries.update({ time, open: nextOpen, high: nextHigh, low: nextLow, close });
        liveTickRef.current = { time, open: nextOpen, high: nextHigh, low: nextLow, close };

        if (volumeSeries) {
          if (volume != null && volume > 0) {
            volumeSeries.update({
              time,
              value: volume,
              color: close >= nextOpen ? hexToRgba(UP, 0.42) : hexToRgba(DOWN, 0.42),
            });
          } else if (prev && time > prev.time) {
            volumeSeries.update({
              time,
              value: 0,
              color: hexToRgba(UP, 0.42),
            });
          }
        }

        if (emaSeries) {
          const emaList = lastPayloadRef.current?.ema ?? [];
          const prevEmaLen = emaList.length;
          let baseEma = close;
          if (prevEmaLen > 0) {
            // Anchor EMA on the last closed bar's EMA, never on its own running EMA (avoids drift).
            baseEma =
              prev && time > prev.time
                ? emaList[prevEmaLen - 1].value
                : prevEmaLen > 1
                  ? emaList[prevEmaLen - 2].value
                  : emaList[0].value;
          }
          emaSeries.update({ time, value: close * (2 / 22) + baseEma * (1 - 2 / 22) });
        }
      },
    }),
    [],
  );

  useEffect(() => {
    const chart = chartRef.current;
    const candleSeries = candleSeriesRef.current;
    const volumeSeries = volumeSeriesRef.current;
    const emaSeries = emaSeriesRef.current;
    const drawing = drawingRef.current;
    const markers = markersRef.current;
    if (!chart || !candleSeries || !volumeSeries || !emaSeries || !drawing || !markers) return;

    const key = `${data.symbol}|${data.timeframe}`;
    const dataChanged = key !== dataKeyRef.current;
    if (dataChanged) {
      candleSeries.setData(payload.bars);
      volumeSeries.setData(payload.volumes);
      emaSeries.setData(payload.ema);
    } else {
      const previous = lastPayloadRef.current;
      let onlyTailChanged = Boolean(
        previous
        && previous.bars.length > 0
        && payload.bars.length >= previous.bars.length,
      );
      if (onlyTailChanged && previous) {
        const compareLength = Math.min(previous.bars.length, payload.bars.length) - 2;
        for (let index = 0; index < compareLength; index += 1) {
          const before = previous.bars[index];
          const after = payload.bars[index];
          if (
            before.time !== after.time
            || before.open !== after.open
            || before.high !== after.high
            || before.low !== after.low
            || before.close !== after.close
          ) {
            onlyTailChanged = false;
            break;
          }
        }
      }
      if (onlyTailChanged && previous) {
        const start = Math.max(0, previous.bars.length - 1);
        payload.bars.slice(start).forEach((bar) => candleSeries.update(bar));
        payload.volumes.slice(start).forEach((bar) => volumeSeries.update(bar));
        payload.ema.slice(start).forEach((bar) => emaSeries.update(bar));
      } else {
        candleSeries.setData(payload.bars);
        volumeSeries.setData(payload.volumes);
        emaSeries.setData(payload.ema);
      }
    }
    dataKeyRef.current = key;
    lastPayloadRef.current = payload;
    liveTickRef.current = null; // next quote tick re-anchors from fresh dashboard data
    markers.setMarkers(payload.markers);

    if (dataChanged) {
      chart.timeScale().fitContent();
      const bars = payload.bars;
      if (bars.length > 140) {
        chart.timeScale().setVisibleLogicalRange({ from: bars.length - 140, to: bars.length + 4 });
      }
    }
  }, [data.symbol, data.timeframe, payload]);

  useEffect(() => {
    const candleSeries = candleSeriesRef.current;
    const drawing = drawingRef.current;
    if (!candleSeries || !drawing) return;

    const overlaySignature = JSON.stringify({
      key: `${data.symbol}|${data.timeframe}`,
      gaps: data.overlays.fvgs,
      blocks: data.overlays.order_blocks,
      liquidity: data.overlays.liquidity,
      ote: data.overlays.ote,
      equilibrium: data.overlays.premium_discount?.equilibrium,
      volumeProfile: data.overlays.volume_profile
        ? {
            available: data.overlays.volume_profile.available,
            poc: data.overlays.volume_profile.poc,
            vah: data.overlays.volume_profile.vah,
            val: data.overlays.volume_profile.val,
            startTime: data.overlays.volume_profile.start_time,
          }
        : null,
      latestSignal: payload.latestSignal,
      lastCandleTime: data.candles[data.candles.length - 1]?.[0] ?? null,
      candleCount: data.candles.length,
    });
    if (overlaySignature === lastOverlaySignatureRef.current) return;
    lastOverlaySignatureRef.current = overlaySignature;

    priceLinesRef.current.forEach((line) => {
      try {
        candleSeries.removePriceLine(line);
      } catch {
        // Series may already be disposed during fast navigation.
      }
    });
    priceLinesRef.current = [];
    drawing.clear();

    const candles = data.candles;
    if (!candles.length) return;
    const interval = candles.length > 1 ? candles[1][0] - candles[0][0] : 900_000;
    const lastTime = candles[candles.length - 1][0];
    const projectedEnd = lastTime + interval * 4;
    const startTime = candles[0][0];

    const addRect = (
      start: number,
      end: number,
      top: number,
      bottom: number,
      color: string,
      backgroundColor: string,
      label: string,
      transparency: number,
    ) => {
      const t1 = toTime(Math.max(start, startTime));
      const t2 = toTime(Math.max(end, start + interval));
      const high = Math.max(top, bottom);
      const low = Math.min(top, bottom);
      drawing.add({
        kind: 'rectangle',
        points: [
          { time: t1, price: high },
          { time: t2, price: low },
        ],
        text: label,
        style: {
          color,
          width: 1,
          lineStyle: 'solid',
          fillBackground: true,
          backgroundColor,
          transparency,
          fontSize: 10,
        },
      });
    };

    data.overlays.fvgs.slice(-24).forEach((gap) => {
      const end = gap.end_time ?? projectedEnd;
      const tone = gapTone(gap);
      addRect(
        gap.start_time,
        Math.max(end, gap.start_time + interval),
        gap.top,
        gap.bottom,
        tone.color,
        tone.backgroundColor,
        tone.label,
        tone.transparency,
      );
    });

    data.overlays.order_blocks.slice(-10).forEach((block) => {
      const tone = blockTone(block);
      const end =
        block.status === 'invalidated' || block.status === 'mitigated' || block.status === 'filled'
          ? block.confirmed_time + interval * 16
          : projectedEnd;
      addRect(
        block.start_time,
        Math.max(end, block.start_time + interval * 3),
        block.top,
        block.bottom,
        tone.color,
        tone.backgroundColor,
        tone.label,
        tone.transparency,
      );
    });

    if (data.overlays.ote.active && data.overlays.ote.high > data.overlays.ote.low) {
      addRect(
        data.overlays.ote.start_time,
        data.overlays.ote.end_time || projectedEnd,
        data.overlays.ote.high,
        data.overlays.ote.low,
        ACCENT,
        ACCENT,
        'OTE 回撤区',
        86,
      );
    }

    const premium = data.overlays.premium_discount;
    if (premium && premium.range_high > premium.range_low) {
      addRect(startTime, projectedEnd, premium.range_high, premium.equilibrium, DOWN, DOWN, '溢价区', 94);
      addRect(startTime, projectedEnd, premium.equilibrium, premium.range_low, UP, UP, '折价区', 94);
    }

    const volumeProfile = data.overlays.volume_profile;
    if (volumeProfile?.available && volumeProfile.vah > volumeProfile.val) {
      addRect(
        volumeProfile.start_time || startTime,
        projectedEnd,
        volumeProfile.vah,
        volumeProfile.val,
        CYAN,
        CYAN,
        `价值区 ${compactPrice(volumeProfile.val)}–${compactPrice(volumeProfile.vah)}`,
        90,
      );
    }

    const addPriceLine = (
      price: number,
      color: string,
      title: string,
      lineStyle: LineStyle = LineStyle.Solid,
      axisLabelVisible = true,
    ) => {
      if (!Number.isFinite(price)) return;
      const line = candleSeries.createPriceLine({
        price,
        color,
        lineWidth: 1,
        lineStyle,
        axisLabelVisible,
        title,
      });
      priceLinesRef.current.push(line);
    };

    data.overlays.liquidity.slice(-9).forEach((level) => {
      if (!Number.isFinite(level.price)) return;
      const buySide = level.side === 'buy';
      const baseColor = buySide ? DOWN : UP;
      const color = level.swept ? '#7e91a8' : baseColor;
      const title = `${buySide ? '买方' : '卖方'}流动性 · ${liquidityKindLabel(level.kind)}${level.swept ? ' · 已扫' : ''}`;
      const halfHeight = Math.abs(level.price) * 0.0012;
      const start = level.time || startTime;
      const end = level.swept ? Math.min(projectedEnd, lastTime) : projectedEnd;
      addRect(
        start,
        Math.max(end, start + interval),
        level.price + halfHeight,
        level.price - halfHeight,
        color,
        color,
        title,
        level.swept ? 92 : 78,
      );
    });

    if (data.overlays.premium_discount?.equilibrium) {
      addPriceLine(data.overlays.premium_discount.equilibrium, 'rgba(163, 179, 199, 0.5)', '均衡位 50%', LineStyle.Dashed);
    }

    if (volumeProfile?.available) {
      addPriceLine(volumeProfile.poc, CYAN, `POC ${compactPrice(volumeProfile.poc)}`, LineStyle.Solid);
      addPriceLine(
        volumeProfile.vah,
        hexToRgba(CYAN, 0.6),
        `VAH ${compactPrice(volumeProfile.vah)}`,
        LineStyle.Dotted,
        false,
      );
      addPriceLine(
        volumeProfile.val,
        hexToRgba(CYAN, 0.6),
        `VAL ${compactPrice(volumeProfile.val)}`,
        LineStyle.Dotted,
        false,
      );
    }

    const signal = payload.latestSignal ?? selectFocusSignal(data.signals);
    if (signal) {
      const s = signal as Signal & { fill_price?: number | null; current_stop?: number };
      const entryPx = s.fill_price || signal.entry;
      const stopPx = s.current_stop || signal.stop;
      addPriceLine(entryPx, ACCENT, `入场 ${compactPrice(entryPx)}`, LineStyle.Solid);
      addPriceLine(stopPx, DOWN, `止损 ${compactPrice(stopPx)}`, LineStyle.Dashed);
      addPriceLine(signal.take_profit, UP, `止盈 ${compactPrice(signal.take_profit)}`, LineStyle.Dashed);
    }
  }, [data, payload.latestSignal]);

  return (
    <div
      className="market-chart"
      ref={containerRef}
      role="img"
      aria-label={`${data.symbol} ${data.timeframe} K线、流动性、订单块与失衡区域图`}
    />
  );
  }),
);

MarketChart.displayName = 'MarketChart';

export function EquityChart({ result }: { result: BacktestResult }) {
  const option = useMemo<echarts.EChartsCoreOption>(() => {
    const points = result.equity_curve ?? [];
    const benchmarkBase = points[0]?.benchmark ?? 1;
    const times = points.map((point) => point.time);
    const equityData = points.map((point) => point.equity);
    const benchmarkData = points.map((point) => point.benchmark ?? benchmarkBase);
    const min = Math.min(...equityData, ...benchmarkData);
    const max = Math.max(...equityData, ...benchmarkData);
    const pad = (max - min || Math.abs(max) || 1) * 0.08;

    return {
      backgroundColor: 'transparent',
      animationDuration: 500,
      textStyle: { fontFamily: 'Inter, "Segoe UI", "Microsoft YaHei", sans-serif' },
      tooltip: {
        trigger: 'axis',
        backgroundColor: 'rgba(9, 15, 23, 0.96)',
        borderColor: '#293747',
        textStyle: { color: '#dbe5f0', fontSize: 11 },
        axisPointer: { lineStyle: { color: 'rgba(174,192,214,.38)' } },
        valueFormatter: (value: unknown) =>
          `$${Number(value).toLocaleString('en-US', { maximumFractionDigits: 2 })}`,
      },
      legend: {
        right: 8,
        top: 0,
        itemWidth: 12,
        itemHeight: 2,
        textStyle: { color: '#8796aa', fontSize: 10 },
        data: ['策略权益', '买入持有'],
      },
      grid: { left: 58, right: 16, top: 30, bottom: 26 },
      xAxis: {
        type: 'category',
        data: times,
        boundaryGap: false,
        axisLine: { lineStyle: { color: '#243241' } },
        axisTick: { show: false },
        axisLabel: {
          color: TEXT,
          fontSize: 10,
          hideOverlap: true,
          formatter: (value: string) => formatAxisDate(value),
        },
      },
      yAxis: {
        type: 'value',
        min: Math.max(0, min - pad),
        max: max + pad,
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: {
          color: TEXT,
          fontSize: 10,
          formatter: (value: number) =>
            Math.abs(value) >= 1000 ? `$${(value / 1000).toFixed(1)}k` : `$${value.toFixed(0)}`,
        },
        splitLine: { lineStyle: { color: GRID, type: 'dashed' } },
      },
      series: [
        {
          name: '策略权益',
          type: 'line',
          data: equityData,
          showSymbol: false,
          smooth: 0.15,
          lineStyle: { color: ACCENT, width: 2 },
          areaStyle: {
            color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
              { offset: 0, color: 'rgba(240, 184, 75, 0.20)' },
              { offset: 1, color: 'rgba(240, 184, 75, 0)' },
            ]),
          },
          z: 3,
        },
        {
          name: '买入持有',
          type: 'line',
          data: benchmarkData,
          showSymbol: false,
          smooth: 0.15,
          lineStyle: { color: 'rgba(119, 143, 171, 0.7)', width: 1.2, type: 'dashed' },
          z: 2,
        },
      ],
    };
  }, [result]);

  const chartRef = useEChart(option);
  return <div className="chart-box chart-equity" ref={chartRef} role="img" aria-label="策略权益曲线对比图" />;
}

export function DrawdownChart({ result }: { result: BacktestResult }) {
  const option = useMemo<echarts.EChartsCoreOption>(() => {
    const points = result.drawdown_curve ?? [];
    const times = points.map((point) => point.time);
    const values = points.map((point) => -Math.abs(point.drawdown));
    const min = Math.min(-1, ...values);

    return {
      backgroundColor: 'transparent',
      animationDuration: 500,
      textStyle: { fontFamily: 'Inter, "Segoe UI", "Microsoft YaHei", sans-serif' },
      tooltip: {
        trigger: 'axis',
        backgroundColor: 'rgba(9, 15, 23, 0.96)',
        borderColor: '#293747',
        textStyle: { color: '#dbe5f0', fontSize: 11 },
        axisPointer: { lineStyle: { color: 'rgba(174,192,214,.38)' } },
        valueFormatter: (value: unknown) => `${Number(value).toFixed(2)}%`,
      },
      grid: { left: 58, right: 16, top: 16, bottom: 24 },
      xAxis: {
        type: 'category',
        data: times,
        boundaryGap: false,
        axisLine: { lineStyle: { color: '#243241' } },
        axisTick: { show: false },
        axisLabel: {
          color: TEXT,
          fontSize: 10,
          hideOverlap: true,
          formatter: (value: string) => formatAxisDate(value),
        },
      },
      yAxis: {
        type: 'value',
        min,
        max: 0,
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: TEXT, fontSize: 10, formatter: (value: number) => `${value.toFixed(1)}%` },
        splitLine: { lineStyle: { color: GRID, type: 'dashed' } },
      },
      series: [
        {
          name: '回撤',
          type: 'line',
          data: values,
          showSymbol: false,
          smooth: false,
          lineStyle: { color: DOWN, width: 1.5 },
          areaStyle: { color: 'rgba(239, 92, 108, 0.14)' },
        },
      ],
    };
  }, [result]);

  const chartRef = useEChart(option);
  return <div className="chart-box chart-drawdown" ref={chartRef} role="img" aria-label="策略回撤曲线图" />;
}
