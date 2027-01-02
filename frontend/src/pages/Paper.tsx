import { useEffect, useRef, useState } from 'react';
import {
  Activity,
  CircleDollarSign,
  Clock3,
  Eye,
  Layers3,
  PauseCircle,
  PlayCircle,
  Power,
  RadioTower,
  RotateCcw,
  ShieldAlert,
  TrendingDown,
  TrendingUp,
  WalletCards,
} from 'lucide-react';
import { api } from '../api';
import {
  errorMessage,
  exitReasonLabel,
  formatCurrency,
  formatDateTime,
  formatPrice,
  formatSigned,
  formatTime,
  orderStatusLabel,
  orderTypeLabel,
  paperModeLabel,
  pnlTone,
  strategyShort,
} from '../format';
import type { AppSettings, PaperState } from '../types';
import {
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorPanel,
  MetricCard,
  PanelHeader,
  ProgressBar,
  SkeletonBlock,
} from '../components/Ui';

interface PaperProps {
  settings: AppSettings | null;
  refreshToken: number;
  /** Chart selection: the paper desk follows it (one market at a time). */
  symbol?: string;
  timeframe?: string;
}

type ActivityTab = 'orders' | 'trades';

function numberField(record: Record<string, unknown>, ...keys: string[]): number | null {
  for (const key of keys) {
    const value = record[key];
    if (typeof value === 'number' && Number.isFinite(value)) return value;
    if (typeof value === 'string' && value.trim() !== '' && Number.isFinite(Number(value))) return Number(value);
  }
  return null;
}

function stringField(record: Record<string, unknown>, ...keys: string[]): string {
  for (const key of keys) {
    const value = record[key];
    if (typeof value === 'string' && value.trim() !== '') return value;
  }
  return '—';
}

export function Paper({ settings, refreshToken, symbol, timeframe }: PaperProps) {
  const [state, setState] = useState<PaperState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [activityTab, setActivityTab] = useState<ActivityTab>('orders');
  const [reload, setReload] = useState(0);
  const requestRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    const load = () => {
      api
        .paper(symbol && timeframe ? { symbol, timeframe } : undefined)
        .then((next) => {
          if (cancelled) return;
          setState(next);
          setError(null);
        })
        .catch((reason: unknown) => {
          if (!cancelled) setError(errorMessage(reason));
        });
    };
    load();
    const timer = window.setInterval(load, 10_000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [refreshToken, reload, symbol, timeframe]);

  const perform = (action: 'start' | 'stop' | 'reset') => {
    if (action === 'reset' && !window.confirm('确认重置模拟账户？当前持仓、订单和成交记录将被清空。')) {
      return;
    }
    setBusy(action);
    setError(null);
    const requestId = requestRef.current + 1;
    requestRef.current = requestId;
    const market = symbol && timeframe ? { symbol, timeframe } : undefined;
    const request = action === 'start' ? api.paperStart(market) : action === 'stop' ? api.paperStop() : api.paperReset();
    request
      .then((next) => {
        if (mountedRef.current && requestId === requestRef.current) setState(next);
      })
      .catch((reason: unknown) => {
        if (mountedRef.current && requestId === requestRef.current) setError(errorMessage(reason));
      })
      .finally(() => {
        if (mountedRef.current && requestId === requestRef.current) setBusy(null);
      });
  };

  if (error && !state) {
    return (
      <div className="page">
        <ErrorPanel message={error} title="模拟交易账户暂不可用" onRetry={() => setReload((value) => value + 1)} />
      </div>
    );
  }

  if (!state) {
    return (
      <div className="page">
        <div className="page-heading">
          <div>
            <div className="eyebrow">执行沙盒</div>
            <h1>模拟交易</h1>
            <p>正在读取模拟账户与风控状态。</p>
          </div>
        </div>
        <div className="stats-grid">
          {Array.from({ length: 6 }).map((_, index) => (
            <SkeletonBlock key={index} height={112} />
          ))}
        </div>
        <SkeletonBlock height={360} />
      </div>
    );
  }

  const risk = state.risk;
  const dailyLimit = risk.daily_loss_limit_pct || settings?.trading.daily_loss_limit_pct || 2;
  const maxDrawdown = settings?.trading.max_drawdown_pct ?? 15;
  const equityBase = Math.max(1, state.equity || settings?.execution.starting_equity || 10000);
  const dailyLossBudget = (equityBase * dailyLimit) / 100;
  const dailyLossUsed = risk.daily_pnl < 0 ? Math.abs(risk.daily_pnl) : 0;
  const dailyUsage = Math.min(100, (dailyLossUsed / Math.max(1, dailyLossBudget)) * 100);
  const drawdownUsage = Math.min(100, (risk.drawdown_pct / Math.max(0.01, maxDrawdown)) * 100);
  const exposure = Math.max(0, risk.exposure_pct);
  const orders = state.orders ?? [];
  const trades = state.trades ?? [];
  const positions = state.positions ?? [];
  const totalPnl = state.equity - (settings?.execution.starting_equity ?? state.balance);

  return (
    <div className="page">
      <div className="page-heading">
        <div>
          <div className="eyebrow">执行沙盒</div>
          <h1>模拟交易</h1>
          <p>实时结构信号驱动 · 模拟撮合与独立风控账本 · 最近同步 {formatTime(state.updated_at, false)}</p>
        </div>
        <div className="heading-actions">
          <Badge tone={state.running ? 'positive' : 'neutral'} dot>
            {state.running ? '模拟引擎运行中' : '模拟引擎已停止'}
          </Badge>
          {state.running ? (
            <Button variant="danger" onClick={() => perform('stop')} loading={busy === 'stop'}>
              <PauseCircle size={15} />
              停止引擎
            </Button>
          ) : (
            <Button variant="primary" onClick={() => perform('start')} loading={busy === 'start'}>
              <PlayCircle size={15} />
              启动模拟引擎
            </Button>
          )}
          <Button variant="ghost" onClick={() => perform('reset')} loading={busy === 'reset'}>
            <RotateCcw size={14} />
            重置账户
          </Button>
        </div>
      </div>

      {error && (
        <div className="inline-warning error">
          <ShieldAlert size={15} />
          {error}
          <button type="button" onClick={() => setReload((value) => value + 1)}>刷新</button>
        </div>
      )}

      <div className="engine-strip">
        <div className={`engine-pulse ${state.running ? 'active' : ''}`}><RadioTower size={18} /></div>
        <div>
          <strong>{state.running ? '引擎在线 · 等待下一根 K 线收盘' : '引擎离线 · 账户数据已保留'}</strong>
          <span>
            模式 {paperModeLabel(state.mode)} · 仅模拟撮合，不向交易所发送任何真实订单
          </span>
        </div>
        <div className="engine-strip-meta">
          <span>{state.symbol ?? '—'} · {state.timeframe ?? '—'}</span>
          <span>最后轮询</span>
          <b>{formatDateTime(state.last_tick_at ?? state.updated_at)}</b>
        </div>
      </div>

      {(state.warnings ?? []).map((warning) => (
        <div className="inline-warning error" role="alert" key={warning}>
          <ShieldAlert size={15} />
          <span>{warning}</span>
        </div>
      ))}

      {state.last_bar && (
        <Card className="paper-guide">
          <div className="paper-guide-icon"><Eye size={18} /></div>
          <div>
            <strong>最近一根已收盘 K 线（{formatDateTime(state.last_bar.time)}）</strong>
            <span>
              引擎信号 {state.last_bar.signals} 个 · 排队 {state.last_bar.passed} 个
              {state.last_bar.best
                ? ` · 最佳 ${state.last_bar.best.strategy} ${state.last_bar.best.side} 置信度 ${state.last_bar.best.confidence} RR ${state.last_bar.best.rr}`
                : ' · 本根没有任何候选通过引擎门槛'}
            </span>
            <span>
              门槛：置信度 ≥ {state.gate?.min_confidence ?? '—'} · RR ≥ {state.gate?.min_rr ?? '—'}
              （止盈固定 {state.gate?.target_rr ?? '—'}R）· 策略 {state.gate?.enabled_strategies?.join(' / ') ?? '—'}
              · 待成交信号 {state.pending_signals?.length ?? 0} 个
            </span>
          </div>
          <div className="paper-guide-foot">
            最近 {state.recent_bars?.length ?? 0} 根合计：
            {(() => {
              const bars = state.recent_bars ?? [];
              const produced = bars.reduce((sum, bar) => sum + bar.signals, 0);
              const passed = bars.reduce((sum, bar) => sum + bar.passed, 0);
              return `信号 ${produced} 个，排队 ${passed} 个`;
            })()}
          </div>
        </Card>
      )}

      <div className="stats-grid">
        <MetricCard
          label="账户权益"
          value={formatCurrency(state.equity)}
          hint={`累计 ${formatSigned(totalPnl)} USDT`}
          tone={pnlTone(totalPnl)}
          icon={<WalletCards size={16} />}
        />
        <MetricCard
          label="可用余额"
          value={formatCurrency(state.balance)}
          hint="模拟保证金账户"
          tone="neutral"
          icon={<CircleDollarSign size={16} />}
        />
        <MetricCard
          label="未实现盈亏"
          value={`${formatSigned(state.unrealized_pnl)} USDT`}
          hint={`${positions.length} 个持仓`}
          tone={pnlTone(state.unrealized_pnl)}
          icon={state.unrealized_pnl >= 0 ? <TrendingUp size={16} /> : <TrendingDown size={16} />}
        />
        <MetricCard
          label="已实现盈亏"
          value={`${formatSigned(state.realized_pnl)} USDT`}
          hint={`${trades.length} 笔已平仓`}
          tone={pnlTone(state.realized_pnl)}
          icon={<Activity size={16} />}
        />
        <MetricCard
          label="当日盈亏"
          value={`${formatSigned(risk.daily_pnl)} USDT`}
          hint={`日亏损上限 ${dailyLimit.toFixed(1)}%`}
          tone={pnlTone(risk.daily_pnl)}
        />
        <MetricCard
          label="账户敞口"
          value={`${exposure.toFixed(1)}%`}
          hint={`${positions.length} / ${settings?.trading.max_open_positions ?? '—'} 持仓`}
          tone={exposure > 70 ? 'warning' : 'neutral'}
          icon={<Layers3 size={16} />}
          progress={exposure}
        />
      </div>

      <div className="paper-grid">
        <div className="paper-main">
          <Card className="table-card">
            <PanelHeader
              eyebrow="持仓风险"
              title="当前持仓"
              subtitle="按最新标记价格盯市"
              actions={<Badge tone={positions.length ? 'accent' : 'neutral'}>{positions.length}</Badge>}
            />
            {positions.length === 0 ? (
              <EmptyState
                icon={<Eye size={22} />}
                title="当前没有持仓"
                description={state.running ? '引擎正在监测结构信号，满足风控与置信度门槛后才会建仓。' : '启动模拟引擎后，策略将按收盘确认信号执行。'}
              />
            ) : (
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>标的</th>
                      <th>方向</th>
                      <th>策略</th>
                      <th className="num">数量</th>
                      <th className="num">入场价</th>
                      <th className="num">标记价</th>
                      <th className="num">杠杆</th>
                      <th className="num">未实现盈亏</th>
                    </tr>
                  </thead>
                  <tbody>
                    {positions.map((position, index) => (
                      <tr key={`${position.symbol}-${position.side}-${index}`}>
                        <td><strong>{position.symbol}</strong></td>
                        <td>
                          <Badge tone={position.side === 'long' ? 'positive' : 'negative'}>
                            {position.side === 'long' ? '做多' : '做空'}
                          </Badge>
                        </td>
                        <td><span className="strategy-tag">{strategyShort(position.strategy)}</span></td>
                        <td className="num">{position.quantity.toFixed(4)}</td>
                        <td className="num">{formatPrice(position.entry_price)}</td>
                        <td className="num">{formatPrice(position.mark_price)}</td>
                        <td className="num">{position.leverage.toFixed(1)}x</td>
                        <td className={`num tone-${pnlTone(position.unrealized_pnl)}`}>
                          {formatSigned(position.unrealized_pnl)} USDT
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Card>

          <Card className="table-card">
            <PanelHeader
              eyebrow="交易活动"
              title="执行记录"
              subtitle="订单与成交均由持久化账本记录"
              actions={
                <div className="segmented">
                  <button
                    type="button"
                    className={activityTab === 'orders' ? 'active' : ''}
                    aria-pressed={activityTab === 'orders'}
                    onClick={() => setActivityTab('orders')}
                  >
                    订单 {orders.length}
                  </button>
                  <button
                    type="button"
                    className={activityTab === 'trades' ? 'active' : ''}
                    aria-pressed={activityTab === 'trades'}
                    onClick={() => setActivityTab('trades')}
                  >
                    成交 {trades.length}
                  </button>
                </div>
              }
            />
            {activityTab === 'orders' ? (
              orders.length === 0 ? (
                <EmptyState title="暂无订单" description="模拟引擎下单后会在此显示完整订单生命周期。" />
              ) : (
                <div className="table-scroll">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>时间</th>
                        <th>标的</th>
                        <th>方向</th>
                        <th>类型</th>
                        <th className="num">数量</th>
                        <th className="num">价格</th>
                        <th>状态</th>
                      </tr>
                    </thead>
                    <tbody>
                      {[...orders].reverse().slice(0, 80).map((order, index) => {
                        const time = numberField(order, 'time', 'created_at', 'timestamp');
                        const side = stringField(order, 'side');
                        const quantity = numberField(order, 'quantity', 'qty', 'amount');
                        const price = numberField(order, 'price', 'avg_price', 'entry_price');
                        return (
                          <tr key={stringField(order, 'id') + index}>
                            <td>{time ? formatDateTime(time) : '—'}</td>
                            <td><strong>{stringField(order, 'symbol')}</strong></td>
                            <td>
                              <Badge tone={side === 'buy' || side === 'long' ? 'positive' : 'negative'}>
                                {side === 'buy' || side === 'long' ? '买入' : side === 'sell' || side === 'short' ? '卖出' : side}
                              </Badge>
                            </td>
                            <td>{orderTypeLabel(stringField(order, 'type', 'order_type'))}</td>
                            <td className="num">{quantity != null ? quantity.toFixed(4) : '—'}</td>
                            <td className="num">{price != null ? formatPrice(price) : '—'}</td>
                            <td><span className="exit-reason">{orderStatusLabel(stringField(order, 'status'))}</span></td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )
            ) : trades.length === 0 ? (
              <EmptyState title="暂无成交" description="平仓后的已实现结果会归档在成交记录。" />
            ) : (
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>平仓时间</th>
                      <th>标的</th>
                      <th>方向</th>
                      <th>策略</th>
                      <th className="num">入场价</th>
                      <th className="num">出场价</th>
                      <th className="num">净盈亏</th>
                      <th className="num">R</th>
                      <th>原因</th>
                    </tr>
                  </thead>
                  <tbody>
                    {[...trades].reverse().slice(0, 80).map((trade, index) => {
                      const side = stringField(trade, 'side');
                      const exitTime = numberField(trade, 'exit_time');
                      const entryPrice = numberField(trade, 'entry_price', 'entry');
                      const exitPrice = numberField(trade, 'exit_price', 'exit');
                      const pnl = numberField(trade, 'pnl', 'realized_pnl') ?? 0;
                      const rMultiple = numberField(trade, 'r_multiple') ?? 0;
                      return (
                        <tr key={`${stringField(trade, 'id')}-${index}`}>
                          <td>{exitTime ? formatDateTime(exitTime) : '—'}</td>
                          <td><strong>{stringField(trade, 'symbol')}</strong></td>
                          <td>
                            <Badge tone={side === 'long' ? 'positive' : 'negative'}>
                              {side === 'long' ? '做多' : side === 'short' ? '做空' : side}
                            </Badge>
                          </td>
                          <td><span className="strategy-tag">{strategyShort(stringField(trade, 'strategy'))}</span></td>
                          <td className="num">{entryPrice != null ? formatPrice(entryPrice) : '—'}</td>
                          <td className="num">{exitPrice != null ? formatPrice(exitPrice) : '—'}</td>
                          <td className={`num tone-${pnlTone(pnl)}`}>{formatSigned(pnl)}</td>
                          <td className={`num tone-${pnlTone(rMultiple)}`}>{formatSigned(rMultiple)} R</td>
                          <td><span className="exit-reason">{exitReasonLabel(stringField(trade, 'exit_reason', 'reason'))}</span></td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </Card>
        </div>

        <aside className="paper-rail">
          <Card className={`risk-panel ${risk.kill_switch ? 'is-danger' : ''}`}>
            <PanelHeader
              eyebrow="风控守卫"
              title="风控闸门"
              actions={
                <Badge tone={risk.kill_switch ? 'negative' : 'positive'} dot>
                  {risk.kill_switch ? '全局熔断已触发' : '运行正常'}
                </Badge>
              }
            />
            {risk.kill_switch && (
              <div className="kill-banner">
                <ShieldAlert size={16} />
                风控已触发熔断，新订单被拒绝；请等待冷却或重置模拟账户。
              </div>
            )}
            <div className="risk-meter-list">
              <div className="risk-meter">
                <ProgressBar
                  value={dailyUsage}
                  tone={dailyUsage > 75 ? 'negative' : dailyUsage > 45 ? 'warning' : 'positive'}
                  label="当日亏损额度"
                  valueLabel={`${formatCurrency(dailyLossUsed)} / ${formatCurrency(dailyLossBudget)}`}
                />
                <p>亏损达到 {dailyLimit.toFixed(1)}% 时自动停止新开仓。</p>
              </div>
              <div className="risk-meter">
                <ProgressBar
                  value={drawdownUsage}
                  tone={drawdownUsage > 75 ? 'negative' : drawdownUsage > 45 ? 'warning' : 'positive'}
                  label="峰值回撤"
                  valueLabel={`${risk.drawdown_pct.toFixed(2)}% / ${maxDrawdown.toFixed(1)}%`}
                />
                <p>回撤上限由全局风控配置控制，触发后禁止继续加仓。</p>
              </div>
              <div className="risk-meter">
                <ProgressBar
                  value={exposure}
                  tone={exposure > 80 ? 'negative' : exposure > 60 ? 'warning' : 'accent'}
                  label="保证金敞口"
                  valueLabel={`${exposure.toFixed(1)}%`}
                />
                <p>仓位由单笔风险预算、止损距离和最大杠杆共同决定。</p>
              </div>
            </div>
            <div className="risk-policy-mini">
              <div>
                <span>单笔风险</span>
                <strong>{settings?.trading.risk_per_trade_pct ?? '—'}%</strong>
              </div>
              <div>
                <span>最大杠杆</span>
                <strong>{settings?.trading.max_leverage ?? '—'}x</strong>
              </div>
              <div>
                <span>最大持仓</span>
                <strong>{settings?.trading.max_open_positions ?? '—'}</strong>
              </div>
            </div>
          </Card>

          <Card className="paper-guide">
            <div className="paper-guide-icon"><Power size={18} /></div>
            <h3>模拟引擎如何工作</h3>
            <ol>
              <li><span>01</span>拉取行情并等待 K 线收盘，避免未完成 K 线的假突破。</li>
              <li><span>02</span>运行 SMC / 反转失衡 / PB / OTE 结构引擎与置信度闸门。</li>
              <li><span>03</span>按风险预算计算仓位，写入订单、持仓与成交账本。</li>
              <li><span>04</span>逐笔更新止损、止盈、保证金与全局风控状态。</li>
            </ol>
            <div className="paper-guide-foot">
              <Clock3 size={13} />
              页面每 10 秒同步一次；停止引擎后账户保留，可随时恢复。
            </div>
          </Card>
        </aside>
      </div>
    </div>
  );
}
