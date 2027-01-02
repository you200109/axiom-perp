export type Section =
  | 'dashboard'
  | 'backtest'
  | 'optimizer'
  | 'paper'
  | 'risk'
  | 'settings';

export type Side = 'long' | 'short';
export type Trend = 'bullish' | 'bearish' | 'range' | string;

export interface Health {
  status: string;
  version: string;
  live_trading_enabled: boolean;
}

export interface Swing {
  time: number;
  price: number;
  kind: 'high' | 'low' | string;
}

export interface StructureEvent {
  time: number;
  price: number;
  kind: 'BOS' | 'CHoCH' | string;
  side: 'bullish' | 'bearish' | string;
}

export interface FairValueGap {
  id: string;
  side: 'bullish' | 'bearish' | string;
  status: 'open' | 'partial' | 'filled' | 'inverted' | string;
  top: number;
  bottom: number;
  start_time: number;
  end_time: number | null;
  label?: string;
}

export interface OrderBlock {
  id: string;
  side: 'bullish' | 'bearish' | string;
  top: number;
  bottom: number;
  start_time: number;
  confirmed_time: number;
  status: string;
}

export interface LiquidityLevel {
  price: number;
  side: 'buy' | 'sell' | string;
  kind: string;
  swept: boolean;
  time: number;
}

export interface OteZone {
  active: boolean;
  side?: string;
  low: number;
  high: number;
  start_time: number;
  end_time: number;
}

export interface PremiumDiscount {
  equilibrium: number;
  range_high: number;
  range_low: number;
}

export interface VolumeProfileRow {
  low: number;
  high: number;
  mid: number;
  volume: number;
  share: number;
  in_value_area: boolean;
  poc: boolean;
}

export interface VolumeProfilePoint {
  time: number;
  poc: number;
  vah: number;
  val: number;
}

export interface VolumeProfileOverlay {
  available: boolean;
  poc: number;
  vah: number;
  val: number;
  low?: number;
  high?: number;
  lookback?: number;
  bins?: number;
  start_time?: number;
  end_time?: number;
  total_volume?: number;
  value_area_pct?: number;
  value_area_share?: number;
  position?: 'above' | 'below' | 'inside' | 'unknown' | string;
  rows: VolumeProfileRow[];
  series: VolumeProfilePoint[];
}

export interface DeltaPoint {
  time: number;
  delta: number;
  cumulative: number;
}

export interface DeltaDivergence {
  time: number;
  side: 'bullish' | 'bearish' | string;
  price: number;
  prev_price: number;
  pivot_time: number;
  pivot_index: number;
  strength: number;
}

export interface DeltaOverlay {
  available: boolean;
  series: DeltaPoint[];
  last: number;
  cumulative: number;
  divergences: DeltaDivergence[];
  latest_divergence: DeltaDivergence | null;
}

export interface Signal {
  id: string;
  time: number;
  side: Side | string;
  strategy: 'pb' | 'ifvg' | 'smc' | 'ote' | 'vp' | string;
  entry: number;
  stop: number;
  take_profit: number;
  confidence: number;
  rr: number;
  status: string;
  reasons: string[];
}

export interface DashboardStats {
  price: number;
  timeframe: string;
  change_pct: number;
  high_24h: number;
  low_24h: number;
  volume_24h: number;
  atr: number;
  trend: Trend;
  bias_score: number;
  regime: string;
  equilibrium: number;
  liquidity_bias: string;
  poc?: number;
  vah?: number;
  val?: number;
  value_position?: string;
  delta_last?: number;
  delta_cumulative?: number;
  forming_bar?: number[] | null;
  mark_price?: number;
  funding_rate?: number;
  live_price_source?: string;
}

export interface DashboardData {
  symbol: string;
  timeframe: string;
  generated_at: string;
  source: string;
  stats: DashboardStats;
  candles: number[][];
  overlays: {
    swings: Swing[];
    structure: StructureEvent[];
    fvgs: FairValueGap[];
    order_blocks: OrderBlock[];
    liquidity: LiquidityLevel[];
    ote: OteZone;
    premium_discount: PremiumDiscount;
    volume_profile?: VolumeProfileOverlay;
    delta?: DeltaOverlay;
  };
  signals: Signal[];
  market_notes: string[];
  /** Newest still-forming bar ``[ts, o, h, l, c, v]`` (also merged as the last `candles` row). */
  live_candle?: number[] | null;
  derivatives?: DerivativesSnapshot;
  orderbook?: OrderBookSnapshot;
  gex?: GexSnapshot;
  footprint?: FootprintSnapshot;
}

export interface DerivativesSnapshot {
  available: boolean;
  source: string;
  coin: string;
  updated_at: number;
  reason: string | null;
  open_interest?: {
    total_usd: number | null;
    change_pct_1h: number | null;
    change_pct_4h: number | null;
    change_pct_24h: number | null;
    top_exchanges: { exchange: string; open_interest_usd: number; share_pct: number | null }[];
  };
  funding?: {
    rate_pct: number | null;
    exchange: string | null;
    interval_hours: number | null;
    cross_exchange_avg_pct: number | null;
    exchange_count?: number;
  };
  liquidation?: Record<string, number | undefined>;
  notes?: string[];
}

export interface OrderBookBand {
  band_bps: number;
  bid_base: number;
  ask_base: number;
  bid_notional: number;
  ask_notional: number;
  imbalance: number;
  bid_share: number;
  bid_levels: number;
  ask_levels: number;
}

export interface OrderBookWall {
  side: 'bid' | 'ask' | string;
  price: number;
  size: number;
  notional: number;
  distance_bps: number;
  multiple: number;
  share: number;
}

export interface OrderBookCurvePoint {
  price: number;
  distance_bps: number;
  cumulative_base: number;
  cumulative_notional: number;
}

export interface OrderBookEvent {
  kind: 'add' | 'cancel' | string;
  side: 'bid' | 'ask' | string;
  price: number;
  delta_size: number;
  delta_notional: number;
  level_size: number;
  distance_bps: number;
  ts_ms: number;
}

export interface OrderBookMonitorSummary {
  snapshots: number;
  adds: number;
  cancels: number;
  events: number;
  threshold_notional: number;
  big_multiplier: number;
  min_event_notional: number;
}

export interface OrderBookSnapshot {
  available: boolean;
  reason: string | null;
  source: string;
  symbol: string;
  updated_at: number;
  contract?: string | null;
  book_id?: number | null;
  multiplier?: number;
  price_round?: number | null;
  mark_price?: number | null;
  best_bid?: number;
  best_ask?: number;
  mid?: number;
  spread?: number;
  spread_bps?: number;
  primary_band_bps?: number;
  imbalance?: number;
  bid_share?: number;
  bias?: 'bid_heavy' | 'ask_heavy' | 'balanced' | string;
  bid_notional?: number;
  ask_notional?: number;
  bid_notional_total?: number;
  ask_notional_total?: number;
  total_imbalance?: number;
  levels?: { bid: number; ask: number };
  bands?: OrderBookBand[];
  walls?: OrderBookWall[];
  bid_walls?: OrderBookWall[];
  ask_walls?: OrderBookWall[];
  bid_wall?: OrderBookWall | null;
  ask_wall?: OrderBookWall | null;
  bid_curve?: OrderBookCurvePoint[];
  ask_curve?: OrderBookCurvePoint[];
  wall_config?: { multiplier: number; min_notional: number };
  events?: OrderBookEvent[];
  recent_events?: OrderBookEvent[];
  monitor?: Partial<OrderBookMonitorSummary>;
}

export interface GexTopStrike {
  strike: number;
  net_gex: number;
  near_net: number;
  call_oi: number;
  put_oi: number;
}

export interface GexProfileRow {
  strike: number;
  net_gex: number;
  call_gex: number;
  put_gex: number;
  near_net: number;
  call_oi: number;
  put_oi: number;
}

export interface GexExpiryRow {
  expiration_time: number;
  dte_days: number;
  net_gex: number;
  net_gex_per_dollar: number;
  oi_contracts: number;
  contracts: number;
  in_near_term: boolean;
}

export interface GexFlipByDepth {
  expiries: number;
  dte_days: number;
  ladder: number | null;
  repriced: number | null;
  net_gex: number;
}

export interface GexFlip {
  ladder: number | null;
  repriced: number | null;
  near_ladder: number | null;
  near_repriced: number | null;
  primary: number | null;
  regime: 'positive' | 'negative' | 'at_flip' | 'unknown' | string;
  method?: string;
}

export interface GexStats {
  contracts_total: number;
  contracts_used: number;
  contracts_near: number;
  oi_contracts: number;
  strikes: number;
  skipped?: {
    zero_oi: number;
    invalid: number;
    expired: number;
    missing_multiplier: number;
  };
}

export interface GexSnapshot {
  available: boolean;
  source: string;
  underlying?: string | null;
  symbol?: string;
  spot?: number;
  as_of?: number;
  near_days?: number;
  reason?: string | null;
  notes?: string[];
  units?: string;
  net_gex?: number;
  net_gex_per_dollar?: number;
  call_gex?: number;
  put_gex?: number;
  net_gex_near?: number;
  net_gex_per_dollar_near?: number;
  call_gex_near?: number;
  put_gex_near?: number;
  gamma_sign?: string;
  near_gamma_sign?: string;
  near_term?: {
    days: number;
    fallback: boolean;
    expiries: number;
    expiration_times: number[];
    net_gex: number;
    net_gex_per_dollar: number;
    gamma_sign: string;
    contracts: number;
  };
  flip?: GexFlip;
  gamma_pin?: number | null;
  top_strikes?: GexTopStrike[];
  profile?: GexProfileRow[];
  expiries?: GexExpiryRow[];
  flip_by_depth?: GexFlipByDepth[];
  stats?: GexStats;
  disclaimer?: string;
  dealer_assumption?: string;
}

export interface FootprintLevel {
  price: number;
  buy: number;
  sell: number;
  total: number;
  delta: number;
  imbalance: 'buy' | 'sell' | null;
  poc: boolean;
}

export interface FootprintBar {
  start: number;
  open: number | null;
  high: number | null;
  low: number | null;
  close: number | null;
  buy_volume: number;
  sell_volume: number;
  volume: number;
  delta: number;
  cumulative_delta: number;
  trades: number;
  poc: number | null;
  imbalance_count: number;
  buy_imbalances: number;
  sell_imbalances: number;
  levels_truncated: number;
  levels: FootprintLevel[];
}

export interface FootprintSnapshot {
  available: boolean;
  mode: 'trades' | 'ohlcv_approx' | string;
  bucket_ms?: number;
  imbalance_ratio?: number;
  trades_used?: number;
  trades_skipped?: number;
  first_ts?: number | null;
  last_ts?: number | null;
  buy_volume?: number;
  sell_volume?: number;
  delta?: number;
  bars?: FootprintBar[];
  reason?: string | null;
  disclaimer?: string;
  source?: string;
  symbol?: string;
  contract?: string | null;
  multiplier?: number;
  requested_start?: number | null;
  requested_end?: number | null;
  pages?: number;
  partial?: boolean;
  coverage_pct?: number;
}

export interface Metrics {
  total_return_pct: number;
  max_drawdown_pct: number;
  sharpe: number;
  sortino: number;
  profit_factor: number;
  win_rate_pct: number;
  trades: number;
  avg_r: number;
  expectancy: number;
  calmar: number;
  final_equity: number;
  starting_equity?: number;
}

export interface EquityPoint {
  time: number;
  equity: number;
  benchmark?: number;
}

export interface DrawdownPoint {
  time: number;
  drawdown: number;
  drawdown_pct?: number;
}

export interface BacktestTrade {
  id: string;
  side: Side | string;
  strategy: string;
  entry_time: number;
  exit_time: number;
  entry: number;
  exit: number;
  quantity: number;
  pnl: number;
  pnl_pct: number;
  r_multiple: number;
  exit_reason: string;
  fees: number;
}

export interface BacktestResult {
  id: string;
  symbol: string;
  timeframe: string;
  metrics: Metrics;
  equity_curve: EquityPoint[];
  drawdown_curve: DrawdownPoint[];
  trades: BacktestTrade[];
  settings: Record<string, unknown>;
  data_source: string;
  signals_generated?: number;
  warnings?: string[];
  significance?: SignificanceReport;
}

export interface SignificanceResult {
  passed: boolean;
  metric?: string;
  observed?: number;
  null_mean?: number;
  null_std?: number;
  z_score?: number;
  p_value?: number;
  percentile?: number;
  alpha?: number;
  trials?: number;
  verdict: string;
  detail?: string;
}

export interface SignificanceReport {
  result?: SignificanceResult;
  null?: Record<string, unknown>;
  baseline?: string;
}

export interface ParameterPlateau {
  samples: number;
  profitable_ratio: number;
  flat: boolean;
  note?: string;
}

export interface OptimizerResult {
  id: string;
  status: 'queued' | 'running' | 'done' | 'failed' | string;
  progress: number;
  best: {
    params: Record<string, number>;
    score: number;
    metrics: Metrics;
    train_score?: number;
    train_metrics?: Metrics;
    significance?: SignificanceReport;
    plateau?: ParameterPlateau;
  } | null;
  results: Array<{
    params: Record<string, number>;
    score: number;
    metrics: Metrics;
    oos_score?: number;
    oos_trades?: number;
    oos_metrics?: Metrics;
    significance?: SignificanceReport;
    plateau?: ParameterPlateau;
    eligible?: boolean;
  }>;
  data_source?: string;
  error?: string;
  note?: string;
  train_ratio?: number;
  sampler?: string;
  significance_enabled?: boolean;
}

export interface PaperPosition {
  symbol: string;
  side: Side | string;
  quantity: number;
  entry_price: number;
  mark_price: number;
  unrealized_pnl: number;
  leverage: number;
  strategy: string;
}

export interface PaperOrder {
  id?: string;
  time?: number;
  symbol?: string;
  side?: string;
  type?: string;
  quantity?: number;
  price?: number;
  status?: string;
  [key: string]: unknown;
}

export interface PaperTrade {
  id?: string;
  symbol?: string;
  side?: string;
  strategy?: string;
  entry_time?: number;
  exit_time?: number;
  entry_price?: number;
  exit_price?: number;
  pnl?: number;
  r_multiple?: number;
  exit_reason?: string;
  [key: string]: unknown;
}

export interface PaperState {
  running: boolean;
  mode: string;
  balance: number;
  equity: number;
  unrealized_pnl: number;
  realized_pnl: number;
  positions: PaperPosition[];
  orders: PaperOrder[];
  trades: PaperTrade[];
  risk: {
    daily_pnl: number;
    daily_loss_limit_pct: number;
    drawdown_pct: number;
    exposure_pct: number;
    kill_switch: boolean;
  };
  updated_at: string;
  /** Market the desk is actually trading (one symbol/timeframe at a time). */
  symbol?: string;
  timeframe?: string;
  /** When the loop last polled (moves every tick, not only on a new bar). */
  last_tick_at?: string;
  last_bar_time?: string | null;
  pending_signals?: PaperPendingSignal[];
  /** What the engine offered on the last closed bar and what the gate kept. */
  last_bar?: PaperBarDiag | null;
  recent_bars?: PaperBarDiag[];
  gate?: {
    min_confidence: number;
    min_rr: number;
    target_rr: number;
    enabled_strategies: string[];
  };
  warnings?: string[];
}

export interface PaperPendingSignal {
  id: string;
  strategy: string;
  side: string;
  confidence: number;
  rr: number;
  ts: number | null;
}

export interface PaperBarDiag {
  ts: number;
  time: string;
  signals: number;
  passed: number;
  dropped_confidence: number;
  dropped_rr: number;
  dropped_strategy: number;
  best: { strategy: string; side: string; confidence: number; rr: number } | null;
  min_confidence: number;
  min_rr: number;
}

export interface AppSettings {
  trading: {
    symbols: string[];
    default_symbol: string;
    timeframe: string;
    risk_per_trade_pct: number;
    max_leverage: number;
    leverage_min: number;
    leverage_max: number;
    margin_mode: string;
    max_drawdown_pct: number;
    daily_loss_limit_pct: number;
    max_open_positions: number;
  };
  strategy: {
    min_confidence: number;
    min_rr: number;
    target_rr?: number;
    swing_length: number;
    equal_level_tolerance_atr: number;
    order_block_lookback: number;
    ote_start: number;
    ote_end: number;
    trailing_stop_atr: number;
  };
  execution: {
    mode: string;
    starting_equity: number;
    fee_bps: number;
    slippage_bps: number;
    funding_rate_bps: number;
    live_trading_enabled: boolean;
    exchange: string;
  };
  data: {
    provider: string;
    fallback_synthetic: boolean;
    request_timeout_seconds?: number;
    cache_ttl_seconds?: number;
  };
  paper?: {
    tick_seconds?: number;
    confidence_buffer?: number;
    symbol?: string;
    timeframe?: string;
    auto_start?: boolean;
  };
}

export const SYMBOLS = [
  'BTC/USDT:USDT',
  'ETH/USDT:USDT',
  'SOL/USDT:USDT',
  'BNB/USDT:USDT',
];

export const TIMEFRAMES = ['5m', '15m', '1h', '4h'];
