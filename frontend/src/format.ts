export function formatPrice(value: number | null | undefined, digits?: number): string {
  if (value == null || !Number.isFinite(value)) return '—';
  const precision =
    digits ?? (Math.abs(value) >= 1000 ? 2 : Math.abs(value) >= 100 ? 3 : Math.abs(value) >= 1 ? 4 : 6);
  return value.toLocaleString('en-US', {
    minimumFractionDigits: precision,
    maximumFractionDigits: precision,
  });
}

export function formatCompact(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return new Intl.NumberFormat('zh-CN', {
    notation: 'compact',
    maximumFractionDigits: 2,
  }).format(value);
}

export function formatCurrency(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return `$${value.toLocaleString('en-US', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

export function formatSigned(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return '—';
  const sign = value > 0 ? '+' : '';
  return `${sign}${value.toFixed(digits)}`;
}

export function formatPct(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return `${value.toFixed(digits)}%`;
}

export function formatSignedPct(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return `${value > 0 ? '+' : ''}${value.toFixed(digits)}%`;
}

export function formatQuantity(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—';
  const abs = Math.abs(value);
  if (abs >= 1_000) return formatCompact(value);
  if (abs >= 1) return value.toFixed(3);
  if (abs >= 0.001) return value.toFixed(4);
  if (abs === 0) return '0';
  return value.toPrecision(3);
}

export function formatSignedQuantity(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—';
  const sign = value > 0 ? '+' : value < 0 ? '-' : '';
  return `${sign}${formatQuantity(Math.abs(value))}`;
}

export function formatTime(value: number | string | Date | null | undefined, withDate = true): string {
  if (value == null) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '—';
  const options: Intl.DateTimeFormatOptions = withDate
    ? { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }
    : { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false };
  return new Intl.DateTimeFormat('zh-CN', options).format(date);
}

export function formatDateTime(value: number | string | Date | null | undefined): string {
  if (value == null) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '—';
  return new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  }).format(date);
}

export function pnlTone(value: number | null | undefined): 'positive' | 'negative' | 'neutral' {
  if (value == null || !Number.isFinite(value) || value === 0) return 'neutral';
  return value > 0 ? 'positive' : 'negative';
}

export function strategyLabel(strategy: string): string {
  const labels: Record<string, string> = {
    pb: 'PB · 回踩延续',
    ifvg: 'IFVG · 失衡反转',
    smc: 'SMC · 结构订单块',
    ote: 'OTE · 黄金回撤',
    vp: 'VP · 量价分布',
  };
  return labels[strategy.toLowerCase()] ?? '其他策略';
}

export function strategyShort(strategy: string): string {
  const labels: Record<string, string> = {
    pb: 'PB',
    ifvg: 'IFVG',
    smc: 'SMC',
    ote: 'OTE',
    vp: 'VP',
  };
  return labels[strategy.toLowerCase()] ?? '其他';
}

export function valuePositionLabel(value: string): string {
  const labels: Record<string, string> = {
    above: '价值区上方',
    below: '价值区下方',
    inside: '价值区内',
  };
  return labels[value] ?? '价值区未知';
}

export function divergenceSideLabel(value: string): string {
  if (value === 'bullish') return '看涨背离';
  if (value === 'bearish') return '看跌背离';
  return 'Delta 背离';
}

export function liquidityBiasLabel(value: string): string {
  const labels: Record<string, string> = {
    above: '流动性偏上方',
    below: '流动性偏下方',
    balanced: '上下流动性均衡',
  };
  return labels[value] ?? '流动性均衡';
}

export function dataSourceLabel(value: string): string {
  const labels: Record<string, string> = {
    auto: '自动探测',
    gate: 'Gate.io 永续',
    binance: 'Binance 永续',
    bybit: 'Bybit 永续',
    synthetic: '合成数据',
    exchange_ticker: '交易所实时行情',
    ccxt: '通用交易所接口',
    gateio: 'Gate.io 永续',
    binanceusdm: 'Binance 永续',
    binance_futures: 'Binance 永续',
    okx: '欧易 OKX 永续',
  };
  return labels[value.toLowerCase()] ?? labels[value] ?? '未知数据源';
}

export function liquidityKindLabel(value: string): string {
  const labels: Record<string, string> = {
    equal_high: '等高点',
    equal_low: '等低点',
    swing_high: '摆动高点',
    swing_low: '摆动低点',
  };
  return labels[value] ?? '其他流动性';
}

export function orderStatusLabel(value: string): string {
  const labels: Record<string, string> = {
    filled: '已成交',
    partial: '部分成交',
    pending: '待成交',
    open: '挂单中',
    cancelled: '已取消',
    rejected: '已拒绝',
    closed: '已平仓',
    canceled: '已取消',
    executed: '已执行',
  };
  return labels[value] ?? '未知状态';
}

export function orderTypeLabel(value: string): string {
  const labels: Record<string, string> = {
    market: '市价单',
    limit: '限价单',
    stop_market: '止损市价单',
    stop_limit: '止损限价单',
  };
  return labels[value] ?? '其他订单类型';
}

export function signalStatusLabel(value: string): {
  label: string;
  tone: 'positive' | 'negative' | 'warning' | 'neutral' | 'info';
} {
  const labels: Record<string, { label: string; tone: 'positive' | 'negative' | 'warning' | 'neutral' | 'info' }> = {
    active: { label: '待触发', tone: 'warning' },
    triggered: { label: '已触发', tone: 'info' },
    tp: { label: '止盈', tone: 'positive' },
    sl: { label: '止损', tone: 'negative' },
    closed: { label: '已平仓', tone: 'neutral' },
    closed_time: { label: '到期平仓', tone: 'neutral' },
    expired: { label: '已过期', tone: 'neutral' },
  };
  return labels[value] ?? { label: '未知状态', tone: 'neutral' };
}

export function structureKindLabel(value: string): string {
  const labels: Record<string, string> = {
    BOS: '结构突破',
    CHoCH: '结构反转',
    bos: '结构突破',
    choch: '结构反转',
  };
  return labels[value] ?? labels[value.toUpperCase()] ?? '其他结构';
}

export function structureSideLabel(value: string): string {
  if (value === 'bullish') return '看涨';
  if (value === 'bearish') return '看跌';
  return '方向未知';
}

export function paperModeLabel(value: string): string {
  if (value === 'live') return '实盘';
  if (value === 'paper') return '模拟';
  return '未知模式';
}

export function parameterLabel(key: string): string {
  const labels: Record<string, string> = {
    min_confidence: '最低置信度',
    min_rr: '最低盈亏比',
    risk_per_trade_pct: '单笔风险',
    ote_start: 'OTE 起点',
    ote_end: 'OTE 终点',
    position_size_multiplier: '仓位倍率',
    stop_atr_multiple: 'ATR 止损倍数',
    take_profit_rr: '目标 R 倍数',
    max_hold_bars: '最长持仓',
    target_rr: '目标盈亏比',
    swing_length: '摆动确认长度',
    equal_level_tolerance_atr: '等高低容差',
    order_block_lookback: '订单块回看长度',
    stop_buffer_atr: 'ATR 止损缓冲',
    break_even_after_r: '保本触发 R 倍数',
    sweep_lookback: '扫流动性回看',
    signal_cooldown_bars: '信号冷却 K 线',
    ote_max_age_bars: 'OTE 最大有效 K 线',
    vp_lookback: '成交量分布回看 K 线',
    vp_bins: '成交量分布价格档数',
    vp_value_area_pct: '价值区成交量占比',
    vp_divergence_min_strength: 'Delta 背离最小强度',
    vp_structure_lookback: 'VP 结构确认回看',
  };
  return labels[key] ?? '其他参数';
}

export function significanceMetricLabel(value: string): string {
  const labels: Record<string, string> = {
    avg_r: '平均 R 倍数',
    total_return_pct: '总收益率',
    sharpe: '夏普比率',
    profit_factor: '盈亏因子',
  };
  return labels[value] ?? '其他指标';
}

export function exitReasonLabel(value: string): string {
  const labels: Record<string, string> = {
    stop: '止损离场',
    stop_loss: '止损离场',
    target: '止盈离场',
    take_profit: '止盈离场',
    trailing_stop: '移动止损离场',
    time_stop: '持仓超时',
    end_of_data: '数据结束平仓',
    signal_reverse: '反向信号平仓',
    liquidation: '触发强平',
    liquidated: '触发强平',
  };
  return labels[value] ?? '其他平仓原因';
}

export function regimeLabel(regime: string): string {
  const labels: Record<string, string> = {
    expansion: '扩张',
    contraction: '收缩',
    trend: '趋势',
    range: '震荡',
    transition: '结构切换',
    high_volatility: '高波动',
  };
  return labels[regime] ?? '未知市场状态';
}

export function trendLabel(trend: string): string {
  if (trend === 'bullish') return '看涨结构';
  if (trend === 'bearish') return '看跌结构';
  return '区间震荡';
}

export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : '发生未知错误';
}

export type LabelTone = 'positive' | 'negative' | 'warning' | 'neutral' | 'info' | 'accent';

export function orderBookBiasLabel(value: string): { label: string; tone: LabelTone } {
  if (value === 'bid_heavy') return { label: '买盘占优', tone: 'positive' };
  if (value === 'ask_heavy') return { label: '卖盘占优', tone: 'negative' };
  if (value === 'balanced') return { label: '买卖均衡', tone: 'neutral' };
  return { label: '盘口未知', tone: 'neutral' };
}

export function bookSideLabel(side: string): string {
  if (side === 'bid') return '买盘';
  if (side === 'ask') return '卖盘';
  return '未知方向';
}

export function bookEventKindLabel(kind: string): string {
  if (kind === 'add') return '挂入';
  if (kind === 'cancel') return '撤单';
  return '挂单变化';
}

export function gexRegimeLabel(regime: string): { label: string; tone: LabelTone } {
  if (regime === 'positive') return { label: '正 Gamma 区', tone: 'info' };
  if (regime === 'negative') return { label: '负 Gamma 区', tone: 'warning' };
  if (regime === 'at_flip') return { label: '翻转位附近', tone: 'neutral' };
  return { label: '翻转位未知', tone: 'neutral' };
}

export function gexMethodLabel(method: string): string {
  const labels: Record<string, string> = {
    repriced: '近月重定价',
    ladder: '近月阶梯',
    repriced_all: '全链重定价',
    ladder_all: '全链阶梯',
    none: '未找到翻转位',
  };
  return labels[method] ?? '翻转位方法未知';
}

export function gexSignLabel(sign: string): string {
  if (sign === 'positive') return '净正 Gamma';
  if (sign === 'negative') return '净负 Gamma';
  if (sign === 'neutral') return 'Gamma 中性';
  return 'Gamma 未知';
}

export function footprintModeLabel(mode: string): string {
  if (mode === 'trades') return '逐笔成交';
  if (mode === 'ohlcv_approx') return 'OHLCV 近似';
  return '足迹模式未知';
}

export function footprintBucketLabel(bucketMs: number | null | undefined): string {
  if (bucketMs == null || !Number.isFinite(bucketMs) || bucketMs <= 0) return '—';
  if (bucketMs < 60_000) return `${Math.round(bucketMs / 1000)} 秒`;
  if (bucketMs % 60_000 === 0) return `${bucketMs / 60_000} 分钟`;
  return `${(bucketMs / 60_000).toFixed(1)} 分钟`;
}
