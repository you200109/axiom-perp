import { useEffect, useState } from 'react';
import {
  Bot,
  Check,
  Clipboard,
  Code2,
  Database,
  ExternalLink,
  Save,
  Server,
  Settings2,
  ShieldAlert,
  SlidersHorizontal,
  Webhook,
} from 'lucide-react';
import { api } from '../api';
import { errorMessage } from '../format';
import type { AppSettings } from '../types';
import {
  Badge,
  Button,
  Card,
  ErrorPanel,
  PanelHeader,
  SkeletonBlock,
  Toggle,
} from '../components/Ui';

interface SettingsProps {
  onSaved: (settings: AppSettings) => void;
}

const PROVIDER_PRESETS = ['auto', 'okx', 'gate', 'binance', 'bybit', 'synthetic'] as const;

type StrategyExtras = {
  enabled_strategies?: string[];
  break_even_after_r?: number;
  pb_credit_trend_alignment?: boolean;
};

const STRATEGY_FAMILY_OPTIONS: Array<{
  id: string;
  label: string;
  hint: string;
}> = [
  { id: 'ifvg', label: 'IFVG 反转', hint: '当前默认启用，与 OTE 组成实证正期望组合。' },
  { id: 'ote', label: 'OTE 黄金回调', hint: '当前正期望核心族（保留启用，唯一稳定正期望）。' },
  {
    id: 'smc',
    label: 'SMC 结构反转（默认暂停）',
    hint: '默认暂停：近期实证在 15m/1h/4h 均为负期望（胜率约 26.5%、avg -0.12R），拖累组合，可手动勾选开启。',
  },
  {
    id: 'pb',
    label: '回踩突破 PB（默认未启用）',
    hint: '当前 pb_credit_trend_alignment=false 时 PB 最高置信度 68 < 最低置信度 70，恒为 0 信号；如开启请同步调低最低置信度或打开 pb_credit_trend_alignment。',
  },
];
const CCXT_ID_PATTERN = /^[a-z0-9][a-z0-9_]{0,63}$/;

const COMMON_CCXT_PROVIDERS = [
  'ccxt:okx',
  'ccxt:binanceusdm',
  'ccxt:gate',
  'ccxt:bybit',
  'ccxt:bitget',
  'ccxt:bingx',
  'ccxt:kucoinfutures',
  'ccxt:mexc',
  'ccxt:htx',
  'ccxt:krakenfutures',
  'ccxt:deribit',
  'ccxt:hyperliquid',
] as const;

function isValidProvider(value: string): boolean {
  const text = value.trim().toLowerCase();
  if ((PROVIDER_PRESETS as readonly string[]).includes(text)) return true;
  if (text.startsWith('ccxt:')) {
    const id = text.slice('ccxt:'.length).trim();
    return CCXT_ID_PATTERN.test(id);
  }
  return false;
}

function formatRr(value: number): string {
  return Number.isInteger(value) ? value.toFixed(1) : String(Number(value.toFixed(4)));
}

/** Normalise draft before validation/save so target_rr never sits below min_rr. */
function alignStrategyRr(draft: AppSettings): { next: AppSettings; notice: string | null } {
  const minRr = draft.strategy.min_rr;
  const rawTarget = draft.strategy.target_rr;
  const targetRr = typeof rawTarget === 'number' ? rawTarget : NaN;
  if (!Number.isFinite(minRr)) return { next: draft, notice: null };
  if (!Number.isFinite(targetRr) || targetRr < minRr) {
    const shown = formatRr(minRr);
    const next: AppSettings = {
      ...draft,
      strategy: { ...draft.strategy, target_rr: minRr },
    };
    return {
      next,
      notice: `目标盈亏比已自动调整为最低盈亏比 ${shown}，避免信号被全部过滤`,
    };
  }
  return { next: draft, notice: null };
}

function describeProvider(provider: string): string {
  const text = provider.trim().toLowerCase();
  switch (text) {
    case 'auto':
      return '自动按可用性与当前交易场所优先选择行情源（Gate/欧易优先，避免先等超时源）。';
    case 'gate':
      return '芝麻 Gate.io 公共永续 REST（本机直连稳定，推荐；ticker 与未收盘 K 线均为实时）。';
    case 'okx':
      return '欧易 OKX 公共永续行情（走 OKX 官方/镜像行情域名，由 OKX_BASE_URL 控制）。';
    case 'binance':
      return 'Binance USDⓈ-M 永续公共 REST（本机直连 api/fapi.binance.com 可能超时）。';
    case 'bybit':
      return 'Bybit 线性永续公共 REST（本机直连 api.bybit.com 可能超时）。';
    case 'synthetic':
      return '离线合成行情，仅用于离线演示与流程测试，不代表真实市场。';
    default:
      if (text.startsWith('ccxt:')) {
        return `通过 ccxt 接入交易所「${text.slice(5)}」的合约行情（K 线、ticker、未收盘 K 线均走该所）。`;
      }
      return '支持 auto、okx、gate、binance、bybit、synthetic 或 ccxt:<交易所名>。';
  }
}

function NumberInput({
  label,
  value,
  onChange,
  min,
  max,
  step,
  hint,
  suffix,
}: {
  label: string;
  value: number;
  onChange: (value: number) => void;
  min?: number;
  max?: number;
  step?: number;
  hint?: string;
  suffix?: string;
}) {
  const [raw, setRaw] = useState(() => (Number.isFinite(value) ? String(value) : ''));

  useEffect(() => {
    if (!Number.isFinite(value)) return;
    const parsed = raw.trim() === '' ? NaN : Number(raw);
    if (!Number.isFinite(parsed) || parsed !== value) setRaw(String(value));
    // Keep user-typed invalid text until the parent supplies a different valid value.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value]);

  return (
    <label className="form-field">
      <span>{label}</span>
      <div className="input-wrap">
        <input
          type="number"
          value={raw}
          min={min}
          max={max}
          step={step ?? 0.01}
          onChange={(event) => {
            const nextRaw = event.target.value;
            setRaw(nextRaw);
            onChange(nextRaw.trim() === '' ? NaN : Number(nextRaw));
          }}
        />
        {suffix && <i>{suffix}</i>}
      </div>
      {hint && <small>{hint}</small>}
    </label>
  );
}

function validateSettings(draft: AppSettings): string[] {
  const errors: string[] = [];
  const finite = (value: number, label: string): value is number => {
    if (!Number.isFinite(value)) {
      errors.push(`${label}必须是有效数字`);
      return false;
    }
    return true;
  };
  const range = (value: number, min: number, max: number, label: string, integer = false) => {
    if (!finite(value, label)) return;
    if (integer && !Number.isInteger(value)) {
      errors.push(`${label}必须是整数`);
      return;
    }
    if (value < min || value > max) errors.push(`${label}必须在 ${min} 到 ${max} 之间`);
  };

  const { trading, strategy, execution, data } = draft;
  if (trading.symbols.length === 0) errors.push('交易标的列表不能为空');
  if (!trading.symbols.includes(trading.default_symbol)) errors.push('默认标的必须包含在交易标的列表中');
  if (!['5m', '15m', '1h', '4h'].includes(trading.timeframe)) errors.push('默认周期不在支持范围内');
  range(trading.risk_per_trade_pct, 0.01, 100, '单笔风险比例');
  range(trading.max_leverage, 10, 100, '最大杠杆');
  range(trading.leverage_min, 10, 100, '最小杠杆档位');
  range(trading.leverage_max, 10, 100, '最大杠杆档位');
  if (
    Number.isFinite(trading.leverage_min)
    && Number.isFinite(trading.leverage_max)
    && trading.leverage_min > trading.leverage_max
  ) {
    errors.push('最小杠杆档位不能大于最大杠杆档位');
  }
  if (
    Number.isFinite(trading.max_leverage)
    && Number.isFinite(trading.leverage_min)
    && Number.isFinite(trading.leverage_max)
    && trading.leverage_min <= trading.leverage_max
    && (trading.max_leverage < trading.leverage_min || trading.max_leverage > trading.leverage_max)
  ) {
    errors.push('最大杠杆必须在最小杠杆档位与最大杠杆档位之间');
  }
  if (!['cross', 'isolated'].includes(trading.margin_mode)) {
    errors.push('保证金模式只支持全仓（cross）或逐仓（isolated）');
  }
  range(trading.max_drawdown_pct, 1, 90, '最大回撤上限');
  range(trading.daily_loss_limit_pct, 0.5, 20, '单日亏损上限');
  range(trading.max_open_positions, 1, 20, '最大同时持仓', true);

  range(strategy.min_confidence, 0, 100, '最低信号置信度');
  range(strategy.min_rr, 0.5, 10, '最低盈亏比');
  if (strategy.target_rr !== undefined) {
    range(strategy.target_rr, 0.1, 20, '目标盈亏比');
  }
  if (
    Number.isFinite(strategy.min_rr)
    && typeof strategy.target_rr === 'number'
    && Number.isFinite(strategy.target_rr)
    && strategy.target_rr < strategy.min_rr
  ) {
    errors.push('目标盈亏比不能小于最低盈亏比');
  }
  range(strategy.swing_length, 1, 50, '摆动左右确认长度', true);
  range(strategy.equal_level_tolerance_atr, 0.01, 1, '等高低容差');
  range(strategy.order_block_lookback, 5, 200, '订单块回看长度', true);
  range(strategy.ote_start, 0.1, 0.95, '黄金回撤区起点');
  range(strategy.ote_end, 0.1, 0.99, '黄金回撤区终点');
  if (
    Number.isFinite(strategy.ote_start)
    && Number.isFinite(strategy.ote_end)
    && strategy.ote_start >= strategy.ote_end
  ) {
    errors.push('黄金回撤区起点必须小于终点');
  }
  range(strategy.trailing_stop_atr, 0, 20, 'ATR 移动止盈倍数');

  if (!['paper', 'live'].includes(execution.mode)) errors.push('执行模式只能是模拟交易或实盘交易');
  if (!['okx', 'gate', 'binanceusdm', 'bybit'].includes(execution.exchange)) {
    errors.push('目标交易所只支持欧易 OKX、Gate.io、Binance USDⓈ-M 或 Bybit');
  }
  if (finite(execution.starting_equity, '模拟初始权益') && execution.starting_equity <= 0) {
    errors.push('模拟初始权益必须大于 0');
  }
  range(execution.fee_bps, 0, 100, '手续费（单边）');
  range(execution.slippage_bps, 0, 200, '滑点（单边）');
  range(execution.funding_rate_bps, -100, 100, '资金费率（每周期）');

  if (!isValidProvider(data.provider)) {
    errors.push('首选数据提供方不在支持范围内（可选 auto / okx / gate / binance / bybit / synthetic 或 ccxt:<交易所名>，如 ccxt:okx、ccxt:bitget）');
  }
  return errors;
}

export function Settings({ onSaved }: SettingsProps) {
  const [saved, setSaved] = useState<AppSettings | null>(null);
  const [draft, setDraft] = useState<AppSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [rrNotice, setRrNotice] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const load = () => {
    setLoading(true);
    setError(null);
    setRrNotice(null);
    api
      .settings()
      .then((settings) => {
        const aligned = alignStrategyRr(settings);
        setSaved(aligned.next);
        setDraft(structuredClone(aligned.next));
        setRrNotice(aligned.notice);
      })
      .catch((reason: unknown) => setError(errorMessage(reason)))
      .finally(() => setLoading(false));
  };

  useEffect(load, []);

  const mutateTrading = <K extends keyof AppSettings['trading']>(
    key: K,
    value: AppSettings['trading'][K],
  ) => setDraft((current) => (current ? { ...current, trading: { ...current.trading, [key]: value } } : current));

  const mutateStrategy = <K extends keyof AppSettings['strategy']>(
    key: K,
    value: AppSettings['strategy'][K],
  ) =>
    setDraft((current) => {
      if (!current) return current;
      const strategy = { ...current.strategy, [key]: value };
      let next = { ...current, strategy };
      if (key === 'min_rr' || key === 'target_rr') {
        const aligned = alignStrategyRr(next);
        next = aligned.next;
        if (aligned.notice) setRrNotice(aligned.notice);
      }
      return next;
    });

  const updateStrategyExtra = (patch: Partial<StrategyExtras>) =>
    setDraft((current) => {
      if (!current) return current;
      const nextStrategy = { ...current.strategy, ...patch };
      return { ...current, strategy: nextStrategy };
    });

  const toggleStrategyFamily = (family: string, enabled: boolean) => {
    const currentEnabled =
      (draft?.strategy as StrategyExtras | undefined)?.enabled_strategies ?? [];
    const merged = enabled
      ? Array.from(new Set([...currentEnabled, family]))
      : currentEnabled.filter((item) => item !== family);
    updateStrategyExtra({ enabled_strategies: merged });
  };

  const mutateExecution = <K extends keyof AppSettings['execution']>(
    key: K,
    value: AppSettings['execution'][K],
  ) => setDraft((current) => (current ? { ...current, execution: { ...current.execution, [key]: value } } : current));

  const mutateData = <K extends keyof AppSettings['data']>(
    key: K,
    value: AppSettings['data'][K],
  ) => setDraft((current) => (current ? { ...current, data: { ...current.data, [key]: value } } : current));

  const dirty = saved != null && draft != null && JSON.stringify(saved) !== JSON.stringify(draft);

  const save = () => {
    if (!draft) return;
    const aligned = alignStrategyRr(draft);
    const toSubmit = {
      ...aligned.next,
      data: { ...aligned.next.data, provider: aligned.next.data.provider.trim().toLowerCase() },
    };
    if (aligned.notice) setRrNotice(aligned.notice);
    const validationErrors = validateSettings(toSubmit);
    if (validationErrors.length > 0) {
      setMessage(null);
      setError(`设置校验失败：${validationErrors.join('；')}。请修正后再保存。`);
      return;
    }
    setSaving(true);
    setError(null);
    setMessage(null);
    api
      .saveSettings(toSubmit)
      .then((next) => {
        const result = alignStrategyRr(next);
        setSaved(result.next);
        setDraft(structuredClone(result.next));
        if (result.notice) setRrNotice(result.notice);
        onSaved(result.next);
        setMessage('设置已保存并立即生效。');
        window.setTimeout(() => setMessage(null), 3500);
      })
      .catch((reason: unknown) => setError(errorMessage(reason)))
      .finally(() => setSaving(false));
  };

  const webhookUrl =
    typeof window !== 'undefined' ? `${window.location.origin}/api/tv/webhook` : '/api/tv/webhook';

  const copyWebhook = async () => {
    try {
      await navigator.clipboard.writeText(webhookUrl);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      setError('复制失败，请手动选择并复制 Webhook 地址。');
    }
  };

  if (error && !draft) {
    return (
      <div className="page">
        <ErrorPanel message={error} onRetry={load} title="系统设置加载失败" />
      </div>
    );
  }

  if (!draft || loading) {
    return (
      <div className="page">
        <div className="page-heading">
          <div>
            <div className="eyebrow">系统配置</div>
            <h1>系统设置</h1>
            <p>正在加载交易、策略、执行与数据源配置。</p>
          </div>
        </div>
        <SkeletonBlock height={320} />
        <SkeletonBlock height={320} />
      </div>
    );
  }

  return (
    <div className="page settings-page">
      <div className="page-heading">
        <div>
          <div className="eyebrow">系统配置</div>
          <h1>系统设置</h1>
          <p>配置交易约束、结构策略参数、执行成本模型与数据源行为</p>
        </div>
        <div className="heading-actions">
          {dirty && <Badge tone="warning" dot>有未保存更改</Badge>}
          <Button variant="primary" onClick={save} loading={saving} disabled={!dirty}>
            <Save size={15} />
            {saving ? '正在保存…' : '保存并应用'}
          </Button>
        </div>
      </div>

      {message && (
        <div className="success-banner" role="status">
          <Check size={16} />
          {message}
        </div>
      )}

      {error && (
        <div className="inline-warning error">
          <ShieldAlert size={15} />
          {error}
        </div>
      )}

      <div className="settings-grid">
        <Card>
          <PanelHeader
            eyebrow="交易与风控"
            title="交易与风险"
            subtitle="这些约束会同时作用于回测、优化与模拟引擎"
            actions={<span className="section-icon"><ShieldAlert size={17} /></span>}
          />
          <div className="form-grid two">
            <label className="form-field span-2">
              <span>默认标的</span>
              <select
                value={draft.trading.default_symbol}
                onChange={(event) => mutateTrading('default_symbol', event.target.value)}
              >
                {draft.trading.symbols.map((item) => (
                  <option key={item} value={item}>{item}</option>
                ))}
              </select>
              <small>工作台与回测页面的初始合约标的。</small>
            </label>
            <label className="form-field">
              <span>默认周期</span>
              <select
                value={draft.trading.timeframe}
                onChange={(event) => mutateTrading('timeframe', event.target.value)}
              >
                {['5m', '15m', '1h', '4h'].map((item) => (
                  <option key={item} value={item}>{item}</option>
                ))}
              </select>
            </label>
            <NumberInput
              label="单笔风险比例"
              value={draft.trading.risk_per_trade_pct}
              onChange={(value) => mutateTrading('risk_per_trade_pct', value)}
              min={0.01}
              max={100}
              step={0.05}
              suffix="%"
              hint="按止损距离与账户权益计算仓位。"
            />
            <NumberInput
              label="最大杠杆（风险上限）"
              value={draft.trading.max_leverage}
              onChange={(value) => mutateTrading('max_leverage', value)}
              min={10}
              max={100}
              step={1}
              suffix="x"
              hint="名义价值 ≤ 权益 × 该值，等价于止损距离 ≥ 单笔风险 ÷ 该值。"
            />
            <NumberInput
              label="最小杠杆档位"
              value={draft.trading.leverage_min}
              onChange={(value) => mutateTrading('leverage_min', value)}
              min={10}
              max={100}
              step={1}
              suffix="x"
            />
            <NumberInput
              label="最大杠杆档位"
              value={draft.trading.leverage_max}
              onChange={(value) => mutateTrading('leverage_max', value)}
              min={10}
              max={100}
              step={1}
              suffix="x"
              hint="允许使用的杠杆区间为 10x–100x。"
            />
            <label className="form-field">
              <span>保证金模式</span>
              <select
                value={draft.trading.margin_mode}
                onChange={(event) => mutateTrading('margin_mode', event.target.value)}
              >
                <option value="cross">全仓（cross）</option>
                <option value="isolated">逐仓（isolated）</option>
              </select>
              <small>全仓时整个账户权益共同承担强平风险。</small>
            </label>
            <NumberInput
              label="最大回撤上限"
              value={draft.trading.max_drawdown_pct}
              onChange={(value) => mutateTrading('max_drawdown_pct', value)}
              min={1}
              max={90}
              step={1}
              suffix="%"
            />
            <NumberInput
              label="单日亏损上限"
              value={draft.trading.daily_loss_limit_pct}
              onChange={(value) => mutateTrading('daily_loss_limit_pct', value)}
              min={0.5}
              max={20}
              step={0.5}
              suffix="%"
            />
            <NumberInput
              label="最大同时持仓"
              value={draft.trading.max_open_positions}
              onChange={(value) => mutateTrading('max_open_positions', Math.round(value))}
              min={1}
              max={20}
              step={1}
              suffix="个"
            />
          </div>
        </Card>

        <Card>
          <PanelHeader
            eyebrow="SMC 策略"
            title="结构策略参数"
            subtitle="控制信号质量、摆动确认与黄金回撤区间"
            actions={<span className="section-icon"><SlidersHorizontal size={17} /></span>}
          />
          <div className="form-grid two">
            <NumberInput
              label="最低信号置信度"
              value={draft.strategy.min_confidence}
              onChange={(value) => mutateStrategy('min_confidence', value)}
              min={0}
              max={100}
              step={1}
              suffix="分"
              hint="低于该分数的共振信号将被过滤。"
            />
            <NumberInput
              label="最低盈亏比"
              value={draft.strategy.min_rr}
              onChange={(value) => mutateStrategy('min_rr', value)}
              min={0.5}
              max={10}
              step={0.1}
              suffix="R"
              hint="按入场、止损与止盈距离计算；调高时目标盈亏比会自动对齐。"
            />
            <NumberInput
              label="目标盈亏比"
              value={draft.strategy.target_rr ?? draft.strategy.min_rr}
              onChange={(value) => mutateStrategy('target_rr', value)}
              min={0.1}
              max={20}
              step={0.1}
              suffix="R"
              hint="止盈目标盈亏比；若低于最低盈亏比会自动对齐，防止信号被全部过滤。"
            />
            {rrNotice && (
              <div className="inline-warning span-2" role="status">
                <ShieldAlert size={15} />
                {rrNotice}
              </div>
            )}
            <NumberInput
              label="摆动左右确认长度"
              value={draft.strategy.swing_length}
              onChange={(value) => mutateStrategy('swing_length', Math.round(value))}
              min={1}
              max={50}
              step={1}
              suffix="根"
              hint="越大结构越稳定，信号越少。"
            />
            <NumberInput
              label="等高低容差"
              value={draft.strategy.equal_level_tolerance_atr}
              onChange={(value) => mutateStrategy('equal_level_tolerance_atr', value)}
              min={0.01}
              max={1}
              step={0.01}
              suffix="ATR"
            />
            <NumberInput
              label="订单块回看长度"
              value={draft.strategy.order_block_lookback}
              onChange={(value) => mutateStrategy('order_block_lookback', Math.round(value))}
              min={5}
              max={200}
              step={1}
              suffix="根"
            />
            <div className="form-field">
              <span>黄金回撤区（OTE）</span>
              <div className="range-inputs">
                <div className="input-wrap">
                  <input
                    type="number"
                    aria-label="黄金回撤区起点"
                    value={draft.strategy.ote_start}
                    min={0.1}
                    max={0.95}
                    step={0.005}
                    onChange={(event) => mutateStrategy('ote_start', Number(event.target.value))}
                  />
                </div>
                <span>至</span>
                <div className="input-wrap">
                  <input
                    type="number"
                    aria-label="黄金回撤区终点"
                    value={draft.strategy.ote_end}
                    min={0.1}
                    max={0.99}
                    step={0.005}
                    onChange={(event) => mutateStrategy('ote_end', Number(event.target.value))}
                  />
                </div>
              </div>
              <small>标准黄金回撤区为 0.618 – 0.790 的结构回撤。</small>
            </div>
            <NumberInput
              label="ATR 移动止盈止损倍数"
              value={draft.strategy.trailing_stop_atr}
              onChange={(value) => mutateStrategy('trailing_stop_atr', value)}
              min={0}
              max={20}
              step={0.1}
              suffix="ATR"
              hint=">0 时用入场 K 线 ATR × 倍数从最优价回撤追踪止损；0 关闭。默认 3.0。"
            />
            <NumberInput
              label="保本触发阈值（R）"
              value={(draft.strategy as StrategyExtras).break_even_after_r ?? 1.0}
              onChange={(value) => updateStrategyExtra({ break_even_after_r: value })}
              min={0}
              max={20}
              step={0.5}
              suffix="R"
              hint="浮盈达到该 R 倍数后把止损推到入场价；0 表示关闭保本。默认 2.0（避免过早推保本砍胜率）。"
            />
            <div className="form-field span-2">
              <span>启用策略族（默认启用 IFVG + OTE）</span>
              <div className="strategy-family-grid">
                {STRATEGY_FAMILY_OPTIONS.map((item) => {
                  const enabledList = (draft.strategy as StrategyExtras).enabled_strategies ?? [];
                  const isChecked = enabledList.includes(item.id);
                  return (
                    <Toggle
                      key={item.id}
                      checked={isChecked}
                      onChange={(checked) => toggleStrategyFamily(item.id, checked)}
                      label={item.label}
                      description={item.hint}
                    />
                  );
                })}
              </div>
              <small>
                当前默认策略族：OTE 为当前正期望核心族（保留启用）；SMC 默认暂停（15m/1h/4h 实测均为负期望）；PB 默认未启用（当前 pb_credit_trend_alignment=false 时最高置信度 68 低于最低置信度 70，不产生信号）。SMC / PB 均可手动勾选开启，保存后立即生效并写入 settings.json（保存其它设置时也会原样保留当前 enabled_strategies 勾选状态）。建议至少启用一族，全不勾将不产生策略信号。
              </small>
              {((draft.strategy as StrategyExtras).enabled_strategies ?? []).length === 0 && (
                <small className="tone-negative">当前未勾选任何策略族，保存后将不会产生策略信号。</small>
              )}
            </div>
            <div className="span-2">
              <Toggle
                checked={Boolean((draft.strategy as StrategyExtras).pb_credit_trend_alignment)}
                onChange={(value) => updateStrategyExtra({ pb_credit_trend_alignment: value })}
                label="PB 计入趋势对齐置信度（pb_credit_trend_alignment）"
                description="默认关闭时 PB 最高置信度为 68，低于最低置信度 70 不会产生信号；开启后 PB 才有望达到置信度门槛（仍需通过策略闸门评估）。"
              />
            </div>
          </div>
        </Card>

        <Card>
          <PanelHeader
            eyebrow="执行模型"
            title="执行与成本"
            subtitle="回测与模拟撮合统一使用的成交成本假设"
            actions={<span className="section-icon"><Settings2 size={17} /></span>}
          />
          <div className="form-grid two">
            <label className="form-field">
              <span>执行模式</span>
              <select
                value={draft.execution.mode}
                onChange={(event) => mutateExecution('mode', event.target.value)}
              >
                <option value="paper">模拟交易</option>
                <option value="live">实盘交易（需显式启用）</option>
              </select>
            </label>
            <label className="form-field">
              <span>目标交易所</span>
              <select
                value={draft.execution.exchange}
                onChange={(event) => mutateExecution('exchange', event.target.value)}
              >
                <option value="okx">欧易 OKX 永续（SWAP）</option>
                <option value="gate">Gate.io 永续</option>
                <option value="binanceusdm">Binance USDⓈ-M</option>
                <option value="bybit">Bybit 线性永续</option>
              </select>
            </label>
            <NumberInput
              label="模拟初始权益"
              value={draft.execution.starting_equity}
              onChange={(value) => mutateExecution('starting_equity', value)}
              min={100}
              max={100000000}
              step={100}
              suffix="USDT"
            />
            <NumberInput
              label="手续费（单边）"
              value={draft.execution.fee_bps}
              onChange={(value) => mutateExecution('fee_bps', value)}
              min={0}
              max={100}
              step={0.5}
              suffix="基点"
            />
            <NumberInput
              label="滑点（单边）"
              value={draft.execution.slippage_bps}
              onChange={(value) => mutateExecution('slippage_bps', value)}
              min={0}
              max={200}
              step={0.5}
              suffix="基点"
            />
            <NumberInput
              label="资金费率（每周期）"
              value={draft.execution.funding_rate_bps}
              onChange={(value) => mutateExecution('funding_rate_bps', value)}
              min={-100}
              max={100}
              step={0.1}
              suffix="基点"
            />
            <div className="span-2">
              <Toggle
                checked={draft.execution.live_trading_enabled}
                onChange={(value) => mutateExecution('live_trading_enabled', value)}
                label="启用实盘交易开关"
                description="默认强制关闭。即使开启，后端仍要求 API 密钥、独立实盘模式和二次确认，模拟与回测不会向交易所发单。"
              />
            </div>
          </div>
        </Card>

        <Card>
          <PanelHeader
            eyebrow="行情数据"
            title="行情数据源"
            subtitle="公共行情无需 API Key；网络不可用时控制降级行为"
            actions={<span className="section-icon"><Database size={17} /></span>}
          />
          <div className="form-grid two">
            <label className="form-field">
              <span>快捷选择数据源</span>
              <select
                value={
                  PROVIDER_PRESETS.includes(draft.data.provider as (typeof PROVIDER_PRESETS)[number])
                    ? draft.data.provider
                    : '__custom__'
                }
                onChange={(event) => {
                  const value = event.target.value;
                  if (value === '__custom__') return;
                  mutateData('provider', value);
                }}
              >
                <option value="gate">Gate.io 芝麻公共永续（当前默认，推荐）</option>
                <option value="auto">自动（按可用性 + 当前交易场所优先）</option>
                <option value="okx">欧易 OKX 公共永续（SWAP）</option>
                <option value="binance">Binance 公共永续（直连可能超时）</option>
                <option value="bybit">Bybit 公共永续（直连可能超时）</option>
                <option value="synthetic">离线合成行情</option>
                <option value="__custom__">自定义 / ccxt 交易所（在下方输入或选择）</option>
              </select>
              <small>选择后填入下方输入框；保存后对所有页面统一生效。</small>
            </label>
            <label className="form-field">
              <span>首选数据提供方（可自由输入 ccxt:&lt;交易所名&gt;）</span>
              <input
                type="text"
                list="axiom-data-provider-options"
                value={draft.data.provider}
                placeholder="例如 gate、auto、ccxt:okx、ccxt:bitget"
                onChange={(event) => mutateData('provider', event.target.value)}
              />
              <datalist id="axiom-data-provider-options">
                {PROVIDER_PRESETS.map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
                {COMMON_CCXT_PROVIDERS.map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
              </datalist>
              <small>{describeProvider(draft.data.provider)}</small>
            </label>
            <div className="data-source-note span-2">
              <Server size={15} />
              <p>
                切换数据源保存后立即作用于行情、回测与模拟盘（后端自动重建行情链并清空旧缓存）。
                <code>okx</code> 走官方/配置的 OKX 行情域名；Binance / Bybit 直连在本机可能超时；
                <code>ccxt:&lt;交易所名&gt;</code> 可接任意 ccxt 支持的合约交易所（如 <code>ccxt:bitget</code>、<code>ccxt:bingx</code>、<code>ccxt:binanceusdm</code>）。
              </p>
            </div>
            <div className="span-2">
              <Toggle
                checked={draft.data.fallback_synthetic}
                onChange={(value) => mutateData('fallback_synthetic', value)}
                label="允许离线合成行情降级"
                description="开启后，外部行情请求失败时会生成可复现的合成 K 线并明确标注“合成数据”；关闭则直接报告行情错误。"
              />
            </div>
          </div>
          <div className="data-source-note">
            <Server size={15} />
            <p>
              研究结论应来自真实市场数据。合成行情只用于离线演示与流程测试，不应作为参数选择或策略上线的依据。
            </p>
          </div>
        </Card>

        <Card className="webhook-card span-2">
          <PanelHeader
            eyebrow="TradingView 告警桥"
            title="TradingView 告警接入"
            subtitle="将 TradingView Pine Script 的结构事件或指标告警推送到本系统"
            actions={<span className="section-icon"><Webhook size={17} /></span>}
          />
          <div className="webhook-layout">
            <div>
              <label className="form-field">
                <span>Webhook 接收地址</span>
                <div className="copy-input">
                  <code>{webhookUrl}</code>
                  <Button size="sm" onClick={copyWebhook}>
                    {copied ? <Check size={13} /> : <Clipboard size={13} />}
                    {copied ? '已复制' : '复制'}
                  </Button>
                </div>
              </label>
              <div className="webhook-note">
                <Bot size={15} />
                <p>
                  若通过 Vite 开发服务器访问，请粘贴后端实际地址（默认
                  <code>http://127.0.0.1:8000/api/tv/webhook</code>）。生产环境应由反向代理统一暴露 HTTPS。
                </p>
              </div>
            </div>
            <div className="code-card">
              <div className="code-card-head">
                <span><Code2 size={14} /> alertmessage JSON 模板</span>
                <a href="https://www.tradingview.com/support/solutions/43000529348-about-webhooks/" target="_blank" rel="noreferrer">
                  TradingView 文档 <ExternalLink size={11} />
                </a>
              </div>
              <pre>{`{
  "symbol": "{{ticker}}",
  "timeframe": "{{interval}}",
  "event": "BOS",
  "side": "long",
  "price": {{close}},
  "time": "{{timenow}}",
  "secret": "YOUR_WEBHOOK_SECRET"
}`}</pre>
            </div>
          </div>
          <ol className="webhook-steps">
            <li><span>1</span>在 TradingView 图表创建 Pine Script 告警，条件选择结构突破、FVG 或自定义指标事件。</li>
            <li><span>2</span>在告警通知中启用 Webhook URL，并粘贴上方地址；TradingView 要求公网 HTTPS 地址。</li>
            <li><span>3</span>将上述 JSON 模板填入告警消息，按事件类型修改 <code>event</code> 与 <code>side</code>。</li>
            <li><span>4</span>在服务端环境变量 <code>WEBHOOK_SECRET</code> 中配置共享密钥，系统校验后才会记录事件。</li>
          </ol>
        </Card>
      </div>

      <div className="settings-footer">
        <div>
          <Badge tone="info">AXIOM PERP</Badge>
          <span>配置变更会先在前端完整校验，再由后端模型校验并持久化；非法值会被拒绝并提示具体原因。</span>
        </div>
        <Button variant="primary" onClick={save} loading={saving} disabled={!dirty}>
          <Save size={15} />
          {saving ? '正在保存…' : '保存并应用'}
        </Button>
      </div>
    </div>
  );
}
