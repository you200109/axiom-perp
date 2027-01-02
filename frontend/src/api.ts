import type {
  AppSettings,
  BacktestResult,
  DashboardData,
  FootprintSnapshot,
  GexSnapshot,
  Health,
  OptimizerResult,
  OrderBookSnapshot,
  PaperState,
} from './types';

const API_BASE = '/api';

const ERROR_TRANSLATIONS: Array<[RegExp, string]> = [
  [/mode must be one of/i, '执行模式仅支持模拟（paper）或实盘（live）'],
  [/starting_equity must be positive/i, '模拟初始权益必须大于 0'],
  [/risk_per_trade_pct must be in/i, '单笔风险比例必须在 0 到 100 之间'],
  [/max_leverage must be within/i, '最大杠杆必须在 10 到 100 之间'],
  [/leverage_min must be within/i, '最小杠杆必须在 10 到 100 之间'],
  [/leverage_max must be within/i, '最大杠杆档位必须在 10 到 100 之间'],
  [/leverage_min must be <= leverage_max/i, '最小杠杆不能大于最大杠杆档位'],
  [/margin_mode must be one of/i, '保证金模式仅支持全仓（cross）或逐仓（isolated）'],
  [/min_confidence must be within/i, '最低信号置信度必须在 0 到 100 之间'],
  [/swing_length must be >= 1/i, '摆动确认长度必须大于等于 1'],
  [/exchange must be one of/i, '目标交易所仅支持欧易 OKX、Gate.io、Binance USDⓈ-M 或 Bybit'],
  [/provider must be one of/i, '首选数据提供方不在支持范围内'],
  [/ote_start must be less than ote_end/i, '黄金回撤区起点必须小于终点'],
];

function translateErrorMessage(message: string): string {
  for (const [pattern, replacement] of ERROR_TRANSLATIONS) {
    if (pattern.test(message)) return replacement;
  }
  return message;
}

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

interface RequestOptions extends RequestInit {
  /** Abort the request after this many milliseconds (keeps poll loops from hanging). */
  timeoutMs?: number;
}

async function request<T>(path: string, init?: RequestOptions): Promise<T> {
  const { timeoutMs, ...rest } = init ?? {};
  let timer: ReturnType<typeof setTimeout> | null = null;
  let signal = rest.signal;
  const controller = new AbortController();
  if (timeoutMs != null && timeoutMs > 0) {
    if (rest.signal) {
      if (rest.signal.aborted) controller.abort();
      else rest.signal.addEventListener('abort', () => controller.abort(), { once: true });
    }
    signal = controller.signal;
    timer = setTimeout(() => controller.abort(), timeoutMs);
  }

  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...rest,
      signal,
      headers: {
        'Content-Type': 'application/json',
        ...(rest.headers ?? {}),
      },
    });
  } catch {
    if (timer != null) clearTimeout(timer);
    if (controller.signal.aborted && !rest.signal?.aborted) {
      throw new ApiError('请求超时，稍后自动重试。', 0);
    }
    throw new ApiError('无法连接后端服务，请确认 API 已在 8000 端口启动。', 0);
  } finally {
    if (timer != null) clearTimeout(timer);
  }

  if (!response.ok) {
    let message = `请求失败（HTTP ${response.status}）`;
    try {
      const payload = (await response.json()) as {
        detail?: string | Array<{ msg?: string }>;
        message?: string;
      };
      if (typeof payload.detail === 'string') {
        message = payload.detail;
      } else if (Array.isArray(payload.detail)) {
        message = payload.detail.map((item) => item.msg).filter(Boolean).join('；') || message;
      } else if (payload.message) {
        message = payload.message;
      }
    } catch {
      // Keep the status-based message when the response is not JSON.
    }
    throw new ApiError(translateErrorMessage(message), response.status);
  }

  return (await response.json()) as T;
}

/** Lightweight quote payload from ``GET /api/quote`` (no SMC overlays). */
export interface QuoteSnapshot {
  symbol: string;
  timeframe: string;
  price: number;
  mark_price?: number | null;
  change_pct: number;
  high_24h: number;
  low_24h: number;
  volume_24h: number;
  funding_rate?: number | null;
  forming_bar?: number[] | null;
  last_closed_bar?: number[] | null;
  candles?: number[][];
  ts: number;
  ts_iso?: string;
  source: string;
  stale?: boolean;
}

export const api = {
  health: () => request<Health>('/health'),

  dashboard: (symbol: string, timeframe: string, options: { signal?: AbortSignal } = {}) =>
    request<DashboardData>(
      `/dashboard?symbol=${encodeURIComponent(symbol)}&timeframe=${encodeURIComponent(timeframe)}`,
      { signal: options.signal, timeoutMs: 15_000 },
    ),

  quote: (symbol: string, timeframe: string, options: { signal?: AbortSignal } = {}) =>
    request<QuoteSnapshot>(
      `/quote?symbol=${encodeURIComponent(symbol)}&timeframe=${encodeURIComponent(timeframe)}`,
      { signal: options.signal, timeoutMs: 4_000 },
    ),

  orderbook: (symbol: string, limit = 300) =>
    request<OrderBookSnapshot>(
      `/orderbook?symbol=${encodeURIComponent(symbol)}&limit=${limit}`,
    ),

  gex: (symbol: string) => request<GexSnapshot>(`/gex?symbol=${encodeURIComponent(symbol)}`),

  footprint: (
    symbol: string,
    options: { timeframe?: string; minutes?: number; bucketMs?: number; maxPages?: number } = {},
  ) => {
    const params = new URLSearchParams({ symbol });
    if (options.timeframe) params.set('timeframe', options.timeframe);
    if (options.minutes != null) params.set('minutes', String(options.minutes));
    if (options.bucketMs != null) params.set('bucket_ms', String(options.bucketMs));
    if (options.maxPages != null) params.set('max_pages', String(options.maxPages));
    return request<FootprintSnapshot>(`/footprint?${params.toString()}`);
  },

  backtest: (payload: {
    symbol: string;
    timeframe: string;
    limit: number;
    config?: Record<string, unknown>;
  }) =>
    request<BacktestResult>('/backtest', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  optimize: (payload: {
    symbol: string;
    timeframe: string;
    limit: number;
    trials: number;
  }) =>
    request<OptimizerResult>('/optimize', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  optimizationStatus: (id: string) => request<OptimizerResult>(`/optimize/${encodeURIComponent(id)}`),

  /** Current paper desk state. Query params never switch the desk's market. */
  paper: (market?: { symbol: string; timeframe: string }) =>
    request<PaperState>(
      market
        ? `/paper?symbol=${encodeURIComponent(market.symbol)}&timeframe=${encodeURIComponent(market.timeframe)}`
        : '/paper',
    ),
  /** Explicitly switch and persist the paper desk's market. */
  paperSetMarket: (market: { symbol?: string; timeframe?: string }) => {
    const params = new URLSearchParams();
    if (market.symbol) params.set('symbol', market.symbol);
    if (market.timeframe) params.set('timeframe', market.timeframe);
    return request<PaperState>(`/paper/market?${params.toString()}`, { method: 'POST' });
  },
  paperStart: (market?: { symbol: string; timeframe: string }) =>
    request<PaperState>(
      market
        ? `/paper/start?symbol=${encodeURIComponent(market.symbol)}&timeframe=${encodeURIComponent(market.timeframe)}`
        : '/paper/start',
      { method: 'POST' },
    ),
  paperStop: () => request<PaperState>('/paper/stop', { method: 'POST' }),
  paperReset: () => request<PaperState>('/paper/reset', { method: 'POST' }),

  settings: () => request<AppSettings>('/settings'),
  saveSettings: (settings: AppSettings) =>
    request<AppSettings>('/settings', {
      method: 'PUT',
      body: JSON.stringify(settings),
    }),
};
